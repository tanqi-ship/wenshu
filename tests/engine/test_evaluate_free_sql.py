"""自由 SQL 离线对照的用例、权限和报告回归。"""

import json
from pathlib import Path

import pytest

from scripts.evaluate_free_sql import CASES, main, run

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
