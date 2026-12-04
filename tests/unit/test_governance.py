"""M13 治理查询单测（T3.4）：AC-003-4、013-2/3/5、014-1/2/3、024-4/6、026-1~3、005-4。

边界（任务 §零）：M13 只编排不判定——
- 编辑白名单/状态校验在 edit.py、状态流转在 lifecycle.py、重跑语义在 queue.requeue，
  本文件验证「转发」而非在 M13 重测判定（判定本身的测试在 T2.4/T2.5）；
- 静态断言 governance.py 无直接写库；monkeypatch 计数证明编辑/删除走 edit/lifecycle。

明细字段口径：2.1 全字段 + state_changed_at 共 16（04-API接口设计.md:168，Q3）；
任务文件字段清单漏 state_changed_at，按原文实现（代码地图已记录）。
"""

from __future__ import annotations

import itertools
import re
from pathlib import Path

import pytest

from memserve.adapters.context import AccessContext
from memserve.ingest.queue import QueueError, TaskQueue
from memserve.memory import lifecycle
from memserve.retrieval import governance as gov_module
from memserve.retrieval.governance import GovernanceError, GovernanceService
from memserve.runtime.config import Config
from memserve.runtime.repositories import ConflictRepo, MemoryRepo, TaskRepo, new_ulid

NS, USER, AGENT = "ns", "u", "a"
DETAIL_16 = {
    "memory_id", "namespace", "user_id", "agent_id", "type", "content", "content_history",
    "importance", "tags", "state", "created_at", "last_seen_at", "source_ref",
    "source_task_id", "conflict_ref", "state_changed_at",
}
SEVEN = {"status", "retry_count", "next_retry_at", "error_type", "created_at",
         "lease_expires_at", "last_error_at"}


@pytest.fixture
def gcfg() -> Config:
    return Config(namespaces={"declared": ["ns", "ns2"]})


@pytest.fixture
def queue(store, gcfg) -> TaskQueue:
    return TaskQueue(store, gcfg)


@pytest.fixture
def gov(store, gcfg, clock, queue) -> GovernanceService:
    return GovernanceService(store, gcfg, clock, queue)


@pytest.fixture
def caller() -> AccessContext:
    return AccessContext(role="caller", namespace=NS, user_id=USER,
                         can_filter_state=False, key_fingerprint="0" * 16)


@pytest.fixture
def admin() -> AccessContext:
    return AccessContext(role="admin", namespace=None, user_id=None,
                         can_filter_state=True, key_fingerprint="1" * 16)


@pytest.fixture
def seed(store, clock):
    """造任务+记忆（治理测试不需要向量）；返回 (memory_id, task_id)。"""
    counter = itertools.count()

    def _seed(content="内容", *, user=USER, ns=NS, agent=AGENT, importance=0.5,
              mtype="project_context", tags=None, created_at=None, snippet=None):
        n = next(counter)
        tid = new_ulid(clock)
        TaskRepo(store).insert_task(
            task_id=tid, namespace=ns, user_id=user, agent_id=agent,
            content_hash=f"{n:064d}", created_at=clock.now_ms(),
            messages=[{"role": "user", "text": content}])
        mid = new_ulid(clock)
        MemoryRepo(store).insert_memory(
            memory_id=mid, memory_type=mtype, content=content, importance=importance,
            source_ref={"session_id": tid, "message_locator": "msg[0]",
                        "snippet": content if snippet is None else snippet,
                        "resolvable": True, "expired_at": None},
            source_task_id=tid,
            created_at=clock.now_ms() if created_at is None else created_at,
            last_seen_at=clock.now_ms(), namespace=ns, user_id=user, agent_id=agent,
            tags=tags)
        return mid, tid

    return _seed


def _to_state(store, clock, mid, state):
    if state == "deleted":
        lifecycle.delete(store, clock, mid)
    else:
        lifecycle.transition(store, clock, mid, state)


# ---------- 能力 1：六维筛选列表（AC-013-2，00-需求文档.md:276） ----------


def test_ac013_2_filter_namespace(gov, admin, seed):
    mine, _ = seed("本空间")
    seed("他空间", ns="ns2")
    out = gov.list_memories(admin, namespace="ns2")
    assert [i["memory_id"] for i in out["items"]] != [mine]
    assert all(i["namespace"] == "ns2" for i in out["items"])


def test_ac013_2_filter_user(gov, admin, seed):
    seed("本人")
    other, _ = seed("他人", user="other")
    out = gov.list_memories(admin, user_id="other")
    assert [i["memory_id"] for i in out["items"]] == [other]


def test_ac013_2_filter_agent(gov, admin, seed):
    seed("本agent")
    other, _ = seed("他agent", agent="a2")
    out = gov.list_memories(admin, agent_id="a2")
    assert [i["memory_id"] for i in out["items"]] == [other]


def test_ac013_2_filter_type(gov, admin, seed):
    want, _ = seed("身份", mtype="preference_identity")
    seed("背景", mtype="project_context")
    out = gov.list_memories(admin, memory_type="preference_identity")
    assert [i["memory_id"] for i in out["items"]] == [want]


def test_ac013_2_filter_tag_json_each(gov, admin, seed):
    want, _ = seed("带标签", tags=["工作", "项目"])
    seed("异标签", tags=["生活"])
    seed("无标签")
    out = gov.list_memories(admin, tag="工作")
    assert [i["memory_id"] for i in out["items"]] == [want]


def test_ac013_2_filter_state(gov, admin, seed, store, clock):
    sup, _ = seed("被替换")
    seed("活跃")
    _to_state(store, clock, sup, "superseded")
    out = gov.list_memories(admin, state="superseded")
    assert [i["memory_id"] for i in out["items"]] == [sup]


def test_ac013_2_combined_ns_type_tag(gov, admin, seed):
    want, _ = seed("目标", ns="ns2", mtype="preference_identity", tags=["工作"])
    seed("异空间同型同标", mtype="preference_identity", tags=["工作"])
    seed("同空间异型", ns="ns2", tags=["工作"])
    seed("同空间同型异标", ns="ns2", mtype="preference_identity", tags=["生活"])
    out = gov.list_memories(admin, namespace="ns2", memory_type="preference_identity", tag="工作")
    assert [i["memory_id"] for i in out["items"]] == [want]


def test_ac013_2_admin_state_omitted_returns_four_states(gov, admin, seed, store, clock):
    """D-A11：治理面 state 省略 = 不过滤（四态可见）。"""
    mids = [seed(f"状态{i}")[0] for i in range(4)]
    _to_state(store, clock, mids[1], "superseded")
    _to_state(store, clock, mids[2], "archived")
    _to_state(store, clock, mids[3], "deleted")
    out = gov.list_memories(admin)
    assert {i["state"] for i in out["items"]} == {"active", "superseded", "archived", "deleted"}


def test_ac013_2_admin_ns_omitted_all_declared(gov, admin, seed):
    seed("空间一")
    seed("空间二", ns="ns2")
    out = gov.list_memories(admin)
    assert {i["namespace"] for i in out["items"]} == {"ns", "ns2"}


def test_ac013_2_pagination_default_20_and_total(gov, admin, seed):
    for i in range(25):
        seed(f"分页{i:02d}")
    p1 = gov.list_memories(admin)
    assert len(p1["items"]) == 20
    assert p1["pagination"] == {"page": 1, "page_size": 20, "total": 25}
    p2 = gov.list_memories(admin, page=2)
    assert len(p2["items"]) == 5
    assert p2["pagination"]["page"] == 2


def test_ac013_2_counterexample_pagination_bounds_400(gov, admin):
    for bad_ps in (0, 101, -1, "20"):
        with pytest.raises(GovernanceError) as ei:
            gov.list_memories(admin, page_size=bad_ps)
        assert ei.value.status_code == 400
    with pytest.raises(GovernanceError):
        gov.list_memories(admin, page=0)
    assert len(gov.list_memories(admin, page_size=100)["items"]) == 0  # 上限 100 合法（D-A5）


def test_ac013_2_created_at_desc_order(gov, admin, seed, clock):
    old, _ = seed("早", created_at=clock.now_ms() - 1000)
    new, _ = seed("晚")
    ids = [i["memory_id"] for i in gov.list_memories(admin)["items"]]
    assert ids == [new, old]


def test_ac013_2_caller_active_only_and_state_403(gov, caller, seed, store, clock):
    act, _ = seed("活跃")
    sup, _ = seed("被替换")
    _to_state(store, clock, sup, "superseded")
    out = gov.list_memories(caller)
    assert [i["memory_id"] for i in out["items"]] == [act]
    with pytest.raises(GovernanceError) as ei:
        gov.list_memories(caller, state="superseded")
    assert ei.value.status_code == 403
    assert "state 过滤仅管理员 Key 可用" in ei.value.message


def test_ac014_3_caller_cross_user_list_zero(gov, caller, seed):
    seed("他人记忆", user="other")
    out = gov.list_memories(caller, user_id="other")  # 代调跨 user
    assert out["items"] == [] and out["pagination"]["total"] == 0


# ---------- 能力 2：单条明细（Q3 / D-A2，16 字段） ----------


def test_detail_16_fields_including_state_changed_at(gov, admin, seed):
    mid, _ = seed("明细")
    detail = gov.get_detail(admin, mid)
    assert set(detail.keys()) == DETAIL_16  # 04:168：2.1 全字段 + state_changed_at


def test_detail_user_admin_isomorphic(gov, caller, admin, seed):
    mid, _ = seed("同构")
    assert gov.get_detail(caller, mid, user_id=USER) == gov.get_detail(admin, mid)  # D-A2


def test_detail_counterexample_cross_user_and_missing_404(gov, caller, admin, seed):
    mid, _ = seed("本人")
    with pytest.raises(GovernanceError) as ei:
        gov.get_detail(caller, mid, user_id="other")
    assert ei.value.status_code == 404
    with pytest.raises(GovernanceError) as ei:
        gov.get_detail(admin, "X" * 26)
    assert ei.value.status_code == 404


# ---------- 能力 3：溯源三分支（AC-003-4 / 013-3 / 024-4 / 024-6） ----------


def test_source_branch1_resolvable_returns_messages(gov, admin, seed):
    mid, tid = seed("原文片段内容", snippet="片段内容")
    out = gov.resolve_source(admin, mid)
    assert out["expired"] is False
    assert out["messages"] == [{"role": "user", "text": "原文片段内容"}]
    assert out["source_task_id"] == tid and out["task_status"] == "pending"
    # AC-003-4：snippet 必须是 messages[i].text 的子串（按 message_locator 定位）
    idx = int(re.search(r"\d+", out["source_ref"]["message_locator"]).group())
    assert out["source_ref"]["snippet"] in out["messages"][idx]["text"]


def test_source_branch2_expired_marker_no_content(gov, admin, seed, store, clock):
    mid, tid = seed("将过期")
    expired_at = clock.now_ms()
    # 记忆侧标记（M14 职责的测试替身）：resolvable=false + expired_at
    MemoryRepo(store).update_memory(NS, USER, AGENT, mid, {
        "source_ref": {"session_id": tid, "message_locator": "msg[0]", "snippet": None,
                       "resolvable": False, "expired_at": expired_at}})
    TaskRepo(store).update_task(tid, {"messages": None})
    out = gov.resolve_source(admin, mid)
    assert out["expired"] is True and out["messages"] is None  # 原文条数 0（AC-024-4）
    assert out["source_ref"]["resolvable"] is False
    assert out["source_ref"]["expired_at"] == expired_at


def test_source_branch3_messages_purged_task_resolves(gov, admin, seed, store):
    """AC-024-6：原文清理但任务记录仍在 → 仍解析到任务（task_status/retain_until），悬空数 0。"""
    mid, tid = seed("原文将清理")
    TaskRepo(store).update_task(tid, {"messages": None, "retain_until": 12345})
    out = gov.resolve_source(admin, mid)
    assert out["source_task_id"] == tid
    assert out["task_status"] == "pending" and out["retain_until"] == 12345
    assert out["expired"] is True and out["messages"] is None


def test_ac013_3_denominator_excludes_expired(gov, admin, seed, store):
    """AC-013-3 分母口径：过期条目不计入原文展示成功率分母。"""
    ok1, _ = seed("保留期内一")
    ok2, _ = seed("保留期内二")
    exp, tid = seed("已过期")
    TaskRepo(store).update_task(tid, {"messages": None})
    results = [gov.resolve_source(admin, m) for m in (ok1, ok2, exp)]
    in_retention = [r for r in results if not r["expired"]]
    expired = [r for r in results if r["expired"]]
    # 分母 = 保留期内条目数（2），不含过期条目
    assert len(in_retention) == 2
    assert sum(r["messages"] is not None for r in in_retention) / len(in_retention) == 1.0
    # 过期条目：标记率 100%，原文条数 0
    assert all(r["messages"] is None for r in expired) and len(expired) == 1


def test_source_counterexample_caller_403_and_missing_404(gov, caller, admin, seed):
    mid, _ = seed("溯源")
    with pytest.raises(GovernanceError) as ei:
        gov.resolve_source(caller, mid)
    assert ei.value.status_code == 403
    with pytest.raises(GovernanceError) as ei:
        gov.resolve_source(admin, "X" * 26)
    assert ei.value.status_code == 404


# ---------- 能力 4：冲突链审查（AC-013-5 / 006-2，四要素） ----------


@pytest.fixture
def chain(store, clock, seed):
    """旧记忆被新记忆替换：两条冲突记录（时间线），经 ConflictRepo 原语写入。"""
    old, old_tid = seed("旧记忆")
    new, new_tid = seed("新记忆")
    newer, newer_tid = seed("更新记忆")
    lifecycle.transition(store, clock, old, "superseded")
    lifecycle.transition(store, clock, new, "superseded")
    cr = ConflictRepo(store)
    r1 = new_ulid(clock)
    cr.insert_conflict_record(
        record_id=r1, new_memory_id=new, old_memory_id=old,
        basis_source_ref={"session_id": new_tid, "message_locator": "msg[0]",
                          "snippet": "新记忆", "resolvable": True, "expired_at": None},
        decided_at=clock.now_ms())
    clock.advance(1000)
    r2 = new_ulid(clock)
    cr.insert_conflict_record(
        record_id=r2, new_memory_id=newer, old_memory_id=new,
        basis_source_ref={"session_id": newer_tid, "message_locator": "msg[0]",
                          "snippet": "更新记忆", "resolvable": True, "expired_at": None},
        decided_at=clock.now_ms())
    return old, new, newer, r1, r2


def test_ac013_5_four_elements_and_timeline(gov, admin, chain):
    old, new, newer, r1, r2 = chain
    out = gov.conflict_chain(admin, new)
    assert [r["record_id"] for r in out["records"]] == [r1, r2]  # decided_at 升序
    for rec in out["records"]:
        assert {"new_memory_id", "old_memory_id", "basis_source_ref", "decided_at"} <= set(rec)
        assert rec["basis_source_ref"] is not None and rec["decided_at"] > 0  # 四要素齐全


def test_conflict_chain_bidirectional(gov, admin, chain):
    old, new, newer, r1, r2 = chain
    from_old = gov.conflict_chain(admin, old)
    from_newer = gov.conflict_chain(admin, newer)
    assert [r["record_id"] for r in from_old["records"]] == [r1]      # 被谁替换
    assert [r["record_id"] for r in from_newer["records"]] == [r2]    # 替换了谁


def test_conflict_chain_purged_node(gov, admin, chain, store):
    old, new, newer, r1, r2 = chain
    MemoryRepo(store).delete_memory_physical(old)  # M14 物理清理的测试替身
    out = gov.conflict_chain(admin, new)
    assert len(out["records"]) == 2  # 冲突链永久保留（03 D-4）
    node = next(m for m in out["related_memories"] if m["memory_id"] == old)
    assert node["purged"] is True and node["state"] is None and node["content"] is None


def test_conflict_chain_empty_and_caller_403(gov, admin, caller, seed):
    mid, _ = seed("无冲突")
    out = gov.conflict_chain(admin, mid)
    assert out["records"] == [] and out["related_memories"] == []
    with pytest.raises(GovernanceError) as ei:
        gov.conflict_chain(caller, mid)
    assert ei.value.status_code == 403


# ---------- 能力 5：任务状态查询（AC-026-1~3，恰 7 字段） ----------


def test_ac026_1_exactly_seven_fields(gov, caller, seed):
    _, tid = seed("任务")
    out = gov.task_status(caller, tid)
    assert set(out.keys()) == SEVEN  # 缺失数 0，不多不少


def test_ac026_2_counterexample_nonexistent_404(gov, caller):
    with pytest.raises(GovernanceError) as ei:
        gov.task_status(caller, "X" * 26)
    assert ei.value.status_code == 404


def test_ac026_3_counterexample_caller_cross_ns_404(gov, caller, admin, seed):
    _, tid = seed("他空间任务", ns="ns2")
    with pytest.raises(GovernanceError) as ei:
        gov.task_status(caller, tid)
    assert ei.value.status_code == 404  # 跨 namespace 查不到
    assert gov.task_status(admin, tid)["status"] == "pending"  # admin 不受限


def test_error_type_storage_code_passthrough(gov, admin, seed, store):
    """error_type 返回存储码原样（03:254），不做网关语义码反向映射。"""
    _, tid = seed("失败任务")
    TaskRepo(store).update_task(tid, {"status": "failed", "error_type": "http_429"})
    out = gov.task_status(admin, tid)
    assert out["error_type"] == "http_429"  # 不是 rate_limit


# ---------- 能力 6：重跑编排（AC-005-4，判定在 M04，M13 透传） ----------


def test_ac005_4_rerun_failed_success(gov, admin, seed, store):
    _, tid = seed("失败重跑")
    TaskRepo(store).update_task(tid, {"status": "failed", "retry_count": 5})
    out = gov.rerun_task(admin, tid)
    assert out == {"task_id": tid, "status": "pending"}
    fields = gov.task_status(admin, tid)
    assert fields["status"] == "pending" and fields["retry_count"] == 0  # M04 重置


def test_rerun_counterexample_non_failed_409_passthrough(gov, admin, seed, store):
    """pending/running/extracted 各 409——由 M04 判定并抛出，M13 透传 QueueError。"""
    for st in ("pending", "running", "extracted"):
        _, tid = seed(f"状态{st}")
        TaskRepo(store).update_task(tid, {"status": st})
        with pytest.raises(QueueError) as ei:
            gov.rerun_task(admin, tid)
        assert ei.value.status_code == 409  # 不是 GovernanceError：证明是透传


def test_rerun_purged_409_actionable_message(gov, admin, seed, store):
    _, tid = seed("原文已清理")
    TaskRepo(store).update_task(tid, {"status": "failed", "messages": None})
    with pytest.raises(QueueError) as ei:
        gov.rerun_task(admin, tid)
    assert ei.value.status_code == 409
    assert "POST /v1/add" in ei.value.message  # Q-A2 可操作文案由 M04 给出


def test_rerun_counterexample_missing_404_caller_403(gov, admin, caller):
    with pytest.raises(QueueError) as ei:
        gov.rerun_task(admin, "X" * 26)
    assert ei.value.status_code == 404
    with pytest.raises(GovernanceError) as ei:
        gov.rerun_task(caller, "X" * 26)
    assert ei.value.status_code == 403


# ---------- 能力 7：用户维度四操作（AC-014-1/2/3） ----------


def test_ac014_1_four_operations_via_caller(gov, caller, seed):
    mid, _ = seed("用户维度")
    assert gov.list_memories(caller, user_id=USER)["pagination"]["total"] == 1  # 列表
    assert gov.get_detail(caller, mid, user_id=USER)["memory_id"] == mid        # 获取
    edited = gov.edit_memory(caller, mid, {"content": "改后"}, user_id=USER)    # 编辑
    assert edited["content"] == "改后"
    deleted = gov.delete_memory(caller, mid, user_id=USER)                     # 删除
    assert deleted["state"] == "deleted"


def test_ac014_2_edit_state_unchanged(gov, caller, seed):
    mid, _ = seed("编辑不改状态")
    before = gov.get_detail(caller, mid, user_id=USER)
    after = gov.edit_memory(caller, mid, {"importance": 0.9}, user_id=USER)
    assert after["state"] == before["state"] == "active"
    assert after["state_changed_at"] == before["state_changed_at"]  # state 变化次数 0


def test_ac014_2_counterexample_whitelist_400_passthrough(gov, caller, seed):
    mid, _ = seed("白名单")
    with pytest.raises(Exception) as ei:  # LifecycleError 由 edit.py 抛出，M13 透传
        gov.edit_memory(caller, mid, {"state": "archived"}, user_id=USER)
    assert ei.value.status_code == 400
    assert gov.get_detail(caller, mid, user_id=USER)["state"] == "active"


def test_ac014_3_counterexample_cross_user_edit_delete_404(gov, caller, seed):
    mid, _ = seed("他人记忆", user="other")
    with pytest.raises(GovernanceError) as ei:
        gov.edit_memory(caller, mid, {"content": "x"}, user_id="other")
    assert ei.value.status_code == 404
    with pytest.raises(GovernanceError) as ei:
        gov.delete_memory(caller, mid, user_id="other")
    assert ei.value.status_code == 404


def test_delete_matrix_409_from_lifecycle(gov, caller, seed):
    mid, _ = seed("重复删除")
    gov.delete_memory(caller, mid, user_id=USER)
    with pytest.raises(Exception) as ei:  # LifecycleError 409：矩阵判定在 M10
        gov.delete_memory(caller, mid, user_id=USER)
    assert ei.value.status_code == 409


# ---------- 边界：M13 没有自己写库（任务 §二必须有） ----------


def test_governance_no_direct_writes_static():
    """静态断言：governance.py 无写 SQL、无写原语直调（写仅经 edit/lifecycle/queue 转发）。"""
    src = (Path(gov_module.__file__)).read_text(encoding="utf-8")
    for forbidden in (r"UPDATE\s+memories", r"UPDATE\s+tasks", r"INSERT\s+INTO",
                      r"DELETE\s+FROM", r"\.update_memory\(", r"\.update_task\(",
                      r"\.delete_memory_physical\(", r"\.insert_memory\(",
                      r"\.insert_conflict_record\("):
        assert not re.search(forbidden, src), f"governance.py 含直接写操作：{forbidden}"
    assert src.count("self._queue.requeue(") == 1  # 重跑唯一转发点（M04 判定）
    assert "edit.edit_memory(" in src and "lifecycle.delete(" in src  # 转发点存在


def test_edit_delete_forwarded_monkeypatch(gov, caller, seed, monkeypatch):
    """monkeypatch 计数：编辑/删除确实走 edit.py / lifecycle.py（各恰一次）。"""
    mid, _ = seed("转发验证")
    calls = {"edit": 0, "delete": 0}
    real_edit, real_delete = gov_module.edit.edit_memory, gov_module.lifecycle.delete

    def spy_edit(*a, **kw):
        calls["edit"] += 1
        return real_edit(*a, **kw)

    def spy_delete(*a, **kw):
        calls["delete"] += 1
        return real_delete(*a, **kw)

    monkeypatch.setattr(gov_module.edit, "edit_memory", spy_edit)
    monkeypatch.setattr(gov_module.lifecycle, "delete", spy_delete)
    gov.edit_memory(caller, mid, {"content": "新内容"}, user_id=USER)
    gov.delete_memory(caller, mid, user_id=USER)
    assert calls == {"edit": 1, "delete": 1}