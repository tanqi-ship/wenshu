"""装载 Chinook 语义目录：校验已扫描物理目录/证据，经治理门禁发布（平台 PG）。

先决条件：`scripts.scan_chinook` 已把真实 PostgreSQL 物理目录、主键/唯一键和关系证据
写入平台 PG 的对应命名空间（`--db` 逻辑定位符映射）。本脚本不重新扫描业务数据库，
也不直接 publish；YAML 走草稿 -> 校验 -> 发布，校验失败不切当前版本。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from sqlalchemy.engine import Engine

from app.engine.semantic.catalog_document import DocumentError
from app.engine.semantic.governance import GovernanceError
from app.engine.semantic.physical import PgPhysicalRepository, PhysicalCatalogError
from app.engine.semantic.repository import RepositoryError
from app.platform_db.namespace import namespace_for_locator
from scripts.catalog_yaml import import_catalog

DEFAULT_DB = Path("build/chinook/catalog.sqlite")
DEFAULT_CATALOG = Path("fixtures/chinook/catalog.yaml")
DEFAULT_REVISION = "chinook-v1"
SOURCE_ID = "chinook-postgresql"


def bootstrap(
    db: Path | str,
    catalog_file: Path,
    revision: str = DEFAULT_REVISION,
    *,
    target: Engine | str | None = None,
) -> int:
    physical = PgPhysicalRepository(target, namespace=namespace_for_locator(db))
    try:
        sources = physical.sources()
        if SOURCE_ID not in sources:
            print(
                f"物理目录缺少数据源 {SOURCE_ID}；请先运行 "
                "`uv run --env-file .env python -m scripts.scan_chinook`。",
                file=sys.stderr,
            )
            return 2
        if not physical.load_tables(SOURCE_ID):
            print("物理目录没有表清单；请重新运行 scan_chinook。", file=sys.stderr)
            return 2
        if not physical.load_evidence(SOURCE_ID):
            print("物理目录没有关系证据；请重新运行 scan_chinook。", file=sys.stderr)
            return 2
    except PhysicalCatalogError as exc:
        print(f"读取物理目录失败：{exc}", file=sys.stderr)
        return 1
    finally:
        physical.close()
    return import_catalog(db, catalog_file, revision, source_id=SOURCE_ID, target_url=target)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="逻辑目录定位符")
    parser.add_argument("--url", default=None, help="平台 PostgreSQL URL")
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    parser.add_argument("--revision", default=DEFAULT_REVISION)
    args = parser.parse_args(argv)
    try:
        return bootstrap(args.db, args.catalog, args.revision, target=args.url)
    except (DocumentError, GovernanceError, RepositoryError, PhysicalCatalogError, OSError) as exc:
        print(f"Chinook 语义装载失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
