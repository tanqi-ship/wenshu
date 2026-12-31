"""平台库连接、URL 归一化与 Alembic 版本只读门禁（ADR-0057）。

铁律：
* 平台库只能是 PostgreSQL（驱动 ``psycopg`` v3）；传 ``sqlite:///`` 直接拒绝。
* 应用启动只**只读校验** ``public.alembic_version`` 是否等于代码声明的 Alembic head，
  绝不自动建表或自动迁移；不一致时 fail-closed 并提示执行 ``alembic upgrade head``。
"""

from __future__ import annotations

import os
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import ArgumentError

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI_PATH = REPO_ROOT / "alembic.ini"
ALEMBIC_DIR_PATH = REPO_ROOT / "alembic"

DEFAULT_PLATFORM_DATABASE_URL = "postgresql+psycopg://wenshu:wenshu_local_password@127.0.0.1:5435/wenshu"


class PlatformSchemaNotReadyError(RuntimeError):
    """平台库未初始化、结构版本落后或超前于当前代码。"""


class PlatformDatabaseUnavailableError(PlatformSchemaNotReadyError):
    """平台库无法连接或只读检查无法执行（区别于版本号不匹配）。"""


def resolve_platform_database_url(url: str | None = None) -> str:
    """按 显式参数 > WENSHU_DATABASE_URL > 本地默认容器地址 解析平台库 URL，并归一化为 psycopg 驱动。"""
    raw = (url or "").strip() or os.environ.get("WENSHU_DATABASE_URL", "").strip()
    parsed = make_url(raw or DEFAULT_PLATFORM_DATABASE_URL)
    driver = parsed.drivername
    if driver == "postgresql":
        parsed = parsed.set(drivername="postgresql+psycopg")
    elif driver != "postgresql+psycopg":
        raise ValueError(f"平台库只支持 PostgreSQL（postgresql+psycopg://），当前为 {driver!r}。")
    return parsed.render_as_string(hide_password=False)


def make_platform_engine(url: str | None = None, **kwargs) -> Engine:
    """创建平台库 SQLAlchemy Engine。连接参数通过 kwargs 透传（如 poolclass）。"""
    kwargs.setdefault("pool_pre_ping", True)
    return create_engine(resolve_platform_database_url(url), **kwargs)


def alembic_config(url: str | None = None) -> Config:
    """构造指向仓库 ``alembic.ini`` 的 Config；URL 经 ``attributes`` 传递，避免 ``%`` 转义问题。"""
    config = Config(str(ALEMBIC_INI_PATH))
    config.set_main_option("script_location", str(ALEMBIC_DIR_PATH))
    config.attributes["db_url"] = resolve_platform_database_url(url)
    return config


def expected_alembic_heads() -> tuple[str, ...]:
    """当前代码中 Alembic 脚本目录声明的 head 列表（纯文件读取，不连库）。"""
    return tuple(sorted(ScriptDirectory.from_config(alembic_config()).get_heads()))


def check_platform_schema_ready(engine: Engine) -> str:
    """以只读连接核对平台库 Alembic 版本；通过返回版本号，否则抛 ``PlatformSchemaNotReadyError``。"""
    expected = expected_alembic_heads()
    try:
        with engine.connect().execution_options(postgresql_readonly=True) as conn:
            table_oid = conn.execute(text("SELECT to_regclass('public.alembic_version')")).scalar()
            if table_oid is None:
                raise PlatformSchemaNotReadyError(
                    "平台库尚未执行 Alembic 迁移（缺少 public.alembic_version）。"
                    "请先启动 platform-db 并运行：uv run alembic upgrade head"
                )
            actual = tuple(
                sorted(
                    str(row[0])
                    for row in conn.execute(text("SELECT version_num FROM public.alembic_version"))
                )
            )
    except PlatformSchemaNotReadyError:
        raise
    except Exception as exc:
        raise PlatformDatabaseUnavailableError(
            "平台库连接或 Alembic 版本只读检查失败。请确认 platform-db 已启动且 WENSHU_DATABASE_URL 正确，"
            "并执行 uv run alembic upgrade head。"
        ) from exc
    if not actual or actual != expected:
        raise PlatformSchemaNotReadyError(
            f"平台库 Alembic 版本不匹配：实际 {list(actual)}，期望 {list(expected)}。"
            "请执行 uv run alembic upgrade head（或核对是否连错平台库）。"
        )
    return actual[0]


def open_platform_engine(target: Engine | str | None = None) -> tuple[Engine, bool]:
    """统一打开/接管平台 PG Engine，返回 ``(engine, owns_engine)``。

    接受已有 PG ``Engine``（调用方拥有，不重复建池）或 PostgreSQL URL/None；
    SQLite URL、``Path``、``:memory:`` 或非 PG Engine 一律抛 ``ValueError``。
    """
    if isinstance(target, Engine):
        if target.dialect.name != "postgresql":
            raise ValueError(f"平台库 Engine 必须是 PostgreSQL，当前为 {target.dialect.name!r}。")
        return target, False
    if isinstance(target, Path):
        raise ValueError("平台库只接受 PostgreSQL URL 或 Engine，不接受文件 Path。")
    raw = target.strip() if isinstance(target, str) else ""
    if raw.startswith(("sqlite:", "file:")) or raw == ":memory:":
        raise ValueError(f"平台库只支持 PostgreSQL（postgresql+psycopg://），当前为 {raw!r}。")
    try:
        engine = make_platform_engine(raw or None)
    except (ArgumentError, ValueError) as exc:
        raise ValueError(f"平台库 URL 无效：{exc}") from exc
    return engine, True
