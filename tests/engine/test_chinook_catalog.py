"""Chinook 语义目录、治理门禁与 bootstrap 的自包含测试。

不依赖本地 PostgreSQL：物理目录/键/证据在临时库里按真实扫描的形状构造。
真实扫描与发布是人工步骤，见 `scripts.scan_chinook` / `scripts.bootstrap_chinook`。
"""

from __future__ import annotations

from pathlib import Path

import yaml

from app.engine.semantic.catalog_document import from_document
from app.engine.semantic.governance import validate_catalog
from app.engine.semantic.physical import (
    DataSource,
    PhysicalColumn,
    PhysicalKey,
    PhysicalTable,
    RelationEvidence,
    SqlitePhysicalRepository,
)
from app.engine.semantic.repository import SqliteSemanticRepository
from scripts.bootstrap_chinook import SOURCE_ID, bootstrap, main

ROOT = Path(__file__).resolve().parents[2]
CATALOG_FILE = ROOT / "fixtures/chinook/catalog.yaml"
CATALOG_V2_FILE = ROOT / "fixtures/chinook/catalog_v2.yaml"


def document():
    return from_document(yaml.safe_load(CATALOG_FILE.read_text(encoding="utf-8")))


def document_v2():
    return from_document(yaml.safe_load(CATALOG_V2_FILE.read_text(encoding="utf-8")))


def physical_tables() -> tuple[PhysicalTable, ...]:
    return (
        PhysicalTable(
            "public",
            "invoice",
            (
                PhysicalColumn("invoice_id", "integer", False),
                PhysicalColumn("customer_id", "integer", False),
                PhysicalColumn("invoice_date", "timestamp without time zone", False),
                PhysicalColumn("total", "numeric", False),
            ),
        ),
        PhysicalTable(
            "public",
            "customer",
            (
                PhysicalColumn("customer_id", "integer", False),
                PhysicalColumn("country", "character varying", True),
                PhysicalColumn("city", "character varying", True),
                PhysicalColumn("last_name", "character varying", False),
                PhysicalColumn("support_rep_id", "integer", True),
            ),
        ),
        PhysicalTable(
            "public",
            "employee",
            (
                PhysicalColumn("employee_id", "integer", False),
                PhysicalColumn("last_name", "character varying", False),
            ),
        ),
    )


def physical_keys() -> tuple[PhysicalKey, ...]:
    return (
        PhysicalKey("invoice", "invoice_pkey", "primary", ("invoice_id",), "public"),
        PhysicalKey("customer", "customer_pkey", "primary", ("customer_id",), "public"),
        PhysicalKey("employee", "employee_pkey", "primary", ("employee_id",), "public"),
    )


def physical_evidence() -> tuple[RelationEvidence, ...]:
    return (
        RelationEvidence(
            "invoice",
            "customer_id",
            "customer",
            "customer_id",
            True,
            59,
            "scanned FK",
            left_schema="public",
            right_schema="public",
        ),
        RelationEvidence(
            "customer",
            "support_rep_id",
            "employee",
            "employee_id",
            True,
            8,
            "scanned FK",
            left_schema="public",
            right_schema="public",
        ),
    )


def make_physical(db: Path) -> SqlitePhysicalRepository:
    repository = SqlitePhysicalRepository(db)
    repository.register_source(
        DataSource(
            source_id=SOURCE_ID,
            name="Chinook",
            kind="postgresql",
            dialect="postgresql",
            default_schema="public",
        )
    )
    repository.save_scan(
        SOURCE_ID,
        physical_tables(),
        keys=physical_keys(),
        evidence=physical_evidence(),
    )
    return repository


def test_catalog_document_declares_first_batch_assets() -> None:
    parsed = document()
    assert parsed.revision == "chinook-v1"
    assert set(parsed.catalog.metrics) == {"sales_amount", "order_count", "average_order_amount"}
    assert parsed.catalog.metrics["sales_amount"].formula == "SUM({tbl}.total)"
    assert parsed.catalog.metrics["order_count"].formula == "COUNT({tbl}.invoice_id)"
    assert (
        parsed.catalog.metrics["average_order_amount"].formula
        == "SUM({tbl}.total) / NULLIF(COUNT({tbl}.invoice_id), 0)"
    )
    assert set(parsed.catalog.dimensions) == {"country", "city", "customer"}
    assert parsed.catalog.code_map["country"]["美国"] == "USA"
    assert parsed.catalog.code_map["city"]["柏林"] == "Berlin"
    assert [(r.left_table, r.right_table) for r in parsed.catalog.relations] == [
        ("invoice", "customer"),
        ("customer", "employee"),
    ]
    assert [r.cardinality for r in parsed.catalog.relations] == ["many_to_one", "many_to_one"]


def test_catalog_passes_governance_against_scanned_shaped_physical_catalog(tmp_path) -> None:
    parsed = document()
    repository = make_physical(tmp_path / "catalog.sqlite")
    issues = validate_catalog(
        parsed.catalog,
        repository.load_catalog(SOURCE_ID),
        keys=repository.load_keys(SOURCE_ID),
        evidence=repository.load_evidence(SOURCE_ID),
    )
    assert issues == ()


def test_catalog_v2_only_adds_the_sales_rep_dimension() -> None:
    v1 = document().catalog
    parsed = document_v2()
    assert parsed.revision == "chinook-v2"
    assert set(parsed.catalog.dimensions) == {*v1.dimensions, "sales_rep"}
    rep = parsed.catalog.dimensions["sales_rep"]
    assert rep.name == "销售代表"
    assert rep.value_kind == "high_cardinality"
    level = rep.levels["default"]
    assert (level.table, level.group_by, level.display) == ("employee", "employee_id", "last_name")
    # 指标、关系与码值与 v1 逐项相同：v2 只是多一个维度，v1 仍可回滚。
    assert parsed.catalog.metrics == v1.metrics
    assert parsed.catalog.relations == v1.relations
    assert parsed.catalog.code_map == v1.code_map


def test_catalog_v2_passes_governance_against_scanned_shaped_physical_catalog(tmp_path) -> None:
    repository = make_physical(tmp_path / "catalog.sqlite")
    issues = validate_catalog(
        document_v2().catalog,
        repository.load_catalog(SOURCE_ID),
        keys=repository.load_keys(SOURCE_ID),
        evidence=repository.load_evidence(SOURCE_ID),
    )
    assert issues == ()


def test_catalog_v2_compiles_the_sales_rep_chain_with_the_chinook_policy() -> None:
    from datetime import date

    from sqlglot import exp

    from app.engine.compiler import compile_intent
    from app.engine.domain import CHINOOK_DOMAIN
    from app.engine.semantic.models import Intent, TimeRange

    statement = compile_intent(
        Intent(
            metric="销售额",
            time_range=TimeRange(grain="range", start=date(2021, 1, 1), end=date(2025, 12, 31)),
            dimensions=("销售代表",),
        ),
        document_v2().catalog,
        policy=CHINOOK_DOMAIN.policy,
        dialect="postgresql",
    )
    assert [table.name for table in statement.find_all(exp.Table)] == ["invoice", "customer", "employee"]
    assert len(statement.args["joins"]) == 2
    assert CHINOOK_DOMAIN.policy.allow_multi_hop_joins is True
    assert CHINOOK_DOMAIN.policy.max_tables_plain == 4


def test_bootstrap_publishes_chinook_v2_next_to_v1(tmp_path) -> None:
    db = tmp_path / "catalog.sqlite"
    make_physical(db)
    assert bootstrap(db, CATALOG_FILE) == 0
    assert bootstrap(db, CATALOG_V2_FILE, "chinook-v2") == 0
    repository = SqliteSemanticRepository(db)
    assert repository.load("chinook-v1") == document().catalog
    assert repository.load("chinook-v2") == document_v2().catalog


def test_bootstrap_publishes_chinook_v1_and_reads_it_back(tmp_path) -> None:
    db = tmp_path / "catalog.sqlite"
    make_physical(db)
    assert bootstrap(db, CATALOG_FILE) == 0
    assert SqliteSemanticRepository(db).load("chinook-v1") == document().catalog


def test_bootstrap_without_scanned_source_does_not_publish(tmp_path) -> None:
    db = tmp_path / "empty.sqlite"
    SqlitePhysicalRepository(db).initialize()
    assert bootstrap(db, CATALOG_FILE) == 2
    assert SqliteSemanticRepository(db).revisions() == ()


def test_missing_catalog_file_is_reported(tmp_path, capsys) -> None:
    db = tmp_path / "catalog.sqlite"
    make_physical(db)
    code = main(["--db", str(db), "--catalog", str(tmp_path / "missing.yaml")])
    assert code == 1
    assert "Chinook" in capsys.readouterr().err


def test_check_golden_chinook_missing_catalog_fails_closed(tmp_path, capsys) -> None:
    from scripts.check_golden import main as check_golden_main

    code = check_golden_main(["--domain", "chinook", "--catalog-db", str(tmp_path / "missing.sqlite")])
    assert code == 2
    assert "Chinook 目录加载失败" in capsys.readouterr().err
