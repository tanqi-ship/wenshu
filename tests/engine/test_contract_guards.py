"""Chinook L1 契约保护的离线测试。"""

from __future__ import annotations

import json

import pytest

from app.engine.understanding import ExtractionError
from app.engine.understanding.schema import parse_intent


def _parse(question: str, payload: dict, *, calendar_periods: bool = True):
    return parse_intent(
        json.dumps(payload, ensure_ascii=False),
        question=question,
        calendar_periods=calendar_periods,
    )


def _time(start: str, end: str, raw: str = "") -> dict:
    return {"grain": "range", "start": start, "end": end, "raw": raw}


def test_missing_metric_drops_generic_question_fragment() -> None:
    intent = _parse(
        "2024年全年是多少？",
        {
            "metrics": [],
            "unresolved": ["是多少"],
            "time": _time("2024-01-01", "2024-12-31", "2024年全年"),
        },
    )
    assert intent.metric is None
    assert intent.raw["unresolved"] == []


def test_missing_metric_keeps_business_fragment() -> None:
    with pytest.raises(ExtractionError) as error:
        _parse(
            "2024年全年销售额是多少？",
            {
                "metrics": [],
                "unresolved": ["销售额"],
                "time": _time("2024-01-01", "2024-12-31", "2024年全年"),
            },
        )
    assert error.value.code == "EXTRACTION_UNRESOLVED"


def test_delta_cue_without_delta_shape_is_forced_to_clarify() -> None:
    with pytest.raises(ExtractionError) as error:
        _parse(
            "2024年12月31日销售额比2024年11月30日多多少？",
            {
                "metrics": ["销售额"],
                "unresolved": [],
                "time": _time("2024-11-30", "2024-12-31"),
            },
        )
    assert error.value.code == "EXTRACTION_UNRESOLVED"
    assert any("比" in fragment for fragment in error.value.fragments)


def test_valid_delta_shape_is_not_blocked() -> None:
    intent = _parse(
        "2024年12月31日销售额比2024年11月30日多多少？",
        {
            "metrics": ["销售额"],
            "unresolved": [],
            "time": {"grain": "day", "points": ["2024-12-31", "2024-11-30"]},
            "comparison": "delta",
        },
    )
    assert intent.comparison == "delta"
    assert intent.time_range is not None
    assert len(intent.time_range.points) == 2


@pytest.mark.parametrize("phrase", ["今年", "前年", "明年", "上个月"])
def test_relative_time_is_forced_to_clarify(phrase: str) -> None:
    with pytest.raises(ExtractionError) as error:
        _parse(
            f"{phrase}销售额是多少？",
            {
                "metrics": ["销售额"],
                "unresolved": [],
                "time": _time("2024-01-01", "2024-12-31", phrase),
            },
        )
    assert error.value.code == "EXTRACTION_UNRESOLVED"
    assert error.value.fragments == (phrase,)


def test_bank_default_does_not_apply_chinook_guards() -> None:
    intent = _parse(
        "2024年12月31日销售额比2024年11月30日多多少？",
        {
            "metrics": ["销售额"],
            "unresolved": [],
            "time": _time("2024-11-30", "2024-12-31"),
        },
        calendar_periods=False,
    )
    assert intent.comparison is None
    assert intent.time_range is not None
