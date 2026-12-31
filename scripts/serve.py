"""启动聊天服务和语义治理工作区。

回放：uv run python -m scripts.serve
真实模型：uv run --env-file .env python -m scripts.serve --llm-mode real

默认监听 127.0.0.1。调用方采用本地演示映射（ADR-0031）。
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict

from app.api import create_app
from app.api.explore import register_exploration
from app.config import Settings
from app.engine.agent import ReActAgent
from app.engine.audit import AuditStore
from app.engine.chat import ChatStore
from app.engine.clarify.session import ClarificationService, PgSessionStore
from app.engine.control import (
    ControlError,
    ControlRepository,
    DataSourceConnection,
    DomainRecord,
)
from app.engine.datasource.connection import DataSourceConnectionService
from app.engine.datasource.scan import DataSourceScanService
from app.engine.domain import BANK_MINI_DOMAIN, CHINOOK_DOMAIN, get_domain_spec
from app.engine.execution import ExecutionError, SQLiteExecutor
from app.engine.identity import IdentityError, IdentityProvider, LocalIdentityProvider
from app.engine.identity_binding import (
    MemberBoundIdentityProvider,
    MemberScopeBinder,
    scope_profiles_from,
)
from app.engine.identity_jwt import JwtIdentityProvider
from app.engine.postgres_execution import PostgresExecutor
from app.engine.principals import PrincipalRegistry, chinook_principals, demo_principals
from app.engine.query import QueryService
from app.engine.semantic.bank_mini import ORG_TABLE, TABLE
from app.engine.semantic.governance import SemanticGovernance
from app.engine.semantic.loading import LoadingError, load_runtime_catalogs
from app.engine.semantic.physical import PgPhysicalRepository
from app.engine.semantic.repository import PgSemanticRepository
from app.llm.factory import build_llm
from app.llm.protocol import Completion, LLMClient, Message
from app.llm.replay import ReplayLLM, ReplayMiss
from app.platform_db.namespace import namespace_for_locator
from scripts.bootstrap_demo import DEFAULT_REVISION, SOURCE_ID, bootstrap
from scripts.demo_agent import CASSETTE
from scripts.demo_agent import QUESTION as AGENT_QUESTION
from scripts.demo_query import AQ_001_CASSETTE, AQ_001_QUESTION
from scripts.seed_sqlite_business import seed_business

#: 演示题目。SS-002 用来在浏览器里走「提问 → 澄清 → 跨请求补答 → 出数」。
SS002_QUESTION = "2026年4月末"
SS002_ANSWER = "贷款余额"
SS002_START = Path("tests/cassettes/intent_extraction/EX-018.json")
SS002_REPLY = Path("tests/cassettes/clarification_session/SS-002-reply-1.json")
DEFAULT_CASSETTES = (AQ_001_CASSETTE, SS002_START, SS002_REPLY, CASSETTE)

CHINOOK_SOURCE_ID = "chinook-postgresql"
CHINOOK_SALES_QUESTION = "2021年1月1日至2025年12月31日销售额是多少？"
CHINOOK_GROUP_QUESTION = "按客户国家看2021年1月1日至2025年12月31日的销售额。"
CHINOOK_BOUNDARY_QUESTION = "2025年12月22日销售额是多少？"
CHINOOK_CLARIFY_QUESTION = "销售额是多少？"
CHINOOK_CASSETTE = Path("tests/cassettes/chinook/demo.json")
#: 第二批语义（新增销售代表维度）会改变 L1 的业务目录 JSON，回放键随之改变。
#: 响应正文相同；抽取键分别对应不同发布版本的目录 JSON。
CHINOOK_CASSETTE_V2 = Path("tests/cassettes/chinook/demo_v2.json")
CHINOOK_CASSETTE_V3 = Path("tests/cassettes/chinook/demo_v3.json")
CHINOOK_CASSETTES = (CHINOOK_CASSETTE, CHINOOK_CASSETTE_V2, CHINOOK_CASSETTE_V3)

#: 页面与静态资源都在根目录 frontend/，与 API 同源托管，不引入构建链。
_FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
_ASSETS = _FRONTEND / "assets"


def register_pages(app: FastAPI) -> None:
    """注册页面路由与静态资源挂载；两个域共用，避免两处各写一份。"""

    @app.get("/", response_class=HTMLResponse)
    def page() -> str:
        return (_FRONTEND / "index.html").read_text(encoding="utf-8")

    @app.get("/governance", response_class=HTMLResponse)
    def governance_page() -> str:
        return (_FRONTEND / "governance.html").read_text(encoding="utf-8")

    @app.get("/semantics", response_class=HTMLResponse)
    def semantics_page() -> str:
        return (_FRONTEND / "semantics.html").read_text(encoding="utf-8")

    @app.get("/datasources", response_class=HTMLResponse)
    def datasources_page() -> str:
        return (_FRONTEND / "datasources.html").read_text(encoding="utf-8")

    @app.get("/scans", response_class=HTMLResponse)
    def scans_page() -> str:
        return (_FRONTEND / "scans.html").read_text(encoding="utf-8")

    # 目录存在才挂载：StaticFiles 在请求时会复核目录，缺失会抛 RuntimeError。
    # 后续批次往 frontend/assets 放脚本与样式后，这里自动生效。
    if _ASSETS.is_dir():
        app.mount("/assets", StaticFiles(directory=_ASSETS), name="assets")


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
    control_url: str | None = None,
    cassettes: Sequence[Path] = DEFAULT_CASSETTES,
    max_rounds: int = 2,
    principals: PrincipalRegistry | None = None,
    real_llm: LLMClient | None = None,
    identity: IdentityProvider | None = None,
) -> FastAPI:
    """装配一份可运行的应用。四个库分文件，业务库只读。"""
    if business_db in (session_db, app_db, catalog_db):
        raise ValueError("业务库必须与应用库、会话库、目录库分开。")
    if not business_db.is_file():
        seed_business(business_db)
    control = ControlRepository(control_url)
    control.initialize()
    cat_ns = namespace_for_locator(catalog_db)
    governance = SemanticGovernance(
        PgSemanticRepository(control.engine, namespace=cat_ns),
        PgPhysicalRepository(control.engine, namespace=cat_ns),
        source_id=SOURCE_ID,
    )
    # 已有版本时保留发布或回滚结果，也保留用户编辑过的种子草稿。
    if governance.current_revision() is None and bootstrap(catalog_db, target=control.engine) != 0:
        raise RuntimeError("语义目录初始化失败。")
    catalogs = load_runtime_catalogs(catalog_db, source_id=SOURCE_ID, target=control.engine)
    chat = ChatStore(control.engine, namespace=namespace_for_locator(app_db))
    chat.initialize()
    audit = AuditStore(control.engine, namespace=namespace_for_locator(app_db))
    audit.initialize()
    llm = real_llm if real_llm is not None else CassetteChain(cassettes)
    service = QueryService(
        ClarificationService(
            store=PgSessionStore(control.engine, namespace=namespace_for_locator(session_db)),
            llm=llm,
            max_rounds=max_rounds,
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
    app = create_app(
        service=service,
        chat=chat,
        principals=principals or demo_principals(TABLE, head_office_extra_tables=(ORG_TABLE,)),
        catalog_revision=catalogs.revision,
        governance=governance,
        control=control,
        datasource_connections=DataSourceConnectionService(),
        datasource_scans=DataSourceScanService(control),
        identity=identity,
    )

    register_pages(app)

    @app.get("/api/demo")
    def demo_hints() -> dict[str, object]:
        revision = app.state.active_query[1]
        questions = [
            {"question": AQ_001_QUESTION, "note": "全行贷款余额"},
            {"question": SS002_QUESTION, "note": "补充指标名称，例如贷款余额"},
        ]
        if real_llm is not None:
            questions.append({"question": AGENT_QUESTION, "note": "机构排名，路由取决于实际意图"})
        elif CASSETTE in cassettes and revision == DEFAULT_REVISION:
            questions.append({"question": AGENT_QUESTION, "note": "选择总行，回放路由 B 与改写拦截"})
        return {
            "mode": "real" if real_llm is not None else "replay",
            "identity_mode": getattr(app.state, "identity_mode", "local"),
            "catalog_revision": revision,
            "questions": questions,
        }

    return app


def build_chinook_app(
    *,
    catalog_db: Path,
    app_db: Path,
    session_db: Path,
    dsn: str,
    control_url: str | None = None,
    cassettes: Sequence[Path] = CHINOOK_CASSETTES,
    max_rounds: int = 2,
    principals: PrincipalRegistry | None = None,
    real_llm: LLMClient | None = None,
    explore_dsn: str | None = None,
    identity: IdentityProvider | None = None,
) -> FastAPI:
    """装配 Chinook 域：只读 PostgreSQL + 独立状态库，不触碰银行 SQLite。"""
    if len({catalog_db, app_db, session_db}) != 3:
        raise ValueError("Chinook 目录库、应用库和会话库必须使用不同文件。")
    control = ControlRepository(control_url)
    control.initialize()
    cat_ns = namespace_for_locator(catalog_db)
    governance = SemanticGovernance(
        PgSemanticRepository(control.engine, namespace=cat_ns),
        PgPhysicalRepository(control.engine, namespace=cat_ns),
        source_id=CHINOOK_SOURCE_ID,
    )
    # 语义未发布时直接报错，不回退银行域。
    catalogs = load_runtime_catalogs(catalog_db, source_id=CHINOOK_SOURCE_ID, target=control.engine)
    executor = PostgresExecutor(dsn)
    try:
        executor.execute("SELECT 1 AS ok")
    except ExecutionError as exc:
        raise RuntimeError(f"Chinook PostgreSQL 不可用（{exc.code}）。") from exc
    if real_llm is None:
        missing = [str(path) for path in cassettes if not path.is_file()]
        if missing:
            raise RuntimeError("Chinook 回放 cassette 不存在：" + "、".join(missing))
    chat = ChatStore(control.engine, namespace=namespace_for_locator(app_db))
    chat.initialize()
    audit = AuditStore(control.engine, namespace=namespace_for_locator(app_db))
    audit.initialize()
    llm = real_llm if real_llm is not None else CassetteChain(cassettes)
    service = QueryService(
        ClarificationService(
            store=PgSessionStore(control.engine, namespace=namespace_for_locator(session_db)),
            llm=llm,
            max_rounds=max_rounds,
            prompt_profile=CHINOOK_DOMAIN.prompt_profile,
        ),
        catalogs.semantic,
        catalogs.physical,
        executor,
        audit,
        agent=ReActAgent(llm, prompt_profile=CHINOOK_DOMAIN.prompt_profile),
        dialect=CHINOOK_DOMAIN.dialect,
        policy=CHINOOK_DOMAIN.policy,
    )
    principals = principals or chinook_principals()
    # 探索端点与问数端点共用同一个身份适配器，避免出现两条身份解析路径。
    identity = identity or LocalIdentityProvider(principals, control=control)
    app = create_app(
        service=service,
        chat=chat,
        principals=principals,
        catalog_revision=catalogs.revision,
        governance=governance,
        control=control,
        datasource_connections=DataSourceConnectionService(),
        datasource_scans=DataSourceScanService(control),
        identity=identity,
    )

    if explore_dsn:
        if real_llm is None:
            raise ValueError("SQL 探索实验需要真实模型模式。")
        try:
            main_conn = conninfo_to_dict(dsn)
            explore_conn = conninfo_to_dict(explore_dsn)
        except ProgrammingError:
            raise ValueError("探索 DSN 格式无效。") from None
        local = {"localhost", "127.0.0.1", "::1"}
        if (
            main_conn.get("host") not in local
            or explore_conn.get("host") not in local
            or any(
                conn.get("hostaddr") not in (None, "127.0.0.1", "::1") for conn in (main_conn, explore_conn)
            )
            or any("service" in conn or "options" in conn for conn in (main_conn, explore_conn))
            or not main_conn.get("dbname")
            or explore_conn.get("dbname") != main_conn["dbname"]
            or explore_conn.get("port", "5432") != main_conn.get("port", "5432")
            or not explore_conn.get("user")
            or not main_conn.get("user")
            or explore_conn["user"] == main_conn["user"]
        ):
            raise ValueError("探索 DSN 必须指向同一个本机样例库，并使用另一个受限账号。")
        explore_executor = PostgresExecutor(explore_dsn, isolated_search_path=True)
        try:
            permission = explore_executor.execute(
                "SELECT NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls) "
                "AND NOT has_schema_privilege(current_user, 'public', 'CREATE') "
                "AND NOT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relkind IN ('r','p','v','m','f') "
                "AND has_table_privilege(current_user,c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER')) "
                "FROM pg_roles WHERE rolname = current_user"
            )
        except ExecutionError as exc:
            raise ValueError(f"探索只读连接不可用（{exc.code}）。") from None
        if permission.rows != ((True,),):
            raise ValueError("探索账号权限过大，要求仅授予样例表读取权限。")
        register_exploration(app, governance, chat, identity, llm, explore_executor, audit)
    register_pages(app)

    @app.get("/api/demo")
    def demo_hints() -> dict[str, object]:
        revision = app.state.active_query[1]
        return {
            "mode": "real" if real_llm is not None else "replay",
            "identity_mode": getattr(app.state, "identity_mode", "local"),
            "domain": "chinook",
            "catalog_revision": revision,
            "questions": [
                {
                    "question": CHINOOK_SALES_QUESTION,
                    "note": "全量销售额；美国客户经理会看到行策略结果",
                },
                {"question": CHINOOK_GROUP_QUESTION, "note": "按客户国家分组"},
                {"question": CHINOOK_BOUNDARY_QUESTION, "note": "单日结束边界"},
                {"question": CHINOOK_CLARIFY_QUESTION, "note": "先澄清，再补完整日期区间"},
            ],
        }

    return app


#: `principal_set` → principal 工厂。注册表只存键名，身份与 Scope 仍在代码里。
PRINCIPAL_SETS = {
    "demo-bank": lambda: demo_principals(TABLE, head_office_extra_tables=(ORG_TABLE,)),
    "chinook": chinook_principals,
}


def build_registered_app(
    *,
    domain: DomainRecord,
    connection: DataSourceConnection,
    cassettes: Sequence[Path],
    control: ControlRepository | None = None,
    max_rounds: int = 2,
    real_llm: LLMClient | None = None,
    identity: IdentityProvider | None = None,
) -> FastAPI:
    """按控制注册表装配一个业务域。

    与 ``build_app`` / ``build_chinook_app`` 的关键区别：库路径、source_id、
    dialect/policy/prompt profile、principal 工厂、执行器都来自注册表记录 +
    ``domain_code`` 指向的 ``DomainSpec``，不在这里硬编码。启动失败即报错，
    不回退银行域（缺域、缺 DSN、未发布语义、数据库不可用、cassette 缺失）。
    """
    spec = get_domain_spec(domain.domain_code)
    if spec.source_id != domain.source_id:
        raise ValueError(
            f"域 {domain.domain_id} 的 source_id（{domain.source_id}）与 domain_code"
            f"（{domain.domain_code}）的 DomainSpec.source_id（{spec.source_id}）不一致。"
        )
    if domain.principal_set not in PRINCIPAL_SETS:
        raise ValueError(f"未知 principal_set：{domain.principal_set!r}。")
    if connection.kind not in {"sqlite", "postgresql"}:
        raise ValueError(f"数据源 {connection.source_id} 的 kind 只能是 sqlite 或 postgresql。")
    if control is None:
        raise ValueError("Registered assembly requires an explicit control repository.")
    if connection.domain_id != domain.domain_id or connection.source_id != domain.source_id:
        raise ValueError("数据源连接与业务域登记的 domain_id 或 source_id 不一致。")
    if real_llm is None:
        missing = [str(path) for path in cassettes if not Path(path).is_file()]
        if missing:
            raise RuntimeError("回放 cassette 不存在：" + "、".join(missing))
    control.initialize()
    layout = control.storage_layout(domain.domain_id, connection.dsn)
    catalog_locator = layout.catalog_store
    cat_ns = namespace_for_locator(catalog_locator)
    business_db = Path(layout.business_store)
    governance = SemanticGovernance(
        PgSemanticRepository(control.engine, namespace=cat_ns),
        PgPhysicalRepository(control.engine, namespace=cat_ns),
        source_id=domain.source_id,
    )
    # 语义必须已发布：注册表路径不回退银行域，也不自动 bootstrap。
    catalogs = load_runtime_catalogs(
        catalog_locator, source_id=domain.source_id, target=control.engine, namespace=cat_ns
    )
    # 银行演示域才自动 seed 业务库；其他域的业务数据由使用者自备。
    if connection.kind == "sqlite" and spec.code == "bank-mini" and not business_db.is_file():
        seed_business(business_db)
    if connection.kind == "sqlite":
        executor = SQLiteExecutor(business_db)
    else:
        executor = PostgresExecutor(connection.dsn)
        try:
            executor.execute("SELECT 1 AS ok")
        except ExecutionError as exc:
            raise RuntimeError(f"数据源 {connection.source_id} 不可用（{exc.code}）。") from exc
    chat = ChatStore(control.engine, namespace=namespace_for_locator(layout.application_store))
    chat.initialize()
    audit = AuditStore(control.engine, namespace=namespace_for_locator(layout.application_store))
    audit.initialize()
    llm = real_llm if real_llm is not None else CassetteChain(cassettes)
    service = QueryService(
        ClarificationService(
            store=PgSessionStore(control.engine, namespace=namespace_for_locator(layout.session_store)),
            llm=llm,
            max_rounds=max_rounds,
            prompt_profile=spec.prompt_profile,
        ),
        catalogs.semantic,
        catalogs.physical,
        executor,
        audit,
        agent=ReActAgent(llm, prompt_profile=spec.prompt_profile),
        dialect=spec.dialect,
        policy=spec.policy,
    )
    app = create_app(
        service=service,
        chat=chat,
        principals=PRINCIPAL_SETS[domain.principal_set](),
        catalog_revision=catalogs.revision,
        governance=governance,
        control=control,
        datasource_connections=DataSourceConnectionService(),
        datasource_scans=DataSourceScanService(control),
        identity=identity,
    )

    register_pages(app)

    @app.get("/api/demo")
    def demo_hints() -> dict[str, object]:
        revision = app.state.active_query[1]
        return {
            "mode": "real" if real_llm is not None else "replay",
            "identity_mode": getattr(app.state, "identity_mode", "local"),
            "domain": domain.domain_id,
            "catalog_revision": revision,
            # 聊天页要求 questions 是数组，缺了会整页报错（注册表路径曾漏掉）。
            "questions": _demo_questions(domain.domain_code),
        }

    return app


def _demo_questions(domain_code: str) -> list[dict[str, str]]:
    """按 domain_code 给回放演示题目；未知域给空数组而不是省略键。"""
    if domain_code == "chinook":
        return [
            {"question": CHINOOK_SALES_QUESTION, "note": "全量销售额；美国客户经理会看到行策略结果"},
            {"question": CHINOOK_GROUP_QUESTION, "note": "按客户国家分组"},
            {"question": CHINOOK_BOUNDARY_QUESTION, "note": "单日结束边界"},
            {"question": CHINOOK_CLARIFY_QUESTION, "note": "先澄清，再补完整日期区间"},
        ]
    if domain_code == "bank-mini":
        return [
            {"question": AQ_001_QUESTION, "note": "全行贷款余额"},
            {"question": SS002_QUESTION, "note": "补充指标名称，例如贷款余额"},
        ]
    return []


def _registered_domain(control: ControlRepository, domain_id: str) -> DomainRecord | None:
    """平台库健康且登记了这个域时返回记录；健康平台库未登记时返回 None。

    平台库不可用、Alembic 版本不受支持或记录内容损坏时抛 ``ControlError``，绝不静默回退默认库。
    """
    control.initialize()
    try:
        return control.domain(domain_id)
    except ControlError as exc:
        if exc.code == "NOT_FOUND":
            return None
        raise


def _member_bound_identity(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    control: ControlRepository,
    record: DomainRecord | None,
) -> IdentityProvider | None:
    """``--identity-mode jwt-member``：JWT 认证 + 工作区成员绑定授权。

    密钥只从环境变量读，不走命令行参数；任何配置缺失或无效都启动失败，
    绝不静默回落成本地演示身份。
    """
    if args.identity_mode == "local":
        return None
    workspace_id = args.identity_workspace or (record.workspace_id if record is not None else "")
    if not workspace_id:
        parser.error("--identity-mode jwt-member 必须指定 --identity-workspace。")
    principal_set = (
        record.principal_set
        if record is not None
        else ("chinook" if args.domain == "chinook" else "demo-bank")
    )
    if principal_set not in PRINCIPAL_SETS:
        parser.error(f"未知 principal_set：{principal_set!r}。")
    try:
        if args.jwt_algorithm == "HS256":
            secret = os.getenv("WENSHU_JWT_SECRET", "")
            key: str | bytes = secret
            algorithms: tuple[str, ...] = ("HS256",)
        else:
            key_file = os.getenv("WENSHU_JWT_PUBLIC_KEY_FILE", "")
            if not key_file:
                parser.error("RS256 需要环境变量 WENSHU_JWT_PUBLIC_KEY_FILE 指向公钥 PEM 文件。")
            key = Path(key_file).read_bytes()
            algorithms = ("RS256",)
        jwt_identity = JwtIdentityProvider(
            key=key,
            algorithms=algorithms,
            issuer=os.getenv("WENSHU_JWT_ISSUER") or None,
            audience=os.getenv("WENSHU_JWT_AUDIENCE") or None,
        )
        binder = MemberScopeBinder(
            control,
            workspace_id=workspace_id,
            scopes=scope_profiles_from(PRINCIPAL_SETS[principal_set]()),
        )
        return MemberBoundIdentityProvider(jwt_identity, binder)
    except (IdentityError, OSError, ControlError) as exc:
        parser.error(f"成员绑定身份配置无效：{exc}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="启动 wenshu 本地聊天服务。")
    parser.add_argument(
        "--domain", default="bank-mini", help="bank-mini / chinook 或控制库里的任意 domain_id"
    )
    parser.add_argument(
        "--control-url",
        type=str,
        default=None,
        help="平台控制库 PostgreSQL URL（默认读 WENSHU_DATABASE_URL，本地缺省 127.0.0.1:5435/wenshu）",
    )
    parser.add_argument("--catalog-db", type=Path, default=None)
    parser.add_argument("--app-db", type=Path, default=None)
    parser.add_argument("--session-db", type=Path, default=None)
    parser.add_argument("--business-db", type=Path, default=None)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--llm-mode", choices=("replay", "real"), default="replay")
    parser.add_argument("--enable-explore", action="store_true", help="启用本机 Chinook SQL 探索实验")
    parser.add_argument(
        "--identity-mode",
        choices=("local", "jwt-member"),
        default="local",
        help="默认 local（X-Principal 演示）；jwt-member 为 JWT 认证 + 工作区成员权限绑定",
    )
    parser.add_argument("--identity-workspace", default="", help="jwt-member 模式绑定的 workspace_id")
    parser.add_argument("--jwt-algorithm", choices=("HS256", "RS256"), default="HS256")
    args = parser.parse_args(argv)
    explore_dsn = None
    if args.enable_explore:
        if args.domain != "chinook" or args.host != "127.0.0.1" or args.llm_mode != "real":
            parser.error("SQL 探索只支持 127.0.0.1 上的 Chinook 真实模型模式。")
        explore_dsn = os.getenv("WENSHU_CHINOOK_EXPLORE_DATABASE_URL")
        if not explore_dsn:
            parser.error("需要单独配置 WENSHU_CHINOOK_EXPLORE_DATABASE_URL。")

    settings = Settings.from_env()
    real_llm = None
    if args.llm_mode == "real":
        try:
            settings = replace(settings, llm_mode="real")
            settings.validate()
            real_llm = build_llm(settings)
        except ValueError:
            parser.error("真实模式配置无效，请检查 WENSHU_LLM_BASE_URL、WENSHU_LLM_MODEL 和其他模型变量。")

    try:
        control_repo = ControlRepository(args.control_url)
    except ControlError as exc:
        parser.error(str(exc))
    # 显式给了库路径参数时走旧的硬编码装配，保持向后兼容（现有命令不用改）。
    explicit_paths = any(
        value is not None for value in (args.catalog_db, args.app_db, args.session_db, args.business_db)
    )
    try:
        record = (
            None if (explicit_paths or args.enable_explore) else _registered_domain(control_repo, args.domain)
        )
    except ControlError as exc:
        parser.error(f"平台控制库不可用（{exc.code}），拒绝回退到默认硬编码库。")
    identity = _member_bound_identity(parser, args, control_repo, record)
    if record is not None:
        # 注册表命中：装配路径的库路径、source_id、dialect/policy、principal 都来自注册表。
        if not record.enabled:
            parser.error(f"业务域 {args.domain} 已停用。")
        try:
            connection = control_repo.connection(record.source_id)
            app = build_registered_app(
                domain=record,
                connection=connection,
                cassettes=[Path(path) for path in record.cassettes],
                control=control_repo,
                real_llm=real_llm,
                identity=identity,
            )
        except (RuntimeError, LoadingError, ExecutionError, ControlError, OSError, ValueError) as exc:
            parser.error(str(exc))
    elif args.domain not in ("bank-mini", "chinook"):
        parser.error(f"未知业务域 {args.domain!r}：控制库里没有登记，且不是内置的 bank-mini / chinook。")
    elif args.domain == "bank-mini":
        catalog_db = args.catalog_db or Path("build/catalog.sqlite")
        app_db = args.app_db or Path("build/app.sqlite")
        session_db = args.session_db or Path("build/session.sqlite")
        business_db = args.business_db or Path("build/business.sqlite")
        try:
            app = build_app(
                catalog_db=catalog_db,
                app_db=app_db,
                session_db=session_db,
                business_db=business_db,
                control_url=args.control_url,
                real_llm=real_llm,
                identity=identity,
            )
        except (RuntimeError, LoadingError, ExecutionError, ControlError, OSError, ValueError) as exc:
            parser.error(str(exc))
    else:
        if args.business_db is not None:
            parser.error("Chinook 域不使用 --business-db；业务数据只在 PostgreSQL。")
        catalog_db = args.catalog_db or Path("build/chinook/catalog.sqlite")
        app_db = args.app_db or Path("build/chinook/app.sqlite")
        session_db = args.session_db or Path("build/chinook/session.sqlite")
        dsn = settings.chinook_database_url
        if not dsn:
            parser.error("Chinook 需要 WENSHU_CHINOOK_DATABASE_URL（本地只读 DSN）。")
        try:
            app = build_chinook_app(
                catalog_db=catalog_db,
                app_db=app_db,
                session_db=session_db,
                dsn=dsn,
                control_url=args.control_url,
                real_llm=real_llm,
                explore_dsn=explore_dsn,
                identity=identity,
            )
        except (
            RuntimeError,
            LoadingError,
            ExecutionError,
            ControlError,
            OSError,
            ValueError,
        ) as exc:
            parser.error(str(exc))

    print(
        f"聊天页：http://{args.host}:{args.port}/（{args.domain}，{args.llm_mode} 模式，身份 {args.identity_mode}）"
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
