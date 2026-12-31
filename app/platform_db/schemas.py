"""平台库四个逻辑 schema 的固定命名（ADR-0057）。

平台自身数据只放在这四个 schema（加 ``public.alembic_version`` 迁移账本）中；
被查询的业务数据永远不在这些 schema 里。
"""

CONTROL_SCHEMA = "control"
CATALOG_SCHEMA = "catalog"
RUNTIME_SCHEMA = "runtime"
VECTOR_SCHEMA = "vector"

PLATFORM_SCHEMAS = (CONTROL_SCHEMA, CATALOG_SCHEMA, RUNTIME_SCHEMA, VECTOR_SCHEMA)
