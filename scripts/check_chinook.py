"""真实 PostgreSQL 验收：编译已评审黄金 Intent，执行并核对人工真值。

默认需要 ``WENSHU_CHINOOK_DATABASE_URL``、已扫描并发布的
``build/chinook/catalog.sqlite``，以及已人工评审的 Chinook 黄金集。
缺 DSN / 目录 / 黄金时明确报告未运行并返回非零；不把 skip 写成通过。

每条链接用例做四步：
1. 编译 Intent，与手写黄金 SQL 结构比对；
2. L4 独立校验；
3. 分别执行黄金 SQL 与编译 SQL，两者结果必须一致；
4. 与 ``eval/chinook/cases.yaml`` 的人工结果比对。
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import yaml

from app.engine.compiler import CompileError, compile_sql
from app.engine.domain import CHINOOK_DOMAIN
from app.engine.execution import ExecutionError, QueryRows
from app.engine.postgres_execution import PostgresExecutor
from app.engine.semantic.loading import LoadingError, load_runtime_catalogs
from app.engine.validation import validate_sql
from scripts.golden import GoldenConfigError, SqlParseError, compare, load_cases

ENV_NAME = "WENSHU_CHINOOK_DATABASE_URL"
SOURCE_ID = "chinook-postgresql"
DEFAULT_DB = Path("build/chinook/catalog.sqlite")
DEFAULT_GOLDEN = "eval/chinook/golden"
DEFAULT_CASES = Path("eval/chinook/cases.yaml")


def _load_expectations(path: Path) -> dict[str, dict]:
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise ValueError(f"{path} 顶层必须是用例列表。")
    result: dict[str, dict] = {}
    for item in payload:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise ValueError(f"{path} 存在缺 id 的用例。")
        case_id = item["id"].strip()
        if not case_id or case_id in result:
            raise ValueError(f"{path} 的用例 id 为空或重复：{case_id!r}。")
        if not isinstance(item.get("expected"), dict):
            raise ValueError(f"{case_id} 缺少 expected 映射。")
        result[case_id] = item
    return result


def _normalize(value: object) -> object:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        return value
    # 期间列（DATE_TRUNC 转 DATE）由驱动返回 date/datetime；真值文件里写 ISO 字符串。
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, str):
        try:
            return Decimal(value)
        except InvalidOperation:
            return value
    return value


def _same_value(actual: object, expected: object) -> bool:
    if actual is None or expected is None:
        return actual is None and expected is None
    return _normalize(actual) == _normalize(expected)


def _canonical_rows(rows) -> tuple[tuple[object, ...], ...]:
    normalized = (tuple(_normalize(value) for value in row) for row in rows)
    return tuple(sorted(normalized, key=lambda row: tuple(str(value) for value in row)))


def _same_rows(left: QueryRows, right: QueryRows) -> bool:
    return left.columns == right.columns and _canonical_rows(left.rows) == _canonical_rows(right.rows)


def _matches_expectation(rows: QueryRows, expected: dict) -> bool:
    if "result" in expected:
        if len(rows.rows) != 1 or len(rows.rows[0]) != 1:
            return False
        return _same_value(rows.rows[0][0], expected["result"])
    raw_rows = expected.get("rows")
    if not isinstance(raw_rows, list):
        return False
    columns = expected.get("columns")
    if columns is not None and list(rows.columns) != [str(column) for column in columns]:
        return False
    wanted = tuple(tuple(row) for row in raw_rows)
    return _canonical_rows(rows.rows) == _canonical_rows(wanted)


def _summary(expected: dict) -> str:
    if "result" in expected:
        return f"result={expected['result']!r}"
    rows = expected.get("rows") or []
    return f"rows={len(rows)}"


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Chinook 真实 PostgreSQL 验收")
    parser.add_argument("--catalog-db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--golden", default=DEFAULT_GOLDEN)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--max-rows", type=int, default=100)
    parser.add_argument("--timeout-s", type=float, default=5.0)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    dsn = os.environ.get(ENV_NAME, "").strip()
    if not dsn:
        print(f"缺少环境变量 {ENV_NAME}；真实 PostgreSQL 验收未运行。", file=sys.stderr)
        return 2

    try:
        runtime = load_runtime_catalogs(args.catalog_db, source_id=SOURCE_ID)
        golden_cases = load_cases(args.golden)
        expectations = _load_expectations(args.cases)
        executor = PostgresExecutor(dsn, max_rows=args.max_rows, timeout_s=args.timeout_s)
    except (LoadingError, GoldenConfigError, ExecutionError, OSError, ValueError, yaml.YAMLError) as exc:
        code = getattr(exc, "code", type(exc).__name__)
        print(f"验收准备失败：{code}", file=sys.stderr)
        return 2

    linked = [case for case in golden_cases if case.eval_case]
    if not linked:
        print("没有带 eval_case 的黄金用例；真实 PostgreSQL 验收未运行。", file=sys.stderr)
        return 2

    failures = 0
    semantics = {runtime.revision: runtime.semantic}
    for case in linked:
        expected_case = expectations.get(case.eval_case)
        if expected_case is None:
            print(f"✗ {case.id} ↔ {case.eval_case}: 缺少人工真值")
            failures += 1
            continue
        try:
            revision = case.catalog_revision or runtime.revision
            if revision not in semantics:
                semantics[revision] = load_runtime_catalogs(
                    args.catalog_db, source_id=SOURCE_ID, revision=revision
                ).semantic
            produced = compile_sql(
                case.intent,
                semantics[revision],
                scope=case.scope,
                policy=CHINOOK_DOMAIN.policy,
                dialect="postgresql",
            )
            if not compare(case.golden_sql, produced, dialect="postgresql").matches:
                print(f"✗ {case.id}: 编译 SQL 与黄金 SQL 不一致")
                failures += 1
                continue
            validation = validate_sql(
                produced,
                catalog=runtime.physical,
                scope=case.scope,
                intent=case.intent,
                dialect="postgresql",
                policy=CHINOOK_DOMAIN.policy,
            )
            if not validation.ok:
                print(f"✗ {case.id}: L4 {', '.join(validation.codes)}")
                failures += 1
                continue
            golden_rows = executor.execute(case.golden_sql)
            produced_rows = executor.execute(produced)
            if not _same_rows(golden_rows, produced_rows):
                print(f"✗ {case.id}: 黄金 SQL 与编译 SQL 的真实结果不一致")
                failures += 1
                continue
            expected = expected_case["expected"]
            if not _matches_expectation(golden_rows, expected):
                print(f"✗ {case.id} ↔ {case.eval_case}: 与人工真值不一致")
                failures += 1
                continue
        except (CompileError, SqlParseError, ExecutionError, LoadingError) as exc:
            code = getattr(exc, "code", type(exc).__name__)
            print(f"✗ {case.id}: {code}")
            failures += 1
            continue
        print(f"✓ {case.id} ↔ {case.eval_case}  {_summary(expected)}")

    passed = len(linked) - failures
    print(f"\n真实 PostgreSQL：{passed} / {len(linked)} 通过（catalog={runtime.revision}）。")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
