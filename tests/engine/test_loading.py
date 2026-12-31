"""M6 批次 5（S-1.4 PG 版）：运行时目录从平台 PG 加载，绑定同一个版本。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.engine.semantic.bank_mini import semantic_catalog, validation_catalog
from app.engine.semantic.governance import SemanticGovernance
from app.engine.semantic.loading import LoadingError, load_runtime_catalogs
from app.engine.semantic.physical import DataSource, PgPhysicalRepository
from app.engine.semantic.repository import PgSemanticRepository
from app.platform_db.namespace import namespace_for_locator
from scripts.build_physical_catalog import SCHEMA, SOURCE_ID, demo_keys, demo_tables


@pytest.fixture
def db(tmp_path, pg_platform_url, monkeypatch):
    monkeypatch.setenv("WENSHU_DATABASE_URL", pg_platform_url)
    path = tmp_path / "catalog.sqlite"
    ns = namespace_for_locator(path)
    repository = PgSemanticRepository(pg_platform_url, namespace=ns)
    physical = PgPhysicalRepository(pg_platform_url, namespace=ns)
    physical.initialize()
    physical.register_source(DataSource(SOURCE_ID, "演示域", "fixture", "sqlite", default_schema=SCHEMA))
    physical.save_tables(SOURCE_ID, demo_tables(), keys=demo_keys())
    governance = SemanticGovernance(repository, physical)
    governance.initialize()
    governance.save_draft("d1", semantic_catalog())
    governance.publish_draft("d1", "v1")
    return path


def _gov(db, url) -> SemanticGovernance:
    ns = namespace_for_locator(db)
    return SemanticGovernance(
        PgSemanticRepository(url, namespace=ns), PgPhysicalRepository(url, namespace=ns)
    )


def test_loads_current_revision_with_matching_catalogs(db, pg_platform_url) -> None:
    loaded = load_runtime_catalogs(db, target=pg_platform_url)
    assert loaded.revision == "v1"
    assert loaded.semantic == semantic_catalog()
    assert loaded.physical == validation_catalog()


def test_explicit_revision_overrides_current(db, pg_platform_url) -> None:
    changed = replace(
        semantic_catalog(),
        metrics={
            code: replace(metric, synonyms=(*metric.synonyms, "新别名")) if code == "loan_balance" else metric
            for code, metric in semantic_catalog().metrics.items()
        },
    )
    governance = _gov(db, pg_platform_url)
    governance.save_draft("d2", changed)
    governance.publish_draft("d2", "v2")
    assert load_runtime_catalogs(db, target=pg_platform_url).revision == "v2"
    older = load_runtime_catalogs(db, revision="v1", target=pg_platform_url)
    assert older.revision == "v1"
    assert older.semantic == semantic_catalog()


def test_rollback_changes_what_runtime_loads(db, pg_platform_url) -> None:
    changed = replace(
        semantic_catalog(),
        metrics={
            code: replace(metric, formula="SUM(current_balnc_cny) * 2") if code == "loan_balance" else metric
            for code, metric in semantic_catalog().metrics.items()
        },
    )
    governance = _gov(db, pg_platform_url)
    governance.save_draft("d2", changed)
    governance.publish_draft("d2", "v2")
    assert load_runtime_catalogs(db, target=pg_platform_url).semantic == changed
    governance.rollback("v1", reason="口径回归")
    assert load_runtime_catalogs(db, target=pg_platform_url).semantic == semantic_catalog()
    assert load_runtime_catalogs(db, target=pg_platform_url).revision == "v1"


def test_missing_current_revision_is_rejected_not_defaulted(tmp_path, pg_platform_url) -> None:
    path = tmp_path / "empty.sqlite"
    ns = namespace_for_locator(path)
    repository = PgSemanticRepository(pg_platform_url, namespace=ns)
    physical = PgPhysicalRepository(pg_platform_url, namespace=ns)
    physical.initialize()
    physical.register_source(DataSource(SOURCE_ID, "演示域", "fixture", "sqlite", default_schema=SCHEMA))
    physical.save_tables(SOURCE_ID, demo_tables(), keys=demo_keys())
    repository.publish("v-raw", semantic_catalog())
    with pytest.raises(LoadingError) as error:
        load_runtime_catalogs(path, target=pg_platform_url)
    assert error.value.code == "NO_CURRENT_REVISION"


def test_unknown_revision_is_rejected(db, pg_platform_url) -> None:
    with pytest.raises(LoadingError) as error:
        load_runtime_catalogs(db, revision="ghost", target=pg_platform_url)
    assert error.value.code == "REVISION_NOT_FOUND"


def test_physical_comes_from_the_registered_source(db, pg_platform_url) -> None:
    loaded = load_runtime_catalogs(db, source_id=SOURCE_ID, target=pg_platform_url)
    assert loaded.physical.default_schema == SCHEMA
    assert loaded.physical.all_tables() == validation_catalog().all_tables()
