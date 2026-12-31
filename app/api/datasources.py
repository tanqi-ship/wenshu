"""数据源注册与连接测试 HTTP 端点。"""

from __future__ import annotations

from fastapi import FastAPI, Request
from pydantic import BaseModel, Field

from app.engine.control.models import DataSourceConnection, DomainRecord, NewControlAudit
from app.engine.control.repository import SqliteControlRepository
from app.engine.datasource.connection import DataSourceConnectionService
from app.engine.identity import IdentityProvider, IdentityRequest


class DataSourceRequest(BaseModel):
    source_id: str
    domain_id: str
    kind: str
    dsn: str
    default_schema: str = ""
    allowed_schemas: list[str] = Field(default_factory=list)
    allowed_tables: list[tuple[str, str]] = Field(default_factory=list)


def _connection(payload: DataSourceRequest) -> DataSourceConnection:
    return DataSourceConnection(
        source_id=payload.source_id.strip(),
        domain_id=payload.domain_id.strip(),
        kind=payload.kind.strip(),
        dsn=payload.dsn,
        default_schema=payload.default_schema.strip(),
        allowed_schemas=tuple(item.strip() for item in payload.allowed_schemas),
        allowed_tables=tuple((item[0].strip(), item[1].strip()) for item in payload.allowed_tables),
    )


def _authorize_domain_resource(
    control: SqliteControlRepository, domain_id: str, principal_id: str, role: str = "governor"
) -> DomainRecord:
    domain = control.domain(domain_id)
    members = control.members(domain.workspace_id)
    if members:
        control.authorize_domain(domain.workspace_id, principal_id, domain_id, role)
    return domain


def register_datasource_routes(
    app: FastAPI,
    *,
    control: SqliteControlRepository,
    connections: DataSourceConnectionService,
    identity: IdentityProvider,
) -> None:
    def subject_of(request: Request) -> str:
        """主体由可信身份解析得到，不接受客户端在头或参数里自称的 subject。"""
        return identity.resolve(IdentityRequest(request.headers)).subject_id

    @app.get("/api/datasources")
    def list_datasources(request: Request) -> dict[str, object]:
        subject_of(request)
        return {"datasources": [item.public_view() for item in control.connections()]}

    @app.post("/api/datasources")
    def save_datasource(payload: DataSourceRequest, request: Request) -> dict[str, object]:
        item = _connection(payload)
        identity_of = identity.resolve(IdentityRequest(request.headers))
        domain = _authorize_domain_resource(control, item.domain_id, identity_of.subject_id, "governor")
        control.save_connection(
            item,
            audit=NewControlAudit(
                action="datasource.save",
                actor_subject_id=identity_of.subject_id,
                workspace_id=domain.workspace_id,
                target_type="datasource",
                target_id=item.source_id,
                detail={"kind": item.kind, "domain_id": item.domain_id},
            ),
        )
        return {"datasource": item.public_view()}

    @app.delete("/api/datasources/{source_id}")
    def delete_datasource(source_id: str, request: Request) -> dict[str, object]:
        item = control.connection(source_id)
        identity_of = identity.resolve(IdentityRequest(request.headers))
        domain = _authorize_domain_resource(control, item.domain_id, identity_of.subject_id, "governor")
        control.delete_connection(
            item.source_id,
            audit=NewControlAudit(
                action="datasource.delete",
                actor_subject_id=identity_of.subject_id,
                workspace_id=domain.workspace_id,
                target_type="datasource",
                target_id=item.source_id,
                detail={"kind": item.kind, "domain_id": item.domain_id},
            ),
        )
        return {"deleted": item.source_id}

    @app.post("/api/datasources/{source_id}/test")
    def test_datasource(source_id: str, request: Request) -> dict[str, object]:
        item = control.connection(source_id)
        _authorize_domain_resource(control, item.domain_id, subject_of(request), "viewer")
        probe = connections.probe(item)
        return {"source_id": source_id, "probe": probe.public_view()}
