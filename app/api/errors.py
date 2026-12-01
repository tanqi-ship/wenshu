"""各层异常 → HTTP 状态码与稳定错误体（M7a 批次 2）。

原则：
- 业务拒答（`QueryRejection`）**不是 HTTP 错误**，走 200 的正常响应。
- 编译/校验失败返回 422 与错误码，但**不回传 SQL 原文、权限值或 problem.render()**。
  审计刻意不存 SQL（ADR-0029），响应也不该把它抄出去；细节只留服务端日志。
  把 `intent` 类编译失败映射成澄清还是友好拒答属 L2 路由职责（M8），这里只如实透传。
- 未识别的异常一律 500 + 通用文案，不把 traceback 或内部消息交给客户端。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.engine.chat import ChatError
from app.engine.clarify.session.errors import SessionError
from app.engine.compiler.errors import CompileError
from app.engine.execution import ExecutionError
from app.engine.principals import PrincipalError
from app.engine.query import QueryValidationError
from app.llm.protocol import LLMError

#: 错误码 → HTTP 状态码。码取自各层实际抛出的值，不猜。
_STATUS: dict[str, int] = {
    # 调用方不可信
    "UNKNOWN_PRINCIPAL": 401,
    "PRINCIPAL_INVALID": 500,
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
    # 业务库侧
    "EXECUTION_DB_UNAVAILABLE": 503,
    "EXECUTION_TIMEOUT": 504,
    "EXECUTION_DENIED": 500,
    "EXECUTION_FAILED": 500,
    "EXECUTION_INVALID_CONFIG": 500,
    # 模型侧（L1）。ReplayMiss 的消息带着 prompt 片段与业务目录，绝不能回传。
    "MODEL_UNAVAILABLE": 503,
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
    "CHAT_STORAGE_ERROR": "会话存储读写失败。",
    "SESSION_STORAGE_ERROR": "会话存储读写失败。",
    "SCHEMA_VERSION_UNSUPPORTED": "本地库版本不受支持。",
    "PRINCIPAL_INVALID": "调用方配置无效。",
    "INTERNAL_ERROR": "服务内部错误。",
}


@dataclass(frozen=True, slots=True)
class ApiError:
    status: int
    code: str
    message: str
    stage: str = ""

    def body(self) -> dict[str, object]:
        error: dict[str, object] = {"code": self.code, "message": self.message}
        if self.stage:
            error["stage"] = self.stage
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
    if not isinstance(exc, (ChatError, SessionError, PrincipalError, ExecutionError)) or not code:
        return ApiError(500, "INTERNAL_ERROR", _FIXED_MESSAGES["INTERNAL_ERROR"])
    status = _STATUS.get(code, 500)
    if code in _SAFE_MESSAGE_CODES:
        message = str(exc)
    else:
        message = _FIXED_MESSAGES.get(code, _FIXED_MESSAGES["INTERNAL_ERROR"])
    return ApiError(status, code, message)
