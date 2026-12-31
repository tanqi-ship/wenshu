"""最小 HTTP 边界（M7a 批次 2）。

`create_app` 是工厂，依赖全部显式注入，没有全局单例：测试可以直接构造一份带临时
库的应用，不需要环境变量或 lifespan 副作用。

权限边界：调用方带请求头（本地 `X-Principal` 或 JWT `Authorization: Bearer`），身份由
`IdentityProvider` 解析，`Scope` 由服务端查表得到。请求体里**没有** Scope 字段，客户端无法自称权限。

响应边界：结果数据行只在当次响应里返回；写进聊天消息的只有状态与行数，不含列名、
SQL 原文和权限值（ADR-0029 / ADR-0030）。
"""

from __future__ import annotations

import json
from typing import Any, Literal
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.api.control_plane import register_control_plane_routes
from app.api.datasources import register_datasource_routes
from app.api.errors import ApiError, translate
from app.api.governance import register_governance_routes
from app.api.health import register_health_routes
from app.api.scans import register_scan_routes
from app.engine.audit import AuditRecord
from app.engine.chat import ChatError, ChatThread, SqliteChatStore, title_from
from app.engine.clarify.session import SessionResult
from app.engine.clarify.session.errors import SessionError
from app.engine.compiler.errors import CompileError
from app.engine.control.errors import ControlError
from app.engine.control.repository import SqliteControlRepository
from app.engine.datasource.connection import DataSourceConnectionService
from app.engine.datasource.scan import DataSourceScanService
from app.engine.execution import ExecutionError
from app.engine.identity import (
    IdentityError,
    IdentityProvider,
    IdentityRequest,
    LocalIdentityProvider,
)
from app.engine.principals import Principal, PrincipalError, PrincipalRegistry
from app.engine.query import QueryAnswer, QueryRejection, QueryService, QueryValidationError
from app.engine.semantic.catalog_document import DocumentError
from app.engine.semantic.diff import DiffError
from app.engine.semantic.governance import GovernanceError, SemanticGovernance
from app.engine.semantic.repository import RepositoryError
from app.engine.tools import TOOL_NAMES
from app.llm.protocol import LLMError

#: 问数服务的三种产出：澄清中/停止、出数、业务拒答。
Outcome = SessionResult | QueryAnswer | QueryRejection


def _principal_of(identity: IdentityProvider, request: Request) -> Principal:
    """本次请求的查询身份。身份材料只有请求头；没有查询身份就拒绝，不回落默认 Scope。"""
    return identity.resolve(IdentityRequest(request.headers)).query_principal()


class AskRequest(BaseModel):
    """新提问与补答共用一个入口，两种模式互斥。

    新提问：`question`（`thread_id` 可缺省，服务端新建线程）。
    补答：`thread_id` + `session_id` + `answer` + `expected_version`。
    """

    thread_id: str = ""
    question: str = ""
    session_id: str = ""
    answer: str = ""
    expected_version: int | None = None
    #: 仅本地聊天页使用：成功回答时返回当次 SQL 与流水线步骤（ADR-0034）。
    debug: bool = False


class ThreadRequest(BaseModel):
    title: str = ""


class ClarificationOut(BaseModel):
    reason: str
    question: str
    slot: str | None = None


class ResultOut(BaseModel):
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool


class ToolStepOut(BaseModel):
    tool: str
    status: Literal["ok", "clarification", "error"]
    code: str


class TraceStepOut(BaseModel):
    stage: str
    status: str
    detail: str = ""
    elapsed_ms: int = 0


class DebugOut(BaseModel):
    """当次回答的调试视图；不写聊天历史与审计（ADR-0034）。"""

    sql: str
    steps: list[TraceStepOut]


class ExecutionOut(BaseModel):
    route: Literal["compiler", "agent"]
    catalog_revision: str
    steps: list[ToolStepOut]


class AskResponse(BaseModel):
    thread_id: str
    session_id: str
    version: int
    status: str
    kind: str
    message: str
    catalog_revision: str
    rounds_used: int
    max_rounds: int
    clarification: ClarificationOut | None = None
    result: ResultOut | None = None
    execution: ExecutionOut | None = None
    debug: DebugOut | None = None


def create_app(
    *,
    service: QueryService,
    chat: SqliteChatStore,
    principals: PrincipalRegistry,
    catalog_revision: str,
    governance: SemanticGovernance | None = None,
    control: SqliteControlRepository | None = None,
    datasource_connections: DataSourceConnectionService | None = None,
    datasource_scans: DataSourceScanService | None = None,
    identity: IdentityProvider | None = None,
) -> FastAPI:
    app = FastAPI(title="wenshu", docs_url=None, redoc_url=None)
    # 身份适配层（C-13）：默认用本地开发适配器，保持现有演示行为不变。
    provider = identity if identity is not None else LocalIdentityProvider(principals, control=control)
    # 查询侧读 app.state 而不是闭包：发布/回滚后要换掉整个服务实例，
    # 才能让新会话用新口径。换的是实例，不是让编译器去查库（ADR-0020 第 6 条）。
    app.state.active_query = (service, catalog_revision)
    # 供前端页面决定走 X-Principal 选择器还是 JWT 令牌框（权限仍由服务端适配器裁决）。
    app.state.identity_mode = getattr(provider, "frontend_auth_mode", "local")

    async def _handle(request: Request, exc: Exception) -> JSONResponse:
        error: ApiError = translate(exc)
        return JSONResponse(status_code=error.status, content=error.body())

    for exc_type in (
        ChatError,
        SessionError,
        PrincipalError,
        IdentityError,
        ExecutionError,
        CompileError,
        QueryValidationError,
        LLMError,
        GovernanceError,
        RepositoryError,
        DocumentError,
        DiffError,
        ControlError,
    ):
        app.add_exception_handler(exc_type, _handle)

    @app.exception_handler(RequestValidationError)
    async def _invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        # 统一成自己的错误体，不让 FastAPI 的默认 422 格式漏出去。
        return JSONResponse(
            status_code=400,
            content={"error": {"code": "INPUT_INVALID", "message": "请求参数无效。"}},
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(status_code=500, content=translate(exc).body())

    @app.get("/api/principals")
    def list_principals() -> dict[str, Any]:
        """只给标识与显示名，不含 Scope。"""
        return {"principals": list(principals.public_view())}

    @app.post("/api/threads")
    def create_thread(payload: ThreadRequest, request: Request) -> dict[str, Any]:
        principal = _principal_of(provider, request)
        thread = chat.create_thread(
            principal.owner_key, str(uuid4()), title=payload.title.strip() or "新会话"
        )
        return _thread_out(thread)

    @app.get("/api/threads")
    def list_threads(request: Request) -> dict[str, Any]:
        principal = _principal_of(provider, request)
        return {"threads": [_thread_out(t) for t in chat.threads(principal.owner_key)]}

    @app.get("/api/threads/{thread_id}/messages")
    def list_messages(thread_id: str, request: Request) -> dict[str, Any]:
        principal = _principal_of(provider, request)
        thread = chat.get_thread(principal.owner_key, thread_id)
        messages = chat.messages(principal.owner_key, thread_id)
        service, _ = app.state.active_query
        executions = {
            message.session_id: {
                record.run_id: _execution_out(record)
                for record in _runs(service, principal.owner_key, message.session_id)
            }
            for message in messages
            if message.run_id
        }
        return {
            "thread": _thread_out(thread),
            "messages": [
                {
                    "seq": m.seq,
                    "role": m.role,
                    "kind": m.kind,
                    "content": m.content,
                    "session_id": m.session_id,
                    "created_at": m.created_at,
                    "execution": executions.get(m.session_id, {}).get(m.run_id),
                }
                for m in messages
            ],
        }

    @app.get("/api/sessions/{session_id}")
    def show_session(session_id: str, request: Request) -> dict[str, Any]:
        """只读会话状态，零模型调用。重开线程后靠它取回 version 才能继续补答。

        不返回 Intent：它带着业务过滤值，而页面只需要状态与追问文案。
        """
        principal = _principal_of(provider, request)
        service, _ = app.state.active_query
        session = service.clarification.show(session_id, owner_key=principal.owner_key)
        clarification = session.clarification
        return {
            "session_id": session.session_id,
            "version": session.version,
            "status": session.status,
            "rounds_used": session.rounds_used,
            "max_rounds": session.max_rounds,
            "note": session.note,
            "clarification": None
            if clarification is None
            else {
                "reason": clarification.reason,
                "question": clarification.question,
                "slot": clarification.slot,
            },
        }

    @app.post("/api/ask", response_model=AskResponse)
    async def ask(payload: AskRequest, request: Request) -> AskResponse:
        principal = _principal_of(provider, request)
        owner = principal.owner_key
        service, revision = app.state.active_query
        reply_mode = bool(payload.session_id)
        if reply_mode:
            if not payload.thread_id:
                raise ChatError("INPUT_INVALID", "补答必须带 thread_id。")
            if payload.expected_version is None:
                raise ChatError("INPUT_INVALID", "补答必须带 expected_version。")
            if not payload.answer.strip():
                raise ChatError("INPUT_INVALID", "补答内容不能为空。")
            thread = chat.get_thread(owner, payload.thread_id)
            # 会话必须属于本线程，否则可以把 A 线程的补答写进 B 线程，对话串线。
            known = {m.session_id for m in chat.messages(owner, thread.thread_id) if m.session_id}
            if payload.session_id not in known:
                raise ChatError("NOT_FOUND", "会话不存在。")
        else:
            if not payload.question.strip():
                raise ChatError("INPUT_INVALID", "问题不能为空。")
            if payload.thread_id:
                thread = chat.get_thread(owner, payload.thread_id)
            else:
                thread = chat.create_thread(owner, str(uuid4()), title=title_from(payload.question))

        previous_run_id = 0
        if reply_mode:
            previous_run_id = max((r.run_id for r in _runs(service, owner, payload.session_id)), default=0)
            text = payload.answer
            outcome = await service.reply(
                payload.session_id,
                payload.answer,
                owner_key=owner,
                catalog_revision=revision,
                expected_version=payload.expected_version,
                scope=principal.scope,
            )
        else:
            text = payload.question
            outcome = await service.start(
                payload.question,
                owner_key=owner,
                catalog_revision=revision,
                scope=principal.scope,
            )

        session_id = _session_id(outcome)
        chat.append(
            owner, thread.thread_id, role="user", kind="question", content=text, session_id=session_id
        )
        response = _respond(outcome, thread.thread_id, revision, debug=payload.debug)
        record = max(
            (r for r in _runs(service, owner, session_id) if r.run_id > previous_run_id),
            key=lambda r: r.run_id,
            default=None,
        )
        if record is not None:
            response.execution = _execution_out(record)
        chat.append(
            owner,
            thread.thread_id,
            role="assistant",
            kind=response.kind,
            content=response.message,
            session_id=session_id,
            run_id=record.run_id if record is not None else 0,
        )
        return response

    if governance is not None:
        register_governance_routes(app, governance=governance, identity=provider)
    if control is not None and datasource_connections is not None:
        register_datasource_routes(
            app, control=control, connections=datasource_connections, identity=provider
        )
    if control is not None:
        register_control_plane_routes(app, control=control, identity=provider)
    if datasource_scans is not None:
        register_scan_routes(app, scans=datasource_scans, identity=provider)
    register_health_routes(app, control=control, chat=chat, governance=governance)

    return app


def _thread_out(thread: ChatThread) -> dict[str, Any]:
    return {
        "thread_id": thread.thread_id,
        "title": thread.title,
        "created_at": thread.created_at,
        "updated_at": thread.updated_at,
    }


def _session_id(outcome: Outcome) -> str:
    """QueryAnswer 把会话包在 `.session` 里，另两种直接带 session_id。"""
    if isinstance(outcome, QueryAnswer):
        return outcome.session.session_id
    return outcome.session_id


def _runs(service: QueryService, owner: str, session_id: str) -> tuple[AuditRecord, ...]:
    if service.audit is None:
        return ()
    return tuple(record for record in service.audit.runs(session_id) if record.run.owner_key == owner)


def _execution_out(record: AuditRecord) -> ExecutionOut | None:
    route = record.run.route
    if route not in ("compiler", "agent"):
        return None
    steps = []
    for event in record.events:
        if event["kind"] != "agent_step" or not isinstance(event["detail"], str):
            continue
        try:
            detail = json.loads(event["detail"])
        except ValueError:
            continue
        if not isinstance(detail, dict):
            continue
        tool, status, code = detail.get("tool"), detail.get("status"), detail.get("code", "")
        if tool in TOOL_NAMES and status in ("ok", "clarification", "error") and isinstance(code, str):
            steps.append(ToolStepOut(tool=tool, status=status, code=code))
    return ExecutionOut(route=route, catalog_revision=record.run.catalog_revision, steps=steps)


def _respond(outcome: Outcome, thread_id: str, revision: str, *, debug: bool = False) -> AskResponse:
    debug_out = None
    if debug and isinstance(outcome, QueryAnswer):
        debug_out = DebugOut(
            sql=outcome.sql,
            steps=[
                TraceStepOut(
                    stage=step.stage,
                    status=step.status,
                    detail=step.detail,
                    elapsed_ms=step.elapsed_ms,
                )
                for step in outcome.trace
            ],
        )
    if isinstance(outcome, QueryAnswer):
        rows = outcome.result
        summary = f"{len(rows.rows)} 行" + ("（已截断）" if rows.truncated else "")
        return AskResponse(
            thread_id=thread_id,
            session_id=outcome.session.session_id,
            version=outcome.session.version,
            status="answered",
            kind="answer",
            message=summary,
            catalog_revision=revision,
            rounds_used=outcome.session.rounds_used,
            max_rounds=outcome.session.max_rounds,
            result=ResultOut(
                columns=list(rows.columns), rows=[list(row) for row in rows.rows], truncated=rows.truncated
            ),
            debug=debug_out,
        )
    if isinstance(outcome, QueryRejection):
        return AskResponse(
            thread_id=thread_id,
            session_id=outcome.session_id,
            version=outcome.version,
            status="rejected",
            kind="rejection",
            message=outcome.message,
            catalog_revision=revision,
            rounds_used=0,
            max_rounds=0,
        )
    return _from_session(outcome, thread_id, revision)


def _from_session(session: SessionResult, thread_id: str, revision: str) -> AskResponse:
    clarification = session.clarification
    if clarification is not None:
        return AskResponse(
            thread_id=thread_id,
            session_id=session.session_id,
            version=session.version,
            status=session.status,
            kind="clarification",
            message=clarification.question,
            catalog_revision=revision,
            rounds_used=session.rounds_used,
            max_rounds=session.max_rounds,
            clarification=ClarificationOut(
                reason=clarification.reason,
                question=clarification.question,
                slot=clarification.slot,
            ),
        )
    return AskResponse(
        thread_id=thread_id,
        session_id=session.session_id,
        version=session.version,
        status=session.status,
        kind="error",
        message=session.note or "本次提问已停止。",
        catalog_revision=revision,
        rounds_used=session.rounds_used,
        max_rounds=session.max_rounds,
    )
