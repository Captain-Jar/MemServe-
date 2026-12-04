"""T5.3 run_eval 离线测试（不调真实 LLM）：解析/提示词/矩阵/续跑/抽查/一致率/端到端链路。

端到端用 mock provider 服务（build_envs 生成）+ 注入假 LLM 客户端验证重放→回答→judge→落盘全链。
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

import pytest

from memserve.eval import build_envs as be
from memserve.eval import run_eval as re_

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


class FakeLLM:
    def __init__(self, reply, model="fake"):
        self.reply = reply
        self.model = model
        self.calls = 0

    def chat(self, messages):
        self.calls += 1
        return self.reply, {"prompt_tokens": 10, "completion_tokens": 5}


# ---------- judge 输出解析 ----------


def test_parse_verdict_plain_and_fenced():
    assert re_.parse_verdict('{"verdict":"correct","reason":"要点全含"}') == ("correct", "要点全含")
    assert re_.parse_verdict('```json\n{"verdict":"incorrect","reason":"缺要点"}\n```')[0] == "incorrect"
    assert re_.parse_verdict('前缀文本 {"verdict":"correct","reason":"r"} 后缀')[0] == "correct"


def test_parse_verdict_unparseable_is_undecidable():
    """无法解析 → undecidable 单列，不默认算对/错（rubric §2.3）。"""
    for bad in ("我不知道怎么判", '{"verdict":"maybe"}', '{"reason":"无 verdict"}', ""):
        assert re_.parse_verdict(bad)[0] == "undecidable"


# ---------- Agent 提示词（A 组无记忆概念） ----------


def test_agent_a_has_no_memory_concept():
    msgs = re_.agent_messages("A", "问题", None)
    assert "记忆" not in msgs[0]["content"]  # A 组系统提示无记忆概念（00:400）
    assert msgs[1]["content"] == "问题"


def test_agent_bc_includes_memories_and_empty_marker():
    msgs = re_.agent_messages("C", "问题", [{"content": "用户吃素"}])
    assert "用户吃素" in msgs[1]["content"] and "记忆" in msgs[0]["content"]
    empty = re_.agent_messages("B", "问题", [])
    assert "（空）" in empty[1]["content"]


def test_case_scope_derivation():
    assert re_.case_scope("RC-01") == ("u_rc_01", "a_eval")
    assert re_.case_scope("XR-15") == ("u_xr_15", "a_eval")


def test_limit_stratified_sampling():
    """--limit 分层（用户裁决）：4 content_match / 3 no_record（含边界负例）/ 2 CU / 1 reference。"""
    cases = [json.loads(ln) for ln in
             (REPO_ROOT / "docs/eval/cases.jsonl").read_text(encoding="utf-8").splitlines()]
    sel = re_.select_stratified(cases, 10)
    assert len(sel) == 10
    from collections import Counter
    kinds = Counter(c["expected_kind"] for c in sel)
    assert kinds["hit_memory"] == 4 and kinds["should_not_answer"] == 3
    assert kinds["conflict_updated"] == 2 and kinds["reference_resolved"] == 1
    fg = [c for c in sel if c["expected_kind"] == "should_not_answer"]
    assert any(sum(1 for s in c["setup"] if s["action"] == "add") >= 2 for c in fg)  # ≥1 边界负例（相似保留项）
    assert [c["case_id"] for c in re_.select_stratified(cases, 10)] == [c["case_id"] for c in sel]  # 可复现


# ---------- 矩阵汇总 / 续跑 ----------


def _rec(g, cid, verdict):
    return {"group": g, "case_id": cid, "verdict": verdict, "scenario": "x",
            "usage_answer": {"prompt_tokens": 1, "completion_tokens": 1},
            "usage_judge": {"prompt_tokens": 1, "completion_tokens": 1}}


def test_summarize_completeness_accuracy_diffs():
    cases = [{"case_id": f"C{i}"} for i in range(4)]
    done = {}
    for i in range(4):
        done[("A", f"C{i}")] = _rec("A", f"C{i}", "correct" if i < 1 else "incorrect")
        done[("B", f"C{i}")] = _rec("B", f"C{i}", "correct" if i < 2 else "incorrect")
        done[("C", f"C{i}")] = _rec("C", f"C{i}", "correct" if i < 3 else "undecidable")
    s = re_.summarize(done, cases, ("A", "B", "C"))
    assert s["completeness"] == 1.0 and s["actual_cells"] == 12
    assert s["per_group"]["A"]["accuracy"] == 0.25
    assert s["per_group"]["C"]["accuracy"] == 1.0  # undecidable 不计分母（3 判定格 3 对）
    assert s["per_group"]["C"]["undecidable"] == 1
    assert s["diffs"]["B_minus_A"] == 0.25 and s["diffs"]["C_minus_B"] == 0.5


def test_resume_skips_done_cells(tmp_path):
    p = tmp_path / "results.jsonl"
    re_.append_result(p, _rec("A", "C0", "correct"))
    re_.append_result(p, _rec("B", "C0", "incorrect"))
    done = re_.load_results(p)
    assert set(done) == {("A", "C0"), ("B", "C0")}


def test_assert_same_answering_model(tmp_path):
    toml = tmp_path / "g.toml"
    toml.write_text(BASE_TOML, encoding="utf-8")
    manifest = {"answering_model": {"model": "mock-model", "same_for_all_groups": True},
                "groups": {"B": {"config_path": str(toml)}, "C": {"config_path": str(toml)}}}
    re_.assert_same_answering_model(manifest)  # 一致 → 通过
    manifest["answering_model"]["model"] = "other-model"
    with pytest.raises(AssertionError):
        re_.assert_same_answering_model(manifest)
    manifest["answering_model"] = {"model": "mock-model", "same_for_all_groups": False}
    with pytest.raises(AssertionError):
        re_.assert_same_answering_model(manifest)


# ---------- 抽查与一致率 ----------


def _fake_results(tmp_path, cases):
    p = tmp_path / "results.jsonl"
    for c in cases:
        for g in ("A", "B", "C"):
            r = _rec(g, c["case_id"], "correct")
            r.update({"query": c["query"], "answer": "回答全文", "reason": "要点全含"})
            re_.append_result(p, r)
    return p


def test_spotcheck_sampling_and_format(tmp_path):
    cases = [json.loads(ln) for ln in
             (REPO_ROOT / "docs/eval/cases.jsonl").read_text(encoding="utf-8").splitlines()]
    results = _fake_results(tmp_path, cases)
    md = tmp_path / "spotcheck.md"
    n = re_.make_spotcheck(results, REPO_ROOT / "docs/eval/cases.jsonl", md)
    assert n >= 6  # ≥10% × 55
    text = md.read_text(encoding="utf-8")
    assert "[ ] 对  [ ] 错" in text
    scenarios = {c["scenario"] for c in cases}
    picked_ids = set(re.findall(r"case_id: (\S+)", text))
    picked_scenarios = {c["scenario"] for c in cases if c["case_id"] in picked_ids}
    assert picked_scenarios == scenarios  # 分层覆盖全部场景
    md2 = tmp_path / "spotcheck2.md"
    re_.make_spotcheck(results, REPO_ROOT / "docs/eval/cases.jsonl", md2)
    assert md2.read_text(encoding="utf-8") == text  # 固定种子可复现


def test_agreement_and_calibration_flag(tmp_path):
    """语义：人工「对」= 确认 judge 判定（无论 verdict 值）；「错」= 否决 judge。"""
    md = tmp_path / "spotcheck.md"
    results = tmp_path / "results.jsonl"
    re_.append_result(results, _rec("C", "RC-01", "correct"))
    re_.append_result(results, _rec("C", "RC-02", "incorrect"))
    # 两格都确认 judge（含 incorrect 判定被确认）→ 一致率 100%
    md.write_text(
        "## [1/2] case_id: RC-01    group: C\n- 人工    : [x] 对  [ ] 错\n"
        "## [2/2] case_id: RC-02    group: C\n- 人工    : [x] 对  [ ] 错\n",
        encoding="utf-8")
    r = re_.compute_agreement(md, results)
    assert r["checked"] == 2 and r["agreements"] == 2
    assert r["agreement_rate"] == 1.0 and r["calibration_required"] is False
    # 一格否决 judge → 50% → 须校准
    md.write_text("## [1/2] case_id: RC-01    group: C\n- 人工    : [x] 对  [ ] 错\n"
                  "## [2/2] case_id: RC-02    group: C\n- 人工    : [ ] 对  [x] 错\n",
                  encoding="utf-8")
    r2 = re_.compute_agreement(md, results)
    assert r2["agreement_rate"] == 0.5 and r2["calibration_required"] is True
    assert r2["disagreements"][0]["case_id"] == "RC-02"


# ---------- 端到端离线链路（mock 服务 + 假 LLM） ----------


def test_e2e_offline_dry_chain(tmp_path):
    base = tmp_path / "base.toml"
    base.write_text(BASE_TOML, encoding="utf-8")
    envs = tmp_path / "envs"
    manifest = be.build_envs(base, envs, launch=False)
    manifest_path = envs / "manifest.json"
    answer = FakeLLM("我是左撇子，推荐鼠标要注意左手使用。", model="mock-model")
    judge = FakeLLM('{"verdict":"correct","reason":"要点全含"}', model="fake-judge")
    out = tmp_path / "results"
    summary = re_.run_matrix(manifest_path, REPO_ROOT / "docs/eval/cases.jsonl", out,
                             limit=1, answer_llm=answer, judge_llm=judge)
    assert summary["completeness"] == 1.0 and summary["actual_cells"] == 3  # 1 用例 × 3 组
    done = re_.load_results(out / "results.jsonl")
    assert {k[0] for k in done} == {"A", "B", "C"}
    assert all(r["verdict"] == "correct" for r in done.values())
    cid = next(iter(done))[1]  # 分层抽样的实际选中用例
    assert done[("B", cid)]["memories_count"] >= 1  # mock 提取入库 → 检索到记忆
    assert done[("A", cid)]["memories_count"] is None  # A 组无记忆
    # 续跑：再跑一次不产生新调用
    calls_before = answer.calls
    re_.run_matrix(manifest_path, REPO_ROOT / "docs/eval/cases.jsonl", out,
                   limit=1, answer_llm=answer, judge_llm=judge)
    assert answer.calls == calls_before


def test_e2e_offline_fg_target_add(tmp_path):
    """v2 结构离线链路：FG-04（target_add=0）经 mock 提取 → source_task_id 定位 →
    MCP forget(memory_id) 断言 deleted → 检索 0 条。"""
    base = tmp_path / "base.toml"
    base.write_text(BASE_TOML, encoding="utf-8")
    envs = tmp_path / "envs"
    be.build_envs(base, envs, launch=False)
    answer = FakeLLM("无记录。", model="mock-model")
    judge = FakeLLM('{"verdict":"correct","reason":"无记录语义且零泄露"}', model="fake-judge")
    out = tmp_path / "results"
    summary = re_.run_matrix(envs / "manifest.json", REPO_ROOT / "docs/eval/cases.jsonl", out,
                             groups=("B", "C"), only=["FG-04"],
                             answer_llm=answer, judge_llm=judge)
    assert summary["completeness"] == 1.0 and summary["actual_cells"] == 2
    done = re_.load_results(out / "results.jsonl")
    for r in done.values():
        assert r["setup_flags"] == [], r["setup_flags"]  # 定位+删除成功（deleted 断言在 harness 内）
        assert r["memories_count"] == 0                  # 删除后检索为空


def test_run_eval_dependency_edge_static():
    src = (REPO_ROOT / "memserve/eval/run_eval.py").read_text(encoding="utf-8")
    allowed = {"httpx", "httpx2", "mcp", "memserve.runtime.config", "memserve.adapters.sdk",
               "memserve.eval.build_envs"} | sys.stdlib_module_names
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in allowed, alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert mod.split(".")[0] in allowed or mod in allowed, mod
    for forbidden in ("memserve.memory", "memserve.retrieval", "memserve.ingest",
                      "memserve.llm", "memserve.runtime.bootstrap", "memserve.runtime.store"):
        assert forbidden not in src


def test_judge_prompt_synced_with_rubric():
    rubric = (REPO_ROOT / "docs/eval/judge-rubric.md").read_text(encoding="utf-8")
    for key_line in ("全含制，无部分分", "以否定/对比方式提及", "undecidable"):
        assert key_line in rubric
    assert "全含制" in re_.JUDGE_PROMPT and "否定/对比" in re_.JUDGE_PROMPT