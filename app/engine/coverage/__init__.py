"""L2 根据 L3 的结构化失败决定如何继续。"""

from dataclasses import dataclass
from typing import Literal

from app.engine.compiler import errors as codes


@dataclass(frozen=True, slots=True)
class RouteDecision:
    action: Literal["clarify", "refuse", "agent"]
    reason: str
    message: str


_CLARIFICATIONS = {
    ("symbol_table", codes.UNKNOWN_DIMENSION): "请确认要按哪个已登记的业务维度查询。",
    ("symbol_table", codes.UNKNOWN_CODE): "请确认过滤值或机构名称。",
    ("symbol_table", codes.AMBIGUOUS_CODE): "过滤值有多个匹配，请给出完整名称。",
    (
        "intent",
        codes.METRIC_GRAIN_MISMATCH,
    ): "当前指标和该维度的统计粒度不一致。请确认是否改用对应的明细口径指标，或换一个维度。",
    ("intent", codes.TIME_UNRESOLVED): "请给出带年份的统计时点或完整起止日期。",
    ("intent", codes.TIME_UNSUPPORTED): "请用带年份的日期、月末时点或起止日期指定统计时间。",
    ("intent", codes.MULTI_POINT_WITHOUT_COMPARISON): "请说明多个时点需要怎样比较。",
    ("intent", codes.COMPARISON_POINT_COUNT): "请明确对比使用的两个时点。",
    ("intent", codes.BASE_TIME_WITHOUT_COMPARISON): "请说明基准期间要与哪个期间比较、怎样比较。",
    ("intent", codes.DIMENSION_LEVEL_UNRESOLVED): "请明确要查询的维度层级。",
    ("intent", codes.TOPN_INVALID_N): "请明确需要排名前多少位。",
    ("intent", codes.TOPN_DIMENSION_REQUIRED): "请说明按机构、产品还是其他维度排名。",
    ("intent", codes.TOPN_TIME_UNSUPPORTED): "请明确排名针对单个时点还是逐月统计，并给出对应时间。",
    ("intent", codes.REPORT_GRAIN_MISMATCH): "请按报表原有维度提问，或说明是否可以按明细口径查询。",
    ("intent", codes.REPORT_TIME_UNSUPPORTED): "请明确需要查询的报表月份。",
}
_UNSUPPORTED = {
    codes.COMPARISON_UNSUPPORTED: "当前暂不支持这种时点对比。",
    codes.REPORT_FILTER_UNSUPPORTED: "当前报表仅支持按明确的一个或多个值筛选。",
    codes.REPORT_SHAPE_UNSUPPORTED: "当前报表暂不支持这种查询组合。",
    codes.TOPN_UNSUPPORTED: "当前暂不支持这种排名组合。",
}
#: 关联失败一律拒答：这些都是**配置层**的问题（关系缺失、路径歧义、基数不安全），
#: 用户补一句话解决不了；文案不泄露表名、列名与 SQL。
_UNANSWERABLE_JOINS: dict[tuple[str, str], str] = {
    ("symbol_table", codes.JOIN_RELATION_MISSING): "当前语义层没有配置所需的表间关联，无法回答该问题。",
    ("type_check", codes.JOIN_RELATION_AMBIGUOUS): "所需的表间关联存在多条，必须先消除配置歧义。",
    ("symbol_table", codes.JOIN_PATH_MISSING): "当前语义层没有通往该维度的关联路径，无法回答该问题。",
    ("type_check", codes.JOIN_PATH_AMBIGUOUS): "通往该维度存在多条关联路径，必须先消除配置歧义。",
    ("type_check", codes.JOIN_CARDINALITY_UNSAFE): "所需的关联会重复汇总主表指标，当前不支持。",
    ("type_check", codes.JOIN_TYPE_UNSUPPORTED): "当前只支持单列等值的关联方式，无法回答该问题。",
    ("type_check", codes.JOIN_TABLE_LIMIT): "该问题需要的表数超出当前支持范围。",
}


def route_compile_failure(error: codes.CompileError) -> RouteDecision | None:
    """对已登记的业务失败分流。未登记的异常交还调用方。"""
    stage, code = error.stage, error.code
    if stage == "scope" and code in {
        codes.METRIC_OUT_OF_SCOPE,
        codes.TABLE_NOT_IN_SCOPE,
        codes.COLUMN_NOT_IN_SCOPE,
        codes.POLICY_JOIN_UNSUPPORTED,
    }:
        return RouteDecision("refuse", "OUT_OF_SCOPE", "当前权限无法完成该查询。")
    if (stage, code) == ("symbol_table", codes.UNKNOWN_METRIC):
        return RouteDecision("refuse", "UNANSWERABLE", "当前不支持查询该指标。")
    if (stage, code) == ("type_check", codes.DELTA_NOT_ADDITIVE):
        return RouteDecision("refuse", "UNANSWERABLE", "当前指标不支持差值对比。")
    if (stage, code) == ("intent", codes.JOIN_SHAPE_UNSUPPORTED):
        return RouteDecision("agent", code, "当前暂不支持把跨表维度与这种统计方式组合查询。")
    if (message := _UNANSWERABLE_JOINS.get((stage, code))) is not None:
        return RouteDecision("refuse", "UNANSWERABLE", message)
    if question := _CLARIFICATIONS.get((stage, code)):
        return RouteDecision("clarify", code, question)
    if stage == "intent" and (message := _UNSUPPORTED.get(code)):
        return RouteDecision("refuse", code, message)
    return None
