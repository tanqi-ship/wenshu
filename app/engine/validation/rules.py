"""业务规则校验器。

这里放的是**原本写在 5,500 字 prompt 里的规则**。

为什么搬进代码：

* 写在 prompt 里的规则，模型会"多数时候遵守"——但没有任何机制保证，
  也没有任何机制告诉你违反了哪一条。
* 写在代码里的规则，**不可能被违反**，而且每次命中都会留下一个稳定的
  problem code，可以直接拿去做失败归因。

规则编号对应《信贷问数业务规则汇编》的 C-xx，便于业务方复核。

    R-NAME-001  名称字段禁止出现在 GROUP BY             （C-11）
    R-PCT-001   百分比指标的表达式禁止乘 100             （C-07）
    R-COMP-001  多时点对比禁止用子查询查另一时点          （C-05）
    R-TOPN-001  Top N 必须在 SQL 层生效：每月靠分区窗口，全局靠排序截断（C-12）
    R-TBL-001   ETL 明细分支最多 2 张表                  （C-04）
    R-JOIN-001  报表 / UNION 分支禁止 JOIN               （C-06）
    R-JOIN-002  明细分支的 JOIN 必须是物理表 + 单列等值 ON  （C-14）
    R-TIME-002  按月/季/年分组必须截断时间列后分组        （C-13）
    R-RATIO-001 占比整体分母与分层过滤（实现在 ratio.py）
    R-ORG-001   机构原值等值匹配（实现在 org.py / org_sources.py）
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlglot import exp

from app.engine.semantic.models import Intent
from app.engine.validation.policy import ValidationPolicy
from app.engine.validation.problems import Problem

_RANK_FUNCTIONS = frozenset({"row_number", "rank", "dense_rank", "ntile", "percent_rank", "cume_dist"})
_PERIOD_GRAINS = frozenset({"month", "quarter", "year"})


# ---------------------------------------------------------------------------
# R-NAME-001
# ---------------------------------------------------------------------------


def name_field_in_group_by(
    statement: exp.Expression,
    policy: ValidationPolicy,
) -> list[Problem]:
    """名称字段禁止出现在 GROUP BY。

    原因：名称字段在不同机构/不同产品下可能重名，按名称分组会把同一实体
    拆成多行。做法是：GROUP BY 只用稳定的编号/编码字段，需要展示名称时用
    ``MAX(name_field)``。
    """
    suffixes = tuple(suffix.lower() for suffix in policy.name_field_suffixes)
    if not suffixes:
        return []

    problems: list[Problem] = []
    for group in statement.find_all(exp.Group):
        for projection in group.expressions:
            node = projection.this if isinstance(projection, exp.Alias) else projection
            if not isinstance(node, exp.Column):
                continue
            column = node.name
            if column and column.lower().endswith(suffixes):
                problems.append(
                    Problem(
                        code="NAME_FIELD_IN_GROUP_BY",
                        rule="C-11",
                        message=(
                            f"GROUP BY 里出现了名称字段 {column}。"
                            "请按稳定的编号/编码字段分组；需要展示名称时用 MAX(名称字段)。"
                        ),
                    )
                )
    return problems


# ---------------------------------------------------------------------------
# R-PCT-001
# ---------------------------------------------------------------------------


def percentage_metric_scaled(
    statement: exp.Expression,
    percentage_aliases: Iterable[str],
) -> list[Problem]:
    """百分比指标的表达式不得乘 100。

    约定：单位是 ``%`` 的指标返回 0~1 的小数，百分号由展示层加。
    数据库里存 0.0234、展示成 2.34% —— 一旦在 SQL 里乘了 100，
    下游任何一次再次换算都会错 100 倍，而且数字看起来"还挺像对的"。
    """
    aliases = {alias.lower() for alias in percentage_aliases if alias}
    problems: list[Problem] = []

    if aliases:
        for select in statement.find_all(exp.Select):
            for projection in select.expressions:
                alias = (projection.alias_or_name or "").lower()
                if alias in aliases and _multiplies_by(projection, 100.0):
                    problems.append(
                        Problem(
                            code="PERCENTAGE_METRIC_SCALED",
                            rule="C-07",
                            message=(
                                f"百分比指标 {projection.alias_or_name} 的表达式里出现了 * 100。"
                                "请只写 分子 / NULLIF(分母, 0)，百分号由展示层处理。"
                            ),
                        )
                    )

    # 别名没覆盖到时的兜底：乘 100 且另一侧是聚合除法 —— 大概率是百分比换算。
    # 只报 warning，因为它也可能是合法的"数量级换算"。
    for mul in statement.find_all(exp.Mul):
        if not _multiplies_by(mul, 100.0):
            continue
        other = mul.expression if _is_number(mul.this, 100.0) else mul.this
        if _contains_div_of_aggregates(other):
            alias = mul.parent.alias_or_name if mul.parent is not None else ""
            if alias and alias.lower() in aliases:
                continue  # 已经作为 error 报过了
            problems.append(
                Problem(
                    code="PERCENTAGE_SCALE_SUSPECT",
                    rule="C-07",
                    severity="warning",
                    message=("表达式里出现了「聚合除法 * 100」，如果这是百分比指标，请去掉 * 100。"),
                )
            )

    return _dedupe(problems)


# ---------------------------------------------------------------------------
# R-COMP-001
# ---------------------------------------------------------------------------


def comparison_uses_subquery(
    statement: exp.Expression,
    policy: ValidationPolicy,
    intent: Intent | None = None,
) -> list[Problem]:
    """多时点对比必须一条 SELECT 一次筛出，禁止用子查询去查另一个时点。

    正确形状::

        WHERE t.etl_dt IN (DATE '2025-12-31', DATE '2024-12-31')
        ... SUM(CASE WHEN t.etl_dt = DATE '2025-12-31' THEN amt ELSE 0 END) AS cur
            SUM(CASE WHEN t.etl_dt = DATE '2024-12-31' THEN amt ELSE 0 END) AS base

    典型错误形状：外层 ``etl_dt = 当期``，再用标量子查询 ``etl_dt = 基准期``。
    这种写法在数据有缺失时静默返回 NULL 或 0，数字看上去居然还有模有样。

    事件时间的 delta（两个单日或两个区间）用区间条件而不是等值条件筛选，
    外层没有等值时点可认；因此改为按意图判定：只要是事件时间 delta，
    任何按时间列筛选的子查询都算违规。快照语义的判定保持不变。
    """
    column = policy.time_column
    if not column:
        return []

    outer = statement if isinstance(statement, exp.Select) else statement.find(exp.Select)
    if outer is None:
        return []

    event_delta = (
        intent is not None and intent.comparison == "delta" and policy.time_semantics == "event_timestamp"
    )
    if not event_delta and not _filters_snapshot(outer, column):
        return []

    offenders: list[str] = []
    for subquery in statement.find_all(exp.Subquery):
        inner = subquery.find(exp.Select)
        if inner is None or inner is outer:
            continue
        if _filters_time(inner, column) if event_delta else _filters_snapshot(inner, column):
            offenders.append(subquery.sql(dialect=None)[:120])

    if not offenders:
        return []

    return [
        Problem(
            code="COMPARISON_USES_SUBQUERY",
            rule="C-05",
            message=(
                f"多时点对比不允许用子查询去查另一个 {column}。"
                f"请改为同一 SELECT 内 WHERE {column} IN (...) + "
                "SUM(CASE WHEN ... THEN ... ELSE 0 END) 分列聚合。"
            ),
        )
    ]


# ---------------------------------------------------------------------------
# R-TIME-002
# ---------------------------------------------------------------------------


def period_grouping_invalid(
    statement: exp.Expression,
    intent: Intent | None,
    policy: ValidationPolicy,
) -> list[Problem]:
    """按月/季/年分组必须在 SQL 层把时间列截断到该期间后再分组。

    典型错误形状：直接 ``GROUP BY t.invoice_date``。每个时间戳各占一行，
    行数看着像明细、每行数字也都对，但"每月销售额"变成了"每张发票销售额"。
    只在事件时间、按期间分组的意图上生效；快照语义没有这种形状。
    """
    time = intent.time_range if intent is not None else None
    if time is None or time.grain not in _PERIOD_GRAINS:
        return []
    if policy.time_semantics != "event_timestamp":
        return []

    outer = statement if isinstance(statement, exp.Select) else statement.find(exp.Select)
    if outer is None:
        return []

    column = policy.time_column.lower()
    unit = time.grain.lower()
    problems: list[Problem] = []
    group = outer.args.get("group")
    if group is None:
        return [
            Problem(
                code="PERIOD_GROUP_MISSING",
                rule="C-13",
                message=(
                    f"问题要求按{unit}分组，但 SQL 没有 GROUP BY。"
                    f"请按 DATE_TRUNC('{unit}', {policy.time_column}) 分组并投影该期间列。"
                ),
            )
        ]

    matched = False
    for projection in group.expressions:
        node = projection.this if isinstance(projection, exp.Alias) else projection
        if _is_period_trunc(node, column, unit):
            matched = True
            continue
        if isinstance(node, exp.Column) and node.name.lower() == column:
            problems.append(
                Problem(
                    code="PERIOD_GROUP_RAW_TIME_COLUMN",
                    rule="C-13",
                    message=(
                        f"GROUP BY 里出现了原始时间列 {node.name}，每个时间戳会各占一行。"
                        f"请改为 DATE_TRUNC('{unit}', {policy.time_column})。"
                    ),
                )
            )
    if not matched:
        problems.append(
            Problem(
                code="PERIOD_GROUP_MISSING_TRUNC",
                rule="C-13",
                message=(f"问题要求按{unit}分组，但 GROUP BY 里没有按 {unit} 截断的 {policy.time_column}。"),
            )
        )
    elif not any(
        _is_period_trunc(projection.this if isinstance(projection, exp.Alias) else projection, column, unit)
        for projection in outer.expressions
    ):
        problems.append(
            Problem(
                code="PERIOD_GROUP_MISSING_PROJECTION",
                rule="C-13",
                message=f"SQL 按{unit}分组但没有把期间列投影出来，结果里看不出每行属于哪个期间。",
            )
        )
    return problems


def _is_period_trunc(node: exp.Expression | None, column: str, unit: str) -> bool:
    """节点是否是 ``[CAST(] DATE_TRUNC('<unit>', <column>) [AS DATE)]``。"""
    while isinstance(node, (exp.Cast, exp.Paren)):
        node = node.this
    if not isinstance(node, (exp.TimestampTrunc, exp.DateTrunc)):
        return False
    raw_unit = node.args.get("unit")
    unit_text = raw_unit.name if isinstance(raw_unit, exp.Var) else getattr(raw_unit, "this", None)
    if not isinstance(unit_text, str) or unit_text.lower() != unit:
        return False
    return any(
        isinstance(item, exp.Column) and item.name.lower() == column
        for item in node.this.find_all(exp.Column)
    )


# ---------------------------------------------------------------------------
# R-TOPN-001
# ---------------------------------------------------------------------------


def monthly_topn_without_window(
    statement: exp.Expression,
    intent: Intent | None,
) -> list[Problem]:
    """ "每月 Top N" 必须在 SQL 层用窗口函数实现。

    仅靠外层 ``ORDER BY ... LIMIT N`` 只能得到全局前 N，不是每月前 N。
    这类错误特别隐蔽：行数看起来是对的（都是 N 行），只是分组语义全错。
    """
    if intent is None or not intent.needs_monthly_topn:
        return []
    if _has_rank_window(statement):
        return []
    return [
        Problem(
            code="TOPN_MISSING_WINDOW",
            rule="C-12",
            message=(
                f"问题是每月 Top {intent.top_n}，但 SQL 里没有窗口排名函数。"
                "请先按「主体 + 月份」聚合，再用 ROW_NUMBER/RANK/DENSE_RANK "
                "按月份 PARTITION BY、按指标降序排名，最后在外层筛排名 <= N。"
            ),
        )
    ]


def global_topn_not_truncated(
    statement: exp.Expression,
    intent: Intent | None,
) -> list[Problem]:
    """全局 Top N 必须真的排序并截断到 N 行（与上一条共用 C-12）。

    这里的失败比「每月 Top N 忘了分区」更难发现：少一个 ``LIMIT`` 只是多返几行，
    少一个 ``ORDER BY`` 则截到哪几条由数据库决定 —— 留在结果里的每个数字本身都是对的。
    """
    if intent is None or not intent.needs_global_topn:
        return []
    outer = statement if isinstance(statement, exp.Select) else statement.find(exp.Select)
    if outer is None:
        return []

    if _limit_count(outer.args.get("limit")) != intent.top_n:
        return [
            Problem(
                code="TOPN_MISSING_LIMIT",
                rule="C-12",
                message=(
                    f"问题是全局 Top {intent.top_n}，但 SQL 没有把结果截断到 {intent.top_n} 行。"
                    "请在聚合查询上按指标降序排序后用 LIMIT N 截断，"
                    "不要返回全部主体再交给上层裁剪。"
                ),
            )
        ]
    if not _has_desc_sort(outer):
        return [
            Problem(
                code="TOPN_MISSING_ORDER",
                rule="C-12",
                message=(
                    f"全局 Top {intent.top_n} 有 LIMIT 但没有降序排序，截到哪几条由数据库决定。"
                    "请按指标降序排序，并用排名主体编号升序打破并列。"
                ),
            )
        ]
    return []


# ---------------------------------------------------------------------------
# R-TBL-001 / R-JOIN-001
# ---------------------------------------------------------------------------


def table_count_exceeded(
    statement: exp.Expression,
    intent: Intent | None,
    policy: ValidationPolicy,
) -> list[Problem]:
    from app.engine.validation.names import count_distinct_tables

    if intent is not None and intent.source_mode != "plain":
        return []
    count = count_distinct_tables(statement)
    if count <= policy.max_tables_plain:
        return []
    return [
        Problem(
            code="TOO_MANY_TABLES",
            rule="C-04",
            message=(f"明细分支最多使用 {policy.max_tables_plain} 张表，当前用了 {count} 张。"),
        )
    ]


def join_not_allowed(
    statement: exp.Expression,
    intent: Intent | None,
    policy: ValidationPolicy,
) -> list[Problem]:
    from app.engine.validation.names import uses_join

    if intent is None or intent.source_mode not in policy.forbid_join_modes:
        return []
    if not uses_join(statement):
        return []
    return [
        Problem(
            code="JOIN_NOT_ALLOWED",
            rule="C-06",
            message=(f"{intent.source_mode} 分支不允许 JOIN。多张报表请分别查询后用 UNION ALL 合并。"),
        )
    ]


# ---------------------------------------------------------------------------
# R-JOIN-002
# ---------------------------------------------------------------------------


def join_chain_invalid(
    statement: exp.Expression,
    intent: Intent | None,
    policy: ValidationPolicy,
) -> list[Problem]:
    """明细分支的每个 JOIN 必须是"物理表 + 单列等值 ON"。

    多跳关联把"关联写错"的风险从一对表放大到整条链。L4 只看 SQL 文本，
    没有语义关系，**判断不了基数是否安全**（那由 L3 与发布门禁负责），
    但结构上的越界形状可以独立抓住：没有 ON 的笛卡尔积、ON 不是单列等值、
    JOIN 到子查询、同一张物理表出现两次（自关联）。
    """
    if intent is not None and intent.source_mode != "plain":
        return []
    problems: list[Problem] = []
    for select in statement.find_all(exp.Select):
        problems.extend(_select_join_problems(select))
    return _dedupe(problems)


def _select_join_problems(select: exp.Select) -> list[Problem]:
    joins = select.args.get("joins") or []
    if not joins:
        return []
    problems: list[Problem] = []
    seen = set(_direct_table_names(select.args.get("from_")))
    for join in joins:
        node = join.this
        while isinstance(node, exp.Alias):
            node = node.this
        if not isinstance(node, exp.Table):
            problems.append(
                Problem(
                    code="JOIN_DERIVED_TABLE",
                    rule="C-14",
                    message="JOIN 的右端必须是物理表，不允许关联子查询或 CTE。",
                )
            )
            continue
        name = node.name.lower()
        if name in seen:
            problems.append(
                Problem(
                    code="JOIN_SELF_REFERENCE",
                    rule="C-14",
                    message=f"同一张物理表 {node.name} 在同一层出现两次，本轮不支持自关联。",
                )
            )
        seen.add(name)
        if join.args.get("using"):
            problems.append(
                Problem(
                    code="JOIN_CONDITION_NOT_EQUALITY",
                    rule="C-14",
                    message="JOIN 条件必须是显式的单列等值 ON，不使用 USING。",
                )
            )
            continue
        on = join.args.get("on")
        if on is None:
            problems.append(
                Problem(
                    code="JOIN_WITHOUT_CONDITION",
                    rule="C-14",
                    message="JOIN 没有 ON 条件，会产生笛卡尔积。",
                )
            )
            continue
        if not _is_single_column_equality(on):
            problems.append(
                Problem(
                    code="JOIN_CONDITION_NOT_EQUALITY",
                    rule="C-14",
                    message="JOIN 的 ON 必须是两个列之间的单列等值条件。",
                )
            )
    return problems


def _direct_table_names(node: exp.Expression | None) -> list[str]:
    """本层 FROM 直接引用的物理表名（不 descend 到子查询）。"""
    target = node
    while isinstance(target, (exp.From, exp.Alias)):
        target = target.this
    if isinstance(target, exp.Table) and target.name:
        return [target.name.lower()]
    return []


def _is_single_column_equality(node: exp.Expression | None) -> bool:
    while isinstance(node, exp.Paren):
        node = node.this
    if not isinstance(node, exp.EQ):
        return False
    return all(isinstance(side, exp.Column) for side in (node.this, node.expression))


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _nearest_select(node: exp.Expression | None) -> exp.Select | None:
    current = node.parent if node is not None else None
    while current is not None:
        if isinstance(current, exp.Select):
            return current
        current = current.parent
    return None


def _filters_snapshot(select: exp.Select, column: str) -> bool:
    """该 SELECT 是否用等值条件限定了快照列（且不是在内层子查询里）。"""
    where = select.args.get("where")
    if where is None:
        return False
    target = column.lower()
    for equality in where.find_all(exp.EQ):
        if _nearest_select(equality) is not select:
            continue
        if _references_column(equality.this, target) or _references_column(equality.expression, target):
            return True
    return False


def _filters_time(select: exp.Select, column: str) -> bool:
    """该 SELECT 是否在自己的 WHERE 里按时间列筛选（等值、IN 或区间比较）。"""
    where = select.args.get("where")
    if where is None:
        return False
    target = column.lower()
    for comparison in where.find_all(exp.EQ, exp.In, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between):
        if _nearest_select(comparison) is not select:
            continue
        if any(_references_column(side, target) for side in (comparison.this, comparison.expression)):
            return True
    return False


def _references_column(node: exp.Expression | None, target: str) -> bool:
    if node is None:
        return False
    return any(column.name and column.name.lower() == target for column in node.find_all(exp.Column))


def _is_number(node: exp.Expression | None, value: float) -> bool:
    if not isinstance(node, exp.Literal) or not node.is_number:
        return False
    try:
        return abs(float(node.this) - value) < 1e-9
    except (TypeError, ValueError):
        return False


def _multiplies_by(node: exp.Expression, value: float) -> bool:
    for mul in node.find_all(exp.Mul):
        if _is_number(mul.this, value) or _is_number(mul.expression, value):
            return True
    return False


def _contains_div_of_aggregates(node: exp.Expression | None) -> bool:
    if node is None:
        return False
    for division in node.find_all(exp.Div):
        sides = [division.this, division.expression]
        if any(
            isinstance(item, exp.AggFunc) or any(True for _ in item.find_all(exp.AggFunc))
            for item in sides
            if item is not None
        ):
            return True
    return False


def _has_desc_sort(select: exp.Select) -> bool:
    """最外层 ORDER BY 里是否有降序项（Top N 的「取最大 N 个」依赖它）。"""
    order = select.args.get("order")
    if order is None:
        return False
    return any(bool(item.args.get("desc")) for item in order.expressions)


def _limit_count(limit: exp.Expression | None) -> int | None:
    """取 LIMIT 的常量值；非数字或非字面量一律当不可确定，不当成匹配。"""
    if not isinstance(limit, exp.Limit):
        return None
    node = limit.expression
    if not isinstance(node, exp.Literal) or not node.is_number:
        return None
    try:
        return int(node.this)
    except (TypeError, ValueError):
        return None


def _has_rank_window(statement: exp.Expression) -> bool:
    for window in statement.find_all(exp.Window):
        inner = window.this
        name = ""
        if isinstance(inner, exp.Anonymous):
            name = str(inner.this or "").strip().lower()
        elif inner is not None:
            try:
                name = (inner.sql_name() or "").strip().lower()
            except (AttributeError, ValueError):
                name = ""
        if name in _RANK_FUNCTIONS:
            return True
    return False


def _dedupe(problems: list[Problem]) -> list[Problem]:
    seen: set[tuple[str, str]] = set()
    unique: list[Problem] = []
    for problem in problems:
        key = (problem.code, problem.message)
        if key in seen:
            continue
        seen.add(key)
        unique.append(problem)
    return unique
