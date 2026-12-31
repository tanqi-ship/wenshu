"""聊天线程与消息存储（M7a 定义；S-1.3 起落平台 PostgreSQL ``runtime`` schema，ADR-0057）。

与澄清会话是**两层**：一个线程容纳多次提问，每次提问在线程下创建一个现有的澄清会话。
本模块只负责线程、消息和列表。

**不存结果数据行。** 消息保存问题原文、澄清问句和结果摘要（状态、行数、列名），
数据行只在当次响应里返回。重开会话能恢复对话轨迹与"出了多少行"，要再看数据就重新提问。

线程按 ``namespace``（逻辑存储命名空间）与 ``owner_key`` 双重隔离。
跨 owner 或跨命名空间读取一律报 ``NOT_FOUND``，不透露该线程是否存在。
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, NoReturn

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine

from app.platform_db import tables as pt
from app.platform_db.engine import (
    PlatformDatabaseUnavailableError,
    PlatformSchemaNotReadyError,
    check_platform_schema_ready,
    open_platform_engine,
)
from app.platform_db.namespace import DEFAULT_NAMESPACE

ROLES = frozenset({"user", "assistant"})
# question=用户提问；clarification=系统追问；answer=出数摘要；rejection=拒答；error=技术失败
KINDS = frozenset({"question", "clarification", "answer", "rejection", "error"})


class ChatError(Exception):
    """聊天存储失败。`code` 是可编程判定的错误码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _fail(code: str, message: str) -> NoReturn:
    raise ChatError(code, message)


def _now() -> str:
    """UTC ISO 时间戳，只用于展示；活跃排序用全局单调的 message_id。"""
    return datetime.now(UTC).isoformat(timespec="microseconds")


def title_from(question: str, limit: int = 40) -> str:
    """线程标题取首次提问的前若干字符；换行压成空格，避免列表里出现断行。"""
    flat = " ".join(question.split())
    return flat[:limit] if flat else "新会话"


@dataclass(frozen=True, slots=True)
class ChatThread:
    thread_id: str
    owner_key: str
    title: str
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class ChatMessage:
    message_id: int
    thread_id: str
    seq: int
    role: str
    kind: str
    content: str
    created_at: str
    # 关联澄清会话与审计记录，把「对话 - 澄清 - 出数」串成一条可查的链。
    session_id: str = ""
    run_id: int = 0


class ChatStore:
    """平台 PostgreSQL ``runtime`` schema 的聊天仓储。

    ``target`` 接受平台 ``Engine``（调用方管理生命周期）、PG URL 或 None（默认环境变量/本地地址）。
    建表与迁移只由 Alembic 完成；``initialize()`` 仅做只读版本门禁，绝不自动建表。
    """

    def __init__(
        self,
        target: Engine | str | None = None,
        *,
        namespace: str = DEFAULT_NAMESPACE,
    ) -> None:
        try:
            self._engine, self._owns_engine = open_platform_engine(target)
        except ValueError as exc:
            _fail("INPUT_INVALID", str(exc))
        if not namespace.strip():
            _fail("INPUT_INVALID", "namespace 不能为空。")
        self.namespace = namespace
        self.database_url = self._engine.url.render_as_string(hide_password=True)

    @property
    def engine(self) -> Engine:
        return self._engine

    def close(self) -> None:
        if self._owns_engine:
            self._engine.dispose()

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sa.Connection]:
        try:
            if write:
                with self._engine.begin() as conn:
                    yield conn
            else:
                with self._engine.connect() as conn:
                    yield conn
        except ChatError:
            raise
        except sa.exc.SQLAlchemyError as exc:
            raise ChatError("CHAT_STORAGE_ERROR", "聊天库读写失败。") from exc

    def initialize(self) -> None:
        """只读校验平台 Alembic 版本；不建表、不写数据，重复执行幂等。"""
        try:
            check_platform_schema_ready(self._engine)
        except PlatformDatabaseUnavailableError as exc:
            raise ChatError("CHAT_STORAGE_ERROR", "平台库连接或只读检查失败。") from exc
        except PlatformSchemaNotReadyError as exc:
            raise ChatError("SCHEMA_VERSION_UNSUPPORTED", str(exc)) from exc

    @staticmethod
    def _thread_from_row(row: Mapping[str, Any]) -> ChatThread:
        return ChatThread(
            row["thread_id"], row["owner_key"], row["title"], row["created_at"], row["updated_at"]
        )

    def _read_row(
        self, conn: sa.Connection, owner_key: str, thread_id: str, *, lock: bool = False
    ) -> Mapping[str, Any]:
        stmt = sa.select(pt.chat_thread).where(
            (pt.chat_thread.c.namespace == self.namespace)
            & (pt.chat_thread.c.owner_key == owner_key)
            & (pt.chat_thread.c.thread_id == thread_id)
        )
        if lock:
            stmt = stmt.with_for_update()
        row = conn.execute(stmt).mappings().first()
        if row is None:
            _fail("NOT_FOUND", "会话不存在。")
        return row

    def create_thread(self, owner_key: str, thread_id: str, *, title: str = "") -> ChatThread:
        if not owner_key.strip() or not thread_id.strip():
            _fail("INPUT_INVALID", "owner_key 与 thread_id 不能为空。")
        stamp = _now()
        thread = ChatThread(thread_id, owner_key, title.strip() or "新会话", stamp, stamp)
        with self._connection(write=True) as conn:
            stmt = (
                pg_insert(pt.chat_thread)
                .values(
                    thread_id=thread.thread_id,
                    owner_key=owner_key,
                    title=thread.title,
                    created_at=stamp,
                    updated_at=stamp,
                    namespace=self.namespace,
                )
                .on_conflict_do_nothing(index_elements=["thread_id"])
                .returning(pt.chat_thread.c.thread_id)
            )
            inserted = conn.execute(stmt).scalar_one_or_none()
            if inserted is None:
                _fail("THREAD_EXISTS", f"线程 {thread_id} 已存在。")
        return thread

    def get_thread(self, owner_key: str, thread_id: str) -> ChatThread:
        with self._connection() as conn:
            return self._thread_from_row(self._read_row(conn, owner_key, thread_id))

    def threads(self, owner_key: str) -> tuple[ChatThread, ...]:
        """本人的线程（限本命名空间），最近活跃在前。"""
        last_msg = (
            sa.select(
                pt.chat_message.c.thread_id,
                sa.func.max(pt.chat_message.c.message_id).label("last_id"),
            )
            .group_by(pt.chat_message.c.thread_id)
            .subquery()
        )
        stmt = (
            sa.select(pt.chat_thread)
            .outerjoin(last_msg, last_msg.c.thread_id == pt.chat_thread.c.thread_id)
            .where((pt.chat_thread.c.namespace == self.namespace) & (pt.chat_thread.c.owner_key == owner_key))
            .order_by(
                sa.func.coalesce(last_msg.c.last_id, 0).desc(),
                pt.chat_thread.c.created_at.desc(),
                pt.chat_thread.c.thread_id,
            )
        )
        with self._connection() as conn:
            rows = conn.execute(stmt).mappings().all()
        return tuple(self._thread_from_row(row) for row in rows)

    def append(
        self,
        owner_key: str,
        thread_id: str,
        *,
        role: str,
        kind: str,
        content: str,
        session_id: str = "",
        run_id: int = 0,
    ) -> ChatMessage:
        """追加一条消息并推进线程活跃时间。seq 在同一事务内取最大值加一。"""
        if role not in ROLES:
            _fail("MESSAGE_INVALID", f"未知消息角色 {role!r}。")
        if kind not in KINDS:
            _fail("MESSAGE_INVALID", f"未知消息类型 {kind!r}。")
        if not content.strip():
            _fail("MESSAGE_INVALID", "消息内容不能为空。")
        if type(run_id) is not int or run_id < 0:
            _fail("MESSAGE_INVALID", "run_id 必须是非负整数。")
        stamp = _now()
        with self._connection(write=True) as conn:
            # 行级 FOR UPDATE 锁串行化同一线程的并发 append，避免 MAX(seq)+1 竞争。
            self._read_row(conn, owner_key, thread_id, lock=True)
            seq = int(
                conn.execute(
                    sa.select(sa.func.coalesce(sa.func.max(pt.chat_message.c.seq), 0) + 1).where(
                        pt.chat_message.c.thread_id == thread_id
                    )
                ).scalar_one()
            )
            message_id = conn.execute(
                pt.chat_message.insert()
                .values(
                    thread_id=thread_id,
                    seq=seq,
                    role=role,
                    kind=kind,
                    content=content,
                    session_id=session_id,
                    run_id=run_id,
                    created_at=stamp,
                )
                .returning(pt.chat_message.c.message_id)
            ).scalar_one()
            conn.execute(
                pt.chat_thread.update()
                .where(
                    (pt.chat_thread.c.namespace == self.namespace) & (pt.chat_thread.c.thread_id == thread_id)
                )
                .values(updated_at=stamp)
            )
        return ChatMessage(int(message_id), thread_id, seq, role, kind, content, stamp, session_id, run_id)

    def messages(self, owner_key: str, thread_id: str) -> tuple[ChatMessage, ...]:
        with self._connection() as conn:
            self._read_row(conn, owner_key, thread_id)
            rows = (
                conn.execute(
                    sa.select(pt.chat_message)
                    .where(pt.chat_message.c.thread_id == thread_id)
                    .order_by(pt.chat_message.c.seq)
                )
                .mappings()
                .all()
            )
        return tuple(
            ChatMessage(
                row["message_id"],
                row["thread_id"],
                row["seq"],
                row["role"],
                row["kind"],
                row["content"],
                row["created_at"],
                row["session_id"],
                row["run_id"],
            )
            for row in rows
        )

    def rename(self, owner_key: str, thread_id: str, title: str) -> None:
        if not title.strip():
            _fail("INPUT_INVALID", "标题不能为空。")
        with self._connection(write=True) as conn:
            self._read_row(conn, owner_key, thread_id)
            conn.execute(
                pt.chat_thread.update()
                .where(
                    (pt.chat_thread.c.namespace == self.namespace)
                    & (pt.chat_thread.c.owner_key == owner_key)
                    & (pt.chat_thread.c.thread_id == thread_id)
                )
                .values(title=title.strip())
            )
