"""Chinook v4 独立盲测集的离线结构检查。"""

from __future__ import annotations

import json

import yaml

from app.engine.semantic.models import intent_from_mapping
from scripts.evaluate_real import (
    CHINOOK_BLIND_CASES,
    CHINOOK_BLIND_V1_CASES,
    CHINOOK_BLIND_V2_CASES,
    CHINOOK_BLIND_V3_CASES,
    CHINOOK_BLIND_V4_CASES,
    _load_execution_cases,
)


def _payload(path=CHINOOK_BLIND_V4_CASES) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_v4_extraction_cases_are_parseable_and_unique() -> None:
    cases = _payload()["cases"]
    ids = [str(case["id"]) for case in cases]
    assert len(cases) == 20
    assert len(ids) == len(set(ids))
    for case in cases:
        assert case["question"]
        assert case["why_hard"]
        if case.get("expected_error"):
            json.loads(case["model_response"])
            assert isinstance(case.get("expected_fragments", []), list)
        else:
            intent_from_mapping(case["expected"])


def test_v4_execution_cases_are_subset_and_readable() -> None:
    payload = _payload()
    extraction_ids = {str(case["id"]) for case in payload["cases"]}
    execution = _load_execution_cases(CHINOOK_BLIND_V4_CASES)
    assert len(execution) == 19
    assert {str(case["id"]) for case in execution} < extraction_ids
    for case in execution:
        assert case["principal"] in {"chinook-manager", "chinook-us", "chinook-no-access"}
        assert "result" in case["expected"] or "behavior" in case["expected"]


def test_v4_is_retained_as_regression_material() -> None:
    # v5 已是当前默认盲测集；v4 保留为回归/归因材料，仍可显式运行。
    assert CHINOOK_BLIND_CASES != CHINOOK_BLIND_V4_CASES
    assert CHINOOK_BLIND_V4_CASES.exists()


def test_v4_questions_do_not_reuse_previous_blind_sets() -> None:
    previous = {
        str(case["question"])
        for path in (CHINOOK_BLIND_V1_CASES, CHINOOK_BLIND_V2_CASES, CHINOOK_BLIND_V3_CASES)
        for case in yaml.safe_load(path.read_text(encoding="utf-8"))["cases"]
    }
    current = {str(case["question"]) for case in _payload()["cases"]}
    assert not current & previous
