"""播种默认工作区 ``default``（ADR-0057 S-1.2）：供 ``control.domain.workspace_id`` 默认值外键引用。

Revision ID: 20261231_0002
Revises: 20261231_0001
Create Date: 2026-12-31

独立数据迁移，不修改已发布的 ``20261231_0001`` 基线；降级保留默认工作区行，
避免已有域/成员引用该行时触发外键失败。
"""

from collections.abc import Sequence

from alembic import op

revision: str = "20261231_0002"
down_revision: str | None = "20261231_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO control.workspace (workspace_id, name, enabled, created_at)"
        " VALUES ('default', 'Default workspace', true, '2026-12-31T00:00:00+00:00')"
        " ON CONFLICT (workspace_id) DO NOTHING"
    )


def downgrade() -> None:
    # 默认工作区可能被 domain/workspace_member 引用，降级仅回退版本号、保留该行。
    pass
