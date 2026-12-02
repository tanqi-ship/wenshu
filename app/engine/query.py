"""M3.4：在会话补齐槽位后接通编译、独立校验与只读执行。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, Literal

from app.engine.audit import QueryRun, SqliteAuditStore, scope_digest, sql_digest
from app.engine.compiler import compile_sql
from app.engine.compiler.errors import CompileError
from app.engine.coverage import route_compile_failure
from app.engine.execution import ExecutionError
from app.engine.validation import validate_sql

if TYPE_CHECKING:
    from app.engine.clarify.session import ClarificationService, SessionResult
    from app.engine.execution import QueryRows, SQLiteExecutor
    from app.engine.scope import Scope
    from app.engine.semantic.catalog import SemanticCatalog
    from app.engine.validation.catalog import Catalog
    from app.engine.validation.problems import Problem


class QueryValidationError(Exception):
    def __init__(self, problems: tuple[Problem, ...]) -> None:
        self.problems = problems
        super().__init__("[QUERY_VALIDATION_FAILED] " + "；".join(problem.render() for problem in problems))


@dataclass(frozen=True, slots=True)
class QueryAnswer:
    session: SessionResult
    result: QueryRows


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
    executor: SQLiteExecutor
    #: 可选审计存储。不传则行为与以前完全一致；传了则每次运行都留痕，
    #: 包括被拒绝和校验失败的——只记成功的审计等于没有审计。
    audit: SqliteAuditStore | None = None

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
        try:
            sql = compile_sql(session.intent, self.semantic, scope=scope, dialect="sqlite")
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
            # 接通受控 Agent 后，只有 action == "agent" 的请求可分流到该路径。
            code = "OUT_OF_SCOPE" if decision.reason == "OUT_OF_SCOPE" else "UNANSWERABLE"
            self._record(session, owner_key, catalog_revision, scope, "rejected", note=decision.reason)
            return QueryRejection(code, decision.message, session.session_id, session.version)
        validation = validate_sql(
            sql, catalog=self.physical, scope=scope, intent=session.intent, dialect="sqlite"
        )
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
        self._record(
            session,
            owner_key,
            catalog_revision,
            scope,
            "answered",
            sql=sql,
            row_count=len(result.rows),
            truncated=result.truncated,
            elapsed_ms=_elapsed_ms(started),
        )
        return QueryAnswer(session, result)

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
                validation_codes=codes,
                sql_digest=sql_digest(sql) if sql else "",
                row_count=row_count,
                truncated=truncated,
                elapsed_ms=elapsed_ms,
                note=note,
            )
        )


def _elapsed_ms(started: float) -> int:
    """只读执行耗时。用 monotonic 而不是 perf_counter：与 ``execution.py`` 的超时计时一致。"""
    return max(0, int((monotonic() - started) * 1000))
