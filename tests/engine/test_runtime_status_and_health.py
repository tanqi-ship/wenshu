"""B-4 跨域查询运行状态只读契约与 G 阶段健康/就绪探针（S-1.3 平台 PG 版）。"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.pool import NullPool

from app.engine.audit import AuditStore, QueryRun
from app.engine.control.models import DomainRecord, StorageLayout
from app.engine.control.repository import ControlRepository
from app.engine.query_run_status import summarize_query_runs
from app.platform_db.engine import expected_alembic_heads, make_platform_engine
from app.platform_db.namespace import namespace_for_locator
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


def _seed_runs(store: AuditStore) -> None:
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


# --- 纯只读汇总函数 ---------------------------------------------------------


def test_summarize_pg_namespace_isolation_and_redaction(pg_platform_engine) -> None:
    store_a = AuditStore(pg_platform_engine, namespace="ns-a")
    _seed_runs(store_a)

    summary = summarize_query_runs(pg_platform_engine, namespace="ns-a", limit=2)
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

    other = summarize_query_runs(pg_platform_engine, namespace="ns-b", limit=2)
    assert other["state"] == "ok" and other["total_runs"] == 0 and other["recent_runs"] == []


def test_summarize_uninitialized_and_unavailable(tmp_path, pg_platform_engine, pg_platform_url) -> None:
    with pg_platform_engine.begin() as conn:
        conn.execute(text("ALTER TABLE runtime.query_run RENAME TO query_run_hidden"))
    try:
        result = summarize_query_runs(pg_platform_engine)
        assert result["state"] == "uninitialized" and result["total_runs"] == 0
    finally:
        with pg_platform_engine.begin() as conn:
            conn.execute(text("ALTER TABLE runtime.query_run_hidden RENAME TO query_run"))

    broken_url = pg_platform_url.rsplit("/", 1)[0] + "/no_such_runtime_db_999"
    unavailable = summarize_query_runs(broken_url)
    assert unavailable["state"] == "unavailable" and unavailable["total_runs"] == 0
    assert not (tmp_path / "app.sqlite").exists()


# --- 控制面 HTTP 跨域运行状态契约 ------------------------------------------


def test_control_query_runs_http_cross_domain_layout_redaction_and_readonly(
    tmp_path, pg_platform_url
) -> None:
    paths = {
        "catalog_db": tmp_path / "catalog.sqlite",
        "app_db": tmp_path / "app.sqlite",
        "session_db": tmp_path / "session.sqlite",
        "business_db": tmp_path / "business.sqlite",
        "control_url": pg_platform_url,
    }
    app = build_app(**paths)
    client = TestClient(app)
    control = ControlRepository(pg_platform_url)
    try:
        # 域 A：显式保存 StorageLayout，application_store 指向与 domain.app_db 不同的逻辑标识。
        domain_a = _domain("dom-run-a", tmp_path, "a")
        control.save_domain(domain_a)
        custom_app = str(tmp_path / "custom-layout-app")
        _seed_runs(AuditStore(control.engine, namespace=namespace_for_locator(custom_app)))
        control.save_storage_layout(
            domain_a.domain_id,
            StorageLayout(
                catalog_store=str(tmp_path / "layout-a-catalog"),
                application_store=custom_app,
                session_store=str(tmp_path / "layout-a-session"),
                business_store=str(tmp_path / "layout-a-business.sqlite"),
            ),
        )

        # 域 B：无已保存 layout，回落到 domain.app_db 对应的命名空间（0 条运行）。
        domain_b = _domain("dom-run-b", tmp_path, "b")
        control.save_domain(domain_b)

        response = client.get("/api/control/query-runs?limit=5", headers=HEAD)
        assert response.status_code == 200, response.text
        payload = response.json()
        assert [d["domain_id"] for d in payload["domains"]] == ["dom-run-a", "dom-run-b"]
        a_view, b_view = payload["domains"]
        assert a_view["state"] == "ok" and a_view["total_runs"] == 3
        assert b_view["state"] == "ok" and b_view["total_runs"] == 0
        assert payload["total_runs"] == 3 and payload["by_status"]["answered"] == 1
        assert not Path(domain_a.app_db).exists(), "layout 已指定应用存储标识时不应创建 domain.app_db 文件"
        assert not Path(domain_b.app_db).exists(), "控制面查询绝不能创建平台 app.sqlite 文件"

        raw = response.text
        assert (
            "principal-secret-owner" not in raw and "scope-hash" not in raw and "sql-hash-secret" not in raw
        )

        only_b = client.get("/api/control/query-runs?domain_id=dom-run-b", headers=HEAD)
        assert only_b.status_code == 200 and [d["domain_id"] for d in only_b.json()["domains"]] == [
            "dom-run-b"
        ]
    finally:
        control.close()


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
    assert not paths["app_db"].exists() and not paths["session_db"].exists()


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
    app = build_app(**paths)
    client = TestClient(app)
    assert client.get("/api/ready").status_code == 200

    # 1) Alembic 版本不符：ready 503，health 仍 200，探针绝不改库自愈。
    pg_engine = make_platform_engine(pg_platform_url, poolclass=NullPool)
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

    # 2) PG catalog.semantic_state 的 current_revision 指针被外部改动：catalog_store False 且不改回。
    from app.platform_db.tables import semantic_state as ss_table

    cat_ns = namespace_for_locator(paths["catalog_db"])
    pointer_engine = make_platform_engine(pg_platform_url, poolclass=NullPool)
    try:
        with pointer_engine.begin() as conn:
            conn.execute(
                ss_table.update()
                .where((ss_table.c.namespace == cat_ns) & (ss_table.c.key == "current_revision"))
                .values(value="external-switch")
            )
        resp = client.get("/api/ready")
        assert resp.status_code == 503 and resp.json()["checks"]["catalog_store"] is False
        with pointer_engine.connect() as conn:
            current = conn.execute(
                text(
                    "SELECT value FROM catalog.semantic_state"
                    " WHERE namespace = :ns AND key = 'current_revision'"
                ),
                {"ns": cat_ns},
            ).scalar_one()
        assert current == "external-switch", "就绪探针绝不能替调用方改写目录版本指针"
        with pointer_engine.begin() as conn:
            conn.execute(
                ss_table.update()
                .where((ss_table.c.namespace == cat_ns) & (ss_table.c.key == "current_revision"))
                .values(value="bank-mini-v1")
            )
    finally:
        pointer_engine.dispose()
    assert client.get("/api/ready").status_code == 200

    # 3) runtime 表缺失（模拟会话表不可用）：session_store False，chat_store 不受影响。
    probe_engine = make_platform_engine(pg_platform_url, poolclass=NullPool)
    try:
        with probe_engine.begin() as conn:
            conn.execute(text("ALTER TABLE runtime.clarification_sessions RENAME TO cs_hidden"))
        try:
            resp = client.get("/api/ready")
            assert resp.status_code == 503 and resp.json()["checks"]["session_store"] is False
            assert resp.json()["checks"]["chat_store"] is True
        finally:
            with probe_engine.begin() as conn:
                conn.execute(text("ALTER TABLE runtime.cs_hidden RENAME TO clarification_sessions"))
        assert client.get("/api/ready").status_code == 200

        # 4) runtime.chat_message 缺失：chat_store False 并返回 503 而非 500。
        with probe_engine.begin() as conn:
            conn.execute(text("ALTER TABLE runtime.chat_message RENAME TO cm_hidden"))
        try:
            resp = client.get("/api/ready")
            assert resp.status_code == 503 and resp.json()["checks"]["chat_store"] is False
            assert resp.json()["checks"]["session_store"] is True
        finally:
            with probe_engine.begin() as conn:
                conn.execute(text("ALTER TABLE runtime.cm_hidden RENAME TO chat_message"))
        assert client.get("/api/ready").status_code == 200
    finally:
        probe_engine.dispose()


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
