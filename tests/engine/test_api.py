"""HTTP 边界与 principal → Scope（M7a 批次 2）。

重点：浏览器无法自称权限、跨 principal 隔离、消息与审计的最小留存，
以及各层异常到 HTTP 状态码的稳定映射。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.api.errors import translate
from app.engine.audit import AuditStore
from app.engine.chat import ChatError, ChatStore
from app.engine.clarify.session import ClarificationService, PgSessionStore
from app.engine.clarify.session.errors import SessionError
from app.engine.compiler.errors import CompileError
from app.engine.execution import ExecutionError, SQLiteExecutor
from app.engine.principals import Principal, PrincipalError, PrincipalRegistry, demo_principals
from app.engine.query import QueryService, QueryValidationError
from app.engine.scope import Scope
from app.engine.semantic.bank_mini import TABLE
from app.engine.semantic.loading import load_runtime_catalogs
from app.llm.fake import FakeLLM
from app.llm.replay import ReplayLLM
from scripts.bootstrap_demo import bootstrap
from scripts.demo_query import AQ_001_CASSETTE, AQ_001_QUESTION
from scripts.seed_sqlite_business import seed_business

HEAD = {"X-Principal": "head-office"}
B001 = {"X-Principal": "branch-b001"}
B002 = {"X-Principal": "branch-b002"}
NONE = {"X-Principal": "no-access"}

# SS-002：问“2026年4月末”缺指标，补答“贷款余额”后 slots_complete。
# 选它而不是 SS-001：SS-001 带渝北机构过滤，会 JOIN minimal 库没有的 dim_org。
SS002_QUESTION = "2026年4月末"
SS002_START = Path("tests/cassettes/intent_extraction/EX-018.json")
SS002_REPLY = Path("tests/cassettes/clarification_session/SS-002-reply-1.json")


@pytest.fixture
def env(tmp_path, pg_platform_engine):
    business = tmp_path / "business.db"
    seed_business(business)
    catalog_db = tmp_path / "catalog.sqlite"
    assert bootstrap(catalog_db, target=pg_platform_engine) == 0
    catalogs = load_runtime_catalogs(catalog_db, target=pg_platform_engine)
    chat = ChatStore(pg_platform_engine, namespace="api-test")
    chat.initialize()
    audit = AuditStore(pg_platform_engine, namespace="api-test")
    audit.initialize()
    llm = ReplayLLM(AQ_001_CASSETTE, inner=None, strict=True, autosave=False)
    service = QueryService(
        ClarificationService(
            store=PgSessionStore(pg_platform_engine, namespace="api-test"), llm=llm, max_rounds=2
        ),
        catalogs.semantic,
        catalogs.physical,
        SQLiteExecutor(business),
        audit,
    )
    app = create_app(
        service=service,
        chat=chat,
        principals=demo_principals(TABLE),
        catalog_revision=catalogs.revision,
    )
    return SimpleNamespace(
        client=TestClient(app),
        service=service,
        chat=chat,
        audit=audit,
        revision=catalogs.revision,
    )


def _ask(env, headers=HEAD, **payload):
    return env.client.post("/api/ask", json={"question": AQ_001_QUESTION, **payload}, headers=headers)


# --- principal 机制 ---------------------------------------------------------


def test_unknown_principal_is_rejected_without_listing_options() -> None:
    registry = demo_principals(TABLE)
    with pytest.raises(PrincipalError) as error:
        registry.resolve("someone-else")
    assert error.value.code == "UNKNOWN_PRINCIPAL"
    assert "head-office" not in str(error.value)


def test_public_view_never_exposes_scope() -> None:
    view = demo_principals(TABLE).public_view()
    assert {item["principal_id"] for item in view} == {
        "head-office",
        "branch-b001",
        "branch-b002",
        "no-access",
    }
    assert all(set(item) == {"principal_id", "display_name", "can_govern"} for item in view)
    assert [item["principal_id"] for item in view if item["can_govern"]] == ["head-office"]


@pytest.mark.parametrize(
    "entries",
    [
        [],
        [Principal("a", "shared", "A", Scope()), Principal("b", "shared", "B", Scope())],
        [Principal("a", "own-a", "A", Scope()), Principal("a", "own-b", "A2", Scope())],
        [Principal("  ", "own", "A", Scope())],
        [Principal("a", "own", "A", Scope(), can_govern="yes")],
    ],
)
def test_invalid_registry_is_rejected(entries) -> None:
    with pytest.raises(PrincipalError) as error:
        PrincipalRegistry(entries)
    assert error.value.code == "PRINCIPAL_INVALID"


def test_demo_branch_scopes_carry_row_policies() -> None:
    registry = demo_principals(TABLE)
    assert registry.resolve("head-office").scope.row_policies == ()
    policy = registry.resolve("branch-b001").scope.row_policies[0]
    assert (policy.column, policy.values) == ("org_no", ("B001",))
    assert registry.resolve("no-access").scope.tables == frozenset()


def test_query_scope_does_not_imply_governance() -> None:
    """能查全行不等于能改口径：两个权限必须分开。"""
    registry = demo_principals(TABLE)
    head = registry.resolve("head-office")
    assert head.scope.tables and head.can_govern
    for name in ("branch-b001", "branch-b002", "no-access"):
        assert not registry.resolve(name).can_govern


# --- 错误契约 ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "status", "code"),
    [
        (PrincipalError("UNKNOWN_PRINCIPAL", "未识别的调用方。"), 401, "UNKNOWN_PRINCIPAL"),
        (ChatError("NOT_FOUND", "会话不存在。"), 404, "NOT_FOUND"),
        (ChatError("THREAD_EXISTS", "线程已存在。"), 409, "THREAD_EXISTS"),
        (ChatError("INPUT_INVALID", "问题不能为空。"), 400, "INPUT_INVALID"),
        (ChatError("CHAT_STORAGE_ERROR", "内部路径 /secret/app.sqlite"), 500, "CHAT_STORAGE_ERROR"),
        (SessionError("SESSION_VERSION_CONFLICT", "版本已变化。"), 409, "SESSION_VERSION_CONFLICT"),
        (SessionError("SESSION_NOT_FOUND", "会话不存在。"), 404, "SESSION_NOT_FOUND"),
        (ExecutionError("EXECUTION_TIMEOUT", "超时"), 504, "EXECUTION_TIMEOUT"),
        (ExecutionError("EXECUTION_DB_UNAVAILABLE", "库不存在"), 503, "EXECUTION_DB_UNAVAILABLE"),
        (RuntimeError("traceback 细节"), 500, "INTERNAL_ERROR"),
    ],
)
def test_translate_maps_codes_to_status(exc, status, code) -> None:
    error = translate(exc)
    assert (error.status, error.code) == (status, code)


def test_translate_never_leaks_sql_or_internal_paths() -> None:
    secret = "SELECT current_balnc_cny FROM qa_loan_acc_detail WHERE org_no IN ('B001')"
    compiled = translate(CompileError("intent", "REPORT_GRAIN_MISMATCH", secret))
    assert compiled.status == 422
    assert compiled.stage == "intent"
    assert "current_balnc_cny" not in compiled.message
    storage = translate(ChatError("CHAT_STORAGE_ERROR", "D:\\secret\\app.sqlite 打不开"))
    assert "secret" not in storage.message
    unknown = translate(RuntimeError("内部堆栈与 SQL"))
    assert unknown.message == "服务内部错误。"


def test_validation_error_maps_to_422_without_problem_render() -> None:
    error = translate(QueryValidationError(()))
    assert (error.status, error.code) == (422, "QUERY_VALIDATION_FAILED")
    assert "SELECT" not in error.message


# --- HTTP 边界 --------------------------------------------------------------


def test_missing_or_unknown_principal_header_is_401(env) -> None:
    assert env.client.get("/api/threads").status_code == 401
    response = env.client.get("/api/threads", headers={"X-Principal": "intruder"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNKNOWN_PRINCIPAL"


def test_principals_endpoint_has_no_scope(env) -> None:
    body = env.client.get("/api/principals").json()
    assert "scope" not in str(body).lower()
    assert len(body["principals"]) == 4


def test_ask_answers_and_binds_real_revision(env) -> None:
    response = _ask(env)
    assert response.status_code == 200
    body = response.json()
    assert body["kind"] == "answer"
    assert body["status"] == "answered"
    assert body["catalog_revision"] == env.revision
    assert body["result"]["rows"]
    assert body["thread_id"] and body["session_id"]
    runs = env.audit.runs()
    assert len(runs) == 1
    assert runs[0].run.catalog_revision == env.revision
    assert runs[0].run.status == "answered"


def test_row_policy_changes_the_number(env) -> None:
    total = _ask(env).json()["result"]["rows"][0][0]
    scoped = _ask(env, headers=B001).json()["result"]["rows"][0][0]
    assert scoped != total, "行权限必须真的改变结果，否则这个测试证明不了任何事"
    assert scoped < total


def test_no_access_principal_is_rejected_with_200(env) -> None:
    response = _ask(env, headers=NONE)
    assert response.status_code == 200
    body = response.json()
    assert body["kind"] == "rejection"
    assert body["result"] is None
    assert env.audit.runs()[0].run.status == "rejected"


def test_client_cannot_smuggle_scope_in_the_body(env) -> None:
    """请求体里塞 Scope 不生效：权限只来自服务端 principal 映射。"""
    response = env.client.post(
        "/api/ask",
        json={
            "question": AQ_001_QUESTION,
            "scope": {"tables": [TABLE], "row_policies": []},
            "owner_key": "head-office",
        },
        headers=NONE,
    )
    assert response.status_code == 200
    assert response.json()["kind"] == "rejection"


def test_messages_and_audit_store_no_business_values(env) -> None:
    body = _ask(env, headers=B001).json()
    record = env.audit.runs()[0]
    assert "current_balnc_cny" not in repr(record), "列名只应出现在当次响应里"
    assert "B001" not in repr(record), "权限值不得写进审计记录"
    assert body["result"]["columns"] == ["loan_balance"]
    messages = env.chat.messages("branch-b001", body["thread_id"])
    assert [m.kind for m in messages] == ["question", "answer"]
    assert messages[-1].content == "1 行"
    assert messages[-1].run_id == env.audit.runs()[0].run_id


def test_threads_are_isolated_between_principals(env) -> None:
    mine = _ask(env, headers=B001).json()["thread_id"]
    assert env.client.get("/api/threads", headers=B002).json()["threads"] == []
    response = env.client.get(f"/api/threads/{mine}/messages", headers=B002)
    missing = env.client.get("/api/threads/does-not-exist/messages", headers=B002)
    assert response.status_code == missing.status_code == 404
    assert response.json() == missing.json(), "跨 owner 与不存在必须不可区分"


def test_thread_list_and_manual_creation(env) -> None:
    created = env.client.post("/api/threads", json={"title": "我的会话"}, headers=HEAD)
    assert created.status_code == 200
    thread_id = created.json()["thread_id"]
    listed = env.client.get("/api/threads", headers=HEAD).json()["threads"]
    assert [t["thread_id"] for t in listed] == [thread_id]
    assert listed[0]["title"] == "我的会话"
    messages = env.client.get(f"/api/threads/{thread_id}/messages", headers=HEAD).json()
    assert messages["messages"] == []


@pytest.mark.parametrize(
    "payload",
    [
        {"question": "   "},
        {"question": AQ_001_QUESTION, "session_id": "s", "answer": "x"},
        {"question": AQ_001_QUESTION, "session_id": "s", "answer": "x", "expected_version": 1},
    ],
)
def test_bad_ask_input_is_400(env, payload) -> None:
    response = env.client.post("/api/ask", json=payload, headers=HEAD)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INPUT_INVALID"


def test_reply_requires_session_of_the_same_thread(env) -> None:
    first = _ask(env).json()
    other = env.client.post("/api/threads", json={}, headers=HEAD).json()["thread_id"]
    response = env.client.post(
        "/api/ask",
        json={
            "thread_id": other,
            "session_id": first["session_id"],
            "answer": "B001",
            "expected_version": first["version"],
        },
        headers=HEAD,
    )
    assert response.status_code == 404
    assert env.chat.messages("head-office", other) == ()


def test_reply_with_stale_version_is_409(env) -> None:
    first = _ask(env).json()
    response = env.client.post(
        "/api/ask",
        json={
            "thread_id": first["thread_id"],
            "session_id": first["session_id"],
            "answer": "B001",
            "expected_version": first["version"] + 5,
        },
        headers=HEAD,
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "SESSION_VERSION_CONFLICT"


def test_invalid_payload_type_uses_own_error_shape(env) -> None:
    response = env.client.post(
        "/api/ask", json={"question": AQ_001_QUESTION, "expected_version": "abc"}, headers=HEAD
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INPUT_INVALID"


def test_cross_request_reply_completes_and_answers(env) -> None:
    """跨请求补答的正例：两次独立 HTTP 请求，第二次靠 expected_version 接上第一次。"""
    clarification = env.service.clarification
    # replay 的 cassette 按步分文件，所以分步换 LLM（与 demo_session 一致）；
    # 真实模型不需要这一步，被测的是会话与 HTTP 边界。
    clarification.llm = ReplayLLM(SS002_START, inner=None, strict=True, autosave=False)
    first = env.client.post("/api/ask", json={"question": SS002_QUESTION}, headers=HEAD).json()
    assert first["kind"] == "clarification"
    assert first["status"] == "awaiting_slot"
    assert first["result"] is None
    assert first["clarification"]["slot"] == "metric"
    assert env.audit.runs() == (), "等待澄清不打开业务库，也不写运行审计"

    clarification.llm = ReplayLLM(SS002_REPLY, inner=None, strict=True, autosave=False)
    second = env.client.post(
        "/api/ask",
        json={
            "thread_id": first["thread_id"],
            "session_id": first["session_id"],
            "answer": "贷款余额",
            "expected_version": first["version"],
        },
        headers=HEAD,
    ).json()
    assert second["kind"] == "answer"
    assert second["session_id"] == first["session_id"]
    assert second["thread_id"] == first["thread_id"]
    assert second["version"] == first["version"] + 1
    assert second["result"]["rows"]

    messages = env.chat.messages("head-office", first["thread_id"])
    assert [m.kind for m in messages] == ["question", "clarification", "question", "answer"]
    assert {m.session_id for m in messages} == {first["session_id"]}
    runs = env.audit.runs()
    assert [r.run.status for r in runs] == ["answered"]
    assert messages[-1].run_id == runs[0].run_id


def test_reopening_a_thread_restores_the_conversation(env) -> None:
    """重开会话可恢复：新建客户端后从历史消息重建对话，不靠内存状态。"""
    body = _ask(env).json()
    reopened = TestClient(env.client.app)
    listed = reopened.get("/api/threads", headers=HEAD).json()["threads"]
    assert [t["thread_id"] for t in listed] == [body["thread_id"]]
    history = reopened.get(f"/api/threads/{body['thread_id']}/messages", headers=HEAD).json()
    assert [m["kind"] for m in history["messages"]] == ["question", "answer"]
    assert history["messages"][0]["content"] == AQ_001_QUESTION
    assert history["thread"]["title"]


def test_l2_restatement_can_resume_through_http(env) -> None:
    initial = {
        "metrics": ["贷款余额"],
        "time": {"grain": "month_end", "points": ["2026-04-30"]},
        "top_n": 2,
        "unresolved": [],
    }
    revised = {key: value for key, value in initial.items() if key != "top_n"}
    llm = FakeLLM([json.dumps(initial), json.dumps(revised)])
    env.service.clarification.llm = llm
    response = _ask(env)
    assert response.status_code == 200
    first = response.json()
    assert (first["kind"], first["status"], first["rounds_used"]) == ("clarification", "awaiting_question", 1)
    assert first["clarification"]["reason"] == "restate"
    assert first["clarification"]["slot"] is None
    assert "排名" in first["message"] and "完整问题" in first["message"]
    assert len(llm.calls) == 1
    runs = env.audit.runs(first["session_id"])
    assert [(entry.run.status, entry.run.note, entry.run.sql_digest) for entry in runs] == [
        ("clarified", "TOPN_DIMENSION_REQUIRED", "")
    ]

    stored = env.client.get(f"/api/sessions/{first['session_id']}", headers=HEAD).json()
    assert stored["version"] == first["version"]
    assert stored["clarification"]["reason"] == "restate"
    request = {
        "thread_id": first["thread_id"],
        "session_id": first["session_id"],
        "answer": AQ_001_QUESTION,
        "expected_version": first["version"],
    }
    reply = env.client.post("/api/ask", json=request, headers=HEAD)
    assert reply.status_code == 200
    assert reply.json()["kind"] == "answer"
    assert reply.json()["result"]["rows"] == [[20_210_000]]
    assert len(llm.calls) == 2
    assert json.loads(llm.calls[-1].last_user_content)["question"] == AQ_001_QUESTION
