"""M17 SQLite 连接管理（T1.4）：WAL / 每线程独立连接 / 事务 / 启动应用迁移。

运行参数（03-数据库设计.md §10.3，引擎层设计值）：
- journal_mode = WAL（多线程读写并发）
- synchronous = NORMAL（二审裁决：进程崩溃不丢已提交事务；断电丢最后一个事务可接受，
  AC-005-1 启动回收兜底）
- busy_timeout = 5000ms（写竞争等待而非立即 SQLITE_BUSY）
- foreign_keys = OFF（无物理外键，database_rules §4.2；逻辑关联由应用层事务内校验）
- 每线程独立连接，不跨线程共享（sqlite3 连接线程绑定口径）

职责边界：
- 启动时应用 migrations（DDL 唯一真相源 migrations.py）；库版本高于代码版本拒绝启动。
  启动校验的其余步骤（SQLite 能力 / 向量维度 / BLOB 长度 / meta 比对）归 bootstrap（T1.7，03 §4.2）。
- 存储直连面（G7/G12 测试判据）：同一 DB 文件只读连接（URI mode=ro）。
- 不含任何业务规则（阈值 / 状态合法性 / 权限判定在业务模块）。
- 时间戳一律由调用方经 runtime/clock.py 取值后传入（INTEGER Unix 毫秒），本模块不取时。

注意：db_path 必须是文件路径——每线程独立连接与 :memory: 不兼容（各线程会拿到不同内存库）。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from memserve.runtime.migrations import apply_migrations


class Store:
    """SQLite 存储基座：连接生命周期 + 事务 + 迁移应用 + 只读直连面。"""

    def __init__(self, db_path: str | Path):
        self._db_path = Path(db_path).resolve()
        if str(db_path) == ":memory:":
            raise ValueError("Store 需要文件路径：每线程独立连接与 :memory: 不兼容")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._lock = threading.Lock()
        self._all_connections: list[sqlite3.Connection] = []
        # 初始化连接：应用迁移（幂等；版本高于代码拒绝启动）
        conn = self.connection()
        apply_migrations(conn)

    def _connect(self) -> sqlite3.Connection:
        # check_same_thread=False 仅为允许 shutdown 时主线程统一 close；
        # 使用纪律仍是每线程只用自己线程局部持有的连接，不跨线程共享。
        conn = sqlite3.connect(self._db_path, timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=OFF")
        return conn

    def connection(self) -> sqlite3.Connection:
        """当前线程的连接（首次访问时创建并登记）。"""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
            with self._lock:
                self._all_connections.append(conn)
        return conn

    @contextmanager
    def transaction(self):
        """可重入事务上下文（T2.7 裁决 A，2026-12-04）：成功提交，任一步异常整体回滚。

        嵌套经 SAVEPOINT 组合：内层 RELEASE 并入外层事务（不提前提交），
        最外层 RELEASE + COMMIT 才真正提交；内层异常只回滚到该层保存点，外层异常整体回滚。
        最外层 BEGIN IMMEDIATE 预取写锁（防 WAL 读快照升级冲突 SQLITE_BUSY_SNAPSHOT）。
        用途：M07/M08/M09 在单事务内组合 M17/lifecycle 原语（database_rules §6.7：
        状态流转+冲突链+向量+FTS 单事务）；原语各自的事务调用成为嵌套内层，逻辑零改动。
        深度按线程局部计（每线程独立连接）；SAVEPOINT 本身开启事务，
        sqlite3 隐式 BEGIN 见 autocommit=0 不再重复开（与 legacy 事务控制兼容）。
        """
        conn = self.connection()
        depth = getattr(self._local, "txn_depth", 0)
        # 最外层且无环境事务时 BEGIN IMMEDIATE 预取写锁：WAL 下「事务内先读后写」
        # 遇他连接并发提交会触发 SQLITE_BUSY_SNAPSHOT（busy_timeout 不适用），
        # 预取写锁把冲突变为纯写-写等待（busy_timeout 生效）。锁序恒为
        # 业务锁（如每记忆锁）→ DB 写锁，无反向获取，无死锁。
        outermost = depth == 0 and not conn.in_transaction
        if outermost:
            conn.execute("BEGIN IMMEDIATE")
        sp = f"memserve_sp{depth}"
        conn.execute(f"SAVEPOINT {sp}")
        self._local.txn_depth = depth + 1
        try:
            yield conn
        except BaseException:
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            conn.execute(f"RELEASE SAVEPOINT {sp}")
            if outermost:
                conn.execute("ROLLBACK")
            raise
        else:
            conn.execute(f"RELEASE SAVEPOINT {sp}")
            if outermost:
                conn.execute("COMMIT")
        finally:
            self._local.txn_depth = depth

    def readonly_connection(self) -> sqlite3.Connection:
        """存储直连面（G7/G12）：同一 DB 文件只读连接，测试判据字段直读。

        调用方负责 close；只读连接不可写（SQLite URI mode=ro 强制）。

        **边界（2026-12-04 补注）：本只读面仅限同进程内使用。**
        WAL 模式下 mode=ro 需要 -shm 文件共享内存协调：同进程内主连接已持有 shm，
        只读连接可正常工作；跨进程只读（无写入者持有 shm）会失败或读不到 WAL 中
        未 checkpoint 的数据。跨进程场景须先由写入进程执行
        PRAGMA wal_checkpoint(TRUNCATE)，或改用 immutable=1（后者读不到未
        checkpoint 的 WAL 数据，且要求文件确实不再变化）。
        G7/G12 存储直连判据本身是同进程内的，不需要跨进程；此注释防误用。
        """
        uri = self._db_path.as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def close(self) -> None:
        """关闭全部登记连接（shutdown 用；WAL 文件保留，重启可恢复）。"""
        with self._lock:
            for conn in self._all_connections:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self._all_connections.clear()
        self._local = threading.local()
