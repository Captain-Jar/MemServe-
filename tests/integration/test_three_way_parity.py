"""T3.7 三端对等矩阵（AC-001-1 / 001-3 / 001-8）：MCP / HTTP / SDK × add / search / get_core / delete。

12 格每格至少一次真实调用且成功：uvicorn 主进程线程内启动完整装配（20 端点 + /mcp 挂载），
SDK 走 httpx，MCP 走 streamable HTTP 客户端，HTTP 走 httpx 直调。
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
from memserve.adapters.sdk import MemServeClient
from memserve.ingest.intake import Intake
from memserve.ingest.queue import TaskQueue
from memserve.llm.gateway import build_gateway
from memserve.runtime import bootstrap
from memserve.runtime.clock import FakeClock
from memserve.runtime.config import Config
from memserve.runtime.repositories import MemoryRepo, TaskRepo, new_ulid
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex

DIM = 4
U = np.array([1.0, 0.0, 0.0, 0.0], dtype="<f4")
SIX = {"memory_id", "content", "type", "importance", "score", "source_ref"}
FIVE = {"memory_id", "content", "type", "importance", "source_ref"}
KEY = "caller-a"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def parity_env(tmp_path_factory):
    cfg = Config(
        internal={"mock": True}, embedding={"dim": DIM},
        namespaces={"declared": ["ns-a"]},
        keys=[{"key": KEY, "role": "caller", "namespace": "ns-a"}],
        tokenizer={"name": "cl100k_base"},
    )
    clock = FakeClock(start_ms=1_700_000_000_000)
    store = Store(tmp_path_factory.mktemp("parity") / "parity.db")
    gw = build_gateway(cfg, clock, store)
    index = VectorIndex(store, expected_dim=DIM)
    intake = Intake(store, cfg, clock)
    queue = TaskQueue(store, cfg)
    mcp = build_mcp_server(cfg, clock, store, intake, gw, queue, lambda: index)
    state = bootstrap.StartupState()
    app = create_app(state, store, cfg, clock, intake, queue, mcp=mcp,
                     gateway=gw, index_getter=lambda: index)
    port = _free_port()
    uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=uv.run, name="uvicorn-parity", daemon=True)
    thread.start()
    t0 = time.monotonic()
    while not uv.started:
        if time.monotonic() - t0 > 15:
            raise RuntimeError("uvicorn 15s 内未启动")
        time.sleep(0.05)
    root = f"http://127.0.0.1:{port}"
    yield SimpleNamespace(cfg=cfg, clock=clock, store=store, gw=gw, index=index,
                          root=root, mcp_url=f"{root}/mcp")
    uv.should_exit = True
    thread.join(timeout=10)


@pytest.fixture
def seed(parity_env, make_vector):
    def _seed(content, *, mtype="project_context", importance=0.5, cos=0.9):
        tid = new_ulid(parity_env.clock)
        TaskRepo(parity_env.store).insert_task(
            task_id=tid, namespace="ns-a", user_id="u", agent_id="a",
            content_hash=f"{abs(hash(content)) % 10**64:064d}",
            created_at=parity_env.clock.now_ms(),
            messages=[{"role": "user", "text": content}])
        mid = new_ulid(parity_env.clock)
        MemoryRepo(parity_env.store).insert_memory(
            memory_id=mid, memory_type=mtype, content=content, importance=importance,
            source_ref={"session_id": tid, "message_locator": "msg[0]", "snippet": content,
                        "resolvable": True, "expired_at": None},
            source_task_id=tid, created_at=parity_env.clock.now_ms(),
            last_seen_at=parity_env.clock.now_ms(), namespace="ns-a", user_id="u", agent_id="a")
        parity_env.index.upsert(mid, make_vector(U, cos))
        return mid
    return _seed


async def _mcp_call(env, tool, args):
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {KEY}"}) as client:
        async with streamable_http_client(env.mcp_url, http_client=client) as (r, w):
            async with ClientSession(r, w) as session:
                await asyncio.wait_for(session.initialize(), 30)
                call = await asyncio.wait_for(session.call_tool(tool, args), 30)
                assert not call.is_error, call.content[0].text
                if call.structured_content is not None:
                    return call.structured_content
                return json.loads(call.content[0].text)


def _mcp(env, tool, args):
    return asyncio.run(_mcp_call(env, tool, args))


def _http(env, method, path, **kw):
    resp = httpx.request(method, f"{env.root}{path}",
                         headers={"Authorization": f"Bearer {KEY}"}, timeout=30, **kw)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


# ---------- AC-001-1 矩阵：add × 3 端（AC-001-3 受理结构） ----------


def test_matrix_add_three_ends(parity_env):
    # 各端不同文本：相同 messages 会触发 content_hash 24h 去重返回同一任务（AC-023-2，正确行为）
    mcp = _mcp(parity_env, "add", {"messages": [{"role": "user", "text": "三端 add 对等 MCP"}],
                                   "user_id": "u", "agent_id": "a", "idempotency_key": "m-add"})
    http = _http(parity_env, "POST", "/v1/add", json={
        "messages": [{"role": "user", "text": "三端 add 对等 HTTP"}],
        "user_id": "u", "agent_id": "a", "idempotency_key": "h-add"})
    with MemServeClient(parity_env.root, KEY) as sdk:
        sdk_out = sdk.add([{"role": "user", "text": "三端 add 对等 SDK"}],
                          user_id="u", agent_id="a", idempotency_key="s-add")
    for out in (mcp, http, sdk_out):
        assert set(out) == {"task_id", "status"} and out["status"] == "accepted"  # AC-001-3
    assert len({mcp["task_id"], http["task_id"], sdk_out["task_id"]}) == 3  # 三次真实受理


# ---------- search × 3 端（AC-001-8 字段集合完全相等） ----------


def test_matrix_search_three_ends_field_sets_equal(parity_env, seed):
    seed("三端检索目标")
    parity_env.gw.provider.set_vector("三端检索", U)
    mcp = _mcp(parity_env, "search", {"query": "三端检索", "user_id": "u", "agent_id": "a"})
    http = _http(parity_env, "GET", "/v1/search",
                 params={"query": "三端检索", "user_id": "u", "agent_id": "a"})
    with MemServeClient(parity_env.root, KEY) as sdk:
        sdk_out = sdk.search("三端检索", user_id="u", agent_id="a")
    sets = []
    for out in (mcp, http, sdk_out):
        assert out["results"] and out["degraded"] is False
        sets.append(set(out["results"][0]))
    assert sets[0] == sets[1] == sets[2] == SIX  # AC-001-8：三端字段集合完全相等


# ---------- get_core × 3 端 ----------


def test_matrix_get_core_three_ends(parity_env, seed):
    seed("三端核心身份", mtype="preference_identity", importance=0.3)
    mcp = _mcp(parity_env, "get_core", {"user_id": "u", "agent_id": "a"})
    http = _http(parity_env, "GET", "/v1/get_core", params={"user_id": "u", "agent_id": "a"})
    with MemServeClient(parity_env.root, KEY) as sdk:
        sdk_out = sdk.get_core(user_id="u", agent_id="a")
    for out in (mcp, http, sdk_out):
        assert set(out) == {"memories", "token_count"} and out["memories"]
        assert set(out["memories"][0]) == FIVE  # D-A1 三端一致


# ---------- delete × 3 端（MCP forget(memory_id) / HTTP 核心删除 / SDK delete） ----------


def test_matrix_delete_three_ends(parity_env, seed):
    m1, m2, m3 = seed("三端删除一"), seed("三端删除二"), seed("三端删除三")
    mcp = _mcp(parity_env, "forget", {"user_id": "u", "agent_id": "a", "memory_id": m1})
    assert mcp["action"] == "deleted" and mcp["memory"]["state"] == "deleted"
    http = _http(parity_env, "DELETE", f"/v1/memories/{m2}",
                 params={"user_id": "u", "agent_id": "a"})
    assert http["state"] == "deleted"
    with MemServeClient(parity_env.root, KEY) as sdk:
        sdk_out = sdk.delete(m3, user_id="u", agent_id="a")
    assert sdk_out["state"] == "deleted"
    conn = parity_env.store.connection()
    states = [r["state"] for r in conn.execute(
        "SELECT state FROM memories WHERE memory_id IN (?, ?, ?)", (m1, m2, m3)).fetchall()]
    assert states == ["deleted", "deleted", "deleted"]  # 12 格中 delete 列 3/3 真实生效


# ---------- SDK 错误包络（真实 HTTP 错误 → SDKError） ----------


def test_sdk_error_from_real_server(parity_env):
    from memserve.adapters.sdk import SDKError
    with MemServeClient(parity_env.root, KEY) as sdk:
        with pytest.raises(SDKError) as ei:
            sdk.task_status("X" * 26)
    assert ei.value.status_code == 404 and ei.value.code == "not_found"
    assert ei.value.request_id  # 包络字段保留