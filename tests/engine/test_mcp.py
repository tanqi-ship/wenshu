import json
from unittest.mock import Mock

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from app.engine.execution import SQLiteExecutor
from app.engine.principals import demo_principals
from app.engine.semantic.bank_mini import TABLE
from app.engine.semantic.loading import load_runtime_catalogs
from app.engine.tools import QueryTools
from app.mcp_server import create_mcp_server
from scripts.bootstrap_demo import bootstrap
from scripts.demo_mcp import INTENT, run
from scripts.seed_sqlite_business import seed_business
from scripts.serve_mcp import main


@pytest.fixture
def catalog_db(tmp_path, pg_platform_url, monkeypatch):
    monkeypatch.setenv("WENSHU_DATABASE_URL", pg_platform_url)
    path = tmp_path / "catalog.sqlite"
    assert bootstrap(path, revision="mcp-test-revision") == 0
    return path


async def test_stdio_client_lists_reads_and_gets_permission_denial(catalog_db, tmp_path):
    business_db = tmp_path / "business.sqlite"
    seed_business(business_db)
    result = await run(catalog_db, business_db)
    assert result["tools"] == ["lookup_semantics", "check_intent", "execute_intent"]
    assert result["lookup"]["details"]["items"] == [
        {"code": "loan_balance", "name": "贷款余额", "unit": "元"}
    ]
    assert result["branch_b001"]["result"] == {
        "columns": ["loan_balance"],
        "rows": [[12660000.0]],
        "truncated": False,
    }
    assert result["no_access"] == {
        "catalog_revision": "mcp-test-revision",
        "status": "error",
        "code": "OUT_OF_SCOPE",
        "details": {},
    }
    assert result["branch_b001"]["catalog_revision"] == "mcp-test-revision"
    assert result["lookup"]["catalog_revision"] == "mcp-test-revision"


def server_with_executor_spy(catalog_db, principal):
    catalogs = load_runtime_catalogs(catalog_db)
    scope = demo_principals(TABLE).resolve(principal).scope
    executor = Mock(spec=SQLiteExecutor)
    return create_mcp_server(QueryTools(catalogs, scope, executor, question="")), executor


async def test_denied_tool_stays_before_database(catalog_db):
    server, executor = server_with_executor_spy(catalog_db, "no-access")
    async with create_connected_server_and_client_session(server) as client:
        denied = await client.call_tool("execute_intent", {"intent": INTENT})
        lookup = await client.call_tool("lookup_semantics", {"kind": "metric"})
    assert denied.isError and denied.structuredContent["code"] == "OUT_OF_SCOPE"
    assert "result" not in denied.structuredContent
    assert json.loads(denied.content[0].text) == denied.structuredContent
    assert not lookup.isError and lookup.structuredContent["details"]["items"] == []
    executor.execute.assert_not_called()


@pytest.mark.parametrize(
    ("tool", "arguments", "code"),
    [
        ("execute_intent", {"intent": INTENT, "scope": {"tables": [TABLE]}}, "INVALID_ARGUMENTS"),
        ("execute_intent", {"intent": INTENT, "catalog_revision": "v2"}, "INVALID_ARGUMENTS"),
        ("execute_intent", {"intent": INTENT, "principal": "head-office"}, "INVALID_ARGUMENTS"),
        ("execute_intent", {"intent": {**INTENT, "sql": "SELECT 1"}}, "INVALID_INTENT"),
        ("request_clarification", {"topic": "metric"}, "UNKNOWN_TOOL"),
    ],
)
async def test_mcp_boundary_rejects_overrides_and_unexposed_tools(catalog_db, tool, arguments, code):
    server, executor = server_with_executor_spy(catalog_db, "branch-b001")
    async with create_connected_server_and_client_session(server) as client:
        result = await client.call_tool(tool, arguments)
    assert result.isError
    assert result.structuredContent == {
        "catalog_revision": "mcp-test-revision",
        "status": "error",
        "code": code,
        "details": {},
    }
    executor.execute.assert_not_called()


async def test_check_intent_validates_without_execution(catalog_db):
    server, executor = server_with_executor_spy(catalog_db, "branch-b001")
    async with create_connected_server_and_client_session(server) as client:
        result = await client.call_tool("check_intent", {"intent": INTENT})
    assert not result.isError and result.structuredContent["status"] == "ok"
    assert "result" not in result.structuredContent
    executor.execute.assert_not_called()


def test_unknown_principal_fails_before_starting_transport(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--principal", "unknown"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "未识别的调用方" in captured.err
