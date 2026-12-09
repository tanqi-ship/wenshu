"""手写的路由 B 循环。模型选择工具，服务端决定何时结束。"""

from __future__ import annotations

import asyncio
import math
from dataclasses import asdict, dataclass, field, replace
from typing import Literal

from app.engine.clarify.session.codec import intent_payload
from app.engine.clarify.session.errors import SessionError
from app.engine.clarify.session.json_boundary import encode_json, strict_loads
from app.engine.semantic.models import Intent
from app.engine.tools import TOOL_NAMES, QueryTools, ToolResult
from app.engine.understanding.profile import BANK_MINI_PROMPT_PROFILE, PromptProfile
from app.engine.understanding.schema import MAX_RESPONSE_CHARS
from app.llm.protocol import LLMClient, LLMError, Message, ReplayMiss
from app.llm.replay import message_key

SYSTEM_PROMPT = BANK_MINI_PROMPT_PROFILE.agent_system_prompt


@dataclass(frozen=True, slots=True)
class AgentStep:
    prompt_key: str
    tool: str
    status: str
    code: str = ""


@dataclass(frozen=True, slots=True)
class AgentOutcome:
    status: Literal["answer", "clarification", "stopped"]
    code: str
    steps: tuple[AgentStep, ...]
    result: ToolResult | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class ReActAgent:
    llm: LLMClient
    max_steps: int = 6
    timeout_s: float = 20.0
    prompt_profile: PromptProfile = BANK_MINI_PROMPT_PROFILE

    def __post_init__(self) -> None:
        if not isinstance(self.prompt_profile, PromptProfile):
            raise ValueError("Agent prompt_profile 必须是 PromptProfile。")
        if type(self.max_steps) is not int or self.max_steps < 1:
            raise ValueError("Agent 步数上限须为正整数。")
        if (
            type(self.timeout_s) not in (float, int)
            or not math.isfinite(self.timeout_s)
            or self.timeout_s <= 0
        ):
            raise ValueError("Agent 超时须为有限的正秒数。")

    async def run(self, tools: QueryTools, initial: Intent, *, reason: str) -> AgentOutcome:
        if isinstance(tools, QueryTools):
            # 直接调用 Agent 也不能绕过执行边界；initial 是本次运行的权威快照。
            tools = replace(tools, initial_intent=initial)
        messages = [
            Message("system", self.prompt_profile.agent_system_prompt),
            Message(
                "user",
                encode_json(
                    {
                        "question": tools.question,
                        "catalog_revision": tools.catalogs.revision,
                        "initial_intent": intent_payload(initial),
                        "reason": reason,
                    }
                ),
            ),
        ]
        steps: list[AgentStep] = []
        prompt_key = ""
        tool_name = "model"
        deadline = asyncio.get_running_loop().time() + self.timeout_s
        try:
            async with asyncio.timeout_at(deadline):
                for _ in range(self.max_steps):
                    prompt_key = message_key(messages)
                    tool_name = "model"
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        raise TimeoutError
                    completion = await self.llm.complete(
                        tuple(messages),
                        temperature=0,
                        max_tokens=1024,
                        timeout_s=remaining,
                    )
                    action = _action(completion.text)
                    if action is None:
                        steps.append(AgentStep(prompt_key, tool_name, "error", "AGENT_ACTION_INVALID"))
                        return AgentOutcome("stopped", "AGENT_ACTION_INVALID", tuple(steps))
                    if action == {"stop": True}:
                        steps.append(AgentStep(prompt_key, "stop", "stopped"))
                        return AgentOutcome("stopped", "AGENT_STOPPED", tuple(steps))
                    tool_name = action["tool"]
                    result = await tools.call(tool_name, encode_json(action["args"]))
                    observation = result.observation
                    steps.append(AgentStep(prompt_key, tool_name, observation.status, observation.code))
                    if observation.code == "OUT_OF_SCOPE":
                        return AgentOutcome("stopped", "OUT_OF_SCOPE", tuple(steps))
                    if result.rows is not None:
                        return AgentOutcome("answer", "", tuple(steps), result)
                    if observation.status == "clarification":
                        return AgentOutcome("clarification", "", tuple(steps), result)
                    messages.extend(
                        (
                            Message("assistant", encode_json(action)),
                            Message("user", encode_json({"observation": asdict(observation)})),
                        )
                    )
        except TimeoutError:
            steps.append(AgentStep(prompt_key, tool_name, "error", "AGENT_TIMEOUT"))
            return AgentOutcome("stopped", "AGENT_TIMEOUT", tuple(steps))
        except ReplayMiss:
            raise
        except LLMError:
            steps.append(AgentStep(prompt_key, tool_name, "error", "AGENT_MODEL_ERROR"))
            return AgentOutcome("stopped", "AGENT_MODEL_ERROR", tuple(steps))
        return AgentOutcome("stopped", "AGENT_BUDGET_EXHAUSTED", tuple(steps))


def _action(text: str) -> dict | None:
    try:
        action = strict_loads(
            text, limit=MAX_RESPONSE_CHARS, type_code="INPUT_INVALID", json_code="INPUT_INVALID"
        )
        encode_json(action)
    except SessionError:
        return None
    if not isinstance(action, dict):
        return None
    if action.keys() == {"stop"} and action["stop"] is True:
        return action
    if (
        action.keys() == {"tool", "args"}
        and action["tool"] in TOOL_NAMES
        and isinstance(action["args"], dict)
    ):
        return action
    return None
