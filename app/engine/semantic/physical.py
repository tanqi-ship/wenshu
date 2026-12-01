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
SCHEMA_VERSION = 1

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
    left_table    TEXT NOT NULL,
    left_column   TEXT NOT NULL,
    right_table   TEXT NOT NULL,
    right_column  TEXT NOT NULL,
    right_unique  INTEGER NOT NULL,
    scanned_rows  INTEGER NOT NULL DEFAULT 0,
    note          TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source_id, left_table, left_column, right_table, right_column)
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
    """

    left_table: str
    left_column: str
    right_table: str
    right_column: str
    right_unique: bool
    scanned_rows: int = 0
    note: str = ""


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
        """建表，可重复执行。结构版本不匹配时拒绝，不猜测升级。"""
        with closing(self._connect()) as db, db:
            db.executescript(_DDL)
            row = db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            elif row[0] != str(SCHEMA_VERSION):
                _fail(
                    "SCHEMA_VERSION_UNSUPPORTED",
                    f"物理目录结构版本是 {row[0]}，当前代码只支持 {SCHEMA_VERSION}。",
                )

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
        """
        self.initialize()
        items = list(tables)
        key_items = list(keys)
        seen: set[tuple[str, str]] = set()
        columns_by_table: dict[tuple[str, str], set[str]] = {}
        for table in items:
            schema = _required(table.schema_name, "table.schema_name").lower()
            name = _required(table.name, "table.name").lower()
            if (schema, name) in seen:
                _fail("TABLE_INVALID", f"表重复登记：{schema}.{name}。")
            seen.add((schema, name))
            columns = [column.name.strip().lower() for column in table.columns]
            if not columns or any(not column for column in columns):
                _fail("COLUMN_INVALID", f"{schema}.{name} 的列清单为空或含空列名。")
            if len(set(columns)) != len(columns):
                _fail("COLUMN_INVALID", f"{schema}.{name} 的列名重复。")
            columns_by_table[(schema, name)] = set(columns)
        for key in key_items:
            # schema 为空时拒绝而不是猜：seen 是 set，迭代顺序受 hash 随机化影响，
            # "取第一个 schema" 会让同一份输入在不同进程里落到不同 schema 上。
            schema = _required(key.schema_name, "table.schema_name").lower()
            if not key.key_name.strip():
                _fail("KEY_INVALID", "键名不能为空。")
            owner = (schema, key.table.strip().lower())
            if owner not in columns_by_table:
                _fail("KEY_INVALID", f"键 {key.key_name} 指向未登记的表：{owner[1]}。")
            if key.kind not in _KEY_KINDS:
                _fail("KEY_INVALID", f"非法键类型：{key.kind!r}。")
            key_columns = [column.strip().lower() for column in key.columns]
            if not key_columns or any(not column for column in key_columns):
                _fail("KEY_INVALID", f"键 {key.key_name} 的列清单为空。")
            if len(set(key_columns)) != len(key_columns):
                _fail("KEY_INVALID", f"键 {key.key_name} 的列重复。")
            unknown = set(key_columns) - columns_by_table[owner]
            if unknown:
                _fail("KEY_INVALID", f"键 {key.key_name} 引用了不存在的列：{sorted(unknown)}。")
        with closing(self._connect()) as db, db:
            self._source(db, source_id)
            # 外键不用级联删除，所以按引用方向手动清：先列与键，再表。
            db.execute("DELETE FROM physical_column WHERE source_id = ?", (source_id,))
            db.execute("DELETE FROM physical_key WHERE source_id = ?", (source_id,))
            db.execute("DELETE FROM physical_table WHERE source_id = ?", (source_id,))
            for table in items:
                schema = table.schema_name.strip().lower()
                name = table.name.strip().lower()
                db.execute(
                    "INSERT INTO physical_table (source_id, schema_name, table_name) VALUES (?, ?, ?)",
                    (source_id, schema, name),
                )
                for ordinal, column in enumerate(table.columns):
                    db.execute(
                        "INSERT INTO physical_column (source_id, schema_name, table_name,"
                        " column_name, ordinal, data_type, nullable) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            source_id,
                            schema,
                            name,
                            column.name.strip().lower(),
                            ordinal,
                            column.data_type,
                            int(column.nullable),
                        ),
                    )
            for key in key_items:
                db.execute(
                    "INSERT INTO physical_key (source_id, schema_name, table_name,"
                    " key_name, kind, columns) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        source_id,
                        key.schema_name.strip().lower(),
                        key.table.strip().lower(),
                        key.key_name.strip(),
                        key.kind,
                        json.dumps([column.strip().lower() for column in key.columns]),
                    ),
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
        """整份替换关系证据。两端表必须已登记，否则证据指向空名字。"""
        self.initialize()
        items = list(evidence)
        with closing(self._connect()) as db, db:
            self._source(db, source_id)
            known = {
                row[0]
                for row in db.execute(
                    "SELECT table_name FROM physical_table WHERE source_id = ?", (source_id,)
                )
            }
            for item in items:
                for table in (item.left_table, item.right_table):
                    if table.strip().lower() not in known:
                        _fail("EVIDENCE_INVALID", f"证据指向未登记的表：{table}。")
                if item.scanned_rows < 0:
                    _fail("EVIDENCE_INVALID", "扫描行数不能为负。")
            db.execute("DELETE FROM relation_evidence WHERE source_id = ?", (source_id,))
            for item in items:
                db.execute(
                    "INSERT INTO relation_evidence (source_id, left_table, left_column,"
                    " right_table, right_column, right_unique, scanned_rows, note)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        source_id,
                        item.left_table.strip().lower(),
                        _required(item.left_column, "table.left_column"),
                        item.right_table.strip().lower(),
                        _required(item.right_column, "table.right_column"),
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
                "SELECT left_table, left_column, right_table, right_column,"
                " right_unique, scanned_rows, note FROM relation_evidence"
                " WHERE source_id = ? ORDER BY left_table, right_table",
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
        """
        self.initialize()
        with closing(self._connect()) as db:
            source = self._source(db, source_id)
            tables = self._read_tables(db, source_id)
        schemas: dict[str, dict[str, set[str]]] = {}
        for table in tables:
            schemas.setdefault(table.schema_name, {})[table.name] = {column.name for column in table.columns}
        return Catalog(schemas=schemas, default_schema=source["default_schema"])
