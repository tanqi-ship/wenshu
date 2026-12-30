"""Minimal control-plane HTTP contract for workspaces, layouts and migrations."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api.errors import translate
from app.engine.control.errors import ControlError
from app.engine.control.repository import SqliteControlRepository
from app.engine.identity import Identity, IdentityError, IdentityProvider, IdentityRequest
from app.engine.principals import PrincipalError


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
        govern(request)
        # Keep this first slice deliberately small: name comes from a query parameter, no DSN or Scope input.
        name = request.query_params.get("name", "").strip()
        if not name:
            raise ControlError("INPUT_INVALID", "workspace name is required")
        from app.engine.control.models import WorkspaceRecord

        control.save_workspace(WorkspaceRecord(workspace_id, name))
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
        govern(request)
        # The local principal registry is already a trusted governance boundary; member role checks apply to non-local identity binding in the next auth slice.
        control.set_member_enabled(workspace_id, subject_id, enabled)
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
        control.save_member(WorkspaceMember(workspace_id, subject_id, role))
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
