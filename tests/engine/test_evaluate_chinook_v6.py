"""Chinook v6 盲测集（第二批多跳关联）的离线结构检查。

v6 尚未运行、尚未经人工评审；真实模型复测是人工步骤。运行并评审后，
结果写进 docs/EVALUATION.md，v1-v5 保留为回归/归因材料。
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from app.engine.semantic.models import intent_from_mapping
from scripts.evaluate_real import (
    CHINOOK_BLIND_CASES,
    CHINOOK_BLIND_V1_CASES,
    CHINOOK_BLIND_V2_CASES,
    CHINOOK_BLIND_V3_CASES,
    CHINOOK_BLIND_V4_CASES,
    CHINOOK_BLIND_V5_CASES,
    CHINOOK_BLIND_V6_CASES,
    _load_execution_cases,
)

V6_CASES = Path(__file__).resolve().parents[2] / "eval/chinook/blind/cases_v6.yaml"


def _payload() -> dict:
    return yaml.safe_load(V6_CASES.read_text(encoding="utf-8"))


def test_v6_extraction_cases_are_parseable_and_unique() -> None:
    cases = _payload()["cases"]
    ids = [str(case["id"]) for case in cases]
    assert len(cases) == 15
    assert len(ids) == len(set(ids))
    for case in cases:
        assert case["question"]
        assert case["why_hard"]
        if case.get("expected_error"):
            json.loads(case["model_response"])
            assert isinstance(case.get("expected_fragments", []), list)
        else:
            intent_from_mapping(case["expected"])


def test_v6_execution_cases_are_subset_and_readable() -> None:
    payload = _payload()
    extraction_ids = {str(case["id"]) for case in payload["cases"]}
    execution = _load_execution_cases(V6_CASES)
    assert len(execution) == 8
    assert {str(case["id"]) for case in execution} < extraction_ids
    for case in execution:
        assert case["principal"] in {"chinook-manager", "chinook-us", "chinook-no-access"}
        assert "result" in case["expected"] or "behavior" in case["expected"]


def test_v6_is_the_default_chinook_blind_set() -> None:
    assert CHINOOK_BLIND_CASES == CHINOOK_BLIND_V6_CASES


def test_v6_questions_do_not_reuse_previous_blind_sets() -> None:
    previous = {
        str(case["question"])
        for path in (
            CHINOOK_BLIND_V1_CASES,
            CHINOOK_BLIND_V2_CASES,
            CHINOOK_BLIND_V3_CASES,
            CHINOOK_BLIND_V4_CASES,
            CHINOOK_BLIND_V5_CASES,
        )
        for case in yaml.safe_load(path.read_text(encoding="utf-8"))["cases"]
    }
    current = {str(case["question"]) for case in _payload()["cases"]}
    assert not current & previous


def test_v6_execution_questions_match_their_extraction_twin() -> None:
    payload = _payload()
    extraction = {str(case["id"]): str(case["question"]) for case in payload["cases"]}
    for case in _load_execution_cases(V6_CASES):
        assert extraction[str(case["id"])] == str(case["question"])
