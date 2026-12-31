"""以 stdio 启动 wenshu 本地 MCP Server。"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from mcp.server.stdio import stdio_server

from app.engine.domain import BANK_MINI_DOMAIN
from app.engine.execution import SQLiteExecutor
from app.engine.identity import IdentityError, IdentityRequest, LocalIdentityProvider
from app.engine.principals import PrincipalError, demo_principals
from app.engine.semantic.bank_mini import TABLE
from app.engine.semantic.loading import LoadingError, load_runtime_catalogs
from app.engine.tools import QueryTools
from app.mcp_server import create_mcp_server


async def serve(tools: QueryTools) -> None:
    server = create_mcp_server(tools)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--principal", required=True, help="由本地启动配置指定的演示调用方")
    parser.add_argument("--catalog-db", type=Path, default=Path("build/catalog.sqlite"))
    parser.add_argument("--business-db", type=Path, default=Path("build/business.sqlite"))
    args = parser.parse_args(argv)
    try:
        # 与 HTTP 入口一致走 IdentityProvider；MCP 是本地 stdio，身份来自启动参数而非网络头。
        identity = LocalIdentityProvider(demo_principals(TABLE))
        principal = identity.resolve(IdentityRequest({"X-Principal": args.principal})).query_principal()
        if not args.catalog_db.is_file() or not args.business_db.is_file():
            parser.error("请提供已初始化的语义目录库与演示业务库。")
        if args.catalog_db.samefile(args.business_db):
            parser.error("目录库与业务库必须使用不同文件。")
        catalogs = load_runtime_catalogs(args.catalog_db)
    except (PrincipalError, IdentityError, LoadingError, OSError) as exc:
        parser.error(str(exc))
    tools = QueryTools(
        catalogs,
        principal.scope,
        SQLiteExecutor(args.business_db),
        question="",
        dialect=BANK_MINI_DOMAIN.dialect,
        policy=BANK_MINI_DOMAIN.policy,
    )
    asyncio.run(serve(tools))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
