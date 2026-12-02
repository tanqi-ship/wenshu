"""本地 MCP 协议适配器，查询权限与执行仍由 QueryTools 处理。"""

from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any

from mcp import types
from mcp.server.lowlevel import Server

from app.engine.clarify.session.errors import SessionError
from app.engine.clarify.session.json_boundary import encode_json
from app.engine.tools import QueryTools, ToolObservation

_LOG = logging.getLogger(__name__)


def _tool(name: str, description: str, properties: dict, required: str) -> types.Tool:
    return types.Tool(
        name=name,
        description=description,
        inputSchema={
            "type": "object",
            "properties": properties,
            "required": [required],
            "additionalProperties": False,
        },
        annotations=types.ToolAnnotations(readOnlyHint=True),
    )


_INTENT = {
    "intent": {
        "type": "object",
        "description": "完整查询意图。使用语义目录中的指标和维度，给出统计时间。",
        "examples": [
            {
                "metrics": ["贷款余额"],
                "time": {"grain": "month_end", "points": ["2026-04-30"]},
                "unresolved": [],
            }
        ],
    }
}
_TOOLS = (
    _tool(
        "lookup_semantics",
        "查询当前语义版本中调用方可见的指标和维度。",
        {"kind": {"enum": ["metric", "dimension"]}, "name": {"type": "string", "maxLength": 128}},
        "kind",
    ),
    _tool("check_intent", "检查查询意图能否在当前权限下编译和通过校验。", _INTENT, "intent"),
    _tool("execute_intent", "编译、校验并只读执行查询意图，返回查询结果。", _INTENT, "intent"),
)
_NAMES = frozenset(tool.name for tool in _TOOLS)


def _response(payload: dict, *, error: bool) -> types.CallToolResult:
    return types.CallToolResult(
        isError=error,
        structuredContent=payload,
        content=[types.TextContent(type="text", text=encode_json(payload))],
    )


def create_mcp_server(tools: QueryTools) -> Server:
    """一个进程复用启动时绑定的调用方 Scope 和已发布目录。"""
    server = Server("wenshu")

    def failure(code: str) -> types.CallToolResult:
        return _response(asdict(ToolObservation(tools.catalogs.revision, "error", code)), error=True)

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return list(_TOOLS)

    # 输入 schema 提供给客户端。由 QueryTools 执行实际参数校验并返回稳定错误码。
    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        if name not in _NAMES:
            return failure("UNKNOWN_TOOL")
        try:
            request = encode_json(arguments)
        except SessionError:
            return failure("INVALID_ARGUMENTS")
        try:
            result = await tools.call(name, request)
            payload = asdict(result.observation)
            if result.rows is not None:
                payload["result"] = asdict(result.rows)
            return _response(payload, error=result.observation.status == "error")
        except Exception as exc:
            _LOG.error("MCP 查询工具调用失败（%s）", type(exc).__name__)
            return failure("INTERNAL_ERROR")

    return server
