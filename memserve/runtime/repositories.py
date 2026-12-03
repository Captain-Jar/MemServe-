"""M17 持久化访问层（T1.4）：记忆 / 任务 / 冲突链 / 幂等记录读写原语。

口径（01-功能模块梳理.md M17 / 03-数据库设计.md / database_rules.md）：
- **作用域强制**：调用方读原语强制携带 namespace + user_id + agent_id，缺失即拒绝
  （ScopeError），不得退化为全库查询（AC-016-4 / AC-019-2 的数据面执行点）。
  管理端读原语强制 namespace；任务写原语为 M04 系统面（按 task_id 定位，调度跨 namespace）。
- **引用校验**：写入原语在同事务内校验被引用记录存在（source_task_id → tasks.task_id；
  冲突链双方 → memories.memory_id）；无物理外键，关联完整性由本层维护。
- **单事务复合写入**：记忆写入/更新/物理删除与 FTS5 索引同事务双写（database_rules §6.6/6.7，
  禁止触发器）；物理删除级联边界按 03 §3.2（向量+FTS 随删，tasks/conflict_records 不连带）。
- **显式列名**：全部查询列出列名，禁止 SELECT *（database_rules §6.8）；内部自增 id 不对外返回。
- **时间戳**：INTEGER Unix 毫秒，由调用方经 runtime/clock.py 取值传入，本模块不取时。
- **state 写点约束**：update_memory 技术上允许 state 列，但业务侧全库仅 memory/lifecycle.py
  可传入 state（解耦约束 3，代码评审检查项）；本层不做状态合法性判定（M10 职责）。
- JSON 列（03 §2.7 约定结构）：写入序列化 / 读取反序列化，语义校验归业务模块（M06 等）。
- ULID：new_ulid(clock) 生成 26 字符 Crockford Base32 业务 ID（48bit 毫秒时间戳 + 80bit 随机）。

向量 top-N / 关键词 MATCH / 片段匹配原语归 T1.5（vectors.py 与本文件扩展）。
"""

from __future__ import annotations

import json
import secrets

from memserve.runtime.clock import Clock
from memserve.runtime.store import Store


class ScopeError(ValueError):
    """作用域缺失 / 非法：拒绝执行，不得退化为全库查询。"""


_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_ulid(clock: Clock) -> str:
    """生成 ULID（26 字符 Crockford Base32：10 字符时间戳 + 16 字符随机）。"""
    ts = clock.now_ms()
    if not 0 <= ts < 2**48:
        raise ValueError(f"ULID 时间戳超出 48bit 范围：实际={ts}")
    value = (ts << 80) | secrets.randbits(80)
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def _require_scope(namespace, user_id, agent_id) -> None:
    for name, value in (("namespace", namespace), ("user_id", user_id), ("agent_id", agent_id)):
        if not isinstance(value, str) or not value:
            raise ScopeError(f"查询原语缺少作用域维度 {name}：期望非空字符串，实际={value!r}（不得退化为全库查询）")


def _require_namespace(namespace) -> None:
    if not isinstance(namespace, str) or not namespace:
        raise ScopeError(f"管理端读原语缺少 namespace：期望非空字符串，实际={namespace!r}")


def _dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


# 显式列名清单（database_rules §6.8；内部 id 不对外返回）
_MEMORY_COLS = (
    "memory_id, namespace, user_id, agent_id, type, content, content_history, "
    "importance, tags, state, state_changed_at, source_ref, source_task_id, "
    "created_at, last_seen_at, conflict_ref"
)
_MEMORY_JSON = {"content_history", "tags", "source_ref", "conflict_ref"}
_TASK_COLS = (
    "task_id, namespace, user_id, agent_id, idempotency_key, messages, content_hash, "
    "status, retry_count, next_retry_at, lease_expires_at, error_type, last_error_at, "
    "created_at, retain_until"
)
_TASK_JSON = {"messages"}
_CONFLICT_COLS = "record_id, new_memory_id, old_memory_id, basis_source_ref, decided_at"
_CONFLICT_JSON = {"basis_source_ref"}
_IDEM_COLS = "namespace, user_id, agent_id, idempotency_key, task_id, created_at, expires_at"


def _to_dict(row, json_cols) -> dict:
    d = {k: row[k] for k in row.keys()}
    for col in json_cols:
        if d.get(col) is not None:
            d[col] = json.loads(d[col])
    return d


class MemoryRepo:
    """记忆实体读写原语（M07/M08/M09/M10/M12/M13/M14 消费）。"""

    def __init__(self, store: Store):
        self._store = store

    def insert_memory(
        self, *, memory_id: str, namespace: str, user_id: str, agent_id: str,
        memory_type: str, content: str, importance: float, source_ref: dict,
        source_task_id: str, created_at: int, last_seen_at: int,
        state: str = "active", state_changed_at: int | None = None,
        content_history: list | None = None, tags: list | None = None,
        conflict_ref: dict | None = None,
    ) -> str:
        """新建记忆（单事务：引用校验 + 写入 + FTS 双写）。state 业务侧仅 lifecycle 可传非默认值。"""
        _require_scope(namespace, user_id, agent_id)
        if state_changed_at is None:
            state_changed_at = created_at
        with self._store.transaction() as conn:
            # 引用校验：source_task_id 必须指向已存在任务（同事务）
            exists = conn.execute(
                "SELECT task_id FROM tasks WHERE task_id = ?", (source_task_id,)
            ).fetchone()
            if exists is None:
                raise ValueError(f"source_task_id 引用不存在：期望 tasks 中已有 task_id，实际={source_task_id!r}")
            cur = conn.execute(
                "INSERT INTO memories (memory_id, namespace, user_id, agent_id, type, content, "
                "content_history, importance, tags, state, state_changed_at, source_ref, "
                "source_task_id, created_at, last_seen_at, conflict_ref) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (memory_id, namespace, user_id, agent_id, memory_type, content,
                 _dumps(content_history if content_history is not None else []),
                 importance, _dumps(tags if tags is not None else []),
                 state, state_changed_at, _dumps(source_ref), source_task_id,
                 created_at, last_seen_at,
                 _dumps(conflict_ref) if conflict_ref is not None else None),
            )
            # FTS5 外部内容表同事务双写（rowid 与 memories.id 对齐，禁止触发器）
            conn.execute(
                "INSERT INTO memories_fts (rowid, content) VALUES (?, ?)",
                (cur.lastrowid, content),
            )
        return memory_id

    def get_memory(self, namespace: str, user_id: str, agent_id: str,
                   memory_id: str, state: str | None = None) -> dict | None:
        """调用方单条读取：三维度作用域强制；state 过滤可选（默认调用方仅 active 由 M12 施加）。"""
        _require_scope(namespace, user_id, agent_id)
        sql = f"SELECT {_MEMORY_COLS} FROM memories WHERE namespace = ? AND user_id = ? AND agent_id = ? AND memory_id = ?"
        params = [namespace, user_id, agent_id, memory_id]
        if state is not None:
            sql += " AND state = ?"
            params.append(state)
        row = self._store.connection().execute(sql, params).fetchone()
        return _to_dict(row, _MEMORY_JSON) if row is not None else None

    def list_memories(self, namespace: str, user_id: str, agent_id: str,
                      state: str | None = None, limit: int = 20, offset: int = 0) -> list[dict]:
        """调用方列表读取：作用域强制 + 可选 state；created_at 降序（治理分页排序基础）。"""
        _require_scope(namespace, user_id, agent_id)
        sql = f"SELECT {_MEMORY_COLS} FROM memories WHERE namespace = ? AND user_id = ? AND agent_id = ?"
        params = [namespace, user_id, agent_id]
        if state is not None:
            sql += " AND state = ?"
            params.append(state)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = self._store.connection().execute(sql, params).fetchall()
        return [_to_dict(r, _MEMORY_JSON) for r in rows]

    # 允许更新的列（编辑白名单的业务判定在 M10 edit.py，本层只做列名护栏）
    _UPDATABLE = {
        "content", "content_history", "importance", "tags", "last_seen_at",
        "state", "state_changed_at", "source_ref", "conflict_ref",
    }
    _JSON_UPDATABLE = {"content_history", "tags", "source_ref", "conflict_ref"}

    def update_memory(self, namespace: str, user_id: str, agent_id: str,
                      memory_id: str, updates: dict) -> bool:
        """按作用域更新记忆字段（单事务；content 变更时 FTS 先删旧再插新）。

        state 列业务侧仅 memory/lifecycle.py 可传入（解耦约束 3）；本层不判定状态合法性。
        """
        _require_scope(namespace, user_id, agent_id)
        if not updates:
            raise ValueError("updates 不得为空")
        unknown = set(updates) - self._UPDATABLE
        if unknown:
            raise ValueError(f"不可更新的列：期望 ∈ {sorted(self._UPDATABLE)}，实际多出 {sorted(unknown)}")
        with self._store.transaction() as conn:
            old = conn.execute(
                "SELECT id, content FROM memories WHERE namespace = ? AND user_id = ? AND agent_id = ? AND memory_id = ?",
                (namespace, user_id, agent_id, memory_id),
            ).fetchone()
            if old is None:
                return False
            sets, params = [], []
            for col, value in updates.items():
                sets.append(f"{col} = ?")
                params.append(_dumps(value) if col in self._JSON_UPDATABLE and value is not None else value)
            params.extend([namespace, user_id, agent_id, memory_id])
            conn.execute(
                f"UPDATE memories SET {', '.join(sets)} WHERE namespace = ? AND user_id = ? AND agent_id = ? AND memory_id = ?",
                params,
            )
            if "content" in updates:
                # FTS 外部内容表更新 = 'delete' 旧内容 + 插新内容（同事务）
                conn.execute(
                    "INSERT INTO memories_fts (memories_fts, rowid, content) VALUES ('delete', ?, ?)",
                    (old["id"], old["content"]),
                )
                conn.execute(
                    "INSERT INTO memories_fts (rowid, content) VALUES (?, ?)",
                    (old["id"], updates["content"]),
                )
        return True

    def delete_memory_physical(self, memory_id: str) -> bool:
        """物理删除（M14 系统面，经 M10 矩阵判定后调用）：单事务 FTS delete + 向量 + 记忆行。

        级联边界（03 §3.2）：不连带 tasks / conflict_records / idempotency_records。
        """
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT id, content FROM memories WHERE memory_id = ?", (memory_id,)
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                "INSERT INTO memories_fts (memories_fts, rowid, content) VALUES ('delete', ?, ?)",
                (row["id"], row["content"]),
            )
            conn.execute("DELETE FROM memory_vectors WHERE memory_id = ?", (memory_id,))
            conn.execute("DELETE FROM memories WHERE id = ?", (row["id"],))
        return True

    # ---------- 关键词 / 片段匹配原语（T1.5，03 §5.2 / D6 / Q1） ----------

    def keyword_search(self, namespace: str, user_id: str, agent_id: str,
                       query: str, state: str | None = "active",
                       limit: int | None = None) -> list[dict]:
        """关键词通道召回（M12 消费）：作用域 + state 过滤在原语内强制。

        双路径（03 §5.2）：
        - query >= 3 字符：FTS5 trigram MATCH（引号包裹为字面子串语义，内部引号转义）；
        - query < 3 字符：trigram 无法命中，**必须走 instr(content, ?) > 0 全扫兜底**
          （万条规模毫秒级，D6 LIKE 兜底同路径）。
        返回召回集（id 升序，确定性）；打分排序归 M11/M12，五维过滤中 type/tag 由 M12 施加。
        """
        _require_scope(namespace, user_id, agent_id)
        if not isinstance(query, str) or not query:
            raise ValueError(f"query 必须为非空字符串，实际={query!r}")
        params: list = []
        if len(query) >= 3:
            escaped = '"' + query.replace('"', '""') + '"'
            sql = (
                f"SELECT {_MEMORY_COLS} FROM memories "
                "WHERE id IN (SELECT rowid FROM memories_fts WHERE memories_fts MATCH ?) "
                "AND namespace = ? AND user_id = ? AND agent_id = ?"
            )
            params.append(escaped)
        else:
            sql = (
                f"SELECT {_MEMORY_COLS} FROM memories "
                "WHERE instr(content, ?) > 0 AND namespace = ? AND user_id = ? AND agent_id = ?"
            )
            params.append(query)
        params.extend([namespace, user_id, agent_id])
        if state is not None:
            sql += " AND state = ?"
            params.append(state)
        sql += " ORDER BY id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._store.connection().execute(sql, params).fetchall()
        return [_to_dict(r, _MEMORY_JSON) for r in rows]

    def fragment_match(self, namespace: str, user_id: str, agent_id: str,
                       fragment: str) -> list[dict]:
        """forget 片段匹配原语（Q1 决议）：字面子串、仅限 active、限调用方 scope。

        用 instr 精确子串语义（区分大小写），不走 trigram MATCH（避免分词器大小写
        折叠边界）；0/1/≥2 三分支判定归 M10 forget 编排，本原语只返回命中集。
        """
        _require_scope(namespace, user_id, agent_id)
        if not isinstance(fragment, str) or not fragment:
            raise ValueError(f"fragment 必须为非空字符串，实际={fragment!r}")
        rows = self._store.connection().execute(
            f"SELECT {_MEMORY_COLS} FROM memories "
            "WHERE instr(content, ?) > 0 AND namespace = ? AND user_id = ? AND agent_id = ? "
            "AND state = 'active' ORDER BY id",
            (fragment, namespace, user_id, agent_id),
        ).fetchall()
        return [_to_dict(r, _MEMORY_JSON) for r in rows]


class TaskRepo:
    """任务实体读写原语（M03 写 / M04 系统面写 / M13 读）。"""

    def __init__(self, store: Store):
        self._store = store

    def insert_task(
        self, *, task_id: str, namespace: str, user_id: str, agent_id: str,
        content_hash: str, created_at: int, messages: list | None = None,
        idempotency_key: str | None = None, status: str = "pending",
    ) -> str:
        _require_scope(namespace, user_id, agent_id)
        with self._store.transaction() as conn:
            conn.execute(
                "INSERT INTO tasks (task_id, namespace, user_id, agent_id, idempotency_key, "
                "messages, content_hash, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (task_id, namespace, user_id, agent_id, idempotency_key,
                 _dumps(messages) if messages is not None else None,
                 content_hash, status, created_at),
            )
        return task_id

    def get_task(self, namespace: str, user_id: str, agent_id: str, task_id: str) -> dict | None:
        """调用方任务读取：三维度作用域强制（AC-014-3 代调跨 user 返回 0）。"""
        _require_scope(namespace, user_id, agent_id)
        row = self._store.connection().execute(
            f"SELECT {_TASK_COLS} FROM tasks WHERE namespace = ? AND user_id = ? AND agent_id = ? AND task_id = ?",
            (namespace, user_id, agent_id, task_id),
        ).fetchone()
        return _to_dict(row, _TASK_JSON) if row is not None else None

    def get_task_admin(self, namespace: str, task_id: str) -> dict | None:
        """管理端任务读取：namespace 强制（AC-026-3 跨 namespace 返回 0）。"""
        _require_namespace(namespace)
        row = self._store.connection().execute(
            f"SELECT {_TASK_COLS} FROM tasks WHERE namespace = ? AND task_id = ?",
            (namespace, task_id),
        ).fetchone()
        return _to_dict(row, _TASK_JSON) if row is not None else None

    def list_tasks_admin(self, namespace: str, status: str | None = None,
                         limit: int = 20, offset: int = 0) -> list[dict]:
        """管理端任务列表（失败任务页等）：namespace 强制 + 可选 status。"""
        _require_namespace(namespace)
        sql = f"SELECT {_TASK_COLS} FROM tasks WHERE namespace = ?"
        params = [namespace]
        if status is not None:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = self._store.connection().execute(sql, params).fetchall()
        return [_to_dict(r, _TASK_JSON) for r in rows]

    _UPDATABLE = {
        "status", "retry_count", "next_retry_at", "lease_expires_at",
        "error_type", "last_error_at", "retain_until", "messages",
    }

    def update_task(self, task_id: str, updates: dict) -> bool:
        """M04 系统面写（领取/续约/上报/回收/重跑/原文清理）：按 task_id 定位，跨 namespace 调度。"""
        if not updates:
            raise ValueError("updates 不得为空")
        unknown = set(updates) - self._UPDATABLE
        if unknown:
            raise ValueError(f"不可更新的列：期望 ∈ {sorted(self._UPDATABLE)}，实际多出 {sorted(unknown)}")
        sets, params = [], []
        for col, value in updates.items():
            sets.append(f"{col} = ?")
            params.append(_dumps(value) if col == "messages" and value is not None else value)
        params.append(task_id)
        with self._store.transaction() as conn:
            cur = conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE task_id = ?", params)
        return cur.rowcount > 0


class ConflictRepo:
    """冲突链记录原语（M09 写 / M13 审查读）。conflict_records 无 namespace 列：
    作用域由调用方先经记忆读取原语确认可见性（M13 编排），本层按 ULID 定位。"""

    def __init__(self, store: Store):
        self._store = store

    def insert_conflict_record(
        self, *, record_id: str, new_memory_id: str, old_memory_id: str,
        basis_source_ref: dict, decided_at: int,
    ) -> str:
        """写入冲突链四要素（单事务校验双方记忆存在；状态流转本身经 M10，不在本层）。"""
        with self._store.transaction() as conn:
            for mid in (new_memory_id, old_memory_id):
                exists = conn.execute(
                    "SELECT memory_id FROM memories WHERE memory_id = ?", (mid,)
                ).fetchone()
                if exists is None:
                    raise ValueError(f"冲突链引用记忆不存在：期望 memories 中已有 memory_id，实际={mid!r}")
            conn.execute(
                "INSERT INTO conflict_records (record_id, new_memory_id, old_memory_id, basis_source_ref, decided_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (record_id, new_memory_id, old_memory_id, _dumps(basis_source_ref), decided_at),
            )
        return record_id

    def list_conflicts_for_memory(self, memory_id: str) -> list[dict]:
        """冲突链双向遍历（被谁替换 / 替换了谁），decided_at 升序。"""
        rows = self._store.connection().execute(
            f"SELECT {_CONFLICT_COLS} FROM conflict_records WHERE old_memory_id = ? OR new_memory_id = ? "
            "ORDER BY decided_at ASC, id ASC",
            (memory_id, memory_id),
        ).fetchall()
        return [_to_dict(r, _CONFLICT_JSON) for r in rows]


class IdempotencyRepo:
    """幂等记录原语（M03 写/读，M14 期满清理）。UNIQUE 四列组合 = 作用域 + key（Q1 确认）。"""

    def __init__(self, store: Store):
        self._store = store

    def insert_idempotency_record(
        self, *, namespace: str, user_id: str, agent_id: str,
        idempotency_key: str, task_id: str, created_at: int, expires_at: int,
    ) -> None:
        _require_scope(namespace, user_id, agent_id)
        with self._store.transaction() as conn:
            exists = conn.execute(
                "SELECT task_id FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if exists is None:
                raise ValueError(f"幂等记录引用任务不存在：期望 tasks 中已有 task_id，实际={task_id!r}")
            conn.execute(
                "INSERT INTO idempotency_records (namespace, user_id, agent_id, idempotency_key, task_id, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (namespace, user_id, agent_id, idempotency_key, task_id, created_at, expires_at),
            )

    def get_idempotency_record(self, namespace: str, user_id: str, agent_id: str,
                               idempotency_key: str) -> dict | None:
        _require_scope(namespace, user_id, agent_id)
        row = self._store.connection().execute(
            f"SELECT {_IDEM_COLS} FROM idempotency_records WHERE namespace = ? AND user_id = ? AND agent_id = ? AND idempotency_key = ?",
            (namespace, user_id, agent_id, idempotency_key),
        ).fetchone()
        return dict(row) if row is not None else None
