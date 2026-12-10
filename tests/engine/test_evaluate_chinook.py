"""Chinook 真实模型盲测集的离线结构检查。"""

from __future__ import annotations

from pathlib import Path

import yaml

from app.engine.semantic.models import intent_from_mapping
from scripts.evaluate_real import CHINOOK_BLIND_V2_CASES, _load_execution_cases


def _payload() -> dict:
    return yaml.safe_load(CHINOOK_BLIND_V2_CASES.read_text(encoding="utf-8"))


def test_blind_extraction_cases_are_parseable_and_unique() -> None:
    cases = _payload()["cases"]
    ids = [str(case["id"]) for case in cases]
    assert len(cases) == 15
    assert len(ids) == len(set(ids))
    for case in cases:
        intent_from_mapping(case["expected"])
        assert case["question"]
        assert case["why_hard"]


def test_blind_execution_cases_are_subset_and_readable() -> None:
    payload = _payload()
    extraction_ids = {str(case["id"]) for case in payload["cases"]}
    execution = _load_execution_cases(CHINOOK_BLIND_V2_CASES)
    assert len(execution) == 14
    assert {str(case["id"]) for case in execution} < extraction_ids
    for case in execution:
        assert case["principal"] in {"chinook-manager", "chinook-us", "chinook-no-access"}
        assert "result" in case["expected"] or "behavior" in case["expected"]


def test_blind_cases_do_not_reuse_demo_questions() -> None:
    from scripts.serve import (
        CHINOOK_BOUNDARY_QUESTION,
        CHINOOK_CLARIFY_QUESTION,
        CHINOOK_GROUP_QUESTION,
        CHINOOK_SALES_QUESTION,
    )

    demo = {
        CHINOOK_SALES_QUESTION,
        CHINOOK_GROUP_QUESTION,
        CHINOOK_BOUNDARY_QUESTION,
        CHINOOK_CLARIFY_QUESTION,
    }
    questions = {str(case["question"]) for case in _payload()["cases"] + _payload()["execution_cases"]}
    assert not questions & demo


def test_execution_cases_path_supports_combined_blind_file() -> None:
    assert Path(CHINOOK_BLIND_V2_CASES).is_file()
