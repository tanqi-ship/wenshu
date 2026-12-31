"""Minimal control-plane HTTP contract for workspaces, layouts and migrations."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api.errors import translate
from app.engine.control.errors import ControlError
from app.engine.control.models import NewControlAudit
from app.engine.control.repository import SqliteControlRepository
from app.engine.identity import Identity, IdentityError, IdentityProvider, IdentityRequest
from app.engine.migration import MigrationError
from app.engine.principals import PrincipalError
from app.engine.query_run_status import empty_status_counts, summarize_query_runs
from app.engine.runtime_migrations import inspect_runtime_stores


def register_control_plane_routes(
    app: FastAPI, *, control: SqliteControlRepository, identity: IdentityProvider
) -> None:
    def resolve(request: Request) -> Identity:
        """身份材料只有请求头；subject、角色与 Scope 一律由服务端解析。"""
        return identity.resolve(IdentityRequest(request.headers))

    def govern(request: Request) -> Identity:
        identity_of = resolve(request)
        if not identity_of.query_principal().can_govern:
            raise PrincipalError("GOVERNANCE_FORBIDDEN", "当前调用方没有语义治理权限。")
        return identity_of

    @app.middleware("http")
    async def control_plane_guard(request: Request, call_next):
        path = request.url.path
        if (
            path == "/api/control/migrations"
            or path == "/api/control/audit-summaries"
            or path == "/api/control/runtime-migrations"
            or path == "/api/control/query-runs"
            or path.startswith("/api/control/member-state")
            or path.startswith("/api/control/workspaces")
            or path.startswith("/api/control/layouts")
        ):
            try:
                govern(request)
            except (PrincipalError, IdentityError, ControlError) as exc:
                error = translate(exc)
                return JSONResponse(status_code=error.status, content=error.body())
        return await call_next(request)

    @app.get("/api/control/migrations")
    def migrations(request: Request):
        govern(request)
        return {
            "migrations": [{"version": v, "name": n, "applied_at": at} for v, n, at in control.migrations()]
        }

    @app.get("/api/control/me/identity")
    def my_identity(request: Request):
        identity_of = resolve(request)
        principal = identity_of.principal
        return {
            "subject_id": identity_of.subject_id,
            # 只给查询身份的标识，不给 Scope、权限值或凭据。
            "principal_id": principal.principal_id if principal is not None else "",
            "memberships": [
                {"workspace_id": m.workspace_id, "role": m.role} for m in identity_of.memberships
            ],
        }

    @app.get("/api/control/me/workspaces")
    def my_workspaces(request: Request):
        identity_of = resolve(request)
        return {
            "subject_id": identity_of.subject_id,
            # 保留 principal_id 键，页面与既有调用方不改。
            "principal_id": identity_of.subject_id,
            "workspaces": [
                {"workspace_id": w.workspace_id, "name": w.name, "enabled": w.enabled}
                for w in control.workspaces_for_subject(identity_of.subject_id)
            ],
        }

    @app.get("/api/control/workspaces")
    def workspaces(request: Request):
        govern(request)
        return {
            "workspaces": [
                {"workspace_id": w.workspace_id, "name": w.name, "enabled": w.enabled}
                for w in control.workspaces()
            ]
        }

    @app.post("/api/control/workspaces/{workspace_id}")
    def save_workspace(workspace_id: str, request: Request):
        identity_of = govern(request)
        # Keep this first slice deliberately small: name comes from a query parameter, no DSN or Scope input.
        name = request.query_params.get("name", "").strip()
        if not name:
            raise ControlError("INPUT_INVALID", "workspace name is required")
        from app.engine.control.models import WorkspaceRecord

        control.save_workspace(
            WorkspaceRecord(workspace_id, name),
            audit=NewControlAudit(
                action="workspace.save",
                actor_subject_id=identity_of.subject_id,
                workspace_id=workspace_id,
                target_type="workspace",
                target_id=workspace_id,
                detail={"enabled": True},
            ),
        )
        return {"workspace": {"workspace_id": workspace_id, "name": name, "enabled": True}}

    @app.get("/api/control/me/datasources")
    def my_datasources(request: Request, workspace_id: str = ""):
        identity_of = resolve(request)
        if workspace_id:
            items = control.connections_for_workspace(workspace_id, identity_of.subject_id)
        else:
            items = tuple(
                item
                for workspace in control.workspaces_for_subject(identity_of.subject_id)
                for item in control.connections_for_workspace(workspace.workspace_id, identity_of.subject_id)
            )
        return {"datasources": [item.public_view() for item in items]}

    @app.get("/api/control/workspaces/{workspace_id}/datasources")
    def workspace_datasources(request: Request, workspace_id: str, subject_id: str):
        govern(request)
        items = control.connections_for_workspace(workspace_id, subject_id)
        return {"datasources": [item.public_view() for item in items]}

    @app.get("/api/control/me/domains")
    def my_domains(request: Request, workspace_id: str = ""):
        identity_of = resolve(request)
        if workspace_id:
            domains = control.domains_for_workspace(workspace_id, identity_of.subject_id)
        else:
            domains = tuple(
                d
                for workspace in control.workspaces_for_subject(identity_of.subject_id)
                for d in control.domains_for_workspace(workspace.workspace_id, identity_of.subject_id)
            )
        return {
            "domains": [
                {"domain_id": d.domain_id, "name": d.name, "domain_code": d.domain_code, "enabled": d.enabled}
                for d in domains
            ]
        }

    @app.get("/api/control/workspaces/{workspace_id}/domains")
    def workspace_domains(request: Request, workspace_id: str, subject_id: str):
        govern(request)
        domains = control.domains_for_workspace(workspace_id, subject_id)
        return {
            "domains": [
                {"domain_id": d.domain_id, "name": d.name, "domain_code": d.domain_code, "enabled": d.enabled}
                for d in domains
            ]
        }

    @app.get("/api/control/workspaces/{workspace_id}/members")
    def members(request: Request, workspace_id: str):
        govern(request)
        return {
            "members": [
                {
                    "workspace_id": m.workspace_id,
                    "subject_id": m.subject_id,
                    "role": m.role,
                    "enabled": m.enabled,
                }
                for m in control.members(workspace_id)
            ]
        }

    @app.post("/api/control/member-state/{workspace_id}/{subject_id}")
    def set_member_enabled(request: Request, workspace_id: str, subject_id: str, enabled: bool = True):
        # 权限策略（ADR-0050）：启停成员与写成员一样要求目标工作区 owner，实时查成员表。
        identity_of = govern(request)
        control.authorize_workspace(workspace_id, identity_of.subject_id, "owner")
        control.set_member_enabled(
            workspace_id,
            subject_id,
            enabled,
            audit=NewControlAudit(
                action="member_state.set",
                actor_subject_id=identity_of.subject_id,
                workspace_id=workspace_id,
                target_type="workspace_member",
                target_id=subject_id,
                detail={"enabled": enabled},
            ),
        )
        return {"workspace_id": workspace_id, "subject_id": subject_id, "enabled": enabled}

    @app.post("/api/control/workspaces/{workspace_id}/members/{subject_id}")
    def save_member(request: Request, workspace_id: str, subject_id: str):
        identity_of = govern(request)
        try:
            control.authorize_workspace(workspace_id, identity_of.subject_id, "owner")
        except ControlError as exc:
            if exc.code != "NOT_FOUND" or control.members(workspace_id):
                raise
            # First member bootstrap remains restricted to an already trusted local governor.
        from app.engine.control.models import WorkspaceMember

        role = request.query_params.get("role", "viewer")
        control.save_member(
            WorkspaceMember(workspace_id, subject_id, role),
            audit=NewControlAudit(
                action="member.save",
                actor_subject_id=identity_of.subject_id,
                workspace_id=workspace_id,
                target_type="workspace_member",
                target_id=subject_id,
                detail={"role": role, "enabled": True},
            ),
        )
        return {
            "member": {"workspace_id": workspace_id, "subject_id": subject_id, "role": role, "enabled": True}
        }

    @app.get("/api/control/workspaces/{workspace_id}/authorize/{subject_id}")
    def authorize_member(request: Request, workspace_id: str, subject_id: str, role: str = "viewer"):
        govern(request)
        member = control.authorize_workspace(workspace_id, subject_id, role)
        return {
            "authorized": True,
            "workspace_id": workspace_id,
            "subject_id": member.subject_id,
            "role": member.role,
        }

    @app.get("/api/control/workspaces/{workspace_id}/domains/{domain_id}/authorize/{subject_id}")
    def authorize_domain(
        request: Request, workspace_id: str, domain_id: str, subject_id: str, role: str = "viewer"
    ):
        govern(request)
        domain = control.authorize_domain(workspace_id, subject_id, domain_id, role)
        return {
            "authorized": True,
            "workspace_id": workspace_id,
            "domain_id": domain.domain_id,
            "subject_id": subject_id,
            "role": role,
        }

    @app.get("/api/control/layouts/{domain_id}")
    def layout(request: Request, domain_id: str):
        govern(request)
        item = control.storage_layout(domain_id, "")
        return {"domain_id": domain_id, "layout": item.public_view()}

    @app.get("/api/control/audit-summaries")
    def audit_summaries(request: Request):
        govern(request)
        workspace_id = request.query_params.get("workspace_id", "")
        raw_limit = request.query_params.get("limit", "50")
        try:
            limit = int(raw_limit)
        except ValueError:
            raise ControlError("INPUT_INVALID", "审计摘要 limit 必须是整数。") from None
        return {
            "audit_summaries": [
                item.public_view() for item in control.audit_summaries(workspace_id=workspace_id, limit=limit)
            ]
        }

    @app.get("/api/control/runtime-migrations")
    def runtime_migrations(request: Request):
        """按目标域的 StorageLayout 只读查看目录/应用/会话库迁移状态（不触发建表）。"""
        govern(request)
        domain_id = request.query_params.get("domain_id", "").strip()
        if not domain_id:
            raise ControlError("INPUT_INVALID", "domain_id 不能为空。")
        item = control.domain(domain_id)
        layout = control.stored_storage_layout(domain_id)
        catalog_store = layout.catalog_store if layout is not None else item.catalog_db
        app_store = layout.application_store if layout is not None else item.app_db
        session_store = layout.session_store if layout is not None else item.session_db
        try:
            stores = inspect_runtime_stores(
                catalog_store=catalog_store,
                application_store=app_store,
                session_store=session_store,
            )
        except MigrationError as exc:
            code = (
                "SCHEMA_VERSION_UNSUPPORTED"
                if exc.code == "SCHEMA_VERSION_UNSUPPORTED"
                else "CONTROL_STORAGE_ERROR"
            )
            raise ControlError(code, str(exc)) from exc
        return {"domain_id": domain_id, "stores": stores}

    @app.get("/api/control/query-runs")
    def query_runs(request: Request):
        """跨域查询运行状态只读索引：按 StorageLayout 读各域 app.sqlite，不在问数热路径双写。"""
        govern(request)
        domain_id = request.query_params.get("domain_id", "").strip()
        raw_limit = request.query_params.get("limit", "20")
        try:
            limit = int(raw_limit)
        except ValueError:
            raise ControlError("INPUT_INVALID", "运行状态 limit 必须是整数。") from None
        if not 1 <= limit <= 200:
            raise ControlError("INPUT_INVALID", "运行状态 limit 必须在 1 到 200 之间。")

        targets = (control.domain(domain_id),) if domain_id else control.domains()
        domains: list[dict] = []
        total_runs = 0
        by_status = empty_status_counts()
        for item in targets:
            layout = control.stored_storage_layout(item.domain_id)
            app_store = layout.application_store if layout is not None else item.app_db
            summary = summarize_query_runs(app_store, limit=limit)
            total_runs += summary["total_runs"]
            for status, count in summary["by_status"].items():
                by_status[status] = by_status.get(status, 0) + count
            domains.append({"domain_id": item.domain_id, **summary})
        return {"total_runs": total_runs, "by_status": by_status, "domains": domains}
