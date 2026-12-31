"""离线演示 L2 → Agent → 候选改写拦截 → 完整重述。"""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from app.engine.agent import ReActAgent
from app.engine.audit import AuditStore
from app.engine.clarify.session import ClarificationService, SessionResult
from app.engine.clarify.session.store import MemorySessionStore
from app.engine.domain import BANK_MINI_DOMAIN
from app.engine.execution import SQLiteExecutor
from app.engine.query import QueryService
from app.engine.scope import Scope
from app.engine.semantic.bank_mini import ORG_TABLE, TABLE
from app.engine.semantic.loading import load_runtime_catalogs
from app.llm.protocol import LLMClient
from app.llm.replay import ReplayLLM
from scripts.bootstrap_demo import bootstrap
from scripts.seed_sqlite_business import seed_business

QUESTION = "2026年4月末贷款余额最高的两家机构是哪些？"
CASSETTE = Path(__file__).resolve().parents[1] / "tests/cassettes/agent/ranking.json"


async def run(llm: LLMClient, *, database_url: str | None = None) -> dict:
    with TemporaryDirectory(prefix="wenshu-agent-") as temporary:
        directory = Path(temporary)
        catalog_db = directory / "catalog.sqlite"
        business_db = directory / "business.sqlite"
        with redirect_stdout(sys.stderr):
            if bootstrap(catalog_db) != 0:
                raise RuntimeError("无法初始化演示目录。")
        seed_business(business_db)
        catalogs = load_runtime_catalogs(catalog_db)
        audit = AuditStore(database_url, namespace="agent-demo")
        try:
            service = QueryService(
                ClarificationService(
                    store=MemorySessionStore(),
                    llm=llm,
                    prompt_profile=BANK_MINI_DOMAIN.prompt_profile,
                ),
                catalogs.semantic,
                catalogs.physical,
                SQLiteExecutor(business_db),
                audit,
                agent=ReActAgent(llm, prompt_profile=BANK_MINI_DOMAIN.prompt_profile),
                dialect=BANK_MINI_DOMAIN.dialect,
                policy=BANK_MINI_DOMAIN.policy,
            )
            outcome = await service.start(
                QUESTION,
                owner_key="agent-demo",
                catalog_revision=catalogs.revision,
                scope=Scope.of([TABLE, ORG_TABLE]),
            )
            if (
                not isinstance(outcome, SessionResult)
                or outcome.status != "awaiting_question"
                or outcome.clarification is None
            ):
                raise RuntimeError("回放演示未拦截候选 Intent 改写。")
            record = audit.runs(outcome.session_id)[0]
            steps = []
            for event in record.events:
                if event["kind"] == "agent_step":
                    steps.append(json.loads(str(event["detail"])))
            return {
                "question": QUESTION,
                "catalog_revision": record.run.catalog_revision,
                "route": record.run.route,
                "status": outcome.status,
                "message": outcome.clarification.question,
                "result": None,
                "steps": steps,
            }
        finally:
            audit.close()


def main() -> int:
    llm = ReplayLLM(CASSETTE, strict=True, autosave=False)
    print(json.dumps(asyncio.run(run(llm)), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
