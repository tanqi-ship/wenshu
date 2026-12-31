"""G 阶段起步：进程存活探针 ``/api/health`` 与就绪探针 ``/api/ready``（只读检查，不自动迁移）。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.engine.audit import AUDIT_MIGRATION_SPEC
from app.engine.chat import CHAT_MIGRATION_SPEC, SqliteChatStore
from app.engine.clarify.session.sqlite_store import SESSION_MIGRATION_SPEC
from app.engine.control.repository import SCHEMA_VERSION as CONTROL_SCHEMA_VERSION
from app.engine.control.repository import SqliteControlRepository
from app.engine.migration import inspect_component
from app.engine.semantic.governance import SemanticGovernance
from app.engine.semantic.physical import PHYSICAL_MIGRATION_SPEC
from app.engine.semantic.repository import SEMANTIC_MIGRATION_SPEC


def _component_ready(path: str | Path, spec: Any) -> bool:
    info = inspect_component(path, spec)
    return info["state"] == "initialized" and info["up_to_date"] is True


def _control_ready(control: SqliteControlRepository) -> bool:
    path = control.path
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)) as db:
        row = db.execute("SELECT value FROM meta WHERE key = 'control_schema_version'").fetchone()
        audit_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'control_audit_log'"
        ).fetchone()
    return row is not None and str(row[0]) == str(CONTROL_SCHEMA_VERSION) and audit_table is not None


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
    control: SqliteControlRepository | None,
    chat: SqliteChatStore,
    governance: SemanticGovernance | None,
) -> dict[str, bool]:
    """逐项只读检查运行依赖；任一异常只把该项标为 False，绝不向探针响应泄露路径或异常文本。"""

    active_service, active_revision = app.state.active_query
    session_path: Path | None = None
    audit_path: Path | None = None
    store = getattr(getattr(active_service, "clarification", None), "store", None)
    raw_session_path = getattr(store, "path", None)
    if isinstance(raw_session_path, Path):
        session_path = raw_session_path
    raw_audit_path = getattr(getattr(active_service, "audit", None), "path", None)
    if isinstance(raw_audit_path, Path):
        audit_path = raw_audit_path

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
                _component_ready(governance.path, SEMANTIC_MIGRATION_SPEC)
                and _component_ready(governance.path, PHYSICAL_MIGRATION_SPEC)
                and _catalog_pointer_ready(governance, active_revision)
            )
    except Exception:
        checks["catalog_store"] = False

    try:
        checks["chat_store"] = _component_ready(chat.path, CHAT_MIGRATION_SPEC)
    except Exception:
        checks["chat_store"] = False

    try:
        checks["audit_store"] = (
            True if audit_path is None else _component_ready(audit_path, AUDIT_MIGRATION_SPEC)
        )
    except Exception:
        checks["audit_store"] = False

    try:
        checks["session_store"] = (
            True if session_path is None else _component_ready(session_path, SESSION_MIGRATION_SPEC)
        )
    except Exception:
        checks["session_store"] = False
    return checks


def register_health_routes(
    app: FastAPI,
    *,
    control: SqliteControlRepository | None,
    chat: SqliteChatStore,
    governance: SemanticGovernance | None,
) -> None:
    @app.get("/api/health")
    def health() -> dict[str, str]:
        # 存活探针只证明进程能响应 HTTP；不因数据库短暂忙锁触发重启循环。
        return {"status": "ok"}

    @app.get("/api/ready")
    def ready() -> JSONResponse:
        checks = evaluate_readiness(app, control=control, chat=chat, governance=governance)
        ok = all(checks.values())
        return JSONResponse(
            status_code=200 if ok else 503,
            content={"status": "ready" if ok else "not_ready", "checks": checks},
        )
