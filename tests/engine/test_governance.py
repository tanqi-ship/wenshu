"""M6 批次 4：发布门禁与回滚状态机。

ADR-0020 的验收要求直接变成这里的断言：

* 无效指标来源、歧义别名、非法关系和高风险基数**不能发布**
* 草稿校验失败**不改变当前发布版本**——这是本批最重要的一条
* 发布的新版本能被绑定，旧版本仍可加载
* 回滚只切换读哪个 revision，**不删数据**

校验是纯函数，所以大部分用例不需要数据库；状态机用例才建库。
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from app.engine.compiler import compile_sql, month_end_range
from app.engine.execution import SQLiteExecutor
from app.engine.scope import Scope
from app.engine.semantic.bank_mini import ORG_TABLE, TABLE, semantic_catalog
from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.catalog_document import to_document
from app.engine.semantic.governance import (
    GovernanceError,
    SemanticGovernance,
    ValidationIssue,
    validate_catalog,
)
from app.engine.semantic.models import Intent, RelationDef
from app.engine.semantic.physical import (
    DataSource,
    PgPhysicalRepository,
    PhysicalKey,
    RelationEvidence,
)
from app.engine.semantic.repository import PgSemanticRepository
from app.engine.validation import validate_sql
from app.platform_db.namespace import namespace_for_locator
from scripts.build_physical_catalog import SCHEMA, SOURCE_ID, demo_keys, demo_tables
from scripts.catalog_yaml import main as catalog_yaml_main
from scripts.seed_sqlite_business import seed_business


@pytest.fixture
def gov_path(tmp_path) -> Path:
    return tmp_path / "catalog.sqlite"


@pytest.fixture
def gov(gov_path, pg_platform_url, monkeypatch) -> SemanticGovernance:
    monkeypatch.setenv("WENSHU_DATABASE_URL", pg_platform_url)
    ns = namespace_for_locator(gov_path)
    repository = PgSemanticRepository(pg_platform_url, namespace=ns)
    physical = PgPhysicalRepository(pg_platform_url, namespace=ns)
    physical.initialize()
    physical.register_source(DataSource(SOURCE_ID, "演示域", "fixture", "sqlite", default_schema=SCHEMA))
    physical.save_tables(SOURCE_ID, demo_tables(), keys=demo_keys())
    governance = SemanticGovernance(repository, physical)
    governance.initialize()
    return governance


def parts(gov: SemanticGovernance):
    return (
        gov.physical.load_catalog(SOURCE_ID),
        gov.physical.load_keys(SOURCE_ID),
        gov.physical.load_evidence(SOURCE_ID),
    )


def codes(issues) -> set[str]:
    return {issue.code for issue in issues}


def with_metric(catalog, code: str, **changes):
    return replace(
        catalog,
        metrics={
            key: replace(metric, **changes) if key == code else metric
            for key, metric in catalog.metrics.items()
        },
    )


# ---------------------------------------------------------------------------
# 校验纯函数
# ---------------------------------------------------------------------------


def test_demo_domain_passes_the_gate(gov) -> None:
    physical, keys, evidence = parts(gov)
    assert validate_catalog(semantic_catalog(), physical, keys=keys, evidence=evidence) == ()


def test_unknown_source_table_is_rejected(gov) -> None:
    physical, keys, evidence = parts(gov)
    broken = with_metric(semantic_catalog(), "loan_balance", source_tables=("ghost_table",))
    assert "METRIC_SOURCE_UNKNOWN" in codes(validate_catalog(broken, physical, keys=keys, evidence=evidence))


def test_missing_source_table_is_rejected(gov) -> None:
    physical, keys, evidence = parts(gov)
    broken = with_metric(semantic_catalog(), "loan_balance", source_tables=())
    assert "METRIC_SOURCE_MISSING" in codes(validate_catalog(broken, physical, keys=keys, evidence=evidence))


def test_formula_referencing_unknown_column_is_rejected(gov) -> None:
    physical, keys, evidence = parts(gov)
    broken = with_metric(semantic_catalog(), "loan_balance", formula="SUM(not_a_column)")
    assert "FORMULA_COLUMN_UNKNOWN" in codes(validate_catalog(broken, physical, keys=keys, evidence=evidence))


def test_formula_with_placeholder_is_checked_against_primary_table(gov) -> None:
    """带 {tbl} 的公式也要核对列，不能因为占位符就跳过。"""
    physical, keys, evidence = parts(gov)
    broken = with_metric(semantic_catalog(), "loan_balance", formula="SUM({tbl}.ghost_column)")
    assert "FORMULA_COLUMN_UNKNOWN" in codes(validate_catalog(broken, physical, keys=keys, evidence=evidence))


def test_unparsable_formula_is_rejected(gov) -> None:
    physical, keys, evidence = parts(gov)
    broken = with_metric(semantic_catalog(), "loan_balance", formula="SUM(")
    assert "FORMULA_INVALID" in codes(validate_catalog(broken, physical, keys=keys, evidence=evidence))


def test_empty_formula_is_rejected(gov) -> None:
    physical, keys, evidence = parts(gov)
    broken = with_metric(semantic_catalog(), "loan_balance", formula="   ")
    assert "FORMULA_INVALID" in codes(validate_catalog(broken, physical, keys=keys, evidence=evidence))


def test_ambiguous_metric_alias_is_rejected(gov) -> None:
    physical, keys, evidence = parts(gov)
    broken = with_metric(semantic_catalog(), "loan_balance", synonyms=("不良余额",))
    issues = validate_catalog(broken, physical, keys=keys, evidence=evidence)
    assert "ALIAS_AMBIGUOUS" in codes(issues)
    assert any("npl_balance" in issue.message for issue in issues)


def test_ambiguous_dimension_alias_is_rejected(gov) -> None:
    physical, keys, evidence = parts(gov)
    reference = semantic_catalog()
    broken = replace(
        reference,
        dimensions={
            code: replace(dimension, synonyms=("分行",)) if code != "org" else dimension
            for code, dimension in reference.dimensions.items()
        },
    )
    assert "ALIAS_AMBIGUOUS" in codes(validate_catalog(broken, physical, keys=keys, evidence=evidence))


def test_relation_with_unknown_column_is_rejected(gov) -> None:
    physical, keys, evidence = parts(gov)
    broken = replace(
        semantic_catalog(),
        relations=[RelationDef(TABLE, "ghost_column", ORG_TABLE, "org_no", cardinality="many_to_one")],
    )
    assert "RELATION_COLUMN_UNKNOWN" in codes(
        validate_catalog(broken, physical, keys=keys, evidence=evidence)
    )


def test_relation_with_unknown_table_is_rejected(gov) -> None:
    physical, keys, evidence = parts(gov)
    broken = replace(
        semantic_catalog(),
        relations=[RelationDef(TABLE, "org_no", "ghost", "org_no", cardinality="many_to_one")],
    )
    assert "RELATION_TABLE_UNKNOWN" in codes(validate_catalog(broken, physical, keys=keys, evidence=evidence))


def test_many_to_many_is_high_risk(gov) -> None:
    physical, keys, evidence = parts(gov)
    broken = replace(
        semantic_catalog(),
        relations=[RelationDef(TABLE, "org_no", ORG_TABLE, "org_no", cardinality="many_to_many")],
    )
    assert "CARDINALITY_HIGH_RISK" in codes(validate_catalog(broken, physical, keys=keys, evidence=evidence))


def test_observed_non_unique_right_column_contradicts_many_to_one(gov) -> None:
    """观测优先于键：即使登记了唯一键，真实观测说不唯一就拒绝。"""
    physical, keys, _ = parts(gov)
    evidence = (RelationEvidence(TABLE, "org_no", ORG_TABLE, "org_no", right_unique=False, scanned_rows=15),)
    issues = validate_catalog(semantic_catalog(), physical, keys=keys, evidence=evidence)
    assert "CARDINALITY_MISMATCH" in codes(issues)


def test_missing_evidence_and_key_is_unverified(gov) -> None:
    physical, _, evidence = parts(gov)
    issues = validate_catalog(semantic_catalog(), physical, keys=(), evidence=evidence)
    assert "CARDINALITY_UNVERIFIED" in codes(issues)


def test_unknown_cardinality_needs_no_evidence(gov) -> None:
    physical, _, _ = parts(gov)
    relaxed = replace(
        semantic_catalog(),
        relations=[RelationDef(TABLE, "org_no", ORG_TABLE, "org_no", cardinality="unknown")],
    )
    assert validate_catalog(relaxed, physical, keys=(), evidence=()) == ()


def test_composite_unique_key_does_not_prove_single_column_unique(gov) -> None:
    """复合唯一键 (a, b) 不保证 a 单独唯一，拿它当证据会放过扩行。"""
    physical, _, _ = parts(gov)
    composite = (
        PhysicalKey(
            table=ORG_TABLE,
            key_name="uq_pair",
            kind="unique",
            columns=("org_no", "org_nm"),
            schema_name=SCHEMA,
        ),
    )
    issues = validate_catalog(semantic_catalog(), physical, keys=composite, evidence=())
    assert "CARDINALITY_UNVERIFIED" in codes(issues)


def test_validation_reports_all_issues_not_just_the_first(gov) -> None:
    physical, keys, evidence = parts(gov)
    # 主表合法（所以公式列能核对），但额外来源表未登记：两个独立问题都要报出来。
    broken = with_metric(
        semantic_catalog(),
        "loan_balance",
        formula="SUM(ghost_a)",
        source_tables=(TABLE, "ghost_table"),
    )
    issues = validate_catalog(broken, physical, keys=keys, evidence=evidence)
    assert {"METRIC_SOURCE_UNKNOWN", "FORMULA_COLUMN_UNKNOWN"} <= codes(issues)


def test_unknown_primary_table_reports_table_not_column(gov) -> None:
    """表本身未登记时无从判断列，该报表未知而不是列未知。"""
    physical, keys, evidence = parts(gov)
    broken = with_metric(
        semantic_catalog(), "loan_balance", formula="SUM(ghost_a)", source_tables=("ghost_table",)
    )
    assert "FORMULA_TABLE_UNKNOWN" in codes(validate_catalog(broken, physical, keys=keys, evidence=evidence))


# ---------------------------------------------------------------------------
# 草稿与发布
# ---------------------------------------------------------------------------


def test_draft_round_trips(gov) -> None:
    gov.save_draft("d1", semantic_catalog(), note="初稿")
    assert gov.load_draft("d1") == semantic_catalog()
    assert gov.drafts() == ("d1",)


def test_empty_draft_is_rejected(gov) -> None:
    empty = SemanticCatalog.build(metrics=[], dimensions=[], relations=[], reports=[])
    with pytest.raises(GovernanceError) as error:
        gov.save_draft("d1", empty)
    assert error.value.code == "DRAFT_INVALID"


def test_publish_sets_current_revision(gov) -> None:
    gov.save_draft("d1", semantic_catalog())
    digest = gov.publish_draft("d1", "v1")
    assert gov.current_revision() == "v1"
    assert gov.current_catalog() == semantic_catalog()
    assert digest
    assert [row["revision"] for row in gov.publications()] == ["v1"]


def test_failed_validation_leaves_current_revision_untouched(gov) -> None:
    """本批最重要的验收：草稿校验失败不改变当前发布版本。"""
    gov.save_draft("good", semantic_catalog())
    gov.publish_draft("good", "v1")
    broken = with_metric(semantic_catalog(), "loan_balance", formula="SUM(ghost_column)")
    gov.save_draft("bad", broken)
    with pytest.raises(GovernanceError) as error:
        gov.publish_draft("bad", "v2")
    assert error.value.code == "VALIDATION_FAILED"
    assert gov.current_revision() == "v1"
    assert gov.current_catalog() == semantic_catalog()
    assert [row["revision"] for row in gov.publications()] == ["v1"]
    # 失败的草稿连 revision 都不该写进去。
    assert "v2" not in gov.repository.revisions()


def test_validation_failure_is_recorded_as_a_run(gov) -> None:
    broken = with_metric(semantic_catalog(), "loan_balance", formula="SUM(ghost_column)")
    gov.save_draft("bad", broken)
    report = gov.validate_draft("bad")
    assert not report.ok
    assert "FORMULA_COLUMN_UNKNOWN" in codes(report.issues)
    assert isinstance(report.issues[0], ValidationIssue)


def test_publish_revalidates_instead_of_trusting_an_old_run(gov) -> None:
    """草稿改过之后，旧的通过记录不能放行。"""
    gov.save_draft("d1", semantic_catalog())
    assert gov.validate_draft("d1").ok
    gov.save_draft("d1", with_metric(semantic_catalog(), "loan_balance", formula="SUM(ghost)"))
    with pytest.raises(GovernanceError) as error:
        gov.publish_draft("d1", "v1")
    assert error.value.code == "VALIDATION_FAILED"
    assert gov.current_revision() is None


def test_old_revision_still_loadable_after_new_publish(gov) -> None:
    gov.save_draft("d1", semantic_catalog())
    gov.publish_draft("d1", "v1")
    changed = with_metric(semantic_catalog(), "loan_balance", synonyms=("各项贷款余额", "贷款", "新别名"))
    gov.save_draft("d2", changed)
    gov.publish_draft("d2", "v2")
    assert gov.current_revision() == "v2"
    assert gov.repository.load("v1") == semantic_catalog()
    assert gov.repository.load("v2") == changed


def test_publish_is_idempotent_for_same_content(gov) -> None:
    gov.save_draft("d1", semantic_catalog())
    first = gov.publish_draft("d1", "v1")
    second = gov.publish_draft("d1", "v1")
    assert first == second
    assert gov.current_revision() == "v1"


# ---------------------------------------------------------------------------
# 回滚
# ---------------------------------------------------------------------------


def test_rollback_switches_current_and_keeps_data(gov) -> None:
    gov.save_draft("d1", semantic_catalog())
    gov.publish_draft("d1", "v1")
    changed = with_metric(semantic_catalog(), "loan_balance", synonyms=("各项贷款余额", "贷款", "新别名"))
    gov.save_draft("d2", changed)
    gov.publish_draft("d2", "v2")
    gov.rollback("v1", reason="口径回归")
    assert gov.current_revision() == "v1"
    assert gov.current_catalog() == semantic_catalog()
    # 回滚不删数据：两个版本都还在，历史也留着。
    assert set(gov.repository.revisions()) == {"v1", "v2"}
    assert [row["revision"] for row in gov.publications()] == ["v1", "v2"]
    assert gov.rollbacks()[0]["from_revision"] == "v2"
    assert gov.rollbacks()[0]["to_revision"] == "v1"


def test_rollback_to_never_published_revision_is_rejected(gov) -> None:
    gov.save_draft("d1", semantic_catalog())
    gov.publish_draft("d1", "v1")
    # 直接写进仓储但没走发布流程的版本，不算"已有发布版本"。
    gov.repository.publish("v-raw", semantic_catalog())
    with pytest.raises(GovernanceError) as error:
        gov.rollback("v-raw")
    assert error.value.code == "REVISION_NOT_PUBLISHED"
    assert gov.current_revision() == "v1"


def test_rollback_to_current_is_rejected(gov) -> None:
    gov.save_draft("d1", semantic_catalog())
    gov.publish_draft("d1", "v1")
    with pytest.raises(GovernanceError) as error:
        gov.rollback("v1")
    assert error.value.code == "ROLLBACK_NO_OP"


def test_rollback_without_current_is_rejected(gov) -> None:
    with pytest.raises(GovernanceError) as error:
        gov.rollback("v1")
    assert error.value.code == "NO_CURRENT_REVISION"


def test_current_catalog_without_publication_is_rejected(gov) -> None:
    with pytest.raises(GovernanceError) as error:
        gov.current_catalog()
    assert error.value.code == "NO_CURRENT_REVISION"


def test_rollback_can_be_repeated_forward_and_back(gov) -> None:
    gov.save_draft("d1", semantic_catalog())
    gov.publish_draft("d1", "v1")
    changed = with_metric(semantic_catalog(), "loan_balance", synonyms=("各项贷款余额", "贷款", "新别名"))
    gov.save_draft("d2", changed)
    gov.publish_draft("d2", "v2")
    gov.rollback("v1")
    gov.rollback("v2")
    gov.rollback("v1")
    assert gov.current_revision() == "v1"
    assert len(gov.rollbacks()) == 3


# ---------------------------------------------------------------------------
# 端到端验收：回滚后同业务库同 Scope 复现旧结果
# ---------------------------------------------------------------------------


def test_rollback_reproduces_the_old_result_on_real_data(gov, tmp_path) -> None:
    """ADR-0020 验收第 4 条。不是比 SQL 文本，是比**真实执行结果**。

    用不 JOIN 的 Intent：minimal 业务库只有主表与一个报表分表，没有 dim_org。
    """
    business = tmp_path / "business.db"
    seed_business(business)
    executor = SQLiteExecutor(business)
    scope = Scope.of([TABLE])
    intent = Intent(metric="贷款余额", time_range=month_end_range(2026, 4))

    gov.save_draft("d1", semantic_catalog())
    gov.publish_draft("d1", "v1")
    sql_v1 = compile_sql(intent, gov.current_catalog(), scope=scope)
    before = executor.execute(sql_v1)

    # 改口径：同一个指标翻倍。它能过发布门禁（列与来源都合法），但结果不同。
    doubled = with_metric(semantic_catalog(), "loan_balance", formula="SUM(current_balnc_cny) * 2")
    gov.save_draft("d2", doubled)
    gov.publish_draft("d2", "v2")
    sql_v2 = compile_sql(intent, gov.current_catalog(), scope=scope)
    during = executor.execute(sql_v2)
    assert during.rows != before.rows, "口径真的变了，否则这个测试证明不了任何事"

    gov.rollback("v1", reason="口径回归")
    sql_after = compile_sql(intent, gov.current_catalog(), scope=scope)
    assert sql_after == sql_v1
    assert executor.execute(sql_after).rows == before.rows
    # 回滚后的产物仍须过 L4，而且用的是从物理目录读出的名字目录。
    checked = validate_sql(
        sql_after,
        catalog=gov.physical.load_catalog(SOURCE_ID),
        intent=intent,
        scope=scope,
        dialect="sqlite",
    )
    assert checked.ok, checked.codes


# ---------------------------------------------------------------------------
# YAML 导入不得绕过门禁（ADR-0020 第 5 条）
# ---------------------------------------------------------------------------


def write_artifact(tmp_path, catalog, revision: str):
    artifact = tmp_path / f"{revision}.yaml"
    artifact.write_text(
        yaml.safe_dump(to_document(catalog, revision=revision), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return artifact


def test_yaml_import_publishes_through_governance(gov, gov_path, tmp_path) -> None:
    artifact = write_artifact(tmp_path, semantic_catalog(), "v-yaml")
    assert catalog_yaml_main(["import", "--file", str(artifact), "--db", str(gov_path)]) == 0
    assert gov.current_revision() == "v-yaml"
    assert gov.current_catalog() == semantic_catalog()
    assert [row["revision"] for row in gov.publications()] == ["v-yaml"]


def test_yaml_import_of_invalid_catalog_keeps_current(gov, gov_path, tmp_path) -> None:
    gov.save_draft("d1", semantic_catalog())
    gov.publish_draft("d1", "v1")
    broken = with_metric(semantic_catalog(), "loan_balance", formula="SUM(ghost_column)")
    artifact = write_artifact(tmp_path, broken, "v-bad")
    assert catalog_yaml_main(["import", "--file", str(artifact), "--db", str(gov_path)]) == 1
    assert gov.current_revision() == "v1"
    assert "v-bad" not in gov.repository.revisions()


def test_yaml_import_without_physical_catalog_fails_closed(tmp_path, pg_platform_url, monkeypatch) -> None:
    """没有名字目录就无法核对指标来源，此时必须拒绝而不是直接发布。"""
    monkeypatch.setenv("WENSHU_DATABASE_URL", pg_platform_url)
    path = tmp_path / "empty.sqlite"
    ns = namespace_for_locator(path)
    repository = PgSemanticRepository(pg_platform_url, namespace=ns)
    physical = PgPhysicalRepository(pg_platform_url, namespace=ns)
    physical.initialize()
    physical.register_source(DataSource(SOURCE_ID, "空目录", "fixture", "sqlite", default_schema=SCHEMA))
    governance = SemanticGovernance(repository, physical)
    governance.initialize()
    artifact = write_artifact(tmp_path, semantic_catalog(), "v-orphan")
    assert catalog_yaml_main(["import", "--file", str(artifact), "--db", str(path)]) == 1
    assert governance.current_revision() is None
