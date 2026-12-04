"""三端业务字段对等契约（T3.6 初建，T3.7 补齐；AC-001-3 / 001-8）。

00-需求文档.md:137：三端 search / get_core 响应业务字段必须一致，序列化格式可不同。
04-API接口设计.md:218：MCP 与 SDK 是映射层，业务字段不得增删（api_rules §6.8）。

**所有构造器显式列字段，禁止 **row 透传**（T3.7 任务 §三：防新加列自动泄露）。
本模块零服务端依赖（纯常量 + 构造器），SDK 可共用（静态检查允许）。
字段集出处：
- search 6 字段：AC-001-8 / AC-010-2（00-需求文档.md:246）；
- core 5 字段：D-A1（04-API接口设计.md:321，无 score）；
- task 7 字段：AC-026-1（00-需求文档.md:341）；
- detail 16 字段：2.1 全字段 + state_changed_at（04:168，Q3）；
- summary 11 字段：openapi.yaml MemorySummary required（:1017-1018）；
- task_summary 10 字段：openapi.yaml TaskSummary required（:1157-1158，不含 messages）。
"""

from __future__ import annotations

SEARCH_RESULT_FIELDS = ("memory_id", "content", "type", "importance", "score", "source_ref")
CORE_ITEM_FIELDS = ("memory_id", "content", "type", "importance", "source_ref")
TASK_STATUS_FIELDS = ("status", "retry_count", "next_retry_at", "error_type",
                      "created_at", "lease_expires_at", "last_error_at")
MEMORY_DETAIL_FIELDS = (
    "memory_id", "namespace", "user_id", "agent_id", "type", "content", "content_history",
    "importance", "tags", "state", "created_at", "last_seen_at", "source_ref",
    "source_task_id", "conflict_ref", "state_changed_at",
)
MEMORY_SUMMARY_FIELDS = (
    "memory_id", "namespace", "user_id", "agent_id", "type", "content", "importance",
    "tags", "state", "created_at", "last_seen_at",
)
TASK_SUMMARY_FIELDS = (
    "task_id", "namespace", "user_id", "agent_id", "status", "retry_count",
    "error_type", "last_error_at", "created_at", "retain_until",
)
SOURCE_DATA_FIELDS = ("memory_id", "source_ref", "source_task_id", "task_status",
                      "retain_until", "messages", "expired")
CONFLICT_RECORD_FIELDS = ("record_id", "new_memory_id", "old_memory_id",
                          "basis_source_ref", "decided_at")
RELATED_MEMORY_FIELDS = ("memory_id", "state", "content", "purged")


def _pick(row: dict, fields: tuple) -> dict:
    """显式字段挑选（缺字段 KeyError 即契约破坏，尽早暴露；多余字段不透传）。"""
    return {f: row[f] for f in fields}


def add_accepted(task_id: str) -> dict:
    """add 受理结构（AC-001-3）：三端均含 task_id + status=accepted。"""
    return {"task_id": task_id, "status": "accepted"}


def search_item(row: dict) -> dict:
    """search 结果单条：恰 6 字段（AC-001-8）。"""
    return _pick(row, SEARCH_RESULT_FIELDS)


def search_data(results: list[dict], degraded: bool) -> dict:
    """search 响应：results（每条经 search_item 显式构造）+ degraded。"""
    return {"results": [search_item(r) for r in results], "degraded": degraded}


def core_item(row: dict) -> dict:
    """get_core 条目：恰 5 字段（D-A1，无 score）。"""
    return _pick(row, CORE_ITEM_FIELDS)


def core_data(memories: list[dict], token_count: int) -> dict:
    """get_core 响应：memories（每条经 core_item）+ token_count。"""
    return {"memories": [core_item(m) for m in memories], "token_count": token_count}


def task_data(fields: dict) -> dict:
    """task_status 响应：恰 7 字段（存储码原样，不反向映射）。"""
    return _pick(fields, TASK_STATUS_FIELDS)


def memory_detail(row: dict) -> dict:
    """单条明细：恰 16 字段（2.1 全字段 + state_changed_at，04:168）。"""
    return _pick(row, MEMORY_DETAIL_FIELDS)


def memory_summary(row: dict) -> dict:
    """列表项：恰 11 字段（MemorySummary）。"""
    return _pick(row, MEMORY_SUMMARY_FIELDS)


def task_summary(row: dict) -> dict:
    """任务列表项：恰 10 字段（TaskSummary，不含 messages 原文）。"""
    return _pick(row, TASK_SUMMARY_FIELDS)


def source_data(row: dict) -> dict:
    """溯源响应 SourceData：恰 7 字段（04 §2.17）。"""
    return _pick(row, SOURCE_DATA_FIELDS)


def conflict_chain_data(data: dict) -> dict:
    """冲突链响应 ConflictChainData（04 §2.18）：records 四要素+record_id，节点摘要 4 字段。"""
    return {
        "memory_id": data["memory_id"],
        "records": [_pick(r, CONFLICT_RECORD_FIELDS) for r in data["records"]],
        "related_memories": [_pick(m, RELATED_MEMORY_FIELDS) for m in data["related_memories"]],
    }


def paginated(items: list[dict], pagination: dict) -> dict:
    """列表响应：{items, pagination:{page, page_size, total}}（04:54）。"""
    return {"items": items, "pagination": _pick(pagination, ("page", "page_size", "total"))}