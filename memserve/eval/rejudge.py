"""T7.1 L-5 rubric 统一：judge-only 重判工具（回答不重跑，只换 judge 规则）。

口径（用户裁决 2026-12-05：A/C 旧格重判 v3，三组口径一致）：
- 选择：--groups / --rubric 过滤（默认 A,C 组旧 v2 格）；回答文本与 usage_answer 原样保留；
- 审计：prev_verdict_<旧版本> 保留旧判（沿用校准 1/2 的 prev_verdict_v1/v2 约定）；
  usage_judge_prev 保留旧 judge 调用用量——调用已发生，费用必须留痕
  （修正 report_md.py 旧注「被重判覆盖的调用没有留痕」的问题）；
- 断点可续：输出文件已有该格则跳过（同 run_eval 约定）；
- judge 凭据沿 run_eval 口径：manifest B 组 embedding 端点 + JUDGE_MODEL（跨厂商避免自我偏好）；
- undecidable 不默认算对/错（rubric §2.3），汇总单列，退出码 1。

用法：python -m memserve.eval.rejudge --results <jsonl> --manifest <manifest.json> --out <dir>
退出码：undecidable = 0 → 0；否则 1。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from memserve.eval.run_eval import (JUDGE_MODEL, RUBRIC_VERSION, LLMClient,
                                    append_result, judge_call, load_results)
from memserve.runtime.config import load_config


def select_cells(cells: dict, groups: tuple, rubric: str | None) -> list:
    """按组 × 旧 rubric 版本选格；rubric=None 不过滤版本。"""
    return sorted(k for k, r in cells.items()
                  if r["group"] in groups
                  and (rubric is None or r.get("rubric_version") == rubric))


def rejudge(results_path: Path, cases_path: Path, out_dir: Path, *,
            groups: tuple = ("A", "C"), rubric: str | None = "v2",
            judge=None, manifest_path: Path | None = None) -> dict:
    """逐格重判：同回答文本 + 当前 JUDGE_PROMPT → 新判定；审计字段保留旧判与旧用量。"""
    cells = load_results(Path(results_path))  # 键序 (group, case_id)——run_eval 约定，与 report.load_results 相反
    cases = {c["case_id"]: c for c in
             (json.loads(ln) for ln in Path(cases_path).read_text(encoding="utf-8").splitlines() if ln.strip())}
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "results.jsonl"
    done = load_results(out_path)
    selected = select_cells(cells, groups, rubric)
    if judge is None:
        if manifest_path is None:
            raise ValueError("未注入 judge 时必须提供 --manifest（judge 凭据来源）")
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        cfg_b = load_config(manifest["groups"]["B"]["config_path"])
        judge = LLMClient(cfg_b.embedding.base_url, cfg_b.embedding.api_key, JUDGE_MODEL)
    flips, undecidable = [], []
    rejudged = 0
    for key in selected:
        if key in done:
            continue  # 断点续跑
        rec = cells[key]
        case = cases[rec["case_id"]]
        verdict, reason, usage = judge_call(judge, case["query"], case["expected"],
                                            rec["answer"], rec["group"],
                                            expected_kind=case["expected_kind"])
        old_version = rec.get("rubric_version", "unspecified")
        new = {**rec, "verdict": verdict, "reason": reason, "rubric_version": RUBRIC_VERSION,
               f"prev_verdict_{old_version}": rec["verdict"],
               "usage_judge_prev": rec.get("usage_judge"), "usage_judge": usage}
        append_result(out_path, new)
        done[key] = new
        rejudged += 1
        if verdict != rec["verdict"]:
            flips.append({"case_id": key[1], "group": key[0],
                          "old": rec["verdict"], "new": verdict})
        if verdict == "undecidable":
            undecidable.append(f"{key[1]}/{key[0]}")
    return {"selected": len(selected), "rejudged": rejudged,
            "skipped_done": len(selected) - rejudged,
            "rubric_version": RUBRIC_VERSION, "flips": flips, "undecidable": undecidable}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="judge-only 重判（T7.1 L-5 rubric 统一；回答不重跑）")
    p.add_argument("--results", required=True, help="待重判结果文件（jsonl）")
    p.add_argument("--cases", default="docs/eval/cases.jsonl")
    p.add_argument("--manifest", default="data/eval-envs/manifest.json", help="judge 凭据来源（B 组 embedding 端点）")
    p.add_argument("--out", default="data/eval-rejudge-v3")
    p.add_argument("--groups", default="A,C")
    p.add_argument("--rubric", default="v2", help="只重判该旧版本的格；all = 不过滤")
    args = p.parse_args(argv)
    groups = tuple(g.strip() for g in args.groups.split(",") if g.strip())
    rubric = None if args.rubric == "all" else args.rubric
    summary = rejudge(Path(args.results), Path(args.cases), Path(args.out),
                      groups=groups, rubric=rubric, manifest_path=Path(args.manifest))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if not summary["undecidable"] else 1


if __name__ == "__main__":
    sys.exit(main())
