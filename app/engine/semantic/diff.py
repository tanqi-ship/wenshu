"""语义版本差异（M7b 批次 1）。

`content_hash` 只回答"等不等"，配置页要回答"哪里变了"。这里逐命名空间比较文档，
并把**顺序变化单独报出来**：`metrics`/`synonyms`/`levels` 的遍历顺序决定别名命中与
列排布（ADR-0026），dict `==` 不比顺序，只看哈希会把"顺序变了"误当成"内容没变"。

纯函数，不碰数据库、不碰 YAML。输入是 `to_document` 产出的规范文档。
"""

from __future__ import annotations

from dataclasses import dataclass

#: 命名空间 -> 标识字段。relations 没有单一 code，用连接四元组标识一条关系。
_NAMESPACES: dict[str, tuple[str, ...]] = {
    "metrics": ("code",),
    "dimensions": ("code",),
    "relations": ("left_table", "left_column", "right_table", "right_column"),
    "reports": ("metric_code",),
    "code_map": ("dimension",),
}

#: 元信息字段。变了不影响语义，单独报，不混进资产差异。
#: revision 刻意不在内：比的就是两个不同 revision，它必然不同。
_META_FIELDS = ("schema_version", "source", "note")


class DiffError(Exception):
    """文档形状不足以比较。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class EntryChange:
    namespace: str
    #: 标识字段的值，用 " / " 连接（关系是四元组）。
    key: str
    kind: str  # added / removed / changed
    #: kind=changed 时，哪些顶层字段不同。嵌套列表的顺序变化会体现在这里。
    fields: tuple[str, ...] = ()

    def render(self) -> str:
        label = {"added": "新增", "removed": "删除", "changed": "修改"}[self.kind]
        detail = f"（{', '.join(self.fields)}）" if self.fields else ""
        return f"{label} {self.namespace} {self.key}{detail}"


@dataclass(frozen=True, slots=True)
class CatalogDiff:
    changes: tuple[EntryChange, ...]
    #: 共有条目相对顺序发生变化的命名空间。
    reordered: tuple[str, ...]
    #: 变了的元信息字段。
    meta: tuple[str, ...]

    @property
    def semantic_identical(self) -> bool:
        """资产与顺序都没变。元信息变化不算语义变化。"""
        return not self.changes and not self.reordered

    def render(self) -> tuple[str, ...]:
        lines = [change.render() for change in self.changes]
        lines.extend(f"顺序变化 {namespace}" for namespace in self.reordered)
        lines.extend(f"元信息变化 {field}" for field in self.meta)
        return tuple(lines)


def _entries(document: dict, namespace: str) -> list[dict]:
    value = document.get(namespace, [])
    if not isinstance(value, list):
        raise DiffError("DIFF_INVALID", f"{namespace} 必须是列表。")
    for item in value:
        if not isinstance(item, dict):
            raise DiffError("DIFF_INVALID", f"{namespace} 的条目必须是对象。")
    return value


def _key(item: dict, fields: tuple[str, ...], namespace: str) -> tuple[str, ...]:
    missing = [field for field in fields if field not in item]
    if missing:
        raise DiffError("DIFF_INVALID", f"{namespace} 条目缺标识字段：{', '.join(missing)}。")
    return tuple(str(item[field]) for field in fields)


def _index(items: list[dict], fields: tuple[str, ...], namespace: str) -> dict[tuple, dict]:
    result: dict[tuple, dict] = {}
    for item in items:
        key = _key(item, fields, namespace)
        if key in result:
            # 重复标识会让差异无法一一对应，宁可报错也不静默取最后一条。
            raise DiffError("DIFF_DUPLICATE_KEY", f"{namespace} 存在重复标识：{' / '.join(key)}。")
        result[key] = item
    return result


def _changed_fields(before: dict, after: dict) -> tuple[str, ...]:
    names = sorted(set(before) | set(after))
    return tuple(name for name in names if before.get(name) != after.get(name))


def diff_documents(before: dict, after: dict) -> CatalogDiff:
    """比较两份规范文档。缺失的命名空间按空处理，便于比部分文档。"""
    if not isinstance(before, dict) or not isinstance(after, dict):
        raise DiffError("DIFF_INVALID", "两侧都必须是文档对象。")
    changes: list[EntryChange] = []
    reordered: list[str] = []
    for namespace, fields in _NAMESPACES.items():
        old = _index(_entries(before, namespace), fields, namespace)
        new = _index(_entries(after, namespace), fields, namespace)
        for key in new.keys() - old.keys():
            changes.append(EntryChange(namespace, " / ".join(key), "added"))
        for key in old.keys() - new.keys():
            changes.append(EntryChange(namespace, " / ".join(key), "removed"))
        for key in old.keys() & new.keys():
            fields_changed = _changed_fields(old[key], new[key])
            if fields_changed:
                changes.append(EntryChange(namespace, " / ".join(key), "changed", fields_changed))
        # 只比共有条目的相对顺序：新增/删除本身已经报过，不该再算成顺序变化。
        common = [key for key in old if key in new]
        if common != [key for key in new if key in old]:
            reordered.append(namespace)
    meta = tuple(field for field in _META_FIELDS if before.get(field) != after.get(field))
    if before.get("exploration") != after.get("exploration"):
        meta += ("exploration",)
    # 输出顺序稳定：按命名空间登记序、再按标识排序，避免 set 迭代带来的不确定。
    order = {name: index for index, name in enumerate(_NAMESPACES)}
    changes.sort(key=lambda c: (order[c.namespace], c.key, c.kind))
    return CatalogDiff(tuple(changes), tuple(reordered), meta)
