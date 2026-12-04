"""M03 受理与幂等去重（T2.3，REQ-002/023 / AC-002-1/3、023-1~4）。

职责边界：只到「建 pending 任务并返回」——不含 M04 队列调度、M06 提取；
**受理路径零模型调用**（结构性保证：本模块不依赖 ModelGateway，AC-002-1 的
「≤500ms」与「根本没调模型」由 call_count()==0 断言证明，非仅测速）。

五个定死口径（2026-12-04 用户指令 + 冻结文档）：
1. content_hash 规范化（03 §2.7，T2.3 补 strip）：输入**仅 messages**（不含作用域）；
   每条 text 首尾 strip（内部空白不压缩）；json.dumps(sort_keys=True,
   ensure_ascii=False, separators=(",",":")) UTF-8 后 SHA-256 hex（64 字符）。
2. 去重优先级与作用域：**同时命中以幂等键为准**（REQ-023）；两条去重作用域均为
   namespace+user_id+agent_id；content_hash 命中 **failed 任务同样拦截**（D-7：
   failed 恢复路径是控制台重跑，不是重新 add）；窗口边界 **created_at >= now-24h**
   （含等号，03 §2.5 冻结口径）；幂等保留期 expires_at = created_at+7d，
   **expires_at <= now 即过期**，命中过期记录同事务删旧建新（D-8）。
3. messages 校验（openapi Message schema 真相源）：数量 1..messages_max（可配）；
   每条恰含 role/text 两键（additionalProperties=false）；role ∈ {user, assistant}
   （D-10）；text 非空（strip 后）；错误信息指出第几条（0 基下标）。
4. 对外一致：幂等命中 / hash 命中 / 全新受理三种情况返回**完全同构**
   （task_id + status="accepted"），不暴露命中原因；日志 reason 三分可诊断。
5. 并发正确性：进程内锁串行化「查重+写入」临界区（D2 单进程单实例假设）；
   任务 + 幂等记录**单事务**复合写入（database_rules §6.7）。UNIQUE 只防幂等键
   并发，content_hash 无 UNIQUE，靠锁防并发双写。

查询纪律：读复用 M17 原语（IdempotencyRepo）；content_hash 窗口查询与复合写入
在 M03 内拼 SQL（本任务约束允许；显式列名，database_rules §6.8）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from dataclasses import dataclass

from memserve.adapters.context import AccessContext
from memserve.runtime.clock import Clock
from memserve.runtime.config import Config
from memserve.runtime.repositories import IdempotencyRepo, new_ulid
from memserve.runtime.store import Store

log = logging.getLogger("memserve.intake")

_ALLOWED_ROLES = ("user", "assistant")
_MESSAGE_KEYS = {"role", "text"}


class IntakeError(Exception):
    """受理校验失败：400 invalid_argument（retryable=False，api_rules §6.7）。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.status_code = 400
        self.code = "invalid_argument"
        self.message = message

    @property
    def retryable(self) -> bool:
        return False


@dataclass(frozen=True)
class AcceptResult:
    """受理结果：三种情况（new/idempotent_hit/content_hash_hit）对外完全同构。"""

    task_id: str
    status: str = "accepted"


def validate_messages(messages, max_count: int) -> None:
    """messages 校验（AC-002-3 / openapi Message schema）；错误指出第几条（0 基）。"""
    if not isinstance(messages, list):
        raise IntakeError(f"messages 必须为数组，实际 {type(messages).__name__}")
    if not 1 <= len(messages) <= max_count:
        raise IntakeError(f"messages 数量越界：期望 1..{max_count}，实际 {len(messages)}")
    for i, m in enumerate(messages):
        if not isinstance(m, dict):
            raise IntakeError(f"messages[{i}] 必须为对象，实际 {type(m).__name__}")
        keys = set(m)
        missing = _MESSAGE_KEYS - keys
        if missing:
            raise IntakeError(f"messages[{i}] 缺少字段：{sorted(missing)}（期望 role/text）")
        extra = keys - _MESSAGE_KEYS
        if extra:
            raise IntakeError(f"messages[{i}] 含白名单外字段：{sorted(extra)}（仅允许 role/text）")
        if m["role"] not in _ALLOWED_ROLES:
            raise IntakeError(f"messages[{i}].role 非法取值：{m['role']!r}（期望 user/assistant）")
        if not isinstance(m["text"], str) or not m["text"].strip():
            raise IntakeError(f"messages[{i}].text 必须为非空字符串（首尾空白不计内容）")


def compute_content_hash(messages: list[dict]) -> str:
    """content_hash（03 §2.7）：仅 messages；text 首尾 strip；规范化 JSON → SHA-256 hex。

    键顺序无关（sort_keys）；首尾空白无关（strip）；内部空白保留（不压缩）。
    调用前 messages 已经 validate_messages（恰含 role/text 两键）。
    """
    normalized = [{"role": m["role"], "text": m["text"].strip()} for m in messages]
    payload = json.dumps(normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class Intake:
    """M03 受理入口（T2.8 路由消费）：校验 → 幂等 → hash 去重 → 建 pending。"""

    def __init__(self, store: Store, cfg: Config, clock: Clock):
        self._store = store
        self._cfg = cfg
        self._clock = clock
        self._idem = IdempotencyRepo(store)
        # D2 单进程单实例：实例锁即进程锁；多实例共享库须改 DB 级串行化（本版不存在该形态）
        self._lock = threading.Lock()

    def accept(self, ctx: AccessContext, messages: list, *, agent_id: str,
               idempotency_key: str | None = None) -> AcceptResult:
        """受理 add：返回 task_id + accepted；校验失败抛 IntakeError(400)。

        ctx 提供 namespace/user_id（M02 约束）；agent_id 为逐请求作用域参数。
        """
        validate_messages(messages, self._cfg.ingest.messages_max)
        if not isinstance(agent_id, str) or not agent_id:
            raise IntakeError(f"agent_id 必填且非空（作用域强制），实际={agent_id!r}")
        if idempotency_key is not None:
            if not isinstance(idempotency_key, str) or not idempotency_key.strip():
                raise IntakeError("idempotency_key 非法：期望非空字符串（省略请传 None）")

        ns, uid = ctx.namespace, ctx.user_id
        with self._lock:
            now = self._clock.now_ms()

            # ① 幂等键优先（REQ-023：同时命中以幂等键为准）
            expired_record = False
            if idempotency_key is not None:
                rec = self._idem.get_idempotency_record(ns, uid, agent_id, idempotency_key)
                if rec is not None:
                    if rec["expires_at"] > now:
                        return self._hit("idempotent_hit", rec["task_id"], ns)
                    expired_record = True  # D-8：过期竞态，下方同事务删旧建新

            # ② content_hash 24h 窗口去重（含 failed，D-7；边界 >=，03 §2.5）
            h = compute_content_hash(messages)
            window_start = now - self._cfg.ingest.content_hash_window_hours * 3_600_000
            row = self._store.connection().execute(
                "SELECT task_id FROM tasks "
                "WHERE namespace = ? AND user_id = ? AND agent_id = ? "
                "AND content_hash = ? AND created_at >= ? "
                "ORDER BY created_at ASC, id ASC LIMIT 1",
                (ns, uid, agent_id, h, window_start),
            ).fetchone()
            if row is not None:
                return self._hit("content_hash_hit", row["task_id"], ns)

            # ③ 全新受理：单事务 [删过期幂等记录] + 建 pending 任务 + [建幂等记录]
            task_id = new_ulid(self._clock)
            expires_at = now + self._cfg.ingest.idempotency_retention_days * 86_400_000
            with self._store.transaction() as conn:
                if expired_record:
                    conn.execute(
                        "DELETE FROM idempotency_records "
                        "WHERE namespace = ? AND user_id = ? AND agent_id = ? AND idempotency_key = ?",
                        (ns, uid, agent_id, idempotency_key),
                    )
                conn.execute(
                    "INSERT INTO tasks (task_id, namespace, user_id, agent_id, idempotency_key, "
                    "messages, content_hash, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                    (task_id, ns, uid, agent_id, idempotency_key,
                     json.dumps(messages, ensure_ascii=False, separators=(",", ":")),
                     h, now),
                )
                if idempotency_key is not None:
                    conn.execute(
                        "INSERT INTO idempotency_records (namespace, user_id, agent_id, "
                        "idempotency_key, task_id, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (ns, uid, agent_id, idempotency_key, task_id, now, expires_at),
                    )
            return self._hit("new", task_id, ns)

    @staticmethod
    def _hit(reason: str, task_id: str, namespace: str) -> AcceptResult:
        # 对外同构（不暴露命中原因）；对内日志三分（排查「为什么只收到一个任务」）
        log.info("受理完成", extra={"fields": {
            "reason": reason, "task_id": task_id, "namespace": namespace,
        }})
        return AcceptResult(task_id=task_id)