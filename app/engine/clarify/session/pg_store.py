"""平台 PostgreSQL 澄清会话存储（ADR-0057 S1.3）：CAS 原子更新，不执行任何业务查询。"""

from collections.abc import Iterator
from contextlib import contextmanager

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine

from app.engine.clarify.session.codec import decode_state, encode_state
from app.engine.clarify.session.errors import SessionError, fail
from app.engine.clarify.session.store import check_write_version
from app.platform_db import tables as pt
from app.platform_db.engine import (
    PlatformDatabaseUnavailableError,
    PlatformSchemaNotReadyError,
    check_platform_schema_ready,
    open_platform_engine,
)
from app.platform_db.namespace import DEFAULT_NAMESPACE


class PgSessionStore:
    """``clarification_sessions`` 表的 PG 适配器，按 ``namespace`` 隔离逻辑存储。"""

    def __init__(
        self,
        target: Engine | str | None = None,
        *,
        namespace: str = DEFAULT_NAMESPACE,
    ) -> None:
        try:
            self._engine, self._owns_engine = open_platform_engine(target)
        except ValueError as exc:
            fail("INPUT_INVALID", str(exc))
        if not namespace.strip():
            fail("INPUT_INVALID", "namespace 不能为空。")
        self.namespace = namespace
        self.database_url = self._engine.url.render_as_string(hide_password=True)
        self.initialize()

    @property
    def engine(self) -> Engine:
        return self._engine

    def close(self) -> None:
        if self._owns_engine:
            self._engine.dispose()

    def initialize(self) -> None:
        try:
            check_platform_schema_ready(self._engine)
        except PlatformDatabaseUnavailableError as exc:
            raise SessionError("SESSION_STORAGE_ERROR", "平台库连接或只读检查失败。") from exc
        except PlatformSchemaNotReadyError as exc:
            fail("SCHEMA_VERSION_UNSUPPORTED", str(exc))

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sa.Connection]:
        try:
            if write:
                with self._engine.begin() as conn:
                    yield conn
            else:
                with self._engine.connect() as conn:
                    yield conn
        except SessionError:
            raise
        except sa.exc.SQLAlchemyError as exc:
            raise SessionError("SESSION_STORAGE_ERROR", "会话读写失败。") from exc

    def create(self, state) -> None:
        check_write_version(state)
        payload = encode_state(state)
        with self._connection(write=True) as conn:
            result = conn.execute(
                pg_insert(pt.clarification_sessions)
                .values(
                    namespace=self.namespace,
                    owner_key=state.owner_key,
                    session_id=state.session_id,
                    version=state.version,
                    payload=payload,
                )
                .on_conflict_do_nothing(index_elements=["namespace", "owner_key", "session_id"])
                .returning(pt.clarification_sessions.c.session_id)
            )
            inserted = result.scalar_one_or_none()
            if inserted is None:
                fail("VERSION_CONFLICT", "会话已存在。")

    def get(self, owner_key: str, session_id: str):
        with self._connection() as conn:
            row = (
                conn.execute(
                    sa.select(pt.clarification_sessions.c.version, pt.clarification_sessions.c.payload).where(
                        (pt.clarification_sessions.c.namespace == self.namespace)
                        & (pt.clarification_sessions.c.owner_key == owner_key)
                        & (pt.clarification_sessions.c.session_id == session_id)
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            fail("NOT_FOUND", "会话不存在。")
        version = row["version"]
        state = decode_state(row["payload"])
        if (state.owner_key, state.session_id, state.version) != (owner_key, session_id, version) or type(
            version
        ) is not int:
            fail("STATE_INVALID", "行标识/版本与快照不符。")
        return state

    def compare_and_swap(self, state, *, expected_version: int) -> None:
        check_write_version(state, expected_version)
        payload = encode_state(state)
        with self._connection(write=True) as conn:
            result = conn.execute(
                pt.clarification_sessions.update()
                .where(
                    (pt.clarification_sessions.c.namespace == self.namespace)
                    & (pt.clarification_sessions.c.owner_key == state.owner_key)
                    & (pt.clarification_sessions.c.session_id == state.session_id)
                    & (pt.clarification_sessions.c.version == expected_version)
                )
                .values(version=state.version, payload=payload)
            )
            if result.rowcount != 1:
                fail("VERSION_CONFLICT", "会话版本已变化。")
