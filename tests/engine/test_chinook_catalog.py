"""Chinook 语义目录、治理门禁与 bootstrap 的自包含测试。

不依赖本地 PostgreSQL：物理目录/键/证据在临时库里按真实扫描的形状构造。
真实扫描与发布是人工步骤，见 `scripts.scan_chinook` / `scripts.bootstrap_chinook`。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from app.engine.semantic.catalog_document import from_document
from app.engine.semantic.governance import GovernanceError, SemanticGovernance, validate_catalog
from app.engine.semantic.physical import (
    DataSource,
    PgPhysicalRepository,
    PhysicalColumn,
    PhysicalKey,
    PhysicalTable,
    RelationEvidence,
)
from app.engine.semantic.repository import PgSemanticRepository
from app.platform_db.namespace import namespace_for_locator
from scripts.bootstrap_chinook import SOURCE_ID, bootstrap, main

ROOT = Path(__file__).resolve().parents[2]
CATALOG_FILE = ROOT / "fixtures/chinook/catalog.yaml"
CATALOG_V2_FILE = ROOT / "fixtures/chinook/catalog_v2.yaml"
CATALOG_V3_FILE = ROOT / "fixtures/chinook/catalog_v3.yaml"

DETAIL_COLUMNS = {
    "invoice_line": {
        "invoice_line_id": "integer",
        "invoice_id": "integer",
        "track_id": "integer",
        "unit_price": "numeric",
        "quantity": "integer",
    },
    "track": {"track_id": "integer", "album_id": "integer", "genre_id": "integer"},
    "album": {"album_id": "integer", "artist_id": "integer", "title": "character varying"},
    "artist": {"artist_id": "integer", "name": "character varying"},
    "genre": {"genre_id": "integer", "name": "character varying"},
}


@pytest.fixture(autouse=True)
def _pg_env(pg_platform_url, monkeypatch):
    monkeypatch.setenv("WENSHU_DATABASE_URL", pg_platform_url)


DETAIL_RELATIONS = [
    ("invoice_line", "invoice", "invoice_id"),
    ("invoice_line", "track", "track_id"),
    ("track", "album", "album_id"),
    ("album", "artist", "artist_id"),
    ("track", "genre", "genre_id"),
]


def document():
    return from_document(yaml.safe_load(CATALOG_FILE.read_text(encoding="utf-8")))


def document_v2():
    return from_document(yaml.safe_load(CATALOG_V2_FILE.read_text(encoding="utf-8")))


def document_v3():
    return from_document(yaml.safe_load(CATALOG_V3_FILE.read_text(encoding="utf-8")))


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
        *(
            PhysicalTable(
                "public",
                name,
                tuple(PhysicalColumn(column, type_name, False) for column, type_name in columns.items()),
            )
            for name, columns in DETAIL_COLUMNS.items()
        ),
    )


def physical_keys() -> tuple[PhysicalKey, ...]:
    return (
        PhysicalKey("invoice", "invoice_pkey", "primary", ("invoice_id",), "public"),
        PhysicalKey("customer", "customer_pkey", "primary", ("customer_id",), "public"),
        PhysicalKey("employee", "employee_pkey", "primary", ("employee_id",), "public"),
        *(PhysicalKey(name, f"{name}_pkey", "primary", (f"{name}_id",), "public") for name in DETAIL_COLUMNS),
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
        *(
            RelationEvidence(
                left, key, right, key, True, 10, "scanned FK", left_schema="public", right_schema="public"
            )
            for left, right, key in DETAIL_RELATIONS
        ),
    )


def make_physical(db: Path | str, target=None) -> PgPhysicalRepository:
    repository = PgPhysicalRepository(target, namespace=namespace_for_locator(db))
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
    assert CHINOOK_DOMAIN.policy.max_tables_plain == 6


def test_bootstrap_publishes_chinook_v2_next_to_v1(tmp_path) -> None:
    db = tmp_path / "catalog.sqlite"
    make_physical(db)
    assert bootstrap(db, CATALOG_FILE) == 0
    assert bootstrap(db, CATALOG_V2_FILE, "chinook-v2") == 0
    repository = PgSemanticRepository(namespace=namespace_for_locator(db))
    assert repository.load("chinook-v1") == document().catalog
    assert repository.load("chinook-v2") == document_v2().catalog


def test_bootstrap_publishes_chinook_v1_and_reads_it_back(tmp_path) -> None:
    db = tmp_path / "catalog.sqlite"
    make_physical(db)
    assert bootstrap(db, CATALOG_FILE) == 0
    assert PgSemanticRepository(namespace=namespace_for_locator(db)).load("chinook-v1") == document().catalog


def test_bootstrap_without_scanned_source_does_not_publish(tmp_path) -> None:
    db = tmp_path / "empty.sqlite"
    PgPhysicalRepository(namespace=namespace_for_locator(db)).initialize()
    assert bootstrap(db, CATALOG_FILE) == 2
    assert PgSemanticRepository(namespace=namespace_for_locator(db)).revisions() == ()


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


def test_v3_extends_v2_without_changing_invoice_metrics_or_code_map() -> None:
    v2 = document_v2().catalog
    parsed = document_v3()
    v3 = parsed.catalog
    assert parsed.revision == "chinook-v3"
    assert set(v3.metrics) - v2.metrics.keys() == {
        "track_sales_amount",
        "track_count",
        "invoice_line_order_count",
    }
    assert {key: v3.metrics[key] for key in v2.metrics} == v2.metrics
    assert v3.metric("销售额").code == "sales_amount"
    assert v3.metric("明细销售额").code == "track_sales_amount"
    assert v3.metrics["track_sales_amount"].formula == "SUM({tbl}.unit_price * {tbl}.quantity)"
    assert v3.metrics["track_count"].formula == "SUM({tbl}.quantity)"
    assert v3.metrics["invoice_line_order_count"].formula == "COUNT(DISTINCT {tbl}.invoice_id)"
    assert set(v3.dimensions) - v2.dimensions.keys() == {"genre", "artist", "album"}
    assert {key: v3.dimensions[key] for key in v2.dimensions} == v2.dimensions
    assert v3.code_map == v2.code_map
    assert v3.relations[: len(v2.relations)] == v2.relations
    assert [
        (r.left_table, r.right_table, r.right_column) for r in v3.relations[len(v2.relations) :]
    ] == DETAIL_RELATIONS
    assert all(
        r.join_type == "INNER" and r.cardinality == "many_to_one" for r in v3.relations[len(v2.relations) :]
    )


def test_v3_governance_failure_recovery_and_rollback(tmp_path) -> None:
    db = tmp_path / "catalog.sqlite"
    physical = make_physical(db)
    repository = PgSemanticRepository(namespace=namespace_for_locator(db))
    governance = SemanticGovernance(repository, physical, source_id=SOURCE_ID)
    assert bootstrap(db, CATALOG_FILE) == 0
    assert bootstrap(db, CATALOG_V2_FILE, "chinook-v2") == 0
    # Unscanned detail tables must not be published; restore the scan and retry.
    physical.save_scan(
        SOURCE_ID, physical_tables()[:3], keys=physical_keys()[:3], evidence=physical_evidence()[:2]
    )
    with pytest.raises(GovernanceError, match="VALIDATION_FAILED"):
        bootstrap(db, CATALOG_V3_FILE, "chinook-v3")
    assert governance.current_revision() == "chinook-v2"
    assert "chinook-v3" not in repository.revisions()
    physical.save_scan(SOURCE_ID, physical_tables(), keys=physical_keys(), evidence=physical_evidence())
    assert bootstrap(db, CATALOG_V3_FILE, "chinook-v3") == 0
    assert bootstrap(db, CATALOG_V3_FILE, "chinook-v3") == 0
    assert governance.current_revision() == "chinook-v3"
    assert governance.current_catalog() == document_v3().catalog
    for revision, expected in [("chinook-v2", document_v2()), ("chinook-v1", document())]:
        governance.rollback(revision)
        assert governance.current_revision() == revision
        assert governance.current_catalog() == expected.catalog


def test_historical_golden_uses_v1_and_does_not_skip_if_missing(tmp_path) -> None:
    from scripts.check_golden import main as check_golden_main

    db = tmp_path / "catalog.sqlite"
    physical = make_physical(db)
    assert bootstrap(db, CATALOG_V3_FILE, "chinook-v3") == 0
    args = [
        "--domain",
        "chinook",
        "--catalog-db",
        str(db),
        "--only",
        "G-119",
        "--output",
        str(tmp_path / "report.json"),
    ]
    assert check_golden_main(args) == 2
    assert bootstrap(db, CATALOG_FILE) == 0
    governance = SemanticGovernance(
        PgSemanticRepository(namespace=namespace_for_locator(db)), physical, source_id=SOURCE_ID
    )
    governance.rollback("chinook-v3")
    assert check_golden_main(args) == 0
