from __future__ import annotations

import sqlite3
from uuid import uuid4

from fastapi.testclient import TestClient

from app.engine.control.models import DataSourceConnection, DomainRecord, WorkspaceMember
from app.engine.control.repository import ControlRepository
from app.platform_db.engine import expected_alembic_heads
from scripts.serve import build_app

HEAD = {"X-Principal": "head-office"}
BRANCH = {"X-Principal": "branch-b001"}


def _app(tmp_path, control_url: str):
    paths = {
        "catalog_db": tmp_path / "catalog.sqlite",
        "app_db": tmp_path / "app.sqlite",
        "session_db": tmp_path / "session.sqlite",
        "business_db": tmp_path / "business.sqlite",
        "control_url": control_url,
    }
    return TestClient(build_app(**paths))


def _domain(repo: ControlRepository, domain_id: str, source_id: str) -> None:
    repo.save_domain(
        DomainRecord(
            domain_id=domain_id,
            name="测试域",
            domain_code="test",
            catalog_db="catalog.sqlite",
            app_db="app.sqlite",
            session_db="session.sqlite",
            source_id=source_id,
            principal_set="demo-bank",
        )
    )


def test_control_plane_routes_expose_migrations_workspaces_and_layout(tmp_path, pg_platform_url):
    client = _app(tmp_path, pg_platform_url)
    migrations = client.get("/api/control/migrations", headers=HEAD)
    assert migrations.status_code == 200
    assert migrations.json()["migrations"][-1]["version"] == expected_alembic_heads()[-1]
    workspaces = client.get("/api/control/workspaces", headers=HEAD)
    assert workspaces.status_code == 200
    assert workspaces.json()["workspaces"][0]["workspace_id"] == "default"
    created = client.post("/api/control/workspaces/acme?name=Acme", headers=HEAD)
    assert created.status_code == 200
    forbidden = client.get("/api/control/workspaces", headers=BRANCH)
    assert forbidden.status_code == 403


def test_control_plane_workspace_members_are_persisted(tmp_path, pg_platform_url):
    client = _app(tmp_path, pg_platform_url)
    repo = ControlRepository(pg_platform_url)
    repo.save_member(WorkspaceMember("default", "head-office", "owner"))
    saved = client.post("/api/control/workspaces/default/members/alice?role=governor", headers=HEAD)
    assert saved.status_code == 200
    listed = client.get("/api/control/workspaces/default/members", headers=HEAD)
    assert listed.json()["members"][0]["subject_id"] == "alice"
    assert listed.json()["members"][0]["role"] == "governor"


def test_control_plane_authorize_member_checks_minimum_role(tmp_path, pg_platform_url):
    client = _app(tmp_path, pg_platform_url)
    client.post("/api/control/workspaces/default/members/alice?role=governor", headers=HEAD)
    ok = client.get("/api/control/workspaces/default/authorize/alice?role=governor", headers=HEAD)
    assert ok.status_code == 200
    assert ok.json()["authorized"] is True
    denied = client.get("/api/control/workspaces/default/authorize/alice?role=owner", headers=HEAD)
    assert denied.status_code == 403


def test_control_plane_domain_authorization_checks_workspace_ownership(tmp_path, pg_platform_url):
    client = _app(tmp_path, pg_platform_url)
    repo = ControlRepository(pg_platform_url)
    repo.save_domain(
        DomainRecord(
            domain_id="bank-mini",
            name="?????",
            domain_code="bank-mini",
            catalog_db=str(tmp_path / "catalog.sqlite"),
            app_db=str(tmp_path / "app.sqlite"),
            session_db=str(tmp_path / "session.sqlite"),
            source_id="demo-domain",
            principal_set="demo-bank",
        )
    )
    client.post("/api/control/workspaces/default/members/alice?role=viewer", headers=HEAD)
    ok = client.get("/api/control/workspaces/default/domains/bank-mini/authorize/alice", headers=HEAD)
    assert ok.status_code == 200
    assert ok.json()["authorized"] is True
    missing = client.get("/api/control/workspaces/other/domains/bank-mini/authorize/alice", headers=HEAD)
    assert missing.status_code == 404


def test_control_plane_workspace_domains_list_only_member_workspace(tmp_path, pg_platform_url):
    client = _app(tmp_path, pg_platform_url)
    repo = ControlRepository(pg_platform_url)
    repo.save_domain(
        DomainRecord(
            domain_id="bank-mini",
            name="?????",
            domain_code="bank-mini",
            catalog_db=str(tmp_path / "catalog.sqlite"),
            app_db=str(tmp_path / "app.sqlite"),
            session_db=str(tmp_path / "session.sqlite"),
            source_id="demo-domain",
            principal_set="demo-bank",
        )
    )
    client.post("/api/control/workspaces/default/members/alice?role=viewer", headers=HEAD)
    listed = client.get("/api/control/workspaces/default/domains?subject_id=alice", headers=HEAD)
    assert listed.status_code == 200
    assert listed.json()["domains"][0]["domain_id"] == "bank-mini"
    assert "catalog_db" not in listed.text


def test_control_plane_workspace_datasources_hide_dsn(tmp_path, pg_platform_url):
    client = _app(tmp_path, pg_platform_url)
    repo = ControlRepository(pg_platform_url)
    repo.save_domain(
        DomainRecord(
            domain_id="bank-mini",
            name="?????",
            domain_code="bank-mini",
            catalog_db=str(tmp_path / "catalog.sqlite"),
            app_db=str(tmp_path / "app.sqlite"),
            session_db=str(tmp_path / "session.sqlite"),
            source_id="demo-domain",
            principal_set="demo-bank",
        )
    )
    repo.save_connection(
        DataSourceConnection(
            source_id="demo-domain",
            domain_id="bank-mini",
            kind="sqlite",
            dsn=str(tmp_path / "business.sqlite"),
        )
    )
    client.post("/api/control/workspaces/default/members/alice?role=viewer", headers=HEAD)
    response = client.get("/api/control/workspaces/default/datasources?subject_id=alice", headers=HEAD)
    assert response.status_code == 200
    assert response.json()["datasources"][0]["dsn_present"] is True
    assert "business.sqlite" not in response.text


def test_control_plane_me_workspaces_uses_server_principal_identity(tmp_path, pg_platform_url):
    client = _app(tmp_path, pg_platform_url)
    client.post("/api/control/workspaces/default/members/head-office?role=owner", headers=HEAD)
    response = client.get("/api/control/me/workspaces", headers=HEAD)
    assert response.status_code == 200
    assert response.json()["principal_id"] == "head-office"
    assert response.json()["workspaces"][0]["workspace_id"] == "default"


def test_datasource_mutation_requires_workspace_governor_when_members_exist(tmp_path, pg_platform_url):
    client = _app(tmp_path, pg_platform_url)
    repo = ControlRepository(pg_platform_url)
    repo.save_domain(
        DomainRecord(
            domain_id="bank-mini",
            name="?????",
            domain_code="bank-mini",
            catalog_db=str(tmp_path / "catalog.sqlite"),
            app_db=str(tmp_path / "app.sqlite"),
            session_db=str(tmp_path / "session.sqlite"),
            source_id="demo-domain",
            principal_set="demo-bank",
        )
    )
    repo.save_member(WorkspaceMember("default", "head-office", "viewer"))
    payload = {
        "source_id": "s1",
        "domain_id": "bank-mini",
        "kind": "sqlite",
        "dsn": str(tmp_path / "b.sqlite"),
    }
    denied = client.post("/api/datasources", json=payload, headers=HEAD)
    assert denied.status_code == 403


def test_control_plane_me_resource_lists_derive_subject_from_principal(tmp_path, pg_platform_url):
    client = _app(tmp_path, pg_platform_url)
    repo = ControlRepository(pg_platform_url)
    repo.save_domain(
        DomainRecord(
            domain_id="bank-mini",
            name="?????",
            domain_code="bank-mini",
            catalog_db=str(tmp_path / "catalog.sqlite"),
            app_db=str(tmp_path / "app.sqlite"),
            session_db=str(tmp_path / "session.sqlite"),
            source_id="demo-domain",
            principal_set="demo-bank",
        )
    )
    repo.save_connection(
        DataSourceConnection(
            source_id="demo-domain",
            domain_id="bank-mini",
            kind="sqlite",
            dsn=str(tmp_path / "business.sqlite"),
        )
    )
    repo.save_member(WorkspaceMember("default", "head-office", "owner"))
    domains = client.get("/api/control/me/domains", headers=HEAD)
    datasources = client.get("/api/control/me/datasources", headers=HEAD)
    assert domains.status_code == 200 and domains.json()["domains"][0]["domain_id"] == "bank-mini"
    assert (
        datasources.status_code == 200 and datasources.json()["datasources"][0]["source_id"] == "demo-domain"
    )


def test_control_plane_disabled_member_loses_workspace_access(tmp_path, pg_platform_url):
    client = _app(tmp_path, pg_platform_url)
    # member-state 收紧为 owner-only：先经 C-8 引导写入 owner，再由 owner 添加/启停成员。
    owner = client.post("/api/control/workspaces/default/members/head-office?role=owner", headers=HEAD)
    assert owner.status_code == 200
    added = client.post("/api/control/workspaces/default/members/alice?role=viewer", headers=HEAD)
    assert added.status_code == 200
    disabled = client.post("/api/control/member-state/default/alice?enabled=false", headers=HEAD)
    assert disabled.status_code == 200
    listed = client.get("/api/control/workspaces/default/domains?subject_id=alice", headers=HEAD)
    assert listed.status_code == 403


def test_chat_page_links_to_datasource_page_for_governance_users(tmp_path, pg_platform_url):
    client = _app(tmp_path, pg_platform_url)
    page = client.get("/")
    assert "/datasources" in page.text
    assert "/datasources" in page.text
    scan_page = client.get("/scans")
    assert scan_page.status_code == 200
    assert "扫描只读取数据库结构" in scan_page.text


def test_datasource_list_hides_dsn_and_sqlite_probe(tmp_path, pg_platform_url):
    client = _app(tmp_path, pg_platform_url)
    repo = ControlRepository(pg_platform_url)
    source_id = f"test-source-{uuid4().hex}"
    domain_id = f"test-domain-{uuid4().hex}"
    _domain(repo, domain_id, source_id)
    dsn = str(tmp_path / "business.sqlite")
    with sqlite3.connect(dsn) as database:
        database.execute("CREATE TABLE sample (id INTEGER)")
    payload = {"source_id": source_id, "domain_id": domain_id, "kind": "sqlite", "dsn": dsn}

    saved = client.post("/api/datasources", json=payload, headers=HEAD)
    assert saved.status_code == 200
    assert "dsn" not in saved.json()["datasource"]
    assert dsn not in saved.text

    listed = client.get("/api/datasources", headers=HEAD)
    assert listed.status_code == 200
    assert listed.json()["datasources"][-1]["dsn_present"] is True
    assert dsn not in listed.text

    tested = client.post(f"/api/datasources/{source_id}/test", headers=HEAD)
    assert tested.status_code == 200
    assert tested.json()["probe"]["current_schema"] == "main"
    assert dsn not in tested.text


def test_datasource_governance_is_checked_before_invalid_body(tmp_path, pg_platform_url):
    client = _app(tmp_path, pg_platform_url)
    response = client.post("/api/datasources", json={"invalid": 1}, headers=BRANCH)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "GOVERNANCE_FORBIDDEN"


def test_datasource_delete_rejects_referenced_source(tmp_path, pg_platform_url):
    client = _app(tmp_path, pg_platform_url)
    repo = ControlRepository(pg_platform_url)
    source_id = f"test-source-{uuid4().hex}"
    domain_id = f"test-domain-{uuid4().hex}"
    _domain(repo, domain_id, source_id)
    connection = DataSourceConnection(
        source_id=source_id,
        domain_id=domain_id,
        kind="sqlite",
        dsn=str(tmp_path / "business.sqlite"),
    )
    repo.save_connection(connection)

    response = client.delete(f"/api/datasources/{source_id}", headers=HEAD)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "SOURCE_REFERENCED"
    assert connection.dsn not in response.text
