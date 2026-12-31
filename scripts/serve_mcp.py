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
    parser.add_argument(
        "--catalog-db", type=Path, default=Path("build/catalog.sqlite"), help="逻辑目录定位符"
    )
    parser.add_argument("--url", default=None, help="平台 PostgreSQL URL（默认读 WENSHU_DATABASE_URL）")
    parser.add_argument("--business-db", type=Path, default=Path("build/business.sqlite"))
    args = parser.parse_args(argv)
    try:
        # 与 HTTP 入口一致走 IdentityProvider；MCP 是本地 stdio，身份来自启动参数而非网络头。
        identity = LocalIdentityProvider(demo_principals(TABLE))
        principal = identity.resolve(IdentityRequest({"X-Principal": args.principal})).query_principal()
        if not args.business_db.is_file():
            parser.error("请提供已初始化的演示业务库（业务库为只读 SQLite 文件）。")
        if args.catalog_db == args.business_db:
            parser.error("目录定位符与业务库路径不能相同。")
        catalogs = load_runtime_catalogs(args.catalog_db, target=args.url)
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
