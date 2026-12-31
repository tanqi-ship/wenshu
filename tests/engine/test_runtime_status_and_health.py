"""B-4 跨域查询运行状态只读契约与 G 阶段健康/就绪探针。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.engine.audit import QueryRun, SqliteAuditStore
from app.engine.control.models import DomainRecord, StorageLayout
from app.engine.control.repository import ControlRepository
from app.engine.query_run_status import summarize_query_runs
from app.platform_db.engine import expected_alembic_heads, make_platform_engine
from scripts.serve import build_app

HEAD = {"X-Principal": "head-office"}
BRANCH = {"X-Principal": "branch-b001"}
FORBIDDEN_RUN_KEYS = {
    "owner_key",
    "scope_digest",
    "sql_digest",
    "sql",
    "scope",
    "question",
}


def _seed_runs(store: SqliteAuditStore) -> None:
    runs = (
        QueryRun(
            session_id="s-1",
            owner_key="principal-secret-owner-1",
            catalog_revision="rev-1",
            scope_digest="scope-hash-1",
            status="answered",
            route="compiler",
            row_count=5,
            elapsed_ms=12,
        ),
        QueryRun(
            session_id="s-2",
            owner_key="principal-secret-owner-2",
            catalog_revision="rev-1",
            scope_digest="scope-hash-2",
            status="rejected",
            route="agent",
            sql_digest="sql-hash-secret",
            note="OUT_OF_SCOPE",
        ),
        QueryRun(
            session_id="s-3",
            owner_key="principal-secret-owner-3",
            catalog_revision="rev-2",
            scope_digest="scope-hash-3",
            status="validation_failed",
            validation_codes=("UNKNOWN_METRIC",),
            note="VALIDATION",
        ),
    )
    for run in runs:
        store.record(run)


def _domain(domain_id: str, tmp_path: Path, tag: str) -> DomainRecord:
    return DomainRecord(
        domain_id=domain_id,
        workspace_id="default",
        name=f"域 {domain_id}",
        domain_code="bank-mini",
        catalog_db=str(tmp_path / f"{tag}-catalog.sqlite"),
        app_db=str(tmp_path / f"{tag}-app.sqlite"),
        session_db=str(tmp_path / f"{tag}-session.sqlite"),
        source_id="demo-domain",
        principal_set="demo-bank",
    )


def _tables(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as db:
        return [
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
        ]


# --- 纯只读汇总函数 ---------------------------------------------------------


def test_summarize_missing_uninitialized_and_corrupt_never_write(tmp_path) -> None:
    missing = tmp_path / "missing-app.sqlite"
    result = summarize_query_runs(missing)
    assert result["state"] == "missing" and result["total_runs"] == 0
    assert not missing.exists(), "汇总 missing 运行库绝不能顺手建库"

    empty_file = tmp_path / "plain.sqlite"
    with closing(sqlite3.connect(empty_file)) as db, db:
        db.execute("CREATE TABLE unrelated (id INTEGER)")
    before_tables = _tables(empty_file)
    before_mtime = empty_file.stat().st_mtime_ns
    result = summarize_query_runs(empty_file)
    assert result["state"] == "uninitialized" and result["total_runs"] == 0
    assert _tables(empty_file) == before_tables
    assert empty_file.stat().st_mtime_ns == before_mtime

    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_bytes(b"not a sqlite database at all")
    corrupt_result = summarize_query_runs(corrupt)
    assert corrupt_result["state"] == "unavailable" and corrupt_result["total_runs"] == 0
    assert corrupt.read_bytes() == b"not a sqlite database at all"


def test_summarize_aggregates_status_route_revision_and_redacts_fields(tmp_path) -> None:
    app_db = tmp_path / "app.sqlite"
    store = SqliteAuditStore(app_db)
    store.initialize()
    _seed_runs(store)

    summary = summarize_query_runs(app_db, limit=2)
    assert summary["state"] == "ok"
    assert summary["total_runs"] == 3
    assert summary["by_status"]["answered"] == 1
    assert summary["by_status"]["rejected"] == 1
    assert summary["by_status"]["validation_failed"] == 1
    assert summary["by_status"]["execution_failed"] == 0
    assert summary["by_route"] == {"agent": 1, "compiler": 2}
    assert summary["by_revision"] == {"rev-1": 2, "rev-2": 1}
    assert [item["run_id"] for item in summary["recent_runs"]] == [3, 2]
    for item in summary["recent_runs"]:
        assert not (FORBIDDEN_RUN_KEYS & set(item))
    assert summary["recent_runs"][1]["has_sql_digest"] is True
    assert summary["recent_runs"][0]["validation_codes"] == ["UNKNOWN_METRIC"]
    serialized = json.dumps(summary, ensure_ascii=False)
    assert "principal-secret-owner" not in serialized and "scope-hash" not in serialized


# --- 控制面 HTTP 跨域运行状态契约 ------------------------------------------


def test_control_query_runs_http_cross_domain_layout_redaction_and_readonly(
    tmp_path, pg_platform_url
) -> None:
    app_db = tmp_path / "app.sqlite"
    paths = {
        "catalog_db": tmp_path / "catalog.sqlite",
        "app_db": app_db,
        "session_db": tmp_path / "session.sqlite",
        "business_db": tmp_path / "business.sqlite",
        "control_url": pg_platform_url,
    }
    client = TestClient(build_app(**paths))
    control = ControlRepository(paths["control_url"])

    # 域 A：显式保存 StorageLayout，application_store 指向与 domain.app_db 不同的文件。
    domain_a = _domain("dom-run-a", tmp_path, "a")
    control.save_domain(domain_a)
    custom_app = tmp_path / "custom-layout-app.sqlite"
    SqliteAuditStore(custom_app).initialize()
    _seed_runs(SqliteAuditStore(custom_app))
    control.save_storage_layout(
        domain_a.domain_id,
        StorageLayout(
            catalog_store=str(tmp_path / "layout-a-catalog.sqlite"),
            application_store=str(custom_app),
            session_store=str(tmp_path / "layout-a-session.sqlite"),
            business_store=str(tmp_path / "layout-a-business.sqlite"),
        ),
    )

    # 域 B：app_db 尚未建库；读取绝不能替它建文件。
    domain_b = _domain("dom-run-b", tmp_path, "b")
    control.save_domain(domain_b)
    missing_b = Path(domain_b.app_db)

    custom_before = (custom_app.stat().st_mtime_ns, _tables(custom_app))
    response = client.get("/api/control/query-runs?limit=5", headers=HEAD)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert [d["domain_id"] for d in payload["domains"]] == ["dom-run-a", "dom-run-b"]
    a_view, b_view = payload["domains"]
    # 证明读的是 StorageLayout 的 custom-layout-app.sqlite，而不是 domain_a.app_db（未建库）。
    assert a_view["state"] == "ok" and a_view["total_runs"] == 3
    assert not Path(domain_a.app_db).exists(), "layout 已指定应用库时不应去碰 domain.app_db"
    assert b_view["state"] == "missing" and b_view["total_runs"] == 0
    assert not missing_b.exists(), "控制面查询绝不能替域 B 创建缺失的 app.sqlite"
    assert payload["total_runs"] == 3 and payload["by_status"]["answered"] == 1
    assert (custom_app.stat().st_mtime_ns, _tables(custom_app)) == custom_before

    raw = response.text
    assert "principal-secret-owner" not in raw and "scope-hash" not in raw and "sql-hash-secret" not in raw

    only_b = client.get("/api/control/query-runs?domain_id=dom-run-b", headers=HEAD)
    assert only_b.status_code == 200 and [d["domain_id"] for d in only_b.json()["domains"]] == ["dom-run-b"]


def test_control_query_runs_permissions_and_parameter_validation(tmp_path, pg_platform_url) -> None:
    paths = {
        "catalog_db": tmp_path / "catalog.sqlite",
        "app_db": tmp_path / "app.sqlite",
        "session_db": tmp_path / "session.sqlite",
        "business_db": tmp_path / "business.sqlite",
        "control_url": pg_platform_url,
    }
    client = TestClient(build_app(**paths))
    # middleware 先拦：非治理角色或未带身份发非法参数也得 403/401，而不是 400。
    assert client.get("/api/control/query-runs?limit=abc", headers=BRANCH).status_code == 403
    assert client.get("/api/control/query-runs?limit=abc").status_code == 401
    for bad_limit in ("abc", "0", "201", "-1"):
        response = client.get(f"/api/control/query-runs?limit={bad_limit}", headers=HEAD)
        assert response.status_code == 400, response.text
    assert client.get("/api/control/query-runs?domain_id=nope", headers=HEAD).status_code == 404


# --- 健康与就绪探针 ---------------------------------------------------------


def test_health_liveness_and_readiness_happy_path_without_auth_and_no_leak(tmp_path, pg_platform_url) -> None:
    paths = {
        "catalog_db": tmp_path / "catalog.sqlite",
        "app_db": tmp_path / "app.sqlite",
        "session_db": tmp_path / "session.sqlite",
        "business_db": tmp_path / "business.sqlite",
        "control_url": pg_platform_url,
    }
    app = build_app(**paths)
    client = TestClient(app)

    health = client.get("/api/health")
    assert health.status_code == 200 and health.json() == {"status": "ok"}

    ready = client.get("/api/ready")
    assert ready.status_code == 200, ready.text
    body = ready.json()
    assert body["status"] == "ready"
    assert all(value is True for value in body["checks"].values())
    assert set(body["checks"]) == {
        "active_runtime",
        "control_store",
        "catalog_store",
        "chat_store",
        "audit_store",
        "session_store",
    }
    # 探针不泄露文件路径、当前 revision 或身份信息。
    assert str(tmp_path) not in ready.text and "bank-mini-v1" not in ready.text


def test_readiness_fails_closed_with_503_on_store_failures_and_recovers_without_auto_heal(
    tmp_path, pg_platform_url
) -> None:
    paths = {
        "catalog_db": tmp_path / "catalog.sqlite",
        "app_db": tmp_path / "app.sqlite",
        "session_db": tmp_path / "session.sqlite",
        "business_db": tmp_path / "business.sqlite",
        "control_url": pg_platform_url,
    }
    client = TestClient(build_app(**paths))
    assert client.get("/api/ready").status_code == 200

    # 1) 控制库 schema 版本变成不支持：ready 503，但 health 仍 200（进程没死，不应重启循环）。
    pg_engine = make_platform_engine(pg_platform_url)
    try:
        with pg_engine.begin() as conn:
            conn.execute(text("UPDATE public.alembic_version SET version_num = '999_wrong'"))
        resp = client.get("/api/ready")
        assert resp.status_code == 503 and resp.json()["status"] == "not_ready"
        assert resp.json()["checks"]["control_store"] is False
        assert str(tmp_path) not in resp.text
        assert client.get("/api/health").status_code == 200
        with pg_engine.connect() as conn:
            assert (
                conn.execute(text("SELECT version_num FROM public.alembic_version")).scalar_one()
                == "999_wrong"
            )
        with pg_engine.begin() as conn:
            conn.execute(
                text("UPDATE public.alembic_version SET version_num = :head"),
                {"head": expected_alembic_heads()[0]},
            )
    finally:
        pg_engine.dispose()
    assert client.get("/api/ready").status_code == 200

    # 2) 目录库 current_revision 指针被外部改动（或发布切版后进程内还没重载）：catalog_store False。
    #    探针只报告 False，绝不调用 initialize() 或悄悄把指针改回去。
    with closing(sqlite3.connect(paths["catalog_db"])) as db, db:
        db.execute("UPDATE semantic_state SET value = 'external-switch' WHERE key = 'current_revision'")
    resp = client.get("/api/ready")
    assert resp.status_code == 503 and resp.json()["checks"]["catalog_store"] is False
    with closing(sqlite3.connect(paths["catalog_db"])) as db:
        current = db.execute("SELECT value FROM semantic_state WHERE key = 'current_revision'").fetchone()[0]
    assert current == "external-switch", "就绪探针绝不能替调用方改写目录版本指针"
    with closing(sqlite3.connect(paths["catalog_db"])) as db, db:
        db.execute("UPDATE semantic_state SET value = 'bank-mini-v1' WHERE key = 'current_revision'")

    # 3) 会话库文件被删：session_store False，且探针不会重新建出 session.sqlite。
    session_path = paths["session_db"]
    session_path.unlink()
    resp = client.get("/api/ready")
    assert resp.status_code == 503 and resp.json()["checks"]["session_store"] is False
    assert not session_path.exists()

    # 4) 聊天库损坏（写入非 SQLite 字节）：chat_store False 并返回 503 而非 500。
    paths["app_db"].write_bytes(b"corrupted bytes")
    resp = client.get("/api/ready")
    assert resp.status_code == 503 and resp.json()["checks"]["chat_store"] is False


def test_active_runtime_check_uses_current_active_query_revision(tmp_path, pg_platform_url) -> None:
    paths = {
        "catalog_db": tmp_path / "catalog.sqlite",
        "app_db": tmp_path / "app.sqlite",
        "session_db": tmp_path / "session.sqlite",
        "business_db": tmp_path / "business.sqlite",
        "control_url": pg_platform_url,
    }
    app = build_app(**paths)
    client = TestClient(app)
    app.state.active_query = (app.state.active_query[0], "")
    resp = client.get("/api/ready")
    assert resp.status_code == 503
    assert resp.json()["checks"]["active_runtime"] is False
