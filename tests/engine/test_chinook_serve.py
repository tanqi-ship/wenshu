"""Chinook `--domain chinook` 的真实 PostgreSQL HTTP 闭环。

默认跳过；显式提供 WENSHU_CHINOOK_DATABASE_URL 后运行。测试自行构造
物理目录并按同一治理门禁发布 chinook-v1，不依赖本地 build/ 产物。
"""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from scripts.bootstrap_chinook import bootstrap
from scripts.serve import (
    CHINOOK_BOUNDARY_QUESTION,
    CHINOOK_CLARIFY_QUESTION,
    CHINOOK_GROUP_QUESTION,
    CHINOOK_SALES_QUESTION,
    build_chinook_app,
)
from tests.engine.test_chinook_catalog import CATALOG_V3_FILE, make_physical

ROOT = Path(__file__).resolve().parents[2]
CATALOG_FILE = ROOT / "fixtures/chinook/catalog.yaml"
CATALOG_V2_FILE = ROOT / "fixtures/chinook/catalog_v2.yaml"
DSN_ENV = "WENSHU_CHINOOK_DATABASE_URL"
DSN = os.environ.get(DSN_ENV, "").strip()
pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(not DSN, reason=f"未提供 {DSN_ENV}；真实 PostgreSQL 未运行"),
]


@pytest.fixture
def chinook(tmp_path, pg_platform_url):
    yield from _build(tmp_path, CATALOG_FILE, pg_platform_url=pg_platform_url)


@pytest.fixture
def chinook_v2(tmp_path, pg_platform_url):
    yield from _build(tmp_path, CATALOG_V2_FILE, "chinook-v2", pg_platform_url=pg_platform_url)


def _build(tmp_path, catalog_file: Path, revision: str = "chinook-v1", *, pg_platform_url: str):
    database = tmp_path / "catalog.sqlite"
    make_physical(database, target=pg_platform_url)
    assert bootstrap(database, catalog_file, revision, target=pg_platform_url) == 0
    app_db = tmp_path / "app.sqlite"
    session_db = tmp_path / "session.sqlite"
    app = build_chinook_app(
        catalog_db=database,
        app_db=app_db,
        session_db=session_db,
        dsn=DSN,
        control_url=pg_platform_url,
    )
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client,
            app=app,
            catalog_db=database,
            app_db=app_db,
            session_db=session_db,
            control_url=pg_platform_url,
        )


def ask(client: TestClient, principal: str, question: str, **extra) -> dict:
    response = client.post(
        "/api/ask",
        headers={"X-Principal": principal},
        json={"question": question, "debug": True, **extra},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_chinook_principals_and_demo_are_domain_specific(chinook) -> None:
    principals = chinook.client.get("/api/principals").json()["principals"]
    assert [item["principal_id"] for item in principals] == [
        "chinook-manager",
        "chinook-no-access",
        "chinook-us",
    ]
    assert all(item["principal_id"] != "head-office" for item in principals)
    demo = chinook.client.get("/api/demo").json()
    assert demo["domain"] == "chinook"
    assert demo["catalog_revision"] == "chinook-v1"
    assert any(item["question"] == CHINOOK_SALES_QUESTION for item in demo["questions"])


def test_manager_country_restricted_and_no_access(chinook) -> None:
    manager = ask(chinook.client, "chinook-manager", CHINOOK_SALES_QUESTION)
    assert manager["kind"] == "answer"
    assert manager["result"]["rows"] == [["2328.60"]]

    restricted = ask(chinook.client, "chinook-us", CHINOOK_SALES_QUESTION)
    assert restricted["kind"] == "answer"
    assert restricted["result"]["rows"] == [["523.06"]]
    sql = restricted["debug"]["sql"]
    assert "customer" in sql
    assert "t2.country = 'USA'" in sql

    denied = ask(chinook.client, "chinook-no-access", CHINOOK_SALES_QUESTION)
    assert denied["kind"] == "rejection"
    assert "权限" in denied["message"]


def test_group_boundary_and_clarification_flow(chinook) -> None:
    group = ask(chinook.client, "chinook-manager", CHINOOK_GROUP_QUESTION)
    assert group["kind"] == "answer"
    rows = group["result"]["rows"]
    assert len(rows) == 24
    assert sum(Decimal(row[1]) for row in rows) == Decimal("2328.60")

    boundary = ask(chinook.client, "chinook-manager", CHINOOK_BOUNDARY_QUESTION)
    assert boundary["result"]["rows"] == [["1.99"]]

    started = ask(chinook.client, "chinook-manager", CHINOOK_CLARIFY_QUESTION)
    assert started["kind"] == "clarification"
    assert "起止范围" in started["message"]
    replied = ask(
        chinook.client,
        "chinook-manager",
        "",
        thread_id=started["thread_id"],
        session_id=started["session_id"],
        answer="2021年1月1日至2025年12月31日",
        expected_version=started["version"],
    )
    assert replied["kind"] == "answer"
    assert replied["result"]["rows"] == [["2328.60"]]


def test_chat_history_is_isolated_by_principal(chinook) -> None:
    ask(chinook.client, "chinook-manager", CHINOOK_SALES_QUESTION)
    ask(chinook.client, "chinook-us", CHINOOK_SALES_QUESTION)
    manager_threads = chinook.client.get("/api/threads", headers={"X-Principal": "chinook-manager"}).json()[
        "threads"
    ]
    us_threads = chinook.client.get("/api/threads", headers={"X-Principal": "chinook-us"}).json()["threads"]
    assert len(manager_threads) == 1
    assert len(us_threads) == 1
    assert manager_threads[0]["thread_id"] != us_threads[0]["thread_id"]


def test_governance_publish_rollback_and_restart(chinook) -> None:
    ask(chinook.client, "chinook-manager", CHINOOK_SALES_QUESTION)
    threads = chinook.client.get("/api/threads", headers={"X-Principal": "chinook-manager"}).json()["threads"]
    thread_id = threads[0]["thread_id"]

    catalog = chinook.client.get("/api/catalog", headers={"X-Principal": "chinook-manager"}).json()
    document = catalog["document"]
    document["revision"] = "chinook-v2"
    draft = chinook.client.post(
        "/api/drafts",
        headers={"X-Principal": "chinook-manager"},
        json={"draft_id": "chinook-v2", "document": document},
    )
    assert draft.status_code == 200, draft.text
    validated = chinook.client.post(
        "/api/drafts/chinook-v2/validate", headers={"X-Principal": "chinook-manager"}
    )
    assert validated.status_code == 200, validated.text
    published = chinook.client.post(
        "/api/drafts/chinook-v2/publish",
        headers={"X-Principal": "chinook-manager"},
        json={"revision": "chinook-v2"},
    )
    assert published.status_code == 200, published.text
    assert chinook.app.state.active_query[1] == "chinook-v2"
    after_publish = ask(chinook.client, "chinook-manager", CHINOOK_SALES_QUESTION)
    assert after_publish["result"]["rows"] == [["2328.60"]]

    rollback = chinook.client.post(
        "/api/rollback",
        headers={"X-Principal": "chinook-manager"},
        json={"to_revision": "chinook-v1"},
    )
    assert rollback.status_code == 200, rollback.text
    assert chinook.app.state.active_query[1] == "chinook-v1"
    after_rollback = ask(chinook.client, "chinook-manager", CHINOOK_SALES_QUESTION)
    assert after_rollback["result"]["rows"] == [["2328.60"]]

    restarted = build_chinook_app(
        catalog_db=chinook.catalog_db,
        app_db=chinook.app_db,
        session_db=chinook.session_db,
        dsn=DSN,
        control_url=chinook.control_url,
    )
    with TestClient(restarted) as client:
        history = client.get("/api/threads", headers={"X-Principal": "chinook-manager"}).json()["threads"]
        assert any(item["thread_id"] == thread_id for item in history)


def test_restricted_principal_cannot_govern(chinook) -> None:
    response = chinook.client.get("/api/catalog", headers={"X-Principal": "chinook-us"})
    assert response.status_code == 403


def test_v2_catalog_replays_through_the_second_cassette(chinook_v2) -> None:
    """新增销售代表维度会改变 L1 的目录 JSON：v2 目录必须命中 demo_v2.json。"""
    demo = chinook_v2.client.get("/api/demo").json()
    assert demo["catalog_revision"] == "chinook-v2"
    answer = ask(chinook_v2.client, "chinook-manager", CHINOOK_SALES_QUESTION)
    assert answer["result"]["rows"] == [["2328.60"]]
    group = ask(chinook_v2.client, "chinook-manager", CHINOOK_GROUP_QUESTION)
    assert len(group["result"]["rows"]) == 24


@pytest.fixture
def chinook_v3(tmp_path):
    yield from _build(tmp_path, CATALOG_V3_FILE, "chinook-v3")


def test_v3_replays_existing_answers_and_time_reply(chinook_v3) -> None:
    client = chinook_v3.client
    manager = "chinook-manager"
    assert client.get("/api/demo").json()["catalog_revision"] == "chinook-v3"
    assert ask(client, manager, CHINOOK_SALES_QUESTION)["result"]["rows"] == [["2328.60"]]
    assert len(ask(client, manager, CHINOOK_GROUP_QUESTION)["result"]["rows"]) == 24
    assert ask(client, manager, CHINOOK_BOUNDARY_QUESTION)["result"]["rows"] == [["1.99"]]
    started = ask(client, manager, CHINOOK_CLARIFY_QUESTION)
    assert started["kind"] == "clarification"
    reply = ask(
        client,
        manager,
        "",
        thread_id=started["thread_id"],
        session_id=started["session_id"],
        answer="2021年1月1日至2025年12月31日",
        expected_version=started["version"],
    )
    assert reply["result"]["rows"] == [["2328.60"]]
