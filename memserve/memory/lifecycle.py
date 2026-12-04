"""M10 唯一状态机与动作×状态矩阵（T2.5，REQ-007 / AC-007-1~4）。

矩阵（00-需求文档.md:205-209 原文，12 组合）：
    动作            active      superseded      archived      deleted
    restore         409         200→active      200→active    409
    delete          200→deleted 409             409           409
    物理清理(期满)  不适用      不适用          删除          删除

口径：
- **全库唯一 state 写点**（解耦约束 3，02-整体架构设计.md:608）：状态流转只经本模块，
  写库复用 MemoryRepo.update_memory（业务不得绕过 M17）；静态检查双层拦截
  （SQL 文本扫描 + update_memory 传 state 的调用点扫描，tests/unit/test_lifecycle.py）。
  M17 insert_memory 的创建初始 active 属实体创建，不是状态流转（豁免点唯一且锁定）。
- **每次流转同步 state_changed_at = clock.now_ms()**（03-数据库设计.md:293-294）：
  archived 30d / deleted 7d 保留期从该时刻起算，漏更新会导致清理永不到期。
- 状态变更**不删向量/FTS**（03:152/273）：restore 零重建即命中（AC-007-3）。
- 物理清理：本模块只提供「物理删除一条记忆」原语（purge）并执行矩阵行的状态边界
  （active/superseded 不适用 → 拒绝）；**保留期判定与扫描触发归 M14（T3.5）**。
- 系统流转（M09 裁决置 superseded / M14 归档置 archived）经 transition，
  合法边仅 active→superseded / active→archived；「恢复」是动作不是状态值（需求:201）。
- scope=None 为管理端/系统面（按 memory_id 定位，权限边界在路由层）；
  调用方路径传 scope，经 M17 作用域原语强制（跨作用域 404，不泄露存在性）。
"""

from __future__ import annotations

from memserve.runtime.clock import Clock
from memserve.runtime.repositories import MemoryRepo
from memserve.runtime.store import Store

STATES = ("active", "superseded", "archived", "deleted")

# 动作×状态矩阵：值为目标状态；None = 409 拒绝（restore/delete 行）
_RESTORE = {"active": None, "superseded": "active", "archived": "active", "deleted": None}
_DELETE = {"active": "deleted", "superseded": None, "archived": None, "deleted": None}
# 物理清理行：True = 删除，False = 不适用（拒绝，记录保留）
_PURGE = {"active": False, "superseded": False, "archived": True, "deleted": True}
# 系统流转合法边（M09 裁决 / M14 归档；用户动作走 restore/delete）
_SYSTEM_EDGES = {("active", "superseded"), ("active", "archived")}


class LifecycleError(Exception):
    """M10 操作失败：409 invalid_state / 404 not_found / 400 invalid_argument。"""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    @property
    def retryable(self) -> bool:
        return False


def _load(store: Store, memory_id: str, scope: tuple | None) -> dict:
    """定位记忆：调用方经 M17 作用域原语；管理端/系统面按 memory_id（显式列名）。"""
    if scope is not None:
        row = MemoryRepo(store).get_memory(*scope, memory_id)
    else:
        row = store.connection().execute(
            "SELECT memory_id, namespace, user_id, agent_id, state "
            "FROM memories WHERE memory_id = ?",
            (memory_id,),
        ).fetchone()
        row = dict(row) if row is not None else None
    if row is None:
        raise LifecycleError(404, "not_found", f"记忆不存在或不在作用域内：memory_id={memory_id}")
    return row


def _full_read(store: Store, row: dict) -> dict:
    return MemoryRepo(store).get_memory(
        row["namespace"], row["user_id"], row["agent_id"], row["memory_id"]
    )


def _write_state(store: Store, row: dict, new_state: str, now: int) -> dict:
    """唯一 state 写点：state 与 state_changed_at 同次更新（单事务，M17 原语）。"""
    ok = MemoryRepo(store).update_memory(
        row["namespace"], row["user_id"], row["agent_id"], row["memory_id"],
        {"state": new_state, "state_changed_at": now},
    )
    if not ok:
        raise LifecycleError(404, "not_found", f"记忆不存在：memory_id={row['memory_id']}")
    return _full_read(store, row)


def require_state(store: Store, memory_id: str, expected: str,
                  scope: tuple | None = None) -> dict:
    """状态校验入口（edit/tags 消费，自身不改 state）：非期望状态 → 409。"""
    row = _load(store, memory_id, scope)
    if row["state"] != expected:
        raise LifecycleError(
            409, "invalid_state",
            f"操作仅允许 {expected} 状态，当前状态={row['state']}（D-A3）",
        )
    return row


def restore(store: Store, clock: Clock, memory_id: str, scope: tuple | None = None) -> dict:
    """恢复动作：superseded/archived → active（200）；active/deleted → 409（AC-007-4）。"""
    row = _load(store, memory_id, scope)
    target = _RESTORE[row["state"]]
    if target is None:
        raise LifecycleError(409, "invalid_state", f"restore 不允许于状态={row['state']}（矩阵 409）")
    return _write_state(store, row, target, clock.now_ms())


def delete(store: Store, clock: Clock, memory_id: str, scope: tuple | None = None) -> dict:
    """用户删除（软删）：active → deleted（200）；其余 409。三个删除端点同一实现（D-A6）。"""
    row = _load(store, memory_id, scope)
    target = _DELETE[row["state"]]
    if target is None:
        raise LifecycleError(409, "invalid_state", f"delete 不允许于状态={row['state']}（矩阵 409）")
    return _write_state(store, row, target, clock.now_ms())


def purge(store: Store, memory_id: str) -> None:
    """物理清理原语（M14 保留期满后调用）：archived/deleted 物理删除；active/superseded 不适用。

    保留期判定与扫描触发归 M14——本原语只执行矩阵「物理清理」行的状态边界。
    物理删除级联边界（03 §3.2）：向量+FTS 随删，tasks/conflict_records 不连带。
    """
    row = _load(store, memory_id, None)
    if not _PURGE[row["state"]]:
        raise LifecycleError(
            409, "invalid_state",
            f"物理清理不适用于状态={row['state']}（仅 archived/deleted，矩阵「不适用」行）",
        )
    MemoryRepo(store).delete_memory_physical(memory_id)


def transition(store: Store, clock: Clock, memory_id: str, to_state: str,
               scope: tuple | None = None) -> dict:
    """系统流转唯一入口（M09 置 superseded / M14 置 archived）；合法边见 _SYSTEM_EDGES。"""
    if to_state not in STATES:
        raise LifecycleError(
            400, "invalid_argument",
            f"state 取值非法：{to_state!r}（恰 4 元枚举 {STATES}，AC-007-1）",
        )
    row = _load(store, memory_id, scope)
    if (row["state"], to_state) not in _SYSTEM_EDGES:
        raise LifecycleError(
            409, "invalid_state",
            f"系统流转不允许：{row['state']} → {to_state}（合法边仅 active→superseded/archived）",
        )
    return _write_state(store, row, to_state, clock.now_ms())