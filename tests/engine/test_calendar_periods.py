"""Chinook 明确日历期间的确定性归一化契约。"""

from __future__ import annotations

import json
from datetime import date

import pytest

from app.engine.understanding import ExtractionError
from app.engine.understanding.profile import BANK_MINI_PROMPT_PROFILE, CHINOOK_PROMPT_PROFILE
from app.engine.understanding.schema import parse_intent


def _parse(question: str, payload: dict, *, calendar_periods: bool = True):
    return parse_intent(
        json.dumps(payload, ensure_ascii=False),
        question=question,
        calendar_periods=calendar_periods,
    )


def _payload(fragment: str, **extra: object) -> dict:
    payload = {"metrics": ["销售额"], "unresolved": [fragment], **extra}
    return payload


def test_chinook_profile_enables_calendar_periods_and_v3_protocols() -> None:
    assert CHINOOK_PROMPT_PROFILE.protocol_version == "chinook-intent-extraction-v3"
    assert CHINOOK_PROMPT_PROFILE.reply_protocol_version == "slot-reply-v3"
    assert CHINOOK_PROMPT_PROFILE.calendar_periods is True
    assert BANK_MINI_PROMPT_PROFILE.calendar_periods is False


def test_first_half_year_is_a_closed_range() -> None:
    intent = _parse("2022年上半年销售额是多少？", _payload("2022年上半年"))
    assert intent.time_range is not None
    assert intent.time_range.grain == "range"
    assert intent.time_range.start == date(2022, 1, 1)
    assert intent.time_range.end == date(2022, 6, 30)
    assert intent.raw["unresolved"] == []


def test_second_half_year_is_a_closed_range() -> None:
    intent = _parse("2022年下半年销售额是多少？", _payload("2022年下半年"))
    assert intent.time_range is not None
    assert intent.time_range.start == date(2022, 7, 1)
    assert intent.time_range.end == date(2022, 12, 31)


def test_full_year_phrase_is_a_closed_range() -> None:
    intent = _parse("2023年全年销售额是多少？", _payload("2023年全年"))
    assert intent.time_range is not None
    assert intent.time_range.start == date(2023, 1, 1)
    assert intent.time_range.end == date(2023, 12, 31)


def test_natural_month_is_a_closed_range() -> None:
    intent = _parse("2024年12月销售额是多少？", _payload("2024年12月"))
    assert intent.time_range is not None
    assert intent.time_range.start == date(2024, 12, 1)
    assert intent.time_range.end == date(2024, 12, 31)


def test_natural_quarter_is_a_closed_range() -> None:
    intent = _parse("2024年第一季度销售额是多少？", _payload("2024年第一季度"))
    assert intent.time_range is not None
    assert intent.time_range.start == date(2024, 1, 1)
    assert intent.time_range.end == date(2024, 3, 31)


def test_explicit_period_overrides_a_wrong_model_range() -> None:
    payload = _payload(
        "2024年第一季度",
        time={"grain": "range", "start": "2024-04-01", "end": "2024-06-30"},
    )
    intent = _parse("2024年第一季度销售额是多少？", payload)
    assert intent.time_range is not None
    assert intent.time_range.start == date(2024, 1, 1)
    assert intent.time_range.end == date(2024, 3, 31)
    assert intent.raw["unresolved"] == []


def test_single_day_is_a_range_with_equal_bounds() -> None:
    intent = _parse("2025年12月22日这一天卖了多少？", _payload("2025年12月22日这一天"))
    assert intent.time_range is not None
    assert intent.time_range.start == intent.time_range.end == date(2025, 12, 22)


def test_month_end_is_not_turned_into_a_full_month_range() -> None:
    intent = _parse("2023年12月末销售额是多少？", _payload("2023年12月末"))
    assert intent.time_range is not None
    assert intent.time_range.grain == "month_end"
    assert intent.time_range.points == (date(2023, 12, 31),)


def test_month_end_wrong_month_range_is_corrected_to_month_end() -> None:
    payload = _payload(
        "2023年12月末",
        time={
            "grain": "range",
            "start": "2023-12-01",
            "end": "2023-12-31",
            "raw": "2023年12月末",
        },
    )
    intent = _parse("2023年12月末销售额是多少？", payload)
    assert intent.time_range is not None
    assert intent.time_range.grain == "month_end"
    assert intent.time_range.points == (date(2023, 12, 31),)
    assert intent.raw["unresolved"] == []


def test_invalid_calendar_date_remains_unresolved() -> None:
    with pytest.raises(ExtractionError) as error:
        _parse("2023年2月30日销售额是多少？", _payload("2023年2月30日"))
    assert error.value.code == "EXTRACTION_UNRESOLVED"


def test_relative_or_multiple_fragments_remain_unresolved() -> None:
    with pytest.raises(ExtractionError) as error:
        _parse("去年销售额是多少？", _payload("去年"))
    assert error.value.fragments == ("去年",)

    with pytest.raises(ExtractionError) as error:
        _parse(
            "2022年上半年和员工销售额是多少？", _payload("2022年上半年", unresolved=["2022年上半年", "员工"])
        )
    assert error.value.fragments == ("2022年上半年", "员工")


def test_bank_default_does_not_enable_calendar_normalization() -> None:
    with pytest.raises(ExtractionError) as error:
        _parse("2022年上半年销售额是多少？", _payload("2022年上半年"), calendar_periods=False)
    assert error.value.code == "EXTRACTION_UNRESOLVED"
