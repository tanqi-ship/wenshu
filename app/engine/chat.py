"""聊天线程与消息存储（M7a）。

与澄清会话是**两层**：一个线程容纳多次提问，每次提问在线程下创建一个现有的澄清会话。
澄清状态机、codec 和 CAS 一行不改，本模块只负责线程、消息和列表。

**不存结果数据行。** 消息保存问题原文、澄清问句和结果摘要（状态、行数、列名），
数据行只在当次响应里返回。理由与审计库相同：把业务数值写进本地库等于把权限内的
明细复制一份到不受 Scope 约束的地方。重开会话能恢复对话轨迹与"出了多少行"，
要再看数据就重新提问。

线程按 `owner_key` 隔离。跨 owner 读取一律报 NOT_FOUND，不透露该线程是否存在。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.engine.migration import (
    ComponentSpec,
    MigrationError,
    MigrationStep,
    meta_version_reader,
    run_migrations,
    split_statements,
)

SCHEMA_VERSION = 1
# 共用 app.sqlite 时 meta 表也共用，所以版本 key 必须带模块前缀；
# 否则审计与聊天会互相误判对方的 schema 版本。
_META_KEY = "chat_schema_version"

ROLES = frozenset({"user", "assistant"})
# question=用户提问；clarification=系统追问；answer=出数摘要；rejection=拒答；error=技术失败
KINDS = frozenset({"question", "clarification", "answer", "rejection", "error"})

_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_thread (
    thread_id  TEXT PRIMARY KEY,
    owner_key  TEXT NOT NULL,
    title      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_chat_thread_owner
    ON chat_thread (owner_key, updated_at DESC);
CREATE TABLE IF NOT EXISTS chat_message (
    message_id INTEGER PRIMARY KEY,
    thread_id  TEXT    NOT NULL REFERENCES chat_thread (thread_id),
    seq        INTEGER NOT NULL,
    role       TEXT    NOT NULL,
    kind       TEXT    NOT NULL,
    content    TEXT    NOT NULL,
    session_id TEXT    NOT NULL DEFAULT '',
    run_id     INTEGER NOT NULL DEFAULT 0,
    created_at TEXT    NOT NULL,
    UNIQUE (thread_id, seq)
);
"""
CHAT_MIGRATION_SPEC = ComponentSpec(
    name="app.chat",
    target_version=SCHEMA_VERSION,
    steps=(MigrationStep(1, "chat_tables", statements=split_statements(_DDL)),),
    detect_version=meta_version_reader(_META_KEY),
    meta_key=_META_KEY,
)


class ChatError(Exception):
    """聊天存储失败。`code` 是可编程判定的错误码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _fail(code: str, message: str) -> None:
    raise ChatError(code, message)


def _now() -> str:
    """UTC ISO 时间戳，只用于展示。

    **不拿它做活跃排序**：Windows 上 `datetime.now()` 的实际精度约 1ms，微秒位看上去
    有值但两次调用可能完全相同，排序会退化成按 thread_id 而不是真实活跃度。
    活跃顺序改用全局单调的 message_id。
    """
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


class SqliteChatStore:
    """本地聊天库。与审计库可以是同一个 app.sqlite 文件，表名不冲突。"""

    def __init__(self, path: str | Path) -> None:
        if str(path) == ":memory:":
            _fail("INPUT_INVALID", "聊天库需要文件路径。")
        self.path = Path(path)

    @contextmanager
    def _connection(self, *, write: bool = False):
        """开连接并统一翻译 SQLite 异常；write=True 时包事务。"""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=5.0)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys = ON")
                if write:
                    with db:
                        yield db
                else:
                    yield db
        except sqlite3.Error as exc:
            raise ChatError("CHAT_STORAGE_ERROR", "聊天库读写失败。") from exc

    def initialize(self) -> None:
        """建表并写 schema 版本；重复执行是 no-op，版本不同则拒绝。"""
        with self._connection() as db:
            try:
                run_migrations(db, CHAT_MIGRATION_SPEC)
            except MigrationError as exc:
                if exc.code == "SCHEMA_VERSION_UNSUPPORTED":
                    _fail(exc.code, f"聊天库 schema 版本不受支持：{exc}")
                raise ChatError("CHAT_STORAGE_ERROR", "聊天库读写失败。") from exc

    def create_thread(self, owner_key: str, thread_id: str, *, title: str = "") -> ChatThread:
        if not owner_key.strip() or not thread_id.strip():
            _fail("INPUT_INVALID", "owner_key 与 thread_id 不能为空。")
        stamp = _now()
        thread = ChatThread(thread_id, owner_key, title.strip() or "新会话", stamp, stamp)
        with self._connection(write=True) as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO chat_thread"
                " (thread_id, owner_key, title, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (thread.thread_id, owner_key, thread.title, stamp, stamp),
            )
            if cursor.rowcount != 1:
                _fail("THREAD_EXISTS", f"线程 {thread_id} 已存在。")
        return thread

    @staticmethod
    def _read_thread(db: sqlite3.Connection, owner_key: str, thread_id: str) -> ChatThread:
        row = db.execute(
            "SELECT * FROM chat_thread WHERE owner_key = ? AND thread_id = ?",
            (owner_key, thread_id),
        ).fetchone()
        if row is None:
            # 不区分「不存在」与「属于别人」，避免泄露他人线程的存在性。
            _fail("NOT_FOUND", "会话不存在。")
        return ChatThread(
            row["thread_id"], row["owner_key"], row["title"], row["created_at"], row["updated_at"]
        )

    def get_thread(self, owner_key: str, thread_id: str) -> ChatThread:
        with self._connection() as db:
            return self._read_thread(db, owner_key, thread_id)

    def threads(self, owner_key: str) -> tuple[ChatThread, ...]:
        """本人的线程，最近活跃在前。

        活跃度用线程内最大的 message_id（全局单调），而不是时间戳；还没消息的线程
        排在后面，同刻创建时按 thread_id 兜底，保证顺序确定。
        """
        with self._connection() as db:
            rows = db.execute(
                "SELECT t.* FROM chat_thread t"
                " LEFT JOIN (SELECT thread_id, MAX(message_id) AS last_id FROM chat_message"
                "            GROUP BY thread_id) m ON m.thread_id = t.thread_id"
                " WHERE t.owner_key = ?"
                " ORDER BY COALESCE(m.last_id, 0) DESC, t.created_at DESC, t.thread_id",
                (owner_key,),
            ).fetchall()
        return tuple(
            ChatThread(
                row["thread_id"],
                row["owner_key"],
                row["title"],
                row["created_at"],
                row["updated_at"],
            )
            for row in rows
        )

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
        # 归属校验与写入在同一事务里，不开第二个连接。
        with self._connection(write=True) as db:
            self._read_thread(db, owner_key, thread_id)
            row = db.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM chat_message WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            seq = row[0]
            cursor = db.execute(
                "INSERT INTO chat_message"
                " (thread_id, seq, role, kind, content, session_id, run_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (thread_id, seq, role, kind, content, session_id, run_id, stamp),
            )
            db.execute("UPDATE chat_thread SET updated_at = ? WHERE thread_id = ?", (stamp, thread_id))
        return ChatMessage(
            int(cursor.lastrowid), thread_id, seq, role, kind, content, stamp, session_id, run_id
        )

    def messages(self, owner_key: str, thread_id: str) -> tuple[ChatMessage, ...]:
        with self._connection() as db:
            self._read_thread(db, owner_key, thread_id)
            rows = db.execute(
                "SELECT * FROM chat_message WHERE thread_id = ? ORDER BY seq", (thread_id,)
            ).fetchall()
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
        with self._connection(write=True) as db:
            self._read_thread(db, owner_key, thread_id)
            db.execute(
                "UPDATE chat_thread SET title = ? WHERE owner_key = ? AND thread_id = ?",
                (title.strip(), owner_key, thread_id),
            )
