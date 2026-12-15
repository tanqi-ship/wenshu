"""可信调用方 → 当次 Scope（M7a 批次 2）。

浏览器只带 principal 标识，`Scope` 一律由服务端查表得到。让客户端在请求体里直传
Scope 等于让它自称任意权限，「Scope 来自可信调用方的当次请求」当场失效。

**不做认证系统。** principal 是服务端配置的固定映射，不是登录态：没有密码、token
签发或会话 cookie。真实登录与通用 RBAC 后台不在项目范围内（ADR-0019）。因此这套
映射只适合本地演示与受信网络内的集成，不能直接当作公网身份边界。

沿用 `app/config.py` 的风格：普通 dataclass + 显式构造，测试可以直接喂任意映射，
不需要摆弄环境变量或全局单例。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from app.engine.scope import RowPolicy, Scope


class PrincipalError(Exception):
    """调用方解析失败。`code` 是可编程判定的错误码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class Principal:
    #: 请求携带的标识。
    principal_id: str
    #: 会话与聊天线程的归属键。不同 principal 必须有不同 owner_key，否则隔离失效。
    owner_key: str
    display_name: str
    #: 当次权限事实。由服务端持有，永不回传给客户端。
    scope: Scope
    #: 能不能改语义口径（草稿/校验/发布/回滚）。**与查询权限分开**：
    #: 分行能查自己的数，但不能改动影响所有人的口径。默认 False。
    can_govern: bool = False


class PrincipalRegistry:
    """固定的 principal → Scope 映射。构造时校验，未知标识一律拒绝。"""

    def __init__(self, principals: Iterable[Principal]) -> None:
        entries: dict[str, Principal] = {}
        owners: set[str] = set()
        for item in principals:
            if not item.principal_id.strip() or not item.owner_key.strip():
                raise PrincipalError("PRINCIPAL_INVALID", "principal_id 与 owner_key 不能为空。")
            if type(item.can_govern) is not bool:
                raise PrincipalError("PRINCIPAL_INVALID", "can_govern 必须是布尔值。")
            if item.principal_id in entries:
                raise PrincipalError("PRINCIPAL_INVALID", f"principal {item.principal_id} 重复。")
            if item.owner_key in owners:
                # 两个 principal 共用 owner_key 会让会话互相可见，隔离形同虚设。
                raise PrincipalError(
                    "PRINCIPAL_INVALID", f"owner_key {item.owner_key} 被多个 principal 共用。"
                )
            entries[item.principal_id] = item
            owners.add(item.owner_key)
        if not entries:
            raise PrincipalError("PRINCIPAL_INVALID", "至少需要一个 principal。")
        self._entries = entries

    def resolve(self, principal_id: str) -> Principal:
        item = self._entries.get(principal_id)
        if item is None:
            # 不列出可用标识，避免把配置面暴露给未识别的调用方。
            raise PrincipalError("UNKNOWN_PRINCIPAL", "未识别的调用方。")
        return item

    def public_view(self) -> tuple[dict[str, object], ...]:
        """给界面用的最小信息：标识、显示名与能否治理，**不含 Scope**。

        can_govern 只用于决定要不要显示治理入口；真正的拦截在每个治理端点里做。
        """
        return tuple(
            {
                "principal_id": item.principal_id,
                "display_name": item.display_name,
                "can_govern": item.can_govern,
            }
            for item in sorted(self._entries.values(), key=lambda p: p.principal_id)
        )


def demo_principals(table: str, *, head_office_extra_tables: tuple[str, ...] = ()) -> PrincipalRegistry:
    """演示域调用方。权限形状与 `scripts/demo_query.py::demo_scope` 一致。

    表名由调用方传入，不在这里硬编码 fixture，机制与演示数据分开。
    """
    return PrincipalRegistry(
        [
            Principal(
                "head-office",
                "head-office",
                "总行（全行可见）",
                Scope.of([table, *head_office_extra_tables]),
                can_govern=True,
            ),
            Principal(
                "branch-b001",
                "branch-b001",
                "B001 分行",
                Scope.of(
                    [table],
                    row_policies=(RowPolicy(table=table, column="org_no", values=("B001",)),),
                ),
            ),
            Principal(
                "branch-b002",
                "branch-b002",
                "B002 分行",
                Scope.of(
                    [table],
                    row_policies=(RowPolicy(table=table, column="org_no", values=("B002",)),),
                ),
            ),
            # 显式空 Scope：没有可见表，编译与校验都拒绝。用于权限负例。
            Principal("no-access", "no-access", "无可见表", Scope()),
        ]
    )


def chinook_principals() -> PrincipalRegistry:
    """Chinook 首批演示身份；与银行 principal 完全分开，不混用。

    国家受限用户显式包含 customer 表；否则编译器按既有契约不会加入它的行策略。
    """
    return PrincipalRegistry(
        [
            Principal(
                "chinook-manager",
                "chinook-manager",
                "Chinook 管理员",
                Scope.of(
                    ["invoice", "customer", "employee", "invoice_line", "track", "album", "artist", "genre"]
                ),
                can_govern=True,
            ),
            Principal(
                "chinook-us",
                "chinook-us",
                "美国客户经理",
                Scope.of(
                    ["invoice", "customer"],
                    row_policies=(RowPolicy(table="customer", column="country", values=("USA",)),),
                ),
            ),
            Principal("chinook-no-access", "chinook-no-access", "无可见表", Scope()),
        ]
    )
