"""启动脚本与聊天页（M7a 批次 3）。

重点：回放链能覆盖多份 cassette 而不写脏它们、页面与演示提示可用、
重开线程后能取回版本继续补答（浏览器验收的 HTTP 等价路径）。
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.engine.audit import AuditStore
from app.engine.chat import ChatStore
from app.engine.semantic.bank_mini import semantic_catalog
from app.engine.understanding.context import build_messages
from app.llm.fake import FakeLLM
from app.llm.protocol import Message
from app.llm.replay import ReplayMiss
from app.platform_db.namespace import namespace_for_locator
from scripts import serve
from scripts.demo_agent import QUESTION as AGENT_QUESTION
from scripts.demo_query import AQ_001_QUESTION
from scripts.serve import (
    DEFAULT_CASSETTES,
    SS002_ANSWER,
    SS002_QUESTION,
    CassetteChain,
    build_app,
)

HEAD = {"X-Principal": "head-office"}
B001 = {"X-Principal": "branch-b001"}


@pytest.fixture
def env(tmp_path, pg_platform_url):
    paths = {
        "catalog_db": tmp_path / "catalog.sqlite",
        "app_db": tmp_path / "app.sqlite",
        "session_db": tmp_path / "session.sqlite",
        "business_db": tmp_path / "business.sqlite",
        "control_url": pg_platform_url,
    }
    app = build_app(**paths)
    return SimpleNamespace(client=TestClient(app), app=app, **paths)


# --- 回放链 -----------------------------------------------------------------


def test_chain_answers_across_cassettes() -> None:
    """一次澄清会话的 start 与 reply 分录在不同文件，链要都能命中。"""
    chain = CassetteChain(DEFAULT_CASSETTES)
    first = asyncio.run(chain.complete(build_messages(SS002_QUESTION, semantic_catalog())))
    assert first.text
    assert first.meta.get("replayed") is True


def test_chain_reports_miss_when_nothing_matches() -> None:
    chain = CassetteChain(DEFAULT_CASSETTES)
    with pytest.raises(ReplayMiss):
        asyncio.run(chain.complete([Message(role="user", content="一个没录过的问题")]))


def test_empty_chain_is_rejected() -> None:
    with pytest.raises(ValueError, match="至少需要一份"):
        CassetteChain([])


def test_cassettes_are_not_written_to(env) -> None:
    before = {path: Path(path).read_bytes() for path in DEFAULT_CASSETTES}
    env.client.post("/api/ask", json={"question": AQ_001_QUESTION}, headers=HEAD)
    env.client.post("/api/ask", json={"question": SS002_QUESTION}, headers=HEAD)
    for path, raw in before.items():
        assert Path(path).read_bytes() == raw, f"{path} 被回放写脏了"


# --- 装配 -------------------------------------------------------------------


def test_business_db_is_seeded_when_missing(env) -> None:
    assert env.business_db.is_file()
    # catalog/app/session 均已收进平台 PG，只把路径当逻辑命名空间定位符，不落 SQLite 文件。
    assert not env.catalog_db.exists()
    assert not env.app_db.exists()
    assert not env.session_db.exists()
    body = env.client.get("/api/demo").json()
    assert body["mode"] == "replay"
    assert body["catalog_revision"] == "bank-mini-v1"
    assert [q["question"] for q in body["questions"]] == [AQ_001_QUESTION, SS002_QUESTION, AGENT_QUESTION]


def test_business_db_must_not_share_file(tmp_path) -> None:
    shared = tmp_path / "same.sqlite"
    with pytest.raises(ValueError, match="业务库必须"):
        build_app(
            catalog_db=tmp_path / "catalog.sqlite",
            app_db=shared,
            session_db=tmp_path / "session.sqlite",
            business_db=shared,
        )


def test_page_is_served(env) -> None:
    response = env.client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    text = response.text
    assert "wenshu" in text
    assert "X-Principal" in text
    # 页面不得自带权限配置：Scope 只能由服务端映射。
    assert "row_policies" not in text
    assert "current_balnc_cny" not in text
    assert "最终生成的 SQL" in text
    assert "执行步骤" in text


def test_page_defaults_to_head_office_and_explains_empty_scope(env) -> None:
    """默认总行身份；单格 NULL 结果提示当前可见范围，而不是直接显示 NULL。"""
    text = env.client.get("/").text
    assert '"head-office"' in text
    assert "当前可见范围内无数据" in text


def test_governance_page_uses_protected_api(env) -> None:
    page = env.client.get("/governance")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert "语义治理" in page.text
    assert "current_balnc_cny" not in page.text
    assert env.client.get("/api/catalog").status_code == 401
    assert env.client.get("/api/catalog", headers=B001).status_code == 403
    assert env.client.get("/api/catalog", headers=HEAD).status_code == 200


def test_pages_come_from_frontend_directory(env) -> None:
    """页面只在根目录 frontend/；旧目录不再提供页面，静态资源未命中时 404。"""
    root = Path(__file__).resolve().parents[2]
    assert (root / "frontend" / "index.html").is_file()
    assert (root / "frontend" / "governance.html").is_file()
    assert (root / "frontend" / "semantics.html").is_file()
    assert not (root / "app" / "api" / "static").exists()
    assert env.client.get("/assets/missing.js").status_code == 404
    assert "语义配置" in env.client.get("/semantics").text


def test_frontend_inline_scripts_are_syntactically_valid() -> None:
    """每个页面的内联 <script> 必须能被 JS 解析器接受。

    页面没有自动化浏览器测试；一个字符串里混进的 `\\n` 字面量曾让
    `/datasources` 整页静默失败而 HTTP 回归全绿（批次 6 全量走查发现）。
    这里用 node --check 做最低限度的语法门禁；没有 node 时跳过。
    """
    import shutil
    import subprocess
    import tempfile

    node = shutil.which("node")
    if node is None:
        pytest.skip("没有 node，跳过内联脚本语法检查")
    root = Path(__file__).resolve().parents[2]
    scripts = {
        page.name: match.group(1)
        for page in (root / "frontend").glob("*.html")
        if (match := re.search(r"<script>(.*?)</script>", page.read_text(encoding="utf-8"), re.S))
    }
    assert scripts, "frontend 下没有找到内联脚本"
    for name, code in scripts.items():
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as handle:
            handle.write(code)
            path = handle.name
        try:
            result = subprocess.run([node, "--check", path], capture_output=True, text=True)
        finally:
            Path(path).unlink(missing_ok=True)
        assert result.returncode == 0, f"{name} 内联脚本语法错误：{result.stderr}"


def test_repeated_build_is_idempotent(env) -> None:
    again = build_app(
        catalog_db=env.catalog_db,
        app_db=env.app_db,
        session_db=env.session_db,
        business_db=env.business_db,
        control_url=env.control_url,
    )
    assert TestClient(again).get("/api/demo").json()["catalog_revision"] == "bank-mini-v1"


def test_governance_publish_diff_and_rollback_survive_restart(env) -> None:
    def ask(client):
        response = client.post("/api/ask", json={"question": AQ_001_QUESTION}, headers=HEAD)
        assert response.status_code == 200, response.text
        body = response.json()
        return body["catalog_revision"], float(body["result"]["rows"][0][0])

    def restart():
        return TestClient(
            build_app(
                catalog_db=env.catalog_db,
                app_db=env.app_db,
                session_db=env.session_db,
                business_db=env.business_db,
                control_url=env.control_url,
            )
        )

    v1, original = ask(env.client)
    document = env.client.get("/api/catalog", headers=HEAD).json()["document"]
    document["revision"] = "demo-domain"
    loan = next(metric for metric in document["metrics"] if metric["code"] == "loan_balance")
    loan["formula"] += " * 2"
    draft_url = "/api/drafts/demo-domain"
    saved = env.client.post(
        "/api/drafts", json={"draft_id": "demo-domain", "document": document}, headers=HEAD
    )
    assert saved.status_code == 200
    report = env.client.post(f"{draft_url}/validate", headers=HEAD).json()
    assert report["ok"]
    v2 = "bank-mini-v2"
    released = env.client.post(
        f"{draft_url}/publish",
        json={"revision": v2, "expected_content_hash": report["content_hash"]},
        headers=HEAD,
    )
    assert released.status_code == 200
    assert env.client.get("/api/demo").json()["catalog_revision"] == v2
    assert ask(env.client) == (v2, original * 2)
    diff = env.client.get("/api/diff", params={"before": v1, "after": v2}, headers=HEAD).json()
    assert diff["changes"] == [
        {"namespace": "metrics", "key": "loan_balance", "kind": "changed", "fields": ["formula"]}
    ]
    restarted = restart()
    assert ask(restarted) == (v2, original * 2)
    assert restarted.get(draft_url, headers=HEAD).json()["document"]["metrics"] == document["metrics"]
    rolled_back = restarted.post("/api/rollback", json={"to_revision": v1}, headers=HEAD)
    assert rolled_back.status_code == 200
    assert restarted.get("/api/demo").json()["catalog_revision"] == v1
    assert ask(restarted) == (v1, original)
    assert ask(restart()) == (v1, original)


# --- 浏览器验收的 HTTP 等价路径 ---------------------------------------------


def test_ask_answers_in_the_served_app(env) -> None:
    body = env.client.post("/api/ask", json={"question": AQ_001_QUESTION}, headers=HEAD).json()
    assert body["kind"] == "answer"
    assert body["result"]["rows"]
    assert body["catalog_revision"] == "bank-mini-v1"
    assert body["execution"] == {"route": "compiler", "catalog_revision": "bank-mini-v1", "steps": []}


def test_clarify_then_reply_across_requests(env) -> None:
    first = env.client.post("/api/ask", json={"question": SS002_QUESTION}, headers=HEAD).json()
    assert first["kind"] == "clarification"
    assert first["clarification"]["slot"] == "metric"
    second = env.client.post(
        "/api/ask",
        json={
            "thread_id": first["thread_id"],
            "session_id": first["session_id"],
            "answer": SS002_ANSWER,
            "expected_version": first["version"],
        },
        headers=HEAD,
    ).json()
    assert second["kind"] == "answer"
    assert second["result"]["rows"]
    messages = env.client.get(f"/api/threads/{first['thread_id']}/messages", headers=HEAD).json()["messages"]
    assert [m["kind"] for m in messages] == ["question", "clarification", "question", "answer"]


def test_reopen_thread_and_continue_reply(env) -> None:
    """重开会话可恢复，且能继续补答：新客户端靠只读会话端点取回 version。"""
    first = env.client.post("/api/ask", json={"question": SS002_QUESTION}, headers=HEAD).json()
    reopened = TestClient(env.app)
    threads = reopened.get("/api/threads", headers=HEAD).json()["threads"]
    assert [t["thread_id"] for t in threads] == [first["thread_id"]]
    history = reopened.get(f"/api/threads/{first['thread_id']}/messages", headers=HEAD).json()["messages"]
    last = history[-1]
    assert last["kind"] == "clarification"
    session = reopened.get(f"/api/sessions/{last['session_id']}", headers=HEAD).json()
    assert session["status"] == "awaiting_slot"
    assert session["version"] == first["version"]
    assert "intent" not in session, "会话端点不得带出业务过滤值"
    done = reopened.post(
        "/api/ask",
        json={
            "thread_id": first["thread_id"],
            "session_id": session["session_id"],
            "answer": SS002_ANSWER,
            "expected_version": session["version"],
        },
        headers=HEAD,
    ).json()
    assert done["kind"] == "answer"
    assert done["version"] == session["version"] + 1


def test_session_endpoint_is_owner_scoped(env) -> None:
    body = env.client.post("/api/ask", json={"question": AQ_001_QUESTION}, headers=HEAD).json()
    mine = env.client.get(f"/api/sessions/{body['session_id']}", headers=HEAD)
    other = env.client.get(f"/api/sessions/{body['session_id']}", headers=B001)
    # 用合法但不存在的 UUID：格式非法会先被输入校验拦成 400，与存在性无关。
    missing = env.client.get(f"/api/sessions/{uuid4()}", headers=B001)
    assert mine.status_code == 200
    assert other.status_code == missing.status_code == 404
    assert other.json() == missing.json()
    malformed = env.client.get("/api/sessions/nope", headers=B001)
    assert malformed.status_code == 400
    assert malformed.json()["error"]["code"] == "SESSION_INPUT_INVALID"


def test_branch_principal_sees_only_own_threads(env) -> None:
    env.client.post("/api/ask", json={"question": AQ_001_QUESTION}, headers=HEAD).json()
    assert env.client.get("/api/threads", headers=B001).json()["threads"] == []


def test_unknown_question_reports_error_without_leaking_prompt(env) -> None:
    """回放未命中属 L1 技术失败；ReplayMiss 的消息带着 prompt 与业务目录，不能回传。"""
    client = TestClient(env.app, raise_server_exceptions=False)
    response = client.post("/api/ask", json={"question": "没录过的问题"}, headers=HEAD)
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "MODEL_UNAVAILABLE"
    text = str(body)
    assert "Traceback" not in text
    assert "cassette" not in text.lower()
    assert "dimensions" not in text, "业务目录不得随错误消息泄出"


def test_audit_and_chat_share_the_pg_namespace(env) -> None:
    env.client.post("/api/ask", json={"question": AQ_001_QUESTION}, headers=HEAD).json()
    ns = namespace_for_locator(env.app_db)
    audit = AuditStore(env.control_url, namespace=ns)
    chat = ChatStore(env.control_url, namespace=ns)
    try:
        assert len(audit.runs()) == 1
        assert len(chat.threads("head-office")) == 1
        record = audit.runs()[0]
        assert "SELECT" not in repr(record) and "current_balnc_cny" not in repr(record)
    finally:
        audit.close()
        chat.close()
    assert not env.app_db.exists() and not env.session_db.exists(), "运行库不再产生平台 SQLite 文件"


def test_agent_route_and_tool_steps_are_visible_to_thread_owner(env) -> None:
    body = env.client.post("/api/ask", json={"question": AGENT_QUESTION, "debug": True}, headers=HEAD).json()
    assert body["kind"] == "clarification"
    assert body["status"] == "awaiting_question"
    assert body["result"] is None and body["debug"] is None
    assert "分组维度" in body["message"] and "完整问题" in body["message"]
    execution = body["execution"]
    assert execution == {
        "route": "agent",
        "catalog_revision": "bank-mini-v1",
        "steps": [
            {"tool": "lookup_semantics", "status": "ok", "code": ""},
            {"tool": "check_intent", "status": "ok", "code": ""},
            {
                "tool": "execute_intent",
                "status": "clarification",
                "code": "INTENT_RESTATEMENT_REQUIRED",
            },
        ],
    }
    path = f"/api/threads/{body['thread_id']}/messages"
    history = env.client.get(path, headers=HEAD).json()
    assert history["messages"][-1]["execution"] == execution
    assert "debug" not in history["messages"][-1]
    assert "result" not in history["messages"][-1]
    assert env.client.get(path, headers=B001).status_code == 404
    denied = env.client.post("/api/ask", json={"question": AGENT_QUESTION}, headers=B001).json()
    assert denied["kind"] == "rejection"
    assert denied["execution"]["steps"] == []


def test_real_mode_cli_uses_configured_client_for_new_question_and_reply(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("WENSHU_LLM_MODE", "fake")
    monkeypatch.setenv("WENSHU_LLM_BASE_URL", "https://test.invalid/v1")
    monkeypatch.setenv("WENSHU_LLM_API_KEY", "test-key")
    monkeypatch.setenv("WENSHU_LLM_MODEL", "test-model")
    new_question = "想知道四月底累计多少不良贷款？"
    followup = "不良贷款余额"
    month_end = {"grain": "month_end", "points": ["2026-04-30"]}
    llm = FakeLLM(
        [
            json.dumps({"metrics": [followup], "time": month_end, "unresolved": []}),
            json.dumps({"metrics": [], "time": month_end, "unresolved": []}),
            json.dumps({"slot": "metric", "status": "filled", "value": [followup], "unresolved": []}),
        ]
    )

    def build_model(settings):
        assert settings.llm_mode == "real"
        assert (settings.llm_model, settings.llm_api_key) == ("test-model", "test-key")
        return llm

    def run_server(app, **kwargs):
        client = TestClient(app)
        assert client.get("/api/demo").json()["mode"] == "real"
        direct = client.post("/api/ask", json={"question": new_question}, headers=HEAD).json()
        assert direct["kind"] == "answer"
        assert direct["result"]["rows"] == [[5450000.0]]
        first = client.post("/api/ask", json={"question": "只问 2026 年四月末"}, headers=HEAD).json()
        assert first["kind"] == "clarification"
        assert first["execution"] is None
        payload = {
            "thread_id": first["thread_id"],
            "session_id": first["session_id"],
            "expected_version": first["version"],
            "answer": followup,
        }
        second = client.post("/api/ask", json=payload, headers=HEAD).json()
        assert second["kind"] == "answer"
        assert second["result"] == direct["result"]
        assert second["execution"]["route"] == "compiler"

    monkeypatch.setattr(serve, "build_llm", build_model)
    monkeypatch.setattr(serve.uvicorn, "run", run_server)
    paths = [
        arg
        for name in ("catalog", "app", "session", "business")
        for arg in (f"--{name}-db", str(tmp_path / f"{name}.sqlite"))
    ]
    assert serve.main(["--llm-mode", "real", *paths]) == 0


def test_product_amount_question_uses_both_filters_and_current_scope(env):
    question = "2026年4月末江北支行小微企业贷款是多少"
    completion = json.dumps(
        {
            "metrics": ["贷款余额"],
            "time": {"grain": "month_end", "points": ["2026-04-30"]},
            "filters": [
                {"dimension": "机构", "value": "江北支行"},
                {"dimension": "产品", "value": "小微企业贷款"},
            ],
            "unresolved": [],
        }
    )
    llm = FakeLLM([completion] * 3)
    client = TestClient(
        build_app(
            catalog_db=env.catalog_db,
            app_db=env.app_db,
            session_db=env.session_db,
            business_db=env.business_db,
            control_url=env.control_url,
            real_llm=llm,
        )
    )
    for headers, rows in ((HEAD, [[1_500_000.0]]), (B001, [[None]])):
        response = client.post("/api/ask", json={"question": question}, headers=headers)
        assert response.status_code == 200
        body = response.json()
        assert body["kind"] == "answer"
        assert body["execution"]["route"] == "compiler"
        assert body["result"]["rows"] == rows
    denied = client.post("/api/ask", json={"question": question}, headers={"X-Principal": "no-access"}).json()
    assert (denied["kind"], denied["message"], denied["result"]) == (
        "rejection",
        "当前权限无法完成该查询。",
        None,
    )
    llm.assert_exhausted()


def test_debug_flag_returns_sql_and_pipeline_steps(env) -> None:
    """调试视图只在显式请求时返回；默认响应仍不带 SQL（ADR-0034）。"""
    question = "2026年4月末江北支行小微企业贷款是多少"
    completion = json.dumps(
        {
            "metrics": ["贷款余额"],
            "time": {"grain": "month_end", "points": ["2026-04-30"]},
            "filters": [
                {"dimension": "机构", "value": "江北支行"},
                {"dimension": "产品", "value": "小微企业贷款"},
            ],
            "unresolved": [],
        }
    )
    llm = FakeLLM([completion, completion])
    client = TestClient(
        build_app(
            catalog_db=env.catalog_db,
            app_db=env.app_db,
            session_db=env.session_db,
            business_db=env.business_db,
            control_url=env.control_url,
            real_llm=llm,
        )
    )
    body = client.post("/api/ask", json={"question": question, "debug": True}, headers=HEAD).json()
    assert body["kind"] == "answer"
    debug = body["debug"]
    assert debug["sql"].startswith("SELECT")
    assert "org_no = 'B002'" in debug["sql"]
    assert "prd_no = 'LP03'" in debug["sql"]
    assert [step["stage"] for step in debug["steps"]] == [
        "understanding",
        "route",
        "compile",
        "validate",
        "execute",
    ]
    intent = json.loads(debug["steps"][0]["detail"])
    assert intent["metrics"] == ["贷款余额"]
    assert [item["value"] for item in intent["filters"]] == ["江北支行", "小微企业贷款"]

    plain = client.post("/api/ask", json={"question": question}, headers=HEAD).json()
    assert plain["debug"] is None
    assert "SELECT" not in json.dumps(plain)
    llm.assert_exhausted()
