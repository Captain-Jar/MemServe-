"""M04 任务队列与状态机原语（T2.4，REQ-005/024/026 / 需求 2.4 状态机）。

状态机（00-需求文档.md:89-103，唯一一套）：
    pending ─领取─▶ running ─成功─▶ extracted（终态）
                     ├─可重试失败─▶ pending（退避等待）
                     └─不可重试 / 重试超限─▶ failed
    failed ─重跑─▶ pending；running ─租约超时─▶ pending

口径（出处见代码地图）：
- 退避：next_retry_at = 失败时刻 + retry_base_seconds × retry_multiplier^(k-1)，
  k = 递增后的 retry_count（1..retry_max）；默认序列 2s/4s/8s/16s/32s（AC-005-2）；
  第 retry_max+1 次失败 → failed（retry_count 保持上限值）。
- 不可重试失败 → 直接 failed，retry_count 不变（首次失败即 0，AC-005-3）。
- error_type 落库用**存储码**（to_storage_code，两层不得互相替代，2026-12-04 裁决）。
- retain_until：终态时设置/重算——extracted = now+90d、failed = now+7d（可配）；
  非终态恒 NULL（requeue 置 NULL，重跑成功后由 complete 重算，AC-024-5）。
- 读取面 null 语义（openapi.yaml:1137/1146）：next_retry_at 非退避等待为 null
  （领取时清 NULL）；lease_expires_at 非 running 为 null。
- 启动回收（recover_running）**无条件**全部 running → pending（AC-005-1）；
  租约超时回收（recover_expired_leases）只动 lease_expires_at <= now 的 running——
  两条不同路径，不得合并。
- requeue 仅 failed → pending，其余 409；原文已清理（messages NULL）→ 409 +
  Q-A2 可操作提示（04-API接口设计.md:212）。
- 解耦约束 1：**本模块禁 import worker/extract**（M04↔M06 无循环依赖，静态检查拦截）。
- 时间一律由调用方经 clock 取时传入（本模块不取时，D7）。
"""

from __future__ import annotations

import json
import logging

from memserve.llm.errors import RETRYABLE_TYPES, ErrorType, to_storage_code
from memserve.runtime.config import Config
from memserve.runtime.store import Store

log = logging.getLogger("memserve.queue")

_DAY_MS = 86_400_000

# Q-A2 裁决文案（04-API接口设计.md:212，逐字）
RERUN_PURGED_MESSAGE = "原文已清理（保留期已过），无法重跑；如需重新提交本次对话，请调用 POST /v1/add"

# REQ-026 七字段（04-API接口设计.md:115 / openapi.yaml:1128）
_STATUS_FIELDS = (
    "status, retry_count, next_retry_at, error_type, created_at, lease_expires_at, last_error_at"
)


class QueueError(Exception):
    """队列操作失败：409 invalid_state / 404 not_found（T2.8 映射统一错误包络）。"""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    @property
    def retryable(self) -> bool:
        return False


class TaskQueue:
    """M04 队列原语：领取 / 续约 / 完成 / 失败上报 / 重跑 / 两条回收路径 / 状态读取面。"""

    def __init__(self, store: Store, cfg: Config):
        self._store = store
        self._cfg = cfg

    # ---------- 领取与续约 ----------

    def claim_due(self, now: int) -> dict | None:
        """领取一个到期 pending → running + 租约（原子，竞争失败自动重选）。

        到期 = next_retry_at IS NULL 或 <= now（退避未到期不可领取，需求 2.4）；
        FIFO：created_at 升序。领取清 next_retry_at（非退避等待为 null）。
        """
        lease_ms = self._cfg.queue.lease_seconds * 1000
        while True:
            row = self._store.connection().execute(
                "SELECT task_id FROM tasks WHERE status = 'pending' "
                "AND (next_retry_at IS NULL OR next_retry_at <= ?) "
                "ORDER BY created_at, id LIMIT 1",
                (now,),
            ).fetchone()
            if row is None:
                return None
            task_id = row["task_id"]
            with self._store.transaction() as conn:
                # 守卫必须复查到期谓词（T2.9 集成暴露的竞态修复，2026-12-04 授权）：
                # SELECT 与 UPDATE 之间他 worker 可能完成「失败→退避」提交，任务回到
                # pending 但 next_retry_at 未到期——只查 status 会提前领取跳过退避。
                cur = conn.execute(
                    "UPDATE tasks SET status = 'running', lease_expires_at = ?, next_retry_at = NULL "
                    "WHERE task_id = ? AND status = 'pending' "
                    "AND (next_retry_at IS NULL OR next_retry_at <= ?)",
                    (now + lease_ms, task_id, now),
                )
            if cur.rowcount == 1:
                return self._claimed_task(task_id)
            # 并发竞争落败（他线程已领取）→ 重选下一个到期任务

    def renew(self, task_id: str, now: int) -> bool:
        """续约（仅 running）：租约重置为 now + lease_seconds。"""
        with self._store.transaction() as conn:
            cur = conn.execute(
                "UPDATE tasks SET lease_expires_at = ? WHERE task_id = ? AND status = 'running'",
                (now + self._cfg.queue.lease_seconds * 1000, task_id),
            )
        return cur.rowcount == 1

    # ---------- 终态上报 ----------

    def complete(self, task_id: str, now: int) -> bool:
        """成功上报：running → extracted；retain_until = now + extracted_retention_days。"""
        with self._store.transaction() as conn:
            cur = conn.execute(
                "UPDATE tasks SET status = 'extracted', lease_expires_at = NULL, "
                "next_retry_at = NULL, retain_until = ? "
                "WHERE task_id = ? AND status = 'running'",
                (now + self._cfg.queue.extracted_retention_days * _DAY_MS, task_id),
            )
        return cur.rowcount == 1

    def report_failure(self, task_id: str, error_type: ErrorType | str, now: int) -> str:
        """失败上报（M05 语义码入参）→ 分流：退避 pending 或 failed；返回新状态。

        可重试且 retry_count < retry_max：retry_count+1，next_retry_at = now + 基数×倍率^(k-1)；
        否则 failed（不可重试 retry_count 不变；超限保持上限值）。retain_until 仅 failed 时设 7d。
        """
        et = ErrorType(error_type)
        storage = to_storage_code(et)  # 语义码 → 存储码（DB CHECK 五枚举）
        q = self._cfg.queue
        row = self._store.connection().execute(
            "SELECT retry_count FROM tasks WHERE task_id = ? AND status = 'running'",
            (task_id,),
        ).fetchone()
        if row is None:
            raise QueueError(409, "invalid_state", f"失败上报要求 running 状态：task_id={task_id}")
        if et in RETRYABLE_TYPES and row["retry_count"] < q.retry_max:
            k = row["retry_count"] + 1
            delay_ms = int(q.retry_base_seconds * (q.retry_multiplier ** (k - 1)) * 1000)
            with self._store.transaction() as conn:
                cur = conn.execute(
                    "UPDATE tasks SET status = 'pending', retry_count = ?, next_retry_at = ?, "
                    "last_error_at = ?, error_type = ?, lease_expires_at = NULL "
                    "WHERE task_id = ? AND status = 'running'",
                    (k, now + delay_ms, now, storage, task_id),
                )
            if cur.rowcount != 1:
                raise QueueError(409, "invalid_state", f"失败上报竞争失败（已非 running）：task_id={task_id}")
            return "pending"
        with self._store.transaction() as conn:
            cur = conn.execute(
                "UPDATE tasks SET status = 'failed', next_retry_at = NULL, last_error_at = ?, "
                "error_type = ?, lease_expires_at = NULL, retain_until = ? "
                "WHERE task_id = ? AND status = 'running'",
                (now, storage, now + q.failed_retention_days * _DAY_MS, task_id),
            )
        if cur.rowcount != 1:
            raise QueueError(409, "invalid_state", f"失败上报竞争失败（已非 running）：task_id={task_id}")
        return "failed"

    # ---------- 重跑（控制台 rerun 的 M04 面） ----------

    def requeue(self, task_id: str) -> None:
        """failed → pending（仅此一条边）；重置重试预算与保留期，保留错误历史供诊断。"""
        row = self._store.connection().execute(
            "SELECT status, messages FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise QueueError(404, "not_found", f"任务不存在：task_id={task_id}")
        if row["status"] != "failed":
            raise QueueError(409, "invalid_state", f"仅 failed 任务可重跑，当前状态={row['status']}")
        if row["messages"] is None:
            raise QueueError(409, "invalid_state", RERUN_PURGED_MESSAGE)
        with self._store.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET status = 'pending', retry_count = 0, next_retry_at = NULL, "
                "lease_expires_at = NULL, retain_until = NULL "
                "WHERE task_id = ? AND status = 'failed'",
                (task_id,),
            )
        log.info("任务重跑入队", extra={"fields": {"task_id": task_id}})

    # ---------- 两条回收路径（不得合并） ----------

    def recover_running(self) -> int:
        """启动回收（AC-005-1）：**无条件**全部 running → pending，返回回收条数。"""
        with self._store.transaction() as conn:
            cur = conn.execute(
                "UPDATE tasks SET status = 'pending', lease_expires_at = NULL WHERE status = 'running'"
            )
        return cur.rowcount

    def recover_expired_leases(self, now: int) -> int:
        """租约超时回收（AC-005-6）：仅 lease_expires_at <= now 的 running → pending。"""
        with self._store.transaction() as conn:
            cur = conn.execute(
                "UPDATE tasks SET status = 'pending', lease_expires_at = NULL "
                "WHERE status = 'running' AND lease_expires_at <= ?",
                (now,),
            )
        return cur.rowcount

    # ---------- 状态读取面（供 M13 组装 REQ-026；可见性过滤在 M13/路由层） ----------

    def status_fields(self, task_id: str) -> dict | None:
        """恰 7 字段（AC-026-1）；不存在返回 None（路由层映射 404）。"""
        row = self._store.connection().execute(
            f"SELECT {_STATUS_FIELDS} FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def task_namespace(self, task_id: str) -> str | None:
        """装配支撑读（T2.8）：任务所属 namespace，供路由层做调用方可见性判定
        （AC-026-3 跨 namespace 404）；不存在返回 None。非业务判定，仅定位。"""
        row = self._store.connection().execute(
            "SELECT namespace FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        return row["namespace"] if row is not None else None

    # ---------- 内部 ----------

    def _claimed_task(self, task_id: str) -> dict:
        row = self._store.connection().execute(
            "SELECT task_id, namespace, user_id, agent_id, messages, retry_count, created_at "
            "FROM tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        d = dict(row)
        d["messages"] = json.loads(d["messages"]) if d["messages"] is not None else None
        return d