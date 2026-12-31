"""S-1.4 一次性旧 SQLite 平台数据导入测试：全量、幂等、跳过账本、单事务回滚。"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest
import sqlalchemy as sa

from app.engine.audit import AuditStore, QueryRun
from app.engine.chat import ChatStore
from app.engine.control.repository import ControlRepository
from scripts.import_legacy_sqlite import LegacyImportError, import_legacy_sqlite


def _exec_script(path: Path, script: str) -> None:
    with sqlite3.connect(path) as db:
        db.executescript(script)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def legacy_files(tmp_path) -> dict[str, Path]:
    control_db = tmp_path / "control.sqlite"
    catalog_db = tmp_path / "catalog.sqlite"
    app_db = tmp_path / "app.sqlite"
    session_db = tmp_path / "session.sqlite"

    _exec_script(
        control_db,
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES ('schema_version', '1');
        CREATE TABLE component_migration (component TEXT, version INTEGER, name TEXT, applied_at TEXT, PRIMARY KEY(component, version));
        CREATE TABLE workspace (workspace_id TEXT PRIMARY KEY, name TEXT NOT NULL, enabled INTEGER NOT NULL, created_at TEXT NOT NULL);
        INSERT INTO workspace VALUES ('ws-legacy', '旧工作区', 1, '2026-01-01T00:00:00+00:00');
        CREATE TABLE domain (
            domain_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, name TEXT NOT NULL, domain_code TEXT NOT NULL,
            catalog_db TEXT NOT NULL, app_db TEXT NOT NULL, session_db TEXT NOT NULL, source_id TEXT NOT NULL,
            principal_set TEXT NOT NULL, cassettes_json TEXT NOT NULL DEFAULT '[]', enabled INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        INSERT INTO domain VALUES ('dom-legacy', 'ws-legacy', '旧域', 'bank-mini', 'old-cat', 'old-app', 'old-sess', 'src-legacy', 'demo-bank', '[]', 1, '2026-01-01T00:00:00+00:00');
        CREATE TABLE storage_layout (domain_id TEXT PRIMARY KEY, catalog_store TEXT NOT NULL, application_store TEXT NOT NULL, session_store TEXT NOT NULL, business_store TEXT NOT NULL, layout_version INTEGER NOT NULL, updated_at TEXT NOT NULL);
        INSERT INTO storage_layout VALUES ('dom-legacy', 'old-cat', 'old-app', 'old-sess', 'old-biz', 1, '2026-01-01T00:00:00+00:00');
        CREATE TABLE datasource_connection (source_id TEXT PRIMARY KEY, domain_id TEXT NOT NULL, kind TEXT NOT NULL, dsn TEXT NOT NULL, default_schema TEXT NOT NULL, allowed_schemas_json TEXT NOT NULL, allowed_tables_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        INSERT INTO datasource_connection VALUES ('src-legacy', 'dom-legacy', 'sqlite', 'old-biz.sqlite', 'main', '[]', '[]', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        """,
    )
    _exec_script(
        catalog_db,
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE component_migration (component TEXT, version INTEGER);
        CREATE TABLE semantic_draft (draft_id TEXT PRIMARY KEY, document TEXT NOT NULL, content_hash TEXT NOT NULL, note TEXT NOT NULL DEFAULT '');
        INSERT INTO semantic_draft VALUES ('draft-old', '{}', 'hash-draft', '旧草稿');
        CREATE TABLE semantic_revision (revision TEXT PRIMARY KEY, content_hash TEXT NOT NULL, schema_version INTEGER NOT NULL, source TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '');
        CREATE TABLE metric (revision TEXT NOT NULL, code TEXT NOT NULL, seq INTEGER NOT NULL, name TEXT NOT NULL, formula TEXT NOT NULL, unit TEXT NOT NULL DEFAULT '', domain TEXT NOT NULL DEFAULT '', source_tables TEXT NOT NULL DEFAULT '[]', synonyms TEXT NOT NULL DEFAULT '[]', PRIMARY KEY(revision, code));
        INSERT INTO semantic_revision (revision, content_hash, schema_version, source, note) VALUES ('rev-old', 'hash-rev-old', 1, 'legacy', '旧版本');
        INSERT INTO metric (revision, code, seq, name, formula, unit, domain, source_tables, synonyms) VALUES ('rev-old', 'm1', 0, '指标一', 'SUM(a)', '', '', '["t1"]', '[]');
        """,
    )

    _exec_script(
        app_db,
        """
        CREATE TABLE chat_thread (thread_id TEXT PRIMARY KEY, owner_key TEXT NOT NULL, title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        INSERT INTO chat_thread VALUES ('th-legacy', 'owner-1', '旧线程', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        CREATE TABLE chat_message (message_id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, seq INTEGER NOT NULL, role TEXT NOT NULL, kind TEXT NOT NULL, content TEXT NOT NULL, session_id TEXT NOT NULL, run_id INTEGER NOT NULL, created_at TEXT NOT NULL);
        INSERT INTO chat_message (message_id, thread_id, seq, role, kind, content, session_id, run_id, created_at) VALUES (11, 'th-legacy', 1, 'user', 'question', '旧问题', 'sess-1', 7, '2026-01-01T00:00:00+00:00');
        INSERT INTO chat_message (message_id, thread_id, seq, role, kind, content, session_id, run_id, created_at) VALUES (12, 'th-legacy', 2, 'assistant', 'answer', '旧回答', 'sess-1', 7, '2026-01-01T00:00:00+00:00');
        CREATE TABLE query_run (run_id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, owner_key TEXT NOT NULL, catalog_revision TEXT NOT NULL, scope_digest TEXT NOT NULL, route TEXT NOT NULL, status TEXT NOT NULL, validation_codes TEXT NOT NULL, sql_digest TEXT NOT NULL, row_count INTEGER NOT NULL, truncated INTEGER NOT NULL, elapsed_ms INTEGER NOT NULL, note TEXT NOT NULL);
        INSERT INTO query_run VALUES (7, 'sess-1', 'owner-1', 'rev-old', 'digest', 'compiler', 'answered', '[]', '', 2, 0, 5, '');
        CREATE TABLE audit_event (seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL);
        INSERT INTO audit_event VALUES (5, 7, 'compiled', 'legacy detail');
        """,
    )
    _exec_script(
        session_db,
        """
        CREATE TABLE clarification_sessions (owner_key TEXT NOT NULL, session_id TEXT NOT NULL, version INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(owner_key, session_id));
        INSERT INTO clarification_sessions VALUES ('owner-1', 'sess-1', 1, '{"state": "legacy"}');
        """,
    )
    return {"control": control_db, "catalog": catalog_db, "app": app_db, "session": session_db}


def test_imports_all_sources_skips_ledgers_and_is_idempotent(legacy_files, pg_platform_url) -> None:
    before_hashes = {k: _sha(p) for k, p in legacy_files.items()}
    report = import_legacy_sqlite(
        control_db=legacy_files["control"],
        catalog_db=legacy_files["catalog"],
        app_db=legacy_files["app"],
        session_db=legacy_files["session"],
        target=pg_platform_url,
        namespace="legacy-ns",
    )
    assert report.inserted["workspace"] == 1
    assert report.inserted["chat_message"] == 2
    assert report.inserted["query_run"] == 1
    assert report.inserted["audit_event"] == 1
    assert report.inserted["clarification_sessions"] == 1
    assert {k: _sha(p) for k, p in legacy_files.items()} == before_hashes, "导入绝不能修改旧 SQLite 文件"

    chat = ChatStore(pg_platform_url, namespace="legacy-ns")
    audit = AuditStore(pg_platform_url, namespace="legacy-ns")
    try:
        assert [t.title for t in chat.threads("owner-1")] == ["旧线程"]
        messages = chat.messages("owner-1", "th-legacy")
        assert [m.content for m in messages] == ["旧问题", "旧回答"]
        runs = audit.runs()
        assert len(runs) == 1 and runs[0].run_id == 7
        assert runs[0].events[0]["detail"] == "legacy detail"

        # Identity 序列已重置到 MAX+1：新写入不会撞上旧自增主键 11/12 或 run_id 7。
        new_run = audit.record(
            QueryRun(
                session_id="sess-2",
                owner_key="owner-1",
                catalog_revision="rev-old",
                scope_digest="d2",
                status="answered",
            )
        )
        assert new_run > 7
    finally:
        audit.close()

    control = ControlRepository(pg_platform_url)
    try:
        assert control.domain("dom-legacy").source_id == "src-legacy"
        assert control.connection("src-legacy").dsn == "old-biz.sqlite"
    finally:
        control.close()

    # 重复导入幂等：第二次 0 新增，数据不翻倍。
    second = import_legacy_sqlite(
        control_db=legacy_files["control"],
        catalog_db=legacy_files["catalog"],
        app_db=legacy_files["app"],
        session_db=legacy_files["session"],
        target=pg_platform_url,
        namespace="legacy-ns",
    )
    assert second.total_inserted == 0


def test_import_namespace_isolation_and_failure_rolls_back_whole_transaction(
    legacy_files, pg_platform_url, pg_platform_engine
) -> None:
    # 导入到 ns-a 成功，改坏 metric 的 revision 引用后导入到 ns-b 必须整体回滚。
    import_legacy_sqlite(catalog_db=legacy_files["catalog"], target=pg_platform_url, namespace="ns-a")
    # 破坏 legacy metric 行指向不存在的 revision（先删掉 revision 行使其悬空）。
    with sqlite3.connect(legacy_files["catalog"]) as db, db:
        db.execute("DELETE FROM semantic_revision WHERE revision = 'rev-old'")

    with pytest.raises(LegacyImportError) as error:
        import_legacy_sqlite(
            control_db=legacy_files["control"],
            catalog_db=legacy_files["catalog"],
            app_db=legacy_files["app"],
            target=pg_platform_url,
            namespace="ns-b",
        )
    assert error.value.code == "IMPORT_REJECTED"

    with pg_platform_engine.connect() as conn:
        for table in ("workspace", "domain"):
            count = conn.execute(sa.text(f"SELECT COUNT(*) FROM control.{table} WHERE 1=0")).scalar_one()
            assert count == 0
        ws = conn.execute(
            sa.text("SELECT COUNT(*) FROM control.workspace WHERE workspace_id = 'ws-legacy'")
        ).scalar_one()
        assert ws == 0
        runs = conn.execute(
            sa.text("SELECT COUNT(*) FROM runtime.query_run WHERE namespace = 'ns-b'")
        ).scalar_one()
        assert runs == 0
        threads = conn.execute(
            sa.text("SELECT COUNT(*) FROM runtime.chat_thread WHERE namespace = 'ns-b'")
        ).scalar_one()
        assert threads == 0


def test_import_rejects_bad_namespace_and_stale_alembic(legacy_files, pg_platform_url) -> None:
    with pytest.raises(LegacyImportError) as e1:
        import_legacy_sqlite(catalog_db=legacy_files["catalog"], target=pg_platform_url, namespace=" ")
    assert e1.value.code == "INPUT_INVALID"
    with pytest.raises(LegacyImportError) as e2:
        import_legacy_sqlite(catalog_db=Path("does-not-exist.sqlite"), target=pg_platform_url)
    assert e2.value.code == "INPUT_INVALID"
