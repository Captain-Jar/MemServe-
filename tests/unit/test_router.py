"""M07/M08/M09 路由·合并·裁决单测（T2.7）。

AC 覆盖：004-1/2/3/4（合并三断言 + 矛盾走裁决）、006-1/2/3/4/5（裁决四要素/不可见/跨用户/中间带）、
025-1/2/3（并发合并无丢失 / 并发裁决串行等价 / 十并发无死锁，显式 worker_concurrency ≥2）。
歧义场景专项：A 0.90 不矛盾 + B 0.70 矛盾 → 只裁决 B，不合并 A（一次一个动作）。
双阈值可配；合并不调 lifecycle / 裁决必经 lifecycle（静态断言）；事务回滚原子性。
"""

from __future__ import annotations

import threading

import numpy as np
import pytest

from memserve.ingest.worker import ExtractWorker
from memserve.llm.gateway import build_gateway
from memserve.memory.router import Router
from memserve.runtime.config import Config
from memserve.runtime.repositories import ConflictRepo, MemoryRepo, TaskRepo, new_ulid
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex

DIM = 4
U = np.array([1.0, 0.0, 0.0, 0.0], dtype="<f4")
SCOPE = ("ns", "u", "a")


@pytest.fixture
def rcfg() -> Config:
    # 显式 worker_concurrency=2（tests/README 约定 1：并发用例不依赖默认值）
    return Config(internal={"mock": True, "worker_concurrency": 2},
                  embedding={"dim": DIM}, namespaces={"declared": ["ns"]})


@pytest.fixture
def gw(rcfg, clock, store):
    return build_gateway(rcfg, clock, store)


@pytest.fixture
def mock(gw):
    return gw.provider


@pytest.fixture
def index(store) -> VectorIndex:
    return VectorIndex(store, expected_dim=DIM)


@pytest.fixture
def router(store, rcfg, clock, gw, index) -> Router:
    return Router(store, rcfg, clock, gw, index)


def seed_mem(store, clock, index, content, vec, user="u", importance=0.5):
    tid = new_ulid(clock)
    TaskRepo(store).insert_task(task_id=tid, namespace="ns", user_id=user, agent_id="a",
                                content_hash=f"{abs(hash(content)) % 10**64:064d}",
                                created_at=clock.now_ms(),
                                messages=[{"role": "user", "text": content}])
    mid = new_ulid(clock)
    MemoryRepo(store).insert_memory(
        memory_id=mid, memory_type="project_context", content=content, importance=importance,
        source_ref={"session_id": tid, "message_locator": "msg[0]", "snippet": None,
                    "resolvable": True, "expired_at": None},
        source_task_id=tid, created_at=clock.now_ms(), last_seen_at=clock.now_ms(),
        namespace="ns", user_id=user, agent_id="a",
    )
    index.upsert(mid, vec)
    return mid, tid


def candidate(content, vec, mock, importance=80, task_id="T" * 26):
    mock.set_vector(content, vec)  # 控制 embedding 输出 → 相似度已知
    return {"type": "preference_identity", "content": content, "importance": importance / 100,
            "tags": [], "source_ref": {"session_id": task_id, "message_locator": "msg[0]",
                                       "snippet": content, "resolvable": True, "expired_at": None}}


def task_of(tid, user="u"):
    return {"task_id": tid, "namespace": "ns", "user_id": user, "agent_id": "a",
            "messages": [{"role": "user", "text": "样本"}]}


def active_rows(store, user="u"):
    return MemoryRepo(store).list_memories("ns", user, "a", state="active", limit=100)


def chain_count(store):
    return store.connection().execute("SELECT count(*) FROM conflict_records").fetchone()[0]


# ---------- AC-004-1/2/3：合并 ----------


def test_merge_at_threshold_boundary(router, store, clock, index, mock, make_vector):
    mid, tid = seed_mem(store, clock, index, "旧内容", U)
    before = MemoryRepo(store).get_memory(*SCOPE, mid)
    clock.advance(1000)
    cand = candidate("新内容", make_vector(U, 0.85), mock)  # 恰好 0.85（>= 含等号）
    assert router.route_one(cand, task_of(tid)) == "merge"
    rows = active_rows(store)
    assert len(rows) == 1  # 新增条目数 0
    row = MemoryRepo(store).get_memory(*SCOPE, mid)
    assert row["last_seen_at"] == clock.now_ms() > before["last_seen_at"]  # AC-004-1 刷新
    assert row["content"] == "新内容"
    assert row["content_history"] == ["旧内容"]  # AC-004-2 旧内容完整保留
    assert row["state"] == "active"
    assert row["state_changed_at"] == before["state_changed_at"]  # AC-004-3 state 变化 0
    assert chain_count(store) == 0  # AC-004-3 无冲突链
    assert row["importance"] == 0.8  # 取较大值（0.5 vs 0.8）


def test_merge_revectorizes_and_fts(router, store, clock, index, mock, make_vector):
    mid, tid = seed_mem(store, clock, index, "旧内容", U)
    vec = make_vector(U, 0.9)
    router.route_one(candidate("合并后新内容", vec, mock), task_of(tid))
    top = index.top_n(vec, 1, *SCOPE)
    assert top[0][0] == mid and top[0][1] > 0.99  # 重新向量化生效
    kw = {r["memory_id"] for r in MemoryRepo(store).keyword_search(*SCOPE, query="合并后新内容")}
    assert mid in kw  # FTS 随 content 更新


# ---------- AC-004-4 / 006-1/2/3/5：裁决 ----------


def test_adjudicate_high_similarity_conflict(router, store, clock, index, mock, make_vector):
    mid, tid = seed_mem(store, clock, index, "用户用Vue", U)
    mock.rule_judge(lambda pair: pair[1]["content"] == "用户用Vue", True)
    cand = candidate("用户不用Vue了", make_vector(U, 0.9), mock)
    assert router.route_one(cand, task_of(tid)) == "adjudicate"
    old = MemoryRepo(store).get_memory(*SCOPE, mid)
    assert old["state"] == "superseded"  # AC-006-1
    assert old["content_history"] == []  # 未走合并（AC-004-4 合并路径数 0）
    rows = active_rows(store)
    assert len(rows) == 1 and rows[0]["content"] == "用户不用Vue了"  # 无并存 active
    assert chain_count(store) == 1


def test_conflict_record_four_elements(router, store, clock, index, mock, make_vector):
    mid, tid = seed_mem(store, clock, index, "旧记忆", U)
    mock.rule_judge(lambda pair: True, True)
    clock.advance(500)
    cand = candidate("新记忆", make_vector(U, 0.9), mock, task_id=tid)
    router.route_one(cand, task_of(tid))
    recs = ConflictRepo(store).list_conflicts_for_memory(mid)
    assert len(recs) == 1
    r = recs[0]
    new_id = active_rows(store)[0]["memory_id"]
    assert r["new_memory_id"] == new_id
    assert r["old_memory_id"] == mid
    assert r["basis_source_ref"] == cand["source_ref"]  # 裁决依据快照
    assert r["decided_at"] == clock.now_ms()


def test_superseded_invisible_data_plane(router, store, clock, index, mock, make_vector):
    mid, tid = seed_mem(store, clock, index, "被替换旧记忆", U)
    mock.rule_judge(lambda pair: True, True)
    router.route_one(candidate("替换后新记忆", make_vector(U, 0.9), mock), task_of(tid))
    assert mid not in {m for m, _ in index.top_n(U, 10, *SCOPE)}  # AC-006-3 向量面
    kw = {r["memory_id"] for r in MemoryRepo(store).keyword_search(*SCOPE, query="被替换旧记忆")}
    assert mid not in kw  # 关键词面（默认 active）


def test_adjudicate_mid_band_conflict(router, store, clock, index, mock, make_vector):
    # AC-006-5：0.6 <= 0.7 < 0.85 且矛盾 → 裁决（不被合并阈值放过）
    mid, tid = seed_mem(store, clock, index, "中间带旧记忆", U)
    mock.rule_judge(lambda pair: True, True)
    assert router.route_one(candidate("中间带新记忆", make_vector(U, 0.7), mock), task_of(tid)) == "adjudicate"
    assert MemoryRepo(store).get_memory(*SCOPE, mid)["state"] == "superseded"
    assert chain_count(store) == 1 and len(active_rows(store)) == 1


def test_conflict_ref_both_sides_and_chain(router, store, clock, index, mock, make_vector):
    mid, tid = seed_mem(store, clock, index, "链旧", U)
    mock.rule_judge(lambda pair: True, True)
    router.route_one(candidate("链中", make_vector(U, 0.9), mock), task_of(tid))
    mid2 = active_rows(store)[0]["memory_id"]
    assert MemoryRepo(store).get_memory(*SCOPE, mid2)["conflict_ref"] == {"supersedes": mid}
    assert MemoryRepo(store).get_memory(*SCOPE, mid)["conflict_ref"] == {"superseded_by": mid2}
    router.route_one(candidate("链新", make_vector(U, 0.9), mock), task_of(tid))
    mid3 = active_rows(store)[0]["memory_id"]
    ref2 = MemoryRepo(store).get_memory(*SCOPE, mid2)["conflict_ref"]
    assert ref2 == {"supersedes": mid, "superseded_by": mid3}  # 链保留
    assert chain_count(store) == 2


# ---------- 歧义场景专项：矛盾优先，一次一个动作 ----------


def test_conflict_priority_over_merge_single_action(router, store, clock, index, mock, make_vector):
    # A cos 0.90 不矛盾 + B cos 0.70 矛盾 → 只裁决 B；A 不被合并（判定依据见代码地图 §2）
    va, vb = make_vector(U, 0.9), make_vector(U, 0.7)
    ma, ta = seed_mem(store, clock, index, "A不矛盾", va)
    mb, _ = seed_mem(store, clock, index, "B矛盾", vb)
    before_a = MemoryRepo(store).get_memory(*SCOPE, ma)
    mock.rule_judge(lambda pair: pair[1]["content"] == "B矛盾", True)
    cand = candidate("新候选", U, mock)  # cos(cand,A)=0.9, cos(cand,B)=0.7
    assert router.route_one(cand, task_of(ta)) == "adjudicate"
    assert MemoryRepo(store).get_memory(*SCOPE, mb)["state"] == "superseded"
    after_a = MemoryRepo(store).get_memory(*SCOPE, ma)
    assert after_a["content"] == before_a["content"]  # A 未被合并
    assert after_a["last_seen_at"] == before_a["last_seen_at"]
    assert after_a["content_history"] == []
    assert chain_count(store) == 1
    assert {r["content"] for r in active_rows(store)} == {"A不矛盾", "新候选"}


# ---------- 第三路：新建 + 双阈值可配 ----------


def test_create_low_similarity(router, store, clock, index, mock, make_vector):
    mid, tid = seed_mem(store, clock, index, "远记忆", U)
    assert router.route_one(candidate("无关新记忆", make_vector(U, 0.5), mock), task_of(tid)) == "create"
    assert len(active_rows(store)) == 2 and chain_count(store) == 0


def test_create_mid_band_no_conflict(router, store, clock, index, mock, make_vector):
    # 0.7 不矛盾：矛盾检查通过但低于合并阈值 → 新建（独立环境，避免既有条目干扰）
    mid, tid = seed_mem(store, clock, index, "中间带旧记忆", U)
    assert router.route_one(candidate("中间带不矛盾", make_vector(U, 0.7), mock), task_of(tid)) == "create"
    assert len(active_rows(store)) == 2 and chain_count(store) == 0
    assert MemoryRepo(store).get_memory(*SCOPE, mid)["content"] == "中间带旧记忆"


def test_merge_threshold_configurable(store, rcfg, clock, gw, index, mock, make_vector):
    rcfg.router.merge_threshold = 0.95
    r = Router(store, rcfg, clock, gw, index)
    mid, tid = seed_mem(store, clock, index, "阈值旧", U)
    assert r.route_one(candidate("阈值新", make_vector(U, 0.9), mock), task_of(tid)) == "create"
    assert len(active_rows(store)) == 2  # 0.9 < 0.95 不再合并
    assert MemoryRepo(store).get_memory(*SCOPE, mid)["content"] == "阈值旧"


def test_conflict_threshold_configurable(store, rcfg, clock, gw, index, mock, make_vector):
    rcfg.router.conflict_threshold = 0.8
    r = Router(store, rcfg, clock, gw, index)
    mid, tid = seed_mem(store, clock, index, "检查范围旧", U)
    mock.rule_judge(lambda pair: True, True)  # 若被检查必判矛盾
    assert r.route_one(candidate("范围外新", make_vector(U, 0.7), mock), task_of(tid)) == "create"
    assert MemoryRepo(store).get_memory(*SCOPE, mid)["state"] == "active"  # 0.7 < 0.8 未被检查


def test_cross_user_no_adjudication(router, store, clock, index, mock):
    # AC-006-4：跨 user 不裁决（候选集作用域强制）
    mb, _ = seed_mem(store, clock, index, "B的记忆", U, user="user-b")
    mock.rule_judge(lambda pair: True, True)
    tid = new_ulid(clock)
    TaskRepo(store).insert_task(task_id=tid, namespace="ns", user_id="user-a", agent_id="a",
                                content_hash="1" * 64, created_at=clock.now_ms())
    assert router.route_one(candidate("A的新记忆", U, mock), task_of(tid, user="user-a")) == "create"
    assert MemoryRepo(store).get_memory("ns", "user-b", "a", mb)["state"] == "active"
    assert chain_count(store) == 0


# ---------- AC-025-1：并发合并无丢失更新 ----------


def test_concurrent_merges_no_lost_update(store, rcfg, clock, gw, index, mock, make_vector):
    mid, tid = seed_mem(store, clock, index, "原始内容", U)
    v = make_vector(U, 0.9)
    c1 = candidate("并发内容一", v, mock)
    c2 = candidate("并发内容二", v, mock)
    r = Router(store, rcfg, clock, gw, index)
    barrier = threading.Barrier(2)
    actions, errors = [], []

    def run(c):
        try:
            barrier.wait(timeout=5)
            actions.append(r.route_one(c, task_of(tid)))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(c,)) for c in (c1, c2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors
    assert actions == ["merge", "merge"]
    rows = active_rows(store)
    assert len(rows) == 1  # 单条目
    row = MemoryRepo(store).get_memory(*SCOPE, mid)
    assert "原始内容" in row["content_history"]
    assert len(row["content_history"]) == 2  # 两次合并均可追溯
    assert {"并发内容一", "并发内容二"} == {row["content"], row["content_history"][1]}


# ---------- AC-025-2：并发裁决等价于某一串行顺序 ----------


def _snapshot(store):
    states = {r["content"]: r["state"] for r in
              store.connection().execute("SELECT content, state FROM memories")}
    return states, chain_count(store)


def _build_env(tmp_path, name, rcfg):
    from memserve.runtime.clock import FakeClock
    s = Store(tmp_path / f"{name}.db")
    c = FakeClock(start_ms=1_700_000_000_000)
    g = build_gateway(rcfg, c, s)
    ix = VectorIndex(s, expected_dim=DIM)
    _, tid = seed_mem(s, c, ix, "M原始", U)
    g.provider.rule_judge(lambda pair: pair[1]["content"] == "M原始", True)
    r = Router(s, rcfg, c, g, ix)
    return s, c, g, r, tid


def test_concurrent_adjudication_serial_equivalence(tmp_path, rcfg):
    results = {}
    for name, order in (("s1", ["C1内容", "C2内容"]), ("s2", ["C2内容", "C1内容"])):
        s, c, g, r, tid = _build_env(tmp_path, name, rcfg)
        for content in order:
            r.route_one(candidate(content, U, g.provider), task_of(tid))
        results[name] = _snapshot(s)
        s.close()
    s, c, g, r, tid = _build_env(tmp_path, "par", rcfg)
    barrier = threading.Barrier(2)
    errors = []

    def run(content):
        try:
            barrier.wait(timeout=5)
            r.route_one(candidate(content, U, g.provider), task_of(tid))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(x,)) for x in ("C1内容", "C2内容")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors
    par = _snapshot(s)
    assert par == results["s1"] or par == results["s2"]  # 与某一串行基准完全一致
    dup = s.connection().execute(
        "SELECT count(*) FROM conflict_records WHERE old_memory_id IN "
        "(SELECT memory_id FROM memories WHERE content = 'M原始')"
    ).fetchone()[0]
    assert dup <= 1  # 无重复 superseded
    s.close()


# ---------- AC-025-3：十并发全终态无死锁 ----------


def test_ten_concurrent_no_deadlock(store, rcfg, clock, gw, index, mock, make_vector):
    mid, tid = seed_mem(store, clock, index, "十并发原始", U)
    v = make_vector(U, 0.9)
    cands = [candidate(f"十并发内容{i}", v, mock) for i in range(10)]
    r = Router(store, rcfg, clock, gw, index)
    barrier = threading.Barrier(10)
    actions, errors = [], []

    def run(c):
        try:
            barrier.wait(timeout=10)
            actions.append(r.route_one(c, task_of(tid)))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(c,)) for c in cands]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors and len(actions) == 10  # 全部完成，无死锁
    assert all(a == "merge" for a in actions)
    assert len(active_rows(store)) == 1
    assert len(MemoryRepo(store).get_memory(*SCOPE, mid)["content_history"]) == 10


# ---------- worker 接线：Router 替换 PassthroughHandler ----------


def test_worker_uses_router_not_passthrough(store, rcfg, clock, gw, index, mock, make_vector):
    mid, tid = seed_mem(store, clock, index, "既有记忆", U)
    mock.set_vector("候选记忆内容", make_vector(U, 0.9))
    mock.script_extract([{"type": "preference_identity", "content": "候选记忆内容",
                          "importance": 80, "source_quote": "候选来源句", "tags": []}])
    TaskRepo(store).update_task(tid, {"messages": [{"role": "user", "text": "候选来源句"}]})
    r = Router(store, rcfg, clock, gw, index)
    worker = ExtractWorker(store, rcfg, clock, gw, r)
    assert worker.run_once() is True
    assert TaskRepo(store).get_task_admin("ns", tid)["status"] == "extracted"
    rows = active_rows(store)
    assert len(rows) == 1  # 行为断言：0.9 相似候选走合并，不产生新记忆
    assert rows[0]["memory_id"] == mid and rows[0]["content"] == "候选记忆内容"


# ---------- 原子性：事务回滚（裁决 A 方案验证） ----------


def test_adjudication_rollback_atomic(router, store, clock, index, mock, make_vector, monkeypatch):
    mid, tid = seed_mem(store, clock, index, "回滚旧记忆", U)
    mock.rule_judge(lambda pair: True, True)

    def boom(self, **kw):
        raise RuntimeError("冲突链写入失败")

    monkeypatch.setattr("memserve.memory.adjudicate.ConflictRepo.insert_conflict_record", boom)
    with pytest.raises(RuntimeError):
        router.route_one(candidate("回滚新记忆", make_vector(U, 0.9), mock), task_of(tid))
    assert MemoryRepo(store).get_memory(*SCOPE, mid)["state"] == "active"  # 旧记忆未流转
    assert len(active_rows(store)) == 1  # 新记忆已回滚
    assert chain_count(store) == 0
    assert len(index) == 1  # 矩阵 rebuild 兜底，无幻影行


# ---------- 静态边界：合并禁调 lifecycle / 裁决必经 / 解耦约束 2 ----------


def test_module_boundaries_static():
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "memserve" / "memory"
    merge_src = (root / "merge.py").read_text(encoding="utf-8")
    adj_src = (root / "adjudicate.py").read_text(encoding="utf-8")
    router_src = (root / "router.py").read_text(encoding="utf-8")
    # 合并不改 state，禁 import lifecycle（扫 import 行，docstring 提及不算）
    assert not re.search(r"^\s*(from|import)\s+[^\n]*lifecycle", merge_src, re.M)
    assert "from memserve.memory import lifecycle" in adj_src  # 裁决必经 lifecycle
    assert not re.search(r"^\s*(from|import)\s+[^\n]*retrieval", router_src, re.M)  # 解耦约束 2