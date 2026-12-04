"""M16 bootstrap 最小启动（T1.7）：配置 → 日志 → 存储校验 → 回收钩子 → 后台线程位 → 监听。

启动序列严格按 02 §2.4（先回收后监听），每步打 JSON Lines 日志（step 字段），
顺序可从日志逐行验证；第 3 步（03 §4.2 六步校验）任一失败拒绝启动，不带病运行。

职责边界：
- 不含任何业务逻辑（M01~M18 均未实现）；回收钩子（M04/T2.8）与后台线程（MS2）
  只留接口 / 启动位置 + 显式日志，不写空实现假装成功。
- 运维端点 /healthz（进程活着）与 /readyz（启动序列完成）区分：
  部署健康检查用 /readyz（compose healthcheck），/healthz 只证明进程没死。
  运维端点不走业务响应包络与鉴权（见 docs/02-design/04-API接口设计.md 运维端点节）。
- 优雅关闭：SIGTERM/SIGINT → uvicorn 停止接受新请求 → 等待进行中请求
  （上限 server.shutdown_timeout_seconds）→ lifespan shutdown 执行
  PRAGMA wal_checkpoint(TRUNCATE) → 关闭全部连接 → 退出码 0。
- 时间纪律（D7）：耗时测量用 time.perf_counter（单调钟，非业务取时）；
  日志时间戳来自 logging 记录自身；业务时钟经 clock.py 装配（测试模式可注入）。
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import sqlite3
import time
from contextlib import asynccontextmanager
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Protocol

from memserve.runtime.clock import Clock, FakeClock, SystemClock
from memserve.runtime.config import Config, ConfigError, load_config
from memserve.runtime.migrations import SCHEMA_VERSION
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex, resolve_embedding_dim

SERVICE = "memserve"
DB_FILENAME = "memserve.db"  # 主库文件名（data_dir 下；03 未冻结文件名，T1.7 定此约定）

log = logging.getLogger("memserve.bootstrap")


def _version() -> str:
    try:
        return pkg_version(SERVICE)
    except Exception:  # noqa: BLE001 —— 未安装为包时（源码直跑）退回骨架版本
        return "0.1.0"


VERSION = _version()  # 模块级缓存：日志 formatter 每条记录都引用，不重复查元数据


# ---------- 日志（选型 10：stdlib logging + JSON Lines，控制台 + 轮转文件） ----------


class JsonLineFormatter(logging.Formatter):
    """一行一 JSON：ts（Unix 毫秒）/ level / service / version / event + 结构化 fields。"""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": int(record.created * 1000),
            "level": record.levelname,
            "logger": record.name,
            "service": SERVICE,
            "version": VERSION,
            "event": record.getMessage(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            payload.update(fields)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(data_dir: str | Path) -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    formatter = JsonLineFormatter()
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    root.addHandler(console)
    log_dir = Path(data_dir) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = logging.handlers.RotatingFileHandler(
        log_dir / "memserve.log", maxBytes=10_000_000, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)


def _info(event: str, **fields) -> None:
    log.info(event, extra={"fields": fields})


def _warn(event: str, **fields) -> None:
    log.warning(event, extra={"fields": fields})


# ---------- 第 1 步补充：部署必填项（类型校验之外的完整性，fail-fast 指出缺失项） ----------


def check_deployment_required(cfg: Config) -> None:
    missing = []
    for name in ("base_url", "api_key", "model"):
        if not getattr(cfg.llm, name):
            missing.append(f"llm.{name} 缺失（期望非空；api_key 可用环境变量 MEMSERVE_LLM_API_KEY 覆盖）")
    if cfg.embedding.provider == "external":
        for name in ("base_url", "api_key", "model"):
            if not getattr(cfg.embedding, name):
                missing.append(
                    f"embedding.{name} 缺失（期望非空，provider=external；"
                    "api_key 可用环境变量 MEMSERVE_EMBEDDING_API_KEY 覆盖）"
                )
    if missing:
        raise ConfigError("部署必填配置缺失，拒绝启动：\n- " + "\n- ".join(missing))


# ---------- 第 3 步：03 §4.2 六步启动校验（任一失败拒绝启动） ----------


class StartupCheckError(RuntimeError):
    """启动校验失败：拒绝启动，不得带病运行。"""


# 配置面 provider 值 ↔ meta 值映射（03 §3 示例值 openai_compatible / local；T1.7 实现口径）
_PROVIDER_META = {"external": "openai_compatible", "local": "local"}


def startup_checks(store: Store, cfg: Config) -> VectorIndex | None:
    """03 §4.2 步 1~6；返回进程内向量索引（维度未定时 None，待首次向量化）。"""
    conn = store.connection()

    # 步 1：user_version（Store 初始化已应用迁移；库版本高于代码在 apply_migrations 内拒绝）
    (user_version,) = conn.execute("PRAGMA user_version").fetchone()
    _info("校验 3.1 通过：schema 版本", step="3.1", user_version=user_version,
          code_version=SCHEMA_VERSION)

    # 步 2：SQLite 能力（版本 / FTS5+trigram / JSON1）
    if sqlite3.sqlite_version_info < (3, 34):
        raise StartupCheckError(
            f"SQLite 版本不足：期望 >= 3.34（FTS5 trigram），实际 {sqlite3.sqlite_version}"
        )
    try:
        conn.execute("CREATE VIRTUAL TABLE temp._boot_fts_probe USING fts5(x, tokenize='trigram')")
        conn.execute("DROP TABLE temp._boot_fts_probe")
    except sqlite3.Error as exc:
        raise StartupCheckError(f"FTS5 trigram 不可用（V4 回退路径见架构 D6，须先改设计）：{exc}") from exc
    try:
        ok = conn.execute("SELECT json_valid('{}')").fetchone()[0]
        n = conn.execute("SELECT count(*) FROM json_each('[1,2]')").fetchone()[0]
        if ok != 1 or n != 2:
            raise StartupCheckError(f"JSON1 能力异常：json_valid={ok}, json_each 计数={n}（期望 1 / 2）")
    except sqlite3.Error as exc:
        raise StartupCheckError(f"JSON1 不可用（json_valid/json_each）：{exc}") from exc
    _info("校验 3.2 通过：SQLite 能力", step="3.2", sqlite=sqlite3.sqlite_version,
          fts5_trigram=True, json1=True)

    # 步 3：schema_meta 向量键 vs 配置（空库首启无向量键 → 跳过 3.3/3.4）
    meta = {r["meta_key"]: r["meta_value"] for r in conn.execute(
        "SELECT meta_key, meta_value FROM schema_meta WHERE meta_key IN "
        "('embedding_provider', 'embedding_model', 'embedding_dim')").fetchall()}
    resolved_dim: int | None = None
    if not meta:
        _info("校验 3.3/3.4 跳过：空库首启，schema_meta 无向量键（首次向量化时落 meta）", step="3.3")
    else:
        if "embedding_provider" in meta:
            expect = _PROVIDER_META[cfg.embedding.provider]
            if meta["embedding_provider"] != expect:
                raise StartupCheckError(
                    f"embedding provider 与 meta 不一致：配置 {cfg.embedding.provider}"
                    f"（映射 {expect}），meta={meta['embedding_provider']}；"
                    "切换 provider 向量空间不一致，请执行离线全量重建（D4）"
                )
        if "embedding_model" in meta and cfg.embedding.model and meta["embedding_model"] != cfg.embedding.model:
            raise StartupCheckError(
                f"embedding model 与 meta 不一致：配置 {cfg.embedding.model}，"
                f"meta={meta['embedding_model']}；若确认更换模型，请执行离线全量重建（D4）"
            )
        try:
            resolved_dim = resolve_embedding_dim(store, cfg.embedding.dim)
        except ConfigError as exc:
            raise StartupCheckError(str(exc)) from exc
        _info("校验 3.3 通过：meta 与配置比对", step="3.3", meta=meta, resolved_dim=resolved_dim)

        # 步 4：全量 BLOB 长度校验（维度未定时跳过，由下方「有向量无维度」护栏兜底）
        if resolved_dim is not None:
            bad = conn.execute(
                "SELECT memory_id FROM memory_vectors WHERE length(embedding) != ?",
                (resolved_dim * 4,),
            ).fetchall()
            if bad:
                ids = [r["memory_id"] for r in bad]
                raise StartupCheckError(
                    f"向量 BLOB 长度校验失败：期望 {resolved_dim * 4} 字节，"
                    f"坏行 {len(ids)} 条（防截断/格式漂移）：{ids[:10]}"
                )
            _info("校验 3.4 通过：BLOB 长度", step="3.4", dim=resolved_dim)

    # 维度未定但已有向量 = 异常状态（meta 应随首次向量化写入）
    if resolved_dim is None:
        (vec_count,) = conn.execute("SELECT count(*) FROM memory_vectors").fetchone()
        if vec_count > 0:
            raise StartupCheckError(
                f"存在 {vec_count} 条向量但 schema_meta.embedding_dim 缺失，无法校验维度；"
                "请执行离线全量重建以恢复 meta"
            )
        resolved_dim = cfg.embedding.dim  # 可能仍为 None（从未向量化且未显式配置）

    # 步 5：FTS 索引一致性（不一致仅告警 + 提示 rebuild，不拒绝启动——索引为派生结构）
    # T1.7 实测修正（2026-12-04）：外部内容表的非 MATCH 扫描（含 count(rowid)）读的是
    # 内容表 memories，纯条数比对检不出索引漂移；integrity-check 只检结构损坏。
    # 有效机制 = 条数比对（辅助）+ integrity-check（结构）+ 抽样 MATCH 探针（内容漂移）。
    (fts_count,) = conn.execute("SELECT count(rowid) FROM memories_fts").fetchone()
    (mem_count,) = conn.execute("SELECT count(id) FROM memories").fetchone()
    problems: list[str] = []
    if fts_count != mem_count:
        problems.append(f"条数不一致：fts={fts_count}, memories={mem_count}")
    try:
        # 必须显式提交：sqlite3 传统事务控制对 INSERT 开隐式事务，不提交会留下
        # 长驻写锁，阻塞其他进程/线程写入（T1.7 容器验收实测发现）
        with conn:
            conn.execute("INSERT INTO memories_fts (memories_fts) VALUES ('integrity-check')")
    except sqlite3.Error as exc:
        problems.append(f"integrity-check 失败（索引结构损坏）：{exc}")
    # 抽样 MATCH 探针：随机抽 ≤50 条 ≥3 字符记忆，取 3 字符子串做字面 MATCH，
    # 验证自身 rowid 在命中集（检缺条目/陈旧条目；database_rules §6.6 抽样口径）
    samples = conn.execute(
        "SELECT id, content FROM memories WHERE length(content) >= 3 ORDER BY random() LIMIT 50"
    ).fetchall()
    probe_miss = 0
    for row in samples:
        content = row["content"]
        probe = content[:3]  # 首 3 字符即可判漂移；引号转义为字面子串语义
        escaped = '"' + probe.replace('"', '""') + '"'
        hits = {r["rowid"] for r in conn.execute(
            "SELECT rowid FROM memories_fts WHERE memories_fts MATCH ?", (escaped,)).fetchall()}
        if row["id"] not in hits:
            probe_miss += 1
    if probe_miss:
        problems.append(f"抽样 MATCH 探针未命中 {probe_miss}/{len(samples)} 条（索引缺条目或陈旧）")
    if problems:
        _warn("校验 3.5 告警：FTS 索引不一致，建议执行 rebuild（不拒绝启动）",
              step="3.5", fts_count=fts_count, memories_count=mem_count,
              problems=problems[:10])
    else:
        _info("校验 3.5 通过：FTS 索引一致性", step="3.5", count=mem_count,
              probe_samples=len(samples))

    # 步 6：加载向量矩阵（维度未定则不建，待首次向量化——不写空实现假装成功）
    index = None
    if resolved_dim is not None:
        index = VectorIndex(store, expected_dim=resolved_dim)
        _info("校验 3.6 完成：向量矩阵已加载", step="3.6", **index.stats())
    else:
        _info("校验 3.6：向量矩阵未建（维度待首次向量化按 provider 实际输出确定，M05/T2.1）", step="3.6")
    return index


# ---------- 第 4 步：回收钩子接口（M04/T2.8 接入；当前显式跳过） ----------


class RecoveryHook(Protocol):
    """启动回收接口：无条件全部 running → pending（AC-005-1），返回回收条数。"""

    def __call__(self, store: Store, cfg: Config, clock: Clock) -> int: ...


_recovery_hook: RecoveryHook | None = None


def register_recovery_hook(hook: RecoveryHook) -> None:
    """M04（T2.8）实现后注册；bootstrap 在监听前调用（先回收后监听锚点）。"""
    global _recovery_hook
    _recovery_hook = hook


# ---------- 应用与端点 ----------


class StartupState:
    """readyz 状态：启动序列完成前 False（503），完成后 True（200）。"""

    def __init__(self) -> None:
        self.ready = False


def build_app(state: StartupState, store: Store):
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse

    ver = _version()

    @asynccontextmanager
    async def lifespan(app):
        # uvicorn 已开始接受请求；启动序列（1~5）在 run() 中先于监听完成
        state.ready = True
        _info("启动序列完成，readyz=200", step="6", anchor="开始接受外部请求")
        yield
        # 优雅关闭：uvicorn 已停止接受新请求并等待进行中请求（timeout_graceful_shutdown）
        _info("优雅关闭：进行中请求处理完毕，执行 wal_checkpoint(TRUNCATE)", phase="shutdown")
        try:
            busy, log_pages, checkpointed = store.connection().execute(
                "PRAGMA wal_checkpoint(TRUNCATE)"
            ).fetchone()
            _info("优雅关闭：checkpoint 成功", phase="shutdown",
                  busy=busy, log=log_pages, checkpointed=checkpointed)
        finally:
            store.close()
            _info("优雅关闭：连接已关闭，退出码 0", phase="shutdown", exit_code=0)

    app = FastAPI(title="MemServe", version=ver, lifespan=lifespan)

    # include_in_schema=False：运维端点不进业务 OpenAPI 导出（04 §7，不参与契约比对）
    @app.get("/healthz", include_in_schema=False)
    def healthz():
        # 进程活着即 200（不证明启动序列完成）
        return {"status": "ok", "version": ver, "schema_version": SCHEMA_VERSION}

    @app.get("/readyz", include_in_schema=False)
    def readyz():
        if not state.ready:
            return JSONResponse({"status": "starting"}, status_code=503)
        return {"status": "ready", "version": ver, "schema_version": SCHEMA_VERSION}

    return app


# ---------- 启动编排 ----------


def run(config_path: str = "memserve.toml", host: str | None = None,
        port: int | None = None) -> int:
    """六步启动序列（02 §2.4）。成功进入监听；任一步失败拒绝启动返回 2。"""
    import uvicorn

    t0 = time.perf_counter()

    # 步 1：加载并校验配置（失败即 fail-fast，错误指出具体项与期望值）
    try:
        cfg = load_config(config_path)
        check_deployment_required(cfg)
    except ConfigError as exc:
        # 日志尚未初始化：直接 stderr 输出（不静默）
        print(f"[启动失败·步1 配置] {exc}", flush=True)
        return 2

    # 步 2：初始化日志（JSON Lines）
    setup_logging(cfg.server.data_dir)
    _info("步1 完成：配置加载与校验通过", step="1", config=str(config_path),
          elapsed_ms=round((time.perf_counter() - t0) * 1000, 1))
    _info("步2 完成：日志初始化（JSON Lines，控制台 + 轮转文件）", step="2",
          data_dir=cfg.server.data_dir)

    # 时钟装配（D7：测试模式 #33 开启时用虚拟时钟；业务模块经注入消费）
    clock: Clock = FakeClock() if cfg.test.time_injection else SystemClock()

    store: Store | None = None
    try:
        # 步 3：打开存储 → 迁移 → 六步校验
        db_path = Path(cfg.server.data_dir) / DB_FILENAME
        store = Store(db_path)  # 初始化内应用迁移（库版本高于代码拒绝启动）
        _info("步3 存储已打开（WAL），开始 03 §4.2 六步校验", step="3", db=str(db_path))
        startup_checks(store, cfg)
        _info("步3 完成：存储校验全部通过", step="3",
              elapsed_ms=round((time.perf_counter() - t0) * 1000, 1))

        # 步 4：回收钩子（先回收后监听；M04 未实现必须显式打日志，不得静默跳过）
        if _recovery_hook is None:
            # TODO(T2.8/M04): 实现「无条件回收全部 running → pending」（AC-005-1）并注册
            _warn("步4 回收钩子：M04 未实现，跳过（TODO T2.8：无条件全部 running → pending，AC-005-1）",
                  step="4", recovery="skipped")
        else:
            recovered = _recovery_hook(store, cfg, clock)
            _info("步4 完成：启动回收", step="4", recovered=recovered)

        # 步 5：后台线程启动位置（MS2 接入；当前未实现必须显式打日志）
        # TODO(MS2): worker × N（internal.worker_concurrency，AC-025 前提 ≥2）/
        #            调度循环（5s，02 §2.4）/ 清理循环（配置 #15）在此启动
        _warn("步5 后台线程：MS2 接入（调度循环 / 清理循环 / worker × N 启动位已预留，当前未启动）",
              step="5", background_threads="reserved")

        # 步 6：开始监听
        state = StartupState()
        app = build_app(state, store)
        listen_host = host or cfg.server.host
        listen_port = port or cfg.server.port
        _info("步6 开始监听", step="6", host=listen_host, port=listen_port,
              startup_elapsed_ms=round((time.perf_counter() - t0) * 1000, 1))
        uv_config = uvicorn.Config(
            app, host=listen_host, port=listen_port,
            log_config=None,  # 沿用 root JSON Lines 格式
            timeout_graceful_shutdown=int(cfg.server.shutdown_timeout_seconds),
        )
        uvicorn.Server(uv_config).run()  # 阻塞至 SIGTERM/SIGINT 优雅关闭完成
        _info("进程退出", exit_code=0,
              total_elapsed_ms=round((time.perf_counter() - t0) * 1000, 1))
        return 0
    except Exception as exc:  # noqa: BLE001 —— 启动期任何异常都拒绝启动，不带病运行
        log.error("启动失败，拒绝启动：%s", exc, extra={"fields": {"phase": "startup"}})
        if store is not None:
            store.close()
        return 2
