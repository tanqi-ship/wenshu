"""扫描任务 HTTP 端点。"""

from __future__ import annotations

from typing import Annotated

from fastapi import FastAPI, Header

from app.engine.datasource.scan import DataSourceScanService

PrincipalHeader = Annotated[str, Header()]


def _authorize_scan(control, source_id: str, principal_id: str, role: str) -> None:
    connection = control.connection(source_id)
    domain = control.domain(connection.domain_id)
    if control.members(domain.workspace_id):
        control.authorize_domain(domain.workspace_id, principal_id, domain.domain_id, role)


def register_scan_routes(app: FastAPI, *, scans: DataSourceScanService) -> None:
    @app.post("/api/scans")
    def create_scan(source_id: str, x_principal: PrincipalHeader = "") -> dict[str, object]:
        _authorize_scan(scans.control, source_id, x_principal, "governor")
        return {"job_id": scans.scan(source_id)}

    @app.get("/api/scans")
    def list_scans(source_id: str = "", x_principal: PrincipalHeader = "") -> dict[str, object]:
        if source_id:
            _authorize_scan(scans.control, source_id, x_principal, "viewer")
        return {"scans": [_job_view(item) for item in scans.control.scan_jobs(source_id)]}

    @app.get("/api/scans/{job_id}")
    def read_scan(job_id: int, x_principal: PrincipalHeader = "") -> dict[str, object]:
        job = scans.control.scan_job(job_id)
        _authorize_scan(scans.control, job.source_id, x_principal, "viewer")
        return {
            "scan": _job_view(job),
            "diffs": [_diff_view(item) for item in scans.control.scan_diffs(job_id)],
        }

    @app.post("/api/scans/{job_id}/apply")
    def apply_scan(job_id: int, x_principal: PrincipalHeader = "") -> dict[str, object]:
        job = scans.control.scan_job(job_id)
        _authorize_scan(scans.control, job.source_id, x_principal, "governor")
        scans.apply(job_id)
        return {"job_id": job_id, "applied": True}


def _job_view(job: object) -> dict[str, object]:
    return {
        "job_id": job.job_id,
        "source_id": job.source_id,
        "status": job.status,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "fingerprint": job.fingerprint,
        "error_code": job.error_code,
        "error_message": job.error_message,
        "applied_at": job.applied_at,
    }


def _diff_view(diff: object) -> dict[str, object]:
    return {
        "seq": diff.seq,
        "kind": diff.kind,
        "schema_name": diff.schema_name,
        "table_name": diff.table_name,
        "column_name": diff.column_name,
        "detail": diff.detail,
    }
