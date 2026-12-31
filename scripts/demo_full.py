"""离线演示 M9 的完整闭环：治理、聊天、双路由、语义漂移拦截、审计和 MCP。"""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from httpx import ASGITransport, AsyncClient

from app.engine.audit import AuditStore
from app.engine.principals import Principal, PrincipalRegistry
from app.engine.scope import Scope
from app.engine.semantic.bank_mini import ORG_TABLE, TABLE
from app.platform_db.namespace import namespace_for_locator
from scripts.demo_agent import CASSETTE as RANKING_CASSETTE
from scripts.demo_agent import QUESTION as AGENT_QUESTION
from scripts.demo_mcp import INTENT as MCP_INTENT
from scripts.demo_mcp import connect as connect_mcp
from scripts.demo_query import AQ_001_CASSETTE, AQ_001_QUESTION
from scripts.serve import build_app

ROOT = Path(__file__).resolve().parents[1]
PRINCIPAL = "head-office"
NEW_REVISION = "bank-mini-v2"


async def _request(client: AsyncClient, method: str, path: str, **kwargs) -> dict:
    response = await client.request(method, path, **kwargs)
    if response.is_error:
        raise RuntimeError(f"{method} {path} 失败（{response.status_code}）{response.text}")
    return response.json()


async def _publish(client: AsyncClient) -> dict:
    current = await _request(client, "GET", "/api/catalog")
    document = current["document"]
    document["revision"] = NEW_REVISION
    metric = next(metric for metric in document["metrics"] if metric["code"] == "loan_balance")
    metric["formula"] = f"({metric['formula']}) * 2"
    draft_url = f"/api/drafts/{NEW_REVISION}"
    saved = await _request(
        client, "POST", "/api/drafts", json={"draft_id": NEW_REVISION, "document": document}
    )
    validated = await _request(client, "POST", f"{draft_url}/validate")
    if not validated["ok"]:
        raise RuntimeError(f"演示草稿校验失败 {validated['issues']}")
    published = await _request(
        client,
        "POST",
        f"{draft_url}/publish",
        json={
            "revision": NEW_REVISION,
            "note": "M9 合成数据口径演示",
            "expected_content_hash": saved["content_hash"],
        },
    )
    diff = await _request(
        client, "GET", "/api/diff", params={"before": current["revision"], "after": published["current"]}
    )
    return {
        "initial_revision": current["revision"],
        "published_revision": published["current"],
        "content_hash": published["content_hash"],
        "validation": {"ok": validated["ok"], "issue_count": len(validated["issues"])},
        "changed_fields": diff["changes"],
    }


async def _ask(client: AsyncClient, thread_id: str, question: str, *, expected_kind: str = "answer") -> dict:
    answer = await _request(client, "POST", "/api/ask", json={"thread_id": thread_id, "question": question})
    if answer["kind"] != expected_kind:
        raise RuntimeError(
            f"演示查询预期 {expected_kind}，实际为 {answer['kind']}（{answer['status']}）{answer['message']}"
        )
    return {"question": question, **answer}


async def _query_mcp(catalog_db: Path, business_db: Path, *, database_url: str | None = None) -> dict:
    async with (
        asyncio.timeout(30),
        connect_mcp(catalog_db, business_db, PRINCIPAL, database_url=database_url) as session,
    ):
        response = await session.call_tool("execute_intent", {"intent": MCP_INTENT})
    if response.isError or not response.structuredContent:
        raise RuntimeError("MCP 调用未成功。")
    return response.structuredContent


async def run(*, database_url: str | None = None) -> dict:
    with TemporaryDirectory(prefix="wenshu-full-demo-") as temporary:
        directory = Path(temporary)
        catalog_db = directory / "catalog.sqlite"
        app_db = directory / "app.sqlite"
        business_db = directory / "business.sqlite"
        principals = PrincipalRegistry(
            [Principal(PRINCIPAL, PRINCIPAL, "总行", Scope.of([TABLE, ORG_TABLE]), can_govern=True)]
        )
        with redirect_stdout(sys.stderr):
            app = build_app(
                catalog_db=catalog_db,
                app_db=app_db,
                session_db=directory / "session.sqlite",
                business_db=business_db,
                cassettes=(RANKING_CASSETTE, ROOT / AQ_001_CASSETTE),
                principals=principals,
                control_url=database_url,
            )
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://demo", headers={"X-Principal": PRINCIPAL}
        ) as client:
            thread = await _request(client, "POST", "/api/threads", json={"title": "M9 完整闭环演示"})
            thread_id = thread["thread_id"]
            compiler = await _ask(client, thread_id, AQ_001_QUESTION)
            agent = await _ask(client, thread_id, AGENT_QUESTION, expected_kind="clarification")
            catalog = await _publish(client)
            updated = await _ask(client, thread_id, AQ_001_QUESTION)
            history = await _request(client, "GET", f"/api/threads/{thread_id}/messages")

        mcp = await _query_mcp(catalog_db, business_db, database_url=database_url)
        if (mcp["catalog_revision"], mcp["result"]) != (updated["catalog_revision"], updated["result"]):
            raise RuntimeError("发布后聊天和 MCP 的查询版本或结果不一致。")

        audit = AuditStore(database_url, namespace=namespace_for_locator(app_db))
        queries = []
        for answer, route, status in (
            (compiler, "compiler", "answered"),
            (agent, "agent", "clarified"),
            (updated, "compiler", "answered"),
        ):
            records = audit.runs(answer["session_id"])
            if len(records) != 1 or records[0].run.route != route or records[0].run.status != status:
                raise RuntimeError(f"查询缺少预期的审计记录（{route}/{status}）。")
            record = records[0]
            queries.append(
                {
                    "question": answer["question"],
                    "session_id": answer["session_id"],
                    "status": answer["status"],
                    "message": answer["message"],
                    "result": answer["result"],
                    "audit": {
                        "run_id": record.run_id,
                        "catalog_revision": record.run.catalog_revision,
                        "route": record.run.route,
                        "status": record.run.status,
                        "row_count": record.run.row_count,
                        "steps": [
                            json.loads(e["detail"]) for e in record.events if e["kind"] == "agent_step"
                        ],
                    },
                }
            )

        return {
            "mode": "replay",
            "catalog": catalog,
            "chat": {"thread_id": thread_id, "message_kinds": [m["kind"] for m in history["messages"]]},
            "queries": queries,
            "mcp": mcp,
        }


def main() -> int:
    print(json.dumps(asyncio.run(run()), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
