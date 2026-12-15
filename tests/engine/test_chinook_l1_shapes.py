"""Chinook L1 的新形状契约：base_time、期间分组归一化、会话往返与漂移检测。"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date

import pytest

from app.engine.clarify.session.codec import intent_payload
from app.engine.semantic.models import TimeRange
from app.engine.tools import _changed_business_fields
from app.engine.understanding import ExtractionError
from app.engine.understanding.schema import parse_intent

DELTA_QUESTION = "2023年销售额比2022年多多少？"


def _parse(question: str, payload: dict):
    return parse_intent(json.dumps(payload, ensure_ascii=False), question=question, calendar_periods=True)


def _range(start: str, end: str) -> dict:
    return {"grain": "range", "start": start, "end": end}


def _delta_payload(**changes: object) -> dict:
    payload: dict = {
        "metrics": ["销售额"],
        "unresolved": [],
        "time": _range("2023-01-01", "2023-12-31"),
        "base_time": _range("2022-01-01", "2022-12-31"),
        "comparison": "delta",
    }
    payload.update(changes)
    return payload


# ---------------------------------------------------------------------------
# base_time 的结构边界
# ---------------------------------------------------------------------------


def test_range_delta_with_base_time_is_accepted() -> None:
    intent = _parse(DELTA_QUESTION, _delta_payload())
    assert intent.comparison == "delta"
    assert intent.time_range is not None
    assert intent.time_range.start == date(2023, 1, 1)
    assert intent.base_time_range is not None
    assert intent.base_time_range.start == date(2022, 1, 1)
    assert intent.base_time_range.end == date(2022, 12, 31)


def test_base_time_without_end_date_is_rejected_at_its_own_path() -> None:
    with pytest.raises(ExtractionError) as error:
        _parse(DELTA_QUESTION, _delta_payload(base_time={"grain": "range", "start": "2022-01-01"}))
    assert error.value.code == "EXTRACTION_TIME_INVALID"
    assert error.value.path == "base_time"


def test_base_time_with_unknown_key_is_rejected() -> None:
    with pytest.raises(ExtractionError) as error:
        _parse(DELTA_QUESTION, _delta_payload(base_time={**_range("2022-01-01", "2022-12-31"), "sql": "x"}))
    assert error.value.code == "EXTRACTION_SCHEMA_INVALID"


def test_range_delta_without_base_time_is_forced_to_clarify() -> None:
    payload = _delta_payload()
    del payload["base_time"]
    with pytest.raises(ExtractionError) as error:
        _parse(DELTA_QUESTION, payload)
    assert error.value.code == "EXTRACTION_UNRESOLVED"


def test_range_delta_with_day_base_is_forced_to_clarify() -> None:
    with pytest.raises(ExtractionError) as error:
        _parse(
            DELTA_QUESTION,
            _delta_payload(base_time={"grain": "day", "points": ["2022-12-31", "2022-06-30"]}),
        )
    assert error.value.code == "EXTRACTION_UNRESOLVED"


def test_base_time_without_comparison_and_without_cue_is_left_to_the_compiler() -> None:
    # L1 只校验结构；问题里没有比较线索时原样通过，"给了基准却没说怎么比"
    # 由编译器以稳定错误码 BASE_TIME_WITHOUT_COMPARISON 拒绝（见 test_chinook_shapes.py）。
    payload = _delta_payload()
    del payload["comparison"]
    intent = _parse("2023年销售额是多少？", payload)
    assert intent.comparison is None
    assert intent.base_time_range is not None


def test_base_time_without_comparison_but_with_cue_is_forced_to_clarify() -> None:
    payload = _delta_payload()
    del payload["comparison"]
    with pytest.raises(ExtractionError) as error:
        _parse(DELTA_QUESTION, payload)
    assert error.value.code == "EXTRACTION_UNRESOLVED"


# ---------------------------------------------------------------------------
# 期间分组的确定性归一化
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "fragment", "grain", "start", "end"),
    [
        ("2023年每月销售额是多少？", "2023年每月", "month", date(2023, 1, 1), date(2023, 12, 31)),
        ("2023年逐月销售额是多少？", "2023年逐月", "month", date(2023, 1, 1), date(2023, 12, 31)),
        ("2023年各月销售额是多少？", "2023年各月", "month", date(2023, 1, 1), date(2023, 12, 31)),
        ("2023年每季度销售额是多少？", "2023年每季度", "quarter", date(2023, 1, 1), date(2023, 12, 31)),
        (
            "2021年到2023年每年销售额是多少？",
            "2021年到2023年每年",
            "year",
            date(2021, 1, 1),
            date(2023, 12, 31),
        ),
        (
            "2023年1月到6月每月销售额是多少？",
            "2023年1月到6月每月",
            "month",
            date(2023, 1, 1),
            date(2023, 6, 30),
        ),
    ],
)
def test_series_fragment_is_normalized_to_grain_with_full_bounds(
    question: str, fragment: str, grain: str, start: date, end: date
) -> None:
    intent = _parse(question, {"metrics": ["销售额"], "unresolved": [fragment]})
    assert intent.time_range is not None
    assert intent.time_range.grain == grain
    assert intent.time_range.start == start
    assert intent.time_range.end == end
    assert intent.raw["unresolved"] == []


def test_single_month_without_series_word_stays_a_range() -> None:
    intent = _parse("2023年3月销售额是多少？", {"metrics": ["销售额"], "unresolved": ["2023年3月"]})
    assert intent.time_range is not None
    assert intent.time_range.grain == "range"


def test_series_grain_with_points_passes_l1_and_is_rejected_by_the_compiler() -> None:
    # 银行报表口径允许 month + points，L1 边界不能改；事件时间不接受这种形状，
    # 由编译器拒绝（test_chinook_shapes.py::test_period_series_rejects_point_lists）。
    intent = _parse(
        "2023年每月销售额是多少？",
        {
            "metrics": ["销售额"],
            "unresolved": [],
            "time": {"grain": "month", "points": ["2023-01-31"]},
        },
    )
    assert intent.time_range is not None
    assert intent.time_range.grain == "month"
    assert intent.time_range.points == (date(2023, 1, 31),)


# ---------------------------------------------------------------------------
# 会话往返与 Agent 漂移检测
# ---------------------------------------------------------------------------


def test_session_payload_round_trip_keeps_base_time() -> None:
    intent = _parse(DELTA_QUESTION, _delta_payload())
    payload = intent_payload(intent)
    assert payload["base_time"] == {
        "grain": "range",
        "points": [],
        "start": "2022-01-01",
        "end": "2022-12-31",
        "raw": "",
    }
    restored = _parse(DELTA_QUESTION, payload)
    assert restored.base_time_range == intent.base_time_range
    assert restored.comparison == "delta"


def test_intent_without_base_time_omits_the_key() -> None:
    # 没有两区间对比时不带 base_time 键：银行的 Agent 消息与回放键保持逐字不变。
    intent = _parse("2023年3月销售额是多少？", {"metrics": ["销售额"], "unresolved": ["2023年3月"]})
    assert "base_time" not in intent_payload(intent)


def test_agent_drift_detection_covers_base_time() -> None:
    initial = _parse(DELTA_QUESTION, _delta_payload())
    changed = replace(
        initial,
        base_time_range=TimeRange(grain="range", start=date(2021, 1, 1), end=date(2021, 12, 31)),
    )
    assert _changed_business_fields(initial, changed) == ["base_time"]
    assert _changed_business_fields(initial, replace(initial, raw={"diagnostic": 1})) == []
