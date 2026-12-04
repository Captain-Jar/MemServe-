"""M01 MCP 双传输集成测试（T3.6）：AC-001-2/3/6/7/8（MCP 侧）+ D3 守门失败路径。

形态（V5 验证模式）：uvicorn 主进程线程内启动（零额外服务进程，AC-016-1 口径）；
streamable HTTP 客户端经 /mcp 枚举 + 调用；stdio 客户端拉起 mcp_stdio.py 薄代理子进程。
SDK 端对等归 T3.7；HTTP search 端点未注册（T2.8 最小集），add 对等经 /v1/add 比对。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx2
import numpy as np
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from memserve.adapters import mcp_stdio
from memserve.adapters.mcp_server import TOOL_NAMES, build_mcp_server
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
SEVEN = {"status", "retry_count", "next_retry_at", "error_type", "created_at",
         "lease_expires_at", "last_error_at"}
GOVERNANCE_WORDS = ("edit", "restore", "source", "conflict", "rerun", "list_memories",
                    "delete_memory", "governance", "admin")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def mcp_env(tmp_path_factory):
    cfg = Config(
        internal={"mock": True}, embedding={"dim": DIM},
        namespaces={"declared": ["ns-a", "ns-b"]},
        keys=[{"key": "admin-key", "role": "admin"},
              {"key": "caller-a", "role": "caller", "namespace": "ns-a"},
              {"key": "caller-b", "role": "caller", "namespace": "ns-b"}],
        tokenizer={"name": "cl100k_base"},
    )
    clock = FakeClock(start_ms=1_700_000_000_000)
    store = Store(tmp_path_factory.mktemp("mcp") / "mcp.db")
    gw = build_gateway(cfg, clock, store)
    index = VectorIndex(store, expected_dim=DIM)
    intake = Intake(store, cfg, clock)
    queue = TaskQueue(store, cfg)
    server = build_mcp_server(cfg, clock, store, intake, gw, queue, lambda: index)
    state = bootstrap.StartupState()
    app = bootstrap.build_app(state, store, cfg, clock, intake, queue, mcp=server)
    port = _free_port()
    uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=uv.run, name="uvicorn-mcp-test", daemon=True)
    thread.start()
    t0 = time.monotonic()
    while not uv.started:
        if time.monotonic() - t0 > 15:
            raise RuntimeError("uvicorn 15s 内未启动")
        time.sleep(0.05)
    yield SimpleNamespace(cfg=cfg, clock=clock, store=store, gw=gw, index=index,
                          queue=queue, port=port, root=f"http://127.0.0.1:{port}",
                          mcp_url=f"http://127.0.0.1:{port}/mcp")
    uv.should_exit = True
    thread.join(timeout=10)


@pytest.fixture
def seed(mcp_env, make_vector):
    def _seed(content, *, ns="ns-a", user="u", agent="a", importance=0.5,
              mtype="project_context", cos=0.9, with_vector=True):
        store, clock = mcp_env.store, mcp_env.clock
        tid = new_ulid(clock)
        TaskRepo(store).insert_task(
            task_id=tid, namespace=ns, user_id=user, agent_id=agent,
            content_hash=f"{abs(hash(content)) % 10**64:064d}", created_at=clock.now_ms(),
            messages=[{"role": "user", "text": content}])
        mid = new_ulid(clock)
        MemoryRepo(store).insert_memory(
            memory_id=mid, memory_type=mtype, content=content, importance=importance,
            source_ref={"session_id": tid, "message_locator": "msg[0]", "snippet": content,
                        "resolvable": True, "expired_at": None},
            source_task_id=tid, created_at=clock.now_ms(), last_seen_at=clock.now_ms(),
            namespace=ns, user_id=user, agent_id=agent)
        if with_vector:
            mcp_env.index.upsert(mid, make_vector(U, cos))
        return mid, tid
    return _seed


def _payload(call):
    """工具结果业务载荷：structured_content 优先，退回 text JSON。"""
    if call.structured_content is not None:
        return call.structured_content
    return json.loads(call.content[0].text)


def _err_text(call):
    assert call.is_error, "期望工具错误结果（isError=True）"
    return call.content[0].text


async def _http_call(env, tool, args, key="caller-a"):
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with httpx2.AsyncClient(headers=headers) as client:
        async with streamable_http_client(env.mcp_url, http_client=client) as (r, w):
            async with ClientSession(r, w) as session:
                await asyncio.wait_for(session.initialize(), 30)
                return await asyncio.wait_for(session.call_tool(tool, args), 30)


async def _http_tools(env, key="caller-a"):
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with httpx2.AsyncClient(headers=headers) as client:
        async with streamable_http_client(env.mcp_url, http_client=client) as (r, w):
            async with ClientSession(r, w) as session:
                await asyncio.wait_for(session.initialize(), 30)
                return (await asyncio.wait_for(session.list_tools(), 30)).tools


def _run(coro):
    return asyncio.run(coro)


# ---------- AC-001-2：tools/list 恰 5 个，治理类 0 ----------


def test_ac001_2_tools_list_exactly_five_no_governance(mcp_env):
    tools = _run(_http_tools(mcp_env))
    names = [t.name for t in tools]
    assert sorted(names) == sorted(TOOL_NAMES) and len(names) == 5
    for name in names:
        assert not any(w in name.lower() for w in GOVERNANCE_WORDS)  # 治理类数 = 0


def test_forget_description_three_points(mcp_env):
    """Q1 决议：forget 工具描述三要点逐字落实（防以后被改掉）。"""
    tools = _run(_http_tools(mcp_env))
    desc = next(t.description for t in tools if t.name == "forget")
    assert "不支持语义匹配" in desc and "字面子串" in desc   # ①
    assert "404" in desc                                    # ②
    assert "search" in desc and "memory_id" in desc           # ③ 建议先 search 拿 id


# ---------- AC-001-8：search 六字段（MCP 侧） ----------


def test_ac001_8_search_six_fields(mcp_env, seed):
    seed("查询词甲目标")
    mcp_env.gw.provider.set_vector("查询词甲", U)
    call = _run(_http_call(mcp_env, "search",
                           {"query": "查询词甲", "user_id": "u", "agent_id": "a"}))
    assert not call.is_error
    data = _payload(call)
    assert data["degraded"] is False
    assert len(data["results"]) >= 1
    assert set(data["results"][0].keys()) == SIX  # 不缺不多


def test_cross_namespace_isolation_via_mcp(mcp_env, seed):
    seed("查询词乙隔离", ns="ns-a")
    mcp_env.gw.provider.set_vector("查询词乙", U)
    call = _run(_http_call(mcp_env, "search",
                           {"query": "查询词乙", "user_id": "u", "agent_id": "a"}, key="caller-b"))
    assert _payload(call)["results"] == []  # caller-b 绑定 ns-b，跨 ns 条数 0


# ---------- AC-001-3：add 受理结构 MCP 与 HTTP 对等 ----------


def test_ac001_3_add_parity_mcp_vs_http(mcp_env):
    async def scenario():
        messages = [{"role": "user", "text": "对等验证对话"}]
        mcp_call = await _http_call(mcp_env, "add", {
            "messages": messages, "user_id": "u", "agent_id": "a",
            "idempotency_key": "parity-key-1"})
        assert not mcp_call.is_error
        mcp_data = _payload(mcp_call)
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer caller-a"}) as client:
            resp = await client.post(f"{mcp_env.root}/v1/add", json={
                "messages": messages, "user_id": "u", "agent_id": "a",
                "idempotency_key": "parity-key-1"})
        http_data = resp.json()["data"]
        return mcp_data, http_data

    mcp_data, http_data = _run(scenario())
    assert set(mcp_data) == {"task_id", "status"} and mcp_data["status"] == "accepted"
    assert http_data["status"] == "accepted"
    assert mcp_data["task_id"] == http_data["task_id"]  # 幂等键同 → 同一任务（AC-023-1）


# ---------- get_core / task_status（MCP 侧契约） ----------


def test_get_core_fields_and_token_count(mcp_env, seed):
    seed("核心身份偏好", mtype="preference_identity", importance=0.3)
    call = _run(_http_call(mcp_env, "get_core", {"user_id": "u", "agent_id": "a"}))
    data = _payload(call)
    assert set(data) == {"memories", "token_count"}
    assert data["memories"] and isinstance(data["token_count"], int)
    assert set(data["memories"][0]) == {"memory_id", "content", "type", "importance", "source_ref"}


def test_task_status_seven_fields_via_mcp(mcp_env):
    async def scenario():
        add = await _http_call(mcp_env, "add", {
            "messages": [{"role": "user", "text": "任务查询"}],
            "user_id": "u", "agent_id": "a", "idempotency_key": "task-q-1"})
        tid = _payload(add)["task_id"]
        return await _http_call(mcp_env, "task_status", {"task_id": tid})

    call = _run(scenario())
    assert set(_payload(call)) == SEVEN  # 恰 7 字段（AC-026-1 MCP 侧）
    missing = _run(_http_call(mcp_env, "task_status", {"task_id": "X" * 26}))
    assert "404" in _err_text(missing)


# ---------- AC-001-6：forget 三分支 + 双参报错 ----------


def test_ac001_6_fragment_zero_hit_404(mcp_env):
    call = _run(_http_call(mcp_env, "forget",
                           {"user_id": "u", "agent_id": "a", "fragment": "不存在的片段XYZ"}))
    text = _err_text(call)
    assert "404" in text and "not_found" in text


def test_ac001_6_fragment_one_hit_deleted(mcp_env, seed):
    mid, _ = seed("唯一命中片段ABC")
    call = _run(_http_call(mcp_env, "forget",
                           {"user_id": "u", "agent_id": "a", "fragment": "片段ABC"}))
    data = _payload(call)
    assert data["action"] == "deleted" and data["memory"]["memory_id"] == mid
    assert data["memory"]["state"] == "deleted"  # 软删（M10 矩阵）


def test_ac001_6_fragment_multi_hit_candidates_no_delete(mcp_env, seed):
    m1, _ = seed("多命中片段DEF一")
    m2, _ = seed("多命中片段DEF二")
    call = _run(_http_call(mcp_env, "forget",
                           {"user_id": "u", "agent_id": "a", "fragment": "片段DEF"}))
    data = _payload(call)
    assert data["action"] == "candidates"
    assert {c["memory_id"] for c in data["candidates"]} == {m1, m2}
    assert set(data["candidates"][0]) == {"memory_id", "content"}
    conn = mcp_env.store.connection()
    states = [r["state"] for r in conn.execute(
        "SELECT state FROM memories WHERE memory_id IN (?, ?)", (m1, m2)).fetchall()]
    assert states == ["active", "active"]  # 多命中静默删除数 = 0


def test_ac001_6_both_params_rejected(mcp_env, seed):
    mid, _ = seed("双参报错")
    call = _run(_http_call(mcp_env, "forget", {
        "user_id": "u", "agent_id": "a", "memory_id": mid, "fragment": "双参"}))
    assert "400" in _err_text(call)  # 不静默择一
    assert mcp_env.store.connection().execute(
        "SELECT state FROM memories WHERE memory_id = ?", (mid,)).fetchone()["state"] == "active"


def test_forget_memory_id_precise_delete(mcp_env, seed):
    mid, _ = seed("精确删除目标")
    call = _run(_http_call(mcp_env, "forget",
                           {"user_id": "u", "agent_id": "a", "memory_id": mid}))
    assert _payload(call)["action"] == "deleted"


# ---------- 鉴权（M02 判定，M01 只提取传递） ----------


def test_auth_missing_key_401(mcp_env):
    call = _run(_http_call(mcp_env, "search",
                           {"query": "任意", "user_id": "u", "agent_id": "a"}, key=None))
    assert "401" in _err_text(call)


def test_auth_admin_key_rejected_403(mcp_env):
    call = _run(_http_call(mcp_env, "search",
                           {"query": "任意", "user_id": "u", "agent_id": "a"}, key="admin-key"))
    assert "403" in _err_text(call)  # MCP 为调用方面（namespace 固定绑定）


# ---------- AC-001-7：stdio 传输（薄代理转发） ----------


def test_ac001_7_stdio_tools_and_calls(mcp_env, seed):
    """stdio 与 streamable HTTP 各自 5/5 工具，都调一次 search 与 forget。"""
    mid, _ = seed("stdio查询词目标")
    mcp_env.gw.provider.set_vector("stdio查询词", U)
    http_names = [t.name for t in _run(_http_tools(mcp_env))]

    async def scenario():
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(Path(mcp_stdio.__file__)), "--base-url", mcp_env.root],
            env={"MEMSERVE_CALLER_KEY": "caller-a"},
        )
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as session:
                await asyncio.wait_for(session.initialize(), 30)
                tools = (await asyncio.wait_for(session.list_tools(), 30)).tools
                search = await asyncio.wait_for(session.call_tool("search", {
                    "query": "stdio查询词", "user_id": "u", "agent_id": "a"}), 30)
                forget = await asyncio.wait_for(session.call_tool("forget", {
                    "user_id": "u", "agent_id": "a", "fragment": "stdio查询词目标"}), 30)
                return [t.name for t in tools], search, forget

    names, search, forget = _run(scenario())
    assert names == http_names  # 双传输工具集合一致（含顺序）
    assert len(names) == 5
    assert set(_payload(search)["results"][0]) == SIX
    assert _payload(forget)["action"] == "deleted"
    assert _payload(forget)["memory"]["memory_id"] == mid


# ---------- D3 守门：stdio 代理失败路径（禁静默 / 禁自启实例） ----------


def test_stdio_proxy_no_service_fails_loudly():
    closed_port = _free_port()  # 无服务端口
    proc = subprocess.run(
        [sys.executable, str(Path(mcp_stdio.__file__)),
         "--base-url", f"http://127.0.0.1:{closed_port}", "--key", "caller-a"],
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "MEMSERVE_CALLER_KEY": "caller-a"},
    )
    assert proc.returncode != 0  # 非 0 退出
    assert "memserve serve" in proc.stderr  # 明确提示先启动主服务
    assert "不得自行另起实例" in proc.stderr  # D3 守门文案
    # 不得自启实例：该端口仍无服务
    with socket.socket() as s:
        assert s.connect_ex(("127.0.0.1", closed_port)) != 0


def test_stdio_proxy_missing_key_fails_loudly():
    env = {k: v for k, v in os.environ.items() if k != "MEMSERVE_CALLER_KEY"}
    proc = subprocess.run(
        [sys.executable, str(Path(mcp_stdio.__file__))],
        capture_output=True, text=True, timeout=30, env=env,
    )
    assert proc.returncode != 0
    assert "MEMSERVE_CALLER_KEY" in proc.stderr  # 明确报错，不静默