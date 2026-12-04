"""容器启动入口：决定用真实模型还是回放，然后复用 ``scripts.serve``。

优先级：``WENSHU_SERVE_MODE`` 显式指定 > 模型三要素齐全自动 real > replay。
显式写错时直接失败，避免"以为在用真实模型，其实在回放"。
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping

from scripts.serve import main as serve_main

_REQUIRED_FOR_REAL = ("WENSHU_LLM_BASE_URL", "WENSHU_LLM_MODEL", "WENSHU_LLM_API_KEY")


def resolve_mode(env: Mapping[str, str]) -> str:
    explicit = env.get("WENSHU_SERVE_MODE", "").strip().lower()
    if explicit in {"replay", "real"}:
        return explicit
    if explicit:
        raise ValueError(f"WENSHU_SERVE_MODE 只能是 replay / real，当前为 {explicit!r}")
    if all(env.get(name, "").strip() for name in _REQUIRED_FOR_REAL):
        return "real"
    return "replay"


def main() -> int:
    return serve_main(["--host", "0.0.0.0", "--port", "8000", "--llm-mode", resolve_mode(os.environ)])


if __name__ == "__main__":
    sys.exit(main())
