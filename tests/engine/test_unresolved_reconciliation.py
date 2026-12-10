"""已解析字段的重复 unresolved 去重契约。"""

from __future__ import annotations

import json
from datetime import date

import pytest

from app.engine.understanding import ExtractionError
from app.engine.understanding.schema import parse_intent


def _parse(question: str, payload: dict):
    return parse_intent(json.dumps(payload, ensure_ascii=False), question=question)


def test_redundant_single_day_fragment_is_dropped() -> None:
    question = "2025年12月22日这一天卖了多少？"
    payload = {
        "metrics": ["销售额"],
        "unresolved": ["2025年12月22日这一天"],
        "time": {
            "grain": "range",
            "start": "2025-12-22",
            "end": "2025-12-22",
            "raw": "2025年12月22日这一天",
        },
    }

    intent = _parse(question, payload)
    assert intent.time_range is not None
    assert intent.time_range.start == date(2025, 12, 22)
    assert intent.time_range.end == date(2025, 12, 22)
    assert intent.raw["unresolved"] == []


def test_redundant_dimension_fragment_is_dropped() -> None:
    question = "2023年按员工看销售额。"
    payload = {
        "metrics": ["销售额"],
        "unresolved": ["员工"],
        "dimensions": ["员工"],
        "time": {"grain": "range", "start": "2023-01-01", "end": "2023-12-31"},
    }

    intent = _parse(question, payload)
    assert intent.dimensions == ("员工",)
    assert intent.raw["unresolved"] == []


def test_redundant_filter_value_is_dropped() -> None:
    question = "加拿大客户在2023年的销售额是多少？"
    payload = {
        "metrics": ["销售额"],
        "unresolved": ["加拿大"],
        "filters": [{"dimension": "客户国家", "operator": "eq", "value": "加拿大", "raw": "加拿大"}],
        "time": {"grain": "range", "start": "2023-01-01", "end": "2023-12-31"},
    }

    intent = _parse(question, payload)
    assert intent.filters[0].value == "加拿大"
    assert intent.raw["unresolved"] == []


def test_month_end_fragment_is_kept_when_time_is_only_a_month_range() -> None:
    question = "2023年12月末销售额是多少？"
    payload = {
        "metrics": ["销售额"],
        "unresolved": ["2023年12月末"],
        "time": {
            "grain": "range",
            "start": "2023-12-01",
            "end": "2023-12-31",
            "raw": "2023年12月末",
        },
    }

    with pytest.raises(ExtractionError) as error:
        _parse(question, payload)
    assert error.value.code == "EXTRACTION_UNRESOLVED"
    assert error.value.fragments == ("2023年12月末",)


def test_month_end_fragment_is_dropped_when_time_is_month_end() -> None:
    question = "2023年12月末销售额是多少？"
    payload = {
        "metrics": ["销售额"],
        "unresolved": ["2023年12月末"],
        "time": {"grain": "month_end", "points": ["2023-12-31"], "raw": "2023年12月末"},
    }

    intent = _parse(question, payload)
    assert intent.time_range is not None
    assert intent.time_range.grain == "month_end"
    assert intent.raw["unresolved"] == []


def test_only_covered_fragments_are_dropped() -> None:
    question = "2023年按员工和渠道看销售额。"
    payload = {
        "metrics": ["销售额"],
        "unresolved": ["员工", "渠道"],
        "dimensions": ["员工"],
        "time": {"grain": "range", "start": "2023-01-01", "end": "2023-12-31"},
    }

    with pytest.raises(ExtractionError) as error:
        _parse(question, payload)
    assert error.value.code == "EXTRACTION_UNRESOLVED"
    assert error.value.fragments == ("渠道",)


def test_redundant_metric_fragment_is_dropped() -> None:
    question = "销售额是多少？"
    payload = {
        "metrics": ["销售额"],
        "unresolved": ["销售额"],
        "time": {"grain": "range", "start": "2023-01-01", "end": "2023-12-31"},
    }

    intent = _parse(question, payload)
    assert intent.metric == "销售额"
    assert intent.raw["unresolved"] == []
