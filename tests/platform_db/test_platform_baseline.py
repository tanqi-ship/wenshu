"""S-1.1 平台库 PG 底座验收：Alembic 基线、元数据一致性、版本只读门禁、约束与回滚。

不打 ``db`` 标记：按 ADR-0057，平台 PG 是平台自身的必要依赖，默认测试直接真跑（CI 配同名服务），
绝不用 skip 掩盖未验证的迁移。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from io import StringIO
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.pool import NullPool

from alembic import command
from app.platform_db.engine import (
    DEFAULT_PLATFORM_DATABASE_URL,
    PlatformSchemaNotReadyError,
    alembic_config,
    check_platform_schema_ready,
    expected_alembic_heads,
    make_platform_engine,
    resolve_platform_database_url,
)
from app.platform_db.schemas import CATALOG_SCHEMA, CONTROL_SCHEMA, PLATFORM_SCHEMAS, RUNTIME_SCHEMA
from app.platform_db.tables import metadata

HEAD_REVISION = "20261231_0001"


@pytest.fixture(scope="session")
def pg_admin_engine() -> Iterator[sa.Engine]:
    """连到 maintenance 库 ``postgres`` 的管理员连接（AUTOCOMMIT 以支持 CREATE/DROP DATABASE）。"""
    admin_url = make_url(resolve_platform_database_url()).set(database="postgres")
    engine = create_engine(
        admin_url.render_as_string(hide_password=False),
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
    )
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        engine.dispose()
        pytest.fail(
            "平台 PostgreSQL 不可达：请先运行 `docker compose up -d platform-db` "
            f"并确认 WENSHU_DATABASE_URL 指向它。原始错误类型：{type(exc).__name__}"
        )
    yield engine
    engine.dispose()


@pytest.fixture
def new_pg_database(pg_admin_engine: sa.Engine) -> Iterator[Callable[[], str]]:
    """创建独立临时数据库（完全隔离，不碰本地 ``wenshu`` 库已有数据），用例结束强制删除。"""
    created: list[str] = []

    def _create() -> str:
        name = f"wenshu_s1_test_{uuid4().hex[:12]}"
        with pg_admin_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        created.append(name)
        base = make_url(resolve_platform_database_url()).set(database=name)
        return base.render_as_string(hide_password=False)

    yield _create

    for name in reversed(created):
        with pg_admin_engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


def _assert_schema_matches_metadata(engine: sa.Engine) -> None:
    inspector = sa.inspect(engine)
    expected_by_schema: dict[str, dict[str, sa.Table]] = {schema: {} for schema in PLATFORM_SCHEMAS}
    for table in metadata.sorted_tables:
        expected_by_schema[table.schema][table.name] = table

    for schema, expected_tables in expected_by_schema.items():
        actual_names = set(inspector.get_table_names(schema=schema))
        if not expected_tables:
            assert actual_names == set(), f"schema {schema} 出现未预期的表：{actual_names}"
            continue
        assert actual_names == set(expected_tables), f"schema {schema} 表集合不一致：{actual_names}"
        for name, expected in expected_tables.items():
            columns = inspector.get_columns(name, schema=schema)
            assert {col["name"] for col in columns} == {col.name for col in expected.columns}, (
                f"{schema}.{name} 列不一致"
            )
            expected_nullable = {col.name: col.nullable for col in expected.columns}
            for col in columns:
                assert col["nullable"] == expected_nullable[col["name"]], (
                    f"{schema}.{name}.{col['name']} nullable 不一致"
                )
            pk_cols = set(inspector.get_pk_constraint(name, schema=schema)["constrained_columns"])
            assert pk_cols == set(expected.primary_key.columns.keys()), f"{schema}.{name} 主键不一致"
            actual_fks = inspector.get_foreign_keys(name, schema=schema)
            expected_fk_sigs = {
                tuple(
                    (
                        el.parent.name,
                        el.column.table.schema,
                        el.column.table.name,
                        el.column.name,
                    )
                    for el in fkc.elements
                )
                for fkc in expected.foreign_key_constraints
            }
            actual_fk_sigs = {
                tuple(
                    (col, fk["referred_schema"], fk["referred_table"], ref_col)
                    for col, ref_col in zip(fk["constrained_columns"], fk["referred_columns"], strict=True)
                )
                for fk in actual_fks
            }
            assert actual_fk_sigs == expected_fk_sigs, f"{schema}.{name} 外键定义不一致"
            actual_indexes = {idx["name"] for idx in inspector.get_indexes(name, schema=schema)}
            assert {idx.name for idx in expected.indexes} <= actual_indexes


def test_resolve_platform_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WENSHU_DATABASE_URL", "postgresql://env_user:env_pass@127.0.0.1:5435/env_db")
    assert resolve_platform_database_url() == "postgresql+psycopg://env_user:env_pass@127.0.0.1:5435/env_db"
    assert (
        resolve_platform_database_url("postgresql://u:p@localhost:5435/db")
        == "postgresql+psycopg://u:p@localhost:5435/db"
    )
    assert resolve_platform_database_url("") == "postgresql+psycopg://env_user:env_pass@127.0.0.1:5435/env_db"
    monkeypatch.delenv("WENSHU_DATABASE_URL")
    assert resolve_platform_database_url() == DEFAULT_PLATFORM_DATABASE_URL

    with pytest.raises(ValueError, match="PostgreSQL"):
        resolve_platform_database_url("sqlite:///./build/platform.sqlite")

    # 密码含 % 时经 attributes 传给 Alembic，不受 configparser 插值破坏
    cfg = alembic_config("postgresql+psycopg://u:p%25word@127.0.0.1:5435/db")
    assert "p%25word" in cfg.attributes["db_url"]


def test_alembic_baseline_lifecycle_and_metadata_parity(new_pg_database: Callable[[], str]) -> None:
    url = new_pg_database()
    engine = make_platform_engine(url, poolclass=NullPool)
    try:
        # 离线模式可生成 SQL（供审查部署使用）
        offline_buf = StringIO()
        offline_cfg = alembic_config(url)
        offline_cfg.output_buffer = offline_buf
        command.upgrade(offline_cfg, "head", sql=True)
        offline_sql = offline_buf.getvalue()
        assert "CREATE SCHEMA IF NOT EXISTS control" in offline_sql
        assert "CREATE EXTENSION IF NOT EXISTS vector" in offline_sql

        command.upgrade(alembic_config(url), "head")
        assert check_platform_schema_ready(engine) == HEAD_REVISION
        assert expected_alembic_heads() == (HEAD_REVISION,)
        _assert_schema_matches_metadata(engine)

        with engine.connect() as conn:
            has_vector = conn.execute(
                text("SELECT COUNT(*) FROM pg_extension WHERE extname = 'vector'")
            ).scalar()
            assert has_vector == 1

        # 重复执行 upgrade 幂等，不丢已写入数据
        with engine.begin() as conn:
            conn.execute(
                metadata.tables["control.workspace"]
                .insert()
                .values(workspace_id="ws_keep", name="保留工作区", created_at="2026-12-31T00:00:00+00:00")
            )
        command.upgrade(alembic_config(url), "head")
        assert check_platform_schema_ready(engine) == HEAD_REVISION
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT COUNT(*) FROM control.workspace WHERE workspace_id = 'ws_keep'")
                ).scalar()
                == 1
            )

        # downgrade base 清空四 schema，版本门禁重新 fail-closed，再次 upgrade 恢复
        command.downgrade(alembic_config(url), "base")
        with pytest.raises(PlatformSchemaNotReadyError):
            check_platform_schema_ready(engine)
        with engine.connect() as conn:
            remaining = conn.execute(
                text("SELECT COUNT(*) FROM information_schema.schemata WHERE schema_name = ANY(:names)"),
                {"names": list(PLATFORM_SCHEMAS)},
            ).scalar()
            assert remaining == 0
        command.upgrade(alembic_config(url), "head")
        assert check_platform_schema_ready(engine) == HEAD_REVISION
        _assert_schema_matches_metadata(engine)
    finally:
        engine.dispose()


def test_version_gate_is_read_only_and_fail_closed(new_pg_database: Callable[[], str]) -> None:
    url = new_pg_database()
    engine = make_platform_engine(url, poolclass=NullPool)
    statements: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.strip().upper())

    try:
        with pytest.raises(PlatformSchemaNotReadyError, match="尚未执行 Alembic"):
            check_platform_schema_ready(engine)
        with engine.connect() as conn:
            schema_count = conn.execute(
                text("SELECT COUNT(*) FROM information_schema.schemata WHERE schema_name = ANY(:names)"),
                {"names": list(PLATFORM_SCHEMAS)},
            ).scalar()
            assert schema_count == 0, "只读版本检查绝不能自建 schema"
        assert statements and all(s.startswith("SELECT") for s in statements), statements

        command.upgrade(alembic_config(url), "head")
        assert check_platform_schema_ready(engine) == HEAD_REVISION

        with engine.begin() as conn:
            conn.execute(text("UPDATE public.alembic_version SET version_num = '9999_wrong_head'"))
        with pytest.raises(PlatformSchemaNotReadyError, match="版本不匹配"):
            check_platform_schema_ready(engine)

        with engine.begin() as conn:
            conn.execute(
                text("UPDATE public.alembic_version SET version_num = :head"),
                {"head": HEAD_REVISION},
            )
        assert check_platform_schema_ready(engine) == HEAD_REVISION
    finally:
        event.remove(engine, "before_cursor_execute", _record)
        engine.dispose()


def test_platform_tables_constraints_identity_and_rollback(new_pg_database: Callable[[], str]) -> None:
    url = new_pg_database()
    command.upgrade(alembic_config(url), "head")
    engine = make_platform_engine(url, poolclass=NullPool)
    t = metadata.tables
    now = "2026-12-31T12:00:00.000000+00:00"

    try:
        # 跨四个 schema 一次事务提交 + server_default 生效 + Identity 自增
        with engine.begin() as conn:
            conn.execute(
                t["control.workspace"].insert().values(workspace_id="ws1", name="默认工作区", created_at=now)
            )
            conn.execute(
                t["control.domain"]
                .insert()
                .values(
                    domain_id="dom1",
                    workspace_id="ws1",
                    name="演示域",
                    domain_code="demo",
                    catalog_db="",
                    app_db="",
                    session_db="",
                    source_id="src1",
                    principal_set="default",
                    created_at=now,
                )
            )
            conn.execute(
                t["catalog.datasource_connection"]
                .insert()
                .values(
                    source_id="src1",
                    domain_id="dom1",
                    kind="postgresql",
                    dsn="postgresql://business",
                    created_at=now,
                    updated_at=now,
                )
            )
            job_ids = [
                conn.execute(
                    t["catalog.scan_job"]
                    .insert()
                    .values(source_id="src1", status="succeeded", started_at=now)
                ).inserted_primary_key[0]
                for _ in range(2)
            ]
            assert job_ids[0] > 0 and job_ids[1] > job_ids[0]

            conn.execute(
                t["catalog.semantic_revision"]
                .insert()
                .values(revision="rev1", content_hash="abc", schema_version=1)
            )
            conn.execute(
                t["catalog.metric"]
                .insert()
                .values(revision="rev1", code="m_total", seq=0, name="总存款", formula="sum(balance)")
            )
            conn.execute(
                t["catalog.data_source"]
                .insert()
                .values(source_id="src1", name="业务库", kind="postgresql", dialect="postgresql")
            )
            conn.execute(
                t["catalog.physical_table"]
                .insert()
                .values(source_id="src1", schema_name="public", table_name="account")
            )
            conn.execute(
                t["catalog.physical_column"]
                .insert()
                .values(
                    source_id="src1",
                    schema_name="public",
                    table_name="account",
                    column_name="balance",
                    ordinal=1,
                    data_type="numeric",
                )
            )
            run_ids = [
                conn.execute(
                    t["runtime.query_run"]
                    .insert()
                    .values(
                        session_id="s1",
                        owner_key="owner1",
                        catalog_revision="rev1",
                        scope_digest="d",
                        route="compiler",
                        status="answered",
                    )
                ).inserted_primary_key[0]
                for _ in range(2)
            ]
            assert run_ids[0] > 0 and run_ids[1] > run_ids[0]

        with engine.connect() as conn:
            domain_row = conn.execute(text("SELECT enabled, cassettes_json FROM control.domain")).one()
            assert domain_row.enabled is True and domain_row.cassettes_json == "[]"
            col_row = conn.execute(text("SELECT nullable FROM catalog.physical_column")).scalar()
            assert col_row is True
            truncated = conn.execute(text("SELECT truncated FROM runtime.query_run")).scalars().all()
            assert truncated == [False, False]

        # 事务中途失败：前面的合法写入也必须整体回滚
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(
                t["control.workspace"]
                .insert()
                .values(workspace_id="ws_partial", name="不应落库", created_at=now)
            )
            conn.execute(
                t["control.workspace_member"]
                .insert()
                .values(workspace_id="ws_missing", subject_id="u1", role="viewer", created_at=now)
            )
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT COUNT(*) FROM control.workspace WHERE workspace_id = 'ws_partial'")
                ).scalar()
                == 0
            )

        # 显式 rollback 与复合外键/唯一约束
        conn = engine.connect()
        trans = conn.begin()
        try:
            conn.execute(
                t["runtime.chat_thread"]
                .insert()
                .values(thread_id="th1", owner_key="o1", title="会话", created_at=now, updated_at=now)
            )
            conn.execute(
                t["runtime.chat_message"]
                .insert()
                .values(thread_id="th1", seq=1, role="user", kind="text", content="你好", created_at=now)
            )
            with pytest.raises(IntegrityError), conn.begin_nested():
                conn.execute(
                    t["runtime.chat_message"]
                    .insert()
                    .values(
                        thread_id="th1",
                        seq=1,
                        role="assistant",
                        kind="text",
                        content="重复 seq",
                        created_at=now,
                    )
                )
            with pytest.raises(IntegrityError), conn.begin_nested():
                conn.execute(
                    t["catalog.dimension_level"]
                    .insert()
                    .values(
                        revision="rev_missing",
                        dimension_code="dim_x",
                        level_key="l1",
                        seq=0,
                        group_by="g",
                    )
                )
            trans.rollback()
        finally:
            conn.close()

        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM runtime.chat_thread")).scalar() == 0
            assert conn.execute(text("SELECT COUNT(*) FROM catalog.dimension_level")).scalar() == 0

        # CONTROL/CATALOG/RUNTIME schema 常量自检（防误改 schema 名导致静默建错位置）
        assert (CONTROL_SCHEMA, CATALOG_SCHEMA, RUNTIME_SCHEMA) == ("control", "catalog", "runtime")
    finally:
        engine.dispose()
