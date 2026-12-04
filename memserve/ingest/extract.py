"""M06 候选校验与归一化（T2.6，纯函数——不依赖 worker/M04/M17，可独立单测）。

输入：M05 透传的原始候选列表（未校验）；输出：合法候选列表（入库契约形态）。

契约出处（CLAUDE.md 规则 6 核对）：
- 入库候选必含 type/content/importance/source_ref 四字段 + 可选 tags
  （00-需求文档.md:160 AC-003-1；01-功能模块梳理.md:96 候选产出契约）；
- type 恰 3 枚举（00-需求文档.md:162 AC-003-3）；
- importance：LLM 输出 0~100 整数，除以 100 归一（00-需求文档.md:158）；
  归一后 >= 阈值（默认 0.4 可配）通过、< 阈值丢弃（AC-003-2 :161）；
  **超范围（负数/>100）拒绝该候选，不 clamp**（clamp 伪造数据；拒绝并记日志，2026-12-04 裁决）；
- tags 可选，去重保序后**截断到 auto_tags_max（默认 5），不报错**
  （AC-015-1 只约束入库结果 0..5，00-需求文档.md:293 / 配置 #21 :482；截断选择已落代码地图）；
- source_ref 生成（01:94 M06 职责）：原始形态接受 source_quote（LLM 来源句，
  T2.1 提示词口径）或 source_ref（AC 注入形态）；输出统一为完整结构
  {session_id, message_locator, snippet, resolvable, expired_at}（03 §2.7），
  session_id 恒 = task_id（03 §8.1 Q2）；snippet 须为 messages[i].text 子串（AC-003-4 回查）。

拒绝与丢弃均记日志（logger=memserve.extract，reason 区分），不抛异常——
单条候选非法不影响其余候选（AC-003-1：5 候选中 1 完整者入库）。
"""

from __future__ import annotations

import logging
import re

log = logging.getLogger("memserve.extract")

# 00-需求文档.md:162（AC-003-3 三元枚举；与 migrations.py memories.type CHECK 同源）
MEMORY_TYPES = ("preference_identity", "project_context", "conversation_conclusion")
_LOCATOR_RE = re.compile(r"^msg\[(\d+)\]$")  # 03 §2.7 message_locator 形态
_EPS = 1e-9  # 阈值比较容差（database_rules §6.4：分数禁等值比较）


def _reject(idx: int, reason: str, detail: str = "") -> None:
    log.warning("候选拒绝", extra={"fields": {
        "candidate_index": idx, "reason": reason, "detail": detail[:120],
    }})


def _build_source_ref(raw: dict, idx: int, task_id: str, messages: list) -> dict | None:
    """来源句/注入 source_ref → 完整 source_ref（可回查，AC-003-4）；不可定位 → None。"""
    injected = raw.get("source_ref")
    if isinstance(injected, dict):
        loc = injected.get("message_locator")
        m = _LOCATOR_RE.match(loc) if isinstance(loc, str) else None
        if m is None or int(m.group(1)) >= len(messages):
            _reject(idx, "source_ref_locator_invalid", repr(loc))
            return None
        i = int(m.group(1))
        text = messages[i].get("text", "")
        snippet = injected.get("snippet")
        if snippet is not None and (not isinstance(snippet, str) or snippet not in text):
            _reject(idx, "source_ref_snippet_not_substring", repr(snippet))
            return None
        # session_id 恒 = task_id（Q2）；注入值被覆写；resolvable 由定位成功保证
        return {"session_id": task_id, "message_locator": loc, "snippet": snippet,
                "resolvable": True, "expired_at": None}
    quote = raw.get("source_quote")
    if isinstance(quote, str) and quote:
        for i, msg in enumerate(messages):
            if quote in msg.get("text", ""):
                return {"session_id": task_id, "message_locator": f"msg[{i}]",
                        "snippet": quote, "resolvable": True, "expired_at": None}
        _reject(idx, "source_quote_not_found", quote)
        return None
    _reject(idx, "missing_source", "source_quote 与 source_ref 均缺失")
    return None


def _validate_one(raw, idx: int, task_id: str, messages: list,
                  threshold: float, tags_max: int) -> dict | None:
    if not isinstance(raw, dict):
        _reject(idx, "not_object", type(raw).__name__)
        return None
    mtype = raw.get("type")
    if mtype not in MEMORY_TYPES:
        _reject(idx, "type_invalid", repr(mtype))
        return None
    content = raw.get("content")
    if not isinstance(content, str) or not content.strip():
        _reject(idx, "content_empty", repr(content))
        return None
    importance = raw.get("importance")
    if isinstance(importance, bool) or not isinstance(importance, int):
        _reject(idx, "importance_not_integer", repr(importance))
        return None
    if not 0 <= importance <= 100:
        # 超范围拒绝，不 clamp（2026-12-04 裁决：clamp 伪造数据）
        _reject(idx, "importance_out_of_range", repr(importance))
        return None
    normalized = importance / 100
    if normalized < threshold - _EPS:
        log.info("候选低于写入阈值丢弃", extra={"fields": {
            "candidate_index": idx, "reason": "below_threshold",
            "importance": normalized, "threshold": threshold,
        }})
        return None
    tags = raw.get("tags", [])
    if not isinstance(tags, list) or any(not isinstance(t, str) for t in tags):
        _reject(idx, "tags_invalid", repr(tags))
        return None
    tags = list(dict.fromkeys(tags))[:tags_max]  # 去重保序 + 截断不报错（AC-015-1）
    source_ref = _build_source_ref(raw, idx, task_id, messages)
    if source_ref is None:
        return None
    return {"type": mtype, "content": content, "importance": normalized,
            "tags": tags, "source_ref": source_ref}


def extract_valid_candidates(raw_candidates: list, *, task_id: str, messages: list,
                             importance_threshold: float, auto_tags_max: int) -> list[dict]:
    """纯函数入口：原始候选 → 合法候选（归一 importance / 截断 tags / 生成 source_ref）。

    消费方：worker._process（校验后交 CandidateHandler）；单测直接调用。
    """
    if not isinstance(raw_candidates, list):
        _reject(-1, "candidates_not_list", type(raw_candidates).__name__)
        return []
    valid = []
    for idx, raw in enumerate(raw_candidates):
        out = _validate_one(raw, idx, task_id, messages, importance_threshold, auto_tags_max)
        if out is not None:
            valid.append(out)
    return valid