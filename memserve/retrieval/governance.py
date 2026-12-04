"""M13 治理查询（T3.4，REQ-013/014/026 / 01-功能模块梳理.md M13）。

**只做编排，不判定**（01:156 审核补充，T3.4 任务 §零硬约束）：
- 编辑白名单与状态校验 → memory/edit.py；状态流转 → memory/lifecycle.py；
- 重跑状态语义（仅 failed→pending、其余 409、原文已清理 409 文案）→ ingest/queue.py requeue；
- 权限判定 → M02（本模块只消费 ctx 做二次防线）；过期标记写入 → M14（本模块只读）；
- 混合检索排序 → M12（本模块不做语义检索）。
本模块职责：取数据 → 组合 → 返回；调用原语 → 转发结果。
**全模块无直接写库**（无 UPDATE/INSERT/DELETE SQL；写操作仅经 edit/lifecycle/queue 转发）。

契约出处（T3.4 代码地图有核对表）：
- 列表：六维筛选在 SQL 层；分页 {page,page_size,total}；created_at 降序（04:54）；
  page_size 默认 cfg.console.page_size、上限 100（D-A5 设计护栏，04:325，非 33 项可配置）；
  admin namespace 省略=全部已声明、state 省略=不过滤（四态，D-A11，04:329）；caller 仅 active；
- 明细：2.1 全字段 + state_changed_at 共 16 字段（04:168，Q3；任务文件字段清单漏
  state_changed_at，按原文实现）；用户维度同构（D-A2，04:322）；跨 user / 不存在 404；
- 溯源 SourceData（04 §2.17）：过期 → messages=null + expired=true，原文条数 0（AC-024-4）；
  任务记录永久保留，source_task_id 始终可解析（AC-024-6）；M13 只读标记不写；
- 冲突链 ConflictChainData（04 §2.18）：四要素（AC-006-2，00:193）、decided_at 升序、
  已物理清理节点 purged=true / state/content=null；
- 任务查询恰 7 字段（AC-026-1，00:341）；error_type 返回**存储码原样**（03:254），
  不做 to_storage_code 的反向映射；caller 跨 namespace 404（AC-026-3）；
- 重跑响应 {task_id, status:"pending"}（04 §2.20）；409/404 由 M04 判定，本模块透传。
"""

from __future__ import annotations

import json

from memserve.adapters.context import AccessContext
from memserve.ingest.queue import TaskQueue
from memserve.memory import edit, lifecycle
from memserve.memory.lifecycle import STATES
from memserve.memory.scoring import MEMORY_TYPES
from memserve.runtime.clock import Clock
from memserve.runtime.config import Config
from memserve.runtime.repositories import ConflictRepo, MemoryRepo, TaskRepo
from memserve.runtime.store import Store

# page_size 上限（D-A5 设计护栏，04-API接口设计.md:325；非 33 项可配置参数，
# 与 openapi 硬上限口径一致，04:347）
_PAGE_SIZE_MAX = 100

# 列表项 11 字段（openapi.yaml MemorySummary required，:1017-1018）
_SUMMARY_COLS = (
    "memory_id, namespace, user_id, agent_id, type, content, importance, "
    "tags, state, created_at, last_seen_at"
)
# 明细 16 字段 = 2.1 全字段 + state_changed_at（04:168）；经 MemoryRepo.get_memory 返回
# 定位列（作用域解析用，显式列名，database_rules §6.8）
_LOCATE_COLS = "memory_id, namespace, user_id, agent_id"


class GovernanceError(Exception):
    """治理服务错误：携带 status_code/code/message（T2.8 统一错误包络口径，同 QueueError）。"""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    @property
    def retryable(self) -> bool:
        return False


class GovernanceService:
    """M13：六维列表 / 明细 / 溯源 / 冲突链 / 任务查询 / 重跑编排 / 用户维度四操作。

    用户维度四操作（AC-014-1）复用同一组方法（caller ctx + user_id 参数）：
    列表=list_memories、获取=get_detail、编辑=edit_memory、删除=delete_memory。
    """

    def __init__(self, store: Store, cfg: Config, clock: Clock, queue: TaskQueue):
        self._store = store
        self._cfg = cfg
        self._clock = clock
        self._queue = queue
        self._repo = MemoryRepo(store)
        self._tasks = TaskRepo(store)
        self._conflicts = ConflictRepo(store)

    # ---------- 能力 1：六维筛选列表（AC-013-2） ----------

    def list_memories(self, ctx: AccessContext, *, namespace: str | None = None,
                      user_id: str | None = None, agent_id: str | None = None,
                      memory_type: str | None = None, tag: str | None = None,
                      state: str | None = None, page: int = 1,
                      page_size: int | None = None) -> dict:
        """治理列表（admin）/ 用户维度列表（caller），返回 {items, pagination}。

        六维筛选全部在 SQL 层（不得召回全量后 Python 过滤）；tag 走 json_each（03:249）。
        admin：namespace 省略=全部已声明、state 省略=不过滤（D-A11）；
        caller：namespace 固定 ctx、仅 active、user 固定 ctx（代调跨 user → 条数 0，AC-014-3）。
        """
        page, page_size = self._validate_pagination(page, page_size)
        if memory_type is not None and memory_type not in MEMORY_TYPES:
            raise GovernanceError(400, "invalid_argument",
                                  f"type 非法：期望 ∈ {MEMORY_TYPES}，实际={memory_type!r}")
        if tag is not None and (not isinstance(tag, str) or not tag):
            raise GovernanceError(400, "invalid_argument", f"tag 必须为非空字符串，实际={tag!r}")

        where: list[str] = []
        params: list = []
        if ctx.role == "caller":
            if namespace is not None and namespace != ctx.namespace:
                raise GovernanceError(403, "forbidden", "namespace 与 Key 绑定值不一致（REQ-018）")
            if state is not None:
                raise GovernanceError(403, "forbidden", "state 过滤仅管理员 Key 可用")
            where.append("namespace = ?")
            params.append(ctx.namespace)
            where.append("state = 'active'")  # caller 仅 active（04 §2.6）
            where.append("user_id = ?")
            params.append(ctx.user_id)
            if user_id is not None and user_id != ctx.user_id:
                # 代调跨 user：两个等值条件矛盾 → SQL 自然返回 0 条（AC-014-3）
                where.append("user_id = ?")
                params.append(user_id)
        else:
            ns = namespace if namespace is not None else ctx.namespace
            if ns is None:
                declared = self._cfg.namespaces.declared
                where.append(f"namespace IN ({','.join('?' for _ in declared)})")
                params.extend(declared)
            else:
                where.append("namespace = ?")
                params.append(ns)
            if state is not None:
                if state not in STATES:
                    raise GovernanceError(400, "invalid_argument",
                                          f"state 取值非法：期望 ∈ {STATES}，实际={state!r}")
                where.append("state = ?")
                params.append(state)
            if user_id is not None:
                where.append("user_id = ?")
                params.append(user_id)
        if agent_id is not None:
            where.append("agent_id = ?")
            params.append(agent_id)
        if memory_type is not None:
            where.append("type = ?")
            params.append(memory_type)
        if tag is not None:
            where.append("EXISTS (SELECT 1 FROM json_each(tags) WHERE value = ?)")
            params.append(tag)
        cond = " AND ".join(where)
        total = self._store.connection().execute(
            f"SELECT count(*) AS n FROM memories WHERE {cond}", params
        ).fetchone()["n"]
        rows = self._store.connection().execute(
            f"SELECT {_SUMMARY_COLS} FROM memories WHERE {cond} "
            "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            [*params, page_size, (page - 1) * page_size],
        ).fetchall()
        items = []
        for r in rows:
            item = {k: r[k] for k in r.keys()}
            item["tags"] = json.loads(item["tags"])
            items.append(item)
        return {"items": items, "pagination": {"page": page, "page_size": page_size, "total": total}}

    # ---------- 能力 2：单条明细（Q3 / D-A2，16 字段） ----------

    def get_detail(self, ctx: AccessContext, memory_id: str, *,
                   user_id: str | None = None, namespace: str | None = None) -> dict:
        """全字段明细（含 state_changed_at，04:168）；用户维度同构（D-A2）。

        跨 user / 不存在 → 404（AC-014-3）；caller 的 namespace 固定 ctx。
        """
        row = self._locate(ctx, memory_id, user_id=user_id, namespace=namespace)
        return self._repo.get_memory(row["namespace"], row["user_id"], row["agent_id"], memory_id)

    # ---------- 能力 3：溯源解析（AC-003-4 / 013-3 / 024-4 / 024-6，三分支） ----------

    def resolve_source(self, ctx: AccessContext, memory_id: str) -> dict:
        """SourceData（04 §2.17）：记忆 → source_task_id → tasks.messages。

        分支 1 resolvable=true 且原文在 → 返回 messages；
        分支 2 resolvable=false → messages=null + expired=true（原文条数 0，AC-024-4）；
        分支 3 原文已清理（messages=null）但任务记录在 → 仍解析到任务，expired=true（AC-024-6）。
        过期标记只读不写（写入归 M14）。
        """
        self._require_admin(ctx, "来源追溯")
        row = self._store.connection().execute(
            "SELECT memory_id, namespace, source_ref, source_task_id FROM memories WHERE memory_id = ?",
            (memory_id,),
        ).fetchone()
        if row is None:
            raise GovernanceError(404, "not_found", f"记忆不存在：memory_id={memory_id}")
        task = self._tasks.get_task_admin(row["namespace"], row["source_task_id"])
        if task is None:
            # 防御：任务记录永久保留（00:123），悬空即数据异常（AC-024-6 不变量破坏）
            raise GovernanceError(404, "not_found",
                                  f"来源任务记录不存在（悬空 source_task_id={row['source_task_id']}，AC-024-6 不变量）")
        source_ref = json.loads(row["source_ref"])
        messages = task["messages"]
        expired = messages is None or source_ref.get("resolvable") is False
        return {
            "memory_id": memory_id,
            "source_ref": source_ref,
            "source_task_id": row["source_task_id"],
            "task_status": task["status"],  # 溯源视图别名（04 §2.17，枚举同 TaskState）
            "retain_until": task["retain_until"],
            "messages": None if expired else messages,
            "expired": expired,
        }

    # ---------- 能力 4：冲突链审查（AC-013-5 / 006-2） ----------

    def conflict_chain(self, ctx: AccessContext, memory_id: str) -> dict:
        """ConflictChainData（04 §2.18）：四要素记录（decided_at 升序）+ 节点摘要。

        双向遍历经 ConflictRepo 原语（被谁替换 / 替换了谁）；已物理清理节点
        purged=true、state/content=null（冲突链永久保留，03 D-4）。无冲突返回空数组。
        """
        self._require_admin(ctx, "冲突链审查")
        self._locate(ctx, memory_id)  # 存在性（404）；admin 无作用域裁剪
        records = self._conflicts.list_conflicts_for_memory(memory_id)
        node_ids: list[str] = []
        for rec in records:
            for mid in (rec["new_memory_id"], rec["old_memory_id"]):
                if mid not in node_ids:
                    node_ids.append(mid)
        related = []
        for mid in node_ids:
            node = self._store.connection().execute(
                "SELECT memory_id, state, content FROM memories WHERE memory_id = ?", (mid,)
            ).fetchone()
            if node is None:
                related.append({"memory_id": mid, "state": None, "content": None, "purged": True})
            else:
                related.append({"memory_id": mid, "state": node["state"],
                                "content": node["content"], "purged": False})
        return {"memory_id": memory_id, "records": records, "related_memories": related}

    # ---------- 能力 5：任务状态查询（REQ-026，恰 7 字段） ----------

    def task_status(self, ctx: AccessContext, task_id: str) -> dict:
        """恰 7 字段（AC-026-1）；不存在 404（AC-026-2）；caller 跨 namespace 404（AC-026-3）。

        error_type 为存储码原样（timeout/http_429/http_5xx/http_400/content_violation，
        03:254），**不做反向映射**（to_storage_code 方向相反，llm/errors.py:40-52）。
        7 字段读取面经 M04 status_fields（queue.py:209-214），本模块只组合可见性。
        """
        fields = self._queue.status_fields(task_id)
        if fields is None:
            raise GovernanceError(404, "not_found", f"任务不存在：task_id={task_id}")
        if ctx.role == "caller":
            ns = self._queue.task_namespace(task_id)
            if ns != ctx.namespace:
                raise GovernanceError(404, "not_found", f"任务不存在：task_id={task_id}")
        return fields

    # ---------- 能力 6：失败任务重跑编排（AC-005-4，判定全在 M04） ----------

    def rerun_task(self, ctx: AccessContext, task_id: str) -> dict:
        """接收请求 → 调 M04 requeue → 返回 {task_id, status:"pending"}（04 §2.20）。

        仅 failed 可重跑 / 其余 409 / 原文已清理 409 + 可操作文案（Q-A2）全部由
        queue.requeue 判定并抛出，本模块**透传**，不自行判断状态。
        """
        self._require_admin(ctx, "失败任务重跑")
        self._queue.requeue(task_id)  # QueueError(404/409) 原样透传
        return {"task_id": task_id, "status": "pending"}

    # ---------- 任务列表（04 §2.19；T3.7 经用户授权新增编排方法，既有方法零改动） ----------

    # 任务状态枚举。出处：openapi.yaml TaskState（:908，需求 2.4）；schema 变更时同步排查
    _TASK_STATES = ("pending", "running", "extracted", "failed")
    # 任务列表项 10 字段（openapi.yaml TaskSummary required :1157-1158，不含 messages）
    _TASK_SUMMARY_COLS = (
        "task_id, namespace, user_id, agent_id, status, retry_count, "
        "error_type, last_error_at, created_at, retain_until"
    )

    def list_tasks(self, ctx: AccessContext, *, status: str | None = None,
                   namespace: str | None = None, user_id: str | None = None,
                   agent_id: str | None = None, page: int = 1,
                   page_size: int | None = None) -> dict:
        """治理任务列表（仅 admin，04 §2.19）：四维过滤在 SQL 层 + 分页，created_at 降序。

        namespace 省略 = 全部已声明（D-A11 同口径）；messages 原文不在列表返回
        （溯源走 source 端点）；任务记录永久保留（REQ-024）。只编排不判定。
        """
        self._require_admin(ctx, "任务列表")
        page, page_size = self._validate_pagination(page, page_size)
        if status is not None and status not in self._TASK_STATES:
            raise GovernanceError(400, "invalid_argument",
                                  f"status 取值非法：期望 ∈ {self._TASK_STATES}，实际={status!r}")
        where: list[str] = []
        params: list = []
        ns = namespace if namespace is not None else ctx.namespace
        if ns is None:
            declared = self._cfg.namespaces.declared
            where.append(f"namespace IN ({','.join('?' for _ in declared)})")
            params.extend(declared)
        else:
            where.append("namespace = ?")
            params.append(ns)
        if status is not None:
            where.append("status = ?")
            params.append(status)
        if user_id is not None:
            where.append("user_id = ?")
            params.append(user_id)
        if agent_id is not None:
            where.append("agent_id = ?")
            params.append(agent_id)
        cond = " AND ".join(where)
        total = self._store.connection().execute(
            f"SELECT count(*) AS n FROM tasks WHERE {cond}", params
        ).fetchone()["n"]
        rows = self._store.connection().execute(
            f"SELECT {self._TASK_SUMMARY_COLS} FROM tasks WHERE {cond} "
            "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            [*params, page_size, (page - 1) * page_size],
        ).fetchall()
        items = [{k: r[k] for k in r.keys()} for r in rows]
        return {"items": items, "pagination": {"page": page, "page_size": page_size, "total": total}}

    # ---------- 能力 7：用户维度编辑 / 删除（AC-014-1/2/3，转发不判定） ----------

    def edit_memory(self, ctx: AccessContext, memory_id: str, updates: dict, *,
                    user_id: str | None = None, namespace: str | None = None) -> dict:
        """转发 memory/edit.py：白名单（content/importance/tags）与状态校验都在那里。

        state 变化次数 0 由 edit.py 保证（AC-014-2）；跨 user 404 由定位作用域保证。
        """
        row = self._locate(ctx, memory_id, user_id=user_id, namespace=namespace)
        scope = (row["namespace"], row["user_id"], row["agent_id"])
        return edit.edit_memory(self._store, memory_id, updates, scope=scope)

    def delete_memory(self, ctx: AccessContext, memory_id: str, *,
                      user_id: str | None = None, namespace: str | None = None) -> dict:
        """转发 memory/lifecycle.py delete：仅 active→deleted，其余 409（矩阵在 M10）。"""
        row = self._locate(ctx, memory_id, user_id=user_id, namespace=namespace)
        scope = (row["namespace"], row["user_id"], row["agent_id"])
        return lifecycle.delete(self._store, self._clock, memory_id, scope=scope)

    # ---------- 内部：定位与校验（编排支撑，非业务判定） ----------

    def _locate(self, ctx: AccessContext, memory_id: str, *,
                user_id: str | None = None, namespace: str | None = None) -> dict:
        """按角色定位记忆作用域行；跨 user / 不存在 → 404（AC-014-3）。"""
        if not isinstance(memory_id, str) or not memory_id:
            raise GovernanceError(400, "invalid_argument", f"memory_id 必须为非空字符串，实际={memory_id!r}")
        where = ["memory_id = ?"]
        params: list = [memory_id]
        if ctx.role == "caller":
            if namespace is not None and namespace != ctx.namespace:
                raise GovernanceError(403, "forbidden", "namespace 与 Key 绑定值不一致（REQ-018）")
            where.append("namespace = ?")
            params.append(ctx.namespace)
            where.append("user_id = ?")
            params.append(ctx.user_id)
            if user_id is not None and user_id != ctx.user_id:
                raise GovernanceError(404, "not_found",
                                      f"记忆不存在或不在作用域内：memory_id={memory_id}")
        else:
            ns = namespace if namespace is not None else ctx.namespace
            if ns is not None:
                where.append("namespace = ?")
                params.append(ns)
            if user_id is not None:
                where.append("user_id = ?")
                params.append(user_id)
        row = self._store.connection().execute(
            f"SELECT {_LOCATE_COLS} FROM memories WHERE {' AND '.join(where)}", params
        ).fetchone()
        if row is None:
            raise GovernanceError(404, "not_found", f"记忆不存在或不在作用域内：memory_id={memory_id}")
        return dict(row)

    def _validate_pagination(self, page: int, page_size: int | None) -> tuple[int, int]:
        """page 1 起；page_size 默认 cfg.console.page_size，上限 100（D-A5 设计护栏）。"""
        if not isinstance(page, int) or isinstance(page, bool) or page < 1:
            raise GovernanceError(400, "invalid_argument", f"page 必须为 >= 1 的整数，实际={page!r}")
        ps = self._cfg.console.page_size if page_size is None else page_size
        if not isinstance(ps, int) or isinstance(ps, bool) or not (1 <= ps <= _PAGE_SIZE_MAX):
            raise GovernanceError(400, "invalid_argument",
                                  f"page_size 越界：期望 1..{_PAGE_SIZE_MAX} 的整数（D-A5），实际={page_size!r}")
        return page, ps

    @staticmethod
    def _require_admin(ctx: AccessContext, op: str) -> None:
        """admin 专属操作的二次防线（权限主判定在 M02，本模块只消费 ctx）。"""
        if ctx.role != "admin":
            raise GovernanceError(403, "forbidden", f"{op}仅管理员 Key 可用")