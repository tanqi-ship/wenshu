"""在合成 SQLite 和冻结题集上比较编译器回放与本地候选 SQL。"""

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

import yaml

from app.engine.audit import scope_digest
from app.engine.clarify.session import ClarificationService
from app.engine.clarify.session.store import MemorySessionStore
from app.engine.compiler.errors import CompileError
from app.engine.execution import ExecutionError, QueryRows, SQLiteExecutor
from app.engine.principals import demo_principals
from app.engine.query import QueryAnswer, QueryRejection, QueryService, QueryValidationError
from app.engine.scope import Scope
from app.engine.semantic.bank_mini import TABLE
from app.engine.semantic.loading import RuntimeCatalogs, load_runtime_catalogs
from app.engine.semantic.repository import catalog_content_hash
from app.engine.understanding import ExtractionError
from app.engine.validation import validate_sql
from app.llm.protocol import LLMError
from app.llm.replay import ReplayLLM
from scripts.bootstrap_demo import DEFAULT_REVISION, bootstrap
from scripts.seed_sqlite_business import FIXTURE_SQL, seed_business

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "eval/free_sql/cases.yaml"
CASSETTES = ROOT / "tests/cassettes"
MAX_SQL_CHARS = 4096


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
    for case_id, item in data.items():
        if not isinstance(item, dict):
            raise ValueError(f"{case_id} 候选须是对象。")
        kind = item.get("kind")
        if kind == "sql" and item.keys() == {"kind", "sql"} and isinstance(item["sql"], str):
            continue
        if kind == "clarify" and item.keys() == {"kind"}:
            continue
        if (
            kind == "refuse"
            and item.keys() == {"kind", "code"}
            and item.get("code")
            in (
                "UNANSWERABLE",
                "OUT_OF_SCOPE",
            )
        ):
            continue
        raise ValueError(f"{case_id} 候选须是 sql、clarify 或带拒答码的 refuse。")
    return data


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


async def _compiler(case: dict, catalogs: RuntimeCatalogs, scope: Scope, executor: SQLiteExecutor) -> Outcome:
    llm = ReplayLLM(CASSETTES / case["cassette"], inner=None, strict=True, autosave=False)
    service = QueryService(
        ClarificationService(store=MemorySessionStore(), llm=llm),
        catalogs.semantic,
        catalogs.physical,
        executor,
    )
    try:
        result = await service.start(
            case["question"], owner_key=case["principal"], catalog_revision=catalogs.revision, scope=scope
        )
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
    answers = [row for row in rows if row["expected"]["kind"] == "answer"]
    return {
        "cases": len(rows),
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


async def run(candidates_path: Path) -> dict:
    cases: list[dict[str, Any]] = yaml.safe_load(CASES.read_text(encoding="utf-8"))
    candidates = _candidate_rows(candidates_path, {case["id"] for case in cases})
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
            candidate = candidates.get(case["id"])
            rows.append(
                {
                    "id": case["id"],
                    "principal": principal_id,
                    "expected": case["expected"],
                    "candidate_kind": candidate["kind"] if candidate else None,
                    "compiler": _grade(await _compiler(case, catalogs, scope, executor), case["expected"]),
                    "free_sql": _grade(_free_sql(candidate, catalogs, scope, executor), case["expected"]),
                }
            )
    return {
        "mode": "offline_replay_and_imported_candidates",
        "catalog_revision": catalogs.revision,
        "catalog_content_hash": catalog_content_hash(catalogs.semantic),
        "cases_sha256": _digest(CASES),
        "seed_sql_sha256": _digest(FIXTURE_SQL),
        "candidates_sha256": _digest(candidates_path),
        "cassettes_sha256": {case["cassette"]: _digest(CASSETTES / case["cassette"]) for case in cases},
        "scope_sha256": scopes,
        "dialect": "sqlite",
        "sqlite_version": sqlite3.sqlite_version,
        "max_sql_chars": MAX_SQL_CHARS,
        "max_rows": executor.max_rows,
        "timeout_s": executor.timeout_s,
        "row_isolation": "separate_synthetic_sqlite_per_principal",
        "summary": {arm: _summary(rows, arm) for arm in ("compiler", "free_sql")},
        "cases": rows,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", required=True, type=Path, help="按题号索引的候选 JSON 文件")
    args = parser.parse_args(argv)
    try:
        report = asyncio.run(run(args.candidates))
    except (OSError, ValueError) as exc:
        print(f"实验无法运行：{exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
