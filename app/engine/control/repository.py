"""控制注册表仓储（本地 ``build/control.sqlite``，不提交）。

只做存取，不做业务判断：连接测试、扫描、差异计算与应用都在 ``app/engine/datasource/``。

两条边界：

* **写入复用同一连接与事务**。同一原子操作的所有写语句放在同一个连接对象上，
  否则 SQLite 单写者模型下会锁库，失败还会留下半份数据。
* **DSN 只在** ``datasource_connection.dsn``。本模块的读回接口除了
  ``connection()`` / ``connections()`` 之外都不碰它；对外展示一律用
  ``DataSourceConnection.public_view()``。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from app.engine.control.errors import ControlError
from app.engine.control.models import (
    SCAN_STATUSES,
    ControlAuditSummary,
    DataSourceConnection,
    DomainRecord,
    NewControlAudit,
    ScanDiff,
    ScanJob,
    StorageLayout,
    WorkspaceMember,
    WorkspaceRecord,
)

SCHEMA_VERSION = 5
_META_KEY = "control_schema_version"

_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS schema_migration (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workspace (workspace_id TEXT PRIMARY KEY, name TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS workspace_member (workspace_id TEXT NOT NULL REFERENCES workspace(workspace_id), subject_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, PRIMARY KEY (workspace_id, subject_id));
CREATE TABLE IF NOT EXISTS storage_layout (
    domain_id TEXT PRIMARY KEY REFERENCES domain(domain_id),
    catalog_store TEXT NOT NULL,
    application_store TEXT NOT NULL,
    session_store TEXT NOT NULL,
    business_store TEXT NOT NULL,
    layout_version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS domain (
    domain_id      TEXT PRIMARY KEY,
    workspace_id   TEXT NOT NULL DEFAULT 'default' REFERENCES workspace(workspace_id),
    name           TEXT NOT NULL,
    domain_code    TEXT NOT NULL,
    catalog_db     TEXT NOT NULL,
    app_db         TEXT NOT NULL,
    session_db     TEXT NOT NULL,
    source_id      TEXT NOT NULL,
    principal_set  TEXT NOT NULL,
    cassettes_json TEXT NOT NULL DEFAULT '[]',
    enabled        INTEGER NOT NULL DEFAULT 1,
    created_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS datasource_connection (
    source_id            TEXT PRIMARY KEY,
    domain_id            TEXT NOT NULL REFERENCES domain(domain_id),
    kind                 TEXT NOT NULL,
    dsn                  TEXT NOT NULL,
    default_schema       TEXT NOT NULL DEFAULT '',
    allowed_schemas_json TEXT NOT NULL DEFAULT '[]',
    allowed_tables_json  TEXT NOT NULL DEFAULT '[]',
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scan_job (
    job_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id      TEXT NOT NULL REFERENCES datasource_connection(source_id),
    status         TEXT NOT NULL,
    started_at     TEXT NOT NULL,
    finished_at    TEXT NOT NULL DEFAULT '',
    fingerprint    TEXT NOT NULL DEFAULT '',
    structure_json TEXT NOT NULL DEFAULT '{}',
    error_code     TEXT NOT NULL DEFAULT '',
    error_message  TEXT NOT NULL DEFAULT '',
    applied_at     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_scan_job_source ON scan_job (source_id, job_id DESC);
CREATE TABLE IF NOT EXISTS scan_diff (
    job_id      INTEGER NOT NULL REFERENCES scan_job(job_id),
    seq         INTEGER NOT NULL,
    kind        TEXT NOT NULL,
    schema_name TEXT NOT NULL DEFAULT '',
    table_name  TEXT NOT NULL DEFAULT '',
    column_name TEXT NOT NULL DEFAULT '',
    detail      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (job_id, seq)
);
CREATE TABLE IF NOT EXISTS control_audit_log (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at     TEXT NOT NULL,
    actor_subject_id TEXT NOT NULL,
    action          TEXT NOT NULL,
    workspace_id    TEXT NOT NULL DEFAULT '',
    target_type     TEXT NOT NULL,
    target_id       TEXT NOT NULL,
    detail_json     TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_control_audit_workspace ON control_audit_log (workspace_id, seq DESC);
"""
# 逐条 execute 而不是 executescript：后者会先隐式 COMMIT，破坏迁移的原子性。
_DDL_STATEMENTS = tuple(statement.strip() for statement in _DDL.split(";") if statement.strip())
_MIGRATION_NAMES = (
    (2, "workspace_ownership"),
    (3, "storage_layout"),
    (4, "workspace_members"),
    (5, "control_audit_summary"),
)


def _fail(code: str, message: str) -> None:
    raise ControlError(code, message)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _json_list(raw: object, what: str) -> list:
    try:
        value = json.loads(raw if isinstance(raw, str) else "[]")
    except ValueError as exc:
        raise ControlError("CONTROL_STORAGE_ERROR", f"{what} 不是合法 JSON。") from exc
    if not isinstance(value, list):
        raise ControlError("CONTROL_STORAGE_ERROR", f"{what} 必须是 JSON 数组。")
    return value


def _workspace_from_row(row: sqlite3.Row) -> WorkspaceRecord:
    return WorkspaceRecord(row["workspace_id"], row["name"], bool(row["enabled"]), row["created_at"])


def _domain_from_row(row: sqlite3.Row) -> DomainRecord:
    return DomainRecord(
        domain_id=row["domain_id"],
        name=row["name"],
        domain_code=row["domain_code"],
        catalog_db=row["catalog_db"],
        app_db=row["app_db"],
        session_db=row["session_db"],
        source_id=row["source_id"],
        principal_set=row["principal_set"],
        cassettes=tuple(_json_list(row["cassettes_json"], "domain.cassettes_json")),
        enabled=bool(row["enabled"]),
        created_at=row["created_at"],
        workspace_id=row["workspace_id"],
    )


def _connection_from_row(row: sqlite3.Row) -> DataSourceConnection:
    tables = _json_list(row["allowed_tables_json"], "datasource_connection.allowed_tables_json")
    pairs: list[tuple[str, str]] = []
    for item in tables:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ControlError(
                "CONTROL_STORAGE_ERROR", "allowed_tables_json 的每一项必须是 [schema, table]。"
            )
        pairs.append((str(item[0]), str(item[1])))
    return DataSourceConnection(
        source_id=row["source_id"],
        domain_id=row["domain_id"],
        kind=row["kind"],
        dsn=row["dsn"],
        default_schema=row["default_schema"],
        allowed_schemas=tuple(_json_list(row["allowed_schemas_json"], "allowed_schemas_json")),
        allowed_tables=tuple(pairs),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _audit_from_row(row: sqlite3.Row) -> ControlAuditSummary:
    try:
        detail = json.loads(row["detail_json"])
    except ValueError as exc:
        raise ControlError("CONTROL_STORAGE_ERROR", "审计 detail_json 不是合法 JSON。") from exc
    if not isinstance(detail, dict):
        raise ControlError("CONTROL_STORAGE_ERROR", "审计 detail_json 必须是对象。")
    return ControlAuditSummary(
        seq=int(row["seq"]),
        occurred_at=str(row["occurred_at"]),
        actor_subject_id=str(row["actor_subject_id"]),
        action=str(row["action"]),
        workspace_id=str(row["workspace_id"]),
        target_type=str(row["target_type"]),
        target_id=str(row["target_id"]),
        detail=detail,
    )


def _job_from_row(row: sqlite3.Row) -> ScanJob:
    return ScanJob(
        job_id=int(row["job_id"]),
        source_id=row["source_id"],
        status=row["status"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        fingerprint=row["fingerprint"],
        structure_json=row["structure_json"],
        error_code=row["error_code"],
        error_message=row["error_message"],
        applied_at=row["applied_at"],
    )


def _diff_from_row(row: sqlite3.Row) -> ScanDiff:
    return ScanDiff(
        job_id=int(row["job_id"]),
        seq=int(row["seq"]),
        kind=row["kind"],
        schema_name=row["schema_name"],
        table_name=row["table_name"],
        column_name=row["column_name"],
        detail=row["detail"],
    )


class SqliteControlRepository:
    """控制注册表的 SQLite 仓储。"""

    def __init__(self, path: str | Path) -> None:
        if str(path) == ":memory:":
            _fail("INPUT_INVALID", "控制库需要文件路径。")
        self.path = Path(path)

    # -- 连接与初始化 ------------------------------------------------------

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=5.0)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys = ON")
                if write:
                    with db:
                        yield db
                else:
                    yield db
        except sqlite3.Error as exc:
            raise ControlError("CONTROL_STORAGE_ERROR", "控制库读写失败。") from exc

    def initialize(self) -> None:
        """建库或迁移控制库；DDL、版本号与迁移记录在同一事务内提交或回滚。

        不认识的 schema 版本或非控制库的 SQLite 文件在执行任何 DDL 前拒绝，
        避免污染更高版本或误传的业务/目录库。
        """
        with self._connection(write=True) as db:
            # Python sqlite3 默认只在 DML 前隐式开事务，显式 BEGIN 才能让 DDL 也进事务。
            db.execute("BEGIN IMMEDIATE")
            existing_tables = [
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            version: str | None = None
            if "meta" not in existing_tables:
                if existing_tables:
                    _fail("CONTROL_STORAGE_ERROR", "指定文件不是控制库（非空数据库且缺少 meta 表）。")
            else:
                row = db.execute("SELECT value FROM meta WHERE key = ?", (_META_KEY,)).fetchone()
                if row is None:
                    _fail("CONTROL_STORAGE_ERROR", "控制库缺少 schema 版本记录。")
                version = str(row[0])
                if version not in {str(item) for item in range(1, SCHEMA_VERSION + 1)}:
                    _fail("SCHEMA_VERSION_UNSUPPORTED", f"control schema version is unsupported: {version}")

            for statement in _DDL_STATEMENTS:
                db.execute(statement)
            db.execute(
                "INSERT OR IGNORE INTO workspace VALUES ('default', 'Default workspace', 1, ?)", (_now(),)
            )
            if version in {"1", "2"} and "workspace_id" not in {
                item[1] for item in db.execute("PRAGMA table_info(domain)")
            }:
                db.execute("ALTER TABLE domain ADD COLUMN workspace_id TEXT NOT NULL DEFAULT 'default'")
            if version != str(SCHEMA_VERSION):
                db.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (_META_KEY, str(SCHEMA_VERSION))
                )
            for mig_version, name in _MIGRATION_NAMES:
                db.execute(
                    "INSERT OR IGNORE INTO schema_migration VALUES (?, ?, ?)", (mig_version, name, _now())
                )

    def migrations(self) -> tuple[tuple[int, str, str], ...]:
        self.initialize()
        with self._connection() as db:
            rows = db.execute(
                "SELECT version, name, applied_at FROM schema_migration ORDER BY version"
            ).fetchall()
        return tuple((int(row[0]), str(row[1]), str(row[2])) for row in rows)

    def stored_storage_layout(self, domain_id: str) -> StorageLayout | None:
        """只读读取已落库的 layout 快照；没有则返回 None，不自动物化写入。"""
        self.initialize()
        with self._connection() as db:
            row = db.execute(
                "SELECT catalog_store, application_store, session_store, business_store FROM storage_layout WHERE domain_id = ?",
                (domain_id,),
            ).fetchone()
        return StorageLayout(row[0], row[1], row[2], row[3]) if row is not None else None

    @staticmethod
    def _insert_audit(db: sqlite3.Connection, audit: NewControlAudit | None) -> None:
        """在调用方当前写事务里追加一条审计摘要。"""
        if audit is None:
            return
        db.execute(
            "INSERT INTO control_audit_log (occurred_at, actor_subject_id, action, workspace_id,"
            " target_type, target_id, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                _now(),
                audit.actor_subject_id,
                audit.action,
                audit.workspace_id,
                audit.target_type,
                audit.target_id,
                json.dumps(dict(sorted(audit.detail.items())), ensure_ascii=False, sort_keys=True),
            ),
        )

    def audit_summaries(self, workspace_id: str = "", limit: int = 50) -> tuple[ControlAuditSummary, ...]:
        """按 seq 倒序读控制面审计摘要（最新在前）。"""
        if type(limit) is not int or limit < 1 or limit > 200:
            _fail("INPUT_INVALID", "审计摘要 limit 必须在 1..200 之间。")
        self.initialize()
        with self._connection() as db:
            if workspace_id:
                rows = db.execute(
                    "SELECT * FROM control_audit_log WHERE workspace_id = ? ORDER BY seq DESC LIMIT ?",
                    (workspace_id, limit),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM control_audit_log ORDER BY seq DESC LIMIT ?", (limit,)
                ).fetchall()
        return tuple(_audit_from_row(row) for row in rows)

    def save_storage_layout(
        self, domain_id: str, layout: StorageLayout, *, audit: NewControlAudit | None = None
    ) -> None:
        self.initialize()
        with self._connection(write=True) as db:
            if db.execute("SELECT 1 FROM domain WHERE domain_id = ?", (domain_id,)).fetchone() is None:
                _fail("NOT_FOUND", "???????")
            db.execute(
                "INSERT INTO storage_layout (domain_id, catalog_store, application_store, session_store, business_store, layout_version, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(domain_id) DO UPDATE SET "
                "catalog_store=excluded.catalog_store, application_store=excluded.application_store, "
                "session_store=excluded.session_store, business_store=excluded.business_store, "
                "layout_version=excluded.layout_version, updated_at=excluded.updated_at",
                (
                    domain_id,
                    layout.catalog_store,
                    layout.application_store,
                    layout.session_store,
                    layout.business_store,
                    1,
                    _now(),
                ),
            )
            self._insert_audit(db, audit)

    def storage_layout(self, domain_id: str, business_store: str) -> StorageLayout:
        domain = self.domain(domain_id)
        self.initialize()
        with self._connection() as db:
            row = db.execute(
                "SELECT catalog_store, application_store, session_store, business_store FROM storage_layout WHERE domain_id = ?",
                (domain_id,),
            ).fetchone()
        if row is not None:
            return StorageLayout(row[0], row[1], row[2], row[3])
        layout = StorageLayout(domain.catalog_db, domain.app_db, domain.session_db, business_store)
        self.save_storage_layout(domain_id, layout)
        return layout

    def set_member_enabled(
        self, workspace_id: str, subject_id: str, enabled: bool, *, audit: NewControlAudit | None = None
    ) -> None:
        self.initialize()
        with self._connection(write=True) as db:
            cursor = db.execute(
                "UPDATE workspace_member SET enabled = ? WHERE workspace_id = ? AND subject_id = ?",
                (int(enabled), workspace_id, subject_id),
            )
            if cursor.rowcount == 0:
                _fail("NOT_FOUND", "workspace member not found")
            self._insert_audit(db, audit)

    def save_member(self, member: WorkspaceMember, *, audit: NewControlAudit | None = None) -> None:
        self.initialize()
        with self._connection(write=True) as db:
            if (
                db.execute(
                    "SELECT 1 FROM workspace WHERE workspace_id = ?", (member.workspace_id,)
                ).fetchone()
                is None
            ):
                _fail("NOT_FOUND", "workspace not found")
            db.execute(
                "INSERT INTO workspace_member VALUES (?, ?, ?, ?, ?) ON CONFLICT(workspace_id, subject_id) DO UPDATE SET role=excluded.role, enabled=excluded.enabled",
                (
                    member.workspace_id,
                    member.subject_id,
                    member.role,
                    int(member.enabled),
                    member.created_at or _now(),
                ),
            )
            self._insert_audit(db, audit)

    def member(self, workspace_id: str, subject_id: str) -> WorkspaceMember:
        self.initialize()
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM workspace_member WHERE workspace_id = ? AND subject_id = ?",
                (workspace_id, subject_id),
            ).fetchone()
        if row is None:
            _fail("NOT_FOUND", "workspace member not found")
        return WorkspaceMember(
            row["workspace_id"], row["subject_id"], row["role"], bool(row["enabled"]), row["created_at"]
        )

    def authorize_workspace(
        self, workspace_id: str, subject_id: str, minimum_role: str = "viewer"
    ) -> WorkspaceMember:
        member = self.member(workspace_id, subject_id)
        levels = {"viewer": 1, "governor": 2, "owner": 3}
        if not member.enabled or levels[member.role] < levels[minimum_role]:
            _fail("WORKSPACE_FORBIDDEN", "workspace membership does not grant the requested role")
        return member

    def workspaces_for_subject(self, subject_id: str) -> tuple[WorkspaceRecord, ...]:
        self.initialize()
        with self._connection() as db:
            rows = db.execute(
                "SELECT w.* FROM workspace w JOIN workspace_member m ON m.workspace_id = w.workspace_id "
                "WHERE m.subject_id = ? AND m.enabled = 1 AND w.enabled = 1 ORDER BY w.workspace_id",
                (subject_id,),
            ).fetchall()
        return tuple(_workspace_from_row(row) for row in rows)

    def memberships_for_subject(self, subject_id: str) -> tuple[WorkspaceMember, ...]:
        """该主体在**启用**工作区里的**启用**成员记录，按 workspace_id 排序。

        与 :meth:`workspaces_for_subject` 同一套过滤口径，但返回成员记录本身（带角色），
        供身份适配层一次给出 memberships 与 roles。授权仍走
        :meth:`authorize_workspace`，这里只读、不做角色判断。
        """
        self.initialize()
        with self._connection() as db:
            rows = db.execute(
                "SELECT m.* FROM workspace_member m JOIN workspace w ON w.workspace_id = m.workspace_id "
                "WHERE m.subject_id = ? AND m.enabled = 1 AND w.enabled = 1 ORDER BY m.workspace_id",
                (subject_id,),
            ).fetchall()
        return tuple(
            WorkspaceMember(
                row["workspace_id"], row["subject_id"], row["role"], bool(row["enabled"]), row["created_at"]
            )
            for row in rows
        )

    def members(self, workspace_id: str) -> tuple[WorkspaceMember, ...]:
        self.initialize()
        with self._connection() as db:
            rows = db.execute(
                "SELECT * FROM workspace_member WHERE workspace_id = ? ORDER BY subject_id", (workspace_id,)
            ).fetchall()
        return tuple(
            WorkspaceMember(
                row["workspace_id"], row["subject_id"], row["role"], bool(row["enabled"]), row["created_at"]
            )
            for row in rows
        )

    def save_workspace(self, workspace: WorkspaceRecord, *, audit: NewControlAudit | None = None) -> None:
        self.initialize()
        with self._connection(write=True) as db:
            db.execute(
                "INSERT INTO workspace VALUES (?, ?, ?, ?) ON CONFLICT(workspace_id) DO UPDATE SET name=excluded.name, enabled=excluded.enabled",
                (
                    workspace.workspace_id,
                    workspace.name,
                    int(workspace.enabled),
                    workspace.created_at or _now(),
                ),
            )
            self._insert_audit(db, audit)

    def workspace(self, workspace_id: str) -> WorkspaceRecord:
        self.initialize()
        with self._connection() as db:
            row = db.execute("SELECT * FROM workspace WHERE workspace_id = ?", (workspace_id,)).fetchone()
        if row is None:
            _fail("NOT_FOUND", "workspace not found")
        return _workspace_from_row(row)

    def workspaces(self) -> tuple[WorkspaceRecord, ...]:
        self.initialize()
        with self._connection() as db:
            rows = db.execute("SELECT * FROM workspace ORDER BY workspace_id").fetchall()
        return tuple(_workspace_from_row(row) for row in rows)

    def save_domain(self, domain: DomainRecord) -> None:
        """登记或更新一个域。``created_at`` 只在首次写入时生效。"""
        self.initialize()
        with self._connection(write=True) as db:
            if (
                db.execute(
                    "SELECT 1 FROM workspace WHERE workspace_id = ?", (domain.workspace_id,)
                ).fetchone()
                is None
            ):
                _fail("NOT_FOUND", "workspace not found")
            db.execute(
                "INSERT INTO domain (domain_id, workspace_id, name, domain_code, catalog_db, app_db, session_db,"
                " source_id, principal_set, cassettes_json, enabled, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(domain_id) DO UPDATE SET"
                " workspace_id = excluded.workspace_id, name = excluded.name, domain_code = excluded.domain_code,"
                " catalog_db = excluded.catalog_db, app_db = excluded.app_db,"
                " session_db = excluded.session_db, source_id = excluded.source_id,"
                " principal_set = excluded.principal_set,"
                " cassettes_json = excluded.cassettes_json, enabled = excluded.enabled",
                (
                    domain.domain_id,
                    domain.workspace_id,
                    domain.name,
                    domain.domain_code,
                    domain.catalog_db,
                    domain.app_db,
                    domain.session_db,
                    domain.source_id,
                    domain.principal_set,
                    json.dumps(list(domain.cassettes), ensure_ascii=False),
                    int(domain.enabled),
                    domain.created_at or _now(),
                ),
            )

    def domain(self, domain_id: str) -> DomainRecord:
        self.initialize()
        with self._connection() as db:
            row = db.execute("SELECT * FROM domain WHERE domain_id = ?", (domain_id,)).fetchone()
        if row is None:
            _fail("NOT_FOUND", "业务域不存在。")
        return _domain_from_row(row)

    def domains_for_workspace(
        self, workspace_id: str, subject_id: str, minimum_role: str = "viewer"
    ) -> tuple[DomainRecord, ...]:
        self.authorize_workspace(workspace_id, subject_id, minimum_role)
        self.initialize()
        with self._connection() as db:
            rows = db.execute(
                "SELECT * FROM domain WHERE workspace_id = ? ORDER BY domain_id", (workspace_id,)
            ).fetchall()
        return tuple(_domain_from_row(row) for row in rows)

    def domains(self) -> tuple[DomainRecord, ...]:
        self.initialize()
        with self._connection() as db:
            rows = db.execute("SELECT * FROM domain ORDER BY domain_id").fetchall()
        return tuple(_domain_from_row(row) for row in rows)

    def authorize_domain(
        self, workspace_id: str, subject_id: str, domain_id: str, minimum_role: str = "viewer"
    ) -> DomainRecord:
        self.authorize_workspace(workspace_id, subject_id, minimum_role)
        domain = self.domain(domain_id)
        if domain.workspace_id != workspace_id:
            _fail("NOT_FOUND", "???????")
        return domain

    def delete_domain(self, domain_id: str) -> None:
        """删除域，并连带删除它的数据源连接、扫描任务与差异。

        其他域仍引用某个 ``source_id`` 时拒绝，避免把别人正在用的连接删掉。
        """
        self.initialize()
        with self._connection(write=True) as db:
            if db.execute("SELECT 1 FROM domain WHERE domain_id = ?", (domain_id,)).fetchone() is None:
                _fail("NOT_FOUND", "业务域不存在。")
            sources = [
                row[0]
                for row in db.execute(
                    "SELECT source_id FROM datasource_connection WHERE domain_id = ?", (domain_id,)
                )
            ]
            for source_id in sources:
                referenced = db.execute(
                    "SELECT 1 FROM domain WHERE source_id = ? AND domain_id != ?",
                    (source_id, domain_id),
                ).fetchone()
                if referenced is not None:
                    _fail("SOURCE_REFERENCED", f"数据源 {source_id} 仍被其他业务域引用。")
                self._purge_source(db, source_id)
            db.execute("DELETE FROM datasource_connection WHERE domain_id = ?", (domain_id,))
            db.execute("DELETE FROM domain WHERE domain_id = ?", (domain_id,))

    # -- 数据源连接 --------------------------------------------------------

    def save_connection(
        self, connection: DataSourceConnection, *, audit: NewControlAudit | None = None
    ) -> None:
        """登记或更新连接配置。``created_at`` 只在首次写入时生效。"""
        self.initialize()
        with self._connection(write=True) as db:
            if (
                db.execute("SELECT 1 FROM domain WHERE domain_id = ?", (connection.domain_id,)).fetchone()
                is None
            ):
                _fail("NOT_FOUND", "数据源所属的业务域不存在。")
            db.execute(
                "INSERT INTO datasource_connection (source_id, domain_id, kind, dsn, default_schema,"
                " allowed_schemas_json, allowed_tables_json, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(source_id) DO UPDATE SET"
                " domain_id = excluded.domain_id, kind = excluded.kind, dsn = excluded.dsn,"
                " default_schema = excluded.default_schema,"
                " allowed_schemas_json = excluded.allowed_schemas_json,"
                " allowed_tables_json = excluded.allowed_tables_json,"
                " updated_at = excluded.updated_at",
                (
                    connection.source_id,
                    connection.domain_id,
                    connection.kind,
                    connection.dsn,
                    connection.default_schema,
                    json.dumps(list(connection.allowed_schemas), ensure_ascii=False),
                    json.dumps([list(item) for item in connection.allowed_tables], ensure_ascii=False),
                    connection.created_at or _now(),
                    connection.updated_at or _now(),
                ),
            )
            self._insert_audit(db, audit)

    def connection(self, source_id: str) -> DataSourceConnection:
        """读回含 DSN 的完整记录。只给执行器与扫描用，不给界面。"""
        self.initialize()
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM datasource_connection WHERE source_id = ?", (source_id,)
            ).fetchone()
        if row is None:
            _fail("NOT_FOUND", "数据源不存在。")
        return _connection_from_row(row)

    def connections_for_workspace(
        self, workspace_id: str, subject_id: str
    ) -> tuple[DataSourceConnection, ...]:
        self.authorize_workspace(workspace_id, subject_id, "viewer")
        self.initialize()
        with self._connection() as db:
            rows = db.execute(
                "SELECT c.* FROM datasource_connection c JOIN domain d ON d.domain_id = c.domain_id WHERE d.workspace_id = ? ORDER BY c.source_id",
                (workspace_id,),
            ).fetchall()
        return tuple(_connection_from_row(row) for row in rows)

    def connections(self, domain_id: str = "") -> tuple[DataSourceConnection, ...]:
        self.initialize()
        with self._connection() as db:
            if domain_id:
                rows = db.execute(
                    "SELECT * FROM datasource_connection WHERE domain_id = ? ORDER BY source_id",
                    (domain_id,),
                ).fetchall()
            else:
                rows = db.execute("SELECT * FROM datasource_connection ORDER BY source_id").fetchall()
        return tuple(_connection_from_row(row) for row in rows)

    def delete_connection(self, source_id: str, *, audit: NewControlAudit | None = None) -> None:
        """删除连接，并连带删除它的扫描任务与差异。

        仍有域引用该 ``source_id`` 时拒绝。物理目录里是否还有它的表清单由数据源服务层
        判断（需要物理目录仓储），本层只看控制库内的引用。
        """
        self.initialize()
        with self._connection(write=True) as db:
            if (
                db.execute("SELECT 1 FROM datasource_connection WHERE source_id = ?", (source_id,)).fetchone()
                is None
            ):
                _fail("NOT_FOUND", "数据源不存在。")
            if db.execute("SELECT 1 FROM domain WHERE source_id = ?", (source_id,)).fetchone():
                _fail("SOURCE_REFERENCED", f"数据源 {source_id} 仍被业务域引用。")
            self._purge_source(db, source_id)
            db.execute("DELETE FROM datasource_connection WHERE source_id = ?", (source_id,))
            self._insert_audit(db, audit)

    @staticmethod
    def _purge_source(db: sqlite3.Connection, source_id: str) -> None:
        """删掉一个数据源的全部扫描任务与差异。调用方负责事务。"""
        db.execute(
            "DELETE FROM scan_diff WHERE job_id IN (SELECT job_id FROM scan_job WHERE source_id = ?)",
            (source_id,),
        )
        db.execute("DELETE FROM scan_job WHERE source_id = ?", (source_id,))

    # -- 扫描任务与差异 ----------------------------------------------------

    def create_scan_job(
        self,
        *,
        source_id: str,
        status: str,
        started_at: str,
        finished_at: str = "",
        fingerprint: str = "",
        structure_json: str = "{}",
        error_code: str = "",
        error_message: str = "",
    ) -> int:
        """写入一次扫描任务，返回 ``job_id``。"""
        if status not in SCAN_STATUSES:
            _fail("INPUT_INVALID", f"扫描状态只能是 {sorted(SCAN_STATUSES)}。")
        if not source_id.strip() or not started_at.strip():
            _fail("INPUT_INVALID", "source_id 与 started_at 不能为空。")
        self.initialize()
        with self._connection(write=True) as db:
            if (
                db.execute("SELECT 1 FROM datasource_connection WHERE source_id = ?", (source_id,)).fetchone()
                is None
            ):
                _fail("NOT_FOUND", "数据源不存在。")
            cursor = db.execute(
                "INSERT INTO scan_job (source_id, status, started_at, finished_at, fingerprint,"
                " structure_json, error_code, error_message)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    source_id,
                    status,
                    started_at,
                    finished_at,
                    fingerprint,
                    structure_json,
                    error_code,
                    error_message,
                ),
            )
        return int(cursor.lastrowid)

    def scan_job(self, job_id: int) -> ScanJob:
        self.initialize()
        with self._connection() as db:
            row = db.execute("SELECT * FROM scan_job WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            _fail("NOT_FOUND", "扫描任务不存在。")
        return _job_from_row(row)

    def scan_jobs(self, source_id: str = "") -> tuple[ScanJob, ...]:
        """任务列表，最新的在前。"""
        self.initialize()
        with self._connection() as db:
            if source_id:
                rows = db.execute(
                    "SELECT * FROM scan_job WHERE source_id = ? ORDER BY job_id DESC", (source_id,)
                ).fetchall()
            else:
                rows = db.execute("SELECT * FROM scan_job ORDER BY job_id DESC").fetchall()
        return tuple(_job_from_row(row) for row in rows)

    def create_scan_with_diffs(
        self,
        *,
        source_id: str,
        started_at: str,
        finished_at: str,
        fingerprint: str,
        structure_json: str,
        diffs: Sequence[ScanDiff],
    ) -> int:
        """同一事务写入成功扫描任务与全部差异，失败时不留下可应用的孤儿成功任务。

        ``diffs`` 的 ``job_id`` 字段忽略，统一绑定新建任务的实际 id。
        """
        if not source_id.strip() or not started_at.strip():
            _fail("INPUT_INVALID", "source_id 与 started_at 不能为空。")
        seqs = [item.seq for item in diffs]
        if len(seqs) != len(set(seqs)):
            _fail("INPUT_INVALID", "同一次扫描的差异序号不能重复。")
        self.initialize()
        with self._connection(write=True) as db:
            if (
                db.execute("SELECT 1 FROM datasource_connection WHERE source_id = ?", (source_id,)).fetchone()
                is None
            ):
                _fail("NOT_FOUND", "数据源不存在。")
            cursor = db.execute(
                "INSERT INTO scan_job (source_id, status, started_at, finished_at, fingerprint, structure_json)"
                " VALUES (?, 'succeeded', ?, ?, ?, ?)",
                (source_id, started_at, finished_at, fingerprint, structure_json),
            )
            job_id = int(cursor.lastrowid)
            db.executemany(
                "INSERT INTO scan_diff (job_id, seq, kind, schema_name, table_name, column_name, detail)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        job_id,
                        item.seq,
                        item.kind,
                        item.schema_name,
                        item.table_name,
                        item.column_name,
                        item.detail,
                    )
                    for item in diffs
                ],
            )
        return job_id

    def save_scan_diffs(self, job_id: int, diffs: Sequence[ScanDiff]) -> None:
        """整份替换一个任务的差异。任一条不合法则一条都不写。"""
        seqs = [item.seq for item in diffs]
        if len(seqs) != len(set(seqs)):
            _fail("INPUT_INVALID", "同一次扫描的差异序号不能重复。")
        if any(item.job_id != job_id for item in diffs):
            _fail("INPUT_INVALID", "差异的 job_id 必须与目标任务一致。")
        self.initialize()
        with self._connection(write=True) as db:
            if db.execute("SELECT 1 FROM scan_job WHERE job_id = ?", (job_id,)).fetchone() is None:
                _fail("NOT_FOUND", "扫描任务不存在。")
            db.execute("DELETE FROM scan_diff WHERE job_id = ?", (job_id,))
            db.executemany(
                "INSERT INTO scan_diff (job_id, seq, kind, schema_name, table_name, column_name, detail)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        item.job_id,
                        item.seq,
                        item.kind,
                        item.schema_name,
                        item.table_name,
                        item.column_name,
                        item.detail,
                    )
                    for item in diffs
                ],
            )

    def scan_diffs(self, job_id: int) -> tuple[ScanDiff, ...]:
        self.initialize()
        with self._connection() as db:
            if db.execute("SELECT 1 FROM scan_job WHERE job_id = ?", (job_id,)).fetchone() is None:
                _fail("NOT_FOUND", "扫描任务不存在。")
            rows = db.execute("SELECT * FROM scan_diff WHERE job_id = ? ORDER BY seq", (job_id,)).fetchall()
        return tuple(_diff_from_row(row) for row in rows)

    def mark_scan_applied(self, job_id: int, applied_at: str = "") -> None:
        """标记任务已应用到物理目录。只能成功一次，失败的扫描不能应用。"""
        self.initialize()
        with self._connection(write=True) as db:
            row = db.execute("SELECT status, applied_at FROM scan_job WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                _fail("NOT_FOUND", "扫描任务不存在。")
            if row["status"] != "succeeded":
                _fail("SCAN_JOB_NOT_APPLICABLE", "只有成功的扫描任务才能应用。")
            if row["applied_at"]:
                _fail("SCAN_JOB_APPLIED", "该扫描任务已经应用过。")
            db.execute(
                "UPDATE scan_job SET applied_at = ? WHERE job_id = ?",
                (applied_at or _now(), job_id),
            )
