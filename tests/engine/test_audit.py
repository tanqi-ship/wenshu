"""M6 批次 5：查询运行审计与最小留存。

ADR-0020 第 4 条要求每个运行绑定 ``catalog_revision``、Scope 摘要、路由和校验
结果，且权限原文与敏感结果最小留存。所以这里最有力的断言不是"字段存对了"，
而是**直接读库文件字节，确认权限值、SQL 原文和结果数据根本不在里面**。

另外钉住一条容易被忽略的行为：被拒绝和校验失败的运行也必须留痕。
只记成功的审计等于没有审计。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import text

from app.engine.audit import (
    AuditError,
    AuditStore,
    QueryRun,
    scope_digest,
    sql_digest,
)
from app.engine.clarify.session import ClarificationService, MemorySessionStore
from app.engine.execution import SQLiteExecutor
from app.engine.query import QueryAnswer, QueryRejection, QueryService, QueryValidationError
from app.engine.scope import RowPolicy, Scope
from app.engine.semantic.bank_mini import TABLE, TABLE_COLUMNS, semantic_catalog
from app.engine.validation.catalog import Catalog
from app.llm.replay import ReplayLLM
from scripts.demo_query import AQ_001_CASSETTE, AQ_001_QUESTION
from scripts.seed_sqlite_business import seed_business


@pytest.fixture
def store(pg_platform_url):
    audit = AuditStore(pg_platform_url, namespace="audit-test")
    yield audit
    audit.close()


def _stored_text(store: AuditStore) -> str:
    with store.engine.connect() as conn:
        runs = (
            conn.execute(
                text("SELECT * FROM runtime.query_run WHERE namespace = :ns"),
                {"ns": store.namespace},
            )
            .mappings()
            .all()
        )
        events = conn.execute(text("SELECT * FROM runtime.audit_event")).mappings().all()
    return repr([list(r.values()) for r in runs] + [list(e.values()) for e in events])


def policy_scope() -> Scope:
    return Scope.of(
        [TABLE],
        row_policies=(RowPolicy(table=TABLE, column="org_no", values=("B001", "B002"), operator="in"),),
    )


def demo_run(**changes) -> QueryRun:
    base = QueryRun(
        session_id="11111111-1111-4111-8111-111111111111",
        owner_key="test-owner",
        catalog_revision="v1",
        scope_digest=scope_digest(policy_scope()),
        status="answered",
        sql_digest=sql_digest("SELECT 1"),
        row_count=3,
    )
    return replace(base, **changes)


# ---------------------------------------------------------------------------
# 权限摘要
# ---------------------------------------------------------------------------


def test_scope_digest_ignores_registration_order() -> None:
    first = Scope.of(
        [TABLE],
        row_policies=(RowPolicy(table=TABLE, column="org_no", values=("B002", "B001"), operator="in"),),
    )
    second = Scope.of(
        [TABLE],
        row_policies=(RowPolicy(table=TABLE, column="org_no", values=("B001", "B002"), operator="in"),),
    )
    assert scope_digest(first) == scope_digest(second)


def test_scope_digest_changes_when_permission_changes() -> None:
    narrower = Scope.of(
        [TABLE],
        row_policies=(RowPolicy(table=TABLE, column="org_no", values=("B001",), operator="in"),),
    )
    assert scope_digest(narrower) != scope_digest(policy_scope())


def test_scope_digest_is_irreversible_hex() -> None:
    digest = scope_digest(policy_scope())
    assert len(digest) == 64
    assert "B001" not in digest
    assert TABLE not in digest


# ---------------------------------------------------------------------------
# 存取
# ---------------------------------------------------------------------------


def test_run_round_trips(store) -> None:
    run = demo_run(validation_codes=("UNKNOWN_COLUMN",), truncated=True, note="备注")
    run_id = store.record(run)
    records = store.runs()
    assert len(records) == 1
    assert records[0].run_id == run_id
    assert records[0].run == run


def test_events_are_attached_to_the_run(store) -> None:
    run_id = store.record(demo_run())
    store.event(run_id, "compiled", "路由 A")
    store.event(run_id, "executed")
    record = store.runs()[0]
    assert [event["kind"] for event in record.events] == ["compiled", "executed"]
    assert record.events[0]["detail"] == "路由 A"


def test_runs_can_be_filtered_by_session(store) -> None:
    store.record(demo_run())
    store.record(demo_run(session_id="22222222-2222-4222-8222-222222222222"))
    assert len(store.runs()) == 2
    assert len(store.runs("22222222-2222-4222-8222-222222222222")) == 1


def test_initialize_is_idempotent(store) -> None:
    store.record(demo_run())
    store.initialize()
    store.initialize()
    assert len(store.runs()) == 1


def test_invalid_route_and_status_are_rejected(store) -> None:
    with pytest.raises(AuditError) as error:
        store.record(demo_run(route="react"))
    assert error.value.code == "RUN_INVALID"
    with pytest.raises(AuditError) as error:
        store.record(demo_run(status="ok"))
    assert error.value.code == "RUN_INVALID"


def test_empty_required_fields_are_rejected(store) -> None:
    for name in ("session_id", "owner_key", "catalog_revision", "scope_digest"):
        with pytest.raises(AuditError) as error:
            store.record(demo_run(**{name: "   "}))
        assert error.value.code == "RUN_INVALID"


def test_negative_row_count_is_rejected(store) -> None:
    with pytest.raises(AuditError) as error:
        store.record(demo_run(row_count=-1))
    assert error.value.code == "RUN_INVALID"


def test_elapsed_ms_round_trips_and_negative_is_rejected(store) -> None:
    store.record(demo_run(elapsed_ms=12))
    assert store.runs()[0].run.elapsed_ms == 12
    with pytest.raises(AuditError) as error:
        store.record(demo_run(elapsed_ms=-1))
    assert error.value.code == "RUN_INVALID"


def test_schema_version_mismatch_is_rejected(store) -> None:
    store.initialize()
    with store.engine.begin() as conn:
        conn.execute(text("UPDATE public.alembic_version SET version_num = '99'"))
    with pytest.raises(AuditError) as error:
        store.initialize()
    assert error.value.code == "SCHEMA_VERSION_UNSUPPORTED"


def test_event_requires_run_and_kind(store) -> None:
    with pytest.raises(AuditError):
        store.event(1, "  ")
    with pytest.raises(AuditError) as error:
        store.event(999999, "compiled")
    assert error.value.code == "AUDIT_STORAGE_ERROR"


# ---------------------------------------------------------------------------
# 最小留存：直接读库文件字节
# ---------------------------------------------------------------------------


def test_audit_file_contains_no_permission_plaintext_or_sql(store) -> None:
    scope = policy_scope()
    sql = "SELECT SUM(t1.current_balnc_cny) FROM qa_loan_acc_detail AS t1 WHERE t1.org_no IN ('B001', 'B002')"
    store.record(
        QueryRun(
            session_id="11111111-1111-4111-8111-111111111111",
            owner_key="test-owner",
            catalog_revision="v1",
            scope_digest=scope_digest(scope),
            status="answered",
            sql_digest=sql_digest(sql),
            row_count=2,
        )
    )
    raw = _stored_text(store)
    # 权限值、SQL 原文、业务列名都不该落进审计表。
    assert "B001" not in raw
    assert "B002" not in raw
    assert "current_balnc_cny" not in raw
    assert "IN ('B001'" not in raw


def test_audit_store_contains_no_result_data(tmp_path, pg_platform_url) -> None:
    business = tmp_path / "business.db"
    seed_business(business)
    audit = AuditStore(pg_platform_url, namespace="audit-minimal")
    service = build_service(business, audit)
    result = asyncio.run(
        service.start(AQ_001_QUESTION, owner_key="test-owner", catalog_revision="v1", scope=Scope.of([TABLE]))
    )
    assert isinstance(result, QueryAnswer)
    raw = _stored_text(audit)
    # 结果里的机构名与金额都不能出现在审计记录中，只有行数可以。
    assert "渝北" not in raw
    assert audit.runs()[0].run.row_count == len(result.result.rows)


# ---------------------------------------------------------------------------
# QueryService 接线
# ---------------------------------------------------------------------------


def build_service(business, audit=None, *, physical=None) -> QueryService:
    return QueryService(
        ClarificationService(store=MemorySessionStore(), llm=ReplayLLM(AQ_001_CASSETTE, strict=True)),
        semantic_catalog(),
        physical if physical is not None else Catalog.from_mapping({"main": {TABLE: TABLE_COLUMNS}}),
        SQLiteExecutor(business),
        audit,
    )


async def test_answered_run_records_revision_and_row_count(tmp_path, pg_platform_url) -> None:
    business = tmp_path / "business.db"
    seed_business(business)
    audit = AuditStore(pg_platform_url, namespace="run-answered")
    service = build_service(business, audit)
    scope = policy_scope()
    result = await service.start(
        AQ_001_QUESTION, owner_key="test-owner", catalog_revision="v-demo", scope=scope
    )
    assert isinstance(result, QueryAnswer)
    record = audit.runs()[0].run
    assert record.status == "answered"
    assert record.catalog_revision == "v-demo"
    assert record.scope_digest == scope_digest(scope)
    assert record.route == "compiler"
    assert record.row_count == len(result.result.rows)
    assert record.sql_digest
    assert record.elapsed_ms >= 0


async def test_rejected_run_is_recorded(tmp_path, pg_platform_url) -> None:
    business = tmp_path / "business.db"
    seed_business(business)
    audit = AuditStore(pg_platform_url, namespace="run-rejected")
    service = build_service(business, audit)
    result = await service.start(
        AQ_001_QUESTION,
        owner_key="test-owner",
        catalog_revision="v1",
        scope=Scope.of(["another_table"]),
    )
    assert isinstance(result, QueryRejection)
    record = audit.runs()[0].run
    assert record.status == "rejected"
    assert record.note == "OUT_OF_SCOPE"
    assert record.row_count == 0


async def test_validation_failure_is_recorded_with_codes(tmp_path, pg_platform_url) -> None:
    business = tmp_path / "business.db"
    seed_business(business)
    audit = AuditStore(pg_platform_url, namespace="run-validation-failed")
    # 名字目录缺列：编译能过，L4 必须拦下，而且这次失败要留痕。
    service = build_service(business, audit, physical=Catalog.from_mapping({"main": {TABLE: ("etl_dt",)}}))
    with pytest.raises(QueryValidationError):
        await service.start(
            AQ_001_QUESTION, owner_key="test-owner", catalog_revision="v1", scope=Scope.of([TABLE])
        )
    record = audit.runs()[0].run
    assert record.status == "validation_failed"
    assert record.validation_codes
    assert record.sql_digest


async def test_without_audit_store_behaviour_is_unchanged(tmp_path) -> None:
    business = tmp_path / "business.db"
    seed_business(business)
    service = build_service(business)
    result = await service.start(
        AQ_001_QUESTION, owner_key="test-owner", catalog_revision="v1", scope=Scope.of([TABLE])
    )
    assert isinstance(result, QueryAnswer)
    assert not (tmp_path / "app.sqlite").exists()
