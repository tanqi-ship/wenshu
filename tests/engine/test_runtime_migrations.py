"""平台 PG Alembic 统一账本、逻辑组件状态与只读控制面端点（S-1.3）。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.pool import NullPool

from app.engine.chat import ChatStore
from app.engine.clarify.session import PgSessionStore
from app.engine.control.models import DomainRecord
from app.engine.control.repository import ControlRepository
from app.engine.migration import inspect_component
from app.engine.runtime_migrations import inspect_runtime_stores
from app.engine.semantic.physical import (
    PHYSICAL_MIGRATION_SPEC,
    PhysicalCatalogError,
    SqlitePhysicalRepository,
)
from app.platform_db.engine import expected_alembic_heads, make_platform_engine
from app.platform_db.namespace import namespace_for_locator
from scripts.serve import build_app

HEAD = {"X-Principal": "head-office"}
BRANCH = {"X-Principal": "branch-b001"}


def _make_v1_physical(path: Path) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta VALUES ('schema_version', '1');
            CREATE TABLE data_source (
                source_id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL,
                dialect TEXT NOT NULL, default_schema TEXT NOT NULL DEFAULT '', readonly INTEGER NOT NULL DEFAULT 1
            );
            INSERT INTO data_source VALUES ('demo-domain', '演示域', 'fixture', 'sqlite', 'public', 1);
            CREATE TABLE relation_evidence (
                source_id TEXT NOT NULL REFERENCES data_source(source_id),
                left_table TEXT NOT NULL, left_column TEXT NOT NULL,
                right_table TEXT NOT NULL, right_column TEXT NOT NULL,
                right_unique INTEGER NOT NULL, scanned_rows INTEGER NOT NULL DEFAULT 0,
                note TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (source_id, left_table, left_column, right_table, right_column)
            );
            INSERT INTO relation_evidence VALUES ('demo-domain', 'fact', 'org_no', 'dim_org', 'org_no', 1, 6, 'old');
            """
        )


def _pg_tables(engine) -> set[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT table_schema || '.' || table_name FROM information_schema.tables"
                " WHERE table_schema IN ('control', 'catalog', 'runtime', 'vector', 'public')"
            )
        ).scalars()
    return set(rows)


# --- Alembic 统一账本与幂等 -------------------------------------------------


def test_runtime_stores_use_platform_pg_without_sqlite_ledger_or_files(
    tmp_path, pg_platform_url, pg_platform_engine
) -> None:
    catalog_db, app_db, session_db = (
        tmp_path / "catalog.sqlite",
        tmp_path / "app.sqlite",
        tmp_path / "session.sqlite",
    )
    app = build_app(
        catalog_db=catalog_db,
        app_db=app_db,
        session_db=session_db,
        business_db=tmp_path / "business.sqlite",
        control_url=pg_platform_url,
    )
    assert app is not None
    assert not app_db.exists() and not session_db.exists(), "平台应用/会话存储已迁入 PG，不应再建 SQLite 文件"

    tables = _pg_tables(pg_platform_engine)
    assert not ({"public.meta", "control.meta", "runtime.meta", "catalog.meta"} & tables)
    assert "public.alembic_version" in tables
    with pg_platform_engine.connect() as conn:
        version = conn.execute(text("SELECT version_num FROM public.alembic_version")).scalar_one()
    assert version == expected_alembic_heads()[0]

    stores = inspect_runtime_stores(pg_platform_engine)
    assert [item["component"] for item in stores["catalog"]] == [
        "catalog.semantic",
        "catalog.physical",
        "catalog.governance",
    ]
    assert [item["component"] for item in stores["application"]] == ["app.chat", "app.audit"]
    assert [item["component"] for item in stores["session"]] == ["session.store"]
    for group in stores.values():
        assert all(item["up_to_date"] and item["tracked"] for item in group)


def test_initialize_is_idempotent_and_keeps_pg_data(tmp_path, pg_platform_url) -> None:
    catalog_db = tmp_path / "catalog.sqlite"
    app_locator = tmp_path / "app-locator"
    session_locator = tmp_path / "session-locator"
    app = build_app(
        catalog_db=catalog_db,
        app_db=app_locator,
        session_db=session_locator,
        business_db=tmp_path / "business.sqlite",
        control_url=pg_platform_url,
    )
    client = TestClient(app)
    created = client.post("/api/threads", json={"title": "保留会话"}, headers=HEAD)
    assert created.status_code == 200

    chat = ChatStore(pg_platform_url, namespace=namespace_for_locator(app_locator))
    session = PgSessionStore(pg_platform_url, namespace=namespace_for_locator(session_locator))
    try:
        chat.initialize()
        chat.initialize()
        session.initialize()
        session.initialize()
        assert chat.namespace == namespace_for_locator(app_locator)
        assert [t.title for t in chat.threads("head-office")] == ["保留会话"]
    finally:
        chat.close()
    assert client.get("/api/threads", headers=HEAD).json()["threads"][0]["title"] == "保留会话"
    assert not app_locator.exists() and not session_locator.exists()


# --- 迁移原子性与错误路径 ----------------------------------------------------


def test_physical_v1_migration_failure_rolls_back_rebuild_and_retries(tmp_path, monkeypatch) -> None:
    path = tmp_path / "catalog.sqlite"
    _make_v1_physical(path)
    original = SqlitePhysicalRepository._migrate_v1_to_v2
    state = {"fail": True}

    def flaky_migrate(db):
        original(db)  # ALTER/CREATE/INSERT SELECT/DROP 全部已执行，再注入失败
        if state["fail"]:
            raise sqlite3.OperationalError("injected after physical rebuild")

    monkeypatch.setattr(SqlitePhysicalRepository, "_migrate_v1_to_v2", staticmethod(flaky_migrate))
    repo = SqlitePhysicalRepository(path)
    with pytest.raises(PhysicalCatalogError):
        repo.initialize()

    # 连账本表本身都在同一事务里回滚，不残留半份 v2 结构或临时表。
    with closing(sqlite3.connect(path)) as db:
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "component_migration" not in names
        assert "relation_evidence_v1" not in names
        assert db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == "1"
        columns = {row[1] for row in db.execute("PRAGMA table_info(relation_evidence)")}
        assert "left_schema" not in columns
        assert db.execute("SELECT left_table, right_unique FROM relation_evidence").fetchone() == (
            "fact",
            1,
        )

    state["fail"] = False
    repo.initialize()
    info = inspect_component(path, PHYSICAL_MIGRATION_SPEC)
    assert info["current_version"] == 2 and info["up_to_date"] and info["tracked"]
    assert repo.load_evidence("demo-domain")[0].left_table == "fact"


# --- 控制面只读迁移状态端点 --------------------------------------------------


def test_runtime_migrations_endpoint_reports_status_without_writing(tmp_path, pg_platform_url) -> None:
    catalog_db, app_db, session_db = (
        tmp_path / "catalog.sqlite",
        tmp_path / "app.sqlite",
        tmp_path / "session.sqlite",
    )
    build_app(
        catalog_db=catalog_db,
        app_db=app_db,
        session_db=session_db,
        business_db=tmp_path / "business.sqlite",
        control_url=pg_platform_url,
    )
    control = ControlRepository(pg_platform_url)
    try:
        control.save_domain(
            DomainRecord(
                domain_id="dom-mig",
                name="迁移状态测试域",
                domain_code="bank-mini",
                catalog_db=str(catalog_db),
                app_db=str(tmp_path / "logical-app"),
                session_db=str(tmp_path / "logical-session"),
                source_id="demo-domain",
                principal_set="demo-bank",
            )
        )
    finally:
        control.close()

    client = TestClient(
        build_app(
            catalog_db=catalog_db,
            app_db=app_db,
            session_db=session_db,
            business_db=tmp_path / "business.sqlite",
            control_url=pg_platform_url,
        )
    )
    before_mtime = catalog_db.stat().st_mtime_ns
    response = client.get("/api/control/runtime-migrations?domain_id=dom-mig", headers=HEAD)
    assert response.status_code == 200, response.text
    stores = response.json()["stores"]
    assert [item["component"] for item in stores["catalog"]] == [
        "catalog.semantic",
        "catalog.physical",
        "catalog.governance",
    ]
    for group in stores.values():
        assert all(item["state"] == "initialized" and item["up_to_date"] for item in group)
    assert not app_db.exists() and not session_db.exists()
    assert catalog_db.stat().st_mtime_ns == before_mtime, "GET 绝不能写目录库"

    assert client.get("/api/control/runtime-migrations", headers=HEAD).status_code == 400
    assert client.get("/api/control/runtime-migrations?domain_id=nope", headers=HEAD).status_code == 404
    assert client.get("/api/control/runtime-migrations?domain_id=dom-mig", headers=BRANCH).status_code == 403
    assert client.get("/api/control/runtime-migrations?domain_id=dom-mig").status_code == 401

    # 篡改 Alembic 版本：GET 如实报告 up_to_date=False，且绝不替调用方恢复版本。
    engine = make_platform_engine(pg_platform_url, poolclass=NullPool)
    try:
        with engine.begin() as conn:
            conn.execute(text("UPDATE public.alembic_version SET version_num = '999_broken'"))
        broken = client.get("/api/control/runtime-migrations?domain_id=dom-mig", headers=HEAD)
        assert broken.status_code == 200
        broken_stores = broken.json()["stores"]
        assert all(not item["up_to_date"] for group in broken_stores.values() for item in group)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM public.alembic_version")).scalar_one() == (
                "999_broken"
            )
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE public.alembic_version SET version_num = :head"),
                {"head": expected_alembic_heads()[0]},
            )
    finally:
        engine.dispose()
