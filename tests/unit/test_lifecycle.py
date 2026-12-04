"""M10 状态机与治理操作单测（T2.5）。

AC 覆盖：007-1（state 恰 4 元枚举，第 5 种拒绝）/ 007-2（12 组合逐条，返回码+状态结果双断言）/
007-3（restore 后 active 且数据面可命中，向量零重建）/ 007-4（deleted restore 409 保持）。
解耦约束 3 静态检查（SQL 扫描 + update_memory 传 state 调用点扫描，豁免唯一锁定）；
edit/tags 白名单与仅 active、state_changed_at 不变；forget 三分支（≥2 非错误形态）；
每次流转 state_changed_at = FakeClock 当时值。
"""

from __future__ import annotations

import ast
import hashlib
import re
import sqlite3
from pathlib import Path

import pytest

from memserve.memory import edit, forget, lifecycle, tags
from memserve.memory.lifecycle import LifecycleError
from memserve.runtime.repositories import MemoryRepo, TaskRepo, new_ulid
from memserve.runtime.vectors import VectorIndex

REPO_ROOT = Path(__file__).resolve().parents[2]
SCOPE = ("ns", "u", "a")
STATES = {"active", "superseded", "archived", "deleted"}


def seed_memory(store, clock, label: str, state: str = "active") -> str:
    tid = new_ulid(clock)
    TaskRepo(store).insert_task(
        task_id=tid, namespace=SCOPE[0], user_id=SCOPE[1], agent_id=SCOPE[2],
        content_hash=hashlib.sha256(label.encode()).hexdigest(),
        created_at=clock.now_ms(), messages=[{"role": "user", "text": label}],
    )
    mid = new_ulid(clock)
    MemoryRepo(store).insert_memory(
        memory_id=mid, memory_type="project_context",
        content=f"{label} 样本：向量数据库选型。", importance=0.5,
        source_ref={"session_id": tid, "message_locator": "msg[0]", "snippet": None,
                    "resolvable": True, "expired_at": None},
        source_task_id=tid, created_at=clock.now_ms(), last_seen_at=clock.now_ms(),
        namespace=SCOPE[0], user_id=SCOPE[1], agent_id=SCOPE[2],
    )
    if state == "superseded":
        lifecycle.transition(store, clock, mid, "superseded")
    elif state == "archived":
        lifecycle.transition(store, clock, mid, "archived")
    elif state == "deleted":
        lifecycle.delete(store, clock, mid)
    return mid


def db_state(store, mid) -> str | None:
    row = store.connection().execute(
        "SELECT state FROM memories WHERE memory_id = ?", (mid,)
    ).fetchone()
    return row["state"] if row else None


def _act(store, clock, mid, action):
    if action == "restore":
        return lifecycle.restore(store, clock, mid)
    if action == "delete":
        return lifecycle.delete(store, clock, mid)
    return lifecycle.purge(store, mid)


# ---------- AC-007-2：12 组合逐条（返回码 + 状态结果双断言） ----------


@pytest.mark.parametrize(
    ("action", "from_state", "code", "result_state"),
    [
        ("restore", "active", 409, "active"),
        ("restore", "superseded", 200, "active"),
        ("restore", "archived", 200, "active"),
        ("restore", "deleted", 409, "deleted"),
        ("delete", "active", 200, "deleted"),
        ("delete", "superseded", 409, "superseded"),
        ("delete", "archived", 409, "archived"),
        ("delete", "deleted", 409, "deleted"),
        # 物理清理行：「不适用」操作化为 409 拒绝且记录保留（形式自定，与矩阵对应）
        ("purge", "active", 409, "active"),
        ("purge", "superseded", 409, "superseded"),
        ("purge", "archived", 200, None),   # None = 记录物理不存在
        ("purge", "deleted", 200, None),
    ],
)
def test_matrix_12_combinations(store, clock, action, from_state, code, result_state):
    mid = seed_memory(store, clock, f"矩阵{action}{from_state}", state=from_state)
    if code == 200:
        _act(store, clock, mid, action)
    else:
        with pytest.raises(LifecycleError) as ei:
            _act(store, clock, mid, action)
        assert ei.value.status_code == code
        assert ei.value.code == "invalid_state"
    assert db_state(store, mid) == result_state  # 状态结果（存储直连）


def test_purge_cascade_boundary(store, clock):
    # 03 §3.2：物理删除向量+FTS 随删，tasks 不连带
    mid = seed_memory(store, clock, "级联边界", state="archived")
    index = VectorIndex(store, expected_dim=4)
    index.upsert(mid, [1.0, 0.0, 0.0, 0.0])
    lifecycle.purge(store, mid)
    conn = store.connection()
    assert conn.execute("SELECT count(*) FROM memory_vectors WHERE memory_id = ?", (mid,)).fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM memories_fts WHERE memories_fts MATCH '\"级联边界\"'").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1  # 任务记录永久保留


# ---------- AC-007-1：state 枚举封闭 ----------


def test_state_enum_closure(store, clock):
    for s in STATES:
        seed_memory(store, clock, f"枚举{s}", state=s)
    distinct = {r["state"] for r in store.connection().execute("SELECT DISTINCT state FROM memories")}
    assert distinct == STATES  # 恰 4 个，第 5 种出现数 0
    mid = seed_memory(store, clock, "第五种")
    with pytest.raises(LifecycleError) as ei:
        lifecycle.transition(store, clock, mid, "restored")  # 「恢复」是动作不是状态值
    assert ei.value.status_code == 400
    # DB CHECK 兜底（枚举外取值落库即拒绝）
    with pytest.raises(sqlite3.IntegrityError):
        with store.transaction() as conn:
            conn.execute("UPDATE memories SET state = 'restored' WHERE memory_id = ?", (mid,))


# ---------- AC-007-3：restore 零重建 + 数据面命中 ----------


def test_restore_zero_rebuild_and_searchable(store, clock):
    index = VectorIndex(store, expected_dim=4)
    mid_s = seed_memory(store, clock, "恢复S", state="superseded")
    mid_a = seed_memory(store, clock, "恢复A", state="archived")
    index.upsert(mid_s, [1.0, 0.0, 0.0, 0.0])
    index.upsert(mid_a, [0.0, 1.0, 0.0, 0.0])
    before = index.stats()
    lifecycle.restore(store, clock, mid_s)
    lifecycle.restore(store, clock, mid_a)
    after = index.stats()
    assert after["rebuild_count"] == before["rebuild_count"]  # 零重建
    assert after["rows"] == before["rows"] == 2  # 向量从未删除（03:152/273）
    # 数据面命中：top_n（active 过滤）与关键词通道（M12 全链收口归 T3.3/T3.8）
    hits = {m for m, _ in index.top_n([1.0, 0.0, 0.0, 0.0], 10, *SCOPE)}
    assert mid_s in hits
    kw = {r["memory_id"] for r in MemoryRepo(store).keyword_search(*SCOPE, query="向量数据库")}
    assert {mid_s, mid_a} <= kw
    assert db_state(store, mid_s) == db_state(store, mid_a) == "active"


# ---------- AC-007-4：deleted 不可恢复 ----------


def test_deleted_restore_409_keeps_state(store, clock):
    mid = seed_memory(store, clock, "不可恢复", state="deleted")
    with pytest.raises(LifecycleError) as ei:
        lifecycle.restore(store, clock, mid)
    assert ei.value.status_code == 409
    assert db_state(store, mid) == "deleted"


# ---------- state_changed_at 同步（保留期起算点） ----------


@pytest.mark.parametrize("action", ["delete", "restore", "transition"])
def test_state_changed_at_synced(store, clock, action):
    t0 = clock.now_ms()
    if action == "delete":
        mid = seed_memory(store, clock, "时刻delete")
    elif action == "restore":
        mid = seed_memory(store, clock, "时刻restore", state="archived")
    else:
        mid = seed_memory(store, clock, "时刻transition")
    clock.advance(5000)
    now = clock.now_ms()
    if action == "delete":
        lifecycle.delete(store, clock, mid)
    elif action == "restore":
        lifecycle.restore(store, clock, mid)
    else:
        lifecycle.transition(store, clock, mid, "superseded")
    row = MemoryRepo(store).get_memory(*SCOPE, mid)
    assert row["state_changed_at"] == now  # 等于当时 FakeClock 值
    assert row["state_changed_at"] != row["created_at"]  # 不等于 created_at（t0）


# ---------- edit：白名单 / 仅 active / state_changed_at 不变 ----------


def test_edit_whitelist_fields(store, clock):
    mid = seed_memory(store, clock, "编辑白名单")
    before = MemoryRepo(store).get_memory(*SCOPE, mid)
    clock.advance(1000)
    out = edit.edit_memory(store, mid, {"content": "编辑后内容", "importance": 0.9, "tags": ["t1", "t1", "t2"]}, scope=SCOPE)
    assert out["content"] == "编辑后内容" and out["importance"] == 0.9
    assert out["tags"] == ["t1", "t2"]  # 去重保序
    assert out["state"] == "active"
    assert out["state_changed_at"] == before["state_changed_at"]  # 编辑不是状态流转
    # FTS 随 content 同事务更新
    kw = {r["memory_id"] for r in MemoryRepo(store).keyword_search(*SCOPE, query="编辑后内容")}
    assert mid in kw


@pytest.mark.parametrize("bad", [{"state": "archived"}, {"status": "x"}, {}])
def test_edit_rejects_state_and_unknown(store, clock, bad):
    mid = seed_memory(store, clock, f"编辑拒绝{bad}")
    with pytest.raises(LifecycleError) as ei:
        edit.edit_memory(store, mid, bad, scope=SCOPE)
    assert ei.value.status_code == 400
    assert db_state(store, mid) == "active"  # state 未被改动


@pytest.mark.parametrize("state", ["superseded", "archived", "deleted"])
def test_edit_non_active_409(store, clock, state):
    mid = seed_memory(store, clock, f"编辑{state}", state=state)
    with pytest.raises(LifecycleError) as ei:
        edit.edit_memory(store, mid, {"content": "x"}, scope=SCOPE)
    assert ei.value.status_code == 409  # 经 lifecycle.require_state（D-A3）


@pytest.mark.parametrize(
    "bad",
    [{"content": "  "}, {"importance": 1.5}, {"importance": True}, {"tags": "not-list"}, {"tags": [1]}],
)
def test_edit_field_validation(store, clock, bad):
    mid = seed_memory(store, clock, f"编辑校验{bad}")
    with pytest.raises(LifecycleError) as ei:
        edit.edit_memory(store, mid, bad, scope=SCOPE)
    assert ei.value.status_code == 400


def test_edit_cross_scope_404(store, clock):
    mid = seed_memory(store, clock, "跨作用域编辑")
    with pytest.raises(LifecycleError) as ei:
        edit.edit_memory(store, mid, {"content": "x"}, scope=("ns", "other", "a"))
    assert ei.value.status_code == 404


# ---------- tags：增删改 / 仅 active / state_changed_at 不变 ----------


def test_tags_add_remove_set(store, clock):
    mid = seed_memory(store, clock, "标签操作")
    before = MemoryRepo(store).get_memory(*SCOPE, mid)
    clock.advance(1000)
    tags.add_tag(store, mid, "new_tag", scope=SCOPE)
    tags.add_tag(store, mid, "new_tag", scope=SCOPE)  # 幂等
    out = tags.set_tags(store, mid, ["a", "b", "a"], scope=SCOPE)
    assert out["tags"] == ["a", "b"]
    out = tags.remove_tag(store, mid, "a", scope=SCOPE)
    assert out["tags"] == ["b"]
    out = tags.remove_tag(store, mid, "不存在", scope=SCOPE)  # 幂等
    assert out["tags"] == ["b"]
    assert out["state_changed_at"] == before["state_changed_at"]
    assert out["state"] == "active"


@pytest.mark.parametrize("state", ["superseded", "archived", "deleted"])
def test_tags_non_active_409(store, clock, state):
    mid = seed_memory(store, clock, f"标签{state}", state=state)
    with pytest.raises(LifecycleError) as ei:
        tags.add_tag(store, mid, "t", scope=SCOPE)
    assert ei.value.status_code == 409


# ---------- forget 三分支（Q1 / D-A7 / AC-001-6） ----------


def test_forget_fragment_zero_404(store, clock):
    seed_memory(store, clock, "无命中")
    with pytest.raises(LifecycleError) as ei:
        forget.forget(store, clock, namespace="ns", user_id="u", agent_id="a", fragment="不存在的片段")
    assert ei.value.status_code == 404 and ei.value.code == "not_found"


def test_forget_fragment_one_deletes(store, clock):
    mid = seed_memory(store, clock, "唯一命中")
    out = forget.forget(store, clock, namespace="ns", user_id="u", agent_id="a", fragment="唯一命中")
    assert out["action"] == "deleted"
    assert out["memory"]["memory_id"] == mid
    assert db_state(store, mid) == "deleted"  # 软删，经 lifecycle.delete


def test_forget_fragment_many_candidates_not_error(store, clock):
    m1 = seed_memory(store, clock, "多命中甲")
    m2 = seed_memory(store, clock, "多命中乙")
    out = forget.forget(store, clock, namespace="ns", user_id="u", agent_id="a", fragment="多命中")
    assert out["action"] == "candidates"  # 工具结果，非错误形态
    assert {c["memory_id"] for c in out["candidates"]} == {m1, m2}
    assert all(set(c) == {"memory_id", "content"} for c in out["candidates"])
    assert db_state(store, m1) == db_state(store, m2) == "active"  # 未删除


def test_forget_memory_id_branch(store, clock):
    mid = seed_memory(store, clock, "直删")
    out = forget.forget(store, clock, namespace="ns", user_id="u", agent_id="a", memory_id=mid)
    assert out["action"] == "deleted" and db_state(store, mid) == "deleted"
    # 非 active 再删 → 409（矩阵）
    with pytest.raises(LifecycleError) as ei:
        forget.forget(store, clock, namespace="ns", user_id="u", agent_id="a", memory_id=mid)
    assert ei.value.status_code == 409


def test_forget_literal_not_semantic(store, clock):
    seed_memory(store, clock, "用户用Vue")
    # 字面子串区分大小写（Q1）：小写 vue 不命中
    with pytest.raises(LifecycleError) as ei:
        forget.forget(store, clock, namespace="ns", user_id="u", agent_id="a", fragment="vue")
    assert ei.value.status_code == 404
    out = forget.forget(store, clock, namespace="ns", user_id="u", agent_id="a", fragment="Vue")
    assert out["action"] == "deleted"


def test_forget_fragment_active_only_and_scope(store, clock):
    mid = seed_memory(store, clock, "已删片段", state="deleted")
    with pytest.raises(LifecycleError) as ei:
        forget.forget(store, clock, namespace="ns", user_id="u", agent_id="a", fragment="已删片段")
    assert ei.value.status_code == 404  # 仅 active
    seed_memory(store, clock, "跨user片段")
    with pytest.raises(LifecycleError) as ei2:
        forget.forget(store, clock, namespace="ns", user_id="other", agent_id="a", fragment="跨user片段")
    assert ei2.value.status_code == 404  # 限调用方 scope


def test_forget_exactly_one_selector(store, clock):
    for kwargs in ({}, {"memory_id": "x", "fragment": "y"}):
        with pytest.raises(LifecycleError) as ei:
            forget.forget(store, clock, namespace="ns", user_id="u", agent_id="a", **kwargs)
        assert ei.value.status_code == 400


# ---------- 解耦约束 3：唯一 state 写点（静态检查） ----------


def test_state_write_point_sql_scan():
    """SQL 文本扫描：lifecycle 之外不得出现 UPDATE...state / INSERT...state。

    唯一豁免：repositories.insert_memory 的创建初始 state INSERT（实体创建，非状态流转）；
    豁免数量锁定为 1，新增即失败。
    """
    update_re = re.compile(r"UPDATE\s+\w+\s+SET\b[^\"']*?\bstate\b", re.I)
    insert_re = re.compile(r"INSERT\s+INTO\s+\w+\s*\([^)]*\bstate\b", re.I)
    violations, exemptions = [], []
    for py in sorted((REPO_ROOT / "memserve").rglob("*.py")):
        text = py.read_text(encoding="utf-8")
        for m in update_re.finditer(text):
            if py.name != "lifecycle.py":
                violations.append(f"{py.name}: {m.group(0)[:60]}")
        for m in insert_re.finditer(text):
            if py.name == "lifecycle.py":
                continue
            if py.name == "repositories.py" and m.group(0).startswith("INSERT INTO memories ("):
                exemptions.append(py.name)
            else:
                violations.append(f"{py.name}: {m.group(0)[:60]}")
    assert not violations, "state 写点泄漏（解耦约束 3）：\n" + "\n".join(violations)
    assert len(exemptions) == 1  # 豁免锁定：仅创建初始态一处


def test_state_write_point_call_sites():
    """AST 调用点扫描：lifecycle 之外不得向 update_memory 传 state 键。"""
    violations = []
    for py in sorted((REPO_ROOT / "memserve").rglob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "update_memory"):
                continue
            args = list(node.args) + [kw.value for kw in node.keywords]
            for arg in args:
                if isinstance(arg, ast.Dict) and any(
                    isinstance(k, ast.Constant) and k.value == "state" for k in arg.keys
                ):
                    if py.name != "lifecycle.py":
                        violations.append(f"{py.name}:{node.lineno}")
    assert not violations, "update_memory 传 state 的调用点泄漏（解耦约束 3）：\n" + "\n".join(violations)


def test_governance_modules_call_lifecycle():
    # edit/tags/forget 必须调 lifecycle 做状态校验/流转（防上帝对象，02:608）
    for name in ("edit.py", "tags.py", "forget.py"):
        tree = ast.parse((REPO_ROOT / "memserve" / "memory" / name).read_text(encoding="utf-8"))
        found = False
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom):
                if (n.module and "lifecycle" in n.module) or any(a.name == "lifecycle" for a in n.names):
                    found = True
        assert found, f"{name} 未引用 lifecycle（解耦约束 3）"