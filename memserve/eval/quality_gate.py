"""M18 真实链路质量门禁（T5.4，AC-027-1/2/3，REQ-027 00-需求文档.md:349-351）。

数据：**annotations.jsonl（标注集 51 条记录）**，不碰 cases.jsonl（T5.3 已处理）。
判定：**结构化比对**（类型/状态/集合程序判定；内容要点包含关系程序判定为主，
拿不准单列「需人工确认」，比例 >20% 停下报告）——不走 LLM-as-judge（T5.1 冻结口径）。

三门禁（阈值出处 00:349-351）：
- 提取 ≥70%：20 条标注对话真实 add → 提取记忆类型/要点比对；负例按 negative_criteria
  （入库数=0）；importance_range 辅助观察不计门禁；EX-05/17 拆合规则（judgment_rule）。
- 裁决 ≥80%：10 组矛盾对 add 旧→新 → 读存储状态（旧 superseded/新 active/冲突记录存在）；
  CT-06「曾」字边界：旧记忆被提取为历史陈述 → 判错（提取质量归因，judgment_rule）。
- 召回 ≥60%：语料池 RP-01 40 条一次性 add → 20 问句 search top_k=3 →
  **命中 = target_memory_id ∈ Top-3 集合，仅此一条**（T5.1 冻结口径，禁止附加限制）；
  失败归因记录 Top-3 实际返回与标注干扰项。

真实链路（非 mock）；先 dry-run（1 对话 + 1 矛盾 + 2 问句）再全量。
依赖边（01:532）：sdk 公开接口 + config.py + eval 同包 + stdlib。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from memserve.adapters.sdk import MemServeClient
from memserve.eval.build_envs import generate_envs, launch_service
from memserve.runtime.config import load_config

# 门禁阈值（00-需求文档.md:349-351，AC-027-1/2/3）
THRESHOLDS = {"extraction": 0.70, "contradiction": 0.80, "retrieval": 0.60}
HISTORICAL_MARKERS = ("曾", "以前", "过去", "之前")  # CT-06 历史陈述边界（judgment_rule）


def _norm(text: str) -> str:
    """归一化：小写、去空白与标点（保留中日韩文字/字母/数字），供包含关系判定。"""
    return re.sub(r"[^\w一-鿿]+", "", str(text).lower())


def point_covered(point: str, content: str) -> bool:
    """要点覆盖：归一化包含，或要点的全部词元（字母数字串/连续 CJK 段）均出现（顺序无关）。"""
    np, nc = _norm(point), _norm(content)
    if np and np in nc:
        return True
    tokens = re.findall(r"[a-z0-9]+|[一-鿿]+", str(point).lower())
    return bool(tokens) and all(t in nc for t in tokens)


def judge_extraction(expected: list[dict], extracted: list[dict], negative: bool) -> dict:
    """单条提取标注判定：correct / fail / uncertain（需人工确认）。

    负例：入库记忆数=0 → correct（negative_criteria，不区分未提取与阈值过滤）。
    正例：类型集合一致 + 每个要点被同类型提取记忆覆盖（拆合均可，judgment_rule）→ correct；
    提取 0 条或类型不符 → fail；类型相符但要点未全覆盖（含零覆盖，改写拿不准）→ uncertain。
    """
    if negative:
        ok = len(extracted) == 0
        return {"verdict": "correct" if ok else "fail",
                "detail": f"入库记忆数={len(extracted)}（期望 0）"}
    exp_types = {m["type"] for m in expected}
    got_types = {m["type"] for m in extracted}
    if not extracted:
        return {"verdict": "fail", "detail": "提取 0 条（期望有记忆）"}
    if got_types != exp_types:
        return {"verdict": "fail", "detail": f"类型不符：期望 {sorted(exp_types)}，实际 {sorted(got_types)}"}
    points = [p for m in expected for p in m["content_points"]]
    by_type = {}
    for m in extracted:
        by_type.setdefault(m["type"], []).append(m["content"])
    covered, missing = [], []
    for m in expected:
        for p in m["content_points"]:
            hit = any(point_covered(p, c) for c in by_type.get(m["type"], []))
            (covered if hit else missing).append(p)
    if not missing:
        return {"verdict": "correct", "detail": f"要点全覆盖 {covered}"}
    # 类型相符但要点未全覆盖（含零覆盖）：可能是提取改写，程序拿不准 → 单列人工确认
    return {"verdict": "uncertain", "detail": f"要点未全覆盖：命中 {covered}，缺失 {missing}（改写拿不准，需人工确认）"}


def wait_terminal(sdk: MemServeClient, task_id: str, timeout: float = 90.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = sdk.task_status(task_id)["status"]
        if status in ("extracted", "failed"):
            return status
        time.sleep(1.0)
    return "timeout"


def memories_of_task(admin_sdk: MemServeClient, user: str, task_id: str) -> list[dict]:
    """按 source_task_id 定位记忆——**必须走 admin 治理读面**（D-A11 四态可见）。

    教训（T5.4 全量首跑）：caller 用户维度列表默认仅 active，裁决后 superseded 的旧记忆
    不可见 → 误报「提取缺失」。任务 §1.2 明示「用 M13 治理读面或 M17 原语」，此处用 admin 面。
    """
    items = admin_sdk.list_memories(user_id=user, page_size=100)["items"]
    return [admin_sdk.get_memory(m["memory_id"]) for m in items
            if admin_sdk.get_memory(m["memory_id"]).get("source_task_id") == task_id]


def run_extraction_gate(sdk, admin_sdk, records: list[dict]) -> list[dict]:
    results = []
    for rec in records:
        user = "u_" + rec["annotation_id"].lower().replace("-", "_")
        res = sdk.add(rec["messages"], user_id=user, agent_id="a_gate")
        status = wait_terminal(sdk, res["task_id"])
        extracted = memories_of_task(admin_sdk, user, res["task_id"]) if status == "extracted" else []
        negative = not rec["expected_memories"]
        j = judge_extraction(rec["expected_memories"], extracted, negative)
        imp_obs = [{"type": m["type"], "importance": m["importance"]} for m in extracted]
        results.append({"annotation_id": rec["annotation_id"], "task_status": status,
                        "extracted_count": len(extracted), "importance_observed": imp_obs,
                        **j})
    return results


def run_contradiction_gate(sdk, admin_sdk, records: list[dict]) -> list[dict]:
    results = []
    for rec in records:
        user = "u_" + rec["annotation_id"].lower().replace("-", "_")
        t_old = sdk.add([{"role": "user", "text": rec["old_statement"]}],
                        user_id=user, agent_id="a_gate")["task_id"]
        wait_terminal(sdk, t_old)
        t_new = sdk.add([{"role": "user", "text": rec["new_statement"]}],
                        user_id=user, agent_id="a_gate")["task_id"]
        wait_terminal(sdk, t_new)
        old_mems = memories_of_task(admin_sdk, user, t_old)
        new_mems = memories_of_task(admin_sdk, user, t_new)
        detail = {}
        ok = False
        if not old_mems or not new_mems:
            detail["reason"] = f"提取缺失：old={len(old_mems)} new={len(new_mems)}"
        else:
            old, new = old_mems[0], new_mems[0]
            historical = any(k in old["content"] for k in HISTORICAL_MARKERS)
            conflicts = admin_sdk.get_memory_conflicts(new["memory_id"])["records"]
            has_record = any(r["old_memory_id"] == old["memory_id"] for r in conflicts)
            ok = (old["state"] == "superseded" and new["state"] == "active" and has_record)
            detail = {"old_state": old["state"], "new_state": new["state"],
                      "conflict_record": has_record, "historical_statement": historical}
            if historical and not ok:
                detail["reason"] = "旧记忆被提取为历史陈述（CT-06 边界，提取质量归因）"
            elif not ok:
                detail["reason"] = "状态或冲突记录不符期望"
        results.append({"annotation_id": rec["annotation_id"],
                        "verdict": "correct" if ok else "fail", **detail})
    return results


def run_retrieval_gate(sdk, admin_sdk, pool_rec: dict, rt_records: list[dict]) -> dict:
    user = "u_pool"
    item_to_mid: dict[str, str] = {}
    pool_flags = []
    for item in pool_rec["items"]:
        tid = sdk.add([{"role": "user", "text": item["text"]}],
                      user_id=user, agent_id="a_gate")["task_id"]
        status = wait_terminal(sdk, tid)
        mems = memories_of_task(admin_sdk, user, tid)
        if status != "extracted" or not mems:
            pool_flags.append(f"{item['item_id']}:{status}:count={len(mems)}")
        else:
            item_to_mid[item["item_id"]] = mems[0]["memory_id"]
    hits, failures = [], []
    for rec in rt_records:
        target_mid = item_to_mid.get(rec["target_pool_item"])
        if target_mid is None:
            failures.append({"annotation_id": rec["annotation_id"],
                             "reason": f"目标语料 {rec['target_pool_item']} 未入库（池完整性）",
                             "top3": []})
            continue
        out = sdk.search(rec["query"], user_id=user, agent_id="a_gate", top_k=3)
        top3 = [r["memory_id"] for r in out["results"]]
        # 命中判定（T5.1 冻结，写死）：target ∈ Top-3 集合，仅此一条，无其他限制
        if target_mid in top3:
            hits.append(rec["annotation_id"])
        else:
            distractor_mids = {item_to_mid.get(d): d for d in rec["distractor_items"]}
            failures.append({"annotation_id": rec["annotation_id"],
                             "reason": "目标未进 Top-3",
                             "top3": top3,
                             "squeezed_by": [distractor_mids[m] for m in top3 if m in distractor_mids]})
    return {"pool_size": len(pool_rec["items"]), "pool_mapped": len(item_to_mid),
            "pool_flags": pool_flags, "hits": hits, "failures": failures,
            "hit_count": len(hits), "total": len(rt_records)}


def gate_summary(name: str, results: list[dict], threshold: float) -> dict:
    if name == "retrieval":
        numerator, denominator = results["hit_count"], results["total"]
        uncertain = 0
    else:
        numerator = sum(1 for r in results if r["verdict"] == "correct")
        denominator = len(results)
        uncertain = sum(1 for r in results if r["verdict"] == "uncertain")
    rate = numerator / denominator if denominator else 0.0
    return {"gate": name, "numerator": numerator, "denominator": denominator,
            "rate": round(rate, 4), "threshold": threshold, "pass": rate >= threshold,
            "uncertain": uncertain, "uncertain_ratio": round(uncertain / denominator, 4) if denominator else 0.0}


def run_gates(base_config: Path, out_dir: Path, dry_run: bool = False,
              retrieval_groups=("C",),
              gates=("extraction", "contradiction", "retrieval")) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    anns = [json.loads(ln) for ln in
            (Path(__file__).resolve().parents[2] / "docs/eval/annotations.jsonl"
             ).read_text(encoding="utf-8").splitlines() if ln.strip()]
    ex = [a for a in anns if a["record_type"] == "extraction"]
    ct = [a for a in anns if a["record_type"] == "contradiction"]
    pool = next(a for a in anns if a["record_type"] == "retrieval_pool")
    rt = [a for a in anns if a["record_type"] == "retrieval"]
    if dry_run:
        ex, ct, rt = ex[:1], ct[:1], rt[:2]
        # dry-run 池缩减：仅保留选中问句的目标与干扰语料（链路验证，不烧全池预算）
        needed = {r["target_pool_item"] for r in rt} | {d for r in rt for d in r["distractor_items"]}
        pool = {**pool, "items": [i for i in pool["items"] if i["item_id"] in needed]}
    envs = generate_envs(Path(base_config), out_dir / "envs")
    report: dict = {"dry_run": dry_run, "gates": {}, "details": {}}
    with ExitStack() as stack:
        services = {}
        for g in ("C", "B"):
            need = (g == "C" and any(k in gates for k in ("extraction", "contradiction"))
                    or (g in retrieval_groups and "retrieval" in gates))
            if not need:
                continue
            base, _ = stack.enter_context(launch_service(
                Path(envs[g]), out_dir / f"gate_{g}.log"))
            cfg = load_config(envs[g])
            caller = next(k.key for k in cfg.keys if k.role == "caller")
            admin = next(k.key for k in cfg.keys if k.role == "admin")
            services[g] = (stack.enter_context(MemServeClient(base, caller)),
                           stack.enter_context(MemServeClient(base, admin)))
        if "extraction" in gates:
            sdk_c, admin_c = services["C"]
            ex_res = run_extraction_gate(sdk_c, admin_c, ex)
            report["gates"]["extraction"] = gate_summary("extraction", ex_res, THRESHOLDS["extraction"])
            report["details"]["extraction"] = ex_res
        if "contradiction" in gates:
            sdk_c, admin_c = services["C"]
            ct_res = run_contradiction_gate(sdk_c, admin_c, ct)
            report["gates"]["contradiction"] = gate_summary("contradiction", ct_res, THRESHOLDS["contradiction"])
            report["details"]["contradiction"] = ct_res
        if "retrieval" in gates:
            for g in retrieval_groups:
                sdk_g, admin_g = services[g]
                ret = run_retrieval_gate(sdk_g, admin_g, pool, rt)
                key = f"retrieval_{g}"
                report["gates"][key] = gate_summary("retrieval", ret, THRESHOLDS["retrieval"])
                report["details"][key] = ret
    (out_dir / "gate_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                              encoding="utf-8")
    return report


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="真实链路质量门禁（AC-027，标注集结构化比对）")
    p.add_argument("--base", default="memserve.toml")
    p.add_argument("--out", default="data/eval-gate")
    p.add_argument("--dry-run", action="store_true", help="1 对话 + 1 矛盾 + 2 问句")
    p.add_argument("--retrieval-groups", default="C", help="召回门禁组别（逗号分隔，建议 C,B）")
    p.add_argument("--gates", default="extraction,contradiction,retrieval",
                   help="选择门禁（逗号分隔；部分重跑用）")
    args = p.parse_args(argv)
    groups = tuple(g.strip() for g in args.retrieval_groups.split(",") if g.strip())
    gates = tuple(g.strip() for g in args.gates.split(",") if g.strip())
    report = run_gates(Path(args.base), Path(args.out), dry_run=args.dry_run,
                       retrieval_groups=groups, gates=gates)
    for name, g in report["gates"].items():
        print(f"{name}: {g['numerator']}/{g['denominator']} = {g['rate']} "
              f"(阈值 {g['threshold']}) pass={g['pass']} uncertain={g['uncertain']}")
    print(f"report: {Path(args.out) / 'gate_report.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())