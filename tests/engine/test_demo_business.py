"""可执行业务库的端到端覆盖：JOIN 维度和多月报表必须真的能出数。

编译通过、L4 通过都不等于能执行。这里从 fixture 建库，走
编译 → 只读执行，并用手算的业务真值断言，确保语义层、物理目录
和可执行数据三者没有漂移。
"""

from __future__ import annotations

from datetime import date

import pytest

from app.engine.compiler import compile_sql, month_end_range
from app.engine.execution import SQLiteExecutor
from app.engine.scope import Scope
from app.engine.semantic.bank_mini import ORG_TABLE, REPORT_TABLES, TABLE, semantic_catalog
from app.engine.semantic.models import Filter, Intent, TimeRange
from scripts.seed_sqlite_business import seed_business


@pytest.fixture
def business(tmp_path) -> SQLiteExecutor:
    path = tmp_path / "business.sqlite"
    seed_business(path)
    return SQLiteExecutor(path)


def test_join_through_dim_org_executes_with_hand_checked_total(business) -> None:
    intent = Intent(
        metric="贷款余额",
        time_range=month_end_range(2026, 4),
        dimensions=("上级机构",),
    )
    sql = compile_sql(intent, semantic_catalog(), scope=Scope.of([TABLE, ORG_TABLE]))
    # 2026-04-30 六行明细合计 20,210,000；B001 与 B002 的上级都是 H000。
    assert business.execute(sql).rows == (("H000", 20_210_000.0),)


def test_join_filter_on_parent_org_uses_the_registered_code(business) -> None:
    intent = Intent(
        metric="贷款余额",
        time_range=month_end_range(2026, 4),
        filters=(Filter("上级机构", "总行"),),
    )
    sql = compile_sql(intent, semantic_catalog(), scope=Scope.of([TABLE, ORG_TABLE]))
    # 总行 = H000，B001 与 B002 六行明细合计 20,210,000。
    assert business.execute(sql).rows == ((20_210_000.0,),)


def test_three_month_report_executes_every_registered_partition(business) -> None:
    intent = Intent(
        metric="不良贷款率",
        time_range=TimeRange("range", start=date(2026, 4, 1), end=date(2026, 6, 30)),
        dimensions=("产品",),
        source_mode="report",
    )
    sql = compile_sql(intent, semantic_catalog())
    rows = business.execute(sql).rows
    assert len(rows) == 4 * len(REPORT_TABLES)
    assert [row[0] for row in rows] == ["202604"] * 4 + ["202605"] * 4 + ["202606"] * 4
    assert [row[3] for row in rows if row[1] == "LP03"] == [0.1407, 0.145, 0.15]
