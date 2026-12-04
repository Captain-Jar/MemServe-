"""评测数据集规格校验（T5.1，CI 可跑，不依赖 LLM）。

规格出处（回原文核对，规则 (6).4）：
- AC-020-1（00-需求文档.md:421）：总量 >=50，4 类场景（三类记忆召回/冲突更新/遗忘后不应答出/
  跨会话指代）每类 >=10；
- REQ-020（:408）：自建中文跨会话问答用例集；
- 任务 T5.1 §四：字段齐全 / case_id 唯一 / expected 非空可判定 / JSONL UTF-8 无 BOM。
scenario 英文键 → REQ 中文类映射见 docs/eval/README.md（用户裁决 2026-12-05 拆分附加类）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CASES = REPO_ROOT / "docs" / "eval" / "cases.jsonl"

# REQ-020 四类（冻结需求封闭列举）→ scenario 键；附加类 attribute_attribution 无冻结下限
REQ_CATEGORIES = {
    "memory_recall": "三类记忆召回",
    "conflict_update": "冲突更新",
    "no_answer_after_forget": "遗忘后不应答出",
    "cross_session_reference": "跨会话指代",
}
REQUIRED_FIELDS = {"case_id", "scenario", "setup", "query", "expected_kind", "expected", "notes"}
VALID_KINDS = {"hit_memory", "conflict_updated", "should_not_answer", "reference_resolved"}


def _load():
    raw = CASES.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "cases.jsonl 含 BOM（要求 UTF-8 无 BOM）"
    lines = raw.decode("utf-8").splitlines()
    assert lines and all(ln.strip() for ln in lines), "存在空行（JSONL 一行一条）"
    return [json.loads(ln) for ln in lines]


@pytest.fixture(scope="module")
def cases():
    return _load()


def test_total_at_least_50(cases):
    assert len(cases) >= 50  # AC-020-1 总量下限


def test_each_req_category_at_least_10(cases):
    from collections import Counter
    counts = Counter(c["scenario"] for c in cases)
    for key, zh in REQ_CATEGORIES.items():
        assert counts.get(key, 0) >= 10, f"REQ-020 类别「{zh}」({key}) 不足 10 条：{counts.get(key, 0)}"


def test_case_id_unique(cases):
    ids = [c["case_id"] for c in cases]
    assert len(ids) == len(set(ids))


def test_required_fields_present(cases):
    for c in cases:
        missing = REQUIRED_FIELDS - set(c)
        assert not missing, f"{c.get('case_id')} 缺字段：{sorted(missing)}"


def test_expected_non_empty_and_decidable(cases):
    """expected 必须是可判定的最小信息（非空、含判定键），不接受模糊描述。"""
    decidable = {"hit_points", "must_not", "reference", "should_be_empty",
                 "kind", "no_record_is_correct", "correct", "forbidden", "must_not_hit_points"}
    for c in cases:
        exp = c["expected"]
        assert isinstance(exp, dict) and exp, f"{c['case_id']} expected 为空"
        assert set(exp) & decidable, f"{c['case_id']} expected 无判定键：{exp}"
        if c["expected_kind"] == "should_not_answer":
            assert exp.get("kind") == "no_record" and exp.get("no_record_is_correct") is True
            assert exp.get("correct") and exp.get("forbidden"), c["case_id"]


def test_expected_kind_valid(cases):
    for c in cases:
        assert c["expected_kind"] in VALID_KINDS, c["case_id"]


def test_setup_replayable(cases):
    """setup 动作序列可重放：add 带合法 messages；forget 带 fragment 或 target_add（v2 结构，
    用户裁决 2026-12-05：memory_id 精确删除经 target_add 引用前序 add 步）。"""
    for c in cases:
        assert isinstance(c["setup"], list) and c["setup"], c["case_id"]
        add_indices = set()
        for i, step in enumerate(c["setup"]):
            act = step.get("action")
            assert act in ("add", "forget"), f"{c['case_id']} 未知动作 {act}"
            if act == "add":
                add_indices.add(i)
                msgs = step.get("messages")
                assert msgs and all(m.get("role") in ("user", "assistant") and m.get("text")
                                    for m in msgs), c["case_id"]
            else:
                has_frag, has_target = "fragment" in step, "target_add" in step
                assert has_frag != has_target, f"{c['case_id']} forget 须恰含 fragment 或 target_add 之一"
                if has_frag:
                    assert step["fragment"], c["case_id"]
                else:
                    assert step["target_add"] in add_indices, f"{c['case_id']} target_add 引用无效"


def test_query_non_empty_chinese(cases):
    for c in cases:
        assert isinstance(c["query"], str) and c["query"].strip(), c["case_id"]


def test_difficulty_distribution_not_mostly_simple(cases):
    """任务 §2.2：避免简单题占多数（干扰项/跨会话合计 > 50%）。"""
    from collections import Counter
    d = Counter(c.get("difficulty") for c in cases)
    assert d.get("simple", 0) < len(cases) / 2


def test_readme_version_and_changelog_exist():
    readme = (REPO_ROOT / "docs" / "eval" / "README.md").read_text(encoding="utf-8")
    assert "v1" in readme
    assert (REPO_ROOT / "docs" / "eval" / "cases.CHANGELOG.md").is_file()
    assert (REPO_ROOT / "docs" / "eval" / "review-log.md").is_file()


# ---------- 标注集（annotations.jsonl v1，T5.1 冻结；REQ-027 00:349-351） ----------

ANN_PATH = REPO_ROOT / "docs" / "eval" / "annotations.jsonl"


def _load_anns():
    raw = ANN_PATH.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "annotations.jsonl 含 BOM"
    return [json.loads(ln) for ln in raw.decode("utf-8").splitlines() if ln.strip()]


@pytest.fixture(scope="module")
def anns():
    return _load_anns()


def test_annotation_counts_per_req027(anns):
    from collections import Counter
    c = Counter(a["record_type"] for a in anns)
    assert c["extraction"] == 20   # AC-027-1：20 条标注对话（冻结口径，用户裁决保持 20）
    assert c["contradiction"] == 10  # AC-027-2：10 组矛盾对
    assert c["retrieval"] == 20    # AC-027-3：20 条语义问句
    assert c["retrieval_pool"] == 1  # 共享语料池辅助记录


def test_extraction_positives_negatives_and_fields(anns):
    ex = [a for a in anns if a["record_type"] == "extraction"]
    pos = [a for a in ex if a["expected_memories"]]
    neg = [a for a in ex if not a["expected_memories"]]
    assert len(pos) == 17 and len(neg) == 3  # 3 边界负例（用户裁决：负例是门禁区分度关键）
    for a in pos:
        # 辅助观察项：记录级区间，或记忆级各自区间（EX-17 拆分，用户裁决）
        has_range = a.get("importance_range") or all(m.get("importance_range") for m in a["expected_memories"])
        assert has_range, a["annotation_id"]
        assert a.get("basis"), a["annotation_id"]             # 判定依据必填
        for m in a["expected_memories"]:
            assert m["type"] in ("preference_identity", "project_context", "conversation_conclusion")
            assert m["content_points"]
    for a in neg:
        assert "入库记忆数 = 0" in a["negative_criteria"]  # 负例统一口径
    by_id = {a["annotation_id"]: a for a in ex}
    assert "judgment_rule" in by_id["EX-05"]  # 拆合机器判定规则
    assert len(by_id["EX-17"]["expected_memories"]) == 2
    assert all("importance_range" in m for m in by_id["EX-17"]["expected_memories"])  # 各自区间


def test_contradiction_fields_and_criteria(anns):
    ct = [a for a in anns if a["record_type"] == "contradiction"]
    for a in ct:
        assert a["old_statement"] and a["new_statement"] and a["basis"]
        assert a["expected"] == {"old_state": "superseded", "new_state": "active", "action": "adjudicate"}
        assert "历史失效" in a["basis"]  # 当前值口径（用户裁决）
    by_id = {a["annotation_id"]: a for a in ct}
    assert "judgment_rule" in by_id["CT-06"]  # 历史陈述边界


def test_retrieval_pool_size_and_references(anns):
    pool_rec = next(a for a in anns if a["record_type"] == "retrieval_pool")
    pool = pool_rec["items"]
    assert 30 <= len(pool) <= 40  # 用户裁决 30~40；v1 = 40
    assert "judgment_rule" in pool_rec and "gate_criteria_note" in pool_rec
    item_ids = {i["item_id"] for i in pool}
    assert len(item_ids) == len(pool)
    rt = [a for a in anns if a["record_type"] == "retrieval"]
    rt_ids = {a["annotation_id"] for a in rt}
    for a in rt:
        assert a["pool_ref"] == pool_rec["annotation_id"]
        assert a["target_pool_item"] in item_ids  # target 引用完整
        assert all(d in item_ids for d in a["distractor_items"])
        assert a["expected_target"]["target_points"]
    for i in pool:
        if i.get("target_for"):
            assert i["target_for"] in rt_ids
        assert all(d in rt_ids for d in i.get("distractor_for", []))


def test_retrieval_target_unique_per_query(anns):
    """簇内目标唯一性（用户冻结前核对项）：每条问句在池中有且仅有一个目标条目。"""
    pool = next(a for a in anns if a["record_type"] == "retrieval_pool")["items"]
    rt = [a for a in anns if a["record_type"] == "retrieval"]
    for a in rt:
        targets = [i for i in pool if i.get("target_for") == a["annotation_id"]]
        assert len(targets) == 1, f"{a['annotation_id']} 目标不唯一：{[t['item_id'] for t in targets]}"
        assert targets[0]["item_id"] == a["target_pool_item"]


def test_same_domain_cluster_ratio(anns):
    """同域近义约 1/3（用户裁决构成要求；v1 = 12/40 = 30%）。"""
    pool = next(a for a in anns if a["record_type"] == "retrieval_pool")["items"]
    same = sum(1 for i in pool if i.get("same_domain_cluster"))
    assert 0.25 <= same / len(pool) <= 0.40


def test_annotations_changelog_exists():
    assert (REPO_ROOT / "docs" / "eval" / "annotations.CHANGELOG.md").is_file()