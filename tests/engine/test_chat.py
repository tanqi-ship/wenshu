"""聊天线程与消息存储（M7a 批次 1）。

重点：owner 隔离（跨 owner 与不存在同码，不泄露存在性）、消息顺序与关联、
列表按真实活跃排序，以及与审计库共用一个文件时 schema 版本互不干扰。
"""

from __future__ import annotations

import sqlite3

import pytest

from app.engine.audit import QueryRun, SqliteAuditStore
from app.engine.chat import (
    ChatError,
    SqliteChatStore,
    title_from,
)

OWNER = "branch-b001"
OTHER = "branch-b002"


@pytest.fixture
def store(tmp_path) -> SqliteChatStore:
    chat = SqliteChatStore(tmp_path / "app.sqlite")
    chat.initialize()
    return chat


def _thread(store, thread_id="t-1", owner=OWNER, title="存款余额"):
    return store.create_thread(owner, thread_id, title=title)


# --- 初始化与共用文件 -------------------------------------------------------


def test_initialize_is_idempotent(store) -> None:
    _thread(store)
    store.initialize()
    assert [t.thread_id for t in store.threads(OWNER)] == ["t-1"]


def test_schema_version_mismatch_is_rejected(store) -> None:
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE meta SET value = '99' WHERE key = 'chat_schema_version'")
    with pytest.raises(ChatError) as error:
        store.initialize()
    assert error.value.code == "SCHEMA_VERSION_UNSUPPORTED"


def test_chat_and_audit_share_one_file_without_version_clash(tmp_path) -> None:
    """两者共用 app.sqlite 与 meta 表；版本 key 不带模块前缀就会互相误判。"""
    path = tmp_path / "app.sqlite"
    chat = SqliteChatStore(path)
    audit = SqliteAuditStore(path)
    chat.initialize()
    audit.initialize()
    chat.initialize()
    audit.initialize()
    _thread(chat)
    run_id = audit.record(QueryRun("s1", OWNER, "bank-mini-v1", "d" * 64, "answered"))
    chat.append(OWNER, "t-1", role="assistant", kind="answer", content="1 行", run_id=run_id)
    assert chat.messages(OWNER, "t-1")[0].run_id == run_id
    assert len(audit.runs()) == 1
    with sqlite3.connect(path) as db:
        keys = {row[0] for row in db.execute("SELECT key FROM meta")}
    assert keys == {"chat_schema_version", "audit_schema_version"}


def test_memory_path_is_rejected() -> None:
    with pytest.raises(ChatError) as error:
        SqliteChatStore(":memory:")
    assert error.value.code == "INPUT_INVALID"


def test_corrupt_file_reports_storage_error(tmp_path) -> None:
    path = tmp_path / "broken.sqlite"
    path.write_bytes(b"this is not a database")
    with pytest.raises(ChatError) as error:
        SqliteChatStore(path).initialize()
    assert error.value.code == "CHAT_STORAGE_ERROR"


# --- 线程与归属 -------------------------------------------------------------


def test_create_thread_defaults_title(store) -> None:
    thread = store.create_thread(OWNER, "t-1", title="  ")
    assert thread.title == "新会话"
    assert thread.created_at == thread.updated_at


def test_duplicate_thread_is_rejected(store) -> None:
    _thread(store)
    with pytest.raises(ChatError) as error:
        _thread(store)
    assert error.value.code == "THREAD_EXISTS"


def test_blank_identifiers_are_rejected(store) -> None:
    with pytest.raises(ChatError) as error:
        store.create_thread("", "t-1")
    assert error.value.code == "INPUT_INVALID"


def test_threads_only_returns_own(store) -> None:
    _thread(store, "mine")
    _thread(store, "theirs", owner=OTHER)
    assert [t.thread_id for t in store.threads(OWNER)] == ["mine"]
    assert [t.thread_id for t in store.threads(OTHER)] == ["theirs"]
    assert store.threads("nobody") == ()


def test_threads_are_ordered_by_real_activity(store) -> None:
    _thread(store, "older")
    _thread(store, "newer")
    store.append(OWNER, "older", role="user", kind="question", content="再问一句")
    assert [t.thread_id for t in store.threads(OWNER)] == ["older", "newer"]


@pytest.mark.parametrize("action", ["get", "messages", "append", "rename"])
def test_cross_owner_is_indistinguishable_from_missing(store, action) -> None:
    """跨 owner 与真的不存在必须同码同文案，否则可以探测他人会话是否存在。"""
    _thread(store, "theirs", owner=OTHER)

    def attempt(owner, thread_id):
        if action == "get":
            return store.get_thread(owner, thread_id)
        if action == "messages":
            return store.messages(owner, thread_id)
        if action == "append":
            return store.append(owner, thread_id, role="user", kind="question", content="x")
        return store.rename(owner, thread_id, "改标题")

    codes = []
    for owner, thread_id in ((OWNER, "theirs"), (OWNER, "does-not-exist")):
        with pytest.raises(ChatError) as error:
            attempt(owner, thread_id)
        codes.append((error.value.code, str(error.value)))
    assert codes[0] == codes[1]
    assert codes[0][0] == "NOT_FOUND"


# --- 消息 -------------------------------------------------------------------


def test_messages_keep_order_and_links(store) -> None:
    _thread(store)
    store.append(OWNER, "t-1", role="user", kind="question", content="存款余额多少", session_id="s1")
    store.append(
        OWNER, "t-1", role="assistant", kind="clarification", content="请问哪个机构", session_id="s1"
    )
    store.append(OWNER, "t-1", role="assistant", kind="answer", content="1 行", session_id="s1", run_id=7)
    messages = store.messages(OWNER, "t-1")
    assert [m.seq for m in messages] == [1, 2, 3]
    assert [m.kind for m in messages] == ["question", "clarification", "answer"]
    assert {m.session_id for m in messages} == {"s1"}
    assert messages[-1].run_id == 7
    assert messages[0].run_id == 0


def test_seq_is_per_thread(store) -> None:
    _thread(store, "a")
    _thread(store, "b")
    store.append(OWNER, "a", role="user", kind="question", content="第一句")
    store.append(OWNER, "b", role="user", kind="question", content="另一线程第一句")
    assert store.messages(OWNER, "b")[0].seq == 1


def test_empty_thread_has_no_messages(store) -> None:
    _thread(store)
    assert store.messages(OWNER, "t-1") == ()


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"role": "system", "kind": "question", "content": "x"}, "MESSAGE_INVALID"),
        ({"role": "user", "kind": "sql", "content": "x"}, "MESSAGE_INVALID"),
        ({"role": "user", "kind": "question", "content": "  "}, "MESSAGE_INVALID"),
        ({"role": "user", "kind": "question", "content": "x", "run_id": -1}, "MESSAGE_INVALID"),
        ({"role": "user", "kind": "question", "content": "x", "run_id": True}, "MESSAGE_INVALID"),
    ],
)
def test_invalid_message_is_rejected(store, kwargs, code) -> None:
    _thread(store)
    with pytest.raises(ChatError) as error:
        store.append(OWNER, "t-1", **kwargs)
    assert error.value.code == code
    assert store.messages(OWNER, "t-1") == ()


def test_append_never_moves_activity_backwards(store) -> None:
    """时间戳只能不倒退。不能断言严格变大：Windows 上时钟精度约 1ms，
    两次写入可能拿到同一时间戳；真实活跃顺序由列表排序（message_id）保证。
    """
    thread = _thread(store)
    store.append(OWNER, "t-1", role="user", kind="question", content="再问")
    after = store.get_thread(OWNER, "t-1")
    assert after.updated_at >= thread.updated_at
    assert after.created_at == thread.created_at


def test_rename(store) -> None:
    _thread(store)
    store.rename(OWNER, "t-1", "  新的标题  ")
    assert store.get_thread(OWNER, "t-1").title == "新的标题"
    with pytest.raises(ChatError) as error:
        store.rename(OWNER, "t-1", "   ")
    assert error.value.code == "INPUT_INVALID"


# --- 标题 -------------------------------------------------------------------


def test_title_flattens_newlines_and_truncates() -> None:
    assert title_from("各机构\n存款余额\t多少") == "各机构 存款余额 多少"
    assert title_from("很长的问题" * 20, limit=10) == "很长的问题很长的问题"
    assert title_from("   ") == "新会话"
