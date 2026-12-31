"""控制注册表仓储（产品化子项目 A 批次 1）。

重点：schema 版本、CRUD 与删除保护、扫描任务与差异的原子写入，以及 DSN 不外泄。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from app.engine.control import (
    ControlError,
    DataSourceConnection,
    DomainRecord,
    ScanDiff,
    ScanJob,
    SqliteControlRepository,
    StorageLayout,
    WorkspaceMember,
    WorkspaceRecord,
)

SECRET = "postgresql://user:super-secret@localhost:5432/chinook"


@pytest.fixture
def repo(tmp_path) -> SqliteControlRepository:
    return SqliteControlRepository(tmp_path / "control.sqlite")


def _domain(domain_id: str = "chinook", **overrides) -> DomainRecord:
    base = {
        "domain_id": domain_id,
        "name": "Chinook",
        "domain_code": "chinook",
        "catalog_db": f"build/{domain_id}/catalog.sqlite",
        "app_db": f"build/{domain_id}/app.sqlite",
        "session_db": f"build/{domain_id}/session.sqlite",
        "source_id": f"{domain_id}-postgresql",
        "principal_set": "chinook",
    }
    base.update(overrides)
    return DomainRecord(**base)


def _connection(
    source_id: str = "chinook-postgresql", domain_id: str = "chinook", **overrides
) -> DataSourceConnection:
    base = {
        "source_id": source_id,
        "domain_id": domain_id,
        "kind": "postgresql",
        "dsn": SECRET,
        "default_schema": "public",
    }
    base.update(overrides)
    return DataSourceConnection(**base)


def _seed(repo: SqliteControlRepository) -> None:
    repo.save_domain(_domain())
    repo.save_connection(_connection())


# --- 初始化与版本 -----------------------------------------------------------


def test_initialize_is_idempotent(repo) -> None:
    repo.initialize()
    repo.initialize()
    assert repo.domains() == ()
    assert [(item.workspace_id, item.name, item.enabled) for item in repo.workspaces()] == [
        ("default", "Default workspace", True)
    ]
    assert [(version, name) for version, name, _ in repo.migrations()] == [
        (2, "workspace_ownership"),
        (3, "storage_layout"),
        (4, "workspace_members"),
        (5, "control_audit_summary"),
    ]


def test_storage_layout_is_persisted_and_reused(repo) -> None:
    repo.save_domain(_domain())
    first = repo.storage_layout("chinook", "build/chinook/business.sqlite")
    repo.save_storage_layout(
        "chinook",
        StorageLayout("catalog-v2", "app-v2", "session-v2", "business-v2"),
    )
    assert repo.storage_layout("chinook", "ignored-business.sqlite") == StorageLayout(
        "catalog-v2", "app-v2", "session-v2", "business-v2"
    )
    assert first != repo.storage_layout("chinook", "ignored-business.sqlite")


def test_storage_layout_is_explicit_and_rejects_business_store_collision(repo) -> None:
    repo.save_domain(_domain())
    layout = repo.storage_layout("chinook", "build/chinook/business.sqlite")
    assert layout.business_store == "build/chinook/business.sqlite"
    repo.save_storage_layout(
        "chinook", StorageLayout("catalog", "app", "session", "build/chinook/catalog.sqlite")
    )
    with pytest.raises(ControlError) as error:
        repo.save_storage_layout("chinook", StorageLayout("catalog", "app", "session", "catalog"))
    assert error.value.code == "INPUT_INVALID"


def test_workspace_member_role_authorization_is_deterministic(repo):
    repo.save_member(WorkspaceMember("default", "alice", "governor"))
    assert repo.member("default", "alice").role == "governor"
    assert repo.authorize_workspace("default", "alice", "viewer").subject_id == "alice"
    assert repo.authorize_workspace("default", "alice", "governor").role == "governor"
    with pytest.raises(ControlError) as error:
        repo.authorize_workspace("default", "alice", "owner")
    assert error.value.code == "WORKSPACE_FORBIDDEN"


def test_workspace_owns_domains_and_unknown_workspace_is_rejected(repo) -> None:
    repo.save_workspace(WorkspaceRecord("acme", "Acme"))
    repo.save_domain(_domain(workspace_id="acme"))
    assert repo.domain("chinook").workspace_id == "acme"
    assert [item.workspace_id for item in repo.workspaces()] == ["acme", "default"]
    with pytest.raises(ControlError) as error:
        repo.save_domain(_domain("other", workspace_id="missing"))
    assert error.value.code == "NOT_FOUND"


def test_schema_v1_migrates_existing_domains_into_default_workspace(repo) -> None:
    repo.initialize()
    with closing(sqlite3.connect(repo.path)) as db, db:
        db.execute("UPDATE meta SET value = '1' WHERE key = 'control_schema_version'")
        db.execute(
            "INSERT INTO domain (domain_id, name, domain_code, catalog_db, app_db, session_db, source_id, principal_set, cassettes_json, enabled, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("legacy", "Legacy", "chinook", "c", "a", "s", "legacy-source", "chinook", "[]", 1, "now"),
        )
    assert repo.domain("legacy").workspace_id == "default"
    assert [(item.workspace_id, item.name, item.enabled) for item in repo.workspaces()] == [
        ("default", "Default workspace", True)
    ]


def test_migration_history_is_idempotent(repo) -> None:
    repo.initialize()
    first = repo.migrations()
    repo.initialize()
    assert repo.migrations() == first


def test_initialize_rejects_other_schema_version(repo) -> None:
    repo.initialize()
    with closing(sqlite3.connect(repo.path)) as db, db:
        db.execute("UPDATE meta SET value = '999' WHERE key = 'control_schema_version'")
    with pytest.raises(ControlError) as error:
        repo.initialize()
    assert error.value.code == "SCHEMA_VERSION_UNSUPPORTED"


def test_in_memory_path_is_rejected() -> None:
    with pytest.raises(ControlError) as error:
        SqliteControlRepository(":memory:")
    assert error.value.code == "INPUT_INVALID"


# --- 域 ---------------------------------------------------------------------


def test_domain_roundtrip_and_upsert_keeps_created_at(repo) -> None:
    repo.save_domain(_domain(created_at="2026-12-10T00:00:00+00:00"))
    stored = repo.domain("chinook")
    assert stored.name == "Chinook"
    assert stored.created_at == "2026-12-10T00:00:00+00:00"

    repo.save_domain(_domain(name="Chinook 商店", created_at="2099-01-01T00:00:00+00:00"))
    updated = repo.domain("chinook")
    assert updated.name == "Chinook 商店"
    assert updated.created_at == "2026-12-10T00:00:00+00:00"
    assert [item.domain_id for item in repo.domains()] == ["chinook"]


def test_unknown_domain_is_not_found(repo) -> None:
    repo.initialize()
    with pytest.raises(ControlError) as error:
        repo.domain("missing")
    assert error.value.code == "NOT_FOUND"


def test_domain_rejects_shared_state_files_and_empty_fields() -> None:
    with pytest.raises(ControlError) as error:
        _domain(app_db="build/chinook/catalog.sqlite")
    assert error.value.code == "INPUT_INVALID"
    with pytest.raises(ControlError) as error:
        _domain(name="  ")
    assert error.value.code == "INPUT_INVALID"


def test_domain_rejects_non_boolean_enabled() -> None:
    with pytest.raises(ControlError) as error:
        _domain(enabled=1)
    assert error.value.code == "INPUT_INVALID"


# --- 数据源连接 -------------------------------------------------------------


def test_connection_roundtrip_keeps_allow_lists(repo) -> None:
    repo.save_domain(_domain())
    repo.save_connection(
        _connection(
            allowed_schemas=("public",),
            allowed_tables=(("public", "invoice"), ("public", "customer")),
        )
    )
    stored = repo.connection("chinook-postgresql")
    assert stored.dsn == SECRET
    assert stored.allowed_schemas == ("public",)
    assert stored.allowed_tables == (("public", "invoice"), ("public", "customer"))
    assert [item.source_id for item in repo.connections("chinook")] == ["chinook-postgresql"]


def test_connection_requires_existing_domain(repo) -> None:
    repo.initialize()
    with pytest.raises(ControlError) as error:
        repo.save_connection(_connection())
    assert error.value.code == "NOT_FOUND"


def test_dsn_never_leaks_through_repr_or_public_view(repo) -> None:
    _seed(repo)
    stored = repo.connection("chinook-postgresql")
    assert SECRET not in repr(stored)
    view = stored.public_view()
    assert "dsn" not in view
    assert view["dsn_present"] is True
    assert SECRET not in json.dumps(view, ensure_ascii=False)
    # 其他读回接口根本不碰 DSN。
    assert SECRET not in repr(repo.domains())
    assert SECRET not in repr(repo.connections())


def test_connection_rejects_bad_kind_dsn_and_allow_lists() -> None:
    with pytest.raises(ControlError) as error:
        _connection(kind="mysql")
    assert error.value.code == "INPUT_INVALID"
    with pytest.raises(ControlError) as error:
        _connection(dsn="   ")
    assert error.value.code == "INPUT_INVALID"
    with pytest.raises(ControlError) as error:
        _connection(allowed_tables=(("public",),))
    assert error.value.code == "INPUT_INVALID"


def test_delete_connection_refuses_while_domain_references_it(repo) -> None:
    _seed(repo)
    with pytest.raises(ControlError) as error:
        repo.delete_connection("chinook-postgresql")
    assert error.value.code == "SOURCE_REFERENCED"


def test_delete_connection_cascades_jobs_and_diffs(repo) -> None:
    _seed(repo)
    job_id = repo.create_scan_job(source_id="chinook-postgresql", status="succeeded", started_at="t0")
    repo.save_scan_diffs(job_id, [ScanDiff(job_id=job_id, seq=1, kind="table_added")])
    repo.save_domain(_domain(source_id="other-source"))

    repo.delete_connection("chinook-postgresql")
    assert repo.connections() == ()
    assert repo.scan_jobs() == ()
    with pytest.raises(ControlError) as error:
        repo.scan_diffs(job_id)
    assert error.value.code == "NOT_FOUND"


def test_delete_unknown_connection_is_not_found(repo) -> None:
    repo.initialize()
    with pytest.raises(ControlError) as error:
        repo.delete_connection("missing")
    assert error.value.code == "NOT_FOUND"


def test_delete_domain_cascades_and_refuses_cross_reference(repo) -> None:
    repo.save_domain(_domain("chinook"))
    repo.save_connection(_connection("chinook-postgresql", "chinook"))
    repo.create_scan_job(source_id="chinook-postgresql", status="succeeded", started_at="t0")
    # 另一个域引用同一个数据源时不能连带删掉。
    repo.save_domain(_domain("other", source_id="chinook-postgresql"))
    with pytest.raises(ControlError) as error:
        repo.delete_domain("chinook")
    assert error.value.code == "SOURCE_REFERENCED"

    repo.save_domain(_domain("other", source_id="other-postgresql"))
    repo.delete_domain("chinook")
    assert [item.domain_id for item in repo.domains()] == ["other"]
    assert repo.connections() == ()
    assert repo.scan_jobs() == ()


# --- 扫描任务与差异 ---------------------------------------------------------


def test_scan_job_lifecycle(repo) -> None:
    _seed(repo)
    first = repo.create_scan_job(source_id="chinook-postgresql", status="succeeded", started_at="t0")
    second = repo.create_scan_job(
        source_id="chinook-postgresql",
        status="failed",
        started_at="t1",
        error_code="SCAN_DSN_MISSING",
        error_message="缺少连接串",
    )
    assert repo.scan_job(first).status == "succeeded"
    assert repo.scan_job(second).error_code == "SCAN_DSN_MISSING"
    # 最新的在前。
    assert [job.job_id for job in repo.scan_jobs("chinook-postgresql")] == [second, first]


def test_scan_job_rejects_unknown_source_and_bad_status(repo) -> None:
    repo.initialize()
    with pytest.raises(ControlError) as error:
        repo.create_scan_job(source_id="missing", status="succeeded", started_at="t0")
    assert error.value.code == "NOT_FOUND"
    _seed(repo)
    with pytest.raises(ControlError) as error:
        repo.create_scan_job(source_id="chinook-postgresql", status="running", started_at="t0")
    assert error.value.code == "INPUT_INVALID"


def test_scan_diffs_are_replaced_as_a_whole(repo) -> None:
    _seed(repo)
    job_id = repo.create_scan_job(source_id="chinook-postgresql", status="succeeded", started_at="t0")
    repo.save_scan_diffs(
        job_id,
        [
            ScanDiff(job_id=job_id, seq=1, kind="table_added", schema_name="public", table_name="t"),
            ScanDiff(job_id=job_id, seq=2, kind="column_removed", table_name="t", column_name="c"),
        ],
    )
    assert [item.kind for item in repo.scan_diffs(job_id)] == ["table_added", "column_removed"]

    repo.save_scan_diffs(job_id, [ScanDiff(job_id=job_id, seq=1, kind="key_added")])
    assert [item.kind for item in repo.scan_diffs(job_id)] == ["key_added"]


def test_scan_diffs_reject_bad_input_without_writing(repo) -> None:
    _seed(repo)
    job_id = repo.create_scan_job(source_id="chinook-postgresql", status="succeeded", started_at="t0")
    repo.save_scan_diffs(job_id, [ScanDiff(job_id=job_id, seq=1, kind="table_added")])

    with pytest.raises(ControlError) as error:
        repo.save_scan_diffs(
            job_id,
            [
                ScanDiff(job_id=job_id, seq=1, kind="table_added"),
                ScanDiff(job_id=job_id, seq=1, kind="table_removed"),
            ],
        )
    assert error.value.code == "INPUT_INVALID"

    with pytest.raises(ControlError) as error:
        repo.save_scan_diffs(job_id, [ScanDiff(job_id=job_id + 1, seq=1, kind="table_added")])
    assert error.value.code == "INPUT_INVALID"

    # 两次失败都没有动已有差异。
    assert [item.kind for item in repo.scan_diffs(job_id)] == ["table_added"]


def test_scan_diffs_unknown_job_is_not_found(repo) -> None:
    repo.initialize()
    with pytest.raises(ControlError) as error:
        repo.save_scan_diffs(42, [])
    assert error.value.code == "NOT_FOUND"


def test_scan_diff_and_job_models_reject_bad_values() -> None:
    with pytest.raises(ControlError) as error:
        ScanDiff(job_id=1, seq=1, kind="table_renamed")
    assert error.value.code == "INPUT_INVALID"
    with pytest.raises(ControlError) as error:
        ScanJob(job_id=0, source_id="s", status="succeeded", started_at="t0")
    assert error.value.code == "INPUT_INVALID"
    with pytest.raises(ControlError) as error:
        ScanJob(job_id=1, source_id="s", status="unknown", started_at="t0")
    assert error.value.code == "INPUT_INVALID"


def test_mark_scan_applied_only_once_and_only_for_succeeded(repo) -> None:
    _seed(repo)
    ok = repo.create_scan_job(source_id="chinook-postgresql", status="succeeded", started_at="t0")
    failed = repo.create_scan_job(source_id="chinook-postgresql", status="failed", started_at="t1")

    repo.mark_scan_applied(ok, applied_at="2026-12-10T01:00:00+00:00")
    assert repo.scan_job(ok).applied_at == "2026-12-10T01:00:00+00:00"

    with pytest.raises(ControlError) as error:
        repo.mark_scan_applied(ok)
    assert error.value.code == "SCAN_JOB_APPLIED"

    with pytest.raises(ControlError) as error:
        repo.mark_scan_applied(failed)
    assert error.value.code == "SCAN_JOB_NOT_APPLICABLE"

    with pytest.raises(ControlError) as error:
        repo.mark_scan_applied(999)
    assert error.value.code == "NOT_FOUND"
