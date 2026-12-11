"""数据源连接探测服务。

连接配置只从控制注册表读入，探测结果是安全摘要，永不包含 DSN。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from app.engine.control.errors import ControlError
from app.engine.control.models import CONNECTION_KINDS, DataSourceConnection
from app.engine.semantic.postgres_physical import probe_database


@dataclass(frozen=True, slots=True)
class ConnectionProbe:
    database: str
    current_schema: str
    server_version: str
    read_only: bool

    def public_view(self) -> dict[str, object]:
        return {
            "database": self.database,
            "current_schema": self.current_schema,
            "server_version": self.server_version,
            "read_only": self.read_only,
        }


class DataSourceConnectionService:
    """按数据源方言执行只读连接探测。"""

    def probe(self, connection: DataSourceConnection) -> ConnectionProbe:
        if connection.kind not in CONNECTION_KINDS:
            raise ControlError("DATASOURCE_KIND_UNSUPPORTED", "只支持 sqlite 与 postgresql。")
        if connection.kind == "postgresql":
            try:
                identity = probe_database(connection.dsn)
            except Exception as exc:
                if isinstance(exc, ControlError):
                    raise
                raise ControlError("DATASOURCE_CONNECTION_FAILED", "数据源连接测试失败。") from exc
            return ConnectionProbe(
                database=identity.database,
                current_schema=identity.current_schema,
                server_version=identity.server_version,
                read_only=identity.read_only,
            )
        return self._probe_sqlite(connection.dsn)

    @staticmethod
    def _probe_sqlite(dsn: str) -> ConnectionProbe:
        path = Path(dsn)
        if not path.is_file():
            raise ControlError("DATASOURCE_CONNECTION_FAILED", "SQLite 数据库文件不可用。")
        try:
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5.0) as database:
                version = str(database.execute("SELECT sqlite_version()").fetchone()[0])
                database_name = str(database.execute("PRAGMA database_list").fetchone()[2] or path.name)
        except (OSError, sqlite3.Error, ValueError, IndexError, TypeError) as exc:
            raise ControlError("DATASOURCE_CONNECTION_FAILED", "SQLite 数据库不可用。") from exc
        return ConnectionProbe(
            database=database_name,
            current_schema="main",
            server_version=version,
            read_only=True,
        )
