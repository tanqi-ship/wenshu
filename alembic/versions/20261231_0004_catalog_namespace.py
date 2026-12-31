"""catalog 语义/治理/物理表的逻辑命名空间隔离（ADR-0057 S-1.4）。

Revision ID: 20261231_0004
Revises: 20261231_0003
Create Date: 2026-12-31

同一平台 PG 支撑多个域与多个逻辑目录库：为 20 张 catalog 资产表加 ``namespace``，
重建含 ``namespace`` 的主外键；``semantic_validation_run`` / ``semantic_publication`` /
``semantic_rollback`` 保留全局自增主键，仅加 ``namespace`` 过滤列。
``semantic_revision`` 与 ``dimension_value`` 增加 ``row_order`` 自增列以替代 SQLite ``rowid``
恢复发布时的写入顺序。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261231_0004"
down_revision: str | None = "20261231_0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CAT = "catalog"

# (table, old_pk_name, new_pk_name, old_pk_cols, new_pk_cols)
_PK_CHANGES: tuple[tuple[str, str, str, list[str], list[str]], ...] = (
    (
        "semantic_revision",
        "semantic_revision_pkey",
        "pk_semantic_revision",
        ["revision"],
        ["namespace", "revision"],
    ),
    (
        "exploration_snapshot",
        "exploration_snapshot_pkey",
        "pk_exploration_snapshot",
        ["revision"],
        ["namespace", "revision"],
    ),
    ("metric", "pk_metric", "pk_metric", ["revision", "code"], ["namespace", "revision", "code"]),
    (
        "dimension",
        "pk_dimension",
        "pk_dimension",
        ["revision", "code"],
        ["namespace", "revision", "code"],
    ),
    (
        "dimension_level",
        "pk_dimension_level",
        "pk_dimension_level",
        ["revision", "dimension_code", "level_key"],
        ["namespace", "revision", "dimension_code", "level_key"],
    ),
    (
        "dimension_value",
        "pk_dimension_value",
        "pk_dimension_value",
        ["revision", "dimension_code", "display"],
        ["namespace", "revision", "dimension_code", "display"],
    ),
    ("relation", "pk_relation", "pk_relation", ["revision", "seq"], ["namespace", "revision", "seq"]),
    (
        "report",
        "pk_report",
        "pk_report",
        ["revision", "metric_code"],
        ["namespace", "revision", "metric_code"],
    ),
    (
        "report_dimension",
        "pk_report_dimension",
        "pk_report_dimension",
        ["revision", "metric_code", "dimension_code"],
        ["namespace", "revision", "metric_code", "dimension_code"],
    ),
    (
        "report_partition",
        "pk_report_partition",
        "pk_report_partition",
        ["revision", "metric_code", "month"],
        ["namespace", "revision", "metric_code", "month"],
    ),
    (
        "semantic_draft",
        "semantic_draft_pkey",
        "pk_semantic_draft",
        ["draft_id"],
        ["namespace", "draft_id"],
    ),
    ("semantic_state", "semantic_state_pkey", "pk_semantic_state", ["key"], ["namespace", "key"]),
    ("data_source", "data_source_pkey", "pk_data_source", ["source_id"], ["namespace", "source_id"]),
    (
        "physical_table",
        "pk_physical_table",
        "pk_physical_table",
        ["source_id", "schema_name", "table_name"],
        ["namespace", "source_id", "schema_name", "table_name"],
    ),
    (
        "physical_column",
        "pk_physical_column",
        "pk_physical_column",
        ["source_id", "schema_name", "table_name", "column_name"],
        ["namespace", "source_id", "schema_name", "table_name", "column_name"],
    ),
    (
        "physical_key",
        "pk_physical_key",
        "pk_physical_key",
        ["source_id", "schema_name", "table_name", "key_name"],
        ["namespace", "source_id", "schema_name", "table_name", "key_name"],
    ),
    (
        "relation_evidence",
        "pk_relation_evidence",
        "pk_relation_evidence",
        [
            "source_id",
            "left_schema",
            "left_table",
            "left_column",
            "right_schema",
            "right_table",
            "right_column",
        ],
        [
            "namespace",
            "source_id",
            "left_schema",
            "left_table",
            "left_column",
            "right_schema",
            "right_table",
            "right_column",
        ],
    ),
)

_NS_ONLY_TABLES = ("semantic_validation_run", "semantic_publication", "semantic_rollback")

# (fk_name, table, new_local_cols, ref_table, new_ref_cols)
# 原始局部列与引用列（去掉 namespace 后）用于 downgrade。
_FKS: tuple[tuple[str, str, list[str], str, list[str]], ...] = (
    (
        "fk_exploration_revision",
        "exploration_snapshot",
        ["namespace", "revision"],
        "semantic_revision",
        ["namespace", "revision"],
    ),
    (
        "fk_metric_revision",
        "metric",
        ["namespace", "revision"],
        "semantic_revision",
        ["namespace", "revision"],
    ),
    (
        "fk_dimension_revision",
        "dimension",
        ["namespace", "revision"],
        "semantic_revision",
        ["namespace", "revision"],
    ),
    (
        "fk_level_dimension",
        "dimension_level",
        ["namespace", "revision", "dimension_code"],
        "dimension",
        ["namespace", "revision", "code"],
    ),
    (
        "fk_value_dimension",
        "dimension_value",
        ["namespace", "revision", "dimension_code"],
        "dimension",
        ["namespace", "revision", "code"],
    ),
    (
        "fk_relation_revision",
        "relation",
        ["namespace", "revision"],
        "semantic_revision",
        ["namespace", "revision"],
    ),
    (
        "fk_report_revision",
        "report",
        ["namespace", "revision"],
        "semantic_revision",
        ["namespace", "revision"],
    ),
    (
        "fk_report_dim_report",
        "report_dimension",
        ["namespace", "revision", "metric_code"],
        "report",
        ["namespace", "revision", "metric_code"],
    ),
    (
        "fk_report_dim_dimension",
        "report_dimension",
        ["namespace", "revision", "dimension_code"],
        "dimension",
        ["namespace", "revision", "code"],
    ),
    (
        "fk_partition_report",
        "report_partition",
        ["namespace", "revision", "metric_code"],
        "report",
        ["namespace", "revision", "metric_code"],
    ),
    (
        "fk_validation_draft",
        "semantic_validation_run",
        ["namespace", "draft_id"],
        "semantic_draft",
        ["namespace", "draft_id"],
    ),
    (
        "fk_publication_revision",
        "semantic_publication",
        ["namespace", "revision"],
        "semantic_revision",
        ["namespace", "revision"],
    ),
    (
        "fk_rollback_revision",
        "semantic_rollback",
        ["namespace", "to_revision"],
        "semantic_revision",
        ["namespace", "revision"],
    ),
    (
        "fk_ptable_source",
        "physical_table",
        ["namespace", "source_id"],
        "data_source",
        ["namespace", "source_id"],
    ),
    (
        "fk_pcolumn_table",
        "physical_column",
        ["namespace", "source_id", "schema_name", "table_name"],
        "physical_table",
        ["namespace", "source_id", "schema_name", "table_name"],
    ),
    (
        "fk_pkey_table",
        "physical_key",
        ["namespace", "source_id", "schema_name", "table_name"],
        "physical_table",
        ["namespace", "source_id", "schema_name", "table_name"],
    ),
    (
        "fk_revid_source",
        "relation_evidence",
        ["namespace", "source_id"],
        "data_source",
        ["namespace", "source_id"],
    ),
)


def _without_ns(cols: list[str]) -> list[str]:
    return [col for col in cols if col != "namespace"]


def upgrade() -> None:
    # 先删全部被改动的外键，再删主键，避免 PG 拒绝删被引用主键。
    for fk_name, table, _local, _ref_table, _ref in _FKS:
        op.drop_constraint(fk_name, table, type_="foreignkey", schema=CAT)

    all_tables = [row[0] for row in _PK_CHANGES] + list(_NS_ONLY_TABLES)
    for table in all_tables:
        op.add_column(
            table,
            sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
            schema=CAT,
        )
    for table in ("semantic_revision", "dimension_value"):
        op.add_column(
            table,
            sa.Column("row_order", sa.Integer(), sa.Identity(), nullable=False),
            schema=CAT,
        )

    for table, old_pk, _new_pk, _old_cols, _new_cols in _PK_CHANGES:
        op.drop_constraint(old_pk, table, type_="primary", schema=CAT)
    for _table, _old_pk, new_pk, _old_cols, new_cols in _PK_CHANGES:
        op.create_primary_key(new_pk, _table, new_cols, schema=CAT)

    for fk_name, table, local, ref_table, ref in _FKS:
        op.create_foreign_key(fk_name, table, ref_table, local, ref, source_schema=CAT, referent_schema=CAT)


def downgrade() -> None:
    for fk_name, table, _local, _ref_table, _ref in _FKS:
        op.drop_constraint(fk_name, table, type_="foreignkey", schema=CAT)

    for table, _old_pk, new_pk, _old_cols, _new_cols in _PK_CHANGES:
        op.drop_constraint(new_pk, table, type_="primary", schema=CAT)
    for table, old_pk, _new_pk, old_cols, _new_cols in _PK_CHANGES:
        op.create_primary_key(old_pk, table, old_cols, schema=CAT)

    for table in ("dimension_value", "semantic_revision"):
        op.drop_column(table, "row_order", schema=CAT)
    for table in reversed(list(_NS_ONLY_TABLES)):
        op.drop_column(table, "namespace", schema=CAT)
    for table in reversed([row[0] for row in _PK_CHANGES]):
        op.drop_column(table, "namespace", schema=CAT)

    for fk_name, table, local, ref_table, ref in _FKS:
        op.create_foreign_key(
            fk_name,
            table,
            ref_table,
            _without_ns(local),
            _without_ns(ref),
            source_schema=CAT,
            referent_schema=CAT,
        )
