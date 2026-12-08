"""Pagination utilities for QuerySet results.

Offset-based and cursor-based pagination:

    page = User.order_by("name").paginate(page=2, per_page=25)
    page.items, page.total, page.pages, page.has_next, page.has_prev

    page = User.order_by("id").cursor_paginate(per_page=25)
    nxt  = User.order_by("id").cursor_paginate(per_page=25, after=page.end_cursor)

Async versions live on the QuerySet (`apaginate` / `acursor_paginate`).
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Buffer, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .exceptions import FieldValidationError

if TYPE_CHECKING:
	from .query import QuerySet


@dataclass(frozen=True, slots=True)
class Page:
	"""Result of offset-based pagination."""

	items: list[Any]
	page: int
	per_page: int
	total: int
	pages: int
	has_next: bool
	has_prev: bool

	def __iter__(self) -> Iterator[Any]:
		"""Iterate over the items on this page."""
		return iter(self.items)

	def __len__(self) -> int:
		"""Return the number of items on this page."""
		return len(self.items)

	def __repr__(self) -> str:
		"""Return a compact summary of the page position and item counts."""
		return f"<Page {self.page}/{self.pages} items={len(self.items)} total={self.total}>"


@dataclass(frozen=True, slots=True)
class CursorPage:
	"""Result of cursor-based pagination."""

	items: list[Any]
	per_page: int
	has_next: bool
	has_prev: bool
	start_cursor: Any
	end_cursor: Any

	def __iter__(self) -> Iterator[Any]:
		"""Iterate over the items on this page."""
		return iter(self.items)

	def __len__(self) -> int:
		"""Return the number of items on this page."""
		return len(self.items)

	def __repr__(self) -> str:
		"""Return a compact summary of the item count and navigation flags."""
		return f"<CursorPage items={len(self.items)} has_next={self.has_next} has_prev={self.has_prev}>"


def paginate_queryset(queryset: QuerySet, *, page: int = 1, per_page: int = 20) -> Page:
	"""Offset-based pagination over `queryset` (1-indexed pages)."""
	if page < 1:
		raise ValueError("page must be >= 1")
	if per_page < 1:
		raise ValueError("per_page must be >= 1")

	total = queryset.count()
	pages = max(1, math.ceil(total / per_page))
	start = (page - 1) * per_page
	items = queryset[start : start + per_page].all()
	return Page(items=items, page=page, per_page=per_page, total=total, pages=pages, has_next=page < pages, has_prev=page > 1)


def _check_cursor(name: str, cursor: Any, field: str, field_obj: Any) -> None:
	"""Reject a cursor that cannot be compared with the cursor column, before any query runs.

	Cursors usually come back from a client, so a damaged one must fail as a plain
	`ValueError` rather than as a binding error from the middle of the page queries.
	"""
	try:
		stored = field_obj.to_db(cursor)
	except (TypeError, ValueError, ArithmeticError, FieldValidationError) as exc:
		raise ValueError(f"Invalid {name} cursor {cursor!r} for field '{field}'") from exc
	if isinstance(stored, float):
		valid = not math.isnan(stored)
	elif isinstance(stored, int):
		valid = -(2**63) <= stored < 2**63
	elif isinstance(stored, str) and field_obj.sql_type in ("INTEGER", "REAL"):
		# SQLite compares a numeric column with text numerically only when the text is a number
		# (`"25"` pages like `25`); any other text sorts after every number, so the page would
		# silently come back empty.
		try:
			valid = math.isfinite(float(stored)) and "_" not in stored
		except ValueError:
			valid = False
	else:  # the other values sqlite3 binds: text, buffers (bytes, `array`, ...), and what it adapts (`register_adapter`, `__conform__`)
		adapted = (type(stored), sqlite3.PrepareProtocol) in sqlite3.adapters or hasattr(stored, "__conform__")
		valid = adapted or isinstance(stored, (str, Buffer))
	if not valid:
		raise ValueError(f"Invalid {name} cursor {cursor!r} for field '{field}'")


def cursor_paginate_queryset(
	queryset: QuerySet, *, per_page: int = 20, cursor_field: str = "", after: Any = None, before: Any = None
) -> CursorPage:
	"""Cursor-based pagination; efficient for large datasets.

	The cursor field (default: the PK) must be the leading `order_by()` field and must be
	unique and non-NULL: rows that tie on it are skipped at page boundaries.  The queryset
	must not be limited, offset, or sliced, since the page window is computed from the cursor.
	Pages and cursor comparisons follow the field's ordering (an `IPAddressField` pages in
	numeric address order).
	"""
	if per_page < 1:
		raise ValueError("per_page must be >= 1")
	if after is not None and before is not None:
		raise ValueError("after and before are mutually exclusive")
	if queryset._limit_val is not None or queryset._offset_val is not None:
		raise ValueError("cursor pagination does not support a limited, offset, or sliced queryset")

	field = cursor_field or queryset.model_cls._pk_name
	if field not in queryset.model_cls._fields:
		raise ValueError(f"Unknown cursor field {field!r} on {queryset.model_cls.__name__}")

	column_sql, field_obj = queryset._resolve_field_reference([field])
	for name, cursor in (("after", after), ("before", before)):
		if cursor is not None:
			_check_cursor(name, cursor, field, field_obj)
	if not queryset._order_fields:
		queryset = queryset.order_by(field)
	leading_order = queryset._order_fields[0]
	ordered_sql = field_obj._ordered_sql(column_sql)  # as `order_by()` renders it (an `IPAddressField` carries its collation)
	if leading_order not in (f"{ordered_sql} ASC", f"{ordered_sql} DESC"):
		raise ValueError("cursor_field must be the leading order_by() field")
	descending = leading_order.endswith(" DESC")

	def cursor_value(item: Any) -> Any:
		"""Extract the cursor from model and projected-value results."""
		value_fields = queryset._values_fields
		if value_fields is not None and field not in value_fields:
			raise ValueError("cursor_field must be included in values()/values_list()")
		if isinstance(item, dict):
			return item[field]
		if value_fields is not None:
			if queryset._values_flat:
				return item
			return item[value_fields.index(field)]
		return getattr(item, field)

	if before is not None:
		lookup = "gt" if descending else "lt"
		page_query = queryset.filter(**{f"{field}__{lookup}": before})._reversed()
		items = page_query[: per_page + 1].all()
		has_prev = len(items) > per_page
		items = list(reversed(items[:per_page]))
		next_lookup = "lte" if descending else "gte"
		has_next = queryset.filter(**{f"{field}__{next_lookup}": before}).exists()
	else:
		page_query = queryset
		if after is not None:
			lookup = "lt" if descending else "gt"
			page_query = page_query.filter(**{f"{field}__{lookup}": after})
		items = page_query[: per_page + 1].all()
		has_next = len(items) > per_page
		items = items[:per_page]
		if after is None:
			has_prev = False
		else:
			prev_lookup = "gte" if descending else "lte"
			has_prev = queryset.filter(**{f"{field}__{prev_lookup}": after}).exists()

	return CursorPage(
		items=items,
		per_page=per_page,
		has_next=has_next,
		has_prev=has_prev,
		start_cursor=cursor_value(items[0]) if items else None,
		end_cursor=cursor_value(items[-1]) if items else None,
	)


__all__ = ["Page", "CursorPage", "paginate_queryset", "cursor_paginate_queryset"]
