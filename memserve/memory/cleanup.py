"""M14 清理与保留（T3.5，REQ-009/024 / 01-功能模块梳理.md:158-164）。

五条清理路径（run_once 单入口；CleanupLoop 调度线程仿 Scheduler 模式，bootstrap 步 5 装配）：
1. 低分归档：active 且 type != preference_identity，forget_score < archive_threshold
   → lifecycle.transition 置 archived（AC-009-1/5，00-需求文档.md:230,232,236）；
2. 容量淘汰：单 namespace active > capacity_max → 按遗忘判定分**升序**淘汰至上限，
   目标状态 archived，**identity 不豁免**（R1 裁决，03-数据库设计.md:275，AC-009-6）；
3. archived 保留期满（state_changed_at 起算 30d 可配）→ 物理删除（AC-009-2）；
4. deleted 保留期满（7d 可配）→ 物理删除（AC-009-3）；
5. tasks.retain_until 到期 → messages 置 NULL（任务记录永久保留，AC-024-6）+
   关联记忆 source_ref 置 resolvable=false / expired_at=now，**其余字段不动**
   （会话 ID + 消息定位保留率 100%，AC-024-3）。retain_until 只读不重算（M04 终态写入）。

边界（任务 §零）：
- 状态流转一律经 lifecycle（transition / purge），本模块**不直接写 state**；
- 遗忘判定分经 scoring.forget_score（有效 importance 经 effective_importance，
  新鲜度基准 last_seen_at，T3.3 返工口径）；
- 物理删除经 lifecycle.purge → repositories.delete_memory_physical（级联：向量+FTS 随删，
  tasks / conflict_records 不连带，03 §3.2；冲突链悬空引用为历史记录，允许保留）；
  进程内向量矩阵经 index.remove 增量同步（若装配了 index）。
- forget_enabled=False（评测 B 组）→ **路径 1~4 禁用，路径 5 照常**
  （2026-12-04 用户裁决；00:417「禁用低分归档与保留期清理」、01:162）。
- 幂等：重复执行结果一致（第二次计数全 0）；每次执行写计数日志（任务 §二）。
- 幂等键过期记录清理（01:160 划归 M14）**本任务未实现**：repositories 无删除原语，
  2026-12-04 裁决后置登记（缺口登记表 G14）。
"""

from __future__ import annotations

import json
import logging
import threading

from memserve.memory import lifecycle
from memserve.memory.scoring import effective_importance, forget_score, freshness
from memserve.runtime.clock import Clock
from memserve.runtime.config import Config
from memserve.runtime.repositories import MemoryRepo, TaskRepo
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex

log = logging.getLogger("memserve.cleanup")

_DAY_MS = 86_400_000


class CleanupService:
    """M14：五条清理路径 + 计数。run_once 为「执行一次」入口（调度归 CleanupLoop）。"""

    def __init__(self, store: Store, cfg: Config, clock: Clock,
                 index: VectorIndex | None = None):
        self._store = store
        self._cfg = cfg
        self._clock = clock
        self._index = index  # 物理删除后增量同步矩阵；未装配（dim 未定）时跳过
        self._repo = MemoryRepo(store)
        self._tasks = TaskRepo(store)

    # ---------- 单入口 ----------

    def run_once(self) -> dict:
        """执行一轮清理，返回计数 {archived, evicted, purged_archived, purged_deleted,
        messages_cleaned}。forget_enabled=False 时路径 1~4 计数恒 0（裁决 2026-12-04）。
        每次执行必写计数日志（任务 §二：否则「该删的没删」无从发现）。"""
        now = self._clock.now_ms()
        counts = {"archived": 0, "evicted": 0, "purged_archived": 0,
                  "purged_deleted": 0, "messages_cleaned": 0}
        if self._cfg.internal.forget_enabled:
            counts["archived"] = self.archive_low_score(now)
            counts["evicted"] = self.evict_capacity(now)
            counts["purged_archived"] = self.purge_expired(
                "archived", self._cfg.cleanup.archived_retention_days, now)
            counts["purged_deleted"] = self.purge_expired(
                "deleted", self._cfg.cleanup.deleted_retention_days, now)
        counts["messages_cleaned"] = self.clean_expired_messages(now)
        log.info("清理周期完成", extra={"fields": {
            **counts, "forget_enabled": self._cfg.internal.forget_enabled, "now_ms": now}})
        return counts

    # ---------- 路径 1：低分归档（AC-009-1 / 009-5） ----------

    def archive_low_score(self, now_ms: int) -> int:
        """active 且非 identity，forget_score < archive_threshold（严格 <，「低于阈值」）
        → lifecycle.transition 置 archived。identity 豁免在 SQL 层排除（AC-009-5）。"""
        rows = self._store.connection().execute(
            "SELECT memory_id, type, importance, last_seen_at FROM memories "
            "WHERE state = 'active' AND type != 'preference_identity'"
        ).fetchall()
        n = 0
        for row in rows:
            if self._forget_score(row, now_ms) < self._cfg.cleanup.archive_threshold:
                if self._transition(row["memory_id"], "archived"):
                    n += 1
        return n

    # ---------- 路径 2：容量淘汰（AC-009-6，R1） ----------

    def evict_capacity(self, now_ms: int) -> int:
        """单 namespace active 超 capacity_max → 按遗忘判定分升序淘汰至上限。

        淘汰目标 archived（复用 30d 保留链）；identity 不豁免（R1，03:275）；
        并列按 memory_id 升序确定序（淘汰顺序可复现）。
        """
        groups = self._store.connection().execute(
            "SELECT namespace, count(*) AS n FROM memories WHERE state = 'active' "
            "GROUP BY namespace"
        ).fetchall()
        total = 0
        for g in groups:
            excess = g["n"] - self._cfg.cleanup.capacity_max
            if excess <= 0:
                continue
            rows = self._store.connection().execute(
                "SELECT memory_id, type, importance, last_seen_at FROM memories "
                "WHERE namespace = ? AND state = 'active'", (g["namespace"],)
            ).fetchall()
            scored = [(self._forget_score(r, now_ms), r["memory_id"]) for r in rows]
            scored.sort(key=lambda t: (t[0], t[1]))  # 升序，分低先淘汰
            for _, mid in scored[:excess]:
                if self._transition(mid, "archived"):
                    total += 1
        return total

    # ---------- 路径 3/4：保留期满物理删除（AC-009-2 / 009-3） ----------

    def purge_expired(self, state: str, retention_days: int, now_ms: int) -> int:
        """state ∈ {archived, deleted} 且 now - state_changed_at >= 保留期 → 物理删除。

        计时起点 state_changed_at（流转时刷新，T2.5 语义）；>= 边界：恰好期满即删。
        经 lifecycle.purge（矩阵校验）→ delete_memory_physical（级联 03 §3.2）。
        """
        if state not in ("archived", "deleted"):
            raise ValueError(f"保留期物理删除仅适用 archived/deleted，实际={state!r}")
        deadline = now_ms - retention_days * _DAY_MS
        rows = self._store.connection().execute(
            "SELECT memory_id FROM memories WHERE state = ? AND state_changed_at <= ?",
            (state, deadline),
        ).fetchall()
        n = 0
        for row in rows:
            mid = row["memory_id"]
            try:
                lifecycle.purge(self._store, mid)  # 单事务：FTS + 向量 + 记忆行
                if self._index is not None:
                    self._index.remove(mid)  # 进程内矩阵增量同步（BLOB 已删，幂等）
                n += 1
            except Exception:  # noqa: BLE001 —— 单条失败回滚该条（事务保证），不杀整轮
                log.exception("物理删除失败（该条已回滚，继续下一条）",
                              extra={"fields": {"memory_id": mid, "state": state}})
        return n

    # ---------- 路径 5：原文保留期清理（AC-024-1/2/3/5/6） ----------

    def clean_expired_messages(self, now_ms: int) -> int:
        """retain_until <= now 且 messages 非 NULL 的任务 → messages 置 NULL +
        关联记忆 source_ref 标记过期。**任务记录永久保留**（AC-024-6）。

        每任务单事务（Store.transaction 可重入，T2.7）：messages 清理与全部关联记忆
        标记同成败，不留半状态。source_ref 只改 resolvable / expired_at 两键，
        会话 ID + 消息定位 + snippet 等其余字段不动（AC-024-3，任务 §一.5）。
        retain_until 只读不重算（M04 终态写入 / 重跑后重算，AC-024-5）。
        """
        tasks = self._store.connection().execute(
            "SELECT task_id FROM tasks WHERE retain_until IS NOT NULL "
            "AND retain_until <= ? AND messages IS NOT NULL", (now_ms,)
        ).fetchall()
        n = 0
        for t in tasks:
            tid = t["task_id"]
            try:
                with self._store.transaction():
                    self._tasks.update_task(tid, {"messages": None})
                    mems = self._store.connection().execute(
                        "SELECT memory_id, namespace, user_id, agent_id, source_ref "
                        "FROM memories WHERE source_task_id = ?", (tid,)
                    ).fetchall()
                    for m in mems:
                        src = json.loads(m["source_ref"])
                        if src.get("resolvable") is False and src.get("expired_at") is not None:
                            continue  # 已标记（幂等）
                        marked = {**src, "resolvable": False, "expired_at": now_ms}
                        self._repo.update_memory(
                            m["namespace"], m["user_id"], m["agent_id"],
                            m["memory_id"], {"source_ref": marked})
                n += 1
            except Exception:  # noqa: BLE001 —— 单任务失败整体回滚该任务，不杀整轮
                log.exception("原文清理失败（该任务已回滚，继续下一个）",
                              extra={"fields": {"task_id": tid}})
        return n

    # ---------- 内部 ----------

    def _forget_score(self, row, now_ms: int) -> float:
        """遗忘判定分 = 有效 importance × 新鲜度（公式单一实现在 M11，本模块只组合输入）。"""
        f = freshness(row["type"], row["last_seen_at"], now_ms,
                      project_half_life_days=self._cfg.scoring.project_half_life_days,
                      conclusion_half_life_days=self._cfg.scoring.conclusion_half_life_days,
                      decay_enabled=self._cfg.internal.decay_enabled)
        imp = effective_importance(row["importance"],
                                   importance_enabled=self._cfg.internal.importance_enabled)
        return forget_score(imp, f)

    def _transition(self, memory_id: str, to_state: str) -> bool:
        """状态流转唯一入口 lifecycle（解耦约束 3）；单条失败回滚该条并继续。"""
        try:
            lifecycle.transition(self._store, self._clock, memory_id, to_state)
            return True
        except Exception:  # noqa: BLE001
            log.exception("状态流转失败（该条已回滚，继续下一条）",
                          extra={"fields": {"memory_id": memory_id, "to_state": to_state}})
            return False


class CleanupLoop:
    """清理调度循环（AC-009-4：周期 = cfg.cleanup.interval_hours，默认 24h）。

    仿 Scheduler 模式（ingest/scheduler.py）：Event.wait 节拍（线程休眠非业务取时，
    D7 不冲突）；单轮异常不杀循环；start/stop 幂等。bootstrap 步 5 装配、
    lifespan 关闭时 stop（先于调度线程）。
    """

    def __init__(self, service: CleanupService, cfg: Config):
        self._service = service
        self._interval_seconds = cfg.cleanup.interval_hours * 3600
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return

        def loop():
            while not self._stop.wait(self._interval_seconds):
                try:
                    self._service.run_once()
                except Exception:  # noqa: BLE001 —— 单轮异常不得杀死清理循环
                    log.exception("清理循环单轮异常（继续下一轮）")

        self._thread = threading.Thread(target=loop, name="memserve-cleanup", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None