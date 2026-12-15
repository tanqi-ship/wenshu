"""Chinook 事件时间的三类新形状：区间 Top N、按月/季/年分组、两区间 delta。

覆盖编译结构、独立 L4 校验、权限顺序和确定性拒绝边界；黄金 SQL 与真值在
``eval/chinook/golden``，真实库执行在 ``scripts.check_chinook``。
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlglot import exp

from app.engine.compiler import CompileError, compile_intent, compile_sql
from app.engine.domain import CHINOOK_DOMAIN
from app.engine.scope import RowPolicy, Scope
from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.dimension import DimensionDef, LevelDef
from app.engine.semantic.models import Intent, MetricDef, RelationDef, TimeRange
from app.engine.validation import validate_sql
from app.engine.validation.catalog import Catalog
from app.engine.validation.policy import ValidationPolicy

POLICY = CHINOOK_DOMAIN.policy
FULL = TimeRange(grain="range", start=date(2021, 1, 1), end=date(2025, 12, 31))
YEAR_2023 = TimeRange(grain="range", start=date(2023, 1, 1), end=date(2023, 12, 31))
BASE_2022 = TimeRange(grain="range", start=date(2022, 1, 1), end=date(2022, 12, 31))
SERIES_2023 = TimeRange(grain="month", start=date(2023, 1, 1), end=date(2023, 12, 31))


def _semantic() -> SemanticCatalog:
    return SemanticCatalog.build(
        metrics=[
            MetricDef(
                code="sales_amount",
                name="销售额",
                formula="SUM({tbl}.total)",
                unit="美元",
                source_tables=("invoice",),
            ),
            MetricDef(
                code="order_count",
                name="订单数",
                formula="COUNT({tbl}.invoice_id)",
                unit="笔",
                source_tables=("invoice",),
            ),
        ],
        dimensions=[
            DimensionDef(
                code="country",
                name="客户国家",
                levels={"default": LevelDef("country", table="customer")},
            )
        ],
        relations=[
            RelationDef(
                left_table="invoice",
                left_column="customer_id",
                right_table="customer",
                right_column="customer_id",
                join_type="INNER",
                cardinality="many_to_one",
            )
        ],
    )


def _physical() -> Catalog:
    return Catalog(
        schemas={
            "public": {
                "invoice": {"invoice_id", "customer_id", "invoice_date", "total"},
                "customer": {"customer_id", "country"},
            }
        },
        default_schema="public",
        case_sensitive=True,
    )


def _scope(*, restricted: bool = False) -> Scope:
    policies = (RowPolicy(table="customer", column="country", values=("USA",)),) if restricted else ()
    return Scope.of(["invoice", "customer"], row_policies=policies)


def _compile(intent: Intent, *, scope: Scope | None = None, policy: ValidationPolicy = POLICY) -> str:
    return compile_sql(intent, _semantic(), scope=scope, policy=policy, dialect="postgresql")


def _l4(sql: str, intent: Intent, *, scope: Scope | None = None):
    return validate_sql(
        sql,
        catalog=_physical(),
        scope=scope,
        intent=intent,
        dialect="postgresql",
        policy=POLICY,
    )


def _assert_rejected(intent: Intent, code: str, *, policy: ValidationPolicy = POLICY) -> None:
    with pytest.raises(CompileError) as error:
        _compile(intent, policy=policy)
    assert error.value.code == code


# ---------------------------------------------------------------------------
# 区间 Top N
# ---------------------------------------------------------------------------


def test_range_top_n_by_country_joins_orders_and_truncates_in_sql() -> None:
    intent = Intent(metric="销售额", time_range=FULL, dimensions=("客户国家",), top_n=5)
    select = compile_intent(intent, _semantic(), policy=POLICY, dialect="postgresql")

    assert len(list(select.find_all(exp.Select))) == 1
    assert len(list(select.find_all(exp.Table))) == 2
    order = select.args["order"].expressions
    assert order[0].sql(dialect="postgres") == "sales_amount DESC NULLS LAST"
    assert order[1].sql(dialect="postgres") == "t2.country ASC NULLS FIRST"
    assert select.args["limit"].expression.this == "5"
    assert _l4(select.sql(dialect="postgres"), intent).ok


def test_range_top_n_applies_row_policy_before_ranking() -> None:
    intent = Intent(metric="销售额", time_range=FULL, dimensions=("客户国家",), top_n=5)
    scope = _scope(restricted=True)
    sql = _compile(intent, scope=scope)

    where = sql.split("GROUP BY")[0]
    assert "t2.country = 'USA'" in where
    assert _l4(sql, intent, scope=scope).ok


@pytest.mark.parametrize(
    ("intent", "code"),
    [
        (Intent(metric="销售额", time_range=FULL, top_n=5), "TOPN_DIMENSION_REQUIRED"),
        (
            Intent(
                metric="销售额",
                time_range=FULL,
                dimensions=("客户国家",),
                top_n=3,
                top_n_grain="month",
            ),
            "TOPN_TIME_UNSUPPORTED",
        ),
        (
            Intent(metric="销售额", time_range=SERIES_2023, dimensions=("客户国家",), top_n=3),
            "TOPN_UNSUPPORTED",
        ),
        (
            Intent(
                metric="销售额",
                time_range=TimeRange(grain="month_end", points=(date(2025, 12, 31),)),
                dimensions=("客户国家",),
                top_n=3,
            ),
            "TIME_UNSUPPORTED",
        ),
    ],
    ids=["no-dimension", "monthly", "series", "month-end"],
)
def test_range_top_n_rejects_unsupported_shapes(intent: Intent, code: str) -> None:
    _assert_rejected(intent, code)


def test_l4_catches_top_n_without_limit_or_order() -> None:
    intent = Intent(metric="销售额", time_range=FULL, dimensions=("客户国家",), top_n=5)
    sql = _compile(intent)
    body = sql.split("ORDER BY")[0]
    assert "TOPN_MISSING_LIMIT" in _l4(body, intent).codes
    assert "TOPN_MISSING_ORDER" in _l4(body + "LIMIT 5", intent).codes


# ---------------------------------------------------------------------------
# 按月 / 季 / 年分组
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("grain", ["month", "quarter", "year"])
def test_period_series_groups_by_truncated_time_column(grain: str) -> None:
    intent = Intent(
        metric="销售额",
        time_range=TimeRange(grain=grain, start=date(2023, 1, 1), end=date(2023, 12, 31)),  # type: ignore[arg-type]
    )
    select = compile_intent(intent, _semantic(), policy=POLICY, dialect="postgresql")
    sql = select.sql(dialect="postgres")

    assert [projection.alias_or_name for projection in select.expressions] == [
        "period",
        "sales_amount",
    ]
    trunc = f"CAST(DATE_TRUNC('{grain.upper()}', t1.invoice_date) AS DATE)"
    assert sql.count(trunc) == 3  # 投影、GROUP BY、ORDER BY 各一份
    assert "t1.invoice_date >= '2023-01-01' AND t1.invoice_date < '2024-01-01'" in sql
    assert _l4(sql, intent).ok


def test_period_series_with_dimension_groups_and_orders_by_both() -> None:
    intent = Intent(metric="销售额", time_range=SERIES_2023, dimensions=("客户国家",))
    select = compile_intent(intent, _semantic(), policy=POLICY, dialect="postgresql")
    sql = select.sql(dialect="postgres")

    assert [projection.alias_or_name for projection in select.expressions] == [
        "period",
        "country",
        "sales_amount",
    ]
    assert len(select.args["group"].expressions) == 2
    assert select.args["order"].expressions[1].sql(dialect="postgres") == "t2.country ASC NULLS FIRST"
    assert _l4(sql, intent).ok


def test_period_series_rejects_point_lists() -> None:
    _assert_rejected(
        Intent(metric="销售额", time_range=TimeRange(grain="month", points=(date(2023, 1, 31),))),
        "TIME_UNSUPPORTED",
    )


def test_l4_catches_period_grouping_without_truncation() -> None:
    intent = Intent(metric="销售额", time_range=SERIES_2023)
    where = "t1.invoice_date >= '2023-01-01' AND t1.invoice_date < '2024-01-01'"

    raw = _l4(
        f"SELECT t1.invoice_date AS period, SUM(t1.total) AS sales_amount FROM invoice AS t1 "
        f"WHERE {where} GROUP BY t1.invoice_date",
        intent,
    )
    assert "PERIOD_GROUP_RAW_TIME_COLUMN" in raw.codes
    assert "PERIOD_GROUP_MISSING_TRUNC" in raw.codes

    missing = _l4(
        f"SELECT SUM(t1.total) AS sales_amount FROM invoice AS t1 WHERE {where}",
        intent,
    )
    assert "PERIOD_GROUP_MISSING" in missing.codes

    wrong_unit = _l4(
        f"SELECT CAST(DATE_TRUNC('year', t1.invoice_date) AS DATE) AS period, "
        f"SUM(t1.total) AS sales_amount FROM invoice AS t1 WHERE {where} "
        f"GROUP BY CAST(DATE_TRUNC('year', t1.invoice_date) AS DATE)",
        intent,
    )
    assert "PERIOD_GROUP_MISSING_TRUNC" in wrong_unit.codes

    not_projected = _l4(
        f"SELECT SUM(t1.total) AS sales_amount FROM invoice AS t1 WHERE {where} "
        f"GROUP BY CAST(DATE_TRUNC('month', t1.invoice_date) AS DATE)",
        intent,
    )
    assert "PERIOD_GROUP_MISSING_PROJECTION" in not_projected.codes


def test_l4_period_rule_is_inert_for_plain_range() -> None:
    intent = Intent(metric="销售额", time_range=FULL)
    assert _l4(_compile(intent), intent).ok


# ---------------------------------------------------------------------------
# 两区间 delta
# ---------------------------------------------------------------------------


def _range_delta(**changes: object) -> Intent:
    metric = str(changes.pop("metric", "销售额"))
    return Intent(
        metric=metric,
        time_range=YEAR_2023,
        base_time_range=BASE_2022,
        comparison="delta",
        **changes,  # type: ignore[arg-type]
    )


def test_range_delta_uses_two_half_open_ranges_and_three_columns() -> None:
    intent = _range_delta()
    select = compile_intent(intent, _semantic(), policy=POLICY, dialect="postgresql")
    sql = select.sql(dialect="postgres")

    assert [projection.alias_or_name for projection in select.expressions] == [
        "cur_balance",
        "base_balance",
        "delta",
    ]
    assert len(list(select.find_all(exp.Select))) == 1
    assert len(list(select.find_all(exp.Case))) == 4
    assert "t1.invoice_date >= '2023-01-01' AND t1.invoice_date < '2024-01-01'" in sql
    assert "t1.invoice_date >= '2022-01-01' AND t1.invoice_date < '2023-01-01'" in sql
    assert _l4(sql, intent).ok


def test_range_delta_with_dimension_joins_once_groups_and_orders_by_country() -> None:
    intent = _range_delta(dimensions=("客户国家",))
    select = compile_intent(intent, _semantic(), policy=POLICY, dialect="postgresql")

    assert len(list(select.find_all(exp.Join))) == 1
    assert select.args["group"].expressions[0].sql(dialect="postgres") == "t2.country"
    order = select.args["order"].expressions
    assert len(order) == 1 and order[0].sql(dialect="postgres") == "t2.country ASC NULLS FIRST"
    assert _l4(select.sql(dialect="postgres"), intent).ok


def test_day_delta_is_unchanged_by_the_range_form() -> None:
    intent = Intent(
        metric="销售额",
        time_range=TimeRange(grain="day", points=(date(2024, 12, 30), date(2024, 12, 29))),
        comparison="delta",
    )
    sql = _compile(intent)
    assert "t1.invoice_date >= '2024-12-30' AND t1.invoice_date < '2024-12-31'" in sql
    assert "t1.invoice_date >= '2024-12-29' AND t1.invoice_date < '2024-12-30'" in sql
    assert _l4(sql, intent).ok


@pytest.mark.parametrize(
    ("intent", "code"),
    [
        (Intent(metric="销售额", time_range=YEAR_2023, comparison="delta"), "TIME_UNSUPPORTED"),
        (
            Intent(metric="销售额", time_range=YEAR_2023, base_time_range=BASE_2022),
            "BASE_TIME_WITHOUT_COMPARISON",
        ),
        (
            Intent(
                metric="销售额",
                time_range=TimeRange(grain="day", points=(date(2024, 12, 30), date(2024, 12, 29))),
                base_time_range=BASE_2022,
                comparison="delta",
            ),
            "TIME_UNSUPPORTED",
        ),
        (
            Intent(
                metric="销售额",
                time_range=SERIES_2023,
                base_time_range=BASE_2022,
                comparison="delta",
            ),
            "TIME_UNSUPPORTED",
        ),
        (
            Intent(
                metric="销售额",
                time_range=YEAR_2023,
                base_time_range=BASE_2022,
                comparison="delta",
                dimensions=("客户国家",),
                top_n=3,
            ),
            "TOPN_UNSUPPORTED",
        ),
        (
            Intent(
                metric="销售额",
                time_range=YEAR_2023,
                base_time_range=TimeRange(grain="range", start=date(2023, 6, 1), end=date(2022, 1, 1)),
                comparison="delta",
            ),
            "TIME_UNSUPPORTED",
        ),
    ],
    ids=["no-base", "base-without-comparison", "day-and-base", "series", "top-n", "reversed-base"],
)
def test_range_delta_rejects_unsupported_shapes(intent: Intent, code: str) -> None:
    _assert_rejected(intent, code)


def test_range_delta_rejects_non_additive_metric() -> None:
    _assert_rejected(_range_delta(metric="订单数"), "DELTA_NOT_ADDITIVE")


def test_base_time_is_rejected_under_snapshot_semantics() -> None:
    _assert_rejected(_range_delta(), "COMPARISON_UNSUPPORTED", policy=ValidationPolicy())


def test_l4_catches_event_delta_that_queries_the_base_period_in_a_subquery() -> None:
    intent = _range_delta()
    sql = (
        "SELECT SUM(CASE WHEN t1.invoice_date >= '2023-01-01' AND t1.invoice_date < '2024-01-01' "
        "THEN t1.total ELSE 0 END) AS cur_balance, "
        "(SELECT SUM(t2.total) FROM invoice AS t2 "
        "WHERE t2.invoice_date >= '2022-01-01' AND t2.invoice_date < '2023-01-01') AS base_balance "
        "FROM invoice AS t1 "
        "WHERE t1.invoice_date >= '2023-01-01' AND t1.invoice_date < '2024-01-01'"
    )
    assert "COMPARISON_USES_SUBQUERY" in _l4(sql, intent).codes


# ---------------------------------------------------------------------------
# 银行边界不变
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [{"comparison": "delta"}, {"top_n": 3}],
    ids=["delta", "top-n"],
)
def test_join_with_delta_or_top_n_still_rejected_without_the_policy_switch(changes: dict) -> None:
    intent = Intent(
        metric="销售额",
        time_range=FULL,
        dimensions=("客户国家",),
        **changes,
    )
    _assert_rejected(intent, "JOIN_SHAPE_UNSUPPORTED", policy=ValidationPolicy())
