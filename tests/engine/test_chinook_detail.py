"""Chinook 明细事实：编译绑定、独立校验、权限和 L2 分流。"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from unittest.mock import Mock

import pytest
from sqlglot import exp

from app.engine import query
from app.engine.clarify.session import ClarificationService, MemorySessionStore
from app.engine.compiler import CompileError, compile_intent, compile_sql
from app.engine.domain import CHINOOK_DOMAIN
from app.engine.principals import chinook_principals
from app.engine.query import QueryRejection, QueryService
from app.engine.scope import Scope
from app.engine.semantic.models import Filter, Intent, ShareSpec, TimeRange
from app.engine.validation import validate_sql
from app.engine.validation.policy import ValidationPolicy
from app.llm.fake import FakeLLM
from scripts.bootstrap_chinook import SOURCE_ID
from tests.engine.test_chinook_catalog import document_v3, make_physical


@pytest.fixture(autouse=True)
def _pg_env(pg_platform_url, monkeypatch):
    monkeypatch.setenv("WENSHU_DATABASE_URL", pg_platform_url)


POLICY = CHINOOK_DOMAIN.policy
TIME = TimeRange(grain="range", start=date(2021, 1, 1), end=date(2021, 1, 31))
DETAIL = Intent(metric="曲目销售额", time_range=TIME)


def test_time_table_is_required_even_without_a_dimension() -> None:
    semantic = document_v3().catalog
    statement = compile_intent(DETAIL, semantic, policy=POLICY, dialect="postgresql")
    assert [t.name for t in statement.find_all(exp.Table)] == ["invoice_line", "invoice"]
    assert {(c.table, c.name) for c in statement.args["where"].find_all(exp.Column)} == {
        ("t2", "invoice_date")
    }
    with pytest.raises(CompileError, match="TABLE_NOT_IN_SCOPE"):
        compile_sql(DETAIL, semantic, scope=Scope.of(["invoice_line"]), policy=POLICY, dialect="postgresql")
    with pytest.raises(CompileError, match="JOIN_PATH_MISSING"):
        compile_sql(DETAIL, replace(semantic, relations=()), policy=POLICY, dialect="postgresql")


def test_invalid_time_table_is_rejected() -> None:
    assert ValidationPolicy().time_table == ""
    with pytest.raises(ValueError, match="time_table"):
        replace(POLICY, time_table="invoice; invalid")


def test_time_alias_is_not_available_to_catalog_formulas() -> None:
    semantic = document_v3().catalog
    metric = semantic.metrics["track_sales_amount"]
    poisoned = replace(
        semantic, metrics={**semantic.metrics, metric.code: replace(metric, formula="SUM(t2.total)")}
    )
    with pytest.raises(CompileError, match="JOIN_FORMULA_UNSUPPORTED"):
        compile_sql(DETAIL, poisoned, policy=POLICY, dialect="postgresql")


def test_no_alternate_metric_keeps_original_fanout_error() -> None:
    semantic = document_v3().catalog
    legacy_metrics = {k: v for k, v in semantic.metrics.items() if v.source_tables == ("invoice",)}
    intent = replace(DETAIL, metric="销售额", dimensions=("艺术家",))
    with pytest.raises(CompileError, match="JOIN_CARDINALITY_UNSAFE"):
        compile_sql(intent, replace(semantic, metrics=legacy_metrics), policy=POLICY, dialect="postgresql")
    # An alternate metric at the bridge does not help if the actual dimension is unsafe.
    relations = tuple(
        replace(r, cardinality="one_to_many") if r.right_table == "artist" else r for r in semantic.relations
    )
    with pytest.raises(CompileError, match="JOIN_CARDINALITY_UNSAFE"):
        compile_sql(intent, replace(semantic, relations=relations), policy=POLICY, dialect="postgresql")


def test_six_table_plan_and_independent_l4_limit(tmp_path) -> None:
    physical = make_physical(tmp_path / "catalog.sqlite").load_catalog(SOURCE_ID)
    semantic = document_v3().catalog
    intent = replace(DETAIL, dimensions=("艺术家", "客户国家"))
    sql = compile_sql(intent, semantic, policy=POLICY, dialect="postgresql")

    def check(policy, sql=sql):
        return validate_sql(sql, catalog=physical, intent=intent, policy=policy, dialect="postgresql")

    assert check(POLICY).ok
    lower_limit = replace(POLICY, max_tables_plain=5)
    assert "TOO_MANY_TABLES" in check(lower_limit).codes
    with pytest.raises(CompileError, match="JOIN_TABLE_LIMIT"):
        compile_sql(intent, semantic, policy=lower_limit, dialect="postgresql")
    assert not check(POLICY, sql.replace("t2.invoice_date", "t1.invoice_date")).ok
    seven = replace(intent, dimensions=(*intent.dimensions, "销售代表"))
    with pytest.raises(CompileError, match="JOIN_TABLE_LIMIT"):
        compile_sql(seven, semantic, policy=POLICY, dialect="postgresql")
    restricted = chinook_principals().resolve("chinook-us").scope
    with pytest.raises(CompileError, match="TABLE_NOT_IN_SCOPE"):
        compile_sql(
            replace(seven, metric="销售额"), semantic, scope=restricted, policy=POLICY, dialect="postgresql"
        )


def test_name_filter_and_distinct_order_share_fail_closed() -> None:
    semantic = document_v3().catalog
    with pytest.raises(CompileError, match="EXACT_VALUE_MAP_MISSING"):
        compile_sql(
            replace(DETAIL, filters=(Filter("流派", "摇滚"),)), semantic, policy=POLICY, dialect="postgresql"
        )
    with pytest.raises(CompileError, match="TIME_UNSUPPORTED"):
        compile_sql(
            replace(DETAIL, metric="明细订单数", share=ShareSpec("流派")),
            semantic,
            policy=POLICY,
            dialect="postgresql",
        )


@pytest.mark.parametrize(
    ("metric", "principal", "status", "code"),
    [
        ("销售额", "chinook-manager", "awaiting_question", "METRIC_GRAIN_MISMATCH"),
        ("销售额", "chinook-us", "refused", "OUT_OF_SCOPE"),
        ("曲目销售额", "chinook-us", "refused", "OUT_OF_SCOPE"),
    ],
)
async def test_l2_grain_or_scope_failure_never_validates_or_executes(
    tmp_path, monkeypatch, metric, principal, status, code
) -> None:
    physical = make_physical(tmp_path / "catalog.sqlite").load_catalog(SOURCE_ID)
    llm = FakeLLM(
        [
            json.dumps(
                {
                    "metrics": [metric],
                    "dimensions": ["流派"],
                    "time": {"grain": "range", "start": "2021-01-01", "end": "2021-01-31"},
                    "unresolved": [],
                }
            )
        ]
    )
    executor, validate = Mock(), Mock()
    monkeypatch.setattr(query, "validate_sql", validate)
    service = QueryService(
        ClarificationService(
            store=MemorySessionStore(), llm=llm, prompt_profile=CHINOOK_DOMAIN.prompt_profile
        ),
        document_v3().catalog,
        physical,
        executor,
        policy=POLICY,
        dialect="postgresql",
    )
    result = await service.start(
        f"2021年1月按流派看{metric}。",
        owner_key=principal,
        catalog_revision="chinook-v3",
        scope=chinook_principals().resolve(principal).scope,
    )
    if status == "awaiting_question":
        assert result.status == status
        assert "明细口径" in result.clarification.question
    else:
        assert isinstance(result, QueryRejection)
        assert result.code == code
    validate.assert_not_called()
    executor.execute.assert_not_called()
    assert len(llm.calls) == 1
