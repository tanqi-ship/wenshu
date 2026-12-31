"""``catalog.sqlite`` 的语义资产存储：按 revision 整份写入、整份读回。

M6 批次 1 只做一件事——**换个来源拿到同一份语义目录**。L1–L5 完全不感知存储：
编译器与校验器仍然只接收内存里的不可变 :class:`SemanticCatalog`，本模块不导入
编译、校验或执行层（ADR-0020 第 6 条）。所以这里没有查询接口、没有 ORM，
只有"整份写入 + 整份读回"。

外键刻意**不用** ``ON DELETE CASCADE``：被引用的指标/维度删不掉，才能从存储层
杜绝"半份 revision"。清理整份版本要按子表到父表的顺序显式删
（report_partition → report_dimension → report → relation → dimension_value →
dimension_level → dimension → metric → semantic_revision），
而回滚本身不删数据——它只是切换读哪个 revision。

四条边界，每条都有对应的失效方式：

* **revision 不可变。** 同一 revision 只允许同一份内容。要改语义就发新 revision，
  回滚靠切换（批次 4）。同 revision 不同内容一律拒绝——静默覆盖会让"哪次发布
  产出了这个结果"永远查不回来。
* **写入是原子的。** 一次 publish 在单个事务里完成。中途失败绝不能留下半份
  revision，否则下一次 load 会读到缺维度的目录并按它编译出错的 SQL。
* **顺序是契约。** ``metrics`` / ``synonyms`` / ``code_map`` / ``relations``
  的遍历顺序决定同名别名命中哪一条（``SemanticCatalog.metric()`` 取第一个匹配）。
  因此每张子表都带 ``seq``，读回一律 ``ORDER BY seq``；按主键排序或走 ``set()``
  都会悄悄改变解析结果，而且不影响字段取值，等价的 ``==`` 断言发现不了。
* **重复登记在库里会被拒绝。** ``SemanticCatalog.build()`` 用字典推导按 code 建索引，
  重复 code 静默覆盖；这里的 ``PRIMARY KEY(revision, code)`` 会直接失败。
  方向是更严，不是改变合法输入的行为。

``content_hash`` 覆盖全部语义资产**含顺序**，与 ``clarify/session/service.py`` 里
基于 ``business_context`` 的摘要不是一回事：后者是"模型这次看到的业务目录"
（已排序、受 prompt 长度上限约束），用于会话重启判定；前者用于发布、回滚与审计的
完整性核对。两者刻意分开，谁替代谁都会出问题。
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from typing import NoReturn

from app.engine.migration import (
    ComponentSpec,
    MigrationError,
    MigrationStep,
    run_migrations,
    table_version_reader,
)
from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.dimension import DimensionDef, LevelDef
from app.engine.semantic.exploration import ExplorationCatalog
from app.engine.semantic.models import MetricDef, RelationDef
from app.engine.semantic.report import ReportDef

#: 表结构版本。写入时落在每一行 revision 上，加载时不匹配就拒绝——
#: 而不是拿旧结构猜一个新语义。
SCHEMA_VERSION = 1

_REVISION_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_JOIN_TYPES = frozenset({"INNER", "LEFT", "RIGHT"})
_CARDINALITIES = frozenset({"unknown", "one_to_one", "many_to_one", "one_to_many", "many_to_many"})

_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS semantic_revision (
        revision       TEXT PRIMARY KEY,
        content_hash   TEXT NOT NULL,
        schema_version INTEGER NOT NULL,
        source         TEXT NOT NULL DEFAULT '',
        note           TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS exploration_snapshot (
        revision TEXT PRIMARY KEY REFERENCES semantic_revision(revision),
        document TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS metric (
        revision      TEXT NOT NULL REFERENCES semantic_revision(revision),
        code          TEXT NOT NULL,
        seq           INTEGER NOT NULL,
        name          TEXT NOT NULL,
        formula       TEXT NOT NULL,
        unit          TEXT NOT NULL DEFAULT '',
        domain        TEXT NOT NULL DEFAULT '',
        source_tables TEXT NOT NULL DEFAULT '[]',
        synonyms      TEXT NOT NULL DEFAULT '[]',
        PRIMARY KEY (revision, code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dimension (
        revision      TEXT NOT NULL REFERENCES semantic_revision(revision),
        code          TEXT NOT NULL,
        seq           INTEGER NOT NULL,
        name          TEXT NOT NULL,
        default_level TEXT NOT NULL DEFAULT '',
        value_kind    TEXT NOT NULL DEFAULT 'coded',
        synonyms      TEXT NOT NULL DEFAULT '[]',
        PRIMARY KEY (revision, code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dimension_level (
        revision      TEXT NOT NULL,
        dimension_code TEXT NOT NULL,
        level_key     TEXT NOT NULL,
        seq           INTEGER NOT NULL,
        group_by      TEXT NOT NULL,
        display       TEXT NOT NULL DEFAULT '',
        table_name    TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (revision, dimension_code, level_key),
        FOREIGN KEY (revision, dimension_code) REFERENCES dimension(revision, code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dimension_value (
        revision       TEXT NOT NULL,
        dimension_code TEXT NOT NULL,
        display        TEXT NOT NULL,
        stored         TEXT NOT NULL,
        seq            INTEGER NOT NULL,
        PRIMARY KEY (revision, dimension_code, display),
        FOREIGN KEY (revision, dimension_code) REFERENCES dimension(revision, code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS relation (
        revision     TEXT NOT NULL REFERENCES semantic_revision(revision),
        seq          INTEGER NOT NULL,
        left_table   TEXT NOT NULL,
        left_column  TEXT NOT NULL,
        right_table  TEXT NOT NULL,
        right_column TEXT NOT NULL,
        join_type    TEXT NOT NULL DEFAULT 'INNER',
        cardinality  TEXT NOT NULL DEFAULT 'unknown',
        PRIMARY KEY (revision, seq)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS report (
        revision    TEXT NOT NULL REFERENCES semantic_revision(revision),
        metric_code TEXT NOT NULL,
        seq         INTEGER NOT NULL,
        value_column TEXT NOT NULL,
        month_column TEXT NOT NULL DEFAULT 'stat_month',
        PRIMARY KEY (revision, metric_code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS report_dimension (
        revision      TEXT NOT NULL,
        metric_code   TEXT NOT NULL,
        dimension_code TEXT NOT NULL,
        seq           INTEGER NOT NULL,
        group_by      TEXT NOT NULL,
        display       TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (revision, metric_code, dimension_code),
        FOREIGN KEY (revision, metric_code) REFERENCES report(revision, metric_code),
        FOREIGN KEY (revision, dimension_code) REFERENCES dimension(revision, code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS report_partition (
        revision    TEXT NOT NULL,
        metric_code TEXT NOT NULL,
        month       TEXT NOT NULL,
        seq         INTEGER NOT NULL,
        table_name  TEXT NOT NULL,
        PRIMARY KEY (revision, metric_code, month),
        FOREIGN KEY (revision, metric_code) REFERENCES report(revision, metric_code)
    )
    """,
)
SEMANTIC_MIGRATION_SPEC = ComponentSpec(
    name="catalog.semantic",
    target_version=SCHEMA_VERSION,
    steps=(MigrationStep(1, "semantic_tables", statements=_DDL),),
    detect_version=table_version_reader("semantic_revision"),
)


class RepositoryError(Exception):
    """目录库操作失败。``code`` 稳定，可直接用于脚本退出码与审计。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


def _fail(code: str, message: str) -> NoReturn:
    raise RepositoryError(code, message)


def _text(value: object, what: str) -> str:
    if not isinstance(value, str):
        _fail("ASSET_INVALID", f"{what} 必须是字符串，当前是 {type(value).__name__}。")
    return value


def _required(value: object, what: str) -> str:
    text = _text(value, what)
    if not text.strip():
        _fail("ASSET_INVALID", f"{what} 不能为空。")
    return text


def _terms(value: object, what: str) -> tuple[str, ...]:
    """同义词与来源表这类纯字符串列表；顺序保留，元素必须非空。"""
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        _fail("ASSET_INVALID", f"{what} 必须是字符串列表，当前是 {type(value).__name__}。")
    items = tuple(_required(item, f"{what}[]") for item in value)
    if len(set(items)) != len(items):
        _fail("ASSET_INVALID", f"{what} 里有重复项。")
    return items


def _dump_list(items: tuple[str, ...]) -> str:
    return json.dumps(list(items), ensure_ascii=False)


def _load_list(raw: object, what: str) -> tuple[str, ...]:
    if not isinstance(raw, str):
        _fail("ROW_INVALID", f"{what} 列必须是 JSON 文本。")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        _fail("ROW_INVALID", f"{what} 列不是合法 JSON。")
    return _terms(value, what)


def catalog_content_hash(catalog: SemanticCatalog) -> str:
    """覆盖全部语义资产**含遍历顺序**的 sha256。

    用列表而不是映射表达顺序：``json.dumps(sort_keys=True)`` 会把字典键排掉，
    而别名命中顺序恰恰是这份目录的行为契约。
    """

    def level(row: LevelDef) -> list[str]:
        return [row.group_by, row.display, row.table]

    def metric(row: MetricDef) -> list[object]:
        return [
            row.code,
            row.name,
            row.formula,
            row.unit,
            row.domain,
            list(row.source_tables),
            list(row.synonyms),
        ]

    def dimension(row: DimensionDef) -> list[object]:
        return [
            row.code,
            row.name,
            row.default_level,
            row.value_kind,
            list(row.synonyms),
            [[key, level(value)] for key, value in row.levels.items()],
        ]

    def report(row: ReportDef) -> list[object]:
        return [
            row.metric_code,
            row.value_column,
            row.month_column,
            [[key, level(value)] for key, value in row.dimensions.items()],
            [[month, table] for month, table in row.partitions.items()],
        ]

    payload = {
        "metrics": [metric(row) for row in catalog.metrics.values()],
        "dimensions": [dimension(row) for row in catalog.dimensions.values()],
        "relations": [
            [
                row.left_table,
                row.left_column,
                row.right_table,
                row.right_column,
                row.join_type,
                row.cardinality,
            ]
            for row in catalog.relations
        ],
        "code_map": [
            [code, [[display, stored] for display, stored in mapping.items()]]
            for code, mapping in catalog.code_map.items()
        ],
        "reports": [report(row) for row in catalog.reports.values()],
    }
    if catalog.exploration is not None:
        payload["exploration"] = catalog.exploration.model_dump(mode="json")
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return sha256(encoded.encode("utf-8")).hexdigest()


class SqliteSemanticRepository:
    """``catalog.sqlite`` 的读写入口。批次 1 只有 publish / load 两个动作。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    # -- 连接与结构 --------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0)
        # 外键默认不开；这里要靠它拦住"码值挂在未登记维度上"这类漂移。
        connection.execute("PRAGMA foreign_keys = ON")
        # 按列名取值，避开"改了 SELECT 顺序就静默错位"这类事故。
        connection.row_factory = sqlite3.Row
        return connection

    def initialize(self) -> None:
        """建表。幂等：重复执行不报错、不清空已有 revision。"""
        with closing(self._connect()) as db:
            try:
                run_migrations(db, SEMANTIC_MIGRATION_SPEC)
            except MigrationError as exc:
                _fail(exc.code, str(exc))

    # -- 写入 --------------------------------------------------------------
    def publish(
        self,
        revision: str,
        catalog: SemanticCatalog,
        *,
        source: str = "",
        note: str = "",
    ) -> str:
        """整份写入一个 revision，返回其内容哈希。

        同一 revision + 同一内容重复调用是 no-op（建库脚本要能安全重跑）；
        同一 revision + 不同内容拒绝——不可变 revision 是发布与回滚的前提。
        """
        revision = _required(revision, "revision")
        if _REVISION_PATTERN.fullmatch(revision) is None:
            _fail("REVISION_INVALID", "revision 只允许字母、数字与 . _ -，长度 1–64。")
        if not isinstance(catalog, SemanticCatalog):
            _fail("ASSET_INVALID", "catalog 必须是 SemanticCatalog。")
        if not catalog:
            # 空目录不配占用一个 revision：拿它问数只会得 UNKNOWN_METRIC，
            # 而“这个版本为什么什么都查不出来”很难从记录里查回来。
            _fail("REVISION_EMPTY", "空目录不是一个可发布的语义版本。")
        digest = catalog_content_hash(catalog)
        self.initialize()
        with closing(self._connect()) as db, db:
            existing = db.execute(
                "SELECT content_hash FROM semantic_revision WHERE revision = ?", (revision,)
            ).fetchone()
            if existing is not None:
                if existing[0] == digest:
                    return digest
                _fail(
                    "REVISION_IMMUTABLE",
                    f"revision {revision} 已发布且内容不同；语义版本不可覆盖，请发新 revision。",
                )
            self._write_guarded(db, revision, catalog, digest, source, note)
        return digest

    def _write_guarded(
        self,
        db: sqlite3.Connection,
        revision: str,
        catalog: SemanticCatalog,
        digest: str,
        source: str,
        note: str,
    ) -> None:
        """把主键/外键冲突转成稳定错误码。

        不报 `sqlite3.IntegrityError` 给调用方：脚本和审计需要按码判定，
        而底层消息会把表名、列名这类存储细节泄露到上游。
        抛异常时外层 ``with db`` 会回滚，不会留下半份 revision。
        """
        try:
            self._write(db, revision, catalog, digest, source, note)
        except sqlite3.IntegrityError as exc:
            _fail("ASSET_REJECTED", f"语义资产不合法（主键重复或引用了未登记的实体）：{exc}")

    def _write(
        self,
        db: sqlite3.Connection,
        revision: str,
        catalog: SemanticCatalog,
        digest: str,
        source: str,
        note: str,
    ) -> None:
        """在调用方的事务里写全部资产；任何一步失败整份回滚。"""
        db.execute(
            "INSERT INTO semantic_revision (revision, content_hash, schema_version, source, note)"
            " VALUES (?, ?, ?, ?, ?)",
            (revision, digest, SCHEMA_VERSION, _text(source, "source"), _text(note, "note")),
        )
        if catalog.exploration is not None:
            db.execute(
                "INSERT INTO exploration_snapshot VALUES (?, ?)",
                (revision, catalog.exploration.model_dump_json()),
            )
        for seq, metric in enumerate(catalog.metrics.values()):
            db.execute(
                "INSERT INTO metric (revision, code, seq, name, formula, unit, domain,"
                " source_tables, synonyms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    revision,
                    _required(metric.code, "metric.code"),
                    seq,
                    _required(metric.name, "metric.name"),
                    _required(metric.formula, "metric.formula"),
                    _text(metric.unit, "metric.unit"),
                    _text(metric.domain, "metric.domain"),
                    _dump_list(_terms(metric.source_tables, "metric.source_tables")),
                    _dump_list(_terms(metric.synonyms, "metric.synonyms")),
                ),
            )
        for seq, dimension in enumerate(catalog.dimensions.values()):
            db.execute(
                "INSERT INTO dimension (revision, code, seq, name, default_level, value_kind, synonyms)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    revision,
                    _required(dimension.code, "dimension.code"),
                    seq,
                    _required(dimension.name, "dimension.name"),
                    _text(dimension.default_level, "dimension.default_level"),
                    _required(dimension.value_kind, "dimension.value_kind"),
                    _dump_list(_terms(dimension.synonyms, "dimension.synonyms")),
                ),
            )
            for level_seq, (key, level) in enumerate(dimension.levels.items()):
                db.execute(
                    "INSERT INTO dimension_level (revision, dimension_code, level_key, seq, group_by,"
                    " display, table_name) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        revision,
                        dimension.code,
                        _required(key, "dimension.levels key"),
                        level_seq,
                        _required(level.group_by, "level.group_by"),
                        _text(level.display, "level.display"),
                        _text(level.table, "level.table"),
                    ),
                )
        for dimension_code, mapping in catalog.code_map.items():
            if not isinstance(mapping, Mapping):
                _fail("ASSET_INVALID", f"code_map[{dimension_code}] 必须是映射。")
            code = _required(dimension_code, "code_map key")
            for seq, (display, stored) in enumerate(mapping.items()):
                db.execute(
                    "INSERT INTO dimension_value (revision, dimension_code, display, stored, seq)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (revision, code, _required(display, "码值显示名"), _required(stored, "码值存储值"), seq),
                )
        for seq, relation in enumerate(catalog.relations):
            if relation.join_type not in _JOIN_TYPES:
                _fail("ASSET_INVALID", f"非法 join_type：{relation.join_type!r}。")
            if relation.cardinality not in _CARDINALITIES:
                _fail("ASSET_INVALID", f"非法 cardinality：{relation.cardinality!r}。")
            db.execute(
                "INSERT INTO relation (revision, seq, left_table, left_column, right_table,"
                " right_column, join_type, cardinality) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    revision,
                    seq,
                    _required(relation.left_table, "relation.left_table"),
                    _required(relation.left_column, "relation.left_column"),
                    _required(relation.right_table, "relation.right_table"),
                    _required(relation.right_column, "relation.right_column"),
                    relation.join_type,
                    relation.cardinality,
                ),
            )
        for seq, report in enumerate(catalog.reports.values()):
            db.execute(
                "INSERT INTO report (revision, metric_code, seq, value_column, month_column)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    revision,
                    _required(report.metric_code, "report.metric_code"),
                    seq,
                    _required(report.value_column, "report.value_column"),
                    _required(report.month_column, "report.month_column"),
                ),
            )
            for dimension_seq, (dimension_code, level) in enumerate(report.dimensions.items()):
                db.execute(
                    "INSERT INTO report_dimension (revision, metric_code, dimension_code, seq,"
                    " group_by, display) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        revision,
                        report.metric_code,
                        _required(dimension_code, "report.dimensions key"),
                        dimension_seq,
                        _required(level.group_by, "report level.group_by"),
                        _text(level.display, "report level.display"),
                    ),
                )
            for partition_seq, (month, table) in enumerate(report.partitions.items()):
                db.execute(
                    "INSERT INTO report_partition (revision, metric_code, month, seq, table_name)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (
                        revision,
                        report.metric_code,
                        _required(month, "report.month"),
                        partition_seq,
                        _required(table, "report.table"),
                    ),
                )

    # -- 读取 --------------------------------------------------------------
    def load(self, revision: str) -> SemanticCatalog:
        """重建该 revision 的 :class:`SemanticCatalog`。

        走 ``SemanticCatalog.build``，所以目录自身的校验（报表引用、严格维度码值、
        重复报表登记）在这里再跑一次：库里的数据不能因为"曾经写进去过"就免检。
        """
        revision = _required(revision, "revision")
        self.initialize()
        with closing(self._connect()) as db:
            header = db.execute(
                "SELECT content_hash, schema_version FROM semantic_revision WHERE revision = ?",
                (revision,),
            ).fetchone()
            if header is None:
                _fail("REVISION_NOT_FOUND", f"目录库里没有 revision：{revision}。")
            if header[1] != SCHEMA_VERSION:
                _fail(
                    "SCHEMA_VERSION_UNSUPPORTED",
                    f"revision {revision} 的结构版本是 {header[1]}，当前只支持 {SCHEMA_VERSION}。",
                )
            catalog = self._read(db, revision)
        if catalog_content_hash(catalog) != header[0]:
            _fail("CONTENT_MISMATCH", f"revision {revision} 读回的内容与发布时不一致，目录库已损坏。")
        return catalog

    def _read(self, db: sqlite3.Connection, revision: str) -> SemanticCatalog:
        metrics = [
            MetricDef(
                code=row["code"],
                name=row["name"],
                formula=row["formula"],
                unit=row["unit"],
                domain=row["domain"],
                source_tables=_load_list(row["source_tables"], "metric.source_tables"),
                synonyms=_load_list(row["synonyms"], "metric.synonyms"),
            )
            for row in db.execute(
                "SELECT code, name, formula, unit, domain, source_tables, synonyms"
                " FROM metric WHERE revision = ? ORDER BY seq",
                (revision,),
            )
        ]
        levels: dict[str, dict[str, LevelDef]] = {}
        for row in db.execute(
            "SELECT dimension_code, level_key, group_by, display, table_name"
            " FROM dimension_level WHERE revision = ? ORDER BY dimension_code, seq",
            (revision,),
        ):
            levels.setdefault(row["dimension_code"], {})[row["level_key"]] = LevelDef(
                group_by=row["group_by"], display=row["display"], table=row["table_name"]
            )
        dimensions = [
            DimensionDef(
                code=row["code"],
                name=row["name"],
                default_level=row["default_level"],
                value_kind=row["value_kind"],  # type: ignore[arg-type]
                synonyms=_load_list(row["synonyms"], "dimension.synonyms"),
                levels=levels.get(row["code"], {}),
            )
            for row in db.execute(
                "SELECT code, name, default_level, value_kind, synonyms"
                " FROM dimension WHERE revision = ? ORDER BY seq",
                (revision,),
            )
        ]
        code_map: dict[str, dict[str, str]] = {}
        for row in db.execute(
            # 组顺序用 rowid（发布时的插入序）恢复：code_map 的组顺序是
            # 目录行为契约的一部分（catalog_content_hash 含遍历顺序），
            # 按维度代码排序会在发布非字母序组顺序时触发 CONTENT_MISMATCH。
            # 同一 revision 的行在同一次写入中插入，rowid 单调递增，
            # 相对顺序即原始顺序（即使别的 revision 被清理也不受影响）。
            "SELECT dimension_code, display, stored FROM dimension_value WHERE revision = ? ORDER BY rowid",
            (revision,),
        ):
            code_map.setdefault(row["dimension_code"], {})[row["display"]] = row["stored"]
        relations = [
            RelationDef(
                left_table=row["left_table"],
                left_column=row["left_column"],
                right_table=row["right_table"],
                right_column=row["right_column"],
                join_type=row["join_type"],  # type: ignore[arg-type]
                cardinality=row["cardinality"],  # type: ignore[arg-type]
            )
            for row in db.execute(
                "SELECT left_table, left_column, right_table, right_column, join_type, cardinality"
                " FROM relation WHERE revision = ? ORDER BY seq",
                (revision,),
            )
        ]
        report_dimensions: dict[str, dict[str, LevelDef]] = {}
        for row in db.execute(
            "SELECT metric_code, dimension_code, group_by, display FROM report_dimension"
            " WHERE revision = ? ORDER BY metric_code, seq",
            (revision,),
        ):
            report_dimensions.setdefault(row["metric_code"], {})[row["dimension_code"]] = LevelDef(
                group_by=row["group_by"], display=row["display"]
            )
        report_partitions: dict[str, dict[str, str]] = {}
        for row in db.execute(
            "SELECT metric_code, month, table_name FROM report_partition"
            " WHERE revision = ? ORDER BY metric_code, seq",
            (revision,),
        ):
            report_partitions.setdefault(row["metric_code"], {})[row["month"]] = row["table_name"]
        reports = [
            ReportDef(
                metric_code=row["metric_code"],
                value_column=row["value_column"],
                month_column=row["month_column"],
                dimensions=report_dimensions.get(row["metric_code"], {}),
                partitions=report_partitions.get(row["metric_code"], {}),
            )
            for row in db.execute(
                "SELECT metric_code, value_column, month_column FROM report WHERE revision = ? ORDER BY seq",
                (revision,),
            )
        ]
        has_snapshot_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'exploration_snapshot'"
        ).fetchone()
        row = (
            db.execute("SELECT document FROM exploration_snapshot WHERE revision = ?", (revision,)).fetchone()
            if has_snapshot_table
            else None
        )
        return SemanticCatalog.build(
            exploration=ExplorationCatalog.model_validate_json(row[0]) if row else None,
            metrics=metrics,
            dimensions=dimensions,
            relations=relations,
            code_map=code_map,
            reports=reports,
        )

    # -- 只读元信息 --------------------------------------------------------
    def revisions(self) -> tuple[str, ...]:
        """已发布的 revision，按写入顺序。"""
        self.initialize()
        with closing(self._connect()) as db:
            return tuple(
                row[0]
                for row in db.execute(
                    "SELECT revision FROM semantic_revision"
                    " WHERE rowid IN (SELECT MAX(rowid) FROM semantic_revision GROUP BY revision)"
                    " ORDER BY rowid"
                )
            )

    def describe(self, revision: str) -> dict[str, object]:
        """一个 revision 的元信息（内容哈希、结构版本、来源、备注）。"""
        revision = _required(revision, "revision")
        self.initialize()
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT content_hash, schema_version, source, note FROM semantic_revision WHERE revision = ?",
                (revision,),
            ).fetchone()
        if row is None:
            _fail("REVISION_NOT_FOUND", f"目录库里没有 revision：{revision}。")
        return {
            "revision": revision,
            "content_hash": row[0],
            "schema_version": row[1],
            "source": row[2],
            "note": row[3],
        }
