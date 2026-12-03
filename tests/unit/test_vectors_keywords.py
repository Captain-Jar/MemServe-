"""M17 向量与关键词原语单测（T1.5）：对齐 01-功能模块梳理.md §9.2 项 3/4/5。

项 3 向量 top-N：降序 / N 可配 / 原始余弦契约（2026-12-04 裁决保持 03 §5）/ 作用域强制；
项 4 关键词与片段匹配：MATCH >= 3 字符、< 3 字符 instr 兜底**双向断言**、forget 0/1/≥2；
项 5 物理删除：仅删指定记录。
另附：BLOB 往返逐位一致、维度校验指认 memory_id、增量更新不触发全量重建（计数器证据）。
"""

import numpy as np
import pytest

from memserve.runtime.clock import FakeClock
from memserve.runtime.repositories import MemoryRepo, ScopeError, TaskRepo, new_ulid
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex, load_vector

SCOPE = {"namespace": "ns", "user_id": "u", "agent_id": "a"}
DIM = 4


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "v.db")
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
def index(store):
    return VectorIndex(store, expected_dim=DIM)


def _make_memory(mem_repo, task_repo, clock, content="MemServe 框架选型讨论", **over):
    tid = new_ulid(clock)
    task_repo.insert_task(
        task_id=tid, content_hash="0" * 64, created_at=clock.now_ms(), **SCOPE
    )
    mid = new_ulid(clock)
    params = dict(
        memory_id=mid, memory_type="project_context", content=content,
        importance=0.8,
        source_ref={"session_id": tid, "message_locator": "msg[0]", "snippet": None,
                    "resolvable": True, "expired_at": None},
        source_task_id=tid, created_at=clock.now_ms(), last_seen_at=clock.now_ms(), **SCOPE,
    )
    params.update(over)
    mem_repo.insert_memory(**params)
    return mid


# ---------- 项 3：BLOB 往返 / 维度校验 / top-N ----------


def test_vector_blob_roundtrip_bitwise(index, store):
    mid = "0" * 26
    vec = np.array([0.1, -0.25, 3.14159, 1e-8], dtype="<f4")
    index.upsert(mid, vec)
    got = load_vector(store, mid)
    assert np.array_equal(got, vec)  # 逐位一致
    assert got.dtype == np.dtype("<f4")
    # BLOB 字节数 = 4 × 维度
    blob = store.connection().execute(
        "SELECT embedding FROM memory_vectors WHERE memory_id = ?", (mid,)
    ).fetchone()["embedding"]
    assert len(blob) == DIM * 4


def test_vector_dim_validation_names_memory_id(store, index):
    mid = "1" * 26
    # 写入侧：维度不符拒绝
    with pytest.raises(ValueError, match=mid):
        index.upsert(mid, np.zeros(DIM + 1, dtype="<f4"))
    # 加载侧：绕过写入直接塞坏 BLOB，重建时逐条校验并指认 memory_id
    store.connection().execute(
        "INSERT INTO memory_vectors (memory_id, embedding) VALUES (?, ?)",
        (mid, b"\x00" * (DIM * 4 + 4)),
    )
    store.connection().commit()
    with pytest.raises(ValueError, match=mid):
        VectorIndex(store, expected_dim=DIM)


def test_top_n_descending_raw_cosine_and_configurable_n(mem_repo, task_repo, clock, index):
    m1 = _make_memory(mem_repo, task_repo, clock)
    m2 = _make_memory(mem_repo, task_repo, clock)
    m3 = _make_memory(mem_repo, task_repo, clock)
    index.upsert(m1, [1.0, 0.0, 0.0, 0.0])
    index.upsert(m2, [0.6, 0.8, 0.0, 0.0])
    index.upsert(m3, [-1.0, 0.0, 0.0, 0.0])
    q = [1.0, 0.0, 0.0, 0.0]
    top2 = index.top_n(q, 2, **SCOPE)
    assert [mid for mid, _ in top2] == [m1, m2]
    assert top2[0][1] == pytest.approx(1.0)
    assert top2[1][1] == pytest.approx(0.6)
    # N 可配（AC-016-2 #31 消费面）；原始余弦契约：反向量为负值（cos ∈ [-1,1]）
    top3 = index.top_n(q, 3, **SCOPE)
    assert len(top3) == 3
    assert top3[2] == (m3, pytest.approx(-1.0))
    assert index.top_n(q, 1, **SCOPE) == [top3[0]]


def test_top_n_scope_and_state_enforced(mem_repo, task_repo, clock, index):
    mine = _make_memory(mem_repo, task_repo, clock)
    other_ns = _make_memory(mem_repo, task_repo, clock, namespace="other")
    other_user = _make_memory(mem_repo, task_repo, clock, user_id="u2")
    superseded = _make_memory(mem_repo, task_repo, clock, state="superseded",
                              state_changed_at=clock.now_ms())
    for mid in (mine, other_ns, other_user, superseded):
        index.upsert(mid, [1.0, 0.0, 0.0, 0.0])
    got = index.top_n([1.0, 0, 0, 0], 10, **SCOPE)
    assert [mid for mid, _ in got] == [mine]  # 跨作用域与非 active 全部排除
    # state=None（管理员显式路径）可见 superseded
    got_all = index.top_n([1.0, 0, 0, 0], 10, **SCOPE, state=None)
    assert {mid for mid, _ in got_all} == {mine, superseded}
    with pytest.raises(ScopeError):
        index.top_n([1.0, 0, 0, 0], 10, None, "u", "a")


def test_top_n_empty_and_zero_query(index):
    assert index.top_n([1.0, 0, 0, 0], 5, **SCOPE) == []  # 空索引
    assert index.top_n([0.0, 0, 0, 0], 5, **SCOPE) == []  # 零 query 退化


# ---------- 增量更新：不触发全量重建（计数器证据） ----------


def test_incremental_100_no_rebuild(index, clock):
    assert index.stats()["rebuild_count"] == 1  # 仅启动加载
    mids = [new_ulid(clock) for _ in range(100)]
    for i, mid in enumerate(mids):
        index.upsert(mid, [float(i % 7), 1.0, 0.0, 0.0])
    stats = index.stats()
    assert stats["rows"] == 100
    assert stats["rebuild_count"] == 1  # 100 次写入零全量重建
    assert stats["incremental_update_count"] == 100


def test_incremental_update_replaces_row(index, store):
    mid = "2" * 26
    index.upsert(mid, [1.0, 0.0, 0.0, 0.0])
    index.upsert(mid, [0.0, 1.0, 0.0, 0.0])  # 替换，不追加
    assert len(index) == 1
    assert index.stats()["rebuild_count"] == 1
    assert np.array_equal(load_vector(store, mid), np.array([0, 1, 0, 0], dtype="<f4"))


def test_incremental_remove_swap_keeps_consistency(mem_repo, task_repo, clock, index):
    m1 = _make_memory(mem_repo, task_repo, clock)
    m2 = _make_memory(mem_repo, task_repo, clock)
    m3 = _make_memory(mem_repo, task_repo, clock)
    index.upsert(m1, [1.0, 0, 0, 0])
    index.upsert(m2, [0.6, 0.8, 0, 0])
    index.upsert(m3, [0.0, 1.0, 0, 0])
    assert index.remove(m1) is True  # 删首行，末行交换
    assert len(index) == 2
    assert index.stats()["rebuild_count"] == 1
    got = index.top_n([1.0, 0, 0, 0], 10, **SCOPE)
    assert [mid for mid, _ in got] == [m2, m3]
    assert got[0][1] == pytest.approx(0.6)
    assert index.remove(m1) is False


def test_startup_rebuild_from_blob_source(mem_repo, task_repo, clock, index, store):
    m1 = _make_memory(mem_repo, task_repo, clock)
    index.upsert(m1, [1.0, 0, 0, 0])
    # 模拟重启：新实例从 BLOB 全量重建
    fresh = VectorIndex(store, expected_dim=DIM)
    assert fresh.stats()["rebuild_count"] == 1
    assert len(fresh) == 1
    assert fresh.top_n([1.0, 0, 0, 0], 1, **SCOPE)[0][0] == m1


# ---------- 项 4：关键词 MATCH 与 <3 字符 instr 兜底 ----------


def test_keyword_match_ge3_chars(mem_repo, task_repo, clock):
    mid = _make_memory(mem_repo, task_repo, clock, content="MemServe 框架选型讨论")
    _make_memory(mem_repo, task_repo, clock, content="无关内容其他主题")
    got = mem_repo.keyword_search(**SCOPE, query="框架选型")
    assert [m["memory_id"] for m in got] == [mid]


def test_short_query_fallback_both_directions(mem_repo, task_repo, clock, store):
    """<3 字符兜底双向断言：instr 路径能命中；只走 MATCH 不能命中（证明兜底必要）。"""
    mid = _make_memory(mem_repo, task_repo, clock, content="MemServe 框架选型讨论")
    # 方向一：keyword_search 对两字词「框架」走 instr 兜底 → 命中
    got = mem_repo.keyword_search(**SCOPE, query="框架")
    assert [m["memory_id"] for m in got] == [mid]
    # 方向二：同查询只走 trigram MATCH → 0 命中（trigram 无法匹配 <3 字符串）
    raw = store.connection().execute(
        "SELECT count(*) FROM memories_fts WHERE memories_fts MATCH ?", ('"框架"',)
    ).fetchone()[0]
    assert raw == 0


def test_keyword_state_filter_and_scope(mem_repo, task_repo, clock):
    active = _make_memory(mem_repo, task_repo, clock, content="关键词通道测试内容")
    superseded = _make_memory(mem_repo, task_repo, clock, content="关键词通道测试内容",
                              state="superseded", state_changed_at=clock.now_ms())
    _make_memory(mem_repo, task_repo, clock, content="关键词通道测试内容", namespace="other")
    got = mem_repo.keyword_search(**SCOPE, query="关键词通道")
    assert [m["memory_id"] for m in got] == [active]  # 默认仅 active + 作用域强制
    got_all = mem_repo.keyword_search(**SCOPE, query="关键词通道", state=None)
    assert {m["memory_id"] for m in got_all} == {active, superseded}
    with pytest.raises(ScopeError):
        mem_repo.keyword_search("ns", "", "a", query="关键词")
    with pytest.raises(ValueError):
        mem_repo.keyword_search(**SCOPE, query="")


def test_fragment_match_0_1_multi_active_only(mem_repo, task_repo, clock):
    m1 = _make_memory(mem_repo, task_repo, clock, content="用户喜欢简洁的回答风格")
    m2 = _make_memory(mem_repo, task_repo, clock, content="回答风格应当简洁明了")
    _make_memory(mem_repo, task_repo, clock, content="简洁风格的历史版本",
                 state="superseded", state_changed_at=clock.now_ms())
    _make_memory(mem_repo, task_repo, clock, content="另一个用户的简洁偏好", user_id="u2")
    # 0 命中
    assert mem_repo.fragment_match(**SCOPE, fragment="不存在的片段") == []
    # 1 命中
    got1 = mem_repo.fragment_match(**SCOPE, fragment="喜欢简洁")
    assert [m["memory_id"] for m in got1] == [m1]
    # ≥2 命中（仅 active + 限 scope；superseded 与跨 user 排除）
    got2 = mem_repo.fragment_match(**SCOPE, fragment="简洁")
    assert {m["memory_id"] for m in got2} == {m1, m2}


# ---------- 项 5：物理删除仅删指定记录 ----------


def test_physical_delete_only_target(mem_repo, task_repo, clock, index, store):
    m1 = _make_memory(mem_repo, task_repo, clock, content="第一条记忆内容")
    m2 = _make_memory(mem_repo, task_repo, clock, content="第二条记忆内容")
    index.upsert(m1, [1.0, 0, 0, 0])
    index.upsert(m2, [0.0, 1.0, 0, 0])
    assert mem_repo.delete_memory_physical(m1) is True
    index.remove(m1)
    # 仅指定记录被删：m2 的记忆 / 向量 / FTS 全部完好
    assert mem_repo.get_memory(**SCOPE, memory_id=m2) is not None
    assert load_vector(store, m2) is not None
    assert len(mem_repo.keyword_search(**SCOPE, query="第二条记忆")) == 1
    assert len(index) == 1
