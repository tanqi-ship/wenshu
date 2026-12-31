"""控制注册表的 PostgreSQL 仓储（ADR-0057，S-1.2）。

承载工作区/成员、业务域登记、存储位置映射（过渡期字段）、数据源连接、扫描任务/差异与控制面审计。
表结构由 Alembic 管理（`catalog.datasource_connection`、`catalog.scan_job`、`catalog.scan_diff`
按 ADR-0057 位于 `catalog` schema，通过外键引用 `control.domain`）。

不变量：
* 平台库结构版本只由 ``initialize()`` 只读校验；CRUD 不做自动建表或自动迁移。
* 所有多步写（资源 + 审计摘要、任务 + 差异、级联删除）都在同一 ``engine.begin()`` 事务中提交；
  业务错误 ``ControlError`` 抛出时同样触发事务回滚。
* 拒绝 ``Path`` / ``sqlite://`` 入参，避免调用方把旧的 SQLite 文件路径传进来后被静默忽略。
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic.script import ScriptDirectory
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine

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
from app.platform_db import tables as pt
from app.platform_db.engine import (
    PlatformDatabaseUnavailableError,
    PlatformSchemaNotReadyError,
    alembic_config,
    check_platform_schema_ready,
    make_platform_engine,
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


def _workspace_from_row(row: Mapping[str, Any]) -> WorkspaceRecord:
    return WorkspaceRecord(row["workspace_id"], row["name"], bool(row["enabled"]), row["created_at"])


def _domain_from_row(row: Mapping[str, Any]) -> DomainRecord:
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


def _connection_from_row(row: Mapping[str, Any]) -> DataSourceConnection:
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


def _audit_from_row(row: Mapping[str, Any]) -> ControlAuditSummary:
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


def _job_from_row(row: Mapping[str, Any]) -> ScanJob:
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


def _diff_from_row(row: Mapping[str, Any]) -> ScanDiff:
    return ScanDiff(
        job_id=int(row["job_id"]),
        seq=int(row["seq"]),
        kind=row["kind"],
        schema_name=row["schema_name"],
        table_name=row["table_name"],
        column_name=row["column_name"],
        detail=row["detail"],
    )


class ControlRepository:
    """控制注册表的 PostgreSQL 仓储。"""

    def __init__(self, target: Engine | str | None = None) -> None:
        if isinstance(target, Path) or (
            isinstance(target, str) and target.strip().startswith(("sqlite:", "file:"))
        ):
            _fail(
                "INPUT_INVALID",
                "平台控制仓储已切换到 PostgreSQL：请传 postgresql+psycopg:// URL、Engine 或 None（读 WENSHU_DATABASE_URL）。",
            )
        if isinstance(target, Engine):
            self._engine = target
            self._owns_engine = False
        else:
            try:
                self._engine = make_platform_engine(target)
            except (ValueError, sa.exc.ArgumentError):
                _fail("INPUT_INVALID", "平台控制库 URL 无效，必须是 postgresql+psycopg:// 连接串。")
            self._owns_engine = True

    @property
    def engine(self) -> Engine:
        return self._engine

    @property
    def database_url(self) -> str:
        """脱敏后的连接 URL（隐藏密码）。"""
        return self._engine.url.render_as_string(hide_password=True)

    def close(self) -> None:
        if self._owns_engine:
            self._engine.dispose()

    # -- 连接与初始化 ------------------------------------------------------

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sa.Connection]:
        try:
            if write:
                with self._engine.begin() as conn:
                    yield conn
            else:
                with self._engine.connect() as conn:
                    yield conn
        except ControlError:
            raise
        except sa.exc.SQLAlchemyError as exc:
            raise ControlError("CONTROL_STORAGE_ERROR", "控制库读写失败。") from exc

    def initialize(self) -> None:
        """只读校验平台库 Alembic 版本；绝不自动执行 DDL（先运行 alembic upgrade head）。"""
        try:
            check_platform_schema_ready(self._engine)
        except PlatformDatabaseUnavailableError as exc:
            _fail("CONTROL_STORAGE_ERROR", str(exc))
        except PlatformSchemaNotReadyError as exc:
            _fail("SCHEMA_VERSION_UNSUPPORTED", str(exc))

    def migrations(self) -> tuple[tuple[str, str, str], ...]:
        """返回当前 Alembic 版本对应的 ``(revision_id, 描述, applied_at)``。

        Alembic 只记录当前版本号、不保存逐步执行时间，``applied_at`` 恒为空字符串。
        """
        with self._connection() as conn:
            versions = [
                str(row[0]) for row in conn.execute(sa.text("SELECT version_num FROM public.alembic_version"))
            ]
        script_dir = ScriptDirectory.from_config(alembic_config())
        known = {rev.revision: rev for rev in script_dir.walk_revisions()}
        return tuple(
            (version, str(known[version].doc or known[version].message or ""), "")
            for version in sorted(versions)
            if version in known
        )

    @staticmethod
    def _layout_from_row(row: Mapping[str, Any] | None) -> StorageLayout | None:
        if row is None:
            return None
        return StorageLayout(
            row["catalog_store"], row["application_store"], row["session_store"], row["business_store"]
        )

    def stored_storage_layout(self, domain_id: str) -> StorageLayout | None:
        """只读读取已落库的 layout 快照；没有则返回 None，不自动物化写入。"""
        with self._connection() as conn:
            row = (
                conn.execute(sa.select(pt.storage_layout).where(pt.storage_layout.c.domain_id == domain_id))
                .mappings()
                .first()
            )
        return self._layout_from_row(row)

    @staticmethod
    def _insert_audit(conn: sa.Connection, audit: NewControlAudit | None) -> None:
        """在调用方当前写事务里追加一条审计摘要。"""
        if audit is None:
            return
        conn.execute(
            pt.control_audit_log.insert().values(
                occurred_at=_now(),
                actor_subject_id=audit.actor_subject_id,
                action=audit.action,
                workspace_id=audit.workspace_id,
                target_type=audit.target_type,
                target_id=audit.target_id,
                detail_json=json.dumps(dict(audit.detail), ensure_ascii=False, sort_keys=True),
            )
        )

    def audit_summaries(self, workspace_id: str = "", limit: int = 50) -> tuple[ControlAuditSummary, ...]:
        """按 seq 倒序读控制面审计摘要（最新在前）。"""
        if type(limit) is not int or limit < 1 or limit > 200:
            _fail("INPUT_INVALID", "审计摘要 limit 必须在 1..200 之间。")
        stmt = sa.select(pt.control_audit_log)
        if workspace_id:
            stmt = stmt.where(pt.control_audit_log.c.workspace_id == workspace_id)
        stmt = stmt.order_by(pt.control_audit_log.c.seq.desc()).limit(limit)
        with self._connection() as conn:
            rows = conn.execute(stmt).mappings().all()
        return tuple(_audit_from_row(row) for row in rows)

    def save_storage_layout(
        self, domain_id: str, layout: StorageLayout, *, audit: NewControlAudit | None = None
    ) -> None:
        with self._connection(write=True) as conn:
            if (
                conn.execute(sa.select(sa.literal(1)).where(pt.domain.c.domain_id == domain_id)).first()
                is None
            ):
                _fail("NOT_FOUND", "业务域不存在。")
            stmt = pg_insert(pt.storage_layout).values(
                domain_id=domain_id,
                catalog_store=layout.catalog_store,
                application_store=layout.application_store,
                session_store=layout.session_store,
                business_store=layout.business_store,
                layout_version=1,
                updated_at=_now(),
            )
            conn.execute(
                stmt.on_conflict_do_update(
                    index_elements=["domain_id"],
                    set_={
                        "catalog_store": stmt.excluded.catalog_store,
                        "application_store": stmt.excluded.application_store,
                        "session_store": stmt.excluded.session_store,
                        "business_store": stmt.excluded.business_store,
                        "layout_version": stmt.excluded.layout_version,
                        "updated_at": stmt.excluded.updated_at,
                    },
                )
            )
            self._insert_audit(conn, audit)

    def storage_layout(self, domain_id: str, business_store: str) -> StorageLayout:
        domain = self.domain(domain_id)
        existing = self.stored_storage_layout(domain_id)
        if existing is not None:
            return existing
        layout = StorageLayout(domain.catalog_db, domain.app_db, domain.session_db, business_store)
        self.save_storage_layout(domain_id, layout)
        return layout

    def set_member_enabled(
        self, workspace_id: str, subject_id: str, enabled: bool, *, audit: NewControlAudit | None = None
    ) -> None:
        with self._connection(write=True) as conn:
            result = conn.execute(
                pt.workspace_member.update()
                .where(
                    (pt.workspace_member.c.workspace_id == workspace_id)
                    & (pt.workspace_member.c.subject_id == subject_id)
                )
                .values(enabled=bool(enabled))
            )
            if result.rowcount == 0:
                _fail("NOT_FOUND", "workspace member not found")
            self._insert_audit(conn, audit)

    def save_member(self, member: WorkspaceMember, *, audit: NewControlAudit | None = None) -> None:
        with self._connection(write=True) as conn:
            if (
                conn.execute(
                    sa.select(sa.literal(1)).where(pt.workspace.c.workspace_id == member.workspace_id)
                ).first()
                is None
            ):
                _fail("NOT_FOUND", "workspace not found")
            stmt = pg_insert(pt.workspace_member).values(
                workspace_id=member.workspace_id,
                subject_id=member.subject_id,
                role=member.role,
                enabled=bool(member.enabled),
                created_at=member.created_at or _now(),
            )
            conn.execute(
                stmt.on_conflict_do_update(
                    index_elements=["workspace_id", "subject_id"],
                    set_={"role": stmt.excluded.role, "enabled": stmt.excluded.enabled},
                )
            )
            self._insert_audit(conn, audit)

    def member(self, workspace_id: str, subject_id: str) -> WorkspaceMember:
        with self._connection() as conn:
            row = (
                conn.execute(
                    sa.select(pt.workspace_member).where(
                        (pt.workspace_member.c.workspace_id == workspace_id)
                        & (pt.workspace_member.c.subject_id == subject_id)
                    )
                )
                .mappings()
                .first()
            )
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
        w, m = pt.workspace, pt.workspace_member
        stmt = (
            sa.select(w)
            .select_from(w.join(m, m.c.workspace_id == w.c.workspace_id))
            .where(m.c.subject_id == subject_id, m.c.enabled.is_(True), w.c.enabled.is_(True))
            .order_by(w.c.workspace_id)
        )
        with self._connection() as conn:
            rows = conn.execute(stmt).mappings().all()
        return tuple(_workspace_from_row(row) for row in rows)

    def memberships_for_subject(self, subject_id: str) -> tuple[WorkspaceMember, ...]:
        """该主体在启用工作区里的启用成员记录，按 workspace_id 排序（只读，不做角色判断）。"""
        m, w = pt.workspace_member, pt.workspace
        stmt = (
            sa.select(m)
            .select_from(m.join(w, w.c.workspace_id == m.c.workspace_id))
            .where(m.c.subject_id == subject_id, m.c.enabled.is_(True), w.c.enabled.is_(True))
            .order_by(m.c.workspace_id)
        )
        with self._connection() as conn:
            rows = conn.execute(stmt).mappings().all()
        return tuple(
            WorkspaceMember(
                row["workspace_id"], row["subject_id"], row["role"], bool(row["enabled"]), row["created_at"]
            )
            for row in rows
        )

    def members(self, workspace_id: str) -> tuple[WorkspaceMember, ...]:
        with self._connection() as conn:
            rows = (
                conn.execute(
                    sa.select(pt.workspace_member)
                    .where(pt.workspace_member.c.workspace_id == workspace_id)
                    .order_by(pt.workspace_member.c.subject_id)
                )
                .mappings()
                .all()
            )
        return tuple(
            WorkspaceMember(
                row["workspace_id"], row["subject_id"], row["role"], bool(row["enabled"]), row["created_at"]
            )
            for row in rows
        )

    def save_workspace(self, workspace: WorkspaceRecord, *, audit: NewControlAudit | None = None) -> None:
        with self._connection(write=True) as conn:
            stmt = pg_insert(pt.workspace).values(
                workspace_id=workspace.workspace_id,
                name=workspace.name,
                enabled=bool(workspace.enabled),
                created_at=workspace.created_at or _now(),
            )
            conn.execute(
                stmt.on_conflict_do_update(
                    index_elements=["workspace_id"],
                    set_={"name": stmt.excluded.name, "enabled": stmt.excluded.enabled},
                )
            )
            self._insert_audit(conn, audit)

    def workspace(self, workspace_id: str) -> WorkspaceRecord:
        with self._connection() as conn:
            row = (
                conn.execute(sa.select(pt.workspace).where(pt.workspace.c.workspace_id == workspace_id))
                .mappings()
                .first()
            )
        if row is None:
            _fail("NOT_FOUND", "workspace not found")
        return _workspace_from_row(row)

    def workspaces(self) -> tuple[WorkspaceRecord, ...]:
        with self._connection() as conn:
            rows = (
                conn.execute(sa.select(pt.workspace).order_by(pt.workspace.c.workspace_id)).mappings().all()
            )
        return tuple(_workspace_from_row(row) for row in rows)

    def save_domain(self, domain: DomainRecord) -> None:
        """登记或更新一个域。``created_at`` 只在首次写入时生效。"""
        with self._connection(write=True) as conn:
            if (
                conn.execute(
                    sa.select(sa.literal(1)).where(pt.workspace.c.workspace_id == domain.workspace_id)
                ).first()
                is None
            ):
                _fail("NOT_FOUND", "workspace not found")
            stmt = pg_insert(pt.domain).values(
                domain_id=domain.domain_id,
                workspace_id=domain.workspace_id,
                name=domain.name,
                domain_code=domain.domain_code,
                catalog_db=domain.catalog_db,
                app_db=domain.app_db,
                session_db=domain.session_db,
                source_id=domain.source_id,
                principal_set=domain.principal_set,
                cassettes_json=json.dumps(list(domain.cassettes), ensure_ascii=False),
                enabled=bool(domain.enabled),
                created_at=domain.created_at or _now(),
            )
            conn.execute(
                stmt.on_conflict_do_update(
                    index_elements=["domain_id"],
                    set_={
                        "workspace_id": stmt.excluded.workspace_id,
                        "name": stmt.excluded.name,
                        "domain_code": stmt.excluded.domain_code,
                        "catalog_db": stmt.excluded.catalog_db,
                        "app_db": stmt.excluded.app_db,
                        "session_db": stmt.excluded.session_db,
                        "source_id": stmt.excluded.source_id,
                        "principal_set": stmt.excluded.principal_set,
                        "cassettes_json": stmt.excluded.cassettes_json,
                        "enabled": stmt.excluded.enabled,
                    },
                )
            )

    def domain(self, domain_id: str) -> DomainRecord:
        with self._connection() as conn:
            row = (
                conn.execute(sa.select(pt.domain).where(pt.domain.c.domain_id == domain_id))
                .mappings()
                .first()
            )
        if row is None:
            _fail("NOT_FOUND", "业务域不存在。")
        return _domain_from_row(row)

    def domains_for_workspace(
        self, workspace_id: str, subject_id: str, minimum_role: str = "viewer"
    ) -> tuple[DomainRecord, ...]:
        self.authorize_workspace(workspace_id, subject_id, minimum_role)
        with self._connection() as conn:
            rows = (
                conn.execute(
                    sa.select(pt.domain)
                    .where(pt.domain.c.workspace_id == workspace_id)
                    .order_by(pt.domain.c.domain_id)
                )
                .mappings()
                .all()
            )
        return tuple(_domain_from_row(row) for row in rows)

    def domains(self) -> tuple[DomainRecord, ...]:
        with self._connection() as conn:
            rows = conn.execute(sa.select(pt.domain).order_by(pt.domain.c.domain_id)).mappings().all()
        return tuple(_domain_from_row(row) for row in rows)

    def authorize_domain(
        self, workspace_id: str, subject_id: str, domain_id: str, minimum_role: str = "viewer"
    ) -> DomainRecord:
        self.authorize_workspace(workspace_id, subject_id, minimum_role)
        domain = self.domain(domain_id)
        if domain.workspace_id != workspace_id:
            _fail("NOT_FOUND", "业务域不属于指定工作区。")
        return domain

    def delete_domain(self, domain_id: str) -> None:
        """删除域，并连带删除它的数据源连接、扫描任务与差异。"""
        with self._connection(write=True) as conn:
            if (
                conn.execute(sa.select(sa.literal(1)).where(pt.domain.c.domain_id == domain_id)).first()
                is None
            ):
                _fail("NOT_FOUND", "业务域不存在。")
            sources = [
                row[0]
                for row in conn.execute(
                    sa.select(pt.datasource_connection.c.source_id).where(
                        pt.datasource_connection.c.domain_id == domain_id
                    )
                )
            ]
            for source_id in sources:
                referenced = conn.execute(
                    sa.select(sa.literal(1)).where(
                        (pt.domain.c.source_id == source_id) & (pt.domain.c.domain_id != domain_id)
                    )
                ).first()
                if referenced is not None:
                    _fail("SOURCE_REFERENCED", f"数据源 {source_id} 仍被其他业务域引用。")
                self._purge_source(conn, source_id)
            conn.execute(
                pt.datasource_connection.delete().where(pt.datasource_connection.c.domain_id == domain_id)
            )
            conn.execute(pt.storage_layout.delete().where(pt.storage_layout.c.domain_id == domain_id))
            conn.execute(pt.domain.delete().where(pt.domain.c.domain_id == domain_id))

    # -- 数据源连接 --------------------------------------------------------

    def save_connection(
        self, connection: DataSourceConnection, *, audit: NewControlAudit | None = None
    ) -> None:
        """登记或更新连接配置。``created_at`` 只在首次写入时生效。"""
        now = _now()
        with self._connection(write=True) as conn:
            if (
                conn.execute(
                    sa.select(sa.literal(1)).where(pt.domain.c.domain_id == connection.domain_id)
                ).first()
                is None
            ):
                _fail("NOT_FOUND", "数据源所属的业务域不存在。")
            stmt = pg_insert(pt.datasource_connection).values(
                source_id=connection.source_id,
                domain_id=connection.domain_id,
                kind=connection.kind,
                dsn=connection.dsn,
                default_schema=connection.default_schema,
                allowed_schemas_json=json.dumps(list(connection.allowed_schemas), ensure_ascii=False),
                allowed_tables_json=json.dumps(
                    [list(item) for item in connection.allowed_tables], ensure_ascii=False
                ),
                created_at=connection.created_at or now,
                updated_at=connection.updated_at or now,
            )
            conn.execute(
                stmt.on_conflict_do_update(
                    index_elements=["source_id"],
                    set_={
                        "domain_id": stmt.excluded.domain_id,
                        "kind": stmt.excluded.kind,
                        "dsn": stmt.excluded.dsn,
                        "default_schema": stmt.excluded.default_schema,
                        "allowed_schemas_json": stmt.excluded.allowed_schemas_json,
                        "allowed_tables_json": stmt.excluded.allowed_tables_json,
                        "updated_at": stmt.excluded.updated_at,
                    },
                )
            )
            self._insert_audit(conn, audit)

    def connection(self, source_id: str) -> DataSourceConnection:
        """读回含 DSN 的完整记录。只给执行器与扫描用，不给界面。"""
        with self._connection() as conn:
            row = (
                conn.execute(
                    sa.select(pt.datasource_connection).where(
                        pt.datasource_connection.c.source_id == source_id
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            _fail("NOT_FOUND", "数据源不存在。")
        return _connection_from_row(row)

    def connections_for_workspace(
        self, workspace_id: str, subject_id: str
    ) -> tuple[DataSourceConnection, ...]:
        self.authorize_workspace(workspace_id, subject_id, "viewer")
        c, d = pt.datasource_connection, pt.domain
        stmt = (
            sa.select(c)
            .select_from(c.join(d, d.c.domain_id == c.c.domain_id))
            .where(d.c.workspace_id == workspace_id)
            .order_by(c.c.source_id)
        )
        with self._connection() as conn:
            rows = conn.execute(stmt).mappings().all()
        return tuple(_connection_from_row(row) for row in rows)

    def connections(self, domain_id: str = "") -> tuple[DataSourceConnection, ...]:
        stmt = sa.select(pt.datasource_connection)
        if domain_id:
            stmt = stmt.where(pt.datasource_connection.c.domain_id == domain_id)
        stmt = stmt.order_by(pt.datasource_connection.c.source_id)
        with self._connection() as conn:
            rows = conn.execute(stmt).mappings().all()
        return tuple(_connection_from_row(row) for row in rows)

    def delete_connection(self, source_id: str, *, audit: NewControlAudit | None = None) -> None:
        """删除连接，并连带删除它的扫描任务与差异。仍有域引用时拒绝。"""
        with self._connection(write=True) as conn:
            if (
                conn.execute(
                    sa.select(sa.literal(1)).where(pt.datasource_connection.c.source_id == source_id)
                ).first()
                is None
            ):
                _fail("NOT_FOUND", "数据源不存在。")
            if (
                conn.execute(sa.select(sa.literal(1)).where(pt.domain.c.source_id == source_id)).first()
                is not None
            ):
                _fail("SOURCE_REFERENCED", f"数据源 {source_id} 仍被业务域引用。")
            self._purge_source(conn, source_id)
            conn.execute(
                pt.datasource_connection.delete().where(pt.datasource_connection.c.source_id == source_id)
            )
            self._insert_audit(conn, audit)

    @staticmethod
    def _purge_source(conn: sa.Connection, source_id: str) -> None:
        """删掉一个数据源的全部扫描任务与差异。调用方负责事务。"""
        job_ids = sa.select(pt.scan_job.c.job_id).where(pt.scan_job.c.source_id == source_id)
        conn.execute(pt.scan_diff.delete().where(pt.scan_diff.c.job_id.in_(job_ids)))
        conn.execute(pt.scan_job.delete().where(pt.scan_job.c.source_id == source_id))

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
        with self._connection(write=True) as conn:
            if (
                conn.execute(
                    sa.select(sa.literal(1)).where(pt.datasource_connection.c.source_id == source_id)
                ).first()
                is None
            ):
                _fail("NOT_FOUND", "数据源不存在。")
            job_id = conn.execute(
                pt.scan_job.insert()
                .values(
                    source_id=source_id,
                    status=status,
                    started_at=started_at,
                    finished_at=finished_at,
                    fingerprint=fingerprint,
                    structure_json=structure_json,
                    error_code=error_code,
                    error_message=error_message,
                )
                .returning(pt.scan_job.c.job_id)
            ).scalar_one()
        return int(job_id)

    def scan_job(self, job_id: int) -> ScanJob:
        with self._connection() as conn:
            row = (
                conn.execute(sa.select(pt.scan_job).where(pt.scan_job.c.job_id == job_id)).mappings().first()
            )
        if row is None:
            _fail("NOT_FOUND", "扫描任务不存在。")
        return _job_from_row(row)

    def scan_jobs(self, source_id: str = "") -> tuple[ScanJob, ...]:
        """任务列表，最新的在前。"""
        stmt = sa.select(pt.scan_job)
        if source_id:
            stmt = stmt.where(pt.scan_job.c.source_id == source_id)
        stmt = stmt.order_by(pt.scan_job.c.job_id.desc())
        with self._connection() as conn:
            rows = conn.execute(stmt).mappings().all()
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
        """同一事务写入成功扫描任务与全部差异，失败时不留下可应用的孤儿成功任务。"""
        if not source_id.strip() or not started_at.strip():
            _fail("INPUT_INVALID", "source_id 与 started_at 不能为空。")
        seqs = [item.seq for item in diffs]
        if len(seqs) != len(set(seqs)):
            _fail("INPUT_INVALID", "同一次扫描的差异序号不能重复。")
        with self._connection(write=True) as conn:
            if (
                conn.execute(
                    sa.select(sa.literal(1)).where(pt.datasource_connection.c.source_id == source_id)
                ).first()
                is None
            ):
                _fail("NOT_FOUND", "数据源不存在。")
            job_id = int(
                conn.execute(
                    pt.scan_job.insert()
                    .values(
                        source_id=source_id,
                        status="succeeded",
                        started_at=started_at,
                        finished_at=finished_at,
                        fingerprint=fingerprint,
                        structure_json=structure_json,
                    )
                    .returning(pt.scan_job.c.job_id)
                ).scalar_one()
            )
            if diffs:
                conn.execute(
                    pt.scan_diff.insert(),
                    [
                        {
                            "job_id": job_id,
                            "seq": item.seq,
                            "kind": item.kind,
                            "schema_name": item.schema_name,
                            "table_name": item.table_name,
                            "column_name": item.column_name,
                            "detail": item.detail,
                        }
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
        with self._connection(write=True) as conn:
            if conn.execute(sa.select(sa.literal(1)).where(pt.scan_job.c.job_id == job_id)).first() is None:
                _fail("NOT_FOUND", "扫描任务不存在。")
            conn.execute(pt.scan_diff.delete().where(pt.scan_diff.c.job_id == job_id))
            if diffs:
                conn.execute(
                    pt.scan_diff.insert(),
                    [
                        {
                            "job_id": item.job_id,
                            "seq": item.seq,
                            "kind": item.kind,
                            "schema_name": item.schema_name,
                            "table_name": item.table_name,
                            "column_name": item.column_name,
                            "detail": item.detail,
                        }
                        for item in diffs
                    ],
                )

    def scan_diffs(self, job_id: int) -> tuple[ScanDiff, ...]:
        with self._connection() as conn:
            if conn.execute(sa.select(sa.literal(1)).where(pt.scan_job.c.job_id == job_id)).first() is None:
                _fail("NOT_FOUND", "扫描任务不存在。")
            rows = (
                conn.execute(
                    sa.select(pt.scan_diff)
                    .where(pt.scan_diff.c.job_id == job_id)
                    .order_by(pt.scan_diff.c.seq)
                )
                .mappings()
                .all()
            )
        return tuple(_diff_from_row(row) for row in rows)

    def mark_scan_applied(
        self,
        job_id: int,
        applied_at: str = "",
        *,
        _conn: sa.Connection | None = None,
    ) -> None:
        """标记任务已应用到物理目录。只能成功一次，失败的扫描不能应用。

        传入 ``_conn`` 时在调用方事务内执行，使物理目录写入与本标记同一事务提交。
        """
        if _conn is not None:
            self._mark_scan_applied(_conn, job_id, applied_at)
            return
        with self._connection(write=True) as conn:
            self._mark_scan_applied(conn, job_id, applied_at)

    @staticmethod
    def _mark_scan_applied(conn: sa.Connection, job_id: int, applied_at: str) -> None:
        row = conn.execute(
            sa.select(pt.scan_job.c.status, pt.scan_job.c.applied_at).where(pt.scan_job.c.job_id == job_id)
        ).first()
        if row is None:
            _fail("NOT_FOUND", "扫描任务不存在。")
        if row.status != "succeeded":
            _fail("SCAN_JOB_NOT_APPLICABLE", "只有成功的扫描任务才能应用。")
        if row.applied_at:
            _fail("SCAN_JOB_APPLIED", "该扫描任务已经应用过。")
        conn.execute(
            pt.scan_job.update().where(pt.scan_job.c.job_id == job_id).values(applied_at=applied_at or _now())
        )
