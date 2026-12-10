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
**已实现（M2.4）**：显式报表来源、整月分区与逐分支权限检查、UNION ALL。
**已实现（M2.5）**：单表月末单维度占比；上下文/权限先过滤、整体窗口后筛展示。
**已实现（M2.6）**：严格机构登记与 eq/in 过滤，未规范 org 明确拒绝。
**已实现（M5.5）**：单时点全局 Top N —— 同层按指标降序、编号列打破并列，再 LIMIT 截断。
**未实现**：同比 / 环比 / 比率、多时点全局 Top N、多跳关联、
维度白名单类型检查。
"""

from __future__ import annotations

from sqlglot import exp

from app.engine.compiler.comparison import build_metric_projections, resolve_comparison_points
from app.engine.compiler.conditions import build_business_conditions, build_policy_conditions
from app.engine.compiler.errors import (
    AST_INVALID,
    JOIN_OUTPUT_COLLISION,
    ORG_CONTEXT_UNRESOLVED,
    TIME_UNSUPPORTED,
    UNKNOWN_METRIC,
    CompileError,
    CompileStage,
)
from app.engine.compiler.metrics import bind_join_metric
from app.engine.compiler.permissions import check_column_scope
from app.engine.compiler.reports import compile_report
from app.engine.compiler.share import compile_share
from app.engine.compiler.sources import SourcePlan, dimension_level, resolve_sources
from app.engine.compiler.time import (
    build_event_timestamp_points_condition,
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
    if policy.time_semantics == "event_timestamp":
        _check_event_timestamp_shape(intent)
    if intent.share is not None:
        return compile_share(
            intent, metric, catalog, scope=scope, policy=policy, alias=alias, dialect=dialect
        )
    if intent.org:
        raise CompileError("intent", ORG_CONTEXT_UNRESOLVED, "机构上下文必须先规范到 filters，不能忽略 org。")
    if intent.source_mode in {"report", "union"}:
        return compile_report(intent, metric, catalog, scope=scope, alias=alias, dialect=dialect)
    sources = resolve_sources(intent, metric, catalog, scope=scope, alias=alias)
    table = sources.primary

    # ② check —— Top N 有两种形状，先定归属再造节点：
    #    每月序列逐月分区排名，单时点全局排序截断；两者都是 Top N，但不能互相代替。
    #    Top N 的时点用于分组或单点筛选；只有对比时点才用于分段聚合。
    topn_shape = resolve_topn_shape(intent)
    monthly_points = resolve_monthly_topn(intent) if topn_shape == "monthly" else None
    global_point = resolve_global_topn(intent) if topn_shape == "global" else None
    points = (
        () if monthly_points is not None or global_point is not None else resolve_comparison_points(intent)
    )

    # ③ build —— 造节点
    if monthly_points is not None:
        time_condition = (
            build_point_condition(
                exp.column(policy.time_column, table=alias), monthly_points, dialect=dialect
            )
            if monthly_points
            else exp.EQ(this=exp.Literal.number(1), expression=exp.Literal.number(0))
        )
    else:
        if policy.time_semantics == "event_timestamp" and intent.comparison == "delta":
            time_condition = build_event_timestamp_points_condition(
                exp.column(policy.time_column, table=alias), points, dialect=dialect
            )
        else:
            time_condition = build_time_condition(
                intent.time_range,
                alias=alias,
                policy=policy,
                dialect=dialect,
            )
    conditions: list[exp.Expression] = [time_condition]
    conditions.extend(build_business_conditions(intent, catalog, alias=alias, sources=sources))
    conditions.extend(build_policy_conditions(scope, alias=alias, sources=sources))

    metric_projections = build_metric_projections(
        metric,
        points=points,
        comparison=intent.comparison,
        alias=alias,
        snapshot_column=policy.time_column,
        dialect=dialect,
        time_semantics=policy.time_semantics,
    )

    if sources.joined:
        metric_projections = [
            bind_join_metric(p, primary=table, secondary=sources.tables[1], alias=alias)
            for p in metric_projections
        ]
    dimension_items = _dimension_items(intent, catalog, sources=sources)

    # ④ assemble —— 填 4 个空
    projections: list[exp.Expression] = []
    group_columns: list[exp.Expression] = []
    for group_column, display_projection in dimension_items:
        projections.append(exp.alias_(group_column, group_column.name))
        if display_projection is not None:
            projections.append(display_projection)
        group_columns.append(group_column)
    if monthly_points is not None:
        snapshot = exp.column(policy.time_column, table=alias)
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
    join = sources.join_expression()
    if join is not None:
        select.set("joins", [join])
        names = [projection.alias_or_name.casefold() for projection in projections]
        if len(set(names)) != len(names):
            raise CompileError("type_check", JOIN_OUTPUT_COLLISION, "双表查询存在重名输出列，不能静默覆盖。")
    if group_columns:
        select = select.group_by(*group_columns)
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


def _check_event_timestamp_shape(intent: Intent) -> None:
    """事件时间首批只允许普通明细 + 明确日期区间。

    这里在造任何节点之前就拒绝：month_end、delta、Top N、占比和报表要的是
    完全不同的 SQL 形状，不能先套银行快照规则再指望执行器报错。
    """
    if intent.share is not None:
        raise CompileError("intent", TIME_UNSUPPORTED, "事件时间首批不支持占比。")
    if intent.source_mode in {"report", "union"}:
        raise CompileError("intent", TIME_UNSUPPORTED, "事件时间首批不支持报表或 UNION 来源。")
    if intent.comparison is not None:
        if intent.comparison != "delta":
            raise CompileError("intent", TIME_UNSUPPORTED, "事件时间首批只支持 delta，不支持其他比较方式。")
        time = intent.time_range
        if time is None or time.grain != "day" or len(time.points) != 2:
            raise CompileError(
                "intent",
                TIME_UNSUPPORTED,
                "事件时间 delta 只支持两个明确的单日时点（当前、基准）。",
            )
    if intent.top_n is not None:
        raise CompileError("intent", TIME_UNSUPPORTED, "事件时间首批不支持 Top N。")
    if intent.time_range is not None and intent.time_range.grain != "range" and intent.comparison != "delta":
        raise CompileError("intent", TIME_UNSUPPORTED, "事件时间首批只支持明确日期区间（range）。")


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
