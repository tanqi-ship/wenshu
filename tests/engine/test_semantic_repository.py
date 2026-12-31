"""M6 批次 1（S-1.4 PG 版）：语义快照等价性、不可变性与失败恢复。

判据是**等价**，不是"能读出来"。除了整份 ``==``，还逐个命名空间比 key 顺序，
并确认同一 Intent 编译出同一份 SQL。数据库改为平台 PostgreSQL ``catalog`` schema，
按 ``namespace`` 隔离；写入中途失败不能留下半份 revision。
"""

from __future__ import annotations

from dataclasses import replace

import pytest
import sqlalchemy as sa

from app.engine.compiler import compile_sql, month_end_range
from app.engine.scope import RowPolicy, Scope
from app.engine.semantic.bank_mini import TABLE, semantic_catalog, validation_catalog
from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.models import Intent, MetricDef
from app.engine.semantic.repository import (
    SCHEMA_VERSION,
    PgSemanticRepository,
    RepositoryError,
    catalog_content_hash,
)
from app.engine.validation import validate_sql
from app.platform_db.namespace import namespace_for_locator

REVISION = "bank-mini-v1"


@pytest.fixture
def db_path(tmp_path, pg_platform_url, monkeypatch):
    monkeypatch.setenv("WENSHU_DATABASE_URL", pg_platform_url)
    return tmp_path / "catalog.sqlite"


@pytest.fixture
def repository(db_path, pg_platform_url):
    repo = PgSemanticRepository(pg_platform_url, namespace=namespace_for_locator(db_path))
    repo.publish(REVISION, semantic_catalog(), source="test")
    return repo


def _count(repository, table: str, *, revision: str | None = None) -> int:
    where = "WHERE namespace = :ns" + (" AND revision = :rev" if revision is not None else "")
    params: dict = {"ns": repository.namespace}
    if revision is not None:
        params["rev"] = revision
    with repository.engine.connect() as conn:
        return int(
            conn.execute(sa.text(f"SELECT COUNT(*) FROM catalog.{table} {where}"), params).scalar_one()
        )


def test_loaded_catalog_equals_bank_mini(repository) -> None:
    assert repository.load(REVISION) == semantic_catalog()


def test_registration_order_is_preserved(repository) -> None:
    reference = semantic_catalog()
    loaded = repository.load(REVISION)
    assert list(loaded.metrics) == list(reference.metrics)
    assert list(loaded.dimensions) == list(reference.dimensions)
    assert list(loaded.reports) == list(reference.reports)
    assert list(loaded.code_map) == list(reference.code_map)


def test_synonym_and_code_order_is_preserved(repository) -> None:
    reference = semantic_catalog()
    loaded = repository.load(REVISION)
    for code, metric in reference.metrics.items():
        assert loaded.metrics[code].synonyms == metric.synonyms, code
    for code, mapping in reference.code_map.items():
        assert list(loaded.code_map[code]) == list(mapping), code


def test_dimension_levels_and_relations_order_is_preserved(repository) -> None:
    reference = semantic_catalog()
    loaded = repository.load(REVISION)
    for code, dimension in reference.dimensions.items():
        assert list(loaded.dimensions[code].levels) == list(dimension.levels), code
        assert loaded.dimensions[code].levels == dimension.levels, code
    assert [(r.left_table, r.right_table) for r in loaded.relations] == [
        (r.left_table, r.right_table) for r in reference.relations
    ]


def test_every_asset_field_survives_the_round_trip(repository) -> None:
    reference = semantic_catalog()
    loaded = repository.load(REVISION)
    for code, metric in reference.metrics.items():
        assert loaded.metrics[code] == metric, code
    for code, dimension in reference.dimensions.items():
        restored = loaded.dimensions[code]
        assert restored.name == dimension.name
        assert restored.default_level == dimension.default_level
        assert restored.value_kind == dimension.value_kind, code
    report = reference.reports["npl_ratio"]
    assert loaded.reports["npl_ratio"].partitions == report.partitions
    assert loaded.reports["npl_ratio"].value_column == report.value_column


def test_compiled_sql_is_identical_through_loaded_catalog(repository) -> None:
    intent = Intent(
        metric="不良贷款率",
        time_range=month_end_range(2026, 4),
        dimensions=("机构",),
        top_n=3,
    )
    scope = Scope.of(
        [TABLE],
        row_policies=(RowPolicy(table=TABLE, column="org_no", values=("B001", "B002"), operator="in"),),
    )
    reference = semantic_catalog()
    produced = compile_sql(intent, repository.load(REVISION), scope=scope)
    assert produced == compile_sql(intent, reference, scope=scope)
    assert validate_sql(produced, catalog=validation_catalog(), intent=intent, dialect="sqlite").ok


def test_publish_is_idempotent_for_same_content(db_path, pg_platform_url) -> None:
    repo = PgSemanticRepository(pg_platform_url, namespace=namespace_for_locator(db_path))
    catalog = semantic_catalog()
    first = repo.publish(REVISION, catalog)
    second = repo.publish(REVISION, catalog)
    assert first == second
    assert _count(repo, "semantic_revision") == 1
    assert _count(repo, "metric", revision=REVISION) == 3


def test_initialize_twice_keeps_existing_revisions(repository) -> None:
    repository.initialize()
    assert repository.revisions() == (REVISION,)
    assert repository.load(REVISION) == semantic_catalog()
    assert _count(repository, "dimension_value", revision=REVISION) == 19


def test_different_content_for_existing_revision_is_rejected(repository) -> None:
    reference = semantic_catalog()
    changed = replace(
        reference,
        metrics={
            code: replace(metric, unit="万元") if code == "loan_balance" else metric
            for code, metric in reference.metrics.items()
        },
    )
    with pytest.raises(RepositoryError) as error:
        repository.publish(REVISION, changed)
    assert error.value.code == "REVISION_IMMUTABLE"
    assert repository.load(REVISION) == reference


def test_content_hash_changes_with_alias_order() -> None:
    reference = semantic_catalog()
    reordered = replace(
        reference,
        dimensions={
            code: replace(dimension, synonyms=tuple(reversed(dimension.synonyms)))
            if code == "product"
            else dimension
            for code, dimension in reference.dimensions.items()
        },
    )
    assert reordered.dimensions["product"].synonyms != reference.dimensions["product"].synonyms
    assert catalog_content_hash(reference) != catalog_content_hash(reordered)


def test_orphan_code_values_are_rejected_and_leave_nothing_behind(repository) -> None:
    reference = semantic_catalog()
    broken = replace(reference, code_map={"ghost": {"某机构": "X999"}})
    with pytest.raises(RepositoryError) as error:
        repository.publish("bank-mini-v2", broken)
    assert error.value.code == "ASSET_REJECTED"
    assert "bank-mini-v2" not in repository.revisions()
    assert _count(repository, "dimension_value", revision="bank-mini-v2") == 0
    assert repository.load(REVISION) == reference


def test_duplicate_metric_code_bypassing_build_is_rejected(repository) -> None:
    doubled = SemanticCatalog(
        metrics={
            "first": MetricDef(code="loan_balance", name="贷款余额", formula="SUM(a)"),
            "second": MetricDef(code="loan_balance", name="贷款余额副本", formula="SUM(b)"),
        }
    )
    with pytest.raises(RepositoryError) as error:
        repository.publish("bank-mini-v3", doubled)
    assert error.value.code == "ASSET_REJECTED"
    assert "bank-mini-v3" not in repository.revisions()


def test_unknown_revision_is_reported(repository) -> None:
    with pytest.raises(RepositoryError) as error:
        repository.load("nope-v9")
    assert error.value.code == "REVISION_NOT_FOUND"


@pytest.mark.parametrize("revision", ["", " ", "bad name", "-lead", "x" * 65])
def test_malformed_revision_names_are_rejected(repository, revision) -> None:
    with pytest.raises(RepositoryError) as error:
        repository.publish(revision, semantic_catalog())
    assert error.value.code in {"REVISION_INVALID", "ASSET_INVALID"}


def test_unsupported_schema_version_is_not_guessed(repository) -> None:
    with repository.engine.begin() as conn:
        conn.execute(
            sa.text(
                "UPDATE catalog.semantic_revision SET schema_version = 999"
                " WHERE namespace = :ns AND revision = :rev"
            ),
            {"ns": repository.namespace, "rev": REVISION},
        )
    with pytest.raises(RepositoryError) as error:
        repository.load(REVISION)
    assert error.value.code == "SCHEMA_VERSION_UNSUPPORTED"


def test_corrupted_json_column_fails_instead_of_yielding_empty_tuple(repository) -> None:
    with repository.engine.begin() as conn:
        conn.execute(
            sa.text(
                "UPDATE catalog.metric SET synonyms = 'oops'"
                " WHERE namespace = :ns AND revision = :rev AND code = 'npl_balance'"
            ),
            {"ns": repository.namespace, "rev": REVISION},
        )
    with pytest.raises(RepositoryError) as error:
        repository.load(REVISION)
    assert error.value.code == "ROW_INVALID"


def test_tampered_asset_is_detected_by_content_hash(repository) -> None:
    with repository.engine.begin() as conn:
        conn.execute(
            sa.text(
                "UPDATE catalog.metric SET name = '改名'"
                " WHERE namespace = :ns AND revision = :rev AND code = 'npl_ratio'"
            ),
            {"ns": repository.namespace, "rev": REVISION},
        )
    with pytest.raises(RepositoryError) as error:
        repository.load(REVISION)
    assert error.value.code == "CONTENT_MISMATCH"


def test_referenced_dimension_cannot_be_deleted(repository) -> None:
    with pytest.raises(sa.exc.IntegrityError), repository.engine.begin() as conn:
        conn.execute(
            sa.text(
                "DELETE FROM catalog.dimension WHERE namespace = :ns AND revision = :rev AND code = 'product'"
            ),
            {"ns": repository.namespace, "rev": REVISION},
        )
    assert repository.load(REVISION) == semantic_catalog()


def test_revisions_and_describe(repository) -> None:
    reference = semantic_catalog()
    other = replace(
        reference, metrics={code: replace(m, unit="万元") for code, m in reference.metrics.items()}
    )
    repository.publish("bank-mini-v2", other, source="second", note="改单位")
    assert repository.revisions() == (REVISION, "bank-mini-v2")
    described = repository.describe("bank-mini-v2")
    assert described["source"] == "second"
    assert described["note"] == "改单位"
    assert described["schema_version"] == SCHEMA_VERSION
    assert repository.load(REVISION) == reference


def test_empty_catalog_is_not_a_valid_revision(repository) -> None:
    with pytest.raises(RepositoryError) as error:
        repository.publish("empty-v1", SemanticCatalog())
    assert error.value.code == "REVISION_EMPTY"


def test_code_map_group_order_not_identical_to_dimension_order_round_trips(tmp_path, pg_platform_url) -> None:
    catalog = replace(
        semantic_catalog(),
        code_map={
            "product": {"个人住房贷款": "LP01"},
            "org": {"总行": "H000"},
            "parent_org": {"总行": "H000"},
        },
    )
    path = tmp_path / "catalog.sqlite"
    repo = PgSemanticRepository(pg_platform_url, namespace=namespace_for_locator(path))
    repo.publish("reordered", catalog, source="test")
    loaded = repo.load("reordered")
    assert list(loaded.code_map) == ["product", "org", "parent_org"]
    assert catalog_content_hash(loaded) == catalog_content_hash(catalog)
