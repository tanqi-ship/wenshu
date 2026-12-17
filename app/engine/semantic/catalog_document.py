"""语义目录 ↔ 文档结构的纯函数转换，供 YAML 导入导出与审查使用。

**这一层不碰 PyYAML。** 它只处理 ``dict`` / ``list`` / 标量，YAML 的序列化留在
``scripts/catalog_yaml.py``：``app/`` 不因此新增运行时依赖，测试也可以直接喂字典
（与 ``scripts/golden.py::cases_from_payload`` 同一个路子）。

三条刻意的严格：

* **键必须完全匹配。** 少一个键不按 dataclass 默认值补，多一个键不忽略。
  否则 ``dimensions`` 写成 ``dimension`` 会"导入成功但少了维度"，而 dataclass
  默认值一旦调整，旧工件的语义会跟着变——档案格式必须自洽。
* **顺序用列表表达。** 同义词、码值、level、报表分区全部是 ``list``，不写成映射：
  别名命中哪一条、报表列怎么排，都取决于登记顺序。
* **不写内容哈希。** 哈希是内容的函数，写进文件只会造出"文件说 X、内容算出 Y"
  的第三种状态。版本标识（``revision``）才是需要落进工件的东西。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import NoReturn

from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.dimension import DimensionDef, LevelDef
from app.engine.semantic.exploration import ExplorationCatalog
from app.engine.semantic.models import MetricDef, RelationDef
from app.engine.semantic.report import ReportDef

#: 文档结构版本。与目录库的 ``SCHEMA_VERSION`` 独立演进：前者是工件格式，
#: 后者是表结构。
DOCUMENT_VERSION = 1

# 顶层键。source/note 可省略，其余必须出现。
_TOP_KEYS = frozenset(
    {
        "schema_version",
        "revision",
        "source",
        "note",
        "metrics",
        "dimensions",
        "relations",
        "reports",
        "code_map",
    }
)
_METRIC_KEYS = frozenset({"code", "name", "formula", "unit", "domain", "source_tables", "synonyms"})
_DIMENSION_KEYS = frozenset({"code", "name", "default_level", "value_kind", "synonyms", "levels"})
_LEVEL_KEYS = frozenset({"key", "group_by", "display", "table"})
_RELATION_KEYS = frozenset(
    {"left_table", "left_column", "right_table", "right_column", "join_type", "cardinality"}
)
_REPORT_KEYS = frozenset({"metric_code", "value_column", "month_column", "dimensions", "partitions"})
_REPORT_DIMENSION_KEYS = frozenset({"code", "group_by", "display"})
_PARTITION_KEYS = frozenset({"month", "table"})
_CODE_VALUE_KEYS = frozenset({"display", "stored"})

_JOIN_TYPES = frozenset({"INNER", "LEFT", "RIGHT"})
_CARDINALITIES = frozenset({"unknown", "one_to_one", "many_to_one", "one_to_many", "many_to_many"})


class DocumentError(Exception):
    """文档结构不合法。``path`` 指向出错位置，便于人工修 YAML。"""

    def __init__(self, code: str, message: str, path: str = "") -> None:
        location = f" @ {path}" if path else ""
        super().__init__(f"[{code}]{location} {message}")
        self.code = code
        self.path = path


def _fail(code: str, message: str, path: str = "") -> NoReturn:
    raise DocumentError(code, message, path)


def _mapping(value: object, keys: frozenset[str], path: str) -> Mapping[str, object]:
    """键集必须完全等于 ``keys``：缺字段与多余字段都算错。"""
    if not isinstance(value, Mapping):
        _fail("DOCUMENT_INVALID", f"应为映射，当前是 {type(value).__name__}。", path)
    actual = set(value)
    if any(not isinstance(key, str) for key in actual):
        _fail("DOCUMENT_INVALID", "键必须是字符串。", path)
    unknown = actual - keys
    missing = keys - actual
    if unknown:
        _fail("DOCUMENT_UNKNOWN_KEY", f"未知字段：{', '.join(sorted(unknown))}。", path)
    if missing:
        _fail("DOCUMENT_MISSING_KEY", f"缺少字段：{', '.join(sorted(missing))}。", path)
    return value


def _sequence(value: object, path: str) -> list[object]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        _fail("DOCUMENT_INVALID", f"应为列表，当前是 {type(value).__name__}。", path)
    return list(value)


def _text(value: object, path: str) -> str:
    if not isinstance(value, str):
        _fail("DOCUMENT_INVALID", f"应为字符串，当前是 {type(value).__name__}。", path)
    return value


def _required_text(value: object, path: str) -> str:
    text = _text(value, path)
    if not text.strip():
        _fail("DOCUMENT_INVALID", "不能为空。", path)
    return text


def _terms(value: object, path: str) -> tuple[str, ...]:
    items = tuple(_required_text(item, f"{path}[]") for item in _sequence(value, path))
    if len(set(items)) != len(items):
        _fail("DOCUMENT_INVALID", "存在重复项。", path)
    return items


def _choice(value: object, allowed: frozenset[str], path: str) -> str:
    text = _text(value, path)
    if text not in allowed:
        _fail("DOCUMENT_INVALID", f"只能是 {', '.join(sorted(allowed))}，当前是 {text!r}。", path)
    return text


# ---------------------------------------------------------------------------
# 目录 -> 文档
# ---------------------------------------------------------------------------


def to_document(
    catalog: SemanticCatalog,
    *,
    revision: str,
    source: str = "",
    note: str = "",
) -> dict[str, object]:
    """把目录展开成自洽的文档。所有字段都写出来，不省略空值。"""
    if not isinstance(catalog, SemanticCatalog):
        _fail("DOCUMENT_INVALID", "catalog 必须是 SemanticCatalog。", "catalog")
    metrics = [
        {
            "code": metric.code,
            "name": metric.name,
            "formula": metric.formula,
            "unit": metric.unit,
            "domain": metric.domain,
            "source_tables": list(metric.source_tables),
            "synonyms": list(metric.synonyms),
        }
        for metric in catalog.metrics.values()
    ]
    dimensions = [
        {
            "code": dimension.code,
            "name": dimension.name,
            "default_level": dimension.default_level,
            "value_kind": dimension.value_kind,
            "synonyms": list(dimension.synonyms),
            "levels": [
                {
                    "key": key,
                    "group_by": level.group_by,
                    "display": level.display,
                    "table": level.table,
                }
                for key, level in dimension.levels.items()
            ],
        }
        for dimension in catalog.dimensions.values()
    ]
    relations = [
        {
            "left_table": relation.left_table,
            "left_column": relation.left_column,
            "right_table": relation.right_table,
            "right_column": relation.right_column,
            "join_type": relation.join_type,
            "cardinality": relation.cardinality,
        }
        for relation in catalog.relations
    ]
    reports = [
        {
            "metric_code": report.metric_code,
            "value_column": report.value_column,
            "month_column": report.month_column,
            "dimensions": [
                {"code": code, "group_by": level.group_by, "display": level.display}
                for code, level in report.dimensions.items()
            ],
            "partitions": [{"month": month, "table": table} for month, table in report.partitions.items()],
        }
        for report in catalog.reports.values()
    ]
    code_map = [
        {
            "dimension": dimension_code,
            "values": [{"display": display, "stored": stored} for display, stored in mapping.items()],
        }
        for dimension_code, mapping in catalog.code_map.items()
    ]
    return {
        **({"exploration": catalog.exploration.model_dump(mode="json")} if catalog.exploration else {}),
        "schema_version": 2 if catalog.exploration else DOCUMENT_VERSION,
        "revision": revision,
        "source": source,
        "note": note,
        "metrics": metrics,
        "dimensions": dimensions,
        "relations": relations,
        "reports": reports,
        "code_map": code_map,
    }


# ---------------------------------------------------------------------------
# 文档 -> 目录
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CatalogDocument:
    """一份可导入的语义工件。"""

    revision: str
    catalog: SemanticCatalog
    source: str = ""
    note: str = ""


def from_document(payload: object) -> CatalogDocument:
    """严格解析文档并重建目录。

    目录级校验（报表引用已登记指标/维度、严格维度码值索引）仍由
    ``SemanticCatalog.build`` 负责；这里只管形状、类型与版本。
    """
    extended = isinstance(payload, Mapping) and "exploration" in payload
    document = _mapping(payload, _TOP_KEYS | {"exploration"} if extended else _TOP_KEYS, "document")
    version = document["schema_version"]
    if type(version) is not int or version != (2 if extended else DOCUMENT_VERSION):
        _fail(
            "DOCUMENT_VERSION_UNSUPPORTED",
            f"工件结构版本是 {version!r}，当前文档形状需要版本 {2 if extended else DOCUMENT_VERSION}。",
            "schema_version",
        )

    metrics = [
        _metric(item, f"metrics[{index}]")
        for index, item in enumerate(_sequence(document["metrics"], "metrics"))
    ]
    dimensions = [
        _dimension(item, f"dimensions[{index}]")
        for index, item in enumerate(_sequence(document["dimensions"], "dimensions"))
    ]
    relations = [
        _relation(item, f"relations[{index}]")
        for index, item in enumerate(_sequence(document["relations"], "relations"))
    ]
    reports = [
        _report(item, f"reports[{index}]")
        for index, item in enumerate(_sequence(document["reports"], "reports"))
    ]
    code_map = _code_map(document["code_map"])

    try:
        catalog = SemanticCatalog.build(
            metrics=metrics,
            dimensions=dimensions,
            relations=relations,
            code_map=code_map,
            reports=reports,
            exploration=ExplorationCatalog.model_validate(document["exploration"]) if extended else None,
        )
    except ValueError as exc:
        # 目录级校验（报表引用、严格码值索引）也归为文档错误：
        # 调用方只该接一种异常，否则 YAML 里写错一处要分两条路径处理。
        _fail("DOCUMENT_INVALID", str(exc), "catalog")
    return CatalogDocument(
        revision=_required_text(document["revision"], "revision"),
        catalog=catalog,
        source=_text(document["source"], "source"),
        note=_text(document["note"], "note"),
    )


def _metric(value: object, path: str) -> MetricDef:
    item = _mapping(value, _METRIC_KEYS, path)
    return MetricDef(
        code=_required_text(item["code"], f"{path}.code"),
        name=_required_text(item["name"], f"{path}.name"),
        formula=_required_text(item["formula"], f"{path}.formula"),
        unit=_text(item["unit"], f"{path}.unit"),
        domain=_text(item["domain"], f"{path}.domain"),
        source_tables=_terms(item["source_tables"], f"{path}.source_tables"),
        synonyms=_terms(item["synonyms"], f"{path}.synonyms"),
    )


def _dimension(value: object, path: str) -> DimensionDef:
    item = _mapping(value, _DIMENSION_KEYS, path)
    levels: dict[str, LevelDef] = {}
    for index, raw in enumerate(_sequence(item["levels"], f"{path}.levels")):
        level_path = f"{path}.levels[{index}]"
        entry = _mapping(raw, _LEVEL_KEYS, level_path)
        key = _required_text(entry["key"], f"{level_path}.key")
        if key in levels:
            _fail("DOCUMENT_INVALID", f"level 重复：{key!r}。", level_path)
        levels[key] = LevelDef(
            group_by=_required_text(entry["group_by"], f"{level_path}.group_by"),
            display=_text(entry["display"], f"{level_path}.display"),
            table=_text(entry["table"], f"{level_path}.table"),
        )
    return DimensionDef(
        code=_required_text(item["code"], f"{path}.code"),
        name=_required_text(item["name"], f"{path}.name"),
        levels=levels,
        default_level=_text(item["default_level"], f"{path}.default_level"),
        synonyms=_terms(item["synonyms"], f"{path}.synonyms"),
        value_kind=_choice(
            item["value_kind"], frozenset({"coded", "high_cardinality"}), f"{path}.value_kind"
        ),  # type: ignore[arg-type]
    )


def _relation(value: object, path: str) -> RelationDef:
    item = _mapping(value, _RELATION_KEYS, path)
    return RelationDef(
        left_table=_required_text(item["left_table"], f"{path}.left_table"),
        left_column=_required_text(item["left_column"], f"{path}.left_column"),
        right_table=_required_text(item["right_table"], f"{path}.right_table"),
        right_column=_required_text(item["right_column"], f"{path}.right_column"),
        join_type=_choice(item["join_type"], _JOIN_TYPES, f"{path}.join_type"),  # type: ignore[arg-type]
        cardinality=_choice(item["cardinality"], _CARDINALITIES, f"{path}.cardinality"),  # type: ignore[arg-type]
    )


def _report(value: object, path: str) -> ReportDef:
    item = _mapping(value, _REPORT_KEYS, path)
    dimensions: dict[str, LevelDef] = {}
    for index, raw in enumerate(_sequence(item["dimensions"], f"{path}.dimensions")):
        dim_path = f"{path}.dimensions[{index}]"
        entry = _mapping(raw, _REPORT_DIMENSION_KEYS, dim_path)
        code = _required_text(entry["code"], f"{dim_path}.code")
        if code in dimensions:
            _fail("DOCUMENT_INVALID", f"报表维度重复：{code!r}。", dim_path)
        dimensions[code] = LevelDef(
            group_by=_required_text(entry["group_by"], f"{dim_path}.group_by"),
            display=_text(entry["display"], f"{dim_path}.display"),
        )
    partitions: dict[str, str] = {}
    for index, raw in enumerate(_sequence(item["partitions"], f"{path}.partitions")):
        part_path = f"{path}.partitions[{index}]"
        entry = _mapping(raw, _PARTITION_KEYS, part_path)
        month = _required_text(entry["month"], f"{part_path}.month")
        if month in partitions:
            _fail("DOCUMENT_INVALID", f"报表月份重复：{month!r}。", part_path)
        partitions[month] = _required_text(entry["table"], f"{part_path}.table")
    return ReportDef(
        metric_code=_required_text(item["metric_code"], f"{path}.metric_code"),
        value_column=_required_text(item["value_column"], f"{path}.value_column"),
        month_column=_required_text(item["month_column"], f"{path}.month_column"),
        dimensions=dimensions,
        partitions=partitions,
    )


def _code_map(value: object) -> dict[str, dict[str, str]]:
    entries = _sequence(value, "code_map")
    result: dict[str, dict[str, str]] = {}
    for index, raw in enumerate(entries):
        path = f"code_map[{index}]"
        item = _mapping(raw, frozenset({"dimension", "values"}), path)
        dimension = _required_text(item["dimension"], f"{path}.dimension")
        if dimension in result:
            _fail("DOCUMENT_INVALID", f"维度码值重复登记：{dimension!r}。", path)
        mapping: dict[str, str] = {}
        for value_index, raw_value in enumerate(_sequence(item["values"], f"{path}.values")):
            value_path = f"{path}.values[{value_index}]"
            entry = _mapping(raw_value, _CODE_VALUE_KEYS, value_path)
            display = _required_text(entry["display"], f"{value_path}.display")
            if display in mapping:
                _fail("DOCUMENT_INVALID", f"码值显示名重复：{display!r}。", value_path)
            mapping[display] = _required_text(entry["stored"], f"{value_path}.stored")
        result[dimension] = mapping
    return result
