"""Regression tests for the key-value store problems found in the 2.0.0 release review."""

import asyncio
import contextvars
import sqlite3
import threading
import time

import pytest
from obele import Database, DatabaseError, KVStore


class TestKeyTypeWrittenByAnotherStoreObject:
	"""A typed store built over an empty namespace must notice keys another object or process wrote later."""

	def test_iteration_sorts_by_the_stored_key_type(self):
		reader = KVStore("rkv_late_order")
		writer = KVStore("rkv_late_order")
		writer.update({1: "a", 2: "b", 10: "c", -5: "d", 100: "e"})
		# The reader ordered by the encoded lookup key: [-5, 1, 10, 100, 2].
		assert reader.keys() == [-5, 1, 2, 10, 100]
		assert list(reader) == [-5, 1, 2, 10, 100]
		assert reader.values() == ["d", "a", "b", "c", "e"]
		assert reader.items() == [(-5, "d"), (1, "a"), (2, "b"), (10, "c"), (100, "e")]
		assert reader.key_type is int

	def test_popitem_removes_the_largest_and_smallest_key(self):
		reader = KVStore("rkv_late_popitem")
		KVStore("rkv_late_popitem").update({1: "a", 2: "b", 10: "c", 100: "e"})
		assert reader.popitem() == (100, "e")  # was (2, "b")
		reader = KVStore("rkv_late_popitem_first", namespace="n")
		KVStore("rkv_late_popitem_first", namespace="n").update({9: "a", 10: "b"})
		assert reader.popitem(last=False) == (9, "a")  # was (10, "b")

	def test_first_write_cannot_mix_key_types(self):
		first = KVStore("rkv_late_mixed")
		second = KVStore("rkv_late_mixed")
		first[1] = "int"
		with pytest.raises(TypeError, match="expected int keys, got str"):
			second["x"] = "str"  # was accepted, after which KVStore("rkv_late_mixed") raised "mixed key types"
		with pytest.raises(TypeError, match="expected int keys, got str"):
			KVStore("rkv_late_mixed").set_many({"y": 1})
		assert second.key_type is None  # the rejected write changed nothing
		second[2] = "also int"
		assert second.key_type is int
		assert KVStore("rkv_late_mixed").items() == [(1, "int"), (2, "also int")]

	def test_atomic_writes_check_the_stored_key_type(self):
		fresh = KVStore("rkv_late_atomic")
		KVStore("rkv_late_atomic")["n"] = 1
		for write in (lambda: fresh.increment(5), lambda: fresh.setdefault(5, 1), lambda: fresh.update({5: 1})):
			with pytest.raises(TypeError, match="expected str keys, got int"):
				write()
		assert fresh.increment("n") == 2
		assert fresh.keys() == ["n"]

	def test_other_namespaces_do_not_fix_the_key_type(self):
		KVStore("rkv_late_ns", namespace="ints")[1] = "x"
		other = KVStore("rkv_late_ns", namespace="strs")
		assert other.keys() == [] and other.key_type is None
		other["a"] = 1
		assert other.key_type is str and other.keys() == ["a"]

	def test_key_type_read_from_rolled_back_rows_is_not_kept(self):
		for index, use in enumerate((lambda store: store.keys(), lambda store: store.set(2, "b"), lambda store: store.range(0, 5))):
			reader = KVStore(f"rkv_late_rollback_{index}")
			writer = KVStore(f"rkv_late_rollback_{index}")
			with pytest.raises(RuntimeError), Database.transaction():
				writer[1] = "a"
				use(reader)
				# A write fixes the store's key type (the rollback undoes that); a read inside a
				# transaction uses the stored rows' type without keeping it.
				assert reader.key_type is (int if index == 1 else None)
				raise RuntimeError("roll back")
			reader["x"] = 1  # after range(): "expected int keys, got str", though no int key was ever committed
			assert reader.key_type is str and reader.keys() == ["x"]

	def test_key_type_read_from_committed_rows_is_kept(self):
		reader = KVStore("rkv_late_commit")
		writer = KVStore("rkv_late_commit")
		with Database.transaction():
			writer[1] = "a"
			assert reader.keys() == [1]
		with pytest.raises(TypeError, match="expected int keys, got str"):
			reader["x"] = 1
		assert reader.keys() == [1] and reader.key_type is int  # read outside a transaction: kept

	async def test_async_iteration_sorts_by_the_stored_key_type(self):
		reader = KVStore("rkv_late_async")
		await KVStore("rkv_late_async").aupdate({2: "b", 10: "c"})
		assert await reader.akeys() == [2, 10]
		assert [key async for key in reader] == [2, 10]
		assert await reader.apopitem() == (10, "c")


class TestExpiredReadNeverWaitsForAWriter:
	"""Reading an expired key cleans it up lazily; that cleanup must not queue behind a write transaction."""

	def test_sync_read_during_another_threads_transaction(self, tmp_path):
		Database.configure(str(tmp_path / "rkv_expired_sync.db"))
		store = KVStore("rkv_expired_sync", key_type=str)
		store.set("old", 1, ttl=-1)
		entered, release = threading.Event(), threading.Event()

		def writer():
			with Database.transaction():
				entered.set()
				release.wait(5)

		thread = threading.Thread(target=writer)
		thread.start()
		try:
			assert entered.wait(5)
			started = time.monotonic()
			assert store.get("old", "gone") == "gone"  # blocked until the transaction ended
			assert "old" not in store
			with pytest.raises(KeyError):
				store.ttl("old")
			elapsed = time.monotonic() - started
		finally:
			release.set()
			thread.join()
		assert elapsed < 2
		assert Database.fetch_value("SELECT count(*) FROM rkv_expired_sync") == 1  # left for a later read
		assert store.get("old") is None
		assert Database.fetch_value("SELECT count(*) FROM rkv_expired_sync") == 0  # no writer now: removed
		assert Database.pragma("busy_timeout") == 5000  # the cleanup restores the connection's busy timeout

	async def test_async_read_during_an_async_transaction(self, tmp_path):
		await Database.aconfigure(str(tmp_path / "rkv_expired_async.db"))
		store = KVStore("rkv_expired_async", key_type=str)
		store.set("old", 1, ttl=-1)

		async def read() -> float:
			started = time.monotonic()
			assert await store.aget("old", "gone") == "gone"  # waited out SQLite's five-second busy timeout
			assert not await store.acontains("old")
			return time.monotonic() - started

		async with Database.transaction():
			await store.aset("new", 1)
			# A task outside the transaction (its own context), as another request handler would be.
			elapsed = await asyncio.get_running_loop().create_task(read(), context=contextvars.Context())
		assert elapsed < 2
		assert await store.akeys() == ["new"]
		await store.aget("old")
		assert Database.fetch_value("SELECT count(*) FROM rkv_expired_async") == 1

	def test_cleanup_inside_a_transaction_rolls_back_with_it(self):
		store = KVStore("rkv_expired_txn", key_type=str)
		store.set("old", 1, ttl=-1)
		with pytest.raises(RuntimeError), Database.transaction():
			assert store.get("old") is None
			assert Database.fetch_value("SELECT count(*) FROM rkv_expired_txn") == 0
			raise RuntimeError("roll back")
		assert Database.fetch_value("SELECT count(*) FROM rkv_expired_txn") == 1


class TestErrorTypes:
	def test_huge_ttl_is_a_value_error(self):
		store = KVStore("rkv_ttl_overflow", key_type=str)
		store["k"] = 1
		for call in (
			lambda: store.set("k", 2, ttl=10**400),
			lambda: store.expire("k", 10**400),
			lambda: store.set_many({"k": 2}, ttl=10**400),
		):
			with pytest.raises(ValueError, match="ttl must be a finite number of seconds"):  # was a bare OverflowError
				call()
		assert store["k"] == 1 and store.ttl("k") is None

	def test_range_bounds_must_be_valid_keys(self):
		ints = KVStore("rkv_range_bounds", key_type=int)
		ints[1] = "a"
		with pytest.raises(ValueError, match="int keys must fit in a signed 64-bit integer"):  # was a bare OverflowError
			ints.range(2**64)
		with pytest.raises(ValueError, match="int keys must fit in a signed 64-bit integer"):
			ints[: -(2**70)]
		assert ints.range(-(2**63), 2**63 - 1) == {1: "a"}
		floats = KVStore("rkv_range_bounds_float", key_type=float)
		floats[1.5] = "a"
		assert floats.range(float("-inf"), float("inf")) == {1.5: "a"}  # infinite float bounds stay valid


class TestKeyTypeReadInARolledBackTransaction:
	def test_a_key_type_seen_only_inside_a_rolled_back_transaction_is_not_kept(self):
		"""keys() inside a transaction that re-keyed the namespace cached the type; after the rollback the
		store rejected the committed key type and accepted the rolled-back one, mixing key types."""
		reader = KVStore("rkv_swap")  # undeclared key type, empty namespace
		writer = KVStore("rkv_swap")
		writer["a"] = 1
		with pytest.raises(RuntimeError), Database.transaction():
			writer.clear()
			KVStore("rkv_swap")[1] = 1  # the namespace now holds an int key, until the rollback
			assert reader.keys() == [1]
			raise RuntimeError("roll back")
		reader["b"] = 2
		with pytest.raises(TypeError, match="expected str keys"):
			reader[2] = 3
		assert sorted(KVStore("rkv_swap").keys()) == ["a", "b"]

	def test_range_inside_a_transaction_does_not_keep_the_key_type_either(self):
		reader = KVStore("rkv_swap_range")
		writer = KVStore("rkv_swap_range")
		writer["a"] = 1
		with pytest.raises(RuntimeError), Database.transaction():
			writer.clear()
			KVStore("rkv_swap_range")[5] = 1
			assert reader.range(0, 10) == {5: 1}
			raise RuntimeError("roll back")
		assert reader.range("a", "z") == {"a": 1}
		reader["b"] = 2
		assert sorted(reader.keys()) == ["a", "b"]


def run_in_thread(fn, timeout=10.0):
	"""Run `fn` on a fresh thread and return its result; fail instead of hanging if it blocks."""
	outcome = {}

	def target():
		try:
			outcome["value"] = fn()
		except BaseException as exc:
			outcome["error"] = exc

	thread = threading.Thread(target=target, daemon=True)
	thread.start()
	thread.join(timeout)
	assert not thread.is_alive(), "the read blocked"
	if "error" in outcome:
		raise outcome["error"]
	return outcome.get("value")


class TestExpiredKeyCleanup:
	def test_a_failing_cleanup_inside_a_transaction_does_not_fail_the_read(self, monkeypatch):
		"""Inside a transaction the lazy DELETE runs on the transaction's connection; its failure is ignored."""
		store = KVStore("rkv_cleanup_txn", key_type=str)
		store.set("k", "v", ttl=-1)
		original = Database.execute

		def failing(sql, params=None):
			if sql.lstrip().upper().startswith("DELETE"):
				raise DatabaseError("simulated cleanup failure")
			return original(sql, params)

		with Database.transaction():
			monkeypatch.setattr(Database, "execute", failing)
			assert store.get("k", "default") == "default"
			assert "k" not in store

	def test_busy_timeout_is_restored_after_a_cleanup_that_could_not_run(self, tmp_path):
		"""The cleanup lowers busy_timeout to 0 so it never waits; it must restore it even when the DELETE fails."""
		path = str(tmp_path / "cleanup.db")
		Database.configure(path)
		store = KVStore("rkv_cleanup_busy", key_type=str)
		store.set("k", "v", ttl=-1)
		blocker = sqlite3.connect(path, isolation_level=None)
		try:
			blocker.execute("BEGIN IMMEDIATE")  # another process holds the write lock

			def read():
				return store.get("k", "default"), Database.fetch_value("PRAGMA busy_timeout")

			assert run_in_thread(read) == ("default", 5000)
		finally:
			blocker.execute("ROLLBACK")
			blocker.close()
		assert Database.fetch_value("SELECT count(*) FROM rkv_cleanup_busy") == 1  # left for a later read or purge_expired()

	def test_a_read_never_waits_for_a_writer_in_this_process(self):
		store = KVStore("rkv_cleanup_lock", key_type=str)
		store.set("k", "v", ttl=-1)
		with Database._write_lock:  # a writer in this process is busy
			assert run_in_thread(lambda: store.get("k", "default")) == "default"
