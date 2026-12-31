"""M6 批次 2：语义目录与 YAML 工件之间的严格往返。

判据与批次 1 一致：**等价**，不是"能导入"。除了整份 ``==``，还要比登记顺序
（字典相等不看顺序，而别名命中哪条由顺序决定），并确认同一 Intent 编译出同一 SQL。

另外两类测试是这一批特有的：

* **字段集交叉断言。** 文档的键集必须与 dataclass 字段逐一对应。任何人给
  ``MetricDef`` 加字段而忘了文档，这里立刻红——否则新字段会静默丢失在往返里。
* **文本层往返。** SQL 公式里可能有连续空格或换行，而 YAML 的 plain scalar
  折行会把换行折叠成单个空格。这类损失不会影响"能否解析"，只会悄悄改掉公式。
"""

from __future__ import annotations

from dataclasses import fields, replace

import pytest
import yaml

from app.engine.compiler import compile_sql, month_end_range
from app.engine.scope import RowPolicy, Scope
from app.engine.semantic import catalog_document as document_module
from app.engine.semantic.bank_mini import TABLE, semantic_catalog
from app.engine.semantic.catalog_document import (
    DOCUMENT_VERSION,
    CatalogDocument,
    DocumentError,
    from_document,
    to_document,
)
from app.engine.semantic.dimension import DimensionDef, LevelDef
from app.engine.semantic.models import Intent, MetricDef, RelationDef
from app.engine.semantic.report import ReportDef

REVISION = "bank-mini-v1"


def round_trip(catalog=None, *, revision: str = REVISION) -> CatalogDocument:
    """目录 -> 文档 -> YAML 文本 -> 文档 -> 目录。走完整链路，不只比 dict。"""
    source = catalog or semantic_catalog()
    payload = to_document(source, revision=revision, source="test", note="往返")
    text = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)
    return from_document(yaml.safe_load(text))


# ---------------------------------------------------------------------------
# 字段集漂移防护
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("keys", "entity"),
    [
        (document_module._METRIC_KEYS, MetricDef),
        (document_module._DIMENSION_KEYS, DimensionDef),
        (document_module._RELATION_KEYS, RelationDef),
        (document_module._REPORT_KEYS, ReportDef),
    ],
)
def test_document_keys_track_dataclass_fields(keys, entity) -> None:
    assert keys == {field.name for field in fields(entity)}


def test_level_keys_are_dataclass_fields_plus_explicit_key() -> None:
    # 文档里 level 用 key 表达映射的键名；LevelDef 本身没有这个字段。
    level_fields = {field.name for field in fields(LevelDef)}
    assert level_fields | {"key"} == document_module._LEVEL_KEYS
    # 报表维度刻意不含 table：ReportDef.validate 强制 level.table 为空，
    # 因为报表只能读当前分表自己的列，不能配外部来源。将来若允许跨表，
    # 这条断言会先红，提醒同步文档格式。
    assert (level_fields - {"table"}) | {"code"} == document_module._REPORT_DIMENSION_KEYS


# ---------------------------------------------------------------------------
# 等价性
# ---------------------------------------------------------------------------


def test_document_round_trip_equals_bank_mini() -> None:
    assert round_trip().catalog == semantic_catalog()


def test_registration_order_survives_the_document() -> None:
    reference = semantic_catalog()
    loaded = round_trip().catalog
    assert list(loaded.metrics) == list(reference.metrics)
    assert list(loaded.dimensions) == list(reference.dimensions)
    assert list(loaded.reports) == list(reference.reports)
    assert list(loaded.code_map) == list(reference.code_map)


def test_alias_and_level_order_survives_the_document() -> None:
    reference = semantic_catalog()
    loaded = round_trip().catalog
    for code, metric in reference.metrics.items():
        assert loaded.metrics[code].synonyms == metric.synonyms, code
    for code, dimension in reference.dimensions.items():
        assert list(loaded.dimensions[code].levels) == list(dimension.levels), code
    for code, mapping in reference.code_map.items():
        assert list(loaded.code_map[code]) == list(mapping), code
    assert [(r.left_table, r.right_table) for r in loaded.relations] == [
        (r.left_table, r.right_table) for r in reference.relations
    ]


def test_compiled_sql_is_identical_after_the_document_round_trip() -> None:
    intent = Intent(
        metric="不良贷款率",
        time_range=month_end_range(2026, 4),
        dimensions=("机构",),
        top_n=3,
    )
    scope = Scope.of(
        [TABLE],
        row_policies=(RowPolicy(table=TABLE, column="org_no", values=("B001",), operator="eq"),),
    )
    assert compile_sql(intent, round_trip().catalog, scope=scope) == compile_sql(
        intent, semantic_catalog(), scope=scope
    )


def test_document_records_revision_and_metadata() -> None:
    payload = to_document(semantic_catalog(), revision="demo-v2", source="unit", note="备注")
    assert payload["schema_version"] == DOCUMENT_VERSION
    assert payload["revision"] == "demo-v2"
    assert payload["source"] == "unit"
    assert payload["note"] == "备注"
    # 哈希是内容的函数，不写进工件：否则会出现“文件说 X、内容算出 Y”的第三态。
    assert "content_hash" not in payload


# ---------------------------------------------------------------------------
# 文本层往返：公式里的空白必须原样保留
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "formula",
    [
        "SUM(t1.a,  t1.b)",  # 连续空格：plain scalar 若被规范化就会丢
        "SUM(t1.a)\n  + SUM(t1.b)",  # 换行：折行后会变成单空格
        "SUM(t1.a) -- 注释里有 空格 和 中文",
    ],
)
def test_formula_whitespace_survives_yaml_round_trip(formula: str) -> None:
    reference = semantic_catalog()
    squeezed = replace(
        reference,
        metrics={
            code: replace(metric, formula=formula) if code == "loan_balance" else metric
            for code, metric in reference.metrics.items()
        },
    )
    assert round_trip(squeezed).catalog.metrics["loan_balance"].formula == formula


def test_names_with_punctuation_survive_yaml_round_trip() -> None:
    reference = semantic_catalog()
    tricky = "贷款余额：含冒号, 逗号; 引号\"'与 换行"
    squeezed = replace(
        reference,
        metrics={
            code: replace(metric, name=tricky) if code == "loan_balance" else metric
            for code, metric in reference.metrics.items()
        },
    )
    assert round_trip(squeezed).catalog.metrics["loan_balance"].name == tricky


# ---------------------------------------------------------------------------
# 拒绝矩阵
# ---------------------------------------------------------------------------


def payload(catalog=None) -> dict:
    return to_document(catalog or semantic_catalog(), revision=REVISION)


def test_unknown_top_level_key_is_rejected() -> None:
    broken = payload()
    broken["extra"] = 1
    with pytest.raises(DocumentError) as error:
        from_document(broken)
    assert error.value.code == "DOCUMENT_UNKNOWN_KEY"


def test_missing_top_level_key_is_rejected() -> None:
    broken = payload()
    del broken["code_map"]
    with pytest.raises(DocumentError) as error:
        from_document(broken)
    assert error.value.code == "DOCUMENT_MISSING_KEY"


def test_missing_entity_field_is_rejected_not_defaulted() -> None:
    """少字段不按 dataclass 默认值补：默认值一改，旧工件的语义就会跟着变。"""
    broken = payload()
    del broken["metrics"][0]["unit"]
    with pytest.raises(DocumentError) as error:
        from_document(broken)
    assert error.value.code == "DOCUMENT_MISSING_KEY"
    assert "metrics[0]" in str(error.value)


def test_unknown_entity_field_is_rejected() -> None:
    broken = payload()
    broken["dimensions"][0]["dimensinos"] = "typo"
    with pytest.raises(DocumentError) as error:
        from_document(broken)
    assert error.value.code == "DOCUMENT_UNKNOWN_KEY"


def test_synonyms_as_string_is_rejected() -> None:
    broken = payload()
    broken["metrics"][0]["synonyms"] = "不良余额,不良贷款"
    with pytest.raises(DocumentError):
        from_document(broken)


def test_metrics_as_mapping_is_rejected() -> None:
    broken = payload()
    broken["metrics"] = {"npl_balance": {}}
    with pytest.raises(DocumentError):
        from_document(broken)


def test_schema_version_mismatch_is_rejected() -> None:
    broken = payload()
    broken["schema_version"] = DOCUMENT_VERSION + 1
    with pytest.raises(DocumentError) as error:
        from_document(broken)
    assert error.value.code == "DOCUMENT_VERSION_UNSUPPORTED"


def test_duplicate_code_value_display_is_rejected() -> None:
    broken = payload()
    broken["code_map"][0]["values"].append({"display": "渝北", "stored": "B999"})
    with pytest.raises(DocumentError) as error:
        from_document(broken)
    assert error.value.code == "DOCUMENT_INVALID"
    assert "码值显示名重复" in str(error.value)


def test_duplicate_level_key_is_rejected() -> None:
    broken = payload()
    broken["dimensions"][0]["levels"].append(
        {"key": "financial", "group_by": "x", "display": "", "table": ""}
    )
    with pytest.raises(DocumentError) as error:
        from_document(broken)
    assert error.value.code == "DOCUMENT_INVALID"


def test_report_referencing_unknown_metric_is_a_document_error() -> None:
    """目录级校验（SemanticCatalog.build）失败也要归为文档错误，调用方只接一种异常。"""
    broken = payload()
    broken["reports"][0]["metric_code"] = "ghost_metric"
    with pytest.raises(DocumentError) as error:
        from_document(broken)
    assert error.value.code == "DOCUMENT_INVALID"
    assert error.value.path == "catalog"


def test_empty_revision_is_rejected() -> None:
    with pytest.raises(DocumentError) as error:
        from_document(to_document(semantic_catalog(), revision="   "))
    assert error.value.code == "DOCUMENT_INVALID"


def test_invalid_value_kind_is_rejected() -> None:
    broken = payload()
    broken["dimensions"][0]["value_kind"] = "fuzzy"
    with pytest.raises(DocumentError) as error:
        from_document(broken)
    assert error.value.code == "DOCUMENT_INVALID"


# ---------------------------------------------------------------------------
# 与目录库的端到端（脚本路径）
# ---------------------------------------------------------------------------


def test_export_import_through_database_preserves_content_hash(tmp_path, pg_platform_url) -> None:
    from app.engine.semantic.repository import PgSemanticRepository, catalog_content_hash
    from app.platform_db.namespace import namespace_for_locator

    source_db = tmp_path / "catalog.sqlite"
    target_db = tmp_path / "imported.sqlite"
    source = PgSemanticRepository(pg_platform_url, namespace=namespace_for_locator(source_db))
    source.publish(REVISION, semantic_catalog(), source="test")

    text = yaml.safe_dump(
        to_document(source.load(REVISION), revision=REVISION), allow_unicode=True, sort_keys=False
    )
    artifact = tmp_path / "catalog.yaml"
    artifact.write_text(text, encoding="utf-8")

    imported = from_document(yaml.safe_load(artifact.read_text(encoding="utf-8")))
    target = PgSemanticRepository(pg_platform_url, namespace=namespace_for_locator(target_db))
    digest = target.publish(imported.revision, imported.catalog, source=imported.source)
    # 哈希是内容的函数：同内容必然同哈希，YAML 往返没有引入任何差异。
    assert digest == catalog_content_hash(semantic_catalog())
    assert target.load(REVISION) == source.load(REVISION)
