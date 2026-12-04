"""三端业务字段对等契约（T3.6 初建，T3.7 SDK 补齐；AC-001-3 / 001-8）。

00-需求文档.md:137：三端 search / get_core 响应业务字段必须一致，序列化格式可不同。
04-API接口设计.md:218：MCP 与 SDK 是映射层，业务字段不得增删（api_rules §6.8）。

本模块只定义字段集与构造器（映射层共用）；HTTP 路由既有响应构造不动（T2.8 冻结），
MCP 工具经此返回，SDK（T3.7）复用同一契约。
"""

from __future__ import annotations

# search 结果恰 6 字段（AC-001-8 / AC-010-2，00-需求文档.md:246）
SEARCH_RESULT_FIELDS = ("memory_id", "content", "type", "importance", "score", "source_ref")
# get_core 条目 5 字段（D-A1，04-API接口设计.md:321，无 score）
CORE_ITEM_FIELDS = ("memory_id", "content", "type", "importance", "source_ref")
# 任务状态恰 7 字段（AC-026-1，00-需求文档.md:341）
TASK_STATUS_FIELDS = ("status", "retry_count", "next_retry_at", "error_type",
                      "created_at", "lease_expires_at", "last_error_at")


def add_accepted(task_id: str) -> dict:
    """add 受理结构（AC-001-3）：三端均含 task_id + status=accepted。"""
    return {"task_id": task_id, "status": "accepted"}


def search_data(results: list[dict], degraded: bool) -> dict:
    """search 响应业务字段：results（每条恰 6 字段）+ degraded 标记。"""
    return {"results": results, "degraded": degraded}


def core_data(memories: list[dict], token_count: int) -> dict:
    """get_core 响应：memories（每条 5 字段）+ token_count（D-A1）。"""
    return {"memories": memories, "token_count": token_count}


def task_data(fields: dict) -> dict:
    """task_status 响应：恰 7 字段（存储码原样，不反向映射）。"""
    return {k: fields[k] for k in TASK_STATUS_FIELDS}