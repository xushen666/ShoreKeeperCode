from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from kama_claude.core.mcp.client import McpToolDef
from kama_claude.core.mcp.tool import McpTool
from kama_claude.core.permissions.policy import PermissionDecision, evaluate
from kama_claude.core.tools.builtin.code_exec import CodeExecTool
from kama_claude.core.tools.builtin.db_tools import DbQueryTool, DbSchemaTool
from kama_claude.core.tools.builtin.glob_files import GlobFilesTool
from kama_claude.core.tools.builtin.grep_search import GrepSearchTool
from kama_claude.core.tools.builtin.read_file import ReadFileTool


# 功能：验证文件检索工具 grep_search、glob_files 与带行号 read_file 正常工作并产出证据。
# 设计：在工作区创建真实文件并执行匹配，检查内容与返回的 file 证据定位。
async def test_file_tools_and_evidence(tmp_path: Path) -> None:
    sub = tmp_path / "pkg"
    sub.mkdir()
    target = sub / "mod.py"
    target.write_text("line1 = 'a'\nline2 = 'needle'\nline3 = 'b'\n", encoding="utf-8")

    glob_res = await GlobFilesTool(tmp_path).invoke({"pattern": "**/*.py"})
    assert "pkg/mod.py" in glob_res.content and glob_res.evidence

    grep_res = await GrepSearchTool(tmp_path).invoke({"pattern": "needle"})
    assert "pkg/mod.py:2:" in grep_res.content and grep_res.evidence[0]["source_type"] == "file"

    read_res = await ReadFileTool(tmp_path).invoke(
        {"path": "pkg/mod.py", "start_line": 2, "end_line": 2}
    )
    assert read_res.content == "line2 = 'needle'"
    assert "第 2–2 行" in read_res.evidence[0]["locator"]


# 功能：验证只读数据库工具可查 Schema 与 SELECT 数据，并严格拦截写操作 SQL。
# 设计：建立真实 SQLite 文件验证正常查询与 DROP/DELETE 拦截。
async def test_db_tools_readonly_enforcement(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO users VALUES (1, 'Alice')")

    schema = await DbSchemaTool(tmp_path).invoke({"db_path": "test.db"})
    assert "users" in schema.content and schema.evidence[0]["source_type"] == "database"

    query = await DbQueryTool(tmp_path).invoke({"db_path": "test.db", "sql": "SELECT * FROM users"})
    assert "Alice" in query.content and query.evidence[0]["source_type"] == "database"

    bad = await DbQueryTool(tmp_path).invoke({"db_path": "test.db", "sql": "DELETE FROM users"})
    assert bad.is_error and bad.error_type == "invalid_sql"


# 功能：验证 code_exec 沙箱剥离环境变量中的敏感凭证并捕获超长输出。
# 设计：临时注入 TEST_API_KEY 并执行 Python 脚本读取，断言打印结果为 MISSING。
async def test_code_exec_strips_credentials(tmp_path: Path) -> None:
    os.environ["KAMA_TEST_API_KEY"] = "secret-value-123"
    try:
        res = await CodeExecTool(tmp_path).invoke({
            "code": "import os; print(os.environ.get('KAMA_TEST_API_KEY', 'MISSING')); print(6 * 7)",
        })
        assert not res.is_error
        assert "MISSING" in res.content and "secret-value-123" not in res.content
        assert "42" in res.content and res.evidence[0]["source_type"] == "code_exec"
    finally:
        os.environ.pop("KAMA_TEST_API_KEY", None)


# 功能：验证 McpTool 对网页/浏览器工具的来源限制、非可信内容标记与权限默认策略。
# 设计：模拟 MCP 客户端返回网页文本，校验允许域名、越界域名拦截与默认审批策略。
async def test_mcp_wrapper_origin_and_policy() -> None:
    class _StubClient:
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
            return "Page body text"

    tool = McpTool(
        _StubClient(),  # type: ignore[arg-type]
        "browser",
        McpToolDef(name="open", description="open page"),
        domain="browser",
        requires_approval=False,
        allowed_origins=["http://127.0.0.1:8080"],
    )
    ok_res = await tool.invoke({"url": "http://127.0.0.1:8080/docs"})
    assert not ok_res.is_error
    assert "External Untrusted Content" in ok_res.content
    assert ok_res.evidence[0]["trust_level"] == "web_untrusted"

    deny_res = await tool.invoke({"url": "https://outside.example.com"})
    assert deny_res.is_error and deny_res.error_type == "permission_denied"

    assert evaluate("grep_search", {"pattern": "x"}) == PermissionDecision.ALLOW
    assert evaluate("db_query", {"sql": "SELECT 1"}) == PermissionDecision.ALLOW
    assert evaluate("code_exec", {"code": "print(1)"}) == PermissionDecision.ASK
    assert evaluate("browser__submit", {}) == PermissionDecision.ASK
