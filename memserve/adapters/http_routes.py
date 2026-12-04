"""M01 HTTP 业务路由（T2.8 最小端点：POST /v1/add + GET /v1/tasks/{task_id}）。

契约真相源 docs/04-api/openapi.yaml（api_rules §6.10）：
- add：200（openapi:53，非 202）；AddRequest required [messages, user_id, agent_id]，
  additionalProperties=false；Message = {role, text}（openapi:920-931，**不是 content**）；
  响应 {data:{task_id,status:"accepted"},request_id}。
- task_status：200 恰 7 字段（openapi:1128）；不存在/跨 namespace 404（AC-026-2/3）；
  task_id 非 ULID → 400 且 message 指出期望格式（R5）。
- 其余 18 个业务端点**不注册**（MS3 实现；未注册路径 FastAPI 自然 404）。

校验分工：顶层字段类型/白名单经 pydantic（extra=forbid）；messages 逐条校验、
user_id 格式、namespace 一致性、幂等去重全部经 M02/M03 既有逻辑（错误指错到条），
本层只做装配与契约映射，不重复实现业务规则。
"""

from __future__ import annotations

import re

from fastapi import Request
from pydantic import BaseModel, ConfigDict

from memserve.adapters.auth import authenticate, extract_bearer_key, resolve_key
from memserve.ingest.intake import Intake, IntakeError
from memserve.ingest.queue import QueueError, TaskQueue
from memserve.runtime.config import Config

_ULID_RE = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")  # Crockford Base32（排除 I/L/O/U）


class AddRequest(BaseModel):
    """顶层契约（AddRequest）；messages 保持原始 list 交 M03 逐条校验（错误指错到条）。"""

    model_config = ConfigDict(extra="forbid")
    messages: list[dict]
    user_id: str | None = None   # 必填性由服务层判定（400 带说明；admin/caller 均必填）
    agent_id: str | None = None
    namespace: str | None = None
    idempotency_key: str | None = None


def register_business_routes(app, cfg: Config, intake: Intake, queue: TaskQueue) -> None:
    """注册 T2.8 两个端点（其余 18 个 MS3 实现，不注册）。"""

    @app.post("/v1/add")
    def add(body: AddRequest, request: Request):
        # M02 鉴权（401 → 403 角色/ns → 400 user_id 顺序在 authenticate 内）
        ctx = authenticate(request.headers.get("authorization"), cfg,
                           namespace=body.namespace, user_id=body.user_id)
        if not body.user_id:
            # admin 的 user_id 在 build_context 可选，但 add 作用域强制（04 §2.1）
            raise IntakeError("user_id 必填且非空（add 作用域强制）")
        # M03 受理（messages 校验/幂等/去重/建 pending；零模型调用，≤500ms）
        result = intake.accept(ctx, body.messages, agent_id=body.agent_id,
                               idempotency_key=body.idempotency_key)
        return {"data": {"task_id": result.task_id, "status": result.status},
                "request_id": request.state.request_id}

    @app.get("/v1/tasks/{task_id}")
    def task_status(task_id: str, request: Request):
        # 本端点无 user_id 入参（04 §2.5），可见性仅 namespace（AC-026-3）——
        # 用 resolve_key（401 判定）+ namespace 比对，不经 build_context 的 user_id 强制
        principal = resolve_key(extract_bearer_key(request.headers.get("authorization")), cfg)
        if not _ULID_RE.fullmatch(task_id):
            raise QueueError(400, "invalid_argument", "task_id 应为 26 字符 ULID")
        ns = queue.task_namespace(task_id)
        if ns is None:
            raise QueueError(404, "not_found", "任务不存在")
        if principal.role == "caller" and ns != principal.namespace:
            # AC-026-3：跨 namespace 404，不泄露存在性
            raise QueueError(404, "not_found", "任务不存在")
        fields = queue.status_fields(task_id)
        return {"data": fields, "request_id": request.state.request_id}