"""M11 打分与衰减（T3.1，REQ-008/009 / 01-功能模块梳理.md:133-135）。

全部打分公式的单一实现，**纯函数模块**：
- 不依赖 store / 线程 / 网络；不内部取时——now_ms 由调用方经 Clock 实例传入（D7）；
- 半衰期 / 权重由调用方从 cfg.scoring 传入，本模块不复制默认值（R4：单一真相源）；
- R2 归一 (cos+1)/2 仅在 composite_score 做一次（03-数据库设计.md:324、04-API接口设计.md:47,330）；
  M07 路由阈值直接比原始余弦（vectors.py:20-25 契约），不经本模块归一。
  已知后果（R2）：归一后 score 分布集中在 0.8~0.975，区分度被压缩，不是 bug；
  改映射属契约变更，须走变更流程（01:135）。

评测四开关（00-需求文档.md:410-419 语义、:422 AC-020-2；配置键 [internal]，T3.1 裁决 2026-12-04）：
- importance_enabled=False → importance 恒 1.0（effective_importance），综合分 w2 置 0、
  w1/w3 按比例归一到 1（原文 :414）；
- decay_enabled=False → freshness 恒 1.0（原文 :415）；
- conflict_enabled / forget_enabled 的语义**不在 M11**：冲突关由 M07 消费（禁用裁决，
  T7.1 已接线 router._try_route ①）、遗忘关由 M14 消费（禁用低分归档与保留期清理），
  本模块不读这两个键（01:181）。
开关只影响打分/过滤行为，不得影响落库内容（T3.1 任务约束）。

降级综合分（T3.2，G6 已关闭 2026-12-04，公式 B 经用户裁决落档）：
  degraded_score = importance × w2' + freshness × w3'，w2'=w2/(w2+w3)，w3'=w3/(w2+w3)
  （默认 0.3/0.2 → 0.6/0.4）。语义完全不参与（AC-012-1 语义不变性，00-需求文档.md:265）；
  关键词是召回门禁（M17/M12 职责），不参与加权。两模式 score 不可跨比较（04 D-A12）。
"""

from __future__ import annotations

import math

# 记忆类型枚举。出处：runtime/migrations.py:44-47（memories.type CHECK），
# 与 ingest/extract.py:31 MEMORY_TYPES 同口径；schema 变更时同步排查（规则 (6).4）。
MEMORY_TYPES = ("preference_identity", "project_context", "conversation_conclusion")

_MS_PER_DAY = 86_400_000  # 天 → 毫秒（03 §2 时间戳口径：Unix 毫秒 UTC）


def _check_range(value: float, name: str, lo: float, hi: float) -> None:
    """值域校验（NaN 的比较恒 False，一并拒绝）；报错指出 项/期望/实际。"""
    if not (lo <= value <= hi):
        raise ValueError(f"{name} 必须 ∈ [{lo}, {hi}]，实际={value!r}")


def _renormalize_pair(w_a: float, w_b: float, *, label: str, source: str) -> tuple[float, float]:
    """两权重按比例归一到和=1（T3.2：composite 重要性关分支与 degraded_score 共用，防两套实现漂移）。

    各权重 ∈ [0,1] 由调用方先校验；和 <= 0 时归一无定义 → 明确报错（指出实际值与出处）。
    """
    total = w_a + w_b
    if total <= 0:
        raise ValueError(
            f"{label} 必须 > 0 才能按比例归一（{source}）：期望两权重之和>0，"
            f"实际={total}（两权重={w_a}, {w_b}）"
        )
    return w_a / total, w_b / total


def freshness(
    memory_type: str,
    last_seen_at_ms: int,
    now_ms: int,
    *,
    project_half_life_days: float,
    conclusion_half_life_days: float,
    decay_enabled: bool = True,
) -> float:
    """按 type 差异化新鲜度 ∈ [0,1]（00-需求文档.md:218,222-224）。

    **时间基准 = last_seen_at**（T3.3 返工裁决 2026-12-04；T3.1 任务文件 created_at 系笔误）：
    - 03-数据库设计.md:130：last_seen_at 为「M11 新鲜度输入（AC-008-*）」；
    - 01-功能模块梳理.md:137：「新鲜度（type, last_seen_at → [0,1]）」；
    - 00-需求文档.md:68：created_at / last_seen_at = 创建时间 / 最近命中或合并刷新时间；
    - D-5 裁决（03:489）：last_seen_at **仅合并（M08）刷新，search 命中不写**——
      合并刷新 → 衰减重置是设计意图（反复合并 = 仍在被确认，不因创建早而被归档），
      且读路径不写，不存在「搜索一次就重置衰减」。

    - preference_identity：恒 1.0，不随时间衰减（AC-008-1，只被裁决替换）；
    - project_context / conversation_conclusion：标准指数衰减 0.5 ** (elapsed / half_life)
      （AC-008-2/3：默认半衰期 90d / 14d，可配置，由调用方传 cfg.scoring 值）；
    - decay_enabled=False（评测 B 组）：一律恒 1.0（00-需求文档.md:415）。

    now_ms 由调用方经 Clock.now_ms() 传入（D7），本函数不取时。
    now_ms < last_seen_at_ms（系统时钟回拨，如 NTP 校正）按 elapsed=0 处理，视为最新。
    """
    if memory_type not in MEMORY_TYPES:
        raise ValueError(f"未知记忆类型：期望 ∈ {MEMORY_TYPES}，实际={memory_type!r}")
    if not decay_enabled:
        return 1.0
    if memory_type == "preference_identity":
        return 1.0
    half_life = (
        project_half_life_days
        if memory_type == "project_context"
        else conclusion_half_life_days
    )
    if not (half_life > 0):  # NaN 一并拒绝
        raise ValueError(f"半衰期必须 > 0 天，实际={half_life!r}")
    elapsed_days = max(0, now_ms - last_seen_at_ms) / _MS_PER_DAY
    return 0.5 ** (elapsed_days / half_life)


def effective_importance(importance: float, *, importance_enabled: bool = True) -> float:
    """重要性开关的「恒 1.0」语义（00-需求文档.md:414）的单一实现。

    关闭时 importance 按 1.0 参与打分/过滤（综合分中经 w2=0 归一实现，见 composite_score；
    forget_score / get_core 入选等消费点由 M14/M12 调用本函数取有效值）。
    只改打分口径，不改落库 importance（T3.1 任务约束）。
    """
    _check_range(importance, "importance", 0.0, 1.0)
    return importance if importance_enabled else 1.0


def composite_score(
    semantic_cos: float,
    importance: float,
    freshness: float,
    *,
    w1: float,
    w2: float,
    w3: float,
    importance_enabled: bool = True,
) -> float:
    """检索综合分 ∈ [0,1]（00-需求文档.md:218,225，AC-008-4）。

    score = semantic_norm × w1 + importance × w2 + freshness × w3，
    semantic_norm = (semantic_cos + 1) / 2 —— R2 归一仅在此做一次（03:324）。

    - semantic_cos 为 M17 向量原语返回的**原始余弦** ∈ [-1,1]（vectors.py:20）；
    - 权重和必须 = 1（config 层已校验，此处再断言一次，容差同 config.py:154 的 1e-9）；
    - importance_enabled=False（评测 B 组）：w2'=0，w1'=w1/(w1+w3)，w3'=w3/(w1+w3)
      （00-需求文档.md:414）；w1+w3=0 时归一无定义，明确报错。
    """
    _check_range(semantic_cos, "semantic_cos（原始余弦）", -1.0, 1.0)
    _check_range(importance, "importance", 0.0, 1.0)
    _check_range(freshness, "freshness", 0.0, 1.0)
    for name, w in (("w1", w1), ("w2", w2), ("w3", w3)):
        _check_range(w, name, 0.0, 1.0)
    total = w1 + w2 + w3
    if not math.isclose(total, 1.0, abs_tol=1e-9):
        raise ValueError(
            f"检索权重和必须为 1（AC-008-4）：期望 w1+w2+w3=1，实际={total}"
            f"（w1={w1}, w2={w2}, w3={w3}）"
        )
    if not importance_enabled:
        # 与 degraded_score 共用归一 helper（T3.2）；报错文案与 T3.1 冻结行为一致
        w1, w3 = _renormalize_pair(w1, w3, label="重要性开关关闭时 w1+w3", source="00-需求文档.md:414")
        w2 = 0.0
    semantic_norm = (semantic_cos + 1.0) / 2.0
    score = semantic_norm * w1 + importance * w2 + freshness * w3
    # 浮点守卫：输入均已校验、权重和=1，数学上 ∈ [0,1]；夹逼仅防浮点尾差越界（D-A12 契约）
    return min(1.0, max(0.0, score))


def forget_score(importance: float, freshness: float) -> float:
    """遗忘判定分 = importance × 新鲜度（00-需求文档.md:230，REQ-009）。

    M14 低分归档判定用：低于 cfg.cleanup.archive_threshold（默认 0.15，00:232,473）转 archived；
    preference_identity 不走低分归档路径（00:230,236）——豁免判定在 M14，不在本函数。
    importance 应传有效值（重要性开关关闭时经 effective_importance 取 1.0）。
    """
    _check_range(importance, "importance", 0.0, 1.0)
    _check_range(freshness, "freshness", 0.0, 1.0)
    return importance * freshness


def degraded_score(importance: float, freshness: float, *, w2: float, w3: float) -> float:
    """降级模式综合分 ∈ [0,1]（T3.2，G6 已关闭 2026-12-04，公式 B 经用户裁决落档）。

    score = importance × w2' + freshness × w3'，w2'=w2/(w2+w3)，w3'=w3/(w2+w3)
    （默认 w2=0.3, w3=0.2 → w2'=0.6, w3'=0.4，和=1）。

    - **语义完全不参与**（AC-012-1 语义不变性，00-需求文档.md:265）：无 cos 参数，
      同一 (importance, freshness) 必得同一分；关键词是召回门禁（M17/M12），不参与加权；
    - 与正常模式 composite_score 的分量构成不同，**两模式 score 不可跨比较**（04 D-A12）；
    - freshness 由调用方经 freshness() 算好传入（纯函数，不取时）；
      importance 应传有效值（重要性开关关闭时经 effective_importance 取 1.0，M12 接入时处理）；
    - 归一与 composite_score 重要性关分支共用 _renormalize_pair（防两套实现漂移）；
      w2+w3 <= 0 归一无定义 → 明确报错。
    """
    _check_range(importance, "importance", 0.0, 1.0)
    _check_range(freshness, "freshness", 0.0, 1.0)
    _check_range(w2, "w2", 0.0, 1.0)
    _check_range(w3, "w3", 0.0, 1.0)
    w2n, w3n = _renormalize_pair(
        w2, w3, label="降级打分 w2+w3", source="04-API接口设计.md D-A12，G6 已关闭 T3.2"
    )
    score = importance * w2n + freshness * w3n
    # 浮点守卫：与 composite_score 一致，夹逼仅防浮点尾差越界（D-A12 契约 [0,1]）
    return min(1.0, max(0.0, score))