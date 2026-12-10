"""M3.4：在会话补齐槽位后接通编译、独立校验与只读执行。"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from time import monotonic
from typing import TYPE_CHECKING, Literal

from app.engine.agent import ReActAgent
from app.engine.audit import QueryRun, SqliteAuditStore, scope_digest, sql_digest
from app.engine.compiler import compile_sql
from app.engine.compiler.errors import CompileError
from app.engine.coverage import route_compile_failure
from app.engine.execution import ExecutionError
from app.engine.semantic.loading import RuntimeCatalogs
from app.engine.tools import QueryTools
from app.engine.understanding.context import stable_json
from app.engine.validation import validate_sql
from app.engine.validation.policy import ValidationPolicy
from app.llm.protocol import ReplayMiss

if TYPE_CHECKING:
    from app.engine.clarify.session import ClarificationService, SessionResult
    from app.engine.execution import QueryRows, ReadOnlyExecutor
    from app.engine.scope import Scope
    from app.engine.semantic.catalog import SemanticCatalog
    from app.engine.validation.catalog import Catalog
    from app.engine.validation.problems import Problem


class QueryValidationError(Exception):
    def __init__(self, problems: tuple[Problem, ...]) -> None:
        self.problems = problems
        super().__init__("[QUERY_VALIDATION_FAILED] " + "；".join(problem.render() for problem in problems))


@dataclass(frozen=True, slots=True)
class TraceStep:
    """一次回答的流水线步骤，只用于当次调试视图。"""

    stage: str
    status: str
    detail: str = ""
    elapsed_ms: int = 0


@dataclass(frozen=True, slots=True)
class QueryAnswer:
    session: SessionResult
    result: QueryRows
    #: 当次执行的最终 SQL。只进调试视图，不写聊天历史与审计。
    sql: str = ""
    #: 仅调试视图使用；历史与审计仍只保留摘要。
    trace: tuple[TraceStep, ...] = ()


@dataclass(frozen=True, slots=True)
class QueryRejection:
    code: Literal["UNANSWERABLE", "OUT_OF_SCOPE"]
    message: str
    session_id: str
    version: int


@dataclass(frozen=True, slots=True)
class QueryService:
    clarification: ClarificationService
    semantic: SemanticCatalog
    physical: Catalog
    executor: ReadOnlyExecutor
    #: 可选审计存储。不传则行为与以前完全一致；传了则每次运行都留痕，
    #: 包括被拒绝和校验失败的——只记成功的审计等于没有审计。
    audit: SqliteAuditStore | None = None
    agent: ReActAgent | None = None
    #: 当次业务域的 SQL 方言与校验/时间策略；不依赖“默认像银行”的隐式行为。
    dialect: str = "sqlite"
    policy: ValidationPolicy = field(default_factory=ValidationPolicy)

    def __post_init__(self) -> None:
        if self.dialect not in {"sqlite", "postgresql"}:
            raise ValueError("QueryService.dialect 只能是 sqlite 或 postgresql。")
        if not isinstance(self.policy, ValidationPolicy):
            raise TypeError("QueryService.policy 必须是 ValidationPolicy。")

    async def start(
        self, question: str, *, owner_key: str, catalog_revision: str, scope: Scope
    ) -> SessionResult | QueryAnswer | QueryRejection:
        session = await self.clarification.start(
            question, self.semantic, owner_key=owner_key, catalog_revision=catalog_revision
        )
        return await self._finish(session, scope, owner_key=owner_key, catalog_revision=catalog_revision)

    async def reply(
        self,
        session_id: str,
        answer: str,
        *,
        owner_key: str,
        catalog_revision: str,
        expected_version: int,
        scope: Scope,
    ) -> SessionResult | QueryAnswer | QueryRejection:
        session = await self.clarification.reply(
            session_id,
            answer,
            self.semantic,
            owner_key=owner_key,
            catalog_revision=catalog_revision,
            expected_version=expected_version,
        )
        return await self._finish(session, scope, owner_key=owner_key, catalog_revision=catalog_revision)

    async def _finish(
        self,
        session: SessionResult,
        scope: Scope,
        *,
        owner_key: str,
        catalog_revision: str,
    ) -> SessionResult | QueryAnswer | QueryRejection:
        if session.status != "slots_complete" or session.intent is None:
            return session
        # ``None`` would mean unrestricted to L3. Only an explicit Scope is valid here.
        if scope is None:
            raise TypeError("业务查询必须显式提供 Scope。")
        compile_started = monotonic()
        try:
            sql = compile_sql(
                session.intent, self.semantic, scope=scope, dialect=self.dialect, policy=self.policy
            )
        except CompileError as exc:
            decision = route_compile_failure(exc)
            if decision is None:
                self._record(session, owner_key, catalog_revision, scope, "compile_failed", note=exc.code)
                raise
            if decision.action == "clarify":
                outcome = self.clarification.request_restatement(
                    session, owner_key=owner_key, question=decision.message
                )
                status = "clarified" if outcome.clarification else "rejected"
                self._record(outcome, owner_key, catalog_revision, scope, status, note=decision.reason)
                return outcome
            if decision.action == "agent" and self.agent is not None:
                return await self._run_agent(
                    session,
                    scope,
                    owner_key=owner_key,
                    catalog_revision=catalog_revision,
                    reason=decision.reason,
                )
            code = "OUT_OF_SCOPE" if decision.reason == "OUT_OF_SCOPE" else "UNANSWERABLE"
            self._record(session, owner_key, catalog_revision, scope, "rejected", note=decision.reason)
            return QueryRejection(code, decision.message, session.session_id, session.version)
        compile_ms = _elapsed_ms(compile_started)
        validate_started = monotonic()
        validation = validate_sql(
            sql,
            catalog=self.physical,
            scope=scope,
            intent=session.intent,
            dialect=self.dialect,
            policy=self.policy,
        )
        validate_ms = _elapsed_ms(validate_started)
        if validation.problems:
            self._record(
                session,
                owner_key,
                catalog_revision,
                scope,
                "validation_failed",
                sql=sql,
                codes=tuple(problem.code for problem in validation.problems),
            )
            raise QueryValidationError(tuple(validation.problems))
        started = monotonic()
        try:
            result = await asyncio.to_thread(self.executor.execute, sql)
        except ExecutionError as exc:
            self._record(
                session,
                owner_key,
                catalog_revision,
                scope,
                "execution_failed",
                sql=sql,
                note=exc.code,
                elapsed_ms=_elapsed_ms(started),
            )
            raise
        elapsed_ms = _elapsed_ms(started)
        self._record(
            session,
            owner_key,
            catalog_revision,
            scope,
            "answered",
            sql=sql,
            row_count=len(result.rows),
            truncated=result.truncated,
            elapsed_ms=elapsed_ms,
        )
        trace = (
            TraceStep("understanding", "ok", _intent_detail(session)),
            TraceStep("route", "ok", "compiler"),
            TraceStep("compile", "ok", "", compile_ms),
            TraceStep("validate", "ok", "", validate_ms),
            TraceStep("execute", "ok", _rows_detail(result), elapsed_ms),
        )
        return QueryAnswer(session, result, sql=sql, trace=trace)

    async def _run_agent(
        self, session: SessionResult, scope: Scope, *, owner_key: str, catalog_revision: str, reason: str
    ) -> SessionResult | QueryAnswer | QueryRejection:
        assert self.agent is not None and session.intent is not None
        accepted = self.clarification.store.get(owner_key, session.session_id)
        tools = QueryTools(
            RuntimeCatalogs(catalog_revision, self.semantic, self.physical),
            scope,
            self.executor,
            accepted.accepted_question,
            dialect=self.dialect,
            policy=self.policy,
        )
        agent_started = monotonic()
        try:
            outcome = await self.agent.run(tools, session.intent, reason=reason)
        except ReplayMiss:
            self._record(
                session,
                owner_key,
                catalog_revision,
                scope,
                "rejected",
                route="agent",
                note="AGENT_REPLAY_MISS",
                events=(("agent_routed", reason),),
            )
            raise
        agent_ms = _elapsed_ms(agent_started)
        events = (
            ("agent_routed", reason),
            *(("agent_step", stable_json(asdict(step))) for step in outcome.steps),
        )
        if outcome.status == "answer":
            assert outcome.result is not None and outcome.result.rows is not None
            rows = outcome.result.rows
            trace = [
                TraceStep("understanding", "ok", _intent_detail(session)),
                TraceStep("route", "ok", f"agent: {reason}", agent_ms),
            ]
            for step in outcome.steps:
                detail = step.code
                if step.tool == "execute_intent" and step.status == "ok":
                    detail = _rows_detail(rows)
                trace.append(TraceStep(step.tool, step.status, detail))
            self._record(
                session,
                owner_key,
                catalog_revision,
                scope,
                "answered",
                route="agent",
                events=events,
                precomputed_digest=outcome.result.sql_digest,
                row_count=len(rows.rows),
                truncated=rows.truncated,
            )
            return QueryAnswer(session, rows, sql=outcome.result.sql, trace=tuple(trace))
        if outcome.status == "clarification":
            assert outcome.result is not None
            clarified = self.clarification.request_restatement(
                session, owner_key=owner_key, question=outcome.result.observation.details["question"]
            )
            status = "clarified" if clarified.clarification else "rejected"
            self._record(clarified, owner_key, catalog_revision, scope, status, route="agent", events=events)
            return clarified
        self._record(
            session,
            owner_key,
            catalog_revision,
            scope,
            "rejected",
            note=outcome.code,
            route="agent",
            events=events,
        )
        if outcome.code == "OUT_OF_SCOPE":
            return QueryRejection(
                "OUT_OF_SCOPE", "当前权限无法完成该查询。", session.session_id, session.version
            )
        message = {
            "AGENT_TIMEOUT": "查询探索已超时。",
            "AGENT_BUDGET_EXHAUSTED": "查询探索次数已达上限，请缩小查询范围或补充条件。",
            "AGENT_MODEL_ERROR": "查询探索服务暂不可用。",
        }.get(outcome.code, "当前无法完成这种查询组合。")
        return QueryRejection("UNANSWERABLE", message, session.session_id, session.version)

    def _record(
        self,
        session: SessionResult,
        owner_key: str,
        catalog_revision: str,
        scope: Scope,
        status: str,
        *,
        sql: str = "",
        codes: tuple[str, ...] = (),
        row_count: int = 0,
        truncated: bool = False,
        elapsed_ms: int = 0,
        note: str = "",
        route: str = "compiler",
        events: tuple[tuple[str, str], ...] = (),
        precomputed_digest: str = "",
    ) -> None:
        """写审计。只存摘要与计数，不存权限原文、SQL 原文和结果数据。"""
        if self.audit is None:
            return
        self.audit.record(
            QueryRun(
                session_id=session.session_id,
                owner_key=owner_key,
                catalog_revision=catalog_revision,
                scope_digest=scope_digest(scope),
                status=status,
                route=route,
                validation_codes=codes,
                sql_digest=sql_digest(sql) if sql else precomputed_digest,
                row_count=row_count,
                truncated=truncated,
                elapsed_ms=elapsed_ms,
                note=note,
            ),
            events=events,
        )


def _elapsed_ms(started: float) -> int:
    """只读执行耗时。用 monotonic 而不是 perf_counter：与 ``execution.py`` 的超时计时一致。"""
    return max(0, int((monotonic() - started) * 1000))


def _intent_detail(session: SessionResult) -> str:
    """调试视图里的 L1 结果；包含模型与 token，不写历史与审计。"""
    if session.intent is None:
        return ""
    # 惰性导入：避免 query 与澄清会话模块在导入期互相牵连。
    from app.engine.clarify.session.codec import intent_payload

    payload = intent_payload(session.intent)
    if session.completion is not None:
        payload = {
            **payload,
            "model": session.completion.model,
            "tokens": session.completion.total_tokens,
        }
    return stable_json(payload)


def _rows_detail(result: QueryRows) -> str:
    return f"{len(result.rows)} 行" + ("（已截断）" if result.truncated else "")
