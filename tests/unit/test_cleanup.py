"""M14 清理与保留单测（T3.5）：AC-009-1~6、AC-024-1/2/3/5/6 各至少一个测试 + 反例。

口径：
- 时间推进一律 FakeClock（D7），不真实等待（循环活性测试的短暂 sleep 是线程节拍验证，
  非业务时间，见 test_cleanup_loop_periodic_execution 注释）；
- 状态流转断言经 lifecycle（解耦约束 3）；物理删除级联断言三处随删 / 两处不连带；
- forget_enabled=False → 路径 1~4 禁用、路径 5 照常（2026-12-04 用户裁决）。
"""

from __future__ import annotations

import itertools
import logging
import re
import time
from pathlib import Path

import numpy as np
import pytest

from memserve.adapters.context import AccessContext
from memserve.ingest.queue import TaskQueue
from memserve.llm.errors import ErrorType
from memserve.llm.gateway import build_gateway
from memserve.memory import lifecycle
from memserve.memory import cleanup as cleanup_module
from memserve.memory.cleanup import CleanupLoop, CleanupService
from memserve.retrieval.search import SearchService
from memserve.runtime.config import Config
from memserve.runtime.repositories import ConflictRepo, MemoryRepo, TaskRepo, new_ulid
from memserve.runtime.vectors import VectorIndex

D = 86_400_000
NS, USER, AGENT = "ns", "u", "a"


@pytest.fixture
def ccfg() -> Config:
    return Config(namespaces={"declared": ["ns", "ns2"]})


@pytest.fixture
def svc(store, ccfg, clock) -> CleanupService:
    return CleanupService(store, ccfg, clock)


@pytest.fixture
def queue(store, ccfg) -> TaskQueue:
    return TaskQueue(store, ccfg)


@pytest.fixture
def seed(store, clock):
    counter = itertools.count()

    def _seed(content="内容", *, importance=0.5, mtype="project_context", ns=NS,
              user=USER, agent=AGENT, last_seen_at=None, created_at=None):
        n = next(counter)
        tid = new_ulid(clock)
        TaskRepo(store).insert_task(
            task_id=tid, namespace=ns, user_id=user, agent_id=agent,
            content_hash=f"{n:064d}", created_at=clock.now_ms(),
            messages=[{"role": "user", "text": content}])
        mid = new_ulid(clock)
        MemoryRepo(store).insert_memory(
            memory_id=mid, memory_type=mtype, content=content, importance=importance,
            source_ref={"session_id": tid, "message_locator": "msg[0]", "snippet": content,
                        "resolvable": True, "expired_at": None},
            source_task_id=tid,
            created_at=clock.now_ms() if created_at is None else created_at,
            last_seen_at=clock.now_ms() if last_seen_at is None else last_seen_at,
            namespace=ns, user_id=user, agent_id=agent)
        return mid, tid

    return _seed


def _state(store, mid):
    row = store.connection().execute(
        "SELECT state FROM memories WHERE memory_id = ?", (mid,)).fetchone()
    return row["state"] if row else None


def _messages(store, tid):
    row = store.connection().execute(
        "SELECT messages FROM tasks WHERE task_id = ?", (tid,)).fetchone()
    return row["messages"] if row else None


def _run_extracted(store, queue, clock, tid):
    """置 running 后经 M04 complete → extracted（retain_until = now + 90d 由 M04 写入）。

    测试捷径：直接置 running 避开 claim_due 的 FIFO（多用例场景会领到别的任务）；
    被测的 retain_until 写入路径仍是 M04 终态真实实现。
    """
    now = clock.now_ms()
    TaskRepo(store).update_task(tid, {"status": "running"})
    queue.complete(tid, now)


def _run_failed(store, queue, clock, tid):
    """置 running 后经 M04 report_failure（不可重试）→ failed（retain_until = now + 7d）。"""
    now = clock.now_ms()
    TaskRepo(store).update_task(tid, {"status": "running"})
    queue.report_failure(tid, ErrorType.CONTENT_VIOLATION, now)


# ---------- AC-009-1：低分归档（00-需求文档.md:232） ----------


def test_ac009_1_low_score_archived_in_one_cycle(svc, seed, store):
    mid, _ = seed("低分", importance=0.14)  # freshness=1 → 遗忘分 0.14 < 0.15
    counts = svc.run_once()
    assert counts["archived"] == 1
    assert _state(store, mid) == "archived"  # 1 个周期内（AC-009-1）


def test_ac009_1_boundary_015_not_archived(svc, seed, store):
    """边界：0.14 归档、0.15 不归档（「低于阈值」= 严格 <，任务 §四）。"""
    at, _ = seed("恰阈值", importance=0.15)
    below, _ = seed("阈值下", importance=0.149)
    counts = svc.run_once()
    assert counts["archived"] == 1
    assert _state(store, at) == "active"
    assert _state(store, below) == "archived"


def test_low_score_freshness_uses_last_seen_at(svc, seed, clock, store):
    """遗忘分的新鲜度按 last_seen_at（T3.3 返工口径）：imp 0.2 新建不归档，90d 前归档。"""
    fresh, _ = seed("新", importance=0.2)
    old, _ = seed("旧", importance=0.2, last_seen_at=clock.now_ms() - 90 * D)  # f=0.5 → 0.1
    counts = svc.run_once()
    assert counts["archived"] == 1
    assert _state(store, fresh) == "active"
    assert _state(store, old) == "archived"


# ---------- AC-009-5：identity 豁免低分归档（00-需求文档.md:236） ----------


def test_ac009_5_identity_exempt_90d(svc, seed, clock, store):
    ident, _ = seed("身份低分", importance=0.1, mtype="preference_identity")
    proj, _ = seed("背景同分", importance=0.1)
    clock.advance(90 * D)
    counts = svc.run_once()
    assert _state(store, ident) == "active"   # 放置 90 天被低分归档数 = 0
    assert _state(store, proj) == "archived"  # 对照：同分背景被归档
    assert counts["archived"] == 1


# ---------- AC-009-2：archived 30d（00-需求文档.md:233） ----------


def test_ac009_2_archived_day29_zero_day31_purged(svc, seed, clock, store):
    mid, _ = seed("将归档")
    lifecycle.transition(store, clock, mid, "archived")
    clock.advance(29 * D)
    assert svc.run_once()["purged_archived"] == 0   # 第 29 天删除数 = 0
    assert _state(store, mid) == "archived"
    clock.advance(2 * D)                            # 第 31 天
    assert svc.run_once()["purged_archived"] == 1   # 删除率 100%
    assert _state(store, mid) is None


def test_archived_day30_exact_purged(svc, seed, clock, store):
    """>= 边界：恰好第 30 天期满即删（任务 §一.3）。"""
    mid, _ = seed("恰期满")
    lifecycle.transition(store, clock, mid, "archived")
    clock.advance(30 * D)
    assert svc.run_once()["purged_archived"] == 1


def test_archived_timer_from_state_changed_not_created(svc, seed, clock, store):
    """计时起点 state_changed_at：创建很早但刚归档的记忆不得被删。"""
    mid, _ = seed("老记忆新归档", created_at=clock.now_ms() - 200 * D)
    lifecycle.transition(store, clock, mid, "archived")  # state_changed_at = now
    clock.advance(29 * D)
    assert svc.run_once()["purged_archived"] == 0


# ---------- AC-009-3：deleted 7d（00-需求文档.md:234） ----------


def test_ac009_3_deleted_day6_zero_day8_purged(svc, seed, clock, store):
    mid, _ = seed("将软删")
    lifecycle.delete(store, clock, mid)
    clock.advance(6 * D)
    assert svc.run_once()["purged_deleted"] == 0
    assert _state(store, mid) == "deleted"
    clock.advance(2 * D)
    assert svc.run_once()["purged_deleted"] == 1
    assert _state(store, mid) is None


def test_ac009_3_deleted_invisible_to_search_immediately(store, clock, seed):
    """AC-009-3 另一半：软删后默认检索出现数立即 = 0（M12 默认仅 active，T3.3 已实现）。"""
    cfg = Config(internal={"mock": True}, embedding={"dim": 4},
                 namespaces={"declared": ["ns", "ns2"]})
    gw = build_gateway(cfg, clock, store)
    idx = VectorIndex(store, expected_dim=4)
    search = SearchService(store, cfg, clock, gw, idx)
    mid, _ = seed("查询词目标")
    gw.provider.set_vector("查询词", np.array([1.0, 0, 0, 0], dtype="<f4"))
    ctx = AccessContext(role="caller", namespace=NS, user_id=USER,
                        can_filter_state=False, key_fingerprint="0" * 16)
    assert len(search.search(ctx, query="查询词", agent_id=AGENT)["results"]) == 1
    lifecycle.delete(store, clock, mid)
    assert len(search.search(ctx, query="查询词", agent_id=AGENT)["results"]) == 0


# ---------- AC-009-6：容量淘汰（00-需求文档.md:237，R1） ----------


def test_ac009_6_capacity_10001_evicts_exactly_lowest(svc, seed, store):
    """默认 capacity_max=10000：注入 10001 条 → 恰淘汰 1 条，且为遗忘分最低者。

    最低分构造为 importance=0 的 preference_identity（分 0）——同时验证 R1「identity
    不豁免容量淘汰」（03:275）。其余 10000 条 imp 0.5（分 0.5）。
    """
    lowest, _ = seed("最低分身份", importance=0.0, mtype="preference_identity")
    for i in range(10000):
        seed(f"容量填充{i:05d}", importance=0.5)
    counts = svc.run_once()
    assert counts["evicted"] == 1
    assert _state(store, lowest) == "archived"  # 被淘汰的是遗忘分最低的（且为 identity）
    n = store.connection().execute(
        "SELECT count(*) AS n FROM memories WHERE namespace = ? AND state = 'active'", (NS,)
    ).fetchone()["n"]
    assert n == 10000  # active ≤ 上限


def test_capacity_eviction_order_ascending(store, clock, seed):
    cfg = Config(namespaces={"declared": ["ns", "ns2"]}, cleanup={"capacity_max": 3})
    svc = CleanupService(store, cfg, clock)
    mids = [seed(f"分数{i}", importance=imp)[0]
            for i, imp in enumerate((0.6, 0.5, 0.4, 0.3, 0.2))]  # 均 ≥0.15，不触发低分路径
    counts = svc.run_once()
    assert counts["evicted"] == 2  # 5 → 3，淘汰 2
    assert _state(store, mids[4]) == "archived"  # 0.2 先淘汰
    assert _state(store, mids[3]) == "archived"  # 0.3 次之
    assert all(_state(store, m) == "active" for m in mids[:3])  # 高分保留


def test_capacity_per_namespace(store, clock, seed):
    cfg = Config(namespaces={"declared": ["ns", "ns2"]}, cleanup={"capacity_max": 2})
    svc = CleanupService(store, cfg, clock)
    ns_mids = [seed(f"ns{i}", importance=0.5 + i * 0.1)[0] for i in range(3)]
    ns2_mids = [seed(f"ns2{i}", ns="ns2", importance=0.5)[0] for i in range(2)]
    counts = svc.run_once()
    assert counts["evicted"] == 1  # 只淘汰超限的 ns
    assert _state(store, ns_mids[0]) == "archived"  # ns 内最低分
    assert all(_state(store, m) == "active" for m in ns2_mids)  # ns2 未超限不动


def test_capacity_identity_not_exempt_small(store, clock, seed):
    """R1 反例对照：低分归档豁免 identity，但容量淘汰不豁免。"""
    cfg = Config(namespaces={"declared": ["ns", "ns2"]}, cleanup={"capacity_max": 1})
    svc = CleanupService(store, cfg, clock)
    ident, _ = seed("低分身份", importance=0.1, mtype="preference_identity")
    proj, _ = seed("高分背景", importance=0.9)
    svc.run_once()
    assert _state(store, ident) == "archived"  # 容量淘汰不豁免
    assert _state(store, proj) == "active"


# ---------- AC-024-1/2：原文保留期（00-需求文档.md:322-323） ----------


def test_ac024_1_extracted_89d_intact_91d_cleaned(svc, seed, queue, clock, store):
    mid, tid = seed("extracted 原文")
    _run_extracted(store, queue, clock, tid)  # retain_until = now + 90d（M04 写入）
    clock.advance(89 * D)
    assert svc.run_once()["messages_cleaned"] == 0
    assert _messages(store, tid) is not None
    clock.advance(2 * D)
    assert svc.run_once()["messages_cleaned"] == 1
    assert _messages(store, tid) is None  # 期满物理删除率 100%


def test_ac024_2_failed_6d_intact_8d_cleaned(svc, seed, queue, clock, store):
    mid, tid = seed("failed 原文")
    _run_failed(store, queue, clock, tid)  # retain_until = now + 7d
    clock.advance(6 * D)
    assert svc.run_once()["messages_cleaned"] == 0  # 保留期内不清理（可重跑）
    assert _messages(store, tid) is not None
    clock.advance(2 * D)
    assert svc.run_once()["messages_cleaned"] == 1
    assert _messages(store, tid) is None


def test_retention_configurable(store, clock, seed, queue):
    cfg = Config(namespaces={"declared": ["ns", "ns2"]}, queue={"extracted_retention_days": 10})
    svc = CleanupService(store, cfg, clock)
    q = TaskQueue(store, cfg)
    _, tid = seed("可配保留期")
    now = clock.now_ms()
    q.claim_due(now)
    q.complete(tid, now)
    clock.advance(11 * D)
    assert svc.run_once()["messages_cleaned"] == 1  # 按配置 10d 而非写死 90d


# ---------- AC-024-3：source_ref 引用信息保留（00-需求文档.md:324） ----------


def test_ac024_3_source_ref_reference_preserved(svc, seed, queue, clock, store):
    mid, tid = seed("引用保留验证", importance=0.5)
    _run_extracted(store, queue, clock, tid)
    before = MemoryRepo(store).get_memory(NS, USER, AGENT, mid)["source_ref"]
    clock.advance(91 * D)
    now = clock.now_ms()
    svc.run_once()
    after = MemoryRepo(store).get_memory(NS, USER, AGENT, mid)["source_ref"]
    assert after["session_id"] == before["session_id"]          # 会话 ID 保留
    assert after["message_locator"] == before["message_locator"]  # 消息定位保留
    assert after["snippet"] == before["snippet"]                # 其余字段不动（任务 §一.5）
    assert after["resolvable"] is False
    assert after["expired_at"] == now


# ---------- AC-024-5：重跑后保留期重算（00-需求文档.md:326） ----------


def test_ac024_5_rerun_recalculates_90d(svc, seed, queue, clock, store):
    _, tid = seed("重跑延长")
    t0 = clock.now_ms()
    _run_failed(store, queue, clock, tid)  # retain_until = t0 + 7d
    clock.advance(1 * D)
    queue.requeue(tid)            # failed → pending，retain_until 置 NULL（M04）
    t1 = clock.now_ms()
    queue.claim_due(t1)
    queue.complete(tid, t1)       # retain_until = t1 + 90d（重算）
    row = store.connection().execute(
        "SELECT retain_until FROM tasks WHERE task_id = ?", (tid,)).fetchone()
    assert row["retain_until"] == t1 + 90 * D
    clock.advance(8 * D)          # 越过旧 failed 期限（t0+7d），未到新期限
    assert svc.run_once()["messages_cleaned"] == 0  # 不因沿用 7d 提前删除
    assert _messages(store, tid) is not None


# ---------- AC-024-6：任务记录永久保留（00-需求文档.md:327） ----------


def test_ac024_6_task_record_remains_resolvable(svc, seed, queue, clock, store):
    mid, tid = seed("任务永存")
    _run_extracted(store, queue, clock, tid)
    clock.advance(91 * D)
    svc.run_once()
    task = TaskRepo(store).get_task_admin(NS, tid)
    assert task is not None and task["status"] == "extracted"  # 任务记录保留率 100%
    mem = MemoryRepo(store).get_memory(NS, USER, AGENT, mid)
    assert mem["source_task_id"] == tid  # 悬空 source_task_id 数 = 0
    assert task["messages"] is None and mem["source_ref"]["resolvable"] is False


# ---------- 幂等与计数（任务 §二） ----------


def test_idempotent_second_run_all_zero(svc, seed, queue, clock, store):
    low, _ = seed("低分", importance=0.1)
    arc, _ = seed("过期归档")
    lifecycle.transition(store, clock, arc, "archived")
    dele, _ = seed("过期软删")
    lifecycle.delete(store, clock, dele)
    _, tid = seed("过期原文")
    _run_extracted(store, queue, clock, tid)
    clock.advance(91 * D)
    first = svc.run_once()
    assert first["archived"] >= 1 and first["purged_archived"] == 1 \
        and first["purged_deleted"] == 1 and first["messages_cleaned"] == 1

    def snapshot():
        mems = store.connection().execute(
            "SELECT memory_id, state, source_ref FROM memories ORDER BY memory_id").fetchall()
        tasks = store.connection().execute(
            "SELECT task_id, messages, retain_until FROM tasks ORDER BY task_id").fetchall()
        return [tuple(r) for r in mems], [tuple(r) for r in tasks]

    snap1 = snapshot()
    second = svc.run_once()
    assert second == {"archived": 0, "evicted": 0, "purged_archived": 0,
                      "purged_deleted": 0, "messages_cleaned": 0}
    assert snapshot() == snap1  # 库内状态与第 1 次后完全一致


def test_count_log_written(svc, seed, caplog):
    seed("计数日志", importance=0.1)
    with caplog.at_level(logging.INFO, logger="memserve.cleanup"):
        svc.run_once()
    rec = next(r for r in caplog.records if r.getMessage() == "清理周期完成")
    fields = rec.fields
    for key in ("archived", "evicted", "purged_archived", "purged_deleted", "messages_cleaned"):
        assert key in fields
    assert fields["archived"] == 1


# ---------- 级联边界（03 §3.2，任务 §三） ----------


def test_cascade_vectors_fts_deleted_tasks_conflicts_remain(store, clock, seed):
    idx = VectorIndex(store, expected_dim=4)
    cfg = Config(namespaces={"declared": ["ns", "ns2"]})
    svc = CleanupService(store, cfg, clock, idx)
    mid, tid = seed("级联验证")
    idx.upsert(mid, np.array([1.0, 0, 0, 0], dtype="<f4"))
    other, _ = seed("冲突对端")
    ConflictRepo(store).insert_conflict_record(
        record_id=new_ulid(clock), new_memory_id=other, old_memory_id=mid,
        basis_source_ref={"session_id": tid, "message_locator": "msg[0]", "snippet": None,
                          "resolvable": True, "expired_at": None},
        decided_at=clock.now_ms())
    lifecycle.transition(store, clock, mid, "archived")
    clock.advance(31 * D)
    assert svc.run_once()["purged_archived"] == 1
    conn = store.connection()
    assert conn.execute("SELECT 1 FROM memories WHERE memory_id = ?", (mid,)).fetchone() is None
    assert conn.execute("SELECT 1 FROM memory_vectors WHERE memory_id = ?", (mid,)).fetchone() is None
    assert conn.execute("SELECT 1 FROM memories_fts WHERE rowid = "
                        "(SELECT id FROM memories WHERE memory_id = ?)", (mid,)).fetchone() is None
    assert len(idx) == 0  # 矩阵增量同步：唯一向量行已随物理删除移除
    # 不连带：tasks / conflict_records 仍在（冲突链悬空引用为历史记录，允许保留）
    assert conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (tid,)).fetchone() is not None
    assert conn.execute("SELECT 1 FROM conflict_records WHERE old_memory_id = ?",
                        (mid,)).fetchone() is not None


# ---------- forget_enabled 开关（2026-12-04 裁决：停 1~4，路径 5 照常） ----------


def test_forget_off_disables_paths_1_to_4_not_5(store, clock, seed, queue):
    cfg = Config(namespaces={"declared": ["ns", "ns2"]},
                 internal={"forget_enabled": False}, cleanup={"capacity_max": 1})
    svc = CleanupService(store, cfg, clock)
    low, _ = seed("低分不归档", importance=0.1)
    arc, _ = seed("期满不删")
    lifecycle.transition(store, clock, arc, "archived")
    dele, _ = seed("软删期满不删")
    lifecycle.delete(store, clock, dele)
    _, tid = seed("原文照常清理")
    _run_extracted(store, queue, clock, tid)
    clock.advance(91 * D)
    counts = svc.run_once()
    assert counts["archived"] == 0 and counts["evicted"] == 0
    assert counts["purged_archived"] == 0 and counts["purged_deleted"] == 0
    assert _state(store, low) == "active" and _state(store, arc) == "archived" \
        and _state(store, dele) == "deleted"
    assert counts["messages_cleaned"] == 1  # 路径 5 不受遗忘开关影响
    assert _messages(store, tid) is None


# ---------- 调度循环（AC-009-4）与静态边界 ----------


def test_cleanup_loop_start_stop_idempotent(svc, ccfg):
    loop = CleanupLoop(svc, ccfg)
    loop.start()
    loop.start()  # 幂等
    loop.stop(timeout=2)
    assert loop._thread is None


def test_cleanup_loop_interval_from_config(svc, ccfg):
    assert CleanupLoop(svc, ccfg)._interval_seconds == 24 * 3600  # 默认 24h（#15）
    cfg = Config(cleanup={"interval_hours": 1})
    assert CleanupLoop(svc, cfg)._interval_seconds == 3600  # 可配


def test_cleanup_loop_periodic_execution(svc, store, monkeypatch):
    """AC-009-4 活性：短周期下循环连续执行 ≥2 轮。

    T3.8 修复 flaky：验证的是「线程活性」（会不会执行），不是「在精确时刻执行」——
    改为条件等待（deadline 5s），不用固定 sleep（原 1.6s 固定 sleep 对 1.44s 期望
    仅 0.16s 余量，全量跑偶发失败）。业务时间语义已全部由 FakeClock 覆盖。
    """
    cfg = Config(cleanup={"interval_hours": 0.0002})  # ≈0.72s
    calls = {"n": 0}
    real_run_once = svc.run_once

    def counting():
        calls["n"] += 1
        return real_run_once()

    monkeypatch.setattr(svc, "run_once", counting)
    loop = CleanupLoop(svc, cfg)
    loop.start()
    deadline = time.monotonic() + 5.0
    while calls["n"] < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    loop.stop(timeout=2)
    assert calls["n"] >= 2, f"清理循环未达 2 轮，实际 {calls['n']}"


def test_cleanup_no_direct_state_writes_static():
    """静态断言：cleanup.py 不直接写 state / 不拼 DELETE（流转经 lifecycle，物理删经 purge）。"""
    src = Path(cleanup_module.__file__).read_text(encoding="utf-8")
    for forbidden in (r"UPDATE\s+memories", r"UPDATE\s+tasks", r"DELETE\s+FROM",
                      r"delete_memory_physical\("):
        assert not re.search(forbidden, src), f"cleanup.py 含直接写操作：{forbidden}"
    assert "lifecycle.transition(" in src and "lifecycle.purge(" in src
    assert "forget_score(" in src  # 公式经 M11，不重算


def test_purge_expired_invalid_state_rejected(svc, clock):
    with pytest.raises(ValueError, match="archived/deleted"):
        svc.purge_expired("active", 30, clock.now_ms())


def test_superseded_and_active_never_purged(svc, seed, clock, store):
    """反例：物理清理仅 archived/deleted（矩阵「不适用」行）；superseded/active 再老也不删。"""
    sup, _ = seed("被替换", created_at=clock.now_ms() - 200 * D)
    lifecycle.transition(store, clock, sup, "superseded")
    act, _ = seed("活跃老记忆", created_at=clock.now_ms() - 200 * D)
    clock.advance(1 * D)
    counts = svc.run_once()
    assert counts["purged_archived"] == 0 and counts["purged_deleted"] == 0
    assert _state(store, sup) == "superseded" and _state(store, act) == "active"