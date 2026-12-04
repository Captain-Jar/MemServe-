"""Store 可重入事务单测（T2.7 裁决 A：SAVEPOINT 嵌套，database_rules §6.7 单事务组合）。"""

from __future__ import annotations

import pytest

from memserve.memory import lifecycle
from memserve.runtime.repositories import MemoryRepo, TaskRepo, new_ulid


def _insert_meta(conn, key):
    conn.execute("INSERT INTO schema_meta (meta_key, meta_value) VALUES (?, '1')", (key,))


def _keys(store):
    return {r["meta_key"] for r in store.connection().execute("SELECT meta_key FROM schema_meta")}


def test_nested_commit_persists_both(store):
    with store.transaction() as conn:
        _insert_meta(conn, "outer")
        with store.transaction() as conn2:
            _insert_meta(conn2, "inner")
    assert {"outer", "inner"} <= _keys(store)


def test_inner_rollback_outer_still_commits(store):
    with store.transaction() as conn:
        _insert_meta(conn, "outer")
        with pytest.raises(RuntimeError):
            with store.transaction() as conn2:
                _insert_meta(conn2, "inner")
                raise RuntimeError("内层失败")
        _insert_meta(conn, "outer2")  # 外层继续
    keys = _keys(store)
    assert {"outer", "outer2"} <= keys
    assert "inner" not in keys  # 只回滚内层


def test_outer_rollback_rolls_back_inner(store):
    with pytest.raises(RuntimeError):
        with store.transaction() as conn:
            _insert_meta(conn, "outer")
            with store.transaction() as conn2:
                _insert_meta(conn2, "inner")
            raise RuntimeError("外层失败")
    assert _keys(store) == set()  # 整体回滚（含内层已 RELEASE 的写入）


def test_nested_primitives_atomic(store, clock):
    # M17/lifecycle 原语在外层事务内组合：中途失败整体回滚（裁决/合并的原子性基础）
    tid = new_ulid(clock)
    TaskRepo(store).insert_task(task_id=tid, namespace="ns", user_id="u", agent_id="a",
                                content_hash="0" * 64, created_at=clock.now_ms())
    mid = new_ulid(clock)
    with pytest.raises(RuntimeError):
        with store.transaction():
            MemoryRepo(store).insert_memory(
                memory_id=mid, memory_type="project_context", content="原子性样本",
                importance=0.5, source_ref={"session_id": tid, "message_locator": "msg[0]",
                                            "snippet": None, "resolvable": True, "expired_at": None},
                source_task_id=tid, created_at=clock.now_ms(), last_seen_at=clock.now_ms(),
                namespace="ns", user_id="u", agent_id="a",
            )
            lifecycle.transition(store, clock, mid, "superseded")
            raise RuntimeError("组合中途失败")
    assert MemoryRepo(store).get_memory("ns", "u", "a", mid) is None  # 新记忆回滚
    assert store.connection().execute("SELECT count(*) FROM memories_fts").fetchone()[0] == 0  # FTS 同回滚