"""一次准备齐演示环境：物理目录 + 语义草稿 + 发布并切当前版本。

``build_catalog_db`` 只写语义 revision，``build_physical_catalog`` 只写物理目录，
两者都不切当前版本。运行时加载器（``semantic/loading.py``）要求有当前发布版本，
所以演示与 CLI 测试需要这个把三步串起来的入口。

顺序是刻意的：**先物理目录，再发布**。发布门禁要核对指标来源与关系基数，
物理目录没装载时校验必然失败——那不是缺陷，是 fail-closed。

用法::

    uv run python -m scripts.bootstrap_demo                 # 默认 build/catalog.sqlite
    uv run python -m scripts.bootstrap_demo --db PATH --revision bank-mini-v1
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from app.engine.semantic.bank_mini import semantic_catalog
from app.engine.semantic.governance import GovernanceError, SemanticGovernance
from app.engine.semantic.physical import PhysicalCatalogError, SqlitePhysicalRepository
from app.engine.semantic.repository import RepositoryError, SqliteSemanticRepository
from scripts.build_physical_catalog import SOURCE_ID
from scripts.build_physical_catalog import build as build_physical

DEFAULT_DB = Path("build/catalog.sqlite")
DEFAULT_REVISION = "bank-mini-v1"
DRAFT_ID = "demo-domain"


def bootstrap(db: Path, revision: str = DEFAULT_REVISION) -> int:
    if build_physical(db) != 0:
        return 1
    governance = SemanticGovernance(
        SqliteSemanticRepository(db), SqlitePhysicalRepository(db), source_id=SOURCE_ID
    )
    governance.save_draft(DRAFT_ID, semantic_catalog(), note="演示域")
    digest = governance.publish_draft(DRAFT_ID, revision, note="演示域首次发布")
    print(f"演示环境就绪：当前版本={governance.current_revision()}  content_hash={digest[:16]}。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--revision", default=DEFAULT_REVISION)
    args = parser.parse_args(argv)
    try:
        return bootstrap(args.db, args.revision)
    except (GovernanceError, RepositoryError, PhysicalCatalogError, OSError) as exc:
        print(f"演示环境准备失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
