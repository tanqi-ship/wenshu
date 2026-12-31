"""平台库 SQLAlchemy Core 表定义（ADR-0057）。

* ``control``：工作区、成员、域、存储位置映射（过渡期保留）、控制面审计。
* ``catalog``：数据源连接登记、扫描任务/差异、不可变语义快照及子表、草稿/校验/发布/回滚
  治理表、物理目录与关系证据。后续 N-1 的 ``OntologyGraph`` 也作为独立 Alembic 迁移加在本 schema。
* ``runtime``：聊天线程/消息、澄清会话状态、查询运行与审计事件（LangGraph checkpoint
  在 N-5 引入时同样落在本 schema）。
* ``vector``：预留给 N-3 的 pgvector 向量索引表；向量扩展本体建在 ``public.vector``
  （默认 ``search_path`` 可见类型 ``vector``），索引表与平台目录同库分 schema。

时间戳列沿用 ISO-8601 文本（``YYYY-MM-DDTHH:MM:SS.ffffff+00:00``）：既有仓储用 ISO 字符串
比较与排序，本批次只换存储引擎，不改时间格式语义。布尔标记统一用 PostgreSQL ``BOOLEAN``
（SQLite 时代的 0/1 整型在仓储适配层转换），自增主键统一用 ``Identity``。
"""

from __future__ import annotations

import sqlalchemy as sa

from app.platform_db.schemas import CATALOG_SCHEMA, CONTROL_SCHEMA, RUNTIME_SCHEMA

metadata = sa.MetaData()

# ---------------------------------------------------------------------------
# control schema
# ---------------------------------------------------------------------------

workspace = sa.Table(
    "workspace",
    metadata,
    sa.Column("workspace_id", sa.String(), primary_key=True),
    sa.Column("name", sa.String(), nullable=False),
    sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
    sa.Column("created_at", sa.String(), nullable=False),
    schema=CONTROL_SCHEMA,
)

workspace_member = sa.Table(
    "workspace_member",
    metadata,
    sa.Column("workspace_id", sa.String(), nullable=False),
    sa.Column("subject_id", sa.String(), nullable=False),
    sa.Column("role", sa.String(), nullable=False),
    sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
    sa.Column("created_at", sa.String(), nullable=False),
    sa.ForeignKeyConstraint(["workspace_id"], ["control.workspace.workspace_id"], name="fk_member_workspace"),
    sa.PrimaryKeyConstraint("workspace_id", "subject_id", name="pk_workspace_member"),
    schema=CONTROL_SCHEMA,
)

domain = sa.Table(
    "domain",
    metadata,
    sa.Column("domain_id", sa.String(), primary_key=True),
    sa.Column(
        "workspace_id",
        sa.String(),
        nullable=False,
        server_default="default",
    ),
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
    sa.ForeignKeyConstraint(["workspace_id"], ["control.workspace.workspace_id"], name="fk_domain_workspace"),
    schema=CONTROL_SCHEMA,
)

storage_layout = sa.Table(
    "storage_layout",
    metadata,
    sa.Column("domain_id", sa.String(), primary_key=True),
    sa.Column("catalog_store", sa.Text(), nullable=False),
    sa.Column("application_store", sa.Text(), nullable=False),
    sa.Column("session_store", sa.Text(), nullable=False),
    sa.Column("business_store", sa.Text(), nullable=False),
    sa.Column("layout_version", sa.Integer(), nullable=False, server_default="1"),
    sa.Column("updated_at", sa.String(), nullable=False),
    sa.ForeignKeyConstraint(["domain_id"], ["control.domain.domain_id"], name="fk_layout_domain"),
    schema=CONTROL_SCHEMA,
)

datasource_connection = sa.Table(
    "datasource_connection",
    metadata,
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
    schema=CATALOG_SCHEMA,
)

scan_job = sa.Table(
    "scan_job",
    metadata,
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
    schema=CATALOG_SCHEMA,
)
sa.Index("ix_scan_job_source", scan_job.c.source_id, scan_job.c.job_id)

scan_diff = sa.Table(
    "scan_diff",
    metadata,
    sa.Column("job_id", sa.Integer(), nullable=False),
    sa.Column("seq", sa.Integer(), nullable=False),
    sa.Column("kind", sa.String(), nullable=False),
    sa.Column("schema_name", sa.String(), nullable=False, server_default=""),
    sa.Column("table_name", sa.String(), nullable=False, server_default=""),
    sa.Column("column_name", sa.String(), nullable=False, server_default=""),
    sa.Column("detail", sa.Text(), nullable=False, server_default=""),
    sa.ForeignKeyConstraint(["job_id"], ["catalog.scan_job.job_id"], name="fk_scan_diff_job"),
    sa.PrimaryKeyConstraint("job_id", "seq", name="pk_scan_diff"),
    schema=CATALOG_SCHEMA,
)

control_audit_log = sa.Table(
    "control_audit_log",
    metadata,
    sa.Column("seq", sa.Integer(), sa.Identity(), primary_key=True),
    sa.Column("occurred_at", sa.String(), nullable=False),
    sa.Column("actor_subject_id", sa.String(), nullable=False),
    sa.Column("action", sa.String(), nullable=False),
    sa.Column("workspace_id", sa.String(), nullable=False, server_default=""),
    sa.Column("target_type", sa.String(), nullable=False),
    sa.Column("target_id", sa.String(), nullable=False),
    sa.Column("detail_json", sa.Text(), nullable=False, server_default="{}"),
    schema=CONTROL_SCHEMA,
)
sa.Index("ix_control_audit_workspace", control_audit_log.c.workspace_id, control_audit_log.c.seq)

# ---------------------------------------------------------------------------
# catalog schema —— 语义快照（S-1.4 起含 namespace 逻辑隔离；row_order 恢复插入顺序）
# ---------------------------------------------------------------------------

semantic_revision = sa.Table(
    "semantic_revision",
    metadata,
    sa.Column("revision", sa.String(), nullable=False),
    sa.Column("content_hash", sa.String(), nullable=False),
    sa.Column("schema_version", sa.Integer(), nullable=False),
    sa.Column("source", sa.String(), nullable=False, server_default=""),
    sa.Column("note", sa.Text(), nullable=False, server_default=""),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.Column("row_order", sa.Integer(), sa.Identity(), nullable=False),
    sa.PrimaryKeyConstraint("namespace", "revision", name="pk_semantic_revision"),
    schema=CATALOG_SCHEMA,
)

exploration_snapshot = sa.Table(
    "exploration_snapshot",
    metadata,
    sa.Column("revision", sa.String(), nullable=False),
    sa.Column("document", sa.Text(), nullable=False),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.ForeignKeyConstraint(
        ["namespace", "revision"],
        ["catalog.semantic_revision.namespace", "catalog.semantic_revision.revision"],
        name="fk_exploration_revision",
    ),
    sa.PrimaryKeyConstraint("namespace", "revision", name="pk_exploration_snapshot"),
    schema=CATALOG_SCHEMA,
)

metric = sa.Table(
    "metric",
    metadata,
    sa.Column("revision", sa.String(), nullable=False),
    sa.Column("code", sa.String(), nullable=False),
    sa.Column("seq", sa.Integer(), nullable=False),
    sa.Column("name", sa.String(), nullable=False),
    sa.Column("formula", sa.Text(), nullable=False),
    sa.Column("unit", sa.String(), nullable=False, server_default=""),
    sa.Column("domain", sa.String(), nullable=False, server_default=""),
    sa.Column("source_tables", sa.Text(), nullable=False, server_default="[]"),
    sa.Column("synonyms", sa.Text(), nullable=False, server_default="[]"),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.ForeignKeyConstraint(
        ["namespace", "revision"],
        ["catalog.semantic_revision.namespace", "catalog.semantic_revision.revision"],
        name="fk_metric_revision",
    ),
    sa.PrimaryKeyConstraint("namespace", "revision", "code", name="pk_metric"),
    schema=CATALOG_SCHEMA,
)

dimension = sa.Table(
    "dimension",
    metadata,
    sa.Column("revision", sa.String(), nullable=False),
    sa.Column("code", sa.String(), nullable=False),
    sa.Column("seq", sa.Integer(), nullable=False),
    sa.Column("name", sa.String(), nullable=False),
    sa.Column("default_level", sa.String(), nullable=False, server_default=""),
    sa.Column("value_kind", sa.String(), nullable=False, server_default="coded"),
    sa.Column("synonyms", sa.Text(), nullable=False, server_default="[]"),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.ForeignKeyConstraint(
        ["namespace", "revision"],
        ["catalog.semantic_revision.namespace", "catalog.semantic_revision.revision"],
        name="fk_dimension_revision",
    ),
    sa.PrimaryKeyConstraint("namespace", "revision", "code", name="pk_dimension"),
    schema=CATALOG_SCHEMA,
)

dimension_level = sa.Table(
    "dimension_level",
    metadata,
    sa.Column("revision", sa.String(), nullable=False),
    sa.Column("dimension_code", sa.String(), nullable=False),
    sa.Column("level_key", sa.String(), nullable=False),
    sa.Column("seq", sa.Integer(), nullable=False),
    sa.Column("group_by", sa.String(), nullable=False),
    sa.Column("display", sa.String(), nullable=False, server_default=""),
    sa.Column("table_name", sa.String(), nullable=False, server_default=""),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.ForeignKeyConstraint(
        ["namespace", "revision", "dimension_code"],
        [
            "catalog.dimension.namespace",
            "catalog.dimension.revision",
            "catalog.dimension.code",
        ],
        name="fk_level_dimension",
    ),
    sa.PrimaryKeyConstraint(
        "namespace", "revision", "dimension_code", "level_key", name="pk_dimension_level"
    ),
    schema=CATALOG_SCHEMA,
)

dimension_value = sa.Table(
    "dimension_value",
    metadata,
    sa.Column("revision", sa.String(), nullable=False),
    sa.Column("dimension_code", sa.String(), nullable=False),
    sa.Column("display", sa.String(), nullable=False),
    sa.Column("stored", sa.String(), nullable=False),
    sa.Column("seq", sa.Integer(), nullable=False),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.Column("row_order", sa.Integer(), sa.Identity(), nullable=False),
    sa.ForeignKeyConstraint(
        ["namespace", "revision", "dimension_code"],
        [
            "catalog.dimension.namespace",
            "catalog.dimension.revision",
            "catalog.dimension.code",
        ],
        name="fk_value_dimension",
    ),
    sa.PrimaryKeyConstraint("namespace", "revision", "dimension_code", "display", name="pk_dimension_value"),
    schema=CATALOG_SCHEMA,
)

relation = sa.Table(
    "relation",
    metadata,
    sa.Column("revision", sa.String(), nullable=False),
    sa.Column("seq", sa.Integer(), nullable=False),
    sa.Column("left_table", sa.String(), nullable=False),
    sa.Column("left_column", sa.String(), nullable=False),
    sa.Column("right_table", sa.String(), nullable=False),
    sa.Column("right_column", sa.String(), nullable=False),
    sa.Column("join_type", sa.String(), nullable=False, server_default="INNER"),
    sa.Column("cardinality", sa.String(), nullable=False, server_default="unknown"),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.ForeignKeyConstraint(
        ["namespace", "revision"],
        ["catalog.semantic_revision.namespace", "catalog.semantic_revision.revision"],
        name="fk_relation_revision",
    ),
    sa.PrimaryKeyConstraint("namespace", "revision", "seq", name="pk_relation"),
    schema=CATALOG_SCHEMA,
)

report = sa.Table(
    "report",
    metadata,
    sa.Column("revision", sa.String(), nullable=False),
    sa.Column("metric_code", sa.String(), nullable=False),
    sa.Column("seq", sa.Integer(), nullable=False),
    sa.Column("value_column", sa.String(), nullable=False),
    sa.Column("month_column", sa.String(), nullable=False, server_default="stat_month"),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.ForeignKeyConstraint(
        ["namespace", "revision"],
        ["catalog.semantic_revision.namespace", "catalog.semantic_revision.revision"],
        name="fk_report_revision",
    ),
    sa.PrimaryKeyConstraint("namespace", "revision", "metric_code", name="pk_report"),
    schema=CATALOG_SCHEMA,
)

report_dimension = sa.Table(
    "report_dimension",
    metadata,
    sa.Column("revision", sa.String(), nullable=False),
    sa.Column("metric_code", sa.String(), nullable=False),
    sa.Column("dimension_code", sa.String(), nullable=False),
    sa.Column("seq", sa.Integer(), nullable=False),
    sa.Column("group_by", sa.String(), nullable=False),
    sa.Column("display", sa.String(), nullable=False, server_default=""),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.ForeignKeyConstraint(
        ["namespace", "revision", "metric_code"],
        [
            "catalog.report.namespace",
            "catalog.report.revision",
            "catalog.report.metric_code",
        ],
        name="fk_report_dim_report",
    ),
    sa.ForeignKeyConstraint(
        ["namespace", "revision", "dimension_code"],
        [
            "catalog.dimension.namespace",
            "catalog.dimension.revision",
            "catalog.dimension.code",
        ],
        name="fk_report_dim_dimension",
    ),
    sa.PrimaryKeyConstraint(
        "namespace", "revision", "metric_code", "dimension_code", name="pk_report_dimension"
    ),
    schema=CATALOG_SCHEMA,
)

report_partition = sa.Table(
    "report_partition",
    metadata,
    sa.Column("revision", sa.String(), nullable=False),
    sa.Column("metric_code", sa.String(), nullable=False),
    sa.Column("month", sa.String(), nullable=False),
    sa.Column("seq", sa.Integer(), nullable=False),
    sa.Column("table_name", sa.String(), nullable=False),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.ForeignKeyConstraint(
        ["namespace", "revision", "metric_code"],
        [
            "catalog.report.namespace",
            "catalog.report.revision",
            "catalog.report.metric_code",
        ],
        name="fk_partition_report",
    ),
    sa.PrimaryKeyConstraint("namespace", "revision", "metric_code", "month", name="pk_report_partition"),
    schema=CATALOG_SCHEMA,
)

# ---------------------------------------------------------------------------
# catalog schema —— 治理（草稿 / 校验 / 发布 / 回滚）
# ---------------------------------------------------------------------------

semantic_draft = sa.Table(
    "semantic_draft",
    metadata,
    sa.Column("draft_id", sa.String(), nullable=False),
    sa.Column("document", sa.Text(), nullable=False),
    sa.Column("content_hash", sa.String(), nullable=False),
    sa.Column("note", sa.Text(), nullable=False, server_default=""),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.PrimaryKeyConstraint("namespace", "draft_id", name="pk_semantic_draft"),
    schema=CATALOG_SCHEMA,
)

semantic_validation_run = sa.Table(
    "semantic_validation_run",
    metadata,
    sa.Column("run_id", sa.Integer(), sa.Identity(), primary_key=True),
    sa.Column("draft_id", sa.String(), nullable=False),
    sa.Column("content_hash", sa.String(), nullable=False),
    sa.Column("ok", sa.Boolean(), nullable=False),
    sa.Column("issues", sa.Text(), nullable=False, server_default="[]"),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.ForeignKeyConstraint(
        ["namespace", "draft_id"],
        ["catalog.semantic_draft.namespace", "catalog.semantic_draft.draft_id"],
        name="fk_validation_draft",
    ),
    schema=CATALOG_SCHEMA,
)

semantic_publication = sa.Table(
    "semantic_publication",
    metadata,
    sa.Column("seq", sa.Integer(), sa.Identity(), primary_key=True),
    sa.Column("revision", sa.String(), nullable=False),
    sa.Column("draft_id", sa.String(), nullable=False),
    sa.Column("run_id", sa.Integer(), nullable=False),
    sa.Column("note", sa.Text(), nullable=False, server_default=""),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.ForeignKeyConstraint(
        ["namespace", "revision"],
        ["catalog.semantic_revision.namespace", "catalog.semantic_revision.revision"],
        name="fk_publication_revision",
    ),
    sa.ForeignKeyConstraint(
        ["run_id"], ["catalog.semantic_validation_run.run_id"], name="fk_publication_validation"
    ),
    schema=CATALOG_SCHEMA,
)

semantic_rollback = sa.Table(
    "semantic_rollback",
    metadata,
    sa.Column("seq", sa.Integer(), sa.Identity(), primary_key=True),
    sa.Column("from_revision", sa.String(), nullable=False),
    sa.Column("to_revision", sa.String(), nullable=False),
    sa.Column("reason", sa.Text(), nullable=False, server_default=""),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.ForeignKeyConstraint(
        ["namespace", "to_revision"],
        ["catalog.semantic_revision.namespace", "catalog.semantic_revision.revision"],
        name="fk_rollback_revision",
    ),
    schema=CATALOG_SCHEMA,
)

semantic_state = sa.Table(
    "semantic_state",
    metadata,
    sa.Column("key", sa.String(), nullable=False),
    sa.Column("value", sa.Text(), nullable=False),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.PrimaryKeyConstraint("namespace", "key", name="pk_semantic_state"),
    schema=CATALOG_SCHEMA,
)

# ---------------------------------------------------------------------------
# catalog schema —— 物理目录
# ---------------------------------------------------------------------------

data_source = sa.Table(
    "data_source",
    metadata,
    sa.Column("source_id", sa.String(), nullable=False),
    sa.Column("name", sa.String(), nullable=False),
    sa.Column("kind", sa.String(), nullable=False),
    sa.Column("dialect", sa.String(), nullable=False),
    sa.Column("default_schema", sa.String(), nullable=False, server_default=""),
    sa.Column("readonly", sa.Boolean(), nullable=False, server_default=sa.true()),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.PrimaryKeyConstraint("namespace", "source_id", name="pk_data_source"),
    schema=CATALOG_SCHEMA,
)

physical_table = sa.Table(
    "physical_table",
    metadata,
    sa.Column("source_id", sa.String(), nullable=False),
    sa.Column("schema_name", sa.String(), nullable=False),
    sa.Column("table_name", sa.String(), nullable=False),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.ForeignKeyConstraint(
        ["namespace", "source_id"],
        ["catalog.data_source.namespace", "catalog.data_source.source_id"],
        name="fk_ptable_source",
    ),
    sa.PrimaryKeyConstraint("namespace", "source_id", "schema_name", "table_name", name="pk_physical_table"),
    schema=CATALOG_SCHEMA,
)

physical_column = sa.Table(
    "physical_column",
    metadata,
    sa.Column("source_id", sa.String(), nullable=False),
    sa.Column("schema_name", sa.String(), nullable=False),
    sa.Column("table_name", sa.String(), nullable=False),
    sa.Column("column_name", sa.String(), nullable=False),
    sa.Column("ordinal", sa.Integer(), nullable=False),
    sa.Column("data_type", sa.String(), nullable=False, server_default=""),
    sa.Column("nullable", sa.Boolean(), nullable=False, server_default=sa.true()),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.ForeignKeyConstraint(
        ["namespace", "source_id", "schema_name", "table_name"],
        [
            "catalog.physical_table.namespace",
            "catalog.physical_table.source_id",
            "catalog.physical_table.schema_name",
            "catalog.physical_table.table_name",
        ],
        name="fk_pcolumn_table",
    ),
    sa.PrimaryKeyConstraint(
        "namespace",
        "source_id",
        "schema_name",
        "table_name",
        "column_name",
        name="pk_physical_column",
    ),
    schema=CATALOG_SCHEMA,
)

physical_key = sa.Table(
    "physical_key",
    metadata,
    sa.Column("source_id", sa.String(), nullable=False),
    sa.Column("schema_name", sa.String(), nullable=False),
    sa.Column("table_name", sa.String(), nullable=False),
    sa.Column("key_name", sa.String(), nullable=False),
    sa.Column("kind", sa.String(), nullable=False),
    sa.Column("columns", sa.Text(), nullable=False),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.ForeignKeyConstraint(
        ["namespace", "source_id", "schema_name", "table_name"],
        [
            "catalog.physical_table.namespace",
            "catalog.physical_table.source_id",
            "catalog.physical_table.schema_name",
            "catalog.physical_table.table_name",
        ],
        name="fk_pkey_table",
    ),
    sa.PrimaryKeyConstraint(
        "namespace", "source_id", "schema_name", "table_name", "key_name", name="pk_physical_key"
    ),
    schema=CATALOG_SCHEMA,
)

relation_evidence = sa.Table(
    "relation_evidence",
    metadata,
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
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.ForeignKeyConstraint(
        ["namespace", "source_id"],
        ["catalog.data_source.namespace", "catalog.data_source.source_id"],
        name="fk_revid_source",
    ),
    sa.PrimaryKeyConstraint(
        "namespace",
        "source_id",
        "left_schema",
        "left_table",
        "left_column",
        "right_schema",
        "right_table",
        "right_column",
        name="pk_relation_evidence",
    ),
    schema=CATALOG_SCHEMA,
)

# ---------------------------------------------------------------------------
# runtime schema
# ---------------------------------------------------------------------------

chat_thread = sa.Table(
    "chat_thread",
    metadata,
    sa.Column("thread_id", sa.String(), primary_key=True),
    sa.Column("owner_key", sa.String(), nullable=False),
    sa.Column("title", sa.Text(), nullable=False),
    sa.Column("created_at", sa.String(), nullable=False),
    sa.Column("updated_at", sa.String(), nullable=False),
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    schema=RUNTIME_SCHEMA,
)
sa.Index(
    "ix_chat_thread_namespace_owner",
    chat_thread.c.namespace,
    chat_thread.c.owner_key,
    chat_thread.c.updated_at,
)

chat_message = sa.Table(
    "chat_message",
    metadata,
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
    schema=RUNTIME_SCHEMA,
)

query_run = sa.Table(
    "query_run",
    metadata,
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
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    schema=RUNTIME_SCHEMA,
)
sa.Index("query_run_session", query_run.c.session_id)
sa.Index("ix_query_run_namespace_run", query_run.c.namespace, query_run.c.run_id)

audit_event = sa.Table(
    "audit_event",
    metadata,
    sa.Column("seq", sa.Integer(), sa.Identity(), primary_key=True),
    sa.Column("run_id", sa.Integer(), nullable=False),
    sa.Column("kind", sa.String(), nullable=False),
    sa.Column("detail", sa.Text(), nullable=False, server_default=""),
    sa.ForeignKeyConstraint(["run_id"], ["runtime.query_run.run_id"], name="fk_event_run"),
    schema=RUNTIME_SCHEMA,
)

clarification_sessions = sa.Table(
    "clarification_sessions",
    metadata,
    sa.Column("namespace", sa.String(), nullable=False, server_default="default"),
    sa.Column("owner_key", sa.String(), nullable=False),
    sa.Column("session_id", sa.String(), nullable=False),
    sa.Column("version", sa.Integer(), nullable=False),
    sa.Column("payload", sa.Text(), nullable=False),
    sa.PrimaryKeyConstraint("namespace", "owner_key", "session_id", name="pk_clarification_sessions"),
    schema=RUNTIME_SCHEMA,
)
