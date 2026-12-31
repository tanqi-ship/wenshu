"""控制注册表 CLI：初始化、列出与查看域、数据源和扫描任务。

连接平台 PostgreSQL 库（ADR-0057）。表结构由 ``uv run alembic upgrade head`` 显式迁移，本 CLI 只读校验版本。

安全边界：DSN 只从环境变量读入并写入控制库，**不打印、不写报告**；``list`` 与
``show`` 一律走 ``public_view()``，只显示连接串是否存在。

用法::

    uv run python -m scripts.control init --with-defaults
    uv run python -m scripts.control list
    uv run python -m scripts.control show chinook
"""

from __future__ import annotations

import argparse
import os
import sys

from app.engine.control import (
    ControlError,
    ControlRepository,
    DataSourceConnection,
    DomainRecord,
)
from scripts.serve import CHINOOK_CASSETTES, DEFAULT_CASSETTES

CHINOOK_DSN_ENV = "WENSHU_CHINOOK_DATABASE_URL"


def _bank_domain() -> DomainRecord:
    return DomainRecord(
        domain_id="bank-mini",
        name="银行演示域",
        domain_code="bank-mini",
        catalog_db="build/catalog.sqlite",
        app_db="build/app.sqlite",
        session_db="build/session.sqlite",
        source_id="demo-domain",
        principal_set="demo-bank",
        cassettes=tuple(str(path) for path in DEFAULT_CASSETTES),
    )


def _chinook_domain() -> DomainRecord:
    return DomainRecord(
        domain_id="chinook",
        name="Chinook 数字音乐商店",
        domain_code="chinook",
        catalog_db="build/chinook/catalog.sqlite",
        app_db="build/chinook/app.sqlite",
        session_db="build/chinook/session.sqlite",
        source_id="chinook-postgresql",
        principal_set="chinook",
        cassettes=tuple(str(path) for path in CHINOOK_CASSETTES),
    )


def _bank_connection() -> DataSourceConnection:
    return DataSourceConnection(
        source_id="demo-domain",
        domain_id="bank-mini",
        kind="sqlite",
        dsn="build/business.sqlite",
        default_schema="public",
    )


def _chinook_connection() -> DataSourceConnection | None:
    dsn = os.environ.get(CHINOOK_DSN_ENV, "").strip()
    if not dsn:
        return None
    return DataSourceConnection(
        source_id="chinook-postgresql",
        domain_id="chinook",
        kind="postgresql",
        dsn=dsn,
        default_schema="public",
    )


def _init(repository: ControlRepository, *, with_defaults: bool) -> int:
    repository.initialize()
    print(f"控制库就绪：{repository.database_url}")
    if not with_defaults:
        return 0
    for domain in (_bank_domain(), _chinook_domain()):
        repository.save_domain(domain)
        print(f"已登记业务域 {domain.domain_id}（source_id={domain.source_id}）")
    repository.save_connection(_bank_connection())
    print("已登记数据源 demo-domain（sqlite）")
    chinook = _chinook_connection()
    if chinook is None:
        print(
            f"未登记数据源 chinook-postgresql：缺少环境变量 {CHINOOK_DSN_ENV}。",
            file=sys.stderr,
        )
    else:
        repository.save_connection(chinook)
        print("已登记数据源 chinook-postgresql（postgresql）")
    return 0


def _list(repository: ControlRepository) -> int:
    domains = repository.domains()
    if not domains:
        print("控制库里还没有业务域；先跑 `python -m scripts.control init --with-defaults`。")
        return 0
    for domain in domains:
        flag = "启用" if domain.enabled else "停用"
        print(f"[域] {domain.domain_id}  {domain.name}  domain_code={domain.domain_code}  {flag}")
        for connection in repository.connections(domain.domain_id):
            view = connection.public_view()
            print(
                f"    [数据源] {view['source_id']}  kind={view['kind']}  "
                f"dsn_present={view['dsn_present']}  schema={view['default_schema'] or '-'}"
            )
    return 0


def _show(repository: ControlRepository, domain_id: str) -> int:
    domain = repository.domain(domain_id)
    print(f"业务域 {domain.domain_id}：{domain.name}")
    print(f"  domain_code   {domain.domain_code}")
    print(f"  principal_set {domain.principal_set}")
    print(f"  source_id     {domain.source_id}")
    print(f"  catalog_db    {domain.catalog_db}")
    print(f"  app_db        {domain.app_db}")
    print(f"  session_db    {domain.session_db}")
    print(f"  cassettes     {', '.join(domain.cassettes) or '-'}")
    for connection in repository.connections(domain.domain_id):
        view = connection.public_view()
        print(
            f"  [数据源] {view['source_id']}  kind={view['kind']}  dsn_present={view['dsn_present']}  "
            f"allowed_schemas={view['allowed_schemas']}  allowed_tables={view['allowed_tables']}"
        )
        for job in repository.scan_jobs(connection.source_id)[:5]:
            applied = job.applied_at or "未应用"
            print(
                f"      [扫描] job={job.job_id}  status={job.status}  "
                f"fingerprint={job.fingerprint[:12] or '-'}  {applied}"
            )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--url", type=str, default=None, help="平台库 PostgreSQL URL（默认读 WENSHU_DATABASE_URL）"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="校验平台库 Alembic 版本并可选写入默认域")
    init.add_argument(
        "--with-defaults",
        action="store_true",
        help="同时登记 bank-mini 与 chinook 两个域及其数据源连接",
    )
    sub.add_parser("list", help="列出业务域与数据源（不含 DSN）")
    show = sub.add_parser("show", help="查看一个业务域的装配与最近扫描任务")
    show.add_argument("domain_id")

    args = parser.parse_args(argv)
    try:
        repository = ControlRepository(args.url)
        if args.command == "init":
            return _init(repository, with_defaults=args.with_defaults)
        if args.command == "list":
            return _list(repository)
        return _show(repository, args.domain_id)
    except ControlError as exc:
        print(f"控制注册表操作失败（{exc.code}）：{exc}", file=sys.stderr)
        return 1
    finally:
        repository.close()


if __name__ == "__main__":
    raise SystemExit(main())
