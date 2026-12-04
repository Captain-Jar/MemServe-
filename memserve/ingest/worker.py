"""M06 worker 主循环（T2.6，01-功能模块梳理.md M06 / 02 §2.5 时序）。

流程：claim（M04 原语）→ extract（M05 网关）→ 候选校验（extract 纯函数）
→ CandidateHandler → complete / report_failure（M04 原语）。

边界（解耦约束 1）：worker 可 import queue；queue 禁 import worker（静态检查在
tests/unit/test_queue.py）。**CandidateHandler 是 Protocol**——worker 只依赖协议，
不依赖具体实现；M07 路由（T2.7）实现合并/裁决/新建后替换直通实现。

失败上报：一切异常经 errors.classify → GatewayError（语义码）→ M04 report_failure
（内部经 to_storage_code 落存储码）；可重试 → 退避 pending，不可重试 → failed。
意外异常保守按可重试（与 M05 分类口径一致，不静默丢任务）。

并发：WorkerPool 按 internal.worker_concurrency（默认 2，AC-025 前提 ≥2）起线程；
领取原子性由 M04 claim_due 保证（并发不重复处理同一任务）。
"""

from __future__ import annotations

import logging
import threading
from typing import Protocol

from memserve.ingest.extract import extract_valid_candidates
from memserve.ingest.queue import TaskQueue
from memserve.llm.errors import ErrorType, GatewayError, classify
from memserve.runtime.clock import Clock
from memserve.runtime.config import Config
from memserve.runtime.repositories import MemoryRepo, new_ulid
from memserve.runtime.store import Store

log = logging.getLogger("memserve.worker")

_IDLE_WAIT_SECONDS = 0.1  # 无到期任务时的轮询间隔（引擎层设计值，非 33 项配置）


class CandidateHandler(Protocol):
    """候选处理器协议（M07 路由为实现方，T2.7）：合法候选 + 任务上下文 → 写入结果。"""

    def __call__(self, candidates: list[dict], *, task: dict) -> None: ...


class PassthroughHandler:
    """**仅测试用**（T2.6 worker 单测夹具）——生产装配必须注入 memory/router.py 的 Router。

    每条候选直接新建 active 记忆：不合并、不裁决、不向量化。
    T2.7 起真实候选处理器 = Router（CandidateHandler 协议实现），本类保留仅供
    worker 协议边界测试，不得用于任何生产/集成路径。
    """

    def __init__(self, store: Store, clock: Clock):
        self._store = store
        self._clock = clock

    def __call__(self, candidates: list[dict], *, task: dict) -> None:
        now = self._clock.now_ms()
        mems = MemoryRepo(self._store)
        for c in candidates:
            mems.insert_memory(
                memory_id=new_ulid(self._clock), memory_type=c["type"],
                content=c["content"], importance=c["importance"],
                source_ref=c["source_ref"], source_task_id=task["task_id"],
                created_at=now, last_seen_at=now, tags=c["tags"],
                namespace=task["namespace"], user_id=task["user_id"], agent_id=task["agent_id"],
            )


class ExtractWorker:
    """单 worker：领取一个到期任务并处理到终态上报；run_once 返回是否处理了任务。"""

    def __init__(self, store: Store, cfg: Config, clock: Clock, gateway,
                 handler: CandidateHandler):
        self._store = store
        self._cfg = cfg
        self._clock = clock
        self._gateway = gateway
        self._handler = handler
        self._queue = TaskQueue(store, cfg)

    def run_once(self) -> bool:
        task = self._queue.claim_due(self._clock.now_ms())
        if task is None:
            return False
        self._process(task)
        return True

    def _process(self, task: dict) -> None:
        task_id = task["task_id"]
        try:
            messages = task.get("messages")
            if not messages:
                # 防御：pending 任务原文缺失（正常路径不可能，requeue 已拦截清理件）
                # 永久性错误 → 不可重试（重试无意义）
                raise GatewayError(ErrorType.BAD_REQUEST, "任务原文缺失，无法提取")
            raw = self._gateway.extract(messages)
            candidates = extract_valid_candidates(
                raw, task_id=task_id, messages=messages,
                importance_threshold=self._cfg.extract.importance_threshold,
                auto_tags_max=self._cfg.extract.auto_tags_max,
            )
            self._handler(candidates, task=task)
            self._queue.complete(task_id, self._clock.now_ms())
        except Exception as exc:  # noqa: BLE001 —— 一切异常经分类上报，不静默丢任务
            err = classify(exc)
            log.warning("任务处理失败上报", extra={"fields": {
                "task_id": task_id, "error_type": err.error_type.value, "retryable": err.retryable,
            }})
            self._queue.report_failure(task_id, err.error_type, self._clock.now_ms())


class WorkerPool:
    """worker × N（internal.worker_concurrency）；线程装配进 bootstrap 归 T2.8。"""

    def __init__(self, store: Store, cfg: Config, clock: Clock, gateway,
                 handler: CandidateHandler):
        self._workers = [
            ExtractWorker(store, cfg, clock, gateway, handler)
            for _ in range(cfg.internal.worker_concurrency)
        ]
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    @property
    def size(self) -> int:
        return len(self._workers)

    def start(self) -> None:
        if self._threads:
            return
        for i, worker in enumerate(self._workers):
            t = threading.Thread(target=self._loop, args=(worker,),
                                 name=f"memserve-worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)

    def _loop(self, worker: ExtractWorker) -> None:
        while not self._stop.is_set():
            try:
                if not worker.run_once():
                    self._stop.wait(_IDLE_WAIT_SECONDS)
            except Exception:  # noqa: BLE001 —— 单轮异常不得杀死 worker 线程
                log.exception("worker 单轮异常（继续下一轮）")
                self._stop.wait(_IDLE_WAIT_SECONDS)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=timeout)
        self._threads = []