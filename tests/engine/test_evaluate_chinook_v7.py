"""Chinook v7 题集结构与确定性编译契约；不调用真实模型。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

from app.engine.compiler import compile_sql
from app.engine.domain import CHINOOK_DOMAIN
from app.engine.postgres_execution import PostgresExecutor
from app.engine.principals import chinook_principals
from app.engine.semantic.models import intent_from_mapping
from app.engine.validation import validate_sql
from scripts.bootstrap_chinook import SOURCE_ID
from scripts.evaluate_real import CHINOOK_BLIND_CASES, CHINOOK_BLIND_V7_CASES, _load_execution_cases
from scripts.judging import judge_extraction, match_rows, match_scalar
from tests.engine.test_chinook_catalog import document_v2, document_v3, make_physical


@pytest.fixture(autouse=True)
def _pg_env(pg_platform_url, monkeypatch):
    monkeypatch.setenv("WENSHU_DATABASE_URL", pg_platform_url)


def test_v7_is_default_and_has_unique_new_questions() -> None:
    path = CHINOOK_BLIND_V7_CASES
    assert path == CHINOOK_BLIND_CASES
    cases = _load(path)["cases"]
    by_id = {case["id"]: case["question"] for case in cases}
    assert len(cases) == len(by_id) == len(set(by_id.values())) == 12
    for old in path.parent.glob("cases*.yaml"):
        if old != path:
            assert set(by_id.values()).isdisjoint(case["question"] for case in _load(old)["cases"])
    executions = _load_execution_cases(path)
    assert len(executions) == len({case["id"] for case in executions}) == 8
    for case in executions:
        assert by_id[case["id"]] == case["question"]
        assert case["principal"] in {"chinook-manager", "chinook-us"}
        assert "result" in case["expected"] or "behavior" in case["expected"]


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_v7_intents_match_the_compiler_and_l4(tmp_path) -> None:
    physical = make_physical(tmp_path / "catalog.sqlite").load_catalog(SOURCE_ID)
    semantic = document_v3().catalog
    for case in _load(CHINOOK_BLIND_V7_CASES)["cases"]:
        if case.get("expected_error"):
            assert case["expected_fragments"] == ["唱片公司"]
            continue
        verdict = judge_extraction(
            case,
            intent=intent_from_mapping(case["expected"]),
            semantic=semantic,
            physical=physical,
            dialect=CHINOOK_DOMAIN.dialect,
            policy=CHINOOK_DOMAIN.policy,
        )
        assert verdict.ok, (case["id"], verdict)


@pytest.mark.parametrize(
    ("actual_name", "expected_name", "end", "catalog_version", "expected_ok"),
    [
        ("曲目收入", "曲目销售额", "2025-11-30", 3, True),
        ("曲目销售额", "曲目收入", "2025-11-30", 3, True),
        ("销售额", "曲目销售额", "2025-11-30", 3, False),
        ("曲目营收", "曲目销售额", "2025-11-30", 3, False),
        ("曲目收入", "曲目销售额", "2025-11-29", 3, False),
        ("曲目收入", "曲目销售额", "2025-11-30", 2, False),
    ],
)
def test_extraction_metric_alias_is_equivalent_only_in_the_active_catalog(
    actual_name: str, expected_name: str, end: str, catalog_version: int, expected_ok: bool
) -> None:
    case = {
        "expected": {
            "metric": expected_name,
            "time": {"grain": "range", "start": "2025-11-01", "end": "2025-11-30"},
        },
    }
    actual = intent_from_mapping(
        {"metric": actual_name, "time": {"grain": "range", "start": "2025-11-01", "end": end}}
    )
    semantic = (document_v3() if catalog_version == 3 else document_v2()).catalog
    verdict = judge_extraction(case, intent=actual, semantic=semantic)
    assert verdict.ok is expected_ok, verdict
    if not expected_ok:
        assert (verdict.stage, verdict.code) == ("understanding", "INTENT_MISMATCH")


@pytest.mark.db
def test_v7_result_truths_against_read_only_postgres(tmp_path) -> None:
    dsn = os.environ.get("WENSHU_CHINOOK_DATABASE_URL", "").strip()
    if not dsn:
        pytest.skip("未提供 Chinook 只读 DSN")
    path = CHINOOK_BLIND_V7_CASES
    expected_intents = {case["id"]: case.get("expected") for case in _load(path)["cases"]}
    physical = make_physical(tmp_path / "catalog.sqlite").load_catalog(SOURCE_ID)
    semantic = document_v3().catalog
    executor = PostgresExecutor(dsn)
    principals = chinook_principals()
    for case in _load_execution_cases(path):
        if "result" not in case["expected"]:
            continue  # 路由由独立确定性测试验证，不用真值执行拒答题。
        intent = intent_from_mapping(expected_intents[case["id"]])
        scope = principals.resolve(case["principal"]).scope
        options = {"scope": scope, "policy": CHINOOK_DOMAIN.policy, "dialect": CHINOOK_DOMAIN.dialect}
        sql = compile_sql(intent, semantic, **options)
        assert validate_sql(sql, intent=intent, catalog=physical, **options).ok
        rows = executor.execute(sql)
        expected = case["expected"]["result"]
        matches = match_rows if isinstance(expected, list) else match_scalar
        assert matches(rows, expected), (case["id"], rows, expected)
