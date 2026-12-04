"""M01 HTTP 业务路由（T2.8 最小端点 + T3.7 补全 20/20 operations）。

契约真相源 docs/04-api/openapi.yaml（api_rules §6.10）：16 paths / 20 operations。
- add：200（openapi:53，非 202）；Message = {role, text}；响应 {data:{task_id,status:"accepted"}}。
- task_status：200 恰 7 字段；不存在/跨 namespace 404；task_id 非 ULID → 400（R5）。
- T3.7 补 18 端点（含核心删除 DELETE /v1/memories/{id}，任务清单漏列、按 openapi:156-159 补全）。

**薄封装纪律（T3.7 任务 §一）**：M02 产 ctx → 调 M12/M13/M10 对应方法 → serialize 显式
字段构造响应。路由层零业务判定（状态矩阵/阈值/白名单全在 M 层）；错误经统一包络映射。
校验分工：顶层字段类型/白名单经 pydantic（extra=forbid）；业务校验经 M 层既有逻辑。
"""

from __future__ import annotations

import re

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field

from memserve.adapters.auth import authenticate, extract_bearer_key, resolve_key
from memserve.adapters.serialize import (
    add_accepted,
    conflict_chain_data,
    core_data,
    memory_detail,
    memory_summary,
    paginated,
    search_data,
    source_data,
    task_data,
    task_summary,
)
from memserve.ingest.intake import Intake, IntakeError
from memserve.ingest.queue import QueueError, TaskQueue
from memserve.memory import lifecycle
from memserve.retrieval.governance import GovernanceService
from memserve.retrieval.search import SearchError
from memserve.runtime.clock import Clock
from memserve.runtime.config import Config
from memserve.runtime.store import Store

_ULID_RE = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")  # Crockford Base32（排除 I/L/O/U）


class AddRequest(BaseModel):
    """顶层契约（AddRequest）；messages 保持原始 list 交 M03 逐条校验（错误指错到条）。"""

    model_config = ConfigDict(extra="forbid")
    messages: list[dict]
    user_id: str | None = None   # 必填性由服务层判定（400 带说明；admin/caller 均必填）
    agent_id: str | None = None
    namespace: str | None = None
    idempotency_key: str | None = None


class EditRequest(BaseModel):
    """编辑白名单顶层契约（openapi:1326-1334）：additionalProperties=false；
    至少 1 个字段与取值合法性由 M10 edit.py 判定（路由不重复实现）。"""

    model_config = ConfigDict(extra="forbid")
    content: str | None = Field(default=None, min_length=1)
    importance: float | None = Field(default=None, ge=0, le=1)
    tags: list[str] | None = None


def register_business_routes(app, cfg: Config, intake: Intake, queue: TaskQueue,
                             *, store: Store, clock: Clock,
                             search_factory, governance: GovernanceService) -> None:
    """注册全部 20 个业务 operations（T2.8 两个 + T3.7 十八个）。

    search_factory(require_index=True) -> SearchService：装配工厂（bootstrap 提供
    gateway + 索引懒解析 getter）；索引未就绪 → SearchError 503（明确错误，不静默）。
    """

    def _data(request: Request, payload) -> dict:
        return {"data": payload, "request_id": request.state.request_id}

    # ---------- T2.8 既有端点（行为冻结，不改） ----------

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
        return _data(request, add_accepted(result.task_id))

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
        return _data(request, task_data(fields))

    # ---------- 检索（04 §2.2 / §2.3，M12） ----------

    @app.get("/v1/search")
    def search(query: str, user_id: str, agent_id: str, request: Request,
               namespace: str | None = None, top_k: int | None = None,
               type: str | None = None, tag: str | None = None,
               state: str | None = None):
        ctx = authenticate(request.headers.get("authorization"), cfg,
                           namespace=namespace, user_id=user_id,
                           state_requested=state is not None)  # caller 显式 state → 403（M02）
        out = search_factory().search(ctx, query=query, agent_id=agent_id, top_k=top_k,
                                      memory_type=type, tag=tag, state=state)
        return _data(request, search_data(out["results"], out["degraded"]))

    @app.get("/v1/get_core")
    def get_core(user_id: str, agent_id: str, request: Request,
                 namespace: str | None = None):
        ctx = authenticate(request.headers.get("authorization"), cfg,
                           namespace=namespace, user_id=user_id)
        out = search_factory(require_index=False).get_core(ctx, agent_id=agent_id)
        return _data(request, core_data(out["memories"], out["token_count"]))

    # ---------- 核心单条删除（04 §2.4，D-A6 三删除端点之一，M10） ----------

    @app.delete("/v1/memories/{memory_id}")
    def delete_memory_core(memory_id: str, user_id: str, agent_id: str, request: Request,
                           namespace: str | None = None):
        ctx = authenticate(request.headers.get("authorization"), cfg,
                           namespace=namespace, user_id=user_id)
        # 作用域三元组强制（user_id/agent_id query 必填）；矩阵判定在 M10
        deleted = lifecycle.delete(store, clock, memory_id,
                                   scope=(ctx.namespace, ctx.user_id, agent_id))
        return _data(request, memory_detail(deleted))

    # ---------- 用户维度四操作（04 §2.6-2.9，M13 编排 / M10 判定） ----------

    @app.get("/v1/users/{user_id}/memories")
    def list_user_memories(user_id: str, request: Request,
                           namespace: str | None = None, agent_id: str | None = None,
                           type: str | None = None, tag: str | None = None,
                           state: str | None = None, page: int = 1,
                           page_size: int | None = None):
        ctx = authenticate(request.headers.get("authorization"), cfg,
                           namespace=namespace, user_id=user_id,
                           state_requested=state is not None)
        out = governance.list_memories(ctx, namespace=namespace, user_id=user_id,
                                       agent_id=agent_id, memory_type=type, tag=tag,
                                       state=state, page=page, page_size=page_size)
        return _data(request, paginated([memory_summary(i) for i in out["items"]],
                                        out["pagination"]))

    @app.get("/v1/users/{user_id}/memories/{memory_id}")
    def get_user_memory(user_id: str, memory_id: str, request: Request,
                        namespace: str | None = None):
        ctx = authenticate(request.headers.get("authorization"), cfg,
                           namespace=namespace, user_id=user_id)
        return _data(request, memory_detail(
            governance.get_detail(ctx, memory_id, user_id=user_id, namespace=namespace)))

    @app.patch("/v1/users/{user_id}/memories/{memory_id}")
    def edit_user_memory(user_id: str, memory_id: str, body: EditRequest, request: Request,
                         namespace: str | None = None):
        ctx = authenticate(request.headers.get("authorization"), cfg,
                           namespace=namespace, user_id=user_id)
        # 白名单/至少 1 字段/状态校验全在 M10 edit.py（AC-014-2）
        updated = governance.edit_memory(ctx, memory_id, body.model_dump(exclude_none=True),
                                         user_id=user_id, namespace=namespace)
        return _data(request, memory_detail(updated))

    @app.delete("/v1/users/{user_id}/memories/{memory_id}")
    def delete_user_memory(user_id: str, memory_id: str, request: Request,
                           namespace: str | None = None):
        ctx = authenticate(request.headers.get("authorization"), cfg,
                           namespace=namespace, user_id=user_id)
        return _data(request, memory_detail(
            governance.delete_memory(ctx, memory_id, user_id=user_id, namespace=namespace)))

    # ---------- 管理端（04 §2.10-2.20，仅 admin；M02 admin_only 守门） ----------

    @app.get("/admin/whoami")
    def whoami(request: Request):
        authenticate(request.headers.get("authorization"), cfg, admin_only=True)
        return _data(request, {"role": "admin"})

    @app.get("/admin/namespaces")
    def list_namespaces(request: Request):
        authenticate(request.headers.get("authorization"), cfg, admin_only=True)
        return _data(request, {"namespaces": cfg.namespaces.declared})

    @app.get("/admin/memories")
    def list_memories_admin(request: Request, namespace: str | None = None,
                            user_id: str | None = None, agent_id: str | None = None,
                            type: str | None = None, tag: str | None = None,
                            state: str | None = None, page: int = 1,
                            page_size: int | None = None):
        ctx = authenticate(request.headers.get("authorization"), cfg,
                           namespace=namespace, admin_only=True)
        out = governance.list_memories(ctx, namespace=namespace, user_id=user_id,
                                       agent_id=agent_id, memory_type=type, tag=tag,
                                       state=state, page=page, page_size=page_size)
        return _data(request, paginated([memory_summary(i) for i in out["items"]],
                                        out["pagination"]))

    @app.get("/admin/memories/{memory_id}")
    def get_memory_detail_admin(memory_id: str, request: Request):
        ctx = authenticate(request.headers.get("authorization"), cfg, admin_only=True)
        return _data(request, memory_detail(governance.get_detail(ctx, memory_id)))

    @app.patch("/admin/memories/{memory_id}")
    def edit_memory_admin(memory_id: str, body: EditRequest, request: Request):
        ctx = authenticate(request.headers.get("authorization"), cfg, admin_only=True)
        updated = governance.edit_memory(ctx, memory_id, body.model_dump(exclude_none=True))
        return _data(request, memory_detail(updated))

    @app.delete("/admin/memories/{memory_id}")
    def delete_memory_admin(memory_id: str, request: Request):
        ctx = authenticate(request.headers.get("authorization"), cfg, admin_only=True)
        return _data(request, memory_detail(governance.delete_memory(ctx, memory_id)))

    @app.post("/admin/memories/{memory_id}/restore")
    def restore_memory_admin(memory_id: str, request: Request):
        authenticate(request.headers.get("authorization"), cfg, admin_only=True)
        # 恢复矩阵判定在 M10（superseded/archived → active；active/deleted 409）
        return _data(request, memory_detail(lifecycle.restore(store, clock, memory_id)))

    @app.get("/admin/memories/{memory_id}/source")
    def get_memory_source(memory_id: str, request: Request):
        ctx = authenticate(request.headers.get("authorization"), cfg, admin_only=True)
        return _data(request, source_data(governance.resolve_source(ctx, memory_id)))

    @app.get("/admin/memories/{memory_id}/conflicts")
    def get_memory_conflicts(memory_id: str, request: Request):
        ctx = authenticate(request.headers.get("authorization"), cfg, admin_only=True)
        return _data(request, conflict_chain_data(governance.conflict_chain(ctx, memory_id)))

    @app.get("/admin/tasks")
    def list_tasks_admin(request: Request, status: str | None = None,
                         namespace: str | None = None, user_id: str | None = None,
                         agent_id: str | None = None, page: int = 1,
                         page_size: int | None = None):
        ctx = authenticate(request.headers.get("authorization"), cfg,
                           namespace=namespace, admin_only=True)
        out = governance.list_tasks(ctx, status=status, namespace=namespace,
                                    user_id=user_id, agent_id=agent_id,
                                    page=page, page_size=page_size)
        return _data(request, paginated([task_summary(i) for i in out["items"]],
                                        out["pagination"]))

    @app.post("/admin/tasks/{task_id}/rerun")
    def rerun_task_admin(task_id: str, request: Request):
        ctx = authenticate(request.headers.get("authorization"), cfg, admin_only=True)
        if not _ULID_RE.fullmatch(task_id):
            raise QueueError(400, "invalid_argument", "task_id 应为 26 字符 ULID")
        # 重跑判定全在 M04（仅 failed / 原文清理 409 文案），M13 编排透传
        return _data(request, governance.rerun_task(ctx, task_id))