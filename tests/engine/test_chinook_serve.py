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

from app.engine.semantic.physical import (
    DataSource,
    PhysicalColumn,
    PhysicalKey,
    PhysicalTable,
    RelationEvidence,
    SqlitePhysicalRepository,
)
from scripts.bootstrap_chinook import SOURCE_ID, bootstrap
from scripts.serve import (
    CHINOOK_BOUNDARY_QUESTION,
    CHINOOK_CLARIFY_QUESTION,
    CHINOOK_GROUP_QUESTION,
    CHINOOK_SALES_QUESTION,
    build_chinook_app,
)

ROOT = Path(__file__).resolve().parents[2]
CATALOG_FILE = ROOT / "fixtures/chinook/catalog.yaml"
CATALOG_V2_FILE = ROOT / "fixtures/chinook/catalog_v2.yaml"
DSN_ENV = "WENSHU_CHINOOK_DATABASE_URL"
DSN = os.environ.get(DSN_ENV, "").strip()
pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(not DSN, reason=f"未提供 {DSN_ENV}；真实 PostgreSQL 未运行"),
]


def _tables() -> tuple[PhysicalTable, ...]:
    return (
        PhysicalTable(
            "public",
            "invoice",
            (
                PhysicalColumn("invoice_id", "integer", False),
                PhysicalColumn("customer_id", "integer", False),
                PhysicalColumn("invoice_date", "timestamp without time zone", False),
                PhysicalColumn("total", "numeric", False),
            ),
        ),
        PhysicalTable(
            "public",
            "customer",
            (
                PhysicalColumn("customer_id", "integer", False),
                PhysicalColumn("country", "character varying", True),
                PhysicalColumn("city", "character varying", True),
                PhysicalColumn("last_name", "character varying", False),
                PhysicalColumn("support_rep_id", "integer", True),
            ),
        ),
        PhysicalTable(
            "public",
            "employee",
            (
                PhysicalColumn("employee_id", "integer", False),
                PhysicalColumn("last_name", "character varying", False),
            ),
        ),
    )


def _keys() -> tuple[PhysicalKey, ...]:
    return (
        PhysicalKey("invoice", "invoice_pkey", "primary", ("invoice_id",), "public"),
        PhysicalKey("customer", "customer_pkey", "primary", ("customer_id",), "public"),
        PhysicalKey("employee", "employee_pkey", "primary", ("employee_id",), "public"),
    )


def _evidence() -> tuple[RelationEvidence, ...]:
    return (
        RelationEvidence(
            "invoice",
            "customer_id",
            "customer",
            "customer_id",
            True,
            59,
            "scanned FK",
            left_schema="public",
            right_schema="public",
        ),
        RelationEvidence(
            "customer",
            "support_rep_id",
            "employee",
            "employee_id",
            True,
            8,
            "scanned FK",
            left_schema="public",
            right_schema="public",
        ),
    )


@pytest.fixture
def chinook(tmp_path):
    yield from _build(tmp_path, CATALOG_FILE)


@pytest.fixture
def chinook_v2(tmp_path):
    yield from _build(tmp_path, CATALOG_V2_FILE, "chinook-v2")


def _build(tmp_path, catalog_file: Path, revision: str = "chinook-v1"):
    database = tmp_path / "catalog.sqlite"
    physical = SqlitePhysicalRepository(database)
    physical.register_source(
        DataSource(
            source_id=SOURCE_ID,
            name="Chinook",
            kind="postgresql",
            dialect="postgresql",
            default_schema="public",
        )
    )
    physical.save_scan(SOURCE_ID, _tables(), keys=_keys(), evidence=_evidence())
    assert bootstrap(database, catalog_file, revision) == 0
    app_db = tmp_path / "app.sqlite"
    session_db = tmp_path / "session.sqlite"
    app = build_chinook_app(
        catalog_db=database,
        app_db=app_db,
        session_db=session_db,
        dsn=DSN,
    )
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client,
            app=app,
            catalog_db=database,
            app_db=app_db,
            session_db=session_db,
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
