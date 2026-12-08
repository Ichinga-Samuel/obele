"""Fluent query builder for the ORM with sync and async APIs.

`QuerySet` instances are returned from `Model.filter()` and friends.
They are lazily evaluated - SQL only runs when results are materialized
(`all()`, `first()`, iteration, slicing, ...).  Async counterparts are
prefixed with `a` (`aall`, `afirst`) and run the query on a worker
thread, so they compose with `async with Database.transaction()`.
"""

from __future__ import annotations

import atexit
import json
import re
import sqlite3
import threading
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from .database import Database, athread, awrite
from .exceptions import MultipleResultsError, RecordNotFoundError
from .fields import Field, ForeignKeyField
from .pagination import CursorPage, Page, cursor_paginate_queryset, paginate_queryset
from .sql import validate_identifier

if TYPE_CHECKING:
	from .model import Model, ReverseRelationDescriptor

# Comparison lookups rendered as `column <op> ?`.
_OPERATORS: dict[str, str] = {
	"exact": "=",
	"ne": "IS NOT",  # NULL-safe: a NULL column differs from every non-NULL value
	"gt": ">",
	"gte": ">=",
	"lt": "<",
	"lte": "<=",
	"like": "LIKE",
	"glob": "GLOB",
	"regex": "REGEXP",
}

# Pattern lookups: case-sensitive ones use GLOB (SQLite's LIKE ignores ASCII case), the i-variants
# LIKE.  A prefix GLOB can use an ordinary index; a prefix LIKE only a `COLLATE NOCASE` one.
_PATTERN_LOOKUPS: dict[str, tuple[str, str]] = {
	"contains": ("GLOB", "*{}*"),
	"startswith": ("GLOB", "{}*"),
	"endswith": ("GLOB", "*{}"),
	"iexact": ("LIKE", "{}"),
	"icontains": ("LIKE", "%{}%"),
	"istartswith": ("LIKE", "{}%"),
	"iendswith": ("LIKE", "%{}"),
}

_LIKE_ESCAPE = str.maketrans({"\\": "\\\\", "%": "\\%", "_": "\\_"})
_GLOB_ESCAPE = str.maketrans({"*": "[*]", "?": "[?]", "[": "[[]"})
_ARITHMETIC_OPERATORS = frozenset({"+", "-", "*", "/", "%"})
_JOIN_TYPES = frozenset({"INNER", "LEFT", "LEFT OUTER"})
_NO_PASSTHROUGH = type(None)
# Values per `IN (...)` list issued internally (prefetching, `in_bulk`); stays below the
# 999-variable limit of SQLite builds older than 3.32.  An `in`/`not_in` list longer than this
# is bound as one JSON array (`IN (SELECT value FROM json_each(?))`) when its values allow it.
_IN_CHUNK = 900
# Lookups that compare with NULL can never match, so they reject `None` instead.
_NULL_REJECTING_LOOKUPS = frozenset({"gt", "gte", "lt", "lte", "between", "range", "like", "glob"})  # and `regex`
# Lookups that order-compare the column, so they use the field's `order_collation` (equality and `in` do not).
_ORDER_LOOKUPS = frozenset({"gt", "gte", "lt", "lte", "between", "range"})
_INT64_MIN, _INT64_MAX = -(2**63), 2**63 - 1
# Value types `_json_array` encodes without per-value checks (`bool` becomes JSON true/false, i.e. 1/0).
_JSON_EXACT_TYPES = frozenset({int, str, float, bool})
# Largest LIMIT/OFFSET SQLite accepts (a signed 64-bit integer).
_MAX_ROW_COUNT = 2**63 - 1
# Rows `async for` converts per worker-thread call (the default chunk of `aiterator()`).
_ASYNC_CHUNK = 2000


def _escape_like(value: str) -> str:
	"""Escape `%`, `_`, and `\\` for LIKE patterns."""
	return value.translate(_LIKE_ESCAPE)


class Q:
	"""Composable boolean query expression.

	Supports `&` (AND), `|` (OR), and `~` (NOT):

	    Q(name="Alice") | Q(name="Bob")
	    ~Q(age__lt=18)

	Negation is NULL-safe: `~Q(...)` matches every row for which the condition is not
	true, including rows where it is unknown because a column is NULL (`~Q(age__lt=18)`
	keeps rows whose `age` is NULL).  `~~Q(x)` matches the same rows as `Q(x)`.
	"""

	__slots__ = ("children", "connector", "negated")

	def __init__(self, *children: Q, **lookups: Any) -> None:
		"""Build a node from child `Q` objects and keyword lookups."""
		self.children: list[Q | tuple[str, Any]] = [*children, *lookups.items()]
		self.connector: str = "AND"
		self.negated: bool = False

	def _combine(self, other: Q, connector: str) -> Q:
		"""Join this node with `other` under the given `connector`."""
		combined = Q(self, other)
		combined.connector = connector
		return combined

	def __and__(self, other: Q) -> Q:
		"""Combine two `Q` objects with `AND`."""
		if not isinstance(other, Q):
			return NotImplemented
		return self._combine(other, "AND")

	def __or__(self, other: Q) -> Q:
		"""Combine two `Q` objects with `OR`."""
		if not isinstance(other, Q):
			return NotImplemented
		return self._combine(other, "OR")

	def __invert__(self) -> Q:
		"""Return a negated (`NOT`) copy of this `Q` object."""
		clone = Q()
		clone.children = list(self.children)
		clone.connector = self.connector
		clone.negated = not self.negated
		return clone


class Expression:
	"""Base class for SQL expressions.  Supports arithmetic composition:

	User.filter(score__gt=F("bonus") * 2)
	Post.filter(id__in=[...]).update(views=F("views") + 1)
	"""

	__slots__ = ()
	is_aggregate: bool = False

	def as_sql(self, queryset: QuerySet) -> tuple[str, list[Any]]:
		"""Render this expression to `(sql, params)`.  Subclasses must override."""
		raise NotImplementedError

	@property
	def contains_aggregate(self) -> bool:
		"""Whether this expression, or any expression inside it, is an aggregate."""
		return self.is_aggregate

	def _order_collation(self, queryset: QuerySet) -> str | None:
		"""The collation the ORM orders and order-compares this expression with (`Field.order_collation`); `None` here."""
		return None

	def _combine(self, other: Any, op: str, reversed_: bool = False) -> CombinedExpression:
		"""Build a `CombinedExpression` of `self` and `other` under `op` (operands swapped when `reversed_`)."""
		return CombinedExpression(other, op, self) if reversed_ else CombinedExpression(self, op, other)

	def __add__(self, other: Any) -> CombinedExpression:
		"""Build a `CombinedExpression` for the `+` operator."""
		return self._combine(other, "+")

	def __radd__(self, other: Any) -> CombinedExpression:
		"""Build a `CombinedExpression` for the reflected `+` operator."""
		return self._combine(other, "+", True)

	def __sub__(self, other: Any) -> CombinedExpression:
		"""Build a `CombinedExpression` for the `-` operator."""
		return self._combine(other, "-")

	def __rsub__(self, other: Any) -> CombinedExpression:
		"""Build a `CombinedExpression` for the reflected `-` operator."""
		return self._combine(other, "-", True)

	def __mul__(self, other: Any) -> CombinedExpression:
		"""Build a `CombinedExpression` for the `*` operator."""
		return self._combine(other, "*")

	def __rmul__(self, other: Any) -> CombinedExpression:
		"""Build a `CombinedExpression` for the reflected `*` operator."""
		return self._combine(other, "*", True)

	def __truediv__(self, other: Any) -> CombinedExpression:
		"""Build a `CombinedExpression` for the `/` operator."""
		return self._combine(other, "/")

	def __rtruediv__(self, other: Any) -> CombinedExpression:
		"""Build a `CombinedExpression` for the reflected `/` operator."""
		return self._combine(other, "/", True)

	def __mod__(self, other: Any) -> CombinedExpression:
		"""Build a `CombinedExpression` for the `%` operator."""
		return self._combine(other, "%")

	def __rmod__(self, other: Any) -> CombinedExpression:
		"""Build a `CombinedExpression` for the reflected `%` operator."""
		return self._combine(other, "%", True)


class CombinedExpression(Expression):
	"""Two expressions joined by an arithmetic operator."""

	__slots__ = ("lhs", "op", "rhs")

	def __init__(self, lhs: Any, op: str, rhs: Any) -> None:
		"""Store the left operand, operator, and right operand."""
		if op not in _ARITHMETIC_OPERATORS:
			raise ValueError(f"Unsupported arithmetic operator: {op!r}")
		self.lhs = lhs
		self.op = op
		self.rhs = rhs

	@property
	def contains_aggregate(self) -> bool:
		"""Whether either operand contains an aggregate."""
		return any(isinstance(side, Expression) and side.contains_aggregate for side in (self.lhs, self.rhs))

	def as_sql(self, queryset: QuerySet) -> tuple[str, list[Any]]:
		"""Render the parenthesized `(lhs op rhs)` SQL and combined params."""
		lhs_sql, lhs_params = queryset._coerce_expression(self.lhs).as_sql(queryset)
		rhs_sql, rhs_params = queryset._coerce_expression(self.rhs).as_sql(queryset)
		return f"({lhs_sql} {self.op} {rhs_sql})", [*lhs_params, *rhs_params]


class Value(Expression):
	"""Wrap a literal Python value as an SQL parameter."""

	__slots__ = ("value",)

	def __init__(self, value: Any) -> None:
		"""Store the literal `value` to bind as a parameter."""
		self.value = value

	def as_sql(self, queryset: QuerySet) -> tuple[str, list[Any]]:
		"""Render as a `?` placeholder bound to the wrapped value."""
		return "?", [self.value]


class F(Expression):
	"""Reference a model field (or joined field) by `__`-separated path."""

	__slots__ = ("field_path",)

	def __init__(self, field_path: str) -> None:
		"""Store the `__`-separated `field_path` to reference."""
		self.field_path = field_path

	def as_sql(self, queryset: QuerySet) -> tuple[str, list[Any]]:
		"""Resolve the field path to its `table.column` SQL."""
		column_sql, _ = queryset._resolve_field_reference(self.field_path.split("__"))
		return column_sql, []

	def _order_collation(self, queryset: QuerySet) -> str | None:
		"""The referenced field's `order_collation` (`None` when the path does not resolve: rendering reports it)."""
		field_obj = _path_field(queryset.model_cls, self.field_path.split("__"))
		return None if field_obj is None else field_obj.order_collation


class RawSQL(Expression):
	"""Inject raw SQL with optional parameter bindings."""

	__slots__ = ("sql", "params")

	def __init__(self, sql: str, params: list[Any] | tuple[Any, ...] | None = None) -> None:
		"""Store raw `sql` and optional bound `params`."""
		self.sql = sql
		self.params = list(params or [])

	def as_sql(self, queryset: QuerySet) -> tuple[str, list[Any]]:
		"""Return the stored raw SQL and its parameters."""
		return self.sql, list(self.params)


class Func(Expression):
	"""Call an SQL function with arguments."""

	__slots__ = ("name", "args", "is_aggregate")

	def __init__(self, name: str, *args: Any, is_aggregate: bool = False) -> None:
		"""Store the function `name`, positional `args`, and aggregate flag."""
		self.name = validate_identifier(name, kind="function name")
		self.args = args
		self.is_aggregate = is_aggregate

	@property
	def contains_aggregate(self) -> bool:
		"""Whether the function is an aggregate or wraps one (`COALESCE(COUNT(...), 0)`)."""
		return self.is_aggregate or any(isinstance(arg, Expression) and arg.contains_aggregate for arg in self.args)

	def as_sql(self, queryset: QuerySet) -> tuple[str, list[Any]]:
		"""Render the function call with its comma-separated arguments."""
		sql_parts: list[str] = []
		params: list[Any] = []
		for arg in self.args:
			arg_sql, arg_params = queryset._coerce_expression(arg).as_sql(queryset)
			sql_parts.append(arg_sql)
			params.extend(arg_params)
		return f"{self.name}({', '.join(sql_parts)})", params


class _Aggregate(Func):
	"""Base for the built-in aggregate functions (`function` names the SQL aggregate)."""

	__slots__ = ()
	function = ""

	def __init__(self, *args: Any) -> None:
		"""Build the aggregate over `args`."""
		super().__init__(self.function, *args, is_aggregate=True)


class Count(_Aggregate):
	"""`COUNT` aggregate function expression (defaults to `COUNT(*)`)."""

	__slots__ = ()
	function = "COUNT"

	def __init__(self, *args: Any) -> None:
		"""Build a `COUNT` over `args` (defaults to `COUNT(*)`)."""
		super().__init__(*(args or ("*",)))


class Sum(_Aggregate):
	"""`SUM` aggregate function expression."""

	__slots__ = ()
	function = "SUM"


class Avg(_Aggregate):
	"""`AVG` aggregate function expression."""

	__slots__ = ()
	function = "AVG"


class _ExtremeAggregate(_Aggregate):
	"""Base for `MIN`/`MAX`: a field argument is compared with its `order_collation` (`IPAddressField`: numerically)."""

	__slots__ = ()

	def as_sql(self, queryset: QuerySet) -> tuple[str, list[Any]]:
		"""Render `MIN(arg)`, as `MIN(arg COLLATE <collation>)` when the argument orders with one.

		SQLite carries an explicit collation of the argument over to the result, so comparing
		or ordering by the aggregate (`having(...)`, `order_by(alias)`) uses it too.
		"""
		if len(self.args) == 1:
			arg = queryset._coerce_expression(self.args[0])
			collation = arg._order_collation(queryset)
			if collation is not None:
				arg_sql, params = arg.as_sql(queryset)
				return f"{self.name}({arg_sql} COLLATE {collation})", params
		return super().as_sql(queryset)


class Min(_ExtremeAggregate):
	"""`MIN` aggregate function expression (an `IPAddressField` compares numerically)."""

	__slots__ = ()
	function = "MIN"


class Max(_ExtremeAggregate):
	"""`MAX` aggregate function expression (an `IPAddressField` compares numerically)."""

	__slots__ = ()
	function = "MAX"


class Subquery(Expression):
	"""Embed another QuerySet as a subquery."""

	__slots__ = ("queryset", "field")

	def __init__(self, queryset: QuerySet, field: str | None = None) -> None:
		"""Store the `queryset` and optional `field` to select."""
		self.queryset = queryset
		self.field = field

	def as_sql(self, queryset: QuerySet) -> tuple[str, list[Any]]:
		"""Render the wrapped `QuerySet` as a parenthesized single-column `(SELECT ...)`.

		The column is `field`, else the single field of a `values()`/`values_list()`
		projection, else the primary key.  The wrapped queryset is never modified.
		"""
		inner = self.queryset._clone()
		field_name = self.field
		if field_name is None:
			projected = inner._values_fields
			field_name = projected[0] if projected is not None and len(projected) == 1 else inner.model_cls._pk_name
		if inner._raw_sql is not None:
			field_obj = inner.model_cls._fields.get(field_name)
			if field_obj is None:
				raise ValueError("a subquery over a set operation can select only a direct model field")
			sql, params = inner._build_select()
			return f"(SELECT {field_obj.column_name} FROM ({sql}))", params
		if field_name in inner._annotations:
			pk_sql = f"{inner.model_cls.table_name}.{inner.model_cls._pk_col}"
			sql, params = inner._build_select(select_override=[pk_sql], include_annotations=True)
			return f"(SELECT {field_name} FROM ({sql}))", params
		column_sql, _ = inner._resolve_field_reference(field_name.split("__"))
		if inner._needs_annotations():  # HAVING or ORDER BY needs the annotations, so keep them and project afterwards
			sql, params = inner._build_select(select_override=[f"{column_sql} AS __obele_sub__"], include_annotations=True)
			return f"(SELECT __obele_sub__ FROM ({sql}))", params
		sql, params = inner._build_select(select_override=[column_sql], include_annotations=False)
		return f"({sql})", params


_STAR = RawSQL("*")


@dataclass(slots=True)
class _JoinSpec:
	"""Resolved metadata for a single SQL `JOIN` in a `QuerySet`."""

	path: tuple[str, ...]
	alias: str
	related_model: type[Model]
	relation_name: str
	relation_kind: str
	relation_field_name: str
	sql: str


def _path_field(model: type[Model], path_parts: list[str]) -> Field | None:
	"""The field a `__` path ends at, following relations like `_ensure_join` but registering no join.

	Returns `None` when the path does not resolve (resolving it for the SQL reports the error).
	"""
	for name in path_parts[:-1]:
		field_obj = model._fields.get(name)
		if field_obj is not None:
			if not isinstance(field_obj, ForeignKeyField):
				return None
			model = field_obj.related_model
			continue
		descriptor = getattr(model, "_reverse_relations", {}).get(name)
		if descriptor is None:
			return None
		model = descriptor.related_model
	return model._fields.get(path_parts[-1])


def _column_index(columns: tuple[str, ...]) -> dict[str, int]:
	"""Map result column names to positions; the first of duplicate names wins, as with `sqlite3.Row`."""
	index: dict[str, int] = {}
	for position, name in enumerate(columns):
		index.setdefault(name, position)
	return index


def _where_clause(fragments: list[tuple[str, list[Any]]], keyword: str = "WHERE") -> tuple[str, list[Any]]:
	"""Join compiled condition fragments with AND, returning `(" WHERE ...", params)`.

	Each joined fragment is parenthesized: a top-level `OR` (`filter(Q(a=1) | Q(b=2))`) binds
	more loosely than the `AND` joining it to the next fragment.
	"""
	if not fragments:
		return "", []
	if len(fragments) == 1:  # the usual case: nothing to join with AND, and the parameters only need copying
		sql, params = fragments[0]
		return f" {keyword} {sql}", list(params)
	return f" {keyword} " + " AND ".join(f"({sql})" for sql, _ in fragments), [p for _, params in fragments for p in params]


class QuerySet:
	"""Lazy, chainable SQL query builder with sync and async APIs.

	Every chaining method returns a **copy**, so partial queries can be
	reused.  Async methods are prefixed with `a` (`aall`, `afirst`).
	"""

	__slots__ = (
		"model_cls",
		"_where_fragments",
		"_order_fields",
		"_limit_val",
		"_offset_val",
		"_join_specs",
		"_join_map",
		"_select_fields",
		"_selected_related",
		"_annotations",
		"_distinct",
		"_group_by_fields",
		"_having_fragments",
		"_values_fields",
		"_values_mode",
		"_values_flat",
		"_only_fields",
		"_defer_fields",
		"_prefetch_relations",
		"_raw_sql",
		"_raw_params",
	)

	def __init__(self, model_cls: type[Model]) -> None:
		"""Initialize an empty query builder bound to `model_cls`."""
		self.model_cls = model_cls
		self._where_fragments: list[tuple[str, list[Any]]] = []
		self._order_fields: list[str] = []
		self._limit_val: int | None = None
		self._offset_val: int | None = None
		self._join_specs: list[_JoinSpec] = []
		self._join_map: dict[tuple[str, ...], _JoinSpec] = {}
		self._select_fields: list[str] = [f"{model_cls.table_name}.*"]
		self._selected_related: dict[str, _JoinSpec] = {}
		self._annotations: dict[str, Expression] = {}
		self._distinct: bool = False
		self._group_by_fields: list[str] = []
		self._having_fragments: list[tuple[str, list[Any]]] = []
		self._values_fields: list[str] | None = None
		self._values_mode: str | None = None
		self._values_flat: bool = False
		self._only_fields: list[str] | None = None
		self._defer_fields: list[str] | None = None
		self._prefetch_relations: list[str] = []
		self._raw_sql: str | None = None
		self._raw_params: list[Any] = []

	def __iter__(self) -> Iterator[Any]:
		"""Iterate over the fully fetched results.

		The rows are read before the first one is yielded, so the loop body may save or
		delete them: a SELECT that is still running while its table changes can return a
		row again and again.  Use `iterator()` to stream a large result that is only read.
		Without prefetches the raw rows are converted one by one as the loop advances.
		"""
		if self._prefetch_relations:
			return iter(self.all())
		rows, convert = self._fetch_rows()
		return map(convert, rows)

	async def __aiter__(self) -> AsyncIterator[Any]:
		"""Async version of `__iter__`.

		The raw rows are converted on a worker thread, `_ASYNC_CHUNK` at a time as the loop
		advances, so a loop body that never awaits cannot hold the event loop for the whole result.
		"""
		if self._prefetch_relations:
			for item in await self.aall():
				yield item
			return
		rows, convert = await athread(self._fetch_rows)
		for start in range(0, len(rows), _ASYNC_CHUNK):
			for item in await athread(list, map(convert, rows[start : start + _ASYNC_CHUNK])):
				yield item

	def __len__(self) -> int:
		"""Return the number of matching rows (delegates to `count`).

		`list(qs)` calls this for a size hint, so it issues a `COUNT` before the
		`SELECT`; use `qs.all()` to materialize results with one query.
		"""
		return self.count()

	def __bool__(self) -> bool:
		"""Return whether any row matches (delegates to `exists`)."""
		return self.exists()

	def __getitem__(self, item: int | slice) -> Any:
		"""Support `qs[i]` and lazy `qs[start:stop]` slicing."""
		if isinstance(item, slice):
			if item.step is not None:
				raise ValueError("QuerySet slicing does not support a step")
			for bound in (item.start, item.stop):
				if bound is not None:
					_check_row_count("slice bound", bound)
			start = item.start or 0
			if start < 0 or (item.stop is not None and item.stop < 0):
				raise ValueError("QuerySet slicing does not support negative indexes")
			qs = self._clone()
			qs._offset_val = (self._offset_val or 0) + start if start else self._offset_val
			requested = max(0, item.stop - start) if item.stop is not None else None
			remaining = max(0, self._limit_val - start) if self._limit_val is not None else None
			limits = [value for value in (requested, remaining) if value is not None]
			qs._limit_val = min(limits) if limits else None
			return qs
		if isinstance(item, bool) or not isinstance(item, int):
			raise TypeError(f"QuerySet indices must be integers, got {type(item).__name__}")
		if item < 0:
			raise ValueError("QuerySet indexing does not support negative indexes")
		qs = self._clone()
		qs._offset_val = (self._offset_val or 0) + item
		if self._limit_val is not None:
			qs._limit_val = 0 if item >= self._limit_val else 1
		else:
			qs._limit_val = 1
		results = qs.all()
		if not results:
			raise IndexError("QuerySet index out of range")
		return results[0]

	def __repr__(self) -> str:
		"""Return a debug representation showing the built SQL and params."""
		sql, params = self._build_select()
		return f"<QuerySet sql={sql!r} params={params!r}>"

	def _clone(self) -> QuerySet:
		"""Return a copy of this `QuerySet` so chaining never mutates in place."""
		qs = QuerySet.__new__(QuerySet)
		qs.model_cls = self.model_cls
		qs._where_fragments = list(self._where_fragments)
		qs._order_fields = list(self._order_fields)
		qs._limit_val = self._limit_val
		qs._offset_val = self._offset_val
		qs._join_specs = list(self._join_specs)
		qs._join_map = dict(self._join_map)
		qs._select_fields = list(self._select_fields)
		qs._selected_related = dict(self._selected_related)
		qs._annotations = dict(self._annotations)
		qs._distinct = self._distinct
		qs._group_by_fields = list(self._group_by_fields)
		qs._having_fragments = list(self._having_fragments)
		qs._values_fields = list(self._values_fields) if self._values_fields is not None else None
		qs._values_mode = self._values_mode
		qs._values_flat = self._values_flat
		qs._only_fields = list(self._only_fields) if self._only_fields is not None else None
		qs._defer_fields = list(self._defer_fields) if self._defer_fields is not None else None
		qs._prefetch_relations = list(self._prefetch_relations)
		qs._raw_sql = self._raw_sql
		qs._raw_params = list(self._raw_params)
		return qs

	def _assert_composable(self, operation: str) -> None:
		"""Raise `ValueError` if `operation` follows a set operation (union/intersection/difference)."""
		if self._raw_sql is not None:
			raise ValueError(f"{operation} is not supported after a set operation (union/intersection/difference)")

	def _add_conditions(
		self, operation: str, target: str, conditions: tuple[Q, ...], kwargs: dict[str, Any], negate: bool = False
	) -> QuerySet:
		"""Compile `Q` objects and keyword lookups onto a clone's WHERE or HAVING fragments."""
		self._assert_composable(f"{operation}()")
		qs = self._clone()
		for condition in conditions:
			if not isinstance(condition, Q):
				raise TypeError(f"{operation}() positional arguments must be Q objects")
		fragments = qs._where_fragments if target == "where" else qs._having_fragments
		if negate:
			if conditions or kwargs:  # exclude(A, B, c=1) removes rows matching A AND B AND c=1
				fragments.append(qs._compile_q(~Q(*conditions, **kwargs)) or ("1=1", []))
			return qs
		if kwargs:
			conditions = (*conditions, Q(**kwargs))
		for condition in conditions:
			fragments.append(qs._compile_q(condition) or ("1=1", []))
		return qs

	def filter(self, *conditions: Q, **kwargs: Any) -> QuerySet:
		"""Add `WHERE` conditions (AND logic).

		Accepts keyword lookups and/or `Q` objects:

		    User.filter(name="Alice", age__gt=18)
		    User.filter(Q(name="Alice") | Q(name="Bob"))

		Lookups treat NULL as a value where that is meaningful: `field=None` and
		`field__ne=None` test `IS NULL`/`IS NOT NULL`, `field__ne=x` also matches NULL
		rows, and a `None` inside an `in`/`not_in` list matches NULL.  `not_in` matches
		exactly the rows `in` does not (NULL rows included unless the list holds `None`),
		and NULLs produced by an `in`/`not_in` subquery are ignored.  Ordering and
		pattern lookups (`gt`, `between`, `contains`, `like`, ...) raise `ValueError`
		for `None`; use `field__is_null=True`.  An `in`/`not_in` list of more than 900
		ints, floats or strings is sent as a single JSON parameter, so it is not bound
		by SQLite's variable limit.  The ordering lookups (`gt`, `gte`, `lt`, `lte`,
		`between`, `range`) compare with the field's `order_collation`, or with that of an
		`F()` they compare against (an `IPAddressField` compares numerically).
		"""
		return self._add_conditions("filter", "where", conditions, kwargs)

	def exclude(self, *conditions: Q, **kwargs: Any) -> QuerySet:
		"""Exclude rows matching all the given conditions (`NOT (A AND B AND ...)`).

		Only rows for which the combined condition is true are removed; rows where it is
		unknown because a compared column is NULL are kept: `exclude(age__lt=18)` keeps rows
		whose `age` is NULL, and `exclude(a=1, b=2)` keeps a row with `a=1` and `b` NULL.
		"""
		return self._add_conditions("exclude", "where", conditions, kwargs, negate=True)

	def order_by(self, *fields: str) -> QuerySet:
		"""Add `ORDER BY` columns; prefix a name with `-` for descending.

		Calling `order_by()` with no arguments clears any existing ordering.  A field with an
		`order_collation` is ordered with it (`IPAddressField`: numerically, see there).
		"""
		qs = self._clone()
		if not fields:
			qs._order_fields = []
			return qs
		for field_name in fields:
			direction = "DESC" if field_name.startswith("-") else "ASC"
			raw_name = field_name.lstrip("-")
			if qs._raw_sql is not None:  # combined results expose columns by their result names
				field = qs.model_cls._fields.get(raw_name)
				name = field._ordered_sql(field.column_name) if field is not None else validate_identifier(raw_name, kind="order field")
				qs._order_fields.append(f"{name} {direction}")
				continue
			if raw_name in qs._annotations:
				collation = qs._annotations[raw_name]._order_collation(qs)
				qs._order_fields.append(f"{raw_name} {direction}" if collation is None else f"{raw_name} COLLATE {collation} {direction}")
				continue
			column_sql, field = qs._resolve_field_reference(raw_name.split("__"))
			collation = field.order_collation
			qs._order_fields.append(f"{column_sql} {direction}" if collation is None else f"{column_sql} COLLATE {collation} {direction}")
		return qs

	def limit(self, n: int) -> QuerySet:
		"""Cap the result set at `n` rows (`LIMIT`)."""
		_check_row_count("limit()", n)
		qs = self._clone()
		qs._limit_val = n
		return qs

	def offset(self, n: int) -> QuerySet:
		"""Skip the first `n` rows (`OFFSET`)."""
		_check_row_count("offset()", n)
		qs = self._clone()
		qs._offset_val = n
		return qs

	def distinct(self) -> QuerySet:
		"""Add `SELECT DISTINCT`."""
		qs = self._clone()
		qs._distinct = True
		return qs

	def _project(self, operation: str, fields: tuple[str, ...], mode: str, flat: bool) -> QuerySet:
		"""Switch a clone into `values()` / `values_list()` projection mode."""
		self._assert_composable(operation)
		qs = self._clone()
		qs._values_fields = list(fields) if fields else list(self.model_cls._fields)
		qs._values_mode = mode
		qs._values_flat = flat
		return qs

	def values(self, *fields: str) -> QuerySet:
		"""Return dicts of the given fields instead of model instances."""
		return self._project("values()", fields, "dict", False)

	def values_list(self, *fields: str, flat: bool = False) -> QuerySet:
		"""Return tuples (or a flat list when `flat=True`) of the given fields."""
		if flat and len(fields) != 1:
			raise ValueError("flat=True requires exactly one field")
		return self._project("values_list()", fields, "tuple", flat)

	def _field_subset(self, operation: str, fields: tuple[str, ...]) -> list[str]:
		"""Validate the field names passed to `only()` / `defer()`."""
		self._assert_composable(f"{operation}()")
		unknown = [f for f in fields if f not in self.model_cls._fields]
		if unknown:
			raise ValueError(f"Unknown field(s) in {operation}(): {unknown!r}")
		return list(fields)

	def only(self, *fields: str) -> QuerySet:
		"""Load only the given fields (plus the PK); others come back `None`."""
		names = self._field_subset("only", fields)
		qs = self._clone()
		qs._only_fields = names
		return qs

	def defer(self, *fields: str) -> QuerySet:
		"""Skip loading the given fields; they come back `None`."""
		names = self._field_subset("defer", fields)
		if self.model_cls._pk_name in names:
			raise ValueError("defer() cannot defer the primary key; loaded instances would save as new rows")
		qs = self._clone()
		qs._defer_fields = names
		return qs

	def join(self, relation_name: str, *, join_type: str = "INNER") -> QuerySet:
		"""Explicitly join on a relation (forward FK or reverse)."""
		self._assert_composable("join()")
		qs = self._clone()
		qs._ensure_join(tuple(relation_name.split("__")), join_type=join_type.upper())
		return qs

	def select_related(self, *fk_fields: str) -> QuerySet:
		"""Eagerly join on ForeignKeyFields and hydrate the related objects."""
		self._assert_composable("select_related()")
		qs = self._clone()
		for fk_name in fk_fields:
			if "__" in fk_name:
				raise ValueError("select_related() currently supports only direct foreign keys")
			field_obj = qs.model_cls._fields.get(fk_name)
			if not isinstance(field_obj, ForeignKeyField):
				raise ValueError(f"'{fk_name}' is not a ForeignKeyField")
			join_spec = qs._ensure_join((fk_name,), join_type="LEFT")
			qs._selected_related[fk_name] = join_spec
			for field in join_spec.related_model._fields.values():
				qs._select_fields.append(f"{join_spec.alias}.{field.column_name} AS {fk_name}__{field.column_name}")
		return qs

	def prefetch_related(self, *relations: str) -> QuerySet:
		"""Batch-load reverse FK relations in one extra query per relation.

		Unlike `select_related` (JOIN-based), this avoids row duplication.
		Prefetched managers serve cached rows:

		    users = User.prefetch_related("posts").all()
		    for user in users:
		        user.posts.all()   # no query
		"""
		self._assert_composable("prefetch_related()")
		known = getattr(self.model_cls, "_reverse_relations", {})
		unknown = [name for name in relations if name not in known]
		if unknown:
			raise ValueError(f"Unknown reverse relation(s) for {self.model_cls.__name__}: {unknown!r}")
		qs = self._clone()
		qs._prefetch_relations = list(dict.fromkeys(qs._prefetch_relations + list(relations)))
		return qs

	def annotate(self, **annotations: Any) -> QuerySet:
		"""Add computed columns via expressions:

		User.annotate(post_count=Count("posts__id"))
		"""
		self._assert_composable("annotate()")
		qs = self._clone()
		taken = set(self.model_cls._fields) | {f.column_name for f in self.model_cls._fields.values()}
		for alias, expression in annotations.items():
			validate_identifier(alias, kind="annotation alias")
			if alias in taken:
				raise ValueError(f"annotation alias {alias!r} conflicts with a field or column of {self.model_cls.__name__}")
			qs._annotations[alias] = qs._coerce_expression(expression)
		return qs

	def group_by(self, *fields: str) -> QuerySet:
		"""Add explicit GROUP BY columns."""
		self._assert_composable("group_by()")
		qs = self._clone()
		for field_name in fields:
			col, _ = qs._resolve_field_reference(field_name.split("__"))
			qs._group_by_fields.append(col)
		return qs

	def having(self, *conditions: Q, **kwargs: Any) -> QuerySet:
		"""Add HAVING conditions for filtered aggregates."""
		return self._add_conditions("having", "having", conditions, kwargs)

	def union(self, other: QuerySet, *, all: bool = False) -> QuerySet:
		"""Combine with another QuerySet using UNION (or UNION ALL)."""
		return self._set_operation("UNION ALL" if all else "UNION", other)

	def intersection(self, other: QuerySet) -> QuerySet:
		"""Combine with another QuerySet using INTERSECT."""
		return self._set_operation("INTERSECT", other)

	def difference(self, other: QuerySet) -> QuerySet:
		"""Combine with another QuerySet using EXCEPT."""
		return self._set_operation("EXCEPT", other)

	def _set_operation(self, op: str, other: QuerySet) -> QuerySet:
		"""Build a raw combined `QuerySet` joining two selects with `op` (UNION/INTERSECT/EXCEPT)."""
		left_sql, left_params = self._set_operand()
		right_sql, right_params = other._set_operand()
		qs = QuerySet(self.model_cls)
		qs._values_fields = self._values_fields
		qs._values_mode = self._values_mode
		qs._values_flat = self._values_flat
		qs._annotations = dict(self._annotations)  # the combined rows still carry the annotation columns
		qs._selected_related = dict(self._selected_related)
		qs._raw_sql = f"{left_sql} {op} {right_sql}"
		qs._raw_params = left_params + right_params
		return qs

	def _set_operand(self) -> tuple[str, list[Any]]:
		"""Render this queryset as one operand of a compound SELECT.

		SQLite applies compound operators left to right and forbids ORDER BY/LIMIT inside an
		operand, so a combined, ordered, or sliced operand is wrapped as `SELECT * FROM (...)`.
		"""
		sql, params = self._build_select()
		if self._raw_sql is not None or self._order_fields or self._limit_val is not None or self._offset_val is not None:
			sql = f"SELECT * FROM ({sql})"
		return sql, params

	def _get_select_columns(self) -> list[str]:
		"""Compute the `SELECT` column list honoring `only`/`defer`/`values`."""
		model = self.model_cls
		table = model.table_name
		if self._values_fields is not None:
			cols = []
			for name in self._values_fields:
				if name in model._fields:
					cols.append(f"{table}.{model._fields[name].column_name}")
				elif name not in self._annotations:
					raise ValueError(f"Unknown field or annotation {name!r}")
			return cols
		if self._only_fields is not None:
			names = dict.fromkeys([*self._only_fields, model._pk_name])
			return [f"{table}.{model._fields[n].column_name}" for n in names]
		if self._defer_fields is not None:
			deferred = set(self._defer_fields)
			return [f"{table}.{f.column_name}" for n, f in model._fields.items() if n not in deferred]
		return list(self._select_fields)

	def _build_select(self, *, select_override: list[str] | None = None, include_annotations: bool = True) -> tuple[str, list[Any]]:
		"""Assemble the full `SELECT` statement and its parameters."""
		order_sql = f" ORDER BY {', '.join(self._order_fields)}" if self._order_fields else ""
		if self._raw_sql is not None:
			raw = f"SELECT DISTINCT * FROM ({self._raw_sql})" if self._distinct else self._raw_sql
			return raw + order_sql + self._limit_offset_sql(), list(self._raw_params)

		params: list[Any] = []
		select_parts = list(select_override) if select_override else self._get_select_columns()  # a private list either way
		join_specs = self._join_specs
		if include_annotations and self._annotations:
			# Rendering an annotation over a relation registers its join.  Do that on a private copy:
			# building SQL must not change this queryset (update()/delete() refuse joins, and two
			# threads building the same queryset would race on the join aliases).
			scratch = self._clone()
			for alias, expression in self._annotations.items():
				expr_sql, expr_params = expression.as_sql(scratch)
				select_parts.append(f"{expr_sql} AS {alias}")
				params.extend(expr_params)
			join_specs = scratch._join_specs

		distinct = "DISTINCT " if self._distinct else ""
		sql = f"SELECT {distinct}{', '.join(select_parts)} FROM {self.model_cls.table_name}"
		# Each optional clause is skipped outright when absent: most queries have only a WHERE.
		if join_specs:
			sql += "".join(f" {join_spec.sql}" for join_spec in join_specs)
		if self._where_fragments:
			where_sql, where_params = _where_clause(self._where_fragments)
			sql += where_sql
			params.extend(where_params)

		if self._group_by_fields:
			sql += f" GROUP BY {', '.join(self._group_by_fields)}"
		elif include_annotations and self._annotations and any(expr.contains_aggregate for expr in self._annotations.values()):
			sql += f" GROUP BY {self.model_cls.table_name}.{self.model_cls._pk_col}"

		if self._having_fragments:
			having_sql, having_params = _where_clause(self._having_fragments, "HAVING")
			sql += having_sql
			params.extend(having_params)
		return sql + order_sql + self._limit_offset_sql(), params

	def _limit_offset_sql(self) -> str:
		"""Render the trailing `LIMIT`/`OFFSET` clause."""
		sql = ""
		if self._limit_val is not None:
			# int(): an int subclass cannot format itself into the SQL.  SQLite rejects a count beyond
			# 64 bits ("datatype mismatch"); no table has that many rows, so clamping changes nothing.
			sql += f" LIMIT {min(int(self._limit_val), _MAX_ROW_COUNT)}"
		elif self._offset_val is not None:
			sql += " LIMIT -1"
		if self._offset_val is not None:
			sql += f" OFFSET {min(int(self._offset_val), _MAX_ROW_COUNT)}"
		return sql

	def _unordered(self) -> QuerySet:
		"""Drop ORDER BY when it cannot change the row set, so SQLite can flatten wrapping queries."""
		if not self._order_fields or self._limit_val is not None or self._offset_val is not None:
			return self
		qs = self._clone()
		qs._order_fields = []
		return qs

	def _needs_annotations(self) -> bool:
		"""Whether a select that projects one column must still carry the annotations (HAVING, or ORDER BY on an alias)."""
		# An ORDER BY term is "<column or alias>[ COLLATE <name>] ASC|DESC".
		return bool(self._having_fragments) or any(order.split(" ", 1)[0] in self._annotations for order in self._order_fields)

	def as_sql(self) -> tuple[str, list[Any]]:
		"""Return the `(sql, params)` pair without executing."""
		return self._build_select()

	def explain(self) -> str:
		"""Return the `EXPLAIN QUERY PLAN` output as an indented tree."""
		sql, params = self._build_select()
		depth: dict[int, int] = {0: 0}
		lines = []
		for row in Database.fetchall(f"EXPLAIN QUERY PLAN {sql}", params):
			level = depth[row["id"]] = depth.get(row["parent"], 0) + 1
			lines.append("  " * level + row["detail"])
		return "\n".join(lines)

	# ------------------------------------------------------------ row conversion

	def _converter(self, columns: tuple[str, ...]) -> Callable[[sqlite3.Row], Any]:
		"""Build the row-conversion function for a result with the given column names."""
		if self._values_fields is not None:
			return self._values_converter(columns)
		model = self.model_cls
		load = model._loader(columns, annotations=tuple(self._annotations))
		if not self._selected_related:
			return load
		related = []
		for relation_name, join_spec in self._selected_related.items():
			related_model = join_spec.related_model
			pk_column = f"{relation_name}__{related_model._pk_col}"
			if pk_column not in columns:
				continue  # only()/defer() replaced the select list, so the joined columns are absent
			fk_field = model._fields[relation_name]
			if not isinstance(fk_field, ForeignKeyField):
				raise RuntimeError(f"selected relation {relation_name!r} is not a foreign key")
			related.append(
				(fk_field.cache_attr_name, columns.index(pk_column), related_model._loader(columns, prefix=f"{relation_name}__"))
			)
		if not related:
			return load

		def convert(row: sqlite3.Row) -> Model:
			"""Hydrate the main instance and attach each non-NULL joined relation."""
			instance = load(row)
			d = vars(instance)
			for cache_name, pk_index, load_related in related:
				if row[pk_index] is not None:
					d[cache_name] = load_related(row)
			return instance

		return convert

	def _values_converter(self, columns: tuple[str, ...]) -> Callable[[sqlite3.Row], Any]:
		"""Build the converter for `values()` / `values_list()` rows."""
		names = self._values_fields or []
		index = _column_index(columns)
		fields = self.model_cls._fields
		plan: list[tuple[int | None, type, Callable[[Any], Any] | None]] = []
		for name in names:
			field: Field | None = fields.get(name)
			if field is not None and field.column_name in index:
				plan.append((index[field.column_name], field.hydration_passthrough() or _NO_PASSTHROUGH, field.from_db))
			else:
				plan.append((index.get(name), _NO_PASSTHROUGH, None))

		direct = [(i, passthrough, convert) for i, passthrough, convert in plan if i is not None]
		if len(direct) == len(plan):
			# Fast path (every projected name is a result column): read each value inline, because a
			# helper call per value costs more than the conversion.  Same rule as `value_at` below.
			if self._values_flat:
				i, passthrough, convert = direct[0]

				def flat(row: sqlite3.Row) -> Any:
					"""Read the single projected value."""
					raw = row[i]
					return raw if raw is None or type(raw) is passthrough or convert is None else convert(raw)

				return flat
			if self._values_mode == "tuple":
				return lambda row: tuple(
					[
						raw if (raw := row[i]) is None or type(raw) is passthrough or convert is None else convert(raw)
						for i, passthrough, convert in direct
					]
				)
			named = [(name, *step) for name, step in zip(names, direct, strict=True)]
			return lambda row: {
				name: raw if (raw := row[i]) is None or type(raw) is passthrough or convert is None else convert(raw)
				for name, i, passthrough, convert in named
			}

		def value_at(row: sqlite3.Row, i: int | None, passthrough: type, convert: Callable[[Any], Any] | None) -> Any:
			"""Read one projected value, deserializing declared fields."""
			if i is None:
				return None
			raw = row[i]
			return raw if raw is None or convert is None or type(raw) is passthrough else convert(raw)

		if self._values_flat:
			step = plan[0]
			return lambda row: value_at(row, *step)
		if self._values_mode == "tuple":
			return lambda row: tuple([value_at(row, *step) for step in plan])
		keyed = list(zip(names, plan, strict=True))
		return lambda row: {name: value_at(row, *step) for name, step in keyed}

	def _execute(self) -> tuple[sqlite3.Cursor, Callable[[sqlite3.Row], Any]]:
		"""Run the SELECT, returning its cursor and the matching row converter."""
		sql, params = self._build_select()
		cursor = Database.execute_read(sql, params)
		return cursor, self._converter(tuple([d[0] for d in cursor.description]))

	def _fetch_rows(self) -> tuple[list[Any], Callable[[sqlite3.Row], Any]]:
		"""Run the SELECT to completion, returning its raw rows and the matching row converter."""
		cursor, convert = self._execute()
		return cursor.fetchall(), convert

	# ------------------------------------------------------------ evaluation

	def all(self) -> list:
		"""Execute the query and return all results."""
		if self._prefetch_relations and self._values_fields is not None:
			raise ValueError("prefetch_related() cannot be combined with values() or values_list()")
		cursor, convert = self._execute()
		results = list(map(convert, cursor.fetchall()))
		if self._prefetch_relations:
			self._do_prefetch(results)
		return results

	async def aall(self) -> list:
		"""Async version of `all`."""
		return await athread(self.all)

	def first(self) -> Any:
		"""Return the first result or `None`."""
		qs = self._clone()
		qs._limit_val = min(qs._limit_val, 1) if qs._limit_val is not None else 1
		results = qs.all()
		return results[0] if results else None

	async def afirst(self) -> Any:
		"""Async version of `first`."""
		return await athread(self.first)

	def last(self) -> Any:
		"""Return the last result (reversed ordering; PK order when unordered).

		On a limited or offset queryset this is the last row of that window.
		"""
		if self._limit_val is not None or self._offset_val is not None:
			results = self.all()
			return results[-1] if results else None
		return self._reversed().first()

	async def alast(self) -> Any:
		"""Async version of `last`."""
		return await athread(self.last)

	def _reversed(self) -> QuerySet:
		"""Return a copy with ordering reversed (PK order when unordered)."""
		qs = self._clone()
		if qs._order_fields:
			qs._order_fields = [f"{f[:-4]} DESC" if f.endswith(" ASC") else f"{f[:-5]} ASC" for f in qs._order_fields]
			return qs
		return qs.order_by(f"-{self.model_cls._pk_name}")

	def get(self, **kwargs: Any) -> Model:
		"""Return exactly one result; raises on zero or multiple matches."""
		qs = self.filter(**kwargs) if kwargs else self._clone()
		qs._limit_val = min(qs._limit_val, 2) if qs._limit_val is not None else 2
		results = qs.all()
		if not results:
			raise RecordNotFoundError(f"No {self.model_cls.__name__} matches the given query")
		if len(results) > 1:
			raise MultipleResultsError(f"Expected 1 {self.model_cls.__name__}, got multiple")
		return results[0]

	async def aget(self, **kwargs: Any) -> Model:
		"""Async version of `get`."""
		return await athread(self.get, **kwargs)

	def _extreme(self, ordering: str) -> Model:
		"""Return the first row under `ordering` alone, raising when there is none."""
		if self._limit_val is not None or self._offset_val is not None:
			raise ValueError("latest()/earliest() cannot be used on a limited, offset, or sliced queryset")
		result = self.order_by().order_by(ordering).first()
		if result is None:
			raise RecordNotFoundError(f"No {self.model_cls.__name__} matches the given query")
		return result

	def latest(self, field: str | None = None) -> Model:
		"""Return the newest row by `field` (default: PK), ignoring any existing ordering.  Raises if empty.

		A leading `-` reverses the direction, so `latest("-age")` returns the youngest row.
		"""
		name = field or self.model_cls._pk_name
		return self._extreme(name[1:] if name.startswith("-") else f"-{name}")

	async def alatest(self, field: str | None = None) -> Model:
		"""Async version of `latest`."""
		return await athread(self.latest, field)

	def earliest(self, field: str | None = None) -> Model:
		"""Return the oldest row by `field` (default: PK), ignoring any existing ordering.  Raises if empty."""
		return self._extreme(field or self.model_cls._pk_name)

	async def aearliest(self, field: str | None = None) -> Model:
		"""Async version of `earliest`."""
		return await athread(self.earliest, field)

	def in_bulk(self, values: Any = None, *, field: str | None = None) -> dict[Any, Model]:
		"""Return `{key: instance}` for the given key `values` (default: all rows).

		`field` defaults to the primary key and must be unique per row.
		"""
		name = field or self.model_cls._pk_name
		if values is None:
			batches = [self]
		elif self._limit_val is not None or self._offset_val is not None:
			batches = [self.filter(**{f"{name}__in": list(values)})]  # one query, so the window applies once
		else:
			batches = [self.filter(**{f"{name}__in": chunk}) for chunk in _chunks(list(values))]
		result: dict[Any, Model] = {}
		for qs in batches:
			for instance in qs.all() if qs._prefetch_relations else qs.iterator():
				result[vars(instance).get(name)] = instance
		return result

	async def ain_bulk(self, values: Any = None, *, field: str | None = None) -> dict[Any, Model]:
		"""Async version of `in_bulk`."""
		return await athread(self.in_bulk, values, field=field)

	def iterator(self, chunk_size: int = 2000) -> Iterator:
		"""Stream results without materializing the full list.

		The SELECT is still running while the loop body executes, so do not write to the
		rows being read from inside the loop (a row moved by an update can be returned
		again); iterate the queryset itself, or `all()`, for that.
		"""
		if chunk_size < 1:
			raise ValueError("chunk_size must be >= 1")
		return self._stream(chunk_size)

	def _stream(self, chunk_size: int) -> Iterator:
		"""Generator behind `iterator` (split out so argument errors raise eagerly)."""
		cursor, convert = self._execute()
		while rows := cursor.fetchmany(chunk_size):
			yield from map(convert, rows)

	async def aiterator(self, chunk_size: int = 2000) -> AsyncIterator:
		"""Async streaming iteration (chunked fetches on a worker thread)."""
		if chunk_size < 1:
			raise ValueError("chunk_size must be >= 1")
		cursor, convert = await athread(self._execute)
		while rows := await athread(cursor.fetchmany, chunk_size):
			for row in rows:
				yield convert(row)

	def count(self) -> int:
		"""Return the number of matching rows."""
		sql, params = self._unordered()._build_select()
		return int(Database.fetch_value(f"SELECT COUNT(*) FROM ({sql})", params) or 0)

	async def acount(self) -> int:
		"""Async version of `count`."""
		return await athread(self.count)

	def exists(self) -> bool:
		"""Return `True` if at least one row matches (`SELECT 1 ... LIMIT 1`)."""
		sql, params = self._unordered()._build_select()
		return Database.fetchone(f"SELECT 1 FROM ({sql}) LIMIT 1", params) is not None

	async def aexists(self) -> bool:
		"""Async version of `exists`."""
		return await athread(self.exists)

	def aggregate(self, func: str, field: str) -> Any:
		"""Run an aggregate function (SUM, AVG, MIN, MAX, COUNT) over `field`.

		MIN and MAX compare with the field's `order_collation` (`IPAddressField`: numerically).
		"""
		func = func.upper()
		if func not in ("SUM", "AVG", "MIN", "MAX", "COUNT"):
			raise ValueError(f"Unsupported aggregate function: {func}")
		extreme = func in ("MIN", "MAX")
		qs = self._unordered()
		if qs is self:
			qs = self._clone()  # resolving a relation path adds a join; never to the caller's queryset
		if qs._raw_sql is not None:
			field_obj = qs.model_cls._fields.get(field)
			if field_obj is None:
				raise ValueError("aggregate() after a set operation supports direct model fields only")
			base_sql, params = qs._build_select()
			target = field_obj._ordered_sql(field_obj.column_name) if extreme else field_obj.column_name
			return Database.fetch_value(f"SELECT {func}({target}) FROM ({base_sql})", params)
		col, field_obj = qs._resolve_field_reference(field.split("__"))
		# HAVING groups by the annotations and ORDER BY may name their aliases, so they stay in the inner select then.
		include = qs._needs_annotations()
		base_sql, params = qs._build_select(select_override=[f"{col} AS __agg_target__"], include_annotations=include)
		target = field_obj._ordered_sql("__agg_target__") if extreme else "__agg_target__"
		return Database.fetch_value(f"SELECT {func}({target}) FROM ({base_sql})", params)

	async def aaggregate(self, func: str, field: str) -> Any:
		"""Async version of `aggregate`."""
		return await athread(self.aggregate, func, field)

	def paginate(self, *, page: int = 1, per_page: int = 20) -> Page:
		"""Return an offset-based `Page`."""
		return paginate_queryset(self, page=page, per_page=per_page)

	async def apaginate(self, *, page: int = 1, per_page: int = 20) -> Page:
		"""Async version of `paginate`."""
		return await athread(self.paginate, page=page, per_page=per_page)

	def cursor_paginate(self, *, per_page: int = 20, cursor_field: str = "", after: Any = None, before: Any = None) -> CursorPage:
		"""Return a cursor-based `CursorPage`."""
		return cursor_paginate_queryset(self, per_page=per_page, cursor_field=cursor_field, after=after, before=before)

	async def acursor_paginate(self, **kwargs: Any) -> CursorPage:
		"""Async version of `cursor_paginate`."""
		return await athread(self.cursor_paginate, **kwargs)

	def _do_prefetch(self, instances: list) -> None:
		"""Batch-load and attach prefetched reverse relations onto `instances`."""
		if not instances:
			return
		for relation_name in self._prefetch_relations:
			descriptor = getattr(self.model_cls, "_reverse_relations", {}).get(relation_name)
			if descriptor is None:
				raise ValueError(f"'{relation_name}' is not a known reverse relation on {self.model_cls.__name__}")
			fk_field_name = descriptor.field_name
			pk_values = [inst.pk for inst in instances if inst.pk is not None]
			if not pk_values:
				continue
			grouped: dict[Any, list] = {}
			for chunk in _chunks(pk_values):
				for item in descriptor.related_model.filter(**{f"{fk_field_name}__in": chunk}).all():
					grouped.setdefault(vars(item).get(fk_field_name), []).append(item)
			for inst in instances:
				vars(inst)[f"_prefetch_{relation_name}"] = grouped.get(inst.pk, [])

	# ------------------------------------------------------------ bulk mutation

	def _check_mutation(self, operation: str) -> None:
		"""Validate that a bulk UPDATE/DELETE can honor this query."""
		self._assert_composable(operation)
		if self._limit_val is not None or self._offset_val is not None:
			raise ValueError(f"{operation} does not support limit() or offset()")
		if self._group_by_fields or self._having_fragments:
			raise ValueError(f"{operation} does not support group_by() or having()")
		if self._join_specs:
			raise ValueError(f"{operation} does not support joined filters")

	def update(self, *, validate: bool = True, **kwargs: Any) -> int:
		"""Bulk UPDATE matching rows; supports expressions.  Returns affected count:

		Post.filter(id=pk).update(views=F("views") + 1)

		With `validate=True` plain values are coerced and validated like
		attribute assignment.  Signals are not sent.
		"""
		if not kwargs:
			raise ValueError("update() requires at least one field")
		self._check_mutation("update()")
		qs = self  # swapped for a private clone before an expression is rendered: that can register joins
		set_parts: list[str] = []
		set_params: list[Any] = []
		for key, value in kwargs.items():
			field_obj = qs.model_cls._fields.get(key)
			# Names that are not model fields are used as raw column names, so they
			# must be checked before being interpolated into the SET clause.
			col = field_obj.column_name if field_obj else validate_identifier(key, kind="update column")
			if isinstance(value, (Expression, QuerySet)):
				if qs is self:
					qs = self._clone()
				expr_sql, expr_params = qs._coerce_expression(value).as_sql(qs)
				set_parts.append(f"{col} = {expr_sql}")
				set_params.extend(expr_params)
				continue
			if field_obj is not None:
				value = field_obj.to_db(field_obj.clean(value) if validate else value)
			set_parts.append(f"{col} = ?")
			set_params.append(value)
		if qs._join_specs:
			raise ValueError("update() expressions cannot reference joined relations")
		where_sql, where_params = _where_clause(qs._where_fragments)
		sql = f"UPDATE {qs.model_cls.table_name} SET {', '.join(set_parts)}{where_sql}"
		return Database.execute(sql, set_params + where_params).rowcount

	async def aupdate(self, *, validate: bool = True, **kwargs: Any) -> int:
		"""Async version of `update`."""
		return await awrite(self.update, validate=validate, **kwargs)

	def delete(self) -> int:
		"""Bulk DELETE matching rows.  Returns the number of rows removed.  Signals are not sent."""
		self._check_mutation("delete()")  # nothing is rendered onto the queryset, so it needs no clone
		where_sql, params = _where_clause(self._where_fragments)
		return Database.execute(f"DELETE FROM {self.model_cls.table_name}{where_sql}", params).rowcount

	async def adelete(self) -> int:
		"""Async version of `delete`."""
		return await awrite(self.delete)

	# ------------------------------------------------------------ compilation

	def _split_lookup(self, key: str) -> tuple[list[str], str]:
		"""Split a lookup `key` into its field path and lookup operator (default `exact`)."""
		parts = key.split("__")
		if len(parts) > 1 and parts[-1] in _LOOKUP_NAMES:
			return parts[:-1], parts[-1]
		return parts, "exact"

	def _compile_q(self, expression: Q) -> tuple[str, list[Any]] | None:
		"""Compile a `Q` tree into an SQL fragment and its parameters, or `None` when it holds no condition.

		A `Q` without conditions (`Q()`, `~Q()`, `Q(Q(), Q())`) constrains nothing, negated or not:
		`exclude(Q())` excludes nothing, like `exclude()`.  Callers render `None` as `1=1`.

		A negated node renders as `CASE WHEN <condition> THEN 0 ELSE 1 END` (the same as
		`NOT COALESCE(<condition>, 0)`, and cheaper for SQLite to run): true when the condition
		is false or NULL, so negation keeps the rows SQL's three-valued `NOT` would drop.
		"""
		if expression.connector not in ("AND", "OR"):
			raise ValueError(f"Unsupported Q connector: {expression.connector!r}")
		compiled_children: list[str] = []
		params: list[Any] = []
		for child in expression.children:
			if isinstance(child, Q):
				compiled = self._compile_q(child)
				if compiled is None:
					continue  # an empty Q() constrains nothing: `Q() | Q(a=1)` must not become `1=1 OR a = 1`
				child_sql, child_params = compiled
			else:
				child_sql, child_params = self._compile_condition(*child)
			compiled_children.append(f"({child_sql})")
			params.extend(child_params)

		if not compiled_children:
			return None
		compiled_sql = f" {expression.connector} ".join(compiled_children)
		if expression.negated:
			compiled_sql = _negate_sql(compiled_sql)
		return compiled_sql, params

	def _compile_condition(self, key: str, value: Any) -> tuple[str, list[Any]]:
		"""Compile a single `field__lookup=value` condition to SQL and params."""
		field_parts, lookup = self._split_lookup(key)
		if len(field_parts) == 1 and field_parts[0] in self._annotations:
			# Compare against the annotation's expression, not its alias: SQLite resolves a bare name in
			# WHERE/HAVING to a real column first (a joined `views` column would shadow `views=Sum(...)`),
			# and the alias does not exist in UPDATE, DELETE, aggregate, or subquery statements.
			expression = self._annotations[field_parts[0]]
			expr_sql, expr_params = expression.as_sql(self)
			column_sql = f"({expr_sql})"
			compared = column_sql
			if lookup in _ORDER_LOOKUPS:
				compared = self._order_operand(column_sql, expression._order_collation(self), value)
			sql, params = self._compile_lookup(compared, None, lookup, value)
			# Without a field every lookup renders the column at most once, ahead of its own
			# parameters (an empty `in` list renders none).
			return sql, [*expr_params, *params] if column_sql in sql else params
		column_sql, field_obj = self._resolve_field_reference(field_parts)
		if lookup in _ORDER_LOOKUPS:
			collation = field_obj.order_collation
			if collation is not None or isinstance(value, F):  # (the usual case needs no collation)
				column_sql = self._order_operand(column_sql, collation, value)
		return self._compile_lookup(column_sql, field_obj, lookup, value)

	def _order_operand(self, column_sql: str, collation: str | None, value: Any) -> str:
		"""Apply the collation an ordering comparison of `column_sql` with `value` uses.

		That is the compared field's `order_collation`, else that of an `F()` it is compared with,
		so `ip__gt=...` and `text__gt=F("ip")` both compare IP addresses numerically.
		"""
		if collation is None and isinstance(value, F):
			collation = value._order_collation(self)
		return column_sql if collation is None else f"{column_sql} COLLATE {collation}"

	def _compile_lookup(self, column_sql: str, field_obj: Any, lookup: str, value: Any) -> tuple[str, list[Any]]:
		"""Compile `lookup` of the resolved `column_sql` against `value`.

		`field_obj` is `None` for an annotation; its lookups then render `column_sql` at most once.
		"""
		if value is None:
			if lookup == "exact":
				return f"{column_sql} IS NULL", []
			if lookup == "ne":
				return f"{column_sql} IS NOT NULL", []
			if lookup in _NULL_REJECTING_LOOKUPS:
				raise ValueError(f"'{lookup}' lookup does not accept None; use '__is_null=True' to match NULL")
		if lookup == "regex" and not isinstance(value, (Expression, QuerySet)):
			_check_regex(value)
		handler = _LOOKUP_DISPATCH.get(lookup)
		if handler is not None:
			return handler(self, column_sql, field_obj, value)
		if lookup in _PATTERN_LOOKUPS:
			return _compile_pattern(column_sql, lookup, value)

		operator = _OPERATORS[lookup]
		if isinstance(value, QuerySet):
			value = Subquery(value)
		if isinstance(value, Subquery):
			sub_sql, sub_params = value.as_sql(self)
			return f"{column_sql} {operator} {sub_sql}", sub_params
		if isinstance(value, Expression):
			expr_sql, expr_params = value.as_sql(self)
			return f"{column_sql} {operator} {expr_sql}", expr_params
		if field_obj is None or lookup in ("like", "glob", "regex"):  # patterns are text, not field values
			return f"{column_sql} {operator} ?", [value]
		return f"{column_sql} {operator} ?", [field_obj.to_db(value)]

	def _coerce_expression(self, value: Any) -> Expression:
		"""Wrap `value` as an `Expression` (field reference, subquery, or literal)."""
		if isinstance(value, Expression):
			return value
		if isinstance(value, QuerySet):
			return Subquery(value)
		if isinstance(value, str):
			if value == "*":
				return _STAR
			if "__" in value or value in self.model_cls._fields:
				return F(value)
		return Value(value)

	def _resolve_field_reference(self, path_parts: list[str]) -> tuple[str, Any]:
		"""Resolve a `__`-separated path to `(table.column, field_obj)`."""
		if not path_parts:
			raise ValueError("field path cannot be empty")

		current_model = self.model_cls
		current_alias = self.model_cls.table_name
		if len(path_parts) > 1:
			try:
				join_spec = self._ensure_join(tuple(path_parts[:-1]), join_type="LEFT")
			except ValueError as exc:
				raise ValueError(
					f"Unknown field path '{'__'.join(path_parts)}' for {self.model_cls.__name__} ({exc}); "
					f"if the last part is meant as a lookup, use one of: {', '.join(sorted(_LOOKUP_NAMES))}"
				) from exc
			current_model = join_spec.related_model
			current_alias = join_spec.alias

		field_obj = current_model._fields.get(path_parts[-1])
		if field_obj is None:
			raise ValueError(f"Unknown field path '{'__'.join(path_parts)}' for {self.model_cls.__name__}")
		return f"{current_alias}.{field_obj.column_name}", field_obj

	def _ensure_join(self, path: tuple[str, ...], *, join_type: str = "LEFT") -> _JoinSpec:
		"""Return (creating and caching if needed) the `_JoinSpec` for relation `path`."""
		join_type = join_type.upper()
		if join_type not in _JOIN_TYPES:
			raise ValueError(f"Unsupported join type: {join_type!r}")
		if not path:
			raise ValueError("relation path cannot be empty")
		existing = self._join_map.get(path)
		if existing is not None:
			if join_type == "INNER" and not existing.sql.startswith("INNER"):
				# An explicit INNER join wins over an implicit LEFT join on the same path, whichever came
				# first.  Specs are shared between clones, so replace rather than mutate.
				upgraded = replace(existing, sql="INNER" + existing.sql[existing.sql.index(" JOIN") :])
				self._join_map[path] = upgraded
				self._join_specs[self._join_specs.index(existing)] = upgraded
				for name, spec in self._selected_related.items():
					if spec is existing:
						self._selected_related[name] = upgraded
				return upgraded
			return existing

		relation_name = path[-1]
		parent_model = self.model_cls
		parent_alias = self.model_cls.table_name
		if len(path) > 1:
			parent_join = self._ensure_join(path[:-1], join_type=join_type)
			parent_model = parent_join.related_model
			parent_alias = parent_join.alias

		alias = f"jt{len(self._join_specs)}"

		if relation_name in parent_model._fields:
			field_obj = parent_model._fields[relation_name]
			if not isinstance(field_obj, ForeignKeyField):
				raise ValueError(f"'{relation_name}' is not a joinable ForeignKeyField")
			related_model = field_obj.related_model
			on_sql = f"{parent_alias}.{field_obj.column_name} = {alias}.{related_model._pk_col}"
			relation_kind, relation_field_name = "forward", relation_name
		else:
			descriptor: ReverseRelationDescriptor | None = getattr(parent_model, "_reverse_relations", {}).get(relation_name)
			if descriptor is None:
				raise ValueError(f"'{relation_name}' is not a joinable relation on {parent_model.__name__}")
			related_model = descriptor.related_model
			fk_field = related_model._fields[descriptor.field_name]
			on_sql = f"{alias}.{fk_field.column_name} = {parent_alias}.{parent_model._pk_col}"
			relation_kind, relation_field_name = "reverse", descriptor.field_name

		join_spec = _JoinSpec(
			path=path,
			alias=alias,
			related_model=related_model,
			relation_name=relation_name,
			relation_kind=relation_kind,
			relation_field_name=relation_field_name,
			sql=f"{join_type} JOIN {related_model.table_name} AS {alias} ON {on_sql}",
		)
		self._join_map[path] = join_spec
		self._join_specs.append(join_spec)
		return join_spec


def _compile_pattern(column_sql: str, lookup: str, value: Any) -> tuple[str, list[Any]]:
	"""Compile `contains`/`startswith`/`endswith` (GLOB) and their `i`-variants (LIKE)."""
	if value is None:
		raise ValueError(f"'{lookup}' lookup does not accept None; use '__is_null=True' to match NULL")
	operator, template = _PATTERN_LOOKUPS[lookup]
	if operator == "GLOB":
		return f"{column_sql} GLOB ?", [template.format(str(value).translate(_GLOB_ESCAPE))]
	return f"{column_sql} LIKE ? ESCAPE '\\'", [template.format(_escape_like(str(value)))]


def _negate_sql(sql: str) -> str:
	"""Return the NULL-safe negation of the condition `sql`: true when `sql` is false or NULL.

	`CASE WHEN c THEN 0 ELSE 1 END` equals `NOT COALESCE(c, 0)` and runs faster in SQLite;
	`c IS NOT TRUE` would too, but SQLite resolves `TRUE` to a column named "true" when one exists.
	"""
	return f"CASE WHEN {sql} THEN 0 ELSE 1 END"


def _membership(negate: bool) -> Callable[[QuerySet, str, Any, Any], tuple[str, list[Any]]]:
	"""Build the compiler for the `in` (or, when `negate`, `not_in`) lookup.

	`not_in` matches exactly the rows `in` does not: it renders the NULL-safe negation of the
	`in` form.  A `None` in a list matches NULL; the NULLs a subquery yields match nothing.
	Rendered `in` forms (`V` the non-NULL values, `not_in` wraps them in `_negate_sql`):

	    [] -> 0=1 (not_in: 1=1)   [None] -> col IS NULL (not_in: col IS NOT NULL)
	    V -> col IN V             V + None -> (col IN V OR col IS NULL)      subquery -> col IN (sub)

	Without a field (an annotation) `V + None` renders `COALESCE(col IN V, 1)`, which names the
	column only once.  More than `_IN_CHUNK` values render `V` as one JSON parameter when they allow it.
	"""

	def compile_membership(qs: QuerySet, col: str, field_obj: Any, value: Any) -> tuple[str, list[Any]]:
		"""Compile against a subquery or an iterable of values (a scalar counts as one value)."""
		if isinstance(value, QuerySet):
			value = Subquery(value)
		if isinstance(value, Subquery):
			sql, params = value.as_sql(qs)
			sql = f"{col} IN {sql}"
			return (_negate_sql(sql) if negate else sql), params
		values = list(value) if isinstance(value, Iterable) and not isinstance(value, (str, bytes, bytearray, memoryview)) else [value]
		if field_obj is not None:
			params = [field_obj.to_db(v) for v in values if v is not None]  # a `None` matches NULL rows instead
		else:
			params = [v for v in values if v is not None]
		has_null = len(params) != len(values)
		if not has_null and 0 < len(params) <= _IN_CHUNK:  # the usual case (`_negate_sql` inlined)
			placeholders = ", ".join("?" * len(params))
			if negate:
				return f"CASE WHEN {col} IN ({placeholders}) THEN 0 ELSE 1 END", params
			return f"{col} IN ({placeholders})", params
		if not params:
			if has_null:
				return f"{col} IS {'NOT ' if negate else ''}NULL", []
			return ("1=1" if negate else "0=1"), []
		if len(params) > _IN_CHUNK and (json_rhs := _json_operand(field_obj, params)) is not None:
			rhs, params = json_rhs
		else:
			rhs = f"({', '.join('?' * len(params))})"
		if not has_null:
			sql = f"{col} IN {rhs}"
		elif field_obj is None:
			sql = f"COALESCE({col} IN {rhs}, 1)"
		else:
			sql = f"({col} IN {rhs} OR {col} IS NULL)"
		return (_negate_sql(sql) if negate else sql), params

	return compile_membership


def _json_operand(field_obj: Any, values: list[Any]) -> tuple[str, list[Any]] | None:
	"""Return the `(SELECT value FROM json_each(?))` operand and its one parameter for `IN`, or `None`.

	`col IN (?, ?)` applies the column's affinity to the bound values, but `col IN (SELECT ...)`
	does not apply TEXT affinity: a TEXT column's operand casts each value to TEXT instead.  An
	expression without a field may have TEXT affinity too, so it qualifies only with strings.
	"""
	if field_obj is None:
		if not all(isinstance(value, str) for value in values):
			return None
		text = False
	else:
		text = _has_text_affinity(field_obj._column_type())
	payload = _json_array(values)
	if payload is None:
		return None
	return ("(SELECT CAST(value AS TEXT) FROM json_each(?))" if text else "(SELECT value FROM json_each(?))"), [payload]


def _has_text_affinity(declared_type: str) -> bool:
	"""Whether SQLite gives a column declared as `declared_type` TEXT affinity."""
	upper = declared_type.upper()
	return "INT" not in upper and ("CHAR" in upper or "CLOB" in upper or "TEXT" in upper)


_json_probe_lock = threading.Lock()
_json_probe: list[sqlite3.Connection | None] = []  # [connection] once opened; [None] when json_each is missing


def _json_each_decode(payload: str) -> list[Any] | None:
	"""Decode the JSON array `payload` with SQLite's `json_each`, or return `None` if this SQLite lacks it.

	Uses a private in-memory connection: the process links one SQLite library, so it decodes
	JSON exactly as the database connections do.  An empty `payload` only checks availability.
	"""
	with _json_probe_lock:
		if not _json_probe:
			connection: sqlite3.Connection | None = sqlite3.connect(":memory:", check_same_thread=False)
			try:
				connection.execute("SELECT value FROM json_each('[]')")
			except sqlite3.Error:
				connection.close()
				connection = None
			else:
				atexit.register(connection.close)
			_json_probe.append(connection)
		connection = _json_probe[0]
		if connection is None:
			return None
		if not payload:
			return []
		return [row[0] for row in connection.execute("SELECT value FROM json_each(?)", [payload])]


def _json_array(values: list[Any]) -> str | None:
	"""Encode `values` as one JSON array for `json_each`, or return `None` when that could change the result.

	Only `int` (64-bit), `str`, and `float` values qualify; each must come back from `json_each`
	as the value and type SQLite would compare when it is bound as a parameter.  Floats are
	verified (SQLite's decimal parser can be one bit off for extreme exponents).
	"""
	types = set(map(type, values))
	if types <= _JSON_EXACT_TYPES:  # the usual case, checked at C speed
		ints = values if types == {int} else [value for value in values if type(value) is int] if int in types else []
		if ints and not (_INT64_MIN <= min(ints) and max(ints) <= _INT64_MAX):
			return None
		floats: list[float] = [value for value in values if type(value) is float] if float in types else []
	else:  # subclasses (`IntEnum`, `StrEnum`, ...) encode like their base type
		floats = []
		for value in values:
			if isinstance(value, str):
				continue
			if isinstance(value, int):
				if not _INT64_MIN <= value <= _INT64_MAX:
					return None
				continue
			if isinstance(value, float):
				floats.append(value)
				continue
			return None
	try:
		payload = json.dumps(values, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
	except ValueError:  # NaN or infinity
		return None
	decoded = _json_each_decode(json.dumps(floats, separators=(",", ":")) if floats else "")
	if decoded is None:
		return None
	if any(type(got) is not float or got.hex() != float(want).hex() for got, want in zip(decoded, floats)):
		return None
	return payload


def _check_regex(pattern: Any) -> None:
	"""Reject a `regex` lookup value that the `REGEXP` function could only fail on, row by row."""
	if pattern is None:
		raise ValueError("'regex' lookup requires a string pattern, got None; use '__is_null=True' to match NULL")
	if not isinstance(pattern, str):
		raise ValueError(f"'regex' lookup requires a string pattern, got {type(pattern).__name__}")
	try:
		re.compile(pattern)
	except (re.error, RecursionError, OverflowError) as exc:
		raise ValueError(f"'regex' lookup got an invalid pattern {pattern!r}: {exc}") from exc


def _check_row_count(what: str, n: Any) -> None:
	"""Require a non-negative `int` (not `bool`) for LIMIT/OFFSET/slice values, which are interpolated into SQL."""
	if isinstance(n, bool) or not isinstance(n, int):
		raise TypeError(f"{what} requires an int, got {type(n).__name__}")
	if n < 0:
		raise ValueError(f"{what} cannot be negative")


def _chunks(values: list[Any]) -> Iterator[list[Any]]:
	"""Split `values` into lists of at most `_IN_CHUNK` items."""
	for start in range(0, len(values), _IN_CHUNK):
		yield values[start : start + _IN_CHUNK]


def _compile_is_null(qs: QuerySet, col: str, field_obj: Any, value: Any) -> tuple[str, list[Any]]:
	"""Compile an `is_null` lookup to `IS NULL` or `IS NOT NULL`."""
	return f"{col} {'IS NULL' if value else 'IS NOT NULL'}", []


def _between(lookup: str) -> Callable[[QuerySet, str, Any, Any], tuple[str, list[Any]]]:
	"""Build the compiler for the `between` or `range` lookup (named `lookup` in errors)."""

	def compile_between(qs: QuerySet, col: str, field_obj: Any, value: Any) -> tuple[str, list[Any]]:
		"""Compile to `BETWEEN ? AND ?` from a 2-element value; a `None` bound is rejected."""
		if not isinstance(value, (list, tuple)) or len(value) != 2:
			raise ValueError(f"'{lookup}' lookup requires a 2-element tuple/list")
		lo, hi = value
		if lo is None or hi is None:
			raise ValueError(
				f"'{lookup}' lookup does not accept a None bound; use '__gte'/'__lte' for an open range or '__is_null=True' to match NULL"
			)
		if field_obj:
			lo, hi = field_obj.to_db(lo), field_obj.to_db(hi)
		return f"{col} BETWEEN ? AND ?", [lo, hi]

	return compile_between


_LOOKUP_DISPATCH: dict[str, Callable[[QuerySet, str, Any, Any], tuple[str, list[Any]]]] = {
	"in": _membership(negate=False),
	"not_in": _membership(negate=True),
	"is_null": _compile_is_null,
	"between": _between("between"),
	"range": _between("range"),
}

_LOOKUP_NAMES = frozenset(_OPERATORS) | frozenset(_PATTERN_LOOKUPS) | frozenset(_LOOKUP_DISPATCH)
