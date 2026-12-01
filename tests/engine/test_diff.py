"""语义版本差异（M7b 批次 1）。

重点：顺序变化必须单独报出来（哈希也认顺序），标识缺失/重复要拒绝，
以及 diff 的"语义相同"判据与 content_hash 口径一致。
"""

from __future__ import annotations

import pytest

from app.engine.semantic.bank_mini import semantic_catalog
from app.engine.semantic.catalog_document import from_document, to_document
from app.engine.semantic.diff import CatalogDiff, DiffError, diff_documents
from app.engine.semantic.repository import catalog_content_hash


def _metric(code: str, **overrides) -> dict:
    base = {
        "code": code,
        "name": code,
        "formula": "SUM(x)",
        "unit": "元",
        "domain": "asset",
        "source_tables": ["t"],
        "synonyms": [],
    }
    return {**base, **overrides}


def _doc(*metrics: dict, **extra) -> dict:
    return {"metrics": list(metrics), **extra}


# --- 基本比较 ---------------------------------------------------------------


def test_identical_documents_have_no_changes() -> None:
    doc = _doc(_metric("m1"), _metric("m2"))
    diff = diff_documents(doc, doc)
    assert diff.semantic_identical
    assert diff.changes == ()
    assert diff.reordered == ()
    assert diff.render() == ()


def test_added_and_removed() -> None:
    before = _doc(_metric("m1"))
    after = _doc(_metric("m2"))
    diff = diff_documents(before, after)
    assert [(c.namespace, c.key, c.kind) for c in diff.changes] == [
        ("metrics", "m1", "removed"),
        ("metrics", "m2", "added"),
    ]
    assert not diff.semantic_identical


def test_changed_reports_the_fields() -> None:
    before = _doc(_metric("m1", formula="SUM(x)", unit="元"))
    after = _doc(_metric("m1", formula="SUM(y)", unit="万元"))
    diff = diff_documents(before, after)
    assert len(diff.changes) == 1
    change = diff.changes[0]
    assert (change.kind, change.key) == ("changed", "m1")
    assert change.fields == ("formula", "unit")
    assert "修改 metrics m1（formula, unit）" in diff.render()


def test_nested_list_order_is_a_change() -> None:
    """同义词顺序决定别名命中，顺序变了就是内容变了。"""
    before = _doc(_metric("m1", synonyms=["余额", "贷款余额"]))
    after = _doc(_metric("m1", synonyms=["贷款余额", "余额"]))
    diff = diff_documents(before, after)
    assert diff.changes[0].fields == ("synonyms",)
    assert not diff.semantic_identical


def test_registration_order_is_reported_separately() -> None:
    """条目内容全同、只有登记顺序变：不算 changed，但必须报 reordered。"""
    before = _doc(_metric("m1"), _metric("m2"))
    after = _doc(_metric("m2"), _metric("m1"))
    diff = diff_documents(before, after)
    assert diff.changes == ()
    assert diff.reordered == ("metrics",)
    assert not diff.semantic_identical
    assert "顺序变化 metrics" in diff.render()


def test_added_entry_does_not_count_as_reorder() -> None:
    before = _doc(_metric("m1"), _metric("m2"))
    after = _doc(_metric("m0"), _metric("m1"), _metric("m2"))
    diff = diff_documents(before, after)
    assert diff.reordered == ()
    assert [c.kind for c in diff.changes] == ["added"]


def test_relations_are_keyed_by_the_join_quadruple() -> None:
    before = {
        "relations": [
            {
                "left_table": "a",
                "left_column": "org_no",
                "right_table": "b",
                "right_column": "org_no",
                "join_type": "inner",
                "cardinality": "many_to_one",
            }
        ]
    }
    after = {
        "relations": [
            {**before["relations"][0], "cardinality": "one_to_one"},
        ]
    }
    diff = diff_documents(before, after)
    assert diff.changes[0].key == "a / org_no / b / org_no"
    assert diff.changes[0].fields == ("cardinality",)


def test_meta_changes_do_not_make_it_semantically_different() -> None:
    before = _doc(_metric("m1"), revision="v1", note="旧", source="fixture")
    after = _doc(_metric("m1"), revision="v2", note="新", source="yaml")
    diff = diff_documents(before, after)
    assert diff.semantic_identical
    assert diff.meta == ("source", "note")
    assert "元信息变化 note" in diff.render()


def test_missing_namespace_is_treated_as_empty() -> None:
    diff = diff_documents({}, _doc(_metric("m1")))
    assert [(c.key, c.kind) for c in diff.changes] == [("m1", "added")]


def test_output_order_is_stable_across_calls() -> None:
    before = _doc(_metric("a"), _metric("b"))
    after = _doc(_metric("c"), _metric("d"))
    first = diff_documents(before, after)
    for _ in range(5):
        assert diff_documents(before, after) == first


# --- 拒绝无法比较的输入 -----------------------------------------------------


def test_duplicate_key_is_rejected() -> None:
    with pytest.raises(DiffError) as error:
        diff_documents(_doc(_metric("m1"), _metric("m1")), _doc())
    assert error.value.code == "DIFF_DUPLICATE_KEY"


def test_missing_identifier_is_rejected() -> None:
    with pytest.raises(DiffError) as error:
        diff_documents({"metrics": [{"name": "没有 code"}]}, {})
    assert error.value.code == "DIFF_INVALID"


@pytest.mark.parametrize("payload", [{"metrics": "不是列表"}, {"metrics": ["不是对象"]}, []])
def test_invalid_shape_is_rejected(payload) -> None:
    with pytest.raises(DiffError) as error:
        diff_documents(payload, {})
    assert error.value.code == "DIFF_INVALID"


# --- 与 content_hash 的口径交叉验证 -----------------------------------------


def test_diff_agrees_with_content_hash_on_real_catalog() -> None:
    """真实目录上：diff 说语义相同当且仅当 content_hash 相同。"""
    catalog = semantic_catalog()
    base = to_document(catalog, revision="v1")
    variants = {
        "原样": base,
        "指标倒序": {**base, "metrics": list(reversed(base["metrics"]))},
        "改公式": {
            **base,
            "metrics": [
                {**base["metrics"][0], "formula": "SUM(current_balnc_cny) * 2"},
                *base["metrics"][1:],
            ],
        },
        "只改备注": {**base, "note": "换了备注"},
    }
    for name, document in variants.items():
        diff = diff_documents(base, document)
        same_hash = catalog_content_hash(from_document(base).catalog) == catalog_content_hash(
            from_document(document).catalog
        )
        assert diff.semantic_identical == same_hash, f"{name} 上 diff 与哈希口径不一致"
    assert diff_documents(base, variants["只改备注"]).meta == ("note",)
    assert diff_documents(base, variants["指标倒序"]).reordered == ("metrics",)


def test_diff_of_a_real_roundtrip_is_empty() -> None:
    """DB → 文档 → 目录 → 文档 往返后不该报任何差异。"""
    document = to_document(semantic_catalog(), revision="v1", source="fixture", note="演示")
    again = to_document(from_document(document).catalog, revision="v1", source="fixture", note="演示")
    diff: CatalogDiff = diff_documents(document, again)
    assert diff.semantic_identical
    assert diff.meta == ()
    assert diff.render() == ()
