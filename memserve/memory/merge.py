"""M08 相似合并（T2.7，REQ-004 / AC-004-1/2/3 / R3 裁决；与裁决代码分开）。

口径（00-需求文档.md:167/171-173；03-数据库设计.md §2.7 R3）：
- last_seen_at 刷新为当前时刻（D-5：仅合并刷新，search 命中不写）；
- importance 取两者较大值（需求标注「默认规则」；33 项无对应配置键，不另发明）；
- **content 取新候选内容，旧内容追加进 content_history，不得覆盖**（R3：确定性行为，
  不做 LLM 融合重写）；
- 重新向量化（VectorIndex.upsert，BLOB 与记忆更新同事务）；
- **state 变化次数 = 0，不产生冲突链**（AC-004-3）——本模块不调 lifecycle.py；
- tags 保留旧记忆（需求未定义合并标签规则，保守不改动）。

调用前提：router 已持目标 memory_id 锁；本函数锁内重读最新状态，
目标已非 active（并发裁决抢先）→ 返回 False，由 router 重新路由。
"""

from __future__ import annotations

from memserve.runtime.clock import Clock
from memserve.runtime.repositories import MemoryRepo
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex


def apply_merge(store: Store, clock: Clock, index: VectorIndex, candidate: dict,
                existing: dict, scope: tuple, vec) -> bool:
    """合并执行（单事务：记忆更新+FTS+向量 BLOB）；返回 False = 目标已失效需重路由。"""
    mems = MemoryRepo(store)
    row = mems.get_memory(*scope, existing["memory_id"])  # 锁内重读
    if row is None or row["state"] != "active":
        return False
    now = clock.now_ms()
    updates = {
        "content": candidate["content"],
        "content_history": row["content_history"] + [row["content"]],  # 旧内容追加不覆盖
        "importance": max(row["importance"], candidate["importance"]),
        "last_seen_at": now,
    }
    with store.transaction():
        mems.update_memory(*scope, row["memory_id"], updates)  # content 变更 FTS 同事务
        index.upsert(row["memory_id"], vec)  # 重新向量化
    return True