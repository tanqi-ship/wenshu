"""PostgreSQL 物理目录采集：只读、参数化、保留原始标识符。

与 SQLite 采集的差异：

* schema 是真实存在的一层，不人为赋予；同名表跨 schema 必须能区分；
* quoted mixed-case 是不同资产，不能大小写折叠成同一张表或同一个列；
* 元数据查询全部参数化；需要拼表名的观测 SQL 只用 ``psycopg.sql.Identifier``
  组合，不拼接受信配置之外的文本。

采集只读：整个扫描在一个 ``READ ONLY`` 事务里完成，并设置 statement/lock
timeout。报告只产出结构摘要与聚合计数（行数、唯一性），不读取业务数据行。
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import NoReturn

import psycopg
from psycopg import sql

from app.engine.semantic.physical import (
    PhysicalCatalogError,
    PhysicalColumn,
    PhysicalKey,
    PhysicalTable,
    RelationEvidence,
)

#: 单条元数据/观测语句的默认超时；扫描是人工步骤，宁快失败也不长时间挂住。
DEFAULT_TIMEOUT_MS = 15_000

#: information_schema.columns 的行形状：schema、表、列、序号、类型、是否可空。
TableRow = tuple[str, str, str, int, str, str]
#: pg_constraint 的键行形状：schema、表、键名、约束类型、列、键内序号。
KeyRow = tuple[str, str, str, str, str, int]
#: 外键行形状：约束名、左 schema/表/列、右 schema/表/列、键内序号。
ForeignKeyRow = tuple[str, str, str, str, str, str, str, int]
#: 复合外键：约束名、左 schema、左表。
CompositeForeignKey = tuple[str, str, str]


def _fail(code: str, message: str) -> NoReturn:
    raise PhysicalCatalogError(code, message)


@dataclass(frozen=True, slots=True)
class DatabaseIdentity:
    """连接探测结果。只含数据库名、当前 schema、版本和只读状态，不含 DSN。"""

    database: str
    current_schema: str
    server_version: str
    read_only: bool


@dataclass(frozen=True, slots=True)
class ForeignKey:
    """单列外键。复合外键不进入证据，另行列出，避免把多列唯一性当成单列。"""

    name: str
    left_schema: str
    left_table: str
    left_column: str
    right_schema: str
    right_table: str
    right_column: str


@dataclass(frozen=True, slots=True)
class RowCount:
    schema_name: str
    table_name: str
    rows: int


@dataclass(frozen=True, slots=True)
class PostgresScanResult:
    tables: tuple[PhysicalTable, ...]
    keys: tuple[PhysicalKey, ...] = ()
    foreign_keys: tuple[ForeignKey, ...] = ()
    row_counts: tuple[RowCount, ...] = ()
    evidence: tuple[RelationEvidence, ...] = ()
    skipped_composite_foreign_keys: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# 纯映射：把驱动返回的元数据行变成物理目录对象（可离线单测）
# ---------------------------------------------------------------------------


def tables_from_rows(
    rows: Iterable[TableRow],
    *,
    allowed: set[tuple[str, str]] | None = None,
) -> tuple[PhysicalTable, ...]:
    """按原始标识符分组表与列，列按 ordinal_position 排。"""
    grouped: dict[tuple[str, str], list[tuple[int, PhysicalColumn]]] = {}
    for schema, table, column, ordinal, data_type, is_nullable in rows:
        if allowed is not None and (schema, table) not in allowed:
            continue
        grouped.setdefault((schema, table), []).append(
            (
                int(ordinal),
                PhysicalColumn(name=column, data_type=data_type, nullable=is_nullable == "YES"),
            )
        )
    return tuple(
        PhysicalTable(
            schema_name=schema,
            name=table,
            columns=tuple(column for _, column in sorted(columns, key=lambda item: item[0])),
        )
        for (schema, table), columns in sorted(grouped.items())
    )


def keys_from_rows(rows: Iterable[KeyRow]) -> tuple[PhysicalKey, ...]:
    """把主键/唯一键行按约束分组，保留复合键的列顺序。"""
    grouped: dict[tuple[str, str, str], list[tuple[int, str]]] = {}
    kinds: dict[tuple[str, str, str], str] = {}
    for schema, table, key_name, contype, column, ordinality in rows:
        if contype not in {"p", "u"}:
            continue
        identity = (schema, table, key_name)
        grouped.setdefault(identity, []).append((int(ordinality), column))
        kinds[identity] = "primary" if contype == "p" else "unique"
    result: list[PhysicalKey] = []
    for identity in sorted(grouped):
        schema, table, key_name = identity
        columns = tuple(column for _, column in sorted(grouped[identity], key=lambda item: item[0]))
        result.append(
            PhysicalKey(
                table=table,
                key_name=key_name,
                kind=kinds[identity],
                columns=columns,
                schema_name=schema,
            )
        )
    return tuple(result)


def group_foreign_keys(
    rows: Iterable[ForeignKeyRow],
) -> tuple[tuple[ForeignKey, ...], tuple[CompositeForeignKey, ...]]:
    """把外键行按约束分组；单列外键可观测，复合外键单独列出。"""
    grouped: dict[tuple[str, str, str, str, str], list[tuple[int, str, str]]] = {}
    for (
        name,
        left_schema,
        left_table,
        left_column,
        right_schema,
        right_table,
        right_column,
        ordinality,
    ) in rows:
        identity = (name, left_schema, left_table, right_schema, right_table)
        grouped.setdefault(identity, []).append((int(ordinality), left_column, right_column))
    single: list[ForeignKey] = []
    composite: list[CompositeForeignKey] = []
    for identity in sorted(grouped):
        name, left_schema, left_table, right_schema, right_table = identity
        pairs = sorted(grouped[identity], key=lambda item: item[0])
        if len(pairs) != 1:
            composite.append((name, left_schema, left_table))
            continue
        _, left_column, right_column = pairs[0]
        single.append(
            ForeignKey(
                name=name,
                left_schema=left_schema,
                left_table=left_table,
                left_column=left_column,
                right_schema=right_schema,
                right_table=right_table,
                right_column=right_column,
            )
        )
    return tuple(single), tuple(composite)


# ---------------------------------------------------------------------------
# 连接与扫描
# ---------------------------------------------------------------------------


@contextmanager
def readonly_connection(dsn: str, *, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> Iterator[psycopg.Connection]:
    """打开只读事务；失败只报稳定错误码，不回显 DSN 或 SQL 细节。"""
    if not dsn.strip():
        _fail("SCAN_DSN_MISSING", "缺少 PostgreSQL 连接串；扫描不会尝试连接。")
    if timeout_ms <= 0:
        _fail("SCAN_TIMEOUT_INVALID", "扫描超时必须是正整数毫秒。")
    try:
        connection = psycopg.connect(dsn, connect_timeout=10)
    except psycopg.Error as exc:
        raise PhysicalCatalogError(
            "SCAN_CONNECTION_FAILED",
            f"无法连接 PostgreSQL（{exc.__class__.__name__}）；连接串未输出。",
        ) from exc
    try:
        connection.read_only = True
        with connection.transaction():
            connection.execute("SELECT set_config('statement_timeout', %s, true)", (str(timeout_ms),))
            connection.execute("SELECT set_config('lock_timeout', %s, true)", (str(timeout_ms),))
            yield connection
    except PhysicalCatalogError:
        raise
    except psycopg.Error as exc:
        raise PhysicalCatalogError(
            "SCAN_QUERY_FAILED",
            f"PostgreSQL 扫描失败（{exc.__class__.__name__}, SQLSTATE={exc.sqlstate or '-'}）；"
            "连接串与 SQL 细节未输出。",
        ) from exc
    finally:
        connection.close()


def probe_database(dsn: str, *, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> DatabaseIdentity:
    """探测当前数据库、当前 schema 与只读状态；不枚举其他 schema。"""
    with readonly_connection(dsn, timeout_ms=timeout_ms) as connection:
        row = connection.execute(
            "SELECT current_database(), current_schema(),"
            " current_setting('server_version'), current_setting('transaction_read_only')"
        ).fetchone()
    if row is None:
        _fail("SCAN_QUERY_FAILED", "连接探测没有返回结果。")
    database, schema_name, version, read_only = row
    if not schema_name:
        _fail("SCAN_SCHEMA_REQUIRED", "连接没有 current_schema()；请显式提供 schema 允许清单。")
    return DatabaseIdentity(
        database=database,
        current_schema=schema_name,
        server_version=version,
        read_only=read_only == "on",
    )


def _count_rows(connection: psycopg.Connection, schema: str, table: str) -> int:
    query = sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(schema, table))
    row = connection.execute(query).fetchone()
    return int(row[0]) if row is not None else 0


def observe_uniqueness(
    connection: psycopg.Connection,
    schema: str,
    table: str,
    column: str,
) -> tuple[bool, int]:
    """观测右表连接列是否唯一，返回 ``(是否唯一, 扫描行数)``。

    只做聚合，不读取业务数据行。``COUNT(DISTINCT)`` 忽略 NULL，含 NULL 的
    连接列会被判为不唯一——NULL 连不上任何行，这正是想要的。
    """
    query = sql.SQL("SELECT COUNT(*), COUNT(DISTINCT {}) FROM {}").format(
        sql.Identifier(column),
        sql.Identifier(schema, table),
    )
    row = connection.execute(query).fetchone()
    if row is None:
        _fail("SCAN_QUERY_FAILED", "唯一性观测没有返回结果。")
    total, distinct = int(row[0]), int(row[1])
    return total == distinct, total


_TABLES_SQL = """
SELECT c.table_schema, c.table_name, c.column_name, c.ordinal_position,
       c.data_type, c.is_nullable
FROM information_schema.columns AS c
JOIN information_schema.tables AS t
  ON t.table_schema = c.table_schema AND t.table_name = c.table_name
WHERE c.table_schema = ANY(%s) AND t.table_type = 'BASE TABLE'
ORDER BY c.table_schema, c.table_name, c.ordinal_position
"""

_KEYS_SQL = """
SELECT n.nspname, cl.relname, con.conname, con.contype, att.attname, ord.ordinality
FROM pg_catalog.pg_constraint AS con
JOIN pg_catalog.pg_class AS cl ON cl.oid = con.conrelid
JOIN pg_catalog.pg_namespace AS n ON n.oid = cl.relnamespace
CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY AS ord(attnum, ordinality)
JOIN pg_catalog.pg_attribute AS att ON att.attrelid = cl.oid AND att.attnum = ord.attnum
WHERE con.contype IN ('p', 'u') AND n.nspname = ANY(%s)
ORDER BY n.nspname, cl.relname, con.conname, ord.ordinality
"""

_FOREIGN_KEYS_SQL = """
SELECT con.conname,
       n.nspname, cl.relname, att.attname,
       rn.nspname, rcl.relname, ratt.attname,
       ord.ordinality
FROM pg_catalog.pg_constraint AS con
JOIN pg_catalog.pg_class AS cl ON cl.oid = con.conrelid
JOIN pg_catalog.pg_namespace AS n ON n.oid = cl.relnamespace
JOIN pg_catalog.pg_class AS rcl ON rcl.oid = con.confrelid
JOIN pg_catalog.pg_namespace AS rn ON rn.oid = rcl.relnamespace
CROSS JOIN LATERAL unnest(con.conkey, con.confkey)
     WITH ORDINALITY AS ord(attnum, refattnum, ordinality)
JOIN pg_catalog.pg_attribute AS att ON att.attrelid = cl.oid AND att.attnum = ord.attnum
JOIN pg_catalog.pg_attribute AS ratt ON ratt.attrelid = rcl.oid AND ratt.attnum = ord.refattnum
WHERE con.contype = 'f' AND n.nspname = ANY(%s)
ORDER BY n.nspname, cl.relname, con.conname, ord.ordinality
"""


def _scan(
    connection: psycopg.Connection,
    schemas: tuple[str, ...],
    allowed_tables: set[tuple[str, str]] | None,
) -> PostgresScanResult:
    parameters = (list(schemas),)
    tables = tables_from_rows(connection.execute(_TABLES_SQL, parameters).fetchall(), allowed=allowed_tables)
    if allowed_tables is not None:
        scanned = {(table.schema_name, table.name) for table in tables}
        missing = allowed_tables - scanned
        if missing:
            _fail("SCAN_TABLE_NOT_FOUND", f"允许清单中的表不存在或不是基表：{sorted(missing)}。")
    if not tables:
        _fail("SCAN_EMPTY", "schema 允许清单内没有可扫描的基表。")
    scanned = {(table.schema_name, table.name) for table in tables}
    keys = tuple(
        key
        for key in keys_from_rows(connection.execute(_KEYS_SQL, parameters).fetchall())
        if (key.schema_name, key.table) in scanned
    )
    single_keys, composite_keys = group_foreign_keys(
        connection.execute(_FOREIGN_KEYS_SQL, parameters).fetchall()
    )
    foreign_keys = tuple(
        key
        for key in single_keys
        if (key.left_schema, key.left_table) in scanned and (key.right_schema, key.right_table) in scanned
    )
    skipped_composite = tuple(
        f"{schema}.{table}.{name}" for name, schema, table in composite_keys if (schema, table) in scanned
    )
    row_counts = tuple(
        RowCount(
            schema_name=table.schema_name,
            table_name=table.name,
            rows=_count_rows(connection, table.schema_name, table.name),
        )
        for table in tables
    )
    evidence = tuple(
        RelationEvidence(
            left_table=key.left_table,
            left_column=key.left_column,
            right_table=key.right_table,
            right_column=key.right_column,
            right_unique=unique,
            scanned_rows=total,
            note=f"postgres FK {key.name}",
            left_schema=key.left_schema,
            right_schema=key.right_schema,
        )
        for key in foreign_keys
        for unique, total in [
            observe_uniqueness(connection, key.right_schema, key.right_table, key.right_column)
        ]
    )
    return PostgresScanResult(
        tables=tables,
        keys=keys,
        foreign_keys=foreign_keys,
        row_counts=row_counts,
        evidence=evidence,
        skipped_composite_foreign_keys=skipped_composite,
    )


def scan_postgres(
    dsn: str,
    *,
    schemas: Sequence[str],
    tables: Sequence[tuple[str, str]] | None = None,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
) -> PostgresScanResult:
    """只读扫描允许清单内的 PostgreSQL 基表、键、外键与唯一性证据。

    ``schemas`` 必填，不默认扫描整个实例；``tables`` 省略表示扫描这些 schema
    内的全部基表，给出时逐表校验存在性，避免静默扫空。
    """
    if not dsn.strip():
        _fail("SCAN_DSN_MISSING", "缺少 PostgreSQL 连接串；扫描不会尝试连接。")
    allowed_schemas = tuple(dict.fromkeys(name.strip() for name in schemas if name and name.strip()))
    if not allowed_schemas:
        _fail("SCAN_SCHEMA_REQUIRED", "必须提供 schema 允许清单；不默认扫描整个实例。")
    allowed_tables: set[tuple[str, str]] | None = None
    if tables is not None:
        allowed_tables = set()
        for schema, table in tables:
            raw_schema, raw_table = schema.strip(), table.strip()
            if not raw_schema or not raw_table:
                _fail("SCAN_TABLE_REQUIRED", "表允许清单里的 schema 和表名都不能为空。")
            allowed_tables.add((raw_schema, raw_table))
        if not allowed_tables:
            _fail("SCAN_TABLE_REQUIRED", "表允许清单不能是空列表；省略它表示扫描 schema 内全部基表。")
    with readonly_connection(dsn, timeout_ms=timeout_ms) as connection:
        return _scan(connection, allowed_schemas, allowed_tables)
