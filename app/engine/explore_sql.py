"""Conservative PostgreSQL subset for independently checking exploration SQL."""

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel, SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

# No raw fragments, arbitrary functions, command nodes, qualified functions, cast types,
# dynamic identifiers, write CTEs, locking, or recursion. Output is rendered from this AST.
_NODES = frozenset(
    [
        "Select",
        "With",
        "CTE",
        "From",
        "Join",
        "Subquery",
        "Table",
        "TableAlias",
        "Identifier",
        "Column",
        "Alias",
        "Star",
        "Distinct",
        "Where",
        "Group",
        "Having",
        "Order",
        "Ordered",
        "Limit",
        "Offset",
        "And",
        "Or",
        "Not",
        "EQ",
        "NEQ",
        "GT",
        "GTE",
        "LT",
        "LTE",
        "Is",
        "Null",
        "Boolean",
        "Literal",
        "Paren",
        "Between",
        "In",
        "Like",
        "ILike",
        "Exists",
        "Add",
        "Sub",
        "Mul",
        "Div",
        "Mod",
        "Neg",
        "Case",
        "If",
        "Count",
        "Sum",
        "Min",
        "Max",
        "Avg",
        "Round",
        "Coalesce",
        "Nullif",
        "Lower",
        "Upper",
        "Trim",
        "Length",
        "Extract",
        "Var",
        "DateTrunc",
        "TimestampTrunc",
        "Window",
        "RowNumber",
        "Rank",
        "DenseRank",
        "Union",
    ]
)
_UNITS = frozenset({"YEAR", "QUARTER", "MONTH", "WEEK", "DAY"})


class ExploreDenied(ValueError):
    """Policy failure with a fixed diagnostic reason, never a model-controlled message."""

    def __init__(
        self,
        code: str,
        reason: str = "",
        *,
        scope_index: int | None = None,
        join_index: int | None = None,
        syntax_kind: str | None = None,
    ) -> None:
        super().__init__(code)
        self.reason = reason
        self.scope_index = scope_index
        self.join_index = join_index
        self.syntax_kind = syntax_kind


def _ref(column, sources):
    if not isinstance(column, exp.Column) or not isinstance(table := sources.get(column.table), exp.Table):
        return None
    return table.db, table.name, column.name


def _edge(column):
    return column.schema_name, column.table, column.column


def _conditions(node):
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        yield from _conditions(node.left)
        yield from _conditions(node.right)
    else:
        yield node


def validate_candidate(sql, physical, catalog, *, metric: str = "") -> str:
    """Resolve names in all scopes and regenerate only the checked tree."""
    if len(sql) > 12_000:
        raise ExploreDenied("SQL_POLICY", "SQL_TOO_LONG")
    try:
        statements = sqlglot.parse(sql, read="postgres", error_level=ErrorLevel.RAISE)
        if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.Union)):
            raise ExploreDenied("SQL_POLICY", "REQUIRES_SINGLE_READ_QUERY")
        query = statements[0]
        if unsupported := next(
            (type(node).__name__ for node in query.walk() if type(node).__name__ not in _NODES), None
        ):
            raise ExploreDenied("SQL_POLICY", "SQL_SYNTAX_NOT_ALLOWED", syntax_kind=unsupported)
        if any(node.args.get("recursive") for node in query.find_all(exp.With)):
            raise ExploreDenied("SQL_POLICY", "RECURSIVE_CTE_NOT_ALLOWED")
        if any(node.name.upper() not in _UNITS for node in query.find_all(exp.Var)):
            raise ExploreDenied("SQL_POLICY", "SQL_KEYWORD_NOT_ALLOWED")
        if any(
            not isinstance(table.this, exp.Identifier) or table.catalog for table in query.find_all(exp.Table)
        ):
            raise ExploreDenied("SQL_POLICY", "TABLE_REFERENCE_NOT_SUPPORTED")
        if any(
            not isinstance(limit.expression, exp.Literal) or not limit.expression.is_int
            for limit in query.find_all(exp.Limit, exp.Offset)
        ):
            raise ExploreDenied("SQL_POLICY", "LIMIT_NOT_INTEGER")
        allowed = {(t.schema_name, t.table) for t in catalog.tables}
        if any(table.db and (table.db, table.name) not in allowed for table in query.find_all(exp.Table)):
            raise ExploreDenied("OUT_OF_SCOPE")
        schema = {}
        for t in physical:
            if (t.schema_name, t.name) in allowed:
                schema.setdefault(t.schema_name, {})[t.name] = {c.name: "UNKNOWN" for c in t.columns}
        if not schema:
            raise ExploreDenied("OUT_OF_SCOPE")
        query = qualify(
            query,
            dialect="postgres",
            schema=schema,
            infer_schema=False,
            validate_qualify_columns=True,
            quote_identifiers=True,
        )
        edges = {(_edge(j.left), _edge(j.right)) for j in catalog.joins}
        base_count = 0
        metric_count = 0
        if metric and query.find(exp.Union):
            raise ExploreDenied("METRIC_NOT_VERIFIED", "METRIC_UNION_UNSUPPORTED")
        for scope_index, scope in enumerate(traverse_scope(query), 1):
            if scope.is_correlated_subquery:
                raise ExploreDenied("JOIN_NOT_ALLOWED", "CORRELATED_SUBQUERY", scope_index=scope_index)
            sources = {alias: source for alias, (_, source) in scope.selected_sources.items()}
            base = {alias: t for alias, t in sources.items() if isinstance(t, exp.Table)}
            base_count += len(base)
            if any(
                (t.db, t.name) not in allowed or t.name not in schema.get(t.db, {}) for t in base.values()
            ):
                raise ExploreDenied("OUT_OF_SCOPE")
            if not isinstance(scope.expression, exp.Select):
                continue
            for c in scope.columns:
                if (ref := _ref(c, sources)) and ref[2] not in schema[ref[0]][ref[1]]:
                    raise ExploreDenied("OUT_OF_SCOPE")
            if any(
                isinstance(s.parent, exp.Column) or not isinstance(s.parent, exp.Count) for s in scope.stars
            ):
                raise ExploreDenied("SQL_POLICY")
            amounts = [
                c
                for c in scope.columns
                if (r := _ref(c, sources))
                and r[1:]
                in {
                    ("invoice", "total"),
                    ("invoice_line", "unit_price"),
                    ("invoice_line", "quantity"),
                }
            ]
            if amounts:
                metric_count += _check_amounts(amounts, sources, metric)
            first = scope.expression.args.get("from_")
            seen = {first.this.alias_or_name} if first else set()
            for join_index, join in enumerate(scope.expression.args.get("joins", ()), 1):
                alias = join.this.alias_or_name
                conditions = tuple(_conditions(join.args.get("on")))
                location = {"scope_index": scope_index, "join_index": join_index}
                if not join.args.get("on"):
                    raise ExploreDenied("JOIN_NOT_ALLOWED", "JOIN_REQUIRES_EXPLICIT_ON", **location)
                if any(not isinstance(c, exp.EQ) for c in conditions):
                    raise ExploreDenied("JOIN_NOT_ALLOWED", "JOIN_ON_NOT_EQUALITY_ONLY", **location)
                if (
                    join.args.get("method")
                    or join.side not in {"", "LEFT"}
                    or join.kind not in {"", "INNER"}
                    or alias not in sources
                ):
                    raise ExploreDenied("JOIN_NOT_ALLOWED", "JOIN_TYPE_NOT_SUPPORTED", **location)
                for cond in conditions:
                    left, right = cond.left, cond.right
                    if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
                        raise ExploreDenied("JOIN_NOT_ALLOWED", "JOIN_OPERAND_NOT_COLUMN", **location)
                    if right.table != alias:
                        left, right = right, left
                    if right.table != alias or left.table not in seen:
                        raise ExploreDenied("JOIN_NOT_ALLOWED", "JOIN_SOURCE_NOT_IN_PATH", **location)
                    pair = _ref(left, sources), _ref(right, sources)
                    if (alias in base or left.table in base) and pair not in edges:
                        if amounts and pair[::-1] in edges:
                            raise ExploreDenied("JOIN_NOT_ALLOWED", "METRIC_JOIN_FANOUT", **location)
                        if pair[::-1] not in edges:
                            raise ExploreDenied("JOIN_NOT_ALLOWED", "BASE_JOIN_NOT_REGISTERED", **location)
                seen.add(alias)
            if amounts and (
                len(base) != len(sources)
                or not first
                or base[first.this.alias_or_name].name
                != ("invoice_line" if metric == "track_sales_amount" else "invoice")
            ):
                raise ExploreDenied(
                    "METRIC_NOT_VERIFIED", "METRIC_FACT_SCOPE_UNSUPPORTED", scope_index=scope_index
                )
        if not base_count or (metric and not metric_count):
            raise (
                ExploreDenied("METRIC_NOT_VERIFIED", "METRIC_AGGREGATE_MISSING")
                if metric
                else ExploreDenied("SQL_POLICY", "NO_BASE_TABLE")
            )
        return query.sql(dialect="postgres", unsupported_level=ErrorLevel.RAISE, comments=False)
    except (SqlglotError, ValueError, KeyError, TypeError, AttributeError) as exc:
        if isinstance(exc, ExploreDenied):
            raise
        raise ExploreDenied("SQL_POLICY", "SQL_PARSE_OR_RESOLUTION_FAILED") from None


def _check_amounts(columns, sources, metric):
    checked = set()
    for col in columns:
        ref = _ref(col, sources)
        expr = col.parent
        if metric == "sales_amount" and ref[1:] == ("invoice", "total") and isinstance(expr, exp.Sum):
            checked.add(id(expr))
        elif (
            metric == "track_sales_amount" and isinstance(expr, exp.Mul) and isinstance(expr.parent, exp.Sum)
        ):
            pair = [_ref(expr.left, sources), _ref(expr.right, sources)]
            if (
                any(p is None for p in pair)
                or pair[0][:2] != pair[1][:2]
                or expr.left.table != expr.right.table
                or pair[0][1] != "invoice_line"
                or {p[2] for p in pair} != {"unit_price", "quantity"}
            ):
                raise ExploreDenied("METRIC_NOT_VERIFIED", "PROTECTED_FORMULA_MISMATCH")
            checked.add(id(expr.parent))
        else:
            raise ExploreDenied("METRIC_NOT_VERIFIED", "PROTECTED_FORMULA_MISMATCH")
    return len(checked)
