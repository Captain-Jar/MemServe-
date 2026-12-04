"""V5 辅助：stdio 传输端（由 v5_mcp_dual.py 经 MCP 客户端拉起，D3 薄代理模式）。

五工具桩（add / search / get_core / forget / task_status）：仅验证传输连通与
工具列表一致，不含业务逻辑（真实实现归 T3.6）。
注意：mcp 2.x 中 FastMCP 已改名 MCPServer（uv.lock 锁定 2.3.0，V5 按实际 API 验证）。
"""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

TOOL_NAMES = ["add", "search", "get_core", "forget", "task_status"]


def build_server() -> MCPServer:
    server = MCPServer("memserve-v5-verify")

    @server.tool()
    def add(messages: list[str]) -> str:
        """受理对话消息（桩）。"""
        return "stub:add"

    @server.tool()
    def search(query: str, top_k: int = 10) -> str:
        """检索记忆（桩）。"""
        return "stub:search"

    @server.tool()
    def get_core() -> str:
        """获取核心记忆包（桩）。"""
        return "stub:get_core"

    @server.tool()
    def forget(memory_id: str) -> str:
        """遗忘记忆（桩）：字面子串匹配，不支持语义匹配。"""
        return "stub:forget"

    @server.tool()
    def task_status(task_id: str) -> str:
        """查询任务状态（桩）。"""
        return "stub:task_status"

    return server


if __name__ == "__main__":
    build_server().run(transport="stdio")
