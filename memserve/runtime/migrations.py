"""MemServe 数据库迁移 —— DDL 唯一真相源。

本模块只含模式定义（DDL）与迁移版本管理，不含任何业务逻辑。
完整建表与索引 DDL 的导出产物为 scripts/sql/schema.sql（AUTO-GENERATED，勿手改）：

    python memserve/runtime/migrations.py --export-sql scripts/sql/schema.sql

改迁移必须同步重新导出（docs/rules/database_rules.md §5、CLAUDE.md 提交检查项）；
一致性由 tests/unit/test_schema_sql_in_sync.py 校验（重新导出到临时文件比对）。
设计文档 docs/02-design/03-数据库设计.md §9 指向该导出物，不再内嵌完整 SQL。

约定（详见 docs/02-design/03-数据库设计.md）：
- 时间戳统一 INTEGER Unix 毫秒（UTC），展示层转换；
- 内部主键统一 id INTEGER PRIMARY KEY AUTOINCREMENT（不对外暴露）；对外业务 ID
  （memory_id / task_id / record_id）为独立 ULID 列（TEXT 26 字符定长，Crockford
  Base32），跨表逻辑关联一律存 ULID；禁止物理外键
  （docs/rules/database_rules.md §4.2），关联完整性由应用层维护；
- JSON 列（messages / content_history / tags / source_ref / conflict_ref /
  basis_source_ref）为明确约定的结构化存储（database_rules.md §3.7 例外条款），
  结构定义见数据库设计文档 §2.7；
- 可配置参数（user_id 长度上限、标签数上限、重试上限、各保留期等）不固化进
  DB 约束，由应用层按 M16 配置校验；DB CHECK 仅覆盖需求冻结的枚举与固定值域。
"""

import argparse
import re
import sqlite3
from pathlib import Path

# v1 = 设计期基线（2026-12-04 冻结）：设计期无部署实例、无存量库，允许直接修订。
# 闸：一旦存在任何部署实例（含测试机、演示机），此后所有变更必须新增版本号走
# 增量迁移，禁止再修改已发布版本（database_rules.md §5、数据库设计文档 §9）。
SCHEMA_VERSION = 1

_M001 = [
    # ---------- 记忆条目（需求 2.1；M10 记忆域，读写经 M17） ----------
    """
    CREATE TABLE memories (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        memory_id        TEXT    NOT NULL UNIQUE CHECK (length(memory_id) = 26),
        namespace        TEXT    NOT NULL CHECK (length(namespace) > 0),
        user_id          TEXT    NOT NULL CHECK (length(user_id) > 0),
        agent_id         TEXT    NOT NULL CHECK (length(agent_id) > 0),
        type             TEXT    NOT NULL CHECK (type IN (
                             'preference_identity',
                             'project_context',
                             'conversation_conclusion')),
        content          TEXT    NOT NULL CHECK (length(content) > 0),
        content_history  TEXT    NOT NULL DEFAULT '[]'
                             CHECK (json_valid(content_history)),
        importance       REAL    NOT NULL
                             CHECK (importance >= 0.0 AND importance <= 1.0),
        tags             TEXT    NOT NULL DEFAULT '[]' CHECK (json_valid(tags)),
        state            TEXT    NOT NULL DEFAULT 'active' CHECK (state IN (
                             'active', 'superseded', 'archived', 'deleted')),
        state_changed_at INTEGER NOT NULL,
        source_ref       TEXT    NOT NULL CHECK (json_valid(source_ref)),
        source_task_id   TEXT    NOT NULL CHECK (length(source_task_id) = 26),
        created_at       INTEGER NOT NULL,
        last_seen_at     INTEGER NOT NULL,
        conflict_ref     TEXT    CHECK (json_valid(conflict_ref))
    )
    """,
    # ---------- 记忆向量（架构 D1：BLOB 事实源 + 进程内 numpy 索引；M17） ----------
    """
    CREATE TABLE memory_vectors (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        memory_id TEXT    NOT NULL UNIQUE CHECK (length(memory_id) = 26),
        embedding BLOB    NOT NULL
    )
    """,
    # ---------- 提取任务（需求 2.5；M03 受理 / M04 队列） ----------
    """
    CREATE TABLE tasks (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id          TEXT    NOT NULL UNIQUE CHECK (length(task_id) = 26),
        namespace        TEXT    NOT NULL CHECK (length(namespace) > 0),
        user_id          TEXT    NOT NULL CHECK (length(user_id) > 0),
        agent_id         TEXT    NOT NULL CHECK (length(agent_id) > 0),
        idempotency_key  TEXT,
        messages         TEXT    CHECK (messages IS NULL OR json_valid(messages)),
        content_hash     TEXT    NOT NULL CHECK (length(content_hash) = 64),
        status           TEXT    NOT NULL DEFAULT 'pending' CHECK (status IN (
                             'pending', 'running', 'extracted', 'failed')),
        retry_count      INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
        next_retry_at    INTEGER,
        lease_expires_at INTEGER,
        error_type       TEXT    CHECK (error_type IN (
                             'timeout', 'http_429', 'http_5xx',
                             'http_400', 'content_violation')),
        last_error_at    INTEGER,
        created_at       INTEGER NOT NULL,
        retain_until     INTEGER
    )
    """,
    # ---------- 冲突链记录（需求 2.2 四要素；M09 裁决） ----------
    """
    CREATE TABLE conflict_records (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        record_id        TEXT    NOT NULL UNIQUE CHECK (length(record_id) = 26),
        new_memory_id    TEXT    NOT NULL CHECK (length(new_memory_id) = 26),
        old_memory_id    TEXT    NOT NULL CHECK (length(old_memory_id) = 26),
        basis_source_ref TEXT    NOT NULL CHECK (json_valid(basis_source_ref)),
        decided_at       INTEGER NOT NULL
    )
    """,
    # ---------- 幂等记录（REQ-023：7 天保留期内同 key 返回首次受理；M03 写 / M14 清理） ----------
    """
    CREATE TABLE idempotency_records (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        namespace       TEXT    NOT NULL CHECK (length(namespace) > 0),
        user_id         TEXT    NOT NULL CHECK (length(user_id) > 0),
        agent_id        TEXT    NOT NULL CHECK (length(agent_id) > 0),
        idempotency_key TEXT    NOT NULL CHECK (length(idempotency_key) > 0),
        task_id         TEXT    NOT NULL CHECK (length(task_id) = 26),
        created_at      INTEGER NOT NULL,
        expires_at      INTEGER NOT NULL,
        UNIQUE (namespace, user_id, agent_id, idempotency_key)
    )
    """,
    # ---------- 模式元数据（向量维度校验 meta 表；M16/M17 启动校验） ----------
    """
    CREATE TABLE schema_meta (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        meta_key   TEXT NOT NULL UNIQUE,
        meta_value TEXT NOT NULL
    )
    """,
    # ---------- memories 索引 ----------
    # 候选集 top-N / search / get_core / 用户维度列表（作用域强制，M17 原语）
    "CREATE INDEX idx_memories_scope_state ON memories (namespace, user_id, agent_id, state)",
    # 单 namespace 容量淘汰（AC-009-6）
    "CREATE INDEX idx_memories_namespace_state ON memories (namespace, state)",
    # archived/deleted 保留期满物理清理（AC-009-2/3）
    "CREATE INDEX idx_memories_state_changed ON memories (state, state_changed_at)",
    # 原文期满时按任务定位受影响记忆，置 source_ref 过期标记（AC-024-3）
    "CREATE INDEX idx_memories_source_task ON memories (source_task_id)",
    # 治理列表分页排序（REQ-013）
    "CREATE INDEX idx_memories_created ON memories (created_at)",
    # ---------- tasks 索引 ----------
    # 调度领取到期 pending（含退避等待判定，2.4）
    "CREATE INDEX idx_tasks_status_retry ON tasks (status, next_retry_at)",
    # 租约超时回收（AC-005-6）
    "CREATE INDEX idx_tasks_status_lease ON tasks (status, lease_expires_at)",
    # 失败任务列表 / 治理查询（REQ-013 / AC-005-4）
    "CREATE INDEX idx_tasks_status_created ON tasks (status, created_at)",
    # content_hash 24h 窗口去重（AC-023-2/3，作用域已确认 = namespace+user+agent）
    "CREATE INDEX idx_tasks_dedup ON tasks (namespace, user_id, agent_id, content_hash, created_at)",
    # 原文保留期满清理扫描（REQ-024 / AC-024-1/2）
    "CREATE INDEX idx_tasks_retain ON tasks (retain_until)",
    # ---------- conflict_records 索引 ----------
    # 冲突链双向遍历（被谁替换 / 替换了谁，REQ-006 / AC-013-5）
    "CREATE INDEX idx_conflicts_old ON conflict_records (old_memory_id)",
    "CREATE INDEX idx_conflicts_new ON conflict_records (new_memory_id)",
    # ---------- idempotency_records 索引 ----------
    # 期满记录清理（REQ-023 / AC-023-4）
    "CREATE INDEX idx_idempotency_expires ON idempotency_records (expires_at)",
    # ---------- FTS5 关键词索引（架构 D6：trigram；外部内容表，应用层同事务双写） ----------
    """
    CREATE VIRTUAL TABLE memories_fts USING fts5(
        content,
        content='memories',
        content_rowid='id',
        tokenize='trigram'
    )
    """,
]

MIGRATIONS: dict[int, list[str]] = {1: _M001}


def apply_migrations(conn) -> None:
    """按版本顺序应用未执行的迁移，每个版本一个事务。仅模式操作，无业务逻辑。

    版本记录于 PRAGMA user_version；库版本高于代码版本时拒绝启动
    （防止旧代码写坏新库）。启动校验的其余步骤（SQLite 能力 / 向量维度 /
    BLOB 长度）见数据库设计文档 §4，由 runtime.bootstrap 编排。
    """
    (current,) = conn.execute("PRAGMA user_version").fetchone()
    if current > SCHEMA_VERSION:
        raise RuntimeError(
            f"database schema version {current} is newer than code version "
            f"{SCHEMA_VERSION}; refusing to start"
        )
    for version in range(current + 1, SCHEMA_VERSION + 1):
        with conn:
            for ddl in MIGRATIONS[version]:
                conn.execute(ddl)
            conn.execute(f"PRAGMA user_version = {version}")


# ---------- DDL 导出（scripts/sql/schema.sql 的唯一生成路径） ----------

EXPORT_HEADER = (
    "-- AUTO-GENERATED from memserve/runtime/migrations.py — 请勿手改\n"
    "-- 生成命令（仓库根目录执行）:\n"
    "--   python memserve/runtime/migrations.py --export-sql scripts/sql/schema.sql\n"
    "-- 改迁移必须同步重新导出；一致性校验: tests/unit/test_schema_sql_in_sync.py\n"
    "-- 说明: 不含 SQLite 内部对象（sqlite_sequence、FTS5 影子表），执行本脚本时自动创建。\n"
)


def export_sql() -> str:
    """在内存库执行全部迁移，从 sqlite_master 按创建顺序导出完整 DDL 文本。

    排除 SQLite 内部对象（sqlite_sequence 与 FTS5 影子表）：它们由
    AUTOINCREMENT / CREATE VIRTUAL TABLE 自动创建，且 SQLite 禁止手工建
    sqlite_sequence——排除后导出物是可直接执行的纯 SQL 脚本。
    输出确定性（同一 SCHEMA_VERSION 与 SQLite 能力下逐字节一致），
    供 --export-sql 与一致性用例共用。
    """
    virtual_tables = re.findall(
        r"CREATE VIRTUAL TABLE (\w+)", "\n".join(
            ddl for stmts in MIGRATIONS.values() for ddl in stmts
        )
    )
    conn = sqlite3.connect(":memory:")
    try:
        apply_migrations(conn)
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY rowid"
        ).fetchall()
    finally:
        conn.close()
    kept = [
        sql.strip()
        for name, sql in rows
        if name != "sqlite_sequence"
        and not any(name.startswith(vt + "_") for vt in virtual_tables)
    ]
    body = ";\n\n".join(kept) + ";\n"
    return EXPORT_HEADER + f"-- schema version: {SCHEMA_VERSION}\n\n" + body


def _main(argv=None) -> None:
    parser = argparse.ArgumentParser(
        description="MemServe 数据库迁移工具（仅模式操作，无业务逻辑）"
    )
    parser.add_argument(
        "--export-sql",
        metavar="PATH",
        help="导出完整建表与索引 DDL 到指定文件（自动生成物，勿手改）",
    )
    args = parser.parse_args(argv)
    if args.export_sql:
        path = Path(args.export_sql)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(export_sql(), encoding="utf-8", newline="\n")
        print(f"已导出 DDL -> {path}")
    else:
        parser.print_help()


if __name__ == "__main__":
    _main()