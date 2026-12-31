"""runtime 逻辑存储命名空间列（ADR-0057 S-1.3）：多域/多逻辑库共享一套 runtime 表时按命名空间隔离。

Revision ID: 20261231_0003
Revises: 20261231_0002
Create Date: 2026-12-31

过渡期 ``StorageLayout`` / 域登记的 ``application_store`` / ``session_store`` 标识映射为逻辑命名空间，
同一 legacy 文件标识映射到同一命名空间（重启持久化），不同标识互不串数据；不再创建 SQLite 文件。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261231_0003"
down_revision: str | None = "20261231_0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RT = "runtime"


def upgrade() -> None:
    op.add_column(
        "chat_thread",
        sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
        schema=RT,
    )
    op.drop_index("ix_chat_thread_owner", table_name="chat_thread", schema=RT)
    op.create_index(
        "ix_chat_thread_namespace_owner",
        "chat_thread",
        ["namespace", "owner_key", "updated_at"],
        unique=False,
        schema=RT,
    )

    op.add_column(
        "query_run",
        sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
        schema=RT,
    )
    op.create_index(
        "ix_query_run_namespace_run", "query_run", ["namespace", "run_id"], unique=False, schema=RT
    )

    op.drop_constraint("pk_clarification_sessions", "clarification_sessions", type_="primary", schema=RT)
    op.add_column(
        "clarification_sessions",
        sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
        schema=RT,
    )
    op.create_primary_key(
        "pk_clarification_sessions",
        "clarification_sessions",
        ["namespace", "owner_key", "session_id"],
        schema=RT,
    )


def downgrade() -> None:
    op.drop_constraint("pk_clarification_sessions", "clarification_sessions", type_="primary", schema=RT)
    op.drop_column("clarification_sessions", "namespace", schema=RT)
    op.create_primary_key(
        "pk_clarification_sessions",
        "clarification_sessions",
        ["owner_key", "session_id"],
        schema=RT,
    )

    op.drop_index("ix_query_run_namespace_run", table_name="query_run", schema=RT)
    op.drop_column("query_run", "namespace", schema=RT)

    op.drop_index("ix_chat_thread_namespace_owner", table_name="chat_thread", schema=RT)
    op.drop_column("chat_thread", "namespace", schema=RT)
    op.create_index(
        "ix_chat_thread_owner", "chat_thread", ["owner_key", "updated_at"], unique=False, schema=RT
    )
