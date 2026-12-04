"""V5 验证：官方 mcp SDK 双传输与 FastAPI 同进程挂载（02 §1.2，AC-001-7 / AC-016-1）。

方法：
1. MCPServer（mcp 2.x，FastMCP 改名后的 API）注册五工具桩；
2. streamable_http_app 挂载进 FastAPI（同一 uvicorn 进程，线程内启动），
   lifespan 传播 session_manager.run()；
3. streamable HTTP 客户端经 http://127.0.0.1:<port>/mcp 枚举工具 + 调用一次；
4. stdio 客户端拉起 v5_stdio_server.py 子进程（D3 薄代理模式：由客户端拉起，
   不是独立部署的服务进程），枚举工具 + 调用一次；
5. 比对两传输工具列表一致（5/5）且调用结果一致。

判定：两传输各枚举 5/5 工具、列表一致、调用连通；服务本体零额外进程
（uvicorn 在主进程线程内；stdio 子进程属客户端拉起的薄代理，AC-016-1 口径）。
不达标回退：升级 SDK 版本；或 streamable HTTP 作独立 ASGI 子应用挂载（仍同进程）。

用法（容器内）：python /app/scripts/verify/v5_mcp_dual.py [--port 8000]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import threading
import time
from importlib.metadata import version as pkg_version
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from v5_stdio_server import TOOL_NAMES, build_server

from _common import write_result


def build_app() -> FastAPI:
    server = build_server()
    http_app = server.streamable_http_app(streamable_http_path="/")
    # 挂载子应用的 lifespan 不会自动执行：把 session_manager.run() 传播给父应用
    app = FastAPI(lifespan=http_app.router.lifespan_context)

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    app.mount("/mcp", http_app)
    return app


async def enumerate_http(port: int) -> dict:
    url = f"http://127.0.0.1:{port}/mcp"
    async with streamable_http_client(url) as (read, write):  # 2.x 返回二元组
        async with ClientSession(read, write) as session:
            await asyncio.wait_for(session.initialize(), 30)
            tools = await asyncio.wait_for(session.list_tools(), 30)
            call = await asyncio.wait_for(
                session.call_tool("task_status", {"task_id": "T-verify"}), 30)
            return {
                "url": url,
                "tools": [t.name for t in tools.tools],
                "call_text": call.content[0].text,
            }


async def enumerate_stdio() -> dict:
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(Path(__file__).resolve().parent / "v5_stdio_server.py")],
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await asyncio.wait_for(session.initialize(), 30)
            tools = await asyncio.wait_for(session.list_tools(), 30)
            call = await asyncio.wait_for(
                session.call_tool("task_status", {"task_id": "T-verify"}), 30)
            return {
                "command": f"{sys.executable} v5_stdio_server.py",
                "tools": [t.name for t in tools.tools],
                "call_text": call.content[0].text,
            }


async def run(port: int) -> dict:
    app = build_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    uv = uvicorn.Server(config)
    thread = threading.Thread(target=uv.run, name="uvicorn-verify", daemon=True)
    thread.start()
    t0 = time.monotonic()
    while not uv.started:
        if time.monotonic() - t0 > 15:
            raise RuntimeError("uvicorn 15s 内未启动")
        await asyncio.sleep(0.05)
    try:
        http = await enumerate_http(port)
        stdio = await enumerate_stdio()
        expected = sorted(TOOL_NAMES)
        passed = (
            sorted(http["tools"]) == expected
            and sorted(stdio["tools"]) == expected
            and http["tools"] == stdio["tools"]
            and http["call_text"] == stdio["call_text"] == "stub:task_status"
        )
        return {
            "mcp_sdk_version": pkg_version("mcp"),
            "http": http, "stdio": stdio,
            "expected_tools": TOOL_NAMES,
            "same_process_http": True,  # uvicorn 在本进程线程内，非独立服务进程
            "stdio_subprocess": "客户端拉起的薄代理（D3），非独立部署服务",
            "pass": passed,
        }
    finally:
        uv.should_exit = True
        thread.join(timeout=10)


def main() -> int:
    ap = argparse.ArgumentParser(description="V5 MCP 双传输同进程挂载验证")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    result = asyncio.run(run(args.port))
    write_result("V5", result)
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
