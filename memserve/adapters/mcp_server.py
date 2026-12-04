"""M01 MCP 服务端（T3.6，REQ-001 / AC-001-2/3/6/7/8）。

mcp 2.3.0 API（V5 实测核对，docs/06-verify/V5-MCP双传输挂载.md:35-47）：
- `from mcp.server.mcpserver import MCPServer`（FastMCP 已改名，不按 1.x 文档写）；
- `streamable_http_app(streamable_http_path=...)` 关键字参数；挂载与 lifespan 传播在 http_app。

五工具（04-API接口设计.md:218-232 映射表）：add / search / get_core / forget / task_status。
- **工具入参不含 namespace / state**（04:218：MCP Key namespace 固定绑定；调用方边界）；
  任务文件 add 入参曾列 [namespace]，与冻结契约冲突，按原文不实现（代码地图已记录）。
- 治理类工具数 = 0（AC-001-2）：编辑 / 批量治理 / 冲突审查 / 溯源不暴露。
- Key：HTTP 模式 header 携带（00-需求文档.md:369），经 ctx.headers 逐消息提取 → M02 authenticate；
  stdio 模式不支持请求级 Key 覆盖——由薄代理（mcp_stdio.py）以环境变量 Key 转发到 HTTP 端点。
- MCP 为调用方面：admin Key 无绑定 namespace，工具拒绝（403，设计说明见代码地图）。
- 本层只做凭证提取传递 + 契约映射，业务判定全在 M02/M03/M10/M12/M13（01:58）。
- 业务错误 → ToolError（CallToolResult isError=True），文案携带 HTTP 语义码（404/409/400…），
  与 HTTP 端点同一错误事实（三端对等，AC-001-6 的 404 在 MCP 侧以错误结果表达）。
"""

from __future__ import annotations

import re
from typing import Callable

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError

from memserve.adapters.auth import AuthError, authenticate, extract_bearer_key, resolve_key
from memserve.adapters.serialize import add_accepted, search_data, task_data
from memserve.adapters.context import AccessContext
from memserve.ingest.intake import Intake, IntakeError
from memserve.ingest.queue import QueueError, TaskQueue
from memserve.memory import forget as forget_orchestrator
from memserve.memory.lifecycle import LifecycleError
from memserve.retrieval.search import SearchError, SearchService
from memserve.runtime.clock import Clock
from memserve.runtime.config import Config
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex

TOOL_NAMES = ("add", "search", "get_core", "forget", "task_status")

_ULID_RE = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")  # Crockford Base32（同 http_routes R5 口径）

# 业务错误统一映射（均携带 status_code/code/message，T2.8 包络口径）
_BUSINESS_ERRORS = (AuthError, IntakeError, QueueError, LifecycleError, SearchError)


def _auth(ctx: Context, cfg: Config, user_id: str | None = None) -> AccessContext:
    """凭证提取与传递（M01 职责）：header → M02 authenticate → 调用方上下文。

    MCP 为调用方面（namespace 固定绑定，04:218）：admin Key 无绑定 namespace → 403。
    """
    headers = ctx.headers  # streamable HTTP 逐消息携带；stdio 直连时为 None（代理转发后必有）
    authorization = headers.get("authorization") if headers else None
    try:
        access = authenticate(authorization, cfg, user_id=user_id)
    except _BUSINESS_ERRORS as exc:
        raise ToolError(f"{exc.status_code} {exc.code}: {exc.message}") from exc
    if access.role != "caller":
        raise ToolError("403 forbidden: MCP 为调用方面，请使用绑定 namespace 的调用方 Key")
    return access


def build_mcp_server(cfg: Config, clock: Clock, store: Store, intake: Intake,
                     gateway, queue: TaskQueue,
                     index_getter: Callable[[], VectorIndex | None]) -> MCPServer:
    """装配五工具 MCPServer（双传输共用同一实现，AC-001-7 工具集合一致）。

    index_getter：向量索引懒解析（启动时 dim 未定 → None；首次 embed 写 meta 后可建）。
    SearchService 逐调用构造（轻量对象；tokenizer 缓存由 tiktoken 内部保证）。
    """
    server = MCPServer("memserve")

    @server.tool()
    def add(messages: list[dict], user_id: str, agent_id: str,
            idempotency_key: str | None = None, ctx: Context = None) -> dict:
        """受理对话消息（异步提取入库）。messages 为 [{role, text}] 数组；
        返回 task_id 与 status=accepted（与 HTTP / SDK 对等，AC-001-3）。"""
        access = _auth(ctx, cfg, user_id)
        try:
            result = intake.accept(access, messages, agent_id=agent_id,
                                   idempotency_key=idempotency_key)
        except _BUSINESS_ERRORS as exc:
            raise ToolError(f"{exc.status_code} {exc.code}: {exc.message}") from exc
        return add_accepted(result.task_id)

    @server.tool()
    def search(query: str, user_id: str, agent_id: str, top_k: int | None = None,
               type: str | None = None, tag: str | None = None, ctx: Context = None) -> dict:
        """混合检索记忆：语义 + 关键词 + 重要性 + 新鲜度，综合分降序。
        返回 results（每条 memory_id/content/type/importance/score/source_ref 共 6 字段）
        与 degraded 标记（embedding 不可用时降级，AC-001-8 / AC-012）。"""
        access = _auth(ctx, cfg, user_id)
        index = index_getter()
        if index is None:
            raise ToolError("503 internal: 向量索引未就绪（尚无任何向量化记录且 embedding.dim 未配置）")
        svc = SearchService(store, cfg, clock, gateway, index)
        try:
            out = svc.search(access, query=query, agent_id=agent_id, top_k=top_k,
                             memory_type=type, tag=tag)
        except _BUSINESS_ERRORS as exc:
            raise ToolError(f"{exc.status_code} {exc.code}: {exc.message}") from exc
        return search_data(out["results"], out["degraded"])

    @server.tool()
    def get_core(user_id: str, agent_id: str, ctx: Context = None) -> dict:
        """获取核心记忆包：全部 active 身份/偏好 + 高重要性项目背景，
        实例 tokenizer 计数 ≤ 预算，超预算按 importance 降序截断。
        返回 memories（每条 5 字段，无 score）与 token_count（D-A1）。"""
        access = _auth(ctx, cfg, user_id)
        svc = SearchService(store, cfg, clock, gateway, index_getter())
        try:
            out = svc.get_core(access, agent_id=agent_id)
        except _BUSINESS_ERRORS as exc:
            raise ToolError(f"{exc.status_code} {exc.code}: {exc.message}") from exc
        return out

    @server.tool()
    def forget(user_id: str, agent_id: str, memory_id: str | None = None,
               fragment: str | None = None, ctx: Context = None) -> dict:
        """遗忘记忆：memory_id 精确删除，或 fragment 原文片段匹配（二者恰传其一，同时提供报错）。
        ① 不支持语义匹配——这是字面子串匹配，不是语义搜索；
        ② 片段匹配不到时返回 404；
        ③ 建议先用 search 拿到 memory_id，再用 memory_id 精确删除。
        命中 ≥2 条时不执行删除，返回候选列表 {action:"candidates", candidates:[{memory_id, content}]}，
        要求以 memory_id 精确指定（AC-001-6，Q1 决议）。删除为软删（可恢复，保留期满物理清理）。"""
        access = _auth(ctx, cfg, user_id)
        try:
            return forget_orchestrator.forget(
                store, clock, namespace=access.namespace, user_id=access.user_id,
                agent_id=agent_id, memory_id=memory_id, fragment=fragment)
        except _BUSINESS_ERRORS as exc:
            raise ToolError(f"{exc.status_code} {exc.code}: {exc.message}") from exc

    @server.tool()
    def task_status(task_id: str, ctx: Context = None) -> dict:
        """查询任务状态：恰 7 字段 status/retry_count/next_retry_at/error_type/
        created_at/lease_expires_at/last_error_at（AC-026-1）；不存在返回 404。"""
        # 本工具无 user_id 入参（04 §2.5），可见性仅 namespace（AC-026-3）——
        # 与 HTTP 路由同口径（http_routes.py:59-73）：resolve_key（401 判定）+ namespace 比对，
        # 不经 build_context 的 user_id 强制。
        headers = ctx.headers
        authorization = headers.get("authorization") if headers else None
        try:
            principal = resolve_key(extract_bearer_key(authorization), cfg)
        except _BUSINESS_ERRORS as exc:
            raise ToolError(f"{exc.status_code} {exc.code}: {exc.message}") from exc
        if not _ULID_RE.fullmatch(task_id):
            raise ToolError("400 invalid_argument: task_id 应为 26 字符 ULID")
        ns = queue.task_namespace(task_id)
        if ns is None:
            raise ToolError("404 not_found: 任务不存在")
        if principal.role == "caller" and ns != principal.namespace:
            raise ToolError("404 not_found: 任务不存在")  # 跨 namespace 不泄露存在性
        fields = queue.status_fields(task_id)
        if fields is None:
            raise ToolError("404 not_found: 任务不存在")
        return task_data(fields)

    return server