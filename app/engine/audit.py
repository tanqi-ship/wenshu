"""查询运行与审计事件存储（ADR-0020 第 4 条；S-1.3 起落平台 PostgreSQL ``runtime`` schema）。

每个查询运行绑定 ``catalog_revision``、当次 ``Scope`` 摘要、路由和校验结果，遵循最小留存：

* **Scope 原文**——只存 sha256 摘要
* **SQL 原文**——只存摘要
* **结果数据行**——只存 ``row_count`` 与 ``truncated``

S-1 起平台审计数据统一存入平台 PG ``runtime.query_run`` / ``runtime.audit_event``，
按 ``namespace``（逻辑存储命名空间）隔离；DDL 只由 Alembic 管理。
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING, Any, NoReturn

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.platform_db import tables as pt
from app.platform_db.engine import (
    PlatformDatabaseUnavailableError,
    PlatformSchemaNotReadyError,
    check_platform_schema_ready,
    open_platform_engine,
)
from app.platform_db.namespace import DEFAULT_NAMESPACE

if TYPE_CHECKING:
    from app.engine.scope import Scope

ROUTES = frozenset({"compiler", "agent", "explore"})
STATUSES = frozenset(
    {"answered", "rejected", "clarified", "validation_failed", "compile_failed", "execution_failed"}
)


class AuditError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


def _fail(code: str, message: str) -> NoReturn:
    raise AuditError(code, message)


def scope_digest(scope: Scope) -> str:
    """权限摘要。覆盖表、列与行级策略**含取值**，但只输出不可逆哈希。"""
    payload = {
        "tables": sorted(scope.tables),
        "columns": {key: sorted(value) for key, value in sorted(scope.columns.items())},
        "row_policies": [
            {
                "table": policy.table,
                "column": policy.column,
                "operator": policy.operator,
                "values": sorted(policy.values),
            }
            for policy in sorted(scope.row_policies, key=lambda p: (p.table, p.column, p.operator))
        ],
    }
    return sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def sql_digest(sql: str) -> str:
    return sha256(sql.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class QueryRun:
    """一次查询运行的审计记录。不含权限原文、SQL 原文与结果数据。"""

    session_id: str
    owner_key: str
    catalog_revision: str
    scope_digest: str
    status: str
    route: str = "compiler"
    validation_codes: tuple[str, ...] = ()
    sql_digest: str = ""
    row_count: int = 0
    truncated: bool = False
    elapsed_ms: int = 0
    note: str = ""


@dataclass(frozen=True, slots=True)
class AuditRecord:
    run_id: int
    run: QueryRun
    events: tuple[dict[str, object], ...] = field(default_factory=tuple)


class AuditStore:
    """平台 PostgreSQL ``runtime`` schema 的查询运行与审计事件仓储。"""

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

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sa.Connection]:
        try:
            if write:
                with self._engine.begin() as conn:
                    yield conn
            else:
                with self._engine.connect() as conn:
                    yield conn
        except AuditError:
            raise
        except sa.exc.SQLAlchemyError as exc:
            raise AuditError("AUDIT_STORAGE_ERROR", "查询审计读写失败。") from exc

    def initialize(self) -> None:
        """只读校验平台 Alembic 版本；绝不建表或写元数据。"""
        try:
            check_platform_schema_ready(self._engine)
        except PlatformDatabaseUnavailableError as exc:
            raise AuditError("AUDIT_STORAGE_ERROR", "平台库连接或只读检查失败。") from exc
        except PlatformSchemaNotReadyError as exc:
            raise AuditError("SCHEMA_VERSION_UNSUPPORTED", str(exc)) from exc

    def record(self, run: QueryRun, *, events: tuple[tuple[str, str], ...] = ()) -> int:
        """写入一次运行与当次事件，返回 ``run_id``。校验失败也要留痕。"""
        if run.route not in ROUTES:
            _fail("RUN_INVALID", f"未知路由：{run.route!r}。")
        if run.status not in STATUSES:
            _fail("RUN_INVALID", f"未知状态：{run.status!r}。")
        for name in ("session_id", "owner_key", "catalog_revision", "scope_digest"):
            if not getattr(run, name).strip():
                _fail("RUN_INVALID", f"{name} 不能为空。")
        if run.row_count < 0:
            _fail("RUN_INVALID", "行数不能为负。")
        if run.elapsed_ms < 0:
            _fail("RUN_INVALID", "耗时不能为负。")
        values = {
            "session_id": run.session_id,
            "owner_key": run.owner_key,
            "catalog_revision": run.catalog_revision,
            "scope_digest": run.scope_digest,
            "route": run.route,
            "status": run.status,
            "validation_codes": json.dumps(list(run.validation_codes), ensure_ascii=False),
            "sql_digest": run.sql_digest,
            "row_count": run.row_count,
            "truncated": bool(run.truncated),
            "elapsed_ms": run.elapsed_ms,
            "note": run.note,
            "namespace": self.namespace,
        }
        with self._connection(write=True) as conn:
            run_id = int(
                conn.execute(
                    pt.query_run.insert().values(**values).returning(pt.query_run.c.run_id)
                ).scalar_one()
            )
            if events:
                conn.execute(
                    pt.audit_event.insert(),
                    [{"run_id": run_id, "kind": kind, "detail": detail} for kind, detail in events],
                )
            return run_id

    def event(self, run_id: int, kind: str, detail: str = "") -> None:
        """追加一条审计事件。``detail`` 不得写入权限原文或结果数据。"""
        if not kind.strip():
            _fail("EVENT_INVALID", "事件类型不能为空。")
        with self._connection(write=True) as conn:
            conn.execute(pt.audit_event.insert().values(run_id=run_id, kind=kind, detail=detail))

    def runs(self, session_id: str | None = None) -> tuple[AuditRecord, ...]:
        stmt = sa.select(pt.query_run).where(pt.query_run.c.namespace == self.namespace)
        if session_id is not None:
            stmt = stmt.where(pt.query_run.c.session_id == session_id)
        stmt = stmt.order_by(pt.query_run.c.run_id)
        with self._connection() as conn:
            rows = list(conn.execute(stmt).mappings().all())
            run_ids: list[int] = []
            for row in rows:
                run_ids.append(int(row["run_id"]))
            ev_rows: list[Mapping[str, Any]] = []
            if run_ids:
                ev_stmt = (
                    sa.select(
                        pt.audit_event.c.run_id,
                        pt.audit_event.c.seq,
                        pt.audit_event.c.kind,
                        pt.audit_event.c.detail,
                    )
                    .where(pt.audit_event.c.run_id.in_(run_ids))
                    .order_by(pt.audit_event.c.seq)
                )
                ev_rows = list(conn.execute(ev_stmt).mappings().all())

        events_by_run: dict[int, list[dict[str, object]]] = {}
        for run_id in run_ids:
            events_by_run[run_id] = []
        for ev in ev_rows:
            rid = int(ev["run_id"])
            events_by_run[rid].append(
                {"seq": int(ev["seq"]), "kind": str(ev["kind"]), "detail": str(ev["detail"])}
            )
        result: list[AuditRecord] = []
        for row in rows:
            rid = int(row["run_id"])
            result.append(self._record_from_row(row, tuple(events_by_run[rid])))
        return tuple(result)

    @staticmethod
    def _record_from_row(row: Mapping[str, Any], events: tuple[dict[str, object], ...]) -> AuditRecord:
        codes = json.loads(row["validation_codes"])
        if not isinstance(codes, list) or not all(isinstance(code, str) for code in codes):
            _fail("RUN_INVALID", f"运行 {row['run_id']} 的校验码存储不是字符串列表。")
        return AuditRecord(
            run_id=int(row["run_id"]),
            run=QueryRun(
                session_id=row["session_id"],
                owner_key=row["owner_key"],
                catalog_revision=row["catalog_revision"],
                scope_digest=row["scope_digest"],
                status=row["status"],
                route=row["route"],
                validation_codes=tuple(codes),
                sql_digest=row["sql_digest"],
                row_count=int(row["row_count"]),
                truncated=bool(row["truncated"]),
                elapsed_ms=int(row["elapsed_ms"]),
                note=row["note"],
            ),
            events=events,
        )
