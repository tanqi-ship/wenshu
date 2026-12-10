"""Chinook 明确日历期间的确定性归一化。

只在 ``PromptProfile.calendar_periods`` 开启时调用，避免改变银行的既有时间契约。
模型若把明确日历表达放进 ``unresolved``，这里把它补成可校验的时间形状；
模型若把“月末”写成整月 range，这里把它纠正回 ``month_end``，不静默改变口径。
"""

from __future__ import annotations

import calendar
import re
from datetime import date

_HALF_YEAR = re.compile(r"(?P<year>\d{4})年(?P<half>上半年|下半年)")
_FULL_YEAR = re.compile(r"(?P<year>\d{4})年(?:全年|一整年|整年)")
_SINGLE_DAY = re.compile(r"(?P<year>\d{4})年(?P<month>\d{1,2})月(?P<day>\d{1,2})日(?:这一天)?")
_MONTH_END = re.compile(r"(?P<year>\d{4})年(?P<month>\d{1,2})月(?:末|底)")


def _range(start: date, end: date, raw: str) -> dict:
    return {
        "grain": "range",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "raw": raw,
    }


def _month_end(year: int, month: int, raw: str) -> dict | None:
    if not 1 <= month <= 12:
        return None
    return {
        "grain": "month_end",
        "points": [date(year, month, calendar.monthrange(year, month)[1]).isoformat()],
        "raw": raw,
    }


def _explicit_period(fragment: str) -> dict | None:
    match = _SINGLE_DAY.fullmatch(fragment)
    if match is not None:
        try:
            day = date(int(match["year"]), int(match["month"]), int(match["day"]))
        except ValueError:
            return None
        return _range(day, day, fragment)

    match = _HALF_YEAR.fullmatch(fragment)
    if match is not None:
        year = int(match["year"])
        if match["half"] == "上半年":
            return _range(date(year, 1, 1), date(year, 6, 30), fragment)
        return _range(date(year, 7, 1), date(year, 12, 31), fragment)

    match = _FULL_YEAR.fullmatch(fragment)
    if match is not None:
        year = int(match["year"])
        return _range(date(year, 1, 1), date(year, 12, 31), fragment)

    match = _MONTH_END.fullmatch(fragment)
    if match is not None:
        return _month_end(int(match["year"]), int(match["month"]), fragment)
    return None


def _month_range(time: object) -> tuple[date, date] | None:
    if not isinstance(time, dict) or time.get("grain") != "range":
        return None
    start, end = time.get("start"), time.get("end")
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    try:
        return date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        return None


def normalize_calendar_periods(question: str, data: dict) -> dict:
    """把唯一明确日历片段补成时间形状；无法安全判定时原样返回。"""
    unresolved = data.get("unresolved")
    if not isinstance(unresolved, list) or len(unresolved) != 1:
        return data
    fragment = unresolved[0]
    if not isinstance(fragment, str) or fragment not in question:
        return data

    time = data.get("time")
    if time is None:
        period = _explicit_period(fragment)
        if period is None:
            return data
        return {**data, "time": period, "unresolved": []}

    # “12月末”被写成整月 range 时不能当作已解析；改回 month_end 让下游拒绝/澄清。
    month_end = _MONTH_END.fullmatch(fragment)
    if month_end is None:
        return data
    period = _month_end(int(month_end["year"]), int(month_end["month"]), fragment)
    month_range = _month_range(time)
    if period is None or month_range is None:
        return data
    year, month = int(month_end["year"]), int(month_end["month"])
    first = date(year, month, 1)
    last = date(year, month, calendar.monthrange(year, month)[1])
    if month_range != (first, last):
        return data
    return {**data, "time": period, "unresolved": []}
