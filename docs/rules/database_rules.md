# 数据库设计规范

## 1. 目的与基本原则

本规范用于指导数据库概念、逻辑和物理设计，保证数据模型一致、完整、安全且易维护。

**项目特异性条款（§6）优先于通用条款；两者冲突时以 §6 为准。**

## 2. 命名规范

1. 数据库对象默认使用小写英文和下划线分隔的 `snake_case`。
2. 表名、字段名应表达明确业务含义，避免拼音、无意义缩写和含糊名称。
3. 表名单复数风格应在项目中统一。
4. 主键默认命名为 `id`；外键采用关联实体名加 `_id`，例如 `user_id`。
5. 时间字段应明确表达含义，例如 `created_at`、`updated_at`。
6. 避免使用数据库保留字作为对象名称。
7. 命名规则一经确认，应在新增表和字段中保持一致。

## 3. 表与字段设计

1. 字段类型应准确表达数据含义，避免所有字段统一使用字符串或过大的类型。
2. 必填字段应设置 `NOT NULL`；仅在业务允许缺失时使用可空字段。
3. 默认值必须有明确业务含义，不得掩盖数据缺失或无效状态。
4. 本项目无金额字段，此条不适用。
5. 日期时间字段一律为 INTEGER，Unix 毫秒，UTC；禁止 ISO8601 文本。
6. 状态字段应具有明确、有限且有文档说明的取值集合。
7. 不得将多个独立业务值拼接到一个字段，除非该字段确实表示不可拆分内容或采用明确约定的结构化存储。

## 4. 主键、外键与完整性约束

1. 表必须要设计主键，主键生成策略应在项目中统一使用自增主键，主键必须唯一、非空，并稳定标识一条记录。
2. 禁止使用物理外键，不得通过 `SQL`、`ORM` 模型或数据库迁移创建 `FOREIGN KEY` 约束。
3. 表之间通过逻辑关联字段建立关系，由应用层负责关联校验和业务完整性维护。
4. 业务上必须唯一的值应使用唯一约束，而不应只依赖应用代码检查。
5. 数据完整性不能只依赖前端校验；服务端应校验输入，数据库约束应作为重要防线。
6. 对外只暴露 ULID 业务 ID（TEXT 26 字符定长），不暴露自增整数主键；业务 ID 为独立列，与内部自增主键（第 1 条）并存。
7. 内部自增 id 仅用于 rowid 优化与物理定位，任何跨表关联一律使用 ULID 业务 ID，不得混用内部 id 作关联键。

## 5. 迁移与 DDL 导出

1. DDL 唯一真相源是迁移代码 `memserve/runtime/migrations.py`；表结构变更一律走新版本增量迁移，不得手改任何导出物。
2. `scripts/sql/schema.sql` 为完整建表与索引 DDL 的导出产物（纯 SQL，可直接执行），由以下命令生成，文件头标注 AUTO-GENERATED，禁止手工维护：
   `python memserve/runtime/migrations.py --export-sql scripts/sql/schema.sql`
3. **改迁移必须同步重新导出**：任何对 `migrations.py` 的模式变更，同一次提交内必须重新导出 `schema.sql`，并保证一致性用例 `tests/unit/test_schema_sql_in_sync.py` 通过（重新导出到临时文件与仓库内 `schema.sql` 逐字节比对，不一致即失败）。
4. 设计文档不内嵌完整 DDL，指向 `schema.sql`（当前为 `docs/02-design/03-数据库设计.md` §9），避免第三处真相。

## 6. 项目特异性约束

> 本节优先于通用条款（§1）。8 条已逐项对照 `docs/02-design/03-数据库设计.md` 与 `scripts/sql/schema.sql` 核对落地（2026-12-04）。

1. 禁止创建 FOREIGN KEY 约束（DDL 与迁移都不写）。表间靠逻辑字段关联，应用层在事务内校验。理由：SQLite 外键默认关闭；切换 embedding provider 时要批量重写向量，外键会限制运维。
2. 所有时间字段为 INTEGER，Unix 毫秒，UTC。代码禁止 `datetime.now()` / `time.time()` / `datetime.utcnow()`，SQL 禁止 `CURRENT_TIMESTAMP` / `date('now')` / `strftime`；取时一律经 `runtime/clock.py`。
3. 全部枚举字段必须写 CHECK：state / type / status / error_type，取值集合以需求文档为准；不满足时降级为 fail 而非静默。
4. 分数字段（importance / freshness_score / score）用 REAL + CHECK (x >= 0 AND x <= 1)；禁止对分数做等值比较，只用范围与容差。注：freshness_score / score 为 M11 运行时计算值、不落库，本条约束应用层与未来可能持久化的字段。
5. 向量存 BLOB（float32 小端）；维度不写死在表字段，schema_meta 记录 embedding_model / embedding_dim / rebuilt_at；读写前校验字节数 ÷ 4 = 维度，启动时配置与 meta 不一致则拒绝启动并提示全量重建。
6. FTS5 用独立虚拟表（外部内容表 `content='memories'`、`content_rowid='id'`，rowid 与 memories.id 对齐），与应用层在同一事务内双写，禁止触发器；启动时抽样比对条数，提供全量重建命令（外部内容表支持 `'rebuild'`；2026-12-04 实测 contentless 不支持 `'rebuild'`，故采用外部内容表，经裁决保留）。
7. 一次业务写入的复合操作（状态流转 + 冲突链 + 向量 + FTS5）必须单事务，任一步失败整体回滚。
8. 查询必须显式列出列名，禁止 `SELECT *`。