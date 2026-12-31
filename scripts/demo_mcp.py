"""使用独立 MCP 客户端演示语义查找、只读出数和权限拒绝。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from app.platform_db.engine import resolve_platform_database_url
from scripts.bootstrap_demo import bootstrap
from scripts.seed_sqlite_business import seed_business

INTENT = {
    "metrics": ["贷款余额"],
    "time": {"grain": "month_end", "points": ["2026-04-30"]},
    "unresolved": [],
}


@asynccontextmanager
async def connect(
    catalog_db: Path | str,
    business_db: Path,
    principal: str,
    *,
    database_url: str | None = None,
):
    env = dict(os.environ)
    env["WENSHU_DATABASE_URL"] = resolve_platform_database_url(database_url)
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "scripts.serve_mcp",
            "--catalog-db",
            str(catalog_db),
            "--business-db",
            str(business_db),
            "--principal",
            principal,
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
    )
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        yield session


async def run(catalog_db: Path | str, business_db: Path, *, database_url: str | None = None) -> dict:
    async with asyncio.timeout(30):
        async with connect(catalog_db, business_db, "branch-b001", database_url=database_url) as session:
            tools = await session.list_tools()
            lookup = await session.call_tool("lookup_semantics", {"kind": "metric", "name": "贷款余额"})
            allowed = await session.call_tool("execute_intent", {"intent": INTENT})
        async with connect(catalog_db, business_db, "no-access", database_url=database_url) as session:
            denied = await session.call_tool("execute_intent", {"intent": INTENT})
    if (
        lookup.isError
        or not lookup.structuredContent
        or allowed.isError
        or not allowed.structuredContent
        or not denied.isError
        or not denied.structuredContent
        or denied.structuredContent.get("code") != "OUT_OF_SCOPE"
    ):
        raise RuntimeError("MCP 演示的查找、查询或权限拒绝未达到预期。")
    return {
        "tools": [tool.name for tool in tools.tools],
        "lookup": lookup.structuredContent,
        "branch_b001": allowed.structuredContent,
        "no_access": denied.structuredContent,
    }


def main() -> int:
    with TemporaryDirectory(prefix="wenshu-mcp-") as temporary:
        directory = Path(temporary)
        catalog_db, business_db = directory / "catalog.sqlite", directory / "business.sqlite"
        with redirect_stdout(sys.stderr):
            if bootstrap(catalog_db) != 0:
                raise RuntimeError("无法初始化演示目录。")
        seed_business(business_db)
        print(json.dumps(asyncio.run(run(catalog_db, business_db)), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
