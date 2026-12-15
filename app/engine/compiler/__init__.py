"""编译层。

核心思想：**把"写 SQL"从模型手里拿走。**

    Intent + 语义层 + Scope
        -> sqlglot AST
        -> 方言 SQL

全程零模型调用。好处不只是省 token：

* **可单测**：给定 Intent，断言生成的 AST 结构，不需要跑模型
* **口径一致**：同一个指标永远展开成同一个表达式，不会这次乘 100 下次不乘
* **时间口径集中**："近半年"只有一个定义，不在 5,500 字 prompt 里各说一遍
* **错误提前**：编译不出唯一 AST 时说明意图有歧义，此时应该澄清，
  而不是让模型写一条看起来能跑的 SQL
* **失败不可重试**：纯函数，同样输入永远同样输出（ADR-0005）

实现分五步（详见 ``docs/ARCHITECTURE.md`` 第四节）：

    ① resolve     符号表查找
    ② check       类型检查（M2：MetricDef.allowed_dimensions）
    ③ build       指标公式 / 时间形态 / 维度投影 / 行级策略
    ④ assemble    填 4 个空：expressions / from / where / group_by
    ⑤ render      select.sql(dialect)

**已实现（M1）**：指标公式展开、时间条件（month_end / day / range）、
维度分组（GROUP BY 编号列 + ``MAX(名称列)``）、业务过滤、行级权限注入。
**已实现（M2.1）**：双时点对比 ``delta`` —— 一个 SELECT 内 ``WHERE etl_dt IN (...)``
+ 按拆分列聚合 + 差值列，禁止子查询（见 ``compiler/comparison.py``）。
**已实现（M2.2）**：每月 Top N：月末聚合 + ROW_NUMBER 排名 + 外层筛选。
**已实现（M2.3）**：受限双表 INNER/LEFT JOIN；关系、基数、字段与权限确定性绑定。
**已实现（第二批）**：显式放开后的多跳关联 —— 以主表为根的唯一生成树，路径缺失/歧义/成环/基数不安全均拒绝。
**已实现（M2.4）**：显式报表来源、整月分区与逐分支权限检查、UNION ALL。
**已实现（M2.5）**：单表月末单维度占比；上下文/权限先过滤、整体窗口后筛展示。
**已实现（M2.6）**：严格机构登记与 eq/in 过滤，未规范 org 明确拒绝。
**已实现（M5.5）**：单时点全局 Top N —— 同层按指标降序、编号列打破并列，再 LIMIT 截断。
**未实现**：同比 / 环比 / 比率、多时点全局 Top N、多跳关联、
维度白名单类型检查。
"""

from __future__ import annotations

from sqlglot import exp

from app.engine.compiler.comparison import (
    Period,
    build_event_delta_projections,
    build_metric_projections,
    resolve_comparison_points,
    resolve_event_delta,
)
from app.engine.compiler.conditions import build_business_conditions, build_policy_conditions
from app.engine.compiler.errors import (
    AST_INVALID,
    BASE_TIME_WITHOUT_COMPARISON,
    COMPARISON_UNSUPPORTED,
    JOIN_OUTPUT_COLLISION,
    ORG_CONTEXT_UNRESOLVED,
    TIME_UNSUPPORTED,
    TOPN_TIME_UNSUPPORTED,
    TOPN_UNSUPPORTED,
    UNKNOWN_METRIC,
    CompileError,
    CompileStage,
)
from app.engine.compiler.permissions import check_column_scope
from app.engine.compiler.reports import compile_report
from app.engine.compiler.share import compile_share
from app.engine.compiler.sources import SourcePlan, dimension_level, resolve_sources
from app.engine.compiler.time import (
    EVENT_SERIES_GRAINS,
    PERIOD_ALIAS,
    build_event_timestamp_period_condition,
    build_period_expression,
    build_point_condition,
    build_time_condition,
    month_end_range,
)
from app.engine.compiler.topn import (
    apply_global_topn,
    resolve_global_topn,
    resolve_monthly_topn,
    resolve_topn_shape,
    wrap_monthly_topn,
)
from app.engine.dialects import sqlglot_dialect
from app.engine.scope import Scope
from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.models import Intent, MetricDef
from app.engine.validation.policy import ValidationPolicy

__all__ = [
    "CompileError",
    "CompileStage",
    "compile_intent",
    "compile_sql",
    "month_end_range",
]


def compile_intent(
    intent: Intent,
    catalog: SemanticCatalog,
    *,
    scope: Scope | None = None,
    policy: ValidationPolicy | None = None,
    dialect: str = "sqlite",
    alias: str = "t1",
) -> exp.Query:
    """把一个 ``Intent`` 编译成 ``SELECT`` 或 ``UNION ALL`` 语法树。

    抛 :class:`CompileError`，``stage`` 说明该由谁修（见 ``errors.py``）。
    """
    policy = policy or ValidationPolicy()
    # 外部配置用 postgresql，sqlglot 用 postgres；只在这里换一次名字。
    dialect = sqlglot_dialect(dialect)

    # ① resolve —— 符号表查找
    metric = _resolve_metric(intent, catalog)
    _check_base_time(intent, policy)
    event_delta: tuple[Period, Period] | None = None
    if policy.time_semantics == "event_timestamp":
        event_delta = _check_event_timestamp_shape(intent)
    if intent.share is not None:
        return compile_share(
            intent, metric, catalog, scope=scope, policy=policy, alias=alias, dialect=dialect
        )
    if intent.org:
        raise CompileError("intent", ORG_CONTEXT_UNRESOLVED, "机构上下文必须先规范到 filters，不能忽略 org。")
    if intent.source_mode in {"report", "union"}:
        return compile_report(intent, metric, catalog, scope=scope, alias=alias, dialect=dialect)
    sources = resolve_sources(
        intent,
        metric,
        catalog,
        scope=scope,
        alias=alias,
        allow_delta_and_top_n=policy.allow_join_with_delta_and_top_n,
        allow_multi_hop=policy.allow_multi_hop_joins,
        max_tables=policy.max_tables_plain,
        time_table=policy.time_table,
    )
    table = sources.primary
    time_alias = sources.alias_for(policy.time_table or table)

    # ② check —— Top N 有两种形状，先定归属再造节点：
    #    每月序列逐月分区排名，单时点全局排序截断；两者都是 Top N，但不能互相代替。
    #    Top N 的时点用于分组或单点筛选；只有对比时点才用于分段聚合。
    topn_shape = resolve_topn_shape(intent)
    monthly_points = resolve_monthly_topn(intent) if topn_shape == "monthly" else None
    global_point = (
        resolve_global_topn(intent, time_semantics=policy.time_semantics) if topn_shape == "global" else None
    )
    points = (
        ()
        if monthly_points is not None or global_point is not None or event_delta is not None
        else resolve_comparison_points(intent)
    )

    # ③ build —— 造节点
    series_grain = (
        intent.time_range.grain
        if policy.time_semantics == "event_timestamp"
        and event_delta is None
        and intent.time_range is not None
        and intent.time_range.grain in EVENT_SERIES_GRAINS
        else None
    )
    if monthly_points is not None:
        time_condition = (
            build_point_condition(
                exp.column(policy.time_column, table=time_alias), monthly_points, dialect=dialect
            )
            if monthly_points
            else exp.EQ(this=exp.Literal.number(1), expression=exp.Literal.number(0))
        )
    elif event_delta is not None:
        # 两个期间一次筛出：WHERE 用 OR 连接，投影里各期间一个 CASE WHEN。
        column = exp.column(policy.time_column, table=time_alias)
        time_condition = exp.Or(
            this=build_event_timestamp_period_condition(
                column.copy(), event_delta[0].start, event_delta[0].end, dialect=dialect
            ),
            expression=build_event_timestamp_period_condition(
                column, event_delta[1].start, event_delta[1].end, dialect=dialect
            ),
        )
    else:
        time_condition = build_time_condition(
            intent.time_range,
            alias=time_alias,
            policy=policy,
            dialect=dialect,
        )
    conditions: list[exp.Expression] = [time_condition]
    conditions.extend(build_business_conditions(intent, catalog, alias=alias, sources=sources))
    conditions.extend(build_policy_conditions(scope, alias=alias, sources=sources))

    if event_delta is not None:
        metric_projections = build_event_delta_projections(
            metric,
            periods=event_delta,
            alias=alias,
            snapshot_column=policy.time_column,
            dialect=dialect,
            time_alias=time_alias,
            sources=sources,
        )
    else:
        metric_projections = build_metric_projections(
            metric,
            points=points,
            comparison=intent.comparison,
            alias=alias,
            snapshot_column=policy.time_column,
            dialect=dialect,
            time_semantics=policy.time_semantics,
            time_alias=time_alias,
            sources=sources,
        )

    dimension_items = _dimension_items(intent, catalog, sources=sources)

    # ④ assemble —— 填 4 个空
    projections: list[exp.Expression] = []
    group_columns: list[exp.Expression] = []
    period_expression: exp.Expression | None = None
    if series_grain is not None:
        # 期间列进投影和 GROUP BY；ORDER BY 重复同一表达式，不引用本层别名。
        period_expression = build_period_expression(
            exp.column(policy.time_column, table=time_alias), series_grain
        )
        projections.append(exp.alias_(period_expression.copy(), PERIOD_ALIAS))
        group_columns.append(period_expression.copy())
    for group_column, display_projection in dimension_items:
        projections.append(exp.alias_(group_column, group_column.name))
        if display_projection is not None:
            projections.append(display_projection)
        group_columns.append(group_column)
    if monthly_points is not None:
        snapshot = exp.column(policy.time_column, table=time_alias)
        projections.insert(0, exp.alias_(snapshot.copy(), policy.time_column))
        group_columns.insert(0, snapshot)
    projections.extend(metric_projections)

    select = exp.Select(
        expressions=projections,
        **{
            # ★ arg key 是 ``from_``（带下划线）。写 ``from`` 不会报错，
            #   sqlglot 会静默忽略未知 key，最后渲染出一条没有 FROM 的 SQL。
            #   M1 在这里踩过一次，所以下面加了结构自检。
            "from_": exp.From(this=exp.alias_(exp.to_table(table), alias)),
            "where": exp.Where(this=_combine(conditions)),
        },
    )
    joins = sources.join_expressions()
    if joins:
        select.set("joins", joins)
        names = [projection.alias_or_name.casefold() for projection in projections]
        if len(set(names)) != len(names):
            raise CompileError("type_check", JOIN_OUTPUT_COLLISION, "跨表查询存在重名输出列，不能静默覆盖。")
    if group_columns:
        select = select.group_by(*group_columns)
    if period_expression is not None:
        # 序列按期间升序输出；同期间内按分组列升序，输出顺序确定。
        select = select.order_by(
            period_expression.copy(),
            *(exp.Ordered(this=column.copy(), desc=False, nulls_first=True) for column in group_columns[1:]),
        )
    elif event_delta is not None and group_columns:
        # 按维度的两区间对比表按分组列升序输出，保证同一输入只有一份输出顺序。
        select = select.order_by(
            *(exp.Ordered(this=column.copy(), desc=False, nulls_first=True) for column in group_columns)
        )
    check_column_scope(select, scope, sources)

    if monthly_points is not None:
        select = wrap_monthly_topn(
            select,
            snapshot_column=policy.time_column,
            group_columns=group_columns[1:],
            metric_alias=metric.code,
            limit=intent.top_n,
        )
    elif global_point is not None:
        select = apply_global_topn(
            select,
            metric_alias=metric.code,
            group_columns=group_columns,
            limit=intent.top_n,
        )

    # ⑤ render 之前最后一道自检：结构必须完整且能渲染。
    # 这道检查是有来历的：FROM 曾因 arg key 写错而静默丢失，
    # 而 L4 的规则校验抓不到它（`SELECT 1` 也是合法 SQL）。
    if not select.args.get("from_"):
        raise CompileError("internal", AST_INVALID, "编译产物缺少 FROM 子句。")
    try:
        select.sql(dialect=dialect)
    except Exception as exc:  # sqlglot 的异常类型随版本变动
        raise CompileError("internal", AST_INVALID, f"编译产物无法渲染：{exc}") from exc
    return select


def compile_sql(
    intent: Intent,
    catalog: SemanticCatalog,
    *,
    scope: Scope | None = None,
    policy: ValidationPolicy | None = None,
    dialect: str = "sqlite",
    pretty: bool = True,
) -> str:
    """``compile_intent`` + 渲染成 SQL 文本。"""
    statement = compile_intent(
        intent,
        catalog,
        scope=scope,
        policy=policy,
        dialect=dialect,
    )
    return statement.sql(dialect=sqlglot_dialect(dialect), pretty=pretty)


# ---------------------------------------------------------------------------
# 内部步骤
# ---------------------------------------------------------------------------


def _resolve_metric(intent: Intent, catalog: SemanticCatalog) -> MetricDef:
    if not intent.metric:
        raise CompileError("intent", UNKNOWN_METRIC, "问题没有识别出要查的指标。")
    metric = catalog.metric(intent.metric)
    if metric is None:
        raise CompileError(
            "symbol_table",
            UNKNOWN_METRIC,
            f"语义层里没有指标「{intent.metric}」，无法确认口径。",
        )
    return metric


def _check_base_time(intent: Intent, policy: ValidationPolicy) -> None:
    """基准区间（``base_time``）只用于事件时间的 delta；其余组合明确拒绝。"""
    if intent.base_time_range is None:
        return
    if intent.comparison is None:
        raise CompileError(
            "intent",
            BASE_TIME_WITHOUT_COMPARISON,
            "给了基准区间（base_time）却没说怎么比（comparison 为空）。请明确是差值（delta）还是别的比较方式。",
        )
    if intent.comparison != "delta" or policy.time_semantics != "event_timestamp":
        raise CompileError(
            "intent",
            COMPARISON_UNSUPPORTED,
            "基准区间（base_time）只用于事件时间的两个区间 delta 对比。",
        )


def _check_event_timestamp_shape(intent: Intent) -> tuple[Period, Period] | None:
    """事件时间的形状门禁：在造任何节点之前拒绝不支持的组合。

    支持：明确日期区间；按月/季/年分组；区间上的全局 Top N；两个单日或两个区间的
    delta。拒绝：占比、报表/UNION、月末快照、每月 Top N，以及它们之间的混用。
    返回已校验的 delta 期间（当前、基准）；不是 delta 时返回 None。
    """
    if intent.share is not None:
        raise CompileError("intent", TIME_UNSUPPORTED, "事件时间暂不支持占比。")
    if intent.source_mode in {"report", "union"}:
        raise CompileError("intent", TIME_UNSUPPORTED, "事件时间暂不支持报表或 UNION 来源。")
    time = intent.time_range
    if time is not None and time.grain in EVENT_SERIES_GRAINS and time.points:
        raise CompileError(
            "intent", TIME_UNSUPPORTED, f"按{time.grain}分组必须给出完整起止区间，不接受时点列表。"
        )
    if intent.comparison is not None:
        if intent.comparison != "delta":
            raise CompileError("intent", TIME_UNSUPPORTED, "事件时间只支持 delta，不支持其他比较方式。")
        if intent.top_n is not None or intent.top_n_grain is not None:
            raise CompileError("intent", TOPN_UNSUPPORTED, "事件时间 delta 不与排名混用。")
        if time is not None and time.grain in EVENT_SERIES_GRAINS:
            raise CompileError("intent", TIME_UNSUPPORTED, "按月/季/年分组不与两个期间对比混用。")
        return resolve_event_delta(intent)
    if intent.top_n is not None:
        if intent.top_n_grain is not None:
            raise CompileError("intent", TOPN_TIME_UNSUPPORTED, "事件时间暂不支持每月 Top N。")
        if time is not None and time.grain in EVENT_SERIES_GRAINS:
            raise CompileError(
                "intent",
                TOPN_UNSUPPORTED,
                "按月/季/年分组的序列不与全局 Top N 混用；逐期排名需要每月 Top N，事件时间暂不支持。",
            )
    if time is not None and time.grain != "range" and time.grain not in EVENT_SERIES_GRAINS:
        raise CompileError("intent", TIME_UNSUPPORTED, "事件时间只支持明确日期区间或按月/季/年分组。")
    return None


def _dimension_items(
    intent: Intent,
    catalog: SemanticCatalog,
    *,
    sources: SourcePlan,
) -> list[tuple[exp.Column, exp.Expression | None]]:
    """维度 -> (GROUP BY 列, 名称投影或 None)。

    ★ 名称字段永远只出现在 ``MAX()`` 里，绝不进 GROUP BY（规则 R-NAME-001）。
    这不是靠 prompt 叮嘱，而是这一段代码**写不出违规的形状**。
    """
    items: list[tuple[exp.Column, exp.Expression | None]] = []
    seen: set[str] = set()

    for name in intent.dimensions:
        dimension, level = dimension_level(catalog, name)
        if dimension.code in seen:
            continue
        seen.add(dimension.code)
        alias = sources.alias_for(level.table)

        group_column = exp.column(level.group_by, table=alias)
        display_projection: exp.Expression | None = None
        if level.display and level.display.lower() != level.group_by.lower():
            display_projection = exp.alias_(
                exp.Max(this=exp.column(level.display, table=alias)),
                level.display,
            )
        items.append((group_column, display_projection))

    return items


def _combine(conditions: list[exp.Expression]) -> exp.Expression:
    """把条件列表用 AND 串成一棵树。顺序保持：时间 -> 业务 -> 权限。"""
    if not conditions:
        raise CompileError("internal", AST_INVALID, "没有生成任何过滤条件。")
    combined = conditions[0]
    for extra in conditions[1:]:
        combined = exp.And(this=combined, expression=extra)
    return combined
