"""仅提供业务目录与显式提示词配置；不读取环境、权限或物理结构。"""

from __future__ import annotations

import json
from collections.abc import Mapping

from app.engine.semantic.catalog import SemanticCatalog, _norm
from app.engine.semantic.dimension import DimensionDef
from app.engine.semantic.models import MetricDef
from app.engine.understanding.errors import ExtractionError
from app.engine.understanding.profile import BANK_MINI_PROMPT_PROFILE, PromptProfile
from app.llm.protocol import Message

MAX_QUESTION_CHARS = 4096
MAX_CATALOG_CHARS = 32768
MAX_MATCHED_VALUES = 16
MAX_VALUE_CHARS = 80
# 兼容既有银行评测报告；新领域读取各自 profile.protocol_version。
PROTOCOL_VERSION = BANK_MINI_PROMPT_PROFILE.protocol_version
SYSTEM_PROMPT = BANK_MINI_PROMPT_PROFILE.system_prompt
MATCHED_VALUES_PROMPT = BANK_MINI_PROMPT_PROFILE.matched_values_prompt


def _error(message: str, path: str) -> None:
    raise ExtractionError("EXTRACTION_CONTEXT_INVALID", message, path=path)


def _text(value: object, path: str, *, empty: bool = False) -> str:
    if not isinstance(value, str) or (not empty and not value.strip()):
        _error("目录字段必须为" + ("字符串。" if empty else "非空字符串。"), path)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        _error("目录字段必须能编码为 UTF-8。", path)
    return value


def business_context(catalog: SemanticCatalog) -> dict:
    if not isinstance(catalog, SemanticCatalog):
        _error("必须提供 SemanticCatalog。", "catalog")
    result = {}
    for namespace, entity_type in (("metrics", MetricDef), ("dimensions", DimensionDef)):
        entities = getattr(catalog, namespace)
        if not isinstance(entities, Mapping):
            _error("目录集合必须为映射。", namespace)
        aliases: dict[str, str] = {}
        records = []
        for key, entity in entities.items():
            _text(key, namespace + ".key")
            if not isinstance(entity, entity_type):
                _error("目录实体类型非法。", namespace + "." + key)
            path = namespace + "." + key
            name = _text(entity.name, path + ".name")
            if not isinstance(entity.synonyms, (list, tuple)):
                _error("同义词必须为字符串列表。", path + ".synonyms")
            synonyms = [_text(s, path + ".synonyms") for s in entity.synonyms]
            for alias in (key, name, *synonyms):
                normalized = _norm(alias)
                if normalized in aliases and aliases[normalized] != key:
                    _error("不同实体具有相同规范化别名：" + alias, path)
                aliases[normalized] = key
            record = {"name": name, "synonyms": sorted(synonyms)}
            if namespace == "metrics":
                record["unit"] = _text(entity.unit, path + ".unit", empty=True)
            else:
                default = _text(entity.default_level, path + ".default_level", empty=True)
                if not isinstance(entity.levels, Mapping) or not entity.levels:
                    _error("维度缺少有效口径。", path)
                if default and default not in entity.levels:
                    _error("默认口径未登记。", path)
                if not default:
                    if len(entity.levels) != 1:
                        _error("多口径维度缺少默认口径。", path)
                    default = _text(next(iter(entity.levels)), path + ".default_level")
                record["default_level"] = default
            records.append((key, record))
        result[namespace] = [record for _, record in sorted(records)]
    encoded = stable_json(result)
    if len(encoded) > MAX_CATALOG_CHARS:
        _error("目录 JSON 超过 32768 字符。", "catalog")
    return result


def stable_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _matched_dimension_values(question: str, catalog: SemanticCatalog) -> list[dict[str, str]]:
    matches: list[tuple[str, str]] = []
    if not isinstance(catalog.code_map, Mapping):
        return []
    for code, dimension in catalog.dimensions.items():
        values = catalog.code_map.get(code)
        if dimension.value_kind != "coded" or not isinstance(values, Mapping):
            continue
        for name in values:
            if isinstance(name, str) and name.strip() and len(name) <= MAX_VALUE_CHARS and name in question:
                matches.append((dimension.name, name))
    matches.sort(key=lambda pair: (-len(pair[1]), pair[0], pair[1]))
    return [{"dimension": dimension, "value": name} for dimension, name in matches[:MAX_MATCHED_VALUES]]


def build_messages(
    question: str,
    catalog: SemanticCatalog,
    *,
    prompt_profile: PromptProfile = BANK_MINI_PROMPT_PROFILE,
) -> tuple[Message, Message]:
    if not isinstance(prompt_profile, PromptProfile):
        _error("必须提供 PromptProfile。", "prompt_profile")
    if not isinstance(question, str) or not question.strip() or len(question) > MAX_QUESTION_CHARS:
        raise ExtractionError(
            "EXTRACTION_INPUT_INVALID", "问题须为非空且不超过 4096 字符的字符串。", path="question"
        )
    try:
        question.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ExtractionError(
            "EXTRACTION_INPUT_INVALID", "问题必须能编码为 UTF-8。", path="question"
        ) from exc
    context = business_context(catalog)
    prompt = prompt_profile.system_prompt
    matches = _matched_dimension_values(question, catalog)
    if matches:
        enriched_context = {**context, "matched_values": matches}
        if len(stable_json(enriched_context)) <= MAX_CATALOG_CHARS:
            context = enriched_context
            prompt += prompt_profile.matched_values_prompt
    payload = {
        "protocol_version": prompt_profile.protocol_version,
        "question": question,
        "catalog": context,
    }
    return Message("system", prompt), Message("user", stable_json(payload))
