"""Tests that kill the surviving test-gap mutations recorded on the KV review page (`docs/review/kv.md`).

Each docstring names the page and the source line of the mutation the test kills.
"""

import contextlib
import json
import sqlite3

import pytest
from obele import KV, Database, DatabaseError, KVStore
from obele.kv.store import _prefix_upper

UNPICKLED: list[str] = []


def _gkv_record_unpickling(tag: str) -> str:
	"""Called by `pickle.loads` of a `GkvHostileKey`; records that a key was unpickled."""
	UNPICKLED.append(tag)
	return tag


class GkvHostileKey:
	"""A key whose unpickling runs `_gkv_record_unpickling` (stands in for a code-executing payload)."""

	def __reduce__(self):
		return (_gkv_record_unpickling, ("key",))


def _json_pair():
	"""A custom `(dumps, loads)` pair that stores JSON."""
	return (lambda value: json.dumps(value).encode(), lambda payload: json.loads(payload))


def _rolled_back_write(store: KVStore, key, value) -> None:
	"""Write `key` inside a transaction that is then rolled back."""
	with contextlib.suppress(RuntimeError), Database.transaction():
		store[key] = value
		raise RuntimeError("roll back")


class TestRepr:
	def test_kv_repr_shows_every_field(self):
		"""kv.md L96: `KV.__repr__` fields (size, namespace, key type, enforcement) were never asserted."""
		KV.reset()
		try:
			kv = KV("gkv_singleton", key_type=str, namespace="n")
			kv["a"] = 1
			assert repr(kv) == "<KV table='gkv_singleton' namespace='n' size=1 key_type=str enforce=True>"
			KV.reset()
			flexible = KV("gkv_singleton_flex", enforce_key_type=False)
			assert repr(flexible) == "<KV table='gkv_singleton_flex' namespace='' size=0 key_type=unset enforce=False>"
		finally:
			KV.reset()

	def test_kvstore_repr_shows_the_key_type(self):
		"""kv.md L246: the `key_type` field of `KVStore.__repr__` was never asserted."""
		assert (
			repr(KVStore("gkv_repr", key_type=str, namespace="n")) == "<KVStore table='gkv_repr' namespace='n' key_type=str enforce=True>"
		)
		assert (
			repr(KVStore("gkv_repr_flex", enforce_key_type=False))
			== "<KVStore table='gkv_repr_flex' namespace='' key_type=unset enforce=False>"
		)


class TestBatchSize:
	def test_multi_key_operations_fit_the_legacy_variable_limit(self, monkeypatch):
		"""kv.md L56: chunking was untested because the bundled SQLite allows 32766 bound variables."""
		connect = sqlite3.connect

		def limited_connect(*args, **kwargs):
			conn = connect(*args, **kwargs)
			conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)  # the default before SQLite 3.32.0
			return conn

		monkeypatch.setattr(sqlite3, "connect", limited_connect)
		Database.configure("file::memory:?cache=shared")  # reopen every connection through `limited_connect`
		with pytest.raises(DatabaseError):
			Database.fetch_value(f"SELECT {', '.join('?' * 1000)}", [0] * 1000)  # the limit is in force
		store = KVStore("gkv_chunks", key_type=str)
		keys = [f"k{i:04}" for i in range(1200)]
		store.set_many((key, i) for i, key in enumerate(keys))
		assert store.get_many(*keys) == {key: i for i, key in enumerate(keys)}
		assert store.delete_many(keys) == 1200 and len(store) == 0


class TestPrefixUpper:
	def test_prefix_ending_in_the_last_code_point(self):
		"""kv.md L104: a prefix ending in U+10FFFF was never queried."""
		assert _prefix_upper("a\U0010ffff") == "b"
		store = KVStore("gkv_prefix_max", key_type=str)
		store.update({"a\U0010ffff": 1, "a\U0010ffffz": 2, "a\U0010fffe": 3, "b": 4})
		assert store.prefix("a\U0010ffff") == {"a\U0010ffff": 1, "a\U0010ffffz": 2}

	def test_prefix_bound_skips_the_surrogate_range(self):
		"""kv.md L106: the surrogate skip was never taken (U+D7FF + 1 is a surrogate)."""
		assert _prefix_upper("퟿") == ""
		store = KVStore("gkv_prefix_surrogate", key_type=str)
		store.update({"퟿": 1, "퟿z": 2, "": 3, "퟾": 4})
		assert store.prefix("퟿") == {"퟿": 1, "퟿z": 2}


class TestInit:
	def test_custom_serializer_needs_exactly_two_callables(self):
		"""kv.md L215: a tuple of three (or one) callables was never passed."""
		for serializer in ((json.dumps, json.loads, json.loads), (json.dumps,)):
			with pytest.raises(TypeError, match="pair of callables"):
				KVStore("gkv_bad_serializer", serializer=serializer)
		assert "gkv_bad_serializer" not in Database.tables()  # rejected before any I/O


class TestLoadExistingKeyType:
	def test_flexible_store_opens_over_mixed_and_pickled_keys(self):
		"""kv.md L278: no flexible store was opened over a table holding mixed or pickled keys."""
		writer = KVStore("gkv_reopen_flex", enforce_key_type=False)
		writer.update([("a", 1), (2, 2), ((3,), 3)])
		reopened = KVStore("gkv_reopen_flex", enforce_key_type=False)
		assert len(reopened) == 3 and reopened.key_type is None

	def test_typed_store_refuses_mixed_keys(self):
		"""kv.md L286: opening a typed store over mixed rows was untested."""
		KVStore("gkv_reopen_mixed", enforce_key_type=False).update([("a", 1), (2, 2)])
		with pytest.raises(ValueError, match="'gkv_reopen_mixed' contains mixed key types"):
			KVStore("gkv_reopen_mixed")
		assert KVStore("gkv_reopen_mixed", namespace="other").key_type is None  # the check is per namespace

	def test_typed_store_refuses_pickled_keys(self):
		"""kv.md L289: opening a typed store over pickled keys was untested."""
		KVStore("gkv_reopen_pickle", enforce_key_type=False)[(1, 2)] = "t"
		with pytest.raises(ValueError, match="'gkv_reopen_pickle' contains non-sortable keys"):
			KVStore("gkv_reopen_pickle")

	def test_declared_type_must_match_the_stored_keys(self):
		"""kv.md L291: opening an `int` table with `key_type=str` was untested."""
		KVStore("gkv_reopen_int", key_type=int)[1] = "x"
		with pytest.raises(ValueError, match="'gkv_reopen_int' already stores int keys, not str"):
			KVStore("gkv_reopen_int", key_type=str)
		assert KVStore("gkv_reopen_int", key_type=int)[1] == "x"

	def test_undeclared_store_detects_the_stored_key_type(self):
		"""kv.md L293: no test reopened a table with `key_type=None` and checked the detected type."""
		KVStore("gkv_detect", key_type=int)[1] = "x"
		reopened = KVStore("gkv_detect")
		assert reopened.key_type is int
		with pytest.raises(TypeError, match="expected int keys, got str"):
			reopened["s"] = 1


class TestDropTable:
	def test_dropping_a_missing_table(self):
		"""kv.md L306: `drop_table()` never met a table that was already gone."""
		store = KVStore("gkv_drop", key_type=str)
		store.drop_table()
		store.drop_table()  # IF EXISTS: no error
		assert "gkv_drop" not in Database.tables()
		with pytest.raises(DatabaseError, match="no such table"):
			store.drop_table(if_exists=False)


class TestEncodeKey:
	def test_namespace_is_separated_from_the_key(self):
		"""kv.md L324: no test used namespaces that are prefixes of each other with type-tagged keys."""
		a = KVStore("gkv_ns_sep", key_type=str, namespace="a")
		b = KVStore("gkv_ns_sep", key_type=int, namespace="astr:x")
		a["xint:5"] = "A"  # without the NUL both keys encode as b"ns:astr:xint:5"
		b[5] = "B"
		assert a["xint:5"] == "A" and b[5] == "B"
		assert (len(a), len(b)) == (1, 1)


class TestEncodeSortableKey:
	def test_typed_store_rejects_hashable_unsortable_keys(self):
		"""kv.md L331: no test used a tuple or `bool` key in a typed store."""
		store = KVStore("gkv_unsortable")
		for key, name in (((1, 2), "tuple"), (True, "bool")):
			with pytest.raises(TypeError, match=f"enforce_key_type only supports int, float, str, or bytes keys, got {name}"):
				store[key] = 1
		assert store.key_type is None and len(store) == 0

	def test_reads_leave_the_key_type_unset(self):
		"""kv.md L338 (F5): a read must leave an undeclared key type unset (asserted directly, not through a later write)."""
		store = KVStore("gkv_read_type")
		assert 5 not in store and store.get(6) is None
		assert store.key_type is None
		assert store.prefix("") == {}  # an `int` type fixed by the reads would make this raise TypeError

	def test_only_this_namespace_backs_the_key_type(self):
		"""kv.md L363 (F49): rows of another namespace in the table do not back this store's key type."""
		KVStore("gkv_f49_ns", namespace="b")["k"] = "v"
		store = KVStore("gkv_f49_ns", namespace="a")
		_rolled_back_write(store, "a", "x")
		store[1] = "y"
		assert store.key_type is int and store[1] == "y"

	def test_expired_rows_still_back_the_key_type(self):
		"""kv.md L359, L363 (F49): an expired row is still stored, so it keeps the key type its transaction fixed."""
		store = KVStore("gkv_f49_expired")
		with Database.transaction():
			store.set("a", 1, ttl=-1)
		with pytest.raises(TypeError, match="expected str keys, got int"):
			store[1] = "y"
		assert store.purge_expired() == 1  # nothing is stored now and the fixing transaction ended: fixed afresh
		store[1] = "y"
		assert store.key_type is int and store.keys() == [1]

	def test_a_closed_transaction_connection_counts_as_ended(self, tmp_path):
		"""kv.md L357 (F50): the connection of the fixing transaction may be closed (reconfigured) by the next write."""
		path = str(tmp_path / "gkv_closed.db")
		Database.configure(path)
		store = KVStore("gkv_closed_txn")
		_rolled_back_write(store, "a", "x")
		Database.configure(path)  # closes every connection, including the one the transaction ran on
		store[1] = "y"
		assert store.key_type is int and store[1] == "y"

	def test_a_failed_write_keeps_a_rolled_back_type_replaceable(self):
		"""kv.md L433 (F50): a failed write must also restore the transaction that fixed the key type."""
		store = KVStore("gkv_failed_refix", serializer="json")
		_rolled_back_write(store, "a", "x")
		with pytest.raises(TypeError, match="JSON serialization failed"):
			store[1] = {1, 2}  # drops `str`, fixes `int` outside a transaction, then fails on the value
		assert store.key_type is str
		store[1] = "y"  # still replaceable: the type is again the one the rolled-back transaction fixed
		assert store.key_type is int and store[1] == "y"


class TestEncodeFlexibleKey:
	def test_flexible_store_keeps_sortable_keys_typed(self):
		"""kv.md L350: flexible-store keys were only read back by lookup, never by `prefix()` or `keys()`."""
		store = KVStore("gkv_flex_keys", enforce_key_type=False)
		store["user:1"] = "a"
		store[(1, 2)] = "t"
		assert store.prefix("user:") == {"user:1": "a"}
		assert store.keys() == [(1, 2), "user:1"]  # the tuple is pickled and unpickled; byte order puts "pickle:" first
		json_store = KVStore("gkv_flex_json", enforce_key_type=False, serializer="json")
		json_store["a"] = 1
		assert json_store.keys() == ["a"]


class TestBuildSortableKey:
	def test_bytes_keys_are_ordered_and_ranged(self):
		"""kv.md L381: `bytes` keys were never ordered or ranged, so `key_blob` was unverified."""
		store = KVStore("gkv_bytes", key_type=bytes)
		store[b"key2"] = 2
		store[b"key1"] = 1
		assert store.keys() == [b"key1", b"key2"]
		assert store.range(b"key1", b"key2") == {b"key1": 1}
		assert store.popitem() == (b"key2", 2)


class TestEncodeValue:
	def test_unknown_per_call_serializer(self):
		"""kv.md L386: an invalid per-call serializer was untested."""
		store = KVStore("gkv_serializer_xml", key_type=str)
		with pytest.raises(ValueError, match="unsupported serializer 'xml'"):
			store.set("k", 1, serializer="xml")
		assert "k" not in store

	def test_json_store_refuses_serializer_overrides(self):
		"""kv.md L388 (security): a JSON-only store accepting `serializer="pickle"` was untested."""
		store = KVStore("gkv_json_override", key_type=str, serializer="json")
		for override in ("pickle", "auto"):
			with pytest.raises(ValueError, match="JSON-only store does not allow serializer overrides"):
				store.set("k", 1, serializer=override)
		assert len(store) == 0
		store.set("k", 1, serializer="json")
		assert store["k"] == 1

	def test_custom_override_needs_configured_callables(self):
		"""kv.md L391: `serializer="custom"` on a store without callables was untested."""
		store = KVStore("gkv_custom_override", key_type=str)
		with pytest.raises(ValueError, match=r"custom serialization requires a configured \(dumps, loads\) pair"):
			store.set("k", 1, serializer="custom")
		assert "k" not in store


class TestDecodeValue:
	def test_custom_rows_need_a_custom_store(self):
		"""kv.md L450: a `custom` row read through a non-custom store was untested."""
		KVStore("gkv_custom_rows", key_type=str, serializer=_json_pair())["k"] = [1]
		plain = KVStore("gkv_custom_rows", key_type=str)
		with pytest.raises(ValueError, match=r"custom data requires a configured \(dumps, loads\) pair"):
			plain["k"]

	def test_unknown_value_format(self):
		"""kv.md L453: no row with an unknown `value_format` was ever read."""
		store = KVStore("gkv_value_format", key_type=str)
		store["k"] = 1
		Database.execute("UPDATE gkv_value_format SET value_format = 'xml'")
		with pytest.raises(ValueError, match="unsupported value format 'xml'"):
			store["k"]


class TestDecodeKey:
	def test_typed_store_refuses_pickled_key_rows(self):
		"""kv.md L467 (security): nothing tested that a typed `auto` store refuses a pickled key row."""
		UNPICKLED.clear()
		typed = KVStore("gkv_pickled_key")  # opened while the table is empty: no key type yet
		KVStore("gkv_pickled_key", enforce_key_type=False)[GkvHostileKey()] = 1
		with pytest.raises(ValueError, match="refuses pickled key data"):
			typed.keys()
		assert UNPICKLED == []  # refused before `pickle.loads` ran


class TestFormatPairs:
	def test_invalid_return_type(self):
		"""kv.md L481: an invalid `return_type` was never passed."""
		store = KVStore("gkv_return_type", key_type=str)
		store["a"] = 1
		for call in (lambda: store.get_many("a", return_type="list"), lambda: store.prefix("", return_type="list")):
			with pytest.raises(ValueError, match="return_type must be 'dict' or 'tuple'"):
				call()


class TestExpiresAt:
	def test_bool_ttl_is_rejected(self):
		"""kv.md L494: `ttl=True` was never passed."""
		store = KVStore("gkv_bool_ttl", key_type=str)
		with pytest.raises(ValueError, match="ttl must be a finite number of seconds"):
			store.set("k", 1, ttl=True)
		assert "k" not in store


class TestValidateLimit:
	def test_bool_limit_is_rejected(self):
		"""kv.md L503: `limit=True` would render as `LIMIT 1`."""
		store = KVStore("gkv_bool_limit", key_type=str)
		store.update({"a": 1, "b": 2})
		for call in (lambda: store.prefix("", limit=True), lambda: store.scan(limit=False)):
			with pytest.raises(ValueError, match="limit must be a non-negative integer"):
				call()


class TestAtomicity:
	def test_pop_rolls_back_its_delete_when_decoding_fails(self):
		"""kv.md L646: `pop`'s transaction was never observable (a refused value must not be deleted)."""
		writer = KVStore("gkv_pop_atomic", key_type=str)
		writer["k"] = {1, 2}  # pickled by the `auto` serializer
		reader = KVStore("gkv_pop_atomic", key_type=str, serializer="json")
		with pytest.raises(ValueError, match="JSON-only store refuses 'pickle' data"):
			reader.pop("k")
		assert writer["k"] == {1, 2}

	def test_popitem_rolls_back_its_delete_when_decoding_fails(self):
		"""kv.md L658: `popitem`'s transaction was never observable."""
		writer = KVStore("gkv_popitem_atomic", key_type=str)
		writer["k"] = {1, 2}
		reader = KVStore("gkv_popitem_atomic", key_type=str, serializer="json")
		with pytest.raises(ValueError, match="JSON-only store refuses 'pickle' data"):
			reader.popitem()
		assert writer["k"] == {1, 2}

	def test_failed_setdefault_leaves_the_store_unchanged(self):
		"""kv.md L667: `setdefault`'s transaction was never observable (its lazy expiry delete must roll back)."""
		store = KVStore("gkv_setdefault_atomic", key_type=str, serializer="json")
		store.set("k", 1, ttl=-1)
		with pytest.raises(TypeError):
			store.setdefault("k", {1, 2})  # reading "k" deletes the expired row; the refused write then aborts
		assert store.stats()["total_keys"] == 1

	def test_failed_increment_leaves_the_store_unchanged(self):
		"""kv.md L721: `increment`'s transaction was never observable (its lazy expiry delete must roll back)."""
		store = KVStore("gkv_increment_atomic", key_type=str, serializer="json")
		store.set("k", 1, ttl=-1)
		with pytest.raises(TypeError):
			store.increment("k", float("nan"))
		assert store.stats()["total_keys"] == 1

	def test_compare_and_swap_reads_under_the_write_lock(self, tmp_path):
		"""kv.md L734: `compare_and_swap` must read the current value while holding the write lock."""
		path = str(tmp_path / "gkv_cas.db")
		Database.configure(path)
		probe = sqlite3.connect(path, timeout=0, isolation_level=None)
		locked: list[bool] = []

		def loads(payload: bytes):
			try:
				probe.execute("BEGIN IMMEDIATE")  # fails at once while another connection holds the write lock
			except sqlite3.OperationalError:
				locked.append(True)
			else:
				probe.execute("ROLLBACK")
				locked.append(False)
			return json.loads(payload)

		try:
			store = KVStore("gkv_cas", key_type=str, serializer=(lambda value: json.dumps(value).encode(), loads))
			store["k"] = 1
			assert store.get("k") == 1 and locked == [False]  # a plain read takes no write lock
			locked.clear()
			assert store.compare_and_swap("k", 1, 2) is True
			assert locked == [True]
			assert store["k"] == 2
		finally:
			probe.close()

	def test_delete_many_is_atomic_across_chunks(self, monkeypatch):
		"""kv.md L766: no test made a later `delete_many` chunk fail."""
		store = KVStore("gkv_delete_chunks", key_type=int)
		store.set_many((i, i) for i in range(901))  # two chunks of at most 900 keys
		execute = Database.execute
		chunks: list[int] = []

		def fail_second_chunk(sql, params=None):
			if sql.startswith("DELETE FROM gkv_delete_chunks"):
				chunks.append(len(params) - 1)
				if len(chunks) == 2:
					raise DatabaseError("injected failure")
			return execute(sql, params)

		monkeypatch.setattr(Database, "execute", fail_second_chunk)
		with pytest.raises(DatabaseError, match="injected failure"):
			store.delete_many(range(901))
		assert chunks == [900, 1] and len(store) == 901


class TestSetExpiry:
	def test_expired_keys_cannot_be_revived(self):
		"""kv.md L696: `expire`/`persist` were never called on an expired key."""
		store = KVStore("gkv_revive", key_type=str)
		store.set("k", 1, ttl=-1)
		assert store.expire("k", 60) is False
		assert store.persist("k") is False
		assert "k" not in store


class TestIncrement:
	def test_bool_values_are_not_counters(self):
		"""kv.md L724: `increment` on a `bool` value was untested."""
		store = KVStore("gkv_increment_bool", key_type=str)
		store["flag"] = True
		with pytest.raises(TypeError, match="Cannot increment non-numeric value: bool"):
			store.increment("flag")
		assert store["flag"] is True

	def test_failed_increment_does_not_fix_the_key_type(self):
		"""kv.md L728: no test made `increment`'s write fail in an undeclared store."""
		store = KVStore("gkv_increment_type", serializer="json")
		with pytest.raises(TypeError, match="would not preserve"):
			store.increment("k", float("nan"))
		assert store.key_type is None and len(store) == 0


class TestGetMany:
	def test_expired_keys_are_missing(self):
		"""kv.md L793: `get_many` was never asked for an expired key."""
		store = KVStore("gkv_get_many", key_type=str)
		store.set("old", 1, ttl=-1)
		store["live"] = 2
		assert store.get_many("old", "live", default="gone") == {"old": "gone", "live": 2}
		with pytest.raises(KeyError):
			store.get_many("old")


class TestRange:
	def test_zero_step_is_rejected_before_any_query(self):
		"""kv.md L820: the step-zero guard was matched loosely enough for Python's own slice error."""
		with pytest.raises(ValueError, match="^step cannot be zero$"):
			KVStore("gkv_range_step").range(step=0)  # empty, unresolved store: no rows to slice
		store = KVStore("gkv_range_step_rows", key_type=str)
		store["a"] = 1
		with pytest.raises(ValueError, match="^step cannot be zero$"):
			store.range(step=0)

	def test_range_detects_rows_written_by_another_object(self):
		"""kv.md L827: `range` was never called on a typed store that had not fixed its key type."""
		reader = KVStore("gkv_range_late")
		writer = KVStore("gkv_range_late")
		writer.update({"x": 1, "y": 2})
		assert reader.range("x") == {"x": 1, "y": 2}
		assert reader.key_type is str

	def test_bounds_must_have_the_key_type(self):
		"""kv.md L839: no test passed a wrong-typed range bound."""
		store = KVStore("gkv_range_bounds", key_type=str)
		store["a"] = 1
		with pytest.raises(TypeError, match="range boundaries must be str values"):
			store.range(1, 5)
		ints = KVStore("gkv_range_int_bounds", key_type=int)
		ints[1] = 1
		with pytest.raises(TypeError, match="range boundaries must be int values"):
			ints.range(True)


class TestPrefixQueries:
	def test_prefix_queries_need_string_keys(self):
		"""kv.md L863: prefix queries on a non-`str` typed store were untested."""
		store = KVStore("gkv_prefix_int", key_type=int)
		store[1] = 1
		for call in (
			lambda: store.prefix("a"),
			lambda: store.prefix_keys("a"),
			lambda: store.prefix_count("a"),
			lambda: store.prefix_delete("a"),
		):
			with pytest.raises(TypeError, match="prefix queries require string keys"):
				call()

	def test_a_key_equal_to_the_prefix_matches(self):
		"""kv.md L869: no test stored a key equal to the prefix itself."""
		store = KVStore("gkv_prefix_equal", key_type=str)
		store.update({"user:1": 1, "user:10": 10, "user:2": 2, "user": 0, "": -1})
		assert store.prefix("user:1") == {"user:1": 1, "user:10": 10}
		assert store.prefix_count("user:1") == 2
		assert store.prefix_keys("") == ["", "user", "user:1", "user:10", "user:2"]

	def test_prefix_delete_removes_expired_keys(self):
		"""kv.md L875, L907: no test deleted expired keys by prefix."""
		store = KVStore("gkv_prefix_delete", key_type=str)
		store.set("x:1", 1, ttl=-1)
		store["x:2"] = 2
		store["y"] = 3
		assert store.prefix_delete("x:") == 2
		assert store.stats()["total_keys"] == 1 and store.keys() == ["y"]


class TestScan:
	def test_scan_needs_string_keys(self):
		"""kv.md L919: `scan` on a non-`str` typed store was untested."""
		with pytest.raises(TypeError, match=r"scan\(\) requires string keys"):
			KVStore("gkv_scan_int", key_type=int).scan("*")

	def test_scan_skips_expired_keys(self):
		"""kv.md L922: no test scanned an expired key."""
		store = KVStore("gkv_scan_expired", key_type=str)
		store.set("x:1", 1, ttl=-1)
		store["x:2"] = 2
		assert store.scan("x:*") == {"x:2": 2}


class TestMemoize:
	def test_sync_none_results_are_cached(self):
		"""kv.md L979: caching of a `None` result was untested."""
		store = KVStore("gkv_memo_none", key_type=str)
		calls: list[int] = []

		@store.memoize()
		def lookup(x):
			calls.append(x)

		assert lookup(1) is None and lookup(1) is None
		assert calls == [1]

	async def test_async_none_results_are_cached(self):
		"""kv.md L966: the async wrapper never cached a `None` result."""
		store = KVStore("gkv_amemo_none", key_type=str)
		calls: list[int] = []

		@store.memoize()
		async def lookup(x):
			calls.append(x)

		assert await lookup(1) is None and await lookup(1) is None
		assert calls == [1]

	def test_functions_of_one_module_do_not_share_entries(self):
		"""kv.md L953: no test memoized two functions of one module in one store."""
		store = KVStore("gkv_memo_names", key_type=str)

		@store.memoize()
		def first(x):
			return ("first", x)

		@store.memoize()
		def second(x):
			return ("second", x)

		assert first(1) == ("first", 1) and second(1) == ("second", 1)
		assert len(store) == 2

	def test_key_prefix_names_the_entries(self):
		"""kv.md L953: `key_prefix` was never used by a test."""
		store = KVStore("gkv_memo_prefix", key_type=str)

		@store.memoize(key_prefix="gkv:double")
		def double(x):
			return 2 * x

		assert double(2) == 4
		assert store.keys() == ["gkv:double:(2,):[]"]

	def test_keyword_order_does_not_matter(self):
		"""kv.md L957: no test passed keyword arguments to a memoized function."""
		store = KVStore("gkv_memo_kwargs", key_type=str)
		calls: list[tuple[int, int]] = []

		@store.memoize()
		def add(a, b):
			calls.append((a, b))
			return a + b

		assert add(a=1, b=2) == 3 and add(b=2, a=1) == 3
		assert calls == [(1, 2)]

	def test_sync_results_expire(self):
		"""kv.md L982: no test checked that memoized results get the TTL."""
		store = KVStore("gkv_memo_ttl", key_type=str)

		@store.memoize(ttl=60)
		def square(x):
			return x * x

		assert square(3) == 9
		(key,) = store.keys()
		assert 0 < store.ttl(key) <= 60

	async def test_async_results_expire(self):
		"""kv.md L969: no test checked that async memoized results get the TTL."""
		store = KVStore("gkv_amemo_ttl", key_type=str)

		@store.memoize(ttl=60)
		async def square(x):
			return x * x

		assert await square(3) == 9
		(key,) = store.keys()
		assert 0 < store.ttl(key) <= 60


class TestKeyTypeReadFromRows:
	def test_a_type_read_from_rows_never_changes(self):
		"""kv.md L296 (F51): a type loaded from stored rows keeps no link to an earlier rolled-back write."""
		store = KVStore("gkv_f51_rows")
		with contextlib.suppress(RuntimeError), Database.transaction():
			store["a"] = "x"
			raise RuntimeError("roll back")
		assert 1 not in store  # a read with another type clears the rolled-back type without fixing one
		other = KVStore("gkv_f51_rows")
		other[5] = "v"
		assert store.range(0, 10) == {5: "v"}  # `range` loads the type from the stored rows
		assert store.key_type is int
		other.clear()
		with pytest.raises(TypeError, match="expected int keys, got str"):
			store["b"] = "y"  # a type read from rows was not fixed by a write, so it never changes
