"""物理目录：业务库的表、列、键与关系证据（持久化在平台 PG ``catalog`` schema）。

与语义资产刻意分开，且**不绑 revision**：物理目录描述业务库当前的客观结构，
语义 revision 描述对它的解释。回滚回到的是旧口径，不是旧物理世界——业务库删了列，
旧语义应当报错，而不是靠一份过期的物理快照假装还能出数。

两份目录的逻辑分离保持不变（``docs/ARCHITECTURE.md`` 第二节）：

* 这里产出的是**名字**（schema / table / column），校验器只问"这个名字存在吗"
* 指标公式、维度口径、码值属于 ``SemanticCatalog``，编译器读那一份

``scan_sqlite`` / ``scan_uniqueness`` 只读采集**业务库**（SQLite fixture 文件），
而 ``PgPhysicalRepository`` 把采集结果与物理目录写入平台 PG（按 ``namespace`` 隔离逻辑目录库）。
S-1.4 起不再创建平台 ``catalog.sqlite`` 文件，也不维护 ``meta`` / ``component_migration`` 账本。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine

from app.engine.validation.catalog import Catalog
from app.platform_db import tables as pt
from app.platform_db.engine import (
    PlatformDatabaseUnavailableError,
    PlatformSchemaNotReadyError,
    check_platform_schema_ready,
    open_platform_engine,
)
from app.platform_db.namespace import DEFAULT_NAMESPACE

#: 物理目录逻辑结构版本（历史版本号保留用于文档/导出说明；DDL 由 Alembic 统一管理）。
SCHEMA_VERSION = 2

_KINDS = frozenset({"sqlite", "postgresql", "fixture"})
_DIALECTS = frozenset({"sqlite", "postgresql"})
_KEY_KINDS = frozenset({"primary", "unique"})


class PhysicalCatalogError(Exception):
    """物理目录操作失败。``code`` 供调用方分类，不靠匹配消息文本。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


def _fail(code: str, message: str) -> NoReturn:
    raise PhysicalCatalogError(code, message)


def _required(value: str, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail("SOURCE_INVALID" if what.startswith("source") else "TABLE_INVALID", f"{what} 不能为空。")
    return value.strip()


@dataclass(frozen=True, slots=True)
class DataSource:
    """一个业务数据源的连接描述。wenshu 只读它。"""

    source_id: str
    name: str
    kind: str
    dialect: str
    #: SQLite 没有 schema 概念；采集时用它作为名字目录里的 schema 层。
    default_schema: str = ""
    readonly: bool = True


@dataclass(frozen=True, slots=True)
class PhysicalColumn:
    name: str
    data_type: str = ""
    nullable: bool = True


@dataclass(frozen=True, slots=True)
class PhysicalTable:
    schema_name: str
    name: str
    columns: tuple[PhysicalColumn, ...]


@dataclass(frozen=True, slots=True)
class PhysicalKey:
    """表上的主键或唯一键。``columns`` 的顺序就是键的列顺序。"""

    table: str
    key_name: str
    kind: str
    columns: tuple[str, ...]
    schema_name: str = ""


@dataclass(frozen=True, slots=True)
class RelationEvidence:
    """一次扫描得到的关系证据：右表连接列是否唯一、扫了多少行。

    ``right_unique`` 是**观测结果**，不是声明。批次 4 用它核对
    ``RelationDef.cardinality``，声明与观测不符就拒绝发布。

    ``left_schema`` / ``right_schema`` 可留空：旧调用方只写表名时，仓储按
    “表名在已登记表中唯一”解析；PostgreSQL 扫描总会显式带上 schema。
    """

    left_table: str
    left_column: str
    right_table: str
    right_column: str
    right_unique: bool
    scanned_rows: int = 0
    note: str = ""
    left_schema: str = ""
    right_schema: str = ""


@dataclass(frozen=True, slots=True)
class ScanResult:
    """一次采集的产物：表与列，加上观测到的主键。"""

    tables: tuple[PhysicalTable, ...]
    keys: tuple[PhysicalKey, ...] = ()


def _quote(identifier: str) -> str:
    """PRAGMA 和表名不能参数绑定，只能拼接；双引号转义是唯一防线。"""
    return '"' + identifier.replace('"', '""') + '"'


def scan_sqlite(path: Path | str, *, schema_name: str = "public") -> ScanResult:
    """从真实 SQLite 库采集表、列与主键。**只读**，库不存在就拒绝。

    SQLite 没有 schema 概念，``schema_name`` 是人为赋予的名字层：校验目录
    刻意保留 schema，同名表出现在不同 schema 时要求写全限定名。
    """
    target = Path(path)
    if not target.is_file():
        _fail("SCAN_DB_UNAVAILABLE", "业务库不存在或不是文件；采集不会创建库。")
    uri = f"file:{target.as_posix()}?mode=ro"
    tables: list[PhysicalTable] = []
    keys: list[PhysicalKey] = []
    with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as db:
        db.row_factory = sqlite3.Row
        names = [
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
                " AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        for name in names:
            info = db.execute(f"PRAGMA table_info({_quote(name)})").fetchall()
            if not info:
                _fail("SCAN_TABLE_INVALID", f"表 {name} 采不到列信息。")
            tables.append(
                PhysicalTable(
                    schema_name=schema_name,
                    name=name,
                    columns=tuple(
                        PhysicalColumn(
                            name=row["name"],
                            data_type=row["type"],
                            nullable=not row["notnull"],
                        )
                        for row in info
                    ),
                )
            )
            # pk 列是主键内的位置（0 表示非主键），按它排才能保住复合键的列顺序。
            primary = [row["name"] for row in sorted(info, key=lambda r: r["pk"]) if row["pk"]]
            if primary:
                keys.append(
                    PhysicalKey(
                        table=name,
                        key_name="pk",
                        kind="primary",
                        columns=tuple(primary),
                        schema_name=schema_name,
                    )
                )
    return ScanResult(tables=tuple(tables), keys=tuple(keys))


def scan_uniqueness(path: Path | str, table: str, column: str) -> tuple[bool, int]:
    """观测一列是否唯一，返回 ``(是否唯一, 扫描行数)``。

    只做聚合，不取业务数据行（ADR-0020：物理目录不复制业务数据）。
    注意 ``COUNT(DISTINCT col)`` 忽略 NULL 而 ``COUNT(*)`` 不忽略，所以含 NULL
    的列会被判为不唯一——对连接列而言这正是想要的：NULL 连不上任何行。
    """
    target = Path(path)
    if not target.is_file():
        _fail("SCAN_DB_UNAVAILABLE", "业务库不存在或不是文件；观测不会创建库。")
    uri = f"file:{target.as_posix()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as db:
        row = db.execute(
            f"SELECT COUNT(*) AS total, COUNT(DISTINCT {_quote(column)}) AS distinct_count"
            f" FROM {_quote(table)}"
        ).fetchone()
    return row[0] == row[1], row[0]


class PgPhysicalRepository:
    """物理目录的平台 PG 仓储。整份替换一个数据源的表清单，事务内完成。"""

    def __init__(
        self,
        target: Engine | str | None = None,
        *,
        namespace: str = DEFAULT_NAMESPACE,
    ) -> None:
        try:
            self._engine, self._owns_engine = open_platform_engine(target)
        except ValueError as exc:
            raise PhysicalCatalogError("INPUT_INVALID", str(exc)) from exc
        if not namespace.strip():
            raise PhysicalCatalogError("INPUT_INVALID", "namespace 不能为空。")
        self.namespace = namespace
        self.database_url = self._engine.url.render_as_string(hide_password=True)

    @property
    def engine(self) -> Engine:
        return self._engine

    def close(self) -> None:
        if self._owns_engine:
            self._engine.dispose()

    def initialize(self) -> None:
        """只读校验 Alembic 版本；绝不建表或执行 DDL。"""
        try:
            check_platform_schema_ready(self._engine)
        except PlatformDatabaseUnavailableError as exc:
            raise PhysicalCatalogError("MIGRATION_STORAGE_ERROR", "平台库连接失败。") from exc
        except PlatformSchemaNotReadyError as exc:
            raise PhysicalCatalogError("SCHEMA_VERSION_UNSUPPORTED", str(exc)) from exc

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sa.Connection]:
        try:
            if write:
                with self._engine.begin() as conn:
                    yield conn
            else:
                with self._engine.connect() as conn:
                    yield conn
        except PhysicalCatalogError:
            raise
        except sa.exc.IntegrityError as exc:
            raise PhysicalCatalogError("PHYSICAL_REJECTED", "物理目录写入违反主外键约束。") from exc
        except sa.exc.SQLAlchemyError as exc:
            raise PhysicalCatalogError("MIGRATION_STORAGE_ERROR", "物理目录读写失败。") from exc

    # -- 数据源 ------------------------------------------------------------
    def register_source(self, source: DataSource) -> None:
        """登记或更新数据源描述。元信息可以改，它不是不可变版本。"""
        self._validate_source(source)
        self.initialize()
        with self._connection(write=True) as conn:
            self._register_source(conn, source)

    def _validate_source(self, source: DataSource) -> None:
        _required(source.source_id, "source_id")
        _required(source.name, "source.name")
        if source.kind not in _KINDS:
            _fail("SOURCE_INVALID", f"非法 kind：{source.kind!r}。")
        if source.dialect not in _DIALECTS:
            _fail("SOURCE_INVALID", f"非法 dialect：{source.dialect!r}。")

    def _register_source(self, conn: sa.Connection, source: DataSource) -> None:
        """在调用方事务里 upsert 数据源描述（供扫描应用与标记已应用同事务提交）。"""
        self._validate_source(source)
        stmt = pg_insert(pt.data_source).values(
            namespace=self.namespace,
            source_id=source.source_id,
            name=source.name,
            kind=source.kind,
            dialect=source.dialect,
            default_schema=source.default_schema,
            readonly=bool(source.readonly),
        )
        conn.execute(
            stmt.on_conflict_do_update(
                index_elements=["namespace", "source_id"],
                set_={
                    "name": stmt.excluded.name,
                    "kind": stmt.excluded.kind,
                    "dialect": stmt.excluded.dialect,
                    "default_schema": stmt.excluded.default_schema,
                    "readonly": stmt.excluded.readonly,
                },
            )
        )

    def sources(self) -> tuple[str, ...]:
        self.initialize()
        with self._connection() as conn:
            return tuple(
                conn.execute(
                    sa.select(pt.data_source.c.source_id)
                    .where(pt.data_source.c.namespace == self.namespace)
                    .order_by(pt.data_source.c.source_id)
                ).scalars()
            )

    def _source(self, conn: sa.Connection, source_id: str) -> dict[str, Any]:
        row = (
            conn.execute(
                sa.select(pt.data_source).where(
                    (pt.data_source.c.namespace == self.namespace) & (pt.data_source.c.source_id == source_id)
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            _fail("SOURCE_NOT_FOUND", f"没有登记数据源：{source_id}。")
        return dict(row)

    # -- 表与列 ------------------------------------------------------------
    def save_tables(
        self,
        source_id: str,
        tables: Iterable[PhysicalTable],
        *,
        keys: Iterable[PhysicalKey] = (),
    ) -> None:
        """整份替换一个数据源的表清单（原子提交，中途失败保留旧清单）。"""
        self.initialize()
        with self._connection(write=True) as conn:
            self._save_tables(conn, source_id, tables, keys=keys)

    def _save_tables(
        self,
        conn: sa.Connection,
        source_id: str,
        tables: Iterable[PhysicalTable],
        *,
        keys: Iterable[PhysicalKey] = (),
    ) -> None:
        source = self._source(conn, source_id)
        self._replace_tables(conn, source, source_id, list(tables), list(keys))

    def save_scan(
        self,
        source_id: str,
        tables: Iterable[PhysicalTable],
        *,
        keys: Iterable[PhysicalKey] = (),
        evidence: Iterable[RelationEvidence] = (),
    ) -> None:
        """一次扫描的原子写入：表、键、证据同事务，失败不留半份目录。"""
        self.initialize()
        with self._connection(write=True) as conn:
            self._save_scan(conn, source_id, tables, keys=keys, evidence=evidence)

    def _save_scan(
        self,
        conn: sa.Connection,
        source_id: str,
        tables: Iterable[PhysicalTable],
        *,
        keys: Iterable[PhysicalKey] = (),
        evidence: Iterable[RelationEvidence] = (),
    ) -> None:
        source = self._source(conn, source_id)
        self._replace_tables(conn, source, source_id, list(tables), list(keys))
        self._replace_evidence(conn, source, source_id, list(evidence))

    def _replace_tables(
        self,
        conn: sa.Connection,
        source: dict[str, Any],
        source_id: str,
        items: list[PhysicalTable],
        key_items: list[PhysicalKey],
    ) -> None:
        ns = self.namespace
        sensitive = source["dialect"] == "postgresql"

        def norm(value: str) -> str:
            return value if sensitive else value.lower()

        canonical: dict[tuple[str, str], tuple[str, str]] = {}
        columns_by_table: dict[tuple[str, str], dict[str, int]] = {}
        column_rows: dict[tuple[str, str], list[tuple[str, str, bool]]] = {}
        for table in items:
            schema = _required(table.schema_name, "table.schema_name")
            name = _required(table.name, "table.name")
            identity = (norm(schema), norm(name))
            if identity in canonical:
                _fail("TABLE_INVALID", f"表重复登记：{schema}.{name}。")
            index: dict[str, int] = {}
            rows: list[tuple[str, str, bool]] = []
            for column in table.columns:
                raw = column.name.strip()
                if not raw:
                    _fail("COLUMN_INVALID", f"{schema}.{name} 的列清单为空或含空列名。")
                key = norm(raw)
                if key in index:
                    _fail("COLUMN_INVALID", f"{schema}.{name} 的列名重复：{raw}。")
                index[key] = len(rows)
                rows.append((raw, column.data_type, column.nullable))
            if not rows:
                _fail("COLUMN_INVALID", f"{schema}.{name} 的列清单为空或含空列名。")
            canonical[identity] = (schema, name)
            columns_by_table[identity] = index
            column_rows[identity] = rows
        resolved_keys: list[tuple[str, str, str, str, tuple[str, ...]]] = []
        for key in key_items:
            schema = _required(key.schema_name, "table.schema_name")
            key_name = key.key_name.strip()
            if not key_name:
                _fail("KEY_INVALID", "键名不能为空。")
            owner = (norm(schema), norm(key.table.strip()))
            if owner not in columns_by_table:
                _fail("KEY_INVALID", f"键 {key_name} 指向未登记的表：{key.table}。")
            if key.kind not in _KEY_KINDS:
                _fail("KEY_INVALID", f"非法键类型：{key.kind!r}。")
            if not key.columns:
                _fail("KEY_INVALID", f"键 {key_name} 的列清单为空。")
            key_columns: list[str] = []
            for column in key.columns:
                position = columns_by_table[owner].get(norm(column.strip()))
                if position is None:
                    _fail("KEY_INVALID", f"键 {key_name} 引用了不存在的列：{column}。")
                raw_column = column_rows[owner][position][0]
                if raw_column in key_columns:
                    _fail("KEY_INVALID", f"键 {key_name} 的列重复。")
                key_columns.append(raw_column)
            canonical_schema, canonical_table = canonical[owner]
            resolved_keys.append((canonical_schema, canonical_table, key_name, key.kind, tuple(key_columns)))
        scope = (pt.physical_table.c.namespace == ns) & (pt.physical_table.c.source_id == source_id)
        conn.execute(
            pt.physical_column.delete().where(
                (pt.physical_column.c.namespace == ns) & (pt.physical_column.c.source_id == source_id)
            )
        )
        conn.execute(
            pt.physical_key.delete().where(
                (pt.physical_key.c.namespace == ns) & (pt.physical_key.c.source_id == source_id)
            )
        )
        conn.execute(pt.physical_table.delete().where(scope))

        table_rows = []
        column_insert_rows = []
        for identity, (schema, name) in canonical.items():
            table_rows.append(
                {"namespace": ns, "source_id": source_id, "schema_name": schema, "table_name": name}
            )
            for ordinal, (column_name, data_type, nullable) in enumerate(column_rows[identity]):
                column_insert_rows.append(
                    {
                        "namespace": ns,
                        "source_id": source_id,
                        "schema_name": schema,
                        "table_name": name,
                        "column_name": column_name,
                        "ordinal": ordinal,
                        "data_type": data_type,
                        "nullable": bool(nullable),
                    }
                )
        key_rows = [
            {
                "namespace": ns,
                "source_id": source_id,
                "schema_name": schema,
                "table_name": table,
                "key_name": key_name,
                "kind": kind,
                "columns": json.dumps(list(columns)),
            }
            for schema, table, key_name, kind, columns in resolved_keys
        ]
        if table_rows:
            conn.execute(pt.physical_table.insert(), table_rows)
        if column_insert_rows:
            conn.execute(pt.physical_column.insert(), column_insert_rows)
        if key_rows:
            conn.execute(pt.physical_key.insert(), key_rows)

    def load_keys(self, source_id: str) -> tuple[PhysicalKey, ...]:
        """读回键。``columns`` 的顺序就是键的列顺序，复合键靠它区分。"""
        self.initialize()
        with self._connection() as conn:
            self._source(conn, source_id)
            rows = (
                conn.execute(
                    sa.select(
                        pt.physical_key.c.schema_name,
                        pt.physical_key.c.table_name,
                        pt.physical_key.c.key_name,
                        pt.physical_key.c.kind,
                        pt.physical_key.c.columns,
                    )
                    .where(
                        (pt.physical_key.c.namespace == self.namespace)
                        & (pt.physical_key.c.source_id == source_id)
                    )
                    .order_by(
                        pt.physical_key.c.schema_name,
                        pt.physical_key.c.table_name,
                        pt.physical_key.c.key_name,
                    )
                )
                .mappings()
                .all()
            )
        result: list[PhysicalKey] = []
        for row in rows:
            try:
                columns = json.loads(row["columns"])
            except ValueError:
                _fail("KEY_INVALID", f"键 {row['key_name']} 的列存储不是合法 JSON。")
            if not isinstance(columns, list) or not all(isinstance(c, str) for c in columns):
                _fail("KEY_INVALID", f"键 {row['key_name']} 的列存储不是字符串列表。")
            result.append(
                PhysicalKey(
                    table=row["table_name"],
                    key_name=row["key_name"],
                    kind=row["kind"],
                    columns=tuple(columns),
                    schema_name=row["schema_name"],
                )
            )
        return tuple(result)

    # -- 关系证据 ----------------------------------------------------------
    def save_evidence(self, source_id: str, evidence: Iterable[RelationEvidence]) -> None:
        """整份替换关系证据。两端表与连接列必须已登记，否则证据指向空名字。"""
        self.initialize()
        with self._connection(write=True) as conn:
            self._save_evidence(conn, source_id, evidence)

    def _save_evidence(
        self,
        conn: sa.Connection,
        source_id: str,
        evidence: Iterable[RelationEvidence],
    ) -> None:
        source = self._source(conn, source_id)
        self._replace_evidence(conn, source, source_id, list(evidence))

    def _replace_evidence(
        self,
        conn: sa.Connection,
        source: dict[str, Any],
        source_id: str,
        items: list[RelationEvidence],
    ) -> None:
        sensitive = source["dialect"] == "postgresql"

        def norm(value: str) -> str:
            return value if sensitive else value.lower()

        tables = self._read_tables(conn, source_id)
        owners: dict[str, list[tuple[str, str]]] = {}
        columns: dict[tuple[str, str], dict[str, str]] = {}
        for table in tables:
            identity = (norm(table.schema_name), norm(table.name))
            owners.setdefault(norm(table.name), []).append((table.schema_name, table.name))
            columns[identity] = {norm(column.name): column.name for column in table.columns}

        def resolve(schema_name: str, table_name: str, side: str) -> tuple[str, str]:
            raw_schema = schema_name.strip()
            raw_table = table_name.strip()
            if not raw_table:
                _fail("EVIDENCE_INVALID", f"{side} 表名不能为空。")
            if raw_schema:
                identity = (norm(raw_schema), norm(raw_table))
                if identity not in columns:
                    _fail("EVIDENCE_INVALID", f"证据指向未登记的表：{raw_schema}.{raw_table}。")
                return identity
            matches = owners.get(norm(raw_table), [])
            if len(matches) != 1:
                _fail(
                    "EVIDENCE_INVALID",
                    f"证据表 {raw_table} 不存在或出现在多个 schema，请写全限定名。",
                )
            match = matches[0]
            return norm(match[0]), norm(match[1])

        prepared: list[RelationEvidence] = []
        seen: set[tuple[str, ...]] = set()
        for item in items:
            left_identity = resolve(item.left_schema, item.left_table, "left")
            right_identity = resolve(item.right_schema, item.right_table, "right")
            left_column = item.left_column.strip()
            right_column = item.right_column.strip()
            if not left_column or not right_column:
                _fail("EVIDENCE_INVALID", "证据的连接列不能为空。")
            if columns[left_identity].get(norm(left_column)) is None:
                _fail("EVIDENCE_INVALID", f"证据引用了不存在的列：{item.left_table}.{left_column}。")
            if columns[right_identity].get(norm(right_column)) is None:
                _fail("EVIDENCE_INVALID", f"证据引用了不存在的列：{item.right_table}.{right_column}。")
            if item.scanned_rows < 0:
                _fail("EVIDENCE_INVALID", "扫描行数不能为负。")
            duplicate = (
                left_identity[0],
                left_identity[1],
                norm(left_column),
                right_identity[0],
                right_identity[1],
                norm(right_column),
            )
            if duplicate in seen:
                _fail("EVIDENCE_INVALID", "同一对连接列重复登记。")
            seen.add(duplicate)
            prepared.append(item)
        conn.execute(
            pt.relation_evidence.delete().where(
                (pt.relation_evidence.c.namespace == self.namespace)
                & (pt.relation_evidence.c.source_id == source_id)
            )
        )
        rows = [
            {
                "namespace": self.namespace,
                "source_id": source_id,
                "left_schema": item.left_schema.strip(),
                "left_table": item.left_table.strip(),
                "left_column": item.left_column.strip(),
                "right_schema": item.right_schema.strip(),
                "right_table": item.right_table.strip(),
                "right_column": item.right_column.strip(),
                "right_unique": bool(item.right_unique),
                "scanned_rows": item.scanned_rows,
                "note": item.note,
            }
            for item in prepared
        ]
        if rows:
            conn.execute(pt.relation_evidence.insert(), rows)

    def load_evidence(self, source_id: str) -> tuple[RelationEvidence, ...]:
        self.initialize()
        with self._connection() as conn:
            self._source(conn, source_id)
            rows = (
                conn.execute(
                    sa.select(
                        pt.relation_evidence.c.left_schema,
                        pt.relation_evidence.c.left_table,
                        pt.relation_evidence.c.left_column,
                        pt.relation_evidence.c.right_schema,
                        pt.relation_evidence.c.right_table,
                        pt.relation_evidence.c.right_column,
                        pt.relation_evidence.c.right_unique,
                        pt.relation_evidence.c.scanned_rows,
                        pt.relation_evidence.c.note,
                    )
                    .where(
                        (pt.relation_evidence.c.namespace == self.namespace)
                        & (pt.relation_evidence.c.source_id == source_id)
                    )
                    .order_by(
                        pt.relation_evidence.c.left_schema,
                        pt.relation_evidence.c.left_table,
                        pt.relation_evidence.c.right_schema,
                        pt.relation_evidence.c.right_table,
                        pt.relation_evidence.c.left_column,
                        pt.relation_evidence.c.right_column,
                    )
                )
                .mappings()
                .all()
            )
        return tuple(
            RelationEvidence(
                left_table=row["left_table"],
                left_column=row["left_column"],
                right_table=row["right_table"],
                right_column=row["right_column"],
                right_unique=bool(row["right_unique"]),
                scanned_rows=row["scanned_rows"],
                note=row["note"],
                left_schema=row["left_schema"],
                right_schema=row["right_schema"],
            )
            for row in rows
        )

    def load_tables(self, source_id: str) -> tuple[PhysicalTable, ...]:
        """读回表清单，列按登记顺序（ordinal）排。"""
        self.initialize()
        with self._connection() as conn:
            self._source(conn, source_id)
            return self._read_tables(conn, source_id)

    def _read_tables(self, conn: sa.Connection, source_id: str) -> tuple[PhysicalTable, ...]:
        """在已打开的连接上读表。不再开第二个连接，也不重复 initialize。"""
        ns = self.namespace
        tables = (
            conn.execute(
                sa.select(pt.physical_table.c.schema_name, pt.physical_table.c.table_name)
                .where((pt.physical_table.c.namespace == ns) & (pt.physical_table.c.source_id == source_id))
                .order_by(pt.physical_table.c.schema_name, pt.physical_table.c.table_name)
            )
            .mappings()
            .all()
        )
        result: list[PhysicalTable] = []
        for table in tables:
            columns = (
                conn.execute(
                    sa.select(
                        pt.physical_column.c.column_name,
                        pt.physical_column.c.data_type,
                        pt.physical_column.c.nullable,
                    )
                    .where(
                        (pt.physical_column.c.namespace == ns)
                        & (pt.physical_column.c.source_id == source_id)
                        & (pt.physical_column.c.schema_name == table["schema_name"])
                        & (pt.physical_column.c.table_name == table["table_name"])
                    )
                    .order_by(pt.physical_column.c.ordinal)
                )
                .mappings()
                .all()
            )
            result.append(
                PhysicalTable(
                    schema_name=table["schema_name"],
                    name=table["table_name"],
                    columns=tuple(
                        PhysicalColumn(
                            name=row["column_name"],
                            data_type=row["data_type"],
                            nullable=bool(row["nullable"]),
                        )
                        for row in columns
                    ),
                )
            )
        return tuple(result)

    def load_catalog(self, source_id: str) -> Catalog:
        """构建校验用的名字目录（默认 schema 来自数据源登记，大小写规则按方言）。"""
        self.initialize()
        with self._connection() as conn:
            source = self._source(conn, source_id)
            tables = self._read_tables(conn, source_id)
        schemas: dict[str, dict[str, set[str]]] = {}
        for table in tables:
            schemas.setdefault(table.schema_name, {})[table.name] = {column.name for column in table.columns}
        return Catalog(
            schemas=schemas,
            default_schema=source["default_schema"],
            case_sensitive=source["dialect"] == "postgresql",
        )
