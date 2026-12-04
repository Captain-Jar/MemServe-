"""M16 配置统一入口（T1.3）：TOML 加载 + pydantic 逐项校验（架构选型 9 / D8）。

口径：
- 33 项业务配置逐项对应需求文档第 7 节编号（字段注释 #n），默认值与冻结需求完全一致；
  数值一律引用需求，不重新定义（AC-016-2 比对面 = 02 §2.7 配置消费面表）。
- 优先级：环境变量 > memserve.toml > 代码默认值。敏感项环境变量覆盖机制：
    MEMSERVE_LLM_API_KEY       → llm.api_key
    MEMSERVE_EMBEDDING_API_KEY → embedding.api_key
    MEMSERVE_ADMIN_KEY         → 覆盖全部 role=admin 条目的 key；无 admin 条目则新建
    MEMSERVE_CALLER_KEY        → toml 恰有 1 个 caller 条目时覆盖其 key（快速试跑场景）；
                                 无 caller 条目则新建（绑定首个已声明 namespace）；
                                 toml 声明多个 caller 条目时 **fail-fast 拒绝启动**
                                 （2026-12-04 裁决：静默覆盖第一个是魔法行为，多 Key 场景仅用 toml）
  仅非空环境变量生效。
- 内部开关（internal 命名空间）与业务配置分开，不计入 33 项（01 Q2 / 03 §10.3 口径）。
- 校验失败抛 ConfigError，逐条指出「哪一项、期望什么、实际是什么」，不笼统报配置错误。
- 一般配置修改经重启生效（D8）；测试注入面（时钟/mock/降级/关键词通道）由 M16 运行时
  注入面在测试模式开启时提供，不在本模块实现。
- 范围护栏（ge/le 等）为类型与语义 sanity 检查，不是需求上限的硬编码（R4 口径：
  可配置上限不写死第二处）；跨字段约束仅两条：权重和=1（AC-008-4）、top_k 区间自洽。
"""

from __future__ import annotations

import math
import os
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


class ConfigError(ValueError):
    """配置加载 / 校验失败：消息逐条列出 项 / 期望 / 实际。"""


class _Section(BaseModel):
    # 拒绝未知键：配置键名笔误在加载期即报错，而不是静默忽略（AC-016-2 生效面保真）
    model_config = ConfigDict(extra="forbid")


# ---------- 引擎层部署项（不计入 33 项） ----------


class ServerSection(_Section):
    host: str = "127.0.0.1"  # 容器场景经 CLI --host 覆盖
    port: int = Field(default=8000, ge=1, le=65535)
    data_dir: str = "data"  # 容器内为 named volume 挂载点 /app/data（D9）
    # 优雅关闭：停止接受新请求后等待进行中请求的上限（T1.7；引擎层部署项，不计 33 项）
    shutdown_timeout_seconds: float = Field(default=10, gt=0)


class LLMSection(_Section):
    # 生成模型：OpenAI 兼容协议（D5）；base_url/model/api_key 由部署者配置，需求无冻结默认值
    base_url: str = ""
    api_key: str = ""  # 敏感项：MEMSERVE_LLM_API_KEY 覆盖
    model: str = ""
    timeout_seconds: float = Field(default=30, gt=0)  # 引擎层设计值（02 §2.5 预算，压测校准）


class EmbeddingSection(_Section):
    # 向量化：默认外部 OpenAI 兼容 API（D4，Q1 二次裁决选 B）；local 为可选 provider
    provider: Literal["external", "local"] = "external"
    base_url: str = ""
    api_key: str = ""  # 敏感项：MEMSERVE_EMBEDDING_API_KEY 覆盖
    model: str = ""
    # 维度以 schema_meta.embedding_dim 为准，不硬编码 512（03 §4.1）：
    # - None（默认）：首次向量化时按 provider 实际输出写入 meta，之后每次启动与 meta 比对；
    # - 显式填值：作为期望值参与启动校验，与 meta 不一致拒绝启动（比对原语见 vectors.resolve_embedding_dim）；
    # 切换 provider（任一方向）须离线全量重建向量（D4）。
    dim: int | None = Field(default=None, ge=1)


class TokenizerSection(_Section):
    # REQ-011：与所选生成模型匹配，同一部署内一致；部署者配置，需求无冻结默认值
    provider: Literal["tiktoken", "transformers"] = "tiktoken"
    name: str = ""


class NamespacesSection(_Section):
    # REQ-018：部署声明，本版不提供运行时创建/删除
    declared: list[str] = Field(default_factory=lambda: ["default"], min_length=1)


class KeyEntry(_Section):
    # REQ-017 两级权限；key 非空（模板占位空串在加载期即报错，提示部署者填写）
    key: str = Field(min_length=1)
    role: Literal["admin", "caller"]
    namespace: str | None = None  # caller 必须绑定（REQ-018）；admin 不绑定
    # G9 Key 停用（T2.2）：停用样本由部署配置提供，不做运行时管理界面；
    # 停用 Key → 401（对外与不存在不可区分），日志 reason=disabled 可诊断（auth.py）
    disabled: bool = False

    @model_validator(mode="after")
    def _caller_binding(self):
        if self.role == "caller" and not self.namespace:
            raise ValueError(f"caller Key 必须绑定 namespace（REQ-018）：期望非空，实际={self.namespace!r}")
        return self


# ---------- 33 项业务配置（需求第 7 节，字段注释 #n 双向核对） ----------


class IngestSection(_Section):
    """M03 受理与幂等。"""

    accept_timeout_ms: int = Field(default=500, ge=1)  # #1 add 受理响应时限 500ms
    searchable_timeout_seconds: int = Field(default=30, ge=1)  # #2 提取完成可检索时限 30s（集成验证口径）
    messages_max: int = Field(default=100, ge=1)  # #3 add messages 数量上限 100
    content_hash_window_hours: int = Field(default=24, ge=1)  # #27 add 幂等去重窗口 24h
    idempotency_retention_days: int = Field(default=7, ge=1)  # #30 idempotency_key 保留期 7 天


class ExtractSection(_Section):
    """M06 提取流水线。"""

    importance_threshold: float = Field(default=0.4, ge=0, le=1)  # #4 重要性写入阈值 0.4
    auto_tags_max: int = Field(default=5, ge=0)  # #21 单条记忆自动标签数上限 5


class QueueSection(_Section):
    """M04 任务队列与调度。"""

    retry_base_seconds: float = Field(default=2, gt=0)  # #6 重试退避基数 2s
    retry_multiplier: float = Field(default=2, ge=1)  # #6 重试退避倍率 2
    retry_max: int = Field(default=5, ge=0)  # #7 重试次数上限 5
    failed_retention_days: int = Field(default=7, ge=1)  # #8 failed 任务原始消息保留期 7 天
    extracted_retention_days: int = Field(default=90, ge=1)  # #28 extracted 任务原文保留期 90 天
    lease_seconds: int = Field(default=300, ge=1)  # #29 running 租约时长 5 分钟


class RouterSection(_Section):
    """M07 写入路由。"""

    merge_threshold: float = Field(default=0.85, ge=0, le=1)  # #5 相似合并阈值 0.85
    candidate_top_n: int = Field(default=20, ge=1)  # #31 合并/裁决候选集 top-N 20
    conflict_threshold: float = Field(default=0.6, ge=0, le=1)  # #32 矛盾检查阈值 0.6


class ScoringSection(_Section):
    """M11 打分与衰减。"""

    project_half_life_days: float = Field(default=90, gt=0)  # #9 project_context 半衰期 90 天
    conclusion_half_life_days: float = Field(default=14, gt=0)  # #10 conversation_conclusion 半衰期 14 天
    w1: float = Field(default=0.5, ge=0, le=1)  # #11 检索权重 w1=0.5（语义相似）
    w2: float = Field(default=0.3, ge=0, le=1)  # #11 检索权重 w2=0.3（重要性）
    w3: float = Field(default=0.2, ge=0, le=1)  # #11 检索权重 w3=0.2（新鲜度）

    @model_validator(mode="after")
    def _weights_sum(self):
        # AC-008-4：权重和 = 1（浮点容差 1e-9）
        total = self.w1 + self.w2 + self.w3
        if not math.isclose(total, 1.0, abs_tol=1e-9):
            raise ValueError(f"检索权重和必须为 1（AC-008-4）：期望 w1+w2+w3=1，实际={total}（w1={self.w1}, w2={self.w2}, w3={self.w3}）")
        return self


class CleanupSection(_Section):
    """M14 清理与保留。"""

    archive_threshold: float = Field(default=0.15, ge=0, le=1)  # #12 低分归档阈值 0.15（importance×新鲜度）
    archived_retention_days: int = Field(default=30, ge=1)  # #13 archived 保留期 30 天
    deleted_retention_days: int = Field(default=7, ge=1)  # #14 deleted 保留期 7 天
    interval_hours: float = Field(default=24, gt=0)  # #15 清理任务周期 24h
    capacity_max: int = Field(default=10000, ge=1)  # #16 单 namespace active 容量上限 10000 条


class SearchSection(_Section):
    """M12 检索服务。"""

    top_k_default: int = Field(default=10, ge=1)  # #17 search 默认 top_k 10
    top_k_min: int = Field(default=1, ge=1)  # #17 合法范围下限 1
    top_k_max: int = Field(default=50, ge=1)  # #17 合法范围上限 50
    core_token_budget: int = Field(default=2000, ge=1)  # #18 get_core token 预算 2000
    core_importance_threshold: float = Field(default=0.7, ge=0, le=1)  # #19 get_core 项目背景入选阈值 importance ≥ 0.7

    @model_validator(mode="after")
    def _top_k_range(self):
        if not (self.top_k_min <= self.top_k_default <= self.top_k_max):
            raise ValueError(
                f"top_k 区间必须自洽：期望 top_k_min <= top_k_default <= top_k_max，"
                f"实际 min={self.top_k_min}, default={self.top_k_default}, max={self.top_k_max}"
            )
        return self


class ConsoleSection(_Section):
    """M13/M15 控制台。"""

    page_size: int = Field(default=20, ge=1)  # #20 控制台分页 20 条/页


class AuthSection(_Section):
    """M02 鉴权与隔离。"""

    user_id_max_length: int = Field(default=128, ge=1)  # #22 user_id 长度上限 128 字符


class EvalSection(_Section):
    """M18 评测参数（离线工具链消费）。"""

    scale_active: int = Field(default=10000, ge=1)  # #23 规模假设：active 总量 10000 条
    scale_qps: int = Field(default=5, ge=1)  # #23 规模假设：并发 5 QPS
    search_p95_reference_ms: int = Field(default=500, ge=1)  # #23 search P95 参考值 500ms（AC-016-3，不作门禁）
    cases_min: int = Field(default=50, ge=1)  # #24 评测用例集规模 ≥50 条
    cases_per_scenario_min: int = Field(default=10, ge=1)  # #24 每类场景 ≥10 条
    manual_check_ratio_min: float = Field(default=0.10, ge=0, le=1)  # #25 人工抽查比例 ≥10%
    judge_agreement_min: float = Field(default=0.80, ge=0, le=1)  # #25 judge 一致率门槛 ≥80%
    forget_accuracy_min: float = Field(default=0.90, ge=0, le=1)  # #26 C 组遗忘场景准确率门槛 ≥90%


class TestSection(_Section):
    """M16 测试模式。"""

    time_injection: bool = False  # #33 时间源注入开关：默认关闭；启用后以可控虚拟时钟替代系统时间


class InternalSection(_Section):
    """内部开关（不计入 33 项；仅配置面，不暴露给业务接口/三端参数）。"""

    keyword_channel: bool = True  # M12 关键词通道（评测 B 组置关，Q2）
    mock: bool = False  # M05 mock 注入（测试模式；记录调用次数与毫秒时间戳）
    degrade: bool = False  # M12 降级触发（AC-012；恢复后下一请求 degraded=false）
    worker_concurrency: int = Field(default=2, ge=1)  # M06/M04 worker 并发数（AC-025 前提 ≥2）
    # 评测四开关（00-需求文档.md:410-419 语义、:422 AC-020-2；T3.1 裁决 2026-12-04 入 [internal]，
    # 与 keyword_channel 同族：运行时读取、评测 B/C 组对照用）。内部开关，不计入 33 项。
    # 默认全开（C 组完整 MemServe）；B 组四项全关 → 退化为朴素记忆（仅向量检索）。
    # 语义实现分散：重要性/衰减在 M11（scoring.py），冲突在 M07，遗忘在 M14（01:181）；
    # 开关只影响打分/过滤行为，不得影响落库内容。
    importance_enabled: bool = True  # 关 → importance 恒 1.0，w2 置 0、w1/w3 按比例归一到 1（M11）
    decay_enabled: bool = True  # 关 → freshness 恒 1.0（M11）
    conflict_enabled: bool = True  # 关 → 禁用冲突裁决，矛盾按新条目写入、不置 superseded（M07 消费）
    forget_enabled: bool = True  # 关 → 禁用低分归档与保留期清理（M14 消费）


class Config(_Section):
    """根配置：业务 33 项（ingest~test）+ 引擎层部署项 + 内部开关，命名空间分离。"""

    server: ServerSection = Field(default_factory=ServerSection)
    llm: LLMSection = Field(default_factory=LLMSection)
    embedding: EmbeddingSection = Field(default_factory=EmbeddingSection)
    tokenizer: TokenizerSection = Field(default_factory=TokenizerSection)
    namespaces: NamespacesSection = Field(default_factory=NamespacesSection)
    keys: list[KeyEntry] = Field(default_factory=list)

    ingest: IngestSection = Field(default_factory=IngestSection)
    extract: ExtractSection = Field(default_factory=ExtractSection)
    queue: QueueSection = Field(default_factory=QueueSection)
    router: RouterSection = Field(default_factory=RouterSection)
    scoring: ScoringSection = Field(default_factory=ScoringSection)
    cleanup: CleanupSection = Field(default_factory=CleanupSection)
    search: SearchSection = Field(default_factory=SearchSection)
    console: ConsoleSection = Field(default_factory=ConsoleSection)
    auth: AuthSection = Field(default_factory=AuthSection)
    eval: EvalSection = Field(default_factory=EvalSection)
    test: TestSection = Field(default_factory=TestSection)
    internal: InternalSection = Field(default_factory=InternalSection)

    @model_validator(mode="after")
    def _caller_namespace_declared(self):
        # REQ-018：caller 绑定的 namespace 必须是已声明 namespace
        declared = set(self.namespaces.declared)
        for entry in self.keys:
            if entry.role == "caller" and entry.namespace not in declared:
                raise ValueError(
                    f"caller Key 绑定了未声明的 namespace（REQ-018）：期望 ∈ {sorted(declared)}，"
                    f"实际={entry.namespace!r}"
                )
        return self


def _apply_env_overrides(raw: dict) -> dict:
    """敏感项环境变量覆盖（优先级：环境变量 > toml > 默认值）；仅非空值生效。"""
    llm_key = os.environ.get("MEMSERVE_LLM_API_KEY")
    if llm_key:
        raw.setdefault("llm", {})["api_key"] = llm_key
    emb_key = os.environ.get("MEMSERVE_EMBEDDING_API_KEY")
    if emb_key:
        raw.setdefault("embedding", {})["api_key"] = emb_key

    admin_key = os.environ.get("MEMSERVE_ADMIN_KEY")
    if admin_key:
        keys = raw.setdefault("keys", [])
        admins = [k for k in keys if k.get("role") == "admin"]
        if admins:
            for k in admins:
                k["key"] = admin_key
        else:
            keys.append({"key": admin_key, "role": "admin"})

    caller_key = os.environ.get("MEMSERVE_CALLER_KEY")
    if caller_key:
        keys = raw.setdefault("keys", [])
        callers = [k for k in keys if k.get("role") == "caller"]
        if len(callers) > 1:
            # fail-fast：多 Key 属生产场景，环境变量无法确定覆盖哪一个，静默覆盖第一个是魔法行为
            raise ConfigError(
                f"toml 中声明了 {len(callers)} 个 caller Key，环境变量无法确定覆盖哪一个；"
                "多 Key 场景请仅使用 toml"
            )
        if callers:
            callers[0]["key"] = caller_key
        else:
            declared = raw.get("namespaces", {}).get("declared") or ["default"]
            keys.append({"key": caller_key, "role": "caller", "namespace": declared[0]})
    return raw


def _format_errors(exc: ValidationError) -> str:
    """逐条格式化：哪一项、期望什么（pydantic msg / 自定义校验消息）、实际是什么。"""
    lines = []
    for e in exc.errors():
        loc = ".".join(str(x) for x in e["loc"]) or "(根)"
        actual = repr(e.get("input"))
        if len(actual) > 200:
            actual = actual[:200] + "...(截断)"
        lines.append(f"- 配置项 [{loc}]：{e['msg']}；实际值={actual}")
    return "\n".join(lines)


def load_config(path: str | Path = "memserve.toml") -> Config:
    """加载 TOML 配置 → 环境变量覆盖 → pydantic 逐项校验。失败抛 ConfigError（项/期望/实际）。"""
    p = Path(path)
    if not p.is_file():
        raise ConfigError(f"配置文件不存在：{p}（请从 memserve.toml.example 复制并填写 Key）")
    with p.open("rb") as f:
        raw = tomllib.load(f)
    raw = _apply_env_overrides(raw)
    try:
        return Config.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError("配置校验失败：\n" + _format_errors(exc)) from exc
