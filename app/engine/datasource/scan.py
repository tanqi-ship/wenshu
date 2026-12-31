"""数据源扫描、差异计算和人工确认后的应用。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import NoReturn

import sqlalchemy as sa

from app.engine.control.errors import ControlError
from app.engine.control.models import DataSourceConnection, ScanDiff
from app.engine.control.repository import ControlRepository
from app.engine.datasource.structure import (
    fingerprint,
    snapshot_from_catalog,
    snapshot_from_postgres,
    snapshot_from_sqlite,
    snapshot_to_catalog,
)
from app.engine.semantic.physical import (
    DataSource,
    PgPhysicalRepository,
    PhysicalCatalogError,
    scan_sqlite,
)
from app.engine.semantic.postgres_physical import scan_postgres
from app.platform_db.namespace import namespace_for_locator


def _fail(code: str, message: str) -> NoReturn:
    raise ControlError(code, message)


class DataSourceScanService:
    def __init__(self, control: ControlRepository) -> None:
        self.control = control

    def scan(self, source_id: str) -> int:
        connection = self.control.connection(source_id)
        started = datetime.now(UTC).isoformat(timespec="seconds")
        try:
            snapshot = self._scan_connection(connection)
            raw = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
            diffs = self._diffs(connection, snapshot)
            return self.control.create_scan_with_diffs(
                source_id=source_id,
                started_at=started,
                finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
                fingerprint=fingerprint(snapshot),
                structure_json=raw,
                diffs=diffs,
            )
        except ControlError as exc:
            # 控制库本身读写失败时直接报错，不再向同一库重试写失败任务。
            if exc.code == "CONTROL_STORAGE_ERROR":
                raise
            job_id = self.control.create_scan_job(
                source_id=source_id,
                status="failed",
                started_at=started,
                finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
                error_code=exc.code,
                error_message=self._safe_error(exc.code),
            )
            return job_id
        except PhysicalCatalogError as exc:
            job_id = self.control.create_scan_job(
                source_id=source_id,
                status="failed",
                started_at=started,
                finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
                error_code=getattr(exc, "code", "SCAN_FAILED"),
                error_message=self._safe_error(getattr(exc, "code", "SCAN_FAILED")),
            )
            return job_id
        except Exception:
            job_id = self.control.create_scan_job(
                source_id=source_id,
                status="failed",
                started_at=started,
                finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
                error_code="SCAN_FAILED",
                error_message="数据源扫描失败。",
            )
            return job_id

    def apply(self, job_id: int) -> None:
        job = self.control.scan_job(job_id)
        if job.status != "succeeded":
            _fail("SCAN_JOB_NOT_APPLICABLE", "只有成功的扫描任务才能应用。")
        if job.applied_at:
            _fail("SCAN_JOB_APPLIED", "该扫描任务已经应用过。")
        connection = self.control.connection(job.source_id)
        domain = self.control.domain(connection.domain_id)
        layout = self.control.storage_layout(domain.domain_id, connection.dsn)
        snapshot = json.loads(job.structure_json)
        tables, keys, evidence = snapshot_to_catalog(snapshot)
        physical = PgPhysicalRepository(
            self.control.engine, namespace=namespace_for_locator(layout.catalog_store)
        )
        source = DataSource(
            source_id=connection.source_id,
            name=connection.source_id,
            kind=connection.kind,
            dialect=connection.kind,
            default_schema=connection.default_schema,
            readonly=True,
        )
        try:
            with self.control.engine.begin() as conn:
                physical._register_source(conn, source)
                physical._save_scan(conn, connection.source_id, tables, keys=keys, evidence=evidence)
                self.control.mark_scan_applied(job_id, _conn=conn)
        except (ControlError, PhysicalCatalogError):
            raise
        except sa.exc.SQLAlchemyError as exc:
            raise ControlError("CONTROL_STORAGE_ERROR", "物理目录应用失败，已整体回滚。") from exc

    def _scan_connection(self, connection: DataSourceConnection) -> dict[str, object]:
        schemas = connection.allowed_schemas or ((connection.default_schema or "main"),)
        tables = connection.allowed_tables or None
        if connection.kind == "sqlite":
            if tables is not None:
                allowed = {table for schema, table in tables if schema == schemas[0]}
                result = scan_sqlite(connection.dsn, schema_name=schemas[0])
                result = result.__class__(
                    tuple(item for item in result.tables if item.name in allowed), result.keys
                )
            else:
                result = scan_sqlite(connection.dsn, schema_name=schemas[0])
            return snapshot_from_sqlite(result)
        if connection.kind == "postgresql":
            return snapshot_from_postgres(scan_postgres(connection.dsn, schemas=schemas, tables=tables))
        _fail("DATASOURCE_KIND_UNSUPPORTED", "只支持 sqlite 与 postgresql。")

    def _diffs(self, connection: DataSourceConnection, snapshot: dict[str, object]) -> tuple[ScanDiff, ...]:
        domain = self.control.domain(connection.domain_id)
        layout = self.control.storage_layout(domain.domain_id, connection.dsn)
        physical = PgPhysicalRepository(
            self.control.engine, namespace=namespace_for_locator(layout.catalog_store)
        )
        try:
            current = snapshot_from_catalog(
                physical.load_tables(connection.source_id),
                physical.load_keys(connection.source_id),
                physical.load_evidence(connection.source_id),
            )
        except PhysicalCatalogError:
            current = {"tables": [], "evidence": []}
        # 占位 job_id 仅用于过 ScanDiff 模型校验，落库时由仓储绑定真实 job_id。
        return tuple(_diff_snapshot(1, current, snapshot))

    @staticmethod
    def _safe_error(code: str) -> str:
        return {"SCAN_DB_UNAVAILABLE": "业务库不可用。", "SCAN_CONNECTION_FAILED": "数据源连接失败。"}.get(
            code, "数据源扫描失败。"
        )


def _diff_snapshot(job_id: int, before: dict[str, object], after: dict[str, object]) -> list[ScanDiff]:
    result: list[ScanDiff] = []
    before_tables = {
        (str(item.get("schema")), str(item.get("table"))): item for item in before.get("tables", [])
    }
    after_tables = {
        (str(item.get("schema")), str(item.get("table"))): item for item in after.get("tables", [])
    }
    for schema, table in sorted(after_tables.keys() - before_tables.keys()):
        result.append(ScanDiff(job_id, len(result) + 1, "table_added", schema, table))
    for schema, table in sorted(before_tables.keys() - after_tables.keys()):
        result.append(ScanDiff(job_id, len(result) + 1, "table_removed", schema, table))
    for identity in sorted(before_tables.keys() & after_tables.keys()):
        before_table = before_tables[identity]
        after_table = after_tables[identity]
        before_columns = {str(item.get("name")): item for item in before_table.get("columns", [])}
        after_columns = {str(item.get("name")): item for item in after_table.get("columns", [])}
        for column in sorted(after_columns.keys() - before_columns.keys()):
            result.append(ScanDiff(job_id, len(result) + 1, "column_added", identity[0], identity[1], column))
        for column in sorted(before_columns.keys() - after_columns.keys()):
            result.append(
                ScanDiff(job_id, len(result) + 1, "column_removed", identity[0], identity[1], column)
            )
        for column in sorted(before_columns.keys() & after_columns.keys()):
            if before_columns[column] != after_columns[column]:
                result.append(
                    ScanDiff(job_id, len(result) + 1, "column_changed", identity[0], identity[1], column)
                )
        before_keys = {str(item.get("name")): item for item in before_table.get("keys", [])}
        after_keys = {str(item.get("name")): item for item in after_table.get("keys", [])}
        for key in sorted(after_keys.keys() - before_keys.keys()):
            result.append(
                ScanDiff(job_id, len(result) + 1, "key_added", identity[0], identity[1], detail=key)
            )
        for key in sorted(before_keys.keys() - after_keys.keys()):
            result.append(
                ScanDiff(job_id, len(result) + 1, "key_removed", identity[0], identity[1], detail=key)
            )
        for key in sorted(before_keys.keys() & after_keys.keys()):
            if before_keys[key] != after_keys[key]:
                result.append(
                    ScanDiff(job_id, len(result) + 1, "key_removed", identity[0], identity[1], detail=key)
                )
                result.append(
                    ScanDiff(job_id, len(result) + 1, "key_added", identity[0], identity[1], detail=key)
                )
    before_evidence = {
        _evidence_key(item): item for item in before.get("evidence", []) if isinstance(item, dict)
    }
    after_evidence = {
        _evidence_key(item): item for item in after.get("evidence", []) if isinstance(item, dict)
    }
    for key in sorted(after_evidence.keys() - before_evidence.keys()):
        result.append(
            ScanDiff(
                job_id,
                len(result) + 1,
                "evidence_added",
                key[0],
                key[1],
                key[2],
                detail=json.dumps(after_evidence[key], ensure_ascii=False, sort_keys=True),
            )
        )
    for key in sorted(before_evidence.keys() - after_evidence.keys()):
        result.append(
            ScanDiff(
                job_id,
                len(result) + 1,
                "evidence_removed",
                key[0],
                key[1],
                key[2],
                detail=json.dumps(before_evidence[key], ensure_ascii=False, sort_keys=True),
            )
        )
    for key in sorted(before_evidence.keys() & after_evidence.keys()):
        if before_evidence[key] != after_evidence[key]:
            result.append(
                ScanDiff(
                    job_id,
                    len(result) + 1,
                    "evidence_changed",
                    key[0],
                    key[1],
                    key[2],
                    detail=json.dumps(after_evidence[key], ensure_ascii=False, sort_keys=True),
                )
            )
    return result


def _evidence_key(item: dict[str, object]) -> tuple[str, str, str]:
    return (
        str(item.get("left_schema", "")),
        str(item.get("left_table", "")),
        str(item.get("left_column", "")),
    )
