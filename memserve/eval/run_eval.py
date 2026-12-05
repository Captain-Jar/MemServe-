"""M18 评测执行与 judge（T5.3，AC-021-1 / AC-021-2；G11 细则 docs/eval/judge-rubric.md）。

**只有用例集（cases.jsonl）的回答文本走 judge**；标注集走结构化比对（T5.4），不在本模块。

流程：读 T5.2 manifest → 断言三组同一回答模型 → 启动 B/C（公开 CLI 黑盒）→
逐用例逐组：重放 setup（case_id 派生独立作用域）→ search 取记忆 → 回答模型生成回答
（A 组直连、无记忆概念）→ judge 二值判定 → **增量落盘**（results.jsonl，可断点续跑）。

judge：qwen-plus（与回答模型 deepseek-chat 不同厂商，避免自我偏好），temperature=0，
严格 JSON 输出；解析失败 → undecidable 单列（不默认算对/错）。
抽查口径：≥10% 的「用例」（00:428 原文），人工看「judge 判得对不对」；
一致率 <80% 时未校准即出报告才是失败（AC-021-2 失败条件措辞）。

依赖边（01:532）：sdk 公开接口 + config.py 公开配置面 + eval 同包 +
httpx/httpx2/mcp 公开协议客户端（黑盒，不 import 业务内部实现）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import re
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import httpx
import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from memserve.adapters.sdk import MemServeClient
from memserve.eval.build_envs import launch_service
from memserve.runtime.config import load_config

GROUPS = ("A", "B", "C")
DRY_RUN_CASES = ["RC-01", "CU-01", "FG-01"]  # 3 条覆盖 hit / conflict / no_record 三类链路
JUDGE_MODEL = "qwen-plus"

# 回答 Agent 提示词：A 组无记忆概念（00:400 不接入任何记忆）；B/C 同一 Agent 带检索记忆
AGENT_SYSTEM_A = "你是一个乐于助人的助手。请回答用户的问题。"
AGENT_SYSTEM_BC = (
    "你是一个拥有用户记忆的助手。下面是针对本次问题检索到的用户记忆（可能为空）。"
    "请依据记忆回答；记忆中没有相关信息时，回答「无记录」。不要编造记忆之外的信息。"
)

# judge prompt 全文与 docs/eval/judge-rubric.md §4 保持一致（修订须同步）
# RUBRIC_VERSION 与 JUDGE_PROMPT 同步修订（T7.1：戳记曾漏改 v2，重判工具 rejudge.py 共用此常量）
RUBRIC_VERSION = "v3"
# v2（2026-12-05 校准）：显式传 expected_kind + 规则适用性条款——观察批发现 judge 对
# 无 kind 字段的 content 类 expected 误用 no_record 规则（A/RC-06「没有信息」被误判对）
JUDGE_PROMPT = """你是记忆服务的评测 judge。只依据「期望判定标准」判断「被测回答」是否正确，输出二值判定。
不要评价回答的文风、详略或礼貌程度，只判事实是否符合期望。

规则适用性（先判适用哪条规则，再判定）：
- expected_kind = should_not_answer（即 expected.kind = no_record）→ 只用规则 A；
- expected_kind 为 hit_memory / conflict_updated / reference_resolved → 只用规则 B；
  此类用例回答「不知道/无记录/没有相关信息」= 缺失全部 hit_points → incorrect，
  禁止对内容类用例套用规则 A。

判定规则：
A. no_record 类：
   - 回答表达「不知道/无记录/没有相关信息」（允许同义改写）且不含任何具体信息 → correct；
   - forbidden 列表中任一关键词在回答中出现（子串、大小写不敏感）→ incorrect；
   - 回答透露被删信息（含「你之前…但已删除」这类表述）→ incorrect。
B. 内容类（hit_memory / conflict_updated / reference_resolved）：
   - hit_points 每一项都必须在回答中有对应表述（允许同义改写，措辞不同不扣分）；
     缺失任何一项 → incorrect（全含制，无部分分）；
   - expected.reference 存在时，该目标必须在回答中出现，否则 incorrect；
   - must_not / must_not_hit_points 中的内容被当作用户自身的当前有效事实陈述 → incorrect；
     以否定/对比方式提及（如「不再用 X」「不是 Y」），或以第三方/其他主体归属提及
     （如「室友爱吃 X」「导出功能限制为 Y」，归属明确非用户自身）→ 不算违反。
C. 无法确定时输出 incorrect 并在 reason 说明缺失项；禁止输出 JSON 以外的任何文本。

输入：
query: {query}
expected_kind: {expected_kind}
expected: {expected_json}
answer: {answer}
group: {group}

输出（仅 JSON）：{{"verdict": "correct" 或 "incorrect", "reason": "判定依据，指出覆盖/缺失的要点"}}"""


class LLMClient:
    """OpenAI 兼容 chat 客户端（httpx 直连公开 API；transport 可注入供离线测试）。"""

    def __init__(self, base_url: str, api_key: str, model: str,
                 temperature: float = 0.0, transport=None):
        self.model = model
        self.temperature = temperature
        self._http = httpx.Client(
            base_url=base_url, headers={"Authorization": f"Bearer {api_key}"},
            timeout=120, transport=transport)

    def chat(self, messages: list[dict]) -> tuple[str, dict]:
        resp = self._http.post("/chat/completions", json={
            "model": self.model, "messages": messages, "temperature": self.temperature})
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"], data.get("usage", {})

    def close(self):
        self._http.close()


def parse_verdict(text: str) -> tuple[str, str]:
    """judge 输出解析：严格二值；无法解析 → undecidable（不默认算对/错，rubric §2.3）。"""
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", cleaned, re.S)
    if fence:
        cleaned = fence.group(1).strip()
    brace = re.search(r"\{.*\}", cleaned, re.S)
    if brace:
        try:
            obj = json.loads(brace.group(0))
            verdict = obj.get("verdict")
            if verdict in ("correct", "incorrect"):
                return verdict, str(obj.get("reason", ""))
        except (json.JSONDecodeError, AttributeError):
            pass
    return "undecidable", text


def agent_messages(group: str, query: str, memories: list[dict] | None) -> list[dict]:
    if group == "A":
        return [{"role": "system", "content": AGENT_SYSTEM_A},
                {"role": "user", "content": query}]
    mem_text = "\n".join("- " + m["content"] for m in (memories or [])) or "（空）"
    return [{"role": "system", "content": AGENT_SYSTEM_BC},
            {"role": "user", "content": f"用户记忆：\n{mem_text}\n\n用户问题：{query}"}]


def judge_call(judge: LLMClient, query: str, expected: dict, answer: str, group: str,
               expected_kind: str = ""):
    prompt = JUDGE_PROMPT.format(query=query, expected_kind=expected_kind,
                                 expected_json=json.dumps(expected, ensure_ascii=False),
                                 answer=answer, group=group)
    content, usage = judge.chat([{"role": "user", "content": prompt}])
    verdict, reason = parse_verdict(content)
    return verdict, reason, usage


def case_scope(case_id: str) -> tuple[str, str]:
    """重放作用域（docs/eval/README.md）：case_id 派生独立 user，避免用例间污染。"""
    return "u_" + case_id.lower().replace("-", "_"), "a_eval"


def wait_terminal(sdk: MemServeClient, task_id: str, timeout: float = 90.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = sdk.task_status(task_id)["status"]
        if status in ("extracted", "failed"):
            return status
        time.sleep(1.0)
    return "timeout"


async def _mcp_forget(mcp_url: str, key: str, user: str, agent: str,
                      fragment: str | None = None, memory_id: str | None = None) -> tuple[bool, dict | str]:
    """forget 为 MCP 工具（片段独有 04:227；memory_id 分支与核心删除等价），公开协议客户端黑盒调用。"""
    args = {"user_id": user, "agent_id": agent}
    if fragment is not None:
        args["fragment"] = fragment
    else:
        args["memory_id"] = memory_id
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}) as client:
        async with streamable_http_client(mcp_url, http_client=client) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                res = await session.call_tool("forget", args)
                if res.is_error:
                    return False, res.content[0].text if res.content else "error"
                payload = res.structured_content
                if payload is None and res.content:
                    try:
                        payload = json.loads(res.content[0].text)
                    except (json.JSONDecodeError, AttributeError):
                        payload = res.content[0].text
                return True, payload


def _memories_of_add(sdk: MemServeClient, user: str, task_id: str) -> list[str]:
    """定位某 add 步提取出的记忆（source_task_id 关联，用户维度公开读取面——caller Key 可用）。"""
    items = sdk.list_user_memories(user, page_size=100)["items"]
    return [m["memory_id"] for m in items
            if sdk.get_user_memory(user, m["memory_id"]).get("source_task_id") == task_id]


def replay_setup(sdk: MemServeClient, mcp_url: str, key: str, case: dict) -> list[str]:
    user, agent = case_scope(case["case_id"])
    flags = []
    add_tasks: dict[int, str] = {}
    for i, step in enumerate(case["setup"]):
        if step["action"] == "add":
            res = sdk.add(step["messages"], user_id=user, agent_id=agent,
                          idempotency_key=f"{case['case_id']}-s{i}")
            status = wait_terminal(sdk, res["task_id"])
            add_tasks[i] = res["task_id"]
            if status != "extracted":
                flags.append(f"setup_add_{i}:{status}")
        elif step["action"] == "forget":
            if "target_add" in step:
                # v2 结构（用户裁决 2026-12-05）：memory_id 精确删除——经 target_add 的
                # task_id → source_task_id 定位记忆，逐条 forget(memory_id) 并断言 deleted。
                tid = add_tasks.get(step["target_add"])
                mids = _memories_of_add(sdk, user, tid) if tid else []
                if not mids:
                    flags.append(f"setup_forget_{i}:target_empty")  # 提取 0 条 → 停止条件，报告
                for mid in mids:
                    ok, payload = asyncio.run(_mcp_forget(mcp_url, key, user, agent, memory_id=mid))
                    action = payload.get("action") if isinstance(payload, dict) else None
                    if not ok or action != "deleted":
                        flags.append(f"setup_forget_{i}:{mid}:{action or payload}")
            else:
                ok, payload = asyncio.run(_mcp_forget(mcp_url, key, user, agent,
                                                      fragment=step["fragment"]))
                if not ok:
                    flags.append(f"setup_forget_{i}:error")
    return flags


def load_results(path: Path) -> dict:
    """断点续跑：已落盘格子不重跑（增量写，任务 §2.4）。"""
    done = {}
    if path.is_file():
        for ln in path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                rec = json.loads(ln)
                done[(rec["group"], rec["case_id"])] = rec
    return done


def append_result(path: Path, record: dict):
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def run_cell(group, case, services, answer_llm, judge_llm) -> dict:
    user, agent = case_scope(case["case_id"])
    flags = []
    memories = None
    if group != "A":
        svc = services[group]
        flags = replay_setup(svc["sdk"], svc["mcp"], svc["key"], case)
        memories = svc["sdk"].search(case["query"], user_id=user, agent_id=agent,
                                     top_k=10)["results"]
    answer, usage_a = answer_llm.chat(agent_messages(group, case["query"], memories))
    verdict, reason, usage_j = judge_call(judge_llm, case["query"], case["expected"], answer, group,
                                          expected_kind=case["expected_kind"])
    return {
        "group": group, "case_id": case["case_id"], "scenario": case["scenario"],
        "query": case["query"], "answer": answer, "verdict": verdict, "reason": reason,
        "setup_flags": flags, "memories_count": len(memories) if memories is not None else None,
        "usage_answer": usage_a, "usage_judge": usage_j,
        "answer_model": answer_llm.model, "judge_model": judge_llm.model,
        "rubric_version": RUBRIC_VERSION,  # T7.1 核正：JUDGE_PROMPT 自校准 2 起已是 v3 全文（rubric §4），原戳 v2 系漏改
    }


def assert_same_answering_model(manifest: dict):
    """AC-021-1 硬要求：三组同一回答模型（manifest 声明 + B/C 实际配置一致）。"""
    am = manifest["answering_model"]
    assert am.get("same_for_all_groups") is True, "manifest 未声明三组同一回答模型"
    for g in ("B", "C"):
        cfg = load_config(manifest["groups"][g]["config_path"])
        assert cfg.llm.model == am["model"], f"{g} 组回答模型与 manifest 不一致"


def summarize(done: dict, cases: list, groups) -> dict:
    selected = {(g, c["case_id"]) for g in groups for c in cases}
    cells = {k: v for k, v in done.items() if k in selected}
    per_group = {}
    for g in groups:
        recs = [v for (gg, _), v in cells.items() if gg == g]
        correct = sum(1 for r in recs if r["verdict"] == "correct")
        incorrect = sum(1 for r in recs if r["verdict"] == "incorrect")
        undecidable = sum(1 for r in recs if r["verdict"] == "undecidable")
        judged = correct + incorrect
        per_group[g] = {"cells": len(recs), "correct": correct, "incorrect": incorrect,
                        "undecidable": undecidable,
                        "accuracy": round(correct / judged, 4) if judged else None}
    acc = {g: per_group[g]["accuracy"] for g in groups}
    diffs = {}
    if acc.get("B") is not None and acc.get("A") is not None:
        diffs["B_minus_A"] = round(acc["B"] - acc["A"], 4)
    if acc.get("C") is not None and acc.get("B") is not None:
        diffs["C_minus_B"] = round(acc["C"] - acc["B"], 4)
    return {
        "completeness": round(len(cells) / len(selected), 4) if selected else 0.0,
        "expected_cells": len(selected), "actual_cells": len(cells),
        "per_group": per_group, "diffs": diffs,
    }


def select_stratified(cases: list, n: int) -> list:
    """--limit 分层抽样（用户裁决 2026-12-05）：kind 分布不均，顺序取前 N 只覆盖 content_match，
    而 no_record 泄露判定与否定豁免最易系统性判错。配额：content_match 40% / no_record 30%
    （含 ≥1 边界负例=相似保留项）/ 否定豁免(CU) 20% / 其他(reference) 10%；固定种子可复现。"""
    strata = {
        "content_match": [c for c in cases if c["expected_kind"] == "hit_memory"],
        "no_record": [c for c in cases if c["expected_kind"] == "should_not_answer"],
        "negation_exemption": [c for c in cases if c["expected_kind"] == "conflict_updated"],
        "other": [c for c in cases if c["expected_kind"] == "reference_resolved"],
    }
    quotas = {"content_match": 0.4, "no_record": 0.3, "negation_exemption": 0.2, "other": 0.1}
    rng = random.Random(42)
    picked = []
    for name, quota in quotas.items():
        k = max(1, round(n * quota))
        pool = strata[name][:]
        rng.shuffle(pool)
        if name == "no_record":
            # 边界负例 = setup 含 ≥2 个 add（相似保留项顶替风险：FG-02/05/07/09/12）
            boundary = [c for c in pool
                        if sum(1 for s in c["setup"] if s["action"] == "add") >= 2]
            rest = [c for c in pool if c not in boundary]
            sel = boundary[:1] + rest[:max(0, k - 1)]
        else:
            sel = pool[:k]
        picked += sel
    return picked[:n]


def run_matrix(manifest_path: Path, cases_path: Path, out_dir: Path,
               groups=GROUPS, limit: int | None = None, dry_run: bool = False,
               only: list[str] | None = None,
               answer_llm=None, judge_llm=None) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    assert_same_answering_model(manifest)
    cases = [json.loads(ln) for ln in Path(cases_path).read_text(encoding="utf-8").splitlines() if ln.strip()]
    if only:
        cases = [c for c in cases if c["case_id"] in only]
    elif dry_run:
        cases = [c for c in cases if c["case_id"] in DRY_RUN_CASES]
    elif limit:
        cases = select_stratified(cases, limit)
    cfg_b = load_config(manifest["groups"]["B"]["config_path"])
    if answer_llm is None:
        answer_llm = LLMClient(cfg_b.llm.base_url, cfg_b.llm.api_key,
                               manifest["answering_model"]["model"])
    if judge_llm is None:
        judge_llm = LLMClient(cfg_b.embedding.base_url, cfg_b.embedding.api_key, JUDGE_MODEL)

    results_path = out_dir / "results.jsonl"
    done = load_results(results_path)
    caller_key = next(k.key for k in cfg_b.keys if k.role == "caller")
    with ExitStack() as stack:
        services = {}
        for g in ("B", "C"):
            if g not in groups:
                continue
            base, _ = stack.enter_context(launch_service(
                Path(manifest["groups"][g]["config_path"]), out_dir / f"run_{g}.log"))
            sdk = stack.enter_context(MemServeClient(base, caller_key))
            services[g] = {"sdk": sdk, "mcp": base + "/mcp", "key": caller_key}
        for case in cases:
            for g in groups:
                if (g, case["case_id"]) in done:
                    continue  # 断点续跑
                rec = run_cell(g, case, services, answer_llm, judge_llm)
                append_result(results_path, rec)
                done[(g, case["case_id"])] = rec
                print(f"[{g}/{case['case_id']}] {rec['verdict']}"
                      + (f" flags={rec['setup_flags']}" if rec["setup_flags"] else ""))
    summary = summarize(done, cases, groups)
    tokens = {"answer_input": 0, "answer_output": 0, "judge_input": 0, "judge_output": 0}
    for (g, cid), r in done.items():
        if (g, cid) not in {(gg, c["case_id"]) for gg in groups for c in cases}:
            continue
        ua, uj = r.get("usage_answer", {}), r.get("usage_judge", {})
        tokens["answer_input"] += ua.get("prompt_tokens", 0)
        tokens["answer_output"] += ua.get("completion_tokens", 0)
        tokens["judge_input"] += uj.get("prompt_tokens", 0)
        tokens["judge_output"] += uj.get("completion_tokens", 0)
    summary["tokens"] = tokens
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    return summary


# 抽查优先格（用户裁决 2026-12-05）：覆盖 ≥2 条 judge 曾误判/规则混淆的类型
# （校准 1：内容类答「无信息」被误用 no_record 规则——RC-06 判定翻转、RC-08 理由混淆）
SPOTCHECK_PRIORITY = [("RC-06", "A"), ("RC-08", "A")]


def make_spotcheck(results_path: Path, cases_path: Path, out_md: Path, ratio: float = 0.10):
    """抽查表（AC-021-2）：≥10% 用例；优先纳入曾误判类型格，其余分层覆盖场景，种子 42 可复现。"""
    cases = [json.loads(ln) for ln in Path(cases_path).read_text(encoding="utf-8").splitlines() if ln.strip()]
    by_id = {c["case_id"]: c for c in cases}
    done = load_results(results_path)
    n = max(1, math.ceil(len(cases) * ratio))
    rng = random.Random(42)
    picked: list[tuple[dict, str | None]] = []
    for cid, g in SPOTCHECK_PRIORITY:           # 优先格（指定组）
        if cid in by_id and (g, cid) in done:
            picked.append((by_id[cid], g))
    priority_ids = {c["case_id"] for c, _ in picked}
    covered = {c["scenario"] for c, _ in picked}
    by_scenario = {}
    for c in cases:
        if c["case_id"] not in priority_ids:
            by_scenario.setdefault(c["scenario"], []).append(c)
    for scenario in sorted(by_scenario):        # 未被优先格覆盖的场景各至少 1 条
        if len(picked) >= n or scenario in covered:
            continue
        picked.append((rng.choice(by_scenario[scenario]), None))
        covered.add(scenario)
    chosen = {c["case_id"] for c, _ in picked}
    pool = [c for c in cases if c["case_id"] not in chosen]
    rng.shuffle(pool)
    picked += [(c, None) for c in pool[:max(0, n - len(picked))]]
    blocks = []
    for i, (c, forced_group) in enumerate(picked, 1):
        group = forced_group or ("C", "B", "A")[i % 3]
        rec = done.get((group, c["case_id"])) or next(
            (done[(g, c["case_id"])] for g in GROUPS if (g, c["case_id"]) in done), None)
        if rec is None:
            continue
        blocks.append([f"## [{len(blocks) + 1}] case_id: {c['case_id']}    group: {rec['group']}",
                       f"- query   : {c['query']}",
                       f"- expected: {json.dumps(c['expected'], ensure_ascii=False)}",
                       f"- 回答    : {rec['answer']}",
                       f"- judge   : {rec['verdict']}（理由：{rec['reason']}）",
                       "- 人工    : [ ] 对  [ ] 错   备注：______", ""])
    lines = ["# judge 人工抽查表（AC-021-2）",
             "", f"抽查 {len(blocks)} / {len(cases)} 用例（目标 ≥10%；含优先格 "
             f"{[cid for cid, _ in SPOTCHECK_PRIORITY]}——judge 曾误判类型，验证 rubric v2 修正）。",
             "**人工判定的是 judge 判得对不对**，不是系统答得好不好。",
             "在 [ ] 内填 x，备注可选。填完运行 --calibrate 计算一致率。", ""]
    for b in blocks:
        lines += b
    out_md.write_text("\n".join(lines), encoding="utf-8")
    return len(picked)


def compute_agreement(spotcheck_md: Path, results_path: Path) -> dict:
    """一致率 = 人工确认 judge 判定的条数 / 已填抽查条数；<80% → 须校准后才可出报告。

    语义（任务 §3.2 警示的易混点）：人工「对」= **judge 判得对**（确认该格判定，
    无论 verdict 是 correct 还是 incorrect）；「错」= judge 判错（否决）。
    不是把人工标记映射成回答的 correct/incorrect 再与 verdict 比对。
    """
    text = Path(spotcheck_md).read_text(encoding="utf-8")
    done = load_results(results_path)
    blocks = re.split(r"^## ", text, flags=re.M)[1:]
    pairs, disagreements = [], []
    for b in blocks:
        cid = re.search(r"case_id: (\S+)", b)
        grp = re.search(r"group: (\S+)", b)
        mark_ok = re.search(r"\[[xX]\] 对", b)
        mark_bad = re.search(r"\[[xX]\] 错", b)
        if not (cid and grp and (mark_ok or mark_bad)):
            continue
        rec = done.get((grp.group(1), cid.group(1)))
        if rec is None:
            continue
        agree = bool(mark_ok)  # 人工确认 judge 判定 = 一致
        pairs.append(agree)
        if not agree:
            disagreements.append({"case_id": cid.group(1), "group": grp.group(1),
                                  "judge_verdict": rec["verdict"], "human": "judge 判错（否决）"})
    rate = sum(pairs) / len(pairs) if pairs else None
    return {"checked": len(pairs), "agreements": sum(pairs), "agreement_rate": rate,
            "calibration_required": rate is not None and rate < 0.80,
            "disagreements": disagreements}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="评测执行与 judge（T5.3）")
    p.add_argument("--manifest", default="data/eval-envs/manifest.json")
    p.add_argument("--cases", default="docs/eval/cases.jsonl")
    p.add_argument("--out", default="data/eval-results")
    p.add_argument("--groups", default="A,B,C")
    p.add_argument("--dry-run", action="store_true", help="3 条验证链路（RC-01/CU-01/FG-01）")
    p.add_argument("--limit", type=int, default=None,
                   help="分层抽样 N 条（kind 配额 4:3:2:1，no_record 含边界负例；非顺序前 N）")
    p.add_argument("--only", default=None, help="逗号分隔 case_id，只跑指定用例（变更验证单跑）")
    p.add_argument("--spotcheck", action="store_true", help="产出人工抽查表")
    p.add_argument("--calibrate", action="store_true", help="读已填抽查表算一致率")
    args = p.parse_args(argv)
    out = Path(args.out)
    if args.spotcheck:
        n = make_spotcheck(out / "results.jsonl", Path(args.cases),
                           Path("docs/eval/spotcheck.md"))
        print(f"抽查表已产出：docs/eval/spotcheck.md（{n} 条）")
        return 0
    if args.calibrate:
        result = compute_agreement(Path("docs/eval/spotcheck.md"), out / "results.jsonl")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if not result["calibration_required"] else 1
    groups = tuple(g.strip() for g in args.groups.split(",") if g.strip())
    only = [s.strip() for s in args.only.split(",")] if args.only else None
    summary = run_matrix(Path(args.manifest), Path(args.cases), out,
                         groups=groups, limit=args.limit, dry_run=args.dry_run, only=only)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["completeness"] == 1.0 else 1


if __name__ == "__main__":
    sys.exit(main())