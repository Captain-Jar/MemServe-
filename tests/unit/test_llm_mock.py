"""M05 mock 注入语义单测 + 契约 Q4 两条硬要求（2026-12-04 裁决）。

注入语义：FIFO/谓词双轨与优先级、[] 零候选、兜底显式关闭、延迟、单次/持续故障、
哈希确定性、注入清理。Q4：相似度精确构造（误差 < 1e-5）+ space 标记禁入
业务代码与持久化层（静态检查 + 往返断言）。
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import numpy as np
import pytest

from memserve.llm.errors import ErrorType, GatewayError
from memserve.llm.mock import Fault, MockProvider
from memserve.runtime.vectors import VectorIndex

REPO_ROOT = Path(__file__).resolve().parents[2]
MSGS = [{"role": "user", "text": "样本"}]  # Message schema 真相源：role/text（openapi.yaml:929）


# ---------- FIFO 脚本与谓词规则（契约 Q3 双轨） ----------


def test_fifo_order_then_fallback(gateway, mock):
    mock.script_extract([{"content": "第一"}])
    mock.script_extract([{"content": "第二"}])
    assert gateway.extract(MSGS)[0]["content"] == "第一"
    assert gateway.extract(MSGS)[0]["content"] == "第二"
    # 脚本耗尽 → 缺省兜底（Q2 裁决形态：project_context / importance=80 / tags 空）
    out = gateway.extract(MSGS)
    assert len(out) == 1
    assert out[0]["type"] == "project_context"
    assert out[0]["importance"] == 80
    assert out[0]["tags"] == []
    assert out[0]["content"] == "样本"  # 末条消息文本截断


def test_rule_priority_over_fifo(gateway, mock):
    mock.script_extract([{"content": "fifo"}])
    mock.rule_extract(lambda msgs: "标记" in msgs[-1]["text"], [{"content": "rule"}])
    assert gateway.extract([{"role": "user", "text": "含标记"}])[0]["content"] == "rule"
    assert gateway.extract(MSGS)[0]["content"] == "fifo"  # 未命中谓词才消费 FIFO


def test_judge_rules_and_fifo(gateway, mock):
    mock.rule_judge(lambda pair: "矛盾" in pair[0]["content"], True)
    mock.script_judge(False)
    assert gateway.judge({"content": "矛盾样本"}, {"content": "旧"}) is True
    assert gateway.judge({"content": "普通"}, {"content": "旧"}) is False


# ---------- Q2 硬要求：[] 零候选优先于兜底；兜底可显式关闭 ----------


def test_empty_list_injection_beats_fallback(gateway, mock):
    mock.script_extract([])
    assert gateway.extract(MSGS) == []  # 零候选路径可达（AC-003-1 空结果前提）
    assert gateway.call_count("extract") == 1


def test_fallback_can_be_disabled(gateway, mock):
    mock.set_default_extract(False)
    assert gateway.extract(MSGS) == []  # 关闭后未命中注入 → 零候选
    mock.script_extract([{"content": "注入仍生效"}])
    assert gateway.extract(MSGS) == [{"content": "注入仍生效"}]
    mock.set_default_extract(True)
    assert gateway.extract(MSGS)[0]["type"] == "project_context"  # 重新开启


# ---------- 延迟注入（真实等待，与故障正交） ----------


def test_delay_blocks_calling_thread(gateway, mock):
    mock.set_delay(0.05, "extract")
    t0 = time.perf_counter()
    gateway.extract(MSGS)
    assert time.perf_counter() - t0 >= 0.05
    mock.set_delay(0, "extract")
    t0 = time.perf_counter()
    gateway.extract(MSGS)
    assert time.perf_counter() - t0 < 0.05


def test_delay_combines_with_fault(gateway, mock):
    mock.set_delay(0.02, "extract")
    mock.script_extract(Fault(ErrorType.RATE_LIMIT))
    t0 = time.perf_counter()
    with pytest.raises(GatewayError):
        gateway.extract(MSGS)
    assert time.perf_counter() - t0 >= 0.02


# ---------- 故障单次/持续；注入清理；哈希跨实例确定性 ----------


def test_embed_fault_one_shot_auto_recovers(gateway, mock):
    mock.inject_embed_fault(Fault(ErrorType.RATE_LIMIT))  # 缺省单次
    with pytest.raises(GatewayError):
        gateway.embed(["x"])
    gateway.embed(["x"])  # 消费后自动恢复
    assert gateway.call_count("embed") == 2


def test_clear_injections_resets_everything(gateway, mock):
    mock.script_extract([{"content": "a"}])
    mock.set_vector("t", np.ones(64, dtype="<f4"))
    mock.set_delay(0.01)
    mock.set_default_extract(False)
    mock.clear_injections()
    out = gateway.extract(MSGS)  # 兜底复位开启、脚本清空
    assert out[0]["type"] == "project_context"
    assert gateway.embed(["t"])[0][0] != 1.0  # 注册表已清，走哈希向量


def test_hash_vector_deterministic_across_instances():
    m1, m2 = MockProvider(dim=64), MockProvider(dim=64)
    assert np.array_equal(m1.embed(["同一文本"])[0], m2.embed(["同一文本"])[0])


def test_set_vector_dim_guard(mock):
    with pytest.raises(ValueError):
        mock.set_vector("t", np.ones(32, dtype="<f4"))


# ---------- Q4 硬要求①：目标余弦精确构造，误差 < 1e-5 ----------


@pytest.mark.parametrize("target", [0.85, 0.849, 0.6, 0.0, -0.3, 1.0, -1.0, 0.999999])
def test_construct_vector_precision(make_vector, target):
    u = np.random.default_rng(42).standard_normal(64)
    v = make_vector(u, target)
    un = u / np.linalg.norm(u)
    cos = float(np.dot(v.astype(np.float64), un) / np.linalg.norm(v))
    assert abs(cos - target) < 1e-5, f"目标 {target}，实际 {cos}"


def test_construct_vector_orthogonal_and_collinear(make_vector):
    u = np.random.default_rng(7).standard_normal(64)
    orth = make_vector(u, 0.0)
    assert abs(float(np.dot(orth.astype(np.float64), u / np.linalg.norm(u)))) < 1e-5
    same = make_vector(u, 1.0)
    assert np.allclose(same.astype(np.float64), u / np.linalg.norm(u), atol=1e-5)


def test_construct_vector_score_space(make_vector):
    # score 域 0.9 → R2 反换算 cos = 2×0.9−1 = 0.8（M11 打分域构造）
    u = np.random.default_rng(3).standard_normal(64)
    v = make_vector(u, 0.9, space="score")
    cos = float(np.dot(v.astype(np.float64), u / np.linalg.norm(u)) / np.linalg.norm(v))
    assert abs(cos - 0.8) < 1e-5


# ---------- Q4 硬要求②：space 标记禁入业务代码与持久化层 ----------


def test_space_marker_not_in_business_code():
    """静态检查：memserve/ 下不得出现 space 标记（参数/字符串字面量）。"""
    patterns = [re.compile(r"\bspace\s*="), re.compile(r"[\"']space[\"']")]
    violations = []
    for py in sorted((REPO_ROOT / "memserve").rglob("*.py")):
        for lineno, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
            if any(p.search(line) for p in patterns):
                violations.append(f"{py.relative_to(REPO_ROOT)}:{lineno}: {line.strip()}")
    assert not violations, "space 空间标记泄漏进业务代码（契约 §3.3）：\n" + "\n".join(violations)


def test_space_marker_not_in_persistence(gateway, mock, store, make_vector):
    """往返断言：score 域构造的向量经真实写入路径落 BLOB 后仅 float32 数值；meta 无 space 键。"""
    u = gateway.embed(["记忆文本"])[0]  # 首次 embed 已写 meta
    v = make_vector(u, 0.9, space="score")
    mock.set_vector("查询文本", v)
    gateway.embed(["查询文本"])
    mid = "0" * 26
    index = VectorIndex(store, expected_dim=64)
    index.upsert(mid, v)  # 真实 BLOB 写入路径
    blob = store.connection().execute(
        "SELECT embedding FROM memory_vectors WHERE memory_id = ?", (mid,)
    ).fetchone()["embedding"]
    assert len(blob) == 64 * 4  # 纯 float32 数值，无附加标记字节
    assert np.array_equal(np.frombuffer(blob, dtype="<f4"), v)
    keys = {r["meta_key"] for r in store.connection().execute("SELECT meta_key FROM schema_meta")}
    assert "space" not in keys
    assert keys <= {"embedding_provider", "embedding_model", "embedding_dim",
                    "vector_format", "fts_tokenizer", "rebuilt_at"}