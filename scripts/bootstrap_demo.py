"""一次准备齐演示环境：物理目录 + 语义草稿 + 发布并切当前版本（平台 PG ``catalog`` schema）。

``catalog_db`` 参数现在是**逻辑目录定位符**：其 ``namespace_for_locator`` 值作为平台 PG 中
物理目录与语义快照的隔离命名空间，不再创建 SQLite 目录文件。``target`` 传平台 PG
``Engine`` 或 URL（缺省读 ``WENSHU_DATABASE_URL``，本地缺省 ``127.0.0.1:5435/wenshu``）。

顺序是刻意的：**先物理目录，再发布**。发布门禁要核对指标来源与关系基数，
物理目录没装载时校验必然失败——那不是缺陷，是 fail-closed。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from sqlalchemy.engine import Engine

from app.engine.semantic.bank_mini import semantic_catalog
from app.engine.semantic.governance import GovernanceError, SemanticGovernance
from app.engine.semantic.physical import (
    PgPhysicalRepository,
    PhysicalCatalogError,
)
from app.engine.semantic.repository import PgSemanticRepository, RepositoryError
from app.platform_db.namespace import namespace_for_locator
from scripts.build_physical_catalog import SOURCE_ID
from scripts.build_physical_catalog import build as build_physical

DEFAULT_DB = Path("build/catalog.sqlite")
DEFAULT_REVISION = "bank-mini-v1"
DRAFT_ID = "demo-domain"


def bootstrap(
    db: Path | str = DEFAULT_DB,
    revision: str = DEFAULT_REVISION,
    *,
    target: Engine | str | None = None,
    namespace: str | None = None,
) -> int:
    ns = namespace if namespace is not None else namespace_for_locator(db)
    repo: PgSemanticRepository | None = None
    try:
        repo = PgSemanticRepository(target, namespace=ns)
        if build_physical(db, target=repo.engine, namespace=ns) != 0:
            return 1
        governance = SemanticGovernance(
            repo,
            PgPhysicalRepository(repo.engine, namespace=ns),
            source_id=SOURCE_ID,
        )
        governance.save_draft(DRAFT_ID, semantic_catalog(), note="演示域")
        digest = governance.publish_draft(DRAFT_ID, revision, note="演示域首次发布")
        print(f"演示环境就绪：当前版本={governance.current_revision()}  content_hash={digest[:16]}。")
        return 0
    finally:
        if repo is not None:
            repo.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="逻辑目录定位符（映射到 PG namespace）")
    parser.add_argument("--url", default=None, help="平台 PostgreSQL URL（默认读 WENSHU_DATABASE_URL）")
    parser.add_argument("--revision", default=DEFAULT_REVISION)
    args = parser.parse_args(argv)
    try:
        return bootstrap(args.db, args.revision, target=args.url)
    except (GovernanceError, RepositoryError, PhysicalCatalogError, OSError) as exc:
        print(f"演示环境准备失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
