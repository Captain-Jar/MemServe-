"""M10 forget 编排（T2.5，Q1 决议 / D-A7 / AC-001-6）。

三分支（04-API接口设计.md:227）：
- memory_id 直删：经 lifecycle.delete（active→deleted；非 active 409；跨作用域/不存在 404）；
- fragment 字面子串匹配（**不是语义匹配**，仅 active，限调用方 scope，M17 片段原语）：
  0 命中 → 404 not_found；
  1 命中 → 删除（经 lifecycle.delete），返回被删记忆 {action:"deleted", memory:...}；
  ≥2 命中 → **工具结果非错误** {action:"candidates", candidates:[{memory_id, content}]}，
  不删除，让调用方用 memory_id 精确删。
删除是软删（state=deleted），向量/FTS 保留（03:273），保留期满由 M14 物理清理。
"""

from __future__ import annotations

from memserve.memory import lifecycle
from memserve.memory.lifecycle import LifecycleError
from memserve.runtime.clock import Clock
from memserve.runtime.repositories import MemoryRepo
from memserve.runtime.store import Store


def forget(store: Store, clock: Clock, *, namespace: str, user_id: str, agent_id: str,
           memory_id: str | None = None, fragment: str | None = None) -> dict:
    """forget 唯一入口（MCP 工具 / 核心删除端点消费）；memory_id 与 fragment 恰传其一。"""
    if (memory_id is None) == (fragment is None):
        raise LifecycleError(400, "invalid_argument", "forget 须恰好传入 memory_id 或 fragment 之一")
    scope = (namespace, user_id, agent_id)

    if memory_id is not None:
        deleted = lifecycle.delete(store, clock, memory_id, scope)
        return {"action": "deleted", "memory": deleted}

    if not isinstance(fragment, str) or not fragment:
        raise LifecycleError(400, "invalid_argument", "fragment 必须为非空字符串")
    rows = MemoryRepo(store).fragment_match(*scope, fragment)  # 字面子串、仅 active、作用域强制
    if not rows:
        raise LifecycleError(
            404, "not_found",
            "片段未命中任何 active 记忆（字面子串匹配，不支持语义匹配；建议先 search 拿 memory_id）",
        )
    if len(rows) == 1:
        deleted = lifecycle.delete(store, clock, rows[0]["memory_id"], scope)
        return {"action": "deleted", "memory": deleted}
    return {
        "action": "candidates",
        "candidates": [{"memory_id": r["memory_id"], "content": r["content"]} for r in rows],
    }