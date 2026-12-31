"""跨域查询运行状态的只读汇总（B-4）：直接读各域 ``app.sqlite`` 的 ``query_run``，不改热路径、不写库。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from app.engine.audit import STATUSES


def empty_status_counts() -> dict[str, int]:
    return dict.fromkeys(sorted(STATUSES), 0)


def _empty_summary(state: str) -> dict[str, Any]:
    return {
        "state": state,
        "total_runs": 0,
        "by_status": empty_status_counts(),
        "by_route": {},
        "by_revision": {},
        "recent_runs": [],
    }


def summarize_query_runs(app_store: str | Path, *, limit: int = 20) -> dict[str, Any]:
    """只读汇总一个应用库的查询运行状态。

    - 文件不存在返回 ``missing``，有库无表返回 ``uninitialized``，绝不建库建表；
    - 锁库或文件损坏返回 ``unavailable``（不伪造 ``ok``，也不抛裸 SQLite 路径错误）；
    - 最近运行只返回非敏感字段，不含 ``owner_key``、``scope_digest`` 或 SQL 原文/哈希。
    """

    path = Path(app_store)
    if not path.is_file():
        return _empty_summary("missing")
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as db:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'query_run'"
            ).fetchone()
            if exists is None:
                return _empty_summary("uninitialized")

            total_runs = int(db.execute("SELECT COUNT(*) FROM query_run").fetchone()[0])
            by_status = empty_status_counts()
            for status, count in db.execute(
                "SELECT status, COUNT(*) FROM query_run GROUP BY status ORDER BY status"
            ).fetchall():
                by_status[str(status)] = int(count)
            by_route = {
                str(route): int(count)
                for route, count in db.execute(
                    "SELECT route, COUNT(*) FROM query_run GROUP BY route ORDER BY route"
                ).fetchall()
            }
            by_revision = {
                str(revision): int(count)
                for revision, count in db.execute(
                    "SELECT catalog_revision, COUNT(*) FROM query_run"
                    " GROUP BY catalog_revision ORDER BY COUNT(*) DESC, catalog_revision LIMIT 20"
                ).fetchall()
            }
            rows = db.execute(
                "SELECT run_id, session_id, catalog_revision, route, status, validation_codes,"
                " row_count, truncated, elapsed_ms, note, sql_digest"
                " FROM query_run ORDER BY run_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    except sqlite3.Error:
        return _empty_summary("unavailable")

    recent_runs: list[dict[str, Any]] = []
    for row in rows:
        try:
            codes = json.loads(row[5]) if row[5] else []
        except ValueError:
            codes = []
        recent_runs.append(
            {
                "run_id": int(row[0]),
                "session_id": str(row[1]),
                "catalog_revision": str(row[2]),
                "route": str(row[3]),
                "status": str(row[4]),
                "validation_codes": [str(code) for code in codes] if isinstance(codes, list) else [],
                "row_count": int(row[6]),
                "truncated": bool(row[7]),
                "elapsed_ms": int(row[8]),
                "note": str(row[9] or ""),
                "has_sql_digest": bool(row[10]),
            }
        )
    return {
        "state": "ok",
        "total_runs": total_runs,
        "by_status": by_status,
        "by_route": by_route,
        "by_revision": by_revision,
        "recent_runs": recent_runs,
    }
