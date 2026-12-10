"""Chinook L1 契约的窄确定性保护。

prompt 负责告诉模型目标形状；这里只守住会改变业务口径的少数边界：
缺指标、明确 delta、相对时间。保护动作一律回到 unresolved/澄清，不猜答案。
"""

from __future__ import annotations

import re

_GENERIC_QUESTION_FRAGMENTS = frozenset(
    {
        "是多少",
        "多少",
        "多少钱",
        "多少单",
        "多少笔",
        "多少张",
        "多少个",
        "多少家",
        "多少条",
        "多少行",
    }
)
_DELTA_CUE = re.compile(r"比[^，。？！,.;；]*(?:多|少|增加|减少|变化)[^，。？！,.;；]*")
_RELATIVE_TIME = re.compile(r"(?:今年|去年|本月|上月|最近|近\d+天|近\d+个月)")


def _unresolved(data: dict) -> list:
    value = data.get("unresolved")
    return list(value) if isinstance(value, list) else []


def _with_unresolved(data: dict, fragments: list) -> dict:
    return {**data, "unresolved": fragments}


def _drop_generic_question_fragments(data: dict) -> dict:
    metrics = data.get("metrics")
    if not isinstance(metrics, list) or metrics:
        return data
    fragments = _unresolved(data)
    kept = [fragment for fragment in fragments if fragment not in _GENERIC_QUESTION_FRAGMENTS]
    if kept == fragments:
        return data
    return _with_unresolved(data, kept)


def _guard_delta(question: str, data: dict) -> dict:
    match = _DELTA_CUE.search(question)
    if match is None:
        return data
    time = data.get("time")
    comparison = data.get("comparison")
    valid = (
        comparison == "delta"
        and isinstance(time, dict)
        and time.get("grain") == "day"
        and len(time.get("points") or []) == 2
    )
    if valid:
        return data
    fragment = match.group(0)
    fragments = _unresolved(data)
    if fragment not in fragments:
        fragments.append(fragment)
    # 不保留一个可能被误当成普通区间的 time/comparison；交给澄清。
    return {**data, "time": None, "comparison": None, "unresolved": fragments}


def _guard_relative_time(data: dict) -> dict:
    time = data.get("time")
    if not isinstance(time, dict):
        return data
    raw = time.get("raw")
    if not isinstance(raw, str) or not _RELATIVE_TIME.search(raw):
        return data
    fragments = _unresolved(data)
    if raw not in fragments:
        fragments.append(raw)
    return {**data, "time": None, "unresolved": fragments}


def apply_chinook_contract_guards(question: str, data: dict) -> dict:
    """按固定顺序应用 Chinook 的窄契约保护。"""
    data = _drop_generic_question_fragments(data)
    data = _guard_delta(question, data)
    data = _guard_relative_time(data)
    return data
