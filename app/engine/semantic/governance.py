"""语义治理：草稿、确定性校验、发布与回滚。

ADR-0020 的验收要求决定了这一层的形状：

* 无效指标来源、歧义别名、非法关系和高风险基数**不能发布**
* 草稿校验失败**不改变当前发布版本**
* 回滚只切换读哪个 revision，**不删数据**（ADR-0025 第 2 条）

三条设计纪律：

1. **校验是纯函数。** ``validate_catalog`` 只收目录、名字目录、键和证据，不碰数据库，
   因此可以脱离存储单测，也能被将来的配置页面直接复用。
2. **公式解析复用编译器。** 用 ``parse_metric_formula`` 展开后再核对列，保证治理层
   与编译器对同一份公式的理解一致。这不违反 ADR-0005：``metrics.py`` 说的是
   *编译器*不查列存在性（那属于 L4），治理层不是编译器。
3. **基数核对 fail-closed。** 优先用 ``relation_evidence`` 的真实观测；没有观测时用
   ``physical_key`` 的 unique/primary 覆盖作为结构保证；两者都没有就拒绝发布——
   "未验证"不等于"安全"。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

from sqlglot import exp

from app.engine.compiler.errors import CompileError
from app.engine.compiler.metrics import parse_metric_formula
from app.engine.migration import (
    ComponentSpec,
    MigrationError,
    MigrationStep,
    run_migrations,
    table_version_reader,
)
from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.catalog_document import from_document, to_document
from app.engine.semantic.models import MetricDef, RelationDef
from app.engine.semantic.physical import (
    PhysicalKey,
    RelationEvidence,
    SqlitePhysicalRepository,
)
from app.engine.semantic.repository import (
    SqliteSemanticRepository,
    catalog_content_hash,
)
from app.engine.validation.catalog import Catalog

#: 探针别名。公式里的 ``{tbl}`` 会被替换成它，据此区分"绑定主表"与"显式引用别的表"。
_PROBE_ALIAS = "__governance_probe__"

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS semantic_draft (
        draft_id     TEXT PRIMARY KEY,
        document     TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        note         TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS semantic_validation_run (
        run_id       INTEGER PRIMARY KEY AUTOINCREMENT,
        draft_id     TEXT NOT NULL REFERENCES semantic_draft(draft_id),
        content_hash TEXT NOT NULL,
        ok           INTEGER NOT NULL,
        issues       TEXT NOT NULL DEFAULT '[]'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS semantic_publication (
        seq      INTEGER PRIMARY KEY AUTOINCREMENT,
        revision TEXT NOT NULL REFERENCES semantic_revision(revision),
        draft_id TEXT NOT NULL,
        run_id   INTEGER NOT NULL REFERENCES semantic_validation_run(run_id),
        note     TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS semantic_rollback (
        seq           INTEGER PRIMARY KEY AUTOINCREMENT,
        from_revision TEXT NOT NULL,
        to_revision   TEXT NOT NULL REFERENCES semantic_revision(revision),
        reason        TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS semantic_state (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
)
GOVERNANCE_MIGRATION_SPEC = ComponentSpec(
    name="catalog.governance",
    target_version=1,
    steps=(MigrationStep(1, "governance_tables", statements=_DDL),),
    detect_version=table_version_reader("semantic_draft"),
)


class GovernanceError(Exception):
    """治理操作失败。``code`` 供调用方分类。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


def _fail(code: str, message: str) -> NoReturn:
    raise GovernanceError(code, message)


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    """一条校验问题。``path`` 指向出错的资产，便于人工定位。"""

    code: str
    message: str
    path: str = ""

    def render(self) -> str:
        location = f" @ {self.path}" if self.path else ""
        return f"[{self.code}]{location} {self.message}"


@dataclass(frozen=True, slots=True)
class ValidationReport:
    content_hash: str
    issues: tuple[ValidationIssue, ...]

    @property
    def ok(self) -> bool:
        return not self.issues


# ---------------------------------------------------------------------------
# 确定性校验（纯函数）
# ---------------------------------------------------------------------------


def validate_catalog(
    catalog: SemanticCatalog,
    physical: Catalog,
    *,
    keys: tuple[PhysicalKey, ...] = (),
    evidence: tuple[RelationEvidence, ...] = (),
) -> tuple[ValidationIssue, ...]:
    """发布门禁的四类检查。返回问题列表，空列表表示可发布。

    不抛异常：校验要能一次报出全部问题，而不是撞到第一个就停——人工修草稿时
    需要看到完整清单。
    """
    issues: list[ValidationIssue] = []
    issues.extend(_check_metric_sources(catalog, physical))
    issues.extend(_check_alias_ambiguity(catalog))
    issues.extend(_check_relations(catalog, physical))
    issues.extend(_check_cardinality(catalog, keys, evidence))
    return tuple(issues)


def _table_columns(physical: Catalog, table: str) -> set[str] | None:
    return physical.columns(table)


def _check_metric_sources(catalog: SemanticCatalog, physical: Catalog) -> tuple[ValidationIssue, ...]:
    """指标来源表必须已登记，公式必须能解析，引用的列必须存在。"""
    issues: list[ValidationIssue] = []
    for code, metric in catalog.metrics.items():
        path = f"metric[{code}]"
        if not metric.source_tables:
            issues.append(ValidationIssue("METRIC_SOURCE_MISSING", "没有登记来源表。", path))
            continue
        for table in metric.source_tables:
            if _table_columns(physical, table) is None:
                issues.append(ValidationIssue("METRIC_SOURCE_UNKNOWN", f"来源表未登记：{table}。", path))
        issues.extend(_check_formula_columns(metric, physical, path))
    return tuple(issues)


def _check_formula_columns(metric: MetricDef, physical: Catalog, path: str) -> tuple[ValidationIssue, ...]:
    """用编译器的展开逻辑解析公式，再核对每个列引用。"""
    try:
        expression = parse_metric_formula(metric, alias=_PROBE_ALIAS)
    except CompileError as exc:
        return (ValidationIssue("FORMULA_INVALID", str(exc), path),)
    issues: list[ValidationIssue] = []
    primary = metric.source_tables[0] if metric.source_tables else ""
    for column in expression.find_all(exp.Column):
        name = column.name
        qualifier = column.table
        # 探针别名表示"绑定主表"；其余限定名是公式作者显式引用的别的表。
        table = primary if qualifier.casefold() == _PROBE_ALIAS.casefold() else qualifier
        if not table:
            issues.append(ValidationIssue("FORMULA_COLUMN_UNBOUND", f"列 {name} 没有表归属。", path))
            continue
        columns = _table_columns(physical, table)
        if columns is None:
            issues.append(ValidationIssue("FORMULA_TABLE_UNKNOWN", f"公式引用了未登记的表：{table}。", path))
        elif name.casefold() not in columns:
            issues.append(
                ValidationIssue("FORMULA_COLUMN_UNKNOWN", f"公式引用了不存在的列：{table}.{name}。", path)
            )
    return tuple(issues)


def _check_alias_ambiguity(catalog: SemanticCatalog) -> tuple[ValidationIssue, ...]:
    """同一个名字不能指向两个指标或两个维度。

    别名歧义会让"查不良余额"静默命中另一条定义，属于必须在发布前拦住的事故。
    """
    issues: list[ValidationIssue] = []
    for namespace, entries in (
        ("metric", [(m.code, (m.code, m.name, *m.synonyms)) for m in catalog.metrics.values()]),
        ("dimension", [(d.code, (d.code, d.name, *d.synonyms)) for d in catalog.dimensions.values()]),
    ):
        owners: dict[str, list[str]] = {}
        for code, names in entries:
            for name in names:
                key = name.strip().casefold()
                if key:
                    owners.setdefault(key, []).append(code)
        for key, codes in owners.items():
            if len(set(codes)) > 1:
                issues.append(
                    ValidationIssue(
                        "ALIAS_AMBIGUOUS",
                        f"{namespace} 别名 {key!r} 同时指向 {sorted(set(codes))}。",
                        f"{namespace}[{key}]",
                    )
                )
    return tuple(issues)


def _check_relations(catalog: SemanticCatalog, physical: Catalog) -> tuple[ValidationIssue, ...]:
    """关系两端的表与列都必须已登记。"""
    issues: list[ValidationIssue] = []
    for index, relation in enumerate(catalog.relations):
        path = f"relation[{index}]"
        for table, column in (
            (relation.left_table, relation.left_column),
            (relation.right_table, relation.right_column),
        ):
            columns = _table_columns(physical, table)
            if columns is None:
                issues.append(
                    ValidationIssue("RELATION_TABLE_UNKNOWN", f"关系引用了未登记的表：{table}。", path)
                )
            elif column.casefold() not in columns:
                issues.append(
                    ValidationIssue(
                        "RELATION_COLUMN_UNKNOWN", f"关系引用了不存在的列：{table}.{column}。", path
                    )
                )
    return tuple(issues)


def _unique_by_key(keys: tuple[PhysicalKey, ...], table: str, column: str) -> bool:
    """连接列是否被单列 unique/primary 键覆盖。

    只认**单列**键：复合唯一键 (a, b) 不保证 a 单独唯一，拿它当唯一性证据会放过扩行。
    """
    target = column.strip().casefold()
    for key in keys:
        if key.table.strip().casefold() != table.strip().casefold():
            continue
        if key.kind not in {"primary", "unique"}:
            continue
        if len(key.columns) == 1 and key.columns[0].strip().casefold() == target:
            return True
    return False


def _check_cardinality(
    catalog: SemanticCatalog,
    keys: tuple[PhysicalKey, ...],
    evidence: tuple[RelationEvidence, ...],
) -> tuple[ValidationIssue, ...]:
    """核对基数声明与唯一性证据。声明不代替观测（``models.py`` 的原话）。"""
    issues: list[ValidationIssue] = []
    observed = {
        (
            item.left_table.casefold(),
            item.left_column.casefold(),
            item.right_table.casefold(),
            item.right_column.casefold(),
        ): item
        for item in evidence
    }
    for index, relation in enumerate(catalog.relations):
        path = f"relation[{index}]"
        cardinality = relation.cardinality
        if cardinality == "many_to_many":
            issues.append(
                ValidationIssue("CARDINALITY_HIGH_RISK", "多对多关系会双向扩行，不允许发布。", path)
            )
            continue
        if cardinality == "unknown":
            # 声明就是"不知道"，不假装验证过；编译器不会据此做唯一性假设。
            continue
        # 只核对声明真正要求的那一端：多对一只要求右端唯一，左端本来就可以重复。
        # 多求一端证据会把合法配置误判为无法验证。
        required = {
            "many_to_one": ("right",),
            "one_to_many": ("left",),
            "one_to_one": ("left", "right"),
        }[cardinality]
        results: dict[str, bool | None] = {}
        for side in required:
            table, column = (
                (relation.right_table, relation.right_column)
                if side == "right"
                else (relation.left_table, relation.left_column)
            )
            results[side] = _resolve_uniqueness(table, column, relation, keys, observed, side=side)
        if any(value is None for value in results.values()):
            issues.append(
                ValidationIssue(
                    "CARDINALITY_UNVERIFIED",
                    f"声明 {cardinality} 但缺少唯一性证据（观测或单列唯一键），无法核对扩行风险。",
                    path,
                )
            )
            continue
        if cardinality == "many_to_one" and not results["right"]:
            issues.append(
                ValidationIssue("CARDINALITY_MISMATCH", "声明多对一，但右表连接列不唯一，会扩行。", path)
            )
        if cardinality == "one_to_many" and not results["left"]:
            issues.append(
                ValidationIssue("CARDINALITY_MISMATCH", "声明一对多，但左表连接列不唯一，会扩行。", path)
            )
        if cardinality == "one_to_one" and not (results["right"] and results["left"]):
            issues.append(
                ValidationIssue("CARDINALITY_MISMATCH", "声明一对一，但至少一端连接列不唯一。", path)
            )
    return tuple(issues)


def _resolve_uniqueness(
    table: str,
    column: str,
    relation: RelationDef,
    keys: tuple[PhysicalKey, ...],
    observed: dict[tuple[str, str, str, str], RelationEvidence],
    *,
    side: str,
) -> bool | None:
    """唯一性来源：真实观测优先，其次单列唯一键；都没有返回 ``None``。

    ``relation_evidence`` 只记录**右端**连接列的唯一性（批次 3 的表形状），
    所以左端只能靠键的结构保证。DDL 的 UNIQUE 约束由数据库强制，比基数声明强。
    """
    if side == "right":
        item = observed.get(
            (
                relation.left_table.casefold(),
                relation.left_column.casefold(),
                relation.right_table.casefold(),
                relation.right_column.casefold(),
            )
        )
        if item is not None:
            return item.right_unique
    return True if _unique_by_key(keys, table, column) else None


# ---------------------------------------------------------------------------
# 状态机：草稿 -> 校验 -> 发布 -> 回滚
# ---------------------------------------------------------------------------


class SemanticGovernance:
    """语义治理的存储与状态切换。

    发布分两步且**顺序就是安全保证**：先写不可变 revision（写了也不影响
    当前版本），再在一个事务里写发布记录并切指针。第二步失败时旧版本仍是
    当前版本，只是多了一个没人读的 revision；重试时同内容 publish 是 no-op。
    反过来（先切指针再写 revision）就会造出"当前版本指向不存在目录"的事故。
    """

    def __init__(
        self,
        repository: SqliteSemanticRepository,
        physical: SqlitePhysicalRepository,
        *,
        source_id: str = "demo-domain",
    ) -> None:
        self.repository = repository
        self.physical = physical
        self.source_id = source_id

    @property
    def path(self) -> Path:
        return self.repository.path

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.row_factory = sqlite3.Row
        return connection

    def initialize(self) -> None:
        # semantic_publication 引用 semantic_revision，那张表由语义仓储建。
        self.repository.initialize()
        self.physical.initialize()
        with closing(self._connect()) as db:
            try:
                run_migrations(db, GOVERNANCE_MIGRATION_SPEC)
            except MigrationError as exc:
                _fail(exc.code, str(exc))

    # -- 草稿 --------------------------------------------------------------
    def save_draft(self, draft_id: str, catalog: SemanticCatalog, *, note: str = "") -> str:
        """整份保存草稿。草稿复用批次 2 的文档格式，不另建一套资产表。"""
        if not draft_id.strip():
            _fail("DRAFT_INVALID", "草稿标识不能为空。")
        if not catalog:
            _fail("DRAFT_INVALID", "空目录不是一份可校验的草稿。")
        self.initialize()
        document = to_document(catalog, revision=draft_id.strip(), source="draft", note=note)
        text = json.dumps(document, ensure_ascii=False, sort_keys=True)
        digest = catalog_content_hash(catalog)
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO semantic_draft (draft_id, document, content_hash, note)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(draft_id) DO UPDATE SET document = excluded.document,"
                " content_hash = excluded.content_hash, note = excluded.note",
                (draft_id.strip(), text, digest, note),
            )
        return digest

    def load_draft(self, draft_id: str) -> SemanticCatalog:
        self.initialize()
        with closing(self._connect()) as db:
            row = db.execute("SELECT document FROM semantic_draft WHERE draft_id = ?", (draft_id,)).fetchone()
        if row is None:
            _fail("DRAFT_NOT_FOUND", f"没有这份草稿：{draft_id}。")
        return from_document(json.loads(row["document"])).catalog

    def load_draft_document(self, draft_id: str) -> dict[str, object]:
        """读回草稿的原始文档（含备注）。配置页要看到提交时的样子，而不是重建一份。"""
        self.initialize()
        with closing(self._connect()) as db:
            row = db.execute("SELECT document FROM semantic_draft WHERE draft_id = ?", (draft_id,)).fetchone()
        if row is None:
            _fail("DRAFT_NOT_FOUND", f"没有这份草稿：{draft_id}。")
        return json.loads(row["document"])

    def drafts(self) -> tuple[str, ...]:
        self.initialize()
        with closing(self._connect()) as db:
            return tuple(
                row[0] for row in db.execute("SELECT draft_id FROM semantic_draft ORDER BY draft_id")
            )

    # -- 校验 --------------------------------------------------------------
    def validate_draft(self, draft_id: str) -> ValidationReport:
        """跑一次确定性校验并留下运行记录。失败不抛异常，返回问题清单。"""
        catalog = self.load_draft(draft_id)
        exploration_issues = (
            ()
            if catalog.exploration is None
            else tuple(
                ValidationIssue("EXPLORATION_REFERENCE_INVALID", message, "exploration")
                for message in catalog.exploration.issues(
                    metrics=catalog.metrics,
                    dimensions=catalog.dimensions,
                    tables=self.physical.load_tables(self.source_id),
                    keys=self.physical.load_keys(self.source_id),
                    source_id=self.source_id,
                )
            )
        )
        report = ValidationReport(
            content_hash=catalog_content_hash(catalog),
            issues=validate_catalog(
                catalog,
                self.physical.load_catalog(self.source_id),
                keys=self.physical.load_keys(self.source_id),
                evidence=self.physical.load_evidence(self.source_id),
            )
            + exploration_issues,
        )
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO semantic_validation_run (draft_id, content_hash, ok, issues)"
                " VALUES (?, ?, ?, ?)",
                (
                    draft_id,
                    report.content_hash,
                    int(report.ok),
                    json.dumps(
                        [{"code": i.code, "message": i.message, "path": i.path} for i in report.issues],
                        ensure_ascii=False,
                    ),
                ),
            )
        return report

    # -- 发布 --------------------------------------------------------------
    def publish_draft(self, draft_id: str, revision: str, *, note: str = "") -> str:
        """校验通过才发布，并切当前版本。

        **重新跑校验**而不复用旧的运行记录：草稿可能已经改过，拿过期结果
        放行等于把门禁拆了。校验失败时不写 revision、不写发布记录、不改指针。
        """
        catalog = self.load_draft(draft_id)
        report = self.validate_draft(draft_id)
        if report.content_hash != catalog_content_hash(catalog):
            _fail("DRAFT_CHANGED", "草稿在发布期间已变化，请重新校验。")
        if not report.ok:
            _fail(
                "VALIDATION_FAILED",
                "草稿未通过发布门禁：" + "；".join(i.render() for i in report.issues),
            )
        digest = self.repository.publish(revision, catalog, source=f"draft:{draft_id}", note=note)
        with closing(self._connect()) as db, db:
            run_id = db.execute(
                "SELECT run_id FROM semantic_validation_run"
                " WHERE draft_id = ? AND content_hash = ? AND ok = 1"
                " ORDER BY run_id DESC LIMIT 1",
                (draft_id, report.content_hash),
            ).fetchone()
            if run_id is None:
                _fail("VALIDATION_RUN_MISSING", "找不到本次校验通过的运行记录。")
            db.execute(
                "INSERT INTO semantic_publication (revision, draft_id, run_id, note) VALUES (?, ?, ?, ?)",
                (revision, draft_id, run_id[0], note),
            )
            db.execute(
                "INSERT INTO semantic_state (key, value) VALUES ('current_revision', ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (revision,),
            )
        return digest

    # -- 回滚 --------------------------------------------------------------
    def rollback(self, to_revision: str, *, reason: str = "") -> None:
        """切回一个**曾经发布过**的版本。不删任何数据（ADR-0025 第 2 条）。"""
        self.initialize()
        current = self.current_revision()
        if current is None:
            _fail("NO_CURRENT_REVISION", "还没有当前发布版本，无法回滚。")
        if to_revision == current:
            _fail("ROLLBACK_NO_OP", f"目标版本就是当前版本：{to_revision}。")
        with closing(self._connect()) as db, db:
            published = db.execute(
                "SELECT 1 FROM semantic_publication WHERE revision = ? LIMIT 1", (to_revision,)
            ).fetchone()
            if published is None:
                _fail("REVISION_NOT_PUBLISHED", f"版本从未发布过，不能回滚到它：{to_revision}。")
            db.execute(
                "INSERT INTO semantic_rollback (from_revision, to_revision, reason) VALUES (?, ?, ?)",
                (current, to_revision, reason),
            )
            db.execute(
                "UPDATE semantic_state SET value = ? WHERE key = 'current_revision'",
                (to_revision,),
            )

    # -- 只读状态 ----------------------------------------------------------
    def current_revision(self) -> str | None:
        self.initialize()
        with closing(self._connect()) as db:
            row = db.execute("SELECT value FROM semantic_state WHERE key = 'current_revision'").fetchone()
        return row[0] if row else None

    def current_catalog(self) -> SemanticCatalog:
        """读当前版本的目录。没有当前版本时报错，不静默返回空目录。"""
        revision = self.current_revision()
        if revision is None:
            _fail("NO_CURRENT_REVISION", "还没有当前发布版本。")
        return self.repository.load(revision)

    def publications(self) -> tuple[dict[str, object], ...]:
        self.initialize()
        with closing(self._connect()) as db:
            return tuple(
                dict(row)
                for row in db.execute(
                    "SELECT seq, revision, draft_id, run_id, note FROM semantic_publication ORDER BY seq"
                )
            )

    def rollbacks(self) -> tuple[dict[str, object], ...]:
        self.initialize()
        with closing(self._connect()) as db:
            return tuple(
                dict(row)
                for row in db.execute(
                    "SELECT seq, from_revision, to_revision, reason FROM semantic_rollback ORDER BY seq"
                )
            )
