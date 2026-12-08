"""Tests that kill the surviving test-gap mutations recorded on the database page of the review handbook.

Each test closes one or more SURVIVED "Test gap" mutation records of `obele/orm/database.py` in
`docs/review/database.md`; its docstring names the page and the source line of each record it closes.
Cross-thread and cross-task orderings are forced with events (or a one-thread executor), never with sleeps.
"""

import asyncio
import contextlib
import gc
import logging
import os
import re
import sqlite3
import threading
import warnings
from concurrent.futures import ThreadPoolExecutor

import pytest
from obele import ConfigurationError, Database, DatabaseError, ExecResult, IntegrityError, Model, TextField
from obele.orm.database import Transaction

# --------------------------------------------------------------------------- models and helpers


class GdbPerson(Model):
	table_name = "gdb_people"
	name = TextField(nullable=True)


def run_in_thread(fn, timeout=10.0):
	"""Run `fn` in a daemon thread and return its result; re-raise its exception; fail if it deadlocks."""
	outcome = {}

	def target():
		try:
			outcome["value"] = fn()
		except BaseException as exc:
			outcome["error"] = exc

	thread = threading.Thread(target=target, daemon=True)
	thread.start()
	thread.join(timeout)
	assert not thread.is_alive(), f"{fn.__name__} did not finish within {timeout} s (deadlock)"
	if "error" in outcome:
		raise outcome["error"]
	return outcome.get("value")


class ProbeLock:
	"""Stand-in for `Database._write_lock` that reports when a chosen thread asks for it."""

	def __init__(self, watched):
		self._lock = threading.Lock()
		self.watched = watched
		self.requested = threading.Event()

	def acquire(self, *args, **kwargs):
		if threading.current_thread() is self.watched:
			self.requested.set()
		return self._lock.acquire(*args, **kwargs)

	def release(self):
		self._lock.release()

	def locked(self):
		return self._lock.locked()

	def __enter__(self):
		self.acquire()
		return self

	def __exit__(self, *exc):
		self.release()


def values(sql):
	"""First column of every row of `sql`."""
	return [row[0] for row in Database.fetchall(sql)]


# --------------------------------------------------------------------------- pragma validation and REGEXP


class TestPragmaAssignment:
	def test_non_finite_float_pragma_values_are_rejected(self):
		"""database.md L66: `inf`/`nan` pragma values raise instead of reaching SQLite."""
		Database.execute("CREATE TABLE gdb_keep (v INTEGER)")
		with pytest.raises(ConfigurationError, match="unsafe pragma value inf"):
			Database.configure(":memory:", pragmas={"cache_size": float("inf")})
		with pytest.raises(ValueError, match="unsafe pragma value nan"):
			Database.pragma("cache_size", float("nan"))
		assert "gdb_keep" in Database.tables()  # the rejected configure left the binding alone

	def test_invalid_pragma_names_are_rejected(self):
		"""database.md L63: a pragma name that is not an identifier raises before any SQL is built."""
		with pytest.raises(ConfigurationError, match="pragma name must be a valid SQLite identifier"):
			Database.configure(":memory:", pragmas={"cache size": 1})
		with pytest.raises(ValueError, match="pragma name must be a valid SQLite identifier"):
			Database.pragma("cache size", 1)
		assert Database.status()["db_path"] == "file::memory:?cache=shared"


class TestRegexp:
	def test_null_operand_yields_null(self):
		"""database.md L81: `NULL REGEXP p` is NULL; `exclude(name__regex=...)` is NULL-safe and keeps NULL names."""
		assert Database.fetch_value("SELECT NULL REGEXP 'a'") is None
		GdbPerson.create_table()
		for name in ("Alice", "Bob", None):
			GdbPerson.create(name=name)
		assert GdbPerson.filter(name__regex="^A").order_by("id").values_list("name", flat=True).all() == ["Alice"]
		assert GdbPerson.exclude(name__regex="^A").order_by("id").values_list("name", flat=True).all() == ["Bob", None]

	def test_pattern_matches_anywhere_in_the_value(self):
		"""database.md L83: REGEXP searches the whole value (`re.search`), not only its start."""
		assert Database.fetch_value("SELECT 'banana' REGEXP 'an'") == 1
		assert Database.fetch_value("SELECT 'banana' REGEXP '^an'") == 0
		GdbPerson.create_table()
		for name in ("Alice", "Bob"):
			GdbPerson.create(name=name)
		assert GdbPerson.filter(name__regex="ob").values_list("name", flat=True).all() == ["Bob"]


# --------------------------------------------------------------------------- awrite and ExecResult


class TestAwrite:
	def test_plain_async_write_waits_for_an_open_async_transaction(self):
		"""database.md L88: `awrite` queues a plain async write behind the loop's open async transaction (Harness B)."""

		async def main():
			# One worker thread runs every blocking call in submission order, so the plain write is
			# handed to the thread while the transaction is still open unless the gate holds it back.
			asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
			await Database.aexecute("CREATE TABLE gdb_gate (v INTEGER)")
			inside = asyncio.Event()

			async def transaction():
				async with Database.transaction():
					await Database.aexecute("INSERT INTO gdb_gate VALUES (1)")
					inside.set()
					await asyncio.sleep(0)  # plain() runs up to its write before the next statement is queued
					await Database.aexecute("INSERT INTO gdb_gate VALUES (2)")

			async def plain():
				await inside.wait()
				await Database.aexecute("INSERT INTO gdb_gate VALUES (3)")

			await asyncio.gather(transaction(), plain())
			return [row[0] for row in await Database.afetchall("SELECT v FROM gdb_gate ORDER BY rowid")]

		assert asyncio.run(main()) == [1, 2, 3]


class TestExecResult:
	def test_iterating_a_result_yields_its_rows(self):
		"""database.md L102: iterating an `ExecResult` yields the materialized `RETURNING` rows."""
		Database.execute("CREATE TABLE gdb_iter (id INTEGER PRIMARY KEY, v INTEGER)")

		async def main():
			return await Database.aexecute("INSERT INTO gdb_iter (v) VALUES (5), (6) RETURNING id, v")

		result = asyncio.run(main())
		assert [(row["id"], row["v"]) for row in result] == [(1, 5), (2, 6)]
		assert list(result) == result.rows

	def test_first_of_an_empty_result_is_none(self):
		"""database.md L111: `first` is `None` for an empty result instead of raising `IndexError`."""
		assert ExecResult([], 0, None).first is None
		Database.execute("CREATE TABLE gdb_first (id INTEGER PRIMARY KEY, v INTEGER)")

		async def main():
			return await Database.aexecute("UPDATE gdb_first SET v = 1 WHERE id = 99 RETURNING id")

		result = asyncio.run(main())
		assert result.first is None and len(result) == 0


# --------------------------------------------------------------------------- bindings and scopes


class TestBindingCreate:
	def test_anonymous_memory_bindings_are_isolated(self):
		"""database.md L148: each anonymous `file::memory:` binding gets its own uniquely named database."""
		Database.configure("file::memory:")
		Database.execute("CREATE TABLE gdb_iso (v INTEGER)")
		global_path = Database.status()["db_path"]
		with Database.using("file::memory:"):
			scoped_path = Database.status()["db_path"]
			assert Database.tables() == []
		assert re.fullmatch(r"file:obele_mem_\d+\?mode=memory&cache=shared", global_path)
		assert re.fullmatch(r"file:obele_mem_\d+\?mode=memory&cache=shared", scoped_path)
		assert scoped_path != global_path
		assert Database.tables() == ["gdb_iso"]

	def test_mode_memory_uri_is_flagged_in_memory(self):
		"""database.md L150: a `file:<name>?mode=memory` URI is recognised as an in-memory database."""
		Database.configure("file:gdb_named_mem?mode=memory&cache=shared")
		status = Database.status()
		assert status["is_memory"] is True
		assert status["db_path"] == "file:gdb_named_mem?mode=memory&cache=shared"
		assert Database.pragma("journal_mode") == "memory"

	def test_named_memory_uri_is_shared_by_every_connection(self):
		"""database.md L151: a named memory URI without `cache=shared` gets it, so a transaction sees `execute`'s table."""
		with Database.using("file:gdb_private_mem?mode=memory"):
			assert Database.status()["db_path"] == "file:gdb_private_mem?mode=memory&cache=shared"
			Database.execute("CREATE TABLE gdb_named (v INTEGER)")
			Database.execute("INSERT INTO gdb_named VALUES (1)")
			with Database.transaction():
				assert Database.fetch_value("SELECT count(*) FROM gdb_named") == 1


class TestBindingCloseAll:
	def test_closed_connections_are_forgotten(self):
		"""database.md L161: after a scope exits, a re-entered scope counts only its new connection."""
		scope = Database.using(":memory:")
		with scope:
			Database.execute("CREATE TABLE gdb_owned (v INTEGER)")
			assert Database.status()["open_connections"] == 1
		with scope:
			assert Database.fetch_value("SELECT 1") == 1
			assert Database.status()["open_connections"] == 1

	def test_reentered_scope_does_not_reuse_a_closed_pooled_connection(self, tmp_path):
		"""database.md L162, L161: the pool is emptied on exit, so a re-entered scope's transaction opens a new connection."""
		scope = Database.using(str(tmp_path / "gdb_reentered.db"))
		with scope:
			with Database.transaction():
				Database.execute("CREATE TABLE gdb_reentered (v INTEGER)")
		with scope:
			with Database.transaction():
				Database.execute("INSERT INTO gdb_reentered VALUES (1)")
			status = Database.status()
			assert (status["open_connections"], status["pooled_txn_connections"], status["scoped"]) == (1, 1, True)
			assert Database.fetch_value("SELECT count(*) FROM gdb_reentered") == 1

	def test_memory_binding_gets_a_new_anchor_after_close_all(self):
		"""database.md L163: after `close_all()` a memory binding re-creates its anchor, so its data outlives `close()`."""
		Database.configure(":memory:")
		assert Database.fetch_value("SELECT 1") == 1
		Database.close_all()
		Database.execute("CREATE TABLE gdb_anchor (v INTEGER)")
		Database.close()
		assert Database.tables() == ["gdb_anchor"]


class TestDatabaseScope:
	def test_exit_without_an_active_entry_is_a_no_op(self):
		"""database.md L222: exiting a scope that was never entered, or exiting twice, does nothing."""
		scope = Database.using(":memory:")
		scope.__exit__(None, None, None)
		with scope:
			assert Database.status()["scoped"] is True
		scope.__exit__(None, None, None)
		asyncio.run(scope.__aexit__(None, None, None))
		assert Database.status()["scoped"] is False

	def test_leaving_a_scope_closes_its_connections(self):
		"""database.md L229: leaving a memory scope closes its connections, so its database is gone on re-entry."""
		scope = Database.using(":memory:")
		with scope:
			Database.execute("CREATE TABLE gdb_scoped (v INTEGER)")
			assert Database.tables() == ["gdb_scoped"]
		with scope:
			assert Database.tables() == []


# --------------------------------------------------------------------------- transactions


def hold_write_lock(path):
	"""Open a raw connection to `path` that holds SQLite's write lock (`BEGIN IMMEDIATE`)."""
	other = sqlite3.connect(path, isolation_level=None)
	other.execute("BEGIN IMMEDIATE")
	return contextlib.closing(other)


class TestTransaction:
	def test_active_nested_block_cannot_be_reentered(self):
		"""database.md L270: an active nested block (which holds no lock) refuses a second entry."""
		Database.execute("CREATE TABLE gdb_nested (v INTEGER)")
		with Database.transaction():
			block = Database.transaction()
			with block:
				with pytest.raises(RuntimeError, match="this transaction is already active"):
					with block:
						pass
				Database.execute("INSERT INTO gdb_nested VALUES (1)")
			assert Database.in_transaction()
		assert values("SELECT v FROM gdb_nested") == [1]

	def test_begin_uses_the_requested_lock_mode(self, tmp_path):
		"""database.md L295: `BEGIN IMMEDIATE` takes the write lock at once; `DEFERRED` waits for the first write."""
		path = str(tmp_path / "gdb_mode.db")
		Database.configure(path)
		Database.execute("CREATE TABLE gdb_mode (v INTEGER)")
		with contextlib.closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as other:
			with Database.transaction():
				with pytest.raises(sqlite3.OperationalError, match="database is locked"):
					other.execute("BEGIN IMMEDIATE")
			with Database.transaction("DEFERRED"):
				other.execute("BEGIN IMMEDIATE")
				other.execute("ROLLBACK")

	def test_failed_begin_releases_everything(self, tmp_path):
		"""database.md L297, L298, L391: a failed sync `BEGIN` restores foreign keys, pools the connection, and frees the write lock."""
		path = str(tmp_path / "gdb_busy.db")
		Database.configure(path, pragmas={"busy_timeout": 0})
		Database.execute("CREATE TABLE gdb_busy (v INTEGER)")
		with hold_write_lock(path) as other:
			with pytest.raises(DatabaseError, match="database is locked"):
				with Database.transaction(foreign_keys=False):
					pass
			other.execute("ROLLBACK")
		assert not Database._write_lock.locked()  # probed directly: a leaked lock would hang the next write
		assert Database.status()["pooled_txn_connections"] == 1
		with Database.transaction():
			assert Database.pragma("foreign_keys") == 1
			Database.execute("INSERT INTO gdb_busy VALUES (1)")
		assert values("SELECT v FROM gdb_busy") == [1]
		assert Database.status()["open_connections"] == 2

	def test_failed_async_begin_releases_the_gate(self, tmp_path):
		"""database.md L427: a failed async `BEGIN` releases the loop's write gate."""
		path = str(tmp_path / "gdb_abusy.db")
		Database.configure(path, pragmas={"busy_timeout": 0})
		Database.execute("CREATE TABLE gdb_abusy (v INTEGER)")

		async def main():
			with hold_write_lock(path) as other:
				with pytest.raises(DatabaseError, match="database is locked"):
					async with Database.transaction():
						pass
				other.execute("ROLLBACK")
			assert not Database._get_async_lock().locked()  # probed directly: a held gate would block every async write
			await Database.aexecute("INSERT INTO gdb_abusy VALUES (1)")
			async with Database.transaction():
				await Database.aexecute("INSERT INTO gdb_abusy VALUES (2)")
			return await Database.afetchall("SELECT v FROM gdb_abusy ORDER BY v")

		assert [row[0] for row in asyncio.run(main())] == [1, 2]

	def test_exit_of_a_never_entered_transaction_raises_runtime_error(self):
		"""database.md L316: `__exit__`/`__aexit__` without an entry raise `RuntimeError`, not `AttributeError`."""
		with pytest.raises(RuntimeError, match="transaction has not been entered"):
			Database.transaction().__exit__(None, None, None)
		with pytest.raises(RuntimeError, match="transaction has not been entered"):
			asyncio.run(Database.transaction().__aexit__(None, None, None))
		assert not Database.in_transaction()

	def test_object_used_as_root_then_as_nested_block(self):
		"""database.md L348: a root exit forgets its context token, so later nested use of the object leaves `_txn` intact."""
		Database.execute("CREATE TABLE gdb_reuse (v INTEGER)")
		block = Database.transaction()
		with block:
			Database.execute("INSERT INTO gdb_reuse VALUES (1)")
		with Database.transaction():
			with block:
				Database.execute("INSERT INTO gdb_reuse VALUES (2)")
			assert Database.in_transaction()
			Database.execute("INSERT INTO gdb_reuse VALUES (3)")
		assert not Database.in_transaction()
		assert values("SELECT v FROM gdb_reuse ORDER BY v") == [1, 2, 3]

	def test_object_used_as_nested_block_then_as_root(self):
		"""database.md L360 (the behavioural half left open by its timeout kill): a block reused as a root after a nested use commits as a root."""
		Database.execute("CREATE TABLE gdb_reuse_root (v INTEGER)")
		block = Database.transaction()
		with Database.transaction():
			with block:
				Database.execute("INSERT INTO gdb_reuse_root VALUES (1)")
		with block:
			Database.execute("INSERT INTO gdb_reuse_root VALUES (2)")
		assert not Database.in_transaction()
		with Database.transaction():
			Database.execute("INSERT INTO gdb_reuse_root VALUES (3)")
		assert values("SELECT v FROM gdb_reuse_root ORDER BY v") == [1, 2, 3]
		assert Database.status()["pooled_txn_connections"] == 1

	def test_active_async_transaction_cannot_be_reentered(self):
		"""database.md L411: `async with t:` inside `async with t:` raises; the object is reusable afterwards."""
		Database.execute("CREATE TABLE gdb_areuse (v INTEGER)")

		async def main():
			block = Database.transaction()
			async with block:
				with pytest.raises(RuntimeError, match="this transaction is already active"):
					async with block:
						pass
				await Database.aexecute("INSERT INTO gdb_areuse VALUES (1)")
			async with block:
				await Database.aexecute("INSERT INTO gdb_areuse VALUES (2)")

		asyncio.run(main())
		assert values("SELECT v FROM gdb_areuse ORDER BY v") == [1, 2]

	def test_cancelled_root_entry_gives_foreign_keys_back(self, monkeypatch):
		"""database.md L375: a cancelled `foreign_keys=False` root is rolled back before its foreign keys are restored."""
		original = Database._checkout_txn_conn
		entered, proceed = threading.Event(), threading.Event()

		def gated_checkout():
			entered.set()
			proceed.wait(10)  # the worker stays inside the entry until the task has been cancelled
			return original()

		async def main():
			monkeypatch.setattr(Database, "_checkout_txn_conn", gated_checkout)
			entry = asyncio.create_task(Database.transaction(foreign_keys=False).__aenter__())
			assert await asyncio.to_thread(entered.wait, 10)
			entry.cancel()
			with pytest.raises(asyncio.CancelledError):
				await entry
			proceed.set()
			async with Database.transaction():  # waits on the gate until `_abandon` released it; reuses the pooled connection
				return await Database.apragma("foreign_keys"), Database.status()["open_connections"]

		assert asyncio.run(main()) == (1, 1)

	def test_cancelled_nested_entry_leaves_the_root_intact(self, monkeypatch):
		"""database.md L366: a cancelled nested async entry undoes only its savepoint, not the root transaction."""
		Database.execute("CREATE TABLE gdb_cancel (v INTEGER)")
		original_begin, original_abandon = Transaction._begin_nested, Transaction._abandon
		entered, proceed = threading.Event(), threading.Event()

		def gated_begin_nested(self, state):
			entered.set()
			proceed.wait(10)  # the worker stays inside the entry until the task has been cancelled
			return original_begin(self, state)

		async def main():
			abandoned = asyncio.Event()

			def traced_abandon(self, worker):
				try:
					original_abandon(self, worker)
				finally:
					abandoned.set()

			monkeypatch.setattr(Transaction, "_begin_nested", gated_begin_nested)
			monkeypatch.setattr(Transaction, "_abandon", traced_abandon)
			async with Database.transaction():
				await Database.aexecute("INSERT INTO gdb_cancel VALUES (1)")
				entry = asyncio.create_task(Database.transaction().__aenter__())
				assert await asyncio.to_thread(entered.wait, 10)
				entry.cancel()
				with pytest.raises(asyncio.CancelledError):
					await entry
				proceed.set()
				await abandoned.wait()
				await Database.aexecute("INSERT INTO gdb_cancel VALUES (2)")
			return [row[0] for row in await Database.afetchall("SELECT v FROM gdb_cancel ORDER BY v")]

		assert asyncio.run(main()) == [1, 2]


class TestRestoreForeignKeys:
	def test_recorded_foreign_key_setting_is_restored(self):
		"""database.md L480: a `foreign_keys=False` root restores the connection's own setting (`0`), not a hard-coded `1`."""
		Database.configure(":memory:", pragmas={"foreign_keys": 0})
		with Database.transaction(foreign_keys=False):
			assert Database.pragma("foreign_keys") == 0
		with Database.transaction():  # the pooled connection of the block above
			assert Database.pragma("foreign_keys") == 0
		assert Database.status()["pooled_txn_connections"] == 1


class TestErrorTranslator:
	def test_translated_errors_keep_the_sqlite_error_as_cause(self):
		"""database.md L498: `IntegrityError.__cause__` is the original `sqlite3.IntegrityError`."""
		Database.execute("CREATE TABLE gdb_unique (v INTEGER UNIQUE)")
		Database.execute("INSERT INTO gdb_unique VALUES (1)")
		with pytest.raises(IntegrityError, match="UNIQUE constraint failed") as caught:
			with Database.transaction():
				Database.execute("INSERT INTO gdb_unique VALUES (1)")
		cause = caught.value.__cause__
		assert type(cause) is sqlite3.IntegrityError and cause.sqlite_errorname == "SQLITE_CONSTRAINT_UNIQUE"
		with pytest.raises(DatabaseError, match="no such table") as caught:
			Database.fetchall("SELECT * FROM gdb_missing")
		assert type(caught.value.__cause__) is sqlite3.OperationalError
		assert values("SELECT v FROM gdb_unique") == [1]


class TestDatabaseRepr:
	def test_repr_inside_a_scope_shows_the_scoped_path(self):
		"""database.md L514: inside a scope, `repr(Database)` shows the scoped binding's path."""
		Database.configure(":memory:")
		global_path = Database.status()["db_path"]
		with Database.using(":memory:"):
			scoped_path = Database.status()["db_path"]
			assert repr(Database) == f"<Database path={scoped_path!r} scoped=True>"
		assert scoped_path != global_path
		assert repr(Database) == f"<Database path={global_path!r} scoped=False>"

	def test_unconfigured_database_uses_the_lazy_default_binding(self, tmp_path, monkeypatch):
		"""database.md L515, L607: before any configuration the repr says `<unconfigured>`, and first use binds `OBELE_DATABASE` lazily."""
		path = str(tmp_path / "gdb_lazy.db")
		monkeypatch.setenv("OBELE_DATABASE", path)
		monkeypatch.setattr(Database, "_global_binding", None)  # the state of a process that never called configure()
		assert repr(Database) == "<Database path='<unconfigured>' scoped=False>"
		assert Database.status()["db_path"] == path
		assert repr(Database) == f"<Database path={path!r} scoped=False>"
		Database.execute("CREATE TABLE gdb_lazy (v INTEGER)")
		assert os.path.exists(path) and Database.tables() == ["gdb_lazy"]
		Database.close_all()  # close the lazy binding before monkeypatch restores the fixture's


# --------------------------------------------------------------------------- Database configuration


class TestDatabaseClassState:
	def test_lock_of_a_closed_uncontended_loop_is_dropped(self):
		"""database.md L545: the per-loop lock registry holds its loops weakly, so a finished loop's entry disappears."""

		async def write():
			await Database.aexecute("CREATE TABLE gdb_loop (v INTEGER)")
			return asyncio.get_running_loop() in Database._async_locks

		assert asyncio.run(write())
		gc.collect()
		assert [loop for loop in Database._async_locks if loop.is_closed()] == []


class TestConfigure:
	def test_reconfiguring_closes_the_previous_binding(self):
		"""database.md L563: `configure` closes the previous binding's connections, so its shared memory database is freed."""
		uri = "file:gdb_reconfigured?mode=memory&cache=shared"
		Database.configure(uri)
		Database.execute("CREATE TABLE gdb_old (v INTEGER)")
		assert Database.status()["open_connections"] == 1
		Database.configure(uri)
		assert Database.tables() == []
		assert Database.status()["open_connections"] == 1

	def test_configure_without_a_path_uses_the_environment(self, tmp_path, monkeypatch):
		"""database.md L561: `configure()` binds `OBELE_DATABASE`."""
		path = str(tmp_path / "gdb_env.db")
		monkeypatch.setenv("OBELE_DATABASE", path)
		Database.configure()
		assert Database.current_config() == (path, {})
		Database.execute("CREATE TABLE gdb_env (v INTEGER)")
		assert os.path.exists(path)

	def test_using_without_a_path_uses_the_environment(self, tmp_path, monkeypatch):
		"""database.md L576: `using()` scopes `OBELE_DATABASE`."""
		path = str(tmp_path / "gdb_env_scope.db")
		monkeypatch.setenv("OBELE_DATABASE", path)
		with Database.using():
			status = Database.status()
			assert (status["db_path"], status["scoped"]) == (path, True)
			Database.execute("CREATE TABLE gdb_env_scope (v INTEGER)")
		assert os.path.exists(path)
		assert Database.status()["db_path"] == "file::memory:?cache=shared"

	def test_current_config_returns_a_copy_of_the_pragmas(self):
		"""database.md L596: mutating the dict `current_config` returns does not change the binding."""
		Database.configure("file::memory:?cache=shared", pragmas={"cache_size": -4000})
		path, pragmas = Database.current_config()
		assert (path, pragmas) == ("file::memory:?cache=shared", {"cache_size": -4000})
		pragmas["cache_size"] = 1
		pragmas["x"] = 1
		assert Database.current_config()[1] == {"cache_size": -4000}
		assert Database.pragma("cache_size") == -4000


class TestQueryLogging:
	def test_slow_queries_are_logged_as_warnings(self, caplog):
		"""database.md L566, L753, L758: `slow_query_threshold` alone makes slow statements log a WARNING (and no DEBUG line)."""
		Database.configure("file::memory:?cache=shared", slow_query_threshold=1e-9)
		with caplog.at_level(logging.DEBUG, logger="obele"):
			Database.execute("CREATE TABLE gdb_slow (v INTEGER)")
		records = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "obele"]
		assert len(records) == 1
		assert records[0][0] == "WARNING"
		assert re.fullmatch(r"SLOW QUERY \[\d+\.\d{4}s > 0\.0000s\]: CREATE TABLE gdb_slow \(v INTEGER\) \| params=None", records[0][1])

	def test_fast_queries_are_not_logged(self, caplog):
		"""database.md L758 (other outcome): a statement under the threshold logs nothing."""
		Database.configure("file::memory:?cache=shared", slow_query_threshold=3600.0)
		with caplog.at_level(logging.DEBUG, logger="obele"):
			Database.execute("CREATE TABLE gdb_fast (v INTEGER)")
		assert [r for r in caplog.records if r.name == "obele"] == []


# --------------------------------------------------------------------------- connections and the pool


class TestNewConnection:
	def test_connect_failure_raises_database_error(self, tmp_path):
		"""database.md L626: a failing `sqlite3.connect` surfaces as `DatabaseError` chained to the sqlite3 error."""
		missing = str(tmp_path / "gdb_missing_dir" / "gdb.db")
		Database.configure(missing)
		with pytest.raises(DatabaseError, match="Could not connect to") as caught:
			Database.fetch_value("SELECT 1")
		assert isinstance(caught.value.__cause__, sqlite3.OperationalError)

	def test_standard_and_custom_pragmas_are_applied(self, tmp_path):
		"""database.md L629, L634, L637: file databases get WAL and `synchronous=NORMAL`; every connection gets `busy_timeout` and the custom pragmas."""
		names = ("foreign_keys", "busy_timeout", "cache_size", "journal_mode", "synchronous")
		with Database.using(str(tmp_path / "gdb_pragmas.db"), pragmas={"cache_size": -4000}):
			assert [Database.pragma(name) for name in names] == [1, 5000, -4000, "wal", 1]
			with Database.transaction():  # transaction connections are configured the same way
				assert [Database.pragma(name) for name in names] == [1, 5000, -4000, "wal", 1]
		with Database.using(":memory:"):
			assert [Database.pragma(name) for name in names] == [1, 5000, -8000, "memory", 2]


class TestTransactionPool:
	def test_sequential_transactions_reuse_one_pooled_connection(self):
		"""database.md L664: a transaction takes the pooled connection instead of opening another."""
		Database.configure(":memory:")
		with Database.transaction():
			Database.execute("CREATE TABLE gdb_pool (v INTEGER)")
		for v in (1, 2):
			with Database.transaction():
				Database.execute("INSERT INTO gdb_pool VALUES (?)", [v])
		status = Database.status()
		assert (status["open_connections"], status["pooled_txn_connections"]) == (1, 1)
		assert values("SELECT v FROM gdb_pool ORDER BY v") == [1, 2]

	def test_pool_keeps_at_most_two_idle_connections(self):
		"""database.md L684: with three roots open at once (two loops, one sync), the third returned connection is closed."""
		Database.configure(":memory:")
		release = threading.Event()
		entered = [threading.Event(), threading.Event()]
		errors = []

		def async_root(flag):
			async def hold():
				async with Database.transaction("DEFERRED"):
					flag.set()
					await asyncio.to_thread(release.wait, 10)

			try:
				asyncio.run(hold())
			except BaseException as exc:
				errors.append(exc)

		threads = [threading.Thread(target=async_root, args=(flag,)) for flag in entered]
		for thread in threads:
			thread.start()
		try:
			assert all(flag.wait(10) for flag in entered)
			with Database.transaction("DEFERRED"):
				assert Database.status()["open_connections"] == 3
				release.set()
				for thread in threads:
					thread.join(10)
		finally:
			release.set()
		assert errors == [] and not any(thread.is_alive() for thread in threads)
		status = Database.status()
		assert (status["pooled_txn_connections"], status["open_connections"]) == (2, 2)

	def test_released_connection_with_an_open_transaction_is_rolled_back_and_pooled(self, tmp_path):
		"""`_release_txn_conn` discards a transaction left open and pools the now-clean connection."""
		Database.configure(str(tmp_path / "gdb_left_open.db"))
		Database.execute("CREATE TABLE gdb_left_open (v INTEGER)")
		conn = Database._checkout_txn_conn()
		conn.execute("BEGIN IMMEDIATE")
		conn.execute("INSERT INTO gdb_left_open VALUES (1)")
		Database._release_txn_conn(conn)
		assert not conn.in_transaction
		assert Database._binding().txn_pool == [conn]
		assert values("SELECT v FROM gdb_left_open") == []

	def test_released_connection_whose_rollback_fails_is_closed_not_pooled(self, tmp_path):
		"""`_release_txn_conn` never pools a connection that is still inside a transaction."""
		path = str(tmp_path / "gdb_stuck.db")
		Database.configure(path)
		Database.execute("CREATE TABLE gdb_stuck (v INTEGER)")

		class StuckConnection(sqlite3.Connection):
			def execute(self, sql, *args):
				if sql == "ROLLBACK":
					raise sqlite3.OperationalError("simulated rollback failure")
				return super().execute(sql, *args)

		conn = sqlite3.connect(path, factory=StuckConnection, isolation_level=None, check_same_thread=False)
		binding = Database._binding()
		binding.owned.append(conn)
		conn.execute("BEGIN IMMEDIATE")
		conn.execute("INSERT INTO gdb_stuck VALUES (1)")
		Database._release_txn_conn(conn)
		assert conn not in binding.txn_pool and conn not in binding.owned
		with pytest.raises(sqlite3.ProgrammingError):
			conn.in_transaction  # noqa: B018 - closed connections raise on access
		assert values("SELECT v FROM gdb_stuck") == []  # closing rolled the write back


class TestClose:
	def test_close_on_a_thread_without_a_connection(self):
		"""database.md L716: `close()` skips bindings the calling thread never connected to."""
		Database.configure(":memory:")
		Database.close()
		Database.execute("CREATE TABLE gdb_close (v INTEGER)")
		run_in_thread(Database.close)
		Database.close()
		Database.close()
		assert Database.status()["open_connections"] == 0
		assert Database.tables() == ["gdb_close"]


# --------------------------------------------------------------------------- statements


class TestRun:
	def test_returning_rows_inside_an_async_transaction(self):
		"""database.md L770: `aexecute ... RETURNING` inside a transaction returns its rows."""
		Database.execute("CREATE TABLE gdb_ret (id INTEGER PRIMARY KEY, v INTEGER)")

		async def main():
			async with Database.transaction():
				result = await Database.aexecute("INSERT INTO gdb_ret (v) VALUES (7) RETURNING id, v")
			return [tuple(row) for row in result.rows], result.rowcount

		assert asyncio.run(main()) == ([(1, 7)], 1)
		assert values("SELECT v FROM gdb_ret") == [7]


class TestExecutemany:
	def test_executemany_joins_an_async_transaction(self):
		"""database.md L796, L867: `aexecutemany` inside an async transaction runs in it and reports its row count."""
		Database.execute("CREATE TABLE gdb_many (v INTEGER)")

		async def main():
			async with Database.transaction():
				await Database.aexecute("INSERT INTO gdb_many VALUES (0)")
				result = await Database.aexecutemany("INSERT INTO gdb_many VALUES (?)", [[1], [2]])
			with pytest.raises(RuntimeError):
				async with Database.transaction():
					await Database.aexecutemany("INSERT INTO gdb_many VALUES (?)", [[8], [9]])
					raise RuntimeError("roll back")
			autocommit = await Database.aexecutemany("INSERT INTO gdb_many VALUES (?)", [[3], [4]])
			return result.rowcount, autocommit.rowcount

		assert asyncio.run(main()) == (2, 2)
		assert values("SELECT v FROM gdb_many ORDER BY v") == [0, 1, 2, 3, 4]

	def test_executemany_joins_a_sync_transaction(self):
		"""database.md L796: sync `executemany` inside a transaction uses it (no second write lock, so no deadlock)."""
		Database.execute("CREATE TABLE gdb_smany (v INTEGER)")

		def body():
			with pytest.raises(RuntimeError):
				with Database.transaction():
					Database.executemany("INSERT INTO gdb_smany VALUES (?)", [[1], [2]])
					raise RuntimeError("roll back")
			with Database.transaction():
				Database.executemany("INSERT INTO gdb_smany VALUES (?)", [[3], [4]])
			return values("SELECT v FROM gdb_smany ORDER BY v")

		assert run_in_thread(body) == [3, 4]


class TestAutocommitWriteLock:
	@pytest.mark.parametrize(
		"write",
		[
			lambda: Database.execute("INSERT INTO gdb_race VALUES (2)"),
			lambda: Database.executemany("INSERT INTO gdb_race VALUES (?)", [[2], [3]]),
			lambda: Database.execute_script("INSERT INTO gdb_race VALUES (2); INSERT INTO gdb_race VALUES (3);"),
		],
		ids=["execute", "executemany", "execute_script"],
	)
	def test_autocommit_write_waits_for_an_open_sync_transaction(self, monkeypatch, write):
		"""database.md L800, L819: autocommit writes take the write lock, so they wait for another thread's open transaction (Harness A)."""
		Database.execute("CREATE TABLE gdb_race (v INTEGER)")
		probe = ProbeLock(threading.current_thread())
		monkeypatch.setattr(Database, "_write_lock", probe)
		inside = threading.Event()

		def holder():
			with Database.transaction():
				Database.execute("INSERT INTO gdb_race VALUES (1)")
				inside.set()
				probe.requested.wait(10)  # stay open until the main thread asks for the write lock

		thread = threading.Thread(target=holder)
		thread.start()
		try:
			assert inside.wait(10)
			write()
		finally:
			probe.requested.set()
			thread.join(10)
		assert not thread.is_alive() and not probe.locked()
		assert values("SELECT v FROM gdb_race ORDER BY v")[:2] == [1, 2]


# --------------------------------------------------------------------------- pragmas and maintenance


class TestPragma:
	def test_reading_a_pragma_validates_its_name(self):
		"""database.md L903: an unsafe pragma name raises `ValueError` before any SQL runs."""
		Database.execute("CREATE TABLE gdb_pragma (v INTEGER)")
		with pytest.raises(ValueError, match="pragma name must be a valid SQLite identifier"):
			Database.pragma("foreign_keys; DROP TABLE gdb_pragma")
		assert "gdb_pragma" in Database.tables()

	def test_setting_a_pragma_returns_the_value(self):
		"""database.md L905: `pragma(name, value)` returns `value`."""
		assert Database.pragma("cache_size", -4000) == -4000
		assert Database.pragma("foreign_keys", False) is False
		assert Database.pragma("foreign_keys") == 0


class TestMaintenance:
	def test_optimize_runs_the_optimize_pragma(self, caplog):
		"""database.md L917: `optimize`/`aoptimize` issue `PRAGMA optimize`."""
		Database.configure("file::memory:?cache=shared", log_queries=True)
		Database.execute("CREATE TABLE gdb_opt (v INTEGER)")
		with caplog.at_level(logging.DEBUG, logger="obele"):
			Database.optimize()
			asyncio.run(Database.aoptimize())
		statements = [r.getMessage() for r in caplog.records if r.name == "obele" and r.getMessage().startswith("SQL [")]
		assert [re.sub(r"^SQL \[\d+\.\d{4}s\]: ", "", message) for message in statements] == ["PRAGMA optimize | params=None"] * 2

	def test_vacuum_inside_an_async_transaction_is_refused(self):
		"""database.md L927: `avacuum` inside a transaction raises the documented `DatabaseError`."""
		Database.execute("CREATE TABLE gdb_avac (v INTEGER)")

		async def main():
			async with Database.transaction():
				await Database.aexecute("INSERT INTO gdb_avac VALUES (1)")
				with pytest.raises(DatabaseError, match=r"vacuum\(\) cannot run inside a transaction"):
					await Database.avacuum()

		asyncio.run(main())
		assert values("SELECT v FROM gdb_avac") == [1]

	def test_vacuum_inside_a_sync_transaction_is_refused(self):
		"""database.md L927: `vacuum` inside a sync transaction raises instead of waiting for its own write lock."""
		Database.execute("CREATE TABLE gdb_svac (v INTEGER)")

		def body():
			with Database.transaction():
				Database.execute("INSERT INTO gdb_svac VALUES (1)")
				with pytest.raises(DatabaseError, match=r"vacuum\(\) cannot run inside a transaction"):
					Database.vacuum()
			return values("SELECT v FROM gdb_svac")

		assert run_in_thread(body) == [1]

	def test_vacuum_reclaims_free_pages(self, tmp_path):
		"""database.md L930: `vacuum`/`avacuum` rebuild the file, so the free-page list is emptied."""
		Database.configure(str(tmp_path / "gdb_vacuum.db"))
		Database.execute("CREATE TABLE gdb_vac (v TEXT)")
		Database.executemany("INSERT INTO gdb_vac VALUES (?)", [["x" * 500] for _ in range(400)])
		Database.execute("DELETE FROM gdb_vac")
		assert Database.pragma("freelist_count") > 0
		Database.vacuum()
		assert Database.pragma("freelist_count") == 0
		Database.executemany("INSERT INTO gdb_vac VALUES (?)", [["y" * 500] for _ in range(400)])
		Database.execute("DELETE FROM gdb_vac")
		assert Database.pragma("freelist_count") > 0
		asyncio.run(Database.avacuum())
		assert Database.pragma("freelist_count") == 0

	def test_tables_hides_internal_tables(self):
		"""database.md L950: `sqlite_sequence` (created by `AUTOINCREMENT`) is not listed."""
		Database.configure(":memory:")
		Database.execute("CREATE TABLE gdb_auto (id INTEGER PRIMARY KEY AUTOINCREMENT, v INTEGER)")
		Database.execute("INSERT INTO gdb_auto (v) VALUES (1)")
		assert "sqlite_sequence" in values("SELECT name FROM sqlite_master WHERE type = 'table'")
		assert Database.tables() == ["gdb_auto"]

	def test_backup_closes_the_target(self, tmp_path):
		"""database.md L966: `backup` closes its target connection, so the file can be removed at once."""
		Database.execute("CREATE TABLE gdb_backup (v INTEGER)")
		Database.execute("INSERT INTO gdb_backup VALUES (1)")
		target = tmp_path / "gdb_backup.db"
		gc.collect()
		with warnings.catch_warnings(record=True) as caught:
			warnings.simplefilter("always", ResourceWarning)
			Database.backup(str(target))
			gc.collect()
		assert [str(w.message) for w in caught if issubclass(w.category, ResourceWarning)] == []
		with contextlib.closing(sqlite3.connect(target)) as copy:
			assert copy.execute("SELECT v FROM gdb_backup").fetchall() == [(1,)]
		os.remove(target)  # on Windows an open handle makes this fail
		assert not target.exists()

	def test_async_twins_of_configure_backup_and_close_all(self, tmp_path):
		"""database.md L571, L735, L971: `aconfigure`, `abackup`, and `aclose_all` forward to their sync versions."""
		target = tmp_path / "gdb_abackup.db"
		remaining = []

		async def main():
			await Database.aconfigure(":memory:")
			await Database.aexecute("CREATE TABLE gdb_twins (v INTEGER)")
			await Database.aexecute("INSERT INTO gdb_twins VALUES (1)")
			await Database.abackup(str(target), pages=1, progress=lambda status, left, total: remaining.append(left))
			assert Database.status()["open_connections"] >= 1
			await Database.aclose_all()

		asyncio.run(main())
		assert remaining and remaining[-1] == 0
		status = Database.status()
		assert status["db_path"].startswith("file:obele_mem_") and status["open_connections"] == 0
		assert Database.tables() == []  # the anchor was closed too, so the memory database is gone
		with contextlib.closing(sqlite3.connect(target)) as copy:
			assert copy.execute("SELECT v FROM gdb_twins").fetchall() == [(1,)]


def _open_transactions():
	"""Connections of the global binding that are inside a transaction (closed ones count as not)."""
	binding = Database._global_binding
	found = []
	for conn in (*binding.owned, *binding.txn_pool):
		with contextlib.suppress(sqlite3.ProgrammingError):
			if conn.in_transaction:
				found.append(conn)
	return found


def _deferred_fk_tables():
	"""A child table whose foreign key is checked only at COMMIT, so a bad row makes COMMIT fail."""
	Database.execute_script(
		"CREATE TABLE gdb_parent (id INTEGER PRIMARY KEY);"
		"CREATE TABLE gdb_child (parent INTEGER REFERENCES gdb_parent(id) DEFERRABLE INITIALLY DEFERRED);"
	)


class TestRound3Transactions:
	def test_nested_block_exiting_after_its_root_is_reported(self):
		"""database.md L321, L332: a nested exit after the root must report the order, not IndexError or a SQLite error."""
		root, nested = Database.transaction(), Database.transaction()
		root.__enter__()
		nested.__enter__()
		root.__exit__(None, None, None)
		with pytest.raises(DatabaseError, match="not the innermost open savepoint"):
			nested.__exit__(None, None, None)

	def test_failed_commit_leaves_no_open_transaction(self):
		"""database.md L337: a COMMIT that fails is rolled back before the connection returns to the pool."""
		_deferred_fk_tables()
		with pytest.raises(IntegrityError), Database.transaction():
			Database.execute("INSERT INTO gdb_child VALUES (99)")
		assert not Database.in_transaction() and _open_transactions() == []
		with Database.transaction():
			Database.execute("INSERT INTO gdb_parent VALUES (1)")
		assert Database.fetch_value("SELECT count(*) FROM gdb_parent") == 1

	def test_failed_async_commit_restores_the_context_and_frees_the_gate(self):
		"""database.md L451, L452: after an async COMMIT fails, the task is out of the transaction and the gate is free."""
		_deferred_fk_tables()

		async def main():
			with pytest.raises(IntegrityError):
				async with Database.transaction():
					await Database.aexecute("INSERT INTO gdb_child VALUES (99)")
			return Database.in_transaction(), Database._get_async_lock().locked()

		assert asyncio.run(main()) == (False, False)
		assert _open_transactions() == []

	def test_cancelled_commit_restores_the_context_at_once(self, monkeypatch):
		"""database.md L444: a task cancelled while its COMMIT runs is out of the transaction when it sees the cancel."""
		committing, proceed = threading.Event(), threading.Event()
		original = Transaction._finish

		def held_finish(self, exc_type):
			committing.set()
			proceed.wait(10)
			original(self, exc_type)

		monkeypatch.setattr(Transaction, "_finish", held_finish)
		Database.execute("CREATE TABLE gdb_cancel_commit (v INTEGER)")
		seen = {}

		async def main():
			async def writer():
				try:
					async with Database.transaction():
						await Database.aexecute("INSERT INTO gdb_cancel_commit VALUES (1)")
				except asyncio.CancelledError:
					seen["in_transaction"] = Database.in_transaction()
					raise

			task = asyncio.create_task(writer())
			await asyncio.to_thread(committing.wait, 10)
			task.cancel()
			with contextlib.suppress(asyncio.CancelledError):
				await task
			proceed.set()
			for _ in range(200):  # the worker finishes and releases the gate from its done callback
				if not Database._get_async_lock().locked():
					break
				await asyncio.sleep(0.01)
			return Database._get_async_lock().locked()

		assert asyncio.run(main()) is False
		assert seen == {"in_transaction": False}
		assert Database.fetch_value("SELECT count(*) FROM gdb_cancel_commit") == 1

	def test_async_transaction_uses_the_scoped_database(self, tmp_path):
		"""database.md L465: the worker that opens an async transaction sees the caller's `Database.using(...)` scope."""
		scoped = tmp_path / "gdb_scoped.db"

		async def main():
			with Database.using(str(scoped)):
				await Database.aexecute("CREATE TABLE gdb_scoped (v INTEGER)")
				async with Database.transaction():
					await Database.aexecute("INSERT INTO gdb_scoped VALUES (1)")

		asyncio.run(main())
		assert "gdb_scoped" not in Database.tables()
		with contextlib.closing(sqlite3.connect(scoped)) as conn:
			assert conn.execute("SELECT v FROM gdb_scoped").fetchall() == [(1,)]
