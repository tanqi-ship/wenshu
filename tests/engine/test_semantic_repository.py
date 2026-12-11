"""M6 批次 1：catalog.sqlite 的等价迁移、不可变性与失败恢复。

判据是**等价**，不是"能读出来"。除了整份 ``==``，还逐个命名空间比 key 顺序
（字典相等不看顺序，而别名命中哪条恰恰由顺序决定），并确认同一 Intent 编译出
同一份 SQL —— 那才是下游真正依赖的东西。

失败恢复是 AGENTS.md 对数据库改动的硬要求：写入中途失败不能留下半份 revision，
读到坏数据必须报错，而不是拿一份缺维度的目录继续编译。
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace

import pytest

from app.engine.compiler import compile_sql, month_end_range
from app.engine.scope import RowPolicy, Scope
from app.engine.semantic.bank_mini import TABLE, semantic_catalog, validation_catalog
from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.models import Intent, MetricDef
from app.engine.semantic.repository import (
    SCHEMA_VERSION,
    RepositoryError,
    SqliteSemanticRepository,
    catalog_content_hash,
)
from app.engine.validation import validate_sql

REVISION = "bank-mini-v1"


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "catalog.sqlite"


@pytest.fixture
def repository(db_path):
    repo = SqliteSemanticRepository(db_path)
    repo.publish(REVISION, semantic_catalog(), source="test")
    return repo


def query(path, sql: str, *params):
    with sqlite3.connect(path) as db:
        return db.execute(sql, params).fetchall()


# ---------------------------------------------------------------------------
# 等价性
# ---------------------------------------------------------------------------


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
    # 落库不能改变 L4 结论：校验用的名字目录仍来自另一份来源（批次 3 才合并）。
    assert validate_sql(produced, catalog=validation_catalog(), intent=intent, dialect="sqlite").ok


# ---------------------------------------------------------------------------
# 不可变与幂等
# ---------------------------------------------------------------------------


def test_publish_is_idempotent_for_same_content(db_path) -> None:
    repo = SqliteSemanticRepository(db_path)
    catalog = semantic_catalog()
    first = repo.publish(REVISION, catalog)
    second = repo.publish(REVISION, catalog)
    assert first == second
    assert query(db_path, "SELECT COUNT(*) FROM semantic_revision")[0][0] == 1
    assert query(db_path, "SELECT COUNT(*) FROM metric WHERE revision = ?", REVISION)[0][0] == 3


def test_initialize_twice_keeps_existing_revisions(repository, db_path) -> None:
    repository.initialize()
    assert repository.revisions() == (REVISION,)
    assert repository.load(REVISION) == semantic_catalog()
    assert query(db_path, "SELECT COUNT(*) FROM dimension_value WHERE revision = ?", REVISION)[0][0] == 19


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
    # 拒绝之后原 revision 必须还是原来那份，不能被部分覆盖。
    assert repository.load(REVISION) == reference


def test_content_hash_changes_with_alias_order() -> None:
    """只改同义词顺序也得让哈希变——这是它区别于会话摘要的地方。"""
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


# ---------------------------------------------------------------------------
# 失败恢复与损坏检测
# ---------------------------------------------------------------------------


def test_orphan_code_values_are_rejected_and_leave_nothing_behind(repository, db_path) -> None:
    reference = semantic_catalog()
    broken = replace(reference, code_map={"ghost": {"某机构": "X999"}})
    with pytest.raises(RepositoryError) as error:
        repository.publish("bank-mini-v2", broken)
    assert error.value.code == "ASSET_REJECTED"
    # 关键：失败的 revision 不能存在，也不能有半行数据残留。
    assert "bank-mini-v2" not in repository.revisions()
    assert (
        query(db_path, "SELECT COUNT(*) FROM dimension_value WHERE revision = ?", "bank-mini-v2")[0][0] == 0
    )
    assert repository.load(REVISION) == reference


def test_duplicate_metric_code_bypassing_build_is_rejected(repository) -> None:
    """``SemanticCatalog.build`` 会按 code 静默去重；库里必须拒绝这种登记。"""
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


def test_unsupported_schema_version_is_not_guessed(repository, db_path) -> None:
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE semantic_revision SET schema_version = ? WHERE revision = ?", (999, REVISION))
    with pytest.raises(RepositoryError) as error:
        repository.load(REVISION)
    assert error.value.code == "SCHEMA_VERSION_UNSUPPORTED"


def test_corrupted_json_column_fails_instead_of_yielding_empty_tuple(repository, db_path) -> None:
    with sqlite3.connect(db_path) as db:
        db.execute(
            "UPDATE metric SET synonyms = 'oops' WHERE revision = ? AND code = 'npl_balance'", (REVISION,)
        )
    with pytest.raises(RepositoryError) as error:
        repository.load(REVISION)
    assert error.value.code == "ROW_INVALID"


def test_tampered_asset_is_detected_by_content_hash(repository, db_path) -> None:
    """绕过发布流程直接改库：内容哈希必须抓得住。"""
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE metric SET name = '改名' WHERE revision = ? AND code = 'npl_ratio'", (REVISION,))
    with pytest.raises(RepositoryError) as error:
        repository.load(REVISION)
    assert error.value.code == "CONTENT_MISMATCH"


def test_referenced_dimension_cannot_be_deleted(repository, db_path) -> None:
    """报表维度被引用时，删父表行必须被外键拦住。"""
    with sqlite3.connect(db_path) as db:
        db.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM dimension WHERE revision = ? AND code = 'product'", (REVISION,))
    # 数据完好，加载结果不变。
    assert repository.load(REVISION) == semantic_catalog()


# ---------------------------------------------------------------------------
# 元信息
# ---------------------------------------------------------------------------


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
    # v1 不受影响，回滚所需的旧版本仍然完整可读。
    assert repository.load(REVISION) == reference


def test_empty_catalog_is_not_a_valid_revision(repository) -> None:
    with pytest.raises(RepositoryError) as error:
        repository.publish("empty-v1", SemanticCatalog())
    assert error.value.code == "REVISION_EMPTY"


def test_code_map_group_order_not_identical_to_dimension_order_round_trips(tmp_path) -> None:
    """code_map 的组顺序是独立契约，不能由维度注册顺序或字母序推导。

    ``semantic_catalog()`` 里 code_map 的组顺序（org, parent_org, product）
    恰好与维度注册序（org, product, parent_org）不同；旧读回按
    ``dimension_code`` 字母序恢复组顺序，内容哈希不等即 CONTENT_MISMATCH。
    """
    catalog = replace(
        semantic_catalog(),
        code_map={
            "product": {"个人住房贷款": "LP01"},
            "org": {"总行": "H000"},
            "parent_org": {"总行": "H000"},
        },
    )
    path = tmp_path / "catalog.sqlite"
    repo = SqliteSemanticRepository(path)
    repo.publish("reordered", catalog, source="test")
    loaded = repo.load("reordered")
    assert list(loaded.code_map) == ["product", "org", "parent_org"]
    assert catalog_content_hash(loaded) == catalog_content_hash(catalog)
