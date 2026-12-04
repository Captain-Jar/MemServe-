"""T3.7 HTTP 端点补全集成测试：18 新端点各 happy-path + 鉴权/权限反例，20/20 覆盖率。

装配：TestClient（lifespan 真实执行）+ mock 网关 + 真实存储/向量；
契约真相源 openapi.yaml（覆盖率测试直接解析比对，防清单漂移）。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import yaml
from fastapi.testclient import TestClient

from memserve.adapters.http_app import create_app
from memserve.ingest.intake import Intake
from memserve.ingest.queue import TaskQueue
from memserve.llm.gateway import build_gateway
from memserve.memory import lifecycle
from memserve.runtime import bootstrap
from memserve.runtime.clock import FakeClock
from memserve.runtime.config import Config
from memserve.runtime.repositories import ConflictRepo, MemoryRepo, TaskRepo, new_ulid
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex

REPO_ROOT = Path(__file__).resolve().parents[2]
DIM = 4
U = np.array([1.0, 0.0, 0.0, 0.0], dtype="<f4")
CALLER = {"Authorization": "Bearer caller-a"}
CALLER_B = {"Authorization": "Bearer caller-b"}
ADMIN = {"Authorization": "Bearer admin-key"}
SIX = {"memory_id", "content", "type", "importance", "score", "source_ref"}
SIXTEEN = {
    "memory_id", "namespace", "user_id", "agent_id", "type", "content", "content_history",
    "importance", "tags", "state", "created_at", "last_seen_at", "source_ref",
    "source_task_id", "conflict_ref", "state_changed_at",
}
TEN = {"task_id", "namespace", "user_id", "agent_id", "status", "retry_count",
       "error_type", "last_error_at", "created_at", "retain_until"}


@pytest.fixture
def env(tmp_path):
    cfg = Config(
        internal={"mock": True}, embedding={"dim": DIM},
        namespaces={"declared": ["ns-a", "ns-b"]},
        keys=[{"key": "admin-key", "role": "admin"},
              {"key": "caller-a", "role": "caller", "namespace": "ns-a"},
              {"key": "caller-b", "role": "caller", "namespace": "ns-b"}],
        tokenizer={"name": "cl100k_base"},
    )
    clock = FakeClock(start_ms=1_700_000_000_000)
    store = Store(tmp_path / "http.db")
    gw = build_gateway(cfg, clock, store)
    index = VectorIndex(store, expected_dim=DIM)
    intake = Intake(store, cfg, clock)
    queue = TaskQueue(store, cfg)
    state = bootstrap.StartupState()
    app = create_app(state, store, cfg, clock, intake, queue,
                     gateway=gw, index_getter=lambda: index)
    with TestClient(app) as client:
        yield SimpleNamespace(cfg=cfg, clock=clock, store=store, gw=gw, index=index,
                              queue=queue, client=client, app=app)


@pytest.fixture
def seed(env, make_vector):
    def _seed(content="内容", *, ns="ns-a", user="u", agent="a", importance=0.5,
              mtype="project_context", cos=0.9, tags=None):
        tid = new_ulid(env.clock)
        TaskRepo(env.store).insert_task(
            task_id=tid, namespace=ns, user_id=user, agent_id=agent,
            content_hash=f"{abs(hash(content)) % 10**64:064d}", created_at=env.clock.now_ms(),
            messages=[{"role": "user", "text": content}])
        mid = new_ulid(env.clock)
        MemoryRepo(env.store).insert_memory(
            memory_id=mid, memory_type=mtype, content=content, importance=importance,
            source_ref={"session_id": tid, "message_locator": "msg[0]", "snippet": content,
                        "resolvable": True, "expired_at": None},
            source_task_id=tid, created_at=env.clock.now_ms(), last_seen_at=env.clock.now_ms(),
            namespace=ns, user_id=user, agent_id=agent, tags=tags)
        env.index.upsert(mid, make_vector(U, cos))
        return mid, tid
    return _seed


def _ok(resp):
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"data", "request_id"} and body["request_id"]
    return body["data"]


def _err(resp, status, code=None):
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert set(body) == {"error", "request_id"}
    assert set(body["error"]) == {"code", "message", "retryable"}
    if code:
        assert body["error"]["code"] == code
    return body["error"]


# ---------- 检索 ----------


def test_search_happy_six_fields(env, seed):
    seed("查询词目标")
    env.gw.provider.set_vector("查询词", U)
    data = _ok(env.client.get("/v1/search", params={"query": "查询词", "user_id": "u",
                                                    "agent_id": "a"}, headers=CALLER))
    assert set(data) == {"results", "degraded"}
    assert data["results"] and set(data["results"][0]) == SIX


def test_search_caller_explicit_state_403(env, seed):
    seed("状态反例")
    resp = env.client.get("/v1/search", params={"query": "状态反例", "user_id": "u",
                                                "agent_id": "a", "state": "active"}, headers=CALLER)
    err = _err(resp, 403, "forbidden")
    assert "state 过滤仅管理员 Key 可用" in err["message"]


def test_search_no_key_401(env):
    _err(env.client.get("/v1/search", params={"query": "q", "user_id": "u", "agent_id": "a"}),
         401, "unauthorized")


def test_search_top_k_51_400(env):
    _err(env.client.get("/v1/search", params={"query": "q", "user_id": "u", "agent_id": "a",
                                              "top_k": 51}, headers=CALLER), 400)


def test_get_core_happy(env, seed):
    seed("核心身份", mtype="preference_identity", importance=0.3)
    data = _ok(env.client.get("/v1/get_core", params={"user_id": "u", "agent_id": "a"},
                              headers=CALLER))
    assert set(data) == {"memories", "token_count"} and data["memories"]


def test_get_core_no_key_401(env):
    _err(env.client.get("/v1/get_core", params={"user_id": "u", "agent_id": "a"}), 401)


# ---------- 核心删除（D-A6 之一） ----------


def test_core_delete_happy(env, seed):
    mid, _ = seed("核心删除")
    data = _ok(env.client.delete(f"/v1/memories/{mid}",
                                 params={"user_id": "u", "agent_id": "a"}, headers=CALLER))
    assert set(data) == SIXTEEN and data["state"] == "deleted"


def test_core_delete_non_active_409(env, seed):
    mid, _ = seed("重复删除")
    env.client.delete(f"/v1/memories/{mid}", params={"user_id": "u", "agent_id": "a"},
                      headers=CALLER)
    _err(env.client.delete(f"/v1/memories/{mid}", params={"user_id": "u", "agent_id": "a"},
                           headers=CALLER), 409, "invalid_state")


def test_core_delete_cross_user_404(env, seed):
    mid, _ = seed("他人记忆", user="other")
    _err(env.client.delete(f"/v1/memories/{mid}", params={"user_id": "u", "agent_id": "a"},
                           headers=CALLER), 404)


# ---------- 用户维度四操作 ----------


def test_user_list_happy(env, seed):
    seed("用户列表")
    data = _ok(env.client.get("/v1/users/u/memories", headers=CALLER))
    assert set(data) == {"items", "pagination"} and data["pagination"]["total"] == 1


def test_user_list_caller_state_403(env):
    _err(env.client.get("/v1/users/u/memories", params={"state": "archived"}, headers=CALLER),
         403)


def test_user_get_happy(env, seed):
    mid, _ = seed("用户获取")
    data = _ok(env.client.get(f"/v1/users/u/memories/{mid}", headers=CALLER))
    assert set(data) == SIXTEEN


def test_user_get_cross_user_404(env, seed):
    mid, _ = seed("他人记忆", user="other")
    _err(env.client.get(f"/v1/users/u/memories/{mid}", headers=CALLER), 404)


def test_user_edit_happy_state_unchanged(env, seed):
    mid, _ = seed("用户编辑")
    data = _ok(env.client.patch(f"/v1/users/u/memories/{mid}", json={"importance": 0.9},
                                headers=CALLER))
    assert data["importance"] == 0.9 and data["state"] == "active"


def test_user_edit_whitelist_400(env, seed):
    mid, _ = seed("白名单反例")
    _err(env.client.patch(f"/v1/users/u/memories/{mid}", json={"state": "archived"},
                          headers=CALLER), 400)


def test_user_delete_happy_and_repeat_409(env, seed):
    mid, _ = seed("用户删除")
    data = _ok(env.client.delete(f"/v1/users/u/memories/{mid}", headers=CALLER))
    assert data["state"] == "deleted"
    _err(env.client.delete(f"/v1/users/u/memories/{mid}", headers=CALLER), 409)


# ---------- 管理端 ----------


def test_whoami_happy_and_caller_403(env):
    assert _ok(env.client.get("/admin/whoami", headers=ADMIN)) == {"role": "admin"}
    _err(env.client.get("/admin/whoami", headers=CALLER), 403)


def test_namespaces_happy_and_caller_403(env):
    data = _ok(env.client.get("/admin/namespaces", headers=ADMIN))
    assert data == {"namespaces": ["ns-a", "ns-b"]}
    _err(env.client.get("/admin/namespaces", headers=CALLER), 403)


def test_admin_list_four_states_and_caller_403(env, seed):
    mids = [seed(f"治理{i}")[0] for i in range(4)]
    lifecycle.transition(env.store, env.clock, mids[1], "superseded")
    lifecycle.transition(env.store, env.clock, mids[2], "archived")
    lifecycle.delete(env.store, env.clock, mids[3])
    data = _ok(env.client.get("/admin/memories", headers=ADMIN))
    assert {i["state"] for i in data["items"]} == {"active", "superseded", "archived", "deleted"}
    _err(env.client.get("/admin/memories", headers=CALLER), 403)


def test_admin_list_page_size_101_400(env):
    _err(env.client.get("/admin/memories", params={"page_size": 101}, headers=ADMIN), 400)


def test_admin_detail_happy_16_and_missing_404(env, seed):
    mid, _ = seed("治理明细")
    data = _ok(env.client.get(f"/admin/memories/{mid}", headers=ADMIN))
    assert set(data) == SIXTEEN
    _err(env.client.get(f"/admin/memories/{'X' * 26}", headers=ADMIN), 404)


def test_admin_edit_happy_and_caller_403(env, seed):
    mid, _ = seed("治理编辑")
    data = _ok(env.client.patch(f"/admin/memories/{mid}", json={"content": "改后"},
                                headers=ADMIN))
    assert data["content"] == "改后"
    _err(env.client.patch(f"/admin/memories/{mid}", json={"content": "x"}, headers=CALLER), 403)


def test_admin_delete_happy_and_caller_403(env, seed):
    mid, _ = seed("治理删除")
    data = _ok(env.client.delete(f"/admin/memories/{mid}", headers=ADMIN))
    assert data["state"] == "deleted"
    mid2, _ = seed("治理删除二")
    _err(env.client.delete(f"/admin/memories/{mid2}", headers=CALLER), 403)


def test_restore_happy_deleted_409_caller_403(env, seed):
    mid, _ = seed("恢复验证")
    lifecycle.transition(env.store, env.clock, mid, "superseded")
    data = _ok(env.client.post(f"/admin/memories/{mid}/restore", headers=ADMIN))
    assert data["state"] == "active"
    lifecycle.delete(env.store, env.clock, mid)
    _err(env.client.post(f"/admin/memories/{mid}/restore", headers=ADMIN), 409)  # deleted 不可恢复
    _err(env.client.post(f"/admin/memories/{mid}/restore", headers=CALLER), 403)


def test_source_happy_expired_caller_403(env, seed):
    mid, tid = seed("溯源验证")
    data = _ok(env.client.get(f"/admin/memories/{mid}/source", headers=ADMIN))
    assert data["expired"] is False and data["messages"]
    TaskRepo(env.store).update_task(tid, {"messages": None})
    data2 = _ok(env.client.get(f"/admin/memories/{mid}/source", headers=ADMIN))
    assert data2["expired"] is True and data2["messages"] is None  # AC-024-4
    _err(env.client.get(f"/admin/memories/{mid}/source", headers=CALLER), 403)


def test_conflicts_happy_four_elements_caller_403(env, seed):
    old, _ = seed("冲突旧")
    new, new_tid = seed("冲突新")
    lifecycle.transition(env.store, env.clock, old, "superseded")
    ConflictRepo(env.store).insert_conflict_record(
        record_id=new_ulid(env.clock), new_memory_id=new, old_memory_id=old,
        basis_source_ref={"session_id": new_tid, "message_locator": "msg[0]",
                          "snippet": "冲突新", "resolvable": True, "expired_at": None},
        decided_at=env.clock.now_ms())
    data = _ok(env.client.get(f"/admin/memories/{new}/conflicts", headers=ADMIN))
    rec = data["records"][0]
    assert {"new_memory_id", "old_memory_id", "basis_source_ref", "decided_at"} <= set(rec)
    _err(env.client.get(f"/admin/memories/{new}/conflicts", headers=CALLER), 403)


def test_admin_tasks_happy_filter_and_caller_403(env, seed):
    _, tid = seed("失败任务")
    TaskRepo(env.store).update_task(tid, {"status": "failed", "error_type": "http_5xx"})
    seed("成功任务")
    data = _ok(env.client.get("/admin/tasks", params={"status": "failed"}, headers=ADMIN))
    assert data["pagination"]["total"] == 1
    item = data["items"][0]
    assert set(item) == TEN and "messages" not in item
    assert item["error_type"] == "http_5xx"  # 存储码原样
    _err(env.client.get("/admin/tasks", headers=CALLER), 403)


def test_admin_tasks_invalid_status_400(env):
    _err(env.client.get("/admin/tasks", params={"status": "cancelled"}, headers=ADMIN), 400)


def test_rerun_happy_non_failed_409_caller_403_bad_ulid_400(env, seed):
    _, tid = seed("重跑任务")
    TaskRepo(env.store).update_task(tid, {"status": "failed"})
    data = _ok(env.client.post(f"/admin/tasks/{tid}/rerun", headers=ADMIN))
    assert data == {"task_id": tid, "status": "pending"}
    _err(env.client.post(f"/admin/tasks/{tid}/rerun", headers=ADMIN), 409)  # 已 pending
    _err(env.client.post(f"/admin/tasks/{tid}/rerun", headers=CALLER), 403)
    _err(env.client.post("/admin/tasks/not-a-ulid/rerun", headers=ADMIN), 400)


# ---------- 覆盖率与包络 ----------


def test_openapi_20_operations_all_implemented(env):
    """端点覆盖率：openapi 16 paths / 20 operations 全部有实现（解析比对，防清单漂移）。"""
    spec = yaml.safe_load((REPO_ROOT / "docs" / "04-api" / "openapi.yaml").read_text(encoding="utf-8"))
    expected = set()
    for path, item in spec["paths"].items():
        for method in item:
            if method in ("get", "post", "patch", "delete", "put"):
                expected.add((path, method.upper()))
    assert len(expected) == 20  # 16 paths / 20 operations
    actual = set()
    for route in env.app.routes:
        methods = getattr(route, "methods", None)
        if methods and getattr(route, "path", "").startswith(("/v1", "/admin")):
            for m in methods:
                if m in ("GET", "POST", "PATCH", "DELETE", "PUT"):
                    actual.add((route.path, m))
    assert expected == actual  # 20/20，不多不少


def test_error_envelope_request_id_consistent(env):
    resp = env.client.get("/v1/search", params={"query": "q", "user_id": "u", "agent_id": "a"})
    body = resp.json()
    assert body["request_id"] and body["error"]["retryable"] is False  # 401 不可重试


def test_ac015_2_tag_edit_hit_within_one_request(env, seed):
    """AC-015-2（00-需求文档.md:294，T4.2 补缺口）：人工改标签后 ≤1 个请求内
    按新标签筛选可命中、按旧标签筛选不再命中。"""
    mid, _ = seed("标签即时生效", tags=["旧标签"])
    r = env.client.patch(f"/admin/memories/{mid}", json={"tags": ["新标签"]}, headers=ADMIN)
    assert r.status_code == 200
    # 修改后的第 1 个筛选请求即命中新标签
    hit = _ok(env.client.get("/admin/memories", params={"tag": "新标签"}, headers=ADMIN))
    assert mid in {i["memory_id"] for i in hit["items"]}
    # 旧标签不再命中
    miss = _ok(env.client.get("/admin/memories", params={"tag": "旧标签"}, headers=ADMIN))
    assert mid not in {i["memory_id"] for i in miss["items"]}