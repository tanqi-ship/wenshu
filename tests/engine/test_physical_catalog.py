"""M6 批次 3：物理目录与校验用名字目录的等价，以及 L4 无退化。

核心判据不是"能建表"，而是：

* ``load_catalog`` 与 ``bank_mini.validation_catalog()`` **逐表逐列相等**，
  默认 schema 来自数据源登记而不是"第一个出现的 schema"
* 换成从库里读出来的目录后，**L4 的结论一个都不变**——编译产物仍通过，
  越权仍被拒。两份目录逻辑分离，但名字必须一致
* 整份替换是原子的：校验失败时原清单完好，不能留下"删了旧表、新表没写完"
  的半份目录，那会让校验器放过不存在的名字
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace

import pytest

from app.engine.compiler import compile_sql, month_end_range
from app.engine.scope import RowPolicy, Scope
from app.engine.semantic.bank_mini import TABLE, TABLE_COLUMNS, semantic_catalog, validation_catalog
from app.engine.semantic.models import Intent
from app.engine.semantic.physical import (
    DataSource,
    PgPhysicalRepository,
    PhysicalCatalogError,
    PhysicalColumn,
    PhysicalKey,
    PhysicalTable,
    RelationEvidence,
    scan_sqlite,
    scan_uniqueness,
)
from app.engine.validation import validate_sql
from app.platform_db.namespace import namespace_for_locator
from scripts.build_physical_catalog import SCHEMA, SOURCE_ID, demo_tables
from scripts.seed_sqlite_business import seed_business

# 物理目录不绑 revision，这里的标识是数据源而不是版本。
SOURCE = SOURCE_ID


@pytest.fixture
def repo(tmp_path, pg_platform_url) -> PgPhysicalRepository:
    repository = PgPhysicalRepository(
        pg_platform_url, namespace=namespace_for_locator(tmp_path / "catalog.sqlite")
    )
    repository.initialize()
    repository.register_source(
        DataSource(
            source_id=SOURCE,
            name="演示域",
            kind="fixture",
            dialect="sqlite",
            default_schema=SCHEMA,
        )
    )
    return repository


def loaded(repo: PgPhysicalRepository):
    repo.save_tables(SOURCE, demo_tables())
    return repo.load_catalog(SOURCE)


# ---------------------------------------------------------------------------
# 等价性
# ---------------------------------------------------------------------------


def test_loaded_catalog_equals_validation_catalog(repo) -> None:
    assert loaded(repo) == validation_catalog()


def test_every_table_and_column_matches(repo) -> None:
    produced = loaded(repo).schemas
    reference = validation_catalog().schemas
    assert set(produced) == set(reference)
    for schema in reference:
        assert set(produced[schema]) == set(reference[schema]), schema
        for table in reference[schema]:
            assert produced[schema][table] == reference[schema][table], f"{schema}.{table}"


def test_default_schema_comes_from_registration_not_table_order(repo) -> None:
    """默认 schema 必须来自登记。靠"第一个出现的 schema"会随表清单顺序漂移。"""
    repo.register_source(DataSource(SOURCE, "演示域", "fixture", "sqlite", default_schema="other"))
    repo.save_tables(SOURCE, demo_tables())
    assert repo.load_catalog(SOURCE).default_schema == "other"


def test_column_order_follows_registration(repo) -> None:
    repo.save_tables(SOURCE, demo_tables())
    tables = {table.name: table for table in repo.load_tables(SOURCE)}
    assert tuple(column.name for column in tables[TABLE].columns) == tuple(
        name.lower() for name in TABLE_COLUMNS
    )


# ---------------------------------------------------------------------------
# L4 无退化
# ---------------------------------------------------------------------------


def test_compiled_sql_still_passes_validation_with_db_catalog(repo) -> None:
    intent = Intent(
        metric="不良贷款率",
        time_range=month_end_range(2026, 4),
        dimensions=("机构",),
        top_n=3,
    )
    scope = Scope.of(
        [TABLE],
        row_policies=(RowPolicy(table=TABLE, column="org_no", values=("B001",), operator="eq"),),
    )
    sql = compile_sql(intent, semantic_catalog(), scope=scope)
    result = validate_sql(sql, catalog=loaded(repo), intent=intent, scope=scope, dialect="sqlite")
    assert result.ok, result.codes


def test_out_of_scope_table_is_still_rejected(repo) -> None:
    intent = Intent(metric="贷款余额", time_range=month_end_range(2026, 4))
    sql = compile_sql(intent, semantic_catalog())
    result = validate_sql(sql, catalog=loaded(repo), scope=Scope.of(["other_table"]))
    assert not result.ok
    assert "TABLE_NOT_IN_SCOPE" in result.codes


def test_unknown_column_is_still_rejected(repo) -> None:
    catalog = loaded(repo)
    assert "not_a_real_column" not in catalog.columns(TABLE, SCHEMA)
    assert catalog.columns("ghost_table", SCHEMA) is None


# ---------------------------------------------------------------------------
# 幂等与整份替换
# ---------------------------------------------------------------------------


def test_initialize_is_idempotent(repo) -> None:
    repo.save_tables(SOURCE, demo_tables())
    before = repo.load_tables(SOURCE)
    repo.initialize()
    repo.initialize()
    assert repo.load_tables(SOURCE) == before


def test_saving_same_tables_twice_is_a_no_op(repo) -> None:
    repo.save_tables(SOURCE, demo_tables())
    first = repo.load_catalog(SOURCE)
    repo.save_tables(SOURCE, demo_tables())
    assert repo.load_catalog(SOURCE) == first


def test_save_replaces_the_whole_list(repo) -> None:
    repo.save_tables(SOURCE, demo_tables())
    repo.save_tables(
        SOURCE,
        [PhysicalTable(SCHEMA, "only_table", (PhysicalColumn("a"), PhysicalColumn("b")))],
    )
    catalog = repo.load_catalog(SOURCE)
    assert catalog.all_tables() == {(SCHEMA, "only_table")}
    assert catalog.columns("only_table", SCHEMA) == {"a", "b"}


def test_empty_list_clears_the_source(repo) -> None:
    repo.save_tables(SOURCE, demo_tables())
    repo.save_tables(SOURCE, [])
    assert repo.load_catalog(SOURCE).all_tables() == set()


# ---------------------------------------------------------------------------
# 失败恢复：拒绝之后原清单必须完好
# ---------------------------------------------------------------------------


def test_duplicate_column_is_rejected_and_keeps_previous_list(repo) -> None:
    repo.save_tables(SOURCE, demo_tables())
    before = repo.load_tables(SOURCE)
    broken = [PhysicalTable(SCHEMA, "t", (PhysicalColumn("a"), PhysicalColumn("A")))]
    with pytest.raises(PhysicalCatalogError) as error:
        repo.save_tables(SOURCE, broken)
    assert error.value.code == "COLUMN_INVALID"
    assert repo.load_tables(SOURCE) == before


def test_empty_column_list_is_rejected(repo) -> None:
    repo.save_tables(SOURCE, demo_tables())
    before = repo.load_tables(SOURCE)
    with pytest.raises(PhysicalCatalogError) as error:
        repo.save_tables(SOURCE, [PhysicalTable(SCHEMA, "t", ())])
    assert error.value.code == "COLUMN_INVALID"
    assert repo.load_tables(SOURCE) == before


def test_duplicate_table_is_rejected(repo) -> None:
    with pytest.raises(PhysicalCatalogError) as error:
        repo.save_tables(
            SOURCE,
            [
                PhysicalTable(SCHEMA, "t", (PhysicalColumn("a"),)),
                PhysicalTable(SCHEMA, "T", (PhysicalColumn("b"),)),
            ],
        )
    assert error.value.code == "TABLE_INVALID"


def test_unregistered_source_is_rejected(repo) -> None:
    with pytest.raises(PhysicalCatalogError) as error:
        repo.save_tables("ghost", demo_tables())
    assert error.value.code == "SOURCE_NOT_FOUND"
    with pytest.raises(PhysicalCatalogError) as error:
        repo.load_catalog("ghost")
    assert error.value.code == "SOURCE_NOT_FOUND"


def test_invalid_kind_and_dialect_are_rejected(repo) -> None:
    with pytest.raises(PhysicalCatalogError) as error:
        repo.register_source(DataSource("x", "名", "mysql", "sqlite"))
    assert error.value.code == "SOURCE_INVALID"
    with pytest.raises(PhysicalCatalogError) as error:
        repo.register_source(DataSource("x", "名", "sqlite", "mysql"))
    assert error.value.code == "SOURCE_INVALID"


def test_schema_version_mismatch_is_rejected(repo) -> None:
    import sqlalchemy as sa

    with repo.engine.begin() as conn:
        conn.execute(sa.text("UPDATE public.alembic_version SET version_num = '99'"))
    with pytest.raises(PhysicalCatalogError) as error:
        repo.initialize()
    assert error.value.code == "SCHEMA_VERSION_UNSUPPORTED"


def test_orphan_column_bypassing_save_is_rejected(repo) -> None:
    """绕过 save_tables 直接插一条挂空表的列必须被 PG 外键拒绝。"""
    import sqlalchemy as sa

    with pytest.raises(sa.exc.IntegrityError), repo.engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO catalog.physical_column (namespace, source_id, schema_name,"
                " table_name, column_name, ordinal) VALUES (:ns, :sid, :sch, :tbl, 'a', 0)"
            ),
            {"ns": repo.namespace, "sid": SOURCE, "sch": SCHEMA, "tbl": "ghost_table"},
        )


def test_referenced_table_cannot_be_deleted(repo) -> None:
    import sqlalchemy as sa

    repo.save_tables(SOURCE, demo_tables())
    with pytest.raises(sa.exc.IntegrityError), repo.engine.begin() as conn:
        conn.execute(
            sa.text(
                "DELETE FROM catalog.physical_table"
                " WHERE namespace = :ns AND source_id = :sid AND table_name = :tbl"
            ),
            {"ns": repo.namespace, "sid": SOURCE, "tbl": TABLE},
        )


# ---------------------------------------------------------------------------
# 真实采集：可执行业务库必须能扫出演示域物理目录的全部表与列
# ---------------------------------------------------------------------------


@pytest.fixture
def business(tmp_path):
    path = tmp_path / "business.db"
    seed_business(path)
    return path


def test_scan_reads_the_real_minimal_schema(business) -> None:
    scanned = scan_sqlite(business)
    # 采集结果必须等于演示域登记，而不是反向拿演示域去“补齐”真实库。
    assert {table.name for table in scanned.tables} == {table.name for table in demo_tables()}


def test_scan_never_invents_tables_missing_from_the_database(tmp_path) -> None:
    path = tmp_path / "narrow.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE only_one (id INTEGER)")
    scanned = scan_sqlite(path)
    assert {table.name for table in scanned.tables} == {"only_one"}


def test_fixture_columns_match_the_demo_physical_catalog(business) -> None:
    scanned = scan_sqlite(business)
    produced = {table.name: tuple(column.name for column in table.columns) for table in scanned.tables}
    reference = {table.name: tuple(column.name for column in table.columns) for table in demo_tables()}
    assert produced == reference


def test_scan_keeps_column_order_and_types(business) -> None:
    scanned = scan_sqlite(business)
    main = next(table for table in scanned.tables if table.name == TABLE)
    assert tuple(column.name for column in main.columns) == tuple(name.lower() for name in TABLE_COLUMNS)
    by_name = {column.name: column for column in main.columns}
    assert by_name["etl_dt"].data_type == "TEXT"
    assert by_name["current_balnc_cny"].data_type == "REAL"
    assert by_name["etl_dt"].nullable is False
    assert by_name["accounting_org_no"].nullable is True


def test_scan_does_not_create_or_modify_the_database(tmp_path) -> None:
    missing = tmp_path / "nope.db"
    with pytest.raises(PhysicalCatalogError) as error:
        scan_sqlite(missing)
    assert error.value.code == "SCAN_DB_UNAVAILABLE"
    assert not missing.exists()


def test_scan_is_read_only(business) -> None:
    before = business.read_bytes()
    scan_sqlite(business)
    scan_uniqueness(business, TABLE, "org_no")
    assert business.read_bytes() == before


def test_scan_excludes_sqlite_internal_tables(tmp_path) -> None:
    path = tmp_path / "internal.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE visible (a TEXT)")
        db.execute("CREATE VIRTUAL TABLE hidden USING fts5(body)")
    names = {table.name for table in scan_sqlite(path).tables}
    assert "visible" in names
    assert not any(name.startswith("sqlite_") for name in names)


def test_scan_result_round_trips_through_the_repository(repo, business) -> None:
    scanned = scan_sqlite(business)
    repo.register_source(DataSource("real", "真实库", "sqlite", "sqlite", default_schema=SCHEMA))
    repo.save_tables("real", scanned.tables, keys=scanned.keys)
    catalog = repo.load_catalog("real")
    for table in scanned.tables:
        assert catalog.columns(table.name, SCHEMA) == {column.name for column in table.columns}
    assert repo.load_tables("real") == scanned.tables


# ---------------------------------------------------------------------------
# 唯一性观测：这是证据而不是声明
# ---------------------------------------------------------------------------


def test_uniqueness_observation_on_real_data(business) -> None:
    unique, rows = scan_uniqueness(business, TABLE, "org_no")
    assert rows > 0
    assert unique is False  # 同一机构有多行，连接它会扩行


def test_uniqueness_distinguishes_unique_duplicate_and_null(tmp_path) -> None:
    path = tmp_path / "uniq.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE t (k TEXT)")
        db.execute("INSERT INTO t VALUES ('a'), ('b'), ('c')")
    assert scan_uniqueness(path, "t", "k") == (True, 3)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO t VALUES ('a')")
    assert scan_uniqueness(path, "t", "k") == (False, 4)
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM t")
        db.execute("INSERT INTO t VALUES ('a'), ('b'), (NULL)")
    # COUNT(DISTINCT) 忽略 NULL：含 NULL 的连接列被判不唯一，因为 NULL 连不上任何行。
    assert scan_uniqueness(path, "t", "k") == (False, 3)


def test_uniqueness_on_missing_database_is_rejected(tmp_path) -> None:
    missing = tmp_path / "nope.db"
    with pytest.raises(PhysicalCatalogError) as error:
        scan_uniqueness(missing, "t", "k")
    assert error.value.code == "SCAN_DB_UNAVAILABLE"
    assert not missing.exists()


# ---------------------------------------------------------------------------
# 键：批次 4 用它核对基数声明，所以列顺序与归属必须精确
# ---------------------------------------------------------------------------


def demo_key(**changes) -> PhysicalKey:
    base = PhysicalKey(
        table=TABLE,
        key_name="pk",
        kind="primary",
        columns=("etl_dt", "org_no", "prd_no"),
        schema_name=SCHEMA,
    )
    return replace(base, **changes)


def test_keys_round_trip_with_column_order(repo) -> None:
    keys = (demo_key(), demo_key(table="dim_org", key_name="uq", kind="unique", columns=("org_no",)))
    repo.save_tables(SOURCE, demo_tables(), keys=keys)
    loaded = repo.load_keys(SOURCE)
    assert {(key.table, key.key_name): key.columns for key in loaded} == {
        (key.table, key.key_name): key.columns for key in keys
    }
    main = next(key for key in loaded if key.table == TABLE)
    assert main.columns == ("etl_dt", "org_no", "prd_no")


def test_key_on_unregistered_table_is_rejected(repo) -> None:
    with pytest.raises(PhysicalCatalogError) as error:
        repo.save_tables(SOURCE, demo_tables(), keys=[demo_key(table="ghost")])
    assert error.value.code == "KEY_INVALID"


def test_key_referencing_unknown_column_is_rejected(repo) -> None:
    repo.save_tables(SOURCE, demo_tables())
    before = repo.load_tables(SOURCE)
    with pytest.raises(PhysicalCatalogError) as error:
        repo.save_tables(SOURCE, demo_tables(), keys=[demo_key(columns=("not_a_column",))])
    assert error.value.code == "KEY_INVALID"
    # 拒绝之后表清单与旧键都得完好，不能留下半份。
    assert repo.load_tables(SOURCE) == before
    assert repo.load_keys(SOURCE) == ()


def test_invalid_key_kind_is_rejected(repo) -> None:
    with pytest.raises(PhysicalCatalogError) as error:
        repo.save_tables(SOURCE, demo_tables(), keys=[demo_key(kind="index")])
    assert error.value.code == "KEY_INVALID"


def test_empty_or_duplicate_key_columns_are_rejected(repo) -> None:
    with pytest.raises(PhysicalCatalogError):
        repo.save_tables(SOURCE, demo_tables(), keys=[demo_key(columns=())])
    with pytest.raises(PhysicalCatalogError):
        repo.save_tables(SOURCE, demo_tables(), keys=[demo_key(columns=("org_no", "ORG_NO"))])


def test_key_without_schema_is_rejected_not_guessed(repo) -> None:
    """schema 为空时拒绝：靠 set 迭代顺序取"第一个 schema" 会随进程漂移。"""
    with pytest.raises(PhysicalCatalogError):
        repo.save_tables(SOURCE, demo_tables(), keys=[demo_key(schema_name="")])


def test_saving_tables_without_keys_clears_old_keys(repo) -> None:
    repo.save_tables(SOURCE, demo_tables(), keys=[demo_key()])
    assert repo.load_keys(SOURCE)
    repo.save_tables(SOURCE, demo_tables())
    assert repo.load_keys(SOURCE) == ()


# ---------------------------------------------------------------------------
# 关系证据：观测结果落库，批次 4 拿它核对 cardinality 声明
# ---------------------------------------------------------------------------


def test_evidence_round_trips(repo, business) -> None:
    repo.save_tables(SOURCE, demo_tables())
    unique, rows = scan_uniqueness(business, TABLE, "org_no")
    evidence = RelationEvidence(
        left_table=TABLE,
        left_column="org_no",
        right_table="dim_org",
        right_column="org_no",
        right_unique=unique,
        scanned_rows=rows,
        note="minimal 库观测",
    )
    repo.save_evidence(SOURCE, [evidence])
    assert repo.load_evidence(SOURCE) == (evidence,)


def test_evidence_pointing_at_unregistered_table_is_rejected(repo) -> None:
    repo.save_tables(SOURCE, demo_tables())
    bad = RelationEvidence("ghost", "a", TABLE, "org_no", right_unique=True)
    with pytest.raises(PhysicalCatalogError) as error:
        repo.save_evidence(SOURCE, [bad])
    assert error.value.code == "EVIDENCE_INVALID"


def test_negative_scanned_rows_is_rejected(repo) -> None:
    repo.save_tables(SOURCE, demo_tables())
    bad = RelationEvidence(TABLE, "org_no", "dim_org", "org_no", True, scanned_rows=-1)
    with pytest.raises(PhysicalCatalogError) as error:
        repo.save_evidence(SOURCE, [bad])
    assert error.value.code == "EVIDENCE_INVALID"


def test_evidence_rejection_keeps_previous_rows(repo) -> None:
    repo.save_tables(SOURCE, demo_tables())
    good = RelationEvidence(TABLE, "org_no", "dim_org", "org_no", True, scanned_rows=6)
    repo.save_evidence(SOURCE, [good])
    bad = RelationEvidence(TABLE, "org_no", "ghost", "org_no", True)
    with pytest.raises(PhysicalCatalogError):
        repo.save_evidence(SOURCE, [bad])
    assert repo.load_evidence(SOURCE) == (good,)


def test_evidence_is_replaced_wholesale(repo) -> None:
    repo.save_tables(SOURCE, demo_tables())
    first = RelationEvidence(TABLE, "org_no", "dim_org", "org_no", True, 6)
    repo.save_evidence(SOURCE, [first])
    second = RelationEvidence(TABLE, "prd_no", "dim_org", "org_no", False, 15)
    repo.save_evidence(SOURCE, [second])
    assert repo.load_evidence(SOURCE) == (second,)
