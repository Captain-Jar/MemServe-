"""M17 存储层单测（T1.4）：对齐 01-功能模块梳理.md §9.2 项 1/2/6/7。

项 1 作用域强制逐维（namespace/user/agent 各一条 + 缺失拒绝）；
项 2 实体 CRUD 写入-读取一致性（记忆/任务/冲突链/幂等各一组）；
项 6 重启持久性；项 7 存储直连读取面（G7/G12）。
另附：引擎参数（03 §10.3）、每线程连接、事务回滚、引用校验、FTS 同事务双写、
物理删除级联边界（03 §3.2）、ULID 生成。
项 3/4/5（向量 top-N / 关键词与片段匹配 / 物理删除边界全集）归 T1.5 与后续任务。
"""

import json
import sqlite3
import threading

import pytest

from memserve.runtime.clock import FakeClock
from memserve.runtime.repositories import (
    ConflictRepo,
    IdempotencyRepo,
    MemoryRepo,
    ScopeError,
    TaskRepo,
    new_ulid,
)
from memserve.runtime.store import Store

SCOPE = {"namespace": "ns", "user_id": "u", "agent_id": "a"}
SOURCE_REF = {
    "session_id": None,  #  helper 填充为 task_id
    "message_locator": "msg[0]",
    "snippet": "你好",
    "resolvable": True,
    "expired_at": None,
}


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "data" / "memserve.db")
    yield s
    s.close()


@pytest.fixture()
def clock():
    return FakeClock(start_ms=1_700_000_000_000)


@pytest.fixture()
def mem_repo(store):
    return MemoryRepo(store)


@pytest.fixture()
def task_repo(store):
    return TaskRepo(store)


@pytest.fixture()
def conflict_repo(store):
    return ConflictRepo(store)


@pytest.fixture()
def idem_repo(store):
    return IdempotencyRepo(store)


def _make_task(task_repo, clock, **over):
    tid = new_ulid(clock)
    params = dict(
        task_id=tid, content_hash="0" * 64, created_at=clock.now_ms(),
        messages=[{"role": "user", "text": "你好"}], **SCOPE,
    )
    params.update(over)
    task_repo.insert_task(**params)
    return tid


def _make_memory(mem_repo, task_repo, clock, **over):
    tid = over.pop("source_task_id", None) or _make_task(task_repo, clock)
    mid = new_ulid(clock)
    ref = dict(SOURCE_REF, session_id=tid)
    params = dict(
        memory_id=mid, memory_type="project_context", content="MemServe 关键词测试内容",
        importance=0.8, source_ref=ref, source_task_id=tid,
        created_at=clock.now_ms(), last_seen_at=clock.now_ms(), **SCOPE,
    )
    params.update(over)
    mem_repo.insert_memory(**params)
    return mid


# ---------- 引擎参数与迁移（03 §10.3） ----------


def test_wal_and_engine_pragmas(store):
    conn = store.connection()
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 0


def test_migrations_applied_and_reopen_idempotent(tmp_path):
    path = tmp_path / "m.db"
    s1 = Store(path)
    assert s1.connection().execute("PRAGMA user_version").fetchone()[0] == 1
    s1.close()
    s2 = Store(path)  # 再次应用迁移幂等，不报错
    assert s2.connection().execute("PRAGMA user_version").fetchone()[0] == 1
    s2.close()


def test_memory_db_path_rejected():
    with pytest.raises(ValueError):
        Store(":memory:")


# ---------- 项 1：作用域强制逐维 ----------


def test_cross_namespace_invisible(mem_repo, task_repo, clock):
    mid = _make_memory(mem_repo, task_repo, clock)
    assert mem_repo.get_memory("other-ns", "u", "a", mid) is None
    assert mem_repo.list_memories("other-ns", "u", "a") == []


def test_cross_user_invisible(mem_repo, task_repo, clock):
    mid = _make_memory(mem_repo, task_repo, clock)
    assert mem_repo.get_memory("ns", "other-user", "a", mid) is None
    assert mem_repo.list_memories("ns", "other-user", "a") == []


def test_cross_agent_invisible(mem_repo, task_repo, clock):
    mid = _make_memory(mem_repo, task_repo, clock)
    assert mem_repo.get_memory("ns", "u", "other-agent", mid) is None
    assert mem_repo.list_memories("ns", "u", "other-agent") == []


def test_missing_scope_rejected(mem_repo, task_repo, idem_repo, clock):
    mid = _make_memory(mem_repo, task_repo, clock)
    tid = _make_task(task_repo, clock)
    # 缺失任一维度 → 拒绝，不得退化为全库查询
    with pytest.raises(ScopeError):
        mem_repo.get_memory(None, "u", "a", mid)
    with pytest.raises(ScopeError):
        mem_repo.get_memory("ns", "", "a", mid)
    with pytest.raises(ScopeError):
        mem_repo.list_memories("ns", "u", None)
    with pytest.raises(ScopeError):
        task_repo.get_task("ns", "u", "", tid)
    with pytest.raises(ScopeError):
        idem_repo.get_idempotency_record("ns", None, "a", "k")
    with pytest.raises(ScopeError):
        task_repo.get_task_admin("", tid)


def test_task_admin_cross_namespace_zero(task_repo, clock):
    tid = _make_task(task_repo, clock)
    assert task_repo.get_task_admin("other-ns", tid) is None  # AC-026-3
    assert task_repo.get_task_admin("ns", tid)["task_id"] == tid


# ---------- 项 2：实体 CRUD 写入-读取一致性 ----------


def test_memory_crud_roundtrip(mem_repo, task_repo, clock):
    tid = _make_task(task_repo, clock)
    mid = new_ulid(clock)
    ref = dict(SOURCE_REF, session_id=tid)
    conflict = {"supersedes": None, "superseded_by": None}
    mem_repo.insert_memory(
        memory_id=mid, memory_type="preference_identity", content="用户偏好中文内容",
        importance=0.9, source_ref=ref, source_task_id=tid,
        created_at=clock.now_ms(), last_seen_at=clock.now_ms(),
        content_history=["旧内容一", "旧内容二"], tags=["偏好", "中文"],
        conflict_ref=conflict, **SCOPE,
    )
    got = mem_repo.get_memory(**SCOPE, memory_id=mid)
    assert got["memory_id"] == mid
    assert got["type"] == "preference_identity"
    assert got["content"] == "用户偏好中文内容"
    assert got["content_history"] == ["旧内容一", "旧内容二"]
    assert got["tags"] == ["偏好", "中文"]
    assert got["importance"] == 0.9
    assert got["state"] == "active"
    assert got["source_ref"] == ref
    assert got["source_task_id"] == tid
    assert got["conflict_ref"] == conflict
    assert got["created_at"] == clock.now_ms()
    assert "id" not in got  # 内部自增主键不对外返回


def test_memory_update_roundtrip_and_fts(mem_repo, task_repo, clock, store):
    mid = _make_memory(mem_repo, task_repo, clock)
    ok = mem_repo.update_memory(**SCOPE, memory_id=mid, updates={
        "content": "更新后的全新内容片段", "importance": 0.5,
        "tags": ["新标签"], "last_seen_at": clock.now_ms() + 1000,
    })
    assert ok is True
    got = mem_repo.get_memory(**SCOPE, memory_id=mid)
    assert got["content"] == "更新后的全新内容片段"
    assert got["importance"] == 0.5
    assert got["tags"] == ["新标签"]
    # FTS 同事务双写：新内容可命中，旧内容不再命中
    conn = store.connection()
    assert conn.execute(
        "SELECT count(*) FROM memories_fts WHERE memories_fts MATCH ?", ("全新内容",)
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT count(*) FROM memories_fts WHERE memories_fts MATCH ?", ("关键词测试",)
    ).fetchone()[0] == 0
    # 不存在 / 非法列
    assert mem_repo.update_memory(**SCOPE, memory_id="0" * 26, updates={"content": "x"}) is False
    with pytest.raises(ValueError):
        mem_repo.update_memory(**SCOPE, memory_id=mid, updates={"namespace": "hack"})


def test_task_crud_roundtrip(task_repo, clock):
    tid = _make_task(task_repo, clock)
    got = task_repo.get_task(**SCOPE, task_id=tid)
    assert got["task_id"] == tid
    assert got["status"] == "pending"
    assert got["messages"] == [{"role": "user", "text": "你好"}]
    assert got["retry_count"] == 0
    assert task_repo.update_task(tid, {
        "status": "running", "lease_expires_at": clock.now_ms() + 300_000,
    }) is True
    got = task_repo.get_task(**SCOPE, task_id=tid)
    assert got["status"] == "running"
    assert got["lease_expires_at"] == clock.now_ms() + 300_000
    # 原文期满清理形态：messages 置 NULL，任务记录保留
    assert task_repo.update_task(tid, {"messages": None, "status": "extracted"}) is True
    got = task_repo.get_task(**SCOPE, task_id=tid)
    assert got["messages"] is None
    assert got["status"] == "extracted"
    with pytest.raises(ValueError):
        task_repo.update_task(tid, {"task_id": "hack"})


def test_conflict_crud_roundtrip(mem_repo, task_repo, conflict_repo, clock):
    old = _make_memory(mem_repo, task_repo, clock)
    new = _make_memory(mem_repo, task_repo, clock)
    rid = new_ulid(clock)
    basis = dict(SOURCE_REF, session_id=new)
    conflict_repo.insert_conflict_record(
        record_id=rid, new_memory_id=new, old_memory_id=old,
        basis_source_ref=basis, decided_at=clock.now_ms(),
    )
    for mid in (old, new):  # 双向遍历
        records = conflict_repo.list_conflicts_for_memory(mid)
        assert len(records) == 1
        assert records[0]["record_id"] == rid
        assert records[0]["basis_source_ref"] == basis


def test_idempotency_crud_roundtrip(task_repo, idem_repo, clock):
    tid = _make_task(task_repo, clock)
    idem_repo.insert_idempotency_record(
        **SCOPE, idempotency_key="k1", task_id=tid,
        created_at=clock.now_ms(), expires_at=clock.now_ms() + 7 * 86_400_000,
    )
    got = idem_repo.get_idempotency_record(**SCOPE, idempotency_key="k1")
    assert got["task_id"] == tid
    assert got["expires_at"] == clock.now_ms() + 7 * 86_400_000
    # 跨作用域同 key 互不冲突（Q1：UNIQUE 四列组合）
    tid2 = _make_task(task_repo, clock, user_id="u2")
    idem_repo.insert_idempotency_record(
        namespace="ns", user_id="u2", agent_id="a", idempotency_key="k1", task_id=tid2,
        created_at=clock.now_ms(), expires_at=clock.now_ms() + 1,
    )
    assert idem_repo.get_idempotency_record("ns", "u2", "a", "k1")["task_id"] == tid2
    assert idem_repo.get_idempotency_record(**SCOPE, idempotency_key="k1")["task_id"] == tid


# ---------- 引用校验与事务回滚 ----------


def test_memory_requires_existing_task(mem_repo, clock):
    with pytest.raises(ValueError, match="source_task_id 引用不存在"):
        mem_repo.insert_memory(
            memory_id=new_ulid(clock), memory_type="project_context", content="内容",
            importance=0.5, source_ref=SOURCE_REF, source_task_id="0" * 26,
            created_at=clock.now_ms(), last_seen_at=clock.now_ms(), **SCOPE,
        )


def test_conflict_requires_existing_memories(conflict_repo, clock):
    with pytest.raises(ValueError, match="冲突链引用记忆不存在"):
        conflict_repo.insert_conflict_record(
            record_id=new_ulid(clock), new_memory_id="0" * 26, old_memory_id="1" * 26,
            basis_source_ref=SOURCE_REF, decided_at=clock.now_ms(),
        )


def test_idempotency_requires_existing_task(idem_repo, clock):
    with pytest.raises(ValueError, match="幂等记录引用任务不存在"):
        idem_repo.insert_idempotency_record(
            **SCOPE, idempotency_key="k", task_id="0" * 26,
            created_at=clock.now_ms(), expires_at=clock.now_ms() + 1,
        )


def test_transaction_rollback_on_failure(store, clock):
    tid = new_ulid(clock)
    with pytest.raises(RuntimeError):
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO tasks (task_id, namespace, user_id, agent_id, content_hash, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (tid, "ns", "u", "a", "0" * 64, clock.now_ms()),
            )
            raise RuntimeError("模拟复合写入中途失败")
    # 整体回滚：任务不存在
    assert store.connection().execute(
        "SELECT task_id FROM tasks WHERE task_id = ?", (tid,)
    ).fetchone() is None


# ---------- 物理删除级联边界（03 §3.2） ----------


def test_physical_delete_cascade_boundary(mem_repo, task_repo, conflict_repo, clock, store):
    old = _make_memory(mem_repo, task_repo, clock)
    new = _make_memory(mem_repo, task_repo, clock)
    conflict_repo.insert_conflict_record(
        record_id=new_ulid(clock), new_memory_id=new, old_memory_id=old,
        basis_source_ref=SOURCE_REF, decided_at=clock.now_ms(),
    )
    conn = store.connection()
    conn.execute(
        "INSERT INTO memory_vectors (memory_id, embedding) VALUES (?, ?)",
        (old, b"\x00" * 8),
    )
    conn.commit()
    assert mem_repo.delete_memory_physical(old) is True
    assert mem_repo.get_memory(**SCOPE, memory_id=old) is None
    assert conn.execute(
        "SELECT memory_id FROM memory_vectors WHERE memory_id = ?", (old,)
    ).fetchone() is None
    assert conn.execute(
        "SELECT count(*) FROM memories_fts WHERE memories_fts MATCH ?", ("关键词测试",)
    ).fetchone()[0] == 1  # 只剩 new 一条
    # 不连带：任务与冲突链永久保留
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 2
    assert len(conflict_repo.list_conflicts_for_memory(old)) == 1
    assert mem_repo.delete_memory_physical(old) is False  # 幂等：已删返回 False


# ---------- 项 6：重启持久性 ----------


def test_restart_persistence(tmp_path, clock):
    path = tmp_path / "restart.db"
    s1 = Store(path)
    m1, t1, i1 = MemoryRepo(s1), TaskRepo(s1), IdempotencyRepo(s1)
    tid = _make_task(t1, clock)
    mid = _make_memory(m1, t1, clock, source_task_id=tid)
    i1.insert_idempotency_record(
        **SCOPE, idempotency_key="k", task_id=tid,
        created_at=clock.now_ms(), expires_at=clock.now_ms() + 1,
    )
    s1.close()  # 模拟进程退出
    s2 = Store(path)  # 模拟重启
    m2, t2, i2 = MemoryRepo(s2), TaskRepo(s2), IdempotencyRepo(s2)
    assert m2.get_memory(**SCOPE, memory_id=mid)["content"] == "MemServe 关键词测试内容"
    assert t2.get_task(**SCOPE, task_id=tid)["status"] == "pending"
    assert i2.get_idempotency_record(**SCOPE, idempotency_key="k")["task_id"] == tid
    s2.close()


# ---------- 项 7：存储直连读取面（G7/G12） ----------


def test_readonly_direct_read_surface(mem_repo, task_repo, clock, store):
    tid = _make_task(task_repo, clock)
    mid = _make_memory(
        mem_repo, task_repo, clock, source_task_id=tid,
        content_history=["历史内容"], tags=["直读"],
    )
    ro = store.readonly_connection()
    try:
        row = ro.execute(
            "SELECT content_history, last_seen_at, tags, source_task_id FROM memories WHERE memory_id = ?",
            (mid,),
        ).fetchone()
        assert json.loads(row["content_history"]) == ["历史内容"]
        assert json.loads(row["tags"]) == ["直读"]
        assert row["last_seen_at"] == clock.now_ms()
        assert row["source_task_id"] == tid
        # 只读面不可写
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("DELETE FROM memories WHERE memory_id = ?", (mid,))
    finally:
        ro.close()


# ---------- 每线程独立连接 ----------


def test_per_thread_connections(store, task_repo, clock):
    conns = []
    errors = []

    def worker(name):
        try:
            conns.append(store.connection())
            task_repo.insert_task(
                task_id=new_ulid(clock), content_hash="0" * 64,
                created_at=clock.now_ms(), namespace="ns", user_id=name, agent_id="a",
            )
        except Exception as e:  # noqa: BLE001 - 测试收集线程异常
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(f"u{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    main_conn = store.connection()
    assert conns[0] is not conns[1]
    assert conns[0] is not main_conn
    # 两线程写入均可读回（WAL 并发写）
    assert len(TaskRepo(store).list_tasks_admin("ns")) == 2


# ---------- ULID ----------


def test_ulid_format_and_uniqueness(clock):
    ids = {new_ulid(clock) for _ in range(1000)}
    assert len(ids) == 1000
    alphabet = set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")
    for ulid in ids:
        assert len(ulid) == 26
        assert set(ulid) <= alphabet


def test_ulid_time_ordered(clock):
    a = new_ulid(clock)
    clock.advance(1)
    b = new_ulid(clock)
    assert b > a  # 不同毫秒时间戳前缀字典序递增
