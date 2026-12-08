"""Reusable model mixins for common patterns.

Compose with `Model` via multiple inheritance:

    from obele import Model, TimestampMixin, SoftDeleteMixin

    class Article(TimestampMixin, SoftDeleteMixin, Model):
        title = TextField()

    article = Article.create(title="Hello")
    article.created_at   # auto-set on insert
    article.updated_at   # auto-set on every save

    article.delete()     # soft-delete (is_deleted=True, deleted_at=now)
    Article.all()        # excludes soft-deleted rows
    Article.with_deleted().all()
    Article.only_deleted().all()
    article.restore()
    article.hard_delete()  # permanent removal

The async methods (`asave`, `adelete`, ...) inherited from `Model`
automatically pick up these overrides - no async twins needed here.

List the mixins before `Model` in the bases (as above); placed after it, their
methods are shadowed by `Model`'s.  Bulk and set-based operations bypass these
hooks: `bulk_create`, `bulk_update`, `upsert`, and `QuerySet.update` do not stamp
timestamps, and `QuerySet.delete` removes rows permanently even for a soft-delete
model (filter and call `update(is_deleted=True, deleted_at=...)` to soft-delete in bulk).
"""

from __future__ import annotations

import datetime
from typing import Any, ClassVar, cast

from .database import awrite
from .exceptions import RecordNotFoundError
from .fields import BooleanField, DateTimeField
from .model import Model
from .query import QuerySet


def _utcnow() -> datetime.datetime:
	"""Return the current time as a timezone-aware UTC datetime."""
	return datetime.datetime.now(tz=datetime.UTC)


class TimestampMixin:
	"""Adds auto-managed `created_at` and `updated_at` fields."""

	created_at: ClassVar[DateTimeField] = DateTimeField(nullable=True, index=True)
	updated_at: ClassVar[DateTimeField] = DateTimeField(nullable=True, index=True)

	def save(self) -> None:
		"""Stamp `updated_at` (and `created_at` on insert), then save."""
		now = _utcnow()
		if not getattr(self, "_persisted", False) or getattr(self, "pk", None) is None:  # the same test Model.save uses
			vars(self)["created_at"] = now
		vars(self)["updated_at"] = now
		super().save()  # type: ignore[attr-defined]


class SoftDeleteMixin:
	"""Soft-delete support via `is_deleted` / `deleted_at`.

	`delete` marks the row deleted instead of removing it; default
	queries exclude soft-deleted rows.
	"""

	is_deleted: ClassVar[BooleanField] = BooleanField(default=False, index=True)
	deleted_at: ClassVar[DateTimeField] = DateTimeField(nullable=True)

	def delete(self) -> None:
		"""Soft-delete this instance (mark as deleted, keep the row)."""
		self._set_deleted(True)

	def restore(self) -> None:
		"""Un-delete a soft-deleted instance."""
		self._set_deleted(False)

	def _set_deleted(self, deleted: bool) -> None:
		"""Flip the soft-delete flags on a saved instance and persist them."""
		if getattr(self, "pk", None) is None or not getattr(self, "_persisted", False):
			raise RecordNotFoundError(f"Cannot {'delete' if deleted else 'restore'} an unsaved instance")
		d = vars(self)
		previous = (d.get("is_deleted"), d.get("deleted_at"))
		d["is_deleted"] = deleted
		d["deleted_at"] = _utcnow() if deleted else None
		try:
			self.save()  # type: ignore[attr-defined]
		except BaseException:
			snapshot = getattr(self, "_snapshot", {})
			if (snapshot.get("is_deleted"), snapshot.get("deleted_at")) != (d["is_deleted"], d["deleted_at"]):
				# Nothing was written (validation failed, or the row is gone): the instance must not claim otherwise.
				# When the snapshot did advance, the write happened and a `post_save` receiver raised: keep the flags.
				d["is_deleted"], d["deleted_at"] = previous
			raise

	async def arestore(self) -> None:
		"""Async version of `restore`."""
		await awrite(self.restore)

	def hard_delete(self) -> None:
		"""Permanently remove this instance from the database."""
		Model.delete(cast(Any, self))

	async def ahard_delete(self) -> None:
		"""Async version of `hard_delete`."""
		await awrite(self.hard_delete)

	@classmethod
	def _queryset(cls) -> Any:
		"""Exclude soft-deleted rows by default."""
		return QuerySet(cast(Any, cls)).filter(is_deleted=False)

	@classmethod
	def with_deleted(cls) -> Any:
		"""Return a QuerySet that includes soft-deleted rows."""
		return QuerySet(cast(Any, cls))

	@classmethod
	def only_deleted(cls) -> Any:
		"""Return a QuerySet of only soft-deleted rows."""
		return QuerySet(cast(Any, cls)).filter(is_deleted=True)


__all__ = ["TimestampMixin", "SoftDeleteMixin"]
