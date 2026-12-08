"""Typed field descriptors for the ORM.

Each field maps a Python type to a SQLite column type, with support for
validation, serialization, and column-level constraints.

Conversion hooks:

- `to_python(value)` coerces a value assigned from Python code.
- `from_db(value)` converts a non-NULL value read from SQLite (defaults to
  `to_python`; JSON and pickle fields decode here instead).
- `to_db(value)` serializes a Python value for storage.
- `clean(value)` coerces then validates, for write paths that bypass the
  attribute descriptor (`bulk_create`, `QuerySet.update`).
"""

from __future__ import annotations

import copy
import datetime
import decimal
import enum
import ipaddress
import json
import math
import pickle
import re
import uuid
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from .exceptions import FieldValidationError
from .sql import IP_COLLATION, quote_sql_string, validate_identifier

if TYPE_CHECKING:
	from .model import Model


_MISSING = object()

_ON_DELETE_ACTIONS = frozenset({"CASCADE", "SET NULL", "SET DEFAULT", "RESTRICT", "NO ACTION"})


def _sql_literal(value: Any) -> str:
	"""Render a simple SQLite literal for DDL defaults."""
	if value is None:
		return "NULL"
	if isinstance(value, bool):
		return "1" if value else "0"
	if isinstance(value, int):
		return str(int(value))
	if isinstance(value, float):
		if not math.isfinite(value):
			raise ValueError(f"cannot use non-finite float {value!r} as a column default")
		return repr(float(value))
	if isinstance(value, (bytes, bytearray, memoryview)):
		return "X'" + bytes(value).hex() + "'"
	return quote_sql_string(str(value))


class Field:
	"""Base descriptor for all ORM fields.

	Args:
	    primary_key: Mark this column as the table's primary key.
	    nullable: Allow `None` values.
	    default: Python-side default (a value or a zero-arg callable).  Mutable
	        literals (lists, dicts, sets) are deep-copied for every instance.
	    db_default: Raw SQL expression used as the column `DEFAULT`.
	    unique: Add a UNIQUE constraint.
	    index: Create a secondary index on this column.
	    column_name: Override the column name (defaults to the attribute name).
	    validators: Extra callables `(value) -> None` that raise on bad input.
	    check: Raw SQL `CHECK` expression for the column.
	    choices: Iterable of permitted values.
	"""

	# A field is a data descriptor: `instance.<name>` always calls `__get__`/`__set__`, so the
	# stored value lives in the instance `__dict__` and is reached through `vars(instance)`.
	# Going through `getattr`/`setattr` here would recurse into the descriptor.
	#
	# Fields do not add themselves to `Model._fields` in `__set_name__`: the metaclass builds that
	# mapping, because it must also merge inherited and mixin fields in declaration order.
	sql_type: str = ""
	python_type: type = object
	# Values that can change in place (JSON containers, pickled objects) are
	# dirty-tracked by their serialized form instead of by identity/equality.
	mutable: bool = False
	# When SQLite returns exactly this type, `from_db` is the identity and
	# hydration skips the call.  Reset automatically for subclasses that
	# override `to_python`, `from_db`, or `python_type` without re-declaring it.
	_passthrough: type | None = None
	# True only on the built-in classes that declare it.  Their `validate` (and `IntegerField.to_python`,
	# `DateTimeField.from_db`/`to_db`) then takes a fast path that inlines the base-class chain; a subclass
	# may override any link of that chain, so subclasses get False automatically and keep the full chain.
	_stock: bool = False
	# Collation obele's generated SQL applies when it orders or order-compares this field's column
	# (`order_by()`, `gt`/`lt`/`range` lookups, MIN/MAX, cursor pagination), as `<column> COLLATE <name>`;
	# equality, `in`, DISTINCT and GROUP BY keep the column's own collation.  The column DDL never
	# carries it.  `None` (every field but `IPAddressField`) keeps SQLite's own ordering.  It must name
	# a collation every connection knows: a built-in one (BINARY, NOCASE, RTRIM) or `obele_ip`.
	order_collation: str | None = None

	__slots__ = (
		"primary_key",
		"nullable",
		"default",
		"db_default",
		"unique",
		"index",
		"column_name",
		"attr_name",
		"validators",
		"check",
		"choices",
		"_cached_ddl",
	)

	def __init_subclass__(cls, **kwargs: Any) -> None:
		"""Drop the fast paths a subclass may invalidate: stock validation always, hydration when it customizes conversion."""
		super().__init_subclass__(**kwargs)
		if "_stock" not in cls.__dict__:
			cls._stock = False
		# Walk the MRO up to the class that declared the fast path: a conversion hook defined
		# before it wins method resolution, whether it sits on the subclass or on a mixin.
		for klass in cls.__mro__:
			if "_passthrough" in klass.__dict__:
				break
			if {"to_python", "from_db", "python_type"} & klass.__dict__.keys():
				cls._passthrough = None
				break

	def __init__(
		self,
		*,
		primary_key: bool = False,
		nullable: bool = False,
		default: Any = _MISSING,
		db_default: str | None = None,
		unique: bool = False,
		index: bool = False,
		column_name: str = "",
		validators: Sequence[Callable[[Any], None]] | None = None,
		check: str | None = None,
		choices: Sequence[Any] | None = None,
	) -> None:
		"""Store the field's configuration; the column and attribute names are resolved later in `__set_name__`."""
		self.primary_key = primary_key
		self.nullable = nullable
		self.default = default
		self.db_default = db_default
		self.unique = unique
		self.index = index
		self.column_name = column_name
		self.validators = tuple(validators or ())
		self.check = check
		self.choices = tuple(choices) if choices is not None else None
		self.attr_name = ""
		self._cached_ddl: str | None = None

	def hydration_passthrough(self) -> type | None:
		"""The type for which `from_db` is the identity, letting hydration skip the call (or `None`)."""
		return self._passthrough

	def __set_name__(self, owner: type, name: str) -> None:
		"""Record the attribute name, default the column name to it, and validate the column identifier."""
		self.attr_name = name
		if not self.column_name:
			self.column_name = name
		validate_identifier(self.column_name, kind="column name")
		self._cached_ddl = None

	def __get__(self, instance: Model | None, owner: type) -> Any:
		"""Return this field when accessed on the class, or the stored value when accessed on an instance."""
		if instance is None:
			return self
		return vars(instance).get(self.attr_name)

	def __set__(self, instance: Model, value: Any) -> None:
		"""Coerce and store the assigned value, allowing `None` only when the field permits it."""
		if value is None:
			self._reject_null()
		else:
			value = self.to_python(value)
		vars(instance)[self.attr_name] = value

	@property
	def has_default(self) -> bool:
		"""Whether a Python-side `default` was declared."""
		return self.default is not _MISSING

	def get_default(self) -> Any:
		"""Return a fresh default value (calling callables, copying mutable literals)."""
		default = self.default
		if callable(default):
			return default()
		if isinstance(default, (list, dict, set, bytearray)):
			return copy.deepcopy(default)
		return default

	def _reject_null(self) -> None:
		"""Raise `FieldValidationError` when `None` is disallowed."""
		if not self.nullable and not self.primary_key:
			raise FieldValidationError(f"Field '{self.column_name}' does not allow None")

	def _invalid(self, value: Any, target: str) -> FieldValidationError:
		"""Build the standard conversion error for `value`."""
		return FieldValidationError(f"Cannot convert {value!r} to {target} for field '{self.column_name}'")

	def to_python(self, value: Any) -> Any:
		"""Coerce a (non-None) value assigned from Python code to the field's type."""
		if isinstance(value, self.python_type):
			return value
		try:
			return self.python_type(value)
		except (TypeError, ValueError, OverflowError) as exc:
			raise self._invalid(value, self.python_type.__name__) from exc

	def from_db(self, value: Any) -> Any:
		"""Convert a non-NULL value read from SQLite to the field's Python type."""
		return self.to_python(value)

	def to_db(self, value: Any) -> Any:
		"""Convert a Python value to something SQLite can store."""
		return value

	def clean(self, value: Any) -> Any:
		"""Coerce and validate `value`, returning the Python value to store."""
		if value is not None:
			value = self.to_python(value)
		self.validate(value)
		return value

	def validate(self, value: Any) -> None:
		"""Validate `value` against this field's constraints (pre-write)."""
		if value is None:
			self._reject_null()
			return
		if not isinstance(value, self.python_type):
			raise FieldValidationError(f"Expected {self.python_type.__name__} for field '{self.column_name}', got {type(value).__name__}")
		self._run_extra_validation(value)

	def _run_extra_validation(self, value: Any) -> None:
		"""Enforce the `choices` constraint and run any user-supplied `validators`."""
		if self.choices is not None and value not in self.choices:
			raise FieldValidationError(f"Field '{self.column_name}' must be one of {self.choices!r}, got {value!r}")
		for validator in self.validators:
			validator(value)

	def _column_type(self) -> str:
		"""Return the SQLite column type used in DDL."""
		return self.sql_type

	def _ordered_sql(self, column_sql: str) -> str:
		"""Return `column_sql` as the ORM orders and order-compares it: with `COLLATE <order_collation>` when one is set."""
		collation = self.order_collation
		return column_sql if collation is None else f"{column_sql} COLLATE {collation}"

	def _build_ddl(self) -> str:
		"""Build the column-definition fragment for CREATE TABLE."""
		parts = [self.column_name, self._column_type()]
		if self.primary_key:
			parts.append("PRIMARY KEY")
		else:
			if not self.nullable:
				parts.append("NOT NULL")
			if self.unique:
				parts.append("UNIQUE")
		if self.db_default is not None:
			parts.append(f"DEFAULT {self.db_default}")
		elif self.default is not _MISSING and self.default is not None and not callable(self.default):
			parts.append(f"DEFAULT {_sql_literal(self.to_db(self.default))}")
		if self.check is not None:
			parts.append(f"CHECK ({self.check})")
		return " ".join(parts)

	def column_ddl(self) -> str:
		"""Return the (cached) column-definition fragment for CREATE TABLE."""
		if self._cached_ddl is None:
			self._cached_ddl = self._build_ddl()
		return self._cached_ddl

	def __repr__(self) -> str:
		"""Return a debug representation showing the field type and column name."""
		return f"<{type(self).__name__} column={self.column_name!r}>"


class _BoundedNumericMixin:
	"""Adds `min_value` / `max_value` range validation."""

	__slots__ = ()
	min_value: Any
	max_value: Any
	column_name: str

	def _set_bounds(self, min_value: Any, max_value: Any) -> None:
		"""Store the inclusive bounds, rejecting a range that no value could satisfy."""
		if min_value is not None and max_value is not None and min_value > max_value:
			raise ValueError(f"min_value ({min_value!r}) cannot exceed max_value ({max_value!r})")
		self.min_value = min_value
		self.max_value = max_value

	def _check_bounds(self, value: Any) -> None:
		"""Raise `FieldValidationError` if `value` falls outside the configured bounds."""
		if self.min_value is not None and value < self.min_value:
			raise FieldValidationError(f"Field '{self.column_name}' must be >= {self.min_value}, got {value!r}")
		if self.max_value is not None and value > self.max_value:
			raise FieldValidationError(f"Field '{self.column_name}' must be <= {self.max_value}, got {value!r}")


_INT64_MIN, _INT64_MAX = -(2**63), 2**63 - 1


class IntegerField(_BoundedNumericMixin, Field):
	"""Integer column (`INTEGER`) exposed as Python `int`, with optional `min_value` / `max_value` bounds.

	Floats and decimals are accepted only when integral; `True`/`False` are rejected.
	"""

	sql_type = "INTEGER"
	python_type = int
	_passthrough = int
	_stock = True

	__slots__ = ("min_value", "max_value")

	def __init__(self, *, min_value: int | None = None, max_value: int | None = None, **kwargs: Any):
		"""Accept optional inclusive `min_value` / `max_value` bounds alongside the base field options."""
		super().__init__(**kwargs)
		self._set_bounds(min_value, max_value)

	def to_python(self, value: Any) -> int:
		"""Convert to `int` without silently accepting booleans or dropping a fractional part."""
		if type(value) is int and self._stock:
			return value  # fast path (stock class): an exact int is neither a bool nor in need of conversion
		if isinstance(value, bool):
			raise FieldValidationError(f"Expected int for field '{self.column_name}', got bool")
		converted = super().to_python(value)
		if isinstance(value, (float, decimal.Decimal)) and converted != value:
			raise self._invalid(value, "int without losing precision")
		return converted

	def from_db(self, value: Any) -> int:
		"""Convert a stored value leniently: a non-integral REAL in the column truncates, as `int()` does.

		SQLite's type affinity lets such values in (for example through an
		`F("qty") * 1.5` update), and a read must not fail because of them.
		"""
		if isinstance(value, float) and math.isfinite(value):
			value = int(value)
		return self.to_python(value)

	def validate(self, value: Any) -> None:
		"""Validate as an `int` and enforce the configured numeric bounds."""
		if type(value) is int and self._stock:
			# Fast path (stock class, exact int): the checks below, in the same order, without the calls.
			if self.choices is not None or self.validators:
				self._run_extra_validation(value)
			if not _INT64_MIN <= value <= _INT64_MAX:
				raise FieldValidationError(f"Field '{self.column_name}' is outside SQLite's 64-bit integer range, got {value!r}")
			if self.min_value is not None or self.max_value is not None:
				self._check_bounds(value)
			return
		if isinstance(value, bool):
			raise FieldValidationError(f"Expected int for field '{self.column_name}', got bool")
		super().validate(value)
		if value is not None:
			if not _INT64_MIN <= value <= _INT64_MAX:
				# Judge what is actually bound: a subclass may store big integers in another form (as text, say).
				bound = self.to_db(value)
				if isinstance(bound, int) and not _INT64_MIN <= bound <= _INT64_MAX:
					raise FieldValidationError(f"Field '{self.column_name}' is outside SQLite's 64-bit integer range, got {value!r}")
			self._check_bounds(value)


class TextField(Field):
	"""Text column (`TEXT`) exposed as Python `str`, with an optional `max_length` constraint."""

	sql_type = "TEXT"
	python_type = str
	_passthrough = str
	_stock = True

	__slots__ = ("max_length",)

	def __init__(self, *, max_length: int | None = None, **kwargs: Any):
		"""Accept an optional `max_length` in addition to the base field options."""
		super().__init__(**kwargs)
		self.max_length = max_length

	def validate(self, value: Any) -> None:
		"""Validate as a `str` and enforce `max_length` when set."""
		if type(value) is str and self._stock:
			# Fast path (stock class, exact str): the checks below, in the same order, without the calls.
			if self.choices is not None or self.validators:
				self._run_extra_validation(value)
			if self.max_length and len(value) > self.max_length:
				raise FieldValidationError(f"Field '{self.column_name}' exceeds max_length ({len(value)} > {self.max_length})")
			return
		super().validate(value)
		if value is not None and self.max_length and len(value) > self.max_length:
			raise FieldValidationError(f"Field '{self.column_name}' exceeds max_length ({len(value)} > {self.max_length})")


class RealField(_BoundedNumericMixin, Field):
	"""Floating-point column (`REAL`) exposed as Python `float`, with optional `min_value` / `max_value` bounds."""

	sql_type = "REAL"
	python_type = float
	_passthrough = float

	__slots__ = ("min_value", "max_value")

	def __init__(self, *, min_value: float | None = None, max_value: float | None = None, **kwargs: Any):
		"""Accept optional inclusive `min_value` / `max_value` bounds alongside the base field options."""
		super().__init__(**kwargs)
		self._set_bounds(min_value, max_value)

	def to_python(self, value: Any) -> float:
		"""Convert numeric input to `float`, deferring to the base conversion otherwise."""
		if isinstance(value, bool):
			raise FieldValidationError(f"Expected float for field '{self.column_name}', got bool")
		if isinstance(value, (int, float)):
			try:
				converted = float(value)
			except OverflowError as exc:  # an int beyond the float range
				raise self._invalid(value, "float") from exc
		else:
			converted = super().to_python(value)
		if converted != converted:  # NaN
			raise FieldValidationError(f"Field '{self.column_name}' does not accept NaN (SQLite stores it as NULL)")
		return converted

	def validate(self, value: Any) -> None:
		"""Accept any real number (`int` or `float`), enforce bounds, then choices/validators on the float value."""
		if value is None:
			return self._reject_null()
		if isinstance(value, bool) or not isinstance(value, (int, float)):
			raise FieldValidationError(f"Expected float for field '{self.column_name}', got {type(value).__name__}")
		if value != value:
			raise FieldValidationError(f"Field '{self.column_name}' does not accept NaN (SQLite stores it as NULL)")
		self._check_bounds(value)
		self._run_extra_validation(float(value))


class BlobField(Field):
	"""Binary column (`BLOB`) exposed as Python `bytes`."""

	sql_type = "BLOB"
	python_type = bytes
	_passthrough = bytes

	__slots__ = ()

	def to_python(self, value: Any) -> bytes:
		"""Accept bytes-like values only (an `int` would otherwise become that many zero bytes)."""
		if isinstance(value, bytes):
			return value
		if isinstance(value, (bytearray, memoryview)):
			return bytes(value)
		raise self._invalid(value, "bytes")


class _ConvertingField(Field):
	"""Base for fields whose validation is "converts cleanly, then choices/validators"."""

	__slots__ = ()

	def validate(self, value: Any) -> None:
		"""Validate by converting `value`, then run choices/validators on the converted value."""
		if value is None:
			return self._reject_null()
		self._run_extra_validation(self.to_python(value))


class DecimalField(_ConvertingField):
	"""Stored as TEXT, exposed as `decimal.Decimal` (exact round trip, including trailing zeros).

	Because the column holds text, SQL comparisons are textual: `filter(amount=Decimal("10.1"))`
	does not match a stored `"10.10"`, and ordering or `gt`/`lt` lookups compare strings
	(`"10.10" < "9"`).  Normalize values to a fixed scale (e.g. `Decimal.quantize`) before
	storing if you need exact-match lookups, and sort or compare numerically in Python.
	"""

	sql_type = "TEXT"
	python_type = decimal.Decimal

	__slots__ = ()

	def to_python(self, value: Any) -> decimal.Decimal:
		"""Convert `value` to `decimal.Decimal`, parsing via its string form."""
		if isinstance(value, decimal.Decimal):
			return value
		try:
			return decimal.Decimal(str(value))
		except decimal.InvalidOperation as exc:
			raise self._invalid(value, "Decimal") from exc

	def to_db(self, value: Any) -> str | None:
		"""Serialize the Decimal to its canonical string form for storage."""
		return None if value is None else str(self.to_python(value))


class UUIDField(_ConvertingField):
	"""Stored as TEXT, exposed as `uuid.UUID`."""

	sql_type = "TEXT"
	python_type = uuid.UUID

	__slots__ = ()

	def to_python(self, value: Any) -> uuid.UUID:
		"""Convert `value` to `uuid.UUID`, accepting an existing UUID or its string form."""
		if isinstance(value, uuid.UUID):
			return value
		try:
			return uuid.UUID(str(value))
		except (TypeError, ValueError) as exc:
			raise self._invalid(value, "UUID") from exc

	def to_db(self, value: Any) -> str | None:
		"""Serialize the UUID to its canonical string form for storage."""
		return None if value is None else str(self.to_python(value))


class BooleanField(Field):
	"""Stored as 0/1 in SQLite, exposed as `bool` in Python."""

	sql_type = "INTEGER"
	python_type = bool

	__slots__ = ()

	def to_python(self, value: Any) -> bool:
		"""Convert standard boolean strings and integer flags to `bool`."""
		if isinstance(value, bool):
			return value
		if isinstance(value, str):
			normalized = value.strip().lower()
			if normalized in ("1", "true", "yes", "on"):
				return True
			if normalized in ("0", "false", "no", "off"):
				return False
		if isinstance(value, int) and value in (0, 1):
			return bool(value)
		raise self._invalid(value, "bool")

	def to_db(self, value: Any) -> int | None:
		"""Store the boolean as SQLite integer `0` or `1` (`None` passes through).

		Strings such as `"off"` go through `to_python`, so filters and updates use the
		same vocabulary as attribute assignment instead of Python truthiness.
		"""
		return None if value is None else int(self.to_python(value))


class _ISOField(Field):
	"""Base for date/time values stored as ISO-8601 TEXT.

	Strings passed to `to_db` (e.g. partial-date filter bounds) are stored
	verbatim so lexicographic comparisons keep working.
	"""

	sql_type = "TEXT"

	__slots__ = ()

	def to_python(self, value: Any) -> Any:
		"""Parse `value` from an instance of the field's type or an ISO-8601 string."""
		if isinstance(value, self.python_type):
			return value
		if isinstance(value, str):
			try:
				return self.python_type.fromisoformat(value)  # type: ignore[attr-defined]
			except ValueError as exc:
				raise self._invalid(value, self.python_type.__name__) from exc
		raise self._invalid(value, self.python_type.__name__)

	def to_db(self, value: Any) -> str | None:
		"""Serialize to an ISO-8601 string for storage."""
		if value is None:
			return None
		if isinstance(value, self.python_type):
			return self.to_python(value).isoformat()
		return str(value)


_UTC = datetime.UTC
_datetime = datetime.datetime
_parse_datetime = datetime.datetime.fromisoformat


def _utc_instant(value: datetime.datetime) -> datetime.datetime:
	"""Return `value` as a UTC datetime for the same instant.

	A naive value is returned unchanged, and so is an aware one whose instant no UTC
	datetime can hold (an offset can move the first or last day of the range past it).
	"""
	if value.utcoffset() is None:
		return value
	try:
		return value.astimezone(_UTC)
	except OverflowError:
		return value


class DateTimeField(_ISOField):
	"""Stored as ISO-8601 TEXT, exposed as `datetime.datetime`.

	Timezone-aware values are converted to UTC before they are stored, so the column
	holds text such as `"2024-05-01T08:30:00+00:00"` whatever offset was assigned, and
	filters (`exact`, `gt`/`lt`, `range`, ...), `order_by()`, `latest()` and cursor
	pagination compare instants correctly.  Aware values read back are UTC datetimes for
	the same instant (also for rows stored with another offset, e.g. by obele 1.x; run
	`bulk_update()` over such rows to rewrite them in UTC so SQL compares them
	correctly).  Naive values are stored and read back unchanged, and are compared as
	text; do not mix naive and aware values in one column.

	Pass `default=datetime.datetime.now` (or any callable) for an
	auto-populated timestamp; the field itself applies no implicit default.
	"""

	python_type = datetime.datetime

	__slots__ = ()

	_stock = True

	def from_db(self, value: Any) -> datetime.datetime:
		"""Parse a stored value, converting an aware datetime to UTC (a naive one is returned as stored)."""
		if type(value) is str and self._stock:
			try:
				result = _parse_datetime(value)
			except ValueError as exc:
				raise self._invalid(value, "datetime") from exc
		else:
			result = self.to_python(value)
		tz = result.tzinfo
		if tz is None or tz is _UTC:
			return result
		return _utc_instant(result)

	def to_db(self, value: Any) -> str | None:
		"""Serialize to ISO-8601 text, converting aware datetimes to UTC.

		A string holding an aware ISO-8601 datetime is normalized the same way, so it
		matches the stored text; any other string (a naive datetime, or a partial bound
		such as `"2024-05"`) is passed through verbatim for lexicographic comparisons.
		"""
		if type(value) is _datetime and self._stock:
			tz = value.tzinfo
			if tz is None or tz is _UTC:
				return value.isoformat()
			return _utc_instant(value).isoformat()
		if value is None:
			return None
		if isinstance(value, _datetime):
			value = self.to_python(value)
			if value.tzinfo is not None:
				value = _utc_instant(value)
			return value.isoformat()
		if isinstance(value, str):
			try:
				parsed = _parse_datetime(value)
			except ValueError:
				return value
			return value if parsed.utcoffset() is None else _utc_instant(parsed).isoformat()
		return str(value)


class DateField(_ISOField):
	"""Stored as ISO-8601 TEXT (date only), exposed as `datetime.date`.

	A `datetime` is truncated to its date, both on assignment and in filters.
	"""

	python_type = datetime.date

	__slots__ = ()

	def to_python(self, value: Any) -> datetime.date:
		"""Parse `value` into `datetime.date`, taking the date part of a datetime or datetime string."""
		if isinstance(value, datetime.datetime):
			return value.date()
		try:
			return super().to_python(value)
		except FieldValidationError:
			if not isinstance(value, str):
				raise
			try:
				return datetime.datetime.fromisoformat(value).date()
			except ValueError as exc:
				raise self._invalid(value, "date") from exc


class TimeField(_ISOField):
	"""Stored as ISO-8601 TEXT (time only), exposed as `datetime.time`."""

	python_type = datetime.time

	__slots__ = ()


_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)
_ONE_SECOND = datetime.timedelta(seconds=1)


class TimestampField(Field):
	"""Stored as INTEGER Unix-epoch seconds, exposed as UTC `datetime.datetime` once loaded.

	Faster to filter and sort than ISO-8601 text, and uses less storage.  Fractional
	seconds are truncated.  A naive `datetime` (or an ISO string without an offset) is
	interpreted in the host's local time zone when stored, as `datetime.timestamp()`
	does; pass aware values to make the stored instant machine-independent.
	"""

	sql_type = "INTEGER"
	python_type = datetime.datetime

	__slots__ = ()

	def to_python(self, value: Any) -> datetime.datetime:
		"""Parse `value` into a UTC `datetime.datetime` from a datetime, Unix-epoch number, or ISO string."""
		if isinstance(value, datetime.datetime):
			return value
		if isinstance(value, (int, float)) and not isinstance(value, bool):
			# Not `datetime.fromtimestamp`: on Windows it raises `OSError` for moments before 1970
			# or far in the future, which would make a stored row unreadable.
			try:
				return _EPOCH + datetime.timedelta(seconds=value)
			except (OverflowError, ValueError) as exc:  # NaN, infinity, or beyond year 1..9999
				raise self._invalid(value, "datetime") from exc
		if isinstance(value, str):
			try:
				return datetime.datetime.fromisoformat(value)
			except ValueError as exc:
				raise self._invalid(value, "datetime") from exc
		raise self._invalid(value, "datetime")

	def _epoch_seconds(self, value: datetime.datetime) -> int:
		"""Whole seconds since the Unix epoch, rounding down so the fraction is dropped on either side of 1970."""
		if value.utcoffset() is not None:
			return (value - _EPOCH) // _ONE_SECOND  # exact integer arithmetic, no platform time functions
		try:
			return math.floor(value.timestamp())
		except (OSError, OverflowError, ValueError) as exc:  # outside the platform's local-time range
			raise FieldValidationError(
				f"Cannot convert naive datetime {value!r} to a timestamp for field '{self.column_name}'; pass a timezone-aware datetime"
			) from exc

	def to_db(self, value: Any) -> int | None:
		"""Serialize `value` to integer Unix-epoch seconds for storage."""
		if value is None:
			return None
		if isinstance(value, datetime.datetime):
			return self._epoch_seconds(value)
		if isinstance(value, (int, float)) and not isinstance(value, bool):
			try:
				return math.floor(value)
			except (OverflowError, ValueError) as exc:  # infinity or NaN
				raise self._invalid(value, "timestamp") from exc
		if isinstance(value, str):
			return self._epoch_seconds(self.to_python(value))
		raise self._invalid(value, "timestamp")

	def validate(self, value: Any) -> None:
		"""Accept a `datetime` or numeric epoch value, then run extra validators."""
		if value is None:
			return self._reject_null()
		if isinstance(value, datetime.datetime):
			if not 1 < value.year < 9999:
				# An offset can move the first or last day of the datetime range to an instant that no UTC
				# datetime can hold: it would be stored, and then every load of the row would fail.
				stored = self.to_db(value)
				try:
					self.from_db(stored)
				except FieldValidationError as exc:
					raise FieldValidationError(
						f"Field '{self.column_name}' is outside the range a UTC datetime can hold (years 1 to 9999), got {value!r}"
					) from exc
		elif isinstance(value, bool) or not isinstance(value, (int, float)):
			raise FieldValidationError(f"Expected datetime or numeric for field '{self.column_name}', got {type(value).__name__}")
		self._run_extra_validation(value)


class _AnyValueField(Field):
	"""Base for fields holding arbitrary Python objects serialized into one column.

	Assigned values are stored as-is (a `str` stays a `str`); decoding
	happens only in `from_db`.
	"""

	python_type = object
	mutable = True

	__slots__ = ()

	def to_python(self, value: Any) -> Any:
		"""Keep assigned Python values unchanged."""
		return value

	def validate(self, value: Any) -> None:
		"""Reject `None` when disallowed, otherwise run the `choices` / `validators` checks."""
		if value is None:
			return self._reject_null()
		self._run_extra_validation(value)


# One shared encoder: `json.dumps` with non-default options builds a new `JSONEncoder` on every call.
# `encode` keeps no state between calls, so sharing it between threads is safe.
_encode_json = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode


class JSONField(_AnyValueField):
	"""Stored as TEXT (JSON), exposed as Python dict/list/scalar:

	class Config(Model):
	    data = JSONField(default=dict)

	In-place changes (`config.data["key"] = 1`) are detected by `save()`.
	"""

	sql_type = "TEXT"

	__slots__ = ()

	def from_db(self, value: Any) -> Any:
		"""Decode stored JSON text; non-text values pass through unchanged."""
		if not isinstance(value, (str, bytes, bytearray)):
			return value
		try:
			return json.loads(value)
		except ValueError as exc:  # JSONDecodeError and UnicodeDecodeError
			raise FieldValidationError(f"Invalid JSON for field '{self.column_name}': {exc}") from exc

	def to_db(self, value: Any) -> str | None:
		"""Encode `value` as a compact JSON string for storage."""
		if value is None:
			return None
		try:
			return _encode_json(value)
		except (TypeError, ValueError) as exc:
			raise FieldValidationError(f"Value for field '{self.column_name}' is not JSON-serializable") from exc


class PickleField(_AnyValueField):
	"""Stored as BLOB (pickled bytes), exposed as arbitrary Python objects:

	class Task(Model):
	    metadata = PickleField(nullable=True)

	Security:
	    Reading this field unpickles whatever bytes the column holds, and
	    `pickle` executes code during deserialization.  Only use it on
	    databases you fully control.  For data that may be written by
	    another party, use `JSONField` instead.
	"""

	sql_type = "BLOB"

	__slots__ = ()

	def from_db(self, value: Any) -> Any:
		"""Unpickle stored binary data back into the original Python object."""
		if not isinstance(value, (bytes, bytearray, memoryview)):
			return value
		try:
			return pickle.loads(bytes(value))
		except Exception as exc:
			raise FieldValidationError(f"Cannot unpickle value for field '{self.column_name}'") from exc

	def to_db(self, value: Any) -> bytes | None:
		"""Pickle `value` to bytes for storage using the highest protocol."""
		if value is None:
			return None
		try:
			return pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
		except (pickle.PicklingError, TypeError, AttributeError) as exc:
			raise FieldValidationError(f"Cannot pickle value for field '{self.column_name}'") from exc


class ForeignKeyField(Field):
	"""Foreign key referencing another Model's primary key.

	The column type, conversion, and validation follow the target model's
	primary-key field, so integer, text, and UUID keys all work.  Accepts
	either a raw PK value or a saved model instance:

	    class Post(Model):
	        author = ForeignKeyField(to=User, related_name="posts")

	    post.author = user_instance  # stores PK, caches instance
	    post.author = 3              # stores raw PK

	`to` may also be a string, resolved lazily so models can reference each
	other before both are defined.  A bare `"User"` works when exactly one
	registered model has that name; when several modules define a model of
	the same name, use the qualified form `"myapp.models:User"` (or
	`"myapp.models.User"`).
	"""

	sql_type = "INTEGER"
	python_type = int

	__slots__ = ("to", "on_delete", "related_name", "cache_attr_name", "_related_model")

	def __init__(self, *, to: type[Model] | str, on_delete: str = "CASCADE", related_name: str | None = None, **kwargs: Any) -> None:
		"""Configure the referenced model and validate `on_delete`; string targets are resolved lazily.

		Raises:
		    ValueError: If `on_delete` is not one of the supported SQLite actions.
		"""
		super().__init__(**kwargs)
		self.to = to  # resolved lazily when passed as a string
		self.on_delete = on_delete.upper()
		if self.on_delete not in _ON_DELETE_ACTIONS:
			# Sorted because a frozenset has no stable order; the message should read the same on every run.
			raise ValueError(f"on_delete must be one of {sorted(_ON_DELETE_ACTIONS)}, got {on_delete!r}")
		self.related_name = related_name
		self.cache_attr_name = ""
		self._related_model: type[Model] | None = None

	def __set_name__(self, owner: type, name: str) -> None:
		"""Also derive the instance-dict key used to cache the hydrated related object."""
		super().__set_name__(owner, name)
		self.cache_attr_name = f"_{name}_related_cache"

	def __get__(self, instance: Model | None, owner: type) -> Any:
		"""Return the cached related instance if hydrated, otherwise the stored primary-key value."""
		if instance is None:
			return self
		d = vars(instance)
		cached = d.get(self.cache_attr_name)
		return cached if cached is not None else d.get(self.attr_name)

	def __set__(self, instance: Model, value: Any) -> None:
		"""Assign either a related instance (caching it and storing its PK) or a raw primary-key value."""
		d = vars(instance)
		if value is None:
			self._reject_null()
			d.pop(self.cache_attr_name, None)
			d[self.attr_name] = None
		elif isinstance(value, self.related_model):
			d[self.attr_name] = self._instance_pk(value)
			d[self.cache_attr_name] = value
		else:
			d.pop(self.cache_attr_name, None)
			d[self.attr_name] = self.to_python(value)

	def _instance_pk(self, value: Model) -> Any:
		"""Return the primary key of a saved instance, raising if it has not yet been persisted."""
		pk_value = vars(value).get(value._pk_name)
		if pk_value is None:
			raise FieldValidationError(f"Cannot assign unsaved {type(value).__name__} to '{self.column_name}'")
		return pk_value

	@property
	def related_model(self) -> type[Model]:
		"""Resolve and cache the target `Model` class, looking up string references in the registry."""
		if self._related_model is None:
			if isinstance(self.to, str):
				from .model import _lookup_model

				self._related_model = _lookup_model(self.to)
			else:
				self._related_model = self.to
		return self._related_model

	@property
	def target_field(self) -> Field:
		"""The primary-key field of the related model."""
		pk_field = self.related_model._pk_field
		if pk_field is None:
			raise FieldValidationError(f"'{self.column_name}' references a model without a primary key")
		return pk_field

	def _key_field(self) -> Field:
		"""The field that finally holds the key: the target key may itself be a foreign key (a table keyed by its parent)."""
		target = self.target_field
		return target._key_field() if isinstance(target, ForeignKeyField) else target

	@property
	def order_collation(self) -> str | None:  # type: ignore[override]
		"""Order the key the way its target primary key orders (an `IPAddressField` key sorts numerically)."""
		try:
			return self._key_field().order_collation
		except FieldValidationError:  # target model without a primary key: plain ordering
			return None

	def hydration_passthrough(self) -> type | None:
		"""Use the target primary key's fast path (an `int` shortcut would skip e.g. an `IntEnum` key's conversion)."""
		try:
			return self.target_field.hydration_passthrough()
		except FieldValidationError:  # target not registered yet: always convert
			return None

	def to_python(self, value: Any) -> Any:
		"""Reduce a related instance to its PK, then coerce with the target PK field."""
		if isinstance(value, self.related_model):
			return self._instance_pk(value)
		return self.target_field.to_python(value)

	def from_db(self, value: Any) -> Any:
		"""Convert a stored key the way the target primary key converts its own column."""
		if type(self).to_python is not ForeignKeyField.to_python:
			return self.to_python(value)  # a subclass customized `to_python`; `from_db` keeps defaulting to it
		return self.target_field.from_db(value)

	def to_db(self, value: Any) -> Any:
		"""Reduce a related instance to its primary key and serialize it like the target PK."""
		if value is None:
			return None
		if isinstance(value, self.related_model):
			value = self._instance_pk(value)
		return self.target_field.to_db(value)

	def validate(self, value: Any) -> None:
		"""Accept a saved related instance or a value of the target primary key's type."""
		if value is None:
			return self._reject_null()
		if isinstance(value, self.related_model):
			self._instance_pk(value)
			return
		target = self._key_field()
		# An `EnumField` declares its storage type as `python_type`; the key it holds is an enum member.
		expected = target.enum_class if isinstance(target, EnumField) else target.python_type
		if isinstance(value, bool) or not isinstance(value, expected):
			raise FieldValidationError(f"Expected {expected.__name__} for field '{self.column_name}', got {type(value).__name__}")
		self._run_extra_validation(value)

	def _column_type(self) -> str:
		"""Match the SQLite type of the referenced primary key."""
		return self.target_field._column_type()

	def _build_ddl(self) -> str:
		"""Extend the base column DDL with a `REFERENCES` clause and `ON DELETE` action."""
		related = self.related_model
		return f"{super()._build_ddl()} REFERENCES {related.table_name}({related._pk_col}) ON DELETE {self.on_delete}"


class EnumField(_ConvertingField):
	"""Stored as TEXT, exposed as a Python `Enum`:

	class Status(enum.Enum):
	    DRAFT = "draft"
	    PUBLISHED = "published"

	class Post(Model):
	    status = EnumField(enum_class=Status, default=Status.DRAFT)
	"""

	sql_type = "TEXT"
	python_type = str  # storage type

	__slots__ = ("enum_class",)

	def __init__(self, *, enum_class: type[enum.Enum], **kwargs: Any):
		"""Bind the field to `enum_class`, whose members it converts to and from."""
		super().__init__(**kwargs)
		self.enum_class = enum_class

	def to_python(self, value: Any) -> enum.Enum:
		"""Resolve `value` to an `enum_class` member, trying its value, name, and integer value in turn."""
		if isinstance(value, self.enum_class):
			return value
		for candidate in (value, str(value)):
			try:
				return self.enum_class(candidate)
			except (ValueError, TypeError):
				pass
		if isinstance(value, str):
			if value in self.enum_class.__members__:
				return self.enum_class[value]
			try:
				return self.enum_class(int(value))
			except ValueError:
				pass
		raise self._invalid(value, self.enum_class.__name__)

	def to_db(self, value: Any) -> Any:
		"""Store the enum member's underlying `.value`."""
		return None if value is None else self.to_python(value).value


_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class SlugField(TextField):
	"""A `TextField` validating URL-safe slugs (lowercase, hyphenated):

	class Article(Model):
	    slug = SlugField(max_length=200, unique=True, index=True)
	"""

	__slots__ = ()

	def __init__(self, *, max_length: int = 255, **kwargs: Any):
		"""Create a slug field defaulting to a 255-character `max_length`."""
		super().__init__(max_length=max_length, **kwargs)

	def validate(self, value: Any) -> None:
		"""Validate as text and require a lowercase, hyphen-separated slug."""
		super().validate(value)
		if value is not None and not _SLUG_RE.fullmatch(value):
			raise FieldValidationError(f"Field '{self.column_name}' must be a valid slug (lowercase alphanumeric + hyphens), got {value!r}")


_EMAIL_RE = re.compile(
	r"^[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@"
	r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
	r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$"
)


class EmailField(TextField):
	"""A `TextField` that validates email address format:

	class User(Model):
	    email = EmailField(unique=True, index=True)
	"""

	__slots__ = ()

	def __init__(self, *, max_length: int = 254, **kwargs: Any):
		"""Create an email field defaulting to a 254-character `max_length`."""
		super().__init__(max_length=max_length, **kwargs)

	def validate(self, value: Any) -> None:
		"""Validate as text and require a well-formed email address."""
		super().validate(value)
		if value is not None and not _EMAIL_RE.fullmatch(value):
			raise FieldValidationError(f"Field '{self.column_name}' must be a valid email address, got {value!r}")


class IPAddressField(_ConvertingField):
	"""Stored as TEXT, exposed as `IPv4Address` / `IPv6Address`:

	class AccessLog(Model):
	    client_ip = IPAddressField()

	The column is plain TEXT holding the address's standard text form (`str(address)`),
	so any SQLite tool can read and write the file.  Queries built by the ORM order and
	compare it numerically: `order_by()`, `latest()`/`earliest()`/`first()`/`last()`,
	`gt`/`gte`/`lt`/`lte`/`range`/`between` lookups (also through relations and against
	`F()`), `Min`/`Max` and `aggregate("MIN"/"MAX")`, and cursor pagination apply
	`COLLATE obele_ip`, which sorts IPv4 addresses before IPv6 ones, each by numeric value
	(a scoped IPv6 address after the unscoped one, by scope), and any other text after
	every address.  A foreign key to an `IPAddressField` primary key orders the same way.
	Every obele connection registers the collation; raw SQL must ask for it explicitly
	(`... ORDER BY client_ip COLLATE obele_ip`), since a bare `ORDER BY client_ip` sorts
	the text (`"10.0.0.10"` before `"9.0.0.1"`).

	Equality (`exact`, `in`, `not_in`), DISTINCT, GROUP BY and UNIQUE compare the text:
	another spelling of the same address (`"2001:DB8::1"` written by another tool) is a
	different value.

	Sorting calls a Python function for every comparison, which makes `order_by()` on
	this field several times slower than a plain text sort over many rows.  An index on
	the column with the same collation lets SQLite read rows in order and answer range
	filters from the index instead (`index=True` creates a plain index, which serves only
	equality); create it once, e.g. in a migration:

	    CREATE INDEX idx_access_log_client_ip_ord ON access_log (client_ip COLLATE obele_ip)

	Such an index makes the file depend on obele: tools without the collation can no
	longer write to the table or run `PRAGMA integrity_check`.
	"""

	sql_type = "TEXT"
	python_type = object
	order_collation = IP_COLLATION

	__slots__ = ()

	def to_python(self, value: Any) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
		"""Parse `value` into an `ipaddress.IPv4Address` or `ipaddress.IPv6Address`."""
		if isinstance(value, (ipaddress.IPv4Interface, ipaddress.IPv6Interface)):
			# An interface subclasses the address types but serializes as "address/prefix",
			# which could be stored and then never read back.
			raise self._invalid(value, "IP address")
		if isinstance(value, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
			return value
		try:
			return ipaddress.ip_address(str(value))
		except ValueError as exc:
			raise self._invalid(value, "IP address") from exc

	def to_db(self, value: Any) -> str | None:
		"""Serialize the IP address to its string form for storage."""
		return None if value is None else str(self.to_python(value))
