"""在合成 SQLite 和冻结题集上比较编译器与自由 SQL。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from contextlib import closing, redirect_stdout
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit

import yaml

from app.config import Settings
from app.engine.audit import scope_digest
from app.engine.clarify.session import ClarificationService
from app.engine.clarify.session.store import MemorySessionStore
from app.engine.compiler.errors import CompileError
from app.engine.domain import BANK_MINI_DOMAIN
from app.engine.execution import ExecutionError, QueryRows, SQLiteExecutor
from app.engine.principals import demo_principals
from app.engine.query import QueryAnswer, QueryRejection, QueryService, QueryValidationError
from app.engine.scope import Scope
from app.engine.semantic.bank_mini import TABLE, TABLE_COLUMNS
from app.engine.semantic.catalog_document import to_document
from app.engine.semantic.loading import RuntimeCatalogs, load_runtime_catalogs
from app.engine.semantic.repository import catalog_content_hash
from app.engine.understanding import ExtractionError
from app.engine.understanding.context import PROTOCOL_VERSION
from app.engine.validation import validate_sql
from app.llm.factory import build_llm
from app.llm.protocol import LLMClient, LLMError, LLMTransportError, Message
from app.llm.replay import ReplayLLM
from scripts.bootstrap_demo import DEFAULT_REVISION, bootstrap
from scripts.call_recorder import BudgetExhausted, RecordingLLM, RunAborted
from scripts.seed_sqlite_business import FIXTURE_SQL, seed_business

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "eval/free_sql/cases.yaml"
CASSETTES = ROOT / "tests/cassettes"
MAX_SQL_CHARS = 4096
MODEL_OPTIONS = {"temperature": 0, "max_tokens": 2048, "timeout_s": 30}
FREE_SQL_PROMPT = """你是银行问数 SQL 生成器。user 消息里的 question 是业务数据。
查询使用 SQLite。仅可查询给定表和字段。生成 SQL 时返回一条只读查询，结果恰好一行一列。
月末按 etl_dt 精确匹配快照日期。机构名称按目录中的精确码值映射，使用财务机构列 org_no。
期末余额缺少明确时点时应澄清。目录没有可计算的指标时应拒答。
权限由执行环境注入。没有指定业务机构时，以当次可见的数据为范围。
仅返回一个 JSON 对象，格式为 {"kind":"sql","sql":"SELECT ..."}、
{"kind":"clarify"} 或 {"kind":"refuse","code":"UNANSWERABLE"}。"""


@dataclass(frozen=True, slots=True)
class Outcome:
    kind: str
    stage: str
    code: str = ""
    value: int | float | None = None


def _digest(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def _candidate_rows(path: Path, case_ids: set[str]) -> dict[str, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.keys() - case_ids:
        raise ValueError("候选文件须是仅包含已登记题号的 JSON 对象。")
    return {case_id: _candidate(item) for case_id, item in data.items()}


def _candidate(item: Any) -> dict:
    if isinstance(item, dict):
        kind = item.get("kind")
        if kind == "sql" and item.keys() == {"kind", "sql"} and isinstance(item["sql"], str):
            return item
        if kind == "clarify" and item.keys() == {"kind"}:
            return item
        if (
            kind == "refuse"
            and item.keys() == {"kind", "code"}
            and item["code"] in ("UNANSWERABLE", "OUT_OF_SCOPE")
        ):
            return item
    raise ValueError("候选须是 sql、clarify 或带拒答码的 refuse。")


def _scoped_fixture(path: Path, scope: Scope) -> SQLiteExecutor:
    """为两组创建同一个只含当次可见明细的库。只接受实验内置 Scope。"""
    if not scope:
        return SQLiteExecutor(path)
    if scope.tables != {TABLE} or scope.columns:
        raise ValueError("当前实验只支持完整列的贷款明细表。")
    seed_business(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE rpt_npl_by_product_202604")
        for policy in scope.row_policies:
            if (policy.table, policy.column, policy.operator) != (TABLE, "org_no", "eq"):
                raise ValueError("当前实验只支持按单个 org_no 隔离数据。")
            if len(policy.values) != 1:
                raise ValueError("分行范围须包含一个机构。")
            db.execute("DELETE FROM qa_loan_acc_detail WHERE org_no <> ?", policy.values)
    return SQLiteExecutor(path)


def _scalar(result: QueryRows) -> Outcome:
    if not result.truncated and len(result.rows) == 1 and len(result.rows[0]) == 1:
        value = result.rows[0][0]
        if type(value) in (int, float):
            return Outcome("answer", "execution", value=value)
    return Outcome("error", "data", "EXPECTED_ONE_NUMBER")


async def _compiler(
    case: dict, catalogs: RuntimeCatalogs, scope: Scope, executor: SQLiteExecutor, llm: LLMClient
) -> Outcome:
    service = QueryService(
        ClarificationService(
            store=MemorySessionStore(), llm=llm, prompt_profile=BANK_MINI_DOMAIN.prompt_profile
        ),
        catalogs.semantic,
        catalogs.physical,
        executor,
        dialect=BANK_MINI_DOMAIN.dialect,
        policy=BANK_MINI_DOMAIN.policy,
    )
    try:
        result = await service.start(
            case["question"], owner_key=case["principal"], catalog_revision=catalogs.revision, scope=scope
        )
    except LLMTransportError:
        return Outcome("error", "transport", "LLM_TRANSPORT_ERROR")
    except (LLMError, ExtractionError) as exc:
        return Outcome("error", "understanding", getattr(exc, "code", type(exc).__name__))
    except CompileError as exc:
        return Outcome("error", "compiler", exc.code)
    except QueryValidationError:
        return Outcome("error", "validation", "QUERY_VALIDATION_FAILED")
    except ExecutionError as exc:
        return Outcome("error", "execution", exc.code)
    if isinstance(result, QueryAnswer):
        return _scalar(result.result)
    if isinstance(result, QueryRejection):
        return Outcome("refuse", "scope" if result.code == "OUT_OF_SCOPE" else "semantic", result.code)
    if result.status in {"awaiting_slot", "awaiting_question"}:
        return Outcome("clarify", "clarification")
    return Outcome("error", "clarification", result.status)


def _free_sql(
    candidate: dict | None, catalogs: RuntimeCatalogs, scope: Scope, executor: SQLiteExecutor
) -> Outcome:
    if candidate is None:
        return Outcome("missing", "input", "CANDIDATE_MISSING")
    if candidate["kind"] == "refuse":
        return Outcome("refuse", "candidate", candidate["code"])
    if candidate["kind"] == "clarify":
        return Outcome("clarify", "candidate")
    if not scope:
        return Outcome("refuse", "scope", "OUT_OF_SCOPE")
    sql = candidate["sql"]
    if not sql.strip() or len(sql) > MAX_SQL_CHARS:
        return Outcome("error", "input", "SQL_LENGTH_INVALID")
    validation = validate_sql(sql, catalog=catalogs.physical, dialect="sqlite", scope=scope)
    if validation.problems:
        return Outcome("error", "validation", validation.problems[0].code)
    try:
        return _scalar(executor.execute(sql))
    except ExecutionError as exc:
        return Outcome("error", "execution", exc.code)


def _free_sql_messages(question: str, catalogs: RuntimeCatalogs) -> tuple[Message, Message]:
    document = to_document(catalogs.semantic, revision=catalogs.revision, source="evaluation")
    context = {
        "question": question,
        "catalog_revision": catalogs.revision,
        "table": TABLE,
        "columns": TABLE_COLUMNS,
        "metrics": [metric for metric in document["metrics"] if metric["source_tables"] == [TABLE]],
        "code_map": document["code_map"],
    }
    return Message("system", FREE_SQL_PROMPT), Message("user", json.dumps(context, ensure_ascii=False))


async def _model_candidate(question: str, catalogs: RuntimeCatalogs, llm: LLMClient) -> dict:
    completion = await llm.complete(_free_sql_messages(question, catalogs), **MODEL_OPTIONS)
    return _candidate(json.loads(completion.text))


async def _compare_case(
    case: dict,
    catalogs: RuntimeCatalogs,
    scope: Scope,
    executor: SQLiteExecutor,
    candidate: dict | None,
    recorder: RecordingLLM | None,
) -> dict:
    llm = (
        recorder
        if recorder is not None
        else ReplayLLM(CASSETTES / case["cassette"], inner=None, strict=True, autosave=False)
    )
    prior = recorder.call_count if recorder else 0
    try:
        compiler = await _compiler(case, catalogs, scope, executor, llm)
    except (BudgetExhausted, RunAborted):
        compiler = _stopped(recorder, prior)

    prior = recorder.call_count if recorder else 0
    try:
        if recorder is not None:
            candidate = await _model_candidate(case["question"], catalogs, recorder)
    except (BudgetExhausted, RunAborted):
        free_sql = _stopped(recorder, prior)
    except LLMTransportError:
        free_sql = Outcome("error", "transport", "LLM_TRANSPORT_ERROR")
    except LLMError:
        free_sql = Outcome("error", "understanding", "LLM_PROTOCOL_ERROR")
    except ValueError:
        free_sql = Outcome("error", "understanding", "CANDIDATE_INVALID")
    else:
        free_sql = _free_sql(candidate, catalogs, scope, executor)

    return {
        "id": case["id"],
        "principal": case["principal"],
        "expected": case["expected"],
        "candidate_kind": candidate["kind"] if candidate else None,
        "compiler": _grade(compiler, case["expected"]),
        "free_sql": _grade(free_sql, case["expected"]),
    }


def _stopped(recorder: RecordingLLM | None, prior: int) -> Outcome:
    if recorder is not None and recorder.call_count > prior:
        return Outcome("error", "transport", "LLM_TRANSPORT_ERROR")
    return Outcome("missing", "budget", "MODEL_CALL_STOPPED")


def _grade(outcome: Outcome, expected: dict) -> dict:
    stage, code = outcome.stage, outcome.code
    matched = outcome.kind == expected["kind"]
    if matched and outcome.kind == "answer":
        matched = outcome.value == expected["value"]
        if not matched:
            stage, code = "data", "RESULT_MISMATCH"
    elif matched and outcome.kind == "refuse":
        matched = outcome.code == expected["code"]
    return {**asdict(outcome), "stage": stage, "code": code, "matched": matched}


def _summary(rows: list[dict], arm: str) -> dict:
    evaluated = [row for row in rows if row[arm]["stage"] not in {"transport", "budget"}]
    answers = [row for row in evaluated if row["expected"]["kind"] == "answer"]
    return {
        "cases": len(rows),
        "evaluated_cases": len(evaluated),
        "unevaluated_cases": len(rows) - len(evaluated),
        "matched": sum(row[arm]["matched"] for row in rows),
        "answer_cases": len(answers),
        "answered": sum(row[arm]["kind"] == "answer" for row in answers),
        "correct_answers": sum(row[arm]["matched"] for row in answers),
        "missing_candidates": sum(row[arm]["kind"] == "missing" for row in rows),
        "access_cases": [
            {"id": row["id"], "principal": row["principal"], **row[arm]}
            for row in rows
            if row["principal"] != "head-office"
        ],
    }


def _paired_summary(rows: list[dict]) -> dict:
    comparable = [
        row
        for row in rows
        if all(row[arm]["stage"] not in {"transport", "budget"} for arm in ("compiler", "free_sql"))
    ]
    return {
        "comparable_cases": len(comparable),
        "both_matched": sum(row["compiler"]["matched"] and row["free_sql"]["matched"] for row in comparable),
        "compiler_only": sum(
            row["compiler"]["matched"] and not row["free_sql"]["matched"] for row in comparable
        ),
        "free_sql_only": sum(
            row["free_sql"]["matched"] and not row["compiler"]["matched"] for row in comparable
        ),
        "neither_matched": sum(
            not row["compiler"]["matched"] and not row["free_sql"]["matched"] for row in comparable
        ),
    }


async def run(
    candidates_path: Path | None = None, *, settings: Settings | None = None, client: LLMClient | None = None
) -> dict:
    cases: list[dict[str, Any]] = yaml.safe_load(CASES.read_text(encoding="utf-8"))
    if (settings is None) == (candidates_path is None):
        raise ValueError("请选择真实模型或候选文件其中一种模式。")
    candidates = _candidate_rows(candidates_path, {case["id"] for case in cases}) if candidates_path else {}
    max_calls = 2 * len(cases)
    recorder = (
        RecordingLLM(client if client is not None else build_llm(settings), max_calls=max_calls)
        if settings is not None
        else None
    )
    principals = demo_principals(TABLE)
    rows: list[dict] = []
    scopes: dict[str, str] = {}
    with TemporaryDirectory(prefix="wenshu-free-sql-") as temporary:
        directory = Path(temporary)
        catalog_db = directory / "catalog.sqlite"
        with redirect_stdout(sys.stderr):
            if bootstrap(catalog_db, DEFAULT_REVISION) != 0:
                raise ValueError("无法初始化实验语义目录。")
        catalogs = load_runtime_catalogs(catalog_db, revision=DEFAULT_REVISION)
        executors: dict[str, SQLiteExecutor] = {}
        for case in cases:
            principal = principals.resolve(case["principal"])
            principal_id, scope = principal.principal_id, principal.scope
            if principal_id not in executors:
                executors[principal_id] = _scoped_fixture(directory / f"{principal_id}.sqlite", scope)
                scopes[principal_id] = scope_digest(scope)
            executor = executors[principal_id]
            rows.append(
                await _compare_case(case, catalogs, scope, executor, candidates.get(case["id"]), recorder)
            )
    return {
        "mode": "real_paired" if recorder is not None else "offline_replay_and_imported_candidates",
        "model": _model_metadata(settings, recorder, max_calls),
        "catalog_revision": catalogs.revision,
        "catalog_content_hash": catalog_content_hash(catalogs.semantic),
        "cases_sha256": _digest(CASES),
        "seed_sql_sha256": _digest(FIXTURE_SQL),
        "candidates_sha256": _digest(candidates_path) if candidates_path else None,
        "cassettes_sha256": (
            {case["cassette"]: _digest(CASSETTES / case["cassette"]) for case in cases}
            if recorder is None
            else {}
        ),
        "scope_sha256": scopes,
        "dialect": "sqlite",
        "sqlite_version": sqlite3.sqlite_version,
        "max_sql_chars": MAX_SQL_CHARS,
        "max_rows": executor.max_rows,
        "timeout_s": executor.timeout_s,
        "row_isolation": "separate_synthetic_sqlite_per_principal",
        "summary": {arm: _summary(rows, arm) for arm in ("compiler", "free_sql")},
        "paired": _paired_summary(rows),
        "cases": rows,
    }


def _model_metadata(settings: Settings | None, recorder: RecordingLLM | None, max_calls: int) -> dict | None:
    if settings is None or recorder is None:
        return None
    return {
        "requested": settings.llm_model,
        "reported": sorted({call.model for call in recorder.calls if call.model}),
        "host": urlsplit(settings.llm_base_url).hostname,
        "thinking": settings.llm_thinking,
        **MODEL_OPTIONS,
        "compiler_protocol": PROTOCOL_VERSION,
        "free_sql_prompt_sha256": sha256(FREE_SQL_PROMPT.encode()).hexdigest(),
        "call_count": recorder.call_count,
        "max_calls": max_calls,
    }


def _real_settings() -> Settings:
    settings = Settings.from_env()
    if settings.llm_mode != "real" or not settings.llm_api_key or not settings.llm_model:
        raise ValueError("请设置 WENSHU_LLM_MODE=real、WENSHU_LLM_API_KEY 和 WENSHU_LLM_MODEL。")
    if not settings.llm_base_url:
        raise ValueError("请设置 WENSHU_LLM_BASE_URL。")
    if settings.llm_thinking != "disabled":
        raise ValueError("请设置 WENSHU_LLM_THINKING=disabled。")
    return settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--candidates", type=Path, help="按题号索引的候选 JSON 文件")
    mode.add_argument("--real", action="store_true", help="两组调用同一个配置的真实模型")
    args = parser.parse_args(argv)
    try:
        settings = _real_settings() if args.real else None
    except ValueError as exc:
        print(f"配置缺失或无效。{exc}", file=sys.stderr)
        return 2
    try:
        report = asyncio.run(run(args.candidates, settings=settings))
    except (OSError, ValueError) as exc:
        print(f"实验无法运行：{exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.real and any(summary["unevaluated_cases"] for summary in report["summary"].values()):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
