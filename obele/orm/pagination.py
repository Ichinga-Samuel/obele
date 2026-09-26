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
from dataclasses import dataclass
from typing import Any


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

	def __iter__(self):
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

	def __iter__(self):
		"""Iterate over the items on this page."""
		return iter(self.items)

	def __len__(self) -> int:
		"""Return the number of items on this page."""
		return len(self.items)

	def __repr__(self) -> str:
		"""Return a compact summary of the item count and navigation flags."""
		return f"<CursorPage items={len(self.items)} has_next={self.has_next} has_prev={self.has_prev}>"


def paginate_queryset(queryset: Any, *, page: int = 1, per_page: int = 20) -> Page:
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


def cursor_paginate_queryset(
	queryset: Any, *, per_page: int = 20, cursor_field: str = "", after: Any = None, before: Any = None
) -> CursorPage:
	"""Cursor-based pagination; efficient for large datasets.

	The queryset should be ordered by `cursor_field` (default: the PK).
	"""
	if per_page < 1:
		raise ValueError("per_page must be >= 1")
	if after is not None and before is not None:
		raise ValueError("after and before are mutually exclusive")

	field = cursor_field or queryset.model_cls._pk_name
	if field not in queryset.model_cls._fields:
		raise ValueError(f"Unknown cursor field {field!r} on {queryset.model_cls.__name__}")

	column_sql, _ = queryset._resolve_field_reference([field])
	if not queryset._order_fields:
		queryset = queryset.order_by(field)
	leading_order = queryset._order_fields[0]
	if leading_order not in (f"{column_sql} ASC", f"{column_sql} DESC"):
		raise ValueError("cursor_field must be the leading order_by() field")
	descending = leading_order.endswith(" DESC")

	def cursor_value(item: Any) -> Any:
		"""Extract the cursor from model and projected-value results."""
		if isinstance(item, dict):
			return item.get(field)
		value_fields = queryset._values_fields
		if value_fields is not None:
			if field not in value_fields:
				raise ValueError("cursor_field must be included in values()/values_list()")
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
