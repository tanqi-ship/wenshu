"""语义治理端点（M7b 批次 1）。

核心验收：从 HTTP 提交 → 校验 → 发布一项语义改动，**聊天侧立刻以新版本出数**，
回滚可复现旧结果；校验失败不改动当前版本；治理权限与查询权限分开。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.engine.audit import AuditStore
from app.engine.chat import ChatStore
from app.engine.clarify.session import ClarificationService, PgSessionStore
from app.engine.execution import SQLiteExecutor
from app.engine.principals import demo_principals
from app.engine.query import QueryService
from app.engine.semantic.bank_mini import TABLE
from app.engine.semantic.governance import SemanticGovernance
from app.engine.semantic.loading import load_runtime_catalogs
from app.engine.semantic.physical import PgPhysicalRepository
from app.engine.semantic.repository import PgSemanticRepository
from app.platform_db.namespace import namespace_for_locator
from scripts.bootstrap_demo import bootstrap
from scripts.demo_query import AQ_001_QUESTION
from scripts.seed_sqlite_business import seed_business
from scripts.serve import DEFAULT_CASSETTES, SS002_ANSWER, SS002_QUESTION, CassetteChain

HEAD = {"X-Principal": "head-office"}
B001 = {"X-Principal": "branch-b001"}
NONE = {"X-Principal": "no-access"}
V1 = "bank-mini-v1"
V2 = "bank-mini-v2"


@pytest.fixture
def env(tmp_path, pg_platform_engine):
    business = tmp_path / "business.db"
    seed_business(business)
    catalog_db = tmp_path / "catalog.sqlite"
    cat_ns = namespace_for_locator(catalog_db)
    assert bootstrap(catalog_db, target=pg_platform_engine) == 0
    catalogs = load_runtime_catalogs(catalog_db, target=pg_platform_engine)
    governance = SemanticGovernance(
        PgSemanticRepository(pg_platform_engine, namespace=cat_ns),
        PgPhysicalRepository(pg_platform_engine, namespace=cat_ns),
        source_id="demo-domain",
    )
    chat = ChatStore(pg_platform_engine, namespace="api-gov-test")
    chat.initialize()
    audit = AuditStore(pg_platform_engine, namespace="api-gov-test")
    audit.initialize()
    service = QueryService(
        ClarificationService(
            store=PgSessionStore(pg_platform_engine, namespace="api-gov-test"),
            llm=CassetteChain(DEFAULT_CASSETTES),
            max_rounds=2,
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
        governance=governance,
    )
    return SimpleNamespace(client=TestClient(app), app=app, governance=governance, catalog_db=catalog_db)


def _ask(env, question=AQ_001_QUESTION, headers=HEAD):
    return env.client.post("/api/ask", json={"question": question}, headers=headers).json()


def _amount(env, headers=HEAD):
    body = _ask(env, headers=headers)
    assert body["kind"] == "answer", body
    return body["result"]["rows"][0][0]


def _doubled_document(env, draft_id="d2"):
    """取当前文档，把**每个**指标的公式乘 2。

    刻意只改公式：`business_context` 只含 name/synonyms/unit，不含 formula，
    所以 prompt 不变、cassette 仍命中，而结果金额真的翻倍——这才能证明换版生效。
    改全部而不是 metrics[0]：AQ-001 问的是 loan_balance，而首位是 npl_balance。
    """
    document = env.client.get("/api/catalog", headers=HEAD).json()["document"]
    for metric in document["metrics"]:
        metric["formula"] = f"{metric['formula']} * 2"
    return {**document, "revision": draft_id, "source": "test", "note": "公式乘 2"}


def _save(env, document, draft_id="d2"):
    return env.client.post("/api/drafts", json={"draft_id": draft_id, "document": document}, headers=HEAD)


# --- 治理权限 ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/catalog"),
        ("get", "/api/revisions"),
        ("get", "/api/diff?before=a&after=b"),
        ("get", "/api/drafts"),
        ("get", "/api/drafts/d2"),
        ("post", "/api/drafts"),
        ("post", "/api/drafts/d2/validate"),
        ("post", "/api/drafts/d2/publish"),
        ("post", "/api/rollback"),
    ],
)
def test_governance_endpoints_require_governance_right(env, method, path) -> None:
    """能查数不等于能改口径。已识别但无权是 403，未识别才是 401。"""
    call = getattr(env.client, method)
    kwargs = {"headers": B001}
    if method == "post":
        kwargs["json"] = {}
    forbidden = call(path, **kwargs)
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "GOVERNANCE_FORBIDDEN"
    anonymous = call(path, headers={"X-Principal": "intruder"}, **({"json": {}} if method == "post" else {}))
    assert anonymous.status_code == 401


def test_no_access_principal_cannot_govern_even_though_recognized(env) -> None:
    response = env.client.get("/api/revisions", headers=NONE)
    assert response.status_code == 403


# --- 读端点 -----------------------------------------------------------------


def test_catalog_endpoint_returns_current_document(env) -> None:
    body = env.client.get("/api/catalog", headers=HEAD).json()
    assert body["revision"] == V1
    assert body["current"] == V1
    assert body["content_hash"]
    assert body["document"]["revision"] == V1
    assert body["document"]["metrics"]


def test_revisions_marks_the_current_one(env) -> None:
    body = env.client.get("/api/revisions", headers=HEAD).json()
    assert body["current"] == V1
    assert [r["revision"] for r in body["revisions"]] == [V1]
    assert body["revisions"][0]["is_current"] is True
    assert body["revisions"][0]["was_published"] is True


def test_unknown_revision_is_404(env) -> None:
    response = env.client.get("/api/catalog?revision=nope", headers=HEAD)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "REVISION_NOT_FOUND"


# --- 草稿 -------------------------------------------------------------------


def test_draft_roundtrip_keeps_the_submitted_document(env) -> None:
    document = _doubled_document(env)
    saved = _save(env, document)
    assert saved.status_code == 200
    assert saved.json()["content_hash"]
    read = env.client.get("/api/drafts/d2", headers=HEAD).json()
    # save_draft 把 source 固定为 "draft"（服务端标记草稿来源），其余与提交一致。
    assert read["document"] == {**document, "source": "draft"}
    # bootstrap 已经留了一份 demo-domain 草稿；drafts() 按 draft_id 排序。
    assert env.client.get("/api/drafts", headers=HEAD).json()["drafts"] == ["d2", "demo-domain"]


def test_document_revision_must_match_draft_id(env) -> None:
    document = _doubled_document(env, draft_id="d2")
    response = _save(env, {**document, "revision": "别的"}, draft_id="d2")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "DRAFT_INVALID"


def test_unknown_key_is_rejected_with_path(env) -> None:
    document = _doubled_document(env)
    document["metrics"][0]["extra"] = 1
    response = _save(env, document)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "DOCUMENT_UNKNOWN_KEY"
    assert response.json()["error"]["path"]


def test_missing_draft_is_404(env) -> None:
    assert env.client.get("/api/drafts/nope", headers=HEAD).status_code == 404


# --- 校验与发布 -------------------------------------------------------------


def test_validate_reports_ok_for_a_good_draft(env) -> None:
    _save(env, _doubled_document(env))
    body = env.client.post("/api/drafts/d2/validate", headers=HEAD).json()
    assert body["ok"] is True
    assert body["issues"] == []
    assert body["content_hash"]


def test_validate_lists_problems_without_raising(env) -> None:
    document = _doubled_document(env)
    document["metrics"][0]["formula"] = "SUM(不存在的列)"
    _save(env, document)
    body = env.client.post("/api/drafts/d2/validate", headers=HEAD).json()
    assert body["ok"] is False
    assert body["issues"]
    assert body["issues"][0]["code"]
    assert body["issues"][0]["render"]


def test_failed_publish_keeps_current_revision_and_returns_issues(env) -> None:
    document = _doubled_document(env)
    document["metrics"][0]["formula"] = "SUM(不存在的列)"
    _save(env, document)
    response = env.client.post("/api/drafts/d2/publish", json={"revision": V2}, headers=HEAD)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_FAILED"
    assert error["issues"]
    assert env.governance.current_revision() == V1
    assert V2 not in env.governance.repository.revisions()
    # 聊天侧仍用旧口径。
    assert env.client.get("/api/catalog", headers=HEAD).json()["current"] == V1


def test_publish_then_chat_answers_with_the_new_revision(env) -> None:
    """M7b 验收核心：发布后聊天侧立刻以新版本出数，且数字真的变了。"""
    before = _amount(env)
    _save(env, _doubled_document(env))
    assert env.client.post("/api/drafts/d2/validate", headers=HEAD).json()["ok"]
    published = env.client.post(
        "/api/drafts/d2/publish", json={"revision": V2, "note": "公式乘 2"}, headers=HEAD
    )
    assert published.status_code == 200
    assert published.json()["current"] == V2
    body = _ask(env)
    assert body["catalog_revision"] == V2
    after = body["result"]["rows"][0][0]
    assert float(after) == pytest.approx(float(before) * 2), "口径必须真的变了"
    assert env.app.state.active_query[1] == V2


def test_rollback_reproduces_the_old_number(env) -> None:
    before = _amount(env)
    _save(env, _doubled_document(env))
    env.client.post("/api/drafts/d2/publish", json={"revision": V2}, headers=HEAD)
    assert float(_amount(env)) == pytest.approx(float(before) * 2)
    rolled = env.client.post("/api/rollback", json={"to_revision": V1, "reason": "口径回退"}, headers=HEAD)
    assert rolled.status_code == 200
    assert rolled.json()["current"] == V1
    body = _ask(env)
    assert body["catalog_revision"] == V1
    assert float(body["result"]["rows"][0][0]) == pytest.approx(float(before))


def test_old_session_asks_for_restart_after_publish(env) -> None:
    """旧会话续轮时由澄清层给出 restart_required，治理端点不去改会话。"""
    first = env.client.post("/api/ask", json={"question": SS002_QUESTION}, headers=HEAD).json()
    assert first["kind"] == "clarification"
    _save(env, _doubled_document(env))
    env.client.post("/api/drafts/d2/publish", json={"revision": V2}, headers=HEAD)
    reply = env.client.post(
        "/api/ask",
        json={
            "thread_id": first["thread_id"],
            "session_id": first["session_id"],
            "answer": SS002_ANSWER,
            "expected_version": first["version"],
        },
        headers=HEAD,
    ).json()
    assert reply["status"] == "restart_required"
    assert reply["kind"] == "error"
    assert reply["result"] is None


# --- 差异与冲突 -------------------------------------------------------------


def test_diff_endpoint_reports_the_formula_change(env) -> None:
    _save(env, _doubled_document(env))
    env.client.post("/api/drafts/d2/publish", json={"revision": V2}, headers=HEAD)
    body = env.client.get(f"/api/diff?before={V1}&after={V2}", headers=HEAD).json()
    assert body["semantic_identical"] is False
    assert body["changes"][0]["namespace"] == "metrics"
    assert body["changes"][0]["fields"] == ["formula"]
    assert body["lines"]


def test_diff_of_identical_revisions_is_empty(env) -> None:
    body = env.client.get(f"/api/diff?before={V1}&after={V1}", headers=HEAD).json()
    assert body["semantic_identical"] is True
    assert body["changes"] == []
    assert body["lines"] == []


def test_republishing_same_revision_with_different_content_is_409(env) -> None:
    _save(env, _doubled_document(env))
    response = env.client.post("/api/drafts/d2/publish", json={"revision": V1}, headers=HEAD)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "REVISION_IMMUTABLE"
    assert env.governance.current_revision() == V1


def test_changed_draft_cannot_be_published_with_old_hash(env) -> None:
    document = _doubled_document(env)
    old_hash = _save(env, document).json()["content_hash"]
    document["metrics"][0]["formula"] += " * 3"
    new_hash = _save(env, document).json()["content_hash"]
    assert old_hash != new_hash
    url = "/api/drafts/d2/publish"
    response = env.client.post(url, json={"revision": V2, "expected_content_hash": old_hash}, headers=HEAD)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "DRAFT_CHANGED"
    assert env.governance.current_revision() == V1
    assert V2 not in env.governance.repository.revisions()
    retry = env.client.post(url, json={"revision": V2, "expected_content_hash": new_hash}, headers=HEAD)
    assert retry.status_code == 200
    assert retry.json()["content_hash"] == new_hash


def test_rollback_to_never_published_revision_is_404(env) -> None:
    env.governance.repository.publish("v9", env.governance.current_catalog())
    versions = env.client.get("/api/revisions", headers=HEAD).json()["revisions"]
    v9 = next(item for item in versions if item["revision"] == "v9")
    assert v9["was_published"] is False
    response = env.client.post("/api/rollback", json={"to_revision": "v9"}, headers=HEAD)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "REVISION_NOT_PUBLISHED"


def test_rollback_to_current_revision_is_409(env) -> None:
    response = env.client.post("/api/rollback", json={"to_revision": V1}, headers=HEAD)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "ROLLBACK_NO_OP"


# --- 批次 4：整份文档往返一致（语义配置页的后端契约） -------------------------


def test_full_document_round_trip_is_stable(env) -> None:
    """/api/catalog 的文档 → 保存为草稿 → 读回：除修订元数据外逐字段一致。

    语义配置页（frontend/semantics.html）以整份文档为单位读写草稿，
    页面不新增后端契约，靠这条回归保证"读出的文档存回去再读"不会漂移。
    ``revision`` 与 ``source`` 是保存动作本身要写的元数据（草稿标识与
    保存者），不算漂移。
    """
    document = env.client.get("/api/catalog", headers=HEAD).json()["document"]
    draft_id = "round-trip"
    assert _save(env, {**document, "revision": draft_id}, draft_id).status_code == 200
    reloaded = env.client.get(f"/api/drafts/{draft_id}", headers=HEAD).json()["document"]
    assert reloaded == {**document, "revision": draft_id, "source": "draft"}


def test_catalog_document_round_trips_through_draft_without_extra_keys(env) -> None:
    """文档往返不引入未知键：from_document 严格键集校验兜底（DOCUMENT_UNKNOWN_KEY = 400）。"""
    document = env.client.get("/api/catalog", headers=HEAD).json()["document"]
    tampered = {**document, "metrics": [{**document["metrics"][0], "formulaaa": "1"}]}
    response = _save(env, {**tampered, "revision": "bad-keys"}, "bad-keys")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "DOCUMENT_UNKNOWN_KEY"
