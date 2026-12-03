"""schema.sql 与迁移代码的一致性校验（docs/rules/database_rules.md §5）。

改 memserve/runtime/migrations.py 必须同步重新导出 scripts/sql/schema.sql：

    python memserve/runtime/migrations.py --export-sql scripts/sql/schema.sql

本用例重新导出到临时文件，与仓库内 scripts/sql/schema.sql 逐字节比对，
不一致即失败。schema.sql 为自动生成物，禁止手改。
"""

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_PATH = REPO_ROOT / "memserve" / "runtime" / "migrations.py"
SCHEMA_SQL_PATH = REPO_ROOT / "scripts" / "sql" / "schema.sql"


def _load_migrations():
    # 按文件路径加载，避免依赖包初始化（runtime 包其余模块尚未实施）
    spec = importlib.util.spec_from_file_location("memserve_migrations", MIGRATIONS_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_schema_sql_in_sync(tmp_path):
    migrations = _load_migrations()
    exported = tmp_path / "schema.sql"
    exported.write_text(migrations.export_sql(), encoding="utf-8", newline="\n")

    assert SCHEMA_SQL_PATH.exists(), (
        "缺少 scripts/sql/schema.sql，请先执行: "
        "python memserve/runtime/migrations.py --export-sql scripts/sql/schema.sql"
    )
    assert SCHEMA_SQL_PATH.read_bytes() == exported.read_bytes(), (
        "scripts/sql/schema.sql 与 migrations.py 不一致（改迁移必须同步重新导出）: "
        "python memserve/runtime/migrations.py --export-sql scripts/sql/schema.sql"
    )