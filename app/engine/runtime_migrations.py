"""平台 PG 上各逻辑组件迁移状态汇总（B-3 契约保留；S-1 后由 Alembic 统一账本取代）。"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.platform_db.engine import expected_alembic_heads

#: 逻辑分组 → (组件名, 目标逻辑版本, 核心表)。顺序固定，便于页面与测试阅读。
_COMPONENTS: dict[str, tuple[tuple[str, int, tuple[str, ...]], ...]] = {
    "catalog": (
        ("catalog.semantic", 1, ("catalog.semantic_revision", "catalog.metric")),
        ("catalog.physical", 1, ("catalog.data_source", "catalog.physical_table")),
        ("catalog.governance", 1, ("catalog.semantic_draft", "catalog.semantic_publication")),
    ),
    "application": (
        ("app.chat", 1, ("runtime.chat_thread", "runtime.chat_message")),
        ("app.audit", 1, ("runtime.query_run", "runtime.audit_event")),
    ),
    "session": (("session.store", 1, ("runtime.clarification_sessions",)),),
}


def inspect_runtime_stores(engine: Engine) -> dict[str, list[dict[str, Any]]]:
    """以只读会话核对 Alembic 版本与各组件核心表是否存在，绝不建表或写数据。"""
    expected = set(expected_alembic_heads())
    with engine.connect().execution_options(postgresql_readonly=True) as conn:
        raw_versions = conn.execute(sa.text("SELECT version_num FROM public.alembic_version")).scalars().all()
        versions = {str(item) for item in raw_versions}
        head_ok = bool(versions) and versions == expected

        result: dict[str, list[dict[str, Any]]] = {}
        for group, specs in _COMPONENTS.items():
            items: list[dict[str, Any]] = []
            for name, target_version, tables in specs:
                tables_exist = True
                for table in tables:
                    found = conn.execute(sa.text("SELECT to_regclass(:tbl)"), {"tbl": table}).scalar()
                    if found is None:
                        tables_exist = False
                        break
                current_version = target_version if (head_ok and tables_exist) else 0
                items.append(
                    {
                        "component": name,
                        "target_version": target_version,
                        "state": "initialized" if current_version else "uninitialized",
                        "current_version": current_version,
                        "up_to_date": current_version == target_version,
                        "tracked": True,
                        "migrations": [],
                    }
                )
            result[group] = items
    return result
