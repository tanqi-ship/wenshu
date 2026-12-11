"""扫描结构快照与稳定指纹。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from typing import Any

from app.engine.semantic.physical import (
    PhysicalColumn,
    PhysicalKey,
    PhysicalTable,
    RelationEvidence,
    ScanResult,
)
from app.engine.semantic.postgres_physical import PostgresScanResult


def snapshot_from_sqlite(result: ScanResult) -> dict[str, object]:
    return _snapshot(result.tables, result.keys, ())


def snapshot_from_catalog(
    tables: Iterable[PhysicalTable],
    keys: Iterable[PhysicalKey],
    evidence: Iterable[RelationEvidence],
) -> dict[str, object]:
    return _snapshot(tables, keys, evidence)


def snapshot_from_postgres(result: PostgresScanResult) -> dict[str, object]:
    """与 ``scripts.scan_chinook.py`` 报告相同的结构 payload，保证指纹口径一致。"""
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


def _snapshot(
    tables: Iterable[PhysicalTable],
    keys: Iterable[PhysicalKey],
    evidence: Iterable[RelationEvidence],
) -> dict[str, object]:
    table_list = tuple(tables)
    keys_by_table: dict[tuple[str, str], list[dict[str, object]]] = {}
    for key in keys:
        keys_by_table.setdefault((key.schema_name, key.table), []).append(
            {"name": key.key_name, "kind": key.kind, "columns": list(key.columns)}
        )
    tables_out = [
        {
            "schema": table.schema_name,
            "table": table.name,
            "columns": [
                {"name": column.name, "data_type": column.data_type, "nullable": column.nullable}
                for column in table.columns
            ],
            "keys": keys_by_table.get((table.schema_name, table.name), []),
        }
        for table in table_list
    ]
    evidence_out = [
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
        for item in evidence
    ]
    return {"tables": tables_out, "evidence": evidence_out}


def fingerprint(snapshot: dict[str, object]) -> str:
    raw = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def snapshot_to_catalog(
    snapshot: dict[str, object],
) -> tuple[tuple[PhysicalTable, ...], tuple[PhysicalKey, ...], tuple[RelationEvidence, ...]]:
    tables: list[PhysicalTable] = []
    keys: list[PhysicalKey] = []
    for raw_table in _list(snapshot.get("tables")):
        schema = str(raw_table.get("schema", ""))
        name = str(raw_table.get("table", ""))
        columns = tuple(
            PhysicalColumn(
                name=str(raw.get("name", "")),
                data_type=str(raw.get("data_type", "")),
                nullable=bool(raw.get("nullable", True)),
            )
            for raw in _list(raw_table.get("columns"))
        )
        tables.append(PhysicalTable(schema_name=schema, name=name, columns=columns))
        for raw_key in _list(raw_table.get("keys")):
            keys.append(
                PhysicalKey(
                    table=name,
                    schema_name=schema,
                    key_name=str(raw_key.get("name", "")),
                    kind=str(raw_key.get("kind", "")),
                    columns=tuple(str(item) for item in _values(raw_key.get("columns"))),
                )
            )
    evidence = tuple(
        RelationEvidence(
            left_schema=str(raw.get("left_schema", "")),
            left_table=str(raw.get("left_table", "")),
            left_column=str(raw.get("left_column", "")),
            right_schema=str(raw.get("right_schema", "")),
            right_table=str(raw.get("right_table", "")),
            right_column=str(raw.get("right_column", "")),
            right_unique=bool(raw.get("right_unique", False)),
            scanned_rows=int(raw.get("right_rows", 0)),
        )
        for raw in _list(snapshot.get("evidence"))
    )
    return tuple(tables), tuple(keys), evidence


def _values(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _list(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []
