"""一次性把旧版平台 SQLite 库数据导入平台 PostgreSQL（ADR-0057 S-1.4）。

用法::

    uv run python -m scripts.import_legacy_sqlite \
        --control build/control.sqlite --catalog build/catalog.sqlite \
        --app build/app.sqlite --session build/session.sqlite \
        --namespace legacy-import --url postgresql://postgres:postgres@127.0.0.1:5435/wenshu

设计契约：
* **只读旧库**：以 ``mode=ro`` 打开 SQLite 文件，绝不创建、改写或迁移旧文件；
* **不迁自研账本**：旧 ``meta`` / ``schema_migration`` / ``component_migration`` 表一律跳过，
  平台 DDL 版本只认 ``public.alembic_version``（导入前只读校验版本一致，否则拒绝）；
* **单事务原子性**：四个来源库的所有表在同一个 PG 事务里提交——任何一行违反约束或损坏
  都会整体回滚，不会留下半份导入数据；
* **幂等重跑**：目标表冲突 ``ON CONFLICT DO NOTHING``，同一命名空间重复执行不会翻倍或报错；
* **保留引用**：自增主键（如 ``run_id``/``job_id``/``seq``）显式写入以保住子表外键引用，
  导入后统一把 Identity 序列重置到 ``MAX(pk)+1``；
* **命名空间**：``catalog`` 与 ``runtime`` 的导入行写入 ``--namespace`` 指定的逻辑命名空间
  （默认 ``default``），调用方启动应用时用同一命名空间即可读到导入的目录与运行记录。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine

from app.platform_db import tables as pt
from app.platform_db.engine import (
    PlatformDatabaseUnavailableError,
    PlatformSchemaNotReadyError,
    check_platform_schema_ready,
    open_platform_engine,
)
from app.platform_db.namespace import DEFAULT_NAMESPACE


class LegacyImportError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


def _fail(code: str, message: str) -> NoReturn:
    raise LegacyImportError(code, message)


@dataclass(frozen=True)
class _TableSpec:
    table: sa.Table
    source: str  # control / catalog / app / session
    columns: tuple[str, ...]
    bool_columns: tuple[str, ...] = ()
    defaults: tuple[tuple[str, Any], ...] = ()
    order_by_rowid: bool = False
    sequence_column: str = ""


@dataclass
class LegacyImportReport:
    inserted: dict[str, int] = field(default_factory=dict)

    @property
    def total_inserted(self) -> int:
        return sum(self.inserted.values())


# 顺序即插入顺序：被引用的父表必须排在子表之前。
_SPECS: tuple[_TableSpec, ...] = (
    _TableSpec(
        pt.workspace,
        "control",
        ("workspace_id", "name", "enabled", "created_at"),
        bool_columns=("enabled",),
        defaults=(("enabled", True),),
    ),
    _TableSpec(
        pt.workspace_member,
        "control",
        ("workspace_id", "subject_id", "role", "enabled", "created_at"),
        bool_columns=("enabled",),
        defaults=(("enabled", True),),
    ),
    _TableSpec(
        pt.domain,
        "control",
        (
            "domain_id",
            "workspace_id",
            "name",
            "domain_code",
            "catalog_db",
            "app_db",
            "session_db",
            "source_id",
            "principal_set",
            "cassettes_json",
            "enabled",
            "created_at",
        ),
        bool_columns=("enabled",),
        defaults=(("workspace_id", "default"), ("cassettes_json", "[]"), ("enabled", True)),
    ),
    _TableSpec(
        pt.storage_layout,
        "control",
        (
            "domain_id",
            "catalog_store",
            "application_store",
            "session_store",
            "business_store",
            "layout_version",
            "updated_at",
        ),
        defaults=(("layout_version", 1),),
    ),
    _TableSpec(
        pt.datasource_connection,
        "control",
        (
            "source_id",
            "domain_id",
            "kind",
            "dsn",
            "default_schema",
            "allowed_schemas_json",
            "allowed_tables_json",
            "created_at",
            "updated_at",
        ),
        defaults=(("allowed_schemas_json", "[]"), ("allowed_tables_json", "[]")),
    ),
    _TableSpec(
        pt.scan_job,
        "control",
        (
            "job_id",
            "source_id",
            "status",
            "started_at",
            "finished_at",
            "fingerprint",
            "structure_json",
            "error_code",
            "error_message",
            "applied_at",
        ),
        defaults=(
            ("finished_at", ""),
            ("fingerprint", ""),
            ("structure_json", "{}"),
            ("error_code", ""),
            ("error_message", ""),
            ("applied_at", ""),
        ),
        sequence_column="job_id",
    ),
    _TableSpec(
        pt.scan_diff,
        "control",
        ("job_id", "seq", "kind", "schema_name", "table_name", "column_name", "detail"),
        defaults=(("schema_name", ""), ("table_name", ""), ("column_name", ""), ("detail", "")),
    ),
    _TableSpec(
        pt.control_audit_log,
        "control",
        (
            "seq",
            "occurred_at",
            "actor_subject_id",
            "action",
            "workspace_id",
            "target_type",
            "target_id",
            "detail_json",
        ),
        defaults=(("workspace_id", ""), ("detail_json", "{}")),
        sequence_column="seq",
    ),
    # --- catalog: 物理目录与数据源 ------------------------------------------
    _TableSpec(
        pt.data_source,
        "catalog",
        ("source_id", "name", "kind", "dialect", "default_schema", "readonly", "namespace"),
        bool_columns=("readonly",),
        defaults=(("default_schema", ""), ("readonly", True)),
    ),
    _TableSpec(
        pt.physical_table,
        "catalog",
        ("source_id", "schema_name", "table_name", "namespace"),
    ),
    _TableSpec(
        pt.physical_column,
        "catalog",
        (
            "source_id",
            "schema_name",
            "table_name",
            "column_name",
            "ordinal",
            "data_type",
            "nullable",
            "namespace",
        ),
        bool_columns=("nullable",),
        defaults=(("data_type", ""), ("nullable", True)),
    ),
    _TableSpec(
        pt.physical_key,
        "catalog",
        ("source_id", "schema_name", "table_name", "key_name", "kind", "columns", "namespace"),
    ),
    _TableSpec(
        pt.relation_evidence,
        "catalog",
        (
            "source_id",
            "left_schema",
            "left_table",
            "left_column",
            "right_schema",
            "right_table",
            "right_column",
            "right_unique",
            "scanned_rows",
            "note",
            "namespace",
        ),
        bool_columns=("right_unique",),
        defaults=(
            ("left_schema", ""),
            ("right_schema", ""),
            ("scanned_rows", 0),
            ("note", ""),
        ),
    ),
    # --- catalog: 语义快照（父表 semantic_revision 在前） --------------------
    _TableSpec(
        pt.semantic_revision,
        "catalog",
        ("revision", "content_hash", "schema_version", "source", "note", "namespace"),
        defaults=(("source", ""), ("note", "")),
        order_by_rowid=True,
    ),
    _TableSpec(
        pt.exploration_snapshot,
        "catalog",
        ("revision", "document", "namespace"),
    ),
    _TableSpec(
        pt.metric,
        "catalog",
        (
            "revision",
            "code",
            "seq",
            "name",
            "formula",
            "unit",
            "domain",
            "source_tables",
            "synonyms",
            "namespace",
        ),
        defaults=(
            ("unit", ""),
            ("domain", ""),
            ("source_tables", "[]"),
            ("synonyms", "[]"),
        ),
    ),
    _TableSpec(
        pt.dimension,
        "catalog",
        (
            "revision",
            "code",
            "seq",
            "name",
            "default_level",
            "value_kind",
            "synonyms",
            "namespace",
        ),
        defaults=(("default_level", ""), ("value_kind", "coded"), ("synonyms", "[]")),
    ),
    _TableSpec(
        pt.dimension_level,
        "catalog",
        (
            "revision",
            "dimension_code",
            "level_key",
            "seq",
            "group_by",
            "display",
            "table_name",
            "namespace",
        ),
        defaults=(("display", ""), ("table_name", "")),
    ),
    _TableSpec(
        pt.dimension_value,
        "catalog",
        ("revision", "dimension_code", "display", "stored", "seq", "namespace"),
        order_by_rowid=True,
    ),
    _TableSpec(
        pt.relation,
        "catalog",
        (
            "revision",
            "seq",
            "left_table",
            "left_column",
            "right_table",
            "right_column",
            "join_type",
            "cardinality",
            "namespace",
        ),
        defaults=(("join_type", "INNER"), ("cardinality", "unknown")),
    ),
    _TableSpec(
        pt.report,
        "catalog",
        ("revision", "metric_code", "seq", "value_column", "month_column", "namespace"),
        defaults=(("month_column", "stat_month"),),
    ),
    _TableSpec(
        pt.report_dimension,
        "catalog",
        (
            "revision",
            "metric_code",
            "dimension_code",
            "seq",
            "group_by",
            "display",
            "namespace",
        ),
        defaults=(("display", ""),),
    ),
    _TableSpec(
        pt.report_partition,
        "catalog",
        ("revision", "metric_code", "month", "seq", "table_name", "namespace"),
    ),
    # --- catalog: 治理（草稿 → 校验 → 发布 → 回滚/状态） --------------------
    _TableSpec(
        pt.semantic_draft,
        "catalog",
        ("draft_id", "document", "content_hash", "note", "namespace"),
        defaults=(("note", ""),),
    ),
    _TableSpec(
        pt.semantic_validation_run,
        "catalog",
        ("run_id", "draft_id", "content_hash", "ok", "issues", "namespace"),
        bool_columns=("ok",),
        defaults=(("issues", "[]"),),
        sequence_column="run_id",
    ),
    _TableSpec(
        pt.semantic_publication,
        "catalog",
        ("seq", "revision", "draft_id", "run_id", "note", "namespace"),
        defaults=(("note", ""),),
        sequence_column="seq",
    ),
    _TableSpec(
        pt.semantic_rollback,
        "catalog",
        ("seq", "from_revision", "to_revision", "reason", "namespace"),
        defaults=(("reason", ""),),
        sequence_column="seq",
    ),
    _TableSpec(
        pt.semantic_state,
        "catalog",
        ("key", "value", "namespace"),
    ),
    # --- runtime：聊天与审计（父表在前） -------------------------------------
    _TableSpec(
        pt.chat_thread,
        "app",
        ("thread_id", "owner_key", "title", "created_at", "updated_at", "namespace"),
    ),
    _TableSpec(
        pt.chat_message,
        "app",
        (
            "message_id",
            "thread_id",
            "seq",
            "role",
            "kind",
            "content",
            "session_id",
            "run_id",
            "created_at",
        ),
        defaults=(("session_id", ""), ("run_id", 0)),
        sequence_column="message_id",
    ),
    _TableSpec(
        pt.query_run,
        "app",
        (
            "run_id",
            "session_id",
            "owner_key",
            "catalog_revision",
            "scope_digest",
            "route",
            "status",
            "validation_codes",
            "sql_digest",
            "row_count",
            "truncated",
            "elapsed_ms",
            "note",
            "namespace",
        ),
        bool_columns=("truncated",),
        defaults=(
            ("validation_codes", "[]"),
            ("sql_digest", ""),
            ("row_count", 0),
            ("truncated", False),
            ("elapsed_ms", 0),
            ("note", ""),
        ),
        sequence_column="run_id",
    ),
    _TableSpec(
        pt.audit_event,
        "app",
        ("seq", "run_id", "kind", "detail"),
        defaults=(("detail", ""),),
        sequence_column="seq",
    ),
    _TableSpec(
        pt.clarification_sessions,
        "session",
        ("owner_key", "session_id", "version", "payload", "namespace"),
    ),
)


def _table_names(db: sqlite3.Connection) -> set[str]:
    return {
        str(row[0]) for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }


def _read_spec_rows(
    spec: _TableSpec,
    db: sqlite3.Connection,
    namespace: str,
) -> list[dict[str, Any]]:
    names = _table_names(db)
    legacy_name = spec.table.name
    if legacy_name not in names:
        return []
    has_rowid = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? AND sql NOT LIKE '%WITHOUT ROWID%'",
        (legacy_name,),
    ).fetchone()
    order = " ORDER BY rowid" if (spec.order_by_rowid and has_rowid) else ""
    db.row_factory = sqlite3.Row
    rows = db.execute(f'SELECT * FROM "{legacy_name}"{order}').fetchall()
    defaults = dict(spec.defaults)
    result: list[dict[str, Any]] = []
    for row in rows:
        row_keys = set(row.keys())
        item: dict[str, Any] = {}
        for col in spec.columns:
            if col == "namespace":
                item[col] = namespace
            elif col in row_keys:
                value = row[col]
                item[col] = bool(value) if col in spec.bool_columns and value is not None else value
            elif col in defaults:
                item[col] = defaults[col]
            else:
                _fail("IMPORT_INVALID", f"旧表 {legacy_name} 缺少列 {col} 且无默认值。")
        result.append(item)
    return result


def _insert_idempotent(conn: sa.Connection, spec: _TableSpec, rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    t = spec.table
    scope_col = t.c.namespace if "namespace" in t.c else None
    before = int(
        conn.execute(
            sa.select(sa.func.count()).select_from(t).where(scope_col == rows[0]["namespace"])
            if scope_col is not None
            else sa.select(sa.func.count()).select_from(t)
        ).scalar_one()
    )
    conn.execute(pg_insert(t).values(rows).on_conflict_do_nothing())
    after = int(
        conn.execute(
            sa.select(sa.func.count()).select_from(t).where(scope_col == rows[0]["namespace"])
            if scope_col is not None
            else sa.select(sa.func.count()).select_from(t)
        ).scalar_one()
    )
    return after - before


def import_legacy_sqlite(
    *,
    control_db: Path | str | None = None,
    catalog_db: Path | str | None = None,
    app_db: Path | str | None = None,
    session_db: Path | str | None = None,
    target: Engine | str | None = None,
    namespace: str = DEFAULT_NAMESPACE,
) -> LegacyImportReport:
    """把给定旧 SQLite 平台文件导入平台 PG；未提供的文件跳过对应来源表。"""
    if not namespace.strip():
        _fail("INPUT_INVALID", "namespace 不能为空。")
    sources: dict[str, Path | str | None] = {
        "control": control_db,
        "catalog": catalog_db,
        "app": app_db,
        "session": session_db,
    }
    opened: dict[str, sqlite3.Connection] = {}
    try:
        for label, raw in sources.items():
            if raw is None:
                continue
            p = Path(raw)
            if not p.is_file():
                _fail("INPUT_INVALID", f"旧 SQLite 文件不存在：{label}。")
            try:
                opened[label] = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
            except sqlite3.Error:
                _fail("IMPORT_INVALID", f"旧 SQLite 文件无法只读打开：{label}。")

        # 先在内存读完所有行（旧库损坏在开启 PG 事务前就失败）。
        prepared: dict[_TableSpec, list[dict[str, Any]]] = {}
        for spec in _SPECS:
            conn = opened.get(spec.source)
            if conn is None:
                continue
            try:
                rows = _read_spec_rows(spec, conn, namespace)
            except sqlite3.Error:
                _fail("IMPORT_INVALID", f"读取旧表 {spec.table.name} 失败。")
            if rows:
                prepared[spec] = rows
    finally:
        for conn in opened.values():
            conn.close()

    try:
        engine, owns_engine = open_platform_engine(target)
    except ValueError as exc:
        raise LegacyImportError("INPUT_INVALID", str(exc)) from exc
    report = LegacyImportReport()
    try:
        try:
            check_platform_schema_ready(engine)
        except PlatformDatabaseUnavailableError as exc:
            raise LegacyImportError("CONTROL_STORAGE_ERROR", "平台 PG 不可达。") from exc
        except PlatformSchemaNotReadyError as exc:
            raise LegacyImportError("SCHEMA_VERSION_UNSUPPORTED", str(exc)) from exc

        with engine.begin() as conn:
            for spec in _SPECS:
                rows = prepared.get(spec)
                if not rows:
                    continue
                # 子表的父行已在循环前段写入：只挂到目标命名空间下真实存在的父行上。
                if spec.table is pt.chat_message:
                    allowed = set(
                        conn.execute(
                            sa.select(pt.chat_thread.c.thread_id).where(
                                pt.chat_thread.c.namespace == namespace
                            )
                        ).scalars()
                    )
                    rows = [r for r in rows if r["thread_id"] in allowed]
                elif spec.table is pt.audit_event:
                    allowed = set(
                        conn.execute(
                            sa.select(pt.query_run.c.run_id).where(pt.query_run.c.namespace == namespace)
                        ).scalars()
                    )
                    rows = [r for r in rows if r["run_id"] in allowed]
                if not rows:
                    continue
                try:
                    count = _insert_idempotent(conn, spec, rows)
                except sa.exc.SQLAlchemyError:
                    _fail("IMPORT_REJECTED", f"表 {spec.table.name} 导入违反约束，已整体回滚。")
                report.inserted[spec.table.name] = count

            # 重置显式写入过值的 Identity 序列，避免后续自增主键冲突。
            for spec in _SPECS:
                if not spec.sequence_column or spec not in prepared:
                    continue
                t = spec.table
                col = spec.sequence_column
                seq_name = conn.execute(
                    sa.text("SELECT pg_get_serial_sequence(:tbl, :col)"),
                    {"tbl": f"{t.schema}.{t.name}", "col": col},
                ).scalar_one()
                if seq_name:
                    conn.execute(
                        sa.text(
                            f'SELECT setval(:seq, COALESCE((SELECT MAX("{col}") FROM {t.schema}.{t.name}), 0) + 1, false)'
                        ),
                        {"seq": seq_name},
                    )
    except LegacyImportError:
        raise
    except sa.exc.SQLAlchemyError as exc:
        raise LegacyImportError("IMPORT_REJECTED", "导入事务失败，已整体回滚。") from exc
    finally:
        if owns_engine:
            engine.dispose()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--control", type=Path, default=None, help="旧 control SQLite 文件")
    parser.add_argument("--catalog", type=Path, default=None, help="旧 catalog SQLite 文件")
    parser.add_argument("--app", type=Path, default=None, help="旧 app SQLite 文件")
    parser.add_argument("--session", type=Path, default=None, help="旧 session SQLite 文件")
    parser.add_argument("--url", default=None, help="目标平台 PostgreSQL URL（默认读 WENSHU_DATABASE_URL）")
    parser.add_argument("--namespace", default=DEFAULT_NAMESPACE, help="导入目标逻辑命名空间")
    args = parser.parse_args(argv)
    if not any((args.control, args.catalog, args.app, args.session)):
        parser.error("至少指定一个旧 SQLite 来源文件（--control/--catalog/--app/--session）。")
    try:
        report = import_legacy_sqlite(
            control_db=args.control,
            catalog_db=args.catalog,
            app_db=args.app,
            session_db=args.session,
            target=args.url,
            namespace=args.namespace,
        )
    except LegacyImportError as exc:
        print(f"旧 SQLite 导入失败：{exc}", file=sys.stderr)
        return 1
    print(f"导入完成（namespace={args.namespace}，新增 {report.total_inserted} 行）：{report.inserted}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
