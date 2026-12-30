"""Minimal control-plane HTTP contract for workspaces, layouts and migrations."""

from __future__ import annotations

from typing import Annotated

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from app.api.errors import translate
from app.engine.control.errors import ControlError
from app.engine.control.repository import SqliteControlRepository
from app.engine.principals import PrincipalError, PrincipalRegistry

PrincipalHeader = Annotated[str, Header()]
SubjectHeader = Annotated[str, Header(alias="X-Subject")]


def register_control_plane_routes(
    app: FastAPI, *, control: SqliteControlRepository, principals: PrincipalRegistry
) -> None:
    def govern(value: str):
        principal = principals.resolve(value)
        if not principal.can_govern:
            raise PrincipalError("GOVERNANCE_FORBIDDEN", "???????????????")
        return principal

    @app.middleware("http")
    async def control_plane_guard(request: Request, call_next):
        path = request.url.path
        if (
            path == "/api/control/migrations"
            or path.startswith("/api/control/workspaces")
            or path.startswith("/api/control/layouts")
        ):
            try:
                govern(request.headers.get("x-principal", ""))
            except (PrincipalError, ControlError) as exc:
                status = 401 if isinstance(exc, PrincipalError) and exc.code == "UNKNOWN_PRINCIPAL" else 403
                error = translate(exc)
                return JSONResponse(status_code=status, content=error.body())
        return await call_next(request)

    @app.get("/api/control/migrations")
    def migrations(x_principal: PrincipalHeader = ""):
        govern(x_principal)
        return {
            "migrations": [{"version": v, "name": n, "applied_at": at} for v, n, at in control.migrations()]
        }

    @app.get("/api/control/me/workspaces")
    def my_workspaces(x_principal: PrincipalHeader = ""):
        principal = principals.resolve(x_principal)
        return {
            "principal_id": principal.principal_id,
            "workspaces": [
                {"workspace_id": w.workspace_id, "name": w.name, "enabled": w.enabled}
                for w in control.workspaces_for_subject(principal.principal_id)
            ],
        }

    @app.get("/api/control/workspaces")
    def workspaces(x_principal: PrincipalHeader = ""):
        govern(x_principal)
        return {
            "workspaces": [
                {"workspace_id": w.workspace_id, "name": w.name, "enabled": w.enabled}
                for w in control.workspaces()
            ]
        }

    @app.post("/api/control/workspaces/{workspace_id}")
    def save_workspace(workspace_id: str, request: Request, x_principal: PrincipalHeader = ""):
        govern(x_principal)
        # Keep this first slice deliberately small: name comes from a query parameter, no DSN or Scope input.
        name = request.query_params.get("name", "").strip()
        if not name:
            raise ControlError("INPUT_INVALID", "workspace name is required")
        from app.engine.control.models import WorkspaceRecord

        control.save_workspace(WorkspaceRecord(workspace_id, name))
        return {"workspace": {"workspace_id": workspace_id, "name": name, "enabled": True}}

    @app.get("/api/control/me/datasources")
    def my_datasources(workspace_id: str = "", x_principal: PrincipalHeader = ""):
        principal = principals.resolve(x_principal)
        if workspace_id:
            items = control.connections_for_workspace(workspace_id, principal.principal_id)
        else:
            items = tuple(
                item
                for workspace in control.workspaces_for_subject(principal.principal_id)
                for item in control.connections_for_workspace(workspace.workspace_id, principal.principal_id)
            )
        return {"datasources": [item.public_view() for item in items]}

    @app.get("/api/control/workspaces/{workspace_id}/datasources")
    def workspace_datasources(workspace_id: str, subject_id: str, x_principal: PrincipalHeader = ""):
        govern(x_principal)
        items = control.connections_for_workspace(workspace_id, subject_id)
        return {"datasources": [item.public_view() for item in items]}

    @app.get("/api/control/me/domains")
    def my_domains(workspace_id: str = "", x_principal: PrincipalHeader = ""):
        principal = principals.resolve(x_principal)
        if workspace_id:
            domains = control.domains_for_workspace(workspace_id, principal.principal_id)
        else:
            domains = tuple(
                d
                for workspace in control.workspaces_for_subject(principal.principal_id)
                for d in control.domains_for_workspace(workspace.workspace_id, principal.principal_id)
            )
        return {
            "domains": [
                {"domain_id": d.domain_id, "name": d.name, "domain_code": d.domain_code, "enabled": d.enabled}
                for d in domains
            ]
        }

    @app.get("/api/control/workspaces/{workspace_id}/domains")
    def workspace_domains(workspace_id: str, subject_id: str, x_principal: PrincipalHeader = ""):
        govern(x_principal)
        domains = control.domains_for_workspace(workspace_id, subject_id)
        return {
            "domains": [
                {"domain_id": d.domain_id, "name": d.name, "domain_code": d.domain_code, "enabled": d.enabled}
                for d in domains
            ]
        }

    @app.get("/api/control/workspaces/{workspace_id}/members")
    def members(workspace_id: str, x_principal: PrincipalHeader = ""):
        govern(x_principal)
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
    def set_member_enabled(
        workspace_id: str, subject_id: str, enabled: bool = True, x_principal: PrincipalHeader = ""
    ):
        govern(x_principal)
        # The local principal registry is already a trusted governance boundary; member role checks apply to non-local identity binding in the next auth slice.
        control.set_member_enabled(workspace_id, subject_id, enabled)
        return {"workspace_id": workspace_id, "subject_id": subject_id, "enabled": enabled}

    @app.post("/api/control/workspaces/{workspace_id}/members/{subject_id}")
    def save_member(workspace_id: str, subject_id: str, request: Request, x_principal: PrincipalHeader = ""):
        principal = govern(x_principal)
        try:
            control.authorize_workspace(workspace_id, principal.principal_id, "owner")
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
    def authorize_member(
        workspace_id: str, subject_id: str, role: str = "viewer", x_principal: PrincipalHeader = ""
    ):
        govern(x_principal)
        member = control.authorize_workspace(workspace_id, subject_id, role)
        return {
            "authorized": True,
            "workspace_id": workspace_id,
            "subject_id": member.subject_id,
            "role": member.role,
        }

    @app.get("/api/control/workspaces/{workspace_id}/domains/{domain_id}/authorize/{subject_id}")
    def authorize_domain(
        workspace_id: str,
        domain_id: str,
        subject_id: str,
        role: str = "viewer",
        x_principal: PrincipalHeader = "",
    ):
        govern(x_principal)
        domain = control.authorize_domain(workspace_id, subject_id, domain_id, role)
        return {
            "authorized": True,
            "workspace_id": workspace_id,
            "domain_id": domain.domain_id,
            "subject_id": subject_id,
            "role": role,
        }

    @app.get("/api/control/layouts/{domain_id}")
    def layout(domain_id: str, x_principal: PrincipalHeader = ""):
        govern(x_principal)
        item = control.storage_layout(domain_id, "")
        return {"domain_id": domain_id, "layout": item.public_view()}
