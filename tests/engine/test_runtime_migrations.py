"""B-3 目录/应用/会话库统一迁移账本、旧库升级与只读控制面状态端点。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.engine.audit import SqliteAuditStore
from app.engine.chat import CHAT_MIGRATION_SPEC, SqliteChatStore
from app.engine.clarify.session.sqlite_store import SQLiteSessionStore
from app.engine.control.models import DomainRecord
from app.engine.control.repository import ControlRepository
from app.engine.migration import inspect_component
from app.engine.semantic.governance import SemanticGovernance
from app.engine.semantic.physical import (
    PHYSICAL_MIGRATION_SPEC,
    PhysicalCatalogError,
    SqlitePhysicalRepository,
)
from app.engine.semantic.repository import SqliteSemanticRepository
from scripts.serve import build_app

HEAD = {"X-Principal": "head-office"}


def _ledger(db_path: Path) -> list[tuple[str, int, str, str]]:
    with closing(sqlite3.connect(db_path)) as db:
        return list(
            db.execute(
                "SELECT component, version, name, applied_at FROM component_migration"
                " ORDER BY component, version"
            ).fetchall()
        )


def _tables(db_path: Path) -> list[str]:
    with closing(sqlite3.connect(db_path)) as db:
        return [
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]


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


# --- 组件账本与兼容版本键 ----------------------------------------------------


def test_built_stores_share_component_ledger_and_keep_legacy_meta_keys(tmp_path, pg_platform_url) -> None:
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

    catalog_rows = _ledger(catalog_db)
    by_component: dict[str, list[int]] = {}
    for component, version, _name, _stamp in catalog_rows:
        by_component.setdefault(component, []).append(version)
    assert by_component == {
        "catalog.semantic": [1],
        "catalog.physical": [1, 2],
        "catalog.governance": [1],
    }
    app_by_component: dict[str, list[int]] = {}
    for component, version, _name, _stamp in _ledger(app_db):
        app_by_component.setdefault(component, []).append(version)
    assert app_by_component == {"app.chat": [1], "app.audit": [1]}
    assert _ledger(session_db)[0][0:2] == ("session.store", 1)

    with closing(sqlite3.connect(catalog_db)) as db:
        assert db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == "2"
        assert [row[0] for row in db.execute("SELECT key FROM meta")] == ["schema_version"]
    with closing(sqlite3.connect(app_db)) as db:
        assert {row[0] for row in db.execute("SELECT key FROM meta")} == {
            "chat_schema_version",
            "audit_schema_version",
        }

    # 重复执行幂等：applied_at 不变、行数不增。
    before = _ledger(catalog_db) + _ledger(app_db)
    SqliteSemanticRepository(catalog_db).initialize()
    SqlitePhysicalRepository(catalog_db).initialize()
    SqliteChatStore(app_db).initialize()
    SqliteAuditStore(app_db).initialize()
    SQLiteSessionStore(session_db).initialize()
    assert _ledger(catalog_db) + _ledger(app_db) == before


def test_legacy_stores_without_ledger_backfill_without_rewriting_data(tmp_path, pg_platform_url) -> None:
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
    client = TestClient(app)
    created = client.post("/api/threads", json={"title": "保留会话"}, headers=HEAD)
    assert created.status_code == 200

    # 模拟升级前生成的库：有原表与原 meta 版本键，但没有 component_migration 账本表。
    for path in (catalog_db, app_db, session_db):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DROP TABLE component_migration")

    pre = inspect_component(app_db, CHAT_MIGRATION_SPEC)
    assert pre["state"] == "initialized" and pre["up_to_date"] is True and pre["tracked"] is False

    SqliteSemanticRepository(catalog_db).initialize()
    SqlitePhysicalRepository(catalog_db).initialize()
    SemanticGovernance(
        SqliteSemanticRepository(catalog_db),
        SqlitePhysicalRepository(catalog_db),
        source_id="demo-domain",
    ).initialize()
    SqliteChatStore(app_db).initialize()
    SqliteAuditStore(app_db).initialize()
    SQLiteSessionStore(session_db)

    post = inspect_component(app_db, CHAT_MIGRATION_SPEC)
    assert post["tracked"] is True and post["up_to_date"] is True
    assert SqliteSemanticRepository(catalog_db).load("bank-mini-v1") is not None
    threads = client.get("/api/threads", headers=HEAD).json()["threads"]
    assert [item["title"] for item in threads] == ["保留会话"]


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
    assert "component_migration" not in _tables(path)
    assert "relation_evidence_v1" not in _tables(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == "1"
        columns = {row[1] for row in db.execute("PRAGMA table_info(relation_evidence)")}
        assert "left_schema" not in columns
        assert db.execute("SELECT left_table, right_unique FROM relation_evidence").fetchone() == ("fact", 1)

    state["fail"] = False
    repo.initialize()
    info = inspect_component(path, PHYSICAL_MIGRATION_SPEC)
    assert info["current_version"] == 2 and info["up_to_date"] and info["tracked"]
    assert repo.load_evidence("demo-domain")[0].left_table == "fact"


# --- 控制面只读迁移状态端点 --------------------------------------------------


def test_runtime_migrations_endpoint_reports_status_without_writing_files(tmp_path, pg_platform_url) -> None:
    catalog_db, app_db, session_db = (
        tmp_path / "catalog.sqlite",
        tmp_path / "app.sqlite",
        tmp_path / "session.sqlite",
    )
    control_db = pg_platform_url
    build_app(
        catalog_db=catalog_db,
        app_db=app_db,
        session_db=session_db,
        business_db=tmp_path / "business.sqlite",
        control_url=control_db,
    )
    control = ControlRepository(control_db)
    missing_app = tmp_path / "not-yet-created-app.sqlite"
    control.save_domain(
        DomainRecord(
            domain_id="dom-mig",
            name="迁移状态测试域",
            domain_code="bank-mini",
            catalog_db=str(catalog_db),
            app_db=str(missing_app),
            session_db=str(session_db),
            source_id="demo-domain",
            principal_set="demo-bank",
        )
    )
    client = TestClient(
        build_app(
            catalog_db=catalog_db,
            app_db=app_db,
            session_db=session_db,
            business_db=tmp_path / "business.sqlite",
            control_url=control_db,
        )
    )
    before = {path: (path.stat().st_mtime_ns, _tables(path)) for path in (catalog_db, session_db)}
    response = client.get("/api/control/runtime-migrations?domain_id=dom-mig", headers=HEAD)
    assert response.status_code == 200, response.text
    stores = response.json()["stores"]
    assert [item["component"] for item in stores["catalog"]] == [
        "catalog.semantic",
        "catalog.physical",
        "catalog.governance",
    ]
    assert all(item["up_to_date"] and item["tracked"] for item in stores["catalog"])
    # application_store 指向不存在的文件：报告 missing，且 GET 绝不替它建库建表。
    assert [item["state"] for item in stores["application"]] == ["missing", "missing"]
    assert not missing_app.exists()
    for path, (mtime, tables) in before.items():
        assert path.stat().st_mtime_ns == mtime and _tables(path) == tables

    # 已存在的 app 库（另建指向它的域）报告 ready/up_to_date。
    control.save_domain(
        DomainRecord(
            domain_id="dom-mig-ready",
            name="就绪域",
            domain_code="bank-mini",
            catalog_db=str(catalog_db),
            app_db=str(app_db),
            session_db=str(session_db),
            source_id="demo-domain",
            principal_set="demo-bank",
        )
    )
    ready = client.get("/api/control/runtime-migrations?domain_id=dom-mig-ready", headers=HEAD).json()[
        "stores"
    ]
    assert all(item["state"] == "initialized" and item["up_to_date"] for item in ready["application"])
    assert [item["component"] for item in ready["session"]] == ["session.store"]
    assert ready["session"][0]["up_to_date"] is True

    missing_param = client.get("/api/control/runtime-migrations", headers=HEAD)
    assert missing_param.status_code == 400
    unknown = client.get("/api/control/runtime-migrations?domain_id=nope", headers=HEAD)
    assert unknown.status_code == 404
