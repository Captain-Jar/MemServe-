"""写入链集成测试（T2.9，01-功能模块梳理.md §5.3 写入侧接缝）。

覆盖：002-2（分段计时）/ 002-4（重试期间读取面）/ 004-4（矛盾决定路由）/
005-2（退避序列经读取面推算）/ 005-4（requeue→worker，HTTP rerun 端点归 MS3）/
006-1（裁决全自动不并存）/ 006-5（双阈值中间带）/ 025-1/2/3（并发三例）。
全链：HTTP → M02 → M03 → M04 → M06 → M05(mock) → M07/M08/M09 → M17，真实线程。
可检索验证采用方案 a：直连 VectorIndex.top_n + keyword_search（search 端点归 MS3）。
"""

from __future__ import annotations

import threading
import time

import numpy as np
import pytest

from memserve.llm.errors import ErrorType
from memserve.llm.mock import Fault
from memserve.runtime.repositories import ConflictRepo, MemoryRepo

DIM = 8
CALLER = {"Authorization": "Bearer caller-a"}
ADMIN = {"Authorization": "Bearer admin-key"}
U = np.zeros(DIM, dtype="<f4")
U[0] = 1.0
SCOPE = ("ns-a", "u", "a")


def add_via_chain(env, text, content, vec, user="u", headers=None, importance=80,
                  script_fault=None):
    """经完整 HTTP 链提交一个候选（mock 注入按消息文本谓词匹配，并发安全）。

    script_fault：注入单次故障（FIFO，优先于规则的消费顺序注意——故障用例不注册候选规则，
    重试/重跑后走 mock 兜底提取，content = 消息文本）。
    """
    env.gw.provider.set_vector(content, vec)
    if script_fault is not None:
        env.gw.provider.script_extract(script_fault)
    else:
        cand = {"type": "preference_identity", "content": content, "importance": importance,
                "source_quote": text, "tags": []}
        env.gw.provider.rule_extract(lambda m, t=text: m[-1]["text"] == t, [cand])
    body = {"messages": [{"role": "user", "text": text}], "user_id": user, "agent_id": "a"}
    r = env.client.post("/v1/add", json=body, headers=headers or CALLER)
    assert r.status_code == 200, r.text
    return r.json()["data"]["task_id"]


def wait_terminal(env, tid, timeout=30.0, interval=0.02, headers=None):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        r = env.client.get(f"/v1/tasks/{tid}", headers=headers or CALLER)
        assert r.status_code == 200, f"读取面必须始终可用: {r.status_code} {r.text}"
        last = r.json()["data"]
        if last["status"] in ("extracted", "failed"):
            return last
        time.sleep(interval)
    raise AssertionError(f"{timeout}s 未到终态: {last}")


def seed_m(env, make_vector, content="用户用Vue", text="我用 Vue"):
    tid = add_via_chain(env, text, content, U)
    assert wait_terminal(env, tid)["status"] == "extracted"
    rows = MemoryRepo(env.store).list_memories(*SCOPE, state="active", limit=50)
    mid = next(r["memory_id"] for r in rows if r["content"] == content)
    return mid


def chain_count(env):
    return env.store.connection().execute("SELECT count(*) FROM conflict_records").fetchone()[0]


# ---------- AC-002-2：全链 ≤30s，分段计时（真实计时 + 固定 mock 延迟） ----------


def test_ac002_2_full_chain_segmented(env, make_vector):
    env.gw.provider.set_delay(0.2, "extract")  # 确定性延迟 200ms
    content = "用户喜欢Vue"
    env.gw.provider.set_vector(content, U)
    env.gw.provider.rule_extract(
        lambda m: m[-1]["text"] == "我喜欢 Vue",
        [{"type": "preference_identity", "content": content, "importance": 80,
          "source_quote": "我喜欢 Vue", "tags": []}],
    )
    t0 = time.perf_counter()
    t0_ms = env.clock.now_ms()
    r = env.client.post("/v1/add", json={"messages": [{"role": "user", "text": "我喜欢 Vue"}],
                                         "user_id": "u", "agent_id": "a"}, headers=CALLER)
    accept_s = time.perf_counter() - t0
    t_accept_ms = env.clock.now_ms()
    assert r.status_code == 200
    assert accept_s <= 0.5  # 受理段硬时限
    tid = r.json()["data"]["task_id"]
    final = wait_terminal(env, tid)
    t_done_ms = env.clock.now_ms()
    assert final["status"] == "extracted"
    # 可检索（方案 a）：向量面 + 关键词面
    hits = {m for m, _ in env.index.top_n(U, 10, *SCOPE)}
    kw = {x["memory_id"] for x in MemoryRepo(env.store).keyword_search(*SCOPE, query="喜欢Vue")}
    t_search_ms = env.clock.now_ms()
    assert hits and kw and hits & kw  # 新记忆两面均可命中
    # 分段（gateway 调用记录 = SystemClock 毫秒）
    extract_start = env.gw.call_records("extract")[-1].timestamp_ms
    embed_start = env.gw.call_records("embed")[-1].timestamp_ms
    segments = {
        "受理段(M03)": t_accept_ms - t0_ms,
        "调度段(pending→extract)": extract_start - t_accept_ms,
        "提取段(extract→embed)": embed_start - extract_start,
        "路由段(embed→终态)": t_done_ms - embed_start,
        "可检索差(终态→命中)": t_search_ms - t_done_ms,
        "总计": t_search_ms - t0_ms,
    }
    print("AC-002-2 分段耗时(ms):", segments)
    assert segments["总计"] <= 30_000  # AC-002-2 门禁
    assert segments["提取段(extract→embed)"] >= 200  # mock 延迟确实生效
    assert env.gw.call_count() > 0  # mock 网关被真实消费（非外部网络）


# ---------- AC-002-4：重试期间任务读取面始终可用 ----------


def test_ac002_4_readable_during_retry(env):
    # 单次故障 → 退避 2s → 兜底提取成功（不注册候选规则，避免规则优先吞掉故障）
    tid = add_via_chain(env, "重试样本", "重试后记忆", U,
                        script_fault=Fault(ErrorType.SERVER_ERROR))
    # 退避窗口内连续查询 ≥5 次，全部 200 + 七字段
    seen_backoff = False
    for _ in range(8):
        r = env.client.get(f"/v1/tasks/{tid}", headers=CALLER)
        assert r.status_code == 200
        data = r.json()["data"]
        assert set(data) == {"status", "retry_count", "next_retry_at", "error_type",
                             "created_at", "lease_expires_at", "last_error_at"}
        if data["retry_count"] >= 1 and data["next_retry_at"] is not None:
            seen_backoff = True
            assert data["error_type"] == "http_5xx"
        time.sleep(0.3)
    assert seen_backoff  # 确实观测到退避中间态（反例：读取面在重试期间不可用即失败）
    assert wait_terminal(env, tid)["status"] == "extracted"  # 故障恢复后到达终态


# ---------- AC-005-2：退避序列经 last_error_at / next_retry_at 推算 ----------


def test_ac005_2_backoff_sequence_via_read_face(make_env_factory):
    # 缩放退避配置（0.05s×2）使真实线程链路可在秒级跑完完整序列；
    # 间隔断言 = 配置值精确比对（默认 2s 序列的 FakeClock 全序列已在 T2.4 单测覆盖）
    env = make_env_factory("backoff", queue={"retry_base_seconds": 0.05, "retry_multiplier": 2})
    env.gw.provider.rule_extract(lambda m: True, Fault(ErrorType.SERVER_ERROR, persistent=True))
    tid = add_via_chain(env, "退避序列", "退避记忆", U)
    observed = {}
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        data = env.client.get(f"/v1/tasks/{tid}", headers=CALLER).json()["data"]
        k = data["retry_count"]
        if k > 0 and data["next_retry_at"] is not None:  # 退避等待态才有 next_retry_at
            observed[k] = (data["next_retry_at"], data["last_error_at"])
        if data["status"] == "failed":
            break
        time.sleep(0.01)
    assert data["status"] == "failed" and data["retry_count"] == 5
    assert set(observed) == {1, 2, 3, 4, 5}  # 完整序列，不只验第一次
    for k, (nxt, last) in observed.items():
        assert nxt - last == int(50 * 2 ** (k - 1))  # 50/100/200/400/800ms 精确


# ---------- AC-005-4：requeue → worker（HTTP rerun 端点归 MS3） ----------


def test_ac005_4_requeue_to_worker(env):
    # 不可重试单次故障 → failed；requeue 后走兜底提取（content = 消息文本）
    tid = add_via_chain(env, "重跑样本", "重跑后记忆", U,
                        script_fault=Fault(ErrorType.BAD_REQUEST))
    assert wait_terminal(env, tid)["status"] == "failed"
    env.queue.requeue(tid)  # M04 API 面（控制台 HTTP rerun 归 MS3/T3.4）
    r = env.client.get(f"/v1/tasks/{tid}", headers=CALLER)
    assert r.json()["data"]["status"] in ("pending", "running", "extracted")
    assert wait_terminal(env, tid)["status"] == "extracted"  # worker 重新领取执行
    kw = {x["memory_id"] for x in MemoryRepo(env.store).keyword_search(*SCOPE, query="重跑样本")}
    assert kw  # 目标记忆可检索（兜底提取 content = 消息文本）


# ---------- AC-004-4 / 006-1：矛盾决定路由，裁决全自动不并存 ----------


def test_ac004_4_conflict_routes_adjudication(env, make_vector):
    mid = seed_m(env, make_vector)
    env.gw.provider.rule_judge(lambda pair: pair[1]["content"] == "用户用Vue", True)
    tid = add_via_chain(env, "我不用 Vue 了", "用户不用Vue了", make_vector(U, 0.9))
    assert wait_terminal(env, tid)["status"] == "extracted"
    old = MemoryRepo(env.store).get_memory(*SCOPE, mid)
    assert old["state"] == "superseded"  # 旧置 superseded
    assert old["content_history"] == []  # 未走合并（AC-004-4 合并路径数 0）
    active = MemoryRepo(env.store).list_memories(*SCOPE, state="active", limit=50)
    assert [a["content"] for a in active] == ["用户不用Vue了"]  # 新旧不并存 active（AC-006-1）
    assert chain_count(env) == 1
    rec = ConflictRepo(env.store).list_conflicts_for_memory(mid)[0]
    assert rec["new_memory_id"] == active[0]["memory_id"]  # 四要素之新 ID


def test_ac004_4_counterexample_no_conflict_merges(env, make_vector):
    # 反例：同相似度但不矛盾 → 合并而非裁决
    mid = seed_m(env, make_vector)
    tid = add_via_chain(env, "我用 Vue 3", "用户用Vue3", make_vector(U, 0.9))
    assert wait_terminal(env, tid)["status"] == "extracted"
    row = MemoryRepo(env.store).get_memory(*SCOPE, mid)
    assert row["state"] == "active" and row["content"] == "用户用Vue3"
    assert row["content_history"] == ["用户用Vue"]
    assert chain_count(env) == 0


# ---------- AC-006-5：0.6 ≤ 相似度 < 0.85 矛盾必须裁决 ----------


def test_ac006_5_mid_band_conflict_adjudicated(env, make_vector):
    mid = seed_m(env, make_vector)
    env.gw.provider.rule_judge(lambda pair: pair[1]["content"] == "用户用Vue", True)
    tid = add_via_chain(env, "中间带矛盾", "中间带新记忆", make_vector(U, 0.7))
    assert wait_terminal(env, tid)["status"] == "extracted"
    assert MemoryRepo(env.store).get_memory(*SCOPE, mid)["state"] == "superseded"
    assert chain_count(env) == 1


def test_ac006_5_counterexample_mid_band_no_conflict_creates(env, make_vector):
    # 反例：中间带不矛盾 → 新建（不合并也不裁决）
    mid = seed_m(env, make_vector)
    tid = add_via_chain(env, "中间带无关", "中间带无关记忆", make_vector(U, 0.7))
    assert wait_terminal(env, tid)["status"] == "extracted"
    assert MemoryRepo(env.store).get_memory(*SCOPE, mid)["state"] == "active"
    assert chain_count(env) == 0
    assert len(MemoryRepo(env.store).list_memories(*SCOPE, state="active", limit=50)) == 2


# ---------- AC-025-1：并发合并无丢失更新 ----------


def test_ac025_1_concurrent_merges(env, make_vector):
    mid = seed_m(env, make_vector)
    v = make_vector(U, 0.9)
    barrier = threading.Barrier(2)
    tids, errors = [], []

    def submit(i):
        try:
            barrier.wait(timeout=5)
            tids.append(add_via_chain(env, f"并发文本{i}", f"并发内容{i}", v))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=submit, args=(i,)) for i in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert not errors
    for tid in tids:
        assert wait_terminal(env, tid)["status"] == "extracted"
    row = MemoryRepo(env.store).get_memory(*SCOPE, mid)
    assert row["state"] == "active"
    assert len(row["content_history"]) == 2  # 两次合并均可追溯
    assert "用户用Vue" in row["content_history"]
    assert {"并发内容1", "并发内容2"} == {row["content"], row["content_history"][1]}
    assert len(MemoryRepo(env.store).list_memories(*SCOPE, state="active", limit=50)) == 1


# ---------- AC-025-2：并发裁决等价于某一串行顺序 ----------


def _snapshot(env):
    states = {r["content"]: r["state"] for r in
              env.store.connection().execute("SELECT content, state FROM memories")}
    return states, chain_count(env)


def test_ac025_2_serial_equivalence(make_env_factory, make_vector):
    def run_serial(name, order):
        e = make_env_factory(name)
        seed_m(e, make_vector)
        e.gw.provider.rule_judge(lambda pair: pair[1]["content"] == "用户用Vue", True)
        for i in order:
            tid = add_via_chain(e, f"C{i}文本", f"C{i}内容", U)  # 三环境同名，快照可比
            wait_terminal(e, tid)
        return _snapshot(e)

    s1 = run_serial("s1", (1, 2))
    s2 = run_serial("s2", (2, 1))
    e = make_env_factory("par")
    seed_m(e, make_vector)
    e.gw.provider.rule_judge(lambda pair: pair[1]["content"] == "用户用Vue", True)
    barrier = threading.Barrier(2)
    tids, errors = [], []

    def submit(i):
        try:
            barrier.wait(timeout=5)
            tids.append(add_via_chain(e, f"C{i}文本", f"C{i}内容", U))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=submit, args=(i,)) for i in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert not errors
    for tid in tids:
        wait_terminal(e, tid)
    par = _snapshot(e)
    assert par == s1 or par == s2  # 与某一串行基准完全一致
    dup = e.store.connection().execute(
        "SELECT count(*) FROM conflict_records WHERE old_memory_id IN "
        "(SELECT memory_id FROM memories WHERE content = '用户用Vue')"
    ).fetchone()[0]
    assert dup <= 1  # 无重复 superseded


# ---------- AC-025-3：十并发全终态无死锁（AC 窗口 5min，测试收紧 30s） ----------


def test_ac025_3_ten_concurrent_all_terminal(env, make_vector):
    mid = seed_m(env, make_vector)
    v = make_vector(U, 0.9)
    barrier = threading.Barrier(10)
    tids, errors = [], []

    def submit(i):
        try:
            barrier.wait(timeout=10)
            tids.append(add_via_chain(env, f"十并发文本{i}", f"十并发内容{i}", v))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=submit, args=(i,)) for i in range(10)]
    t_start = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors and len(tids) == 10
    for tid in tids:
        assert wait_terminal(env, tid, timeout=30)["status"] == "extracted"  # 全终态，无 failed
    assert time.monotonic() - t_start <= 30  # 远小于 AC 5min 窗口
    row = MemoryRepo(env.store).get_memory(*SCOPE, mid)
    assert len(row["content_history"]) == 10  # 十次合并全追溯
    assert chain_count(env) == 0  # 合并路径无冲突链
    assert len(MemoryRepo(env.store).list_memories(*SCOPE, state="active", limit=50)) == 1