"""M04 调度循环与回收钩子（T2.4，02-整体架构设计.md §2.4 / §4 目录树）。

职责：
- 调度循环：周期扫描租约超时回收（到期 pending 的领取由 M06 worker 主动执行，
  02 §2.5 时序「W->>Q: 领取到期 pending」——本模块不派发、不 import worker，解耦约束 1）；
- 启动回收钩子：recover_running_tasks 符合 bootstrap.RecoveryHook 协议，
  由启动序列在**监听之前**调用（AC-005-1 锚点，T2.4 起为 bootstrap 步 4 默认钩子）。

扫描周期 5s 为引擎层设计值（02-整体架构设计.md:176，压测校准，不入 33 项配置）；
5s 周期下租约到期最坏约 2 个周期 ≈10s 回退，满足 AC-005-6 ≤30s。
到期判定经 M16 可注入时钟；循环休眠用 Event.wait（线程节拍，非业务取时，D7 不冲突）。
线程装配进 bootstrap 归 T2.8；本模块提供 start/stop 与可单测的 run_once。
"""

from __future__ import annotations

import logging
import threading

from memserve.ingest.queue import TaskQueue
from memserve.runtime.clock import Clock
from memserve.runtime.config import Config
from memserve.runtime.store import Store

log = logging.getLogger("memserve.scheduler")

SCHEDULER_INTERVAL_SECONDS = 5.0  # 02 §2.4 调度循环扫描周期（引擎层设计值）


def recover_running_tasks(store: Store, cfg: Config, clock: Clock) -> int:
    """启动回收钩子（RecoveryHook 协议）：无条件全部 running → pending（AC-005-1）。

    先于监听执行（bootstrap 步 4）；clock 为协议签名保留，回收判定不依赖时刻。
    """
    return TaskQueue(store, cfg).recover_running()


class Scheduler:
    """调度循环：租约超时回收（worker 领取自治，本循环不派发任务）。"""

    def __init__(self, store: Store, cfg: Config, clock: Clock):
        self._queue = TaskQueue(store, cfg)
        self._clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> int:
        """单轮扫描：回收租约超时的 running，返回回收条数（FakeClock 可精确驱动）。"""
        return self._queue.recover_expired_leases(self._clock.now_ms())

    def start(self) -> None:
        """启动循环线程（daemon；bootstrap 装配归 T2.8）。"""
        if self._thread is not None:
            return

        def loop():
            while not self._stop.wait(SCHEDULER_INTERVAL_SECONDS):
                try:
                    self.run_once()
                except Exception:  # noqa: BLE001 —— 单轮异常不得杀死调度循环
                    log.exception("调度循环单轮异常（继续下一轮）")

        self._thread = threading.Thread(target=loop, name="memserve-scheduler", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None