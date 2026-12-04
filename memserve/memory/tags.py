"""M10 标签人工增删改（T2.5，01-功能模块梳理.md M10 / AC-015-2）。

口径：仅 active（D-A3 同编辑）；状态校验调 lifecycle.require_state，自身不改 state；
state_changed_at 不变（标签修改不是状态流转）。tags 为去重字符串数组（03 §2.7），
整体替换语义与编辑白名单一致；人工标签无数量上限（auto_tags_max 仅约束 M06 自动标签）。
"""

from __future__ import annotations

from memserve.memory import lifecycle
from memserve.memory.lifecycle import LifecycleError
from memserve.runtime.repositories import MemoryRepo
from memserve.runtime.store import Store


def _validate_tags(tags) -> list[str]:
    if not isinstance(tags, list) or any(not isinstance(t, str) for t in tags):
        raise LifecycleError(400, "invalid_argument", "tags 必须为字符串数组")
    return list(dict.fromkeys(tags))  # 去重保序


def _current(store: Store, memory_id: str, scope: tuple | None) -> tuple[dict, list]:
    row = lifecycle.require_state(store, memory_id, "active", scope)
    full = MemoryRepo(store).get_memory(
        row["namespace"], row["user_id"], row["agent_id"], memory_id
    )
    return row, full["tags"]


def _write(store: Store, row: dict, tags: list[str]) -> dict:
    MemoryRepo(store).update_memory(
        row["namespace"], row["user_id"], row["agent_id"], row["memory_id"], {"tags": tags}
    )
    return MemoryRepo(store).get_memory(
        row["namespace"], row["user_id"], row["agent_id"], row["memory_id"]
    )


def set_tags(store: Store, memory_id: str, tags: list, scope: tuple | None = None) -> dict:
    """整体替换（去重保序）。"""
    row, _ = _current(store, memory_id, scope)
    return _write(store, row, _validate_tags(tags))


def add_tag(store: Store, memory_id: str, tag: str, scope: tuple | None = None) -> dict:
    """增：已存在则幂等不变。"""
    if not isinstance(tag, str) or not tag:
        raise LifecycleError(400, "invalid_argument", "tag 必须为非空字符串")
    row, current = _current(store, memory_id, scope)
    if tag in current:
        return MemoryRepo(store).get_memory(
            row["namespace"], row["user_id"], row["agent_id"], memory_id
        )
    return _write(store, row, current + [tag])


def remove_tag(store: Store, memory_id: str, tag: str, scope: tuple | None = None) -> dict:
    """删：不存在则幂等不变。"""
    if not isinstance(tag, str) or not tag:
        raise LifecycleError(400, "invalid_argument", "tag 必须为非空字符串")
    row, current = _current(store, memory_id, scope)
    return _write(store, row, [t for t in current if t != tag])