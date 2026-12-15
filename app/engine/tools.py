"""M8 的内部工具。一次调用绑定服务端提供的语义目录、权限和执行器。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

from app.engine.audit import sql_digest
from app.engine.clarify.session.codec import intent_payload
from app.engine.clarify.session.errors import SessionError
from app.engine.clarify.session.json_boundary import encode_json, strict_loads
from app.engine.compiler import compile_sql
from app.engine.compiler.errors import CompileError
from app.engine.execution import ExecutionError, QueryRows, ReadOnlyExecutor
from app.engine.scope import Scope
from app.engine.semantic.dimension import DimensionDef
from app.engine.semantic.loading import RuntimeCatalogs
from app.engine.semantic.models import Intent, MetricDef
from app.engine.understanding.errors import ExtractionError
from app.engine.understanding.schema import MAX_RESPONSE_CHARS, parse_intent
from app.engine.validation import validate_sql
from app.engine.validation.policy import ValidationPolicy

ToolStatus = Literal["ok", "error", "clarification"]
TOOL_NAMES = ("lookup_semantics", "check_intent", "execute_intent", "request_clarification")
LOOKUP_LIMIT = 50
_CLARIFICATIONS = {
    "metric": "请明确要查询的业务指标。",
    "time_range": "请补充带年份的统计时点或完整起止日期。",
    "dimension": "请明确要按哪个业务维度查询。",
    "filter": "请明确筛选条件及其业务含义。",
    "query_shape": "请说明希望怎样汇总、比较或排名。",
}
_INTENT_FIELD_LABELS = (
    ("metrics", "指标"),
    ("time", "统计时间"),
    ("dimensions", "分组维度"),
    ("filters", "过滤条件"),
    ("comparison", "比较方式"),
    ("top_n", "排名"),
    ("top_n_grain", "排名粒度"),
    ("source_mode", "数据来源"),
    ("share", "占比口径"),
    ("base_time", "基准期间"),
)


def _semantic_payload(intent: Intent) -> dict:
    """只比较业务含义；raw 是诊断原文，不影响编译结果。"""
    payload = intent_payload(intent)
    for key in ("time", "base_time"):
        if payload.get(key) is not None:
            payload[key].pop("raw", None)
    for filter_payload in payload["filters"]:
        filter_payload.pop("raw", None)
    return payload


def _changed_business_fields(initial: Intent, candidate: Intent) -> list[str]:
    before, after = _semantic_payload(initial), _semantic_payload(candidate)
    # base_time 只在两区间对比时出现，两边都没有该键即视为相同。
    return [name for name, _label in _INTENT_FIELD_LABELS if before.get(name) != after.get(name)]


def _restatement_question(changed_fields: list[str]) -> str:
    labels = [label for name, label in _INTENT_FIELD_LABELS if name in changed_fields]
    return f"为避免改变原问题的业务含义，请重新确认{'、'.join(labels)}，并提交完整问题。"


@dataclass(frozen=True, slots=True)
class ToolObservation:
    """提供给工具调用方的元数据和结果摘要。"""

    catalog_revision: str
    status: ToolStatus
    code: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ToolResult:
    observation: ToolObservation
    #: 仅供服务端组装最终响应。模型观察值只使用 observation。
    rows: QueryRows | None = field(default=None, repr=False)
    sql_digest: str = ""
    #: 当次执行的最终 SQL。只进服务端调试视图，不进入 observation。
    sql: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class QueryTools:
    catalogs: RuntimeCatalogs
    scope: Scope = field(repr=False)
    executor: ReadOnlyExecutor = field(repr=False)
    question: str = field(repr=False)
    #: 仅路由 B 绑定。MCP 的直接结构化 Intent 调用没有上游自然语言意图。
    initial_intent: Intent | None = field(default=None, repr=False)
    #: 当次业务域的 SQL 方言与校验/时间策略。
    dialect: str = "sqlite"
    policy: ValidationPolicy = field(default_factory=ValidationPolicy)

    def __post_init__(self) -> None:
        if not isinstance(self.scope, Scope):
            raise TypeError("查询工具必须显式提供 Scope。")
        if self.initial_intent is not None and not isinstance(self.initial_intent, Intent):
            raise TypeError("Agent 初始 Intent 必须是 Intent。")
        if self.dialect not in {"sqlite", "postgresql"}:
            raise ValueError("QueryTools.dialect 只能是 sqlite 或 postgresql。")
        if not isinstance(self.policy, ValidationPolicy):
            raise TypeError("QueryTools.policy 必须是 ValidationPolicy。")
        # Scope 的列集合由可信调用方提供。在工具调用之间固定其快照。
        object.__setattr__(
            self,
            "scope",
            Scope(
                tables=frozenset(self.scope.tables),
                columns=MappingProxyType(
                    {name: frozenset(cols) for name, cols in self.scope.columns.items()}
                ),
                row_policies=tuple(self.scope.row_policies),
            ),
        )

    async def call(self, name: str, arguments_json: str) -> ToolResult:
        """只接收白名单工具名和严格 JSON 参数。"""
        if name not in TOOL_NAMES:
            return self._result("error", "UNKNOWN_TOOL")
        try:
            arguments = strict_loads(
                arguments_json, limit=MAX_RESPONSE_CHARS, type_code="INPUT_INVALID", json_code="INPUT_INVALID"
            )
        except SessionError:
            return self._result("error", "INVALID_ARGUMENTS")
        if not isinstance(arguments, dict):
            return self._result("error", "INVALID_ARGUMENTS")

        if name == "lookup_semantics":
            return self._lookup(arguments)
        if name == "request_clarification":
            topic = arguments.get("topic")
            if arguments.keys() != {"topic"} or not isinstance(topic, str) or topic not in _CLARIFICATIONS:
                return self._result("error", "INVALID_ARGUMENTS")
            return self._result("clarification", topic=topic, question=_CLARIFICATIONS[topic])
        return await self._candidate(arguments, execute=name == "execute_intent")

    def _lookup(self, arguments: dict) -> ToolResult:
        kind = arguments.get("kind")
        name = arguments.get("name")
        if (
            arguments.keys() - {"kind", "name"}
            or kind not in ("metric", "dimension")
            or ("name" in arguments and (not isinstance(name, str) or not name.strip() or len(name) > 128))
        ):
            return self._result("error", "INVALID_ARGUMENTS")
        semantic = self.catalogs.semantic
        if kind == "metric":
            candidates = [semantic.metric(name)] if name else list(semantic.metrics.values())
            items = [
                {"code": metric.code, "name": metric.name, "unit": metric.unit}
                for metric in candidates
                if metric is not None and self._metric_visible(metric)
            ]
        else:
            candidates = [semantic.dimension(name)] if name else list(semantic.dimensions.values())
            items = [
                {"code": dimension.code, "name": dimension.name}
                for dimension in candidates
                if dimension is not None and self._dimension_visible(dimension)
            ]
        items.sort(key=lambda item: item["code"])
        return self._result("ok", items=items[:LOOKUP_LIMIT], truncated=len(items) > LOOKUP_LIMIT)

    def _physical_columns(self, table: str) -> set[str] | None:
        if not self.scope.allows(table):
            return None
        schema, separator, short_name = table.rpartition(".")
        return self.catalogs.physical.columns(short_name, schema if separator else None)

    def _metric_visible(self, metric: MetricDef) -> bool:
        tables = self.catalogs.semantic.metric_tables(metric)
        if not tables:
            return False
        # 目录查找采用保守投影。部分列白名单下用 check_intent 判断具体指标能否编译。
        for table in tables:
            physical = self._physical_columns(table)
            allowed = self.scope.columns_for(table)
            if not physical or (allowed is not None and not physical <= allowed):
                return False
        return True

    def _dimension_visible(self, dimension: DimensionDef) -> bool:
        try:
            _, level = dimension.resolve_level()
        except KeyError:
            return False
        columns = {name.casefold() for name in (level.group_by, level.display) if name}
        if not columns:
            return False
        semantic = self.catalogs.semantic
        tables = (
            (level.table,)
            if level.table
            else {
                sources[0]
                for metric in semantic.metrics.values()
                if (sources := semantic.metric_tables(metric))
            }
        )
        for table in tables:
            physical = self._physical_columns(table)
            allowed = self.scope.columns_for(table)
            if physical is not None and columns <= physical and (allowed is None or columns <= allowed):
                return True
        return False

    async def _candidate(self, arguments: dict, *, execute: bool) -> ToolResult:
        if arguments.keys() != {"intent"} or not isinstance(arguments["intent"], dict):
            return self._result("error", "INVALID_ARGUMENTS")
        try:
            intent = parse_intent(encode_json(arguments["intent"]), question=self.question)
        except (SessionError, ExtractionError):
            return self._result("error", "INVALID_INTENT")
        if not self.scope:
            return self._result("error", "OUT_OF_SCOPE")
        if execute and self.initial_intent is not None:
            changed_fields = _changed_business_fields(self.initial_intent, intent)
            if changed_fields:
                return self._result(
                    "clarification",
                    "INTENT_RESTATEMENT_REQUIRED",
                    changed_fields=changed_fields,
                    question=_restatement_question(changed_fields),
                )
        if intent.metric is None or intent.time_range is None:
            return self._result("error", "INCOMPLETE_INTENT")
        try:
            sql = compile_sql(
                intent,
                self.catalogs.semantic,
                scope=self.scope,
                dialect=self.dialect,
                policy=self.policy,
            )
        except CompileError as exc:
            if exc.stage == "scope":
                return self._result("error", "OUT_OF_SCOPE")
            return self._result("error", "COMPILE_FAILED", reason=exc.code)
        validation = validate_sql(
            sql,
            catalog=self.catalogs.physical,
            scope=self.scope,
            intent=intent,
            dialect=self.dialect,
            policy=self.policy,
        )
        if validation.problems:
            return self._result(
                "error", "QUERY_VALIDATION_FAILED", reasons=[p.code for p in validation.problems]
            )
        if not execute:
            return self._result("ok")
        try:
            rows = await asyncio.to_thread(self.executor.execute, sql)
        except ExecutionError as exc:
            return self._result("error", exc.code)
        return self._result(
            "ok",
            rows=rows,
            query_digest=sql_digest(sql),
            sql=sql,
            row_count=len(rows.rows),
            truncated=rows.truncated,
        )

    def _result(
        self,
        status: ToolStatus,
        code: str = "",
        *,
        rows: QueryRows | None = None,
        query_digest: str = "",
        sql: str = "",
        **details: Any,
    ) -> ToolResult:
        return ToolResult(
            ToolObservation(self.catalogs.revision, status, code, details),
            rows=rows,
            sql_digest=query_digest,
            sql=sql,
        )
