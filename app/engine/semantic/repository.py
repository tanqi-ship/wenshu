"""语义资产的 PostgreSQL 存储（平台库 ``catalog`` schema）：按 revision 整份写入、整份读回。

M6 批次 1 的核心边界不变——**换个来源拿到同一份语义目录**，L1–L5 完全不感知存储：
编译器与校验器仍然只接收内存里的不可变 :class:`SemanticCatalog`，本模块不导入
编译、校验或执行层（ADR-0020 第 6 条）。这里没有查询接口，只有"整份写入 + 整份读回"。

外键刻意**不用** ``ON DELETE CASCADE``：被引用的指标/维度删不掉，才能从存储层
杜绝"半份 revision"。回滚本身不删数据——它只是切换读哪个 revision。

四条边界，每条都有对应的失效方式：

* **revision 不可变。** 同一命名空间下同一 revision 只允许同一份内容。要改语义就发新
  revision，回滚靠切换；同 revision 不同内容一律拒绝。
* **写入是原子的。** 一次 publish 在单个事务里完成（治理发布也可把本仓储写入与
  发布记录、版本指针放进同一个外部事务）。中途失败绝不留下半份 revision。
* **顺序是契约。** ``metrics`` / ``synonyms`` / ``code_map`` / ``relations`` 的遍历顺序
  决定同名别名命中哪一条；子表带 ``seq`` 列读回 ``ORDER BY seq``，``code_map`` 组顺序
  由 ``row_order`` 自增列恢复插入顺序（替代 SQLite ``rowid``）。
* **重复登记在库里会被拒绝。** 主键含 ``(namespace, revision, code)``，绕过
  ``SemanticCatalog.build`` 的重复 code 会被外键/主键拒绝并转成 ``ASSET_REJECTED``。

``content_hash`` 覆盖全部语义资产**含顺序**，与 ``clarify/session/service.py`` 里基于
``business_context`` 的摘要分开：后者用于会话重启判定，前者用于发布、回滚与审计完整性核对。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from hashlib import sha256
from typing import NoReturn

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.dimension import DimensionDef, LevelDef
from app.engine.semantic.exploration import ExplorationCatalog
from app.engine.semantic.models import MetricDef, RelationDef
from app.engine.semantic.report import ReportDef
from app.platform_db import tables as pt
from app.platform_db.engine import (
    PlatformDatabaseUnavailableError,
    PlatformSchemaNotReadyError,
    check_platform_schema_ready,
    open_platform_engine,
)
from app.platform_db.namespace import DEFAULT_NAMESPACE

#: 表结构版本。写入时落在每一行 revision 上，加载时不匹配就拒绝——
#: 而不是拿旧结构猜一个新语义。
SCHEMA_VERSION = 1

_REVISION_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_JOIN_TYPES = frozenset({"INNER", "LEFT", "RIGHT"})
_CARDINALITIES = frozenset({"unknown", "one_to_one", "many_to_one", "one_to_many", "many_to_many"})


class RepositoryError(Exception):
    """目录存储操作失败。``code`` 稳定，可直接用于脚本退出码与审计。"""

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


class PgSemanticRepository:
    """平台 PG ``catalog`` schema 的语义快照仓储，按 ``namespace`` 隔离逻辑目录库。"""

    def __init__(
        self,
        target: Engine | str | None = None,
        *,
        namespace: str = DEFAULT_NAMESPACE,
    ) -> None:
        try:
            self._engine, self._owns_engine = open_platform_engine(target)
        except ValueError as exc:
            _fail("INPUT_INVALID", str(exc))
        if not namespace.strip():
            _fail("INPUT_INVALID", "namespace 不能为空。")
        self.namespace = namespace
        self.database_url = self._engine.url.render_as_string(hide_password=True)

    @property
    def engine(self) -> Engine:
        return self._engine

    def close(self) -> None:
        if self._owns_engine:
            self._engine.dispose()

    def initialize(self) -> None:
        """只读校验 Alembic 版本；绝不建表或写元数据。"""
        try:
            check_platform_schema_ready(self._engine)
        except PlatformDatabaseUnavailableError:
            _fail("MIGRATION_STORAGE_ERROR", "平台库连接或只读检查失败。")
        except PlatformSchemaNotReadyError as exc:
            _fail("SCHEMA_VERSION_UNSUPPORTED", str(exc))

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sa.Connection]:
        try:
            if write:
                with self._engine.begin() as conn:
                    yield conn
            else:
                with self._engine.connect() as conn:
                    yield conn
        except RepositoryError:
            raise
        except sa.exc.IntegrityError:
            _fail("ASSET_REJECTED", "语义资产不合法（主键重复、引用了未登记的实体或违反存储约束）。")
        except sa.exc.SQLAlchemyError:
            _fail("MIGRATION_STORAGE_ERROR", "目录存储读写失败。")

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

        同一 revision + 同一内容重复调用是 no-op；同一 revision + 不同内容拒绝。
        """
        digest = self._validate_publish_payload(revision, catalog)
        revision = _required(revision, "revision")
        self.initialize()
        with self._connection(write=True) as conn:
            self._publish_in(conn, revision, catalog, digest, source, note)
        return digest

    @staticmethod
    def _validate_publish_payload(revision: str, catalog: SemanticCatalog) -> str:
        revision = _required(revision, "revision")
        if _REVISION_PATTERN.fullmatch(revision) is None:
            _fail("REVISION_INVALID", "revision 只允许字母、数字与 . _ -，长度 1–64。")
        if not isinstance(catalog, SemanticCatalog):
            _fail("ASSET_INVALID", "catalog 必须是 SemanticCatalog。")
        if not catalog:
            _fail("REVISION_EMPTY", "空目录不是一个可发布的语义版本。")
        return catalog_content_hash(catalog)

    def _publish_in(
        self,
        conn: sa.Connection,
        revision: str,
        catalog: SemanticCatalog,
        digest: str,
        source: str,
        note: str,
    ) -> str:
        """在调用方事务里写入新 revision（或核对已有同哈希 revision）。"""
        existing = conn.execute(
            sa.select(pt.semantic_revision.c.content_hash).where(
                (pt.semantic_revision.c.namespace == self.namespace)
                & (pt.semantic_revision.c.revision == revision)
            )
        ).scalar_one_or_none()
        if existing is not None:
            if existing == digest:
                return digest
            _fail(
                "REVISION_IMMUTABLE",
                f"revision {revision} 已发布且内容不同；语义版本不可覆盖，请发新 revision。",
            )
        self._write(conn, revision, catalog, digest, source, note)
        return digest

    def _write(
        self,
        conn: sa.Connection,
        revision: str,
        catalog: SemanticCatalog,
        digest: str,
        source: str,
        note: str,
    ) -> None:
        ns = self.namespace
        conn.execute(
            pt.semantic_revision.insert().values(
                namespace=ns,
                revision=revision,
                content_hash=digest,
                schema_version=SCHEMA_VERSION,
                source=_text(source, "source"),
                note=_text(note, "note"),
            )
        )
        if catalog.exploration is not None:
            conn.execute(
                pt.exploration_snapshot.insert().values(
                    namespace=ns,
                    revision=revision,
                    document=catalog.exploration.model_dump_json(),
                )
            )
        metric_rows = []
        for seq, metric in enumerate(catalog.metrics.values()):
            metric_rows.append(
                {
                    "namespace": ns,
                    "revision": revision,
                    "code": _required(metric.code, "metric.code"),
                    "seq": seq,
                    "name": _required(metric.name, "metric.name"),
                    "formula": _required(metric.formula, "metric.formula"),
                    "unit": _text(metric.unit, "metric.unit"),
                    "domain": _text(metric.domain, "metric.domain"),
                    "source_tables": _dump_list(_terms(metric.source_tables, "metric.source_tables")),
                    "synonyms": _dump_list(_terms(metric.synonyms, "metric.synonyms")),
                }
            )
        if metric_rows:
            conn.execute(pt.metric.insert(), metric_rows)

        dimension_rows = []
        level_rows = []
        for seq, dimension in enumerate(catalog.dimensions.values()):
            code = _required(dimension.code, "dimension.code")
            dimension_rows.append(
                {
                    "namespace": ns,
                    "revision": revision,
                    "code": code,
                    "seq": seq,
                    "name": _required(dimension.name, "dimension.name"),
                    "default_level": _text(dimension.default_level, "dimension.default_level"),
                    "value_kind": _required(dimension.value_kind, "dimension.value_kind"),
                    "synonyms": _dump_list(_terms(dimension.synonyms, "dimension.synonyms")),
                }
            )
            for level_seq, (key, level) in enumerate(dimension.levels.items()):
                level_rows.append(
                    {
                        "namespace": ns,
                        "revision": revision,
                        "dimension_code": code,
                        "level_key": _required(key, "dimension.levels key"),
                        "seq": level_seq,
                        "group_by": _required(level.group_by, "level.group_by"),
                        "display": _text(level.display, "level.display"),
                        "table_name": _text(level.table, "level.table"),
                    }
                )
        if dimension_rows:
            conn.execute(pt.dimension.insert(), dimension_rows)
        if level_rows:
            conn.execute(pt.dimension_level.insert(), level_rows)

        value_rows = []
        for dimension_code, mapping in catalog.code_map.items():
            if not isinstance(mapping, Mapping):
                _fail("ASSET_INVALID", f"code_map[{dimension_code}] 必须是映射。")
            code = _required(dimension_code, "code_map key")
            for seq, (display, stored) in enumerate(mapping.items()):
                value_rows.append(
                    {
                        "namespace": ns,
                        "revision": revision,
                        "dimension_code": code,
                        "display": _required(display, "码值显示名"),
                        "stored": _required(stored, "码值存储值"),
                        "seq": seq,
                    }
                )
        if value_rows:
            conn.execute(pt.dimension_value.insert(), value_rows)

        relation_rows = []
        for seq, relation in enumerate(catalog.relations):
            if relation.join_type not in _JOIN_TYPES:
                _fail("ASSET_INVALID", f"非法 join_type：{relation.join_type!r}。")
            if relation.cardinality not in _CARDINALITIES:
                _fail("ASSET_INVALID", f"非法 cardinality：{relation.cardinality!r}。")
            relation_rows.append(
                {
                    "namespace": ns,
                    "revision": revision,
                    "seq": seq,
                    "left_table": _required(relation.left_table, "relation.left_table"),
                    "left_column": _required(relation.left_column, "relation.left_column"),
                    "right_table": _required(relation.right_table, "relation.right_table"),
                    "right_column": _required(relation.right_column, "relation.right_column"),
                    "join_type": relation.join_type,
                    "cardinality": relation.cardinality,
                }
            )
        if relation_rows:
            conn.execute(pt.relation.insert(), relation_rows)

        report_rows = []
        report_dim_rows = []
        report_part_rows = []
        for seq, report in enumerate(catalog.reports.values()):
            metric_code = _required(report.metric_code, "report.metric_code")
            report_rows.append(
                {
                    "namespace": ns,
                    "revision": revision,
                    "metric_code": metric_code,
                    "seq": seq,
                    "value_column": _required(report.value_column, "report.value_column"),
                    "month_column": _required(report.month_column, "report.month_column"),
                }
            )
            for dimension_seq, (dimension_code, level) in enumerate(report.dimensions.items()):
                report_dim_rows.append(
                    {
                        "namespace": ns,
                        "revision": revision,
                        "metric_code": metric_code,
                        "dimension_code": _required(dimension_code, "report.dimensions key"),
                        "seq": dimension_seq,
                        "group_by": _required(level.group_by, "report level.group_by"),
                        "display": _text(level.display, "report level.display"),
                    }
                )
            for partition_seq, (month, table) in enumerate(report.partitions.items()):
                report_part_rows.append(
                    {
                        "namespace": ns,
                        "revision": revision,
                        "metric_code": metric_code,
                        "month": _required(month, "report.month"),
                        "seq": partition_seq,
                        "table_name": _required(table, "report.table"),
                    }
                )
        if report_rows:
            conn.execute(pt.report.insert(), report_rows)
        if report_dim_rows:
            conn.execute(pt.report_dimension.insert(), report_dim_rows)
        if report_part_rows:
            conn.execute(pt.report_partition.insert(), report_part_rows)

    # -- 读取 --------------------------------------------------------------
    def load(self, revision: str) -> SemanticCatalog:
        """重建该 revision 的 :class:`SemanticCatalog` 并核对内容哈希。"""
        revision = _required(revision, "revision")
        self.initialize()
        with self._connection() as conn:
            return self._load_in(conn, revision)

    def _load_in(self, conn: sa.Connection, revision: str) -> SemanticCatalog:
        header = (
            conn.execute(
                sa.select(
                    pt.semantic_revision.c.content_hash,
                    pt.semantic_revision.c.schema_version,
                ).where(
                    (pt.semantic_revision.c.namespace == self.namespace)
                    & (pt.semantic_revision.c.revision == revision)
                )
            )
            .mappings()
            .first()
        )
        if header is None:
            _fail("REVISION_NOT_FOUND", f"目录库里没有 revision：{revision}。")
        if header["schema_version"] != SCHEMA_VERSION:
            _fail(
                "SCHEMA_VERSION_UNSUPPORTED",
                f"revision {revision} 的结构版本是 {header['schema_version']}，当前只支持 {SCHEMA_VERSION}。",
            )
        catalog = self._read(conn, revision)
        if catalog_content_hash(catalog) != header["content_hash"]:
            _fail("CONTENT_MISMATCH", f"revision {revision} 读回的内容与发布时不一致，目录库已损坏。")
        return catalog

    def _read(self, conn: sa.Connection, revision: str) -> SemanticCatalog:
        ns = self.namespace

        def rows(table: sa.Table, cols: list[sa.Column], order_by: list) -> list[sa.engine.RowMapping]:
            return (
                conn.execute(
                    sa.select(*cols)
                    .select_from(table)
                    .where((table.c.namespace == ns) & (table.c.revision == revision))
                    .order_by(*order_by)
                )
                .mappings()
                .all()
            )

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
            for row in rows(
                pt.metric,
                [
                    pt.metric.c.code,
                    pt.metric.c.name,
                    pt.metric.c.formula,
                    pt.metric.c.unit,
                    pt.metric.c.domain,
                    pt.metric.c.source_tables,
                    pt.metric.c.synonyms,
                ],
                [pt.metric.c.seq],
            )
        ]
        levels: dict[str, dict[str, LevelDef]] = {}
        for row in rows(
            pt.dimension_level,
            [
                pt.dimension_level.c.dimension_code,
                pt.dimension_level.c.level_key,
                pt.dimension_level.c.group_by,
                pt.dimension_level.c.display,
                pt.dimension_level.c.table_name,
            ],
            [pt.dimension_level.c.dimension_code, pt.dimension_level.c.seq],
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
            for row in rows(
                pt.dimension,
                [
                    pt.dimension.c.code,
                    pt.dimension.c.name,
                    pt.dimension.c.default_level,
                    pt.dimension.c.value_kind,
                    pt.dimension.c.synonyms,
                ],
                [pt.dimension.c.seq],
            )
        ]
        code_map: dict[str, dict[str, str]] = {}
        for row in rows(
            pt.dimension_value,
            [
                pt.dimension_value.c.dimension_code,
                pt.dimension_value.c.display,
                pt.dimension_value.c.stored,
            ],
            [pt.dimension_value.c.row_order],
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
            for row in rows(
                pt.relation,
                [
                    pt.relation.c.left_table,
                    pt.relation.c.left_column,
                    pt.relation.c.right_table,
                    pt.relation.c.right_column,
                    pt.relation.c.join_type,
                    pt.relation.c.cardinality,
                ],
                [pt.relation.c.seq],
            )
        ]
        report_dimensions: dict[str, dict[str, LevelDef]] = {}
        for row in rows(
            pt.report_dimension,
            [
                pt.report_dimension.c.metric_code,
                pt.report_dimension.c.dimension_code,
                pt.report_dimension.c.group_by,
                pt.report_dimension.c.display,
            ],
            [pt.report_dimension.c.metric_code, pt.report_dimension.c.seq],
        ):
            report_dimensions.setdefault(row["metric_code"], {})[row["dimension_code"]] = LevelDef(
                group_by=row["group_by"], display=row["display"]
            )
        report_partitions: dict[str, dict[str, str]] = {}
        for row in rows(
            pt.report_partition,
            [
                pt.report_partition.c.metric_code,
                pt.report_partition.c.month,
                pt.report_partition.c.table_name,
            ],
            [pt.report_partition.c.metric_code, pt.report_partition.c.seq],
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
            for row in rows(
                pt.report,
                [
                    pt.report.c.metric_code,
                    pt.report.c.value_column,
                    pt.report.c.month_column,
                ],
                [pt.report.c.seq],
            )
        ]
        snapshot_row = conn.execute(
            sa.select(pt.exploration_snapshot.c.document).where(
                (pt.exploration_snapshot.c.namespace == ns) & (pt.exploration_snapshot.c.revision == revision)
            )
        ).first()
        return SemanticCatalog.build(
            exploration=ExplorationCatalog.model_validate_json(snapshot_row[0]) if snapshot_row else None,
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
        with self._connection() as conn:
            return tuple(
                conn.execute(
                    sa.select(pt.semantic_revision.c.revision)
                    .where(pt.semantic_revision.c.namespace == self.namespace)
                    .order_by(pt.semantic_revision.c.row_order)
                ).scalars()
            )

    def describe(self, revision: str) -> dict[str, object]:
        """一个 revision 的元信息（内容哈希、结构版本、来源、备注）。"""
        revision = _required(revision, "revision")
        self.initialize()
        with self._connection() as conn:
            row = (
                conn.execute(
                    sa.select(
                        pt.semantic_revision.c.content_hash,
                        pt.semantic_revision.c.schema_version,
                        pt.semantic_revision.c.source,
                        pt.semantic_revision.c.note,
                    ).where(
                        (pt.semantic_revision.c.namespace == self.namespace)
                        & (pt.semantic_revision.c.revision == revision)
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            _fail("REVISION_NOT_FOUND", f"目录库里没有 revision：{revision}。")
        return {
            "revision": revision,
            "content_hash": row["content_hash"],
            "schema_version": row["schema_version"],
            "source": row["source"],
            "note": row["note"],
        }
