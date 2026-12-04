"""T1.7 bootstrap 最小启动单测：部署必填校验 / 03 §4.2 六步校验 / 运维端点 / 回收钩子接口。

启动序列的端到端顺序与优雅关闭在容器内验收（结论落 docs/06-verify/ 目录），
本文件覆盖可在进程内断言的组件行为。
"""

import logging

import pytest
from fastapi.testclient import TestClient

from memserve.runtime import bootstrap
from memserve.runtime.clock import FakeClock
from memserve.runtime.config import Config, ConfigError
from memserve.runtime.repositories import MemoryRepo, TaskRepo, new_ulid
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex

SCOPE = {"namespace": "ns", "user_id": "u", "agent_id": "a"}


def _deploy_cfg(**over) -> Config:
    """部署必填项齐全的最小配置。"""
    raw = {
        "llm": {"base_url": "https://llm.example/v1", "api_key": "k-llm", "model": "m"},
        "embedding": {"base_url": "https://emb.example/v1", "api_key": "k-emb",
                      "model": "emb-m", "dim": 4},
    }
    raw.update(over)
    return Config.model_validate(raw)


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "boot.db")
    yield s
    s.close()


@pytest.fixture()
def clock():
    return FakeClock(start_ms=1_700_000_000_000)


def _seed_memory(store, clock, content="启动校验样本记忆"):
    tasks, mems = TaskRepo(store), MemoryRepo(store)
    tid = new_ulid(clock)
    tasks.insert_task(task_id=tid, content_hash="0" * 64, created_at=clock.now_ms(), **SCOPE)
    mid = new_ulid(clock)
    mems.insert_memory(
        memory_id=mid, memory_type="project_context", content=content, importance=0.8,
        source_ref={"session_id": tid, "message_locator": "msg[0]", "snippet": None,
                    "resolvable": True, "expired_at": None},
        source_task_id=tid, created_at=clock.now_ms(), last_seen_at=clock.now_ms(), **SCOPE,
    )
    return mid


def _set_meta(store, key, value):
    with store.transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (meta_key, meta_value) VALUES (?, ?)",
            (key, str(value)),
        )


# ---------- 配置面 ----------


def test_shutdown_timeout_default():
    assert Config().server.shutdown_timeout_seconds == 10


def test_deployment_required_pass():
    bootstrap.check_deployment_required(_deploy_cfg())


def test_missing_llm_api_key_named():
    cfg = _deploy_cfg()
    cfg.llm.api_key = ""
    with pytest.raises(ConfigError) as exc:
        bootstrap.check_deployment_required(cfg)
    assert "llm.api_key 缺失" in str(exc.value)


def test_missing_embedding_fields_named():
    cfg = _deploy_cfg()
    cfg.embedding.base_url = ""
    cfg.embedding.model = ""
    with pytest.raises(ConfigError) as exc:
        bootstrap.check_deployment_required(cfg)
    msg = str(exc.value)
    assert "embedding.base_url 缺失" in msg and "embedding.model 缺失" in msg


def test_local_provider_skips_external_required():
    cfg = _deploy_cfg(embedding={"provider": "local", "model": "", "base_url": "", "api_key": ""})
    bootstrap.check_deployment_required(cfg)  # local 不要求外部端点三件套


# ---------- 03 §4.2 六步校验 ----------


def test_checks_fresh_db_no_dim_returns_none(store, caplog):
    cfg = _deploy_cfg()
    cfg.embedding.dim = None
    with caplog.at_level(logging.INFO):
        index = bootstrap.startup_checks(store, cfg)
    assert index is None  # 维度待首次向量化，不建矩阵（不假装成功）
    assert any("空库首启" in r.message for r in caplog.records)


def test_checks_explicit_dim_builds_index(store):
    index = bootstrap.startup_checks(store, _deploy_cfg())
    assert isinstance(index, VectorIndex) and index.stats()["dim"] == 4


def test_dim_mismatch_rejects_with_rebuild_hint(store):
    _set_meta(store, "embedding_dim", 512)
    cfg = _deploy_cfg()
    cfg.embedding.dim = 1024
    with pytest.raises(bootstrap.StartupCheckError) as exc:
        bootstrap.startup_checks(store, cfg)
    assert str(exc.value) == "配置 dim=1024 与 meta 维度 512 不一致；若确认更换模型，请执行全量重建"


def test_provider_mismatch_rejects(store):
    _set_meta(store, "embedding_provider", "local")
    with pytest.raises(bootstrap.StartupCheckError) as exc:
        bootstrap.startup_checks(store, _deploy_cfg())
    assert "provider 与 meta 不一致" in str(exc.value)


def test_model_mismatch_rejects(store):
    _set_meta(store, "embedding_model", "old-model")
    with pytest.raises(bootstrap.StartupCheckError) as exc:
        bootstrap.startup_checks(store, _deploy_cfg())
    assert "model 与 meta 不一致" in str(exc.value)


def test_bad_blob_length_rejects_with_id(store, clock):
    mid = _seed_memory(store, clock)
    _set_meta(store, "embedding_dim", 4)  # BLOB 校验以 meta 维度为基准
    index = bootstrap.startup_checks(store, _deploy_cfg())
    index.upsert(mid, [0.1, 0.2, 0.3, 0.4])
    with store.transaction() as conn:  # 人为截断 BLOB（防截断/格式漂移校验）
        conn.execute("UPDATE memory_vectors SET embedding = X'00' WHERE memory_id = ?", (mid,))
    with pytest.raises(bootstrap.StartupCheckError) as exc:
        bootstrap.startup_checks(store, _deploy_cfg())
    assert mid in str(exc.value) and "BLOB 长度校验失败" in str(exc.value)


def test_vectors_without_meta_dim_rejects(store, clock):
    mid = _seed_memory(store, clock)
    index = bootstrap.startup_checks(store, _deploy_cfg())
    index.upsert(mid, [0.1, 0.2, 0.3, 0.4])
    with store.transaction() as conn:
        conn.execute("DELETE FROM schema_meta")
    cfg = _deploy_cfg()
    cfg.embedding.dim = None
    with pytest.raises(bootstrap.StartupCheckError) as exc:
        bootstrap.startup_checks(store, cfg)
    assert "embedding_dim 缺失" in str(exc.value)


def test_fts_count_mismatch_warns_not_rejects(store, clock, caplog):
    _seed_memory(store, clock)
    with store.transaction() as conn:
        # 外部内容表裸 DELETE 是静默 no-op，须用 FTS5 特殊 'delete' 命令移除索引条目
        conn.execute(
            "INSERT INTO memories_fts (memories_fts, rowid, content) VALUES ('delete', 1, '启动校验样本记忆')"
        )
    with caplog.at_level(logging.WARNING):
        index = bootstrap.startup_checks(store, _deploy_cfg())  # 不抛错
    assert index is not None
    assert any("FTS 索引不一致" in r.message for r in caplog.records)


def test_no_lingering_write_lock_after_checks(store, clock):
    """回归：integrity-check 的 INSERT 不得留下未提交隐式事务（长驻写锁阻塞他进程）。"""
    import sqlite3

    _seed_memory(store, clock)
    bootstrap.startup_checks(store, _deploy_cfg())
    other = sqlite3.connect(store._db_path, timeout=1.0)  # 独立连接模拟其他写入者
    try:
        with other:
            other.execute(
                "INSERT INTO tasks (task_id, namespace, user_id, agent_id, content_hash, created_at) "
                "VALUES (?, 'ns', 'u', 'a', ?, 1)",
                ("Z" * 26, "1" * 64),
            )
    finally:
        other.close()


# ---------- 回收钩子接口 ----------


def test_recovery_hook_registry():
    calls = []

    def fake_hook(store, cfg, clock):
        calls.append(1)
        return 3

    bootstrap.register_recovery_hook(fake_hook)
    try:
        assert bootstrap._recovery_hook is fake_hook
        assert bootstrap._recovery_hook(None, None, None) == 3
    finally:
        bootstrap.register_recovery_hook(None)  # 复位，避免污染其他测试


def test_startup_recovery_before_listening(tmp_path, monkeypatch):
    """AC-005-1 锚点：默认钩子（M04/T2.4）在开始监听**之前**无条件回收 running。

    以 monkeypatch 截获 uvicorn.Server.run（监听入口），在监听时刻直读 DB 断言
    预置的 running 任务已回退 pending。
    """
    import sqlite3

    data_dir = tmp_path / "data"
    cfg_path = tmp_path / "memserve.toml"
    cfg_path.write_text(
        "[server]\n"
        f'data_dir = "{str(data_dir).replace(chr(92), "/")}"\n'
        '[llm]\nbase_url = "https://llm.example/v1"\napi_key = "k"\nmodel = "m"\n'
        '[embedding]\nbase_url = "https://emb.example/v1"\napi_key = "k"\nmodel = "m"\ndim = 4\n'
        "[test]\ntime_injection = true\n",
        encoding="utf-8",
    )
    clock = FakeClock(start_ms=1_700_000_000_000)
    s = Store(data_dir / "memserve.db")
    tid = new_ulid(clock)
    TaskRepo(s).insert_task(
        task_id=tid, namespace="ns", user_id="u", agent_id="a", content_hash="0" * 64,
        created_at=clock.now_ms(), messages=[{"role": "user", "text": "x"}], status="running",
    )
    TaskRepo(s).update_task(tid, {"lease_expires_at": clock.now_ms() + 300_000})
    s.close()

    captured = {}

    def fake_run(self):
        conn = sqlite3.connect(data_dir / "memserve.db")
        try:
            captured["status"] = conn.execute(
                "SELECT status FROM tasks WHERE task_id = ?", (tid,)
            ).fetchone()[0]
        finally:
            conn.close()

    monkeypatch.setattr("uvicorn.Server.run", fake_run)
    # 步5 装配断言：start 被调用即证明接线；不起真实线程（避免测试间线程残留）
    started = {}
    monkeypatch.setattr("memserve.ingest.worker.WorkerPool.start",
                        lambda self: started.update(workers=self.size))
    monkeypatch.setattr("memserve.ingest.scheduler.Scheduler.start",
                        lambda self: started.update(scheduler=True))
    try:
        assert bootstrap.run(config_path=str(cfg_path)) == 0
        assert started == {"workers": 2, "scheduler": True}  # 默认并发 2 + 调度接线
    finally:
        # run() 初始化了 root 日志 handlers（含文件轮转），测试结束关闭避免占用 tmp 文件
        root = logging.getLogger()
        for h in root.handlers[:]:
            h.close()
            root.removeHandler(h)
    assert captured["status"] == "pending"  # 监听时刻已回收（先回收后监听）


# ---------- 运维端点 ----------


def _ops_app(store):
    from memserve.adapters.http_app import create_app
    from memserve.ingest.intake import Intake
    from memserve.ingest.queue import TaskQueue
    cfg = Config()
    clock = FakeClock(start_ms=1_700_000_000_000)
    state = bootstrap.StartupState()
    app = create_app(state, store, cfg, clock, Intake(store, cfg, clock), TaskQueue(store, cfg))
    return state, app


def test_healthz_ok_and_readyz_503_before_ready(store):
    state, app = _ops_app(store)
    client = TestClient(app)  # 不进 with：lifespan 不执行，ready 保持 False
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok" and body["schema_version"] == 1 and body["version"]
    r = client.get("/readyz")
    assert r.status_code == 503 and r.json()["status"] == "starting"


def test_readyz_200_after_lifespan(store):
    state, app = _ops_app(store)
    with TestClient(app) as client:  # lifespan startup → ready=True
        r = client.get("/readyz")
        assert r.status_code == 200 and r.json()["status"] == "ready"
    # lifespan shutdown 已执行 checkpoint + close（优雅关闭路径）
    assert state.ready is True
