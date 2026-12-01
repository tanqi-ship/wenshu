"""同句年份继承：确定性补全无年份的月末片段。

契约（M5.5）：无年份月份在同句且年份无歧义时继承明确年份；歧义时保留
``unresolved``，由 L2 澄清。这里只处理同句，不读系统时钟、不跨轮补语境、
不猜月份，也不处理"3月"这类不带"末"的表达。

为什么不改提示词：盲测 BL-012 表明模型遇到"比3月末多了多少"会按同句年份
自行补全，同一提示词下也可能改成"放进 unresolved"。把补全规则留在确定性
层，两种模型行为都收敛到同一结果，而不是押模型每次都选同一边。

只接收已通过 schema 验证的响应映射；宁可原样返回，不扩大可继承范围。
"""

from __future__ import annotations

import calendar
import re
from datetime import date
from typing import Literal

#: 片段必须整体就是"3月末"/"3月底"，不做子串匹配："去年4月末"不继承。
MONTH_END_FRAGMENT = re.compile(r"(\d{1,2})月(?:末|底)")

#: 只看 4 位阿拉伯数字年份；"去年"等相对时间不继承。
YEAR = re.compile(r"(?<!\d)(\d{4})年")

#: delta 的当前/基准顺序由相邻引导词和 time.raw 的相对位置确定，
#: 不能按日期先后排（ADR-0007）。"到/至"之后是区间终点（当前），
#: "从/自/比/和/与"之后是另一个点名（基准）。
_CURRENT_SUFFIXES = ("到", "至")
_BASE_SUFFIXES = ("从", "自", "比", "和", "与")
_TRAILING_PUNCTUATION = " \t\r\n，,。；;：:、"


def _explicit_years(question: str) -> set[int]:
    return {int(match.group(1)) for match in YEAR.finditer(question)}


def _month_end_date(year: int, month: int) -> date | None:
    if not 1 <= month <= 12:
        return None
    try:
        return date(year, month, calendar.monthrange(year, month)[1])
    except ValueError:
        return None


def _prefix(question: str, position: int) -> str:
    if position < 0:
        return ""
    return question[:position].rstrip(_TRAILING_PUNCTUATION)


def _fragment_position(question: str, fragment: str, raw: str) -> int:
    """片段在已解析时点文本之外的位置；找不到返回 -1。

    "2026年4月末"里的子串不是另一个待继承片段，跳过与 raw 重叠的出现。
    """
    raw_position = question.find(raw) if raw else -1
    raw_end = raw_position + len(raw) if raw_position >= 0 else -1
    start = 0
    while True:
        position = question.find(fragment, start)
        if position < 0:
            return -1
        if raw_position < 0 or position + len(fragment) <= raw_position or position >= raw_end:
            return position
        start = position + 1


def _delta_role(question: str, data: dict, fragment: str) -> Literal["current", "base"] | None:
    """判定片段是当前时点还是基准；判不出就返回 None，交给澄清。"""
    time = data.get("time")
    raw = time.get("raw") if isinstance(time, dict) else ""
    raw = raw if isinstance(raw, str) else ""
    position = _fragment_position(question, fragment, raw)
    prefix = _prefix(question, position)
    if prefix.endswith(_CURRENT_SUFFIXES):
        return "current"
    if prefix.endswith(_BASE_SUFFIXES):
        return "base"
    raw_position = question.find(raw) if raw else -1
    if raw_position >= 0 and position >= 0 and position != raw_position:
        return "current" if position < raw_position else "base"
    return None


def inherit_month_end_fragment(question: str, data: dict) -> dict:
    """唯一无年份月末片段 + 唯一明确年份时补全时点；否则原样返回。

    只接受 ``time.grain == "month_end"`` 且已有单点列表的响应：
    其余形态没有可安全追加的位置，保持 unresolved 由澄清处理。
    delta 且角色判不出时不继承——顺序错了不会报错，只会差出反向数字。
    """
    unresolved = data.get("unresolved")
    if not isinstance(unresolved, list) or len(unresolved) != 1:
        return data
    fragment = unresolved[0]
    if not isinstance(fragment, str):
        return data
    match = MONTH_END_FRAGMENT.fullmatch(fragment)
    if match is None:
        return data
    years = _explicit_years(question)
    if len(years) != 1:
        return data
    point = _month_end_date(years.pop(), int(match.group(1)))
    if point is None:
        return data
    time = data.get("time")
    if not isinstance(time, dict) or time.get("grain") != "month_end":
        return data
    points = time.get("points")
    if not isinstance(points, list) or not points:
        return data
    if time.get("start") is not None or time.get("end") is not None:
        return data
    iso = point.isoformat()
    if iso in points:
        return {**data, "time": {**time, "points": list(points)}, "unresolved": []}
    role: Literal["current", "base"] | None = None
    if data.get("comparison") == "delta":
        role = _delta_role(question, data, fragment)
        if role is None:
            return data
    ordered = [iso, *points] if role == "current" else [*points, iso]
    return {**data, "time": {**time, "points": ordered}, "unresolved": []}
