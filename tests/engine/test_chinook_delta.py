"""Chinook 事件时间 delta 的编译、校验与边界。"""

from __future__ import annotations

from datetime import date

import pytest
from sqlglot import exp

from app.engine.compiler import CompileError, compile_intent, compile_sql
from app.engine.scope import Scope
from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.models import Intent, MetricDef, TimeRange
from app.engine.validation import validate_sql
from app.engine.validation.catalog import Catalog
from app.engine.validation.policy import ValidationPolicy

POLICY = ValidationPolicy(
    snapshot_column="invoice_date",
    time_semantics="event_timestamp",
    org_columns={},
)
CURRENT = date(2024, 12, 30)
BASE = date(2024, 12, 29)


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
            MetricDef(
                code="average_order_amount",
                name="平均订单金额",
                formula="SUM({tbl}.total) / NULLIF(COUNT({tbl}.invoice_id), 0)",
                unit="美元",
                source_tables=("invoice",),
            ),
        ]
    )


def _physical() -> Catalog:
    return Catalog(
        schemas={"public": {"invoice": {"invoice_id", "invoice_date", "total"}}},
        default_schema="public",
        case_sensitive=True,
    )


def _scope() -> Scope:
    return Scope.of(["invoice"])


def _intent(metric: str = "销售额", **changes) -> Intent:
    return Intent(
        metric=metric,
        time_range=TimeRange(grain="day", points=(CURRENT, BASE)),
        comparison="delta",
        **changes,
    )


def test_event_delta_uses_three_columns_and_half_open_points() -> None:
    select = compile_intent(
        _intent(),
        _semantic(),
        scope=_scope(),
        policy=POLICY,
        dialect="postgresql",
    )

    assert [projection.alias_or_name for projection in select.expressions] == [
        "cur_balance",
        "base_balance",
        "delta",
    ]
    assert len(list(select.find_all(exp.Select))) == 1
    assert len(list(select.find_all(exp.Case))) == 4
    assert "invoice_date >= '2024-12-30'" in select.sql(dialect="postgres")
    assert "invoice_date < '2024-12-31'" in select.sql(dialect="postgres")
    assert "invoice_date >= '2024-12-29'" in select.sql(dialect="postgres")
    assert "invoice_date < '2024-12-30'" in select.sql(dialect="postgres")


def test_event_delta_passes_independent_l4() -> None:
    intent = _intent()
    sql = compile_sql(intent, _semantic(), scope=_scope(), policy=POLICY, dialect="postgresql")
    result = validate_sql(
        sql,
        catalog=_physical(),
        scope=_scope(),
        intent=intent,
        dialect="postgresql",
        policy=POLICY,
    )
    assert result.ok, result.codes


@pytest.mark.parametrize(
    "time_range",
    [
        TimeRange(grain="day", points=(CURRENT,)),
        TimeRange(grain="day", points=(CURRENT, BASE, date(2024, 12, 28))),
        TimeRange(grain="range", start=BASE, end=CURRENT),
        TimeRange(grain="month_end", points=(CURRENT, BASE)),
    ],
    ids=["one-point", "three-points", "range", "month-end"],
)
def test_event_delta_requires_two_day_points(time_range: TimeRange) -> None:
    intent = Intent(metric="销售额", time_range=time_range, comparison="delta")
    with pytest.raises(CompileError) as error:
        compile_sql(intent, _semantic(), scope=_scope(), policy=POLICY, dialect="postgresql")
    assert error.value.code == "TIME_UNSUPPORTED"


@pytest.mark.parametrize("metric", ["订单数", "平均订单金额"])
def test_event_delta_rejects_non_additive_metrics(metric: str) -> None:
    with pytest.raises(CompileError) as error:
        compile_sql(_intent(metric), _semantic(), scope=_scope(), policy=POLICY, dialect="postgresql")
    assert error.value.code == "DELTA_NOT_ADDITIVE"


def test_event_delta_rejects_other_comparisons() -> None:
    intent = Intent(
        metric="销售额",
        time_range=TimeRange(grain="day", points=(CURRENT, BASE)),
        comparison="yoy",
    )
    with pytest.raises(CompileError) as error:
        compile_sql(intent, _semantic(), scope=_scope(), policy=POLICY, dialect="postgresql")
    assert error.value.code == "TIME_UNSUPPORTED"


def test_event_delta_requires_postgresql_dialect() -> None:
    with pytest.raises(CompileError) as error:
        compile_sql(_intent(), _semantic(), scope=_scope(), policy=POLICY, dialect="sqlite")
    assert error.value.code == "AST_INVALID"
