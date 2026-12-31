from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.engine.control.errors import ControlError
from app.engine.control.models import DataSourceConnection, DomainRecord
from app.engine.control.repository import ControlRepository
from app.engine.datasource.scan import DataSourceScanService
from app.engine.semantic.physical import PgPhysicalRepository
from app.platform_db.namespace import namespace_for_locator
from scripts.serve import build_app


def _setup(tmp_path, control_url: str, *, dsn: str) -> tuple[ControlRepository, str]:
    control = ControlRepository(control_url)
    control.initialize()
    source_id = "source-1"
    control.save_domain(
        DomainRecord(
            domain_id="domain-1",
            name="测试域",
            domain_code="test",
            catalog_db=str(tmp_path / "catalog.sqlite"),
            app_db=str(tmp_path / "app.sqlite"),
            session_db=str(tmp_path / "session.sqlite"),
            source_id=source_id,
            principal_set="demo-bank",
        )
    )
    control.save_connection(
        DataSourceConnection(
            source_id=source_id,
            domain_id="domain-1",
            kind="sqlite",
            dsn=dsn,
            default_schema="main",
        )
    )
    return control, source_id


def test_scan_records_diff_without_changing_physical_catalog(tmp_path, pg_platform_url) -> None:
    business = tmp_path / "business.sqlite"
    with sqlite3.connect(business) as database:
        database.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, name TEXT)")
    control, source_id = _setup(tmp_path, pg_platform_url, dsn=str(business))
    service = DataSourceScanService(control)

    job_id = service.scan(source_id)
    job = control.scan_job(job_id)
    assert job.status == "succeeded"
    assert job.applied_at == ""
    assert [item.kind for item in control.scan_diffs(job_id)] == ["table_added"]
    assert not PgPhysicalRepository(
        control.engine, namespace=namespace_for_locator(tmp_path / "catalog.sqlite")
    ).sources()

    service.apply(job_id)
    physical = PgPhysicalRepository(
        control.engine, namespace=namespace_for_locator(tmp_path / "catalog.sqlite")
    )
    assert physical.load_tables(source_id)[0].name == "sample"
    with pytest.raises(ControlError, match="应用过"):
        service.apply(job_id)


def test_scan_failure_is_stable_and_does_not_echo_dsn(tmp_path, pg_platform_url) -> None:
    dsn = str(tmp_path / "missing.sqlite")
    control, source_id = _setup(tmp_path, pg_platform_url, dsn=dsn)
    job_id = DataSourceScanService(control).scan(source_id)
    job = control.scan_job(job_id)
    assert job.status == "failed"
    assert job.error_message == "业务库不可用。"
    assert dsn not in job.error_message


def test_scan_api_is_governed_and_returns_diffs(tmp_path, pg_platform_url) -> None:
    business = tmp_path / "business.sqlite"
    with sqlite3.connect(business) as database:
        database.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY)")
    _control, source_id = _setup(tmp_path, pg_platform_url, dsn=str(business))
    client = TestClient(
        build_app(
            catalog_db=tmp_path / "app-catalog.sqlite",
            app_db=tmp_path / "app.sqlite",
            session_db=tmp_path / "session.sqlite",
            business_db=tmp_path / "demo-business.sqlite",
            control_url=pg_platform_url,
        )
    )
    response = client.post(f"/api/scans?source_id={source_id}", headers={"X-Principal": "head-office"})
    assert response.status_code == 200
    job_id = response.json()["job_id"]
    detail = client.get(f"/api/scans/{job_id}", headers={"X-Principal": "head-office"})
    assert detail.status_code == 200
    assert detail.json()["diffs"][0]["kind"] == "table_added"
    denied = client.post("/api/scans?source_id=missing", headers={"X-Principal": "branch-b001"})
    assert denied.status_code == 403
