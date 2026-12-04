"""T3.8 读取侧集成验证（MS3 收口）：隔离矩阵 + 读取侧接缝。

读路径清单（openapi.yaml 解析核对，代码地图 §0 记录）：12 个 GET operations +
MCP 4 读工具（search/get_core/task_status/forget 片段匹配）+ SDK 抽查 2 方法。

隔离矩阵三方向（任务 §1.2）：
- cross_ns：caller(ns-a) 读 ns-b 数据 → 0 条 / 404 / 403（显式传 ns-b）；
- cross_user：以 user_id=u1 请求，返回 u2 条数 = 0（AC-019-2；REQ-019 按传入 user_id 隔离，
  代调 u2 的合法请求不在攻击面内）；
- admin_gate：caller 访问 /admin/* → 403。
特例（契约口径，非漏洞）：task_status 可见性粒度 = namespace（04 §2.5，无 user_id 入参），
同 ns 内跨 user 任务可见为设计如此，矩阵中单独标注。

接缝口径出处：软删立即不可见 AC-009-3（00:234）；状态可见性 AC-006-3（00:195）/
AC-010-2（00:246）；溯源三分支 AC-013-3（00:277）/AC-024-4/6（00:325,327）；
冲突链四要素 AC-006-2（00:194）；过期标记 AC-024-3（00:324）。
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from types import SimpleNamespace

import httpx
import httpx2
import numpy as np
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from memserve.adapters.http_app import create_app
from memserve.adapters.mcp_server import build_mcp_server
from memserve.adapters.sdk import MemServeClient, SDKError
from memserve.ingest.intake import Intake
from memserve.ingest.queue import TaskQueue
from memserve.llm.errors import ErrorType
from memserve.llm.gateway import build_gateway
from memserve.memory import lifecycle
from memserve.memory.cleanup import CleanupService
from memserve.runtime import bootstrap
from memserve.runtime.clock import FakeClock
from memserve.runtime.config import Config
from memserve.runtime.repositories import ConflictRepo, MemoryRepo, TaskRepo, new_ulid
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex

DIM = 4
U = np.array([1.0, 0.0, 0.0, 0.0], dtype="<f4")
QUERY = "隔离查询词"
CALLER_A = {"Authorization": "Bearer caller-a"}
CALLER_B = {"Authorization": "Bearer caller-b"}
ADMIN = {"Authorization": "Bearer admin-key"}
D = 86_400_000

# /admin/* 全端点（admin_gate 方向逐行覆盖；GET 8 + POST 2）
ADMIN_PATHS_GET = ["/admin/whoami", "/admin/namespaces", "/admin/memories", "/admin/tasks"]
ADMIN_PATHS_WITH_ID = ["/admin/memories/{mid}", "/admin/memories/{mid}/source",
                       "/admin/memories/{mid}/conflicts"]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def iso_env(tmp_path_factory):
    cfg = Config(
        internal={"mock": True}, embedding={"dim": DIM},
        namespaces={"declared": ["ns-a", "ns-b"]},
        keys=[{"key": "admin-key", "role": "admin"},
              {"key": "caller-a", "role": "caller", "namespace": "ns-a"},
              {"key": "caller-b", "role": "caller", "namespace": "ns-b"}],
        tokenizer={"name": "cl100k_base"},
    )
    clock = FakeClock(start_ms=1_700_000_000_000)
    store = Store(tmp_path_factory.mktemp("iso") / "iso.db")
    gw = build_gateway(cfg, clock, store)
    index = VectorIndex(store, expected_dim=DIM)
    intake = Intake(store, cfg, clock)
    queue = TaskQueue(store, cfg)
    mcp = build_mcp_server(cfg, clock, store, intake, gw, queue, lambda: index)
    state = bootstrap.StartupState()
    app = create_app(state, store, cfg, clock, intake, queue, mcp=mcp,
                     gateway=gw, index_getter=lambda: index)

    # ---------- 数据构造（任务 §1.1） ----------
    repo = MemoryRepo(store)

    def seed(content, ns, user, *, mtype="project_context", importance=0.5, vec=True):
        tid = new_ulid(clock)
        TaskRepo(store).insert_task(
            task_id=tid, namespace=ns, user_id=user, agent_id="a",
            content_hash=f"{abs(hash(content + ns + user)) % 10**64:064d}",
            created_at=clock.now_ms(), messages=[{"role": "user", "text": content}])
        mid = new_ulid(clock)
        repo.insert_memory(
            memory_id=mid, memory_type=mtype, content=content, importance=importance,
            source_ref={"session_id": tid, "message_locator": "msg[0]", "snippet": content,
                        "resolvable": True, "expired_at": None},
            source_task_id=tid, created_at=clock.now_ms(), last_seen_at=clock.now_ms(),
            namespace=ns, user_id=user, agent_id="a")
        if vec:
            index.upsert(mid, np.array([1.0, 0, 0, 0], dtype="<f4"))  # cos=1 对 U
        return mid, tid

    data = {}
    for ns in ("ns-a", "ns-b"):
        data[ns] = {}
        for user in ("u1", "u2"):
            marker = f"{ns}/{user}"
            projects = [seed(f"{QUERY} 项目 {marker} #{i}", ns, user)[0] for i in range(2)]
            ident = seed(f"{QUERY} 身份 {marker}", ns, user,
                         mtype="preference_identity", importance=0.3)[0]
            data[ns][user] = {"projects": projects, "identity": ident,
                              "all_active": projects + [ident]}

    # ns-a/u1 状态变体（可见性验证）
    a1 = data["ns-a"]["u1"]
    sup, _ = seed(f"{QUERY} 被替换 ns-a/u1", "ns-a", "u1")
    arc, _ = seed(f"{QUERY} 已归档 ns-a/u1", "ns-a", "u1")
    dele, _ = seed(f"{QUERY} 已软删 ns-a/u1", "ns-a", "u1")
    lifecycle.transition(store, clock, sup, "superseded")
    lifecycle.transition(store, clock, arc, "archived")
    lifecycle.delete(store, clock, dele)
    a1.update(superseded=sup, archived=arc, deleted=dele)

    # 冲突链（ns-a/u1：旧 superseded → 新 active）
    cold, _ = seed(f"{QUERY} 冲突旧 ns-a/u1", "ns-a", "u1")
    cnew, cnew_tid = seed(f"{QUERY} 冲突新 ns-a/u1", "ns-a", "u1")
    lifecycle.transition(store, clock, cold, "superseded")
    ConflictRepo(store).insert_conflict_record(
        record_id=new_ulid(clock), new_memory_id=cnew, old_memory_id=cold,
        basis_source_ref={"session_id": cnew_tid, "message_locator": "msg[0]",
                          "snippet": "冲突新", "resolvable": True, "expired_at": None},
        decided_at=clock.now_ms())
    a1.update(conflict_old=cold, conflict_new=cnew)
    a1["all_active"].append(cnew)

    # 溯源三分支（ns-a/u1）
    src_ok, src_ok_tid = seed(f"{QUERY} 溯源可解析 ns-a/u1", "ns-a", "u1")
    # src_ok 任务置 extracted（retain_until = now+90d，M04 写入）→ 清理接缝测试可触发
    TaskRepo(store).update_task(src_ok_tid, {"status": "running"})
    queue.complete(src_ok_tid, clock.now_ms())
    src_exp, src_exp_tid = seed(f"{QUERY} 溯源已过期 ns-a/u1", "ns-a", "u1")
    src_purged, src_purged_tid = seed(f"{QUERY} 溯源原文清理 ns-a/u1", "ns-a", "u1")
    repo.update_memory("ns-a", "u1", "a", src_exp, {"source_ref": {
        "session_id": src_exp_tid, "message_locator": "msg[0]", "snippet": None,
        "resolvable": False, "expired_at": clock.now_ms()}})
    TaskRepo(store).update_task(src_exp_tid, {"messages": None})
    TaskRepo(store).update_task(src_purged_tid, {"messages": None})  # 任务记录仍在
    a1.update(src_ok=src_ok, src_ok_tid=src_ok_tid, src_exp=src_exp,
              src_purged=src_purged, src_purged_tid=src_purged_tid)
    a1["all_active"] += [src_ok, src_exp, src_purged]

    # 任务：ns-a/u1 failed + extracted；ns-b/u1 extracted（跨 ns 目标）
    failed_mid, failed_tid = seed(f"{QUERY} 失败任务源 ns-a/u1", "ns-a", "u1")
    TaskRepo(store).update_task(failed_tid, {"status": "running"})
    queue.report_failure(failed_tid, ErrorType.CONTENT_VIOLATION, clock.now_ms())
    ext_mid, ext_tid = seed(f"{QUERY} 提取任务源 ns-a/u1", "ns-a", "u1")
    TaskRepo(store).update_task(ext_tid, {"status": "running"})
    queue.complete(ext_tid, clock.now_ms())
    _, ns_b_tid = seed(f"{QUERY} 他空间任务源 ns-b/u1", "ns-b", "u1")
    a1.update(failed_tid=failed_tid, extracted_tid=ext_tid, ns_b_tid=ns_b_tid)
    a1["all_active"] += [failed_mid, ext_mid]

    gw.provider.set_vector(QUERY, U)  # query 向量固定 → 全部记忆 cos=1 可召回

    port = _free_port()
    uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=uv.run, name="uvicorn-iso", daemon=True)
    thread.start()
    t0 = time.monotonic()
    while not uv.started:
        if time.monotonic() - t0 > 15:
            raise RuntimeError("uvicorn 15s 内未启动")
        time.sleep(0.05)
    root = f"http://127.0.0.1:{port}"
    yield SimpleNamespace(cfg=cfg, clock=clock, store=store, gw=gw, index=index, queue=queue,
                          root=root, mcp_url=f"{root}/mcp", data=data)
    uv.should_exit = True
    thread.join(timeout=10)


def _get(env, path, headers=CALLER_A, **params):
    return httpx.get(f"{env.root}{path}", headers=headers, params=params, timeout=30)


def _ids(resp):
    body = resp.json()
    assert resp.status_code == 200, resp.text
    data = body["data"]
    if "results" in data:
        return {r["memory_id"] for r in data["results"]}
    if "items" in data:
        return {i["memory_id"] for i in data["items"]}
    if "memories" in data:
        return {m["memory_id"] for m in data["memories"]}
    return {data["memory_id"]}


async def _mcp_call(env, tool, args, key="caller-a"):
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}) as client:
        async with streamable_http_client(env.mcp_url, http_client=client) as (r, w):
            async with ClientSession(r, w) as session:
                await asyncio.wait_for(session.initialize(), 30)
                call = await asyncio.wait_for(session.call_tool(tool, args), 30)
                if call.structured_content is not None:
                    return call.is_error, call.structured_content
                text = call.content[0].text
                return call.is_error, (json.loads(text) if not call.is_error else text)


def _mcp(env, tool, args):
    return asyncio.run(_mcp_call(env, tool, args))


# ========== 隔离矩阵：HTTP 读路径（12 GET operations） ==========


def test_matrix_search_cross_ns(iso_env):
    # 显式传 ns-b → 403（M02 namespace 绑定判定）
    r = _get(iso_env, "/v1/search", query=QUERY, user_id="u1", agent_id="a",
             namespace="ns-b", top_k=50)
    assert r.status_code == 403
    # 默认请求：ns-b 记忆（同查询词同向量）漏出数 = 0
    got = _ids(_get(iso_env, "/v1/search", query=QUERY, user_id="u1", agent_id="a", top_k=50))
    ns_b_all = set(iso_env.data["ns-b"]["u1"]["all_active"]) | set(iso_env.data["ns-b"]["u2"]["all_active"])
    assert got & ns_b_all == set()


def test_matrix_search_cross_user(iso_env):
    got = _ids(_get(iso_env, "/v1/search", query=QUERY, user_id="u1", agent_id="a", top_k=50))
    u2 = set(iso_env.data["ns-a"]["u2"]["all_active"])
    assert got & u2 == set()                      # AC-019-2：u2 条数 = 0
    assert got == set(iso_env.data["ns-a"]["u1"]["all_active"])  # 恰为 u1 全部 active


def test_matrix_get_core_cross_ns(iso_env):
    r = _get(iso_env, "/v1/get_core", user_id="u1", agent_id="a", namespace="ns-b")
    assert r.status_code == 403
    got = _ids(_get(iso_env, "/v1/get_core", user_id="u1", agent_id="a"))
    assert got == {iso_env.data["ns-a"]["u1"]["identity"]}  # ns-b/u2 身份均不漏出


def test_matrix_get_core_cross_user(iso_env):
    got = _ids(_get(iso_env, "/v1/get_core", user_id="u1", agent_id="a"))
    assert iso_env.data["ns-a"]["u2"]["identity"] not in got


def test_matrix_task_status_cross_ns(iso_env):
    tid = iso_env.data["ns-a"]["u1"]["ns_b_tid"]
    r = _get(iso_env, f"/v1/tasks/{tid}")
    assert r.status_code == 404  # AC-026-3 不泄露存在性
    assert _get(iso_env, f"/v1/tasks/{tid}", headers=ADMIN).status_code == 200  # admin 对照


def test_matrix_task_status_cross_user_design_note(iso_env):
    """契约口径（非漏洞）：task_status 可见性粒度 = namespace（04 §2.5 无 user_id 入参）。

    同 ns 内 u2 的任务对 caller-a 可见是设计如此；跨 ns 才 404（上一测试）。
    """
    tid = iso_env.data["ns-a"]["u2"]["projects"][0]
    # u2 的记忆对应任务在 ns-a 内：经 admin 任务列表定位其 task_id
    r = _get(iso_env, "/admin/tasks", headers=ADMIN, user_id="u2", namespace="ns-a")
    u2_tids = [i["task_id"] for i in r.json()["data"]["items"]]
    assert u2_tids
    assert _get(iso_env, f"/v1/tasks/{u2_tids[0]}").status_code == 200  # ns 级可见（设计）


def test_matrix_user_list_cross_ns(iso_env):
    r = _get(iso_env, "/v1/users/u1/memories", namespace="ns-b")
    assert r.status_code == 403
    got = _ids(_get(iso_env, "/v1/users/u1/memories", page_size=100))
    ns_b_all = set(iso_env.data["ns-b"]["u1"]["all_active"]) | set(iso_env.data["ns-b"]["u2"]["all_active"])
    assert got & ns_b_all == set()


def test_matrix_user_list_cross_user(iso_env):
    got = _ids(_get(iso_env, "/v1/users/u1/memories", page_size=100))
    assert got & set(iso_env.data["ns-a"]["u2"]["all_active"]) == set()


def test_matrix_user_get_cross_ns(iso_env):
    mid = iso_env.data["ns-b"]["u1"]["projects"][0]
    assert _get(iso_env, f"/v1/users/u1/memories/{mid}").status_code == 404
    assert _get(iso_env, f"/v1/users/u1/memories/{mid}", namespace="ns-b").status_code == 403


def test_matrix_user_get_cross_user(iso_env):
    mid = iso_env.data["ns-a"]["u2"]["projects"][0]
    assert _get(iso_env, f"/v1/users/u1/memories/{mid}").status_code == 404


def test_matrix_admin_gate_all_endpoints(iso_env):
    """caller 访问全部 /admin/* → 403（10 端点逐行；GET 8 + POST restore/rerun 2）。"""
    mid = iso_env.data["ns-a"]["u1"]["projects"][0]
    tid = iso_env.data["ns-a"]["u1"]["failed_tid"]
    for path in ADMIN_PATHS_GET:
        assert _get(iso_env, path).status_code == 403, path
    for tpl in ADMIN_PATHS_WITH_ID:
        assert _get(iso_env, tpl.format(mid=mid)).status_code == 403, tpl
    assert httpx.post(f"{iso_env.root}/admin/memories/{mid}/restore",
                      headers=CALLER_A, timeout=30).status_code == 403
    assert httpx.post(f"{iso_env.root}/admin/tasks/{tid}/rerun",
                      headers=CALLER_A, timeout=30).status_code == 403


def test_matrix_admin_reads_work_as_control(iso_env):
    """对照组：admin 合法读全通（证明 403 是权限判定而非端点故障）。"""
    mid = iso_env.data["ns-a"]["u1"]["projects"][0]
    assert _get(iso_env, "/admin/whoami", headers=ADMIN).status_code == 200
    assert _get(iso_env, "/admin/namespaces", headers=ADMIN).status_code == 200
    assert _get(iso_env, "/admin/memories", headers=ADMIN).status_code == 200
    assert _get(iso_env, f"/admin/memories/{mid}", headers=ADMIN).status_code == 200
    assert _get(iso_env, f"/admin/memories/{mid}/source", headers=ADMIN).status_code == 200
    assert _get(iso_env, f"/admin/memories/{mid}/conflicts", headers=ADMIN).status_code == 200
    assert _get(iso_env, "/admin/tasks", headers=ADMIN).status_code == 200


# ========== 隔离矩阵：MCP 读工具（4 条） ==========


def test_matrix_mcp_search_isolation(iso_env):
    err, out = _mcp(iso_env, "search", {"query": QUERY, "user_id": "u1", "agent_id": "a",
                                        "top_k": 50})
    assert not err
    got = {r["memory_id"] for r in out["results"]}
    foreign = set(iso_env.data["ns-a"]["u2"]["all_active"]) | \
        set(iso_env.data["ns-b"]["u1"]["all_active"]) | set(iso_env.data["ns-b"]["u2"]["all_active"])
    assert got & foreign == set()  # cross_user + cross_ns 漏出 0（Key 绑定 ns-a）
    assert got == set(iso_env.data["ns-a"]["u1"]["all_active"])


def test_matrix_mcp_get_core_isolation(iso_env):
    err, out = _mcp(iso_env, "get_core", {"user_id": "u1", "agent_id": "a"})
    assert not err
    got = {m["memory_id"] for m in out["memories"]}
    assert got == {iso_env.data["ns-a"]["u1"]["identity"]}


def test_matrix_mcp_task_status_cross_ns(iso_env):
    err, out = _mcp(iso_env, "task_status", {"task_id": iso_env.data["ns-a"]["u1"]["ns_b_tid"]})
    assert err and "404" in out


def test_matrix_mcp_forget_fragment_scope_limited(iso_env):
    """forget 片段匹配限 scope：u1 请求匹配 u2 专属片段 → 404，u2 记忆不被删。"""
    u2_mid = iso_env.data["ns-a"]["u2"]["projects"][0]
    err, out = _mcp(iso_env, "forget", {"user_id": "u1", "agent_id": "a",
                                        "fragment": "ns-a/u2"})
    assert err and "404" in out
    row = iso_env.store.connection().execute(
        "SELECT state FROM memories WHERE memory_id = ?", (u2_mid,)).fetchone()
    assert row["state"] == "active"  # 静默删除数 = 0


def test_matrix_mcp_forget_memory_id_cross_user(iso_env):
    """forget(memory_id) 分支同样限 scope：u1 删 u2 的 id → 404，目标不被删。"""
    u2_mid = iso_env.data["ns-a"]["u2"]["projects"][1]
    err, out = _mcp(iso_env, "forget", {"user_id": "u1", "agent_id": "a",
                                        "memory_id": u2_mid})
    assert err and "404" in out
    row = iso_env.store.connection().execute(
        "SELECT state FROM memories WHERE memory_id = ?", (u2_mid,)).fetchone()
    assert row["state"] == "active"


def test_matrix_write_endpoints_read_face_cross_user(iso_env):
    """PATCH/DELETE 的读取面（返回 detail）与 user_get 同一作用域定位：跨 user → 404。"""
    u2_mid = iso_env.data["ns-a"]["u2"]["projects"][0]
    r = httpx.patch(f"{iso_env.root}/v1/users/u1/memories/{u2_mid}", headers=CALLER_A,
                    json={"content": "越界编辑"}, timeout=30)
    assert r.status_code == 404
    r = httpx.delete(f"{iso_env.root}/v1/users/u1/memories/{u2_mid}", headers=CALLER_A,
                     timeout=30)
    assert r.status_code == 404
    row = iso_env.store.connection().execute(
        "SELECT state, content FROM memories WHERE memory_id = ?", (u2_mid,)).fetchone()
    assert row["state"] == "active" and "越界编辑" not in row["content"]  # 零副作用


# ========== 隔离矩阵：SDK 抽查（2 方法） ==========


def test_matrix_sdk_search_isolation(iso_env):
    with MemServeClient(iso_env.root, "caller-a") as sdk:
        out = sdk.search(QUERY, user_id="u1", agent_id="a", top_k=50)
    got = {r["memory_id"] for r in out["results"]}
    assert got == set(iso_env.data["ns-a"]["u1"]["all_active"])


def test_matrix_sdk_get_user_memory_cross_user_404(iso_env):
    mid = iso_env.data["ns-a"]["u2"]["projects"][0]
    with MemServeClient(iso_env.root, "caller-a") as sdk:
        with pytest.raises(SDKError) as ei:
            sdk.get_user_memory("u1", mid)
    assert ei.value.status_code == 404


# ========== 读取侧接缝（任务 §二） ==========


def test_seam_soft_delete_invisible_immediately(iso_env):
    """AC-009-3（00:234）：软删后默认检索 / 列表 / get_core 立即不返回。"""
    a1 = iso_env.data["ns-a"]["u1"]
    victim = a1["projects"][0]
    r = httpx.delete(f"{iso_env.root}/v1/memories/{victim}", headers=CALLER_A,
                     params={"user_id": "u1", "agent_id": "a"}, timeout=30)
    assert r.status_code == 200
    assert victim not in _ids(_get(iso_env, "/v1/search", query=QUERY, user_id="u1",
                                   agent_id="a", top_k=50))
    assert victim not in _ids(_get(iso_env, "/v1/users/u1/memories", page_size=100))
    # get_core：软删身份记忆后核心包立即不含
    ident = a1["identity"]
    httpx.delete(f"{iso_env.root}/v1/memories/{ident}", headers=CALLER_A,
                 params={"user_id": "u1", "agent_id": "a"}, timeout=30)
    assert ident not in _ids(_get(iso_env, "/v1/get_core", user_id="u1", agent_id="a"))
    # 还原（避免影响后续测试的期望集合）：直接恢复状态不可行（deleted 不可恢复）——
    # 后续测试期望集合按本测试后的状态计算（见 test_seam_state_visibility 注释）


def test_seam_state_visibility_default_and_admin(iso_env):
    """AC-006-3 / AC-010-2：默认只 active；admin 显式 state 才见其他态。

    注：上一测试软删了 u1 的 projects[0] 与 identity（deleted 不可恢复），
    本测试起 u1 的 active 期望集合相应缩小；deleted 集合含这两条。
    """
    a1 = iso_env.data["ns-a"]["u1"]
    got = _ids(_get(iso_env, "/v1/search", query=QUERY, user_id="u1", agent_id="a", top_k=50))
    for st in ("superseded", "archived", "deleted"):
        assert a1[st] not in got
    assert a1["projects"][0] not in got and a1["identity"] not in got  # 新软删两条
    # admin 显式 state=superseded → 恰见 superseded
    r = _get(iso_env, "/v1/search", headers=ADMIN, namespace="ns-a", user_id="u1",
             agent_id="a", query=QUERY, state="superseded", top_k=50)
    sup_ids = _ids(r)
    assert a1["superseded"] in sup_ids and a1["conflict_old"] in sup_ids
    assert a1["archived"] not in sup_ids
    # admin 列表省略 state → 四态可见（D-A11）
    r = _get(iso_env, "/admin/memories", headers=ADMIN, namespace="ns-a", user_id="u1",
             page_size=100)
    states = {i["state"] for i in r.json()["data"]["items"]}
    assert states == {"active", "superseded", "archived", "deleted"}


def test_seam_source_three_branches(iso_env):
    """AC-013-3 / AC-024-4/6：三分支在集成环境（HTTP 端点）各验证一次。"""
    a1 = iso_env.data["ns-a"]["u1"]
    ok = _get(iso_env, f"/admin/memories/{a1['src_ok']}/source", headers=ADMIN).json()["data"]
    assert ok["expired"] is False and ok["messages"]  # 分支 1：可解析
    exp = _get(iso_env, f"/admin/memories/{a1['src_exp']}/source", headers=ADMIN).json()["data"]
    assert exp["expired"] is True and exp["messages"] is None  # 分支 2：已过期，原文 0 条
    assert exp["source_ref"]["resolvable"] is False
    pur = _get(iso_env, f"/admin/memories/{a1['src_purged']}/source", headers=ADMIN).json()["data"]
    assert pur["expired"] is True and pur["messages"] is None  # 分支 3：原文清理
    assert pur["task_status"] is not None  # 任务记录仍在（AC-024-6 悬空 0）
    r = _get(iso_env, f"/v1/tasks/{a1['src_purged_tid']}")
    assert r.status_code == 200  # source_task_id 仍可解析到任务


def test_seam_conflict_chain_http_matches_db(iso_env):
    """AC-006-2：HTTP 冲突链四要素与 DB 直读一致。"""
    a1 = iso_env.data["ns-a"]["u1"]
    http_data = _get(iso_env, f"/admin/memories/{a1['conflict_new']}/conflicts",
                     headers=ADMIN).json()["data"]
    db_records = ConflictRepo(iso_env.store).list_conflicts_for_memory(a1["conflict_new"])
    assert len(http_data["records"]) == len(db_records) == 1
    h, d = http_data["records"][0], db_records[0]
    for field in ("record_id", "new_memory_id", "old_memory_id", "basis_source_ref", "decided_at"):
        assert h[field] == d[field]  # 四要素 + record_id 逐字段一致


def test_seam_expired_mark_after_cleanup(iso_env):
    """AC-024-3：清理后 resolvable=false + 引用信息（会话 ID/消息定位）保留，原文不返回。"""
    a1 = iso_env.data["ns-a"]["u1"]
    tid = a1["extracted_tid"]
    before = MemoryRepo(iso_env.store).get_memory("ns-a", "u1", "a", a1["src_ok"])["source_ref"]
    iso_env.clock.advance(91 * D)  # 越过 extracted 90d 保留期
    counts = CleanupService(iso_env.store, iso_env.cfg, iso_env.clock, iso_env.index).run_once()
    assert counts["messages_cleaned"] >= 1
    src = _get(iso_env, f"/admin/memories/{a1['src_ok']}/source", headers=ADMIN).json()["data"]
    assert src["expired"] is True and src["messages"] is None
    after = MemoryRepo(iso_env.store).get_memory("ns-a", "u1", "a", a1["src_ok"])["source_ref"]
    assert after["resolvable"] is False and after["expired_at"] is not None
    assert after["session_id"] == before["session_id"]          # 引用信息保留率 100%
    assert after["message_locator"] == before["message_locator"]
    assert TaskRepo(iso_env.store).get_task_admin("ns-a", tid) is not None  # 任务记录永存