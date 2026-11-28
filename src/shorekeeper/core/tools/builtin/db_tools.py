from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from shorekeeper.core.retrieval.base import content_hash
from shorekeeper.core.tools.base import BaseTool, ToolResult
from shorekeeper.core.tools.guard import wrap_empty_result
from shorekeeper.core.workspace_paths import ensure_not_sensitive_path, resolve_workspace_path

_ALLOWED_SQL_HEAD = re.compile(r"^\s*(?:SELECT|WITH|EXPLAIN|PRAGMA\s+table_info)\b", re.I)
_FORBIDDEN_SQL = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|ATTACH|DETACH|VACUUM|REINDEX)\b",
    re.I,
)


# 检查 SQL 字符串是否严格属于单条只读查询语句。
def is_readonly_sql(sql: str) -> bool:
    stripped = sql.strip().rstrip(";").strip()
    if not stripped or ";" in stripped:
        return False
    if not _ALLOWED_SQL_HEAD.match(stripped):
        return False
    if _FORBIDDEN_SQL.search(stripped):
        return False
    return True


# 解析并以强制只读 URI 模式打开本地 SQLite 数据库。
def _open_readonly(
    db_path_str: str, workspace_root: Path | None,
) -> tuple[Path, sqlite3.Connection]:
    path = resolve_workspace_path(Path(db_path_str), workspace_root)
    ensure_not_sensitive_path(path)
    if not path.is_file():
        raise FileNotFoundError(f"database file not found: {db_path_str}")
    conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return path, conn


class DbSchemaParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    db_path: str = Field(min_length=1)
    table: str | None = None


class DbSchemaTool(BaseTool):
    params_model = DbSchemaParams
    name = "db_schema"
    description = (
        "Inspect table names and column definitions of a workspace SQLite database "
        "in read-only mode."
    )
    input_schema = DbSchemaParams.model_json_schema()

    # 保存工作区根目录用于路径边界核验。
    def __init__(self, workspace_root: Path | None = None) -> None:
        self._workspace_root = workspace_root

    # 返回库表及列定义元数据，并登记为 database 类型证据。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        parsed = DbSchemaParams.model_validate(params)
        path, conn = _open_readonly(parsed.db_path, self._workspace_root)
        with closing(conn):
            tables = [
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') "
                    "AND name NOT LIKE 'sqlite_%' ORDER BY name"
                ).fetchall()
            ]
            if parsed.table:
                if parsed.table not in tables:
                    return wrap_empty_result("db_schema", "empty", detail=parsed.table)
                targets = [parsed.table]
            else:
                targets = tables[:30]
            schema_info: dict[str, list[dict[str, Any]]] = {}
            for tbl in targets:
                cols = conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()
                schema_info[tbl] = [
                    {
                        "name": col["name"],
                        "type": col["type"],
                        "pk": bool(col["pk"]),
                    }
                    for col in cols
                ]
        if not schema_info:
            return wrap_empty_result("db_schema", "empty", detail=parsed.db_path)
        rendered = json.dumps(schema_info, ensure_ascii=False, indent=2)
        return ToolResult(
            content=rendered,
            status="ok",
            evidence=[{
                "source_type": "database",
                "uri": f"sqlite://{parsed.db_path}",
                "title": path.name,
                "locator": f"Schema ({len(schema_info)} tables)",
                "snippet": rendered[:1200],
                "content_hash": content_hash(rendered),
                "trust_level": "primary_tool",
                "retrieved_at": datetime.now(UTC).isoformat(),
                "scope": "workspace",
            }],
        )


class DbQueryParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    db_path: str = Field(min_length=1)
    sql: str = Field(min_length=1, max_length=2000)
    max_rows: int = Field(default=100, ge=1, le=500)


class DbQueryTool(BaseTool):
    params_model = DbQueryParams
    name = "db_query"
    description = (
        "Execute a single read-only SQL query (SELECT / WITH / EXPLAIN / PRAGMA table_info) "
        "against a workspace SQLite database with row limits."
    )
    input_schema = DbQueryParams.model_json_schema()

    # 保存工作区根目录用于路径边界核验。
    def __init__(self, workspace_root: Path | None = None) -> None:
        self._workspace_root = workspace_root

    # 校验并执行只读 SQL 查询，返回列头、截断行预览与 database 证据。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        parsed = DbQueryParams.model_validate(params)
        if not is_readonly_sql(parsed.sql):
            return ToolResult(
                content="仅允许单条只读 SQL（SELECT/WITH/EXPLAIN/PRAGMA table_info），禁止写操作。",
                is_error=True,
                error_type="invalid_sql",
                status="error",
            )
        path, conn = _open_readonly(parsed.db_path, self._workspace_root)
        try:
            with closing(conn):
                cursor = conn.execute(parsed.sql)
                columns = [desc[0] for desc in (cursor.description or ())]
                rows = cursor.fetchmany(parsed.max_rows + 1)
                truncated = len(rows) > parsed.max_rows
                shown = rows[: parsed.max_rows]
        except sqlite3.Error as exc:
            return ToolResult(
                content=f"SQL 执行失败: {exc}",
                is_error=True,
                error_type="invalid_sql",
                status="error",
            )
        if not shown:
            return wrap_empty_result("db_query", "empty", detail=parsed.sql[:80])
        records = [{col: row[idx] for idx, col in enumerate(columns)} for row in shown]
        payload = {
            "columns": columns,
            "row_count": len(records),
            "truncated": truncated,
            "rows": records,
        }
        rendered = json.dumps(payload, ensure_ascii=False, default=str)
        return ToolResult(
            content=rendered,
            status="ok",
            evidence=[{
                "source_type": "database",
                "uri": f"sqlite://{parsed.db_path}",
                "title": path.name,
                "locator": f"SQL: {parsed.sql.strip()[:80]} ({len(records)} rows)",
                "snippet": rendered[:1200],
                "content_hash": content_hash(rendered),
                "trust_level": "primary_tool",
                "retrieved_at": datetime.now(UTC).isoformat(),
                "scope": "workspace",
            }],
        )
