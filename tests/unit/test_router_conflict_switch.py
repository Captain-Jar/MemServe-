"""T7.1 conflict_enabled 开关行为测试（外部评审发现死开关后的修复验证）。

需求口径：00-需求文档.md:416「冲突关 → 禁用冲突裁决，矛盾输入按新条目写入，
不置 superseded」；01-功能模块梳理.md:181 开关语义实现方 = M07。

四场景（任务 §二）：
① 关 → judge 从未被调用（相似度落在 conflict_threshold~merge_threshold 中间带）；
② 关 → 旧记忆仍 active、新记忆独立入库、无冲突链；
③ 开 → 行为不变（judge 被调、旧置 superseded、返回 adjudicate）；
④ 关 → 合并路径不受误伤（>= merge_threshold 照常 merge，关键防回归项）。

构造方式与 test_router.py 一致：mock.set_vector 控制 embedding 输出 → 相似度已知；
mock.rule_judge 强制矛盾判定结果。①②④ 均把 judge 规则设为「必判矛盾」——
若开关泄漏（① 未被跳过），裁决必然发生，断言即失败；比「不矛盾」构造更强。
"""

from __future__ import annotations

import numpy as np
import pytest

from memserve.llm.gateway import build_gateway
from memserve.memory.router import Router
from memserve.runtime.config import Config
from memserve.runtime.repositories import ConflictRepo, MemoryRepo, TaskRepo, new_ulid
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex

DIM = 4
U = np.array([1.0, 0.0, 0.0, 0.0], dtype="<f4")
SCOPE = ("ns", "u", "a")
BAND_COS = 0.70  # conflict_threshold(0.6) < 0.70 < merge_threshold(0.85)：只可能裁决，不可能合并


def _cfg(conflict_enabled: bool) -> Config:
    return Config(internal={"mock": True, "worker_concurrency": 2,
                            "conflict_enabled": conflict_enabled},
                  embedding={"dim": DIM}, namespaces={"declared": ["ns"]})


@pytest.fixture(params=[True, False], ids=["switch_on", "switch_off"])
def rswitch(request):
    """开关两态参数化（同一构造下对照）。"""
    return request.param


@pytest.fixture
def env(rswitch, clock, store):
    cfg = _cfg(rswitch)
    gw = build_gateway(cfg, clock, store)
    index = VectorIndex(store, expected_dim=DIM)
    router = Router(store, cfg, clock, gw, index)
    return router, gw.provider, index


def seed_mem(store, clock, index, content, vec):
    tid = new_ulid(clock)
    TaskRepo(store).insert_task(task_id=tid, namespace="ns", user_id="u", agent_id="a",
                                content_hash=f"{abs(hash(content)) % 10**64:064d}",
                                created_at=clock.now_ms(),
                                messages=[{"role": "user", "text": content}])
    mid = new_ulid(clock)
    MemoryRepo(store).insert_memory(
        memory_id=mid, memory_type="project_context", content=content, importance=0.5,
        source_ref={"session_id": tid, "message_locator": "msg[0]", "snippet": None,
                    "resolvable": True, "expired_at": None},
        source_task_id=tid, created_at=clock.now_ms(), last_seen_at=clock.now_ms(),
        namespace="ns", user_id="u", agent_id="a",
    )
    index.upsert(mid, vec)
    return mid, tid


def candidate(content, vec, mock, task_id):
    mock.set_vector(content, vec)
    return {"type": "preference_identity", "content": content, "importance": 0.8,
            "tags": [], "source_ref": {"session_id": task_id, "message_locator": "msg[0]",
                                       "snippet": content, "resolvable": True, "expired_at": None}}


def task_of(tid):
    return {"task_id": tid, "namespace": "ns", "user_id": "u", "agent_id": "a",
            "messages": [{"role": "user", "text": "样本"}]}


def active_rows(store):
    return MemoryRepo(store).list_memories("ns", "u", "a", state="active", limit=100)


def chain_count(store):
    return store.connection().execute("SELECT count(*) FROM conflict_records").fetchone()[0]


# ---------- ①②③ 中间带（0.6~0.85）：开关决定裁决与否 ----------


def test_band_judge_call_follows_switch(env, store, clock, make_vector, rswitch):
    """① 关 → judge 零调用；③ 开 → judge 恰 1 次。judge 规则恒判矛盾（泄漏即失败）。"""
    router, mock, index = env
    mid, tid = seed_mem(store, clock, index, "旧框架是 Vue 2", U)
    mock.rule_judge(lambda pair: True, True)
    clock.advance(500)
    action = router.route_one(candidate("新框架改用 Svelte", make_vector(U, BAND_COS), mock, tid),
                              task_of(tid))
    if rswitch:
        assert action == "adjudicate"
        assert len(mock.received["judge"]) == 1
    else:
        assert action == "create"
        assert mock.received["judge"] == []  # ① 整段被跳过，矛盾判定从未发生


def test_band_state_follows_switch(env, store, clock, make_vector, rswitch):
    """② 关 → 旧仍 active、新旧并存、无冲突链；③ 开 → 旧置 superseded、冲突链 1 条。"""
    router, mock, index = env
    mid, tid = seed_mem(store, clock, index, "旧框架是 Vue 2", U)
    mock.rule_judge(lambda pair: True, True)
    clock.advance(500)
    router.route_one(candidate("新框架改用 Svelte", make_vector(U, BAND_COS), mock, tid),
                     task_of(tid))
    old = MemoryRepo(store).get_memory(*SCOPE, mid)
    if rswitch:
        assert old["state"] == "superseded"
        assert chain_count(store) == 1
        assert len(active_rows(store)) == 1  # 仅新记忆 active
    else:
        assert old["state"] == "active"      # 不置 superseded（00:416）
        assert old["content"] == "旧框架是 Vue 2"  # 旧内容原样保留
        assert chain_count(store) == 0
        rows = active_rows(store)
        assert len(rows) == 2                # 矛盾按新条目写入
        assert {r["content"] for r in rows} == {"旧框架是 Vue 2", "新框架改用 Svelte"}


# ---------- ④ 合并路径不受开关误伤（关键防回归） ----------


@pytest.mark.parametrize("judge_says_contradict", [False, True],
                         ids=["non_contradict", "contradict"])
def test_switch_off_merge_unaffected(store, clock, make_vector, judge_says_contradict):
    """关 + cos>=merge_threshold → 照常 merge。judge 规则两态都测：
    开关关闭时 ① 被跳过，矛盾与否都不影响合并（需求只禁裁决，不禁合并）。"""
    cfg = _cfg(False)
    gw = build_gateway(cfg, clock, store)
    mock = gw.provider
    index = VectorIndex(store, expected_dim=DIM)
    router = Router(store, cfg, clock, gw, index)
    mid, tid = seed_mem(store, clock, index, "旧内容", U)
    before = MemoryRepo(store).get_memory(*SCOPE, mid)
    mock.rule_judge(lambda pair: True, judge_says_contradict)
    clock.advance(1000)
    action = router.route_one(candidate("合并后新内容", make_vector(U, 0.90), mock, tid),
                              task_of(tid))
    assert action == "merge"
    assert mock.received["judge"] == []      # 合并路径不调 judge
    row = MemoryRepo(store).get_memory(*SCOPE, mid)
    assert row["state"] == "active"
    assert row["state_changed_at"] == before["state_changed_at"]  # state 变化 0
    assert row["content"] == "合并后新内容"
    assert row["content_history"] == ["旧内容"]
    assert chain_count(store) == 0
    assert len(active_rows(store)) == 1      # 合并不新增条目


def test_switch_on_merge_still_adjudicates_first(store, clock, make_vector):
    """对照：开 + cos>=merge_threshold + 矛盾 → 裁决优先于合并（一次一个动作，AC-004-4）。
    证明 T7.1 只改了开关分支，未动「矛盾优先」顺序。"""
    cfg = _cfg(True)
    gw = build_gateway(cfg, clock, store)
    mock = gw.provider
    index = VectorIndex(store, expected_dim=DIM)
    router = Router(store, cfg, clock, gw, index)
    mid, tid = seed_mem(store, clock, index, "旧内容", U)
    mock.rule_judge(lambda pair: True, True)
    clock.advance(500)
    action = router.route_one(candidate("矛盾新内容", make_vector(U, 0.90), mock, tid),
                              task_of(tid))
    assert action == "adjudicate"
    assert MemoryRepo(store).get_memory(*SCOPE, mid)["state"] == "superseded"
    assert chain_count(store) == 1
