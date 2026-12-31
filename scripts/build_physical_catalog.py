"""建立物理目录库并装载演示域，当场校验与校验器用的名字目录等价。

演示域的表清单与 ``bank_mini.validation_catalog()`` 同源。这里刻意**不**从
minimal SQLite 采集：那个库只有 2 张表（没有 ``dim_org``），而校验目录覆盖
完整演示域的 6 张表。黄金集与离线评测只编译+校验、不执行，所以这个差异一直
存在且不影响回归。从真实 SQLite 库采集的能力在本批次后续步骤提供，用 minimal 库单独验证。

用法::

    uv run python -m scripts.build_physical_catalog            # 建库 + 装载 + 校验
    uv run python -m scripts.build_physical_catalog --check-only
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from sqlalchemy.engine import Engine

from app.engine.semantic.bank_mini import (
    ORG_COLUMNS,
    ORG_TABLE,
    REPORT_COLUMNS,
    REPORT_TABLES,
    TABLE,
    TABLE_COLUMNS,
    validation_catalog,
)
from app.engine.semantic.physical import (
    DataSource,
    PgPhysicalRepository,
    PhysicalCatalogError,
    PhysicalColumn,
    PhysicalKey,
    PhysicalTable,
)
from app.platform_db.namespace import namespace_for_locator

DEFAULT_DB = Path("build/catalog.sqlite")
SOURCE_ID = "demo-domain"
SCHEMA = "public"


def demo_tables() -> tuple[PhysicalTable, ...]:
    """演示域的表与列，顺序沿用 ``bank_mini`` 的登记顺序。"""
    columns_by_table: dict[str, tuple[str, ...]] = {
        TABLE: TABLE_COLUMNS,
        ORG_TABLE: ORG_COLUMNS,
    }
    for table in (*REPORT_TABLES, "rpt_npl_by_overdue_202604"):
        columns_by_table[table] = REPORT_COLUMNS
    return tuple(
        PhysicalTable(
            schema_name=SCHEMA,
            name=name,
            columns=tuple(PhysicalColumn(name=column) for column in columns),
        )
        for name, columns in columns_by_table.items()
    )


def demo_keys() -> tuple[PhysicalKey, ...]:
    """演示域的唯一键。

    ``dim_org.org_no`` 唯一是维表的结构事实，也是发布门禁核对
    ``many_to_one`` 声明的依据（ADR-0027：观测优先，其次单列唯一键）。
    事实表不声明单列唯一键：它的连接列本来就重复，谎报唯一会放过扩行。
    """
    return (
        PhysicalKey(
            table=ORG_TABLE,
            key_name="uq_org_no",
            kind="unique",
            columns=("org_no",),
            schema_name=SCHEMA,
        ),
    )


def build(
    db: Path | str = DEFAULT_DB,
    *,
    check_only: bool = False,
    target: Engine | str | None = None,
    namespace: str | None = None,
) -> int:
    ns = namespace if namespace is not None else namespace_for_locator(db)
    repository = PgPhysicalRepository(target, namespace=ns)
    try:
        repository.initialize()
        if not check_only:
            repository.register_source(
                DataSource(
                    source_id=SOURCE_ID,
                    name="演示域物理目录（fixture，非真实采集）",
                    kind="fixture",
                    dialect="sqlite",
                    default_schema=SCHEMA,
                )
            )
            repository.save_tables(SOURCE_ID, demo_tables(), keys=demo_keys())
        produced = repository.load_catalog(SOURCE_ID)
    finally:
        repository.close()
    reference = validation_catalog()
    if produced != reference:
        print("物理目录与 validation_catalog() 不等价，停止。", file=sys.stderr)
        _report_difference(produced.schemas, reference.schemas)
        return 1
    tables = sum(len(tables) for tables in produced.schemas.values())
    columns = sum(len(cols) for tables in produced.schemas.values() for cols in tables.values())
    print(f"等价校验通过：{tables} 张表 / {columns} 个列名，默认 schema={produced.default_schema}。")
    return 0


def _report_difference(produced: dict, reference: dict) -> None:
    for schema in sorted(set(produced) | set(reference)):
        left = produced.get(schema, {})
        right = reference.get(schema, {})
        for table in sorted(set(left) | set(right)):
            if table not in left:
                print(f"  缺少表 {schema}.{table}", file=sys.stderr)
            elif table not in right:
                print(f"  多出表 {schema}.{table}", file=sys.stderr)
            elif left[table] != right[table]:
                print(
                    f"  {schema}.{table} 列不一致：缺 {sorted(right[table] - left[table])}，"
                    f"多 {sorted(left[table] - right[table])}",
                    file=sys.stderr,
                )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="逻辑目录定位符")
    parser.add_argument("--url", default=None, help="平台 PostgreSQL URL")
    parser.add_argument("--check-only", action="store_true", help="只校验等价，不写入。")
    args = parser.parse_args(argv)
    try:
        return build(args.db, check_only=args.check_only, target=args.url)
    except PhysicalCatalogError as exc:
        print(f"物理目录操作失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
