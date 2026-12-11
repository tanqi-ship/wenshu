"""语义治理端点（M7b 批次 1）。

治理层七个接口早已就绪，这里只做 HTTP 暴露，不新写治理逻辑。三条边界：

- **治理权限与查询权限分开**：每个端点都要求 `principal.can_govern`，分行能查自己的数
  但不能改动影响所有人的口径。无权是 403（已识别但不够权限），不是 401。
- **发布/回滚后换掉整个查询服务实例**，新会话立刻用新口径；旧会话续轮时由澄清层
  自己比对 digest 给出 `restart_required`，这里不去改会话。
- **校验失败不推进状态**：`publish_draft` 内部会重新校验，失败时当前版本不动。
"""

from __future__ import annotations

from dataclasses import replace
from threading import Lock
from typing import Annotated, Any

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.api.errors import translate
from app.engine.principals import Principal, PrincipalError, PrincipalRegistry
from app.engine.semantic.catalog_document import from_document, to_document
from app.engine.semantic.diff import diff_documents
from app.engine.semantic.governance import GovernanceError, SemanticGovernance
from app.engine.semantic.repository import catalog_content_hash

PrincipalHeader = Annotated[str, Header()]

#: 需要治理权限的路径前缀。
_GOVERNED = (
    "/api/catalog",
    "/api/revisions",
    "/api/diff",
    "/api/drafts",
    "/api/rollback",
    "/api/datasources",
    "/api/scans",
)


class DraftRequest(BaseModel):
    draft_id: str
    #: `to_document` 形状的整份文档。revision 必须等于 draft_id，避免"文件说 X、实际存 Y"。
    document: dict[str, Any]


class PublishRequest(BaseModel):
    revision: str
    note: str = ""
    expected_content_hash: str | None = None


class RollbackRequest(BaseModel):
    to_revision: str
    reason: str = ""


def _reload(app: FastAPI, governance: SemanticGovernance) -> str:
    """换用当前口径。只换 semantic：物理目录独立演进，不随 revision 快照（ADR-0027）。"""
    revision = governance.current_revision()
    if revision is None:
        raise GovernanceError("NO_CURRENT_REVISION", "还没有当前发布版本。")
    service, _ = app.state.active_query
    # 问数请求一次取走服务和对应的版本号。
    app.state.active_query = (replace(service, semantic=governance.repository.load(revision)), revision)
    return revision


def register_governance_routes(
    app: FastAPI, *, governance: SemanticGovernance, principals: PrincipalRegistry
) -> None:
    # 单进程内串行治理写入，避免保存、发布校验与运行时换版相互交错。
    writes = Lock()

    def govern(x_principal: str) -> Principal:
        principal = principals.resolve(x_principal)
        if not principal.can_govern:
            raise PrincipalError("GOVERNANCE_FORBIDDEN", "当前调用方没有语义治理权限。")
        return principal

    @app.middleware("http")
    async def governance_guard(request: Request, call_next: Any) -> Any:
        """权限必须是第一道门。

        FastAPI 先做请求体/查询参数校验再进路由函数，若只在路由里查权限，
        未授权调用方发一个非法 body 就能拿到 400 而不是 403，等于把参数形状
        泄给了无权者。所以在 middleware 里先拦。
        """
        path = request.url.path
        if any(path == prefix or path.startswith(prefix + "/") for prefix in _GOVERNED):
            try:
                principal = principals.resolve(request.headers.get("x-principal", ""))
            except PrincipalError as exc:
                return JSONResponse(status_code=401, content=translate(exc).body())
            if not principal.can_govern:
                error = PrincipalError("GOVERNANCE_FORBIDDEN", "当前调用方没有语义治理权限。")
                return JSONResponse(status_code=403, content=translate(error).body())
        return await call_next(request)

    def document_of(revision: str) -> dict[str, Any]:
        meta = governance.repository.describe(revision)
        catalog = governance.repository.load(revision)
        return to_document(catalog, revision=revision, source=str(meta["source"]), note=str(meta["note"]))

    @app.get("/api/catalog")
    def read_catalog(revision: str = "", x_principal: PrincipalHeader = "") -> dict[str, Any]:
        govern(x_principal)
        target = revision or governance.current_revision()
        if not target:
            raise GovernanceError("NO_CURRENT_REVISION", "还没有当前发布版本。")
        meta = governance.repository.describe(target)
        return {
            "revision": target,
            "current": governance.current_revision(),
            "content_hash": meta["content_hash"],
            "document": document_of(target),
        }

    @app.get("/api/revisions")
    def list_revisions(x_principal: PrincipalHeader = "") -> dict[str, Any]:
        govern(x_principal)
        with writes:
            current = governance.current_revision()
            published = {entry["revision"] for entry in governance.publications()}
            revisions = governance.repository.revisions()
        items = []
        for revision in revisions:
            meta = governance.repository.describe(revision)
            items.append(
                {
                    "revision": revision,
                    "content_hash": meta["content_hash"],
                    "source": meta["source"],
                    "note": meta["note"],
                    "is_current": revision == current,
                    "was_published": revision in published,
                }
            )
        return {"current": current, "revisions": items}

    @app.get("/api/diff")
    def diff_revisions(before: str, after: str, x_principal: PrincipalHeader = "") -> dict[str, Any]:
        govern(x_principal)
        diff = diff_documents(document_of(before), document_of(after))
        return {
            "before": before,
            "after": after,
            "semantic_identical": diff.semantic_identical,
            "reordered": list(diff.reordered),
            "meta": list(diff.meta),
            "changes": [
                {
                    "namespace": c.namespace,
                    "key": c.key,
                    "kind": c.kind,
                    "fields": list(c.fields),
                }
                for c in diff.changes
            ],
            "lines": list(diff.render()),
        }

    @app.get("/api/drafts")
    def list_drafts(x_principal: PrincipalHeader = "") -> dict[str, Any]:
        govern(x_principal)
        return {"drafts": list(governance.drafts())}

    @app.post("/api/drafts")
    def save_draft(payload: DraftRequest, x_principal: PrincipalHeader = "") -> dict[str, Any]:
        govern(x_principal)
        draft_id = payload.draft_id.strip()
        if not draft_id:
            raise GovernanceError("DRAFT_INVALID", "草稿标识不能为空。")
        if payload.document.get("revision") != draft_id:
            raise GovernanceError(
                "DRAFT_INVALID", "文档里的 revision 必须等于 draft_id，避免两份标识不一致。"
            )
        parsed = from_document(payload.document)
        with writes:
            digest = governance.save_draft(draft_id, parsed.catalog, note=parsed.note)
        return {"draft_id": draft_id, "content_hash": digest}

    @app.get("/api/drafts/{draft_id}")
    def read_draft(draft_id: str, x_principal: PrincipalHeader = "") -> dict[str, Any]:
        govern(x_principal)
        return {"draft_id": draft_id, "document": governance.load_draft_document(draft_id)}

    @app.post("/api/drafts/{draft_id}/validate")
    def validate_draft(draft_id: str, x_principal: PrincipalHeader = "") -> dict[str, Any]:
        govern(x_principal)
        with writes:
            report = governance.validate_draft(draft_id)
        return _report_out(report)

    @app.post("/api/drafts/{draft_id}/publish")
    def publish_draft(draft_id: str, payload: PublishRequest, x_principal: PrincipalHeader = "") -> Any:
        govern(x_principal)
        with writes:
            return publish_and_reload(draft_id, payload)

    def publish_and_reload(draft_id: str, payload: PublishRequest) -> Any:
        expected = payload.expected_content_hash
        if expected is not None and catalog_content_hash(governance.load_draft(draft_id)) != expected:
            raise GovernanceError("DRAFT_CHANGED", "草稿已被其他请求更新，请重新加载后校验。")
        try:
            digest = governance.publish_draft(draft_id, payload.revision, note=payload.note)
        except GovernanceError as exc:
            if exc.code != "VALIDATION_FAILED":
                raise
            # 把具体问题清单给配置页；当前版本未被改动，页面可以改完再试。
            report = governance.validate_draft(draft_id)
            return JSONResponse(
                status_code=422,
                content={
                    "error": {
                        "code": "VALIDATION_FAILED",
                        "message": "草稿未通过发布前校验，当前版本未改动。",
                        "issues": _issues_out(report),
                    }
                },
            )
        current = _reload(app, governance)
        return {"revision": payload.revision, "content_hash": digest, "current": current}

    @app.post("/api/rollback")
    def rollback(payload: RollbackRequest, x_principal: PrincipalHeader = "") -> dict[str, Any]:
        govern(x_principal)
        with writes:
            governance.rollback(payload.to_revision, reason=payload.reason)
            current = _reload(app, governance)
        return {"current": current, "rolled_back_to": payload.to_revision}


def _issues_out(report: Any) -> list[dict[str, str]]:
    return [
        {"code": issue.code, "message": issue.message, "path": issue.path, "render": issue.render()}
        for issue in report.issues
    ]


def _report_out(report: Any) -> dict[str, Any]:
    return {
        "content_hash": report.content_hash,
        "ok": report.ok,
        "issues": _issues_out(report),
    }
