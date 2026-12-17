"""Published annotations and qualified join paths for exploratory queries."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Text = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=1000)]


class _Asset(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TableRef(_Asset):
    schema_name: Text
    table: Text


class ColumnRef(TableRef):
    column: Text


class TableNote(TableRef):
    name: Text
    grain: Text
    description: Text
    aliases: tuple[Text, ...] = ()


class ColumnNote(ColumnRef):
    name: Text
    description: Text
    aliases: tuple[Text, ...] = ()
    unit: Text | None = None


class Binding(_Asset):
    role: Text
    usage: Text
    target: TableRef | ColumnRef | Text
    kind: Literal["table", "column", "dimension", "metric"]

    @model_validator(mode="after")
    def validate_target(self):
        expected = {"column": ColumnRef, "table": TableRef, "dimension": str, "metric": str}
        if type(self.target) is not expected[self.kind]:
            raise ValueError("映射类型与引用不匹配。")
        return self


class Term(_Asset):
    code: Text
    name: Text
    description: Text
    aliases: tuple[Text, ...] = ()
    bindings: tuple[Binding, ...] = Field(min_length=1)


class Join(_Asset):
    left: ColumnRef
    right: ColumnRef


class ExplorationCatalog(_Asset):
    source_id: Text
    tables: tuple[TableNote, ...] = Field(min_length=1)
    columns: tuple[ColumnNote, ...] = ()
    terms: tuple[Term, ...] = ()
    joins: tuple[Join, ...] = ()

    @model_validator(mode="after")
    def unique_assets(self):
        for values in (
            [(t.schema_name, t.table) for t in self.tables],
            [(c.schema_name, c.table, c.column) for c in self.columns],
            [t.code for t in self.terms],
            [frozenset((j.left, j.right)) for j in self.joins],
        ):
            if len(set(values)) != len(values):
                raise ValueError("探索资产重复登记。")
        return self

    def issues(self, *, metrics, dimensions, tables, keys, source_id):
        """Check qualified references and verify each declared many-to-one edge."""
        if source_id != self.source_id:
            yield "探索目录的数据源与当前业务域不一致。"
        physical = {(t.schema_name, t.name): {c.name for c in t.columns} for t in tables}
        included = {(t.schema_name, t.table) for t in self.tables}
        unique = {(k.schema_name, k.table, k.columns[0]) for k in keys if len(k.columns) == 1}
        refs = [*self.tables, *self.columns, *(r for j in self.joins for r in (j.left, j.right))]
        for term in self.terms:
            for binding in term.bindings:
                if isinstance(binding.target, TableRef):
                    refs.append(binding.target)
                elif binding.target not in (metrics if binding.kind == "metric" else dimensions):
                    yield f"术语 {term.code} 引用了不存在的指标或维度：{binding.target}"
        for ref in refs:
            key = ref.schema_name, ref.table
            if key not in included or key not in physical:
                yield f"探索表未登记或已不存在：{key}"
            elif isinstance(ref, ColumnRef) and ref.column not in physical[key]:
                yield f"探索字段已不存在：{key}.{ref.column}"
        for join in self.joins:
            r = join.right
            if (r.schema_name, r.table, r.column) not in unique:
                yield f"探索关联右端必须是单列主键或唯一键：{r.schema_name}.{r.table}.{r.column}"
