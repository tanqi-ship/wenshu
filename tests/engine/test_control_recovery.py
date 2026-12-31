"""B-5 失败恢复验收（S-1.4：控制库、目录、语义治理与运行库全部切平台 PG）。

覆盖：Alembic 版本拒绝与只读性、平台库不可达不静默回退、写事务中途失败整体回滚与重试、
扫描/发布/回滚中途失败后的恢复与一致性。全部在独立临时 PG 数据库与临时目录运行。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy import text

from app.engine.control import (
    ControlError,
    ControlRepository,
    DataSourceConnection,
    DomainRecord,
    StorageLayout,
)
from app.engine.datasource.scan import DataSourceScanService
from app.engine.semantic.bank_mini import semantic_catalog
from app.engine.semantic.governance import GovernanceError, SemanticGovernance
from app.engine.semantic.loading import LoadingError, load_runtime_catalogs
from app.engine.semantic.physical import DataSource, PgPhysicalRepository
from app.engine.semantic.repository import PgSemanticRepository
from app.platform_db.engine import expected_alembic_heads
from app.platform_db.namespace import namespace_for_locator
from scripts.bootstrap_demo import bootstrap as bootstrap_bank
from scripts.build_physical_catalog import SCHEMA, SOURCE_ID, demo_keys, demo_tables
from scripts.serve import (
    DEFAULT_CASSETTES,
    build_registered_app,
    main,
)

# --- 通用辅助 ---------------------------------------------------------------


def _bank_domain_row(tmp_path: Path, domain_id: str = "bank-mini") -> DomainRecord:
    return DomainRecord(
        domain_id=domain_id,
        name="银行演示域",
        domain_code="bank-mini",
        catalog_db=str(tmp_path / "domain-catalog.sqlite"),
        app_db=str(tmp_path / "app.sqlite"),
        session_db=str(tmp_path / "session.sqlite"),
        source_id="demo-domain",
        principal_set="demo-bank",
        cassettes=tuple(str(path) for path in DEFAULT_CASSETTES),
    )


def _bank_connection(domain_id: str = "bank-mini", **overrides) -> DataSourceConnection:
    base = {
        "source_id": "demo-domain",
        "domain_id": domain_id,
        "kind": "sqlite",
        "dsn": "placeholder-business.sqlite",
        "default_schema": "main",
    }
    base.update(overrides)
    return DataSourceConnection(**base)


def _platform_objects(engine: sa.Engine) -> tuple[str, ...]:
    inspector = sa.inspect(engine)
    result: list[str] = []
    for schema in ("control", "catalog", "runtime", "vector"):
        for name in inspector.get_table_names(schema=schema):
            result.append(f"{schema}.{name}")
    return tuple(sorted(result))


def _install_pg_trigger(engine: sa.Engine, trigger_name: str, table: str, event: str, message: str) -> None:
    fn_name = f"{trigger_name}_fn"
    with engine.begin() as conn:
        conn.execute(
            text(
                f"CREATE OR REPLACE FUNCTION {fn_name}() RETURNS trigger LANGUAGE plpgsql AS $$"
                f" BEGIN RAISE EXCEPTION '{message}'; END $$;"
            )
        )
        conn.execute(
            text(
                f"CREATE TRIGGER {trigger_name} BEFORE {event} ON {table}"
                f" FOR EACH ROW EXECUTE FUNCTION {fn_name}()"
            )
        )


def _drop_pg_trigger(engine: sa.Engine, trigger_name: str, table: str) -> None:
    with engine.begin() as conn:
        conn.execute(text(f"DROP TRIGGER {trigger_name} ON {table}"))
        conn.execute(text(f"DROP FUNCTION IF EXISTS {trigger_name}_fn()"))


# --- 1. 初始化与 Alembic 版本：版本不符/非 PG 目标一律拒写 ------------------


def test_fresh_init_is_idempotent_and_records_alembic_version(pg_platform_url) -> None:
    repo = ControlRepository(pg_platform_url)
    try:
        repo.initialize()
        first = repo.migrations()
        assert [item[0] for item in first] == list(expected_alembic_heads())
        assert first[0][1]
        repo.initialize()
        assert repo.migrations() == first
    finally:
        repo.close()


def test_unsupported_alembic_version_rejected_without_any_ddl(pg_platform_url) -> None:
    repo = ControlRepository(pg_platform_url)
    try:
        repo.initialize()
        with repo.engine.begin() as conn:
            conn.execute(text("UPDATE public.alembic_version SET version_num = '999_future'"))
        before = _platform_objects(repo.engine)
        with pytest.raises(ControlError) as error:
            repo.initialize()
        assert error.value.code == "SCHEMA_VERSION_UNSUPPORTED"
        assert _platform_objects(repo.engine) == before
        # 版本检查绝不把版本号“修好”。
        with repo.engine.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM public.alembic_version")).scalar_one() == (
                "999_future"
            )
    finally:
        repo.close()


def test_non_postgres_target_and_non_platform_db_are_rejected_without_writes(pg_platform_url) -> None:
    for bad in (Path("business.sqlite"), "sqlite:///business.sqlite", ":memory:"):
        with pytest.raises(ControlError) as error:
            ControlRepository(bad)
        assert error.value.code == "INPUT_INVALID"

    # 指向存在但非平台库（本实例 postgres 库）的连接：缺 alembic_version 直接拒绝且不建 schema。
    from sqlalchemy.engine import make_url

    non_platform_url = (
        make_url(pg_platform_url).set(database="postgres").render_as_string(hide_password=False)
    )
    repo = ControlRepository(non_platform_url)
    try:
        with pytest.raises(ControlError) as error:
            repo.initialize()
        assert error.value.code == "SCHEMA_VERSION_UNSUPPORTED"
        assert _platform_objects(repo.engine) == ()
    finally:
        repo.close()


# --- 2. 控制库损坏/不可达：拒绝静默回退硬编码默认库 --------------------------


def test_registered_domain_only_falls_back_on_not_found(tmp_path, pg_platform_url) -> None:
    from scripts.serve import _registered_domain

    repo = ControlRepository(pg_platform_url)
    try:
        # 健康平台库未登记该域：允许内置演示路径兼容。
        assert _registered_domain(repo, "bank-mini") is None
        repo.save_domain(_bank_domain_row(tmp_path))
        with repo.engine.begin() as conn:
            conn.execute(
                text("UPDATE control.domain SET cassettes_json = 'not-json' WHERE domain_id = 'bank-mini'")
            )
        with pytest.raises(ControlError):
            _registered_domain(repo, "bank-mini")
    finally:
        repo.close()


@pytest.mark.parametrize("domain_arg", ["bank-mini", "unknown-domain"])
def test_unreachable_platform_db_never_falls_back_to_default_demo(
    tmp_path, monkeypatch, domain_arg: str
) -> None:
    monkeypatch.chdir(tmp_path)

    def forbidden_uvicorn(*args, **kwargs):
        raise AssertionError("uvicorn must not start when platform database is unreachable")

    monkeypatch.setattr("scripts.serve.uvicorn.run", forbidden_uvicorn)
    bad_url = "postgresql+psycopg://wenshu:wenshu_local_password@127.0.0.1:5435/wenshu_nonexistent_s12_db"
    with pytest.raises(SystemExit) as exit_info:
        main(["--domain", domain_arg, "--control-url", bad_url])
    assert exit_info.value.code == 2
    assert not (tmp_path / "build").exists()


def test_corrupt_domain_row_via_cli_fails_cleanly_without_fallback(
    tmp_path, pg_platform_url, monkeypatch
) -> None:
    repo = ControlRepository(pg_platform_url)
    repo.save_domain(_bank_domain_row(tmp_path))
    repo.save_connection(_bank_connection(dsn=str(tmp_path / "custom-business.sqlite")))
    with repo.engine.begin() as conn:
        conn.execute(
            text("UPDATE control.domain SET cassettes_json = '\"oops\"' WHERE domain_id = 'bank-mini'")
        )
    repo.close()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "scripts.serve.uvicorn.run",
        lambda *args, **kwargs: pytest.fail("must not start uvicorn"),
    )
    with pytest.raises(SystemExit) as exit_info:
        main(["--domain", "bank-mini", "--control-url", pg_platform_url])
    assert exit_info.value.code == 2
    assert not (tmp_path / "build").exists()
    assert not (tmp_path / "custom-business.sqlite").exists()


def test_explicit_paths_with_unsupported_control_version_exit_cleanly(tmp_path, pg_platform_url) -> None:
    repo = ControlRepository(pg_platform_url)
    repo.initialize()
    with repo.engine.begin() as conn:
        conn.execute(text("UPDATE public.alembic_version SET version_num = '888'"))
    repo.close()

    with pytest.raises(SystemExit) as exit_info:
        main(
            [
                "--domain",
                "bank-mini",
                "--control-url",
                pg_platform_url,
                "--catalog-db",
                str(tmp_path / "c.sqlite"),
                "--app-db",
                str(tmp_path / "a.sqlite"),
                "--session-db",
                str(tmp_path / "s.sqlite"),
                "--business-db",
                str(tmp_path / "b.sqlite"),
            ]
        )
    assert exit_info.value.code == 2
    assert not (tmp_path / "c.sqlite").exists()


# --- 3. 装配失败：不改错资源、不留多余副作用 ---------------------------------


@pytest.mark.parametrize("mismatch", ["source_id", "domain_id"])
def test_registered_app_rejects_mismatched_connection_before_side_effects(
    tmp_path, mismatch: str, pg_platform_url
) -> None:
    catalog_db = tmp_path / "catalog.sqlite"
    assert bootstrap_bank(catalog_db, target=pg_platform_url) == 0
    control = ControlRepository(pg_platform_url)
    control.save_domain(replace(_bank_domain_row(tmp_path), catalog_db=str(catalog_db)))
    connection = (
        _bank_connection(source_id="wrong-source")
        if mismatch == "source_id"
        else _bank_connection(domain_id="other-domain")
    )

    with pytest.raises(ValueError, match="source_id"):
        build_registered_app(
            domain=control.domain("bank-mini"),
            connection=connection,
            cassettes=DEFAULT_CASSETTES,
            control=control,
        )
    with control.engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM control.storage_layout")).scalar_one() == 0
    assert not (tmp_path / "app.sqlite").exists()
    assert not (tmp_path / "session.sqlite").exists()
    control.close()


# --- 4. 扫描中途失败：不留下可应用的半份成功任务，apply 与 layout 一致 -------


def _scan_setup(tmp_path: Path, control_url: str):
    business = tmp_path / "business.sqlite"
    with closing(sqlite3.connect(business)) as db, db:
        db.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, name TEXT)")
    control = ControlRepository(control_url)
    control.save_domain(_bank_domain_row(tmp_path))
    control.save_connection(_bank_connection(dsn=str(business)))
    return control, business


def test_scan_diff_write_failure_leaves_no_succeeded_orphan_then_recovers(tmp_path, pg_platform_url) -> None:
    control, _business = _scan_setup(tmp_path, pg_platform_url)
    _install_pg_trigger(
        control.engine, "fail_diff_insert", "catalog.scan_diff", "INSERT", "injected diff failure"
    )
    service = DataSourceScanService(control)
    try:
        with pytest.raises(ControlError):
            service.scan("demo-domain")

        # 失败后不得存在任何可应用的 succeeded 孤儿任务（PG 事务整体回滚）。
        assert control.scan_jobs("demo-domain") == ()

        _drop_pg_trigger(control.engine, "fail_diff_insert", "catalog.scan_diff")
        job_id = service.scan("demo-domain")
        job = control.scan_job(job_id)
        assert job.status == "succeeded" and job.applied_at == ""
        assert [item.kind for item in control.scan_diffs(job_id)] == ["table_added"]
    finally:
        control.close()


def test_scan_apply_uses_layout_catalog_and_recovers_from_mark_applied_failure(
    tmp_path, pg_platform_url
) -> None:
    control, business = _scan_setup(tmp_path, pg_platform_url)
    layout_catalog = tmp_path / "layout-catalog.sqlite"
    domain_catalog = Path(control.domain("bank-mini").catalog_db)
    control.save_storage_layout(
        "bank-mini",
        StorageLayout(
            str(layout_catalog),
            str(tmp_path / "layout-app.sqlite"),
            str(tmp_path / "layout-session.sqlite"),
            str(business),
        ),
    )
    service = DataSourceScanService(control)
    job_id = service.scan("demo-domain")
    assert job_id

    _install_pg_trigger(
        control.engine,
        "fail_mark_applied",
        "catalog.scan_job",
        "UPDATE OF applied_at",
        "injected mark failure",
    )
    layout_physical = PgPhysicalRepository(control.engine, namespace=namespace_for_locator(layout_catalog))
    domain_physical = PgPhysicalRepository(control.engine, namespace=namespace_for_locator(domain_catalog))
    try:
        with pytest.raises(ControlError):
            service.apply(job_id)

        # S-1.4：物理目录写入与 mark_scan_applied 同事务——标记失败时物理目录也不落半份。
        assert control.scan_job(job_id).applied_at == ""
        assert layout_physical.sources() == ()
        assert domain_physical.sources() == ()

        # 清掉故障后重试 apply：写的是 layout 指定的目录命名空间，标记只成功一次，重扫差异为空。
        _drop_pg_trigger(control.engine, "fail_mark_applied", "catalog.scan_job")
        service.apply(job_id)
        assert control.scan_job(job_id).applied_at != ""
        assert [table.name for table in layout_physical.load_tables("demo-domain")] == ["sample"]
        assert domain_physical.sources() == ()
        second_id = service.scan("demo-domain")
        assert control.scan_diffs(second_id) == ()
    finally:
        control.close()


# --- 5. 语义发布与回滚：单事务快照+记录+指针、失败回滚不留孤儿、悬挂指针拒载 ----


def _gov(tmp_path: Path, url: str) -> SemanticGovernance:
    path = tmp_path / "catalog.sqlite"
    ns = namespace_for_locator(path)
    repository = PgSemanticRepository(url, namespace=ns)
    physical = PgPhysicalRepository(url, namespace=ns)
    physical.initialize()
    physical.register_source(DataSource(SOURCE_ID, "演示域", "fixture", "sqlite", default_schema=SCHEMA))
    physical.save_tables(SOURCE_ID, demo_tables(), keys=demo_keys())
    governance = SemanticGovernance(repository, physical, source_id=SOURCE_ID)
    governance.initialize()
    return governance


def _publish_v1_v2(gov: SemanticGovernance) -> None:
    gov.save_draft("d1", semantic_catalog())
    gov.publish_draft("d1", "v1")
    changed = replace(
        semantic_catalog(),
        metrics={
            code: replace(metric, synonyms=(*metric.synonyms, "各项贷款"))
            if code == "loan_balance"
            else metric
            for code, metric in semantic_catalog().metrics.items()
        },
    )
    gov.save_draft("d2", changed)
    gov.publish_draft("d2", "v2")


def test_publish_mid_failure_keeps_old_pointer_and_recovers_on_retry(tmp_path, pg_platform_url) -> None:
    gov = _gov(tmp_path, pg_platform_url)
    catalog_locator = tmp_path / "catalog.sqlite"
    _publish_v1_v2(gov)
    changed = gov.repository.load("v2")
    gov.rollback("v1")
    assert gov.current_revision() == "v1"

    gov.save_draft("d3", changed)
    _install_pg_trigger(
        gov.engine,
        "fail_publication_row",
        "catalog.semantic_publication",
        "INSERT",
        "injected publication failure",
    )
    with pytest.raises(GovernanceError) as fail:
        gov.publish_draft("d3", "v3")
    assert fail.value.code == "GOVERNANCE_STORAGE_ERROR"

    # S-1.4：快照写入 + 发布记录 + 指针同事务——失败连 v3 快照本身都回滚，指针保持 v1。
    assert gov.current_revision() == "v1"
    assert [row["revision"] for row in gov.publications()] == ["v1", "v2"]
    assert "v3" not in gov.repository.revisions()
    assert (
        load_runtime_catalogs(catalog_locator, source_id=SOURCE_ID, target=pg_platform_url).revision == "v1"
    )
    with pytest.raises(GovernanceError) as error:
        gov.rollback("v3")
    assert error.value.code == "REVISION_NOT_PUBLISHED"

    # 撤掉故障后重试同一草稿与版本号：发布与指针切换成功。
    _drop_pg_trigger(gov.engine, "fail_publication_row", "catalog.semantic_publication")
    gov.publish_draft("d3", "v3")
    assert gov.current_revision() == "v3"
    assert (
        load_runtime_catalogs(catalog_locator, source_id=SOURCE_ID, target=pg_platform_url).revision == "v3"
    )


def test_publish_state_pointer_failure_rolls_back_snapshot_and_publication(tmp_path, pg_platform_url) -> None:
    gov = _gov(tmp_path, pg_platform_url)
    catalog_locator = tmp_path / "catalog.sqlite"
    _publish_v1_v2(gov)
    gov.save_draft("d3", gov.repository.load("v2"))
    _install_pg_trigger(
        gov.engine,
        "fail_state_update_pub",
        "catalog.semantic_state",
        "UPDATE",
        "injected pointer failure on publish",
    )
    try:
        with pytest.raises(GovernanceError):
            gov.publish_draft("d3", "v3")
        assert gov.current_revision() == "v2"
        assert "v3" not in gov.repository.revisions()
        assert [row["revision"] for row in gov.publications()] == ["v1", "v2"]
    finally:
        _drop_pg_trigger(gov.engine, "fail_state_update_pub", "catalog.semantic_state")
    assert (
        load_runtime_catalogs(catalog_locator, source_id=SOURCE_ID, target=pg_platform_url).revision == "v2"
    )


def test_rollback_mid_failure_rolls_back_log_and_pointer_together(tmp_path, pg_platform_url) -> None:
    gov = _gov(tmp_path, pg_platform_url)
    _publish_v1_v2(gov)
    _install_pg_trigger(
        gov.engine,
        "fail_state_update",
        "catalog.semantic_state",
        "UPDATE",
        "injected rollback failure",
    )

    with pytest.raises(GovernanceError):
        gov.rollback("v1", reason="故障注入回滚")

    # 回滚日志插入与指针更新在同一事务：日志也不能留下半截记录。
    assert gov.current_revision() == "v2"
    assert gov.rollbacks() == ()

    _drop_pg_trigger(gov.engine, "fail_state_update", "catalog.semantic_state")
    gov.rollback("v1", reason="恢复后重试")
    assert gov.current_revision() == "v1"
    assert len(gov.rollbacks()) == 1
    assert set(gov.repository.revisions()) == {"v1", "v2"}
    assert (
        load_runtime_catalogs(
            tmp_path / "catalog.sqlite", source_id=SOURCE_ID, target=pg_platform_url
        ).revision
        == "v1"
    )


def test_dangling_current_revision_fails_closed_without_fallback(tmp_path, pg_platform_url) -> None:
    gov = _gov(tmp_path, pg_platform_url)
    _publish_v1_v2(gov)
    with gov.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE catalog.semantic_state SET value = 'ghost-revision'"
                " WHERE namespace = :ns AND key = 'current_revision'"
            ),
            {"ns": gov.namespace},
        )

    with pytest.raises(LoadingError):
        load_runtime_catalogs(tmp_path / "catalog.sqlite", source_id=SOURCE_ID, target=pg_platform_url)
