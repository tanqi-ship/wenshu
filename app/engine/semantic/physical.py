"""物理目录：业务库的表、列、键与关系证据。

与语义资产刻意分开，且**不绑 revision**：物理目录描述业务库当前的客观结构，
语义 revision 描述对它的解释。回滚回到的是旧口径，不是旧物理世界——业务库删了列，
旧语义应当报错，而不是靠一份过期的物理快照假装还能出数。

两份目录的逻辑分离保持不变（``docs/ARCHITECTURE.md`` 第二节）：

* 这里产出的是**名字**（schema / table / column），校验器只问"这个名字存在吗"
* 指标公式、维度口径、码值属于 ``SemanticCatalog``，编译器读那一份

``physical_key`` 与 ``relation_evidence`` 本轮只建表与存取，**没有消费方**：
它们服务于批次 4 的发布门禁（ADR-0019 要求发布前验证连接方向、基数和扩行风险）。
``RelationDef.cardinality`` 现在只是声明，``models.py`` 自己写着"声明不代替实际
数据的唯一约束"——这两张表就是将来兑现那句话的地方。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

from app.engine.validation.catalog import Catalog

#: 物理目录的表结构版本。与语义资产的 ``SCHEMA_VERSION`` 独立演进。
#: 2：关系证据增加左右 schema，主键含 schema；标识符不再强制小写。
SCHEMA_VERSION = 2

_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS data_source (
    source_id      TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    kind           TEXT NOT NULL,
    dialect        TEXT NOT NULL,
    default_schema TEXT NOT NULL DEFAULT '',
    readonly       INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS physical_table (
    source_id   TEXT NOT NULL REFERENCES data_source(source_id),
    schema_name TEXT NOT NULL,
    table_name  TEXT NOT NULL,
    PRIMARY KEY (source_id, schema_name, table_name)
);
CREATE TABLE IF NOT EXISTS physical_column (
    source_id   TEXT NOT NULL,
    schema_name TEXT NOT NULL,
    table_name  TEXT NOT NULL,
    column_name TEXT NOT NULL,
    ordinal     INTEGER NOT NULL,
    data_type   TEXT NOT NULL DEFAULT '',
    nullable    INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (source_id, schema_name, table_name, column_name),
    FOREIGN KEY (source_id, schema_name, table_name)
        REFERENCES physical_table(source_id, schema_name, table_name)
);
CREATE TABLE IF NOT EXISTS physical_key (
    source_id   TEXT NOT NULL,
    schema_name TEXT NOT NULL,
    table_name  TEXT NOT NULL,
    key_name    TEXT NOT NULL,
    kind        TEXT NOT NULL,
    columns     TEXT NOT NULL,
    PRIMARY KEY (source_id, schema_name, table_name, key_name),
    FOREIGN KEY (source_id, schema_name, table_name)
        REFERENCES physical_table(source_id, schema_name, table_name)
);
CREATE TABLE IF NOT EXISTS relation_evidence (
    source_id     TEXT NOT NULL REFERENCES data_source(source_id),
    left_schema   TEXT NOT NULL DEFAULT '',
    left_table    TEXT NOT NULL,
    left_column   TEXT NOT NULL,
    right_schema  TEXT NOT NULL DEFAULT '',
    right_table   TEXT NOT NULL,
    right_column  TEXT NOT NULL,
    right_unique  INTEGER NOT NULL,
    scanned_rows  INTEGER NOT NULL DEFAULT 0,
    note          TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source_id, left_schema, left_table, left_column,
                 right_schema, right_table, right_column)
);
"""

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


class SqlitePhysicalRepository:
    """物理目录的 SQLite 仓储。整份替换一个数据源的表清单，事务内完成。"""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    # -- 连接与初始化 ------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.row_factory = sqlite3.Row
        return connection

    def initialize(self) -> None:
        """建表，可重复执行。旧版结构就地升级，未知版本拒绝。"""
        with closing(self._connect()) as db, db:
            db.executescript(_DDL)
            row = db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            elif row[0] != str(SCHEMA_VERSION):
                if row[0] == "1" and SCHEMA_VERSION == 2:
                    self._migrate_v1_to_v2(db)
                    db.execute(
                        "UPDATE meta SET value = ? WHERE key = 'schema_version'",
                        (str(SCHEMA_VERSION),),
                    )
                else:
                    _fail(
                        "SCHEMA_VERSION_UNSUPPORTED",
                        f"物理目录结构版本是 {row[0]}，当前代码只支持 {SCHEMA_VERSION}。",
                    )

    @staticmethod
    def _migrate_v1_to_v2(db: sqlite3.Connection) -> None:
        """v1 关系证据没有 schema 列，主键也不含 schema；重建并把旧行 schema 留空。"""
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'relation_evidence'"
        ).fetchone()
        if exists is None:
            return
        columns = {row["name"] for row in db.execute("PRAGMA table_info(relation_evidence)")}
        if {"left_schema", "right_schema"} <= columns:
            return
        db.execute("ALTER TABLE relation_evidence RENAME TO relation_evidence_v1")
        db.execute(
            """
            CREATE TABLE relation_evidence (
                source_id     TEXT NOT NULL REFERENCES data_source(source_id),
                left_schema   TEXT NOT NULL DEFAULT '',
                left_table    TEXT NOT NULL,
                left_column   TEXT NOT NULL,
                right_schema  TEXT NOT NULL DEFAULT '',
                right_table   TEXT NOT NULL,
                right_column  TEXT NOT NULL,
                right_unique  INTEGER NOT NULL,
                scanned_rows  INTEGER NOT NULL DEFAULT 0,
                note          TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (source_id, left_schema, left_table, left_column,
                             right_schema, right_table, right_column)
            )
            """
        )
        db.execute(
            "INSERT INTO relation_evidence (source_id, left_schema, left_table, left_column,"
            " right_schema, right_table, right_column, right_unique, scanned_rows, note)"
            " SELECT source_id, '', left_table, left_column, '', right_table, right_column,"
            " right_unique, scanned_rows, note FROM relation_evidence_v1"
        )
        db.execute("DROP TABLE relation_evidence_v1")

    # -- 数据源 ------------------------------------------------------------
    def register_source(self, source: DataSource) -> None:
        """登记或更新数据源描述。元信息可以改，它不是不可变版本。"""
        self.initialize()
        _required(source.source_id, "source_id")
        _required(source.name, "source.name")
        if source.kind not in _KINDS:
            _fail("SOURCE_INVALID", f"非法 kind：{source.kind!r}。")
        if source.dialect not in _DIALECTS:
            _fail("SOURCE_INVALID", f"非法 dialect：{source.dialect!r}。")
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO data_source (source_id, name, kind, dialect, default_schema, readonly)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(source_id) DO UPDATE SET name = excluded.name, kind = excluded.kind,"
                " dialect = excluded.dialect, default_schema = excluded.default_schema,"
                " readonly = excluded.readonly",
                (
                    source.source_id,
                    source.name,
                    source.kind,
                    source.dialect,
                    source.default_schema,
                    int(source.readonly),
                ),
            )

    def sources(self) -> tuple[str, ...]:
        self.initialize()
        with closing(self._connect()) as db:
            return tuple(row[0] for row in db.execute("SELECT source_id FROM data_source ORDER BY source_id"))

    def _source(self, db: sqlite3.Connection, source_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM data_source WHERE source_id = ?", (source_id,)).fetchone()
        if row is None:
            _fail("SOURCE_NOT_FOUND", f"没有登记数据源：{source_id}。")
        return row

    # -- 表与列 ------------------------------------------------------------
    def save_tables(
        self,
        source_id: str,
        tables: Iterable[PhysicalTable],
        *,
        keys: Iterable[PhysicalKey] = (),
    ) -> None:
        """整份替换一个数据源的表清单。

        物理目录是当前事实，可以更新；但更新必须原子——中途失败不能留下
        "删了旧表、新表没写完"的半份目录，那会让校验器放过不存在的名字。

        标识符按数据源方言保留：PostgreSQL 区分带引号的大小写，SQLite 不区分。
        存储保留原始写法；重复判定按方言规则，对 PostgreSQL 不把 quoted
        ``"Foo"`` 与 ``foo`` 折叠成同一资产。
        """
        self.initialize()
        with closing(self._connect()) as db, db:
            source = self._source(db, source_id)
            self._replace_tables(db, source, source_id, list(tables), list(keys))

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
        with closing(self._connect()) as db, db:
            source = self._source(db, source_id)
            self._replace_tables(db, source, source_id, list(tables), list(keys))
            self._replace_evidence(db, source, source_id, list(evidence))

    @staticmethod
    def _replace_tables(
        db: sqlite3.Connection,
        source: sqlite3.Row,
        source_id: str,
        items: list[PhysicalTable],
        key_items: list[PhysicalKey],
    ) -> None:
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
            # schema 为空时拒绝而不是猜：canonical 是 dict，迭代顺序虽然稳定，
            # 但“取第一个 schema”仍然是隐式约定，不如要求显式写全。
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
        # 外键不用级联删除，所以按引用方向手动清：先列与键，再表。
        db.execute("DELETE FROM physical_column WHERE source_id = ?", (source_id,))
        db.execute("DELETE FROM physical_key WHERE source_id = ?", (source_id,))
        db.execute("DELETE FROM physical_table WHERE source_id = ?", (source_id,))
        for identity, (schema, name) in canonical.items():
            db.execute(
                "INSERT INTO physical_table (source_id, schema_name, table_name) VALUES (?, ?, ?)",
                (source_id, schema, name),
            )
            for ordinal, (column_name, data_type, nullable) in enumerate(column_rows[identity]):
                db.execute(
                    "INSERT INTO physical_column (source_id, schema_name, table_name,"
                    " column_name, ordinal, data_type, nullable) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (source_id, schema, name, column_name, ordinal, data_type, int(nullable)),
                )
        for schema, table, key_name, kind, columns in resolved_keys:
            db.execute(
                "INSERT INTO physical_key (source_id, schema_name, table_name,"
                " key_name, kind, columns) VALUES (?, ?, ?, ?, ?, ?)",
                (source_id, schema, table, key_name, kind, json.dumps(list(columns))),
            )

    def load_keys(self, source_id: str) -> tuple[PhysicalKey, ...]:
        """读回键。``columns`` 的顺序就是键的列顺序，复合键靠它区分。"""
        self.initialize()
        with closing(self._connect()) as db:
            self._source(db, source_id)
            rows = db.execute(
                "SELECT schema_name, table_name, key_name, kind, columns FROM physical_key"
                " WHERE source_id = ? ORDER BY schema_name, table_name, key_name",
                (source_id,),
            ).fetchall()
        result: list[PhysicalKey] = []
        for row in rows:
            columns = json.loads(row["columns"])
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
        with closing(self._connect()) as db, db:
            source = self._source(db, source_id)
            self._replace_evidence(db, source, source_id, list(evidence))

    @staticmethod
    def _replace_evidence(
        db: sqlite3.Connection,
        source: sqlite3.Row,
        source_id: str,
        items: list[RelationEvidence],
    ) -> None:
        sensitive = source["dialect"] == "postgresql"

        def norm(value: str) -> str:
            return value if sensitive else value.lower()

        tables = SqlitePhysicalRepository._read_tables(db, source_id)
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
        db.execute("DELETE FROM relation_evidence WHERE source_id = ?", (source_id,))
        for item in prepared:
            db.execute(
                "INSERT INTO relation_evidence (source_id, left_schema, left_table, left_column,"
                " right_schema, right_table, right_column, right_unique, scanned_rows, note)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    source_id,
                    item.left_schema.strip(),
                    item.left_table.strip(),
                    item.left_column.strip(),
                    item.right_schema.strip(),
                    item.right_table.strip(),
                    item.right_column.strip(),
                    int(item.right_unique),
                    item.scanned_rows,
                    item.note,
                ),
            )

    def load_evidence(self, source_id: str) -> tuple[RelationEvidence, ...]:
        self.initialize()
        with closing(self._connect()) as db:
            self._source(db, source_id)
            rows = db.execute(
                "SELECT left_schema, left_table, left_column, right_schema, right_table, right_column,"
                " right_unique, scanned_rows, note FROM relation_evidence"
                " WHERE source_id = ? ORDER BY left_schema, left_table, right_schema, right_table",
                (source_id,),
            ).fetchall()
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
        with closing(self._connect()) as db:
            self._source(db, source_id)
            return self._read_tables(db, source_id)

    @staticmethod
    def _read_tables(db: sqlite3.Connection, source_id: str) -> tuple[PhysicalTable, ...]:
        """在已打开的连接上读表。不再开第二个连接，也不重复 initialize。"""
        tables = db.execute(
            "SELECT schema_name, table_name FROM physical_table"
            " WHERE source_id = ? ORDER BY schema_name, table_name",
            (source_id,),
        ).fetchall()
        result: list[PhysicalTable] = []
        for table in tables:
            columns = db.execute(
                "SELECT column_name, data_type, nullable FROM physical_column"
                " WHERE source_id = ? AND schema_name = ? AND table_name = ?"
                " ORDER BY ordinal",
                (source_id, table["schema_name"], table["table_name"]),
            ).fetchall()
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
        """构建校验用的名字目录。

        直接构造 ``Catalog`` 而不走 ``from_mapping``：默认 schema 必须来自
        数据源登记，而不是"第一个出现的 schema"——后者会随表清单顺序漂移。

        PostgreSQL 目录按存储的原始标识符精确比较；SQLite 按方言规则折叠小写。
        """
        self.initialize()
        with closing(self._connect()) as db:
            source = self._source(db, source_id)
            tables = self._read_tables(db, source_id)
        schemas: dict[str, dict[str, set[str]]] = {}
        for table in tables:
            schemas.setdefault(table.schema_name, {})[table.name] = {column.name for column in table.columns}
        return Catalog(
            schemas=schemas,
            default_schema=source["default_schema"],
            case_sensitive=source["dialect"] == "postgresql",
        )
