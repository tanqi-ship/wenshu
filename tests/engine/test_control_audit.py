"""B-4 控制面审计摘要与 member-state owner-only（ADR-0050 / ADR-0051）。"""

from __future__ import annotations

import json
import time

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.engine.control import (
    ControlError,
    ControlRepository,
    DomainRecord,
    NewControlAudit,
    WorkspaceMember,
)
from app.engine.identity_binding import MemberBoundIdentityProvider, MemberScopeBinder
from app.engine.identity_jwt import JwtIdentityProvider
from app.engine.scope import RowPolicy, Scope
from app.engine.semantic.bank_mini import TABLE
from scripts.serve import build_app

HEAD = {"X-Principal": "head-office"}
BRANCH = {"X-Principal": "branch-b001"}
SECRET = "control-audit-test-secret-0123456789abcdef-0123456789abcdef-OK"
SECRET_DSN = "postgresql://user:super-secret-dsn-pass@db.internal:5432/bank_prod"


def _local_client(tmp_path, control_url: str):
    paths = {
        "catalog_db": tmp_path / "catalog.sqlite",
        "app_db": tmp_path / "app.sqlite",
        "session_db": tmp_path / "session.sqlite",
        "business_db": tmp_path / "business.sqlite",
        "control_url": control_url,
    }
    client = TestClient(build_app(**paths))
    control = ControlRepository(control_url)
    return client, control, paths


def _jwt_client(tmp_path, control_url: str):
    secret = SECRET
    from app.engine.control.models import WorkspaceRecord

    control = ControlRepository(control_url)
    control.save_workspace(WorkspaceRecord("other", "Other workspace"))
    members = {
        "carol": ("default", "governor"),
        "alice": ("default", "viewer"),
        "henry": ("default", "owner"),
        "dave": ("other", "owner"),
    }
    for subject, (workspace_id, role) in members.items():
        control.save_member(WorkspaceMember(workspace_id, subject, role))
    scopes = {
        "carol": Scope.of([TABLE]),
        "alice": Scope.of([TABLE], row_policies=(RowPolicy(table=TABLE, column="org_no", values=("B001",)),)),
        "henry": Scope.of([TABLE]),
        "dave": Scope.of([TABLE]),
    }
    binder = MemberScopeBinder(control, workspace_id="default", scopes=scopes)
    provider = MemberBoundIdentityProvider(JwtIdentityProvider(key=secret, algorithms=("HS256",)), binder)
    paths = {
        "catalog_db": tmp_path / "catalog.sqlite",
        "app_db": tmp_path / "app.sqlite",
        "session_db": tmp_path / "session.sqlite",
        "business_db": tmp_path / "business.sqlite",
        "control_url": control_url,
    }
    client = TestClient(build_app(**paths, identity=provider))
    return client, control


def _token(subject: str, **claims) -> str:
    now = int(time.time())
    return jwt.encode({"sub": subject, "iat": now, "exp": now + 600, **claims}, SECRET, algorithm="HS256")


def _auth(subject: str, **claims) -> dict[str, str]:
    return {"Authorization": f"Bearer {_token(subject, **claims)}"}


# --- 审计最小留存与原子写入 -------------------------------------------------


def test_audit_summary_model_rejects_sensitive_fields_and_unknown_actions() -> None:
    base = {
        "action": "member.save",
        "actor_subject_id": "head-office",
        "target_type": "workspace_member",
        "target_id": "alice",
    }
    for bad_detail in (
        {"dsn": "postgresql://u:p@h/db"},
        {"sql": "SELECT * FROM t"},
        {"scope": "B001"},
        {"token_hash": "x"},
        {"password_hint": "x"},
        {"nested": {"a": 1}},
        {"note": "x" * 201},
    ):
        with pytest.raises(ControlError) as error:
            NewControlAudit(**base, detail=bad_detail)
        assert error.value.code == "INPUT_INVALID"
    with pytest.raises(ControlError) as error:
        NewControlAudit(**{**base, "action": "custom.arbitrary"})
    assert error.value.code == "INPUT_INVALID"


def test_mutations_and_audit_commit_or_rollback_together(tmp_path, control_repo) -> None:
    repo = control_repo
    repo.save_member(WorkspaceMember("default", "owner-1", "owner"))
    audit = NewControlAudit(
        action="member.save",
        actor_subject_id="owner-1",
        workspace_id="default",
        target_type="workspace_member",
        target_id="m1",
        detail={"role": "viewer", "enabled": True},
    )
    repo.save_member(WorkspaceMember("default", "m1", "viewer"), audit=audit)
    assert len(repo.audit_summaries()) == 1

    # 在审计表上注入写失败：同一事务里的成员写入也必须回滚。
    with repo.engine.begin() as conn:
        conn.execute(
            text(
                "CREATE OR REPLACE FUNCTION fail_audit_insert() RETURNS trigger LANGUAGE plpgsql AS $$"
                " BEGIN RAISE EXCEPTION 'audit insert failure'; END $$;"
            )
        )
        conn.execute(
            text(
                "CREATE TRIGGER fail_audit BEFORE INSERT ON control.control_audit_log"
                " FOR EACH ROW EXECUTE FUNCTION fail_audit_insert()"
            )
        )
    failing_audit = NewControlAudit(
        action="member.save",
        actor_subject_id="owner-1",
        workspace_id="default",
        target_type="workspace_member",
        target_id="m2",
    )
    with pytest.raises(ControlError) as error:
        repo.save_member(WorkspaceMember("default", "m2", "viewer"), audit=failing_audit)
    assert error.value.code == "CONTROL_STORAGE_ERROR"
    with pytest.raises(ControlError) as not_found:
        repo.member("default", "m2")
    assert not_found.value.code == "NOT_FOUND"

    # 已存在的成员启停也一样：审计失败时 enabled 标志回滚到原值。
    with pytest.raises(ControlError):
        repo.set_member_enabled("default", "m1", False, audit=audit)
    assert repo.member("default", "m1").enabled is True
    # 失败的写操作不留审计记录。
    assert len(repo.audit_summaries()) == 1

    with repo.engine.begin() as conn:
        conn.execute(text("DROP TRIGGER fail_audit ON control.control_audit_log"))
    repo.set_member_enabled("default", "m1", False, audit=audit)
    assert repo.member("default", "m1").enabled is False


def test_http_mutations_record_server_derived_actor_and_hide_dsn(tmp_path, pg_platform_url) -> None:
    client, control, _paths = _local_client(tmp_path, pg_platform_url)
    # 引导 owner 成员后加成员、启停、建工作区、增删数据源。
    assert (
        client.post(
            "/api/control/workspaces/default/members/head-office?role=owner", headers=HEAD
        ).status_code
        == 200
    )
    assert (
        client.post("/api/control/workspaces/default/members/alice?role=viewer", headers=HEAD).status_code
        == 200
    )
    assert (
        client.post("/api/control/member-state/default/alice?enabled=false", headers=HEAD).status_code == 200
    )
    assert client.post("/api/control/workspaces/acme?name=Acme", headers=HEAD).status_code == 200

    control.save_domain(
        DomainRecord(
            domain_id="bank-mini",
            name="银行演示域",
            domain_code="bank-mini",
            catalog_db=str(tmp_path / "catalog.sqlite"),
            app_db=str(tmp_path / "app.sqlite"),
            session_db=str(tmp_path / "session.sqlite"),
            source_id="demo-domain",
            principal_set="demo-bank",
        )
    )
    payload = {
        "source_id": "src-audit",
        "domain_id": "bank-mini",
        "kind": "postgresql",
        "dsn": SECRET_DSN,
        "default_schema": "public",
    }
    assert client.post("/api/datasources", json=payload, headers=HEAD).status_code == 200
    assert client.delete("/api/datasources/src-audit", headers=HEAD).status_code == 200

    response = client.get("/api/control/audit-summaries?limit=50", headers=HEAD)
    assert response.status_code == 200
    items = response.json()["audit_summaries"]
    assert [item["action"] for item in items] == [
        "datasource.delete",
        "datasource.save",
        "workspace.save",
        "member_state.set",
        "member.save",
        "member.save",
    ]
    assert all(item["actor_subject_id"] == "head-office" for item in items)
    assert items[0]["workspace_id"] == "default"
    assert items[0]["target_id"] == "src-audit"
    assert items[1]["detail"] == {"kind": "postgresql", "domain_id": "bank-mini"}
    state_item = next(item for item in items if item["action"] == "member_state.set")
    assert state_item["target_id"] == "alice" and state_item["detail"] == {"enabled": False}

    rendered = json.dumps(items, ensure_ascii=False)
    assert "super-secret-dsn-pass" not in rendered and "postgresql://" not in rendered
    with control.engine.connect() as conn:
        stored_details = " ".join(
            row[0] for row in conn.execute(text("SELECT detail_json FROM control.control_audit_log"))
        )
    assert "super-secret-dsn-pass" not in stored_details and "dsn" not in stored_details

    # 工作区过滤、limit 边界与参数错误。
    filtered = client.get("/api/control/audit-summaries?workspace_id=acme", headers=HEAD).json()[
        "audit_summaries"
    ]
    assert len(filtered) == 1 and filtered[0]["workspace_id"] == "acme"
    for bad_limit in ("0", "999", "abc"):
        bad = client.get(f"/api/control/audit-summaries?limit={bad_limit}", headers=HEAD)
        assert bad.status_code == 400 and bad.json()["error"]["code"] == "INPUT_INVALID"


# --- 权限边界：owner-only 与 middleware 先拦 ---------------------------------


def test_member_state_requires_owner_membership_in_local_mode(tmp_path, pg_platform_url) -> None:
    client, control, _paths = _local_client(tmp_path, pg_platform_url)
    # head-office 在成员表里的角色只是 governor（即使本地注册表 can_govern=True）也不能启停。
    control.save_member(WorkspaceMember("default", "head-office", "governor"))
    control.save_member(WorkspaceMember("default", "alice", "viewer"))
    denied = client.post("/api/control/member-state/default/alice?enabled=false", headers=HEAD)
    assert denied.status_code == 403 and denied.json()["error"]["code"] == "WORKSPACE_FORBIDDEN"
    # 非成员查看也走不到隐式放行。
    with pytest.raises(ControlError):
        control.member("default", "nobody")
    assert control.member("default", "alice").enabled is True


def test_member_state_and_audit_middleware_block_before_parameter_validation(
    tmp_path, pg_platform_url
) -> None:
    client, _control, _paths = _local_client(tmp_path, pg_platform_url)
    for response in (
        client.get("/api/control/audit-summaries?limit=abc", headers=BRANCH),
        client.post("/api/control/member-state/default/alice?enabled=not-a-bool", headers=BRANCH),
        client.get("/api/control/runtime-migrations?domain_id=", headers=BRANCH),
    ):
        assert response.status_code == 403, response.text
    assert client.get("/api/control/audit-summaries").status_code == 401
    assert client.get("/api/control/audit-summaries?limit=abc", headers=HEAD).status_code == 400


def test_jwt_member_bound_owner_only_audit_actor_and_token_role_adversarial(
    tmp_path, pg_platform_url
) -> None:
    client, control = _jwt_client(tmp_path, pg_platform_url)

    # 轨道 A 对照：owner 成员 henry 可以启停 alice，且审计 actor 来自 token sub 而非伪造头。
    henry_headers = {**_auth("henry"), "X-Principal": "head-office"}
    ok = client.post("/api/control/member-state/default/alice?enabled=false", headers=henry_headers)
    assert ok.status_code == 200, ok.text
    assert control.member("default", "alice").enabled is False

    # 轨道 B：governor carol（can_govern=True）不能再启停；token 自称 role=owner 也无效。
    for headers in (_auth("carol"), _auth("carol", role="owner")):
        denied = client.post("/api/control/member-state/default/alice?enabled=true", headers=headers)
        assert denied.status_code == 403
    # 别的工作区 owner dave 在绑定工作区无成员权限，同样拒绝。
    assert (
        client.post("/api/control/member-state/default/alice?enabled=true", headers=_auth("dave")).status_code
        == 403
    )
    assert control.member("default", "alice").enabled is False

    audit_view = client.get("/api/control/audit-summaries?workspace_id=default", headers=_auth("henry"))
    assert audit_view.status_code == 200
    rows = audit_view.json()["audit_summaries"]
    assert rows and all(item["action"] == "member_state.set" for item in rows)
    assert all(item["actor_subject_id"] == "henry" for item in rows)
