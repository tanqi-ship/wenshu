"""Chinook PostgreSQL 只读扫描：写入 build/chinook/catalog.sqlite。

安全边界：

* DSN 只从 ``WENSHU_CHINOOK_DATABASE_URL`` 读取，不打印、不写报告、不进版本库；
* 只扫描显式 schema 允许清单；未指定时使用连接的 ``current_schema()``，
  不遍历整个实例；
* 扫描在只读事务中完成，设置 statement/lock timeout；
* 报告只含结构摘要与聚合计数（行数、唯一性），不含业务数据行。

用法::

    uv run --env-file .env python -m scripts.scan_chinook
    uv run --env-file .env python -m scripts.scan_chinook --schema public --table public.Invoice
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from app.engine.semantic.physical import (
    DataSource,
    PhysicalCatalogError,
    SqlitePhysicalRepository,
)
from app.engine.semantic.postgres_physical import (
    DatabaseIdentity,
    PostgresScanResult,
    probe_database,
    scan_postgres,
)

DEFAULT_DB = Path("build/chinook/catalog.sqlite")
DEFAULT_REPORT = Path("build/chinook/scan_report.json")
DEFAULT_SOURCE_ID = "chinook-postgresql"
ENV_NAME = "WENSHU_CHINOOK_DATABASE_URL"


def _parse_table(value: str) -> tuple[str, str]:
    schema, separator, table = value.partition(".")
    if not separator or not schema.strip() or not table.strip():
        raise ValueError(f"--table 需要 SCHEMA.TABLE 形式，当前为 {value!r}。")
    return schema.strip(), table.strip()


def _structure_payload(result: PostgresScanResult) -> dict[str, object]:
    keys_by_table: dict[tuple[str, str], list[dict[str, object]]] = {}
    for key in result.keys:
        keys_by_table.setdefault((key.schema_name, key.table), []).append(
            {"name": key.key_name, "kind": key.kind, "columns": list(key.columns)}
        )
    counts = {(item.schema_name, item.table_name): item.rows for item in result.row_counts}
    tables = [
        {
            "schema": table.schema_name,
            "table": table.name,
            "rows": counts.get((table.schema_name, table.name), 0),
            "columns": [
                {"name": column.name, "data_type": column.data_type, "nullable": column.nullable}
                for column in table.columns
            ],
            "keys": keys_by_table.get((table.schema_name, table.name), []),
        }
        for table in result.tables
    ]
    foreign_keys = [
        {
            "name": key.name,
            "left_schema": key.left_schema,
            "left_table": key.left_table,
            "left_column": key.left_column,
            "right_schema": key.right_schema,
            "right_table": key.right_table,
            "right_column": key.right_column,
        }
        for key in result.foreign_keys
    ]
    evidence = [
        {
            "left_schema": item.left_schema,
            "left_table": item.left_table,
            "left_column": item.left_column,
            "right_schema": item.right_schema,
            "right_table": item.right_table,
            "right_column": item.right_column,
            "right_unique": item.right_unique,
            "right_rows": item.scanned_rows,
        }
        for item in result.evidence
    ]
    return {
        "tables": tables,
        "foreign_keys": foreign_keys,
        "evidence": evidence,
        "skipped_composite_foreign_keys": list(result.skipped_composite_foreign_keys),
    }


def _fingerprint(payload: dict[str, object]) -> str:
    # 结构 + 聚合行数变化都会改变指纹；这不是业务数据内容哈希，不读取数据行。
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _build_report(
    *,
    source_id: str,
    identity: DatabaseIdentity,
    schemas: tuple[str, ...],
    result: PostgresScanResult,
) -> dict[str, object]:
    payload = _structure_payload(result)
    return {
        "source_id": source_id,
        "database": identity.database,
        "server_version": identity.server_version,
        "schemas": list(schemas),
        "default_schema": schemas[0],
        "read_only_transaction": identity.read_only,
        "fingerprint": _fingerprint(payload),
        **payload,
        "scanned_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "note": "只含结构摘要与聚合计数，不含业务数据行；DSN 不写入报告。",
    }


def _print_summary(
    *,
    identity: DatabaseIdentity,
    schemas: tuple[str, ...],
    result: PostgresScanResult,
    database_path: Path,
    report_path: Path,
    fingerprint: str,
) -> None:
    counts = {(item.schema_name, item.table_name): item.rows for item in result.row_counts}
    keys_by_table: dict[tuple[str, str], list[str]] = {}
    for key in result.keys:
        keys_by_table.setdefault((key.schema_name, key.table), []).append(
            f"{key.kind}:{'+'.join(key.columns)}"
        )
    print(
        f"连接：数据库 {identity.database}，schema={', '.join(schemas)}，"
        f"只读事务={identity.read_only}，服务端 {identity.server_version}"
    )
    for table in result.tables:
        identity_key = (table.schema_name, table.name)
        key_text = ", ".join(keys_by_table.get(identity_key, [])) or "-"
        print(
            f"  {table.schema_name}.{table.name}  {len(table.columns)} 列  "
            f"行数={counts.get(identity_key, 0)}  键={key_text}"
        )
    for item in result.evidence:
        print(
            f"  外键观测 {item.left_schema}.{item.left_table}.{item.left_column} -> "
            f"{item.right_schema}.{item.right_table}.{item.right_column}: "
            f"右端唯一={item.right_unique}，右表行数={item.scanned_rows}"
        )
    if result.skipped_composite_foreign_keys:
        print(f"  复合外键未作为证据：{', '.join(result.skipped_composite_foreign_keys)}")
    print(f"结构指纹：{fingerprint}")
    print(f"已写入 {database_path}；报告 {report_path}（均在本机 build/，不提交）。")


def run(args: argparse.Namespace, dsn: str) -> int:
    identity = probe_database(dsn, timeout_ms=args.timeout_ms)
    schemas = tuple(args.schema) if args.schema else (identity.current_schema,)
    tables = tuple(_parse_table(value) for value in args.table) if args.table else None
    result = scan_postgres(dsn, schemas=schemas, tables=tables, timeout_ms=args.timeout_ms)

    repository = SqlitePhysicalRepository(args.db)
    repository.register_source(
        DataSource(
            source_id=args.source_id,
            name=f"Chinook PostgreSQL（{identity.database}）",
            kind="postgresql",
            dialect="postgresql",
            default_schema=schemas[0],
        )
    )
    repository.save_scan(args.source_id, result.tables, keys=result.keys, evidence=result.evidence)

    report = _build_report(source_id=args.source_id, identity=identity, schemas=schemas, result=result)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _print_summary(
        identity=identity,
        schemas=schemas,
        result=result,
        database_path=args.db,
        report_path=args.report,
        fingerprint=str(report["fingerprint"]),
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--source-id", default=DEFAULT_SOURCE_ID)
    parser.add_argument(
        "--schema",
        action="append",
        default=[],
        help="schema 允许清单，可重复；省略时使用连接的 current_schema()。",
    )
    parser.add_argument(
        "--table",
        action="append",
        default=[],
        help="表允许清单，SCHEMA.TABLE，可重复；省略时扫描 schema 内全部基表。",
    )
    parser.add_argument("--timeout-ms", type=int, default=15_000)
    args = parser.parse_args(argv)

    dsn = os.environ.get(ENV_NAME, "").strip()
    if not dsn:
        print(f"缺少环境变量 {ENV_NAME}；真实 PostgreSQL 扫描未运行。", file=sys.stderr)
        return 2
    try:
        return run(args, dsn)
    except (PhysicalCatalogError, ValueError) as exc:
        print(f"扫描失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
