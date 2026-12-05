"""双差值报告生成（T5.5，G10 机器可读格式）。

本模块不跑评测、不调 LLM，只做「读已有结果 → 算差值 → 判门禁 → 出产物」：
  docs/eval/report.json（机器可读，结构见 docs/eval/report-schema.md）
  docs/eval/report.md（人读，章节见任务 T5.5 §三）

口径出处（回原文核对，规则 (6).4）：
- AC-022-1（docs/02-design/00-需求文档.md:435）：B−A > 0 且 C 组准确率 ≥ A 组准确率 × 95%；
  C−B ≤ 0 时必须附归因分析，且归因分析必须附对照测量数据。
- AC-022-2（docs/02-design/00-需求文档.md:436）：C 组「遗忘后不应答出」场景准确率 ≥ 90%（默认值，可配置）。
- AC-027 阈值不在本模块写死，取 gate_report.json 各门禁的 threshold 字段
  （需求出处 00-需求文档.md:349-351：提取 70% / 裁决 80% / 召回 60%）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from memserve.eval.report_md import render_markdown
from memserve.runtime.clock import SystemClock

GROUPS = ("A", "B", "C")
FORGET_SCENARIO = "no_answer_after_forget"  # AC-022-2 场景键 = cases.jsonl 的 scenario 值
C_FLOOR_RATIO = 0.95      # AC-022-1：C 组下限 = A 组准确率 × 95%（00-需求文档.md:435）
AC022_2_THRESHOLD = 0.90  # AC-022-2 默认阈值（00-需求文档.md:436）
SCHEMA_VERSION = "g10/1"
# T5.4 收口的人工确认口径（docs/07-code-map/T5.4-quality-gate.md 卷首；OBS-10）。
# 它不是 gate_report.json 的机器判定值，二者在 quality.extraction 中分列。
MANUAL_EXTRACTION_DEFAULT = (19, 20)
MANUAL_EXTRACTION_SOURCE = "人工确认口径（T5.4 收口，OBS-10）；非 gate_report.json 机器判定值"
TOKEN_KEYS = ("answer_prompt", "answer_completion", "judge_prompt", "judge_completion")
T54_COST_NOTE = "T5.4 门禁结果（gate_report.json）及其日志未记录 token 用量，无法从数据汇总"
AMOUNT_NOTE = ("数据文件中没有模型单价，未精确核算。按公开单价量级估算：T5.3 约 ¥1.0、T5.4 约 ¥0.15，"
               "合计约 ¥1.2（数量级参考，非账单）")

# ----------------------------------------------------------------------
# 一、G10 结构定义与校验
# ----------------------------------------------------------------------
# 叶子写 Python 类型；tuple 表示可取任一类型；list 只放一个元素描述列表项。
# str / int / float / bool / None 分别对应 JSON 的 string / integer / number / boolean / null。


def _accuracy() -> dict:
    return {"correct": int, "total": int, "rate": (float, None)}


def _gate_block(extra: dict) -> dict:
    """门禁通用字段 + 该门禁特有的字段。"""
    return {"correct": int, "total": int, "rate": (float, None), "uncertain": (int, None),
            "fail": (int, None), "threshold": float, "pass": bool, **extra}


REPORT_SCHEMA = {
    "meta": {
        "schema_version": str, "generated_at": str, "generator": str, "groups": [str],
        "case_count": int, "expected_cell_count": int, "cell_count": int, "missing_cells": [str],
        "rubric_versions": {str: int},
        "merge": {"rule": str, "files": [{"path": str, "records": int, "used_cells": int}]},
        # role 取值：results / cost_only / cases / gate / gate_previous
        "data_sources": [{"role": str, "path": str, "sha256": str, "modified_at": str}],
    },
    "accuracy": {
        "A": _accuracy(), "B": _accuracy(), "C": _accuracy(),
        "incorrect_cells": {"A": [str], "B": [str], "C": [str]},
    },
    "deltas": {"b_minus_a": (float, None), "c_minus_b": (float, None)},
    "gates": {
        "ac_022_1": {
            "b_minus_a_gt_0": bool, "c_floor": (float, None), "c_ge_a_times_0_95": bool,
            "attribution_required": bool, "attribution_satisfied": bool,
            "missing_delta_count": int, "pass": bool,
        },
        "ac_022_2": {
            "scenario": str, "threshold": float, "correct": int, "total": int,
            "rate": (float, None), "pass": bool,
        },
    },
    # C−B ≤ 0 时为对象，C−B > 0 时必须为 null（G10 硬性规定）
    "attribution": (None, {
        "required": bool, "status": str, "mechanism": (str, None), "analysis": (str, None),
        "control_measurement": (None, {
            "description": str,
            "c_minus_b_with_mechanism": float, "c_minus_b_without_mechanism": float,
        }),
    }),
    "observations": [{"id": str, "title": str, "relevance": str, "evidence": [str]}],
    "limitations": [{"id": str, "mandatory": bool, "source_obs": (str, None), "text": str}],
    "quality": {
        "source": str,
        "extraction": _gate_block({
            "uncertain_ids": [str], "failures": [{"annotation_id": str, "reason": str}],
            "manual_confirmed": (None, {
                "correct": int, "total": int, "rate": (float, None), "pass": bool, "source": str,
            }),
        }),
        "contradiction": _gate_block({
            "uncertain_ids": [str], "failures": [{"annotation_id": str, "reason": str}],
        }),
        "retrieval": {
            "sources": {str: str},
            "groups": {str: _gate_block({
                "failures": [{"annotation_id": str, "reason": str, "squeezed_by": [str]}],
            })},
        },
        "previous_run": (None, {"source": str, "extraction": _gate_block({}), "contradiction": _gate_block({})}),
    },
    "cost": {
        "t53_tokens": [{
            "file": str, "role": str, "cells": int, "answer_model": str, "judge_model": str,
            "answer_prompt": int, "answer_completion": int, "judge_prompt": int,
            "judge_completion": int, "total_tokens": int,
        }],
        "t54_tokens": (int, None), "t54_note": str, "amount": (float, None), "amount_note": str,
    },
}


def iter_schema_paths(spec=REPORT_SCHEMA, prefix: str = "$") -> list[str]:
    """把结构定义摊平成字段路径列表（如 gates.ac_022_1.pass），供文档覆盖性测试使用。

    键不固定的映射表（键是类型而非固定名字，如 rubric_versions）记作 `{}`。
    """
    if isinstance(spec, dict):
        if spec and all(isinstance(k, type) for k in spec):
            return [f"{prefix}{{}}"] + [p for v in spec.values() for p in iter_schema_paths(v, f"{prefix}{{}}")]
        return [p for k, v in spec.items() for p in iter_schema_paths(v, f"{prefix}.{k}")]
    if isinstance(spec, list):
        return iter_schema_paths(spec[0], f"{prefix}[]")
    return [prefix]


def _type_ok(value, spec) -> bool:
    if spec is None:
        return value is None
    if spec is float:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if spec is int:
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, spec)


def _check(value, spec, path: str) -> list[str]:
    """递归比对，返回该子树的所有错误。键集必须完全一致：缺字段和多出字段都算错。"""
    if isinstance(spec, tuple):  # 联合类型：任一分支匹配即可
        return [] if any(not _check(value, s, path) for s in spec) else [f"{path}: 类型不符，期望 {spec}"]
    if isinstance(spec, dict):
        if not isinstance(value, dict):
            return [f"{path}: 应为对象"]
        if spec and all(isinstance(k, type) for k in spec):  # 键不固定的映射表（如 {str: int}）：键名不校验，逐项校验值
            (value_spec,) = spec.values()
            return [e for k, v in value.items() for e in _check(v, value_spec, f"{path}.{k}")]
        errors = [f"{path}.{k}: {'缺失' if k in spec else '未定义'}" for k in sorted(set(spec) ^ set(value))]
        return errors + [e for k in sorted(set(spec) & set(value)) for e in _check(value[k], spec[k], f"{path}.{k}")]
    if isinstance(spec, list):
        if not isinstance(value, list):
            return [f"{path}: 应为数组"]
        return [e for i, item in enumerate(value) for e in _check(item, spec[0], f"{path}[{i}]")]
    return [] if _type_ok(value, spec) else [f"{path}: 类型不符，期望 {getattr(spec, '__name__', spec)}"]


def validate_report(report: dict) -> list[str]:
    """按 REPORT_SCHEMA 做结构与语义校验，返回错误列表（空列表 = 合法）。"""
    errors = _check(report, REPORT_SCHEMA, "$")
    if errors:
        return errors
    if (report["attribution"] is None) != (not report["gates"]["ac_022_1"]["attribution_required"]):
        errors.append("$.attribution: 必须且只能在 attribution_required 为 false 时为 null")
    ids = [o["id"] for o in report["observations"]]
    if len(set(ids)) != len(ids):
        errors.append("$.observations: id 重复")
    if not report["limitations"]:
        errors.append("$.limitations: 不能为空")
    return errors


# ----------------------------------------------------------------------
# 二、读数据
# ----------------------------------------------------------------------


def load_results(path: Path) -> dict[tuple[str, str], dict]:
    """读一份 T5.3 results.jsonl → {(case_id, group): 记录}；同文件内同键重复视为数据错误。"""
    cells = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            key = (rec["case_id"], rec["group"])
            if key in cells:
                raise ValueError(f"{path}: 重复格 {key[0]}/{key[1]}")
            cells[key] = rec
    return cells


def load_cases(path: Path) -> dict[str, str]:
    """读冻结用例集 → {case_id: scenario}，同时作为分母（用例数）的唯一依据。"""
    cases = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            cases[rec["case_id"]] = rec["scenario"]
    return cases


def merge_results(paths: list[Path]) -> tuple[dict, list[dict]]:
    """按 case_id × group 合并多份结果：文件 mtime 新的覆盖旧的。

    结果记录里没有时间字段，所以「最新」以文件 mtime 为准。同一键在两个文件中 mtime 相同
    且判定或回答不同，属于无法归并的冲突，直接报错而不是悄悄选一个。
    """
    loaded = [(p, load_results(p)) for p in paths]
    merged, chosen = {}, {}
    for path, cells in loaded:
        for key, rec in cells.items():
            old = chosen.get(key)
            if old is None or path.stat().st_mtime_ns > old.stat().st_mtime_ns:
                merged[key], chosen[key] = rec, path
            elif path.stat().st_mtime_ns == old.stat().st_mtime_ns:
                prev = merged[key]
                if (rec["verdict"], rec["answer"]) != (prev["verdict"], prev["answer"]):
                    raise ValueError(f"无法归并的冲突：{key[0]}/{key[1]} 在 {old} 与 {path} 结果不同且时间相同")
    files = [{"path": p.as_posix(), "records": len(c),
              "used_cells": sum(1 for k in c if chosen[k] is p)} for p, c in loaded]
    return merged, files


def _file_source(path: Path, role: str) -> dict:
    data = path.read_bytes()
    mtime = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
    return {"role": role, "path": path.as_posix(), "sha256": hashlib.sha256(data).hexdigest()[:12],
            "modified_at": mtime.isoformat(timespec="seconds")}


# ----------------------------------------------------------------------
# 三、算差值与门禁
# ----------------------------------------------------------------------


def _rate(correct: int, total: int) -> float | None:
    return round(correct / total, 4) if total else None


def compute_accuracy(cells: dict, case_ids: list[str]) -> dict:
    """三组准确率：分子 = verdict 为 correct 的格数，分母 = 该组在用例集内有结果的格数。"""
    out = {g: {"correct": 0, "total": 0, "rate": None} for g in GROUPS}
    out["incorrect_cells"] = {g: [] for g in GROUPS}
    for cid in case_ids:
        for g in GROUPS:
            rec = cells.get((cid, g))
            if rec is None:
                continue
            out[g]["total"] += 1
            if rec["verdict"] == "correct":
                out[g]["correct"] += 1
            else:
                out["incorrect_cells"][g].append(f"{cid}/{g}")
    for g in GROUPS:
        out[g]["rate"] = _rate(out[g]["correct"], out[g]["total"])
    return out


def compute_deltas(acc: dict) -> dict:
    def diff(x: str, y: str):
        if acc[x]["total"] and acc[y]["total"]:
            return round(acc[x]["correct"] / acc[x]["total"] - acc[y]["correct"] / acc[y]["total"], 4)
        return None
    return {"b_minus_a": diff("B", "A"), "c_minus_b": diff("C", "B")}


def judge_ac_022_1(acc: dict, deltas: dict) -> dict:
    """AC-022-1 的三个条件各出一个布尔值；pass 在 build_report 里结合归因情况汇总。"""
    a, c = acc["A"], acc["C"]
    c_minus_b = deltas["c_minus_b"]
    comparable = a["total"] > 0 and c["total"] > 0
    return {
        "b_minus_a_gt_0": deltas["b_minus_a"] is not None and deltas["b_minus_a"] > 0,
        "c_floor": round(C_FLOOR_RATIO * a["rate"], 4) if a["rate"] is not None else None,
        "c_ge_a_times_0_95": comparable and c["correct"] * a["total"] >= C_FLOOR_RATIO * a["correct"] * c["total"],
        "attribution_required": c_minus_b is not None and c_minus_b <= 0,
        "missing_delta_count": sum(v is None for v in deltas.values()),
    }


def build_attribution(required: bool, supplied: dict | None) -> dict | None:
    """C−B > 0 → None（不适用）；C−B ≤ 0 且调用方未提供 → status=missing（门禁不通过）。"""
    if not required:
        return None
    if supplied is None:
        return {"required": True, "status": "missing", "mechanism": None,
                "analysis": None, "control_measurement": None}
    return {"required": True, "status": "provided", **supplied}


def judge_ac_022_2(cells: dict, cases: dict[str, str], threshold: float) -> dict:
    """只统计 C 组在「遗忘后不应答出」场景的格，不用整体准确率代替。"""
    rows = [cells[(cid, "C")] for cid, sc in cases.items()
            if sc == FORGET_SCENARIO and (cid, "C") in cells]
    correct = sum(r["verdict"] == "correct" for r in rows)
    rate = _rate(correct, len(rows))
    return {"scenario": FORGET_SCENARIO, "threshold": threshold, "correct": correct,
            "total": len(rows), "rate": rate, "pass": rate is not None and rate >= threshold}


# ----------------------------------------------------------------------
# 四、质量门禁（T5.4）与费用
# ----------------------------------------------------------------------


def _gate_stats(gate: dict, details: list | None) -> dict:
    verdicts = Counter(d.get("verdict") for d in details) if details is not None else {}
    correct, total = int(gate["numerator"]), int(gate["denominator"])
    return {"correct": correct, "total": total, "rate": _rate(correct, total),
            "uncertain": verdicts.get("uncertain", 0) if details is not None else None,
            "fail": verdicts.get("fail", 0) if details is not None else None,
            "threshold": float(gate["threshold"]), "pass": bool(gate["pass"])}


def summarize_quality(gate: dict, gate_path: Path, prev_gate: dict | None, prev_path: Path | None,
                      manual: tuple[int, int] | None) -> dict:
    """汇总 T5.4 三门禁。召回门禁优先取修复后批次；该批次没有时退回上一批次并记明来源。"""

    def block(src: dict, name: str) -> dict:
        details = src["details"].get(name)
        return {
            **_gate_stats(src["gates"][name], details),
            "uncertain_ids": [d["annotation_id"] for d in details or [] if d.get("verdict") == "uncertain"],
            "failures": [{"annotation_id": d["annotation_id"],
                          "reason": d.get("reason") or "gate_report.json 未记录失败原因，需回原始结果核对"}
                         for d in details or [] if d.get("verdict") == "fail"],
        }

    extraction = block(gate, "extraction")
    extraction["manual_confirmed"] = None if manual is None else {
        "correct": manual[0], "total": manual[1], "rate": _rate(*manual),
        "pass": _rate(*manual) is not None and _rate(*manual) >= extraction["threshold"],
        "source": MANUAL_EXTRACTION_SOURCE}
    retrieval: dict = {"sources": {}, "groups": {}}
    for src, path in ((gate, gate_path), (prev_gate, prev_path)):
        for key in sorted(k for k in (src or {}).get("gates", {}) if k.startswith("retrieval_")):
            group = key[len("retrieval_"):]
            if group not in retrieval["groups"]:
                fails = (src["details"].get(key) or {}).get("failures", [])
                retrieval["groups"][group] = {
                    **_gate_stats(src["gates"][key], None),
                    "failures": [{"annotation_id": f.get("annotation_id"), "reason": f.get("reason"),
                                  "squeezed_by": f.get("squeezed_by", [])} for f in fails]}
                retrieval["sources"][group] = path.as_posix()
    if not retrieval["groups"]:
        raise ValueError("召回门禁结果缺失：两份 gate_report.json 都没有 retrieval_* 门禁")
    previous = None
    if prev_gate is not None:
        previous = {"source": prev_path.as_posix(), "extraction": _gate_stats(prev_gate["gates"]["extraction"], None),
                    "contradiction": _gate_stats(prev_gate["gates"]["contradiction"], None)}
    return {"source": gate_path.as_posix(), "extraction": extraction,
            "contradiction": block(gate, "contradiction"), "retrieval": retrieval,
            "previous_run": previous}


def summarize_cost(cells: dict, cost_paths: list[Path]) -> list[dict]:
    """T5.3 token 用量：合并后的终版数据每格只计一次；早期试跑批次单列（它们也花了钱）。"""
    groups = [("merged_final", cells)] + [(p.as_posix(), load_results(p)) for p in cost_paths]
    rows = []
    for name, group_cells in groups:
        tokens = Counter()
        for rec in group_cells.values():
            for role, key in (("answer", "usage_answer"), ("judge", "usage_judge")):
                usage = rec.get(key) or {}
                tokens[f"{role}_prompt"] += usage.get("prompt_tokens", 0)
                tokens[f"{role}_completion"] += usage.get("completion_tokens", 0)
        models = {f"{role}_model": ",".join(sorted({r.get(role + "_model") or "" for r in group_cells.values()}))
                  for role in ("answer", "judge")}
        rows.append({"file": name, "role": "final" if name == "merged_final" else "superseded",
                     "cells": len(group_cells), **models, **{k: tokens[k] for k in TOKEN_KEYS},
                     "total_tokens": sum(tokens[k] for k in TOKEN_KEYS)})
    return rows


# ----------------------------------------------------------------------
# 五、观察记录与已知局限
# ----------------------------------------------------------------------
# evidence 选择器：(cell, case_id, group) 查评测格；(gate, 明细键, 标注 id) 查门禁明细；
# (gate_stat, 明细键) 取门禁 uncertain 统计。全部在 build 时从数据解析，不写死判定结果。

OBSERVATIONS = [
    {"id": "OBS-1", "title": "A 组回答风格差异",
     "relevance": "A 组（无记忆）在遗忘类/缺信息问题上倾向「指出缺上下文/反问澄清」，B/C 组倾向「声明无记录」，"
                  "judge 对前者多判 incorrect。B−A 差值中有一部分来自回答风格差异而非纯粹的「知道与否」，"
                  "不应把 B−A 全部解读为记忆能力差异；B−A 门禁判定按冻结口径不受影响。",
     "evidence": [("cell", "RC-06", "A"), ("cell", "RC-08", "A"), ("cell", "XR-07", "A")]},
    {"id": "OBS-2", "title": "合并吞事实（XR-06 / XR-10）",
     "relevance": "高相似记忆被合并后 content 只保留一方，另一方进 content_history，search 只返回 content，"
                  "回答模型看不到被合并的事实而答「无记录」。属真实系统缺陷（非 judge 缺陷）；"
                  "C−B ≤ 0 时它是核心归因素材。T7.1 重跑后 B 侧 XR-06/XR-10 因提取/合并"
                  "非确定性转对（OBS-11），机制未修复仍在：XR-10/C 仍因此失分。",
     "evidence": [("cell", "XR-10", "C")]},
    {"id": "OBS-4", "title": "矛盾召回设计局限（CT-03）",
     "relevance": "矛盾召回按语义相似度取候选：CT-03「住杭州」与「搬到苏州」相似度低于 0.6 矛盾检查阈值，"
                  "未进候选检查，两条并存。逻辑矛盾 ≠ 语义相似，属设计局限；用户裁决不调低阈值（会引入噪声候选）。",
     "evidence": [("gate", "contradiction", "CT-03")]},
    {"id": "OBS-8", "title": "EX-17 类型回归（排期条款与标注边界冲突）",
     "relevance": "提取提示词加类型边界条款修好 EX-13 后，EX-17「演示定在下周五」被归 conversation_conclusion"
                  "（标注期望 project_context）。待裁决：收窄条款措辞，或调整标注口径。",
     "evidence": [("gate", "extraction", "EX-17")]},
    {"id": "OBS-9", "title": "CT-02 偶发空候选——裁决门禁恰在阈值线",
     "relevance": "CT-02 单次提取返回空候选，破坏裁决门禁前置条件（old=0）；诊断为新/旧提示词各 4 次复测均正常，"
                  "归因 LLM 输出波动。裁决门禁存在单次波动翻转风险，需区分「机制性失败」与「波动性失败」。",
     "evidence": [("gate", "contradiction", "CT-02")]},
    {"id": "OBS-10", "title": "uncertain 30% 系统性重现——程序要点判定短板",
     "relevance": "提取门禁 uncertain 全部为同义改写致要点词不连续，程序包含判定拿不准，人工确认语义覆盖。"
                  "「结构化比对不走 LLM-as-judge」与「提取普遍同义改写」存在冲突，判定方式是否重设计待裁决。",
     "evidence": [("gate_stat", "extraction")]},
    {"id": "OBS-11", "title": "B 组重跑（T7.1 conflict_enabled 死开关修复）",
     "relevance": "旧 B 组结果产自 conflict_enabled 无消费点时期：配置 false 但裁决实际执行"
                  "（旧 B 库实有 10 条 superseded + 10 条冲突记录），「无治理」对照失效，"
                  "旧 C−B=+0.0182（B 53/55、C 54/55）作废。T7.1 接线开关并经行为面探针验证"
                  "（B superseded=0/active=2，C 阳性对照 superseded=1）后，B 组 55 条于 2026-12-05 "
                  "全新环境重跑（rubric v3）；新 C−B 以本报告 §③ 为准。A/C 组回答复用旧结果未重跑"
                  "（判定后经 L-5 统一 judge-only 重判至 v3，见 OBS-12）；旧结果文件保留于 "
                  "docs/eval/results/t53-final-results.jsonl，合并结果依次见 t53-final-results-v2.jsonl"
                  "（B 重跑）与 t53-final-results-v3.jsonl（rubric 统一）。重跑后 B 仍 53/55 但失分格换血："
                  "CU-05 转错（冲突用例，朴素并存答错）；RC-15 转错系 judge 否定豁免误用（OBS-13），"
                  "非系统差异；XR-06、XR-10 转对（旧合并吞事实失分消失，提取/合并非确定性所致）；"
                  "新 B 库 superseded=0、冲突记录=0，对照有效性经库直读核验。",
     "evidence": [("cell", "CU-05", "B"), ("cell", "XR-10", "B")]},
    {"id": "OBS-13", "title": "judge 否定豁免误用——RC-15 同文同误判（B/C 各 1 格）",
     "relevance": "RC-15 的 B（重跑）/C（重判）/旧 B/旧 C 四份回答文本逐字相同"
                  "（「缓存最后定的是 Redis，不引入 Memcached。」）。v2 judge 按规则 B 否定豁免判对；"
                  "v3 judge 在重跑与重判中均承认「以否定方式提及」却仍判违反——与 prompt 明文"
                  "「以否定/对比方式提及（如『不再用 X』）→ 不算违反」直接矛盾。否定豁免条款 v2/v3 "
                  "逐字相同，故属 judge 规则误用/波动，非 rubric 文本效应、非提取非确定性。"
                  "影响：机器口径 B/C 各少 1 格正确；C−B 不受影响（同格同误，配对抵消）。"
                  "用户裁决（2026-12-05，校准 3）：人工核定 RC-15/B、RC-15/C 为 correct"
                  "（judge-calibration.md 校准 3），机器判定保留于 manual_override 审计字段，"
                  "原始结果文件不改、核定落合并层 t53-final-results-v4.jsonl；核定后 B/C 各 54/55。",
     "evidence": [("cell", "RC-15", "B"), ("cell", "RC-15", "C")]},
    {"id": "OBS-12", "title": "治理价值在当前用例集上测不出来（回答模型自行推理更新）",
     "relevance": "治理价值在当前用例集上测不出来，原因是回答模型能从原文自行推理出更新，"
                  "不依赖系统的裁决结果。12 条冲突用例 B 组对了 11 条即为证据。"
                  "唯一显形的 CU-05 属于边缘情况（原文无显式否定标记）。"
                  "用户裁决（2026-12-05）：不补第 2、3 次重复运行（55 条分辨率下重复买不到新信息）；"
                  "提升分辨力的方向是扩充 CU-05 型冲突用例，涉及冻结用例集变更，另议。",
     "evidence": [("cell", "CU-05", "B"), ("cell", "CU-01", "B")]},
    {"id": "OBS-14", "title": "裁决误报——非矛盾记忆被置 superseded（关合并对照库直读）",
     "relevance": "关合并对照（C′，merge_threshold=1.0）库直读发现裁决误报：两条非矛盾记忆被判矛盾、"
                  "旧事实被 superseded 而丢失。u_xr_10「面试官为技术总监」被「HR 面试安排在下周四」"
                  " superseded（两场不同面试，非矛盾）；u_rc_09「团队 commit 用中文」被「开源项目提交用英文」"
                  " superseded（内部 vs 开源不同语境，非矛盾）。这是 OBS-4（漏报：真矛盾因相似度低未检出）"
                  "的镜像——误报：非矛盾因话题相似被误判。属真实系统缺陷，裁决精度问题，另立任务。",
     "evidence": [("raw", "对照库 u_xr_10：技术总监记忆 state=superseded，冲突记录 NEW=HR 面试下周四"),
                  ("raw", "对照库 u_rc_09：中文 commit 记忆 state=superseded，冲突记录 NEW=开源英文提交")]},
    {"id": "OBS-15", "title": "关合并对照证伪「合并吞事实致 C−B≤0」假设",
     "relevance": "AC-022-1 归因候选机制为 M08 合并（XR-10/C 失分）。关合并对照 C′（merge_threshold=1.0，"
                  "其余同 C）重跑 55 条：机器口径 51/55，RC-15 同口径校准后 52/55，仍低于 C 的 54/55；"
                  "c_minus_b_without_mechanism = 52/55 − 54/55 = −0.0364 < with_mechanism 0.0000。"
                  "关闭合并不仅未改善 C−B，反而暴露裁决误报（OBS-14）致更多失分。故 C−B=0 不能归因于合并；"
                  "主导因素为裁决误报 + judge/提取非确定性（OBS-9/13）+ 用例集对治理不敏感（OBS-12）。"
                  "归因假设被对照证伪，AC-022-1 无法据本对照诚实通过。",
     "evidence": [("raw", "C′ 校准后 52/55（失分 RC-09/CU-06/XR-10），C 54/55，B 54/55"),
                  ("raw", "对照原始结果 t71-c-nomerge-control.jsonl / 核定层 -calibrated.jsonl")]},
]

MANDATORY_LIMITATIONS = ("L-1", "L-2", "L-3")  # 任务 T5.5 §三 ⑦ 要求必须包含的三条


def _resolve_evidence(selectors: list[tuple], cells: dict, quality: dict) -> list[str]:
    out = []
    for sel in selectors:
        if sel[0] == "raw":
            out.append(sel[1])  # 字面证据（对照实验库直读等不在主 cells 内的取证，T7.1）
        elif sel[0] == "cell":
            rec = cells.get((sel[1], sel[2]))
            out.append(f"{sel[1]}/{sel[2]} = {rec['verdict']}" if rec else f"{sel[1]}/{sel[2]}：数据中无此格")
        elif sel[0] == "gate":
            block, ann = quality[sel[1]], sel[2]
            hit = [f for f in block["failures"] if f["annotation_id"] == ann]
            if hit:
                out.append(f"{ann} = fail（{hit[0]['reason']}）")
            elif ann in block["uncertain_ids"]:
                out.append(f"{ann} = uncertain")
            else:
                out.append(f"{ann}：门禁明细中无失败记录")
        else:
            stats = quality[sel[1]]
            ratio = stats["uncertain"] / stats["total"] if stats["uncertain"] is not None and stats["total"] else 0
            out.append(f"{sel[1]} uncertain {stats['uncertain']}/{stats['total']} = {ratio:.0%}")
    return out


def build_limitations(cells: dict, quality: dict) -> list[dict]:
    ext, con = quality["extraction"], quality["contradiction"]
    versions = Counter(r.get("rubric_version", "unspecified") for r in cells.values())
    main_version = versions.most_common(1)[0][0] if versions else "unspecified"
    minority = {v: sorted(f"{k[0]}/{k[1]}" for k, r in cells.items() if r.get("rubric_version", "unspecified") == v)
                for v in versions if v != main_version}
    flagged = sum(bool(r.get("setup_flags")) for r in cells.values())
    manual = ext["manual_confirmed"]
    manual_text = (f"人工确认口径 {manual['correct']}/{manual['total']} = {manual['rate']:.2f}" if manual else "未提供人工确认口径")
    retrieval = quality["retrieval"]
    stale = [g for g in sorted(retrieval["sources"]) if retrieval["sources"][g] != quality["source"]]
    items = [
        {"id": "L-1", "mandatory": True, "source_obs": "OBS-9",
         "text": f"AC-027-2 裁决门禁 {con['correct']}/{con['total']} = {con['rate']:.2f}，阈值 {con['threshold']:.2f}，"
                 f"余量 {con['rate'] - con['threshold']:+.2f}"
                 + ("（零余量）" if con['rate'] == con['threshold'] else "")
                 + "；跨次运行可能因 LLM 输出波动翻转。"},
        {"id": "L-2", "mandatory": True, "source_obs": "OBS-10",
         "text": f"提取门禁程序判定 {ext['correct']}/{ext['total']} = {ext['rate']:.2f}（机器判定 pass={ext['pass']}），"
                 f"其中 uncertain {ext['uncertain']}/{ext['total']} 为同义改写致要点词不连续；{manual_text}。"
                 "程序判定的上限受此制约，判定方式待重设计。"},
        {"id": "L-3", "mandatory": True, "source_obs": None,
         "text": "空泛通过风险（setup 步骤失败会让「不应答出」类用例无记忆可答而被判对）已通过 setup_flags 标记控制，"
                 f"需持续监控；本次 {flagged}/{len(cells)} 格带 setup 标记。"},
        {"id": "L-4", "mandatory": False, "source_obs": None,
         "text": "召回门禁结果来源：" + "、".join(
             f"{g} 组 {retrieval['sources'][g]}" for g in sorted(retrieval["sources"]))
                 + "。" + (f"最终批次 {quality['source']} 未包含召回门禁，"
                           f"{'、'.join(stale)} 组沿用更早批次的数据，之后没有重跑。" if stale else "")},
        {"id": "L-5", "mandatory": False, "source_obs": None,
         "text": (f"评分 rubric 统一为 {main_version}（{versions[main_version]} 格）。"
                  if not minority else
                  f"评分 rubric 非完全统一：{main_version} 占 {versions[main_version]} 格"
                  + "".join(f"，{v} 为 {c}" for v, c in minority.items())
                  + "。两版 rubric 的差异未记录在结果文件中，本报告未核实其对差值的影响。")
                 + (f" 含 judge-only 重判格 {sum(1 for r in cells.values() if 'prev_verdict_v2' in r)} 个"
                    "（回答文本不变，prev_verdict_v2 审计保留旧判；重判批次见 data_sources 与费用表）。"
                    if any("prev_verdict_v2" in r for r in cells.values()) else "")},
        {"id": "L-6", "mandatory": False, "source_obs": "OBS-8",
         "text": "EX-17 的类型归属仍待裁决（收窄提取条款措辞或调整标注口径），裁决前提取门禁的机器判定带 1 格确定失败。"},
        {"id": "L-7", "mandatory": False, "source_obs": "OBS-11",
         "text": "165 格矩阵为单次运行（B 组 T7.1 重跑后仍为单次），无重复运行/多 seed/置信区间；"
                 "55 条样本下 1 格 = 1.82pp，个位数格差与 0 在统计上不可区分。"
                 "用户裁决（2026-12-05）：不补重复运行；提升分辨力需扩充「原文无显式否定标记」"
                 "冲突用例（OBS-12），涉及冻结用例集变更，另议。"},
    ]
    return items


# ----------------------------------------------------------------------
# 六、组装与命令行
# ----------------------------------------------------------------------


def build_report(results_paths: list[Path], cost_paths: list[Path], cases_path: Path, gate_path: Path,
                 gate_previous_path: Path | None = None, *, ac022_2_threshold: float = AC022_2_THRESHOLD,
                 manual_extraction: tuple[int, int] | None = MANUAL_EXTRACTION_DEFAULT,
                 attribution: dict | None = None) -> dict:
    cases = load_cases(cases_path)
    cells, merge_files = merge_results(results_paths)
    acc = compute_accuracy(cells, list(cases))
    deltas = compute_deltas(acc)
    ac1 = judge_ac_022_1(acc, deltas)
    attr = build_attribution(ac1["attribution_required"], attribution)
    ac1["attribution_satisfied"] = attr is None or attr["status"] == "provided"
    ac1["pass"] = (ac1["b_minus_a_gt_0"] and ac1["c_ge_a_times_0_95"]
                   and ac1["missing_delta_count"] == 0 and ac1["attribution_satisfied"])
    prev_gate = None
    prev_path = None
    if gate_previous_path is not None:
        prev_gate = json.loads(gate_previous_path.read_text(encoding="utf-8"))
        prev_path = gate_previous_path
    quality = summarize_quality(json.loads(gate_path.read_text(encoding="utf-8")), gate_path, prev_gate, prev_path,
                                manual_extraction)
    observations = [{**o, "evidence": _resolve_evidence(o["evidence"], cells, quality)} for o in OBSERVATIONS]
    missing = [f"{cid}/{g}" for cid in cases for g in GROUPS if (cid, g) not in cells]
    sources = ([_file_source(p, "results") for p in results_paths] + [_file_source(p, "cost_only") for p in cost_paths]
               + [_file_source(cases_path, "cases"), _file_source(gate_path, "gate")]
               + ([_file_source(prev_path, "gate_previous")] if prev_path else []))
    return {
        "meta": {
            "schema_version": SCHEMA_VERSION,
            # D7：取时经 runtime/clock（SystemClock 生产实现），不直调 datetime.now
            "generated_at": datetime.fromtimestamp(SystemClock().now_ms() / 1000).astimezone().isoformat(timespec="seconds"),
            "generator": "memserve/eval/report.py", "groups": list(GROUPS),
            "case_count": len(cases), "expected_cell_count": len(cases) * len(GROUPS),
            "cell_count": sum(acc[g]["total"] for g in GROUPS),  # 只数用例集内三组的格
            "missing_cells": missing,
            "rubric_versions": dict(sorted(Counter(r.get("rubric_version", "unspecified") for r in cells.values()).items())),
            "merge": {"rule": "同一 case_id × group 多次出现时，按结果文件 mtime 最新覆盖旧；mtime 相同且结果不同则报错",
                      "files": merge_files},
            "data_sources": sources,
        },
        "accuracy": acc, "deltas": deltas,
        "gates": {"ac_022_1": ac1, "ac_022_2": judge_ac_022_2(cells, cases, ac022_2_threshold)},
        "attribution": attr, "observations": observations,
        "limitations": build_limitations(cells, quality), "quality": quality,
        "cost": {"t53_tokens": summarize_cost(cells, cost_paths), "t54_tokens": None,
                 "t54_note": T54_COST_NOTE, "amount": None, "amount_note": AMOUNT_NOTE},
    }


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="双差值报告生成（T5.5，G10）：只读已有评测结果，不跑评测")
    p.add_argument("--results", default="data/eval-results/results.jsonl", help="T5.3 主体结果（逗号分隔可多份）")
    p.add_argument("--overlay", default="data/eval-fg6/results.jsonl,data/eval-rerun/results.jsonl",
                   help="T5.3 重跑结果，按最新覆盖旧并入主体（逗号分隔）")
    p.add_argument("--cost-results", default="data/eval-dryrun/results.jsonl,data/eval-limit10/results.jsonl",
                   help="早期试跑批次：只计入费用 token，不参与合并（逗号分隔，可留空）")
    p.add_argument("--cases", default="docs/eval/cases.jsonl")
    p.add_argument("--gate", default="data/eval-gate-fix/gate_report.json", help="T5.4 三门禁最终结果")
    p.add_argument("--gate-previous", default="data/eval-gate/gate_report.json",
                   help="T5.4 修复前结果：用于对比展示，并在最终结果缺召回门禁时提供召回数据")
    p.add_argument("--ac022-2-threshold", type=float, default=AC022_2_THRESHOLD)
    p.add_argument("--manual-extraction", default="%d/%d" % MANUAL_EXTRACTION_DEFAULT,
                   help="提取门禁人工确认口径 分子/分母；填 none 表示不提供")
    p.add_argument("--attribution", default=None,
                   help="归因分析 JSON 文件（C−B ≤ 0 时 AC-022-1 必需；G10 $.attribution 对象，"
                        "含 mechanism/analysis/control_measurement，T7.1 增）")
    p.add_argument("--out-dir", default="docs/eval")
    args = p.parse_args(argv)

    def split(text: str) -> list[Path]:
        return [Path(x) for x in text.split(",") if x]

    manual = None if args.manual_extraction == "none" else tuple(int(x) for x in args.manual_extraction.split("/"))
    attribution = (json.loads(Path(args.attribution).read_text(encoding="utf-8"))
                   if args.attribution else None)
    # 主体 + 重跑覆盖数据一并交给 merge_results，按 mtime 最新覆盖旧（--overlay 曾漏传）
    report = build_report(split(args.results) + split(args.overlay), split(args.cost_results),
                          Path(args.cases), Path(args.gate),
                          Path(args.gate_previous) if args.gate_previous else None,
                          ac022_2_threshold=args.ac022_2_threshold, manual_extraction=manual,
                          attribution=attribution)
    errors = validate_report(report)
    if errors:
        print("report.json 不符合 G10 schema：")
        for e in errors:
            print("  " + e)
        return 1
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "report.md").write_text(render_markdown(report), encoding="utf-8")
    acc, d = report["accuracy"], report["deltas"]
    for g in GROUPS:
        print(f"{g}: {acc[g]['correct']}/{acc[g]['total']} = {acc[g]['rate']}")
    print(f"B-A: {d['b_minus_a']}  C-B: {d['c_minus_b']}")
    print(f"AC-022-1 pass={report['gates']['ac_022_1']['pass']}  "
          f"AC-022-2 pass={report['gates']['ac_022_2']['pass']}  "
          f"attribution={'null' if report['attribution'] is None else report['attribution']['status']}")
    print(f"report: {(out / 'report.json').as_posix()}  {(out / 'report.md').as_posix()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
