"""查询运行状态的只读汇总（B-4；S-1.3 起读平台 PG ``runtime.query_run``，只读不写库）。"""

from __future__ import annotations

import json
from typing import Any

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.engine.audit import STATUSES
from app.platform_db import tables as pt
from app.platform_db.engine import open_platform_engine
from app.platform_db.namespace import DEFAULT_NAMESPACE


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


def summarize_query_runs(
    target: Engine | str,
    *,
    namespace: str = DEFAULT_NAMESPACE,
    limit: int = 20,
) -> dict[str, Any]:
    """只读汇总平台 PG 中某个逻辑命名空间的查询运行状态。

    - 表不存在（非 Alembic 结构）返回 ``uninitialized``，绝不建表；
    - 连接或查询失败返回 ``unavailable``（不伪造 ``ok``，也不泄露连接串/内部异常）；
    - 最近运行只返回非敏感字段，不含 ``owner_key``、``scope_digest`` 或 SQL 原文/哈希。
    """
    try:
        engine, owns_engine = open_platform_engine(target)
    except ValueError:
        return _empty_summary("unavailable")
    try:
        with engine.connect().execution_options(postgresql_readonly=True) as conn:
            exists = conn.execute(sa.text("SELECT to_regclass('runtime.query_run')")).scalar()
            if exists is None:
                return _empty_summary("uninitialized")

            c = pt.query_run.c
            where_ns = c.namespace == namespace
            total_runs = int(
                conn.execute(
                    sa.select(sa.func.count()).select_from(pt.query_run).where(where_ns)
                ).scalar_one()
            )
            by_status = empty_status_counts()
            for status, count in conn.execute(
                sa.select(c.status, sa.func.count()).where(where_ns).group_by(c.status).order_by(c.status)
            ).all():
                by_status[str(status)] = int(count)
            by_route = {
                str(route): int(count)
                for route, count in conn.execute(
                    sa.select(c.route, sa.func.count()).where(where_ns).group_by(c.route).order_by(c.route)
                ).all()
            }
            by_revision = {
                str(revision): int(count)
                for revision, count in conn.execute(
                    sa.select(c.catalog_revision, sa.func.count())
                    .where(where_ns)
                    .group_by(c.catalog_revision)
                    .order_by(sa.func.count().desc(), c.catalog_revision)
                    .limit(20)
                ).all()
            }
            rows = (
                conn.execute(
                    sa.select(
                        c.run_id,
                        c.session_id,
                        c.catalog_revision,
                        c.route,
                        c.status,
                        c.validation_codes,
                        c.row_count,
                        c.truncated,
                        c.elapsed_ms,
                        c.note,
                        c.sql_digest,
                    )
                    .where(where_ns)
                    .order_by(c.run_id.desc())
                    .limit(limit)
                )
                .mappings()
                .all()
            )
    except sa.exc.SQLAlchemyError:
        return _empty_summary("unavailable")
    finally:
        if owns_engine:
            engine.dispose()

    recent_runs: list[dict[str, Any]] = []
    for row in rows:
        try:
            codes = json.loads(row["validation_codes"]) if row["validation_codes"] else []
        except ValueError:
            codes = []
        recent_runs.append(
            {
                "run_id": int(row["run_id"]),
                "session_id": str(row["session_id"]),
                "catalog_revision": str(row["catalog_revision"]),
                "route": str(row["route"]),
                "status": str(row["status"]),
                "validation_codes": [str(code) for code in codes] if isinstance(codes, list) else [],
                "row_count": int(row["row_count"]),
                "truncated": bool(row["truncated"]),
                "elapsed_ms": int(row["elapsed_ms"]),
                "note": str(row["note"] or ""),
                "has_sql_digest": bool(row["sql_digest"]),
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
