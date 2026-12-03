-- AUTO-GENERATED from memserve/runtime/migrations.py — 请勿手改
-- 生成命令（仓库根目录执行）:
--   python memserve/runtime/migrations.py --export-sql scripts/sql/schema.sql
-- 改迁移必须同步重新导出；一致性校验: tests/unit/test_schema_sql_in_sync.py
-- 说明: 不含 SQLite 内部对象（sqlite_sequence、FTS5 影子表），执行本脚本时自动创建。
-- schema version: 1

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
    );

CREATE TABLE memory_vectors (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        memory_id TEXT    NOT NULL UNIQUE CHECK (length(memory_id) = 26),
        embedding BLOB    NOT NULL
    );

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
    );

CREATE TABLE conflict_records (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        record_id        TEXT    NOT NULL UNIQUE CHECK (length(record_id) = 26),
        new_memory_id    TEXT    NOT NULL CHECK (length(new_memory_id) = 26),
        old_memory_id    TEXT    NOT NULL CHECK (length(old_memory_id) = 26),
        basis_source_ref TEXT    NOT NULL CHECK (json_valid(basis_source_ref)),
        decided_at       INTEGER NOT NULL
    );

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
    );

CREATE TABLE schema_meta (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        meta_key   TEXT NOT NULL UNIQUE,
        meta_value TEXT NOT NULL
    );

CREATE INDEX idx_memories_scope_state ON memories (namespace, user_id, agent_id, state);

CREATE INDEX idx_memories_namespace_state ON memories (namespace, state);

CREATE INDEX idx_memories_state_changed ON memories (state, state_changed_at);

CREATE INDEX idx_memories_source_task ON memories (source_task_id);

CREATE INDEX idx_memories_created ON memories (created_at);

CREATE INDEX idx_tasks_status_retry ON tasks (status, next_retry_at);

CREATE INDEX idx_tasks_status_lease ON tasks (status, lease_expires_at);

CREATE INDEX idx_tasks_status_created ON tasks (status, created_at);

CREATE INDEX idx_tasks_dedup ON tasks (namespace, user_id, agent_id, content_hash, created_at);

CREATE INDEX idx_tasks_retain ON tasks (retain_until);

CREATE INDEX idx_conflicts_old ON conflict_records (old_memory_id);

CREATE INDEX idx_conflicts_new ON conflict_records (new_memory_id);

CREATE INDEX idx_idempotency_expires ON idempotency_records (expires_at);

CREATE VIRTUAL TABLE memories_fts USING fts5(
        content,
        content='memories',
        content_rowid='id',
        tokenize='trigram'
    );
