"""M10 编辑白名单（T2.5，04-API接口设计.md:134/174 / D-A3 / AC-014-2）。

口径：
- 白名单恰 content / importance / tags，至少 1 个；白名单外字段（**含 state**）→ 400
  （additionalProperties=false；state 不经编辑变更，流转走 lifecycle 唯一入口）。
- 仅 active 可编辑（D-A3 保守口径），其余 409——状态校验**调 lifecycle.require_state**，
  自身不改 state（解耦约束 3）。
- 编辑不是状态流转：**state_changed_at 不变**；last_seen_at 也不变（D-5 仅合并刷新）。
- content 变更经 M17 update_memory 同事务维护 FTS；content_history 仅合并追加（03 §2.7），
  编辑不追加。
"""

from __future__ import annotations

from memserve.memory import lifecycle
from memserve.memory.lifecycle import LifecycleError
from memserve.runtime.repositories import MemoryRepo
from memserve.runtime.store import Store

WHITELIST = {"content", "importance", "tags"}


def _validate(updates: dict) -> dict:
    if not isinstance(updates, dict) or not updates:
        raise LifecycleError(400, "invalid_argument", "编辑字段不得为空（至少 1 个白名单字段）")
    unknown = set(updates) - WHITELIST
    if unknown:
        raise LifecycleError(
            400, "invalid_argument",
            f"白名单外字段：{sorted(unknown)}（仅允许 content/importance/tags；state 不经编辑变更）",
        )
    cleaned = dict(updates)
    if "content" in cleaned:
        if not isinstance(cleaned["content"], str) or not cleaned["content"].strip():
            raise LifecycleError(400, "invalid_argument", "content 必须为非空字符串")
    if "importance" in cleaned:
        v = cleaned["importance"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1:
            raise LifecycleError(400, "invalid_argument", f"importance 必须为 [0,1] 数值，实际={v!r}")
    if "tags" in cleaned:
        tags = cleaned["tags"]
        if not isinstance(tags, list) or any(not isinstance(t, str) for t in tags):
            raise LifecycleError(400, "invalid_argument", "tags 必须为字符串数组")
        cleaned["tags"] = list(dict.fromkeys(tags))  # 去重保序（03 §2.7）
    return cleaned


def edit_memory(store: Store, memory_id: str, updates: dict,
                scope: tuple | None = None) -> dict:
    """编辑记忆（用户维度 / 治理面同一实现，权限边界在路由层）；返回编辑后全字段。"""
    cleaned = _validate(updates)
    row = lifecycle.require_state(store, memory_id, "active", scope)  # 状态校验经 lifecycle
    MemoryRepo(store).update_memory(
        row["namespace"], row["user_id"], row["agent_id"], memory_id, cleaned
    )
    return MemoryRepo(store).get_memory(
        row["namespace"], row["user_id"], row["agent_id"], memory_id
    )