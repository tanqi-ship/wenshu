"""扫描任务 HTTP 端点。"""

from __future__ import annotations

from fastapi import FastAPI, Request

from app.engine.datasource.scan import DataSourceScanService
from app.engine.identity import IdentityProvider, IdentityRequest


def _authorize_scan(control, source_id: str, subject_id: str, role: str) -> None:
    connection = control.connection(source_id)
    domain = control.domain(connection.domain_id)
    if control.members(domain.workspace_id):
        control.authorize_domain(domain.workspace_id, subject_id, domain.domain_id, role)


def register_scan_routes(app: FastAPI, *, scans: DataSourceScanService, identity: IdentityProvider) -> None:
    def subject_of(request: Request) -> str:
        """主体由可信身份解析得到，不接受客户端在头或参数里自称的 subject。"""
        return identity.resolve(IdentityRequest(request.headers)).subject_id

    @app.post("/api/scans")
    def create_scan(request: Request, source_id: str) -> dict[str, object]:
        _authorize_scan(scans.control, source_id, subject_of(request), "governor")
        return {"job_id": scans.scan(source_id)}

    @app.get("/api/scans")
    def list_scans(request: Request, source_id: str = "") -> dict[str, object]:
        subject = subject_of(request)
        if source_id:
            _authorize_scan(scans.control, source_id, subject, "viewer")
        return {"scans": [_job_view(item) for item in scans.control.scan_jobs(source_id)]}

    @app.get("/api/scans/{job_id}")
    def read_scan(job_id: int, request: Request) -> dict[str, object]:
        job = scans.control.scan_job(job_id)
        _authorize_scan(scans.control, job.source_id, subject_of(request), "viewer")
        return {
            "scan": _job_view(job),
            "diffs": [_diff_view(item) for item in scans.control.scan_diffs(job_id)],
        }

    @app.post("/api/scans/{job_id}/apply")
    def apply_scan(job_id: int, request: Request) -> dict[str, object]:
        job = scans.control.scan_job(job_id)
        _authorize_scan(scans.control, job.source_id, subject_of(request), "governor")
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
