"""写入链集成夹具（T2.9）：完整装配 = 真实存储 + 真实向量 + 真实线程 + mock 模型。

与单测的区别：跑完整链路 HTTP → M02 → M03 → M04 → M06 → M05(mock) → M07/M08/M09 → M17，
WorkerPool/Scheduler 真实线程运行；**不依赖外部网络**（mock provider 断言在夹具内）。

DB 落点：容器内落验收命名卷 /app/verify-data（ exercise WAL + named volume 行为，
与生产同存储形态）；裸机落 pytest tmp_path。每环境独立子目录，互不干扰。
时钟：SystemClock（AC-002-2 测真实链路耗时，分段经 gateway 调用记录推算）。
"""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from memserve.adapters.http_app import create_app
from memserve.ingest.intake import Intake
from memserve.ingest.queue import TaskQueue
from memserve.ingest.scheduler import Scheduler
from memserve.ingest.worker import WorkerPool
from memserve.llm.gateway import build_gateway
from memserve.llm.mock import MockProvider
from memserve.memory.router import Router
from memserve.runtime import bootstrap
from memserve.runtime.clock import SystemClock
from memserve.runtime.config import Config
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex

DIM = 8
CALLER = {"Authorization": "Bearer caller-a"}
ADMIN = {"Authorization": "Bearer admin-key"}


def make_env(db_dir: Path, **cfg_over) -> SimpleNamespace:
    """构建一套完整装配（独立 DB/线程/应用）；调用方负责 close。"""
    cfg = Config(
        internal={"mock": True, "worker_concurrency": 2},  # 显式 ≥2（README 约定 1）
        embedding={"dim": DIM},
        namespaces={"declared": ["ns-a", "ns-b"]},
        keys=[
            {"key": "admin-key", "role": "admin"},
            {"key": "caller-a", "role": "caller", "namespace": "ns-a"},
            {"key": "caller-b", "role": "caller", "namespace": "ns-b"},
        ],
        **cfg_over,
    )
    clock = SystemClock()
    db_dir.mkdir(parents=True, exist_ok=True)
    store = Store(db_dir / "integration.db")
    gw = build_gateway(cfg, clock, store)
    assert isinstance(gw.provider, MockProvider)  # 集成测试禁外部网络：mock 必须生效
    index = VectorIndex(store, expected_dim=DIM)
    router = Router(store, cfg, clock, gw, index)
    intake = Intake(store, cfg, clock)
    queue = TaskQueue(store, cfg)
    pool = WorkerPool(store, cfg, clock, gw, router)
    scheduler = Scheduler(store, cfg, clock)
    pool.start()
    scheduler.start()
    state = bootstrap.StartupState()
    app = create_app(state, store, cfg, clock, intake, queue, pool, scheduler)
    client = TestClient(app)
    client.__enter__()  # lifespan startup（readyz=200）
    return SimpleNamespace(cfg=cfg, clock=clock, store=store, gw=gw, index=index,
                           router=router, queue=queue, pool=pool, scheduler=scheduler,
                           client=client, state=state)


def close_env(env) -> None:
    env.client.__exit__(None, None, None)  # lifespan：停线程 → checkpoint → 关连接
    env.pool.stop()
    env.scheduler.stop()
    env.store.close()


def _base_dir(tmp_path) -> Path:
    if Path("/.dockerenv").exists():
        return Path("/app/verify-data") / f"it_{uuid.uuid4().hex[:8]}"  # 验收命名卷
    return tmp_path


@pytest.fixture
def env(tmp_path):
    e = make_env(_base_dir(tmp_path) / "main")
    yield e
    close_env(e)


@pytest.fixture
def make_env_factory(tmp_path):
    """多环境工厂（AC-025-2 串行基准 vs 并发比对用）。"""
    created = []

    def factory(name: str, **cfg_over):
        e = make_env(_base_dir(tmp_path) / name, **cfg_over)
        created.append(e)
        return e

    yield factory
    for e in created:
        close_env(e)