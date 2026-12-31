"""各层异常 → HTTP 状态码与稳定错误体（M7a 批次 2）。

原则：
- 业务拒答（`QueryRejection`）**不是 HTTP 错误**，走 200 的正常响应。
- 编译/校验失败返回 422 与错误码，但**不回传 SQL 原文、权限值或 problem.render()**。
  审计刻意不存 SQL（ADR-0029），响应也不该把它抄出去；细节只留服务端日志。
  L2 已登记的业务失败在问数服务内处理，其余编译错误由本模块转换。
- 未识别的异常一律 500 + 通用文案，不把 traceback 或内部消息交给客户端。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.engine.chat import ChatError
from app.engine.clarify.session.errors import SessionError
from app.engine.compiler.errors import CompileError
from app.engine.control.errors import ControlError
from app.engine.execution import ExecutionError
from app.engine.identity import IdentityError
from app.engine.principals import PrincipalError
from app.engine.query import QueryValidationError
from app.engine.semantic.catalog_document import DocumentError
from app.engine.semantic.diff import DiffError
from app.engine.semantic.governance import GovernanceError
from app.engine.semantic.repository import RepositoryError
from app.llm.protocol import LLMError

#: 错误码 → HTTP 状态码。码取自各层实际抛出的值，不猜。
_STATUS: dict[str, int] = {
    # 调用方不可信
    "UNKNOWN_PRINCIPAL": 401,
    "PRINCIPAL_INVALID": 500,
    # 身份适配层（C-13）。识别成功但没有查询身份：拒绝而不是回落默认 Scope。
    "QUERY_PRINCIPAL_MISSING": 403,
    # 凭据无法解析（本地适配器仍用 UNKNOWN_PRINCIPAL，保持现有演示兼容）。
    "IDENTITY_UNRESOLVED": 401,
    "IDENTITY_CONFIG_INVALID": 500,
    # 客户端输入
    "INPUT_INVALID": 400,
    "MESSAGE_INVALID": 400,
    "SESSION_INPUT_INVALID": 400,
    "SESSION_STATE_INVALID": 400,
    # 不存在。跨 owner 与真的不存在同码，避免探测他人会话。
    "NOT_FOUND": 404,
    "SESSION_NOT_FOUND": 404,
    # 冲突
    "THREAD_EXISTS": 409,
    "SESSION_VERSION_CONFLICT": 409,
    "SESSION_CLOSED": 409,
    # 服务端存储
    "CHAT_STORAGE_ERROR": 500,
    "SESSION_STORAGE_ERROR": 500,
    "SCHEMA_VERSION_UNSUPPORTED": 500,
    "CONTROL_STORAGE_ERROR": 500,
    "MIGRATION_STORAGE_ERROR": 500,
    # 业务库侧
    "EXECUTION_DB_UNAVAILABLE": 503,
    "EXECUTION_TIMEOUT": 504,
    "EXECUTION_DENIED": 500,
    "EXECUTION_FAILED": 500,
    "EXECUTION_INVALID_CONFIG": 500,
    # 模型侧（L1）。ReplayMiss 的消息带着 prompt 片段与业务目录，绝不能回传。
    "MODEL_UNAVAILABLE": 503,
    # 语义治理（M7b）。查询权限与治理权限分开，无权治理是 403 而不是 401。
    "GOVERNANCE_FORBIDDEN": 403,
    "WORKSPACE_FORBIDDEN": 403,
    "DRAFT_INVALID": 400,
    "DRAFT_NOT_FOUND": 404,
    "DRAFT_CHANGED": 409,
    "VALIDATION_FAILED": 422,
    "VALIDATION_RUN_MISSING": 409,
    "NO_CURRENT_REVISION": 409,
    "ROLLBACK_NO_OP": 409,
    "REVISION_NOT_PUBLISHED": 404,
    "REVISION_NOT_FOUND": 404,
    "REVISION_INVALID": 400,
    "REVISION_EMPTY": 400,
    # 不可变 revision：同名不同内容，要发新 revision。
    "REVISION_IMMUTABLE": 409,
    # 读回内容与发布时不一致：目录库损坏，不是客户端错误。
    "CONTENT_MISMATCH": 500,
    "ASSET_INVALID": 422,
    "ASSET_REJECTED": 422,
    "ROW_INVALID": 422,
    # 文档与差异
    "DOCUMENT_INVALID": 400,
    "DOCUMENT_UNKNOWN_KEY": 400,
    "DOCUMENT_MISSING_KEY": 400,
    "DOCUMENT_VERSION_UNSUPPORTED": 400,
    "DIFF_INVALID": 400,
    "DIFF_DUPLICATE_KEY": 400,
    # 数据源接入
    "SOURCE_REFERENCED": 409,
    "DATASOURCE_KIND_UNSUPPORTED": 400,
    "DATASOURCE_CONNECTION_FAILED": 503,
    "SCAN_JOB_NOT_APPLICABLE": 409,
    "SCAN_JOB_APPLIED": 409,
    "SCAN_FAILED": 503,
}

#: 4xx 输入类错误的文案可以直接用异常消息（都是参数校验，不含 SQL 与权限值）。
#: 其余一律用固定文案，避免把内部细节抄给客户端。
_SAFE_MESSAGE_CODES = frozenset(
    {
        "INPUT_INVALID",
        "MESSAGE_INVALID",
        "SESSION_INPUT_INVALID",
        "SESSION_STATE_INVALID",
        "NOT_FOUND",
        "SESSION_NOT_FOUND",
        "THREAD_EXISTS",
        "SESSION_VERSION_CONFLICT",
        "SESSION_CLOSED",
        "UNKNOWN_PRINCIPAL",
        "GOVERNANCE_FORBIDDEN",
        "DRAFT_INVALID",
        "DRAFT_NOT_FOUND",
        "DRAFT_CHANGED",
        "ROLLBACK_NO_OP",
        "REVISION_NOT_PUBLISHED",
        "REVISION_NOT_FOUND",
        "REVISION_INVALID",
        "REVISION_EMPTY",
        "REVISION_IMMUTABLE",
        "NO_CURRENT_REVISION",
    }
)

#: 文档校验错误的文案对提交者本人有用（要定位到字段），且不涉及权限与 SQL。
_SAFE_MESSAGE_CODES |= frozenset(
    {
        "DOCUMENT_INVALID",
        "DOCUMENT_UNKNOWN_KEY",
        "DOCUMENT_MISSING_KEY",
        "DOCUMENT_VERSION_UNSUPPORTED",
        "DIFF_INVALID",
        "DIFF_DUPLICATE_KEY",
    }
)

_FIXED_MESSAGES: dict[str, str] = {
    "COMPILE_FAILED": "这个问题无法编译成合法查询。",
    "QUERY_VALIDATION_FAILED": "生成的查询未通过独立校验。",
    "EXECUTION_DB_UNAVAILABLE": "业务库暂时不可用。",
    "EXECUTION_TIMEOUT": "查询超出时间预算。",
    "EXECUTION_DENIED": "查询被执行层拒绝。",
    "EXECUTION_FAILED": "查询执行失败。",
    "EXECUTION_INVALID_CONFIG": "执行配置无效。",
    "MODEL_UNAVAILABLE": "模型调用失败。",
    "VALIDATION_FAILED": "草稿未通过发布前校验。",
    "VALIDATION_RUN_MISSING": "找不到本次校验通过的运行记录。",
    "ASSET_INVALID": "语义资产内容非法。",
    "CONTENT_MISMATCH": "目录库读回的内容与发布时不一致。",
    "ASSET_REJECTED": "语义资产被拒。",
    "ROW_INVALID": "语义资产行数据非法。",
    "CHAT_STORAGE_ERROR": "会话存储读写失败。",
    "SESSION_STORAGE_ERROR": "会话存储读写失败。",
    "SCHEMA_VERSION_UNSUPPORTED": "本地库版本不受支持。",
    "CONTROL_STORAGE_ERROR": "控制库读写失败。",
    "MIGRATION_STORAGE_ERROR": "运行库迁移读写失败。",
    "PRINCIPAL_INVALID": "调用方配置无效。",
    "QUERY_PRINCIPAL_MISSING": "当前身份没有查询权限。",
    "IDENTITY_UNRESOLVED": "未识别的身份。",
    "IDENTITY_CONFIG_INVALID": "身份适配器配置无效。",
    "WORKSPACE_FORBIDDEN": "当前身份没有该工作区的权限。",
    "INTERNAL_ERROR": "服务内部错误。",
    "DATASOURCE_CONNECTION_FAILED": "数据源连接测试失败。",
    "SCAN_FAILED": "数据源扫描失败。",
}


@dataclass(frozen=True, slots=True)
class ApiError:
    status: int
    code: str
    message: str
    stage: str = ""
    #: 文档校验错误的字段路径，供配置页定位。
    path: str = ""

    def body(self) -> dict[str, object]:
        error: dict[str, object] = {"code": self.code, "message": self.message}
        if self.stage:
            error["stage"] = self.stage
        if self.path:
            error["path"] = self.path
        return {"error": error}


def translate(exc: Exception) -> ApiError:
    """把异常翻译成稳定错误体。任何未识别的异常都落到 500 + 通用文案。"""
    if isinstance(exc, CompileError):
        return ApiError(422, "COMPILE_FAILED", _FIXED_MESSAGES["COMPILE_FAILED"], stage=exc.stage)
    if isinstance(exc, QueryValidationError):
        return ApiError(422, "QUERY_VALIDATION_FAILED", _FIXED_MESSAGES["QUERY_VALIDATION_FAILED"])
    if isinstance(exc, LLMError):
        return ApiError(503, "MODEL_UNAVAILABLE", _FIXED_MESSAGES["MODEL_UNAVAILABLE"])
    code = getattr(exc, "code", "")
    known = (
        ChatError,
        SessionError,
        PrincipalError,
        IdentityError,
        ExecutionError,
        GovernanceError,
        RepositoryError,
        ControlError,
        DocumentError,
        DiffError,
    )
    if not isinstance(exc, known) or not code:
        return ApiError(500, "INTERNAL_ERROR", _FIXED_MESSAGES["INTERNAL_ERROR"])
    status = _STATUS.get(code, 500)
    if code in _SAFE_MESSAGE_CODES:
        message = str(exc)
    else:
        message = _FIXED_MESSAGES.get(code, _FIXED_MESSAGES["INTERNAL_ERROR"])
    return ApiError(status, code, message, path=getattr(exc, "path", ""))
