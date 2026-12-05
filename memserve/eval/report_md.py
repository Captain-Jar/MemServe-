"""把 G10 报告 JSON（report.py 的 build_report 产物）渲染成人读的 Markdown。

章节固定为 9 个，对应任务 T5.5 §三 的 ①~⑨；标题文本被测试用来核对章节齐全。
本模块只做展示，不做任何计算或判定——所有数字都来自传入的 report 字典。
"""

from __future__ import annotations

GROUP_LABELS = {"A": "无记忆基线", "B": "有记忆、无治理", "C": "有记忆 + 治理"}
SECTION_TITLES = (
    "① 一句话结论", "② 三组准确率", "③ 双差值", "④ 门禁判定", "⑤ 质量门禁汇总",
    "⑥ 观察记录", "⑦ 已知局限", "⑧ 费用汇总", "⑨ 复现方法",
)
REPRO_COMMAND = "python -m memserve.eval.report"


def _yes(flag: bool) -> str:
    return "通过" if flag else "未通过"


def _pct(rate) -> str:
    return "无法计算" if rate is None else f"{rate:.2%}"


def _signed(value) -> str:
    return "无法计算" if value is None else f"{value:+.4f}"


def _frac(stats: dict) -> str:
    return f"{stats['correct']}/{stats['total']} = {_pct(stats['rate'])}" if stats["total"] else "无数据"


def render_markdown(report: dict) -> str:
    meta, acc, deltas = report["meta"], report["accuracy"], report["deltas"]
    ac1, ac2 = report["gates"]["ac_022_1"], report["gates"]["ac_022_2"]
    quality, cost = report["quality"], report["cost"]
    lines: list[str] = []

    def add(text: str = "") -> None:
        lines.append(text)

    add("# MemServe 评测报告（T5.5 · 双差值报告）")
    add()
    add(f"- 生成时间：{meta['generated_at']}　　格式：G10（schema `{meta['schema_version']}`，"
        "字段定义见 `docs/eval/report-schema.md`）")
    add(f"- 数据：用例 {meta['case_count']} 条 × {len(meta['groups'])} 组 = {meta['expected_cell_count']} 格，"
        f"实际 {meta['cell_count']} 格，缺失 {len(meta['missing_cells'])} 格")
    add()

    add(f"## {SECTION_TITLES[0]}")
    add()
    add(f"三组准确率 A {_frac(acc['A'])}、B {_frac(acc['B'])}、C {_frac(acc['C'])}；"
        f"B−A = {_signed(deltas['b_minus_a'])}，C−B = {_signed(deltas['c_minus_b'])}；"
        f"AC-022-1 {_yes(ac1['pass'])}，AC-022-2 {_yes(ac2['pass'])}。")
    add()

    add(f"## {SECTION_TITLES[1]}")
    add()
    add("| 组 | 含义 | 分子（correct 格数） | 分母（格数） | 比率 |")
    add("|---|---|---|---|---|")
    for g in meta["groups"]:
        add(f"| {g} | {GROUP_LABELS.get(g, '')} | {acc[g]['correct']} | {acc[g]['total']} | {_pct(acc[g]['rate'])} |")
    add()
    if meta["missing_cells"]:
        add(f"缺失格（{len(meta['missing_cells'])}）：{'、'.join(meta['missing_cells'])}")
        add()
    add(f"- 失分格：A 组 {len(acc['incorrect_cells']['A'])} 格（无记忆基线，逐格见 report.json 的 "
        f"`accuracy.incorrect_cells.A`）；B 组 {len(acc['incorrect_cells']['B'])} 格：{'、'.join(acc['incorrect_cells']['B']) or '无'}；"
        f"C 组 {len(acc['incorrect_cells']['C'])} 格：{'、'.join(acc['incorrect_cells']['C']) or '无'}。")
    rubric = "、".join(f"{v} {n} 格" for v, n in meta["rubric_versions"].items())
    add(f"- 评分 rubric 版本分布：{rubric}。")
    add()

    add(f"## {SECTION_TITLES[2]}")
    add()
    add("| 差值 | 数值 | 含义 |")
    add("|---|---|---|")
    add(f"| B−A | {_signed(deltas['b_minus_a'])} | 「有记忆、无治理」相对「无记忆基线」的准确率变化，"
        "衡量记忆本身带来的收益。其中含 A 组回答风格差异的成分（见 OBS-1），不应全部解读为记忆能力差异。 |")
    add(f"| C−B | {_signed(deltas['c_minus_b'])} | 「有记忆 + 治理」相对「有记忆、无治理」的准确率变化，"
        "衡量治理机制的净效果；不大于 0 时按 AC-022-1 必须做归因。 |")
    add()
    if report["attribution"] is None:
        add(f"**归因分析：不需要。** C−B = {_signed(deltas['c_minus_b'])} > 0，未触发 AC-022-1 的归因条件；"
            "report.json 的 `attribution` 字段按 G10 规范取 `null`，表示「不适用」，不是遗漏。")
    else:
        attr = report["attribution"]
        if attr["status"] == "provided":
            ctrl = attr["control_measurement"]
            add(f"**归因分析（C−B ≤ 0 触发）：** 指向的治理机制为「{attr['mechanism']}」。{attr['analysis']}")
            add()
            add("对照测量数据（关闭该治理机制后）：")
            add()
            add(f"- {ctrl['description']}")
            add(f"- 开启该机制时 C−B = {_signed(ctrl['c_minus_b_with_mechanism'])}")
            add(f"- 关闭该机制时 C−B = {_signed(ctrl['c_minus_b_without_mechanism'])}")
        else:
            add("**归因分析：缺失。** C−B ≤ 0 已触发 AC-022-1 的归因条件，但本次生成未提供归因分析与对照测量数据，"
                "因此 AC-022-1 不通过。")
    add()

    add(f"## {SECTION_TITLES[3]}")
    add()
    add("AC-022-1 的条件逐项判定（口径：`docs/02-design/00-需求文档.md:435`）：")
    add()
    add("| 条件 | 机器判定 | 结果 |")
    add("|---|---|---|")
    add(f"| B−A > 0 | `b_minus_a_gt_0 = {str(ac1['b_minus_a_gt_0']).lower()}` | {_yes(ac1['b_minus_a_gt_0'])} |")
    add(f"| C 组准确率 ≥ A 组 × 95%（下限 {_pct(ac1['c_floor'])}） | `c_ge_a_times_0_95 = "
        f"{str(ac1['c_ge_a_times_0_95']).lower()}` | {_yes(ac1['c_ge_a_times_0_95'])} |")
    add(f"| 两个差值都存在（缺失数 = {ac1['missing_delta_count']}） | `missing_delta_count` | "
        f"{_yes(ac1['missing_delta_count'] == 0)} |")
    add(f"| C−B ≤ 0 时须有归因分析及对照测量数据（本次{'需要' if ac1['attribution_required'] else '不需要'}归因） | "
        f"`attribution_required = {str(ac1['attribution_required']).lower()}`，"
        f"`attribution_satisfied = {str(ac1['attribution_satisfied']).lower()}` | {_yes(ac1['attribution_satisfied'])} |")
    add(f"| **AC-022-1 合计** | `pass = {str(ac1['pass']).lower()}` | **{_yes(ac1['pass'])}** |")
    add()
    add(f"AC-022-2（口径：`docs/02-design/00-需求文档.md:436`）：C 组在「遗忘后不应答出」场景"
        f"（`{ac2['scenario']}`）的准确率为 {ac2['correct']}/{ac2['total']} = {_pct(ac2['rate'])}，"
        f"阈值 {_pct(ac2['threshold'])}，`pass = {str(ac2['pass']).lower()}`，**{_yes(ac2['pass'])}**。"
        "该比率只统计这一场景的用例，不是 C 组整体准确率。")
    add()

    ext, con, ret = quality["extraction"], quality["contradiction"], quality["retrieval"]
    add(f"## {SECTION_TITLES[4]}")
    add()
    add(f"数据来源：`{quality['source']}`（T5.4 提示词修复后的批次）。")
    add()
    add("| 门禁 | 机器判定 | 阈值 | 人工确认口径 | 机器判定结果 |")
    add("|---|---|---|---|---|")
    manual = ext["manual_confirmed"]
    add(f"| AC-027-1 提取 | {_frac(ext)}（uncertain {ext['uncertain']}，fail {ext['fail']}） | "
        f"{_pct(ext['threshold'])} | {_frac(manual) if manual else '未提供'} | "
        + (f"最终{'通过' if manual['pass'] else '未通过'}（人工口径）；机器口径{_yes(ext['pass'])}"
           if manual else _yes(ext['pass'])) + " |")
    add(f"| AC-027-2 裁决 | {_frac(con)}（uncertain {con['uncertain']}，fail {con['fail']}） | "
        f"{_pct(con['threshold'])} | — | {_yes(con['pass'])} |")
    for g in sorted(ret["groups"]):
        stats = ret["groups"][g]
        add(f"| AC-027-3 召回（{g} 组） | {_frac(stats)} | {_pct(stats['threshold'])} | — | {_yes(stats['pass'])} |")
    add()
    add(f"- 提取门禁有两个口径：机器判定 {_frac(ext)}，人工确认 "
        + (_frac(manual) if manual else "未提供")
        + f"（{manual['source'] if manual else ''}）。两者相差的 {ext['uncertain']} 格是程序要点判定拿不准的 uncertain 格。")
    if ext["failures"]:
        add("- 提取门禁确定失败：" + "；".join(f"{f['annotation_id']}（{f['reason']}）" for f in ext["failures"]) + "。")
    if con["failures"]:
        add("- 裁决门禁失败：" + "；".join(f"{f['annotation_id']}（{f['reason']}）" for f in con["failures"]) + "。")
    for g in sorted(ret["groups"]):
        fails = ret["groups"][g]["failures"]
        if fails:
            add(f"- {g} 组召回失败：" + "；".join(
                f"{f['annotation_id']}（{f['reason']}）" for f in fails) + "。")
    add("- 数据来源（三处不同，不可混用）：")
    add(f"  - 提取/裁决门禁：`{quality['source']}`（最终值）")
    add("  - 召回门禁：" + "；".join(f"{g} 组取自 `{ret['sources'][g]}`" for g in sorted(ret["sources"]))
        + "（fix 批次未跑召回，按规则回退到上一批次）")
    prev = quality["previous_run"]
    if prev:
        add(f"- 对比（不作最终值）：修复前批次 `{prev['source']}` 的机器判定为提取 {_frac(prev['extraction'])}、"
            f"裁决 {_frac(prev['contradiction'])}。")
    add()

    add(f"## {SECTION_TITLES[5]}")
    add()
    for obs in report["observations"]:
        add(f"- **{obs['id']} {obs['title']}**：{obs['relevance']}")
        add(f"  - 证据（取自数据）：{'；'.join(obs['evidence'])}")
    retrieval_note = []
    for g in sorted(ret["groups"]):
        stats = ret["groups"][g]
        retrieval_note.append(f"{g} 组 {_frac(stats)}")
        retrieval_note.extend(f"{f['annotation_id']} 失败（{f['reason']}）" for f in stats["failures"])
    add(f"- **召回对比（T5.4 门禁数据，非 OBS）**：{'；'.join(retrieval_note)}。"
        "两组使用同一问句集与语料池，差异出在排序环节（B 组向量排序 / C 组综合分排序）。")
    add()

    add(f"## {SECTION_TITLES[6]}")
    add()
    for item in report["limitations"]:
        tag = "（必须包含）" if item["mandatory"] else ""
        src = f"，出处 {item['source_obs']}" if item["source_obs"] else ""
        add(f"{item['id']}{tag}{src}：{item['text']}")
        add()
    add(f"## {SECTION_TITLES[7]}")
    add()
    add("T5.3 的 token 用量（按模型）：")
    add()
    add("| 数据 | 用途 | 格数 | 回答模型 | 裁决模型 | 回答输入 | 回答输出 | 裁决输入 | 裁决输出 | 合计 |")
    add("|---|---|---|---|---|---|---|---|---|---|")
    for row in cost["t53_tokens"]:
        add(f"| `{row['file']}` | {row['role']} | {row['cells']} | {row['answer_model']} | {row['judge_model']} | "
            f"{row['answer_prompt']} | {row['answer_completion']} | {row['judge_prompt']} | "
            f"{row['judge_completion']} | {row['total_tokens']} |")
    add()
    add(f"- `final` 行是合并后的终版数据，每格只计一次；`superseded` 行是不参与报告的早期试跑批次，"
        "结果已被更新的数据取代，但调用已经发生，所以计入费用。")
    add("- judge-only 重判（T7.1 起）的旧 judge 调用经 usage_judge_prev 留痕，并单列 superseded 费用批"
        "（回答调用未重跑，不重复计费）；更早期无留痕的重判用量仍无法统计。")
    add(f"- T5.4：{cost['t54_note']}。")
    add(f"- 金额：{cost['amount_note']}。")
    add()

    add(f"## {SECTION_TITLES[8]}")
    add()
    add("在仓库根目录执行（只读 `data/` 下已有结果并重新生成报告，不跑评测、不产生模型调用费用）：")
    add()
    add("```bash")
    add(REPRO_COMMAND)
    add("```")
    add()
    add("产物：`docs/eval/report.json`（机器可读）与 `docs/eval/report.md`（本文件）。"
        "`data/` 是运行时数据，不在 git 里：换机器需带上 `data/` 下的各评测结果目录，否则无法复现。")
    add("各参数默认值与含义见 `python -m memserve.eval.report --help`。")
    add()
    return "\n".join(lines)
