"""把演示语义层灌进 catalog.sqlite，并当场校验与内存目录等价。

批次 1 的验收方式是**等价**，不是"能跑通"：

    bank_mini.semantic_catalog()  ==  PgSemanticRepository.load(revision)

比较分两层。整体 ``==`` 只比内容（Python 字典的相等不看顺序），所以还要逐个
命名空间比 key 顺序——别名命中哪一条取决于遍历顺序，这一层单独钉。

用法::

    uv run python -m scripts.build_catalog_db              # 建库 + 灌入 + 校验
    uv run python -m scripts.build_catalog_db --check-only  # 只校验，不写入

同 revision 同内容重复执行是 no-op，不会破坏已有 revision。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import sqlalchemy as sa

from app.engine.semantic.bank_mini import semantic_catalog
from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.repository import PgSemanticRepository, RepositoryError
from app.platform_db.namespace import namespace_for_locator

DEFAULT_DB = Path("build/catalog.sqlite")
DEFAULT_REVISION = "bank-mini-v1"

#: 顺序敏感的命名空间。dict 相等不看顺序，这些必须单独比。
_ORDERED_NAMESPACES = ("metrics", "dimensions", "reports")


def _compare(reference: SemanticCatalog, loaded: SemanticCatalog, revision: str) -> list[str]:
    problems: list[str] = []
    if reference != loaded:
        problems.append(f"{revision}：加载结果与 bank_mini 的语义目录不相等。")
    for namespace in _ORDERED_NAMESPACES:
        expected = list(getattr(reference, namespace))
        actual = list(getattr(loaded, namespace))
        if expected != actual:
            problems.append(f"{revision}：{namespace} 的登记顺序不一致 {expected} != {actual}")
    if list(reference.code_map) != list(loaded.code_map):
        problems.append(f"{revision}：code_map 的维度顺序不一致。")
    for code, mapping in reference.code_map.items():
        actual = loaded.code_map.get(code, {})
        if list(mapping) != list(actual):
            problems.append(f"{revision}：维度 {code} 的码值顺序不一致。")
    expected_pairs = [(row.left_table, row.right_table) for row in reference.relations]
    actual_pairs = [(row.left_table, row.right_table) for row in loaded.relations]
    if expected_pairs != actual_pairs:
        problems.append(f"{revision}：relations 顺序不一致。")
    for code, metric in reference.metrics.items():
        loaded_metric = loaded.metrics.get(code)
        if loaded_metric is not None and metric.synonyms != loaded_metric.synonyms:
            problems.append(f"{revision}：指标 {code} 的同义词顺序或内容不一致。")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="逻辑目录定位符。")
    parser.add_argument("--url", default=None, help="平台 PostgreSQL URL。")
    parser.add_argument("--revision", default=DEFAULT_REVISION, help="写入并校验的语义版本。")
    parser.add_argument("--check-only", action="store_true", help="只校验已存在的库，不写入。")
    args = parser.parse_args(argv)

    reference = semantic_catalog()
    repository = PgSemanticRepository(args.url, namespace=namespace_for_locator(args.db))
    try:
        if not args.check_only:
            digest = repository.publish(args.revision, reference, source="app.engine.semantic.bank_mini")
            print(f"已写入 {args.db}  revision={args.revision}  content_hash={digest[:16]}")
        loaded = repository.load(args.revision)
    except (RepositoryError, sa.exc.SQLAlchemyError, OSError) as exc:
        print(f"目录库操作失败：{exc}", file=sys.stderr)
        return 1
    finally:
        repository.close()

    problems = _compare(reference, loaded, args.revision)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    print(
        f"等价校验通过：{len(loaded.metrics)} 指标 / {len(loaded.dimensions)} 维度 / "
        f"{len(loaded.relations)} 关系 / {len(loaded.reports)} 报表。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
