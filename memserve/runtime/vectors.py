"""M17 向量原语（T1.5，架构 D1）：BLOB 事实源 + 进程内 numpy 矩阵索引。

存储口径（03-数据库设计.md §4 / database_rules §6.5）：
- memory_vectors.embedding 为 BLOB，float32 小端（'<f4'）；写前 tobytes()，
  读后 numpy.frombuffer(dtype='<f4')，往返逐位一致。
- 维度不写死在表字段：加载/写入逐条校验 字节数 ÷ 4 == expected_dim（来自配置 /
  schema_meta.embedding_dim），不匹配立即报错并指出 memory_id。
  配置 dim 与 meta 的启动比对原语 = resolve_embedding_dim（bootstrap T1.7 调用，
  不一致抛 ConfigError 拒绝启动；03 §4.1/§4.2 步 3）。

索引口径：
- 启动时从 memory_vectors 全量加载为 float32 矩阵（rebuild，唯一全量入口），
  维护 memory_id → 行号映射；写入/更新/删除走增量行操作，**不得每次全量重建**。
- 可观测性：rebuild_count / incremental_update_count 计数器（stats()），
  性能退化（增量路径被误改为全量重建）可直接从计数器查出。
- 容量按倍增预分配，追加摊还 O(1)；删除用末行交换 O(1)。
- 线程安全：D2 单进程多线程（worker × N 并发写），矩阵变更与读取持同一 RLock。

top-N 返回契约（2026-12-04 用户裁决确认，保持 03 §5 设计）：
- **返回原始余弦相似度 cos ∈ [-1,1]**，降序；作用域（namespace+user+agent）与
  state 过滤在原语内强制（M07 候选检索直接消费，不经 M12，解耦约束 2）。
- 归一 (cos+1)/2 → [0,1] 由 M11 scoring 执行（R2 裁决）。**已知后果（R2）**：
  文本相似度实际分布集中在 cos 0.6~0.95，归一后落在 0.8~0.975，score 区分度被
  压缩——M11/M12 消费时不要误以为分数偏低是 bug；改映射属契约变更须走变更流程。
- M07 双阈值（矛盾检查 0.6 / 合并 0.85）直接在本原语返回的原始余弦域比较。
"""

from __future__ import annotations

import threading

import numpy as np

from memserve.runtime.config import ConfigError
from memserve.runtime.repositories import _require_scope
from memserve.runtime.store import Store


def _as_f32(vec) -> np.ndarray:
    arr = np.asarray(vec, dtype="<f4")
    return arr


def load_vector(store: Store, memory_id: str) -> np.ndarray | None:
    """从 BLOB 事实源读取单条向量（float32 小端）；不存在返回 None。"""
    row = store.connection().execute(
        "SELECT embedding FROM memory_vectors WHERE memory_id = ?", (memory_id,)
    ).fetchone()
    if row is None:
        return None
    return np.frombuffer(row["embedding"], dtype="<f4").copy()


def resolve_embedding_dim(store: Store, configured_dim: int | None) -> int | None:
    """启动维度比对原语（03 §4.1/§4.2 步 3；bootstrap T1.7 调用）。

    - meta 已有 embedding_dim：configured_dim=None → 以 meta 为准（不参与校验）；
      显式填值 → 作为期望值校验，不一致抛 ConfigError 拒绝启动；
    - meta 尚无 embedding_dim（从未向量化）：返回 configured_dim（可能为 None，
      表示维度待首次向量化时按 provider 实际输出写入 meta——写入归 M05/T2.1，不在本原语）。
    """
    row = store.connection().execute(
        "SELECT meta_value FROM schema_meta WHERE meta_key = 'embedding_dim'"
    ).fetchone()
    if row is None:
        return configured_dim
    meta_dim = int(row["meta_value"])
    if configured_dim is not None and configured_dim != meta_dim:
        raise ConfigError(
            f"配置 dim={configured_dim} 与 meta 维度 {meta_dim} 不一致；"
            "若确认更换模型，请执行全量重建"
        )
    return meta_dim


class VectorIndex:
    """进程内向量矩阵索引：启动全量重建 + 增量维护 + 作用域强制 top-N。"""

    def __init__(self, store: Store, expected_dim: int):
        if expected_dim < 1:
            raise ValueError(f"expected_dim 必须 >= 1，实际={expected_dim}")
        self._store = store
        self._dim = expected_dim
        self._lock = threading.RLock()
        # 可观测计数器：全量重建只应发生在启动/重建脚本；增量路径不得触发 rebuild
        self.rebuild_count = 0
        self.incremental_update_count = 0
        self._id_to_row: dict[str, int] = {}
        self._matrix = np.empty((0, expected_dim), dtype="<f4")
        self._norms = np.empty(0, dtype="<f4")
        self._size = 0
        self.rebuild()

    # ---------- 全量重建（唯一入口：启动 / 运维重建脚本） ----------

    def rebuild(self) -> None:
        rows = self._store.connection().execute(
            "SELECT memory_id, embedding FROM memory_vectors ORDER BY id"
        ).fetchall()
        matrix = np.empty((len(rows), self._dim), dtype="<f4")
        id_to_row: dict[str, int] = {}
        for i, row in enumerate(rows):
            blob = row["embedding"]
            if len(blob) % 4 != 0 or len(blob) // 4 != self._dim:
                raise ValueError(
                    f"向量维度不匹配：memory_id={row['memory_id']} "
                    f"期望 {self._dim} 维（{self._dim * 4} 字节），"
                    f"实际 {len(blob)} 字节（{len(blob) / 4} 维）"
                )
            matrix[i] = np.frombuffer(blob, dtype="<f4")
            id_to_row[row["memory_id"]] = i
        with self._lock:
            self._matrix = matrix
            self._norms = np.linalg.norm(matrix, axis=1) if len(rows) else np.empty(0, dtype="<f4")
            self._id_to_row = id_to_row
            self._size = len(rows)
            self.rebuild_count += 1

    # ---------- 增量维护（禁止全量重建） ----------

    def upsert(self, memory_id: str, vec) -> None:
        """写入/更新单条向量：BLOB 单事务写入 + 矩阵行追加/替换（增量）。"""
        arr = _as_f32(vec)
        if arr.shape != (self._dim,):
            raise ValueError(
                f"向量维度不匹配：memory_id={memory_id} 期望 {self._dim} 维，实际 shape={arr.shape}"
            )
        with self._store.transaction() as conn:
            conn.execute(
                "INSERT INTO memory_vectors (memory_id, embedding) VALUES (?, ?) "
                "ON CONFLICT(memory_id) DO UPDATE SET embedding = excluded.embedding",
                (memory_id, arr.tobytes()),
            )
        with self._lock:
            norm = float(np.linalg.norm(arr))
            if memory_id in self._id_to_row:
                row = self._id_to_row[memory_id]
                self._matrix[row] = arr
                self._norms[row] = norm
            else:
                if self._size == self._matrix.shape[0]:
                    # 容量倍增，追加摊还 O(1)
                    capacity = max(16, self._matrix.shape[0] * 2)
                    grown = np.empty((capacity, self._dim), dtype="<f4")
                    grown[: self._size] = self._matrix[: self._size]
                    self._matrix = grown
                    norms = np.empty(capacity, dtype="<f4")
                    norms[: self._size] = self._norms[: self._size]
                    self._norms = norms
                self._matrix[self._size] = arr
                self._norms[self._size] = norm
                self._id_to_row[memory_id] = self._size
                self._size += 1
            self.incremental_update_count += 1

    def remove(self, memory_id: str) -> bool:
        """删除单条向量：BLOB 删除 + 末行交换移除矩阵行（增量）。"""
        with self._store.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM memory_vectors WHERE memory_id = ?", (memory_id,)
            )
            deleted = cur.rowcount > 0
        with self._lock:
            if memory_id in self._id_to_row:
                row = self._id_to_row.pop(memory_id)
                last = self._size - 1
                if row != last:
                    self._matrix[row] = self._matrix[last]
                    self._norms[row] = self._norms[last]
                    moved_id = next(k for k, v in self._id_to_row.items() if v == last)
                    self._id_to_row[moved_id] = row
                self._size -= 1
                self.incremental_update_count += 1
        return deleted

    # ---------- 检索 ----------

    def top_n(self, query, n: int, namespace: str, user_id: str, agent_id: str,
              state: str | None = "active") -> list[tuple[str, float]]:
        """作用域强制的 top-N 余弦检索，返回 [(memory_id, cos)] 降序，cos ∈ [-1,1] 原始值。

        state 默认 active（M07 候选 / M12 默认检索）；None = 不过滤（管理员显式路径）。
        无向量记忆不参与；零向量退化为 cos 0；零 query 返回空列表。
        """
        _require_scope(namespace, user_id, agent_id)
        if n < 1:
            raise ValueError(f"n 必须 >= 1，实际={n}")
        q = _as_f32(query)
        if q.shape != (self._dim,):
            raise ValueError(f"query 维度不匹配：期望 {self._dim} 维，实际 shape={q.shape}")
        qnorm = float(np.linalg.norm(q))
        if qnorm == 0.0:
            return []
        sql = "SELECT memory_id FROM memories WHERE namespace = ? AND user_id = ? AND agent_id = ?"
        params = [namespace, user_id, agent_id]
        if state is not None:
            sql += " AND state = ?"
            params.append(state)
        rows = self._store.connection().execute(sql, params).fetchall()
        with self._lock:
            # 候选 memory_id 与矩阵行号并行成列表（part 的下标是候选集内位置）
            mids, indices = [], []
            for r in rows:
                row = self._id_to_row.get(r["memory_id"])
                if row is not None:
                    mids.append(r["memory_id"])
                    indices.append(row)
            if not indices:
                return []
            idx = np.asarray(indices)
            sub = self._matrix[idx]
            norms = self._norms[idx]
            dots = sub @ q
            denom = norms * qnorm
            cos = np.where(denom > 0, dots / np.where(denom > 0, denom, 1.0), 0.0)
            k = min(n, len(idx))
            # argpartition 取 top-k 再降序排序（V2 基准路径）
            part = np.argpartition(-cos, k - 1)[:k]
            part = part[np.argsort(-cos[part])]
            return [(mids[int(p)], float(cos[p])) for p in part]

    def cosine_to(self, query, memory_ids: list[str], namespace: str, user_id: str,
                  agent_id: str) -> dict[str, float]:
        """按 id 批量补算原始余弦（T3.3 方案 A，2026-12-04 任务裁决：只新增，不改现有方法）。

        用途：M12 双通道合并时，关键词命中但不在向量 top-R 里的记忆没有现成 cos，
        经本方法补齐（只读矩阵，不触发 rebuild，不影响 top_n 行为）。
        契约与 top_n 同口径：
        - 作用域（namespace+user+agent）强制；返回 cos ∈ [-1,1] 原始值（R2 归一仍归 M11）；
        - **无向量的 id 不返回**（调用方按「无向量」处理，不得静默跳过该记忆）；
        - 零 query 返回 {}；零向量记忆 cos = 0（与 top_n 一致）。
        """
        _require_scope(namespace, user_id, agent_id)
        if not memory_ids:
            return {}
        q = _as_f32(query)
        if q.shape != (self._dim,):
            raise ValueError(f"query 维度不匹配：期望 {self._dim} 维，实际 shape={q.shape}")
        qnorm = float(np.linalg.norm(q))
        if qnorm == 0.0:
            return {}
        placeholders = ",".join("?" for _ in memory_ids)
        rows = self._store.connection().execute(
            "SELECT memory_id FROM memories "
            f"WHERE namespace = ? AND user_id = ? AND agent_id = ? AND memory_id IN ({placeholders})",
            [namespace, user_id, agent_id, *memory_ids],
        ).fetchall()
        result: dict[str, float] = {}
        with self._lock:
            for r in rows:
                mid = r["memory_id"]
                row = self._id_to_row.get(mid)
                if row is None:
                    continue  # 无向量：不返回该 id
                norm = float(self._norms[row])
                if norm <= 0.0:
                    result[mid] = 0.0
                    continue
                cos = float(self._matrix[row] @ q) / (norm * qnorm)
                # 浮点守卫：f32 点积可能尾差越界（如 1.0000001），夹逼回契约域
                result[mid] = min(1.0, max(-1.0, cos))
        return result

    # ---------- 观测 ----------

    def __len__(self) -> int:
        with self._lock:
            return self._size

    def stats(self) -> dict:
        """可观测证据：rebuild_count 应恒为启动次数；增量写入只增 incremental_update_count。"""
        with self._lock:
            return {
                "rebuild_count": self.rebuild_count,
                "incremental_update_count": self.incremental_update_count,
                "rows": self._size,
                "dim": self._dim,
            }
