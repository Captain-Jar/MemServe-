"""M01 HTTP 应用装配（T2.8）：lifespan / request_id / 统一错误包络 / 运维端点 / 业务路由。

契约（api_rules §6.2 / openapi.yaml）：
- 成功 {data, request_id}；失败 {error:{code,message,retryable}, request_id}；
- request_id 每请求生成（uuid4 hex），响应体与日志字段一致（排查锚点）；
- 错误码→HTTP：unauthorized 401 / forbidden 403 / invalid_argument 400 /
  not_found 404 / invalid_state 409 / internal 500（retryable 仅 5xx/429 为 true）；
- 请求体校验失败（pydantic）→ 400 invalid_argument（不是 FastAPI 默认 422）。

lifespan 关闭顺序（优雅关闭，T1.7 语义延续）：uvicorn 停止接受新请求并等待进行中
请求（timeout_graceful_shutdown）→ 停调度线程 → 停 worker 池（join 上限
shutdown_timeout_seconds；超时未退出的 daemon 线程随进程退出，其 running 任务
由下次启动回收兜底，AC-005-1，不丢数据）→ wal_checkpoint(TRUNCATE) → 关闭连接。
"""

from __future__ import annotations

import logging
import time
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from memserve.adapters.auth import AuthError
from memserve.adapters.http_routes import register_business_routes
from memserve.ingest.intake import Intake, IntakeError
from memserve.ingest.queue import QueueError, TaskQueue
from memserve.memory.lifecycle import LifecycleError
from memserve.retrieval.governance import GovernanceError
from memserve.retrieval.search import SearchError
from memserve.runtime.bootstrap import SERVICE, VERSION, StartupState, _info
from memserve.runtime.config import Config
from memserve.runtime.migrations import SCHEMA_VERSION
from memserve.runtime.store import Store

log = logging.getLogger("memserve.http")

# 业务错误类型统一映射（均携带 status_code/code/message/retryable）
# T3.7 增 SearchError / GovernanceError（读取侧）；GatewayError 不出现在读路径路由
# （embed 失败在 M12 内部转降级，worker 侧错误经 M04 落库），无需映射。
_BUSINESS_ERRORS = (AuthError, IntakeError, QueueError, LifecycleError, SearchError, GovernanceError)


def _envelope(request: Request, status_code: int, code: str, message: str,
              retryable: bool) -> JSONResponse:
    rid = getattr(request.state, "request_id", None) or uuid.uuid4().hex
    return JSONResponse(status_code=status_code, content={
        "error": {"code": code, "message": message, "retryable": retryable},
        "request_id": rid,
    })


def create_app(state: StartupState, store: Store, cfg: Config, clock,
               intake: Intake, queue: TaskQueue, pool=None, scheduler=None,
               cleanup=None, mcp=None, gateway=None, index_getter=None) -> FastAPI:
    """装配完整应用（bootstrap 步 6 调用；测试可无 pool/scheduler/cleanup/mcp 构造）。

    mcp：MCPServer 实例（T3.6）→ streamable HTTP 同进程挂载 /mcp（D2 单进程，不另起服务）；
    **lifespan 传播**：挂载子应用的 lifespan 不会自动执行，须把 session_manager.run()
    带入父应用（V5 关键发现，docs/06-verify/V5-MCP双传输挂载.md:16-18）。
    gateway + index_getter（T3.7）：search/get_core 端点的服务装配工厂；
    未提供时检索端点报 503 明确错误（不静默）；治理端点恒可用（不依赖向量）。
    """
    mcp_app = mcp.streamable_http_app(streamable_http_path="/") if mcp is not None else None

    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:
            if mcp_app is not None:
                # MCP session manager 先于 ready 锚点启动，随父 lifespan 关闭
                await stack.enter_async_context(mcp_app.router.lifespan_context(mcp_app))
            state.ready = True
            _info("启动序列完成，readyz=200", step="6", anchor="开始接受外部请求")
            yield
            if cleanup is not None:
                cleanup.stop()  # T3.5：清理循环先停（T1.7 既有顺序不变，新增线程置前）
            if scheduler is not None:
                scheduler.stop()
            if pool is not None:
                pool.stop(timeout=cfg.server.shutdown_timeout_seconds)
            _info("优雅关闭：后台线程已停，执行 wal_checkpoint(TRUNCATE)", phase="shutdown")
            try:
                busy, log_pages, checkpointed = store.connection().execute(
                    "PRAGMA wal_checkpoint(TRUNCATE)"
                ).fetchone()
                _info("优雅关闭：checkpoint 成功", phase="shutdown",
                      busy=busy, log=log_pages, checkpointed=checkpointed)
            finally:
                store.close()
                _info("优雅关闭：连接已关闭，退出码 0", phase="shutdown", exit_code=0)

    app = FastAPI(title="MemServe", version=VERSION, lifespan=lifespan)

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        request.state.request_id = uuid.uuid4().hex
        t0 = time.perf_counter()  # 耗时测量用单调钟（非业务取时，D7 口径同 bootstrap）
        response = await call_next(request)
        log.info("HTTP 请求", extra={"fields": {
            "request_id": request.state.request_id, "method": request.method,
            "path": request.url.path, "status": response.status_code,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }})
        return response

    for exc_type in _BUSINESS_ERRORS:
        def _make_handler(cls):
            async def handler(request: Request, exc):
                log.warning("请求失败", extra={"fields": {
                    "request_id": getattr(request.state, "request_id", None),
                    "code": exc.code, "status": exc.status_code,
                }})
                return _envelope(request, exc.status_code, exc.code, exc.message, exc.retryable)
            return handler
        app.add_exception_handler(exc_type, _make_handler(exc_type))

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(x) for x in first.get("loc", []))
        message = f"请求体校验失败：{loc} {first.get('msg', '')}".strip()
        return _envelope(request, 400, "invalid_argument", message, False)

    @app.exception_handler(Exception)
    async def internal_handler(request: Request, exc: Exception):
        log.exception("未处理异常", extra={"fields": {
            "request_id": getattr(request.state, "request_id", None),
        }})
        return _envelope(request, 500, "internal", "服务内部错误", True)

    # 运维端点（不进业务 OpenAPI，04 §7）
    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"status": "ok", "version": VERSION, "schema_version": SCHEMA_VERSION}

    @app.get("/readyz", include_in_schema=False)
    def readyz():
        if not state.ready:
            return JSONResponse({"status": "starting"}, status_code=503)
        return {"status": "ready", "version": VERSION, "schema_version": SCHEMA_VERSION}

    # T3.7：读取侧服务装配（薄路由消费；工厂而非实例——索引懒解析，逐请求取当前索引）
    from memserve.retrieval.governance import GovernanceService
    from memserve.retrieval.search import SearchError, SearchService

    def search_factory(require_index: bool = True):
        if gateway is None or index_getter is None:
            raise SearchError(503, "internal", "检索服务未装配（gateway/index 缺失）")
        idx = index_getter()
        if require_index and idx is None:
            raise SearchError(503, "internal",
                              "向量索引未就绪（尚无任何向量化记录且 embedding.dim 未配置）")
        return SearchService(store, cfg, clock, gateway, idx)

    governance = GovernanceService(store, cfg, clock, queue)
    register_business_routes(app, cfg, intake, queue, store=store, clock=clock,
                             search_factory=search_factory, governance=governance)
    if mcp_app is not None:
        # T4.1：裸 /mcp 对 Mount 仅部分匹配，原靠路由斜杠重定向兜底；根静态挂载会先全匹配
        # 吞掉该重定向（POST → 405）。显式注册 307 重定向（保持方法/体），先于一切挂载。
        @app.api_route("/mcp", methods=["GET", "POST", "DELETE"], include_in_schema=False)
        async def _mcp_slash_redirect():
            return RedirectResponse(url="/mcp/", status_code=307)

        app.mount("/mcp", mcp_app)  # T3.6：streamable HTTP 同进程挂载（AC-001-7）
    # T4.1：控制台静态伺服（console/，同源相对路径，无 CORS）。
    # 根挂载置于全部 API 路由之后：已注册路由优先，未匹配路径才落静态（html=True → / 即 index.html）。
    console_dir = Path(__file__).resolve().parents[2] / "console"
    if console_dir.is_dir():
        app.mount("/", StaticFiles(directory=str(console_dir), html=True), name="console")
    return app