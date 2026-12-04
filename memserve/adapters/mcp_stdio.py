"""M01 MCP stdio 薄代理（T3.6，D3：02-整体架构设计.md:487-495）。

由 MCP 客户端拉起（`memserve mcp-stdio`），**不是服务**：仅做 stdio ↔ 主服务
HTTP /mcp 端点的协议转发（透明泵送 SessionMessage，双传输工具集合天然一致，AC-001-7）。
Key 取自环境变量 MEMSERVE_CALLER_KEY 或启动参数 --key（00-需求文档.md:369：
stdio 模式不支持请求级 Key 覆盖；HTTP 模式支持 header 携带——代理转发时附加）。

禁止行为（T3.6 任务 §五，D3 守门，逐条落实）：
✗ 静默失败 —— 探测失败 / Key 缺失 / 转发异常一律 stderr 明确报错 + 非 0 退出码；
✗ 自行另起 memserve 实例 —— 服务本体只有 memserve serve 一个实例
  （多实例产生多 SQLite 写入者与多套队列/锁，破坏 AC-025 串行化与任务唯一领取）；
✗ 在代理里缓存连接状态并假装健康 —— 启动时探测一次，运行期实时转发，不缓存健康状态。

启动守门（审核补充）：先探测主服务 /healthz；不在运行 → 明确报错退出
（提示先执行 memserve serve），不得静默、不得自启实例。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

import anyio
import httpx2
from mcp.client.streamable_http import streamable_http_client
from mcp.server.stdio import stdio_server

_DEFAULT_BASE_URL = "http://127.0.0.1:8000"


def _fail(message: str) -> int:
    """明确报错到 stderr + 非 0 退出（禁静默失败）。"""
    print(message, file=sys.stderr, flush=True)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="memserve mcp-stdio",
        description="MCP stdio 薄代理（由 MCP 客户端拉起，要求主服务已运行，D3）")
    parser.add_argument("--base-url", default=os.environ.get("MEMSERVE_BASE_URL", _DEFAULT_BASE_URL),
                        help="主服务地址（默认环境变量 MEMSERVE_BASE_URL 或 http://127.0.0.1:8000）")
    parser.add_argument("--key", default=os.environ.get("MEMSERVE_CALLER_KEY"),
                        help="调用方 Key（默认环境变量 MEMSERVE_CALLER_KEY；stdio 不支持请求级覆盖）")
    args = parser.parse_args(argv)

    if not args.key:
        return _fail("缺少 MCP Key：请设置环境变量 MEMSERVE_CALLER_KEY 或传 --key（调用方 Key，"
                     "namespace 固定绑定；来源见 00-需求文档.md:369）")

    base_url = args.base_url.rstrip("/")
    # 启动守门：探测主服务是否在运行（不在运行 → 报错退出，禁自行另起实例）
    try:
        resp = httpx2.get(f"{base_url}/healthz", timeout=3.0)
        healthy = resp.status_code == 200
    except Exception:  # noqa: BLE001 —— 任何探测异常都按「不在运行」报错，不静默
        healthy = False
    if not healthy:
        return _fail(f"主服务未运行（{base_url}/healthz 探测失败）：请先执行 memserve serve 启动主服务。"
                     "stdio 薄代理不得自行另起实例（D3：多实例破坏队列与进程内锁）。")

    try:
        asyncio.run(_proxy(base_url, args.key))
    except Exception as exc:  # noqa: BLE001 —— 转发异常明确报错退出，不假装健康
        return _fail(f"MCP stdio 代理转发失败：{type(exc).__name__}: {exc}")
    return 0


async def _proxy(base_url: str, key: str) -> None:
    """透明泵送：stdio ↔ streamable HTTP，双向转发 SessionMessage（不解析业务内容）。"""
    async with httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {key}"},
        timeout=httpx2.Timeout(30.0, connect=10.0),
    ) as client:
        async with streamable_http_client(f"{base_url}/mcp", http_client=client) as (
                http_read, http_write):
            async with stdio_server() as (stdio_read, stdio_write):
                async with anyio.create_task_group() as tg:
                    async def client_to_server():
                        async for item in stdio_read:
                            if isinstance(item, Exception):
                                raise item
                            await http_write.send(item)
                        tg.cancel_scope.cancel()  # stdin 关闭 → 代理退出

                    async def server_to_client():
                        async for item in http_read:
                            if isinstance(item, Exception):
                                raise item
                            await stdio_write.send(item)
                        tg.cancel_scope.cancel()  # 服务端流关闭 → 代理退出

                    tg.start_soon(client_to_server)
                    tg.start_soon(server_to_client)


if __name__ == "__main__":
    sys.exit(main())