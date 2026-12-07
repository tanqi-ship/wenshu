"""M8 的内部工具。一次调用绑定服务端提供的语义目录、权限和执行器。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

from app.engine.audit import sql_digest
from app.engine.clarify.session.errors import SessionError
from app.engine.clarify.session.json_boundary import encode_json, strict_loads
from app.engine.compiler import compile_sql
from app.engine.compiler.errors import CompileError
from app.engine.execution import ExecutionError, QueryRows, SQLiteExecutor
from app.engine.scope import Scope
from app.engine.semantic.dimension import DimensionDef
from app.engine.semantic.loading import RuntimeCatalogs
from app.engine.semantic.models import MetricDef
from app.engine.understanding.errors import ExtractionError
from app.engine.understanding.schema import MAX_RESPONSE_CHARS, parse_intent
from app.engine.validation import validate_sql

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
    executor: SQLiteExecutor = field(repr=False)
    question: str = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.scope, Scope):
            raise TypeError("查询工具必须显式提供 Scope。")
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
        if intent.metric is None or intent.time_range is None:
            return self._result("error", "INCOMPLETE_INTENT")
        try:
            sql = compile_sql(intent, self.catalogs.semantic, scope=self.scope, dialect="sqlite")
        except CompileError as exc:
            if exc.stage == "scope":
                return self._result("error", "OUT_OF_SCOPE")
            return self._result("error", "COMPILE_FAILED", reason=exc.code)
        validation = validate_sql(
            sql, catalog=self.catalogs.physical, scope=self.scope, intent=intent, dialect="sqlite"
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
