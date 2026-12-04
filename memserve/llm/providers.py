"""M05 provider 层（T2.1，架构 D5/D4）：OpenAI 兼容 LLM + embedding 双 provider。

口径：
- 一套 openai SDK 接入面覆盖国内外兼容端点（base_url/api_key/model 可配）；
  **max_retries=0**——重试是 M04 的职责（退避/上限/计数），SDK 静默重试会破坏
  AC-005-3「mock 仅调用 1 次」类计数判据。
- 提取/矛盾判定走 JSON 输出契约（response_format=json_object）；本模块只解析
  JSON 信封（传输层），**候选字段校验/归一化属 M06**，原始候选原样透传。
- embedding 默认外部（D4 二次裁决）；local 为离线逃生通道预留位，本版未实现
  （pyproject 无本地模型依赖），配置 local 时 fail-fast 拒绝。
- embedding.dim 显式配置时作为 dimensions 请求参数（V6 实测百炼支持）；
  None 时不传，维度以 provider 实际输出为准（03 §4.1）。
- 提示词为实现细节（质量校准归 MS5 AC-027），不属冻结契约。
"""

from __future__ import annotations

import json

import numpy as np
import openai

from memserve.llm.errors import ErrorType, GatewayError
from memserve.runtime.config import ConfigError, EmbeddingSection, LLMSection

EXTRACT_SYSTEM_PROMPT = (
    "你是长期记忆提取器。从用户提交的对话中提取值得长期保存的记忆候选，"
    '只输出 JSON：{"candidates": [{"type": "preference_identity|project_context|conversation_conclusion", '
    '"content": "记忆内容（陈述句）", "importance": 0到100的整数, '
    '"source_quote": "来源原文句子（必须逐字摘自输入消息）", '
    '"tags": ["标签1", "标签2"]}]}。'
    "tags 必须是字符串数组（不是逗号分隔的字符串），最多 5 个。"
    # T5.4 门禁修复（用户裁决 2026-12-05，OBS-3/6）：类型边界 + 不确定表述 + 短陈述重要性
    "类型判定：本次对话中形成的决策/确认/选型/排期（含「确认了/定了/就定/决定」等措辞）"
    "属 conversation_conclusion；项目既有事实与约定属 project_context；"
    "个人稳定属性/偏好/习惯属 preference_identity。"
    "不确定表述（「可能/也许/打算/考虑/大概」等未成事实的计划或猜测）不提取。"
    "个人习惯/偏好的变更（如戒掉某物、改用某物）即使句子简短也是重要记忆，importance 不低于 40；"
    "第三方（他人/竞品）的琐碎信息重要性低。"
    "没有值得保存的内容时输出空数组。不要输出 JSON 以外的任何文字。"
)

JUDGE_SYSTEM_PROMPT = (
    "你是记忆矛盾判定器。判断新候选与既有记忆是否语义矛盾（不能同时为真）。"
    # T5.4 门禁修复（用户裁决 2026-12-05，OBS-5 原因 B）：逻辑互斥判定指引
    "逻辑互斥即矛盾：「只/仅/ solely 支持 X」与「也支持 Y/双端/全部」不能同时为真；"
    "状态变更（搬到/换成/改用/戒了/不再/停用）与旧状态不能同时为真。"
    "措辞不同不影响矛盾判定，只看两个陈述能否同时成立。"
    '只输出 JSON：{"contradiction": true 或 false}。不要输出 JSON 以外的任何文字。'
)


def parse_candidates(text: str | None) -> list:
    """提取输出 JSON 信封解析：接受裸列表或 {"candidates": [...]}；列表项原样透传。

    信封非法（非 JSON / 非列表）→ GatewayError(bad_request)，不可重试；
    列表项的字段校验属 M06，本函数不动项内容。
    """
    try:
        obj = json.loads(text or "")
    except (json.JSONDecodeError, TypeError) as exc:
        raise GatewayError(ErrorType.BAD_REQUEST, f"提取输出不是合法 JSON（M05 信封契约）：{exc}") from exc
    if isinstance(obj, dict):
        obj = obj.get("candidates")
    if not isinstance(obj, list):
        raise GatewayError(
            ErrorType.BAD_REQUEST,
            f"提取输出信封非法：期望候选列表或含 candidates 列表的对象，实际 {type(obj).__name__}",
        )
    return obj


def parse_contradiction(text: str | None) -> bool:
    """矛盾判定 JSON 信封解析：{"contradiction": bool}；缺失/非布尔 → bad_request。"""
    try:
        obj = json.loads(text or "")
    except (json.JSONDecodeError, TypeError) as exc:
        raise GatewayError(ErrorType.BAD_REQUEST, f"矛盾判定输出不是合法 JSON：{exc}") from exc
    value = obj.get("contradiction") if isinstance(obj, dict) else None
    if not isinstance(value, bool):
        raise GatewayError(
            ErrorType.BAD_REQUEST,
            f"矛盾判定输出契约违反：期望 contradiction 为布尔，实际 {value!r}",
        )
    return value


def to_chat_messages(messages: list[dict]) -> list[dict]:
    """内部 Message 契约（role/text，openapi.yaml:920-931）→ OpenAI chat 格式（role/content）。

    T2.8 真链验证发现：内部 text 字段直传 chat API 会被拒（DeepSeek 422 missing content）。
    存储/对外契约保持 text 不变，仅 provider 出口转换。
    """
    return [{"role": m["role"], "content": m["text"]} for m in messages]


class OpenAIProvider:
    """OpenAI 兼容 provider：LLM（提取/判定）与 embedding 两个客户端。"""

    def __init__(self, llm: LLMSection, embedding: EmbeddingSection):
        if embedding.provider == "local":
            raise ConfigError(
                "embedding.provider=local 本版未实现（D4 离线逃生通道预留位，无本地模型依赖）；"
                "请使用 external（OpenAI 兼容 API）"
            )
        missing = []
        for name in ("base_url", "api_key", "model"):
            if not getattr(llm, name):
                missing.append(f"llm.{name}")
            if not getattr(embedding, name):
                missing.append(f"embedding.{name}")
        if missing:
            raise ConfigError("provider 必填配置缺失：" + "、".join(missing))
        # max_retries=0：重试归 M04；timeout 取 llm.timeout_seconds（引擎层设计值，
        # embedding 无独立 timeout 配置项，共用同一上限）
        self._llm = openai.OpenAI(
            base_url=llm.base_url, api_key=llm.api_key,
            timeout=llm.timeout_seconds, max_retries=0,
        )
        self._emb = openai.OpenAI(
            base_url=embedding.base_url, api_key=embedding.api_key,
            timeout=llm.timeout_seconds, max_retries=0,
        )
        self._model = llm.model
        self._emb_model = embedding.model
        self._dim = embedding.dim

    def extract(self, messages: list[dict]) -> list:
        resp = self._llm.chat.completions.create(
            model=self._model,
            messages=[{"role": "system", "content": EXTRACT_SYSTEM_PROMPT},
                      *to_chat_messages(messages)],
            response_format={"type": "json_object"},
        )
        return parse_candidates(resp.choices[0].message.content)

    def judge(self, candidate: dict, existing: dict) -> bool:
        payload = json.dumps(
            {"new_candidate": candidate.get("content"), "existing_memory": existing.get("content")},
            ensure_ascii=False,
        )
        resp = self._llm.chat.completions.create(
            model=self._model,
            messages=[
                {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
                {"role": "user", "content": payload},
            ],
            response_format={"type": "json_object"},
        )
        return parse_contradiction(resp.choices[0].message.content)

    def embed(self, texts: list[str]) -> list[np.ndarray]:
        kwargs = {"dimensions": self._dim} if self._dim else {}
        resp = self._emb.embeddings.create(model=self._emb_model, input=list(texts), **kwargs)
        # 按 index 排序防供应商乱序返回；float32 小端与 BLOB 口径一致（03 §4.1）
        data = sorted(resp.data, key=lambda d: d.index)
        return [np.asarray(d.embedding, dtype="<f4") for d in data]