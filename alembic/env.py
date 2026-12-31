"""Alembic 运行环境：连接只从 attributes['db_url']、WENSHU_DATABASE_URL 或本地默认解析。"""

from __future__ import annotations

import os
from logging.config import fileConfig

from sqlalchemy import create_engine, pool

from alembic import context
from app.platform_db.engine import DEFAULT_PLATFORM_DATABASE_URL, resolve_platform_database_url
from app.platform_db.tables import metadata

config = context.config

if config.config_file_name is not None:
    # 嵌入应用/pytest 进程内执行时不禁用调用方已有的 logger。
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = metadata


def _configure(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_schemas=True,
        version_table_schema="public",
        compare_type=True,
    )


def run_migrations_offline() -> None:
    url = (
        config.attributes.get("db_url")
        or os.environ.get("WENSHU_DATABASE_URL", "").strip()
        or DEFAULT_PLATFORM_DATABASE_URL
    )
    context.configure(
        url=resolve_platform_database_url(url),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_name="postgresql",
        include_schemas=True,
        version_table_schema="public",
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    injected = config.attributes.get("connection")
    if injected is not None:
        _configure(injected)
        with context.begin_transaction():
            context.run_migrations()
        return
    url = (
        config.attributes.get("db_url")
        or os.environ.get("WENSHU_DATABASE_URL", "").strip()
        or DEFAULT_PLATFORM_DATABASE_URL
    )
    connectable = create_engine(resolve_platform_database_url(url), poolclass=pool.NullPool)
    try:
        with connectable.connect() as connection:
            _configure(connection)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
