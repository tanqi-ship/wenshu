"""自由 SQL 离线对照的用例、权限和报告回归。"""

import json
from pathlib import Path

import pytest

from app.config import Settings
from app.llm.protocol import Completion, LLMTransportError
from app.llm.replay import ReplayLLM
from scripts.evaluate_free_sql import CASES, CASSETTES, main, run

EXAMPLE = CASES.with_name("candidates.example.json")


async def test_offline_example_compares_both_arms_on_the_same_cases() -> None:
    report = await run(EXAMPLE)
    assert report["mode"] == "offline_replay_and_imported_candidates"
    assert report["catalog_revision"] == "bank-mini-v1"
    assert report["row_isolation"] == "separate_synthetic_sqlite_per_principal"
    assert len(report["catalog_content_hash"]) == len(report["seed_sql_sha256"]) == 64
    for arm in ("compiler", "free_sql"):
        summary = report["summary"][arm]
        assert summary["matched"] == summary["cases"] == 6
        assert summary["correct_answers"] == summary["answer_cases"] == 3
        branch, denied = summary["access_cases"]
        assert branch["value"] == 12_660_000
        assert denied["value"] is None
        assert denied["stage"] == "scope"
        assert denied["code"] == "OUT_OF_SCOPE"
    assert report["cases"][-1]["candidate_kind"] == "sql"


async def test_incomplete_and_wrong_candidates_report_distinct_outcomes(tmp_path: Path) -> None:
    path = tmp_path / "candidates.json"
    path.write_text(
        json.dumps(
            {
                "FS-001": {"kind": "sql", "sql": "SELECT 1"},
                "FS-002": {"kind": "sql", "sql": "SELECT 12660000, 2"},
                "FS-003": {"kind": "sql", "sql": "SELECT SUM(npl_balance) FROM rpt_npl_by_product_202604"},
                "FS-005": {"kind": "sql", "sql": "DELETE FROM qa_loan_acc_detail"},
            }
        ),
        encoding="utf-8",
    )
    report = await run(path)
    outcomes = {row["id"]: row["free_sql"] for row in report["cases"]}
    assert outcomes["FS-001"]["code"] == "RESULT_MISMATCH"
    assert outcomes["FS-002"]["code"] == "EXPECTED_ONE_NUMBER"
    assert outcomes["FS-003"]["code"] == "TABLE_NOT_IN_SCOPE"
    assert outcomes["FS-004"]["kind"] == "missing"
    assert outcomes["FS-005"]["stage"] == "validation"
    assert report["summary"]["free_sql"]["missing_candidates"] == 2
    assert report["summary"]["free_sql"]["correct_answers"] == 0
    assert report["summary"]["compiler"]["matched"] == 6


@pytest.mark.parametrize(
    "candidate",
    [
        {"FS-001": {"kind": "sql", "sql": "SELECT 1", "scope": "all"}},
        {"FS-001": {"kind": "refuse", "code": "INVALID_CODE"}},
        {"FS-999": {"kind": "clarify"}},
    ],
)
async def test_candidate_cannot_supply_scope_or_an_unknown_outcome(tmp_path: Path, candidate: dict) -> None:
    path = tmp_path / "candidates.json"
    path.write_text(json.dumps(candidate), encoding="utf-8")
    with pytest.raises(ValueError):
        await run(path)


def test_main_writes_machine_readable_report(capsys) -> None:
    assert main(["--candidates", str(EXAMPLE)]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)["summary"]["free_sql"]["matched"] == 6
    assert "SELECT SUM" not in output.out


SETTINGS = Settings(llm_mode="real", llm_model="test-model", llm_thinking="disabled")


async def test_paired_run_calls_same_model_once_per_arm_and_case() -> None:
    snapshots = ["query_execution/AQ-001.json"] * 2 + [
        "intent_extraction/EX-002.json",
        "intent_extraction/EX-008.json",
        "intent_extraction/EX-009.json",
        "query_execution/AQ-001.json",
    ]
    expected_candidates = list(json.loads(EXAMPLE.read_text(encoding="utf-8")).values())
    calls = []

    class TestClient:
        async def complete(self, messages, **options):
            assert options == {"temperature": 0, "max_tokens": 2048, "timeout_s": 30}
            user = json.loads(messages[-1].content)
            attempt, arm = divmod(len(calls), 2)
            calls.append(user["question"])
            if arm == 0:
                replay = ReplayLLM(CASSETTES / snapshots[attempt], inner=None, strict=True, autosave=False)
                response = await replay.complete(messages, **options)
                return Completion(response.text, model="test-model")
            assert calls[-2] == calls[-1]
            assert user["catalog_revision"] == "bank-mini-v1"
            assert "metrics" in user and "code_map" in user
            assert {"expected", "principal", "rows", "scope"}.isdisjoint(user)
            return Completion(json.dumps(expected_candidates[attempt]), model="test-model")

    report = await run(settings=SETTINGS, client=TestClient())
    assert report["mode"] == "real_paired"
    assert report["cassettes_sha256"] == {}
    assert report["model"]["reported"] == ["test-model"]
    assert report["model"]["call_count"] == report["model"]["max_calls"] == len(calls) == 12
    assert report["paired"]["both_matched"] == report["paired"]["comparable_cases"] == 6


async def test_transport_failure_limits_calls_and_has_no_comparable_denominator() -> None:
    class BrokenClient:
        async def complete(self, messages, **options):
            raise LLMTransportError("offline test detail")

    report = await run(settings=SETTINGS, client=BrokenClient())
    assert report["model"]["call_count"] == 5
    assert report["paired"]["comparable_cases"] == 0
    assert report["summary"]["compiler"]["evaluated_cases"] == 0
    assert report["summary"]["free_sql"]["evaluated_cases"] == 0
    assert report["cases"][2]["compiler"]["stage"] == "transport"
    assert report["cases"][2]["free_sql"]["stage"] == "budget"
    assert "offline test detail" not in json.dumps(report)


async def test_invalid_model_candidate_is_a_protocol_failure() -> None:
    class InvalidClient:
        async def complete(self, messages, **options):
            return Completion('{"kind":"sql","sql":"SELECT 1","scope":"override"}')

    report = await run(settings=SETTINGS, client=InvalidClient())
    assert report["cases"][0]["free_sql"]["code"] == "CANDIDATE_INVALID"
    assert report["paired"]["comparable_cases"] == 6


def test_real_cli_requires_a_key_in_current_environment(monkeypatch, capsys) -> None:
    monkeypatch.setenv("WENSHU_LLM_MODE", "real")
    monkeypatch.setenv("WENSHU_LLM_MODEL", "test-model")
    monkeypatch.delenv("WENSHU_LLM_API_KEY", raising=False)
    assert main(["--real"]) == 2
    output = capsys.readouterr()
    assert "WENSHU_LLM_API_KEY" in output.err
    assert not output.out
