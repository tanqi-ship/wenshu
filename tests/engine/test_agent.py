"""回放和验证 ReAct 的结束条件及服务入口。"""

import asyncio
import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from app.engine.agent import ReActAgent
from app.engine.audit import AuditStore
from app.engine.clarify.session import ClarificationService
from app.engine.clarify.session.store import MemorySessionStore
from app.engine.query import QueryService
from app.engine.scope import Scope
from app.engine.semantic.bank_mini import ORG_TABLE, TABLE, semantic_catalog, validation_catalog
from app.engine.semantic.loading import RuntimeCatalogs
from app.engine.tools import QueryTools, ToolObservation, ToolResult
from app.engine.understanding.schema import parse_intent
from app.llm.fake import FakeLLM
from app.llm.protocol import ReplayMiss
from app.llm.replay import ReplayLLM
from scripts.demo_agent import CASSETTE, QUESTION, run

BASE = {
    "metrics": ["贷款余额"],
    "time": {"grain": "month_end", "points": ["2026-04-30"]},
    "top_n": 2,
    "unresolved": [],
}
INITIAL = {**BASE, "dimensions": ["上级机构"]}
REVISED = {**BASE, "dimensions": ["机构"]}
REASON = "JOIN_SHAPE_UNSUPPORTED"


def action(tool_name, **args):
    return json.dumps({"tool": tool_name, "args": args})


@pytest.fixture
def initial_intent():
    return parse_intent(json.dumps(INITIAL), question=QUESTION)


@pytest.fixture
def tools():
    return QueryTools(
        RuntimeCatalogs("v1", semantic_catalog(), validation_catalog()),
        Scope.of([TABLE, ORG_TABLE]),
        Mock(),
        QUESTION,
    )


async def test_demo_replays_the_same_steps_and_blocks_semantic_drift(pg_platform_url) -> None:
    before = CASSETTE.read_bytes()
    player = ReplayLLM(CASSETTE, strict=True, autosave=False)
    first = await run(player, database_url=pg_platform_url)
    assert first == await run(player, database_url=pg_platform_url)
    assert first["route"] == "agent"
    assert first["status"] == "awaiting_question"
    assert first["result"] is None
    assert "分组维度" in first["message"] and "完整问题" in first["message"]
    assert [step["tool"] for step in first["steps"]] == ["lookup_semantics", "check_intent", "execute_intent"]
    assert first["steps"][-1]["status"] == "clarification"
    assert first["steps"][-1]["code"] == "INTENT_RESTATEMENT_REQUIRED"
    assert player.hits == 8 and player.misses == 0
    assert CASSETTE.read_bytes() == before


async def test_budget_stops_lookup_loop_and_sends_only_observation(tools, initial_intent) -> None:
    lookup = action("lookup_semantics", kind="dimension", name="机构")
    llm = FakeLLM([lookup, lookup])
    outcome = await ReActAgent(llm, max_steps=2).run(tools, initial_intent, reason=REASON)
    assert len(llm.calls) == len(outcome.steps) == 2
    assert outcome.code == "AGENT_BUDGET_EXHAUSTED"
    assert llm.calls[0].messages != llm.calls[1].messages
    observation = json.loads(llm.calls[1].last_user_content)["observation"]
    assert observation["details"]["items"] == [{"code": "org", "name": "机构"}]
    assert "rows" not in observation and "scope" not in observation
    tools.executor.execute.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        '{"tool":"run_sql","args":{}}',
        '{"tool":"execute_intent","args":{},"scope":{}}',
        '{"tool":"lookup_semantics","args":{},"args":{}}',
        '{"stop":1}',
        '{"tool":"lookup_semantics","args":{"kind":1e900}}',
    ],
)
async def test_invalid_action_stops_without_dispatch(tools, initial_intent, payload) -> None:
    llm = FakeLLM([payload])
    outcome = await ReActAgent(llm).run(tools, initial_intent, reason=REASON)
    assert outcome.code == "AGENT_ACTION_INVALID"
    assert len(llm.calls) == 1
    assert outcome.steps[0].tool == "model"
    tools.executor.execute.assert_not_called()


async def test_timeout_applies_when_model_ignores_timeout_parameter(tools, initial_intent) -> None:
    class SleepingModel:
        async def complete(self, *_args, **_kwargs):
            await asyncio.sleep(10)

    outcome = await ReActAgent(SleepingModel(), timeout_s=0.02).run(tools, initial_intent, reason=REASON)
    assert outcome.code == "AGENT_TIMEOUT"
    assert outcome.steps[0].tool == "model"
    tools.executor.execute.assert_not_called()


async def test_timeout_applies_while_waiting_for_tool(tools, initial_intent) -> None:
    class SleepingTool:
        question = tools.question
        catalogs = tools.catalogs

        async def call(self, *_args):
            await asyncio.sleep(10)
            return ToolResult(ToolObservation("v1", "ok"))

    llm = FakeLLM([action("lookup_semantics", kind="dimension")])
    outcome = await ReActAgent(llm, timeout_s=0.05).run(SleepingTool(), initial_intent, reason=REASON)
    assert outcome.code == "AGENT_TIMEOUT"
    assert outcome.steps[0].tool == "lookup_semantics"


async def test_tool_scope_denial_terminates_loop(tools, initial_intent) -> None:
    llm = FakeLLM([action("execute_intent", intent=REVISED)])
    closed = replace(tools, scope=Scope(), initial_intent=initial_intent)
    outcome = await ReActAgent(llm).run(closed, initial_intent, reason=REASON)
    assert outcome.code == "OUT_OF_SCOPE"
    assert len(llm.calls) == 1
    tools.executor.execute.assert_not_called()


async def test_direct_agent_run_binds_execution_to_initial_intent(tools, initial_intent) -> None:
    llm = FakeLLM([action("execute_intent", intent=REVISED)])
    outcome = await ReActAgent(llm).run(tools, initial_intent, reason=REASON)
    assert outcome.status == "clarification"
    assert outcome.result is not None
    assert outcome.result.observation.code == "INTENT_RESTATEMENT_REQUIRED"
    assert outcome.result.observation.details["changed_fields"] == ["dimensions"]
    tools.executor.execute.assert_not_called()


async def test_replay_miss_surfaces_to_caller(tmp_path, tools, initial_intent) -> None:
    llm = ReplayLLM(tmp_path / "missing.json", strict=True)
    with pytest.raises(ReplayMiss):
        await ReActAgent(llm).run(tools, initial_intent, reason=REASON)


@pytest.mark.parametrize("scope_allowed", [False, True])
async def test_scope_gates_dispatch_and_agent_clarification_uses_session(
    tmp_path, pg_platform_engine, tools, scope_allowed
) -> None:
    llm = FakeLLM([json.dumps(INITIAL), action("request_clarification", topic="dimension")])
    audit = AuditStore(pg_platform_engine)
    service = QueryService(
        ClarificationService(store=MemorySessionStore(), llm=llm),
        tools.catalogs.semantic,
        tools.catalogs.physical,
        tools.executor,
        audit,
        agent=ReActAgent(llm),
    )
    scope = tools.scope if scope_allowed else Scope.of([TABLE])
    result = await service.start(QUESTION, owner_key="test", catalog_revision="v1", scope=scope)
    record = audit.runs(result.session_id)[0]
    if scope_allowed:
        assert result.status == "awaiting_question"
        assert result.clarification.reason == "restate"
        assert result.rounds_used == 1
        assert len(llm.calls) == 2
        assert record.run.route == "agent" and record.run.status == "clarified"
        step = json.loads(record.events[-1]["detail"])
        assert step["tool"] == "request_clarification"
        assert len(step["prompt_key"]) == 16
        assert set(step) == {"tool", "prompt_key", "status", "code"}
    else:
        assert result.code == "OUT_OF_SCOPE"
        assert len(llm.calls) == 1
        assert record.run.route == "compiler"
    assert QUESTION not in repr(record.events)
    tools.executor.execute.assert_not_called()


async def test_agent_cannot_execute_an_intent_with_changed_business_meaning(
    tmp_path, pg_platform_engine, tools
) -> None:
    changed = {
        "metrics": ["贷款余额"],
        "time": {"grain": "month_end", "points": ["2026-01-31"]},
        "unresolved": [],
    }
    llm = FakeLLM([json.dumps(INITIAL), action("execute_intent", intent=changed)])
    audit = AuditStore(pg_platform_engine)
    tools.executor.execute.side_effect = AssertionError("改写后的 Intent 不得进入执行器")
    service = QueryService(
        ClarificationService(store=MemorySessionStore(), llm=llm),
        tools.catalogs.semantic,
        tools.catalogs.physical,
        tools.executor,
        audit,
        agent=ReActAgent(llm),
    )

    result = await service.start(QUESTION, owner_key="test", catalog_revision="v1", scope=tools.scope)

    assert result.status == "awaiting_question"
    assert result.intent is None
    assert result.rounds_used == 1
    assert result.clarification.reason == "restate"
    assert all(label in result.clarification.question for label in ("统计时间", "分组维度", "排名"))
    tools.executor.execute.assert_not_called()
    record = audit.runs(result.session_id)[0]
    assert record.run.route == "agent" and record.run.status == "clarified"
    step = json.loads(record.events[-1]["detail"])
    assert step["tool"] == "execute_intent"
    assert step["status"] == "clarification"
    assert step["code"] == "INTENT_RESTATEMENT_REQUIRED"
    assert "2026-01-31" not in repr(record.events)
