"""查询运行与审计事件的应用库存储（``app.sqlite``）。

ADR-0020 第 4 条：每个查询运行绑定 ``catalog_revision``、当次 ``Scope`` 摘要、
路由和校验结果；**权限原文和敏感结果遵循最小留存原则**。

因此这里刻意不存三样东西：

* **Scope 原文**——它含机构编码等权限值，只存 sha256 摘要
* **SQL 原文**——``WHERE`` 里带权限谓词，存它等于把权限原文抄进审计库，只存摘要
* **结果数据行**——只存 ``row_count`` 与 ``truncated``

摘要不可逆，所以审计能回答"这次查询用的是哪个版本、哪份权限、结果多少行"，
但不能反推出权限值或业务数据。需要复查 SQL 原文时由受控环境另行记录，不在本轮。

与目录库分开：``catalog.sqlite`` 存语义与物理目录，``app.sqlite`` 存运行轨迹。
两者不共用文件，避免审计写入与语义发布互相阻塞。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

if TYPE_CHECKING:
    from app.engine.scope import Scope

SCHEMA_VERSION = 1
# 共用 app.sqlite 时 meta 表也共用，版本 key 必须带模块前缀，否则与聊天存储互相误判。
_META_KEY = "audit_schema_version"

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS meta (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS query_run (
        run_id           INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id       TEXT NOT NULL,
        owner_key        TEXT NOT NULL,
        catalog_revision TEXT NOT NULL,
        scope_digest     TEXT NOT NULL,
        route            TEXT NOT NULL,
        status           TEXT NOT NULL,
        validation_codes TEXT NOT NULL DEFAULT '[]',
        sql_digest       TEXT NOT NULL DEFAULT '',
        row_count        INTEGER NOT NULL DEFAULT 0,
        truncated        INTEGER NOT NULL DEFAULT 0,
        elapsed_ms       INTEGER NOT NULL DEFAULT 0,
        note             TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_event (
        seq    INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id INTEGER NOT NULL REFERENCES query_run(run_id),
        kind   TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS query_run_session ON query_run (session_id)
    """,
)

#: 本轮只有路由 A（确定性编译器）。路由 B 属 M8，届时在此登记新值。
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
    """权限摘要。覆盖表、列与行级策略**含取值**，但只输出不可逆哈希。

    排序后再哈希：同一份权限不论登记顺序如何都得到同一摘要，否则审计里
    会出现"看起来换了权限、其实没换"的假变化。
    """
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
    #: 只读执行的耗时（毫秒）。不含模型与编译时间，也不敏感。
    elapsed_ms: int = 0
    note: str = ""


@dataclass(frozen=True, slots=True)
class AuditRecord:
    run_id: int
    run: QueryRun
    events: tuple[dict[str, object], ...] = field(default_factory=tuple)


class SqliteAuditStore:
    """``app.sqlite`` 的查询运行与审计事件仓储。"""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.row_factory = sqlite3.Row
        return connection

    def initialize(self) -> None:
        with closing(self._connect()) as db, db:
            for statement in _DDL:
                db.execute(statement)
            row = db.execute("SELECT value FROM meta WHERE key = ?", (_META_KEY,)).fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?)",
                    (_META_KEY, str(SCHEMA_VERSION)),
                )
            elif row[0] != str(SCHEMA_VERSION):
                _fail(
                    "SCHEMA_VERSION_UNSUPPORTED",
                    f"审计库结构版本是 {row[0]}，当前代码只支持 {SCHEMA_VERSION}。",
                )

    def record(self, run: QueryRun, *, events: tuple[tuple[str, str], ...] = ()) -> int:
        """写入一次运行，返回 ``run_id``。校验失败也要留痕，否则审计只看得到成功。"""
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
        self.initialize()
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                "INSERT INTO query_run (session_id, owner_key, catalog_revision, scope_digest,"
                " route, status, validation_codes, sql_digest, row_count, truncated, elapsed_ms, note)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run.session_id,
                    run.owner_key,
                    run.catalog_revision,
                    run.scope_digest,
                    run.route,
                    run.status,
                    json.dumps(list(run.validation_codes), ensure_ascii=False),
                    run.sql_digest,
                    run.row_count,
                    int(run.truncated),
                    run.elapsed_ms,
                    run.note,
                ),
            )
            run_id = int(cursor.lastrowid)
            db.executemany(
                "INSERT INTO audit_event (run_id, kind, detail) VALUES (?, ?, ?)",
                ((run_id, kind, detail) for kind, detail in events),
            )
            return run_id

    def event(self, run_id: int, kind: str, detail: str = "") -> None:
        """追加一条审计事件。``detail`` 不得写入权限原文或结果数据。"""
        if not kind.strip():
            _fail("EVENT_INVALID", "事件类型不能为空。")
        self.initialize()
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO audit_event (run_id, kind, detail) VALUES (?, ?, ?)",
                (run_id, kind, detail),
            )

    def runs(self, session_id: str | None = None) -> tuple[AuditRecord, ...]:
        self.initialize()
        with closing(self._connect()) as db:
            if session_id is None:
                rows = db.execute("SELECT * FROM query_run ORDER BY run_id").fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM query_run WHERE session_id = ? ORDER BY run_id", (session_id,)
                ).fetchall()
            return tuple(self._read(db, row) for row in rows)

    def _read(self, db: sqlite3.Connection, row: sqlite3.Row) -> AuditRecord:
        codes = json.loads(row["validation_codes"])
        if not isinstance(codes, list) or not all(isinstance(code, str) for code in codes):
            _fail("RUN_INVALID", f"运行 {row['run_id']} 的校验码存储不是字符串列表。")
        events = tuple(
            dict(event)
            for event in db.execute(
                "SELECT seq, kind, detail FROM audit_event WHERE run_id = ? ORDER BY seq",
                (row["run_id"],),
            )
        )
        return AuditRecord(
            run_id=row["run_id"],
            run=QueryRun(
                session_id=row["session_id"],
                owner_key=row["owner_key"],
                catalog_revision=row["catalog_revision"],
                scope_digest=row["scope_digest"],
                status=row["status"],
                route=row["route"],
                validation_codes=tuple(codes),
                sql_digest=row["sql_digest"],
                row_count=row["row_count"],
                truncated=bool(row["truncated"]),
                elapsed_ms=row["elapsed_ms"],
                note=row["note"],
            ),
            events=events,
        )
