"""T7.1 rejudge 工具测试（离线：假 judge 注入，不调真实 LLM）。

覆盖：选择过滤（组 × 旧 rubric）/ 回答与 usage_answer 不变 / prev_verdict_v2 与
usage_judge_prev 审计 / 断点续跑 / undecidable 单列不吞 / flips 如实记录。
"""

from __future__ import annotations

import json

import pytest

from memserve.eval import rejudge as rj
from memserve.eval.run_eval import RUBRIC_VERSION


class FakeJudge:
    model = "fake-judge"

    def __init__(self, verdict="correct", content=None):
        self.calls = []
        self._content = content if content is not None else json.dumps(
            {"verdict": verdict, "reason": "要点全覆盖"}, ensure_ascii=False)

    def chat(self, messages):
        self.calls.append(messages)
        return self._content, {"prompt_tokens": 10, "completion_tokens": 5}


def _rec(group, case_id, verdict, rubric):
    return {"group": group, "case_id": case_id, "query": f"q-{case_id}",
            "answer": f"{group} 的回答原文", "verdict": verdict, "reason": "旧判依据",
            "rubric_version": rubric, "setup_flags": [],
            "usage_answer": {"prompt_tokens": 100, "completion_tokens": 20},
            "usage_judge": {"prompt_tokens": 50, "completion_tokens": 8}}


@pytest.fixture
def env(tmp_path):
    cases = [{"case_id": cid, "query": f"q-{cid}", "expected": {"hit_points": ["x"]},
              "expected_kind": "hit_memory", "scenario": "memory_recall"}
             for cid in ("RC-01", "CU-01")]
    cp = tmp_path / "cases.jsonl"
    cp.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cases), encoding="utf-8")
    recs = [_rec("A", "RC-01", "incorrect", "v2"),
            _rec("C", "CU-01", "correct", "v2"),
            _rec("B", "RC-01", "correct", "v3")]
    rp = tmp_path / "results.jsonl"
    rp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs), encoding="utf-8")
    return rp, cp, tmp_path / "out"


def test_rejudge_updates_verdict_keeps_answer_and_audit(env):
    rp, cp, out = env
    judge = FakeJudge("correct")
    s = rj.rejudge(rp, cp, out, judge=judge)
    assert s["selected"] == 2 and s["rejudged"] == 2  # B 组 v3 格不被选中
    assert len(judge.calls) == 2
    merged = rj.load_results(out / "results.jsonl")
    a = merged[("A", "RC-01")]
    assert a["answer"] == "A 的回答原文"                      # 回答不重跑
    assert a["usage_answer"] == {"prompt_tokens": 100, "completion_tokens": 20}
    assert a["verdict"] == "correct" and a["prev_verdict_v2"] == "incorrect"
    assert a["rubric_version"] == RUBRIC_VERSION
    assert a["usage_judge_prev"] == {"prompt_tokens": 50, "completion_tokens": 8}  # 旧调用留痕
    assert a["usage_judge"] == {"prompt_tokens": 10, "completion_tokens": 5}
    assert s["flips"] == [{"case_id": "RC-01", "group": "A", "old": "incorrect", "new": "correct"}]
    assert s["undecidable"] == []


def test_rejudge_resume_skips_done(env):
    rp, cp, out = env
    rj.rejudge(rp, cp, out, judge=FakeJudge())
    judge2 = FakeJudge()
    s = rj.rejudge(rp, cp, out, judge=judge2)
    assert s["rejudged"] == 0 and s["skipped_done"] == 2
    assert judge2.calls == []


def test_rejudge_undecidable_flagged_not_swallowed(env):
    rp, cp, out = env
    s = rj.rejudge(rp, cp, out, judge=FakeJudge(content="不是 JSON"))
    assert s["rejudged"] == 2
    assert s["undecidable"] == ["RC-01/A", "CU-01/C"]
    merged = rj.load_results(out / "results.jsonl")
    assert merged[("A", "RC-01")]["verdict"] == "undecidable"  # 不默认算对/错


def test_select_cells_filters():
    cells = {("A", "RC-01"): _rec("A", "RC-01", "incorrect", "v2"),
             ("C", "CU-01"): _rec("C", "CU-01", "correct", "v2"),
             ("B", "RC-01"): _rec("B", "RC-01", "correct", "v3")}
    assert rj.select_cells(cells, ("A", "C"), "v2") == [("A", "RC-01"), ("C", "CU-01")]
    assert rj.select_cells(cells, ("B",), "v2") == []
    assert rj.select_cells(cells, ("A", "B", "C"), None) == [("A", "RC-01"), ("B", "RC-01"), ("C", "CU-01")]
