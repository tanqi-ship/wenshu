"""G 阶段起步：进程存活探针 ``/api/health`` 与就绪探针 ``/api/ready``（只读检查，不自动迁移）。"""

from __future__ import annotations

import sqlite3
from contextlib import closing

import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy.engine import Engine

from app.engine.chat import ChatStore
from app.engine.control.repository import ControlRepository
from app.engine.migration import inspect_component
from app.engine.semantic.governance import SemanticGovernance
from app.engine.semantic.physical import PHYSICAL_MIGRATION_SPEC
from app.engine.semantic.repository import SEMANTIC_MIGRATION_SPEC
from app.platform_db.engine import check_platform_schema_ready


def _pg_tables_ready(engine: Engine, tables: tuple[str, ...]) -> bool:
    """在只读会话里核对 Alembic 版本与指定表存在；任何异常都返回 False。"""
    try:
        check_platform_schema_ready(engine)
        with engine.connect().execution_options(postgresql_readonly=True) as conn:
            for full_name in tables:
                found = conn.execute(sa.text("SELECT to_regclass(:tbl)"), {"tbl": full_name}).scalar()
                if found is None:
                    return False
        return True
    except Exception:
        return False


def _control_ready(control: ControlRepository) -> bool:
    return _pg_tables_ready(control.engine, ("control.control_audit_log",))


def _catalog_pointer_ready(governance: SemanticGovernance, active_revision: str) -> bool:
    path = governance.path
    if not path.is_file() or not active_revision:
        return False
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)) as db:
        row = db.execute("SELECT value FROM semantic_state WHERE key = 'current_revision'").fetchone()
    return row is not None and str(row[0]) == active_revision


def evaluate_readiness(
    app: FastAPI,
    *,
    control: ControlRepository | None,
    chat: ChatStore,
    governance: SemanticGovernance | None,
) -> dict[str, bool]:
    """逐项只读检查运行依赖；任一异常只把该项标为 False，绝不向探针响应泄露路径或异常文本。"""
    active_service, active_revision = app.state.active_query

    checks: dict[str, bool] = {}
    try:
        checks["active_runtime"] = active_service is not None and bool(active_revision)
    except Exception:
        checks["active_runtime"] = False

    try:
        checks["control_store"] = True if control is None else _control_ready(control)
    except Exception:
        checks["control_store"] = False

    try:
        if governance is None:
            checks["catalog_store"] = True
        else:
            checks["catalog_store"] = (
                inspect_component(governance.path, SEMANTIC_MIGRATION_SPEC)["up_to_date"] is True
                and inspect_component(governance.path, PHYSICAL_MIGRATION_SPEC)["up_to_date"] is True
                and _catalog_pointer_ready(governance, active_revision)
            )
    except Exception:
        checks["catalog_store"] = False

    try:
        checks["chat_store"] = _pg_tables_ready(chat.engine, ("runtime.chat_thread", "runtime.chat_message"))
    except Exception:
        checks["chat_store"] = False

    try:
        audit = getattr(active_service, "audit", None)
        audit_engine = getattr(audit, "engine", None)
        if audit is None or not isinstance(audit_engine, Engine):
            checks["audit_store"] = True
        else:
            checks["audit_store"] = _pg_tables_ready(
                audit_engine, ("runtime.query_run", "runtime.audit_event")
            )
    except Exception:
        checks["audit_store"] = False

    try:
        store = getattr(getattr(active_service, "clarification", None), "store", None)
        session_engine = getattr(store, "engine", None)
        if store is None or not isinstance(session_engine, Engine):
            checks["session_store"] = True
        else:
            checks["session_store"] = _pg_tables_ready(session_engine, ("runtime.clarification_sessions",))
    except Exception:
        checks["session_store"] = False
    return checks


def register_health_routes(
    app: FastAPI,
    *,
    control: ControlRepository | None,
    chat: ChatStore,
    governance: SemanticGovernance | None,
) -> None:
    @app.get("/api/health")
    def health() -> dict[str, str]:
        # 存活探针只证明进程能响应 HTTP；不因数据库短暂故障触发重启。
        return {"status": "ok"}

    @app.get("/api/ready")
    def ready() -> JSONResponse:
        checks = evaluate_readiness(app, control=control, chat=chat, governance=governance)
        ok = all(checks.values())
        return JSONResponse(
            status_code=200 if ok else 503,
            content={"status": "ready" if ok else "not_ready", "checks": checks},
        )
