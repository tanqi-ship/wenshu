"""同句年份继承的确定性边界；预期独立手写，不刷新。

契约：无年份月份在同句且年份无歧义时继承明确年份；歧义时保留 unresolved
交给澄清。测试只覆盖已确认的范围（月末/月底、4 位年份、month_end 单点）。
"""

import json
from datetime import date

import pytest

from app.engine.semantic.bank_mini import semantic_catalog
from app.engine.understanding import ExtractionError, extract_intent
from app.engine.understanding.schema import parse_intent
from app.llm.fake import FakeLLM


def parse(payload, question):
    return parse_intent(json.dumps(payload, ensure_ascii=False), question=question)


def payload(unresolved, **extra):
    return {"metrics": ["贷款余额"], "unresolved": unresolved, **extra}


def month_time(points, raw="2026年4月末"):
    return {"grain": "month_end", "points": points, "raw": raw}


def assert_unresolved(payload, question):
    with pytest.raises(ExtractionError) as exc:
        parse(payload, question)
    assert exc.value.code == "EXTRACTION_UNRESOLVED"
    assert exc.value.fragments == tuple(payload["unresolved"])


def test_base_month_end_inherited_after_explicit_point():
    question = "2026年4月末贷款余额比3月末多了多少"
    intent = parse(
        payload(["3月末"], time=month_time(["2026-04-30"]), comparison="delta"),
        question,
    )
    assert intent.time_range.points == (date(2026, 4, 30), date(2026, 3, 31))
    assert intent.comparison == "delta"
    assert intent.raw["unresolved"] == []


def test_interval_end_inherited_as_current_point():
    question = "贷款余额从2026年1月末到3月末增长了多少"
    intent = parse(
        payload(
            ["3月末"],
            time=month_time(["2026-01-31"], "2026年1月末"),
            comparison="delta",
        ),
        question,
    )
    assert intent.time_range.points == (date(2026, 3, 31), date(2026, 1, 31))


def test_from_prefix_inherited_as_base_point():
    question = "贷款余额从3月末到2026年4月末增长了多少"
    intent = parse(
        payload(["3月末"], time=month_time(["2026-04-30"]), comparison="delta"),
        question,
    )
    assert intent.time_range.points == (date(2026, 4, 30), date(2026, 3, 31))


def test_and_prefix_inherited_as_base_point():
    question = "2026年4月末和3月末贷款余额的差额"
    intent = parse(
        payload(["3月末"], time=month_time(["2026-04-30"]), comparison="delta"),
        question,
    )
    assert intent.time_range.points == (date(2026, 4, 30), date(2026, 3, 31))


def test_first_mention_inherited_as_current_point():
    question = "3月末和2026年4月末贷款余额的差额"
    intent = parse(
        payload(["3月末"], time=month_time(["2026-04-30"]), comparison="delta"),
        question,
    )
    assert intent.time_range.points == (date(2026, 3, 31), date(2026, 4, 30))


def test_duplicate_point_only_clears_fragment():
    question = "2026年4月末贷款余额比4月末多了多少"
    intent = parse(
        payload(["4月末"], time=month_time(["2026-04-30"]), comparison="delta"),
        question,
    )
    assert intent.time_range.points == (date(2026, 4, 30),)
    assert intent.raw["unresolved"] == []


def test_non_delta_multi_point_kept_for_compiler():
    # 继承只填时点，不替用户声明 comparison；形状冲突由编译器明确报错。
    question = "2026年4月末和3月末的贷款余额"
    intent = parse(payload(["3月末"], time=month_time(["2026-04-30"])), question)
    assert intent.time_range.points == (date(2026, 4, 30), date(2026, 3, 31))
    assert intent.comparison is None


def test_plain_month_without_suffix_not_inherited():
    question = "2026年4月末和3月的贷款余额"
    assert_unresolved(payload(["3月"], time=month_time(["2026-04-30"])), question)


def test_relative_month_not_inherited():
    question = "2026年4月末贷款余额比去年3月末多了多少"
    assert_unresolved(payload(["去年3月末"], time=month_time(["2026-04-30"])), question)


def test_multiple_years_not_inherited():
    question = "2025年12月末到2026年4月末，比3月末多了多少"
    assert_unresolved(
        payload(["3月末"], time=month_time(["2026-04-30"]), comparison="delta"),
        question,
    )


def test_no_year_not_inherited():
    question = "4月末贷款余额"
    assert_unresolved(payload(["4月末"], time=None), question)


def test_missing_time_not_inherited():
    question = "2026年4月末贷款余额比3月末多了多少"
    assert_unresolved(payload(["3月末"], comparison="delta"), question)


def test_range_time_not_inherited():
    question = "2026年4月贷款余额比3月末多了多少"
    assert_unresolved(
        payload(
            ["3月末"],
            time={"grain": "range", "start": "2026-04-01", "end": "2026-04-30"},
            comparison="delta",
        ),
        question,
    )


def test_invalid_month_not_inherited():
    question = "2026年4月末贷款余额比13月末多了多少"
    assert_unresolved(payload(["13月末"], time=month_time(["2026-04-30"])), question)


def test_multiple_fragments_not_inherited():
    question = "2026年4月末贷款余额比3月末、2月末多了多少"
    assert_unresolved(
        payload(["3月末", "2月末"], time=month_time(["2026-04-30"]), comparison="delta"),
        question,
    )


def test_delta_role_without_anchor_not_inherited():
    question = "3月末和2026年4月末贷款余额的差额"
    assert_unresolved(
        payload(["3月末"], time=month_time(["2026-04-30"], raw=""), comparison="delta"),
        question,
    )


def test_schema_errors_take_priority_over_inheritance():
    question = "2026年4月末贷款余额比3月末多了多少"
    with pytest.raises(ExtractionError) as exc:
        parse(
            payload(["3月末"], time=month_time(["2026-04-30"]), top_n="2"),
            question,
        )
    assert exc.value.code == "EXTRACTION_SCHEMA_INVALID"


async def test_extract_intent_inherits_inside_l1_boundary():
    question = "2026年4月末贷款余额比3月末多了多少"
    response = json.dumps(
        {
            "metrics": ["贷款余额"],
            "unresolved": ["3月末"],
            "time": month_time(["2026-04-30"]),
            "comparison": "delta",
        },
        ensure_ascii=False,
    )
    llm = FakeLLM([response])
    result = await extract_intent(question, semantic_catalog(), llm=llm)
    assert result.intent.time_range.points == (date(2026, 4, 30), date(2026, 3, 31))
    assert llm.call_count == 1


def test_fragment_inside_raw_text_not_used_for_anchor():
    # 模型输出自相矛盾（raw=4月末、points=3月末）时，raw 内的子串不参与定位。
    question = "2026年4月末贷款余额比3月末多了多少"
    assert_unresolved(
        payload(["4月末"], time=month_time(["2026-03-31"], "2026年4月末"), comparison="delta"),
        question,
    )
