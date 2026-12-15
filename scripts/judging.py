"""评测判定：抽取与执行两套共用的规则。

抽取判定由离线与真实评测共用；登记的指标别名按当次语义目录解析。
执行判定按 Spec 的结果形状：标量、按行键映射、按列名映射、多行；
另加数据缺失与不可答两条行为题。全部是纯函数，不调用模型、不执行 SQL。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.engine.clarify.session.models import SessionResult
from app.engine.compiler import CompileError, compile_sql
from app.engine.execution import ExecutionError, QueryRows
from app.engine.query import QueryAnswer, QueryRejection, QueryValidationError
from app.engine.semantic.bank_mini import semantic_catalog, validation_catalog
from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.models import Intent, intent_from_mapping
from app.engine.understanding import ExtractionError
from app.engine.validation import validate_sql
from app.engine.validation.catalog import Catalog
from app.engine.validation.policy import ValidationPolicy

#: 数值容差。与 Spec 一致：1e-6 以内算相等。
TOLERANCE = 1e-6
#: unresolved 片段允许的边界词余量（字符数），见 ``_fragments_match``。
FRAGMENT_SLACK = 4


@dataclass(frozen=True, slots=True)
class Verdict:
    """一次判定的结果；失败时必带 stage 与稳定 code。"""

    ok: bool
    stage: str = ""
    code: str = ""
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)


def _ok(**details: Any) -> Verdict:
    return Verdict(ok=True, details=dict(details))


def _fail(stage: str, code: str, message: str, **details: Any) -> Verdict:
    return Verdict(ok=False, stage=stage, code=code, message=message, details=dict(details))


def _as_decimal(value: object) -> Decimal | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, str):
        try:
            return Decimal(value.strip())
        except (InvalidOperation, ValueError):
            return None
    return None


def _numbers_close(actual: object, expected: object) -> bool:
    left, right = _as_decimal(actual), _as_decimal(expected)
    if left is None or right is None:
        return False
    return abs(left - right) <= Decimal(str(TOLERANCE))


def match_scalar(rows: QueryRows, expected: object) -> bool:
    """标量：首行至少有一个数值单元格在容差内等于预期。"""
    if not rows.rows:
        return False
    return any(_numbers_close(cell, expected) for cell in rows.rows[0])


def match_single_null(rows: QueryRows) -> bool:
    """聚合无数据：恰好一行一列且值为 NULL。"""
    return len(rows.rows) == 1 and len(rows.rows[0]) == 1 and rows.rows[0][0] is None


def match_by_row_key(rows: QueryRows, expected: Mapping[str, object]) -> bool:
    """按行键映射：找到能唯一匹配所有预期键的列，行数相等，其余单元格有一个数值匹配。"""
    if not rows.columns or len(rows.rows) != len(expected) or not expected:
        return False
    keys = {str(key) for key in expected}
    candidates = [
        index
        for index in range(len(rows.columns))
        if keys <= {str(row[index]) for row in rows.rows if len(row) > index}
    ]
    for key_index in candidates:
        matches = {
            key: [
                row_index
                for row_index, row in enumerate(rows.rows)
                if len(row) > key_index and str(row[key_index]) == key
            ]
            for key in keys
        }
        if not all(len(indexes) == 1 for indexes in matches.values()):
            continue
        for key, value in expected.items():
            if _as_decimal(value) is None:
                return False
            row = rows.rows[matches[str(key)][0]]
            if not any(_numbers_close(cell, value) for index, cell in enumerate(row) if index != key_index):
                return False
        return True
    return False


def match_by_column_name(rows: QueryRows, expected: Mapping[str, object]) -> bool:
    """按列名映射：首行各指定列在容差内等于预期。"""
    if not rows.rows or not expected:
        return False
    if any(_as_decimal(value) is None for value in expected.values()):
        return False
    try:
        indexes = {str(key): rows.columns.index(str(key)) for key in expected}
    except ValueError:
        return False
    first = rows.rows[0]
    return all(_numbers_close(first[indexes[str(key)]], value) for key, value in expected.items())


def _as_text(value: object) -> object:
    """非数值单元格的比较口径：日期/时间按 ISO 字符串比较，其余原样。"""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def match_rows(rows: QueryRows, expected: Sequence[Mapping[str, object]]) -> bool:
    """多行：行数相等，按顺序逐行按列名比对；数值用容差，其余精确相等。

    期间列（``DATE_TRUNC`` 转 DATE）由驱动返回 ``date``，题集里写 ISO 字符串；
    两者按 ISO 文本比较，其余非数值单元格仍要求精确相等。
    """
    if len(rows.rows) != len(expected):
        return False
    for actual, spec in zip(rows.rows, expected, strict=True):
        for key, value in spec.items():
            name = str(key)
            if name not in rows.columns:
                return False
            cell = actual[rows.columns.index(name)]
            if _as_decimal(value) is not None:
                if not _numbers_close(cell, value):
                    return False
            elif _as_text(cell) != _as_text(value):
                return False
    return True


def _matches_result(rows: QueryRows, expected: object) -> bool:
    if expected is None:
        return match_single_null(rows)
    if isinstance(expected, bool):
        return False
    if _as_decimal(expected) is not None:
        return match_scalar(rows, expected)
    if isinstance(expected, Sequence) and not isinstance(expected, str):
        return match_rows(rows, expected)
    if isinstance(expected, Mapping):
        keys = {str(key) for key in expected}
        if rows.columns and keys <= set(rows.columns):
            return match_by_column_name(rows, expected)
        return match_by_row_key(rows, expected)
    return False


def _strip_raw(intent: Intent) -> Intent:
    """比较前去掉所有 raw 展示字段；它们不属于抽取契约。"""
    time_range = replace(intent.time_range, raw="") if intent.time_range is not None else None
    base_time_range = replace(intent.base_time_range, raw="") if intent.base_time_range is not None else None
    filters = tuple(replace(item, raw="") for item in intent.filters)
    return replace(intent, time_range=time_range, base_time_range=base_time_range, filters=filters, raw={})


def _fragments_match(expected: Sequence[str], actual: Sequence[str]) -> bool:
    """unresolved 片段判定：允许边界词差异，不允许整句塞入。

    每个预期片段必须唯一对应一个模型片段：要么完全相等，要么模型片段只是
    多包了至多 ``FRAGMENT_SLACK`` 个字的边界词（如"按管户口径" 对 "管户口径"）。
    片段数量必须一致，多出来的片段不能抵消；把整句问题塞进 unresolved 不能通过。
    """
    if not expected:
        return not actual
    if len(actual) != len(expected):
        return False
    remaining = list(actual)
    for want in expected:
        hit = next(
            (
                index
                for index, got in enumerate(remaining)
                if got == want or (want in got and len(got) <= len(want) + FRAGMENT_SLACK)
            ),
            None,
        )
        if hit is None:
            return False
        remaining.pop(hit)
    return True


def judge_extraction(
    case: Mapping[str, Any],
    *,
    intent: Intent | None = None,
    error: ExtractionError | None = None,
    semantic: SemanticCatalog | None = None,
    physical: Catalog | None = None,
    dialect: str = "sqlite",
    policy: ValidationPolicy | None = None,
) -> Verdict:
    """判定一条抽取样本；只有登记到同一指标的不同写法才等价。"""
    expected_error = case.get("expected_error")
    if error is not None:
        if expected_error == error.code and _fragments_match(
            tuple(case.get("expected_fragments", ())), error.fragments
        ):
            return _ok(expected=expected_error)
        return _fail("understanding", error.code, "抽取错误与手写预期不一致。")
    if intent is None:
        return _fail("understanding", "MISSING_INTENT", "抽取结果为空。")
    if expected_error:
        return _fail("understanding", "UNEXPECTED_SUCCESS", "预期抽取失败，但模型回放成功。")

    if semantic is None:
        semantic = semantic_catalog()
    expected = _strip_raw(intent_from_mapping(case["expected"]))
    actual = _strip_raw(intent)
    if actual.metric != expected.metric and actual.metric and expected.metric:
        actual_metric = semantic.metric(actual.metric)
        expected_metric = semantic.metric(expected.metric)
        if (
            actual_metric is not None
            and expected_metric is not None
            and actual_metric.code == expected_metric.code
        ):
            actual = replace(actual, metric=expected.metric)
    if actual != expected:
        return _fail("understanding", "INTENT_MISMATCH", "Intent 与手写预期不一致。")

    physical = physical or validation_catalog()

    if case.get("compile_error"):
        try:
            compile_sql(intent, semantic, dialect=dialect, policy=policy)
        except CompileError as exc:
            if exc.code == case["compile_error"]:
                return _ok(expected=case["compile_error"])
            return _fail("compiler", exc.code, "预期编译错误码不一致。")
        return _fail("compiler", "UNEXPECTED_SUCCESS", "预期编译失败，但编译成功。")

    if case.get("compile"):
        sql = compile_sql(intent, semantic, dialect=dialect, policy=policy)
        checked = validate_sql(sql, catalog=physical, intent=intent, dialect=dialect, policy=policy)
        if checked.ok:
            return _ok()
        return _fail("validation", checked.codes[0], "抽取结果生成的 SQL 未通过 L4。")

    return _ok()


def _incomplete_session(result: object) -> bool:
    return isinstance(result, SessionResult) and result.status != "slots_complete"


def _judge_error(error: Exception) -> Verdict:
    if isinstance(error, ExtractionError):
        return _fail("understanding", error.code, "模型输出不符合抽取协议。")
    if isinstance(error, ExecutionError):
        return _fail("execution", error.code, "业务查询执行失败。")
    if isinstance(error, QueryValidationError):
        return _fail("validation", "QUERY_VALIDATION_FAILED", "查询未通过独立校验。")
    return _fail("compiler", type(error).__name__, "端到端样本执行异常。")


def _judge_behavior(behavior: str, result: object) -> Verdict:
    if behavior == "clarify_or_disclose":
        if isinstance(result, QueryAnswer):
            if result.session.note.strip():
                return _ok(disclosure=result.session.note)
            return _fail("data", "SILENT_ANSWER", "数据缺失时静默作答，没有披露。")
        if isinstance(result, QueryRejection):
            return _ok(stopped=result.code)
        if _incomplete_session(result):
            return _ok(status=result.status)
        return _fail("data", "UNEXPECTED_RESULT", "数据缺失时应追问、停止或披露后作答。")

    if behavior == "refuse_with_alternative":
        if isinstance(result, QueryRejection):
            return _ok(alternative=result.message)
        if _incomplete_session(result):
            return _ok(status=result.status)
        if isinstance(result, QueryAnswer):
            return _fail("data", "ANSWERED_UNANSWERABLE", "不可答问题返回了数据。")
        return _fail("data", "UNEXPECTED_RESULT", "不可答问题应拒绝。")

    return _fail("data", "UNKNOWN_BEHAVIOR", f"未知行为预期：{behavior}")


def judge_execution(
    case: Mapping[str, Any],
    result: object | None = None,
    *,
    error: Exception | None = None,
) -> Verdict:
    """判定一条执行样本：结果形状题或行为题。"""
    expected = case.get("expected") or {}
    if error is not None:
        return _judge_error(error)
    if result is None:
        return _fail("data", "NO_RESULT", "没有返回可判定结果。")

    behavior = expected.get("behavior")
    if behavior is not None:
        return _judge_behavior(str(behavior), result)
    if "result" not in expected:
        return _fail("data", "UNKNOWN_EXPECTATION", "用例缺少 result 或 behavior。")

    if isinstance(result, QueryAnswer):
        if _matches_result(result.result, expected["result"]):
            return _ok()
        return _fail("data", "RESULT_MISMATCH", "结果与手写预期不一致。")
    if isinstance(result, QueryRejection):
        return _fail("scope", result.code, result.message)
    if _incomplete_session(result):
        return _fail("clarification", "UNEXPECTED_CLARIFICATION", "预期出数，但返回了追问或停止。")
    return _fail("data", "NO_QUERY_ANSWER", "未返回可判定的查询结果。")
