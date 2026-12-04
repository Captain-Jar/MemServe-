"""M09 冲突全自动裁决（T2.7，REQ-006 / AC-004-4、006-1/2/5；与合并代码分开）。

口径（00-需求文档.md:191-194；03-数据库设计.md §2.7）：
- 旧记忆 → superseded **必经 lifecycle.py**（解耦约束 3，系统边 active→superseded）；
- 新记忆写入 active，conflict_ref.supersedes = 旧 ID；旧记忆 conflict_ref.superseded_by
  = 新 ID（双方同事务维护，保留旧方已有 supersedes 链）；
- 冲突链四要素（AC-006-2）：新记忆 ID / 旧记忆 ID / 依据 source_ref（新候选 source_ref
  的裁决时刻快照）/ 裁决时间；
- 全程无人工确认；裁决仅同 namespace+user_id+agent_id（作用域由 router 候选集保证）；
- 新记忆向量化同事务（BLOB）；单事务组合经 Store 可重入事务（T2.7 裁决 A）。

调用前提：router 已持旧 memory_id 锁；锁内重读，旧记忆已非 active → 返回 False 重路由。
"""

from __future__ import annotations

from memserve.memory import lifecycle
from memserve.runtime.clock import Clock
from memserve.runtime.repositories import ConflictRepo, MemoryRepo, new_ulid
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex


def apply_adjudication(store: Store, clock: Clock, index: VectorIndex, candidate: dict,
                       existing: dict, scope: tuple, vec, task_id: str) -> bool:
    """裁决执行（单事务：新记忆+旧流转+双方 conflict_ref+冲突链+向量）；False = 需重路由。"""
    mems = MemoryRepo(store)
    old_id = existing["memory_id"]
    row = mems.get_memory(*scope, old_id)  # 锁内重读
    if row is None or row["state"] != "active":
        return False
    now = clock.now_ms()
    new_id = new_ulid(clock)
    record_id = new_ulid(clock)
    old_ref = dict(row["conflict_ref"] or {})
    old_ref["superseded_by"] = new_id  # 保留已有 supersedes 链
    with store.transaction():
        mems.insert_memory(
            memory_id=new_id, memory_type=candidate["type"], content=candidate["content"],
            importance=candidate["importance"], source_ref=candidate["source_ref"],
            source_task_id=task_id, created_at=now, last_seen_at=now,
            tags=candidate["tags"], conflict_ref={"supersedes": old_id},
            namespace=scope[0], user_id=scope[1], agent_id=scope[2],
        )
        lifecycle.transition(store, clock, old_id, "superseded")  # 唯一 state 写点
        mems.update_memory(*scope, old_id, {"conflict_ref": old_ref})
        ConflictRepo(store).insert_conflict_record(
            record_id=record_id, new_memory_id=new_id, old_memory_id=old_id,
            basis_source_ref=candidate["source_ref"], decided_at=now,
        )
        index.upsert(new_id, vec)
    return True