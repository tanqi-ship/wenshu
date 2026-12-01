"""分类后缀剥离的确定性边界；预期独立手写，不刷新。

契约：唯一的“X分类/按X分类”片段把 X 交还 dimensions，由下游报
UNKNOWN_DIMENSION；“按X口径”保持 unresolved。
"""

import json
from datetime import date

import pytest

from app.engine.compiler import CompileError, compile_sql
from app.engine.semantic.bank_mini import semantic_catalog
from app.engine.semantic.models import Intent, TimeRange
from app.engine.understanding import ExtractionError, extract_intent
from app.engine.understanding.schema import parse_intent
from app.llm.fake import FakeLLM


def parse(payload, question):
    return parse_intent(json.dumps(payload, ensure_ascii=False), question=question)


def payload(unresolved, **extra):
    return {
        "metrics": ["贷款余额"],
        "unresolved": unresolved,
        "time": {"grain": "month_end", "points": ["2026-04-30"]},
        **extra,
    }


def assert_unresolved(payload, question):
    with pytest.raises(ExtractionError) as exc:
        parse(payload, question)
    assert exc.value.code == "EXTRACTION_UNRESOLVED"
    assert exc.value.fragments == tuple(payload["unresolved"])


def test_classification_suffix_returns_dimension():
    question = "2026年4月末按行业分类的贷款余额"
    intent = parse(payload(["按行业分类"]), question)
    assert intent.dimensions == ("行业",)
    assert intent.raw["unresolved"] == []


def test_bare_classification_fragment_returns_dimension():
    question = "2026年4月末行业分类的贷款余额"
    intent = parse(payload(["行业分类"]), question)
    assert intent.dimensions == ("行业",)


def test_registered_dimension_compiles_after_stripping():
    question = "2026年4月末按产品分类的贷款余额"
    intent = parse(payload(["按产品分类"]), question)
    assert intent.dimensions == ("产品",)
    sql = compile_sql(intent, semantic_catalog())
    assert "GROUP BY" in sql


def test_unknown_dimension_is_rejected_by_compiler():
    question = "2026年4月末按行业分类的贷款余额"
    intent = parse(payload(["按行业分类"]), question)
    with pytest.raises(CompileError) as exc:
        compile_sql(intent, semantic_catalog())
    assert exc.value.stage == "symbol_table"
    assert exc.value.code == "UNKNOWN_DIMENSION"


def test_existing_dimensions_are_kept_and_deduplicated():
    question = "2026年4月末按行业分类的贷款余额"
    intent = parse(payload(["按行业分类"], dimensions=["行业"]), question)
    assert intent.dimensions == ("行业",)
    assert intent.raw["unresolved"] == []
    intent = parse(payload(["按行业分类"], dimensions=["机构"]), question)
    assert intent.dimensions == ("机构", "行业")


def test_caliber_suffix_stays_unresolved():
    # EX-015 契约：口径不是维度名，不能剥离。
    question = "按管户口径查询2026年4月末各机构贷款余额"
    assert_unresolved(payload(["管户口径"]), question)


def test_connected_candidates_stay_unresolved():
    question = "2026年4月末按行业和地区分类的贷款余额"
    assert_unresolved(payload(["按行业和地区分类"]), question)


def test_multiple_fragments_stay_unresolved():
    question = "2026年4月末按行业分类和去年同期的贷款余额"
    assert_unresolved(payload(["按行业分类", "去年同期"]), question)


def test_empty_or_non_suffix_fragment_stays_unresolved():
    question = "2026年4月末按分类的贷款余额"
    assert_unresolved(payload(["按分类"]), question)
    question = "2026年4月末行业分类很细的贷款余额"
    assert_unresolved(payload(["行业分类很细"]), question)


async def test_extract_intent_strips_inside_l1_boundary():
    question = "2026年4月末按行业分类的贷款余额"
    response = json.dumps(payload(["按行业分类"]), ensure_ascii=False)
    llm = FakeLLM([response])
    result = await extract_intent(question, semantic_catalog(), llm=llm)
    assert result.intent.dimensions == ("行业",)
    assert result.intent.time_range.points == (date(2026, 4, 30),)
    assert llm.call_count == 1


def test_intent_with_known_dimension_still_compiles_unchanged():
    intent = Intent(
        metric="贷款余额",
        time_range=TimeRange(grain="month_end", points=(date(2026, 4, 30),)),
        dimensions=("产品",),
    )
    assert "GROUP BY" in compile_sql(intent, semantic_catalog())
