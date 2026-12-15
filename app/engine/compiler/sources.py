"""确定性的来源解析与字段绑定。

两条路径，都是纯函数、不读库：

* **受限双表**（默认）：至多两张表，两表之间必须恰好一条安全关系。
* **唯一生成树多跳**（``allow_multi_hop=True``）：以指标主表为根，在关系图上为每个
  必需表求**唯一**简单路径；路径缺失、歧义、成环、基数不安全都显式拒绝，
  绝不在多条路径里"挑一条看起来安全的"。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType

from sqlglot import exp

from app.engine.compiler.errors import (
    DIMENSION_LEVEL_UNRESOLVED,
    JOIN_CARDINALITY_UNSAFE,
    JOIN_PATH_AMBIGUOUS,
    JOIN_PATH_MISSING,
    JOIN_RELATION_AMBIGUOUS,
    JOIN_RELATION_MISSING,
    JOIN_SHAPE_UNSUPPORTED,
    JOIN_TABLE_LIMIT,
    JOIN_TYPE_UNSUPPORTED,
    METRIC_GRAIN_MISMATCH,
    METRIC_OUT_OF_SCOPE,
    POLICY_JOIN_UNSUPPORTED,
    TABLE_NOT_IN_SCOPE,
    UNKNOWN_DIMENSION,
    UNKNOWN_SOURCE,
    CompileError,
)
from app.engine.scope import Scope
from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.dimension import DimensionDef, LevelDef
from app.engine.semantic.models import Intent, MetricDef, RelationDef

#: 路径搜索只需要区分 0 / 1 / 多条：收集到第二条就足以判定歧义。
_MAX_PATHS = 2


@dataclass(frozen=True, slots=True)
class SourcePlan:
    tables: tuple[str, ...]
    aliases: Mapping[str, str]
    #: 按装配顺序排列的关系；每条都已规范成"左表是已引入的表、右表是新引入的表"。
    relations: tuple[RelationDef, ...] = ()

    @property
    def primary(self) -> str:
        return self.tables[0]

    @property
    def joined(self) -> bool:
        return bool(self.relations)

    @property
    def relation(self) -> RelationDef | None:
        """两表路径的兼容访问；多跳请读 :attr:`relations`。"""
        return self.relations[0] if len(self.relations) == 1 else None

    def alias_for(self, table: str = "") -> str:
        """空来源表示主表；物理表按完整名字匹配，不剥离 schema。"""
        return self.aliases[(table or self.primary).casefold()]

    def join_expressions(self) -> list[exp.Join]:
        """按依赖顺序产出 JOIN 节点；父表一定先于子表出现。"""
        joins: list[exp.Join] = []
        for relation in self.relations:
            condition = exp.EQ(
                this=exp.column(relation.left_column, table=self.alias_for(relation.left_table)),
                expression=exp.column(relation.right_column, table=self.alias_for(relation.right_table)),
            )
            args = {"side": "LEFT"} if relation.join_type == "LEFT" else {"kind": "INNER"}
            joins.append(
                exp.Join(
                    this=exp.alias_(exp.to_table(relation.right_table), self.alias_for(relation.right_table)),
                    on=condition,
                    **args,
                )
            )
        return joins

    def join_expression(self) -> exp.Join | None:
        """两表路径的兼容访问；多跳请用 :meth:`join_expressions`。"""
        joins = self.join_expressions()
        return joins[0] if len(joins) == 1 else None


def dimension_level(catalog: SemanticCatalog, name: str) -> tuple[DimensionDef, LevelDef]:
    dimension = catalog.dimension(name)
    if dimension is None:
        raise CompileError("symbol_table", UNKNOWN_DIMENSION, f"语义层里没有维度「{name}」。")
    try:
        _, level = dimension.resolve_level()
    except KeyError as exc:
        raise CompileError("intent", DIMENSION_LEVEL_UNRESOLVED, str(exc)) from exc
    return dimension, level


def resolve_sources(
    intent: Intent,
    metric: MetricDef,
    catalog: SemanticCatalog,
    *,
    scope: Scope | None,
    alias: str,
    allow_delta_and_top_n: bool = False,
    allow_multi_hop: bool = False,
    max_tables: int = 2,
    time_table: str = "",
) -> SourcePlan:
    sources = catalog.metric_tables(metric)
    if not sources:
        raise CompileError("symbol_table", UNKNOWN_SOURCE, f"指标「{metric.name}」没有配置来源表。")
    # 有序去重。Scope 与关系声明顺序都不能改变主表。
    tables = dict.fromkeys(table.casefold() for table in sources)
    if time_table:
        tables.setdefault(time_table.casefold(), None)
    dimension_tables: set[str] = set()
    for name in (*intent.dimensions, *(f.dimension for f in intent.filters if f.value is not None)):
        _, level = dimension_level(catalog, name)
        if level.table:
            dimension_tables.add(level.table.casefold())
            tables.setdefault(level.table.casefold(), None)
    if allow_multi_hop:
        return _resolve_join_tree(
            intent,
            catalog,
            tables,
            scope=scope,
            alias=alias,
            allow_delta_and_top_n=allow_delta_and_top_n,
            max_tables=max_tables,
            metric=metric,
            dimension_tables=dimension_tables,
        )
    if len(tables) > 2:
        raise CompileError("type_check", JOIN_TABLE_LIMIT, "当前只支持至多两张表，不自动搜索关联路径。")
    names = tuple(tables)
    if scope is not None:
        for i, table in enumerate(names):
            if not scope.allows(table):
                code = METRIC_OUT_OF_SCOPE if i == 0 else TABLE_NOT_IN_SCOPE
                raise CompileError("scope", code, f"来源表 {table} 不在当前可见范围内。")
    # 行策略所在表必须进入来源计划，否则 ``build_policy_conditions`` 会跳过它。
    # 新增表只能是主表的一个安全关联表：可见、有唯一侧关联、且不突破两表上限；
    # 任一条件不满足都 fail-closed，不能把"策略没加上"当成"策略不适用"。
    policy_tables: set[str] = set()
    if scope is not None:
        for row_policy in scope.row_policies:
            policy_table = row_policy.table.strip().casefold()
            if not policy_table or policy_table in tables:
                continue
            if not scope.allows(policy_table):
                # 策略表不在本次可见范围：沿用既有契约，不加入、不过滤。
                continue
            if len(tables) >= 2:
                raise CompileError(
                    "scope",
                    POLICY_JOIN_UNSUPPORTED,
                    f"行策略表 {policy_table} 无法加入当前查询：已达两张表上限。",
                )
            tables.setdefault(policy_table, None)
            policy_tables.add(policy_table)
    names = tuple(tables)
    relation = None
    if len(names) == 2:
        _check_join_shape(intent, allow_delta_and_top_n=allow_delta_and_top_n, multi_hop=False)
        try:
            relation = _resolve_relation(catalog, *names)
        except CompileError as exc:
            if policy_tables & set(names[1:]):
                raise CompileError(
                    "scope",
                    POLICY_JOIN_UNSUPPORTED,
                    f"行策略表 {names[1]} 无法安全关联到主表：{exc.message}",
                ) from exc
            raise
    relations = () if relation is None else (relation,)
    return SourcePlan(tables=names, aliases=_allocate_aliases(names, alias), relations=relations)


def _check_join_shape(intent: Intent, *, allow_delta_and_top_n: bool, multi_hop: bool) -> None:
    """跨表与对比/排名/报表的组合边界。"""
    shape = "跨表 JOIN" if multi_hop else "双表 JOIN"
    if intent.source_mode != "plain":
        raise CompileError("intent", JOIN_SHAPE_UNSUPPORTED, f"{shape} 暂不与对比、Top N 或报表分支组合。")
    # delta / 全局 Top N 与 JOIN 的组合只在显式放开时允许（Chinook）；
    # 每月 Top N 要多一层按月分区排名，仍然拒绝。关联的多对一/右端唯一约束不变，
    # 所以分组后再排序或分段求和不会放大主表指标。
    if not allow_delta_and_top_n and (
        intent.comparison is not None or intent.top_n is not None or intent.top_n_grain is not None
    ):
        raise CompileError("intent", JOIN_SHAPE_UNSUPPORTED, f"{shape} 暂不与对比、Top N 或报表分支组合。")
    if allow_delta_and_top_n and intent.top_n_grain is not None:
        raise CompileError("intent", JOIN_SHAPE_UNSUPPORTED, f"{shape} 暂不与每月 Top N 组合。")


def _allocate_aliases(names: tuple[str, ...], alias: str) -> Mapping[str, str]:
    """按来源顺序分配 t1/t2/t3…；不与主表别名或任何物理表名冲突。"""
    occupied = {alias.casefold()}
    for name in names:
        occupied.update(part.casefold() for part in name.split("."))
    allocated = {names[0]: alias}
    index = 2
    for name in names[1:]:
        candidate = f"t{index}"
        while candidate.casefold() in occupied:
            index += 1
            candidate = f"t{index}"
        occupied.add(candidate.casefold())
        allocated[name] = candidate
        index += 1
    return MappingProxyType(allocated)


# ---------------------------------------------------------------------------
# 唯一生成树多跳
# ---------------------------------------------------------------------------


def _resolve_join_tree(
    intent: Intent,
    catalog: SemanticCatalog,
    required: dict[str, None],
    *,
    scope: Scope | None,
    alias: str,
    allow_delta_and_top_n: bool,
    max_tables: int,
    metric: MetricDef,
    dimension_tables: set[str],
) -> SourcePlan:
    """以主表为根，为每个必需表求唯一简单路径，拼成一棵生成树。"""
    primary = next(iter(required))
    targets = [table for table in required if table != primary]
    policy_tables: set[str] = set()
    if scope is not None:
        for row_policy in scope.row_policies:
            policy_table = row_policy.table.strip().casefold()
            if not policy_table or policy_table in required:
                continue
            if not scope.allows(policy_table):
                # 策略表不在本次可见范围：沿用既有契约，不加入、不过滤。
                continue
            targets.append(policy_table)
            policy_tables.add(policy_table)
    if targets:
        _check_join_shape(intent, allow_delta_and_top_n=allow_delta_and_top_n, multi_hop=True)

    adjacency = _adjacency(catalog)
    # child -> (parent, relation)。每张表只有一个父表，因此结构上写不出自关联或环。
    planned: dict[str, tuple[str, RelationDef]] = {}
    order: list[str] = [primary]
    policy_edges: set[tuple[str, str]] = set()
    dimensions_by_edge: dict[tuple[str, str], list[str]] = {}
    for target in targets:
        paths = _simple_paths(adjacency, primary, target)
        if not paths:
            _raise_for_target(
                target,
                policy_tables,
                "symbol_table",
                JOIN_PATH_MISSING,
                f"语义层里没有从 {primary} 到 {target} 的关联路径。",
            )
        if len(paths) > 1:
            _raise_for_target(
                target,
                policy_tables,
                "type_check",
                JOIN_PATH_AMBIGUOUS,
                f"从 {primary} 到 {target} 存在多条关联路径，必须先消除配置歧义。",
            )
        for parent, child, relation in paths[0]:
            if target in policy_tables:
                policy_edges.add((parent, child))
            if target in dimension_tables:
                dimensions_by_edge.setdefault((parent, child), []).append(target)
            if child not in planned:
                # 每个目标表只有唯一简单路径时，并集必然是树：
                # 同一张表若在别处已有父表，就等于给下游目标多出第二条路径，
                # 而那会在上面的歧义检查里先被拒绝。
                planned[child] = (parent, relation)
                order.append(child)

    # 权限：所有实际参与的表（含桥接表）都必须可见，缺一张就 fail-closed。
    if scope is not None:
        for index, table in enumerate(order):
            if scope.allows(table):
                continue
            if index == 0:
                raise CompileError("scope", METRIC_OUT_OF_SCOPE, f"来源表 {table} 不在当前可见范围内。")
            if table in policy_tables or any(child == table for _parent, child in policy_edges):
                raise CompileError(
                    "scope",
                    POLICY_JOIN_UNSUPPORTED,
                    f"行策略表无法安全关联：路径上的表 {table} 不在当前可见范围内。",
                )
            raise CompileError("scope", TABLE_NOT_IN_SCOPE, f"来源表 {table} 不在当前可见范围内。")

    if len(order) > max_tables:
        raise CompileError(
            "type_check",
            JOIN_TABLE_LIMIT,
            f"当前最多支持 {max_tables} 张表，本次查询需要 {len(order)} 张。",
        )

    relations: list[RelationDef] = []
    for child in order[1:]:
        parent, relation = planned[child]
        try:
            relations.append(_orient_relation(relation, parent, child))
        except CompileError as exc:
            if (parent, child) in policy_edges:
                raise CompileError(
                    "scope",
                    POLICY_JOIN_UNSUPPORTED,
                    f"行策略表无法安全关联到主表：{exc.message}",
                ) from exc
            if exc.code == JOIN_CARDINALITY_UNSAFE and any(
                _has_safe_metric_path(catalog, adjacency, target, metric, scope)
                for target in dimensions_by_edge.get((parent, child), ())
            ):
                raise CompileError(
                    "intent",
                    METRIC_GRAIN_MISMATCH,
                    f"指标「{metric.name}」与请求的维度粒度不一致。请确认是否改用明细口径。",
                ) from exc
            raise
    return SourcePlan(
        tables=tuple(order),
        aliases=_allocate_aliases(tuple(order), alias),
        relations=tuple(relations),
    )


def _has_safe_metric_path(
    catalog: SemanticCatalog,
    adjacency: Mapping[str, list[tuple[str, RelationDef]]],
    target: str,
    current_metric: MetricDef,
    scope: Scope | None,
) -> bool:
    """只有另一个指标的主表安全可达实际请求的维度时，才提示换口径。"""
    for candidate in catalog.metrics.values():
        tables = catalog.metric_tables(candidate)
        if candidate.code == current_metric.code or not tables:
            continue
        primary = tables[0].casefold()
        if scope is not None and not scope.allows(primary):
            continue
        paths = [[]] if primary == target else _simple_paths(adjacency, primary, target)
        if len(paths) != 1:
            continue
        try:
            for parent, child, relation in paths[0]:
                if scope is not None and not scope.allows(child):
                    break
                _orient_relation(relation, parent, child)
            else:
                return True
        except CompileError:
            continue
    return False


def _raise_for_target(target: str, policy_tables: set[str], stage: str, code: str, message: str) -> None:
    if target in policy_tables:
        raise CompileError(
            "scope", POLICY_JOIN_UNSUPPORTED, f"行策略表 {target} 无法安全关联到主表：{message}"
        )
    raise CompileError(stage, code, message)


def _adjacency(catalog: SemanticCatalog) -> dict[str, list[tuple[str, RelationDef]]]:
    """无向关系图。自关联关系不参与路径搜索：本轮不做自连接。"""
    adjacency: dict[str, list[tuple[str, RelationDef]]] = {}
    for relation in catalog.relations:
        left = relation.left_table.casefold()
        right = relation.right_table.casefold()
        if left == right:
            continue
        adjacency.setdefault(left, []).append((right, relation))
        adjacency.setdefault(right, []).append((left, relation))
    return adjacency


def _simple_paths(
    adjacency: Mapping[str, list[tuple[str, RelationDef]]], start: str, goal: str
) -> list[tuple[tuple[str, str, RelationDef], ...]]:
    """从 start 到 goal 的简单路径，最多收集 ``_MAX_PATHS`` 条。

    每条路径是一串 ``(父表, 子表, 关系)``；关系对象保持目录里的原始方向，
    方向规范化留给 :func:`_orient_relation`。
    """
    found: list[tuple[tuple[str, str, RelationDef], ...]] = []
    limit = len(adjacency)

    def walk(node: str, visited: frozenset[str], trail: tuple[tuple[str, str, RelationDef], ...]) -> None:
        if len(found) >= _MAX_PATHS or len(trail) >= limit:
            return
        for neighbour, relation in adjacency.get(node, ()):
            if neighbour in visited:
                continue
            step = (*trail, (node, neighbour, relation))
            if neighbour == goal:
                found.append(step)
                if len(found) >= _MAX_PATHS:
                    return
                continue
            walk(neighbour, visited | {neighbour}, step)

    walk(start, frozenset({start}), ())
    return found


# ---------------------------------------------------------------------------
# 单跳关系解析（两表路径与多跳的每一跳共用）
# ---------------------------------------------------------------------------


def _resolve_relation(catalog: SemanticCatalog, primary: str, secondary: str) -> RelationDef:
    candidates = [r for r in catalog.relations if r.connects(primary, secondary)]
    if not candidates:
        raise CompileError(
            "symbol_table", JOIN_RELATION_MISSING, f"没有配置 {primary} 与 {secondary} 的关联关系。"
        )
    if len(candidates) != 1:
        raise CompileError(
            "type_check", JOIN_RELATION_AMBIGUOUS, "两张表之间存在多条关系，必须先消除配置歧义。"
        )
    return _orient_relation(candidates[0], primary, secondary)


def _orient_relation(relation: RelationDef, primary: str, secondary: str) -> RelationDef:
    """把关系规范成"左表=已引入的表、右表=新引入的表"，并核对安全性。"""
    if relation.join_type not in ("INNER", "LEFT") or any(
        not isinstance(column, str) or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", column) is None
        for column in (relation.left_column, relation.right_column)
    ):
        raise CompileError("type_check", JOIN_TYPE_UNSUPPORTED, "只支持单列等值 INNER/LEFT JOIN。")
    reverse = relation.left_table.casefold() != primary
    if reverse and relation.join_type == "LEFT":
        raise CompileError(
            "type_check", JOIN_TYPE_UNSUPPORTED, "LEFT JOIN 左侧必须是指标主表，不自动反转保留方向。"
        )
    cardinality = relation.cardinality
    if not isinstance(cardinality, str):
        raise CompileError("type_check", JOIN_CARDINALITY_UNSAFE, "关系基数必须是明确的基数编码。")
    if reverse:
        cardinality = {"one_to_many": "many_to_one", "many_to_one": "one_to_many"}.get(
            cardinality, cardinality
        )
    if cardinality not in {"many_to_one", "one_to_one"}:
        raise CompileError(
            "type_check", JOIN_CARDINALITY_UNSAFE, "关联表必须在关联键上唯一，不能重复汇总主表指标。"
        )
    return replace(
        relation,
        left_table=primary,
        right_table=secondary,
        left_column=relation.right_column if reverse else relation.left_column,
        right_column=relation.left_column if reverse else relation.right_column,
        cardinality=cardinality,
    )
