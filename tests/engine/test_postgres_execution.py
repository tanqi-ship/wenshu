"""PostgreSQL 只读执行器：配置、错误映射、资源释放与真实库行为。"""

from __future__ import annotations

import os
from contextlib import nullcontext
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

from app.engine.execution import ExecutionError, QueryRows
from app.engine.postgres_execution import PostgresExecutor

DSN_ENV = "WENSHU_CHINOOK_DATABASE_URL"
DSN = os.environ.get(DSN_ENV, "").strip()
ROOT = Path(__file__).resolve().parents[2]


class _FakeCursor:
    def __init__(self) -> None:
        self.description = (SimpleNamespace(name="value"),)
        self.calls: list[tuple[str, object]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> bool:
        return False

    def execute(self, sql: str, params: object = None) -> None:
        self.calls.append((sql, params))

    def fetchmany(self, _size: int):
        return [(1,), (2,)]


class _FakeConnection:
    def __init__(self) -> None:
        self.read_only = False
        self.closed = False
        self.cursor_obj = _FakeCursor()

    def transaction(self):
        return nullcontext()

    def cursor(self):
        return self.cursor_obj

    def close(self) -> None:
        self.closed = True


def test_invalid_config_is_rejected() -> None:
    with pytest.raises(ExecutionError) as error:
        PostgresExecutor("")
    assert error.value.code == "EXECUTION_INVALID_CONFIG"
    with pytest.raises(ExecutionError):
        PostgresExecutor("postgresql://example", max_rows=0)
    with pytest.raises(ExecutionError):
        PostgresExecutor("postgresql://example", timeout_s=0)
    with pytest.raises(ExecutionError):
        PostgresExecutor("postgresql://example", lock_timeout_s=0)


def test_repr_does_not_expose_dsn() -> None:
    executor = PostgresExecutor("postgresql://user:secret@localhost/chinook")
    assert "secret" not in repr(executor)


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (psycopg.errors.QueryCanceled("cancelled"), "EXECUTION_TIMEOUT"),
        (psycopg.errors.LockNotAvailable("locked"), "EXECUTION_TIMEOUT"),
        (psycopg.errors.ReadOnlySqlTransaction("read only"), "EXECUTION_DENIED"),
        (psycopg.errors.InsufficientPrivilege("denied"), "EXECUTION_DENIED"),
        (psycopg.OperationalError("down"), "EXECUTION_DB_UNAVAILABLE"),
        (psycopg.Error("generic"), "EXECUTION_FAILED"),
    ],
)
def test_error_mapping_is_stable_and_does_not_leak(error: psycopg.Error, code: str) -> None:
    translated = PostgresExecutor._translate(error)
    assert translated.code == code
    assert "secret" not in str(translated)


def test_connection_is_read_only_closed_and_rows_are_truncated(monkeypatch) -> None:
    fake = _FakeConnection()
    monkeypatch.setattr(
        "app.engine.postgres_execution.psycopg.connect",
        lambda _dsn, connect_timeout: fake,
    )
    executor = PostgresExecutor("postgresql://example", max_rows=1, timeout_s=1.5, lock_timeout_s=0.5)
    rows = executor.execute("SELECT 1 AS value")
    assert fake.read_only is True
    assert fake.closed is True
    assert rows == QueryRows(("value",), ((1,),), True)
    statements = [sql for sql, _params in fake.cursor_obj.calls]
    assert any("statement_timeout" in sql for sql in statements)
    assert any("lock_timeout" in sql for sql in statements)
    assert statements[-1] == "SELECT 1 AS value"


def test_connection_failure_does_not_leak_dsn() -> None:
    dsn = "postgresql://wenshu:secret@127.0.0.1:1/chinook?connect_timeout=1"
    with pytest.raises(ExecutionError) as error:
        PostgresExecutor(dsn, timeout_s=1).execute("SELECT 1")
    assert error.value.code == "EXECUTION_DB_UNAVAILABLE"
    assert "secret" not in str(error.value)


# ---------------------------------------------------------------------------
# 真实 PostgreSQL
# ---------------------------------------------------------------------------


needs_dsn = pytest.mark.skipif(not DSN, reason=f"未提供 {DSN_ENV}；真实 PostgreSQL 未运行")


@pytest.mark.db
@needs_dsn
def test_real_zero_rows_and_null_aggregate() -> None:
    executor = PostgresExecutor(DSN)
    assert executor.execute("SELECT total FROM invoice WHERE false") == QueryRows(("total",), (), False)
    assert executor.execute("SELECT SUM(total) AS total_sum FROM invoice WHERE false") == QueryRows(
        ("total_sum",), ((None,),), False
    )


@pytest.mark.db
@needs_dsn
def test_real_exact_limit_and_truncation() -> None:
    executor = PostgresExecutor(DSN, max_rows=3)
    exact = executor.execute("SELECT invoice_id FROM invoice ORDER BY invoice_id LIMIT 3")
    assert len(exact.rows) == 3
    assert exact.truncated is False

    over = executor.execute("SELECT invoice_id FROM invoice ORDER BY invoice_id")
    assert len(over.rows) == 3
    assert over.truncated is True


@pytest.mark.db
@needs_dsn
def test_real_transaction_is_read_only_with_timeouts() -> None:
    executor = PostgresExecutor(DSN, timeout_s=1.5, lock_timeout_s=0.5)
    rows = executor.execute(
        "SELECT current_setting('transaction_read_only') AS ro,"
        " current_setting('statement_timeout') AS st,"
        " current_setting('lock_timeout') AS lt"
    )
    assert rows.rows[0][0] == "on"
    assert rows.rows[0][1]
    assert rows.rows[0][2]


@pytest.mark.db
@needs_dsn
def test_real_timeout_returns_no_partial_rows() -> None:
    executor = PostgresExecutor(DSN, timeout_s=0.1)
    with pytest.raises(ExecutionError) as error:
        executor.execute("SELECT pg_sleep(2)")
    assert error.value.code == "EXECUTION_TIMEOUT"


@pytest.mark.db
@needs_dsn
def test_real_golden_sql_matches_manual_truth() -> None:
    golden = (ROOT / "eval/chinook/golden/G-101.sql").read_text(encoding="utf-8")
    rows = PostgresExecutor(DSN).execute(golden)
    assert rows.columns == ("sales_amount",)
    assert rows.rows[0][0] == Decimal("2328.60")
