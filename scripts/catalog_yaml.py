"""语义目录与 YAML 工件的导出和导入。

YAML 只在这一层出现：目录 ↔ 文档的转换是 ``semantic/catalog_document.py`` 的纯函数，
``app/`` 因此不新增运行时依赖（PyYAML 仍在 dev group）。

两个刻意的保守行为：

* **导出默认不覆盖已有文件**。YAML 是审查、备份和回滚的工件，被人工改过的文件
  不能被一次例行导出静默冲掉；确实要覆盖就显式 ``--force``。
* **导入走治理门禁**。YAML 先存成草稿，经确定性校验通过才发布并切当前版本
  （ADR-0020 第 5 条）。目标 revision 已存在且内容不同时 ``publish`` 会拒绝，
  此时用 ``--revision`` 发一个新版本——这正是不可变语义该有的表现。
  导入前需先装载物理目录（``scripts.build_physical_catalog``），否则无法核对指标来源。

用法::

    uv run python -m scripts.catalog_yaml export --revision bank-mini-v1 --out build/catalog.yaml
    uv run python -m scripts.catalog_yaml import --file build/catalog.yaml
    uv run python -m scripts.catalog_yaml import --file build/catalog.yaml --revision demo-v2

``--db`` 属于每个子命令，写在动作后面：``... import --file X --db Y``。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from sqlalchemy.engine import Engine

from app.engine.semantic.catalog_document import DocumentError, from_document, to_document
from app.engine.semantic.governance import GovernanceError, SemanticGovernance
from app.engine.semantic.physical import PgPhysicalRepository
from app.engine.semantic.repository import PgSemanticRepository, RepositoryError
from app.platform_db.namespace import namespace_for_locator

DEFAULT_DB = Path("build/catalog.sqlite")


def _yaml():
    try:
        import yaml
    except ModuleNotFoundError as exc:  # pragma: no cover - 取决于本地环境
        raise SystemExit("缺少 PyYAML，请先 `uv sync --group dev`。") from exc
    return yaml


def export_catalog(
    db: Path | str,
    revision: str,
    out: Path,
    *,
    force: bool = False,
    target: Engine | str | None = None,
) -> int:
    if out.exists() and not force:
        print(f"目标已存在，未覆盖：{out}（确认后加 --force）。", file=sys.stderr)
        return 1
    repository = PgSemanticRepository(target, namespace=namespace_for_locator(db))
    try:
        catalog = repository.load(revision)
        described = repository.describe(revision)
    finally:
        repository.close()
    document = to_document(
        catalog,
        revision=revision,
        source=str(described["source"]),
        note=str(described["note"]),
    )
    yaml = _yaml()
    text = yaml.safe_dump(document, allow_unicode=True, sort_keys=False, default_flow_style=False)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(
        f"已导出 {revision} 到 {out}：{len(catalog.metrics)} 指标 / "
        f"{len(catalog.dimensions)} 维度 / {len(catalog.relations)} 关系 / "
        f"{len(catalog.reports)} 报表。"
    )
    return 0


def import_catalog(
    db: Path,
    source_file: Path,
    revision: str | None = None,
    *,
    source_id: str = "demo-domain",
    target_url: Engine | str | None = None,
) -> int:
    yaml = _yaml()
    try:
        payload = yaml.safe_load(source_file.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        print(f"YAML 无法解析：{exc}", file=sys.stderr)
        return 1
    document = from_document(payload)
    target = revision or document.revision
    # 走治理流程而不是直接 publish：ADR-0020 第 5 条要求 YAML 导入经过同一套
    # 确定性校验，不能绕过草稿、发布和回滚状态。物理目录未装载时校验会失败，
    # 这是想要的：没有名字目录就无法核对指标来源与关系。
    repository = PgSemanticRepository(target_url, namespace=namespace_for_locator(db))
    try:
        governance = SemanticGovernance(
            repository,
            PgPhysicalRepository(repository.engine, namespace=namespace_for_locator(db)),
            source_id=source_id,
        )
        draft_id = f"import:{target}"
        governance.save_draft(draft_id, document.catalog, note=document.note)
        digest = governance.publish_draft(draft_id, target, note=document.note)
        loaded = governance.repository.load(target)
    finally:
        repository.close()
    if loaded != document.catalog:
        print("导入后读回的目录与工件不一致，停止。", file=sys.stderr)
        return 1
    print(
        f"已导入 {source_file} 为 revision={target}  content_hash={digest[:16]}："
        f"{len(loaded.metrics)} 指标 / {len(loaded.dimensions)} 维度 / "
        f"{len(loaded.relations)} 关系 / {len(loaded.reports)} 报表。"
        f"当前版本：{governance.current_revision()}。"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    # ``--db`` 挂在子命令上而不是顶层层：否则它必须写在 ``export``/``import`` 之前，
    # 而人写命令行时习惯把目标写在动作后面。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", type=Path, default=DEFAULT_DB, help="逻辑目录定位符（映射 PG namespace）。")
    common.add_argument("--url", default=None, help="平台 PostgreSQL URL（默认读 WENSHU_DATABASE_URL）。")
    subparsers = parser.add_subparsers(dest="command", required=True)

    exporter = subparsers.add_parser(
        "export", parents=[common], help="把已发布的 revision 导出为 YAML 工件。"
    )
    exporter.add_argument("--revision", required=True)
    exporter.add_argument("--out", type=Path, required=True)
    exporter.add_argument("--force", action="store_true", help="允许覆盖已存在的文件。")

    importer = subparsers.add_parser("import", parents=[common], help="从 YAML 工件导入并发布。")
    importer.add_argument("--file", type=Path, required=True)
    importer.add_argument("--revision", help="目标版本号；默认用工件里写的 revision。")

    args = parser.parse_args(argv)
    try:
        if args.command == "export":
            return export_catalog(args.db, args.revision, args.out, force=args.force, target=args.url)
        return import_catalog(args.db, args.file, args.revision, target_url=args.url)
    except (DocumentError, RepositoryError, GovernanceError, OSError) as exc:
        print(f"操作失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
