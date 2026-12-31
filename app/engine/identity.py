"""可信身份适配层（C-13）。

API 层不再自己把 ``X-Principal`` 头查成权限，而是把请求头交给 :class:`IdentityProvider`，
由它输出本次请求的可信身份事实：

* ``subject_id``：控制面认的主体标识（工作区成员、授权都按它记）。
* ``memberships``：该主体在启用工作区里的成员记录，含角色。
* ``principal``：查询用的 principal，含当次 ``Scope``。

**这不是认证系统。** 目前只有 :class:`LocalIdentityProvider`：它把头里的本地演示标识交给
服务端固定的 :class:`~app.engine.principals.PrincipalRegistry`，没有密码、token 或签名，
因此只适合本地演示与受信网络内的集成，不能当作公网身份边界。

留接口的方式：适配器只依赖 :class:`IdentityRequest`（只有请求头，没有请求体）。将来接
JWT/OIDC 时，新适配器从 ``Authorization`` 之类的头解析出同一份 :class:`Identity`，API 层
一行都不用改；客户端仍然**不能**在请求体或查询参数里自称 subject、角色或 Scope。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from app.engine.control.models import WorkspaceMember
from app.engine.control.repository import SqliteControlRepository
from app.engine.principals import Principal, PrincipalRegistry

#: 本地开发身份适配器读取的头。保持现有演示与页面行为不变。
PRINCIPAL_HEADER = "X-Principal"


class IdentityError(Exception):
    """身份解析失败。``code`` 是可编程判定的错误码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class IdentityRequest:
    """一次请求携带的身份材料：**只有请求头**，没有请求体、查询参数或客户端自称的权限。"""

    headers: Mapping[str, str]

    def header(self, name: str) -> str:
        """按大小写不敏感取一个头；缺失时返回空串，不抛异常。"""
        wanted = name.lower()
        for key, value in self.headers.items():
            if isinstance(key, str) and key.lower() == wanted and isinstance(value, str):
                return value
        return ""


@dataclass(frozen=True, slots=True)
class Identity:
    """本次请求的可信身份事实。全部由服务端解析得到，不接受客户端声明。"""

    subject_id: str
    #: 该主体在启用工作区里的**启用**成员记录，按 workspace_id 排序；没有则为空。
    memberships: tuple[WorkspaceMember, ...] = ()
    #: 查询用的 principal（含当次 ``Scope``）。没有查询身份时为 ``None``，查询端点必须拒绝。
    principal: Principal | None = None

    def roles(self) -> dict[str, str]:
        """工作区 → 角色。"""
        return {item.workspace_id: item.role for item in self.memberships}

    def query_principal(self) -> Principal:
        """取查询身份；没有就 fail-closed，绝不回落到任何默认 Scope。"""
        if self.principal is None:
            raise IdentityError("QUERY_PRINCIPAL_MISSING", "当前身份没有查询权限。")
        return self.principal


class IdentityProvider(Protocol):
    """把请求头解析成可信身份。

    实现只能读服务端事实（本地注册表、控制库、未来的令牌校验），不能接受客户端自称的
    subject、角色或 Scope；无法识别时必须抛错，不能返回"默认身份"。

    失败约定：凭据无法解析时抛 ``IdentityError("IDENTITY_UNRESOLVED", ...)``（本地适配器
    沿用注册表的 ``PrincipalError("UNKNOWN_PRINCIPAL")``，两者都映射到 401）；身份可识别但
    没有查询权限时不要自造 Scope，直接让 :meth:`Identity.query_principal` 拒绝。
    """

    def resolve(self, request: IdentityRequest) -> Identity: ...


class LocalIdentityProvider:
    """本地开发身份适配器：``X-Principal`` 头 → 服务端固定 principal 映射。

    行为与旧的 API 层直查注册表完全一致：未知或缺失标识由注册表抛
    ``PrincipalError("UNKNOWN_PRINCIPAL")``，不列出可用标识。多了两件事：把 subject_id
    显式化，并在给了控制库时把工作区成员与角色一起带出来。
    """

    frontend_auth_mode = "local"

    def __init__(
        self, principals: PrincipalRegistry, *, control: SqliteControlRepository | None = None
    ) -> None:
        self._principals = principals
        self._control = control

    def resolve(self, request: IdentityRequest) -> Identity:
        principal = self._principals.resolve(request.header(PRINCIPAL_HEADER))
        return Identity(
            subject_id=principal.principal_id,
            memberships=self._memberships(principal.principal_id),
            principal=principal,
        )

    def _memberships(self, subject_id: str) -> tuple[WorkspaceMember, ...]:
        if self._control is None:
            return ()
        return self._control.memberships_for_subject(subject_id)
