"""结构化问数工具的参数、权限和执行回归。"""

import json
from dataclasses import asdict, replace
from unittest.mock import Mock

import pytest

from app.engine.execution import ExecutionError, SQLiteExecutor
from app.engine.scope import RowPolicy, Scope
from app.engine.semantic.bank_mini import ORG_TABLE, TABLE
from app.engine.semantic.loading import load_runtime_catalogs
from app.engine.tools import QueryTools
from app.engine.understanding.schema import parse_intent
from app.engine.validation.catalog import Catalog
from scripts.bootstrap_demo import bootstrap
from scripts.seed_sqlite_business import seed_business

QUESTION = "2026年4月末全行贷款余额是多少？"
INTENT = {
    "metrics": ["贷款余额"],
    "time": {"grain": "month_end", "points": ["2026-04-30"]},
    "unresolved": [],
}
CANDIDATE = json.dumps({"intent": INTENT})


@pytest.fixture
def tools(tmp_path, pg_platform_url, monkeypatch):
    monkeypatch.setenv("WENSHU_DATABASE_URL", pg_platform_url)
    catalog_db = tmp_path / "catalog.sqlite"
    business_db = tmp_path / "business.sqlite"
    assert bootstrap(catalog_db) == 0
    seed_business(business_db)
    return QueryTools(
        load_runtime_catalogs(catalog_db),
        Scope.of([TABLE], row_policies=(RowPolicy(TABLE, "org_no", ("B001",)),)),
        SQLiteExecutor(business_db),
        QUESTION,
    )


async def test_lookup_resolves_business_names_from_bound_revision(tools) -> None:
    metric = await tools.call("lookup_semantics", '{"kind":"metric","name":"贷款"}')
    assert metric.observation.catalog_revision == "bank-mini-v1"
    assert metric.observation.status == "ok"
    assert metric.observation.details == {
        "items": [{"code": "loan_balance", "name": "贷款余额", "unit": "元"}],
        "truncated": False,
    }
    dimensions = await tools.call("lookup_semantics", '{"kind":"dimension"}')
    assert dimensions.observation.details["items"] == [
        {"code": "org", "name": "机构"},
        {"code": "product", "name": "产品"},
    ]
    hidden = await tools.call("lookup_semantics", '{"kind":"dimension","name":"上级机构"}')
    unknown = await tools.call("lookup_semantics", '{"kind":"dimension","name":"不存在"}')
    assert hidden == unknown
    visible = await replace(tools, scope=Scope.of([TABLE, ORG_TABLE])).call(
        "lookup_semantics", '{"kind":"dimension","name":"上级机构"}'
    )
    assert visible.observation.details["items"] == [{"code": "parent_org", "name": "上级机构"}]
    for result in (metric, dimensions, visible):
        serialized = json.dumps(asdict(result.observation))
        assert all(secret not in serialized for secret in ("B001", TABLE, ORG_TABLE, "current_balnc_cny"))
        assert result.rows is None


async def test_check_intent_does_not_execute_and_returns_no_sql(tools) -> None:
    executor = Mock()
    result = await replace(tools, executor=executor).call("check_intent", CANDIDATE)
    assert result.observation.status == "ok"
    assert result.observation.details == {}
    assert result.rows is None
    assert result.sql == ""
    executor.execute.assert_not_called()


@pytest.mark.parametrize(
    ("patch", "changed_fields"),
    [
        ({"metrics": ["不良贷款余额"]}, ["metrics"]),
        ({"time": {"grain": "month_end", "points": ["2026-01-31"]}}, ["time"]),
        ({"dimensions": ["机构"]}, ["dimensions"]),
        (
            {"filters": [{"dimension": "机构", "operator": "eq", "value": "渝北", "raw": "渝北"}]},
            ["filters"],
        ),
        ({"comparison": "delta"}, ["comparison"]),
        ({"top_n": 2}, ["top_n"]),
        ({"top_n": 2, "top_n_grain": "month"}, ["top_n", "top_n_grain"]),
        ({"source_mode": "report"}, ["source_mode"]),
        ({"share": {"dimension": "机构"}}, ["share"]),
    ],
)
async def test_agent_execution_with_changed_business_fields_requires_restatement(
    tools, patch, changed_fields
) -> None:
    initial = parse_intent(json.dumps(INTENT), question=QUESTION)
    candidate = json.dumps({"intent": {**INTENT, **patch}})
    executor = Mock()
    agent_tools = replace(tools, executor=executor, initial_intent=initial)

    checked = await agent_tools.call("check_intent", candidate)
    result = await agent_tools.call("execute_intent", candidate)

    assert checked.observation.code != "INTENT_RESTATEMENT_REQUIRED"
    assert result.observation.status == "clarification"
    assert result.observation.code == "INTENT_RESTATEMENT_REQUIRED"
    assert result.observation.details["changed_fields"] == changed_fields
    assert "完整问题" in result.observation.details["question"]
    assert result.rows is None
    assert result.sql == "" and result.sql_digest == ""
    executor.execute.assert_not_called()


async def test_agent_execution_ignores_changes_to_diagnostic_raw_text(tools) -> None:
    initial_payload = {
        **INTENT,
        "time": {**INTENT["time"], "raw": "2026年4月末"},
        "filters": [{"dimension": "机构", "operator": "eq", "value": "渝北", "raw": "渝北"}],
    }
    candidate_payload = {
        **INTENT,
        "time": {**INTENT["time"], "raw": "诊断文字不参与业务比较"},
        "filters": [{"dimension": "机构", "operator": "eq", "value": "渝北", "raw": "另一段诊断"}],
    }
    initial = parse_intent(json.dumps(initial_payload), question=QUESTION)
    agent_tools = replace(tools, initial_intent=initial)

    result = await agent_tools.call("execute_intent", json.dumps({"intent": candidate_payload}))

    assert result.observation.status == "ok"
    assert result.rows is not None and result.rows.rows == ((12_660_000,),)


async def test_agent_execution_requires_a_typed_initial_intent(tools) -> None:
    with pytest.raises(TypeError, match="初始 Intent"):
        replace(tools, initial_intent={})


async def test_execution_uses_scope_on_original_business_database(tools) -> None:
    scoped = await tools.call("execute_intent", CANDIDATE)
    global_result = await replace(tools, scope=Scope.of([TABLE])).call("execute_intent", CANDIDATE)
    assert scoped.rows is not None and scoped.rows.rows == ((12_660_000,),)
    assert global_result.rows is not None and global_result.rows.rows == ((20_210_000,),)
    assert scoped.sql.startswith("SELECT")
    assert "org_no = 'B001'" in scoped.sql
    assert "org_no = 'B001'" not in global_result.sql
    assert (
        scoped.observation.details
        == global_result.observation.details
        == {"row_count": 1, "truncated": False}
    )
    assert "12660000" not in json.dumps(asdict(scoped.observation))
    assert "12660000" not in repr(scoped)
    # 业务条件要求另一个分行时保留行策略，两个条件不能相互覆盖。
    forbidden_filter = {**INTENT, "filters": [{"dimension": "机构", "value": "江北"}]}
    excluded = await tools.call("execute_intent", json.dumps({"intent": forbidden_filter}))
    assert excluded.rows is not None and excluded.rows.rows == ((None,),)


@pytest.mark.parametrize("name", ["check_intent", "execute_intent"])
async def test_independent_validation_blocks_unregistered_physical_schema(tools, name) -> None:
    executor = Mock()
    catalogs = replace(tools.catalogs, physical=Catalog())
    result = await replace(tools, catalogs=catalogs, executor=executor).call(name, CANDIDATE)
    assert result.observation.code == "QUERY_VALIDATION_FAILED"
    assert result.observation.details["reasons"]
    assert TABLE not in repr(result)
    executor.execute.assert_not_called()


@pytest.mark.parametrize("scope", [Scope(), Scope.of([TABLE], columns={TABLE: frozenset({"etl_dt"})})])
async def test_table_and_column_denials_stop_execution_and_hide_metric_labels(tools, scope) -> None:
    executor = Mock()
    closed = replace(tools, scope=scope, executor=executor)
    result = await closed.call("execute_intent", CANDIDATE)
    assert result.observation.code == "OUT_OF_SCOPE"
    assert result.rows is None
    assert result.observation.details == {}
    lookup = await closed.call("lookup_semantics", '{"kind":"metric","name":"贷款"}')
    assert lookup.observation.details["items"] == []
    executor.execute.assert_not_called()


@pytest.mark.parametrize(
    ("name", "payload", "code"),
    [
        ("run_sql", "{}", "UNKNOWN_TOOL"),
        ("execute_intent", '{"sql":"SELECT 1"}', "INVALID_ARGUMENTS"),
        ("execute_intent", '{"intent":{},"scope":{}}', "INVALID_ARGUMENTS"),
        ("execute_intent", '{"intent":{},"catalog_revision":"another"}', "INVALID_ARGUMENTS"),
        ("execute_intent", '{"intent":{},"intent":{}}', "INVALID_ARGUMENTS"),
        (
            "execute_intent",
            '{"intent":{"metrics":["贷款"],"unresolved":[],"sql":"SELECT 1"}}',
            "INVALID_INTENT",
        ),
        ("execute_intent", '{"intent":{"metrics":["贷款"],"unresolved":[]}}', "INCOMPLETE_INTENT"),
        ("request_clarification", '{"topic":"metric","question":"caller supplied"}', "INVALID_ARGUMENTS"),
        ("lookup_semantics", '{"kind":"dimension","name":null}', "INVALID_ARGUMENTS"),
        ("lookup_semantics", "[" * 65 + "0" + "]" * 65, "INVALID_ARGUMENTS"),
    ],
)
async def test_tool_input_cannot_supply_extra_authority_or_unstructured_action(
    tools, name, payload, code
) -> None:
    executor = Mock()
    result = await replace(tools, executor=executor).call(name, payload)
    assert result.observation.code == code
    assert result.rows is None
    executor.execute.assert_not_called()


async def test_clarification_is_a_structured_proposal(tools) -> None:
    executor = Mock()
    result = await replace(tools, executor=executor).call("request_clarification", '{"topic":"time_range"}')
    assert result.observation.status == "clarification"
    assert result.observation.details["topic"] == "time_range"
    assert "年份" in result.observation.details["question"]
    executor.execute.assert_not_called()


async def test_execution_failure_returns_only_stable_code(tools) -> None:
    executor = Mock()
    executor.execute.side_effect = ExecutionError("EXECUTION_TIMEOUT", "private executor detail")
    result = await replace(tools, executor=executor).call("execute_intent", CANDIDATE)
    assert result.observation.code == "EXECUTION_TIMEOUT"
    assert result.rows is None
    assert "private" not in repr(result)
    executor.execute.assert_called_once()


async def test_scope_column_snapshot_is_stable(tools) -> None:
    columns = {TABLE: frozenset({"etl_dt"})}
    scoped = replace(tools, scope=Scope(tables=frozenset({TABLE}), columns=columns))
    columns.clear()
    result = await scoped.call("execute_intent", CANDIDATE)
    assert result.observation.code == "OUT_OF_SCOPE"
    with pytest.raises(TypeError, match="Scope"):
        replace(tools, scope=None)
