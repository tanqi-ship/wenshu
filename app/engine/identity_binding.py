"""把查询权限绑定到工作区成员（C-14）。

分层职责：

* 内层 ``IdentityProvider``（JWT、本地开发头等）只负责认证——回答"你是谁"。
* :class:`MemberScopeBinder` 负责授权——按 ``subject_id`` 实时查工作区成员与角色，
  用服务端显式配置推导查询 ``Scope`` 与治理权限，**不接受客户端传来的任何权限材料**。
* :class:`MemberBoundIdentityProvider` 把两者接起来：内层给出的 ``principal``
  （含 Scope 与 ``can_govern``）一律丢弃，换成 binder 推导的结果。

为什么治理权限按角色、行级 Scope 按主体：
``viewer`` / ``governor`` / ``owner`` 决定**能力**（能否查询、能否治理），而同一角色下
不同主体可以看到不同的行（例如 B001 分行和 B002 分行都是 viewer，但行策略不同）。
纯按角色给 Scope 会把两个分行的数据变成同一份，反而扩大可见范围。因此行级/表级 Scope
来自服务端按主体配置的 profile，角色负责门禁与治理能力，详见 ADR-0049。

不做缓存：成员停用后下一次请求立即拒绝（沿用 C-13 的即时撤权取舍）。
"""

from __future__ import annotations

from collections.abc import Mapping

from app.engine.control.errors import ControlError
from app.engine.control.models import MEMBER_ROLES, WorkspaceMember
from app.engine.control.repository import SqliteControlRepository
from app.engine.identity import Identity, IdentityError, IdentityProvider, IdentityRequest
from app.engine.principals import Principal, PrincipalRegistry
from app.engine.scope import Scope

#: 角色 → 治理权限的默认服务端映射。查询资格对所有成员角色开放（仍受 Scope 约束）。
DEFAULT_ROLE_GOVERNANCE: dict[str, bool] = {
    "viewer": False,
    "governor": True,
    "owner": True,
}


class MemberScopeBinder:
    """服务端显式的「主体 + 成员角色 → 查询 Scope / 治理权限」映射。"""

    def __init__(
        self,
        control: SqliteControlRepository,
        *,
        workspace_id: str,
        scopes: Mapping[str, Scope],
        role_governance: Mapping[str, bool] | None = None,
    ) -> None:
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise IdentityError("PRINCIPAL_INVALID", "绑定的工作区标识不能为空。")
        role_map = dict(DEFAULT_ROLE_GOVERNANCE if role_governance is None else role_governance)
        for role, allowed in role_map.items():
            if role not in MEMBER_ROLES or type(allowed) is not bool:
                raise IdentityError("PRINCIPAL_INVALID", "角色治理映射只能配置已登记角色和布尔值。")
        scope_map: dict[str, Scope] = {}
        for subject, scope in scopes.items():
            if not isinstance(subject, str) or not subject.strip() or not isinstance(scope, Scope):
                raise IdentityError("PRINCIPAL_INVALID", "主体 Scope profile 必须是主体 → Scope。")
            # 拷贝映射，防止调用方之后改写传入的字典影响已配置权限。
            scope_map[subject] = Scope(
                tables=scope.tables,
                columns=dict(scope.columns),
                row_policies=tuple(scope.row_policies),
            )
        self._control = control
        self._workspace_id = workspace_id
        self._scopes = scope_map
        self._role_governance = role_map

    @property
    def workspace_id(self) -> str:
        return self._workspace_id

    def memberships_for(self, subject_id: str) -> tuple[WorkspaceMember, ...]:
        """该主体当前的启用成员记录（实时读控制库）。"""
        return self._control.memberships_for_subject(subject_id)

    def bind(self, subject_id: str) -> Principal:
        """推导查询 principal；不可用时抛错，绝不返回默认或全量 Scope。"""
        try:
            member = self._control.authorize_workspace(self._workspace_id, subject_id, "viewer")
            workspace = self._control.workspace(self._workspace_id)
        except ControlError as exc:
            raise IdentityError(exc.code, "当前身份不是该工作区的可用成员。") from None
        if not workspace.enabled:
            raise IdentityError("WORKSPACE_FORBIDDEN", "当前身份不是该工作区的可用成员。")
        scope = self._scopes.get(subject_id)
        # 没有 profile 或 profile 没有任何可见表：在进入模型调用之前拒绝。
        if scope is None or not scope.tables:
            raise IdentityError("QUERY_PRINCIPAL_MISSING", "当前身份没有查询权限。")
        return Principal(
            principal_id=subject_id,
            # 不同工作区的会话归属键分开，避免跨工作区读到彼此的历史。
            owner_key=f"workspace:{self._workspace_id}:{subject_id}",
            display_name=subject_id,
            scope=scope,
            can_govern=self._role_governance.get(member.role, False),
        )


def scope_profiles_from(registry: PrincipalRegistry) -> dict[str, Scope]:
    """服务端装配辅助：从本地 principal 定义取出初始 Scope profile。

    只在服务端启动/装配时使用（把既有的逐主体行策略配置迁到 binder），请求路径不会调用。
    行策略取值完全沿用服务端定义，不会因角色映射而放宽任何主体的可见范围。
    """
    return {
        item["principal_id"]: registry.resolve(str(item["principal_id"])).scope
        for item in registry.public_view()
    }


class MemberBoundIdentityProvider:
    """在任意认证适配器上叠加工作区成员授权，输出绑定后的查询 principal。

    认证通过但不是绑定工作区的可用成员时，返回 ``principal=None`` 的身份：
    查询与治理端点经 :meth:`Identity.query_principal` 一律得到 403，不回落任何默认权限。
    """

    def __init__(self, inner: IdentityProvider, binder: MemberScopeBinder) -> None:
        self._inner = inner
        self._binder = binder

    @property
    def frontend_auth_mode(self) -> str:
        return str(getattr(self._inner, "frontend_auth_mode", "local"))

    def resolve(self, request: IdentityRequest) -> Identity:
        base = self._inner.resolve(request)
        try:
            principal: Principal | None = self._binder.bind(base.subject_id)
        except IdentityError:
            principal = None
        return Identity(
            subject_id=base.subject_id,
            memberships=self._binder.memberships_for(base.subject_id),
            principal=principal,
        )
