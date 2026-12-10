"""Chinook v3 独立盲测集的离线结构检查。"""

from __future__ import annotations

import json

import yaml

from app.engine.semantic.models import intent_from_mapping
from scripts.evaluate_real import (
    CHINOOK_BLIND_CASES,
    CHINOOK_BLIND_V1_CASES,
    CHINOOK_BLIND_V2_CASES,
    CHINOOK_BLIND_V3_CASES,
    _load_execution_cases,
)


def _payload(path=CHINOOK_BLIND_V3_CASES) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_v3_extraction_cases_are_parseable_and_unique() -> None:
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
            if case["expected_error"] == "EXTRACTION_UNRESOLVED":
                assert case["expected_fragments"]
        else:
            intent_from_mapping(case["expected"])


def test_v3_execution_cases_are_subset_and_readable() -> None:
    payload = _payload()
    extraction_ids = {str(case["id"]) for case in payload["cases"]}
    execution = _load_execution_cases(CHINOOK_BLIND_V3_CASES)
    assert len(execution) == 19
    assert {str(case["id"]) for case in execution} < extraction_ids
    for case in execution:
        assert case["principal"] in {"chinook-manager", "chinook-us", "chinook-no-access"}
        assert "result" in case["expected"] or "behavior" in case["expected"]


def test_v3_is_the_default_chinook_blind_set() -> None:
    assert CHINOOK_BLIND_CASES == CHINOOK_BLIND_V3_CASES


def test_v3_questions_do_not_reuse_previous_blind_sets() -> None:
    previous = {
        str(case["question"])
        for path in (CHINOOK_BLIND_V1_CASES, CHINOOK_BLIND_V2_CASES)
        for case in yaml.safe_load(path.read_text(encoding="utf-8"))["cases"]
    }
    current = {str(case["question"]) for case in _payload()["cases"]}
    assert not current & previous
