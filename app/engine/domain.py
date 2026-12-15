"""已知业务域的最小装配元数据；不做插件发现或隐式领域推断。"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from app.engine.understanding.profile import (
    BANK_MINI_PROMPT_PROFILE,
    CHINOOK_PROMPT_PROFILE,
    PromptProfile,
)
from app.engine.validation.policy import ValidationPolicy


@dataclass(frozen=True, slots=True)
class DomainSpec:
    code: str
    source_id: str
    default_revision: str
    prompt_profile: PromptProfile
    #: SQL 方言与时间/校验策略都由调用方显式注入，编译器不读环境变量或数据库配置。
    dialect: Literal["sqlite", "postgresql"] = "sqlite"
    policy: ValidationPolicy = field(default_factory=ValidationPolicy)

    def __post_init__(self) -> None:
        for name in ("code", "source_id", "default_revision"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"DomainSpec.{name} 必须是非空字符串。")
        if not isinstance(self.prompt_profile, PromptProfile):
            raise TypeError("DomainSpec.prompt_profile 必须是 PromptProfile。")
        if self.prompt_profile.domain != self.code:
            raise ValueError("DomainSpec.code 必须与 PromptProfile.domain 一致。")
        if self.dialect not in {"sqlite", "postgresql"}:
            raise ValueError("DomainSpec.dialect 只能是 sqlite 或 postgresql。")
        if not isinstance(self.policy, ValidationPolicy):
            raise TypeError("DomainSpec.policy 必须是 ValidationPolicy。")


BANK_MINI_DOMAIN = DomainSpec(
    code="bank-mini",
    source_id="demo-domain",
    default_revision="bank-mini-v1",
    prompt_profile=BANK_MINI_PROMPT_PROFILE,
    dialect="sqlite",
    policy=ValidationPolicy(),
)
CHINOOK_DOMAIN = DomainSpec(
    code="chinook",
    source_id="chinook-postgresql",
    default_revision="chinook-v1",
    prompt_profile=CHINOOK_PROMPT_PROFILE,
    dialect="postgresql",
    policy=ValidationPolicy(
        snapshot_column="invoice_date",
        time_table="invoice",
        time_semantics="event_timestamp",
        org_columns={},
        # Chinook 的维度常来自关联表：不放开这个开关，Top N 与两区间 delta
        # 就没有任何能按维度问的入口。关联仍受多对一/右端唯一约束。
        allow_join_with_delta_and_top_n=True,
        # 销售代表在 employee 上，只能经 customer 桥接：必须允许两跳以上。
        # 路径仍必须是唯一且每一跳右端唯一，表数上限独立把关。
        allow_multi_hop_joins=True,
        # 艺术家 + 客户国家的明细口径需要六张表，L4 仍独立检查上限。
        max_tables_plain=6,
    ),
)
DOMAIN_SPECS = MappingProxyType({domain.code: domain for domain in (BANK_MINI_DOMAIN, CHINOOK_DOMAIN)})


def get_domain_spec(code: str) -> DomainSpec:
    if not isinstance(code, str) or code not in DOMAIN_SPECS:
        raise ValueError(f"未知业务域：{code!r}。可选值为 bank-mini、chinook。")
    return DOMAIN_SPECS[code]
