"""控制注册表的记录模型。

控制库只存"装配与接入"所需的事实：域、数据源连接、扫描任务与结构差异。

**DSN 只出现在** ``DataSourceConnection``，并且不进 ``repr``：日志、异常文本和任何
默认打印都不能把它带出去。给界面与 CLI 的读回一律走 ``public_view()``。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from app.engine.control.errors import ControlError

#: 只支持已实现扫描与执行器的两种数据源。
CONNECTION_KINDS = frozenset({"sqlite", "postgresql"})
SCAN_STATUSES = frozenset({"succeeded", "failed"})
SCAN_DIFF_KINDS = frozenset(
    {
        "table_added",
        "table_removed",
        "column_added",
        "column_removed",
        "column_changed",
        "key_added",
        "key_removed",
        "evidence_added",
        "evidence_removed",
        "evidence_changed",
    }
)


def _text(value: object, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ControlError("INPUT_INVALID", f"{what} 不能为空。")
    return value


def _flag(value: object, what: str) -> bool:
    if type(value) is not bool:
        raise ControlError("INPUT_INVALID", f"{what} 必须是布尔值。")
    return value


@dataclass(frozen=True, slots=True)
class WorkspaceRecord:
    """Control-plane resource ownership boundary."""

    workspace_id: str
    name: str
    enabled: bool = True
    created_at: str = ""

    def __post_init__(self) -> None:
        _text(self.workspace_id, "WorkspaceRecord.workspace_id")
        _text(self.name, "WorkspaceRecord.name")
        _flag(self.enabled, "WorkspaceRecord.enabled")


MEMBER_ROLES = frozenset({"viewer", "governor", "owner"})


@dataclass(frozen=True, slots=True)
class WorkspaceMember:
    workspace_id: str
    subject_id: str
    role: str = "viewer"
    enabled: bool = True
    created_at: str = ""

    def __post_init__(self) -> None:
        _text(self.workspace_id, "WorkspaceMember.workspace_id")
        _text(self.subject_id, "WorkspaceMember.subject_id")
        if self.role not in MEMBER_ROLES:
            raise ControlError("INPUT_INVALID", f"WorkspaceMember.role must be one of {sorted(MEMBER_ROLES)}")
        _flag(self.enabled, "WorkspaceMember.enabled")


@dataclass(frozen=True, slots=True)
class StorageLayout:
    """All stores required to assemble one domain runtime."""

    catalog_store: str
    application_store: str
    session_store: str
    business_store: str

    def __post_init__(self) -> None:
        for name in ("catalog_store", "application_store", "session_store", "business_store"):
            _text(getattr(self, name), f"StorageLayout.{name}")
        if len({self.catalog_store, self.application_store, self.session_store, self.business_store}) != 4:
            raise ControlError("INPUT_INVALID", "?????????????")

    def public_view(self) -> dict[str, str]:
        return {
            "catalog_store": self.catalog_store,
            "application_store": self.application_store,
            "session_store": self.session_store,
            "business_store": self.business_store,
        }


@dataclass(frozen=True, slots=True)
class DomainRecord:
    """一个业务域的装配记录。

    ``domain_code`` 指向代码里的 ``DomainSpec``（方言、时间策略、提示词 profile 由它决定），
    ``principal_set`` 指向代码里的 principal 工厂；注册表不存提示词文本与权限策略。
    """

    domain_id: str
    name: str
    domain_code: str
    catalog_db: str
    app_db: str
    session_db: str
    source_id: str
    principal_set: str
    cassettes: tuple[str, ...] = ()
    enabled: bool = True
    created_at: str = ""
    workspace_id: str = "default"

    def __post_init__(self) -> None:
        _text(self.workspace_id, "DomainRecord.workspace_id")
        for name in (
            "domain_id",
            "name",
            "domain_code",
            "catalog_db",
            "app_db",
            "session_db",
            "source_id",
            "principal_set",
        ):
            _text(getattr(self, name), f"DomainRecord.{name}")
        if len({self.catalog_db, self.app_db, self.session_db}) != 3:
            raise ControlError("INPUT_INVALID", "目录库、应用库和会话库必须使用不同文件。")
        if not isinstance(self.cassettes, tuple) or any(
            not isinstance(item, str) or not item.strip() for item in self.cassettes
        ):
            raise ControlError("INPUT_INVALID", "DomainRecord.cassettes 必须是非空字符串元组。")
        _flag(self.enabled, "DomainRecord.enabled")


@dataclass(frozen=True, slots=True)
class DataSourceConnection:
    """一个业务数据源的连接配置。wenshu 只读它。

    ``kind == "sqlite"`` 时 ``dsn`` 是业务库文件路径；``kind == "postgresql"`` 时是连接串。
    """

    source_id: str
    domain_id: str
    kind: str
    dsn: str = field(repr=False)
    default_schema: str = ""
    allowed_schemas: tuple[str, ...] = ()
    allowed_tables: tuple[tuple[str, str], ...] = ()
    created_at: str = ""
    updated_at: str = ""

    def __post_init__(self) -> None:
        _text(self.source_id, "DataSourceConnection.source_id")
        _text(self.domain_id, "DataSourceConnection.domain_id")
        _text(self.dsn, "DataSourceConnection.dsn")
        if self.kind not in CONNECTION_KINDS:
            raise ControlError(
                "INPUT_INVALID", f"DataSourceConnection.kind 只能是 {sorted(CONNECTION_KINDS)}。"
            )
        if not isinstance(self.allowed_schemas, tuple) or any(
            not isinstance(item, str) or not item.strip() for item in self.allowed_schemas
        ):
            raise ControlError("INPUT_INVALID", "allowed_schemas 必须是非空字符串元组。")
        if not isinstance(self.allowed_tables, tuple):
            raise ControlError("INPUT_INVALID", "allowed_tables 必须是 (schema, table) 元组。")
        for item in self.allowed_tables:
            if (
                not isinstance(item, tuple)
                or len(item) != 2
                or not all(isinstance(part, str) and part.strip() for part in item)
            ):
                raise ControlError("INPUT_INVALID", "allowed_tables 的每一项必须是 (schema, table)。")

    def public_view(self) -> dict[str, object]:
        """给界面与 CLI 的读回：不含 DSN，只说它是否存在。"""
        return {
            "source_id": self.source_id,
            "domain_id": self.domain_id,
            "kind": self.kind,
            "dsn_present": bool(self.dsn),
            "default_schema": self.default_schema,
            "allowed_schemas": list(self.allowed_schemas),
            "allowed_tables": [list(item) for item in self.allowed_tables],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class ScanJob:
    """一次扫描任务。结构快照以 JSON 文本保存，不含 DSN、不含业务数据行。"""

    job_id: int
    source_id: str
    status: str
    started_at: str
    finished_at: str = ""
    fingerprint: str = ""
    structure_json: str = "{}"
    error_code: str = ""
    error_message: str = ""
    applied_at: str = ""

    def __post_init__(self) -> None:
        if type(self.job_id) is not int or self.job_id < 1:
            raise ControlError("INPUT_INVALID", "ScanJob.job_id 必须是正整数。")
        _text(self.source_id, "ScanJob.source_id")
        if self.status not in SCAN_STATUSES:
            raise ControlError("INPUT_INVALID", f"ScanJob.status 只能是 {sorted(SCAN_STATUSES)}。")
        _text(self.started_at, "ScanJob.started_at")


@dataclass(frozen=True, slots=True)
class ScanDiff:
    """一条结构差异。``kind`` 限定在已登记的十类里。"""

    job_id: int
    seq: int
    kind: str
    schema_name: str = ""
    table_name: str = ""
    column_name: str = ""
    detail: str = ""

    def __post_init__(self) -> None:
        if type(self.job_id) is not int or self.job_id < 1:
            raise ControlError("INPUT_INVALID", "ScanDiff.job_id 必须是正整数。")
        if type(self.seq) is not int or self.seq < 1:
            raise ControlError("INPUT_INVALID", "ScanDiff.seq 必须是正整数。")
        if self.kind not in SCAN_DIFF_KINDS:
            raise ControlError("INPUT_INVALID", f"ScanDiff.kind 只能是 {sorted(SCAN_DIFF_KINDS)}。")


CONTROL_AUDIT_ACTIONS = frozenset(
    {
        "workspace.save",
        "member.save",
        "member_state.set",
        "layout.save",
        "datasource.save",
        "datasource.delete",
    }
)
_AUDIT_FORBIDDEN_KEY_PARTS = ("dsn", "sql", "scope", "token", "secret", "password", "credential")


@dataclass(frozen=True, slots=True)
class NewControlAudit:
    """待写入的控制面审计摘要。只收最小非敏感字段，拒绝 DSN/权限/SQL/凭据类键。"""

    action: str
    actor_subject_id: str
    target_type: str
    target_id: str
    workspace_id: str = ""
    detail: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.action not in CONTROL_AUDIT_ACTIONS:
            raise ControlError("INPUT_INVALID", f"未登记的审计动作：{self.action!r}。")
        for name in ("actor_subject_id", "target_type", "target_id"):
            _text(getattr(self, name), f"NewControlAudit.{name}")
        if not isinstance(self.workspace_id, str):
            raise ControlError("INPUT_INVALID", "NewControlAudit.workspace_id 必须是字符串。")
        if not isinstance(self.detail, Mapping) or len(self.detail) > 8:
            raise ControlError("INPUT_INVALID", "审计 detail 必须是最多 8 个字段的映射。")
        copied: dict[str, object] = {}
        for key, value in self.detail.items():
            if not isinstance(key, str) or not key.isidentifier():
                raise ControlError("INPUT_INVALID", "审计 detail 的键必须是合法标识符。")
            lowered = key.lower()
            if any(part in lowered for part in _AUDIT_FORBIDDEN_KEY_PARTS):
                raise ControlError("INPUT_INVALID", "审计 detail 不能包含敏感字段键。")
            if type(value) not in (str, bool, int) or (isinstance(value, str) and len(value) > 200):
                raise ControlError(
                    "INPUT_INVALID", "审计 detail 的值只能是布尔、整数或不超过 200 字的字符串。"
                )
            copied[key] = value
        object.__setattr__(self, "detail", copied)


@dataclass(frozen=True, slots=True)
class ControlAuditSummary:
    """已落库的控制面审计摘要，不包含 DSN、Scope 原文或 SQL。"""

    seq: int
    occurred_at: str
    actor_subject_id: str
    action: str
    workspace_id: str
    target_type: str
    target_id: str
    detail: dict[str, object]

    def public_view(self) -> dict[str, object]:
        return {
            "seq": self.seq,
            "occurred_at": self.occurred_at,
            "actor_subject_id": self.actor_subject_id,
            "action": self.action,
            "workspace_id": self.workspace_id,
            "target_type": self.target_type,
            "target_id": self.target_id,
            "detail": dict(self.detail),
        }
