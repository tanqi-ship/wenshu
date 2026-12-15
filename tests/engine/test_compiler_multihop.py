"""第二批：多跳关联的唯一生成树规划、L4 结构规则与确定性拒绝边界。

形状固定为 Chinook 的安全链：``invoice → customer → employee``。
银行的两表路径不在本文件里重复（见 ``test_compiler_join.py``）。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest
from sqlglot import exp

from app.engine.compiler import CompileError, compile_intent
from app.engine.scope import RowPolicy, Scope
from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.dimension import DimensionDef, LevelDef
from app.engine.semantic.models import Intent, MetricDef, RelationDef, TimeRange
from app.engine.validation import validate_sql
from app.engine.validation.catalog import Catalog
from app.engine.validation.policy import ValidationPolicy

RANGE = TimeRange(grain="range", start=date(2021, 1, 1), end=date(2025, 12, 31))

MULTI_HOP_POLICY = ValidationPolicy(
    snapshot_column="invoice_date",
    time_semantics="event_timestamp",
    org_columns={},
    allow_join_with_delta_and_top_n=True,
    allow_multi_hop_joins=True,
    max_tables_plain=4,
)


def metric() -> MetricDef:
    return MetricDef(
        code="sales_amount",
        name="销售额",
        formula="SUM({tbl}.total)",
        unit="数据集货币",
        domain="chinook",
        source_tables=("invoice",),
        synonyms=("销售总额",),
    )


def dimension(code: str, name: str, table: str, group_by: str, display: str = "") -> DimensionDef:
    return DimensionDef(
        code,
        name,
        levels={"default": LevelDef(group_by, table=table, display=display)},
        value_kind="high_cardinality",
    )


def relations() -> tuple[RelationDef, ...]:
    return (
        RelationDef("invoice", "customer_id", "customer", "customer_id", "INNER", "many_to_one"),
        RelationDef("customer", "support_rep_id", "employee", "employee_id", "LEFT", "many_to_one"),
        RelationDef("invoice", "invoice_id", "invoice_line", "invoice_id", "INNER", "one_to_many"),
        RelationDef("invoice_line", "track_id", "track", "track_id", "INNER", "many_to_one"),
    )


def catalog(
    *, dims: tuple[DimensionDef, ...] = (), rels: tuple[RelationDef, ...] | None = None
) -> SemanticCatalog:
    base = (
        dimension("country", "客户国家", "customer", "country"),
        dimension("sales_rep", "销售代表", "employee", "employee_id", "last_name"),
    )
    return SemanticCatalog.build(
        metrics=[metric()],
        dimensions=[*base, *dims],
        relations=relations() if rels is None else rels,
    )


def physical() -> Catalog:
    return Catalog(
        schemas={
            "public": {
                "invoice": {"invoice_id", "customer_id", "invoice_date", "total"},
                "customer": {"customer_id", "country", "city", "last_name", "support_rep_id"},
                "employee": {"employee_id", "last_name"},
                "invoice_line": {"invoice_id", "track_id", "unit_price", "quantity"},
                "track": {"track_id", "name"},
            }
        },
        default_schema="public",
        case_sensitive=True,
    )


def intent(**changes: object) -> Intent:
    return replace(Intent(metric="销售额", time_range=RANGE), **changes)


def compile_error(
    code: str,
    *,
    stage: str = "type_check",
    target: Intent | None = None,
    semantic: SemanticCatalog | None = None,
    policy: ValidationPolicy = MULTI_HOP_POLICY,
    scope: Scope | None = None,
) -> CompileError:
    with pytest.raises(CompileError) as error:
        compile_intent(
            target or intent(),
            semantic if semantic is not None else catalog(),
            scope=scope,
            policy=policy,
            dialect="postgresql",
        )
    assert (error.value.stage, error.value.code) == (stage, code)
    return error.value


def statement(
    target: Intent, *, semantic: SemanticCatalog | None = None, scope: Scope | None = None
) -> exp.Query:
    return compile_intent(
        target,
        semantic if semantic is not None else catalog(),
        scope=scope,
        policy=MULTI_HOP_POLICY,
        dialect="postgresql",
    )


def test_three_table_chain_binds_each_hop_to_its_own_alias() -> None:
    compiled = statement(intent(dimensions=("销售代表",)))
    assert len(list(compiled.find_all(exp.Select))) == 1
    assert [table.name for table in compiled.find_all(exp.Table)] == ["invoice", "customer", "employee"]
    joins = compiled.args["joins"]
    assert len(joins) == 2
    assert joins[0].args["kind"] == "INNER"
    assert joins[0].args["on"].sql() == "t1.customer_id = t2.customer_id"
    # 第二跳是目录里声明的 LEFT：保留侧是已引入的 customer，不反转。
    assert joins[1].args["side"] == "LEFT"
    assert joins[1].args["on"].sql() == "t2.support_rep_id = t3.employee_id"
    assert compiled.args["group"].expressions[0].sql() == "t3.employee_id"
    assert compiled.expressions[1].sql() == "MAX(t3.last_name) AS last_name"
    assert compiled.expressions[2].this.sql() == "SUM(t1.total)"


def test_multi_hop_sql_passes_independent_validation() -> None:
    compiled = statement(intent(dimensions=("销售代表",)))
    result = validate_sql(
        compiled.sql(dialect="postgres"),
        catalog=physical(),
        intent=intent(dimensions=("销售代表",)),
        dialect="postgresql",
        policy=MULTI_HOP_POLICY,
    )
    assert result.ok, result.feedback()


def test_two_dimensions_on_one_tree_share_the_bridge_table() -> None:
    compiled = statement(intent(dimensions=("客户国家", "销售代表")))
    assert [table.name for table in compiled.find_all(exp.Table)] == ["invoice", "customer", "employee"]
    assert len(compiled.args["joins"]) == 2
    assert [column.sql() for column in compiled.args["group"].expressions] == [
        "t2.country",
        "t3.employee_id",
    ]


def test_chain_composes_with_global_top_n_and_range_delta() -> None:
    topn = statement(intent(dimensions=("销售代表",), top_n=3))
    assert topn.args["limit"].expression.this == "3"
    assert len(topn.args["joins"]) == 2

    delta = statement(
        intent(
            dimensions=("销售代表",),
            comparison="delta",
            base_time_range=TimeRange(grain="range", start=date(2022, 1, 1), end=date(2022, 12, 31)),
        )
    )
    assert len(delta.args["joins"]) == 2
    assert "t1.invoice_date >=" in delta.sql(dialect="postgres")


def test_missing_path_is_rejected_instead_of_dropping_the_dimension() -> None:
    without_bridge = relations()[:1]
    compile_error(
        "JOIN_PATH_MISSING",
        stage="symbol_table",
        target=intent(dimensions=("销售代表",)),
        semantic=catalog(rels=without_bridge),
    )


def test_two_paths_to_the_same_table_are_ambiguous() -> None:
    shortcut = (
        *relations(),
        RelationDef("invoice", "customer_id", "employee", "employee_id", "INNER", "many_to_one"),
    )
    compile_error(
        "JOIN_PATH_AMBIGUOUS",
        target=intent(dimensions=("销售代表",)),
        semantic=catalog(rels=shortcut),
    )


def test_fan_out_hop_is_refused_before_any_sql_is_built() -> None:
    """invoice → invoice_line 是一对多：接上去会把主表金额按明细行重复累计。"""
    line_dimension = dimension("line_track", "明细曲目", "track", "track_id", "name")
    compile_error(
        "JOIN_CARDINALITY_UNSAFE",
        target=intent(dimensions=("明细曲目",)),
        semantic=catalog(dims=(line_dimension,)),
    )


def test_conflicting_parents_surface_as_ambiguity() -> None:
    """同一个中间表被两条路径到达：下游目标因此有两条路径，先落到歧义。"""
    line_dimension = dimension("line_track", "明细曲目", "track", "track_id", "name")
    rels = (
        *relations(),
        RelationDef("customer", "customer_id", "track", "track_id", "INNER", "many_to_one"),
    )
    semantic = SemanticCatalog.build(
        metrics=[metric()],
        dimensions=[
            dimension("country", "客户国家", "customer", "country"),
            dimension("sales_rep", "销售代表", "employee", "employee_id", "last_name"),
            line_dimension,
        ],
        relations=rels,
    )
    compile_error(
        "JOIN_PATH_AMBIGUOUS",
        target=intent(dimensions=("销售代表", "明细曲目")),
        semantic=semantic,
    )


def test_self_relation_never_creates_a_second_alias_for_one_table() -> None:
    """自关联关系不参与路径搜索：同一张表不会以两个别名出现。"""
    rels = (
        *relations(),
        RelationDef("customer", "customer_id", "customer", "support_rep_id", "INNER", "many_to_one"),
    )
    compiled = statement(intent(dimensions=("客户国家",)), semantic=catalog(rels=rels))
    assert [table.name for table in compiled.find_all(exp.Table)] == ["invoice", "customer"]


def test_table_cap_is_its_own_failure() -> None:
    compile_error(
        "JOIN_TABLE_LIMIT",
        target=intent(dimensions=("销售代表",)),
        policy=replace(MULTI_HOP_POLICY, max_tables_plain=2),
    )


def test_switch_off_keeps_the_two_table_contract() -> None:
    """关掉开关就回到 ADR-0009：跨两跳的表之间没有直接关系，缺关系就拒。"""
    compile_error(
        "JOIN_RELATION_MISSING",
        stage="symbol_table",
        target=intent(dimensions=("销售代表",)),
        policy=replace(MULTI_HOP_POLICY, allow_multi_hop_joins=False),
    )
    compile_error(
        "JOIN_TABLE_LIMIT",
        target=intent(dimensions=("客户国家", "销售代表")),
        policy=replace(MULTI_HOP_POLICY, allow_multi_hop_joins=False),
    )


def test_reversed_left_relation_is_refused() -> None:
    reversed_left = (
        relations()[0],
        RelationDef("employee", "employee_id", "customer", "support_rep_id", "LEFT", "one_to_many"),
    )
    compile_error(
        "JOIN_TYPE_UNSUPPORTED",
        target=intent(dimensions=("销售代表",)),
        semantic=catalog(rels=reversed_left),
    )


def test_row_policy_on_the_far_table_is_applied_with_its_own_alias() -> None:
    scope = Scope.of(
        ["invoice", "customer", "employee"],
        row_policies=(RowPolicy(table="employee", column="employee_id", values=[3]),),
    )
    compiled = statement(intent(dimensions=("销售代表",)), scope=scope)
    assert "t3.employee_id = '3'" in compiled.sql(dialect="postgres")


def test_unreachable_policy_table_fails_closed() -> None:
    scope = Scope.of(
        ["invoice", "customer", "employee", "track"],
        row_policies=(RowPolicy(table="track", column="track_id", values=[1]),),
    )
    compile_error("POLICY_JOIN_UNSUPPORTED", stage="scope", target=intent(), scope=scope)


def test_invisible_bridge_table_is_refused() -> None:
    scope = Scope.of(["invoice", "employee"])
    compile_error(
        "TABLE_NOT_IN_SCOPE",
        stage="scope",
        target=intent(dimensions=("销售代表",)),
        scope=scope,
    )


def test_single_table_query_still_checks_scope() -> None:
    """多跳开关打开后，单表查询的越权检查不能被“无需关联”顺手跳过。"""
    compile_error("METRIC_OUT_OF_SCOPE", stage="scope", target=intent(), scope=Scope.of(["customer"]))


def test_alias_allocation_skips_the_primary_alias() -> None:
    compiled = compile_intent(
        intent(dimensions=("销售代表",)),
        catalog(),
        policy=MULTI_HOP_POLICY,
        dialect="postgresql",
        alias="t2",
    )
    assert [table.alias_or_name for table in compiled.find_all(exp.Table)] == ["t2", "t3", "t4"]


# ---------------------------------------------------------------------------
# R-JOIN-002 / C-14：L4 只看 SQL 文本，独立抓结构越界
# ---------------------------------------------------------------------------


def validate(sql: str) -> list[str]:
    result = validate_sql(
        sql,
        catalog=physical(),
        intent=intent(dimensions=("销售代表",)),
        dialect="postgresql",
        policy=MULTI_HOP_POLICY,
    )
    return list(result.codes)


def test_l4_accepts_the_compiler_chain() -> None:
    sql = (
        "SELECT t3.employee_id AS employee_id, MAX(t3.last_name) AS last_name, SUM(t1.total) AS sales_amount "
        "FROM invoice AS t1 "
        "INNER JOIN customer AS t2 ON t1.customer_id = t2.customer_id "
        "LEFT JOIN employee AS t3 ON t2.support_rep_id = t3.employee_id "
        "WHERE t1.invoice_date >= '2021-01-01' AND t1.invoice_date < '2026-01-01' "
        "GROUP BY t3.employee_id"
    )
    assert validate(sql) == []


@pytest.mark.parametrize(
    ("sql", "code"),
    [
        (
            "SELECT SUM(t1.total) AS sales_amount FROM invoice AS t1 CROSS JOIN customer AS t2",
            "JOIN_WITHOUT_CONDITION",
        ),
        (
            "SELECT SUM(t1.total) AS sales_amount FROM invoice AS t1 "
            "INNER JOIN customer AS t2 ON t1.customer_id = t2.customer_id AND t2.country = 'USA'",
            "JOIN_CONDITION_NOT_EQUALITY",
        ),
        (
            "SELECT SUM(t1.total) AS sales_amount FROM invoice AS t1 "
            "INNER JOIN (SELECT customer_id, country FROM customer) AS t2 ON t1.customer_id = t2.customer_id",
            "JOIN_DERIVED_TABLE",
        ),
        (
            "SELECT SUM(t1.total) AS sales_amount FROM invoice AS t1 "
            "INNER JOIN invoice AS t2 ON t1.customer_id = t2.customer_id",
            "JOIN_SELF_REFERENCE",
        ),
    ],
)
def test_l4_rejects_structural_join_shapes(sql: str, code: str) -> None:
    assert code in validate(sql)
