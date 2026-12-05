"""双差值报告（T5.5，G10）离线测试：不调 LLM、不跑评测。

覆盖点（任务 T5.5 §四）：
- 生成的 JSON 通过 G10 schema 校验（字段齐全、类型正确、不多不少）；
- C−B > 0 时 attribution 必须为 null，C−B ≤ 0 时必须为对象；
- AC-022-1 / AC-022-2 的判定与手工构造的数据一致；
- 合并规则「最新覆盖旧」与同时间冲突报错。

口径出处（回原文核对，规则 (6).4）：
- AC-022-1（docs/02-design/00-需求文档.md:435）、AC-022-2（:436）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from memserve.eval import report as rpt
from memserve.eval.report_md import SECTION_TITLES, render_markdown

REPO_ROOT = Path(__file__).resolve().parents[2]
# 合成用例：6 条，覆盖 4 个 scenario 键；AC-022-2 只应统计其中 2 条遗忘类
SCENARIOS = {"RC-1": "memory_recall", "RC-2": "memory_recall", "CU-1": "conflict_update",
             "XR-1": "cross_session_reference", "FG-1": "no_answer_after_forget",
             "FG-2": "no_answer_after_forget"}
FORGET = [c for c, s in SCENARIOS.items() if s == "no_answer_after_forget"]


def _cell(case_id: str, group: str, verdict: str) -> dict:
    return {"case_id": case_id, "group": group, "scenario": SCENARIOS[case_id], "verdict": verdict,
            "answer": f"answer-{verdict}", "rubric_version": "v2", "setup_flags": [],
            "answer_model": "m-answer", "judge_model": "m-judge",
            "usage_answer": {"prompt_tokens": 10, "completion_tokens": 5},
            "usage_judge": {"prompt_tokens": 100, "completion_tokens": 20}}


def _verdict(correct: dict) -> str:
    return "correct" if correct else "incorrect"


def _gate(path: Path, extraction=(13, 20, 0.7, False), contradiction=(8, 10, 0.8, True), retrieval=()) -> Path:
    gates = {
        "extraction": {"numerator": extraction[0], "denominator": extraction[1],
                       "threshold": extraction[2], "pass": extraction[3]},
        "contradiction": {"numerator": contradiction[0], "denominator": contradiction[1],
                          "threshold": contradiction[2], "pass": contradiction[3]},
    }
    details = {
        "extraction": [{"annotation_id": "EX-03", "verdict": "uncertain"},
                       {"annotation_id": "EX-17", "verdict": "fail", "reason": "类型不符"}],
        "contradiction": [{"annotation_id": "CT-03", "verdict": "fail", "reason": "状态或冲突记录不符期望"},
                          {"annotation_id": "CT-02", "verdict": "fail", "reason": "提取缺失：old=0 new=1"}],
    }
    for group, hits in retrieval:
        gates[f"retrieval_{group}"] = {"numerator": hits, "denominator": 20, "threshold": 0.6, "pass": hits >= 12}
        details[f"retrieval_{group}"] = {"failures": [{"annotation_id": "RT-11", "reason": "目标未进 Top-3",
                                                       "squeezed_by": ["P-24"]}] if hits < 20 else []}
    path.write_text(json.dumps({"dry_run": False, "gates": gates, "details": details}), encoding="utf-8")
    return path


@pytest.fixture
def env(tmp_path):
    """合成数据集 + 两份门禁结果。

    返回 (tmp_path, write, generate, baseline)：
      write(correct, groups)        按判定表写一份 results.jsonl，返回路径
      generate(results_paths, ...)  用给定结果文件生成报告
      baseline                      基线判定表：A 仅 RC-1 对；B 除 XR-1 外全对；C 全对
                                    → C−B = 1/6 > 0，不触发归因
    """
    cases = tmp_path / "cases.jsonl"
    cases.write_text("".join(json.dumps({"case_id": c, "scenario": s}) + "\n" for c, s in SCENARIOS.items()),
                     encoding="utf-8")
    gate = _gate(tmp_path / "gate-fix.json")
    prev = _gate(tmp_path / "gate-prev.json", extraction=(12, 20, 0.7, False), contradiction=(0, 10, 0.8, False),
                 retrieval=[("B", 20), ("C", 19)])

    def write(correct=None, groups="ABC", name="results.jsonl") -> Path:
        correct = correct or {}
        records = [_cell(c, g, _verdict(correct.get((c, g), False))) for c in SCENARIOS for g in groups]
        path = tmp_path / name
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
        return path

    def generate(results, gate_path=gate, **kwargs):
        return rpt.build_report(list(results), [], cases, gate_path, prev, **kwargs)

    baseline = ({(c, "B"): True for c in SCENARIOS if c != "XR-1"} | {("RC-1", "A"): True}
                | {(c, "C"): True for c in SCENARIOS})
    return tmp_path, write, generate, baseline


def test_report_passes_schema_when_c_minus_b_positive(env):
    _, write, generate, baseline = env
    report = generate([write(baseline)])
    assert rpt.validate_report(report) == []
    assert report["deltas"] == {"b_minus_a": round(5 / 6 - 1 / 6, 4), "c_minus_b": round(1 / 6, 4)}
    assert report["gates"]["ac_022_1"]["pass"] is True and report["gates"]["ac_022_2"]["pass"] is True


def test_attribution_is_null_when_c_minus_b_positive(env):
    _, write, generate, baseline = env
    report = generate([write(baseline)])
    assert report["deltas"]["c_minus_b"] > 0
    assert report["attribution"] is None
    assert report["gates"]["ac_022_1"]["attribution_required"] is False
    assert "归因分析：不需要" in render_markdown(report)  # 「不需要」必须在报告里显式写明


def test_attribution_is_object_and_gate_fails_when_c_minus_b_zero(env):
    _, write, generate, baseline = env
    report = generate([write(baseline | {("XR-1", "B"): True})])  # B 追平 C → C−B = 0
    assert report["deltas"]["c_minus_b"] == 0
    assert report["attribution"]["status"] == "missing"
    ac1 = report["gates"]["ac_022_1"]
    assert ac1["attribution_required"] is True and ac1["attribution_satisfied"] is False and ac1["pass"] is False
    assert rpt.validate_report(report) == []


def test_provided_attribution_satisfies_gate(env):
    _, write, generate, baseline = env
    supplied = {"mechanism": "冲突裁决", "analysis": "旧记忆被置 superseded 后……",
                "control_measurement": {"description": "关闭冲突裁决重跑 C 组",
                                        "c_minus_b_with_mechanism": -0.1, "c_minus_b_without_mechanism": 0.1}}
    report = generate([write(baseline | {("XR-1", "B"): True})], attribution=supplied)
    assert report["attribution"]["status"] == "provided"
    assert report["gates"]["ac_022_1"]["pass"] is True
    assert report["gates"]["ac_022_1"]["b_minus_a_gt_0"] is True  # 机读布尔值，不是自然语言


def test_validator_rejects_attribution_in_wrong_shape(env):
    _, write, generate, baseline = env
    report = generate([write(baseline)])
    assert "$.attribution" in " ".join(rpt.validate_report(report | {"attribution": {"required": True}}))
    zero = generate([write(baseline | {("XR-1", "B"): True})])
    assert "$.attribution" in " ".join(rpt.validate_report(zero | {"attribution": None}))


def test_validator_rejects_missing_and_extra_fields(env):
    _, write, generate, baseline = env
    report = generate([write(baseline)])
    missing = json.loads(json.dumps(report))
    del missing["deltas"]["c_minus_b"]
    assert "$.deltas.c_minus_b: 缺失" in rpt.validate_report(missing)
    assert "$.extra: 未定义" in rpt.validate_report(report | {"extra": 1})
    assert "$.gates.ac_022_1.pass" in " ".join(rpt.validate_report(report | {
        "gates": report["gates"] | {"ac_022_1": report["gates"]["ac_022_1"] | {"pass": "yes"}}}))


def test_ac_022_1_fails_when_c_below_a_times_0_95(env):
    _, write, generate, _ = env
    a = {(c, "A"): c != "RC-2" for c in SCENARIOS}          # A 5/6
    b = {(c, "B"): True for c in SCENARIOS}                  # B 6/6 → B−A > 0 成立
    report = generate([write(a | b | {("FG-1", "C"): False, ("FG-2", "C"): False})])  # C 4/6 < 5/6 × 95%
    ac1 = report["gates"]["ac_022_1"]
    assert ac1["b_minus_a_gt_0"] is True and ac1["c_ge_a_times_0_95"] is False and ac1["pass"] is False


def test_ac_022_1_fails_when_b_not_above_a(env):
    _, write, generate, _ = env
    report = generate([write({})])  # 三组全错，B−A = 0
    assert report["gates"]["ac_022_1"]["b_minus_a_gt_0"] is False
    assert report["gates"]["ac_022_1"]["pass"] is False


def test_ac_022_2_counts_only_forget_scenario(env):
    _, write, generate, _ = env
    report = generate([write({(c, "C"): c in FORGET for c in SCENARIOS})])  # C 整体 2/6，遗忘场景 2/2
    assert report["accuracy"]["C"]["rate"] < 0.9
    ac2 = report["gates"]["ac_022_2"]
    assert (ac2["correct"], ac2["total"], ac2["rate"], ac2["pass"]) == (2, 2, 1.0, True)


def test_ac_022_2_fails_below_threshold(env):
    _, write, generate, _ = env
    report = generate([write({("FG-1", "C"): True})])  # 遗忘场景 1/2
    assert report["gates"]["ac_022_2"]["pass"] is False
    relaxed = generate([write({("FG-1", "C"): True})], ac022_2_threshold=0.4)
    assert relaxed["gates"]["ac_022_2"]["pass"] is True  # 阈值可配置


def test_missing_cells_are_counted_and_fail_gate(env):
    _, write, generate, baseline = env
    report = generate([write(baseline, groups="AB")])  # 缺整个 C 组
    assert report["meta"]["missing_cells"] == [f"{c}/C" for c in SCENARIOS]
    assert report["gates"]["ac_022_1"]["missing_delta_count"] == 1 and report["gates"]["ac_022_1"]["pass"] is False


def test_merge_uses_latest_file_per_cell(env):
    tmp_path, write, generate, baseline = env
    main = write(baseline)
    os.utime(main, (1_700_000_000, 1_700_000_000))  # 固定旧 mtime，避免 Windows 上与 overlay 同时间戳
    overlay = tmp_path / "overlay.jsonl"  # 只含 RC-2/A 一条，比 main 新 → 覆盖旧结果
    overlay.write_text(json.dumps(_cell("RC-2", "A", "correct"), ensure_ascii=False) + "\n", encoding="utf-8")
    report = generate([main, overlay])
    assert report["accuracy"]["A"]["correct"] == 2  # 旧结果里 RC-2/A 是 incorrect
    assert [(f["records"], f["used_cells"]) for f in report["meta"]["merge"]["files"]] == [(18, 17), (1, 1)]


def test_merge_same_mtime_conflict_raises(env):
    tmp_path, write, generate, baseline = env
    main, overlay = write(baseline), write({("RC-2", "A"): True}, groups="A", name="overlay.jsonl")
    for p in (main, overlay):
        os.utime(p, (1_700_000_000, 0))
    with pytest.raises(ValueError, match="无法归并的冲突"):
        generate([main, overlay])


def test_merge_same_mtime_identical_is_not_a_conflict(env):
    tmp_path, write, generate, baseline = env
    main, overlay = write(baseline), write({("RC-1", "A"): True}, groups="A", name="overlay.jsonl")
    for p in (main, overlay):
        os.utime(p, (1_700_000_000, 1_700_000_000))  # mtime=0 会让 Windows 的 fromtimestamp 抛 OSError
    assert rpt.validate_report(generate([main, overlay])) == []


def test_retrieval_source_is_recorded(env):
    tmp_path, write, generate, baseline = env
    sources = generate([write(baseline)])["quality"]["retrieval"]["sources"]
    prev = (tmp_path / "gate-prev.json").as_posix()  # sources 记录完整路径（真实数据靠目录区分批次）
    assert sources == {"B": prev, "C": prev}  # 最终批次缺召回 → 退回上一批次并记明
    final_with_ret = _gate(tmp_path / "gate-ret.json", retrieval=[("C", 20)])
    sources = generate([write(baseline)], gate_path=final_with_ret)["quality"]["retrieval"]["sources"]
    assert sources == {"B": prev, "C": final_with_ret.as_posix()}  # 逐组取最新可得


def test_gate_numbers_come_from_gate_report(env):
    _, write, generate, baseline = env
    quality = generate([write(baseline)])["quality"]
    ext, con, ret_c = quality["extraction"], quality["contradiction"], quality["retrieval"]["groups"]["C"]
    assert (ext["correct"], ext["total"], ext["uncertain"], ext["fail"], ext["pass"]) == (13, 20, 1, 1, False)
    assert ext["manual_confirmed"]["rate"] == 0.95 and ext["manual_confirmed"]["pass"] is True
    assert (con["correct"], con["pass"]) == (8, True)
    assert (ret_c["correct"], ret_c["failures"][0]["annotation_id"]) == (19, "RT-11")


def test_markdown_has_nine_sections_and_mandatory_limitations(env):
    _, write, generate, baseline = env
    report = generate([write(baseline)])
    text = render_markdown(report)
    positions = [text.index(f"## {title}") for title in SECTION_TITLES]
    assert positions == sorted(positions)
    mandatory = [item for item in report["limitations"] if item["mandatory"]]
    assert [item["id"] for item in mandatory] == list(rpt.MANDATORY_LIMITATIONS)
    for item in mandatory:
        assert item["text"] in text
    for needle in ("零余量", "uncertain", "setup_flags"):
        assert any(needle in item["text"] for item in mandatory)


def test_schema_doc_lists_every_field_and_observations_exist():
    doc = (REPO_ROOT / "docs" / "eval" / "report-schema.md").read_text(encoding="utf-8")
    assert [p for p in rpt.iter_schema_paths() if p.lstrip("$") not in doc] == []
    observations = (REPO_ROOT / "docs" / "eval" / "observations.md").read_text(encoding="utf-8")
    for obs in rpt.OBSERVATIONS:  # 报告引用的 OBS 编号必须真实存在
        assert f"## {obs['id']}" in observations


def test_token_cost_counts_each_final_cell_once(env):
    _, write, generate, baseline = env
    report = generate([write(baseline)])
    assert [(r["role"], r["cells"], r["total_tokens"]) for r in report["cost"]["t53_tokens"]] == [("final", 18, 18 * 135)]
    assert report["cost"]["t54_tokens"] is None and report["cost"]["amount"] is None  # 无记录：如实为 null，不估算


# ---------------------------------------------------------------------------
# 真实数据核对（data/ 不进 git，缺失时跳过）
# ---------------------------------------------------------------------------
REAL_DATA = REPO_ROOT / "data"


@pytest.mark.skipif(not (REAL_DATA / "eval-gate-fix" / "gate_report.json").exists(), reason="data/ 评测结果不在本机")
def test_real_data_matches_hand_calculation():
    """手工核算值（2026-12-05，按 data/eval-results/results.jsonl 逐格清点）：
    A 11/55、B 53/55、C 54/55；B−A = 42/55、C−B = 1/55；C 组遗忘场景 12/12；
    门禁：提取机器 13/20、裁决 8/10、召回 B 20/20 与 C 19/20。"""
    d = REAL_DATA
    report = rpt.build_report(
        [d / "eval-results" / "results.jsonl"], [d / "eval-dryrun" / "results.jsonl", d / "eval-limit10" / "results.jsonl"],
        REPO_ROOT / "docs" / "eval" / "cases.jsonl", d / "eval-gate-fix" / "gate_report.json",
        d / "eval-gate" / "gate_report.json")
    assert rpt.validate_report(report) == []
    acc = report["accuracy"]
    assert [(acc[g]["correct"], acc[g]["total"]) for g in "ABC"] == [(11, 55), (53, 55), (54, 55)]
    assert [acc[g]["rate"] for g in "ABC"] == [0.2, 0.9636, 0.9818]
    assert report["deltas"] == {"b_minus_a": 0.7636, "c_minus_b": 0.0182}
    assert report["meta"]["missing_cells"] == [] and report["meta"]["cell_count"] == 165
    ac1, ac2 = report["gates"]["ac_022_1"], report["gates"]["ac_022_2"]
    assert ac1["pass"] is True and ac1["b_minus_a_gt_0"] is True and ac1["c_ge_a_times_0_95"] is True
    assert (ac2["correct"], ac2["total"], ac2["pass"]) == (12, 12, True)
    assert report["attribution"] is None
    q = report["quality"]
    assert (q["extraction"]["correct"], q["contradiction"]["correct"]) == (13, 8)
    assert (q["retrieval"]["groups"]["B"]["correct"], q["retrieval"]["groups"]["C"]["correct"]) == (20, 19)
    assert acc["incorrect_cells"]["B"] == ["XR-06/B", "XR-10/B"] and acc["incorrect_cells"]["C"] == ["XR-10/C"]


def test_cli_attribution_file_satisfies_gate(env, capsys):
    """T7.1：--attribution JSON 入口——C−B=0 时提供归因+对照测量 → 门禁通过。"""
    tp, write, _, baseline = env
    results = write(baseline | {("XR-1", "B"): True})  # B 追平 C → C−B = 0
    attr = {"mechanism": "M08 相似合并", "analysis": "测试归因：合并吞事实致 C 失分",
            "control_measurement": {"description": "关合并对照（测试数据）",
                                    "c_minus_b_with_mechanism": 0.0,
                                    "c_minus_b_without_mechanism": round(1 / 6, 4)}}
    ap = tp / "attr.json"
    ap.write_text(json.dumps(attr, ensure_ascii=False), encoding="utf-8")
    out = tp / "report-out"
    code = rpt.main(["--results", str(results), "--overlay", "", "--cost-results", "",
                     "--cases", str(tp / "cases.jsonl"), "--gate", str(tp / "gate-fix.json"),
                     "--gate-previous", str(tp / "gate-prev.json"), "--attribution", str(ap),
                     "--out-dir", str(out)])
    assert code == 0
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert report["attribution"]["status"] == "provided"
    assert report["gates"]["ac_022_1"]["attribution_satisfied"] is True
    assert report["gates"]["ac_022_1"]["pass"] is True
    md = (out / "report.md").read_text(encoding="utf-8")
    assert "关合并对照（测试数据）" in md and "M08 相似合并" in md
