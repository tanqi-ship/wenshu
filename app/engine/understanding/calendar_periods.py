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
_MONTH = re.compile(r"(?P<year>\d{4})年(?P<month>\d{1,2})月")
_QUARTER = re.compile(r"(?P<year>\d{4})年(?P<quarter>第?[一二三四1-4]季度)")
_MONTH_END = re.compile(r"(?P<year>\d{4})年(?P<month>\d{1,2})月(?:末|底)")
_MONTH_SPAN_SERIES = re.compile(
    r"(?P<year>\d{4})年(?P<start_month>\d{1,2})月(?:到|至)(?:(?P<end_year>\d{4})年)?(?P<end_month>\d{1,2})月"
    r"(?:每月|逐月|各月)"
)
_MONTHLY_SERIES = re.compile(r"(?P<year>\d{4})年(?:全年)?(?:每月|逐月|各月)")
_QUARTERLY_SERIES = re.compile(r"(?P<year>\d{4})年(?:全年)?(?:每季度|逐季度|各季度)")
_YEARLY_SERIES = re.compile(r"(?P<start_year>\d{4})年(?:到|至)(?P<end_year>\d{4})年(?:每年|逐年|各年)")
_QUARTER_NUMBERS = {"一": 1, "二": 2, "三": 3, "四": 4, "1": 1, "2": 2, "3": 3, "4": 4}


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


def _month_range(year: int, month: int, raw: str) -> dict | None:
    if not 1 <= month <= 12:
        return None
    return _range(
        date(year, month, 1),
        date(year, month, calendar.monthrange(year, month)[1]),
        raw,
    )


def _quarter_range(year: int, quarter: str, raw: str) -> dict | None:
    number = _QUARTER_NUMBERS.get(quarter.removeprefix("第").removesuffix("季度"))
    if number is None:
        return None
    start_month = (number - 1) * 3 + 1
    end_month = number * 3
    return _range(
        date(year, start_month, 1),
        date(year, end_month, calendar.monthrange(year, end_month)[1]),
        raw,
    )


def _series(grain: str, start: date, end: date, raw: str) -> dict | None:
    if start > end:
        return None
    return {"grain": grain, "start": start.isoformat(), "end": end.isoformat(), "raw": raw}


def _explicit_period(fragment: str) -> dict | None:
    match = _MONTH_SPAN_SERIES.fullmatch(fragment)
    if match is not None:
        start_month, end_month = int(match["start_month"]), int(match["end_month"])
        if not (1 <= start_month <= 12 and 1 <= end_month <= 12):
            return None
        start_year = int(match["year"])
        end_year = int(match["end_year"] or start_year)
        try:
            return _series(
                "month",
                date(start_year, start_month, 1),
                date(end_year, end_month, calendar.monthrange(end_year, end_month)[1]),
                fragment,
            )
        except ValueError:
            return None

    match = _MONTHLY_SERIES.fullmatch(fragment)
    if match is not None:
        year = int(match["year"])
        return _series("month", date(year, 1, 1), date(year, 12, 31), fragment)

    match = _QUARTERLY_SERIES.fullmatch(fragment)
    if match is not None:
        year = int(match["year"])
        return _series("quarter", date(year, 1, 1), date(year, 12, 31), fragment)

    match = _YEARLY_SERIES.fullmatch(fragment)
    if match is not None:
        return _series(
            "year",
            date(int(match["start_year"]), 1, 1),
            date(int(match["end_year"]), 12, 31),
            fragment,
        )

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

    match = _MONTH.fullmatch(fragment)
    if match is not None:
        return _month_range(int(match["year"]), int(match["month"]), fragment)

    match = _QUARTER.fullmatch(fragment)
    if match is not None:
        return _quarter_range(int(match["year"]), match["quarter"], fragment)
    return None


def normalize_calendar_periods(question: str, data: dict) -> dict:
    """把唯一明确日历片段补成时间形状；无法安全判定时原样返回。"""
    unresolved = data.get("unresolved")
    if not isinstance(unresolved, list) or len(unresolved) != 1:
        return data
    fragment = unresolved[0]
    if not isinstance(fragment, str) or fragment not in question:
        return data

    period = _explicit_period(fragment)
    if period is None:
        return data
    # 明确日历片段优先于模型留下的其他时间形状；月末因此不会被当成整月。
    return {**data, "time": period, "unresolved": []}
