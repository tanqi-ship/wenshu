"""L5：只读执行 PostgreSQL 查询，复用 ``QueryRows`` 与稳定错误码。

与 SQLiteExecutor 的边界一致：只执行调用方已经过 L4 的 SQL 文本，不接收模型
或 MCP 的任意 SQL。这里额外保证：

* 每个连接都在 ``READ ONLY`` 事务里执行，并设置 statement/lock timeout；
* 最多取 ``max_rows + 1`` 行，截断语义与 SQLite 一致；
* 超时、拒绝、不可用和普通失败映射成稳定错误码，不回显 DSN、驱动原文或 SQL；
* 任何路径都关闭游标与连接，超时/失败不返回部分行。

真实数据库账号自身的只读权限是独立防线；行数上限不是扫描量或内存上限。
"""

from __future__ import annotations

import math
from contextlib import suppress
from dataclasses import dataclass, field

import psycopg

from app.engine.execution import ExecutionError, QueryRows

#: 建立连接的超时；与单条查询的 statement timeout 分开。
_CONNECT_TIMEOUT_S = 10


@dataclass(frozen=True, slots=True)
class PostgresExecutor:
    """只读 PostgreSQL 执行器。``dsn`` 不进 repr，也不进错误消息。"""

    dsn: str = field(repr=False)
    max_rows: int = 100
    timeout_s: float = 2.0
    lock_timeout_s: float = 1.0
    isolated_search_path: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.dsn, str) or not self.dsn.strip():
            raise ExecutionError("EXECUTION_INVALID_CONFIG", "PostgreSQL DSN 不能为空。")
        if type(self.max_rows) is not int or not 1 <= self.max_rows <= 1000:
            raise ExecutionError("EXECUTION_INVALID_CONFIG", "返回行数上限必须是 1 到 1000 的整数。")
        for label, value in (("查询预算", self.timeout_s), ("锁等待预算", self.lock_timeout_s)):
            if type(value) not in (float, int) or not 0 < value <= 2_147_483 or not math.isfinite(value):
                raise ExecutionError("EXECUTION_INVALID_CONFIG", f"{label}必须为有效的正秒数。")

    def execute(self, sql: str) -> QueryRows:
        connection = self._connect()
        try:
            return self._run(connection, sql)
        except ExecutionError:
            raise
        except psycopg.Error as exc:
            raise self._translate(exc) from None
        finally:
            with suppress(psycopg.Error):
                connection.close()

    def _connect(self) -> psycopg.Connection:
        try:
            return psycopg.connect(self.dsn, connect_timeout=_CONNECT_TIMEOUT_S)
        except (psycopg.Error, ValueError, OSError):
            raise ExecutionError("EXECUTION_DB_UNAVAILABLE", "业务数据库不可用。") from None

    def _run(self, connection: psycopg.Connection, sql: str) -> QueryRows:
        connection.read_only = True
        with connection.transaction(), connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('statement_timeout', %s, true)",
                (str(max(1, int(self.timeout_s * 1000))),),
            )
            cursor.execute(
                "SELECT set_config('lock_timeout', %s, true)",
                (str(max(1, int(self.lock_timeout_s * 1000))),),
            )
            if self.isolated_search_path:
                cursor.execute("SET LOCAL search_path TO pg_catalog")
                # Keep arbitrary exploration results on the server; only pull the preview bound.
                with connection.cursor(name="wenshu_explore") as bounded:
                    bounded.execute(sql)
                    return self._rows(bounded)
            cursor.execute(sql)
            return self._rows(cursor)

    def _rows(self, cursor: psycopg.Cursor | psycopg.ServerCursor) -> QueryRows:
        rows = (
            cursor.fetchmany(self.max_rows + 1)
            if cursor.description is not None or isinstance(cursor, psycopg.ServerCursor)
            else []
        )
        if cursor.description is None:
            raise ExecutionError("EXECUTION_DENIED", "业务执行器只接受返回数据的查询。")
        columns = tuple(column.name for column in cursor.description)
        return QueryRows(columns, tuple(rows[: self.max_rows]), len(rows) > self.max_rows)

    @staticmethod
    def _translate(exc: psycopg.Error) -> ExecutionError:
        """稳定错误码映射；不回显驱动原文、DSN 或 SQL。"""
        if isinstance(exc, (psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable)):
            return ExecutionError("EXECUTION_TIMEOUT", "业务查询超过时间预算。")
        if isinstance(
            exc,
            (psycopg.errors.ReadOnlySqlTransaction, psycopg.errors.InsufficientPrivilege),
        ):
            return ExecutionError("EXECUTION_DENIED", "PostgreSQL 拒绝了该操作。")
        if isinstance(exc, psycopg.OperationalError):
            return ExecutionError("EXECUTION_DB_UNAVAILABLE", "业务数据库不可用。")
        return ExecutionError("EXECUTION_FAILED", "业务查询执行失败。")
