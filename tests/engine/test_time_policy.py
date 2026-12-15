"""阶段 3：显式方言与业务时间策略。

离线用例覆盖时间语义、日期边界、未支持形状在执行前失败，以及
QueryService/QueryTools 显式传递方言与策略；真实 PostgreSQL 用例标记
``db``，只构造 VALUES 时间点，不读取业务数据行。
"""

from __future__ import annotations

import json
import os
from datetime import date

import pytest

from app.engine.clarify.session import ClarificationService
from app.engine.clarify.session.store import MemorySessionStore
from app.engine.compiler import CompileError, compile_sql
from app.engine.compiler.time import build_time_condition, month_end_range
from app.engine.dialects import sqlglot_dialect
from app.engine.domain import BANK_MINI_DOMAIN, CHINOOK_DOMAIN, DomainSpec
from app.engine.execution import QueryRows
from app.engine.query import QueryAnswer, QueryService
from app.engine.scope import Scope
from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.loading import RuntimeCatalogs
from app.engine.semantic.models import Intent, MetricDef, ShareSpec, TimeRange
from app.engine.semantic.postgres_physical import readonly_connection
from app.engine.tools import QueryTools
from app.engine.understanding.profile import CHINOOK_PROMPT_PROFILE
from app.engine.validation import validate_sql
from app.engine.validation.catalog import Catalog
from app.engine.validation.policy import ValidationPolicy
from app.llm.fake import FakeLLM

DSN_ENV = "WENSHU_CHINOOK_DATABASE_URL"
DSN = os.environ.get(DSN_ENV, "").strip()
CHINOOK_POLICY = CHINOOK_DOMAIN.policy
RANGE = TimeRange(grain="range", start=date(2020, 1, 1), end=date(2020, 1, 31))


def chinook_semantic() -> SemanticCatalog:
    return SemanticCatalog.build(
        metrics=[
            MetricDef(
                code="sales_amount",
                name="销售额",
                formula="SUM({tbl}.total)",
                unit="美元",
                source_tables=("invoice",),
                synonyms=("销售总额",),
            )
        ]
    )


def chinook_physical() -> Catalog:
    return Catalog(
        schemas={
            "public": {
                "invoice": {"invoice_id", "customer_id", "invoice_date", "total"},
            }
        },
        default_schema="public",
        case_sensitive=True,
    )


def chinook_scope() -> Scope:
    return Scope.of(["invoice"])


def range_intent(**changes) -> Intent:
    return Intent(metric="销售额", time_range=RANGE, **changes)


def event_condition(start: date, end: date, *, dialect: str = "postgresql"):
    return build_time_condition(
        TimeRange(grain="range", start=start, end=end),
        alias="t1",
        policy=CHINOOK_POLICY,
        dialect=dialect,
    )


class RecordingExecutor:
    """记录 SQL 的只读执行替身；用于证明未支持形状零执行。"""

    def __init__(self, rows: QueryRows | None = None) -> None:
        self.sql: list[str] = []
        self._rows = rows or QueryRows(("sales_amount",), ((100.0,),), False)

    def execute(self, sql: str) -> QueryRows:
        self.sql.append(sql)
        return self._rows


def intent_payload(**changes) -> dict:
    payload: dict = {
        "metrics": ["销售额"],
        "time": {"grain": "range", "start": "2020-01-01", "end": "2020-01-31"},
        "unresolved": [],
    }
    payload.update(changes)
    return {"intent": payload}


# ---------------------------------------------------------------------------
# 策略与领域装配
# ---------------------------------------------------------------------------


def test_bank_policy_keeps_snapshot_date_and_etl_dt() -> None:
    policy = BANK_MINI_DOMAIN.policy
    assert BANK_MINI_DOMAIN.dialect == "sqlite"
    assert policy.time_semantics == "snapshot_date"
    assert policy.time_column == "etl_dt"
    assert policy.snapshot_column == "etl_dt"


def test_chinook_domain_declares_postgres_event_time_without_bank_org_rules() -> None:
    assert CHINOOK_DOMAIN.dialect == "postgresql"
    policy = CHINOOK_DOMAIN.policy
    assert policy.time_semantics == "event_timestamp"
    assert policy.time_column == "invoice_date"
    assert len(policy.org_columns) == 0


def test_policy_rejects_invalid_time_semantics_and_column() -> None:
    with pytest.raises(ValueError, match="time_semantics"):
        ValidationPolicy(time_semantics="wall_clock")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="snapshot_column"):
        ValidationPolicy(snapshot_column="bad column")


def test_domain_spec_rejects_unknown_dialect() -> None:
    with pytest.raises(ValueError, match="dialect"):
        DomainSpec(
            code="chinook",
            source_id="s",
            default_revision="r",
            prompt_profile=CHINOOK_PROMPT_PROFILE,
            dialect="mysql",  # type: ignore[arg-type]
        )


def test_sqlglot_dialect_maps_postgresql_once() -> None:
    assert sqlglot_dialect("postgresql") == "postgres"
    assert sqlglot_dialect("postgres") == "postgres"
    assert sqlglot_dialect("sqlite") == "sqlite"
    assert sqlglot_dialect("oracle") == "oracle"
    with pytest.raises(ValueError, match="SQL 方言"):
        sqlglot_dialect(" ")


# ---------------------------------------------------------------------------
# 银行快照时间：SQL 形状不变
# ---------------------------------------------------------------------------


def test_bank_range_still_renders_between() -> None:
    condition = build_time_condition(
        TimeRange(grain="range", start=date(2026, 4, 1), end=date(2026, 4, 30)),
        alias="t1",
    )
    sql = condition.sql(dialect="sqlite")
    assert sql == "t1.etl_dt BETWEEN '2026-04-01' AND '2026-04-30'"


def test_bank_month_end_still_renders_equality() -> None:
    condition = build_time_condition(month_end_range(2026, 4), alias="t1")
    assert condition.sql(dialect="sqlite") == "t1.etl_dt = '2026-04-30'"


# ---------------------------------------------------------------------------
# 事件时间：半开区间与日期边界
# ---------------------------------------------------------------------------


def test_event_timestamp_range_is_half_open_and_includes_end_day() -> None:
    sql = event_condition(date(2026, 1, 1), date(2026, 1, 31)).sql(dialect="postgres")
    assert "t1.invoice_date >= '2026-01-01'" in sql
    assert "t1.invoice_date < '2026-02-01'" in sql
    assert "BETWEEN" not in sql


def test_event_timestamp_range_handles_leap_day_and_cross_year() -> None:
    leap = event_condition(date(2024, 2, 29), date(2024, 2, 29)).sql(dialect="postgres")
    assert "t1.invoice_date < '2024-03-01'" in leap
    cross_year = event_condition(date(2025, 12, 31), date(2025, 12, 31)).sql(dialect="postgres")
    assert "t1.invoice_date < '2026-01-01'" in cross_year
    cross_month = event_condition(date(2026, 1, 15), date(2026, 2, 15)).sql(dialect="postgres")
    assert "t1.invoice_date < '2026-02-16'" in cross_month


def test_event_timestamp_single_day_range_is_one_day() -> None:
    sql = event_condition(date(2026, 1, 31), date(2026, 1, 31)).sql(dialect="postgres")
    assert "t1.invoice_date >= '2026-01-31'" in sql
    assert "t1.invoice_date < '2026-02-01'" in sql


def test_event_timestamp_rejects_missing_or_reversed_dates() -> None:
    with pytest.raises(CompileError) as error:
        build_time_condition(
            TimeRange(grain="range", start=date(2026, 1, 1)),
            alias="t1",
            policy=CHINOOK_POLICY,
            dialect="postgresql",
        )
    assert error.value.code == "TIME_UNRESOLVED"
    with pytest.raises(CompileError) as error:
        event_condition(date(2026, 5, 1), date(2026, 4, 1))
    assert error.value.code == "TIME_UNRESOLVED"


def test_event_timestamp_rejects_overflowing_end_date() -> None:
    with pytest.raises(CompileError) as error:
        event_condition(date(9999, 12, 31), date(9999, 12, 31))
    assert error.value.code == "TIME_UNSUPPORTED"


@pytest.mark.parametrize("grain", ["month_end", "day", "month", "quarter", "year"])
def test_event_timestamp_rejects_non_range_grains(grain: str) -> None:
    with pytest.raises(CompileError) as error:
        build_time_condition(
            TimeRange(grain=grain, points=(date(2026, 1, 31),)),  # type: ignore[arg-type]
            alias="t1",
            policy=CHINOOK_POLICY,
            dialect="postgresql",
        )
    assert error.value.code == "TIME_UNSUPPORTED"


def test_event_timestamp_requires_postgresql_dialect() -> None:
    with pytest.raises(CompileError) as error:
        event_condition(date(2026, 1, 1), date(2026, 1, 31), dialect="sqlite")
    assert error.value.stage == "internal"
    assert error.value.code == "AST_INVALID"


# ---------------------------------------------------------------------------
# 编译与 L4：同一 SQL 文本重新解析后结论一致
# ---------------------------------------------------------------------------


def test_chinook_range_sql_compiles_and_passes_independent_validation() -> None:
    intent = range_intent()
    sql = compile_sql(
        intent,
        chinook_semantic(),
        scope=chinook_scope(),
        policy=CHINOOK_POLICY,
        dialect="postgresql",
    )
    assert "invoice_date >= '2020-01-01'" in sql
    assert "invoice_date < '2020-02-01'" in sql
    result = validate_sql(
        sql,
        catalog=chinook_physical(),
        scope=chinook_scope(),
        intent=intent,
        dialect="postgresql",
        policy=CHINOOK_POLICY,
    )
    assert result.ok, result.codes
    assert result.statement is not None


@pytest.mark.parametrize(
    "intent",
    [
        Intent(metric="销售额", time_range=TimeRange(grain="month_end", points=(date(2020, 1, 31),))),
        Intent(
            metric="销售额",
            time_range=TimeRange(grain="month_end", points=(date(2020, 1, 31), date(2019, 12, 31))),
            comparison="delta",
        ),
        range_intent(share=ShareSpec(dimension="客户国家")),
        range_intent(source_mode="report"),
    ],
    ids=["month_end", "delta", "share", "report"],
)
def test_chinook_unsupported_shapes_fail_as_time_unsupported(intent: Intent) -> None:
    with pytest.raises(CompileError) as error:
        compile_sql(
            intent,
            chinook_semantic(),
            scope=chinook_scope(),
            policy=CHINOOK_POLICY,
            dialect="postgresql",
        )
    assert error.value.code == "TIME_UNSUPPORTED"


def test_chinook_range_top_n_without_dimension_fails_before_execution() -> None:
    # 区间 Top N 已支持（见 test_chinook_shapes.py）；没有排名主体仍是意图不完整。
    with pytest.raises(CompileError) as error:
        compile_sql(
            range_intent(top_n=5),
            chinook_semantic(),
            scope=chinook_scope(),
            policy=CHINOOK_POLICY,
            dialect="postgresql",
        )
    assert error.value.code == "TOPN_DIMENSION_REQUIRED"


# ---------------------------------------------------------------------------
# QueryTools / QueryService 显式使用方言与策略
# ---------------------------------------------------------------------------


async def test_query_tools_uses_postgres_dialect_and_half_open_range() -> None:
    executor = RecordingExecutor()
    tools = QueryTools(
        RuntimeCatalogs("chinook-v1", chinook_semantic(), chinook_physical()),
        chinook_scope(),
        executor,  # type: ignore[arg-type]
        question="2020年1月销售额",
        dialect="postgresql",
        policy=CHINOOK_POLICY,
    )
    checked = await tools.call("check_intent", json.dumps(intent_payload()))
    assert checked.observation.status == "ok"
    assert executor.sql == []

    result = await tools.call("execute_intent", json.dumps(intent_payload()))
    assert result.observation.status == "ok"
    assert len(executor.sql) == 1
    assert "invoice_date >= '2020-01-01'" in executor.sql[0]
    assert "invoice_date < '2020-02-01'" in executor.sql[0]


@pytest.mark.parametrize(
    "payload",
    [
        {
            "metrics": ["销售额"],
            "time": {"grain": "month_end", "points": ["2020-01-31"]},
            "unresolved": [],
        },
        {
            "metrics": ["销售额"],
            "time": {"grain": "month_end", "points": ["2020-01-31", "2019-12-31"]},
            "comparison": "delta",
            "unresolved": [],
        },
        {
            "metrics": ["销售额"],
            "time": {"grain": "range", "start": "2020-01-01", "end": "2020-01-31"},
            "share": {"dimension": "客户国家"},
            "unresolved": [],
        },
    ],
    ids=["month_end", "delta", "share"],
)
async def test_query_tools_rejects_unsupported_shapes_before_execution(payload: dict) -> None:
    executor = RecordingExecutor()
    tools = QueryTools(
        RuntimeCatalogs("chinook-v1", chinook_semantic(), chinook_physical()),
        chinook_scope(),
        executor,  # type: ignore[arg-type]
        question="2020年销售额",
        dialect="postgresql",
        policy=CHINOOK_POLICY,
    )
    result = await tools.call("execute_intent", json.dumps({"intent": payload}))
    assert result.observation.status == "error"
    assert result.observation.code == "COMPILE_FAILED"
    assert result.observation.details["reason"] == "TIME_UNSUPPORTED"
    assert executor.sql == []


async def test_query_tools_rejects_range_top_n_without_dimension_before_execution() -> None:
    executor = RecordingExecutor()
    tools = QueryTools(
        RuntimeCatalogs("chinook-v1", chinook_semantic(), chinook_physical()),
        chinook_scope(),
        executor,  # type: ignore[arg-type]
        question="2020年销售额",
        dialect="postgresql",
        policy=CHINOOK_POLICY,
    )
    payload = {
        "metrics": ["销售额"],
        "time": {"grain": "range", "start": "2020-01-01", "end": "2020-01-31"},
        "top_n": 5,
        "unresolved": [],
    }
    result = await tools.call("execute_intent", json.dumps({"intent": payload}))
    assert result.observation.status == "error"
    assert result.observation.code == "COMPILE_FAILED"
    assert result.observation.details["reason"] == "TOPN_DIMENSION_REQUIRED"
    assert executor.sql == []


async def test_query_service_uses_postgres_dialect_for_supported_range() -> None:
    llm = FakeLLM([json.dumps(intent_payload()["intent"])])
    executor = RecordingExecutor()
    service = QueryService(
        ClarificationService(store=MemorySessionStore(), llm=llm, prompt_profile=CHINOOK_PROMPT_PROFILE),
        chinook_semantic(),
        chinook_physical(),
        executor,  # type: ignore[arg-type]
        dialect="postgresql",
        policy=CHINOOK_POLICY,
    )
    result = await service.start(
        "2020年1月销售额", owner_key="chinook-user", catalog_revision="chinook-v1", scope=chinook_scope()
    )
    assert isinstance(result, QueryAnswer)
    assert "invoice_date < '2020-02-01'" in result.sql
    assert len(executor.sql) == 1


async def test_query_service_routes_event_time_month_end_to_clarification_without_execution() -> None:
    llm = FakeLLM(
        [
            json.dumps(
                {
                    "metrics": ["销售额"],
                    "time": {"grain": "month_end", "points": ["2020-01-31"]},
                    "unresolved": [],
                }
            )
        ]
    )
    executor = RecordingExecutor()
    service = QueryService(
        ClarificationService(store=MemorySessionStore(), llm=llm, prompt_profile=CHINOOK_PROMPT_PROFILE),
        chinook_semantic(),
        chinook_physical(),
        executor,  # type: ignore[arg-type]
        dialect="postgresql",
        policy=CHINOOK_POLICY,
    )
    result = await service.start(
        "2020年1月月末销售额", owner_key="chinook-user", catalog_revision="chinook-v1", scope=chinook_scope()
    )
    assert result.status == "awaiting_question"
    assert executor.sql == []


# ---------------------------------------------------------------------------
# 真实 PostgreSQL：结束日 00:00 / 中午 / 23:59:59 计入，次日 00:00 排除
# ---------------------------------------------------------------------------


needs_dsn = pytest.mark.skipif(not DSN, reason=f"未提供 {DSN_ENV}；真实 PostgreSQL 未运行")


@pytest.mark.db
@needs_dsn
def test_real_postgres_half_open_range_boundary_semantics() -> None:
    condition = build_time_condition(
        TimeRange(grain="range", start=date(2026, 1, 1), end=date(2026, 1, 31)),
        alias="v",
        policy=ValidationPolicy(snapshot_column="ts", time_semantics="event_timestamp"),
        dialect="postgresql",
    )
    query = (
        "SELECT ts::text FROM (VALUES "
        "(TIMESTAMP '2026-01-31 00:00:00'),"
        "(TIMESTAMP '2026-01-31 12:00:00'),"
        "(TIMESTAMP '2026-01-31 23:59:59'),"
        "(TIMESTAMP '2026-02-01 00:00:00')"
        ") AS v(ts) WHERE " + condition.sql(dialect="postgres")
    )
    with readonly_connection(DSN) as connection:
        rows = connection.execute(query).fetchall()
    values = [row[0] for row in rows]
    assert values == [
        "2026-01-31 00:00:00",
        "2026-01-31 12:00:00",
        "2026-01-31 23:59:59",
    ]
