"""行策略所在表必须进入来源计划；不能安全关联时 fail-closed。

背景：设计规定国家受限用户通过 ``customer.country`` 行策略限制 Chinook 销售
数据。若指标来源只有 ``invoice`` 且查询未要求国家维度，旧实现会跳过这条策略，
把“策略没加上”当成“策略不适用”。这里用确定性的来源计划修复并钉住负例。
"""

from __future__ import annotations

from datetime import date

import pytest

from app.engine.compiler import CompileError, compile_sql
from app.engine.coverage import route_compile_failure
from app.engine.scope import RowPolicy, Scope
from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.dimension import DimensionDef, LevelDef
from app.engine.semantic.models import Intent, MetricDef, RelationDef, TimeRange
from app.engine.validation import validate_sql
from app.engine.validation.catalog import Catalog
from app.engine.validation.policy import ValidationPolicy

POLICY = ValidationPolicy(
    snapshot_column="invoice_date",
    time_semantics="event_timestamp",
    org_columns={},
)
RANGE = TimeRange(grain="range", start=date(2020, 1, 1), end=date(2020, 1, 31))


def catalog(*relations: RelationDef) -> SemanticCatalog:
    return SemanticCatalog.build(
        metrics=[
            MetricDef(
                code="sales_amount",
                name="销售额",
                formula="SUM({tbl}.total)",
                source_tables=("invoice",),
            )
        ],
        dimensions=[
            DimensionDef(
                code="country",
                name="客户国家",
                levels={"default": LevelDef(group_by="country", table="customer")},
                default_level="default",
            ),
            DimensionDef(
                code="customer",
                name="客户",
                levels={"default": LevelDef(group_by="customer_id", display="last_name", table="customer")},
                default_level="default",
                value_kind="high_cardinality",
            ),
        ],
        relations=relations,
    )


def invoice_to_customer(*, cardinality: str = "many_to_one") -> RelationDef:
    return RelationDef(
        left_table="invoice",
        left_column="customer_id",
        right_table="customer",
        right_column="customer_id",
        join_type="INNER",
        cardinality=cardinality,  # type: ignore[arg-type]
    )


def customer_to_employee() -> RelationDef:
    return RelationDef(
        left_table="customer",
        left_column="support_rep_id",
        right_table="employee",
        right_column="employee_id",
        join_type="LEFT",
        cardinality="many_to_one",
    )


def physical() -> Catalog:
    return Catalog(
        schemas={
            "public": {
                "invoice": {"invoice_id", "customer_id", "invoice_date", "total"},
                "customer": {"customer_id", "country", "city", "last_name"},
                "employee": {"employee_id", "reports_to"},
            }
        },
        default_schema="public",
        case_sensitive=True,
    )


def compile_sales(catalog_: SemanticCatalog, scope: Scope, **intent_changes) -> str:
    intent = Intent(metric="销售额", time_range=RANGE, **intent_changes)
    return compile_sql(intent, catalog_, scope=scope, policy=POLICY, dialect="postgresql")


def test_policy_on_related_table_adds_join_and_applies_condition() -> None:
    scope = Scope.of(
        ["invoice", "customer"],
        row_policies=(RowPolicy(table="customer", column="country", values=("USA",)),),
    )
    sql = compile_sales(catalog(invoice_to_customer()), scope)
    assert "INNER JOIN customer AS t2" in sql
    assert "t1.customer_id = t2.customer_id" in sql
    assert "t2.country = 'USA'" in sql


def test_policy_join_sql_passes_independent_validation() -> None:
    scope = Scope.of(
        ["invoice", "customer"],
        row_policies=(RowPolicy(table="customer", column="country", values=("USA",)),),
    )
    catalog_ = catalog(invoice_to_customer())
    intent = Intent(metric="销售额", time_range=RANGE)
    sql = compile_sql(intent, catalog_, scope=scope, policy=POLICY, dialect="postgresql")
    result = validate_sql(
        sql,
        catalog=physical(),
        scope=scope,
        intent=intent,
        dialect="postgresql",
        policy=POLICY,
    )
    assert result.ok, result.codes


def test_policy_on_invisible_table_is_not_joined() -> None:
    # 银行既有契约：未参与本次 Scope 的表，其策略不加入、不过滤。
    scope = Scope.of(
        ["invoice"],
        row_policies=(RowPolicy(table="customer", column="country", values=("USA",)),),
    )
    sql = compile_sales(catalog(invoice_to_customer()), scope)
    assert "customer" not in sql
    assert "country" not in sql


def test_policy_table_without_relation_is_rejected() -> None:
    scope = Scope.of(
        ["invoice", "customer"],
        row_policies=(RowPolicy(table="customer", column="country", values=("USA",)),),
    )
    with pytest.raises(CompileError) as error:
        compile_sales(catalog(), scope)
    assert error.value.code == "POLICY_JOIN_UNSUPPORTED"


@pytest.mark.parametrize("cardinality", ["one_to_many", "many_to_many"])
def test_policy_table_with_unsafe_cardinality_is_rejected(cardinality: str) -> None:
    scope = Scope.of(
        ["invoice", "customer"],
        row_policies=(RowPolicy(table="customer", column="country", values=("USA",)),),
    )
    with pytest.raises(CompileError) as error:
        compile_sales(catalog(invoice_to_customer(cardinality=cardinality)), scope)
    assert error.value.code == "POLICY_JOIN_UNSUPPORTED"


def test_policy_table_beyond_two_table_limit_is_rejected() -> None:
    scope = Scope.of(
        ["invoice", "customer", "employee"],
        row_policies=(RowPolicy(table="employee", column="employee_id", values=("1",)),),
    )
    with pytest.raises(CompileError) as error:
        compile_sales(catalog(invoice_to_customer(), customer_to_employee()), scope, dimensions=("客户国家",))
    assert error.value.code == "POLICY_JOIN_UNSUPPORTED"


def test_policy_table_already_in_query_is_not_joined_twice() -> None:
    scope = Scope.of(
        ["invoice", "customer"],
        row_policies=(RowPolicy(table="customer", column="country", values=("USA",)),),
    )
    sql = compile_sales(catalog(invoice_to_customer()), scope, dimensions=("客户国家",))
    assert sql.count("JOIN customer") == 1
    assert "t2.country" in sql


def test_policy_join_failure_routes_to_out_of_scope() -> None:
    decision = route_compile_failure(CompileError("scope", "POLICY_JOIN_UNSUPPORTED", "x"))
    assert decision is not None
    assert decision.action == "refuse"
    assert decision.reason == "OUT_OF_SCOPE"
