"""已解析字段的重复 unresolved 片段收敛。

真实模型偶尔会把已经填入 ``time`` / ``metrics`` / ``dimensions`` / ``filters`` 的
原文片段再次放进 ``unresolved``。例如日期已正确解析，但同一句日期仍留在
``unresolved``；或维度名已填入 ``dimensions``，同时又在 ``unresolved`` 重复一次。
这不是“未理解”，而是协议噪声，应该在确定性层收敛，不能靠改提示词碰运气。

只做**完全相等**匹配，不做模糊匹配或包含关系猜测。特别地，含“月末/月底”的
片段只有在 ``time.grain == month_end`` 时才视为已解析；否则模型可能把“12月末”
写成整月 range，直接删除会把月末时点静默改成整月区间，改变业务口径。
"""

from __future__ import annotations

import re

_MONTH_END = re.compile(r"(?:月末|月底)")


def _nonempty_strings(value: object) -> set[str]:
    if not isinstance(value, list):
        return set()
    return {item.strip() for item in value if isinstance(item, str) and item.strip()}


def _filter_fragments(value: object) -> set[str]:
    if not isinstance(value, list):
        return set()
    result: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            continue
        raw = item.get("raw")
        if isinstance(raw, str) and raw.strip():
            result.add(raw.strip())
        filter_value = item.get("value")
        if isinstance(filter_value, str) and filter_value.strip():
            result.add(filter_value.strip())
        elif isinstance(filter_value, list):
            result.update(_nonempty_strings(filter_value))
    return result


def _resolved_fragments(data: dict) -> set[str]:
    resolved = _nonempty_strings(data.get("metrics"))
    resolved.update(_nonempty_strings(data.get("dimensions")))
    resolved.update(_filter_fragments(data.get("filters")))
    time = data.get("time")
    if isinstance(time, dict):
        raw = time.get("raw")
        # 月末片段只有在 month_end 时才算被解析；range 不能吞掉月末语义。
        if (
            isinstance(raw, str)
            and raw.strip()
            and not (_MONTH_END.search(raw) and time.get("grain") != "month_end")
        ):
            resolved.add(raw.strip())
    return resolved


def drop_resolved_fragments(data: dict) -> dict:
    """移除与已解析字段完全相等的 unresolved 片段；其余原样保留。"""
    unresolved = data.get("unresolved")
    if not isinstance(unresolved, list) or not unresolved:
        return data
    resolved = _resolved_fragments(data)
    if not resolved:
        return data
    kept = [
        fragment
        for fragment in unresolved
        if not (isinstance(fragment, str) and fragment.strip() in resolved)
    ]
    if kept == unresolved:
        return data
    return {**data, "unresolved": kept}
