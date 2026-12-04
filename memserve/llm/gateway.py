"""M05 统一出口（T2.1，架构 D5）：提取 / 矛盾判定 / 向量化 + 错误分类 + 调用记录。

口径（mock 契约 §1/§2/§4）：
- 业务模块不得绕过本模块直连模型（02 分层约束）；同步接口——阻塞调用走
  worker 线程 / 线程池（选型 14 / D2），async 消费方自行 offload（T3.3）。
- **记录面在 gateway**：每次调用记录调用点 / 毫秒时间戳（取自注入 Clock，D7）/
  入参摘要 / 结果（ok 或 error_type）；mock 与真实 provider 同路径记录。
  AC-023「一次提取 = 一次调用」、AC-005-6 租约 t1/t2 以本记录为数据源。
- **可用性不粘滞**（AC-012-3）：embedding_available 反映最近一次 embed 尝试结果，
  每次尝试即更新，无锁存；M12 的逐请求降级判定 = 尝试 embed 并捕获失败。
- **首次向量化写 schema_meta**（03 §3/§4.1，vectors.py 注释明确归 M05/T2.1）：
  embedding_provider / embedding_model / embedding_dim / vector_format / fts_tokenizer；
  之后每次 embed 输出维度与 meta 比对，漂移即报错（D4 向量空间一致性）。
- 装配：build_gateway 按 internal.mock 开关选择 provider（D8）；bootstrap.run()
  的运行时接线归 T2.8（本任务提供工厂，无消费方前不空转装配）。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

import numpy as np

from memserve.llm.errors import ErrorType, GatewayError, classify
from memserve.llm.mock import MOCK_DEFAULT_DIM, MockProvider
from memserve.llm.providers import OpenAIProvider
from memserve.runtime.clock import Clock
from memserve.runtime.config import Config
from memserve.runtime.store import Store

# 配置面 provider 值 ↔ meta 值映射（与 bootstrap T1.7 实现口径一致，03 §4.2 步 3）
PROVIDER_META = {"external": "openai_compatible", "local": "local"}

_CALL_POINTS = ("extract", "judge", "embed")


@dataclass(frozen=True)
class CallRecord:
    """单次调用记录：时间戳为调用发起时刻（mock 即时失败口径：发起即失败发生）。"""

    call_point: str
    timestamp_ms: int
    input_digest: str
    outcome: str  # "ok" 或 ErrorType 值


class ModelGateway:
    """M05 网关：透传 + 分类 + 记录 + 向量 meta 管理 + 可用性状态。"""

    def __init__(self, provider, clock: Clock, store: Store, *,
                 embedding_provider_meta: str, embedding_model: str):
        self._provider = provider
        self._clock = clock
        self._store = store
        self._meta_provider = embedding_provider_meta
        self._meta_model = embedding_model
        self._lock = threading.Lock()
        self._counts = {p: 0 for p in _CALL_POINTS}
        self._records: list[CallRecord] = []
        self._embedding_ok = True  # 乐观初值；每次 embed 尝试即更新（不粘滞）

    @property
    def provider(self):
        """测试夹具经此读 mock 注入面；业务代码不得依赖具体 provider 类型。"""
        return self._provider

    # ---------- 三个调用点 ----------

    def extract(self, messages: list[dict]) -> list:
        """messages → 原始候选列表（原样透传；字段校验/归一化属 M06）。"""
        return self._call("extract", lambda: self._provider.extract(messages),
                          f"messages={len(messages)}")

    def judge(self, candidate: dict, existing: dict) -> bool:
        """候选对 → 矛盾 / 不矛盾（透传；路由决策属 M07）。"""
        return self._call("judge", lambda: self._provider.judge(candidate, existing), "pair")

    def embed(self, texts: list[str]) -> list[np.ndarray]:
        """文本批量 → float32 向量；首次成功写 schema_meta，其后维度比对。"""
        if not texts:
            return []  # 空批量不调 provider、不记录

        def do() -> list[np.ndarray]:
            vecs = self._provider.embed(texts)
            self._check_and_record_meta(vecs)
            return vecs

        return self._call("embed", do, f"texts={len(texts)}")

    # ---------- 可用性与记录面 ----------

    def embedding_available(self) -> bool:
        """最近一次 embed 尝试的结果（逐请求可读，无锁存；AC-012-3 不粘滞）。"""
        with self._lock:
            return self._embedding_ok

    def call_count(self, call_point: str | None = None) -> int:
        with self._lock:
            if call_point is None:
                return sum(self._counts.values())
            return self._counts[call_point]

    def call_records(self, call_point: str | None = None) -> list[CallRecord]:
        with self._lock:
            if call_point is None:
                return list(self._records)
            return [r for r in self._records if r.call_point == call_point]

    def reset_records(self) -> None:
        """清零计数与记录（子用例隔离）；不影响注入项与可用性状态。"""
        with self._lock:
            self._counts = {p: 0 for p in _CALL_POINTS}
            self._records.clear()

    # ---------- 内部 ----------

    def _call(self, point: str, fn, digest: str):
        ts = self._clock.now_ms()  # D7：取自注入时钟，FakeClock 推进后记录随之变化
        try:
            result = fn()
        except Exception as exc:  # noqa: BLE001 —— 一切 provider 异常经真实分类路径
            err = classify(exc)
            self._record(point, ts, digest, err.error_type.value)
            if point == "embed":
                with self._lock:
                    self._embedding_ok = False
            raise err from exc
        self._record(point, ts, digest, "ok")
        if point == "embed":
            with self._lock:
                self._embedding_ok = True
        return result

    def _record(self, point: str, ts: int, digest: str, outcome: str) -> None:
        with self._lock:
            self._counts[point] += 1
            self._records.append(CallRecord(point, ts, digest, outcome))

    def _check_and_record_meta(self, vecs: list[np.ndarray]) -> None:
        """批量维度一致性 + 首次写 meta / 其后比对（03 §3/§4.1/§4.2）。"""
        shapes = {v.shape for v in vecs}
        if len(shapes) != 1:
            raise GatewayError(
                ErrorType.BAD_REQUEST,
                f"embedding 批量输出维度不一致：shapes={sorted(shapes)}",
            )
        shape = next(iter(shapes))
        if len(shape) != 1 or shape[0] < 1:
            raise GatewayError(
                ErrorType.BAD_REQUEST,
                f"embedding 输出形状异常：shape={shape}（期望一维非空向量）",
            )
        dim = shape[0]
        row = self._store.connection().execute(
            "SELECT meta_value FROM schema_meta WHERE meta_key = 'embedding_dim'"
        ).fetchone()
        if row is None:
            # 首次向量化：约定键一次事务写入（03 §3）
            with self._store.transaction() as conn:
                conn.executemany(
                    "INSERT OR REPLACE INTO schema_meta (meta_key, meta_value) VALUES (?, ?)",
                    [
                        ("embedding_provider", self._meta_provider),
                        ("embedding_model", self._meta_model),
                        ("embedding_dim", str(dim)),
                        ("vector_format", "float32-le"),
                        ("fts_tokenizer", "trigram"),
                    ],
                )
        elif int(row["meta_value"]) != dim:
            raise GatewayError(
                ErrorType.BAD_REQUEST,
                f"embedding 输出维度 {dim} 与 schema_meta.embedding_dim={row['meta_value']} 不一致；"
                "向量空间漂移（D4），切换 provider/模型须离线全量重建",
            )


def build_gateway(cfg: Config, clock: Clock, store: Store) -> ModelGateway:
    """装配工厂（D8）：internal.mock=true → MockProvider；否则外部 OpenAI 兼容 provider。

    bootstrap.run() 的接线归 T2.8；测试经本工厂构造（tests/conftest.py）。
    """
    if cfg.internal.mock:
        provider = MockProvider(dim=cfg.embedding.dim or MOCK_DEFAULT_DIM)
        meta_model = cfg.embedding.model or "mock"
    else:
        provider = OpenAIProvider(cfg.llm, cfg.embedding)
        meta_model = cfg.embedding.model
    return ModelGateway(
        provider, clock, store,
        embedding_provider_meta=PROVIDER_META[cfg.embedding.provider],
        embedding_model=meta_model,
    )