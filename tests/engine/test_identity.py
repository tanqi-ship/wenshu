"""可信身份适配层（C-13）。

重点：身份只从请求头解析、subject 与角色不来自客户端、没有查询身份时 fail-closed，
以及换掉适配器后 API 层不必再改。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.api.errors import translate
from app.engine.chat import SqliteChatStore
from app.engine.control.models import WorkspaceMember, WorkspaceRecord
from app.engine.control.repository import SqliteControlRepository
from app.engine.datasource.connection import DataSourceConnectionService
from app.engine.datasource.scan import DataSourceScanService
from app.engine.identity import (
    Identity,
    IdentityError,
    IdentityRequest,
    LocalIdentityProvider,
)
from app.engine.principals import Principal, PrincipalError, demo_principals
from app.engine.scope import Scope
from app.engine.semantic.bank_mini import TABLE

HEAD = {"X-Principal": "head-office"}
INTRUDER = {"X-Principal": "intruder"}


# --- 适配器本身 -------------------------------------------------------------


def test_local_provider_gives_subject_principal_and_scope() -> None:
    identity = LocalIdentityProvider(demo_principals(TABLE)).resolve(
        IdentityRequest({"X-Principal": "branch-b001"})
    )
    assert identity.subject_id == "branch-b001"
    principal = identity.query_principal()
    assert principal.principal_id == "branch-b001"
    assert principal.scope.row_policies[0].values == ("B001",)
    # 不给控制库时没有任何工作区成员事实。
    assert identity.memberships == ()
    assert identity.roles() == {}


def test_header_lookup_is_case_insensitive_and_missing_header_is_rejected() -> None:
    provider = LocalIdentityProvider(demo_principals(TABLE))
    assert provider.resolve(IdentityRequest({"x-principal": "head-office"})).subject_id == "head-office"
    for headers in ({}, {"X-Principal": "intruder"}):
        with pytest.raises(PrincipalError) as error:
            provider.resolve(IdentityRequest(headers))
        assert error.value.code == "UNKNOWN_PRINCIPAL"
        # 不把可用标识列给未识别的调用方。
        assert "head-office" not in str(error.value)


def test_memberships_carry_roles_and_drop_disabled_records(tmp_path) -> None:
    control = SqliteControlRepository(tmp_path / "control.sqlite")
    control.save_workspace(WorkspaceRecord("acme", "Acme"))
    control.save_workspace(WorkspaceRecord("closed", "Closed", enabled=False))
    control.save_workspace(WorkspaceRecord("retired", "Retired"))
    control.save_member(WorkspaceMember("default", "head-office", "owner"))
    control.save_member(WorkspaceMember("acme", "head-office", "viewer"))
    control.save_member(WorkspaceMember("closed", "head-office", "owner"))
    control.save_member(WorkspaceMember("retired", "head-office", "governor"))
    control.set_member_enabled("retired", "head-office", False)

    provider = LocalIdentityProvider(demo_principals(TABLE), control=control)
    identity = provider.resolve(IdentityRequest(HEAD))
    # 停用成员与停用工作区都不出现；角色跟着成员记录走。
    assert identity.roles() == {"acme": "viewer", "default": "owner"}
    assert [(m.workspace_id, m.role) for m in identity.memberships] == [
        ("acme", "viewer"),
        ("default", "owner"),
    ]


def test_identity_without_query_principal_fails_closed() -> None:
    identity = Identity(subject_id="service-account")
    with pytest.raises(IdentityError) as error:
        identity.query_principal()
    assert error.value.code == "QUERY_PRINCIPAL_MISSING"
    assert translate(error.value).status == 403


def test_identity_errors_map_to_stable_status() -> None:
    unresolved = translate(IdentityError("IDENTITY_UNRESOLVED", "令牌无效。"))
    assert (unresolved.status, unresolved.code) == (401, "IDENTITY_UNRESOLVED")
    # 凭据细节不回传。
    assert "令牌" not in unresolved.message


# --- HTTP 边界 --------------------------------------------------------------


def _app(tmp_path, identity=None):
    chat = SqliteChatStore(tmp_path / "app.sqlite")
    chat.initialize()
    control = SqliteControlRepository(tmp_path / "control.sqlite")
    control.initialize()
    return create_app(
        # 这些端点不碰查询服务：身份解析发生在任何服务调用之前。
        service=None,
        chat=chat,
        principals=demo_principals(TABLE),
        catalog_revision="bank-mini-v1",
        control=control,
        datasource_connections=DataSourceConnectionService(),
        datasource_scans=DataSourceScanService(control),
        identity=identity,
    )


def test_me_identity_is_server_derived_and_never_exposes_scope(tmp_path) -> None:
    client = TestClient(_app(tmp_path))
    client.post("/api/control/workspaces/default/members/head-office?role=owner", headers=HEAD)

    response = client.get("/api/control/me/identity", headers=HEAD)
    assert response.status_code == 200
    assert response.json() == {
        "subject_id": "head-office",
        "principal_id": "head-office",
        "memberships": [{"workspace_id": "default", "role": "owner"}],
    }
    assert TABLE not in response.text
    assert "row_policies" not in response.text

    # 客户端在查询参数或头里自称的 subject 不生效。
    sneaky = client.get("/api/control/me/identity?subject_id=alice", headers={**HEAD, "X-Subject": "alice"})
    assert sneaky.json()["subject_id"] == "head-office"


def test_unknown_identity_is_rejected_on_every_boundary(tmp_path) -> None:
    client = TestClient(_app(tmp_path))
    for path in ("/api/threads", "/api/control/me/identity", "/api/datasources", "/api/scans"):
        response = client.get(path, headers=INTRUDER)
        assert response.status_code == 401, path
        assert response.json()["error"]["code"] == "UNKNOWN_PRINCIPAL"
    ask = client.post("/api/ask", json={"question": "贷款余额"}, headers=INTRUDER)
    assert ask.status_code == 401


def test_replacing_the_adapter_removes_the_fixed_header(tmp_path) -> None:
    """未来的 JWT/OIDC 适配器形状：只看 Authorization，API 层不用改。"""

    class TokenProvider:
        def resolve(self, request: IdentityRequest) -> Identity:
            if request.header("Authorization") != "Bearer good":
                raise IdentityError("IDENTITY_UNRESOLVED", "令牌无效。")
            return Identity(
                subject_id="alice",
                memberships=(WorkspaceMember("default", "alice", "owner"),),
                principal=Principal("alice", "alice", "Alice", Scope.of([TABLE])),
            )

    client = TestClient(_app(tmp_path, identity=TokenProvider()))
    assert client.get("/api/threads").status_code == 401
    # 固定演示头不再被信任。
    assert client.get("/api/threads", headers=HEAD).status_code == 401

    ok = client.get("/api/threads", headers={"Authorization": "Bearer good"})
    assert ok.status_code == 200
    view = client.get("/api/control/me/identity", headers={"Authorization": "Bearer good"})
    assert view.json()["subject_id"] == "alice"
    assert view.json()["memberships"] == [{"workspace_id": "default", "role": "owner"}]


def test_query_endpoints_reject_identity_without_query_principal(tmp_path) -> None:
    class ServiceAccountProvider:
        def resolve(self, request: IdentityRequest) -> Identity:
            return Identity(subject_id="service-account")

    client = TestClient(_app(tmp_path, identity=ServiceAccountProvider()))
    response = client.get("/api/threads")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "QUERY_PRINCIPAL_MISSING"
