"""共享测试夹具。

编译器/校验/模型夹具保持纯内存；平台仓储相关夹具自 S-1（ADR-0057）起连接 Docker ``platform-db``
（或 CI 同名 service），通过模板库克隆给每个测试独立数据库，绝不互相污染也不跳过。
"""

from __future__ import annotations

from collections.abc import Iterator
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from alembic import command
from app.engine.control.repository import ControlRepository
from app.engine.semantic.models import Intent, TimeRange
from app.engine.validation.catalog import Catalog
from app.engine.validation.policy import Scope, ValidationPolicy
from app.platform_db.engine import (
    alembic_config,
    make_platform_engine,
    resolve_platform_database_url,
)
from tests.constants import DIALECT

__all__ = ["DIALECT", "catalog", "intent_loan_balance", "policy", "scope"]


@pytest.fixture
def catalog() -> Catalog:
    """一个最小的假银行库结构。

    刻意保留了真实库里常见的坑：

    * ``org_no`` 与 ``accounting_org_no`` 同时存在（同义字段冗余）
    * ``prd_nm`` 是名称字段（触发 R-NAME-001）
    * ``etl_dt`` 是月末快照列（触发 R-COMP-001）
    * 表名带 ``qa_`` 前缀，模仿回归 fixture 的命名
    """
    return Catalog.from_mapping(
        {
            "public": {
                "qa_loan_acc_detail": [
                    "etl_dt",
                    "borrow_note_no",
                    "org_no",
                    "org_nm",
                    "accounting_org_no",
                    "prd_no",
                    "prd_nm",
                    "fiv_lev_cla_flag",
                    "overdue_day",
                    "current_balnc_cny",
                    "ecl_final",
                ],
                "qa_writeoff_detail": [
                    "writeoff_id",
                    "etl_dt",
                    "source_account_no",
                    "writeoff_principal",
                    "recovered_amount",
                ],
                "qa_credit_card_detail": [
                    "etl_dt",
                    "card_account_no",
                    "current_balance",
                    "nonperforming_balance",
                ],
                "rpt_npl_by_product_202604": ["stat_month", "prd_no", "npl_rate"],
                "rpt_npl_by_product_202605": ["stat_month", "prd_no", "npl_rate"],
            }
        }
    )


@pytest.fixture
def policy() -> ValidationPolicy:
    return ValidationPolicy()


@pytest.fixture
def scope() -> Scope:
    return Scope.of(["qa_loan_acc_detail", "qa_writeoff_detail"])


@pytest.fixture
def intent_loan_balance() -> Intent:
    return Intent(
        metric="loan_balance",
        time_range=TimeRange(grain="month_end", raw="2026年4月末"),
    )


# -- 平台 PostgreSQL 测试隔离夹具（S-1） ------------------------------------


@pytest.fixture(scope="session")
def pg_admin_engine() -> Iterator[sa.Engine]:
    """连到 maintenance 库 ``postgres`` 的管理员连接（AUTOCOMMIT 以支持建/删测试库）。"""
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


@pytest.fixture(scope="session")
def pg_template_url(pg_admin_engine: sa.Engine) -> Iterator[str]:
    """建好 Alembic 基线的模板库（模板库无活跃连接，供快速 TEMPLATE 克隆）。"""
    name = f"wenshu_s1_tpl_{uuid4().hex[:12]}"
    with pg_admin_engine.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(resolve_platform_database_url()).set(database=name).render_as_string(hide_password=False)
    try:
        command.upgrade(alembic_config(url), "head")
        yield url
    finally:
        with pg_admin_engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


@pytest.fixture
def pg_platform_url(pg_admin_engine: sa.Engine, pg_template_url: str) -> Iterator[str]:
    """每个测试从模板库克隆一份独立平台 PG 数据库，测试结束强制删除。"""
    name = f"wenshu_test_{uuid4().hex[:12]}"
    tpl_name = make_url(pg_template_url).database
    with pg_admin_engine.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}" TEMPLATE "{tpl_name}"'))
    url = make_url(resolve_platform_database_url()).set(database=name).render_as_string(hide_password=False)
    try:
        yield url
    finally:
        with pg_admin_engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


@pytest.fixture
def pg_platform_engine(pg_platform_url: str) -> Iterator[sa.Engine]:
    engine = make_platform_engine(pg_platform_url, poolclass=NullPool)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def control_repo(pg_platform_engine: sa.Engine) -> Iterator[ControlRepository]:
    repo = ControlRepository(pg_platform_engine)
    repo.initialize()
    yield repo
    repo.close()
