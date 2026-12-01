"""未登记维度的“分类”后缀剥离：把可判定的 X 交还 dimensions。

契约（M5.5）：未登记维度照原文保留，由下游报 ``UNKNOWN_DIMENSION``；
“按X分类”的 X 是维度名，“分类”只是后缀。与年份继承同一个模式：
模型可以把整段放进 ``unresolved``，这里用词法规则收敛到同一结果，
不押模型每次选同一边。

不处理“按X口径”：口径是维度的非默认取值方式（如“管户口径”），
不是维度名，保持 unresolved 交给澄清（EX-015 契约）。
也不处理多片段、连接词（“行业和地区分类”）或空 X：那些是真歧义。

只接收已通过 schema 验证的响应映射；宁可原样返回，不扩大范围。
"""

from __future__ import annotations

import re

#: “按行业分类”与不带“按”的“行业分类”。X 不允许空白、标点或连接词，
#: 避免把“行业和地区分类”这类多候选语句当单维度。
_CLASSIFICATION = re.compile(r"^按([^\s，,、和与/；;：:]+)分类$")
_CLASSIFICATION_BARE = re.compile(r"^([^\s，,、和与/；;：:]+)分类$")


def strip_classification_suffix(data: dict) -> dict:
    """唯一的“X分类/按X分类”片段 -> dimensions 追加 X；否则原样返回。"""
    unresolved = data.get("unresolved")
    if not isinstance(unresolved, list) or len(unresolved) != 1:
        return data
    fragment = unresolved[0]
    if not isinstance(fragment, str):
        return data
    match = _CLASSIFICATION.fullmatch(fragment)
    if match is None:
        bare = _CLASSIFICATION_BARE.fullmatch(fragment)
        if bare is None or bare.group(1).startswith("按"):
            return data
        match = bare
    dimension = match.group(1)
    dimensions = data.get("dimensions", [])
    if not isinstance(dimensions, list):
        return data
    if dimension in dimensions:
        return {**data, "unresolved": []}
    return {**data, "dimensions": [*dimensions, dimension], "unresolved": []}
