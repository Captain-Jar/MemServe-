"""M07 写入路由与并发控制（T2.7，REQ-004/006 / 01-功能模块梳理.md M07）。

三路分发（01:102；歧义判定依据见代码地图 §2，2026-12-04 用户确认）：
1. 候选集 = 同 namespace+user_id+agent_id 的 active 记忆向量 top-N（N=20 可配，
   **直接经 M17 向量原语，不经 M12 公共 search**，解耦约束 2）；
2. 相似度降序扫描，对**所有 >= conflict_threshold（0.6 可配）**者逐一矛盾判定（M05），
   不受合并阈值限制；**首个判矛盾 → 立即裁决（针对该记忆）并停止**——
   矛盾优先，一次只产生一个动作（AC-004-4 走合并路径数 = 0）；
3. 无任何矛盾且存在 >= merge_threshold（0.85 可配）→ 合并（取相似度最高者，M08）；
4. 其余 → 新建 active（M07 第三路）。

conflict_enabled=False（00-需求文档.md:416，T7.1 接线）→ 跳过第 2 步矛盾检查，
矛盾候选照常走合并/新建；合并路径不读该开关（需求只禁裁决，不禁合并）。

并发（AC-025，D2 进程内锁）：per-memory_id 锁串行化对同一记忆的合并/裁决；
锁内重读最新状态，目标已失效（被并发裁决抢先）→ **重新路由**（重新取 top-N），
保证并发终态等价于某一串行顺序（AC-025-2）；重试上限后保守新建。
单事务组合经 Store 可重入事务（T2.7 裁决 A）；事务回滚后向量矩阵 rebuild 兜底
（派生索引以 BLOB 为真相源）。

CandidateHandler 实现：替换 T2.6 临时 PassthroughHandler（worker 零改动）。
"""

from __future__ import annotations

import threading
from contextlib import contextmanager

from memserve.memory.adjudicate import apply_adjudication
from memserve.memory.merge import apply_merge
from memserve.runtime.clock import Clock
from memserve.runtime.config import Config
from memserve.runtime.repositories import MemoryRepo, new_ulid
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex

_MAX_ROUTE_ATTEMPTS = 5  # 锁内重读失效后的重路由上限（正常竞争 1~2 轮收敛）


class _MemoryLocks:
    """进程内 per-memory_id 锁（D2）；锁对象按记忆数增长，不做淘汰（万条规模可忽略）。"""

    def __init__(self):
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    @contextmanager
    def acquire(self, memory_id: str):
        with self._guard:
            lock = self._locks.setdefault(memory_id, threading.Lock())
        with lock:
            yield


class Router:
    """M07 路由（CandidateHandler 协议实现）：每记忆锁 + 双阈值三路分发。"""

    def __init__(self, store: Store, cfg: Config, clock: Clock, gateway,
                 index: VectorIndex | None = None):
        self._store = store
        self._cfg = cfg
        self._clock = clock
        self._gateway = gateway
        self._index = index
        self._index_lock = threading.Lock()
        self._locks = _MemoryLocks()

    def __call__(self, candidates: list[dict], *, task: dict) -> None:
        """CandidateHandler 入口（worker 消费）：逐候选路由。"""
        for candidate in candidates:
            self.route_one(candidate, task)

    def route_one(self, candidate: dict, task: dict) -> str:
        """单候选路由，返回动作标识 merge / adjudicate / create（测试与日志用）。"""
        scope = (task["namespace"], task["user_id"], task["agent_id"])
        try:
            vec = self._gateway.embed([candidate["content"]])[0]
            index = self._ensure_index(vec)
            for _ in range(_MAX_ROUTE_ATTEMPTS):
                action = self._try_route(candidate, task, scope, vec, index)
                if action is not None:
                    return action
            return self._create(candidate, task, scope, vec, index)
        except Exception:
            # 事务回滚后矩阵可能含幻影行：以 BLOB 为真相源重建（派生索引兜底）
            with self._index_lock:
                if self._index is not None:
                    self._index.rebuild()
            raise

    # ---------- 内部 ----------

    def _ensure_index(self, vec) -> VectorIndex:
        with self._index_lock:
            if self._index is None:
                # 维度未定（空库首启）：首次向量化按实际输出建索引（meta 已由 M05 落库）
                self._index = VectorIndex(self._store, expected_dim=len(vec))
            return self._index

    def _try_route(self, candidate, task, scope, vec, index) -> str | None:
        """一轮路由；None = 锁内重读失效，需重新路由（AC-025-2 串行等价）。"""
        mems = MemoryRepo(self._store)
        top = index.top_n(vec, self._cfg.router.candidate_top_n, *scope)  # active 过滤在原语内
        # ① 矛盾检查：降序扫描所有 >= conflict_threshold，首个矛盾立即裁决。
        # conflict_enabled=False → 整段跳过（T7.1 接线，00-需求文档.md:416：禁用裁决，
        # 矛盾按新条目写入、不置 superseded）；只跳 ①，② 合并 / ③ 新建不受影响。
        if self._cfg.internal.conflict_enabled:
            for mid, cos in top:
                if cos < self._cfg.router.conflict_threshold:
                    break  # 降序，其后更低
                existing = mems.get_memory(*scope, mid)
                if existing is None or existing["state"] != "active":
                    continue
                if self._gateway.judge(candidate, existing):
                    with self._locks.acquire(mid):
                        if apply_adjudication(self._store, self._clock, index, candidate,
                                              existing, scope, vec, task["task_id"]):
                            return "adjudicate"
                    return None  # 并发抢先置 superseded → 重新路由
        # ② 无矛盾：最高相似度 >= merge_threshold → 合并
        if top and top[0][1] >= self._cfg.router.merge_threshold:
            mid = top[0][0]
            existing = mems.get_memory(*scope, mid)
            if existing is not None and existing["state"] == "active":
                with self._locks.acquire(mid):
                    if apply_merge(self._store, self._clock, index, candidate,
                                   existing, scope, vec):
                        return "merge"
                return None
        # ③ 其余新建
        return self._create(candidate, task, scope, vec, index)

    def _create(self, candidate, task, scope, vec, index) -> str:
        now = self._clock.now_ms()
        mid = new_ulid(self._clock)
        with self._store.transaction():
            MemoryRepo(self._store).insert_memory(
                memory_id=mid, memory_type=candidate["type"], content=candidate["content"],
                importance=candidate["importance"], source_ref=candidate["source_ref"],
                source_task_id=task["task_id"], created_at=now, last_seen_at=now,
                tags=candidate["tags"],
                namespace=scope[0], user_id=scope[1], agent_id=scope[2],
            )
            index.upsert(mid, vec)
        return "create"