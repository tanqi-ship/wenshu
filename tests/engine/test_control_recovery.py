"""B-5 控制面失败恢复验收。

覆盖五类故障面：迁移中途失败与回滚后重试、重复执行、真实 v1 旧库升级、
控制库损坏不静默回退默认资源、扫描/发布/回滚中途失败后的恢复与一致性。
全部离线本地运行，不依赖外部数据库或模型。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from app.engine.control import (
    ControlError,
    DataSourceConnection,
    DomainRecord,
    SqliteControlRepository,
    StorageLayout,
)
from app.engine.datasource.scan import DataSourceScanService
from app.engine.semantic.bank_mini import semantic_catalog
from app.engine.semantic.governance import GovernanceError, SemanticGovernance
from app.engine.semantic.loading import LoadingError, load_runtime_catalogs
from app.engine.semantic.physical import DataSource, SqlitePhysicalRepository
from app.engine.semantic.repository import SqliteSemanticRepository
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


def _make_real_v1_control(path: Path) -> None:
    """构造真实 v1 结构：domain 无 workspace_id，且没有后续版本的新表。"""
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta (key, value) VALUES ('control_schema_version', '1');
            CREATE TABLE domain (
                domain_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                domain_code TEXT NOT NULL,
                catalog_db TEXT NOT NULL,
                app_db TEXT NOT NULL,
                session_db TEXT NOT NULL,
                source_id TEXT NOT NULL,
                principal_set TEXT NOT NULL,
                cassettes_json TEXT NOT NULL DEFAULT '[]',
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE TABLE datasource_connection (
                source_id TEXT PRIMARY KEY,
                domain_id TEXT NOT NULL REFERENCES domain(domain_id),
                kind TEXT NOT NULL,
                dsn TEXT NOT NULL,
                default_schema TEXT NOT NULL DEFAULT '',
                allowed_schemas_json TEXT NOT NULL DEFAULT '[]',
                allowed_tables_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        db.execute(
            "INSERT INTO domain (domain_id, name, domain_code, catalog_db, app_db, session_db,"
            " source_id, principal_set, cassettes_json, enabled, created_at)"
            " VALUES ('legacy-bank', '旧银行域', 'bank-mini', 'legacy-catalog.sqlite',"
            " 'legacy-app.sqlite', 'legacy-session.sqlite', 'demo-domain', 'demo-bank', '[]', 1, '2026-01-01')"
        )
        db.execute(
            "INSERT INTO datasource_connection (source_id, domain_id, kind, dsn, created_at, updated_at)"
            " VALUES ('demo-domain', 'legacy-bank', 'sqlite', 'legacy-business.sqlite', 't0', 't0')"
        )


def _schema_objects(path: Path) -> tuple[tuple[str, str, str | None], ...]:
    with closing(sqlite3.connect(path)) as db:
        return tuple(
            db.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
            ).fetchall()
        )


def _trigger_sql(path: Path, name: str, sql: str) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"CREATE TRIGGER {name} {sql}")


def _drop_trigger(path: Path, name: str) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"DROP TRIGGER {name}")


class _FailingConnectionProxy:
    """透传 sqlite3 连接，在指定 SQL 子串上注入一次故障。"""

    def __init__(self, real: sqlite3.Connection, fragment: str) -> None:
        self._real = real
        self._fragment = fragment

    def execute(self, sql: str, *args, **kwargs):
        if self._fragment in sql:
            raise sqlite3.OperationalError("injected fault for recovery test")
        return self._real.execute(sql, *args, **kwargs)

    def __getattr__(self, name: str):
        return getattr(self._real, name)


def _inject_repository_sql_failure(monkeypatch, fragment: str):
    original = SqliteControlRepository._connection
    state = {"fail": True}

    @contextmanager
    def flaky_connection(self, *, write: bool = False):
        with original(self, write=write) as db:
            yield _FailingConnectionProxy(db, fragment) if state["fail"] else db

    monkeypatch.setattr(SqliteControlRepository, "_connection", flaky_connection)
    return state


# --- 1. 初始化与旧版本升级：中途失败、重复执行、回滚后重试 --------------------


def test_fresh_init_records_every_migration_and_is_idempotent(tmp_path) -> None:
    repo = SqliteControlRepository(tmp_path / "control.sqlite")
    repo.initialize()
    first = repo.migrations()
    assert [(version, name) for version, name, _ in first] == [
        (2, "workspace_ownership"),
        (3, "storage_layout"),
        (4, "workspace_members"),
        (5, "control_audit_summary"),
    ]
    repo.initialize()
    assert repo.migrations() == first


def test_real_v1_upgrade_preserves_legacy_rows_and_is_idempotent(tmp_path) -> None:
    path = tmp_path / "control.sqlite"
    _make_real_v1_control(path)
    repo = SqliteControlRepository(path)

    repo.initialize()
    assert repo.domain("legacy-bank").workspace_id == "default"
    assert repo.domain("legacy-bank").catalog_db == "legacy-catalog.sqlite"
    assert repo.connection("demo-domain").domain_id == "legacy-bank"
    meta = sqlite3.connect(path)
    try:
        assert (
            meta.execute("SELECT value FROM meta WHERE key = 'control_schema_version'").fetchone()[0] == "5"
        )
    finally:
        meta.close()
    history = repo.migrations()
    assert [item[0] for item in history] == [2, 3, 4, 5]
    repo.initialize()
    assert repo.migrations() == history


def test_v1_upgrade_mid_failure_rolls_back_ddl_and_can_be_retried(tmp_path, monkeypatch) -> None:
    """ALTER TABLE 已执行后、写 meta 版本前失败：DDL 与版本号必须一起回滚。"""
    path = tmp_path / "control.sqlite"
    _make_real_v1_control(path)
    before_schema = _schema_objects(path)
    repo = SqliteControlRepository(path)

    state = _inject_repository_sql_failure(monkeypatch, "INTO meta (key, value)")
    with pytest.raises(ControlError) as error:
        repo.initialize()
    assert error.value.code == "CONTROL_STORAGE_ERROR"

    # 新建连接直读底层文件：没有任何迁移残留，版本仍为 1。
    assert _schema_objects(path) == before_schema
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT value FROM meta WHERE key = 'control_schema_version'").fetchone()[0] == "1"

    # 撤掉故障后重跑同一操作即可恢复成功。
    state["fail"] = False
    repo.initialize()
    assert repo.domain("legacy-bank").workspace_id == "default"
    assert [item[0] for item in repo.migrations()] == [2, 3, 4, 5]


def test_unsupported_schema_version_rejected_before_any_ddl(tmp_path) -> None:
    path = tmp_path / "control.sqlite"
    repo = SqliteControlRepository(path)
    repo.initialize()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE meta SET value = '999' WHERE key = 'control_schema_version'")
    before_schema = _schema_objects(path)

    with pytest.raises(ControlError) as error:
        repo.initialize()
    assert error.value.code == "SCHEMA_VERSION_UNSUPPORTED"
    assert _schema_objects(path) == before_schema


def test_non_control_sqlite_file_is_not_overwritten_with_control_schema(tmp_path) -> None:
    """把业务库误传给 --control-db：拒绝写入控制表，不能污染原库。"""
    path = tmp_path / "business.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE account (id INTEGER PRIMARY KEY, balance REAL)")
        db.execute("INSERT INTO account VALUES (1, 100.0)")
    before_schema = _schema_objects(path)

    repo = SqliteControlRepository(path)
    with pytest.raises(ControlError) as error:
        repo.initialize()
    assert error.value.code == "CONTROL_STORAGE_ERROR"
    assert _schema_objects(path) == before_schema

    # 已有内容但没有 control_schema_version 的 meta 表同样拒绝自动重建。
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT INTO meta VALUES ('schema_version', '2')")
    before_with_meta = _schema_objects(path)
    with pytest.raises(ControlError) as error:
        repo.initialize()
    assert error.value.code == "CONTROL_STORAGE_ERROR"
    assert _schema_objects(path) == before_with_meta


# --- 2. 控制库损坏：拒绝静默回退硬编码默认库 ---------------------------------


def test_registered_domain_only_falls_back_on_not_found(tmp_path) -> None:
    from scripts.serve import _registered_domain

    path = tmp_path / "control.sqlite"
    repo = SqliteControlRepository(path)
    repo.initialize()
    # 健康控制库未登记该域：允许内置演示路径兼容。
    assert _registered_domain(path, "bank-mini") is None

    # 域记录存在但内容损坏：必须抛错，不能当作“未登记”回落默认库。
    repo.save_domain(_bank_domain_row(tmp_path))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE domain SET cassettes_json = 'not-json' WHERE domain_id = 'bank-mini'")
    with pytest.raises(ControlError):
        _registered_domain(path, "bank-mini")


@pytest.mark.parametrize("domain_arg", ["bank-mini", "unknown-domain"])
def test_corrupted_control_db_file_never_falls_back_to_default_demo(
    tmp_path, monkeypatch, domain_arg: str
) -> None:
    path = tmp_path / "control.sqlite"
    path.write_bytes(b"corrupted sqlite bytes, not a database\x00\xff" * 64)
    monkeypatch.chdir(tmp_path)

    def forbidden_uvicorn(*args, **kwargs):
        raise AssertionError("uvicorn must not start with a corrupted control database")

    monkeypatch.setattr("scripts.serve.uvicorn.run", forbidden_uvicorn)
    with pytest.raises(SystemExit) as exit_info:
        main(["--domain", domain_arg, "--control-db", str(path)])
    assert exit_info.value.code == 2
    # 默认硬编码库从未被自动 bootstrap 或 seed 出来。
    assert not (tmp_path / "build").exists()


def test_corrupt_domain_row_via_cli_fails_cleanly_without_fallback(tmp_path, monkeypatch) -> None:
    path = tmp_path / "control.sqlite"
    repo = SqliteControlRepository(path)
    repo.save_domain(_bank_domain_row(tmp_path))
    repo.save_connection(_bank_connection(dsn=str(tmp_path / "custom-business.sqlite")))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE domain SET cassettes_json = '\"oops\"' WHERE domain_id = 'bank-mini'")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "scripts.serve.uvicorn.run",
        lambda *args, **kwargs: pytest.fail("must not start uvicorn"),
    )
    with pytest.raises(SystemExit) as exit_info:
        main(["--domain", "bank-mini", "--control-db", str(path)])
    assert exit_info.value.code == 2
    assert not (tmp_path / "build").exists()
    assert not (tmp_path / "custom-business.sqlite").exists()


def test_explicit_paths_with_unsupported_control_db_exit_cleanly(tmp_path) -> None:
    control_path = tmp_path / "control.sqlite"
    SqliteControlRepository(control_path).initialize()
    with closing(sqlite3.connect(control_path)) as db, db:
        db.execute("UPDATE meta SET value = '888' WHERE key = 'control_schema_version'")

    with pytest.raises(SystemExit) as exit_info:
        main(
            [
                "--domain",
                "bank-mini",
                "--control-db",
                str(control_path),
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


# --- 3. 装配失败：不改错资源、不留多余副作用 --------------------------------


@pytest.mark.parametrize("mismatch", ["source_id", "domain_id"])
def test_registered_app_rejects_mismatched_connection_before_side_effects(tmp_path, mismatch: str) -> None:
    catalog_db = tmp_path / "catalog.sqlite"
    assert bootstrap_bank(catalog_db) == 0
    control = SqliteControlRepository(tmp_path / "control.sqlite")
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
    with closing(sqlite3.connect(control.path)) as db:
        assert db.execute("SELECT COUNT(*) FROM storage_layout").fetchone()[0] == 0
    assert not (tmp_path / "app.sqlite").exists()
    assert not (tmp_path / "session.sqlite").exists()


# --- 4. 扫描中途失败：不留下可应用的半份成功任务，apply 与 layout 一致 -------


def _scan_setup(tmp_path: Path):
    business = tmp_path / "business.sqlite"
    with closing(sqlite3.connect(business)) as db, db:
        db.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, name TEXT)")
    control = SqliteControlRepository(tmp_path / "control.sqlite")
    control.save_domain(_bank_domain_row(tmp_path))
    control.save_connection(_bank_connection(dsn=str(business)))
    return control, business


def test_scan_diff_write_failure_leaves_no_succeeded_orphan_then_recovers(tmp_path) -> None:
    control, _business = _scan_setup(tmp_path)
    _trigger_sql(
        control.path,
        "fail_diff_insert",
        "BEFORE INSERT ON scan_diff BEGIN SELECT RAISE(ABORT, 'injected diff failure'); END",
    )
    service = DataSourceScanService(control)

    with pytest.raises(ControlError):
        service.scan("demo-domain")

    # 失败后不得存在任何可应用的 succeeded 孤儿任务。
    assert control.scan_jobs("demo-domain") == ()

    _drop_trigger(control.path, "fail_diff_insert")
    job_id = service.scan("demo-domain")
    job = control.scan_job(job_id)
    assert job.status == "succeeded" and job.applied_at == ""
    assert [item.kind for item in control.scan_diffs(job_id)] == ["table_added"]


def test_scan_apply_uses_layout_catalog_and_recovers_from_mark_applied_failure(tmp_path) -> None:
    control, business = _scan_setup(tmp_path)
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

    _trigger_sql(
        control.path,
        "fail_mark_applied",
        "BEFORE UPDATE OF applied_at ON scan_job BEGIN SELECT RAISE(ABORT, 'injected mark failure'); END",
    )
    with pytest.raises(ControlError):
        service.apply(job_id)

    # 物理目录写成功、控制库标记失败：标记不得谎报，且写的是 layout 指定的目录库。
    assert control.scan_job(job_id).applied_at == ""
    layout_physical = SqlitePhysicalRepository(layout_catalog)
    assert [table.name for table in layout_physical.load_tables("demo-domain")] == ["sample"]
    assert SqlitePhysicalRepository(domain_catalog).sources() == ()

    # 清掉故障后重试 apply：物理目录幂等一致，标记只成功一次，重扫差异为空。
    _drop_trigger(control.path, "fail_mark_applied")
    service.apply(job_id)
    assert control.scan_job(job_id).applied_at != ""
    assert [table.name for table in layout_physical.load_tables("demo-domain")] == ["sample"]
    second_id = service.scan("demo-domain")
    assert control.scan_diffs(second_id) == ()


# --- 5. 语义发布与回滚：指针不半途切换、审计同事务、回滚后可继续服务 ----------


def _gov(tmp_path: Path) -> SemanticGovernance:
    path = tmp_path / "catalog.sqlite"
    repository = SqliteSemanticRepository(path)
    physical = SqlitePhysicalRepository(path)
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


def test_publish_mid_failure_keeps_old_pointer_and_recovers_on_retry(tmp_path) -> None:
    gov = _gov(tmp_path)
    _publish_v1_v2(gov)
    changed = gov.repository.load("v2")
    gov.rollback("v1")
    assert gov.current_revision() == "v1"

    gov.save_draft("d3", changed)
    catalog_db = gov.repository.path
    _trigger_sql(
        catalog_db,
        "fail_publication_row",
        "BEFORE INSERT ON semantic_publication"
        " BEGIN SELECT RAISE(ABORT, 'injected publication failure'); END",
    )
    with pytest.raises(sqlite3.Error):
        gov.publish_draft("d3", "v3")

    # current_revision 未切到 v3；孤儿 revision 不算已发布版本，不能回滚也不能被加载服务。
    assert gov.current_revision() == "v1"
    assert [row["revision"] for row in gov.publications()] == ["v1", "v2"]
    assert load_runtime_catalogs(catalog_db, source_id=SOURCE_ID).revision == "v1"
    with pytest.raises(GovernanceError) as error:
        gov.rollback("v3")
    assert error.value.code == "REVISION_NOT_PUBLISHED"

    # 撤掉故障后重试同一草稿与版本号：仓储层幂等，发布与指针切换成功。
    _drop_trigger(catalog_db, "fail_publication_row")
    gov.publish_draft("d3", "v3")
    assert gov.current_revision() == "v3"
    assert load_runtime_catalogs(catalog_db, source_id=SOURCE_ID).revision == "v3"


def test_rollback_mid_failure_rolls_back_log_and_pointer_together(tmp_path) -> None:
    gov = _gov(tmp_path)
    _publish_v1_v2(gov)
    catalog_db = gov.repository.path
    _trigger_sql(
        catalog_db,
        "fail_state_update",
        "BEFORE UPDATE ON semantic_state BEGIN SELECT RAISE(ABORT, 'injected rollback failure'); END",
    )

    with pytest.raises(sqlite3.Error):
        gov.rollback("v1", reason="故障注入回滚")

    # 回滚日志插入与指针更新在同一事务：日志也不能留下半截记录。
    assert gov.current_revision() == "v2"
    assert gov.rollbacks() == ()

    _drop_trigger(catalog_db, "fail_state_update")
    gov.rollback("v1", reason="恢复后重试")
    assert gov.current_revision() == "v1"
    assert len(gov.rollbacks()) == 1
    assert set(gov.repository.revisions()) == {"v1", "v2"}
    assert load_runtime_catalogs(catalog_db, source_id=SOURCE_ID).revision == "v1"


def test_dangling_current_revision_fails_closed_without_fallback(tmp_path) -> None:
    gov = _gov(tmp_path)
    _publish_v1_v2(gov)
    catalog_db = gov.repository.path
    with closing(sqlite3.connect(catalog_db)) as db, db:
        db.execute("UPDATE semantic_state SET value = 'ghost-revision' WHERE key = 'current_revision'")

    with pytest.raises(LoadingError):
        load_runtime_catalogs(catalog_db, source_id=SOURCE_ID)
