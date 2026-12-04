"""serialize 构造器契约单测（T3.7 任务 §三）：输出 key 集合恰好等于契约字段集合。

防「字段悄悄漂移」的唯一手段：多一个少一个都失败；超集输入不得透传多余字段。
期望集合在本文件硬编码并标注出处（规则 (6).4：schema/契约变更时同步排查）。
"""

from __future__ import annotations

import pytest

from memserve.adapters import serialize as sz

# 期望字段集（出处：00-需求文档.md:246 / 04-API接口设计.md:321,168 / 00:341 /
# openapi.yaml:1017-1018,1157-1158 / 04 §2.17/2.18）
SIX = {"memory_id", "content", "type", "importance", "score", "source_ref"}
FIVE = {"memory_id", "content", "type", "importance", "source_ref"}
SEVEN = {"status", "retry_count", "next_retry_at", "error_type", "created_at",
         "lease_expires_at", "last_error_at"}
SIXTEEN = {
    "memory_id", "namespace", "user_id", "agent_id", "type", "content", "content_history",
    "importance", "tags", "state", "created_at", "last_seen_at", "source_ref",
    "source_task_id", "conflict_ref", "state_changed_at",
}
ELEVEN = {"memory_id", "namespace", "user_id", "agent_id", "type", "content", "importance",
          "tags", "state", "created_at", "last_seen_at"}
TEN = {"task_id", "namespace", "user_id", "agent_id", "status", "retry_count",
       "error_type", "last_error_at", "created_at", "retain_until"}
SOURCE_SEVEN = {"memory_id", "source_ref", "source_task_id", "task_status",
                "retain_until", "messages", "expired"}


def _row(fields):
    """构造含全部契约字段 + 2 个多余字段的行（多余字段不得透传）。"""
    r = {f: f"v_{f}" for f in fields}
    r["secret_internal"] = "不得泄露"
    r["new_column"] = "新加列不得自动泄露"
    return r


def test_search_item_exact_six():
    out = sz.search_item(_row(SIX))
    assert set(out) == SIX  # 不多不少


def test_core_item_exact_five():
    assert set(sz.core_item(_row(FIVE))) == FIVE  # 无 score（D-A1）


def test_task_data_exact_seven():
    assert set(sz.task_data(_row(SEVEN))) == SEVEN


def test_memory_detail_exact_sixteen():
    assert set(sz.memory_detail(_row(SIXTEEN))) == SIXTEEN  # 含 state_changed_at（04:168）


def test_memory_summary_exact_eleven():
    assert set(sz.memory_summary(_row(ELEVEN))) == ELEVEN


def test_task_summary_exact_ten_no_messages():
    row = _row(TEN)
    row["messages"] = [{"role": "user", "text": "原文不得进列表"}]
    out = sz.task_summary(row)
    assert set(out) == TEN and "messages" not in out


def test_source_data_exact_seven():
    assert set(sz.source_data(_row(SOURCE_SEVEN))) == SOURCE_SEVEN


def test_add_accepted_structure():
    out = sz.add_accepted("T" * 26)
    assert out == {"task_id": "T" * 26, "status": "accepted"}  # AC-001-3


def test_search_data_items_constructed():
    out = sz.search_data([_row(SIX), _row(SIX)], degraded=True)
    assert set(out) == {"results", "degraded"} and out["degraded"] is True
    assert all(set(r) == SIX for r in out["results"])


def test_core_data_items_constructed():
    out = sz.core_data([_row(FIVE)], token_count=42)
    assert set(out) == {"memories", "token_count"} and out["token_count"] == 42
    assert all(set(m) == FIVE for m in out["memories"])


def test_conflict_chain_data_explicit_fields():
    rec = _row({"record_id", "new_memory_id", "old_memory_id", "basis_source_ref", "decided_at"})
    node = _row({"memory_id", "state", "content", "purged"})
    out = sz.conflict_chain_data({"memory_id": "M" * 26, "records": [rec],
                                  "related_memories": [node]})
    assert set(out) == {"memory_id", "records", "related_memories"}
    assert set(out["records"][0]) == {"record_id", "new_memory_id", "old_memory_id",
                                      "basis_source_ref", "decided_at"}  # 四要素+id
    assert set(out["related_memories"][0]) == {"memory_id", "state", "content", "purged"}


def test_paginated_explicit_fields():
    out = sz.paginated([{"x": 1}], {"page": 1, "page_size": 20, "total": 1, "extra": "泄露"})
    assert set(out) == {"items", "pagination"}
    assert set(out["pagination"]) == {"page", "page_size", "total"}


def test_missing_field_raises_keyerror():
    """契约字段缺失 → KeyError 尽早暴露（不静默输出缺字段响应）。"""
    row = _row(SIX)
    del row["score"]
    with pytest.raises(KeyError):
        sz.search_item(row)


def test_constants_match_frozen_sets():
    """模块常量与冻结契约集合一致（常量被改即失败）。"""
    assert set(sz.SEARCH_RESULT_FIELDS) == SIX
    assert set(sz.CORE_ITEM_FIELDS) == FIVE
    assert set(sz.TASK_STATUS_FIELDS) == SEVEN
    assert set(sz.MEMORY_DETAIL_FIELDS) == SIXTEEN
    assert set(sz.MEMORY_SUMMARY_FIELDS) == ELEVEN
    assert set(sz.TASK_SUMMARY_FIELDS) == TEN