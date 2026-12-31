"""数据源扫描真实库集成（Chinook PostgreSQL）。

用例标记 ``db``，没有 ``WENSHU_CHINOOK_DATABASE_URL`` 时明确 skip；
真实扫描是人工验收步骤，不进入默认 CI（ADR-0006）。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.engine.control.models import DataSourceConnection, DomainRecord
from app.engine.control.repository import ControlRepository
from app.engine.datasource.scan import DataSourceScanService
from app.engine.datasource.structure import (
    fingerprint,
    snapshot_from_catalog,
    snapshot_from_postgres,
)
from app.engine.semantic.physical import PgPhysicalRepository
from app.engine.semantic.postgres_physical import probe_database, scan_postgres
from app.platform_db.namespace import namespace_for_locator

DSN_ENV = "WENSHU_CHINOOK_DATABASE_URL"
DSN = os.environ.get(DSN_ENV, "")

needs_dsn = pytest.mark.skipif(not DSN, reason=f"未提供 {DSN_ENV}；真实 PostgreSQL 未运行")


def _setup(tmp_path: Path, control_url: str) -> tuple[ControlRepository, str]:
    control = ControlRepository(control_url)
    control.initialize()
    source_id = "chinook-postgresql"
    control.save_domain(
        DomainRecord(
            domain_id="chinook",
            name="Chinook",
            domain_code="chinook",
            catalog_db=str(tmp_path / "catalog.sqlite"),
            app_db=str(tmp_path / "app.sqlite"),
            session_db=str(tmp_path / "session.sqlite"),
            source_id=source_id,
            principal_set="chinook",
        )
    )
    control.save_connection(
        DataSourceConnection(
            source_id=source_id,
            domain_id="chinook",
            kind="postgresql",
            dsn=DSN,
            default_schema="public",
        )
    )
    return control, source_id


@pytest.mark.db
@needs_dsn
def test_real_scan_reports_fingerprint_consistent_with_scan_chinook() -> None:
    from scripts.scan_chinook import _build_report

    identity = probe_database(DSN)
    schemas = (identity.current_schema,)
    result = scan_postgres(DSN, schemas=schemas)
    report = _build_report(
        source_id="chinook-postgresql",
        identity=identity,
        schemas=schemas,
        result=result,
    )
    snapshot = snapshot_from_postgres(result)
    assert report["fingerprint"] == fingerprint(snapshot)
    assert report["tables"] == snapshot["tables"]
    assert report["foreign_keys"] == snapshot["foreign_keys"]
    assert report["evidence"] == snapshot["evidence"]


@pytest.mark.db
@needs_dsn
def test_real_scan_apply_then_rescan_has_no_diffs(tmp_path: Path, pg_platform_url: str) -> None:
    control, source_id = _setup(tmp_path, pg_platform_url)
    service = DataSourceScanService(control)

    job_id = service.scan(source_id)
    job = control.scan_job(job_id)
    assert job.status == "succeeded", job.error_message
    # 全新目录：每张表都应记为 table_added，扫描本身不写物理目录。
    snapshot = json.loads(job.structure_json)
    expected_tables = {f"{item['schema']}.{item['table']}" for item in snapshot["tables"]}
    added = {
        f"{diff.schema_name}.{diff.table_name}"
        for diff in control.scan_diffs(job_id)
        if diff.kind == "table_added"
    }
    assert added == expected_tables
    assert not PgPhysicalRepository(
        control.engine, namespace=namespace_for_locator(tmp_path / "catalog.sqlite")
    ).sources()

    service.apply(job_id)
    physical = PgPhysicalRepository(
        control.engine, namespace=namespace_for_locator(tmp_path / "catalog.sqlite")
    )
    tables = physical.load_tables(source_id)
    keys = physical.load_keys(source_id)
    evidence = physical.load_evidence(source_id)
    applied = snapshot_from_catalog(tables, keys, evidence)
    assert {f"{item['schema']}.{item['table']}" for item in applied["tables"]} == expected_tables
    assert {table.name for table in tables}  # 非空：应用确实写入了表

    # 应用后重新扫描：结构未变，差异应为空。
    second_id = service.scan(source_id)
    second = control.scan_job(second_id)
    assert second.status == "succeeded", second.error_message
    assert second.fingerprint == job.fingerprint
    assert control.scan_diffs(second_id) == ()
