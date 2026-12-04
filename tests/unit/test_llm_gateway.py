"""M05 网关单测（01-功能模块梳理.md §9.1 六项 + mock 契约记录面/meta/可用性）。

项 1 错误分类逐类 / 项 2 mock 开关与记录 / 项 3 提取透传 / 项 4 判定透传 /
项 5 向量化与可分类失败 / 项 6 可用性逐请求读取不粘滞。
注入语义与 Q4 硬要求见 test_llm_mock.py。
"""

from __future__ import annotations

import threading

import httpx2
import numpy as np
import openai
import pytest

from memserve.llm.errors import ErrorType, GatewayError, classify
from memserve.llm.gateway import build_gateway
from memserve.llm.mock import Fault, MockProvider
from memserve.llm.providers import parse_candidates, parse_contradiction
from memserve.runtime.config import Config, ConfigError

MSGS = [{"role": "user", "text": "样本消息"}]  # Message schema 真相源：role/text（openapi.yaml:929）


# ---------- 项 1：错误分类逐类（需求五类，经 mock → 真实分类路径） ----------


@pytest.mark.parametrize(
    ("kind", "retryable"),
    [
        (ErrorType.TIMEOUT, True),
        (ErrorType.RATE_LIMIT, True),
        (ErrorType.SERVER_ERROR, True),
        (ErrorType.BAD_REQUEST, False),
        (ErrorType.CONTENT_VIOLATION, False),
    ],
)
def test_error_classification_five_kinds(gateway, mock, kind, retryable):
    mock.script_extract(Fault(kind))
    with pytest.raises(GatewayError) as ei:
        gateway.extract(MSGS)
    assert ei.value.error_type == kind
    assert ei.value.retryable == retryable
    # 分类走真实 gateway 路径：记录 outcome = error_type（非笼统 error）
    assert gateway.call_records("extract")[-1].outcome == kind.value


def _status_error(cls, status: int, body=None):
    req = httpx2.Request("POST", "https://unit.test/v1")
    resp = httpx2.Response(status, request=req, json=body or {})
    return cls("unit", response=resp, body=body)


def test_classify_other_4xx_non_retryable():
    # 401/403/404 归 bad_request（实现口径，errors.py 文档说明）
    assert classify(_status_error(openai.AuthenticationError, 401)).error_type == ErrorType.BAD_REQUEST
    assert classify(_status_error(openai.NotFoundError, 404)).retryable is False


def test_classify_unknown_conservative_retryable():
    err = classify(ValueError("未知异常"))
    assert err.error_type == ErrorType.SERVER_ERROR
    assert err.retryable is True


def test_classify_gateway_error_passthrough():
    original = GatewayError(ErrorType.CONTENT_VIOLATION, "x")
    assert classify(original) is original


# ---------- 项 2：mock 注入开关 + 调用次数/毫秒时间戳记录 ----------


def test_mock_switch_selects_provider(mock_cfg, clock, store):
    gw = build_gateway(mock_cfg, clock, store)
    assert isinstance(gw.provider, MockProvider)


def test_real_provider_fail_fast_without_config(clock, store):
    # internal.mock 默认 False；llm/embedding 必填缺失 → ConfigError（不发网络请求）
    with pytest.raises(ConfigError):
        build_gateway(Config(), clock, store)


def test_local_provider_not_implemented(clock, store):
    with pytest.raises(ConfigError):
        build_gateway(Config(embedding={"provider": "local"}), clock, store)


def test_counts_and_timestamps_from_injected_clock(gateway, mock, clock):
    mock.script_extract([])
    gateway.extract(MSGS)
    clock.advance(5000)
    mock.script_extract([])
    gateway.extract(MSGS)
    recs = gateway.call_records("extract")
    assert [r.timestamp_ms for r in recs] == [1_700_000_000_000, 1_700_000_005_000]
    assert gateway.call_count("extract") == 2
    assert gateway.call_count() == 2
    assert gateway.call_count("embed") == 0


def test_failure_timestamp_is_call_time(gateway, mock, clock):
    # mock 即时失败口径（AC-005-2）：调用时刻即失败发生时刻
    mock.script_extract(Fault(ErrorType.SERVER_ERROR))
    clock.advance(1234)
    with pytest.raises(GatewayError):
        gateway.extract(MSGS)
    rec = gateway.call_records("extract")[-1]
    assert rec.timestamp_ms == 1_700_000_001_234
    assert rec.outcome == "server_error"


def test_reset_records_keeps_injections(gateway, mock):
    mock.rule_extract(lambda msgs: True, [{"content": "a"}])  # 持久注入项
    gateway.extract(MSGS)
    gateway.reset_records()
    assert gateway.call_count() == 0
    assert gateway.call_records() == []
    assert gateway.extract(MSGS) == [{"content": "a"}]  # 注入项不受重置影响


def test_concurrent_recording_thread_safe(gateway, mock):
    # AC-025 前提：worker 并发 ≥2 下计数/记录无竞态
    mock.rule_extract(lambda msgs: True, [])

    def worker():
        for _ in range(50):
            gateway.extract(MSGS)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert gateway.call_count("extract") == 200
    assert len(gateway.call_records("extract")) == 200


# ---------- 项 3：提取透传（messages 完整传递、原始候选原样返回） ----------


def test_extract_passthrough_no_validation_no_normalization(gateway, mock):
    messages = [
        {"role": "user", "text": "原始问句"},
        {"role": "assistant", "text": "原始答复"},
    ]
    # 缺字段 + 原始 importance=39：M05 不校验不归一（属 M06），原样透传
    raw = [{"type": "project_context", "content": "c", "importance": 39}]
    mock.script_extract(raw)
    out = gateway.extract(messages)
    assert out == raw
    assert out[0]["importance"] == 39  # 未被归一为 0.39
    assert mock.received["extract"][0] == messages


# ---------- 项 4：矛盾判定透传 ----------


def test_judge_passthrough(gateway, mock):
    cand, exist = {"content": "新候选"}, {"content": "既有记忆"}
    mock.script_judge(True)
    assert gateway.judge(cand, exist) is True
    mock.script_judge(False)
    assert gateway.judge(cand, exist) is False
    assert mock.received["judge"][0] == (cand, exist)
    assert gateway.judge(cand, exist) is False  # 缺省不矛盾（契约 §3.2）


# ---------- 项 5：向量化（文本→向量；失败可分类；meta 首写与漂移护栏） ----------


def test_embed_registry_and_deterministic_hash(gateway, mock):
    v = (np.ones(64) / 8.0).astype("<f4")
    mock.set_vector("注册文本", v)
    out = gateway.embed(["注册文本", "未注册文本"])
    assert np.array_equal(out[0], v)
    assert out[1].dtype == np.dtype("<f4")
    again = gateway.embed(["未注册文本"])[0]
    assert np.array_equal(out[1], again)  # 同文本恒同向量
    other = gateway.embed(["另一文本"])[0]
    assert abs(float(np.dot(out[1], other))) < 0.5  # 高维近似正交


def test_embed_fault_classifiable(gateway, mock):
    mock.inject_embed_fault(Fault(ErrorType.SERVER_ERROR, persistent=True))
    with pytest.raises(GatewayError) as ei:
        gateway.embed(["x"])
    assert ei.value.retryable is True  # 可被 M04 分类重试、可被 M12 探测降级


def test_embed_empty_batch_no_call(gateway):
    assert gateway.embed([]) == []
    assert gateway.call_count("embed") == 0


def test_embed_meta_first_write(gateway, store):
    gateway.embed(["首次向量化"])
    meta = {r["meta_key"]: r["meta_value"] for r in store.connection().execute(
        "SELECT meta_key, meta_value FROM schema_meta")}
    assert meta["embedding_dim"] == "64"
    assert meta["embedding_provider"] == "openai_compatible"
    assert meta["embedding_model"] == "mock"
    assert meta["vector_format"] == "float32-le"
    assert meta["fts_tokenizer"] == "trigram"
    # 第二次 embed 不重复写、不报错
    gateway.embed(["再次"])
    assert gateway.call_count("embed") == 2


def test_embed_dim_drift_rejected(gateway, store):
    gateway.embed(["首次"])
    with store.transaction() as conn:
        conn.execute("UPDATE schema_meta SET meta_value='32' WHERE meta_key='embedding_dim'")
    with pytest.raises(GatewayError) as ei:
        gateway.embed(["漂移"])
    assert ei.value.error_type == ErrorType.BAD_REQUEST
    assert "全量重建" in str(ei.value)


# ---------- 项 6：可用性逐请求读取、恢复不粘滞（AC-012-3） ----------


def test_availability_non_sticky(gateway, mock):
    assert gateway.embedding_available() is True
    mock.inject_embed_fault(Fault(ErrorType.TIMEOUT, persistent=True))
    with pytest.raises(GatewayError):
        gateway.embed(["x"])
    assert gateway.embedding_available() is False
    mock.clear_embed_fault()
    gateway.embed(["x"])
    assert gateway.embedding_available() is True  # 恢复后即刻可读，无锁存


# ---------- provider JSON 信封契约（传输层解析；字段校验属 M06） ----------


def test_parse_candidates_envelope():
    assert parse_candidates('[{"a": 1}]') == [{"a": 1}]
    assert parse_candidates('{"candidates": []}') == []
    assert parse_candidates('{"candidates": [{"缺字段": true}]}') == [{"缺字段": True}]
    with pytest.raises(GatewayError):
        parse_candidates("不是 JSON")
    with pytest.raises(GatewayError):
        parse_candidates('{"x": 1}')
    with pytest.raises(GatewayError):
        parse_candidates(None)


def test_parse_contradiction_envelope():
    assert parse_contradiction('{"contradiction": true}') is True
    assert parse_contradiction('{"contradiction": false}') is False
    with pytest.raises(GatewayError):
        parse_contradiction('{"contradiction": "yes"}')
    with pytest.raises(GatewayError):
        parse_contradiction("{}")


# ---------- provider 出口消息转换（T2.8 真链验证发现的 T2.1 缺陷回归） ----------


def test_to_chat_messages_mapping():
    from memserve.llm.providers import to_chat_messages
    internal = [{"role": "user", "text": "问句"}, {"role": "assistant", "text": "答复"}]
    assert to_chat_messages(internal) == [
        {"role": "user", "content": "问句"}, {"role": "assistant", "content": "答复"},
    ]


def test_extract_sends_content_not_text():
    from memserve.llm.providers import OpenAIProvider
    from memserve.runtime.config import LLMSection, EmbeddingSection
    p = OpenAIProvider(LLMSection(base_url="https://x/v1", api_key="k", model="m"),
                       EmbeddingSection(base_url="https://y/v1", api_key="k", model="e"))
    captured = {}

    class FakeCompletions:
        def create(self, **kw):
            captured.update(kw)

            class Msg:
                content = '{"candidates": []}'

            class Choice:
                message = Msg()

            class Resp:
                choices = [Choice()]

            return Resp()

    class FakeChat:
        completions = FakeCompletions()

    class FakeClient:
        chat = FakeChat()

    p._llm = FakeClient()
    p.extract([{"role": "user", "text": "样本"}])
    assert captured["messages"][1] == {"role": "user", "content": "样本"}  # 出口是 content