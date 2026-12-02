"""启动回放演示服务、聊天页和语义治理工作区。

默认是**回放演示**：只回答 cassette 覆盖的问题，不调真实模型，也不需要密钥。
换一份 cassette 就能换演示题目；接真实模型属人工步骤（需要密钥），与 evaluate_real
一样不在本脚本的默认路径里。

默认只监听 127.0.0.1。principal 映射不是认证（ADR-0031），不要把它暴露到公网。

用法::

    uv run python -m scripts.serve
    uv run python -m scripts.serve --port 8010 --business-db build/demo.sqlite
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from app.api import create_app
from app.engine.agent import ReActAgent
from app.engine.audit import SqliteAuditStore
from app.engine.chat import SqliteChatStore
from app.engine.clarify.session import ClarificationService, SQLiteSessionStore
from app.engine.execution import SQLiteExecutor
from app.engine.principals import PrincipalRegistry, demo_principals
from app.engine.query import QueryService
from app.engine.semantic.bank_mini import TABLE
from app.engine.semantic.governance import SemanticGovernance
from app.engine.semantic.loading import load_runtime_catalogs
from app.engine.semantic.physical import SqlitePhysicalRepository
from app.engine.semantic.repository import SqliteSemanticRepository
from app.llm.protocol import Completion, Message
from app.llm.replay import ReplayLLM, ReplayMiss
from scripts.bootstrap_demo import SOURCE_ID, bootstrap
from scripts.demo_query import AQ_001_CASSETTE, AQ_001_QUESTION
from scripts.seed_sqlite_business import seed_business

#: 演示题目。SS-002 用来在浏览器里走「提问 → 澄清 → 跨请求补答 → 出数」。
SS002_QUESTION = "2026年4月末"
SS002_ANSWER = "贷款余额"
SS002_START = Path("tests/cassettes/intent_extraction/EX-018.json")
SS002_REPLY = Path("tests/cassettes/clarification_session/SS-002-reply-1.json")
DEFAULT_CASSETTES = (AQ_001_CASSETTE, SS002_START, SS002_REPLY)

_STATIC = Path(__file__).resolve().parent.parent / "app" / "api" / "static"


class CassetteChain:
    """按顺序试多份 cassette，全未命中才报错。

    单个 `ReplayLLM` 只吃一份 cassette，而一次澄清会话的 start 与 reply 分录在
    不同文件里。`strict=False` 虽然能回落 inner，但会把新调用写进 cassette，
    所以这里用组合而不是回落：每份都严格回放、不落盘。
    """

    def __init__(self, paths: Sequence[Path]) -> None:
        if not paths:
            raise ValueError("至少需要一份 cassette。")
        self._players = [ReplayLLM(path, inner=None, strict=True, autosave=False) for path in paths]

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        timeout_s: float = 120.0,
    ) -> Completion:
        miss: ReplayMiss | None = None
        for player in self._players:
            try:
                return await player.complete(
                    messages, temperature=temperature, max_tokens=max_tokens, timeout_s=timeout_s
                )
            except ReplayMiss as exc:
                miss = exc
        assert miss is not None
        raise miss


def build_app(
    *,
    catalog_db: Path,
    app_db: Path,
    session_db: Path,
    business_db: Path,
    cassettes: Sequence[Path] = DEFAULT_CASSETTES,
    max_rounds: int = 2,
    principals: PrincipalRegistry | None = None,
) -> FastAPI:
    """装配一份可运行的应用。四个库分文件，业务库只读。"""
    if business_db in (session_db, app_db, catalog_db):
        raise ValueError("业务库必须与应用库、会话库、目录库分开。")
    if not business_db.is_file():
        seed_business(business_db)
    governance = SemanticGovernance(
        SqliteSemanticRepository(catalog_db), SqlitePhysicalRepository(catalog_db), source_id=SOURCE_ID
    )
    # 已有版本时保留发布或回滚结果，也保留用户编辑过的种子草稿。
    if governance.current_revision() is None and bootstrap(catalog_db) != 0:
        raise RuntimeError("语义目录初始化失败。")
    catalogs = load_runtime_catalogs(catalog_db, source_id=SOURCE_ID)
    chat = SqliteChatStore(app_db)
    chat.initialize()
    audit = SqliteAuditStore(app_db)
    audit.initialize()
    llm = CassetteChain(cassettes)
    service = QueryService(
        ClarificationService(store=SQLiteSessionStore(session_db), llm=llm, max_rounds=max_rounds),
        catalogs.semantic,
        catalogs.physical,
        SQLiteExecutor(business_db),
        audit,
        agent=ReActAgent(llm),
    )
    app = create_app(
        service=service,
        chat=chat,
        principals=principals or demo_principals(TABLE),
        catalog_revision=catalogs.revision,
        governance=governance,
    )

    @app.get("/", response_class=HTMLResponse)
    def page() -> str:
        return (_STATIC / "index.html").read_text(encoding="utf-8")

    @app.get("/governance", response_class=HTMLResponse)
    def governance_page() -> str:
        return (_STATIC / "governance.html").read_text(encoding="utf-8")

    @app.get("/api/demo")
    def demo_hints() -> dict[str, object]:
        """给页面的演示提示：当前是回放模式，只有这些题目能答。"""
        return {
            "mode": "replay",
            "catalog_revision": app.state.active_query[1],
            "questions": [
                {"question": AQ_001_QUESTION, "note": "直接出数"},
                {"question": SS002_QUESTION, "note": f"先澄清指标，补答「{SS002_ANSWER}」后出数"},
            ],
        }

    return app


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="启动 wenshu 最小聊天服务（回放演示）。")
    parser.add_argument("--catalog-db", type=Path, default=Path("build/catalog.sqlite"))
    parser.add_argument("--app-db", type=Path, default=Path("build/app.sqlite"))
    parser.add_argument("--session-db", type=Path, default=Path("build/session.sqlite"))
    parser.add_argument("--business-db", type=Path, default=Path("build/business.sqlite"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)

    app = build_app(
        catalog_db=args.catalog_db,
        app_db=args.app_db,
        session_db=args.session_db,
        business_db=args.business_db,
    )
    print(f"聊天页：http://{args.host}:{args.port}/（回放演示，只答固定题目）")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
