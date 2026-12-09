"""已知业务域的最小装配元数据；不做插件发现或隐式领域推断。"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType

from app.engine.understanding.profile import (
    BANK_MINI_PROMPT_PROFILE,
    CHINOOK_PROMPT_PROFILE,
    PromptProfile,
)


@dataclass(frozen=True, slots=True)
class DomainSpec:
    code: str
    source_id: str
    default_revision: str
    prompt_profile: PromptProfile

    def __post_init__(self) -> None:
        for name in ("code", "source_id", "default_revision"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"DomainSpec.{name} 必须是非空字符串。")
        if not isinstance(self.prompt_profile, PromptProfile):
            raise TypeError("DomainSpec.prompt_profile 必须是 PromptProfile。")
        if self.prompt_profile.domain != self.code:
            raise ValueError("DomainSpec.code 必须与 PromptProfile.domain 一致。")


BANK_MINI_DOMAIN = DomainSpec(
    code="bank-mini",
    source_id="demo-domain",
    default_revision="bank-mini-v1",
    prompt_profile=BANK_MINI_PROMPT_PROFILE,
)
CHINOOK_DOMAIN = DomainSpec(
    code="chinook",
    source_id="chinook-postgresql",
    default_revision="chinook-v1",
    prompt_profile=CHINOOK_PROMPT_PROFILE,
)
DOMAIN_SPECS = MappingProxyType({domain.code: domain for domain in (BANK_MINI_DOMAIN, CHINOOK_DOMAIN)})


def get_domain_spec(code: str) -> DomainSpec:
    if not isinstance(code, str) or code not in DOMAIN_SPECS:
        raise ValueError(f"未知业务域：{code!r}。可选值为 bank-mini、chinook。")
    return DOMAIN_SPECS[code]
