"""阶段 1：领域装配与提示词配置隔离测试。"""

import json

import pytest

from app.engine.agent import ReActAgent
from app.engine.clarify import prepare_question
from app.engine.clarify.session import ClarificationService
from app.engine.clarify.session.store import MemorySessionStore
from app.engine.domain import BANK_MINI_DOMAIN, CHINOOK_DOMAIN, get_domain_spec
from app.engine.scope import Scope
from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.dimension import DimensionDef, LevelDef
from app.engine.semantic.models import MetricDef
from app.engine.understanding.context import build_messages
from app.engine.understanding.profile import BANK_MINI_PROMPT_PROFILE, CHINOOK_PROMPT_PROFILE, PromptProfile
from app.engine.understanding.schema import parse_intent
from app.engine.validation.catalog import Catalog
from app.llm.fake import FakeLLM


def _chinook_sample_catalog() -> SemanticCatalog:
    return SemanticCatalog.build(
        metrics=[
            MetricDef(
                code="sales_amount",
                name="销售额",
                formula="SUM({tbl}.Total)",
                unit="美元",
                source_tables=("Invoice",),
                synonyms=("销售总额",),
            )
        ],
        dimensions=[
            DimensionDef(
                code="country",
                name="客户国家",
                levels={"default": LevelDef(group_by="Country", table="Customer")},
                default_level="default",
            )
        ],
        code_map={"country": {"美国": "USA"}},
    )


def test_domain_registry_distinguishes_bank_and_chinook() -> None:
    assert get_domain_spec("bank-mini") is BANK_MINI_DOMAIN
    assert get_domain_spec("chinook") is CHINOOK_DOMAIN
    assert CHINOOK_DOMAIN.prompt_profile is CHINOOK_PROMPT_PROFILE
    assert BANK_MINI_DOMAIN.prompt_profile is BANK_MINI_PROMPT_PROFILE
    with pytest.raises(ValueError, match="未知业务域"):
        get_domain_spec("unknown-domain")


def test_chinook_prompt_profile_has_no_bank_rules_or_examples() -> None:
    texts = (
        CHINOOK_PROMPT_PROFILE.system_prompt,
        CHINOOK_PROMPT_PROFILE.matched_values_prompt,
        CHINOOK_PROMPT_PROFILE.reply_system_prompt,
        CHINOOK_PROMPT_PROFILE.agent_system_prompt,
        CHINOOK_PROMPT_PROFILE.time_question,
        *CHINOOK_PROMPT_PROFILE.time_examples,
    )
    for forbidden in ("贷款", "不良", "支行", "机构", "银行业务"):
        assert all(forbidden not in text for text in texts), forbidden
    # Chinook 明确表示 month_end，但把它交给下游拒绝/澄清，不使用银行月末规则。
    assert "month_end" in CHINOOK_PROMPT_PROFILE.system_prompt


def test_build_messages_uses_explicit_chinook_profile_and_matched_values() -> None:
    catalog = _chinook_sample_catalog()
    system, user = build_messages(
        "2020年1月1日至2020年1月31日美国销售额是多少",
        catalog,
        prompt_profile=CHINOOK_PROMPT_PROFILE,
    )
    payload = json.loads(user.content)
    assert payload["protocol_version"] == CHINOOK_PROMPT_PROFILE.protocol_version
    assert payload["catalog"]["matched_values"] == [{"dimension": "客户国家", "value": "美国"}]
    assert "贷款" not in system.content
    assert "已登记的维度值" in system.content


async def test_clarification_and_agent_accept_explicit_chinook_profile() -> None:
    catalog = _chinook_sample_catalog()
    missing_time = json.dumps({"metrics": ["销售额"], "unresolved": []})
    llm = FakeLLM([missing_time])
    prepared = await prepare_question("销售额是多少", catalog, llm=llm, prompt_profile=CHINOOK_PROMPT_PROFILE)
    assert prepared.status == "needs_clarification"
    assert prepared.clarification is not None
    assert "起止范围" in prepared.clarification.question
    assert "4月末" not in prepared.clarification.question

    session_llm = FakeLLM(
        [
            missing_time,
            json.dumps(
                {
                    "slot": "time_range",
                    "status": "filled",
                    "value": {"grain": "range", "start": "2020-01-01", "end": "2020-01-31"},
                    "unresolved": [],
                }
            ),
        ]
    )
    service = ClarificationService(
        store=MemorySessionStore(), llm=session_llm, prompt_profile=CHINOOK_PROMPT_PROFILE
    )
    started = await service.start(
        "销售额是多少", catalog, owner_key="chinook-user", catalog_revision="chinook-v1"
    )
    assert "4月末" not in started.clarification.question
    completed = await service.reply(
        started.session_id,
        "2020年1月1日至2020年1月31日",
        catalog,
        owner_key="chinook-user",
        catalog_revision="chinook-v1",
        expected_version=started.version,
    )
    assert completed.status == "slots_complete"
    assert "数字音乐商店" in session_llm.calls[0].messages[0]["content"]
    assert CHINOOK_PROMPT_PROFILE.reply_system_prompt == session_llm.calls[1].messages[0]["content"]

    from pathlib import Path

    from app.engine.execution import SQLiteExecutor
    from app.engine.semantic.loading import RuntimeCatalogs
    from app.engine.tools import QueryTools

    agent_llm = FakeLLM(['{"stop":true}'])
    tools = QueryTools(
        RuntimeCatalogs("chinook-v1", catalog, Catalog()),
        Scope(),
        SQLiteExecutor(Path("unused.sqlite")),
        question="销售额是多少",
    )
    initial = parse_intent(
        json.dumps(
            {
                "metrics": ["销售额"],
                "time": {"grain": "range", "start": "2020-01-01", "end": "2020-01-31"},
                "unresolved": [],
            }
        ),
        question="销售额是多少",
    )
    outcome = await ReActAgent(agent_llm, prompt_profile=CHINOOK_PROMPT_PROFILE).run(
        tools, initial, reason="JOIN_SHAPE_UNSUPPORTED"
    )
    assert outcome.code == "AGENT_STOPPED"
    assert agent_llm.calls[0].messages[0]["content"] == CHINOOK_PROMPT_PROFILE.agent_system_prompt
    assert "银行业务" not in agent_llm.calls[0].messages[0]["content"]


def test_profile_and_domain_reject_invalid_inputs() -> None:
    with pytest.raises(ValueError, match=r"PromptProfile\.domain"):
        PromptProfile(
            domain="",
            protocol_version="v1",
            system_prompt="sys",
            matched_values_prompt="mv",
            reply_system_prompt="reply",
            agent_system_prompt="agent",
            time_question="q",
            time_examples=("2020-01-01",),
        )
    with pytest.raises(ValueError, match="time_examples"):
        PromptProfile(
            domain="x",
            protocol_version="v1",
            system_prompt="sys",
            matched_values_prompt="mv",
            reply_system_prompt="reply",
            agent_system_prompt="agent",
            time_question="q",
            time_examples=(),
        )
    with pytest.raises(ValueError, match="一致"):
        from app.engine.domain import DomainSpec

        DomainSpec(
            code="bank-mini",
            source_id="s",
            default_revision="r",
            prompt_profile=CHINOOK_PROMPT_PROFILE,
        )
