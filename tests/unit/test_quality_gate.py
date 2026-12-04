"""T5.4 质量门禁离线测试：结构化判定逻辑 + 门禁汇总 + mock 服务管路（不调真实 LLM）。

判定口径出处：annotations.jsonl v1 冻结的 judgment_rule / negative_criteria；
阈值 00-需求文档.md:349-351（提取 0.70 / 裁决 0.80 / 召回 0.60）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from memserve.eval import quality_gate as qg

REPO_ROOT = Path(__file__).resolve().parents[2]

BASE_TOML = """
[llm]
base_url = "http://127.0.0.1:9/v1"
model = "mock-model"
api_key = "test-llm-key"
[embedding]
provider = "external"
base_url = "http://127.0.0.1:9/v1"
model = "mock-emb"
api_key = "test-emb-key"
dim = 4
[namespaces]
declared = ["default"]
[[keys]]
key = "test-admin-key"
role = "admin"
[[keys]]
key = "test-caller-key"
role = "caller"
namespace = "default"
[internal]
mock = true
[tokenizer]
name = "cl100k_base"
"""


# ---------- 要点覆盖（程序判定） ----------


def test_point_covered_containment_and_tokens():
    assert qg.point_covered("花生过敏", "用户对花生过敏，一点不能碰")
    assert qg.point_covered("Go 两年", "用户写了两年 Go，前端转后端")  # 词元顺序无关
    assert qg.point_covered("P99 200ms", "接口 P99 降到 200ms 以内")
    assert not qg.point_covered("凌晨两点全量", "每天凌晨2点全量")  # 数字改写拿不准 → 不硬判


def test_judge_extraction_negative_criteria():
    """负例：入库数=0 → correct；>0 → fail（不区分未提取与阈值过滤）。"""
    assert qg.judge_extraction([], [], negative=True)["verdict"] == "correct"
    assert qg.judge_extraction([], [{"type": "project_context", "content": "x"}],
                               negative=True)["verdict"] == "fail"


def test_judge_extraction_positive_split_or_merge():
    expected = [{"type": "preference_identity", "content_points": ["前端转后端", "Go 两年", "Rust 在学"]}]
    merged = [{"type": "preference_identity", "content": "用户前端转后端，Go 写了两年，Rust 还在学"}]
    split = [{"type": "preference_identity", "content": "前端转后端"},
             {"type": "preference_identity", "content": "Go 两年经验"},
             {"type": "preference_identity", "content": "Rust 在学"}]
    assert qg.judge_extraction(expected, merged, False)["verdict"] == "correct"
    assert qg.judge_extraction(expected, split, False)["verdict"] == "correct"
    partial = [{"type": "preference_identity", "content": "用户是后端工程师"}]
    assert qg.judge_extraction(expected, partial, False)["verdict"] == "uncertain"
    wrong_type = [{"type": "project_context", "content": "前端转后端 Go 两年 Rust 在学"}]
    assert qg.judge_extraction(expected, wrong_type, False)["verdict"] == "fail"
    assert qg.judge_extraction(expected, [], False)["verdict"] == "fail"


def test_judge_extraction_multi_type():
    expected = [{"type": "preference_identity", "content_points": ["女儿高考"]},
                {"type": "project_context", "content_points": ["演示下周五"]}]
    extracted = [{"type": "preference_identity", "content": "女儿高考在即，家里保持安静"},
                 {"type": "project_context", "content": "项目演示下周五上午"}]
    assert qg.judge_extraction(expected, extracted, False)["verdict"] == "correct"
    # 改写导致要点不连续（女儿下个月高考）→ 程序拿不准 → uncertain（人工确认桶）
    rephrased = [{"type": "preference_identity", "content": "女儿下个月高考"},
                 {"type": "project_context", "content": "项目演示下周五上午"}]
    assert qg.judge_extraction(expected, rephrased, False)["verdict"] == "uncertain"


# ---------- 门禁汇总 ----------


def test_gate_summary_thresholds_and_uncertain():
    recs = [{"verdict": v} for v in ["correct"] * 14 + ["fail"] * 4 + ["uncertain"] * 2]
    s = qg.gate_summary("extraction", recs, 0.70)
    assert s["numerator"] == 14 and s["denominator"] == 20
    assert s["rate"] == 0.7 and s["pass"] is True
    assert s["uncertain"] == 2 and s["uncertain_ratio"] == 0.1
    ret = {"hit_count": 12, "total": 20}
    s2 = qg.gate_summary("retrieval", ret, 0.60)
    assert s2["rate"] == 0.6 and s2["pass"] is True
    s3 = qg.gate_summary("retrieval", {"hit_count": 11, "total": 20}, 0.60)
    assert s3["pass"] is False


def test_thresholds_match_requirement():
    assert qg.THRESHOLDS == {"extraction": 0.70, "contradiction": 0.80, "retrieval": 0.60}


def test_historical_markers_ct06():
    assert any(k in "我曾对猫毛过敏" for k in qg.HISTORICAL_MARKERS)
    assert not any(k in "我对猫毛过敏" for k in qg.HISTORICAL_MARKERS)


# ---------- 冻结数据读取 ----------


def test_annotations_structure_loaded():
    anns = [json.loads(ln) for ln in
            (REPO_ROOT / "docs/eval/annotations.jsonl").read_text(encoding="utf-8").splitlines()]
    from collections import Counter
    c = Counter(a["record_type"] for a in anns)
    assert c == {"extraction": 20, "contradiction": 10, "retrieval_pool": 1, "retrieval": 20}
    pool = next(a for a in anns if a["record_type"] == "retrieval_pool")
    assert len(pool["items"]) == 40 and "judgment_rule" in pool
    rt = [a for a in anns if a["record_type"] == "retrieval"]
    assert all("target_pool_item" in a and "distractor_items" in a for a in rt)


# ---------- mock 服务管路（端到端离线，验证重放/读取/汇总结构） ----------


def test_e2e_offline_dry_run_plumbing(tmp_path):
    base = tmp_path / "base.toml"
    base.write_text(BASE_TOML, encoding="utf-8")
    report = qg.run_gates(base, tmp_path / "gate", dry_run=True, retrieval_groups=("C",))
    assert report["dry_run"] is True
    assert set(report["gates"]) == {"extraction", "contradiction", "retrieval_C"}
    ex = report["details"]["extraction"]
    assert len(ex) == 1 and ex[0]["annotation_id"] == "EX-01"
    assert ex[0]["verdict"] in ("correct", "fail", "uncertain")
    ct = report["details"]["contradiction"]
    assert len(ct) == 1 and ct[0]["annotation_id"] == "CT-01"
    ret = report["details"]["retrieval_C"]
    assert ret["total"] == 2 and ret["pool_size"] <= 6  # dry-run 池缩减
    assert (tmp_path / "gate" / "gate_report.json").is_file()