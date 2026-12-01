"""M6 批次 5：运行时目录加载。

判据是**三份输入绑定同一个版本**，以及"没有已发布版本时报错而不是退回
fixture"。静默降级会让"以为在查已发布口径、其实在查硬编码演示数据"成为可能，
那正是审计绑定版本号要防的事。
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.engine.semantic.bank_mini import semantic_catalog, validation_catalog
from app.engine.semantic.governance import SemanticGovernance
from app.engine.semantic.loading import LoadingError, load_runtime_catalogs
from app.engine.semantic.physical import DataSource, SqlitePhysicalRepository
from app.engine.semantic.repository import SqliteSemanticRepository
from scripts.build_physical_catalog import SCHEMA, SOURCE_ID, demo_keys, demo_tables


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "catalog.sqlite"
    repository = SqliteSemanticRepository(path)
    physical = SqlitePhysicalRepository(path)
    physical.initialize()
    physical.register_source(DataSource(SOURCE_ID, "演示域", "fixture", "sqlite", default_schema=SCHEMA))
    physical.save_tables(SOURCE_ID, demo_tables(), keys=demo_keys())
    governance = SemanticGovernance(repository, physical)
    governance.initialize()
    governance.save_draft("d1", semantic_catalog())
    governance.publish_draft("d1", "v1")
    return path


def test_loads_current_revision_with_matching_catalogs(db) -> None:
    loaded = load_runtime_catalogs(db)
    assert loaded.revision == "v1"
    assert loaded.semantic == semantic_catalog()
    assert loaded.physical == validation_catalog()


def test_explicit_revision_overrides_current(db) -> None:
    changed = replace(
        semantic_catalog(),
        metrics={
            code: replace(metric, synonyms=(*metric.synonyms, "新别名")) if code == "loan_balance" else metric
            for code, metric in semantic_catalog().metrics.items()
        },
    )
    governance = SemanticGovernance(SqliteSemanticRepository(db), SqlitePhysicalRepository(db))
    governance.save_draft("d2", changed)
    governance.publish_draft("d2", "v2")
    assert load_runtime_catalogs(db).revision == "v2"
    older = load_runtime_catalogs(db, revision="v1")
    assert older.revision == "v1"
    assert older.semantic == semantic_catalog()


def test_rollback_changes_what_runtime_loads(db) -> None:
    changed = replace(
        semantic_catalog(),
        metrics={
            code: replace(metric, formula="SUM(current_balnc_cny) * 2") if code == "loan_balance" else metric
            for code, metric in semantic_catalog().metrics.items()
        },
    )
    governance = SemanticGovernance(SqliteSemanticRepository(db), SqlitePhysicalRepository(db))
    governance.save_draft("d2", changed)
    governance.publish_draft("d2", "v2")
    assert load_runtime_catalogs(db).semantic == changed
    governance.rollback("v1", reason="口径回归")
    assert load_runtime_catalogs(db).semantic == semantic_catalog()
    assert load_runtime_catalogs(db).revision == "v1"


def test_missing_current_revision_is_rejected_not_defaulted(tmp_path) -> None:
    """没有发布过就报错。退回 bank_mini 会让审计里的版本号失去意义。"""
    path = tmp_path / "empty.sqlite"
    repository = SqliteSemanticRepository(path)
    physical = SqlitePhysicalRepository(path)
    physical.initialize()
    physical.register_source(DataSource(SOURCE_ID, "演示域", "fixture", "sqlite", default_schema=SCHEMA))
    physical.save_tables(SOURCE_ID, demo_tables(), keys=demo_keys())
    # 直接写进仓储但没走发布流程：有 revision，却没有当前版本。
    repository.publish("v-raw", semantic_catalog())
    with pytest.raises(LoadingError) as error:
        load_runtime_catalogs(path)
    assert error.value.code == "NO_CURRENT_REVISION"


def test_unknown_revision_is_rejected(db) -> None:
    with pytest.raises(LoadingError) as error:
        load_runtime_catalogs(db, revision="ghost")
    assert error.value.code == "REVISION_NOT_FOUND"


def test_physical_comes_from_the_registered_source(db) -> None:
    loaded = load_runtime_catalogs(db, source_id=SOURCE_ID)
    assert loaded.physical.default_schema == SCHEMA
    assert loaded.physical.all_tables() == validation_catalog().all_tables()
