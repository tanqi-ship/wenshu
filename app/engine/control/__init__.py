"""控制注册表：域、数据源连接、扫描任务与结构差异。"""

from app.engine.control.errors import ControlError
from app.engine.control.models import (
    CONNECTION_KINDS,
    SCAN_DIFF_KINDS,
    SCAN_STATUSES,
    DataSourceConnection,
    DomainRecord,
    ScanDiff,
    ScanJob,
    StorageLayout,
    WorkspaceMember,
    WorkspaceRecord,
)
from app.engine.control.repository import SCHEMA_VERSION, SqliteControlRepository

__all__ = [
    "CONNECTION_KINDS",
    "SCAN_DIFF_KINDS",
    "SCAN_STATUSES",
    "SCHEMA_VERSION",
    "ControlError",
    "DataSourceConnection",
    "DomainRecord",
    "ScanDiff",
    "ScanJob",
    "SqliteControlRepository",
    "StorageLayout",
    "WorkspaceMember",
    "WorkspaceRecord",
]
