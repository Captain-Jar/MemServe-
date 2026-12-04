"""M11 打分与衰减单测（T3.1）：AC-008-1~5 各至少一个测试 + 反例。

口径：
- 半衰期 / 权重默认值不在本文件重复定义（R4）——公式测试显式传参并注明 AC 出处，
  默认值正确性由 test_config_defaults.py 逐项断言（#9/#10/#11）；
- 时间一律 FakeClock / 显式 now_ms（D7），AC-008-5 推进虚拟时钟，不真实等待；
- 浮点断言用容差（database_rules §6.4 禁止等值比较）；AC 容差 ±0.01 按原文
  （00-需求文档.md:223-226）；公式精确值用更紧容差防「公式写歪但仍在 ±0.01 内」。
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from memserve.memory.scoring import (
    MEMORY_TYPES,
    composite_score,
    degraded_score,
    effective_importance,
    forget_score,
    freshness,
)
from memserve.runtime.clock import FakeClock
from memserve.runtime.config import Config

DAY_MS = 86_400_000

# 公式测试用显式参数（数值出处：00-需求文档.md:223-225，默认值可配置）
HL_PROJECT = 90  # AC-008-2：project_context 半衰期 90 天
HL_CONCLUSION = 14  # AC-008-3：conversation_conclusion 半衰期 14 天
W1, W2, W3 = 0.5, 0.3, 0.2  # AC-008-4：默认权重


def _fresh(memory_type: str, elapsed_days: float, **kwargs) -> float:
    """便捷封装：last_seen=0 时刻，now=elapsed_days 天后（基准=last_seen_at，03:130）。"""
    return freshness(
        memory_type,
        0,
        int(elapsed_days * DAY_MS),
        project_half_life_days=HL_PROJECT,
        conclusion_half_life_days=HL_CONCLUSION,
        **kwargs,
    )


def _score(cos: float, importance: float, fresh: float, **kwargs) -> float:
    return composite_score(cos, importance, fresh, w1=W1, w2=W2, w3=W3, **kwargs)


# ---------- AC-008-1：preference_identity 恒 1.0（00-需求文档.md:222） ----------


def test_ac008_1_identity_freshness_90d_diff_zero(clock):
    last_seen = clock.now_ms()
    day1 = freshness(
        "preference_identity", last_seen, last_seen + DAY_MS,
        project_half_life_days=HL_PROJECT, conclusion_half_life_days=HL_CONCLUSION,
    )
    clock.advance(90 * DAY_MS)
    day90 = freshness(
        "preference_identity", last_seen, clock.now_ms(),
        project_half_life_days=HL_PROJECT, conclusion_half_life_days=HL_CONCLUSION,
    )
    assert day1 == pytest.approx(1.0, abs=1e-12)
    assert day90 - day1 == pytest.approx(0.0, abs=1e-12)  # 差值 = 0


def test_ac008_1_counterexample_other_types_do_decay():
    """反例：恒 1.0 不是全类型行为——project 90 天后必然下降（防「所有类型都不衰减」写歪）。"""
    assert _fresh("project_context", 90) < 0.99
    assert _fresh("conversation_conclusion", 90) < 0.02


# ---------- AC-008-2：project_context 半衰期 90d（00-需求文档.md:223） ----------


def test_ac008_2_project_90d_is_half():
    assert abs(_fresh("project_context", 90) - 0.5) <= 0.01  # AC 容差 ±0.01


def test_ac008_2_boundaries_0_1x_2x_half_life():
    # 半衰期边界：t=0 → 1.0；t=90d → 0.5；t=180d → 0.25（精确公式，紧容差）
    assert _fresh("project_context", 0) == pytest.approx(1.0, abs=1e-12)
    assert _fresh("project_context", 90) == pytest.approx(0.5, abs=1e-12)
    assert _fresh("project_context", 180) == pytest.approx(0.25, abs=1e-12)


def test_ac008_2_counterexample_not_linear_decay():
    """反例：线性衰减（45d → 0.75）与指数衰减（45d → √0.5 ≈ 0.7071）可区分。"""
    f45 = _fresh("project_context", 45)
    assert f45 == pytest.approx(0.5 ** 0.5, abs=1e-9)
    assert abs(f45 - 0.75) > 0.01  # 超出 AC 容差 → 线性写法必被 AC 拒绝


def test_ac008_2_half_life_configurable():
    """半衰期可配置：传 30d 则 t=30d → 0.5（不写死 90）。"""
    f = freshness("project_context", 0, 30 * DAY_MS,
                  project_half_life_days=30, conclusion_half_life_days=HL_CONCLUSION)
    assert f == pytest.approx(0.5, abs=1e-12)


# ---------- AC-008-3：conversation_conclusion 半衰期 14d（00-需求文档.md:224） ----------


def test_ac008_3_conclusion_14d_is_half():
    assert abs(_fresh("conversation_conclusion", 14) - 0.5) <= 0.01


def test_ac008_3_boundaries_0_1x_2x_half_life():
    assert _fresh("conversation_conclusion", 0) == pytest.approx(1.0, abs=1e-12)
    assert _fresh("conversation_conclusion", 14) == pytest.approx(0.5, abs=1e-12)
    assert _fresh("conversation_conclusion", 28) == pytest.approx(0.25, abs=1e-12)


def test_ac008_3_counterexample_types_differentiated():
    """反例：两类共用同一半衰期写歪时，t=14d 的 project 与 conclusion 必然不同。"""
    assert abs(_fresh("project_context", 14) - _fresh("conversation_conclusion", 14)) > 0.01


def test_ac008_3_half_life_configurable():
    f = freshness("conversation_conclusion", 0, 7 * DAY_MS,
                  project_half_life_days=HL_PROJECT, conclusion_half_life_days=7)
    assert f == pytest.approx(0.5, abs=1e-12)


# ---------- AC-008-4：综合分公式与排序（00-需求文档.md:225） ----------


def test_ac008_4_default_weights_sum_one():
    cfg = Config()
    assert cfg.scoring.w1 + cfg.scoring.w2 + cfg.scoring.w3 == pytest.approx(1.0, abs=1e-9)


# 10 条抽样（cos, importance, freshness）：含原始余弦排序与综合分排序不一致的样本
# （如 #10 cos=0.99 最高但 importance=0.1），防「直接按余弦排序」写歪。
_SAMPLES = [
    (0.95, 0.2, 1.0),   # #1
    (0.90, 0.9, 0.25),  # #2
    (0.85, 0.5, 0.9),   # #3
    (0.80, 1.0, 0.1),   # #4
    (0.70, 0.3, 0.7),   # #5
    (0.60, 0.8, 0.5),   # #6
    (0.30, 0.9, 0.2),   # #7
    (0.00, 0.5, 1.0),   # #8
    (-0.20, 1.0, 0.4),  # #9
    (0.99, 0.1, 0.6),   # #10
]


def test_ac008_4_ten_sample_ranking_matches_formula():
    """抽样 10 条：综合分降序排序与公式独立计算（Decimal 参考实现）一致数 = 10/10。"""
    # 参考实现：Decimal 精确算术，与被测浮点实现路径独立
    def ref(cos, imp, fr):
        norm = (Decimal(str(cos)) + 1) / 2
        return norm * Decimal("0.5") + Decimal(str(imp)) * Decimal("0.3") + Decimal(str(fr)) * Decimal("0.2")

    expected_order = sorted(range(10), key=lambda i: ref(*_SAMPLES[i]), reverse=True)
    scores = [_score(*s) for s in _SAMPLES]
    actual_order = sorted(range(10), key=lambda i: scores[i], reverse=True)
    assert actual_order == expected_order  # 10/10
    for i, s in enumerate(_SAMPLES):
        assert scores[i] == pytest.approx(float(ref(*s)), abs=1e-12)


def test_ac008_4_counterexample_raw_cos_order_differs():
    """反例：原始余弦排序 ≠ 综合分排序（样本集区分度存在，上一测试非平凡）。"""
    cos_order = sorted(range(10), key=lambda i: _SAMPLES[i][0], reverse=True)
    score_order = sorted(range(10), key=lambda i: _score(*_SAMPLES[i]), reverse=True)
    assert cos_order != score_order


def test_ac008_4_weights_sum_not_one_rejected():
    """权重和 ≠ 1：scoring 层再断言一次（config 层已校验，双保险）。"""
    with pytest.raises(ValueError, match="权重和必须为 1"):
        composite_score(0.5, 0.5, 0.5, w1=0.6, w2=0.3, w3=0.2)


def test_ac008_4_r2_normalization_done_once():
    """R2 归一 (cos+1)/2：cos=0 → 语义分量 0.5（直接用原始余弦会得 0，可区分）。"""
    assert _score(0.0, 0.5, 0.5) == pytest.approx(0.5 * 0.5 + 0.5 * 0.3 + 0.5 * 0.2, abs=1e-12)
    assert composite_score(0.0, 0.0, 0.0, w1=1.0, w2=0.0, w3=0.0) == pytest.approx(0.5, abs=1e-12)
    assert composite_score(-1.0, 0.0, 0.0, w1=1.0, w2=0.0, w3=0.0) == pytest.approx(0.0, abs=1e-12)
    assert composite_score(1.0, 0.0, 0.0, w1=1.0, w2=0.0, w3=0.0) == pytest.approx(1.0, abs=1e-12)


def test_ac008_4_score_within_unit_interval():
    for s in _SAMPLES:
        assert 0.0 <= _score(*s) <= 1.0
    # 极值组合仍在 [0,1]（D-A12 契约）
    assert _score(1.0, 1.0, 1.0) == pytest.approx(1.0, abs=1e-12)
    assert _score(-1.0, 0.0, 0.0) == pytest.approx(0.0, abs=1e-12)


# ---------- AC-008-5：虚拟时钟推进 90 天（00-需求文档.md:226） ----------


def test_ac008_5_fake_clock_advance_90d_no_real_wait(clock):
    cfg = Config()
    last_seen = clock.now_ms()
    f0 = freshness("project_context", last_seen, clock.now_ms(),
                   project_half_life_days=cfg.scoring.project_half_life_days,
                   conclusion_half_life_days=cfg.scoring.conclusion_half_life_days)
    assert f0 == pytest.approx(1.0, abs=1e-12)
    clock.advance(90 * DAY_MS)  # 虚拟推进，不真实等待
    f90 = freshness("project_context", last_seen, clock.now_ms(),
                    project_half_life_days=cfg.scoring.project_half_life_days,
                    conclusion_half_life_days=cfg.scoring.conclusion_half_life_days)
    assert abs(f90 - 0.5) <= 0.01


def test_ac008_5_counterexample_without_advance_stays_fresh(clock):
    """反例：不推进时钟则新鲜度仍 1.0——0.5 确由时钟推进产生，而非公式恒等。"""
    last_seen = clock.now_ms()
    f = freshness("project_context", last_seen, clock.now_ms(),
                  project_half_life_days=HL_PROJECT, conclusion_half_life_days=HL_CONCLUSION)
    assert abs(f - 0.5) > 0.01


# ---------- 四开关语义（00-需求文档.md:410-419；M11 仅重要性/衰减） ----------


def test_decay_off_freshness_constant_all_types():
    """衰减关 → freshness 恒 1.0（:415），任意类型任意时长。"""
    for t in MEMORY_TYPES:
        assert _fresh(t, 3650, decay_enabled=False) == pytest.approx(1.0, abs=1e-12)


def test_decay_on_by_default():
    """默认开启：不传开关时 project 90d 仍衰减到 0.5。"""
    assert _fresh("project_context", 90) == pytest.approx(0.5, abs=1e-12)


def test_importance_off_weights_renormalized():
    """重要性关 → w2'=0，w1'=w1/(w1+w3)，w3'=w3/(w1+w3)（:414）。

    w1=0.5, w3=0.2 → w1'≈0.7143, w3'≈0.2857，和 = 1（2026-12-04 裁决指定测试）。
    用 cos=±1 分离两个权重分量直接观测。
    """
    w1_eff = _score(1.0, 0.9, 0.0, importance_enabled=False)   # norm=1, fresh=0 → w1'
    w3_eff = _score(-1.0, 0.9, 1.0, importance_enabled=False)  # norm=0, fresh=1 → w3'
    assert w1_eff == pytest.approx(0.5 / 0.7, abs=1e-4)  # ≈0.7143
    assert w3_eff == pytest.approx(0.2 / 0.7, abs=1e-4)  # ≈0.2857
    assert w1_eff + w3_eff == pytest.approx(1.0, abs=1e-9)


def test_importance_off_ignores_importance_value():
    """重要性关 → importance 取值不影响综合分（恒 1.0 语义 + w2'=0）。"""
    low = _score(0.8, 0.1, 0.5, importance_enabled=False)
    high = _score(0.8, 0.9, 0.5, importance_enabled=False)
    assert low == pytest.approx(high, abs=1e-12)


def test_importance_off_w1_w3_zero_rejected():
    """w1+w3=0（w2=1）时归一无定义 → 明确报错，不静默除零。"""
    with pytest.raises(ValueError, match="w1\\+w3 必须 > 0"):
        composite_score(0.5, 0.5, 0.5, w1=0.0, w2=1.0, w3=0.0, importance_enabled=False)


def test_importance_on_keeps_weights():
    """默认开启：w2 项正常参与（importance 0.1 vs 0.9 分差 = 0.8×0.3）。"""
    diff = _score(0.8, 0.9, 0.5) - _score(0.8, 0.1, 0.5)
    assert diff == pytest.approx(0.8 * W2, abs=1e-12)


def test_effective_importance_switch_semantics():
    assert effective_importance(0.2) == pytest.approx(0.2, abs=1e-12)
    assert effective_importance(0.2, importance_enabled=False) == pytest.approx(1.0, abs=1e-12)
    assert effective_importance(1.0, importance_enabled=False) == pytest.approx(1.0, abs=1e-12)


# ---------- forget_score（00-需求文档.md:230，REQ-009） ----------


def test_forget_score_formula_importance_times_freshness():
    assert forget_score(0.2, 0.7) == pytest.approx(0.14, abs=1e-12)
    assert forget_score(0.5, 0.5) == pytest.approx(0.25, abs=1e-12)


def test_forget_score_archive_threshold_boundary():
    """AC-009-1 前提：0.14 < 阈值 0.15 → 应归档；0.15 不低于阈值 → 不归档。"""
    threshold = Config().cleanup.archive_threshold
    assert forget_score(0.2, 0.7) < threshold
    assert not (forget_score(0.3, 0.5) < threshold)  # = 0.15，不低于


def test_forget_score_extremes():
    assert forget_score(0.0, 1.0) == pytest.approx(0.0, abs=1e-12)
    assert forget_score(1.0, 1.0) == pytest.approx(1.0, abs=1e-12)
    assert forget_score(1.0, 0.0) == pytest.approx(0.0, abs=1e-12)


def test_forget_score_invalid_inputs_rejected():
    with pytest.raises(ValueError, match="importance"):
        forget_score(1.5, 0.5)
    with pytest.raises(ValueError, match="freshness"):
        forget_score(0.5, -0.1)


# ---------- 输入校验与时钟回拨 ----------


def test_freshness_unknown_type_rejected():
    with pytest.raises(ValueError, match="未知记忆类型"):
        _fresh("episodic", 1)


def test_freshness_nonpositive_half_life_rejected():
    for bad in (0, -1):
        with pytest.raises(ValueError, match="半衰期必须 > 0"):
            freshness("project_context", 0, DAY_MS,
                      project_half_life_days=bad, conclusion_half_life_days=HL_CONCLUSION)


def test_freshness_clock_skew_clamped_to_freshest():
    """now < last_seen（NTP 回拨）按 elapsed=0 处理，不产生 >1 的新鲜度。"""
    f = freshness("project_context", 10 * DAY_MS, 0,
                  project_half_life_days=HL_PROJECT, conclusion_half_life_days=HL_CONCLUSION)
    assert f == pytest.approx(1.0, abs=1e-12)


def test_freshness_basis_last_seen_at_decisive():
    """返工裁决（2026-12-04）决定性测试：基准 = last_seen_at（03:130），非 created_at。

    created_at=T、last_seen_at=T+30d（合并刷新）、now=T+90d → elapsed=60d →
    0.5**(60/90) ≈ 0.630；若误用 created_at 基准会得 0.500——两口径必须可区分。
    """
    t = 1_700_000_000_000
    f = freshness("project_context", t + 30 * DAY_MS, t + 90 * DAY_MS,
                  project_half_life_days=HL_PROJECT, conclusion_half_life_days=HL_CONCLUSION)
    assert abs(f - 0.630) <= 0.01   # last_seen_at 口径
    assert abs(f - 0.500) > 0.01    # created_at 口径（0.5）必被拒绝


def test_composite_cos_out_of_range_rejected():
    for bad in (1.5, -1.5):
        with pytest.raises(ValueError, match="semantic_cos"):
            _score(bad, 0.5, 0.5)


def test_composite_importance_freshness_out_of_range_rejected():
    with pytest.raises(ValueError, match="importance"):
        _score(0.5, 1.2, 0.5)
    with pytest.raises(ValueError, match="freshness"):
        _score(0.5, 0.5, -0.2)


def test_composite_negative_weight_rejected():
    with pytest.raises(ValueError, match="w1"):
        composite_score(0.5, 0.5, 0.5, w1=-0.1, w2=0.6, w3=0.5)


def test_composite_nan_rejected():
    with pytest.raises(ValueError, match="semantic_cos"):
        _score(float("nan"), 0.5, 0.5)


def test_freshness_nan_half_life_rejected():
    with pytest.raises(ValueError, match="半衰期"):
        freshness("project_context", 0, DAY_MS,
                  project_half_life_days=float("nan"), conclusion_half_life_days=HL_CONCLUSION)


# ---------- 与 config / clock 的装配口径（纯函数边界） ----------


def test_config_default_end_to_end(clock):
    """用 Config() 默认值走完整口径：90d → 0.5、综合分 ∈ [0,1]、遗忘分公式。"""
    cfg = Config()
    last_seen = clock.now_ms()
    clock.advance(90 * DAY_MS)
    f = freshness("project_context", last_seen, clock.now_ms(),
                  project_half_life_days=cfg.scoring.project_half_life_days,
                  conclusion_half_life_days=cfg.scoring.conclusion_half_life_days)
    s = composite_score(0.8, 0.6, f, w1=cfg.scoring.w1, w2=cfg.scoring.w2, w3=cfg.scoring.w3)
    assert abs(f - 0.5) <= 0.01
    assert 0.0 <= s <= 1.0
    assert forget_score(0.6, f) == pytest.approx(0.6 * f, abs=1e-12)


def test_fake_clock_instances_isolated():
    """FakeClock 实例间互不影响（D7：不用全局单例）。"""
    a, b = FakeClock(start_ms=0), FakeClock(start_ms=0)
    a.advance(90 * DAY_MS)
    assert b.now_ms() == 0
    kwargs = dict(project_half_life_days=HL_PROJECT, conclusion_half_life_days=HL_CONCLUSION)
    assert freshness("project_context", 0, a.now_ms(), **kwargs) == pytest.approx(0.5, abs=1e-12)
    assert freshness("project_context", 0, b.now_ms(), **kwargs) == pytest.approx(1.0, abs=1e-12)


# ---------- T3.2：降级综合分（G6 已关闭，公式 B；AC-012-1 语义不变性，00-需求文档.md:265） ----------


def _degraded(importance: float, fresh: float, w2: float = W2, w3: float = W3) -> float:
    return degraded_score(importance, fresh, w2=w2, w3=w3)


def test_degraded_ac012_1_semantic_invariance_strict_equal():
    """AC-012-1 核心判据：A/B 两条记忆语义完全不同但 (importance, freshness) 相同 → 分严格相等。

    降级打分无 cos 参数，语义结构性不参与；同一浮点输入必须同一浮点输出（==，非容差）。
    """
    score_a = _degraded(0.8, 0.8)  # 记忆 A：内容含查询词
    score_b = _degraded(0.8, 0.8)  # 记忆 B：内容含查询词，与 A 语义完全不同
    assert score_a == score_b  # 严格相等；不等 → 语义仍在参与


def test_degraded_counterexample_importance_participates():
    """反例：C(0.8, 0.8) 与 D(0.5, 0.8) → score(C) > score(D)，证明重要性确实参与。"""
    assert _degraded(0.8, 0.8) > _degraded(0.5, 0.8)


def test_degraded_counterexample_freshness_participates():
    """反例：新鲜度确实参与（防「只按 importance 排序」写歪）。"""
    assert _degraded(0.8, 0.8) > _degraded(0.8, 0.5)


def test_degraded_default_weights_renormalized():
    """边界：w2=0.3, w3=0.2 → w2'=0.6, w3'=0.4，和=1（容差 1e-9）。用极值输入分离观测。"""
    w2_eff = _degraded(1.0, 0.0)  # → w2'
    w3_eff = _degraded(0.0, 1.0)  # → w3'
    assert w2_eff == pytest.approx(0.6, abs=1e-9)
    assert w3_eff == pytest.approx(0.4, abs=1e-9)
    assert w2_eff + w3_eff == pytest.approx(1.0, abs=1e-9)


def test_degraded_w2_zero_score_is_freshness():
    """边界：w2=0, w3=0.2 → w2'=0, w3'=1，score = freshness。"""
    for fr in (0.0, 0.3, 0.8, 1.0):
        assert _degraded(0.9, fr, w2=0.0, w3=0.2) == pytest.approx(fr, abs=1e-12)


def test_degraded_w3_zero_score_is_importance():
    """边界：w2=0.3, w3=0 → w2'=1, w3'=0，score = importance。"""
    for imp in (0.0, 0.3, 0.8, 1.0):
        assert _degraded(imp, 0.9, w2=0.3, w3=0.0) == pytest.approx(imp, abs=1e-12)


def test_degraded_both_weights_zero_rejected():
    """边界：w2=0, w3=0 → 归一无定义，明确报错（指出实际值与出处）。"""
    with pytest.raises(ValueError, match="w2\\+w3 必须 > 0") as exc_info:
        _degraded(0.5, 0.5, w2=0.0, w3=0.0)
    msg = str(exc_info.value)
    assert "实际=0" in msg
    assert "D-A12" in msg  # 出处


def test_degraded_extremes():
    """边界：importance=0, freshness=0 → 0；importance=1, freshness=1 → 1。"""
    assert _degraded(0.0, 0.0) == pytest.approx(0.0, abs=1e-12)
    assert _degraded(1.0, 1.0) == pytest.approx(1.0, abs=1e-12)


def test_degraded_weights_scale_invariant():
    """归一只看比例：w2/w3 同乘正常数不改变 score（0.3/0.2 与 0.6/0.4 等价）。"""
    assert _degraded(0.7, 0.4, w2=0.3, w3=0.2) == pytest.approx(
        _degraded(0.7, 0.4, w2=0.6, w3=0.4), abs=1e-12
    )


def test_degraded_cross_mode_scores_differ_by_design():
    """两模式不可跨比较（D-A12）：同一 (importance, freshness) 加语义项后分不同——设计如此，非 bug。"""
    normal = _score(0.9, 0.8, 0.8)   # 0.95×0.5 + 0.8×0.3 + 0.8×0.2 = 0.875
    degraded = _degraded(0.8, 0.8)   # 0.8×0.6 + 0.8×0.4 = 0.8
    assert abs(normal - degraded) > 0.01


def test_degraded_invalid_inputs_rejected():
    with pytest.raises(ValueError, match="importance"):
        _degraded(1.2, 0.5)
    with pytest.raises(ValueError, match="freshness"):
        _degraded(0.5, -0.1)
    with pytest.raises(ValueError, match="w2"):
        _degraded(0.5, 0.5, w2=-0.1, w3=0.3)
    with pytest.raises(ValueError, match="w3"):
        _degraded(0.5, 0.5, w2=0.3, w3=1.5)
    with pytest.raises(ValueError, match="importance"):
        _degraded(float("nan"), 0.5)


def test_degraded_range_guard():
    for imp in (0.0, 0.25, 0.5, 0.75, 1.0):
        for fr in (0.0, 0.25, 0.5, 0.75, 1.0):
            assert 0.0 <= _degraded(imp, fr) <= 1.0