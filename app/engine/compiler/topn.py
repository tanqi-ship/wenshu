"""Top N：两种形状——每月各自取前 N（分区排名）与单时点全局取前 N（排序截断）。

它们不能互相代替，而且错了都不报错：

* 把「每月前 N」写成全局 ``ORDER BY ... LIMIT N`` —— 只剩总体前 N，行数看着还对；
* 把「全局前 N」写成逐月分组排名 —— 返回 N×月份数 行，每一行的数字都是对的。

所以形状判定（:func:`resolve_topn_shape`）必须是一处明确的分支，不靠时间粒度倒推。
"""

from __future__ import annotations

import calendar
from datetime import date

from sqlglot import exp

from app.engine.compiler.errors import (
    TIME_UNRESOLVED,
    TOPN_DIMENSION_REQUIRED,
    TOPN_INVALID_N,
    TOPN_OUTPUT_COLLISION,
    TOPN_TIME_UNSUPPORTED,
    TOPN_UNSUPPORTED,
    CompileError,
)
from app.engine.semantic.models import Intent
from app.engine.validation.policy import TimeSemantics


def resolve_monthly_topn(intent: Intent) -> tuple[date, ...] | None:
    """返回月末日期序列；None 表示普通查询，空元组表示区间内没有月末。"""
    if intent.top_n is None and intent.top_n_grain is None:
        return None
    if type(intent.top_n) is not int or intent.top_n <= 0:
        raise CompileError("intent", TOPN_INVALID_N, "Top N 的 N 必须是正整数。")
    if intent.top_n_grain != "month" or intent.comparison is not None or intent.source_mode != "plain":
        raise CompileError("intent", TOPN_UNSUPPORTED, "目前只支持明细分支的每月 Top N，不能与时点对比混用。")
    if not intent.dimensions:
        raise CompileError("intent", TOPN_DIMENSION_REQUIRED, "每月 Top N 必须指定排名主体（如机构或产品）。")
    time = intent.time_range
    if time is None:
        raise CompileError("intent", TIME_UNRESOLVED, "每月 Top N 缺少统计时间。")
    if time.grain not in {"month", "range", "month_end"}:
        raise CompileError("intent", TOPN_TIME_UNSUPPORTED, "每月 Top N 只支持月份、区间或月末快照。")
    if time.points:
        if time.start is not None or time.end is not None:
            raise CompileError("intent", TOPN_TIME_UNSUPPORTED, "月末时点列表与起止区间不能同时指定。")
        if any(point.day != calendar.monthrange(point.year, point.month)[1] for point in time.points):
            raise CompileError("intent", TOPN_TIME_UNSUPPORTED, "每月 Top N 的时点必须是月末快照。")
        return tuple(sorted(set(time.points)))
    if time.start is None or time.end is None:
        raise CompileError("intent", TIME_UNRESOLVED, "每月 Top N 需要月末日期列表或完整起止区间。")
    if time.start > time.end:
        raise CompileError("intent", TOPN_TIME_UNSUPPORTED, "统计时间的开始日期不能晚于结束日期。")
    # 枚举闭区间内月末，跨年不合并；缺失月份不回退、不补零。
    points: list[date] = []
    year, month = time.start.year, time.start.month
    while (year, month) <= (time.end.year, time.end.month):
        point = date(year, month, calendar.monthrange(year, month)[1])
        if time.start <= point <= time.end:
            points.append(point)
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return tuple(points)


def resolve_topn_shape(intent: Intent) -> str:
    """返回 ``none`` / ``monthly`` / ``global``；具体校验在各自的 resolve 函数里。

    只看 ``top_n_grain`` 是否为空，不从时间粒度、维度或对比反推 Top N 归属：
    那些字段在两种形状下都可能合法，倒推会把选错的职责交回给模型。
    """
    if intent.top_n is None:
        if intent.top_n_grain is not None:
            raise CompileError("intent", TOPN_INVALID_N, "指定了排名粒度却没有 top_n 的值。")
        return "none"
    if intent.top_n_grain is None:
        return "global"
    if intent.top_n_grain != "month":
        raise CompileError("intent", TOPN_UNSUPPORTED, f"排名粒度 {intent.top_n_grain} 尚未支持。")
    return "monthly"


def resolve_global_topn(intent: Intent, *, time_semantics: TimeSemantics = "snapshot_date") -> date | None:
    """返回全局 Top N 的唯一统计时点；None 表示这条 Intent 不是全局 Top N 形状。

    快照语义只接受**一个明确时点**。区间和逐月粒度一律拒绝：它们在单时点语义下
    会把多个快照日的余额加成一个数，跑得通、数字挺大、只有口径是错的。

    事件时间没有"快照时点"：一个完整区间本身就是一个统计期间，聚合后排序截断
    即可。返回值只用作"是全局 Top N"的标记，事件时间下返回区间开始日期。
    """
    if intent.top_n is None or intent.top_n_grain is not None:
        return None
    if type(intent.top_n) is not int or intent.top_n <= 0:
        raise CompileError("intent", TOPN_INVALID_N, "Top N 的 N 必须是正整数。")
    if intent.comparison is not None or intent.source_mode != "plain":
        raise CompileError(
            "intent",
            TOPN_UNSUPPORTED,
            "全局 Top N 只支持明细分支的单一时点，不能与时点对比或报表混用。",
        )
    if not intent.dimensions:
        raise CompileError("intent", TOPN_DIMENSION_REQUIRED, "全局 Top N 必须指定排名主体（如机构或产品）。")
    time = intent.time_range
    if time is None:
        raise CompileError("intent", TIME_UNRESOLVED, "全局 Top N 缺少统计时间。")
    if time_semantics == "event_timestamp":
        if time.grain != "range" or time.points or time.start is None or time.end is None:
            raise CompileError(
                "intent",
                TOPN_TIME_UNSUPPORTED,
                "事件时间的全局 Top N 只支持一个完整的日期区间。",
            )
        if time.start > time.end:
            raise CompileError(
                "intent",
                TOPN_TIME_UNSUPPORTED,
                "统计时间的开始日期不能晚于结束日期。",
            )
        return time.start
    if time.grain not in {"month_end", "day"}:
        raise CompileError(
            "intent",
            TOPN_TIME_UNSUPPORTED,
            "全局 Top N 只支持一个明确的月末或日时点；区间和逐月请改用每月 Top N。",
        )
    if time.start is not None or time.end is not None:
        raise CompileError("intent", TOPN_TIME_UNSUPPORTED, "全局 Top N 的时点不能与起止区间混用。")
    if not time.points:
        raise CompileError("intent", TIME_UNRESOLVED, "全局 Top N 需要解析出具体的统计时点。")
    if len(time.points) > 1:
        raise CompileError(
            "intent",
            TOPN_TIME_UNSUPPORTED,
            "全局 Top N 只支持单一时点，多个时点请改用每月 Top N 或时点对比。",
        )
    return time.points[0]


def apply_global_topn(
    aggregate: exp.Select,
    *,
    metric_alias: str,
    group_columns: list[exp.Expression],
    limit: int,
) -> exp.Select:
    """在同一层按指标降序排序后截断，不引入窗口函数与子查询。

    并列用排名主体的编号升序打破，与每月版同一口径，保证同样输入只有一份输出。
    排序列只引用本层输出别名（不限定到表）：``ORDER BY t1.loan_balance`` 里的
    ``loan_balance`` 不是物理列，会被 L4 的名字目录判成未知列。
    """
    outputs = [projection.alias_or_name for projection in aggregate.expressions]
    lowered = [name.lower() for name in outputs]
    if len(set(lowered)) != len(lowered) or metric_alias.lower() not in lowered:
        raise CompileError("type_check", TOPN_OUTPUT_COLLISION, "Top N 输出列重名或缺少排名指标列。")
    order = [exp.Ordered(this=exp.column(metric_alias), desc=True, nulls_first=False)]
    order.extend(exp.Ordered(this=column.copy(), desc=False, nulls_first=True) for column in group_columns)
    return aggregate.order_by(*order).limit(exp.Literal.number(limit))


def wrap_monthly_topn(
    aggregate: exp.Select,
    *,
    snapshot_column: str,
    group_columns: list[exp.Expression],
    metric_alias: str,
    limit: int,
) -> exp.Select:
    """包装已构造的聚合查询；按月份排名，按主体编号打破并列。"""
    outputs = [projection.alias_or_name for projection in aggregate.expressions]
    lowered = [name.lower() for name in outputs]
    if len(set(lowered)) != len(lowered) or "rn" in lowered:
        raise CompileError("type_check", TOPN_OUTPUT_COLLISION, "Top N 输出列重名或使用了保留排名列 rn。")
    # 保持聚合、排名、筛选的职责独立。
    columns = [exp.column(name, table="monthly") for name in outputs]
    ranked = exp.Select(expressions=columns).from_(aggregate.subquery("monthly"))
    rank_order = [exp.Ordered(this=exp.column(metric_alias, table="monthly"), desc=True, nulls_first=False)]
    rank_order.extend(
        exp.Ordered(this=exp.column(column.name, table="monthly"), desc=False, nulls_first=True)
        for column in group_columns
    )
    ranked = ranked.select(
        exp.alias_(
            exp.Window(
                this=exp.RowNumber(),
                partition_by=[exp.column(snapshot_column, table="monthly")],
                order=exp.Order(expressions=rank_order),
                over="OVER",
            ),
            "rn",
        )
    )
    return (
        exp.Select(expressions=[exp.column(name, table="ranked") for name in outputs])
        .from_(ranked.subquery("ranked"))
        .where(exp.LTE(this=exp.column("rn", table="ranked"), expression=exp.Literal.number(limit)))
        .order_by(exp.column(snapshot_column, table="ranked"), exp.column("rn", table="ranked"))
    )
