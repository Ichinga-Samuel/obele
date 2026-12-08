"""Single-table key-value storage built on `obele.orm.database`.

`KVStore` is a `MutableMapping` with sorted
iteration, slicing, range/prefix/pattern queries, multi-key lookups, batch
writes, TTL expiration, atomic operations, memoization, and pluggable
serialization.  Every method has an `a`-prefixed async twin that runs the
sync implementation on a worker thread:

    from obele import Database, KVStore

    Database.configure("myapp.sqlite3")
    store = KVStore("settings")

    store["theme"] = "dark"
    store.set("temp", "value", ttl=300)      # expires in 5 minutes
    store["a":"z"]                           # dict of keys in [a, z)
    store.get_many("theme", "lang")
    await store.aset("feature", True)
"""

from __future__ import annotations

import contextlib
import functools
import inspect
import json
import math
import pickle
import sqlite3
import time
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from ..orm.database import Database, athread, awrite
from ..orm.exceptions import DatabaseError
from ..orm.sql import validate_identifier

_Dumps = Callable[[Any], bytes]
_Loads = Callable[[bytes], Any]

SerializerMode = Literal["auto", "json", "pickle"]
MultiGetReturn = Literal["dict", "tuple"]

_MISSING = object()

_SORTABLE_KEY_TYPES: dict[type[Any], str] = {int: "int", float: "float", str: "str", bytes: "bytes"}
_SORTABLE_KEY_FORMATS: dict[str, type[Any]] = {v: k for k, v in _SORTABLE_KEY_TYPES.items()}
_SORTABLE_COLUMNS: dict[str, str] = {"int": "key_int", "float": "key_real", "str": "key_text", "bytes": "key_blob"}
# Scalars JSON always round-trips losslessly (floats are checked for NaN separately).
_JSON_EXACT_TYPES = frozenset({str, int, bool, type(None)})

_KEY_COLUMNS = "key_format, key_payload, key_int, key_real, key_text, key_blob"
_VALUE_COLUMNS = "value_format, value_payload"
_NOT_EXPIRED = "(expires_at IS NULL OR expires_at > ?)"
_SQLITE_BATCH_SIZE = 900


def _ensure_hashable(key: Any) -> None:
	"""Raise `TypeError` unless `key` is hashable (checked by hashing, so `(1, [2])` is rejected)."""
	try:
		hash(key)
	except TypeError as exc:
		raise TypeError(f"keys must be hashable, got {type(key).__name__}") from exc


def _same_json(original: Any, decoded: Any) -> bool:
	"""Whether `decoded` (a JSON round trip of `original`) has the same types and values at every level."""
	if type(original) is not type(decoded):
		return False
	if isinstance(original, list):
		return len(original) == len(decoded) and all(_same_json(a, b) for a, b in zip(original, decoded, strict=True))
	if isinstance(original, dict):
		# JSON object keys decode as plain `str`, so a `str` subclass key (a `str`-based Enum) would change type.
		return (
			all(type(k) is str for k in original)
			and original.keys() == decoded.keys()
			and all(_same_json(original[k], decoded[k]) for k in original)
		)
	return original == decoded


def _json_safe_encode(value: Any) -> bytes:
	"""Encode `value` as compact JSON, raising `TypeError` unless the round trip is lossless at every level."""
	try:
		text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
		payload = text.encode("utf-8")  # a lone surrogate fails here (UnicodeEncodeError is a ValueError)
	except (TypeError, ValueError) as exc:
		raise TypeError("JSON serialization failed for the provided value") from exc
	value_type = type(value)
	if value_type not in _JSON_EXACT_TYPES and not (value_type is float and value == value):
		if not _same_json(value, json.loads(text)):
			raise TypeError("JSON serialization would not preserve the original value types")
	return payload


def _prefix_upper(prefix: str) -> str | None:
	"""Smallest string greater than every string starting with `prefix`.

	Returns `None` when the prefix is unbounded (empty or all U+10FFFF).
	"""
	for i in range(len(prefix) - 1, -1, -1):
		code = ord(prefix[i])
		if code < 0x10FFFF:
			code += 1
			if 0xD800 <= code <= 0xDFFF:  # skip the surrogate range
				code = 0xE000
			return prefix[:i] + chr(code)
	return None


@dataclass(frozen=True, slots=True)
class _EncodedKey:
	"""A key encoded for storage: lookup blob, format tag, payload, and sortable columns."""

	lookup_key: bytes
	key_format: str
	key_payload: bytes
	key_int: int | None = None
	key_real: float | None = None
	key_text: str | None = None
	key_blob: bytes | None = None


@dataclass(frozen=True, slots=True)
class _EncodedValue:
	"""A value encoded for storage: its format tag and serialized payload."""

	value_format: str
	value_payload: bytes


@functools.lru_cache(maxsize=64)
def _upsert_sql(table: str) -> str:
	"""Return the cached insert-or-replace SQL statement for `table`."""
	return f"""
        INSERT INTO {table} (
            lookup_key, namespace, key_format, key_payload,
            key_int, key_real, key_text, key_blob,
            value_format, value_payload, expires_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(lookup_key) DO UPDATE SET
            namespace      = excluded.namespace,
            key_format     = excluded.key_format,
            key_payload    = excluded.key_payload,
            key_int        = excluded.key_int,
            key_real       = excluded.key_real,
            key_text       = excluded.key_text,
            key_blob       = excluded.key_blob,
            value_format   = excluded.value_format,
            value_payload  = excluded.value_payload,
            expires_at     = excluded.expires_at
    """


class KVStore(MutableMapping[Any, Any]):
	"""A fast, single-table key-value store with a dict-like interface.

	Args:
	    table_name: SQLite table name (must be a valid identifier).
	    key_type: Optional type constraining keys - `int`, `float`,
	        `str`, or `bytes`.
	    enforce_key_type: When `True` (default), all keys must share one
	        sortable type, enabling ordered iteration and range queries.
	        Without `key_type`, the first write fixes the type.  If that write
	        ran inside a transaction that has since ended and the namespace holds
	        no rows (the write was rolled back, or its keys were deleted since),
	        the next write fixes it afresh.
	    serializer: `"auto"` (JSON first, pickle fallback - default),
	        `"json"`, `"pickle"`, or a `(dumps, loads)` callable pair.
	    namespace: Optional prefix isolating multiple logical stores in
	        one table.

	Security:
	    The default `"auto"` serializer falls back to `pickle` for values
	    JSON cannot represent, and reading such a value unpickles it -
	    which executes code.  Keys that are not `int`/`float`/`str`/`bytes`
	    are pickled too when `enforce_key_type=False`.  Only point a store at
	    a database file you fully control; pass `serializer="json"` to
	    guarantee that nothing is ever unpickled: such a store refuses to
	    write or read pickled values **and** pickled keys.

	Key identity:
	    In a typed store, keys compare like Python values (`-0.0` is stored as
	    `0.0`).  In a flexible store (`enforce_key_type=False`) identity is the
	    encoded form, so `1`, `1.0`, and `True` are three different keys, and
	    iteration order is the byte order of the encoded keys.  `int` keys must
	    fit in a signed 64-bit integer and `str` keys must be valid Unicode text.
	"""

	def __init__(
		self,
		table_name: str = "kv_store",
		*,
		key_type: type[Any] | None = None,
		enforce_key_type: bool = True,
		serializer: SerializerMode | tuple[_Dumps, _Loads] = "auto",
		namespace: str | None = None,
	) -> None:
		"""Initialize the store and create its backing table, resolving the key type and serializer."""
		self._table = validate_identifier(table_name, kind="table_name")
		self._enforce = enforce_key_type
		self._declared_key_type = key_type
		self._resolved_key_type: type[Any] | None = key_type
		self._resolved_key_format: str | None = _SORTABLE_KEY_TYPES.get(key_type) if key_type else None
		self._key_type_fixed_in: Any = None  # the transaction state a write fixed the key type in (see F49)
		self._namespace = "" if namespace is None else str(namespace)
		if "\0" in self._namespace:
			raise ValueError("namespace must not contain NUL characters")  # NUL separates it from the key

		if enforce_key_type and key_type is not None and key_type not in _SORTABLE_KEY_TYPES:
			raise TypeError(f"enforce_key_type only supports int, float, str, or bytes keys, got {key_type.__name__}")

		if isinstance(serializer, tuple):
			if len(serializer) != 2 or not all(callable(fn) for fn in serializer):
				raise TypeError("custom serializer must be a (dumps, loads) pair of callables")
			self._custom_dumps, self._custom_loads = serializer
			self._serializer_mode: str = "custom"
		else:
			if serializer not in ("auto", "json", "pickle"):
				raise ValueError(f"serializer must be 'auto', 'json', 'pickle', or a (dumps, loads) tuple, got {serializer!r}")
			self._custom_dumps = None
			self._custom_loads = None
			self._serializer_mode = serializer

		self._ensure_table()
		self._load_existing_key_type()

	@property
	def table_name(self) -> str:
		"""The SQLite table backing this store."""
		return self._table

	@property
	def key_type(self) -> type[Any] | None:
		"""Resolved key type (`None` until first use)."""
		return self._resolved_key_type

	@property
	def namespace(self) -> str:
		"""Logical namespace isolating this store's keys within the table."""
		return self._namespace

	def __repr__(self) -> str:
		"""Return a debug string showing the table, namespace, key type, and enforcement flag."""
		key_name = self._resolved_key_type.__name__ if self._resolved_key_type else "unset"
		return f"<{type(self).__name__} table={self._table!r} namespace={self._namespace!r} key_type={key_name} enforce={self._enforce}>"

	def _ensure_table(self) -> None:
		"""Create the backing table and partial indexes when missing."""
		with Database.transaction():
			Database.execute(
				f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    lookup_key   BLOB PRIMARY KEY,
                    namespace    TEXT NOT NULL DEFAULT '',
                    key_format   TEXT NOT NULL,
                    key_payload  BLOB NOT NULL,
                    key_int      INTEGER,
                    key_real     REAL,
                    key_text     TEXT,
                    key_blob     BLOB,
                    value_format TEXT NOT NULL,
                    value_payload BLOB NOT NULL,
                    expires_at   REAL
                ) WITHOUT ROWID
                """
			)
			Database.execute(f"CREATE INDEX IF NOT EXISTS idx_{self._table}_namespace ON {self._table} (namespace)")
			for col in _SORTABLE_COLUMNS.values():
				Database.execute(
					f"CREATE INDEX IF NOT EXISTS idx_{self._table}_namespace_{col} "
					f"ON {self._table} (namespace, {col}) WHERE {col} IS NOT NULL"
				)

	def _stored_key_format(self) -> str | None:
		"""Return the validated key format of the stored rows, or `None` when the namespace has none."""
		formats = [
			row["key_format"]
			for row in Database.fetchall(f"SELECT DISTINCT key_format FROM {self._table} WHERE namespace = ? LIMIT 2", [self._namespace])
		]
		if not formats:
			return None
		if len(formats) > 1:
			raise ValueError(f"{self._table!r} contains mixed key types; set enforce_key_type=False to use it")
		existing_type = _SORTABLE_KEY_FORMATS.get(formats[0])
		if existing_type is None:
			raise ValueError(f"{self._table!r} contains non-sortable keys; set enforce_key_type=False to use it")
		if self._declared_key_type is not None and existing_type is not self._declared_key_type:
			raise ValueError(f"{self._table!r} already stores {existing_type.__name__} keys, not {self._declared_key_type.__name__}")
		return formats[0]

	def _load_existing_key_type(self) -> None:
		"""Detect and validate the key type of existing rows."""
		if not self._enforce:
			return
		key_format = self._stored_key_format()
		if key_format is None:
			return
		self._resolved_key_type = _SORTABLE_KEY_FORMATS[key_format]
		self._resolved_key_format = key_format
		# Backed by stored rows now - unless an open transaction wrote them and rolls back (see F49).
		self._key_type_fixed_in = Database._txn.get()

	def _read_key_format(self) -> str | None:
		"""The key format a read should order by: the store's own, else the stored rows'.

		Rows seen inside a transaction may still be rolled back, so a type read there is
		used for this read only; outside a transaction it becomes the store's key type.
		"""
		if self._resolved_key_format is not None or not self._enforce:
			return self._resolved_key_format
		if Database._txn.get() is not None:
			return self._stored_key_format()
		self._load_existing_key_type()
		return self._resolved_key_format

	def create_table(self) -> None:
		"""Explicitly (re-)create the backing table."""
		self._ensure_table()

	async def acreate_table(self) -> None:
		"""Async version of `create_table`."""
		await awrite(self._ensure_table)

	def drop_table(self, if_exists: bool = True) -> None:
		"""Drop the backing table."""
		maybe = "IF EXISTS " if if_exists else ""
		Database.execute(f"DROP TABLE {maybe}{self._table}")

	async def adrop_table(self, if_exists: bool = True) -> None:
		"""Async version of `drop_table`."""
		await awrite(self.drop_table, if_exists)

	# ----------------------------------------------------------------- encoding

	def _encode_key(self, key: Any, *, write: bool = False) -> _EncodedKey:
		"""Encode `key` into an `_EncodedKey`, prefixing the lookup blob with the namespace when set.

		Only writes (`write=True`) fix an undeclared key type; reads and deletes never do.
		"""
		_ensure_hashable(key)
		encoded = self._encode_sortable_key(key, write) if self._enforce else self._encode_flexible_key(key)
		if not self._namespace:
			return encoded
		prefixed = b"ns:" + self._namespace.encode("utf-8") + b"\0" + encoded.lookup_key
		return replace(encoded, lookup_key=prefixed)

	def _encode_sortable_key(self, key: Any, write: bool) -> _EncodedKey:
		"""Encode `key` under type enforcement, validating it against (or, on a write, fixing) the store's key type."""
		key_type = type(key)
		key_format = _SORTABLE_KEY_TYPES.get(key_type)
		if key_format is None:
			raise TypeError(f"enforce_key_type only supports int, float, str, or bytes keys, got {key_type.__name__}")
		if write and self._resolved_key_type is None:
			# Another store object or process may have written keys since this one found the namespace empty.
			self._load_existing_key_type()
		if self._resolved_key_type is not None and key_type is not self._resolved_key_type:
			if not self._inferred_key_type_was_rolled_back():
				raise TypeError(f"expected {self._resolved_key_type.__name__} keys, got {key_type.__name__}")
			self._resolved_key_type = self._resolved_key_format = None
		encoded = self._build_sortable_key(key, key_type)  # validate before fixing the type
		if write and self._resolved_key_type is None:
			self._resolved_key_type = key_type
			self._resolved_key_format = key_format
			self._key_type_fixed_in = Database._txn.get()  # the transaction the fixing write runs in, if any
		return encoded

	def _inferred_key_type_was_rolled_back(self) -> bool:
		"""Whether the key type was inferred by a write whose transaction has ended and left no row.

		Only then may another key type fix it afresh.  A declared type, a type read from
		stored rows, a type fixed outside a transaction, or inside one that is still open
		(in this thread or another), never changes.
		"""
		state = self._key_type_fixed_in
		if self._declared_key_type is not None or state is None:
			return False
		try:
			busy = state.conn.in_transaction
		except sqlite3.ProgrammingError:  # closed with its binding: that transaction has ended
			busy = False
		if busy:
			# The pool may already have handed the connection to a later transaction.  Only when this
			# thread runs that later transaction is the fixing one known to have ended.
			current = Database._txn.get()
			if current is None or current is state or current.conn is not state.conn:
				return False
		return self._namespace_is_empty()

	def _namespace_is_empty(self) -> bool:
		"""Whether this namespace has no rows at all (expired rows count as stored)."""
		return Database.fetch_value(f"SELECT 1 FROM {self._table} WHERE namespace = ? LIMIT 1", [self._namespace]) is None

	def _encode_flexible_key(self, key: Any) -> _EncodedKey:
		"""Encode `key` without enforcement, using sortable columns when possible and pickle otherwise."""
		if type(key) in _SORTABLE_KEY_TYPES:
			return self._build_sortable_key(key, type(key))
		if self._serializer_mode == "json":
			raise TypeError(f"a JSON-only store accepts only int, float, str, or bytes keys (got {type(key).__name__})")
		try:
			payload = pickle.dumps(key, protocol=pickle.HIGHEST_PROTOCOL)
		except Exception as exc:  # PicklingError, and e.g. AttributeError for local classes
			raise TypeError("key is not picklable") from exc
		return _EncodedKey(lookup_key=b"pickle:" + payload, key_format="pickle", key_payload=payload)

	@staticmethod
	def _build_sortable_key(key: Any, key_type: type) -> _EncodedKey:
		"""Build an `_EncodedKey` for a sortable `key`, filling the column matching `key_type`."""
		if key_type is int:
			if not -(2**63) <= key < 2**63:
				raise ValueError("int keys must fit in a signed 64-bit integer")
			payload = str(key).encode("ascii")
			return _EncodedKey(b"int:" + payload, "int", payload, key_int=key)
		if key_type is float:
			if not math.isfinite(key):
				raise ValueError("float keys must be finite")
			key += 0.0  # -0.0 == 0.0 as a Python key, so store them as one key
			payload = repr(key).encode("ascii")
			return _EncodedKey(b"float:" + payload, "float", payload, key_real=key)
		if key_type is str:
			try:
				payload = key.encode("utf-8")
			except UnicodeEncodeError as exc:
				raise ValueError("str keys must be valid Unicode text (no lone surrogates)") from exc
			return _EncodedKey(b"str:" + payload, "str", payload, key_text=key)
		payload = bytes(key)
		return _EncodedKey(b"bytes:" + payload, "bytes", payload, key_blob=payload)

	def _encode_value(self, value: Any, serializer: SerializerMode | None = None) -> _EncodedValue:
		"""Serialize `value` with the chosen serializer, falling back from JSON to pickle in `auto` mode."""
		mode = self._serializer_mode if serializer is None else serializer
		if mode not in ("auto", "json", "pickle", "custom"):
			raise ValueError(f"unsupported serializer {mode!r}")
		if self._serializer_mode == "json" and mode != "json":
			raise ValueError("JSON-only store does not allow serializer overrides")
		if mode == "custom":
			if self._custom_dumps is None:
				raise ValueError("custom serialization requires a configured (dumps, loads) pair")
			payload = self._custom_dumps(value)
			if not isinstance(payload, (bytes, bytearray, memoryview)):
				raise TypeError("custom serializer dumps() must return bytes-like data")
			return _EncodedValue("custom", bytes(payload))
		if mode in ("auto", "json"):
			try:
				return _EncodedValue("json", _json_safe_encode(value))
			except TypeError:
				if mode == "json":
					raise
		try:
			payload = pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
		except Exception as exc:  # PicklingError, and e.g. AttributeError for local classes, as for keys
			raise TypeError(f"value of type {type(value).__name__} is not picklable") from exc
		return _EncodedValue("pickle", payload)

	@contextlib.contextmanager
	def _key_type_kept_on_failure(self) -> Iterator[None]:
		"""Restore the key type fixed by a write whose encoding or statement then fails.

		Encoding a key for a write fixes an undeclared key type (`_encode_sortable_key`);
		a rejected value or a failed statement must leave the store as it was.
		"""
		saved = (self._resolved_key_type, self._resolved_key_format, self._key_type_fixed_in)
		try:
			yield
		except BaseException:
			self._resolved_key_type, self._resolved_key_format, self._key_type_fixed_in = saved
			raise

	def _row_params(self, key: Any, value: Any, serializer: SerializerMode | None, expires_at: float | None) -> list[Any]:
		"""Encode one pair into the parameter list of `_upsert_sql` (call inside `_key_type_kept_on_failure`)."""
		ek = self._encode_key(key, write=True)
		ev = self._encode_value(value, serializer)
		return [
			ek.lookup_key,
			self._namespace,
			ek.key_format,
			ek.key_payload,
			ek.key_int,
			ek.key_real,
			ek.key_text,
			ek.key_blob,
			ev.value_format,
			ev.value_payload,
			expires_at,
		]

	def _decode_value(self, value_format: str, payload: bytes) -> Any:
		"""Deserialize `payload` according to `value_format` (`json`, `pickle`, or `custom`)."""
		if self._serializer_mode == "json" and value_format != "json":
			raise ValueError(f"JSON-only store refuses {value_format!r} data")
		if value_format == "json":
			return json.loads(payload.decode("utf-8"))
		if value_format == "pickle":
			return pickle.loads(payload)
		if value_format == "custom":
			if self._custom_loads is None:
				raise ValueError("custom data requires a configured (dumps, loads) pair")
			return self._custom_loads(payload)
		raise ValueError(f"unsupported value format {value_format!r}")

	def _decode_key(self, row: sqlite3.Row | Mapping[str, Any]) -> Any:
		"""Reconstruct the original key from a database `row` using its stored key format."""
		fmt = row["key_format"]
		if fmt == "str":
			return row["key_text"]
		if fmt == "int":
			return int(row["key_int"])
		if fmt == "float":
			return float(row["key_real"])
		if fmt == "bytes":
			return bytes(row["key_blob"])
		if fmt == "pickle":
			if self._enforce or self._serializer_mode == "json":
				raise ValueError("this store refuses pickled key data (typed keys or serializer='json')")
			return pickle.loads(row["key_payload"])
		raise ValueError(f"unsupported key format {fmt!r}")

	def _decode_pair(self, row: sqlite3.Row | Mapping[str, Any]) -> tuple[Any, Any]:
		"""Decode a database `row` into a `(key, value)` tuple."""
		return self._decode_key(row), self._decode_value(row["value_format"], row["value_payload"])

	@staticmethod
	def _format_pairs(pairs: Sequence[tuple[Any, Any]], return_type: MultiGetReturn) -> Any:
		"""Return `pairs` as a `dict` or a `tuple` according to `return_type`."""
		if return_type == "dict":
			return dict(pairs)
		if return_type == "tuple":
			return tuple(pairs)
		raise ValueError("return_type must be 'dict' or 'tuple'")

	@staticmethod
	def _now() -> float:
		"""Return the current time in seconds since the epoch."""
		return time.time()

	def _expires_at(self, ttl: float | int | None) -> float | None:
		"""Convert a TTL duration into an absolute, finite timestamp."""
		if ttl is None:
			return None
		try:
			finite = not isinstance(ttl, bool) and isinstance(ttl, (int, float)) and math.isfinite(ttl)
		except OverflowError:  # an `int` too large for a float
			finite = False
		if not finite:
			raise ValueError("ttl must be a finite number of seconds")
		return self._now() + ttl

	@staticmethod
	def _validate_limit(limit: int | None) -> str:
		"""Validate an optional row limit and render its `LIMIT` clause."""
		if limit is None:
			return ""
		if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
			raise ValueError("limit must be a non-negative integer")
		return f" LIMIT {int(limit)}"  # int() so an int subclass cannot format itself into the SQL

	# ------------------------------------------------------------------ reading

	def _delete_by_lookup(self, lookup_key: bytes) -> int:
		"""Delete the row identified by `lookup_key` in this namespace, returning the count removed."""
		cursor = Database.execute(f"DELETE FROM {self._table} WHERE lookup_key = ? AND namespace = ?", [lookup_key, self._namespace])
		return cursor.rowcount

	def _live_row(self, key: Any) -> sqlite3.Row | None:
		"""Fetch the value columns for `key`, lazily deleting the row when expired.

		The cleanup is best-effort: a read never fails because a concurrent
		writer holds the database lock.
		"""
		encoded = self._encode_key(key)
		row = Database.fetchone(
			f"SELECT {_VALUE_COLUMNS}, expires_at FROM {self._table} WHERE lookup_key = ? AND namespace = ?",
			[encoded.lookup_key, self._namespace],
		)
		if row is None:
			return None
		expires_at = row["expires_at"]
		now = self._now()
		if expires_at is not None and expires_at <= now:
			self._discard_expired(encoded.lookup_key, now)
			return None
		return row

	def _discard_expired(self, lookup_key: bytes, now: float) -> None:
		"""Best-effort removal of an expired row, for reads: it never waits for another writer.

		Outside a transaction the row is removed only when the write can start at once.  While
		another thread, task, or process is writing, the row is left for a later read or
		`purge_expired()`: a read must not stall behind a write transaction (or deadlock with
		one that waits for the reader).
		"""
		# Re-check expiry in the DELETE: another writer may have replaced the value since the SELECT.
		sql = f"DELETE FROM {self._table} WHERE lookup_key = ? AND namespace = ? AND expires_at IS NOT NULL AND expires_at <= ?"
		params = [lookup_key, self._namespace, now]
		if Database._txn.get() is not None:  # runs on this transaction's own connection
			with contextlib.suppress(DatabaseError):
				Database.execute(sql, params)
			return
		if not Database._write_lock.acquire(blocking=False):
			return  # a writer in this process holds the write lock
		try:
			gate = Database._gate()
			try:
				with gate.lock:  # `close_all()` must not close the connection under these statements
					conn = gate.conn if not gate.closed else gate.reopen()
					busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
					conn.execute("PRAGMA busy_timeout=0")  # an async transaction or another process may hold SQLite's lock
					started = time.monotonic()
					try:
						conn.execute(sql, params)
					finally:
						conn.execute(f"PRAGMA busy_timeout={int(busy_timeout)}")
					Database._log_query(sql, params, started)
			finally:
				if gate.retired:
					gate.settle()
		except (sqlite3.Error, DatabaseError):
			pass
		finally:
			Database._write_lock.release()

	def _select_rows(self, columns: str, *, limit: int | None = None, reverse: bool = False) -> list[sqlite3.Row]:
		"""Fetch `columns` of unexpired rows ordered by key, optionally limited and/or reversed."""
		limit_sql = self._validate_limit(limit)
		key_format = self._resolved_key_format
		if self._enforce and key_format is None:
			# Rows another store object or process wrote since this one found the namespace empty: their
			# type gives the sort column (as in `range`); the encoded lookup key would order 10 before 9.
			# Mixed or pickled keys (a flexible store wrote them) keep the lookup-key order, as before.
			with contextlib.suppress(ValueError):
				key_format = self._read_key_format()
		if self._enforce and key_format is not None:
			order_column = _SORTABLE_COLUMNS[key_format]
			# `IS NOT NULL` lets SQLite use the partial (namespace, column) index for the ORDER BY.
			where = f"namespace = ? AND key_format = ? AND {order_column} IS NOT NULL AND {_NOT_EXPIRED}"
			params: list[Any] = [self._namespace, key_format, self._now()]
		else:
			order_column = "lookup_key"
			where = f"namespace = ? AND {_NOT_EXPIRED}"
			params = [self._namespace, self._now()]
		direction = "DESC" if reverse else "ASC"
		return Database.fetchall(
			f"SELECT {columns} FROM {self._table} WHERE {where} ORDER BY {order_column} {direction}{limit_sql}", params
		)

	def __getitem__(self, key: Any) -> Any:
		"""Return the value for `key`, or a range dict when `key` is a slice; raises `KeyError` if missing."""
		if isinstance(key, slice):
			return self.range(key.start, key.stop, step=key.step)
		row = self._live_row(key)
		if row is None:
			raise KeyError(key)
		return self._decode_value(row["value_format"], row["value_payload"])

	def __setitem__(self, key: Any, value: Any) -> None:
		"""Store `value` under `key`."""
		self.set(key, value)

	def __delitem__(self, key: Any) -> None:
		"""Delete `key`, raising `KeyError` if it is absent."""
		self.delete(key)

	def __contains__(self, key: object) -> bool:
		"""Return whether `key` is present and unexpired; slices and unencodable keys yield `False`."""
		if isinstance(key, slice):
			return False
		try:
			return self._live_row(key) is not None
		except (TypeError, ValueError, pickle.PickleError):
			return False

	def __len__(self) -> int:
		"""Return the number of unexpired entries in this namespace."""
		count = Database.fetch_value(
			f"SELECT COUNT(*) FROM {self._table} WHERE namespace = ? AND {_NOT_EXPIRED}", [self._namespace, self._now()]
		)
		return int(count or 0)

	def __bool__(self) -> bool:
		"""Return `True` when at least one unexpired entry exists."""
		row = Database.fetchone(
			f"SELECT 1 FROM {self._table} WHERE namespace = ? AND {_NOT_EXPIRED} LIMIT 1", [self._namespace, self._now()]
		)
		return row is not None

	def __iter__(self) -> Iterator[Any]:
		"""Iterate over keys in sorted order (a snapshot taken when iteration starts)."""
		return iter(self.keys())

	async def __aiter__(self) -> AsyncIterator[Any]:
		"""Asynchronously iterate over keys in sorted order."""
		for key in await self.akeys():
			yield key

	def get(self, key: Any, default: Any = None) -> Any:
		"""Return the value for `key`, or `default` when missing/expired."""
		try:
			return self[key]
		except KeyError:
			return default

	def keys(self) -> Any:
		"""All keys in sort order (values are not loaded)."""
		return [self._decode_key(row) for row in self._select_rows(_KEY_COLUMNS)]

	def values(self) -> Any:
		"""All values, ordered by key."""
		return [self._decode_value(row["value_format"], row["value_payload"]) for row in self._select_rows(_VALUE_COLUMNS)]

	def items(self) -> Any:
		"""All `(key, value)` pairs, ordered by key."""
		return [self._decode_pair(row) for row in self._select_rows(f"{_KEY_COLUMNS}, {_VALUE_COLUMNS}")]

	# ------------------------------------------------------------------ writing

	def set(self, key: Any, value: Any, *, serializer: SerializerMode | None = None, ttl: float | int | None = None) -> None:
		"""Insert or replace one pair; `ttl` is seconds until expiry."""
		with self._key_type_kept_on_failure():
			Database.execute(_upsert_sql(self._table), self._row_params(key, value, serializer, self._expires_at(ttl)))

	def delete(self, key: Any) -> None:
		"""Delete one key.  Raises `KeyError` if it is absent or already expired (an expired row is still removed)."""
		now = self._now()
		with Database.transaction():
			removed = Database.execute(
				f"DELETE FROM {self._table} WHERE lookup_key = ? AND namespace = ? RETURNING expires_at",
				[self._encode_key(key).lookup_key, self._namespace],
			).fetchall()
		if not any(row[0] is None or row[0] > now for row in removed):
			raise KeyError(key)

	def pop(self, key: Any, *args: Any) -> Any:
		"""Remove and return the value for `key` (optional default)."""
		if len(args) > 1:
			raise TypeError(f"pop expected at most 2 arguments, got {len(args) + 1}")
		with Database.transaction():
			row = self._live_row(key)
			if row is None:
				if args:
					return args[0]
				raise KeyError(key)
			# Delete the row just read; `delete()` would judge expiry again with a later clock reading.
			self._delete_by_lookup(self._encode_key(key).lookup_key)
			return self._decode_value(row["value_format"], row["value_payload"])

	def popitem(self, last: bool = True) -> tuple[Any, Any]:
		"""Remove and return the last (or first) `(key, value)` pair."""
		with Database.transaction():
			rows = self._select_rows(f"lookup_key, {_KEY_COLUMNS}, {_VALUE_COLUMNS}", limit=1, reverse=last)
			if not rows:
				raise KeyError("store is empty")
			self._delete_by_lookup(bytes(rows[0]["lookup_key"]))  # the row just read, whatever the clock says now
			return self._decode_pair(rows[0])

	def setdefault(self, key: Any, default: Any = None) -> Any:
		"""Return the value for `key`, inserting `default` first if missing."""
		with Database.transaction():
			try:
				return self[key]
			except KeyError:
				self.set(key, default)
				return default

	def update(self, other: Any = (), /, **kwargs: Any) -> None:
		"""Bulk upsert from a mapping, iterable of pairs, and/or kwargs."""
		pairs = [(key, other[key]) for key in other.keys()] if hasattr(other, "keys") else list(other)
		pairs.extend(kwargs.items())
		if pairs:
			self.set_many(pairs)

	def clear(self) -> None:
		"""Remove **all** pairs in this store's namespace."""
		Database.execute(f"DELETE FROM {self._table} WHERE namespace = ?", [self._namespace])

	def ttl(self, key: Any) -> float | None:
		"""Seconds until expiration, or `None` for persistent keys."""
		row = self._live_row(key)
		if row is None:
			raise KeyError(key)
		expires_at = row["expires_at"]
		return None if expires_at is None else expires_at - self._now()

	def _set_expiry(self, key: Any, expires_at: float | None) -> bool:
		"""Set `expires_at` on an existing, unexpired key; return whether it applied."""
		cursor = Database.execute(
			f"UPDATE {self._table} SET expires_at = ? WHERE lookup_key = ? AND namespace = ? AND {_NOT_EXPIRED}",
			[expires_at, self._encode_key(key).lookup_key, self._namespace, self._now()],
		)
		return cursor.rowcount > 0

	def expire(self, key: Any, ttl: float | int) -> bool:
		"""Set a new TTL on an existing key.  Returns `True` if applied."""
		return self._set_expiry(key, self._expires_at(ttl))

	def persist(self, key: Any) -> bool:
		"""Remove the TTL from an existing key.  Returns `True` if applied."""
		return self._set_expiry(key, None)

	def purge_expired(self) -> int:
		"""Delete all expired entries.  Returns the number removed."""
		cursor = Database.execute(
			f"DELETE FROM {self._table} WHERE namespace = ? AND expires_at IS NOT NULL AND expires_at <= ?", [self._namespace, self._now()]
		)
		return cursor.rowcount

	def increment(self, key: Any, delta: int | float = 1) -> int | float:
		"""Atomically add `delta` (default 1) to a numeric value.

		Missing keys start from zero.  An existing TTL is kept.  Returns the new value.
		"""
		with Database.transaction():
			row = self._live_row(key)
			current = 0 if row is None else self._decode_value(row["value_format"], row["value_payload"])
			if not isinstance(current, (int, float)) or isinstance(current, bool):
				raise TypeError(f"Cannot increment non-numeric value: {type(current).__name__}")
			new_value = current + delta
			expires_at = None if row is None else row["expires_at"]
			with self._key_type_kept_on_failure():
				Database.execute(_upsert_sql(self._table), self._row_params(key, new_value, None, expires_at))
			return new_value

	def compare_and_swap(self, key: Any, expected: Any, new_value: Any, *, ttl: float | int | None = None) -> bool:
		"""Set `key` to `new_value` only if its current value equals `expected`."""
		with Database.transaction():
			try:
				current = self[key]
			except KeyError:
				return False
			if current != expected:
				return False
			self.set(key, new_value, ttl=ttl)
			return True

	def set_many(
		self,
		items: Mapping[Any, Any] | Iterable[tuple[Any, Any]],
		*,
		serializer: SerializerMode | None = None,
		ttl: float | int | None = None,
	) -> None:
		"""Insert or replace many pairs in one statement."""
		pairs = items.items() if isinstance(items, Mapping) else items
		expires_at = self._expires_at(ttl)
		with self._key_type_kept_on_failure():
			params_seq = [self._row_params(key, value, serializer, expires_at) for key, value in pairs]
			if params_seq:
				Database.executemany(_upsert_sql(self._table), params_seq)

	def delete_many(self, keys: Iterable[Any]) -> int:
		"""Delete multiple keys.  Returns the number of live (unexpired) keys removed; expired rows are removed too."""
		encoded = [self._encode_key(k).lookup_key for k in keys]
		if not encoded:
			return 0
		now = self._now()
		total = 0
		with Database.transaction():
			for start in range(0, len(encoded), _SQLITE_BATCH_SIZE):
				chunk = encoded[start : start + _SQLITE_BATCH_SIZE]
				removed = Database.execute(
					f"DELETE FROM {self._table} WHERE namespace = ? AND lookup_key IN ({', '.join('?' * len(chunk))}) RETURNING expires_at",
					[self._namespace, *chunk],
				).fetchall()
				total += sum(1 for row in removed if row[0] is None or row[0] > now)
		return total

	def get_many(
		self, *keys: Any, return_type: MultiGetReturn = "dict", default: Any = _MISSING, skip_missing: bool = False
	) -> dict[Any, Any] | tuple[tuple[Any, Any], ...]:
		"""Fetch many keys in one query.

		Missing keys raise `KeyError` unless `default` is given or
		`skip_missing` is true.
		"""
		if not keys:
			return self._format_pairs((), return_type)
		encoded = [(k, self._encode_key(k).lookup_key) for k in keys]
		now = self._now()
		rows: dict[bytes, sqlite3.Row] = {}
		for start in range(0, len(encoded), _SQLITE_BATCH_SIZE):
			chunk = [lookup for _, lookup in encoded[start : start + _SQLITE_BATCH_SIZE]]
			for row in Database.fetchall(
				f"SELECT lookup_key, {_VALUE_COLUMNS} FROM {self._table} "
				f"WHERE namespace = ? AND {_NOT_EXPIRED} AND lookup_key IN ({', '.join('?' * len(chunk))})",
				[self._namespace, now, *chunk],
			):
				rows[bytes(row["lookup_key"])] = row
		pairs: list[tuple[Any, Any]] = []
		for original_key, lookup in encoded:
			row = rows.get(lookup)
			if row is not None:
				pairs.append((original_key, self._decode_value(row["value_format"], row["value_payload"])))
			elif skip_missing:
				continue
			elif default is _MISSING:
				raise KeyError(original_key)
			else:
				pairs.append((original_key, default))
		return self._format_pairs(pairs, return_type)

	# ---------------------------------------------------------- ordered queries

	def range(
		self, start: Any = None, stop: Any = None, *, step: int | None = None, reverse: bool = False, return_type: MultiGetReturn = "dict"
	) -> dict[Any, Any] | tuple[tuple[Any, Any], ...]:
		"""Return items whose keys lie in `[start, stop)`.

		Requires `enforce_key_type=True` with a sortable key type.
		"""
		if step is not None:
			if step == 0:
				raise ValueError("step cannot be zero")
			if step < 0:
				raise ValueError("negative steps are not supported; use reverse=True")
		if not self._enforce:
			raise TypeError("range / slice queries require enforce_key_type=True")
		key_format = self._read_key_format()
		if key_format is None:
			return self._format_pairs((), return_type)
		key_type = _SORTABLE_KEY_FORMATS[key_format]
		column = _SORTABLE_COLUMNS[key_format]
		where = ["namespace = ?", "key_format = ?", _NOT_EXPIRED]
		params: list[Any] = [self._namespace, key_format, self._now()]
		for bound, op in ((start, ">="), (stop, "<")):
			if bound is not None:
				if type(bound) is not key_type:
					raise TypeError(f"range boundaries must be {key_type.__name__} values")
				if key_type is not float:  # infinite float bounds are fine; other bounds must be valid keys
					self._build_sortable_key(bound, key_type)
				where.append(f"{column} {op} ?")
				params.append(bound)

		rows = Database.fetchall(
			f"SELECT {_KEY_COLUMNS}, {_VALUE_COLUMNS} FROM {self._table} WHERE {' AND '.join(where)} "
			f"ORDER BY {column} {'DESC' if reverse else 'ASC'}",
			params,
		)
		if step not in (None, 1):
			rows = rows[::step]
		return self._format_pairs([self._decode_pair(row) for row in rows], return_type)

	def keys_slice(self, start: Any = None, stop: Any = None, *, step: int | None = None, reverse: bool = False) -> tuple:
		"""Keys-only variant of `range`."""
		return tuple(k for k, _ in self.range(start, stop, step=step, reverse=reverse, return_type="tuple"))

	def values_slice(self, start: Any = None, stop: Any = None, *, step: int | None = None, reverse: bool = False) -> tuple:
		"""Values-only variant of `range`."""
		return tuple(v for _, v in self.range(start, stop, step=step, reverse=reverse, return_type="tuple"))

	def _require_str_keys(self, message: str) -> None:
		"""Raise `TypeError(message)` when the store's enforced key type is not `str`."""
		if self._enforce and self._resolved_key_type is not None and self._resolved_key_type is not str:
			raise TypeError(message)

	def _prefix_where(self, prefix: str, *, live: bool = True) -> tuple[str, list[Any]]:
		"""Build the `WHERE` clause and parameters matching string keys under `prefix` (unexpired when `live`)."""
		self._require_str_keys("prefix queries require string keys")
		where = "namespace = ? AND key_format = 'str' AND key_text >= ?"
		params: list[Any] = [self._namespace, prefix]
		upper = _prefix_upper(prefix)
		if upper is not None:
			where += " AND key_text < ?"
			params.append(upper)
		if live:
			where += f" AND {_NOT_EXPIRED}"
			params.append(self._now())
		return where, params

	def prefix(
		self, prefix: str, *, limit: int | None = None, reverse: bool = False, return_type: MultiGetReturn = "dict"
	) -> dict[Any, Any] | tuple[tuple[Any, Any], ...]:
		"""Return all entries whose string key starts with `prefix`:

		store.prefix("user:")  # {"user:1": ..., "user:2": ...}
		"""
		limit_sql = self._validate_limit(limit)
		where, params = self._prefix_where(prefix)
		sql = f"SELECT key_text, {_VALUE_COLUMNS} FROM {self._table} WHERE {where} ORDER BY key_text {'DESC' if reverse else 'ASC'}{limit_sql}"
		pairs = [(row["key_text"], self._decode_value(row["value_format"], row["value_payload"])) for row in Database.fetchall(sql, params)]
		return self._format_pairs(pairs, return_type)

	def prefix_keys(self, prefix: str, *, limit: int | None = None) -> list[str]:
		"""Only the keys matching `prefix` (values not loaded)."""
		limit_sql = self._validate_limit(limit)
		where, params = self._prefix_where(prefix)
		sql = f"SELECT key_text FROM {self._table} WHERE {where} ORDER BY key_text ASC{limit_sql}"
		return [row["key_text"] for row in Database.fetchall(sql, params)]

	def prefix_count(self, prefix: str) -> int:
		"""Count of keys matching `prefix`."""
		where, params = self._prefix_where(prefix)
		return int(Database.fetch_value(f"SELECT COUNT(*) FROM {self._table} WHERE {where}", params) or 0)

	def prefix_delete(self, prefix: str) -> int:
		"""Delete all keys matching `prefix` (expired or not).  Returns the number removed."""
		where, params = self._prefix_where(prefix, live=False)
		return Database.execute(f"DELETE FROM {self._table} WHERE {where}", params).rowcount

	def scan(
		self, pattern: str = "*", *, limit: int | None = None, return_type: MultiGetReturn = "dict"
	) -> dict[Any, Any] | tuple[tuple[Any, Any], ...]:
		"""Return entries whose string key matches a SQL GLOB `pattern`:

		store.scan("user:*")
		store.scan("cache:[0-9]*")

		SQLite's GLOB stops reading a key or the pattern at a NUL character, so a
		key containing NUL is matched only up to it (`prefix()` handles such keys).
		"""
		limit_sql = self._validate_limit(limit)
		self._require_str_keys("scan() requires string keys")
		sql = (
			f"SELECT key_text, {_VALUE_COLUMNS} FROM {self._table} "
			f"WHERE namespace = ? AND key_format = 'str' AND key_text GLOB ? AND {_NOT_EXPIRED} "
			f"ORDER BY key_text ASC{limit_sql}"
		)
		rows = Database.fetchall(sql, [self._namespace, pattern, self._now()])
		pairs = [(row["key_text"], self._decode_value(row["value_format"], row["value_payload"])) for row in rows]
		return self._format_pairs(pairs, return_type)

	# -------------------------------------------------------------------- misc

	def memoize(self, ttl: float | int | None = None, *, key_prefix: str | None = None) -> Callable:
		"""Decorator caching a function's results in this store (str keys).

		Cache keys are built from `repr()` of the arguments, so arguments need
		stable, faithful `repr`s: objects using the default `object.__repr__`
		(which embeds a memory address) never share an entry, and a later object
		reusing a freed address could hit another object's result.  For methods,
		`self` is such an argument.

		Works on both sync functions and coroutine functions:

		    cache = KVStore("cache", key_type=str)

		    @cache.memoize(ttl=300)
		    def expensive(a, b): ...

		    @cache.memoize(ttl=300)
		    async def aexpensive(a, b): ...
		"""

		def decorator(fn: Callable) -> Callable:
			"""Wrap `fn` to cache its results in the store, dispatching on sync versus coroutine functions."""
			prefix = key_prefix or f"memo:{fn.__module__}.{fn.__qualname__}"

			def cache_key(args: tuple, kwargs: dict) -> str:
				"""Build the cache-key string from the call's positional and keyword arguments."""
				return f"{prefix}:{args!r}:{sorted(kwargs.items())!r}"

			if inspect.iscoroutinefunction(fn):

				@functools.wraps(fn)
				async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
					"""Return the cached result, awaiting and caching `fn` on a miss."""
					key = cache_key(args, kwargs)
					cached = await self.aget(key, _MISSING)
					if cached is not _MISSING:
						return cached
					result = await fn(*args, **kwargs)
					await self.aset(key, result, ttl=ttl)
					return result

				return async_wrapper

			@functools.wraps(fn)
			def wrapper(*args: Any, **kwargs: Any) -> Any:
				"""Return the cached result, invoking and caching `fn` on a miss."""
				key = cache_key(args, kwargs)
				cached = self.get(key, _MISSING)
				if cached is not _MISSING:
					return cached
				result = fn(*args, **kwargs)
				self.set(key, result, ttl=ttl)
				return result

			return wrapper

		return decorator

	def stats(self) -> dict[str, Any]:
		"""Store statistics for monitoring and debugging."""
		format_rows = Database.fetchall(
			f"SELECT key_format, COUNT(*) AS total, SUM(expires_at IS NOT NULL AND expires_at <= ?) AS expired "
			f"FROM {self._table} WHERE namespace = ? GROUP BY key_format",
			[self._now(), self._namespace],
		)
		total = sum(row["total"] for row in format_rows)
		expired = sum(row["expired"] or 0 for row in format_rows)
		return {
			"total_keys": total,
			"expired_keys": expired,
			"active_keys": total - expired,
			"key_format_counts": {row["key_format"]: row["total"] for row in format_rows},
			"namespace": self._namespace,
			"table": self._table,
			"serializer": self._serializer_mode,
			"key_type": self._resolved_key_type.__name__ if self._resolved_key_type else None,
			"enforce_key_type": self._enforce,
		}

	# --------------------------------------------------------------- async API

	async def aget(self, key: Any, default: Any = None) -> Any:
		"""Async version of `get`."""
		return await athread(self.get, key, default)

	async def aset(self, key: Any, value: Any, **kwargs: Any) -> None:
		"""Async version of `set`."""
		await awrite(self.set, key, value, **kwargs)

	async def adelete(self, key: Any) -> None:
		"""Async version of `delete`."""
		await awrite(self.delete, key)

	async def apop(self, key: Any, *args: Any) -> Any:
		"""Async version of `pop`."""
		return await awrite(self.pop, key, *args)

	async def apopitem(self, last: bool = True) -> tuple[Any, Any]:
		"""Async version of `popitem`."""
		return await awrite(self.popitem, last)

	async def asetdefault(self, key: Any, default: Any = None) -> Any:
		"""Async version of `setdefault`."""
		return await awrite(self.setdefault, key, default)

	async def aupdate(self, other: Mapping[Any, Any] | Iterable[tuple[Any, Any]] = (), /, **kwargs: Any) -> None:
		"""Async version of `update`."""
		await awrite(self.update, other, **kwargs)

	async def aclear(self) -> None:
		"""Async version of `clear`."""
		await awrite(self.clear)

	async def akeys(self) -> list[Any]:
		"""Async version of `keys`."""
		return await athread(self.keys)

	async def avalues(self) -> list[Any]:
		"""Async version of `values`."""
		return await athread(self.values)

	async def aitems(self) -> list[tuple[Any, Any]]:
		"""Async version of `items`."""
		return await athread(self.items)

	async def alen(self) -> int:
		"""Async version of `__len__`."""
		return await athread(self.__len__)

	async def acontains(self, key: Any) -> bool:
		"""Async version of `key in store`."""
		return await athread(self.__contains__, key)

	async def attl(self, key: Any) -> float | None:
		"""Async version of `ttl`."""
		return await athread(self.ttl, key)

	async def aexpire(self, key: Any, ttl: float | int) -> bool:
		"""Async version of `expire`."""
		return await awrite(self.expire, key, ttl)

	async def apersist(self, key: Any) -> bool:
		"""Async version of `persist`."""
		return await awrite(self.persist, key)

	async def apurge_expired(self) -> int:
		"""Async version of `purge_expired`."""
		return await awrite(self.purge_expired)

	async def aincrement(self, key: Any, delta: int | float = 1) -> int | float:
		"""Async version of `increment`."""
		return await awrite(self.increment, key, delta)

	async def acompare_and_swap(self, key: Any, expected: Any, new_value: Any, **kwargs: Any) -> bool:
		"""Async version of `compare_and_swap`."""
		return await awrite(self.compare_and_swap, key, expected, new_value, **kwargs)

	async def aset_many(self, items: Mapping[Any, Any] | Iterable[tuple[Any, Any]], **kwargs: Any) -> None:
		"""Async version of `set_many`."""
		await awrite(self.set_many, items, **kwargs)

	async def adelete_many(self, keys: Iterable[Any]) -> int:
		"""Async version of `delete_many`."""
		return await awrite(self.delete_many, keys)

	async def aget_many(self, *keys: Any, **kwargs: Any) -> dict[Any, Any] | tuple[tuple[Any, Any], ...]:
		"""Async version of `get_many`."""
		return await athread(self.get_many, *keys, **kwargs)

	async def arange(self, start: Any = None, stop: Any = None, **kwargs: Any) -> Any:
		"""Async version of `range`."""
		return await athread(self.range, start, stop, **kwargs)

	async def akeys_slice(self, start: Any = None, stop: Any = None, **kwargs: Any) -> tuple:
		"""Async version of `keys_slice`."""
		return await athread(self.keys_slice, start, stop, **kwargs)

	async def avalues_slice(self, start: Any = None, stop: Any = None, **kwargs: Any) -> tuple:
		"""Async version of `values_slice`."""
		return await athread(self.values_slice, start, stop, **kwargs)

	async def aprefix(self, prefix: str, **kwargs: Any) -> Any:
		"""Async version of `prefix`."""
		return await athread(self.prefix, prefix, **kwargs)

	async def aprefix_keys(self, prefix: str, **kwargs: Any) -> list[str]:
		"""Async version of `prefix_keys`."""
		return await athread(self.prefix_keys, prefix, **kwargs)

	async def aprefix_count(self, prefix: str) -> int:
		"""Async version of `prefix_count`."""
		return await athread(self.prefix_count, prefix)

	async def aprefix_delete(self, prefix: str) -> int:
		"""Async version of `prefix_delete`."""
		return await awrite(self.prefix_delete, prefix)

	async def ascan(self, pattern: str = "*", **kwargs: Any) -> Any:
		"""Async version of `scan`."""
		return await athread(self.scan, pattern, **kwargs)

	async def astats(self) -> dict[str, Any]:
		"""Async version of `stats`."""
		return await athread(self.stats)
