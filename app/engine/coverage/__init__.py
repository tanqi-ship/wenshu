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
    if question := _CLARIFICATIONS.get((stage, code)):
        return RouteDecision("clarify", code, question)
    if stage == "intent" and (message := _UNSUPPORTED.get(code)):
        return RouteDecision("refuse", code, message)
    return None
