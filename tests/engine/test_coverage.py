"""L2 的确定性错误分流和执行边界。"""

import json
from unittest.mock import Mock

import pytest

from app.engine import query
from app.engine.clarify.session import ClarificationService, SessionError
from app.engine.clarify.session.store import MemorySessionStore
from app.engine.compiler import errors
from app.engine.coverage import route_compile_failure
from app.engine.query import QueryRejection, QueryService
from app.engine.scope import Scope
from app.engine.semantic.bank_mini import ORG_TABLE, TABLE, semantic_catalog, validation_catalog
from app.llm.fake import FakeLLM


@pytest.mark.parametrize(
    ("stage", "code", "action", "reason"),
    [
        ("intent", errors.REPORT_GRAIN_MISMATCH, "clarify", errors.REPORT_GRAIN_MISMATCH),
        ("intent", errors.METRIC_GRAIN_MISMATCH, "clarify", errors.METRIC_GRAIN_MISMATCH),
        ("intent", errors.TIME_UNRESOLVED, "clarify", errors.TIME_UNRESOLVED),
        ("intent", errors.TOPN_DIMENSION_REQUIRED, "clarify", errors.TOPN_DIMENSION_REQUIRED),
        ("intent", errors.MULTI_POINT_WITHOUT_COMPARISON, "clarify", errors.MULTI_POINT_WITHOUT_COMPARISON),
        ("symbol_table", errors.UNKNOWN_DIMENSION, "clarify", errors.UNKNOWN_DIMENSION),
        ("scope", errors.COLUMN_NOT_IN_SCOPE, "refuse", "OUT_OF_SCOPE"),
        ("symbol_table", errors.UNKNOWN_METRIC, "refuse", "UNANSWERABLE"),
        ("type_check", errors.DELTA_NOT_ADDITIVE, "refuse", "UNANSWERABLE"),
        ("intent", errors.TOPN_UNSUPPORTED, "refuse", errors.TOPN_UNSUPPORTED),
        ("intent", errors.JOIN_SHAPE_UNSUPPORTED, "agent", errors.JOIN_SHAPE_UNSUPPORTED),
        ("symbol_table", errors.JOIN_RELATION_MISSING, "refuse", "UNANSWERABLE"),
        ("type_check", errors.JOIN_RELATION_AMBIGUOUS, "refuse", "UNANSWERABLE"),
        ("symbol_table", errors.JOIN_PATH_MISSING, "refuse", "UNANSWERABLE"),
        ("type_check", errors.JOIN_PATH_AMBIGUOUS, "refuse", "UNANSWERABLE"),
        ("type_check", errors.JOIN_CARDINALITY_UNSAFE, "refuse", "UNANSWERABLE"),
        ("type_check", errors.JOIN_TYPE_UNSUPPORTED, "refuse", "UNANSWERABLE"),
        ("type_check", errors.JOIN_TABLE_LIMIT, "refuse", "UNANSWERABLE"),
    ],
)
def test_registered_routes_have_fixed_messages(stage, code, action, reason) -> None:
    decision = route_compile_failure(errors.CompileError(stage, code, "private internal details"))
    assert decision is not None
    assert (decision.action, decision.reason) == (action, reason)
    assert "private" not in decision.message


@pytest.mark.parametrize(
    ("stage", "code"),
    [
        ("internal", errors.AST_INVALID),
        ("intent", "NEW_CODE"),
        ("internal", errors.TOPN_DIMENSION_REQUIRED),
        # 同一错误码换 stage 就不认：登记的是 (stage, code) 对，不是裸码。
        ("intent", errors.JOIN_TABLE_LIMIT),
        ("type_check", errors.JOIN_SHAPE_UNSUPPORTED),
    ],
)
def test_unregistered_or_technical_errors_keep_their_failure_path(stage, code) -> None:
    assert route_compile_failure(errors.CompileError(stage, code, "internal detail")) is None


async def test_restatement_stops_at_existing_session_budget(monkeypatch) -> None:
    llm = FakeLLM(
        [
            json.dumps(
                {
                    "metrics": ["贷款余额"],
                    "time": {"grain": "month_end", "points": ["2026-04-30"]},
                    "top_n": 2,
                    "unresolved": [],
                }
            )
        ]
        * 2
    )
    executor, validate = Mock(), Mock()
    monkeypatch.setattr(query, "validate_sql", validate)
    service = QueryService(
        ClarificationService(store=MemorySessionStore(), llm=llm, max_rounds=1),
        semantic_catalog(),
        validation_catalog(),
        executor,
    )
    options = {"owner_key": "test", "catalog_revision": "v1", "scope": Scope.of([TABLE])}
    result = await service.start("2026年4月末贷款余额前2位", **options)
    assert result.status == "awaiting_question"
    with pytest.raises(SessionError, match="VERSION_CONFLICT"):
        await service.reply(result.session_id, "旧请求", expected_version=result.version - 1, **options)
    exhausted = await service.reply(
        result.session_id, "2026年4月末贷款余额前2位", expected_version=result.version, **options
    )
    assert exhausted.status == "budget_exhausted"
    assert exhausted.rounds_used == 1
    assert exhausted.clarification is None
    with pytest.raises(SessionError, match="CLOSED"):
        await service.reply(result.session_id, "再试一次", expected_version=exhausted.version, **options)
    validate.assert_not_called()
    executor.execute.assert_not_called()
    assert len(llm.calls) == 2


@pytest.mark.parametrize(
    ("scope", "code"),
    [(Scope.of([TABLE, ORG_TABLE]), "UNANSWERABLE"), (Scope.of([TABLE]), "OUT_OF_SCOPE")],
)
async def test_cross_table_ranking_is_closed_before_validation_or_execution(monkeypatch, scope, code) -> None:
    llm = FakeLLM(
        [
            json.dumps(
                {
                    "metrics": ["贷款余额"],
                    "time": {"grain": "month_end", "points": ["2026-04-30"]},
                    "dimensions": ["上级机构"],
                    "top_n": 2,
                    "unresolved": [],
                }
            )
        ]
    )
    executor, validate = Mock(), Mock()
    monkeypatch.setattr(query, "validate_sql", validate)
    compile_sql = Mock(wraps=query.compile_sql)
    monkeypatch.setattr(query, "compile_sql", compile_sql)
    service = QueryService(
        ClarificationService(store=MemorySessionStore(), llm=llm),
        semantic_catalog(),
        validation_catalog(),
        executor,
    )
    result = await service.start(
        "2026年4月末贷款余额前2位上级机构", owner_key="test", catalog_revision="v1", scope=scope
    )
    assert isinstance(result, QueryRejection)
    assert result.code == code
    assert ORG_TABLE not in result.message
    assert len(llm.calls) == 1
    compile_sql.assert_called_once()
    validate.assert_not_called()
    executor.execute.assert_not_called()
