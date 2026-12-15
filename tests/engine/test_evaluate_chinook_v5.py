"""Chinook v5 盲测集草稿的离线结构检查。

v5 尚未运行、尚未经人工评审；默认盲测集仍是 v4。运行并评审后，再把默认切到 v5。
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
    _load_execution_cases,
)

V5_CASES = Path(__file__).resolve().parents[2] / "eval/chinook/blind/cases_v5.yaml"


def _payload() -> dict:
    return yaml.safe_load(V5_CASES.read_text(encoding="utf-8"))


def test_v5_extraction_cases_are_parseable_and_unique() -> None:
    cases = _payload()["cases"]
    ids = [str(case["id"]) for case in cases]
    assert len(cases) == 26
    assert len(ids) == len(set(ids))
    for case in cases:
        assert case["question"]
        assert case["why_hard"]
        if case.get("expected_error"):
            json.loads(case["model_response"])
            assert isinstance(case.get("expected_fragments", []), list)
        else:
            intent_from_mapping(case["expected"])


def test_v5_execution_cases_are_subset_and_readable() -> None:
    payload = _payload()
    extraction_ids = {str(case["id"]) for case in payload["cases"]}
    execution = _load_execution_cases(V5_CASES)
    assert len(execution) == 23
    assert {str(case["id"]) for case in execution} < extraction_ids
    for case in execution:
        assert case["principal"] in {"chinook-manager", "chinook-us", "chinook-no-access"}
        assert "result" in case["expected"] or "behavior" in case["expected"]


def test_v5_is_the_default_chinook_blind_set() -> None:
    # 2026-12-15 首轮运行后切换默认；v1-v4 保留为回归/归因材料。
    assert CHINOOK_BLIND_CASES == CHINOOK_BLIND_V5_CASES


def test_v5_questions_do_not_reuse_previous_blind_sets() -> None:
    previous = {
        str(case["question"])
        for path in (
            CHINOOK_BLIND_V1_CASES,
            CHINOOK_BLIND_V2_CASES,
            CHINOOK_BLIND_V3_CASES,
            CHINOOK_BLIND_V4_CASES,
        )
        for case in yaml.safe_load(path.read_text(encoding="utf-8"))["cases"]
    }
    current = {str(case["question"]) for case in _payload()["cases"]}
    assert not current & previous
