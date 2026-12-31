"""按 ``StorageLayout`` 汇总目录/应用/会话三类运行库的迁移状态（B-3）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.engine.audit import AUDIT_MIGRATION_SPEC
from app.engine.chat import CHAT_MIGRATION_SPEC
from app.engine.clarify.session.sqlite_store import SESSION_MIGRATION_SPEC
from app.engine.migration import ComponentSpec, inspect_component
from app.engine.semantic.governance import GOVERNANCE_MIGRATION_SPEC
from app.engine.semantic.physical import PHYSICAL_MIGRATION_SPEC
from app.engine.semantic.repository import SEMANTIC_MIGRATION_SPEC

#: 三类运行库各自包含的组件清单（顺序固定，便于页面与测试阅读）。
STORE_COMPONENTS: dict[str, tuple[ComponentSpec, ...]] = {
    "catalog": (
        SEMANTIC_MIGRATION_SPEC,
        PHYSICAL_MIGRATION_SPEC,
        GOVERNANCE_MIGRATION_SPEC,
    ),
    "application": (CHAT_MIGRATION_SPEC, AUDIT_MIGRATION_SPEC),
    "session": (SESSION_MIGRATION_SPEC,),
}


def inspect_runtime_stores(
    *,
    catalog_store: str | Path,
    application_store: str | Path,
    session_store: str | Path,
) -> dict[str, list[dict[str, Any]]]:
    """只读汇总三类运行库的组件迁移状态。"""

    paths = {
        "catalog": catalog_store,
        "application": application_store,
        "session": session_store,
    }
    return {
        kind: [inspect_component(paths[kind], spec) for spec in specs]
        for kind, specs in STORE_COMPONENTS.items()
    }
