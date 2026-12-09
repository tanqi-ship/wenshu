"""阶段 2：PostgreSQL 物理采集与标识符安全。

离线用例覆盖纯映射、仓储方言规则、证据 schema 和结构迁移；真实 PostgreSQL
用例标记 ``db``，没有 ``WENSHU_CHINOOK_DATABASE_URL`` 时明确 skip。
跳过不等于真实验收通过。
"""

from __future__ import annotations

import os
import sqlite3

import pytest
from psycopg import sql

from app.engine.semantic.physical import (
    DataSource,
    PhysicalCatalogError,
    PhysicalColumn,
    PhysicalKey,
    PhysicalTable,
    RelationEvidence,
    SqlitePhysicalRepository,
)
from app.engine.semantic.postgres_physical import (
    ForeignKey,
    group_foreign_keys,
    keys_from_rows,
    probe_database,
    scan_postgres,
    tables_from_rows,
)

DSN_ENV = "WENSHU_CHINOOK_DATABASE_URL"
DSN = os.environ.get(DSN_ENV, "").strip()
SOURCE = "chinook-postgresql"

#: v1 物理目录的最小结构：关系证据没有 schema 列，主键也不含 schema。
V1_DDL = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE data_source (
    source_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    dialect TEXT NOT NULL,
    default_schema TEXT NOT NULL DEFAULT '',
    readonly INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE physical_table (
    source_id TEXT NOT NULL REFERENCES data_source(source_id),
    schema_name TEXT NOT NULL,
    table_name TEXT NOT NULL,
    PRIMARY KEY (source_id, schema_name, table_name)
);
CREATE TABLE physical_column (
    source_id TEXT NOT NULL,
    schema_name TEXT NOT NULL,
    table_name TEXT NOT NULL,
    column_name TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    data_type TEXT NOT NULL DEFAULT '',
    nullable INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (source_id, schema_name, table_name, column_name),
    FOREIGN KEY (source_id, schema_name, table_name)
        REFERENCES physical_table(source_id, schema_name, table_name)
);
CREATE TABLE physical_key (
    source_id TEXT NOT NULL,
    schema_name TEXT NOT NULL,
    table_name TEXT NOT NULL,
    key_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    columns TEXT NOT NULL,
    PRIMARY KEY (source_id, schema_name, table_name, key_name),
    FOREIGN KEY (source_id, schema_name, table_name)
        REFERENCES physical_table(source_id, schema_name, table_name)
);
CREATE TABLE relation_evidence (
    source_id TEXT NOT NULL REFERENCES data_source(source_id),
    left_table TEXT NOT NULL,
    left_column TEXT NOT NULL,
    right_table TEXT NOT NULL,
    right_column TEXT NOT NULL,
    right_unique INTEGER NOT NULL,
    scanned_rows INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source_id, left_table, left_column, right_table, right_column)
);
INSERT INTO meta VALUES ('schema_version', '1');
INSERT INTO data_source VALUES ('demo-domain', '演示域', 'fixture', 'sqlite', 'public', 1);
INSERT INTO physical_table VALUES ('demo-domain', 'public', 'fact');
INSERT INTO physical_table VALUES ('demo-domain', 'public', 'dim_org');
INSERT INTO physical_column VALUES ('demo-domain', 'public', 'fact', 'org_no', 0, 'TEXT', 0);
INSERT INTO physical_column VALUES ('demo-domain', 'public', 'dim_org', 'org_no', 0, 'TEXT', 0);
INSERT INTO relation_evidence VALUES ('demo-domain', 'fact', 'org_no', 'dim_org', 'org_no', 1, 6, 'old');
"""


@pytest.fixture
def pg_repo(tmp_path) -> SqlitePhysicalRepository:
    repository = SqlitePhysicalRepository(tmp_path / "catalog.sqlite")
    repository.initialize()
    repository.register_source(
        DataSource(
            source_id=SOURCE,
            name="Chinook",
            kind="postgresql",
            dialect="postgresql",
            default_schema="Sales",
        )
    )
    return repository


# ---------------------------------------------------------------------------
# 纯映射：驱动的元数据行 -> 物理目录对象
# ---------------------------------------------------------------------------


def test_tables_from_rows_keeps_original_names_and_ordinal_order() -> None:
    rows = [
        ("Sales", "Invoice", "Total", 2, "numeric", "YES"),
        ("Sales", "Invoice", "InvoiceId", 1, "integer", "NO"),
    ]
    tables = tables_from_rows(rows)
    assert len(tables) == 1
    assert (tables[0].schema_name, tables[0].name) == ("Sales", "Invoice")
    assert [column.name for column in tables[0].columns] == ["InvoiceId", "Total"]
    assert tables[0].columns[0].nullable is False
    assert tables[0].columns[1].data_type == "numeric"


def test_tables_from_rows_filters_allowlist() -> None:
    rows = [
        ("Sales", "Invoice", "InvoiceId", 1, "integer", "NO"),
        ("Sales", "Customer", "CustomerId", 1, "integer", "NO"),
    ]
    tables = tables_from_rows(rows, allowed={("Sales", "Invoice")})
    assert [(table.schema_name, table.name) for table in tables] == [("Sales", "Invoice")]


def test_keys_from_rows_keeps_composite_column_order() -> None:
    rows = [
        ("Sales", "Line", "PK_Line", "p", "InvoiceId", 2),
        ("Sales", "Line", "PK_Line", "p", "InvoiceLineId", 1),
    ]
    keys = keys_from_rows(rows)
    assert keys == (
        PhysicalKey(
            table="Line",
            key_name="PK_Line",
            kind="primary",
            columns=("InvoiceLineId", "InvoiceId"),
            schema_name="Sales",
        ),
    )


def test_keys_from_rows_marks_unique_constraints() -> None:
    keys = keys_from_rows([("Sales", "Customer", "uq_email", "u", "Email", 1)])
    assert len(keys) == 1
    assert keys[0].kind == "unique"


def test_group_foreign_keys_splits_single_and_composite() -> None:
    rows = [
        ("FK_Invoice_Customer", "Sales", "Invoice", "CustomerId", "Sales", "Customer", "CustomerId", 1),
        ("FK_Line_Track", "Sales", "InvoiceLine", "TrackId", "Sales", "Track", "TrackId", 1),
        ("FK_Line_Track", "Sales", "InvoiceLine", "InvoiceId", "Sales", "Track", "AlbumId", 2),
    ]
    single, composite = group_foreign_keys(rows)
    assert single == (
        ForeignKey(
            name="FK_Invoice_Customer",
            left_schema="Sales",
            left_table="Invoice",
            left_column="CustomerId",
            right_schema="Sales",
            right_table="Customer",
            right_column="CustomerId",
        ),
    )
    assert composite == (("FK_Line_Track", "Sales", "InvoiceLine"),)


def test_identifier_composition_escapes_quotes_and_stays_one_identifier() -> None:
    assert sql.Identifier("Sales", "Invoice").as_string() == '"Sales"."Invoice"'
    rendered = sql.Identifier('x"; DROP TABLE y; --').as_string()
    assert rendered == '"x""; DROP TABLE y; --"'


# ---------------------------------------------------------------------------
# 仓储：方言决定大小写身份，存储保留原始写法
# ---------------------------------------------------------------------------


def test_postgres_preserves_quoted_mixed_case_identifiers(pg_repo) -> None:
    tables = (
        PhysicalTable(
            "Sales",
            "Invoice",
            (PhysicalColumn("InvoiceId", "integer", False), PhysicalColumn("Total", "numeric", True)),
        ),
        PhysicalTable("Sales", "Foo", (PhysicalColumn("Foo", "text"),)),
        PhysicalTable("Sales", "foo", (PhysicalColumn("foo", "text"),)),
        PhysicalTable("Sales", "Mixed", (PhysicalColumn("Foo", "text"), PhysicalColumn("foo", "text"))),
    )
    pg_repo.save_tables(SOURCE, tables)
    loaded = {table.name: table for table in pg_repo.load_tables(SOURCE)}
    assert set(loaded) == {"Invoice", "Foo", "foo", "Mixed"}
    assert [column.name for column in loaded["Mixed"].columns] == ["Foo", "foo"]

    catalog = pg_repo.load_catalog(SOURCE)
    assert catalog.case_sensitive is True
    assert catalog.columns("Invoice", "Sales") == {"InvoiceId", "Total"}
    assert catalog.columns("invoice", "Sales") is None
    assert catalog.columns("Foo", "Sales") == {"Foo"}
    assert catalog.columns("foo", "Sales") == {"foo"}
    assert catalog.columns("Mixed", "Sales") == {"Foo", "foo"}
    assert catalog.resolve("Foo", "Sales") == ("Sales", "Foo")
    assert catalog.all_tables() == {
        ("Sales", "Invoice"),
        ("Sales", "Foo"),
        ("Sales", "foo"),
        ("Sales", "Mixed"),
    }


def test_postgres_same_table_name_in_two_schemas_stays_distinct(pg_repo) -> None:
    pg_repo.save_tables(
        SOURCE,
        (
            PhysicalTable("Sales", "Invoice", (PhysicalColumn("InvoiceId"),)),
            PhysicalTable("Archive", "Invoice", (PhysicalColumn("LegacyId"),)),
        ),
    )
    catalog = pg_repo.load_catalog(SOURCE)
    assert catalog.all_tables() == {("Sales", "Invoice"), ("Archive", "Invoice")}
    assert catalog.resolve("Invoice", None) is None
    assert catalog.columns("Invoice", "Sales") == {"InvoiceId"}
    assert catalog.columns("Invoice", "Archive") == {"LegacyId"}


def test_postgres_keys_keep_schema_and_column_case(pg_repo) -> None:
    pg_repo.save_tables(
        SOURCE,
        (PhysicalTable("Sales", "Invoice", (PhysicalColumn("InvoiceId"),)),),
        keys=(
            PhysicalKey(
                table="Invoice",
                key_name="PK_Invoice",
                kind="primary",
                columns=("InvoiceId",),
                schema_name="Sales",
            ),
        ),
    )
    assert pg_repo.load_keys(SOURCE) == (
        PhysicalKey(
            table="Invoice",
            key_name="PK_Invoice",
            kind="primary",
            columns=("InvoiceId",),
            schema_name="Sales",
        ),
    )


def test_postgres_evidence_keeps_schema_and_round_trips(pg_repo) -> None:
    pg_repo.save_tables(
        SOURCE,
        (
            PhysicalTable("Sales", "Invoice", (PhysicalColumn("InvoiceId"), PhysicalColumn("CustomerId"))),
            PhysicalTable("Sales", "Customer", (PhysicalColumn("CustomerId"),)),
        ),
    )
    evidence = RelationEvidence(
        left_table="Invoice",
        left_column="CustomerId",
        right_table="Customer",
        right_column="CustomerId",
        right_unique=True,
        scanned_rows=5,
        note="FK",
        left_schema="Sales",
        right_schema="Sales",
    )
    pg_repo.save_evidence(SOURCE, [evidence])
    assert pg_repo.load_evidence(SOURCE) == (evidence,)


def test_postgres_evidence_rejects_unknown_column(pg_repo) -> None:
    pg_repo.save_tables(
        SOURCE,
        (PhysicalTable("Sales", "Invoice", (PhysicalColumn("InvoiceId"),)),),
    )
    bad = RelationEvidence(
        "Invoice", "Missing", "Invoice", "InvoiceId", True, left_schema="Sales", right_schema="Sales"
    )
    with pytest.raises(PhysicalCatalogError) as error:
        pg_repo.save_evidence(SOURCE, [bad])
    assert error.value.code == "EVIDENCE_INVALID"


def test_evidence_without_schema_requires_an_unambiguous_table(pg_repo) -> None:
    pg_repo.save_tables(
        SOURCE,
        (
            PhysicalTable("Sales", "Customer", (PhysicalColumn("CustomerId"),)),
            PhysicalTable("Archive", "Customer", (PhysicalColumn("CustomerId"),)),
        ),
    )
    ambiguous = RelationEvidence("Customer", "CustomerId", "Customer", "CustomerId", True, 1)
    with pytest.raises(PhysicalCatalogError) as error:
        pg_repo.save_evidence(SOURCE, [ambiguous])
    assert error.value.code == "EVIDENCE_INVALID"


# ---------------------------------------------------------------------------
# 扫描写入的原子性与结构迁移
# ---------------------------------------------------------------------------


def test_save_scan_is_atomic_when_evidence_is_invalid(pg_repo) -> None:
    pg_repo.save_scan(
        SOURCE,
        (PhysicalTable("Sales", "Old", (PhysicalColumn("Id"),)),),
        keys=(PhysicalKey(table="Old", key_name="pk", kind="primary", columns=("Id",), schema_name="Sales"),),
    )
    with pytest.raises(PhysicalCatalogError) as error:
        pg_repo.save_scan(
            SOURCE,
            (PhysicalTable("Sales", "New", (PhysicalColumn("Id"),)),),
            keys=(
                PhysicalKey(
                    table="New",
                    key_name="pk",
                    kind="primary",
                    columns=("Id",),
                    schema_name="Sales",
                ),
            ),
            evidence=(
                RelationEvidence(
                    "New",
                    "Id",
                    "Ghost",
                    "Id",
                    True,
                    left_schema="Sales",
                    right_schema="Sales",
                ),
            ),
        )
    assert error.value.code == "EVIDENCE_INVALID"
    assert [table.name for table in pg_repo.load_tables(SOURCE)] == ["Old"]
    assert [key.table for key in pg_repo.load_keys(SOURCE)] == ["Old"]
    assert pg_repo.load_evidence(SOURCE) == ()


def test_v1_physical_catalog_is_migrated_and_keeps_evidence(tmp_path) -> None:
    path = tmp_path / "catalog.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript(V1_DDL)
    repository = SqlitePhysicalRepository(path)
    repository.initialize()
    with sqlite3.connect(path) as db:
        version = db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
        columns = {row[1] for row in db.execute("PRAGMA table_info(relation_evidence)")}
    assert version == "2"
    assert {"left_schema", "right_schema"} <= columns
    expected = (RelationEvidence("fact", "org_no", "dim_org", "org_no", True, 6, "old"),)
    assert repository.load_evidence("demo-domain") == expected
    repository.initialize()
    assert repository.load_evidence("demo-domain") == expected


# ---------------------------------------------------------------------------
# 扫描参数与失败路径（不连接真实库）
# ---------------------------------------------------------------------------


def test_scan_requires_dsn() -> None:
    with pytest.raises(PhysicalCatalogError) as error:
        scan_postgres("   ", schemas=["public"])
    assert error.value.code == "SCAN_DSN_MISSING"


def test_scan_requires_schema_allowlist() -> None:
    with pytest.raises(PhysicalCatalogError) as error:
        scan_postgres("postgresql://example", schemas=[])
    assert error.value.code == "SCAN_SCHEMA_REQUIRED"


def test_scan_rejects_empty_table_allowlist() -> None:
    with pytest.raises(PhysicalCatalogError) as error:
        scan_postgres("postgresql://example", schemas=["public"], tables=[])
    assert error.value.code == "SCAN_TABLE_REQUIRED"


def test_connection_failure_does_not_leak_the_dsn() -> None:
    dsn = "postgresql://wenshu:secret@127.0.0.1:1/chinook?connect_timeout=1"
    with pytest.raises(PhysicalCatalogError) as error:
        scan_postgres(dsn, schemas=["public"], timeout_ms=1000)
    assert error.value.code == "SCAN_CONNECTION_FAILED"
    assert "secret" not in str(error.value)


def test_scan_script_without_dsn_reports_not_run(tmp_path, monkeypatch) -> None:
    from scripts.scan_chinook import main

    monkeypatch.delenv(DSN_ENV, raising=False)
    database = tmp_path / "catalog.sqlite"
    code = main(["--db", str(database), "--report", str(tmp_path / "report.json")])
    assert code == 2
    assert not database.exists()


def test_scan_script_table_allowlist_requires_schema() -> None:
    from scripts.scan_chinook import _parse_table

    assert _parse_table("public.Invoice") == ("public", "Invoice")
    with pytest.raises(ValueError):
        _parse_table("Invoice")


# ---------------------------------------------------------------------------
# 真实 PostgreSQL：默认 skip，显式带 DSN 才运行
# ---------------------------------------------------------------------------


needs_dsn = pytest.mark.skipif(not DSN, reason=f"未提供 {DSN_ENV}；真实 PostgreSQL 未运行")


@pytest.mark.db
@needs_dsn
def test_real_postgres_scan_reads_actual_schema() -> None:
    identity = probe_database(DSN)
    assert identity.read_only is True
    result = scan_postgres(DSN, schemas=[identity.current_schema])
    assert result.tables
    assert result.keys
    assert result.row_counts
    assert {table.schema_name for table in result.tables} == {identity.current_schema}
    assert all(count.rows >= 0 for count in result.row_counts)


@pytest.mark.db
@needs_dsn
def test_real_postgres_scan_is_repeatable() -> None:
    identity = probe_database(DSN)
    first = scan_postgres(DSN, schemas=[identity.current_schema])
    second = scan_postgres(DSN, schemas=[identity.current_schema])
    assert first.tables == second.tables
    assert first.keys == second.keys
    assert first.foreign_keys == second.foreign_keys


@pytest.mark.db
@needs_dsn
def test_real_postgres_scan_respects_table_allowlist() -> None:
    identity = probe_database(DSN)
    full = scan_postgres(DSN, schemas=[identity.current_schema])
    target = full.tables[0]
    result = scan_postgres(
        DSN,
        schemas=[identity.current_schema],
        tables=[(target.schema_name, target.name)],
    )
    assert [(table.schema_name, table.name) for table in result.tables] == [(target.schema_name, target.name)]


@pytest.mark.db
@needs_dsn
def test_real_postgres_scan_rejects_unknown_table() -> None:
    identity = probe_database(DSN)
    with pytest.raises(PhysicalCatalogError) as error:
        scan_postgres(
            DSN,
            schemas=[identity.current_schema],
            tables=[(identity.current_schema, "wenshu_missing_table")],
        )
    assert error.value.code == "SCAN_TABLE_NOT_FOUND"
