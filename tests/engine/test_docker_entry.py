"""容器启动入口的模式选择：配置齐全才走真实模型，显式写错要失败。"""

from __future__ import annotations

import pytest

from scripts.docker_entry import resolve_mode

REAL_ENV = {
    "WENSHU_LLM_BASE_URL": "https://example.invalid/v1",
    "WENSHU_LLM_MODEL": "some-model",
    "WENSHU_LLM_API_KEY": "secret",
}


def test_explicit_mode_wins_over_detection() -> None:
    assert resolve_mode({**REAL_ENV, "WENSHU_SERVE_MODE": "replay"}) == "replay"
    assert resolve_mode({"WENSHU_SERVE_MODE": "real"}) == "real"


def test_complete_model_settings_switch_to_real() -> None:
    assert resolve_mode(REAL_ENV) == "real"


@pytest.mark.parametrize("missing", ["WENSHU_LLM_BASE_URL", "WENSHU_LLM_MODEL", "WENSHU_LLM_API_KEY"])
def test_incomplete_model_settings_fall_back_to_replay(missing: str) -> None:
    env = {key: value for key, value in REAL_ENV.items() if key != missing}
    assert resolve_mode(env) == "replay"


def test_invalid_explicit_mode_fails() -> None:
    with pytest.raises(ValueError, match="WENSHU_SERVE_MODE"):
        resolve_mode({"WENSHU_SERVE_MODE": "fake"})
