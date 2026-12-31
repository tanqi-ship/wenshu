"""平台库四 schema 基线迁移（ADR-0057）：control / catalog / runtime / vector。

Revision ID: 20261231_0001
Revises:
Create Date: 2026-12-31

自包含迁移脚本：不引用 ``app.platform_db.tables.metadata``，避免未来表结构演进时
历史迁移随之改变语义。PostgreSQL DDL 在同一事务内执行，失败整体回滚。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261231_0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

C = "control"
CAT = "catalog"
RT = "runtime"


def upgrade() -> None:
    for schema in ("control", "catalog", "runtime", "vector"):
        op.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
    # pgvector 类型放在默认 search_path 可见的 public 下，四 schema 的表均可直接使用 VECTOR 类型。
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    # -- control ------------------------------------------------------------
    op.create_table(
        "workspace",
        sa.Column("workspace_id", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.String(), nullable=False),
        schema=C,
    )
    op.create_table(
        "workspace_member",
        sa.Column("workspace_id", sa.String(), nullable=False),
        sa.Column("subject_id", sa.String(), nullable=False),
        sa.Column("role", sa.String(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["control.workspace.workspace_id"], name="fk_member_workspace"
        ),
        sa.PrimaryKeyConstraint("workspace_id", "subject_id", name="pk_workspace_member"),
        schema=C,
    )
    op.create_table(
        "domain",
        sa.Column("domain_id", sa.String(), primary_key=True),
        sa.Column("workspace_id", sa.String(), nullable=False, server_default="default"),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("domain_code", sa.String(), nullable=False),
        sa.Column("catalog_db", sa.Text(), nullable=False),
        sa.Column("app_db", sa.Text(), nullable=False),
        sa.Column("session_db", sa.Text(), nullable=False),
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("principal_set", sa.String(), nullable=False),
        sa.Column("cassettes_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["control.workspace.workspace_id"], name="fk_domain_workspace"
        ),
        schema=C,
    )
    op.create_table(
        "storage_layout",
        sa.Column("domain_id", sa.String(), primary_key=True),
        sa.Column("catalog_store", sa.Text(), nullable=False),
        sa.Column("application_store", sa.Text(), nullable=False),
        sa.Column("session_store", sa.Text(), nullable=False),
        sa.Column("business_store", sa.Text(), nullable=False),
        sa.Column("layout_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_at", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["domain_id"], ["control.domain.domain_id"], name="fk_layout_domain"),
        schema=C,
    )
    op.create_table(
        "control_audit_log",
        sa.Column("seq", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("occurred_at", sa.String(), nullable=False),
        sa.Column("actor_subject_id", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("workspace_id", sa.String(), nullable=False, server_default=""),
        sa.Column("target_type", sa.String(), nullable=False),
        sa.Column("target_id", sa.String(), nullable=False),
        sa.Column("detail_json", sa.Text(), nullable=False, server_default="{}"),
        schema=C,
    )
    op.create_index(
        "ix_control_audit_workspace",
        "control_audit_log",
        ["workspace_id", "seq"],
        unique=False,
        schema=C,
    )

    # -- catalog: semantic ---------------------------------------------------
    op.create_table(
        "semantic_revision",
        sa.Column("revision", sa.String(), primary_key=True),
        sa.Column("content_hash", sa.String(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(), nullable=False, server_default=""),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        schema=CAT,
    )
    op.create_table(
        "exploration_snapshot",
        sa.Column("revision", sa.String(), primary_key=True),
        sa.Column("document", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["revision"], ["catalog.semantic_revision.revision"], name="fk_exploration_revision"
        ),
        schema=CAT,
    )
    op.create_table(
        "metric",
        sa.Column("revision", sa.String(), nullable=False),
        sa.Column("code", sa.String(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("formula", sa.Text(), nullable=False),
        sa.Column("unit", sa.String(), nullable=False, server_default=""),
        sa.Column("domain", sa.String(), nullable=False, server_default=""),
        sa.Column("source_tables", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("synonyms", sa.Text(), nullable=False, server_default="[]"),
        sa.ForeignKeyConstraint(
            ["revision"], ["catalog.semantic_revision.revision"], name="fk_metric_revision"
        ),
        sa.PrimaryKeyConstraint("revision", "code", name="pk_metric"),
        schema=CAT,
    )
    op.create_table(
        "dimension",
        sa.Column("revision", sa.String(), nullable=False),
        sa.Column("code", sa.String(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("default_level", sa.String(), nullable=False, server_default=""),
        sa.Column("value_kind", sa.String(), nullable=False, server_default="coded"),
        sa.Column("synonyms", sa.Text(), nullable=False, server_default="[]"),
        sa.ForeignKeyConstraint(
            ["revision"], ["catalog.semantic_revision.revision"], name="fk_dimension_revision"
        ),
        sa.PrimaryKeyConstraint("revision", "code", name="pk_dimension"),
        schema=CAT,
    )
    op.create_table(
        "dimension_level",
        sa.Column("revision", sa.String(), nullable=False),
        sa.Column("dimension_code", sa.String(), nullable=False),
        sa.Column("level_key", sa.String(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("group_by", sa.String(), nullable=False),
        sa.Column("display", sa.String(), nullable=False, server_default=""),
        sa.Column("table_name", sa.String(), nullable=False, server_default=""),
        sa.ForeignKeyConstraint(
            ["revision", "dimension_code"],
            ["catalog.dimension.revision", "catalog.dimension.code"],
            name="fk_level_dimension",
        ),
        sa.PrimaryKeyConstraint("revision", "dimension_code", "level_key", name="pk_dimension_level"),
        schema=CAT,
    )
    op.create_table(
        "dimension_value",
        sa.Column("revision", sa.String(), nullable=False),
        sa.Column("dimension_code", sa.String(), nullable=False),
        sa.Column("display", sa.String(), nullable=False),
        sa.Column("stored", sa.String(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["revision", "dimension_code"],
            ["catalog.dimension.revision", "catalog.dimension.code"],
            name="fk_value_dimension",
        ),
        sa.PrimaryKeyConstraint("revision", "dimension_code", "display", name="pk_dimension_value"),
        schema=CAT,
    )
    op.create_table(
        "relation",
        sa.Column("revision", sa.String(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("left_table", sa.String(), nullable=False),
        sa.Column("left_column", sa.String(), nullable=False),
        sa.Column("right_table", sa.String(), nullable=False),
        sa.Column("right_column", sa.String(), nullable=False),
        sa.Column("join_type", sa.String(), nullable=False, server_default="INNER"),
        sa.Column("cardinality", sa.String(), nullable=False, server_default="unknown"),
        sa.ForeignKeyConstraint(
            ["revision"], ["catalog.semantic_revision.revision"], name="fk_relation_revision"
        ),
        sa.PrimaryKeyConstraint("revision", "seq", name="pk_relation"),
        schema=CAT,
    )
    op.create_table(
        "report",
        sa.Column("revision", sa.String(), nullable=False),
        sa.Column("metric_code", sa.String(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("value_column", sa.String(), nullable=False),
        sa.Column("month_column", sa.String(), nullable=False, server_default="stat_month"),
        sa.ForeignKeyConstraint(
            ["revision"], ["catalog.semantic_revision.revision"], name="fk_report_revision"
        ),
        sa.PrimaryKeyConstraint("revision", "metric_code", name="pk_report"),
        schema=CAT,
    )
    op.create_table(
        "report_dimension",
        sa.Column("revision", sa.String(), nullable=False),
        sa.Column("metric_code", sa.String(), nullable=False),
        sa.Column("dimension_code", sa.String(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("group_by", sa.String(), nullable=False),
        sa.Column("display", sa.String(), nullable=False, server_default=""),
        sa.ForeignKeyConstraint(
            ["revision", "metric_code"],
            ["catalog.report.revision", "catalog.report.metric_code"],
            name="fk_report_dim_report",
        ),
        sa.ForeignKeyConstraint(
            ["revision", "dimension_code"],
            ["catalog.dimension.revision", "catalog.dimension.code"],
            name="fk_report_dim_dimension",
        ),
        sa.PrimaryKeyConstraint("revision", "metric_code", "dimension_code", name="pk_report_dimension"),
        schema=CAT,
    )
    op.create_table(
        "report_partition",
        sa.Column("revision", sa.String(), nullable=False),
        sa.Column("metric_code", sa.String(), nullable=False),
        sa.Column("month", sa.String(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("table_name", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(
            ["revision", "metric_code"],
            ["catalog.report.revision", "catalog.report.metric_code"],
            name="fk_partition_report",
        ),
        sa.PrimaryKeyConstraint("revision", "metric_code", "month", name="pk_report_partition"),
        schema=CAT,
    )

    # -- catalog: governance -------------------------------------------------
    op.create_table(
        "semantic_draft",
        sa.Column("draft_id", sa.String(), primary_key=True),
        sa.Column("document", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.String(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        schema=CAT,
    )
    op.create_table(
        "semantic_validation_run",
        sa.Column("run_id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("draft_id", sa.String(), nullable=False),
        sa.Column("content_hash", sa.String(), nullable=False),
        sa.Column("ok", sa.Boolean(), nullable=False),
        sa.Column("issues", sa.Text(), nullable=False, server_default="[]"),
        sa.ForeignKeyConstraint(
            ["draft_id"], ["catalog.semantic_draft.draft_id"], name="fk_validation_draft"
        ),
        schema=CAT,
    )
    op.create_table(
        "semantic_publication",
        sa.Column("seq", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("revision", sa.String(), nullable=False),
        sa.Column("draft_id", sa.String(), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.ForeignKeyConstraint(
            ["revision"], ["catalog.semantic_revision.revision"], name="fk_publication_revision"
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["catalog.semantic_validation_run.run_id"], name="fk_publication_validation"
        ),
        schema=CAT,
    )
    op.create_table(
        "semantic_rollback",
        sa.Column("seq", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("from_revision", sa.String(), nullable=False),
        sa.Column("to_revision", sa.String(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.ForeignKeyConstraint(
            ["to_revision"], ["catalog.semantic_revision.revision"], name="fk_rollback_revision"
        ),
        schema=CAT,
    )
    op.create_table(
        "semantic_state",
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False),
        schema=CAT,
    )

    # -- catalog: 数据源连接与扫描（domain 外键跨 schema 指向 control.domain）-------
    op.create_table(
        "datasource_connection",
        sa.Column("source_id", sa.String(), primary_key=True),
        sa.Column("domain_id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("dsn", sa.Text(), nullable=False),
        sa.Column("default_schema", sa.String(), nullable=False, server_default=""),
        sa.Column("allowed_schemas_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("allowed_tables_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("updated_at", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["domain_id"], ["control.domain.domain_id"], name="fk_connection_domain"),
        schema=CAT,
    )
    op.create_table(
        "scan_job",
        sa.Column("job_id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("started_at", sa.String(), nullable=False),
        sa.Column("finished_at", sa.String(), nullable=False, server_default=""),
        sa.Column("fingerprint", sa.String(), nullable=False, server_default=""),
        sa.Column("structure_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("error_code", sa.String(), nullable=False, server_default=""),
        sa.Column("error_message", sa.Text(), nullable=False, server_default=""),
        sa.Column("applied_at", sa.String(), nullable=False, server_default=""),
        sa.ForeignKeyConstraint(
            ["source_id"], ["catalog.datasource_connection.source_id"], name="fk_scan_job_connection"
        ),
        schema=CAT,
    )
    op.create_index("ix_scan_job_source", "scan_job", ["source_id", "job_id"], unique=False, schema=CAT)
    op.create_table(
        "scan_diff",
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("schema_name", sa.String(), nullable=False, server_default=""),
        sa.Column("table_name", sa.String(), nullable=False, server_default=""),
        sa.Column("column_name", sa.String(), nullable=False, server_default=""),
        sa.Column("detail", sa.Text(), nullable=False, server_default=""),
        sa.ForeignKeyConstraint(["job_id"], ["catalog.scan_job.job_id"], name="fk_scan_diff_job"),
        sa.PrimaryKeyConstraint("job_id", "seq", name="pk_scan_diff"),
        schema=CAT,
    )

    # -- catalog: physical ---------------------------------------------------
    op.create_table(
        "data_source",
        sa.Column("source_id", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("dialect", sa.String(), nullable=False),
        sa.Column("default_schema", sa.String(), nullable=False, server_default=""),
        sa.Column("readonly", sa.Boolean(), nullable=False, server_default=sa.true()),
        schema=CAT,
    )
    op.create_table(
        "physical_table",
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("schema_name", sa.String(), nullable=False),
        sa.Column("table_name", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["source_id"], ["catalog.data_source.source_id"], name="fk_ptable_source"),
        sa.PrimaryKeyConstraint("source_id", "schema_name", "table_name", name="pk_physical_table"),
        schema=CAT,
    )
    op.create_table(
        "physical_column",
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("schema_name", sa.String(), nullable=False),
        sa.Column("table_name", sa.String(), nullable=False),
        sa.Column("column_name", sa.String(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("data_type", sa.String(), nullable=False, server_default=""),
        sa.Column("nullable", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.ForeignKeyConstraint(
            ["source_id", "schema_name", "table_name"],
            [
                "catalog.physical_table.source_id",
                "catalog.physical_table.schema_name",
                "catalog.physical_table.table_name",
            ],
            name="fk_pcolumn_table",
        ),
        sa.PrimaryKeyConstraint(
            "source_id", "schema_name", "table_name", "column_name", name="pk_physical_column"
        ),
        schema=CAT,
    )
    op.create_table(
        "physical_key",
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("schema_name", sa.String(), nullable=False),
        sa.Column("table_name", sa.String(), nullable=False),
        sa.Column("key_name", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("columns", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["source_id", "schema_name", "table_name"],
            [
                "catalog.physical_table.source_id",
                "catalog.physical_table.schema_name",
                "catalog.physical_table.table_name",
            ],
            name="fk_pkey_table",
        ),
        sa.PrimaryKeyConstraint("source_id", "schema_name", "table_name", "key_name", name="pk_physical_key"),
        schema=CAT,
    )
    op.create_table(
        "relation_evidence",
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("left_schema", sa.String(), nullable=False, server_default=""),
        sa.Column("left_table", sa.String(), nullable=False),
        sa.Column("left_column", sa.String(), nullable=False),
        sa.Column("right_schema", sa.String(), nullable=False, server_default=""),
        sa.Column("right_table", sa.String(), nullable=False),
        sa.Column("right_column", sa.String(), nullable=False),
        sa.Column("right_unique", sa.Boolean(), nullable=False),
        sa.Column("scanned_rows", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.ForeignKeyConstraint(["source_id"], ["catalog.data_source.source_id"], name="fk_revid_source"),
        sa.PrimaryKeyConstraint(
            "source_id",
            "left_schema",
            "left_table",
            "left_column",
            "right_schema",
            "right_table",
            "right_column",
            name="pk_relation_evidence",
        ),
        schema=CAT,
    )

    # -- runtime -------------------------------------------------------------
    op.create_table(
        "chat_thread",
        sa.Column("thread_id", sa.String(), primary_key=True),
        sa.Column("owner_key", sa.String(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("updated_at", sa.String(), nullable=False),
        schema=RT,
    )
    op.create_index(
        "ix_chat_thread_owner", "chat_thread", ["owner_key", "updated_at"], unique=False, schema=RT
    )
    op.create_table(
        "chat_message",
        sa.Column("message_id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("thread_id", sa.String(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("session_id", sa.String(), nullable=False, server_default=""),
        sa.Column("run_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["thread_id"], ["runtime.chat_thread.thread_id"], name="fk_message_thread"),
        sa.UniqueConstraint("thread_id", "seq", name="uq_chat_message_thread_seq"),
        schema=RT,
    )
    op.create_table(
        "query_run",
        sa.Column("run_id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("owner_key", sa.String(), nullable=False),
        sa.Column("catalog_revision", sa.String(), nullable=False),
        sa.Column("scope_digest", sa.String(), nullable=False),
        sa.Column("route", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("validation_codes", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("sql_digest", sa.String(), nullable=False, server_default=""),
        sa.Column("row_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("truncated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("elapsed_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        schema=RT,
    )
    op.create_index("query_run_session", "query_run", ["session_id"], unique=False, schema=RT)
    op.create_table(
        "audit_event",
        sa.Column("seq", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False, server_default=""),
        sa.ForeignKeyConstraint(["run_id"], ["runtime.query_run.run_id"], name="fk_event_run"),
        schema=RT,
    )
    op.create_table(
        "clarification_sessions",
        sa.Column("owner_key", sa.String(), nullable=False),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("owner_key", "session_id", name="pk_clarification_sessions"),
        schema=RT,
    )


def downgrade() -> None:
    # 逆依赖顺序删除本基线创建的全部表；不加 CASCADE，若有未预期的新对象依赖则显式失败。
    op.drop_table("clarification_sessions", schema=RT)
    op.drop_table("audit_event", schema=RT)
    op.drop_index("query_run_session", table_name="query_run", schema=RT)
    op.drop_table("query_run", schema=RT)
    op.drop_table("chat_message", schema=RT)
    op.drop_index("ix_chat_thread_owner", table_name="chat_thread", schema=RT)
    op.drop_table("chat_thread", schema=RT)

    op.drop_table("scan_diff", schema=CAT)
    op.drop_index("ix_scan_job_source", table_name="scan_job", schema=CAT)
    op.drop_table("scan_job", schema=CAT)
    op.drop_table("datasource_connection", schema=CAT)
    op.drop_table("relation_evidence", schema=CAT)
    op.drop_table("physical_key", schema=CAT)
    op.drop_table("physical_column", schema=CAT)
    op.drop_table("physical_table", schema=CAT)
    op.drop_table("data_source", schema=CAT)
    op.drop_table("semantic_state", schema=CAT)
    op.drop_table("semantic_rollback", schema=CAT)
    op.drop_table("semantic_publication", schema=CAT)
    op.drop_table("semantic_validation_run", schema=CAT)
    op.drop_table("semantic_draft", schema=CAT)
    op.drop_table("report_partition", schema=CAT)
    op.drop_table("report_dimension", schema=CAT)
    op.drop_table("report", schema=CAT)
    op.drop_table("relation", schema=CAT)
    op.drop_table("dimension_value", schema=CAT)
    op.drop_table("dimension_level", schema=CAT)
    op.drop_table("dimension", schema=CAT)
    op.drop_table("metric", schema=CAT)
    op.drop_table("exploration_snapshot", schema=CAT)
    op.drop_table("semantic_revision", schema=CAT)

    op.drop_index("ix_control_audit_workspace", table_name="control_audit_log", schema=C)
    op.drop_table("control_audit_log", schema=C)
    op.drop_table("storage_layout", schema=C)
    op.drop_table("domain", schema=C)
    op.drop_table("workspace_member", schema=C)
    op.drop_table("workspace", schema=C)

    for schema in ("vector", "runtime", "catalog", "control"):
        op.execute(f"DROP SCHEMA IF EXISTS {schema}")
    # public.vector 扩展保留：drop extension 可能影响库内其他使用者。
