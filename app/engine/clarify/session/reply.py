"""专用单槽补答协议；不重抽原问题、不允许返回其他业务字段。"""

from dataclasses import dataclass

from app.engine.clarify.session.errors import SessionError, fail
from app.engine.clarify.session.json_boundary import encode_json, strict_loads
from app.engine.clarify.session.models import SessionState
from app.engine.semantic.catalog import SemanticCatalog
from app.engine.understanding import ExtractionError
from app.engine.understanding.context import business_context
from app.engine.understanding.profile import BANK_MINI_PROMPT_PROFILE, PromptProfile
from app.engine.understanding.schema import validate_time
from app.llm.protocol import Message

REPLY_VERSION = "slot-reply-v1"
REPLY_PROMPT = BANK_MINI_PROMPT_PROFILE.reply_system_prompt


@dataclass(frozen=True, slots=True)
class ReplyPatch:
    status: str
    value: object
    fragments: tuple[str, ...]


def parse_reply(text, *, slot: str, answer: str) -> ReplyPatch:
    data = strict_loads(text, limit=32768, type_code="REPLY_SCHEMA_INVALID", json_code="REPLY_JSON_INVALID")
    code = "REPLY_SCHEMA_INVALID"
    encode_json(data, code=code)  # 同时拒绝溢出成inf或无法UTF-8编码的字符串。
    if not isinstance(data, dict) or set(data) != {"slot", "status", "value", "unresolved"}:
        fail(code, "补答根字段必须且只能为slot/status/value/unresolved。")
    if data["slot"] != slot or slot not in ("metric", "time_range"):
        fail(code, "不能改变待补槽位。", "slot")
    status, value, fragments = data["status"], data["value"], data["unresolved"]
    if status not in ("filled", "unclear", "restart_required"):
        fail(code, "未知补答状态。", "status")
    if not isinstance(fragments, list) or any(
        not isinstance(f, str) or not f.strip() or f not in answer for f in fragments
    ):
        fail(code, "unresolved必须为补答原文片段数组。", "unresolved")
    if status != "filled":
        if value is not None or (status == "unclear" and not fragments):
            fail(code, "未解决/重述信号的value必须null，unclear必须有原文片段。")
        return ReplyPatch(status, None, tuple(fragments))
    if fragments:
        fail(code, "filled不能包含未解决片段。", "unresolved")
    if slot == "metric":
        if (
            not isinstance(value, list)
            or not value
            or any(not isinstance(v, str) or not v.strip() for v in value)
        ):
            fail(code, "指标必须为非空字符串数组。", "value")
        metrics = list(dict.fromkeys(v.strip() for v in value))
        if len(metrics) > 1:
            return ReplyPatch("restart_required", None, ())
        value = metrics
    else:
        try:
            validate_time(value)
        except ExtractionError as exc:
            code = "REPLY_TIME_INVALID" if exc.code == "EXTRACTION_TIME_INVALID" else "REPLY_SCHEMA_INVALID"
            raise SessionError("SESSION_" + code, exc.message, path=exc.path) from exc
    return ReplyPatch(status, value, ())


def build_reply_messages(
    state: SessionState,
    answer: str,
    catalog: SemanticCatalog,
    *,
    prompt_profile: PromptProfile = BANK_MINI_PROMPT_PROFILE,
):
    intent = state.accepted_intent
    assert intent is not None and state.clarification is not None
    # 明确白名单，只投影业务概况；raw/身份/存储/物理结构不进入消息。
    time = intent.time_range
    confirmed = {
        "metric": intent.metric,
        "time": None
        if time is None
        else {
            "grain": time.grain,
            "points": [p.isoformat() for p in time.points],
            "start": time.start.isoformat() if time.start else None,
            "end": time.end.isoformat() if time.end else None,
        },
        "dimensions": list(intent.dimensions),
        "filters": [
            {"dimension": f.dimension, "operator": f.operator, "value": f.value} for f in intent.filters
        ],
        "comparison": intent.comparison,
        "top_n": intent.top_n,
        "top_n_grain": intent.top_n_grain,
        "source_mode": intent.source_mode,
        "share": {"dimension": intent.share.dimension} if intent.share else None,
    }
    base = intent.base_time_range
    if base is not None:
        # 只在两区间对比时出现；其余请求的消息保持逐字不变，回放键不漂移。
        confirmed["base_time"] = {
            "grain": base.grain,
            "points": [p.isoformat() for p in base.points],
            "start": base.start.isoformat() if base.start else None,
            "end": base.end.isoformat() if base.end else None,
        }
    payload = {
        "protocol_version": prompt_profile.reply_protocol_version,
        "question": state.accepted_question,
        "clarification": state.clarification.question,
        "pending_slot": state.pending_slot,
        "confirmed": confirmed,
        "catalog": business_context(catalog),
        "answer": answer,
    }
    return (Message("system", prompt_profile.reply_system_prompt), Message("user", encode_json(payload)))
