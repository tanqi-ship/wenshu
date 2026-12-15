"""`scripts.check_chinook` 的参数与真值比对辅助。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.engine.execution import QueryRows
from scripts.check_chinook import ENV_NAME, _matches_expectation, _same_rows, main


def test_missing_dsn_reports_not_run(monkeypatch, capsys) -> None:
    monkeypatch.delenv(ENV_NAME, raising=False)
    assert main([]) == 2
    assert "未运行" in capsys.readouterr().err


def test_scalar_and_null_expectations() -> None:
    amount = QueryRows(("sales_amount",), ((Decimal("2328.60"),),), False)
    assert _matches_expectation(amount, {"result": "2328.60"})
    empty = QueryRows(("sales_amount",), ((None,),), False)
    assert _matches_expectation(empty, {"result": None})
    assert not _matches_expectation(amount, {"result": "2328.61"})
    assert not _matches_expectation(empty, {"result": "0"})


def test_group_rows_are_order_insensitive() -> None:
    rows = QueryRows(
        ("country", "sales_amount"),
        (("USA", Decimal("523.06")), ("Canada", Decimal("303.96"))),
        False,
    )
    expected = {
        "columns": ["country", "sales_amount"],
        "rows": [["Canada", "303.96"], ["USA", "523.06"]],
    }
    assert _matches_expectation(rows, expected)
    assert not _matches_expectation(
        rows,
        {"columns": ["country", "sales_amount"], "rows": [["Canada", "303.96"]]},
    )


def test_same_rows_compares_columns_and_numeric_values() -> None:
    left = QueryRows(("sales_amount",), ((Decimal("1.0"),),), False)
    right = QueryRows(("sales_amount",), ((Decimal("1.00"),),), False)
    assert _same_rows(left, right)
    assert not _same_rows(left, QueryRows(("other",), ((Decimal("1.0"),),), False))
    assert not _same_rows(left, QueryRows(("sales_amount",), ((Decimal("2.0"),),), False))


def test_period_rows_compare_dates_with_iso_strings() -> None:
    rows = QueryRows(("period", "sales_amount"), ((date(2023, 1, 1), Decimal("37.62")),), False)
    assert _matches_expectation(
        rows, {"columns": ["period", "sales_amount"], "rows": [["2023-01-01", "37.62"]]}
    )
    assert not _matches_expectation(
        rows, {"columns": ["period", "sales_amount"], "rows": [["2023-02-01", "37.62"]]}
    )
