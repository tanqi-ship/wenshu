"""运行库组件级迁移账本与统一迁移 runner（B-3 收尾）。

``catalog.sqlite`` 由语义、物理、治理三个组件共用，``app.sqlite`` 由聊天与审计共用。
本模块不合并任何数据库文件，而是在各运行库内维护一张按 ``component`` 隔离的
``component_migration`` 账本，并用同一套显式事务 runner 执行迁移：

* 迁移在 ``BEGIN IMMEDIATE`` 单事务里执行，DDL 与账本记录同生共死（不用 ``executescript``）。
* 已存在的老库按原 ``meta`` 版本键或核心表存在性识别已应用版本，只补执行更高版本步骤，
  再幂等回填账本行，不重复做破坏性重建。
* 各组件原有 ``meta`` 版本键（``chat_schema_version`` / ``audit_schema_version`` /
  ``schema_version``）原样保留，旧测试与工具不受影响。

:func:`inspect_component` 以只读方式（URI ``mode=ro``）检查状态，供控制面 HTTP 查询；
文件不存在或未初始化时只报告状态，绝不建库、建表或写文件。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION_UNSUPPORTED = "SCHEMA_VERSION_UNSUPPORTED"
MIGRATION_STORAGE_ERROR = "MIGRATION_STORAGE_ERROR"

_COMPONENT_TABLE_DDL = (
    "CREATE TABLE IF NOT EXISTS component_migration ("
    " component TEXT NOT NULL,"
    " version INTEGER NOT NULL,"
    " name TEXT NOT NULL,"
    " applied_at TEXT NOT NULL,"
    " PRIMARY KEY (component, version))"
)
_META_TABLE_DDL = "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"


class MigrationError(Exception):
    """统一迁移失败类型。``code`` 为 ``SCHEMA_VERSION_UNSUPPORTED`` 或 ``MIGRATION_STORAGE_ERROR``。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class MigrationStep:
    version: int
    name: str
    statements: tuple[str, ...] = ()
    apply: Callable[[sqlite3.Connection], None] | None = None

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version < 1 or not self.name.strip():
            raise ValueError("迁移步骤的版本号必须是正整数且名称非空。")


@dataclass(frozen=True, slots=True)
class ComponentSpec:
    """一个逻辑存储组件的迁移声明。"""

    name: str
    target_version: int
    steps: tuple[MigrationStep, ...]
    detect_version: Callable[[sqlite3.Connection], int]
    meta_key: str | None = None

    def __post_init__(self) -> None:
        versions = [step.version for step in self.steps]
        if versions != list(range(1, self.target_version + 1)):
            raise ValueError(f"{self.name} 迁移步骤必须连续覆盖 1..{self.target_version}。")


def split_statements(script: str) -> tuple[str, ...]:
    """把只含简单语句的 DDL 脚本拆成单条语句，供事务内逐条 ``execute``。"""

    return tuple(item.strip() for item in script.split(";") if item.strip())


def _table_exists(db: sqlite3.Connection, table_name: str) -> bool:
    return (
        db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table_name,)).fetchone()
        is not None
    )


def table_version_reader(table_name: str) -> Callable[[sqlite3.Connection], int]:
    """没有独立 meta 版本键的组件：核心表已存在即视为基线 v1，否则为未初始化 0。"""

    def read(db: sqlite3.Connection) -> int:
        return 1 if _table_exists(db, table_name) else 0

    return read


def meta_version_reader(
    meta_key: str, *, fallback_table: str | None = None
) -> Callable[[sqlite3.Connection], int]:
    """从共享 ``meta`` 表读组件自己的版本键；缺失时可回退看旧版核心表是否存在。"""

    def read(db: sqlite3.Connection) -> int:
        row = (
            db.execute("SELECT value FROM meta WHERE key = ?", (meta_key,)).fetchone()
            if _table_exists(db, "meta")
            else None
        )
        if row is None:
            if fallback_table is not None and _table_exists(db, fallback_table):
                return 1
            return 0
        try:
            version = int(str(row[0]))
        except ValueError as exc:
            raise MigrationError(SCHEMA_VERSION_UNSUPPORTED, "schema 版本不是整数。") from exc
        if version < 1:
            raise MigrationError(SCHEMA_VERSION_UNSUPPORTED, f"非法 schema 版本：{row[0]}。")
        return version

    return read


def _validate_version(spec: ComponentSpec, version: int) -> None:
    if version != 0 and version not in {step.version for step in spec.steps}:
        raise MigrationError(
            SCHEMA_VERSION_UNSUPPORTED,
            f"{spec.name} 结构版本 {version} 不受支持（目标版本 {spec.target_version}）。",
        )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def run_migrations(db: sqlite3.Connection, spec: ComponentSpec) -> tuple[tuple[int, str, str], ...]:
    """在调用方提供的裸连接上执行原子迁移并返回该组件账本记录。

    本函数自己开启、提交或回滚事务；调用方外层不要再包 ``with db`` 事务。
    """
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute(_COMPONENT_TABLE_DDL)
        if spec.meta_key is not None:
            db.execute(_META_TABLE_DDL)
        rows = db.execute(
            "SELECT version, name, applied_at FROM component_migration WHERE component = ? ORDER BY version",
            (spec.name,),
        ).fetchall()
        recorded_max = max((int(row[0]) for row in rows), default=0)
        _validate_version(spec, recorded_max)
        detected = int(spec.detect_version(db))
        _validate_version(spec, detected)
        current = max(recorded_max, detected)

        for step in spec.steps:
            if step.version > current:
                for statement in step.statements:
                    db.execute(statement)
                if step.apply is not None:
                    step.apply(db)

        stamp = _now()
        for step in spec.steps:
            db.execute(
                "INSERT OR IGNORE INTO component_migration (component, version, name, applied_at)"
                " VALUES (?, ?, ?, ?)",
                (spec.name, step.version, step.name, stamp),
            )
        if spec.meta_key is not None:
            db.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (spec.meta_key, str(spec.target_version)),
            )
        final_rows = db.execute(
            "SELECT version, name, applied_at FROM component_migration WHERE component = ? ORDER BY version",
            (spec.name,),
        ).fetchall()
        db.commit()
        return tuple((int(r[0]), str(r[1]), str(r[2])) for r in final_rows)
    except MigrationError:
        db.rollback()
        raise
    except sqlite3.Error as exc:
        db.rollback()
        raise MigrationError(MIGRATION_STORAGE_ERROR, f"{spec.name} 迁移读写失败。") from exc


def inspect_component(db_path: str | Path, spec: ComponentSpec) -> dict[str, Any]:
    """只读检查一个组件的迁移状态，不创建文件或表。"""

    path = Path(db_path)
    base: dict[str, Any] = {
        "component": spec.name,
        "target_version": spec.target_version,
    }
    if not path.is_file():
        return {
            **base,
            "state": "missing",
            "current_version": 0,
            "up_to_date": False,
            "tracked": False,
            "migrations": [],
        }
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as db:
            recorded: tuple[tuple[int, str, str], ...] = ()
            if _table_exists(db, "component_migration"):
                recorded = tuple(
                    (int(r[0]), str(r[1]), str(r[2]))
                    for r in db.execute(
                        "SELECT version, name, applied_at FROM component_migration"
                        " WHERE component = ? ORDER BY version",
                        (spec.name,),
                    ).fetchall()
                )
            detected = int(spec.detect_version(db))
    except MigrationError:
        raise
    except sqlite3.Error as exc:
        raise MigrationError(MIGRATION_STORAGE_ERROR, f"{spec.name} 状态读取失败。") from exc

    recorded_max = max((row[0] for row in recorded), default=0)
    _validate_version(spec, recorded_max)
    _validate_version(spec, detected)
    current = max(recorded_max, detected)
    state = "uninitialized" if not recorded and detected == 0 else "initialized"
    return {
        **base,
        "state": state,
        "current_version": current,
        "up_to_date": current == spec.target_version,
        "tracked": bool(recorded),
        "migrations": [
            {"version": version, "name": name, "applied_at": applied_at}
            for version, name, applied_at in recorded
        ],
    }
