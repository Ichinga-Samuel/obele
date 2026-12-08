"""Regression tests for the connection and transaction fixes made for the 2.0.0 release.

Every test here failed before its fix.  Thread and task orderings are forced with events or with
small spies placed on the object under test; no test relies on a sleep for its result.
"""

import asyncio
import contextlib
import contextvars
import functools
import gc
import os
import sqlite3
import threading
import warnings

import pytest
from obele import Database, DatabaseError

ENDED = "has already ended"


@pytest.fixture(autouse=True)
def no_leaked_write_lock():
	"""A failing test must not leave the process write lock held and hang the rest of the suite."""
	yield
	if Database._write_lock.locked():
		Database._write_lock.release()


def run_in_thread(fn, timeout=10.0):
	"""Run `fn` in a thread that has finished when this returns; re-raise its exception."""
	outcome = {}

	def target():
		try:
			outcome["value"] = fn()
		except BaseException as exc:
			outcome["error"] = exc

	thread = threading.Thread(target=target, daemon=True)
	thread.start()
	thread.join(timeout)
	assert not thread.is_alive(), "the thread did not finish (deadlock)"
	if "error" in outcome:
		raise outcome["error"]
	return outcome.get("value")


def is_open(conn):
	"""Whether `conn` can still run a statement."""
	try:
		conn.execute("SELECT 1")
	except sqlite3.ProgrammingError:
		return False
	return True


def refuse_progress(status, remaining, total):
	"""Backup progress callback: fails the test, and ends the retry loop `backup()` used to spin in forever."""
	raise AssertionError("backup() started copying inside a transaction")


# --------------------------------------------------------------------------- ended transactions refuse statements


class TestEndedTransaction:
	async def test_statement_issued_after_a_cancelled_transaction_is_refused(self):
		"""A worker thread that outlives its cancelled transaction must not commit its remaining statements."""
		Database.execute("CREATE TABLE rdb_cancel (v INTEGER)")
		loop = asyncio.get_running_loop()
		rolled_back, finished = threading.Event(), threading.Event()
		outcome = []

		def two_statements():
			try:
				Database.execute("INSERT INTO rdb_cancel VALUES (1)")
				loop.call_soon_threadsafe(request.cancel)  # the request times out between the two statements
				rolled_back.wait(5)
				Database.execute("INSERT INTO rdb_cancel VALUES (2)")
				outcome.append("the second statement ran")
			except DatabaseError as exc:
				outcome.append(str(exc))
			finally:
				finished.set()

		async def handler():
			async with Database.transaction():
				await asyncio.to_thread(two_statements)

		request = asyncio.create_task(handler())
		with pytest.raises(asyncio.CancelledError):
			await request
		rolled_back.set()
		assert await asyncio.to_thread(finished.wait, 5)
		assert ENDED in outcome[0]
		assert await Database.afetchall("SELECT v FROM rdb_cancel") == []

	async def test_task_that_outlives_its_transaction_is_refused(self):
		"""A task started inside a block keeps the block's context; after the block it must not reach the pooled connection."""
		Database.execute("CREATE TABLE rdb_stale (v INTEGER)")
		go = asyncio.Event()

		async def background():
			await go.wait()
			errors = []
			try:
				await Database.aexecute("INSERT INTO rdb_stale VALUES (1)")
			except DatabaseError as exc:
				errors.append(str(exc))
			try:
				async with Database.transaction():  # used to open a SAVEPOINT on the pooled connection
					pass
			except DatabaseError as exc:
				errors.append(str(exc))
			return errors

		async with Database.transaction():
			task = asyncio.create_task(background())
		go.set()
		errors = await task
		assert len(errors) == 2 and all(ENDED in error for error in errors)
		assert await Database.afetchall("SELECT v FROM rdb_stale") == []
		assert not any(conn.in_transaction for conn in Database._binding().txn_pool)
		async with Database.transaction():  # the pooled connection is clean
			await Database.aexecute("INSERT INTO rdb_stale VALUES (2)")
		assert [row["v"] for row in await Database.afetchall("SELECT v FROM rdb_stale")] == [2]

	def test_savepoint_opened_while_the_root_commits_is_not_released_on_the_pooled_connection(self):
		"""A nested block that slips in while the root block ends must not touch the connection when it exits."""
		Database.execute("CREATE TABLE rdb_late (v INTEGER)")
		root_is_ending = threading.Event()

		class Savepoints(list):
			def clear(self):
				super().clear()
				root_is_ending.set()

		root, nested = Database.transaction(), Database.transaction()
		context = contextvars.copy_context()
		context.run(root.__enter__)
		state = context.run(Database._txn.get)
		state.open_savepoints = Savepoints()
		inherited = context.run(contextvars.copy_context)  # what a task or thread started inside the block sees
		holding, entered, proceed, done = (threading.Event() for _ in range(4))
		outcome = []

		def sibling():
			with state.lock:  # a statement of the sibling is in flight while the root block starts to exit
				holding.set()
				root_is_ending.wait(5)
				inherited.run(nested.__enter__)
			entered.set()
			proceed.wait(5)
			try:
				inherited.run(nested.__exit__, RuntimeError, RuntimeError("sibling failed"), None)
				outcome.append("the savepoint exit ran on the connection")
			except DatabaseError as exc:
				outcome.append(str(exc))
			finally:
				done.set()

		thread = threading.Thread(target=sibling, daemon=True)
		thread.start()
		assert holding.wait(5)
		run_in_thread(lambda: context.run(root.__exit__, None, None, None))
		assert entered.wait(5)
		try:
			with Database.transaction() as reused:  # an unrelated transaction gets the pooled connection
				assert reused is state.conn
				with Database.transaction():
					Database.execute("INSERT INTO rdb_late VALUES (42)")
					proceed.set()
					assert done.wait(5)
		finally:
			proceed.set()
			thread.join(5)
		assert ENDED in outcome[0]
		assert [row["v"] for row in Database.fetchall("SELECT v FROM rdb_late")] == [42]

	def test_registry_of_active_transactions_is_emptied_on_every_exit(self):
		"""The connection-to-transaction registry holds a root block exactly while it has its connection."""
		from obele.orm import database

		registry = database._active_txns
		with Database.transaction() as conn:
			assert registry[conn] is Database._txn.get()
			with Database.transaction():
				assert len(registry) == 1
		assert not registry
		with pytest.raises(RuntimeError), Database.transaction():
			raise RuntimeError("roll back")
		assert not registry
		Database._binding().txn_pool[-1].close()  # the next BEGIN fails on this pooled connection
		with pytest.raises(DatabaseError), Database.transaction():
			pass
		assert not registry
		assert not Database._write_lock.locked()


# --------------------------------------------------------------------------- blocks left from another context


class TestExitInAnotherContext:
	def test_sync_block_exited_in_another_context_releases_the_write_lock(self):
		"""`__enter__` and `__exit__` run through separate context copies: no ValueError, nothing stays locked."""
		Database.execute("CREATE TABLE rdb_ctx (v INTEGER)")
		block = Database.transaction()
		contextvars.copy_context().run(block.__enter__)
		contextvars.copy_context().run(block.__exit__, None, None, None)
		assert not Database._write_lock.locked()
		assert not Database.in_transaction()
		run_in_thread(lambda: Database.execute("INSERT INTO rdb_ctx VALUES (1)"))
		assert Database.fetch_value("SELECT COUNT(*) FROM rdb_ctx") == 1

	async def test_async_generator_closed_by_another_task_releases_the_write_gate(self):
		"""A generator suspended inside a transaction is closed by another task, as the event loop does."""
		Database.execute("CREATE TABLE rdb_stream (v INTEGER)")

		async def stream():
			async with Database.transaction("DEFERRED"):
				yield 1
				yield 2

		generator = stream()

		async def first():
			return await generator.__anext__()

		assert await asyncio.create_task(first()) == 1
		await asyncio.create_task(generator.aclose())
		assert not Database._get_async_lock().locked()
		await asyncio.wait_for(Database.aexecute("INSERT INTO rdb_stream VALUES (1)"), 5)
		assert await Database.afetch_value("SELECT COUNT(*) FROM rdb_stream") == 1

	def test_connection_returns_to_the_pool_of_the_database_it_came_from(self):
		"""A block exited where another database is active still hands its connection back to its own database."""
		scope = Database.using(":memory:")
		context = contextvars.copy_context()
		context.run(scope.__enter__)
		try:
			block = Database.transaction()
			conn = context.run(block.__enter__)
			block.__exit__(None, None, None)  # here the global database is the active one
			assert scope.binding.txn_pool == [conn]
			assert conn not in Database._binding().txn_pool
			assert not conn.in_transaction
		finally:
			context.run(scope.__exit__, None, None, None)


# --------------------------------------------------------------------------- connection lifetime


class TestConnectionLifetime:
	def test_connection_of_an_exited_thread_is_closed(self):
		"""Each short-lived thread used to leave its connection open in the binding until `close_all()`."""
		Database.fetchall("SELECT 1")
		before = Database.status()["open_connections"]
		connections = []

		def work():
			connections.append(Database._connection())
			return Database.fetch_value("SELECT 1")

		for _ in range(3):
			assert run_in_thread(work) == 1
		assert Database.status()["open_connections"] == before
		assert not any(is_open(conn) for conn in connections)
		assert Database.fetch_value("SELECT 2") == 2  # this thread's connection is untouched

	def test_thread_exit_after_close_all_and_after_close_is_harmless(self):
		"""The thread-exit cleanup tolerates a connection that `close()` or `close_all()` already closed."""
		opened, closed = threading.Event(), threading.Event()

		def closed_by_close_all():
			Database.fetchall("SELECT 1")
			opened.set()
			closed.wait(5)

		thread = threading.Thread(target=closed_by_close_all, daemon=True)
		thread.start()
		assert opened.wait(5)
		Database.close_all()
		closed.set()
		thread.join(5)

		def closed_by_itself():
			Database.fetchall("SELECT 1")
			Database.close()
			return Database.fetch_value("SELECT 3")  # opens a second connection; the first cleanup must not touch it

		assert run_in_thread(closed_by_itself) == 3
		assert Database.status()["open_connections"] == 0
		assert Database.fetch_value("SELECT 4") == 4

	def test_close_all_closes_a_transaction_connection_under_the_transaction_lock(self):
		"""Closing a checked-out connection while another thread runs a statement on it crashed the interpreter."""
		open_when_locked = []
		with pytest.raises(DatabaseError, match="closed database"), Database.transaction() as conn:
			state = Database._txn.get()
			real = state.lock

			class SpyLock:
				def __enter__(self):
					real.acquire()
					open_when_locked.append(is_open(conn))

				def __exit__(self, *exc):
					real.release()

			state.lock = SpyLock()
			try:
				Database.close_all()
			finally:
				state.lock = real
			assert not is_open(conn)
			with pytest.raises(DatabaseError, match="closed database"):
				Database.execute("SELECT 1")
			# leaving the block: COMMIT fails cleanly on the closed connection
		assert open_when_locked == [True]
		assert not Database._write_lock.locked()
		assert not Database.in_transaction()

	def test_close_all_forgets_cached_thread_connections_before_closing_them(self, monkeypatch):
		"""A thread whose statement is running during `close_all()` must not start its next one on that connection."""
		cached_while_closing = []

		class SpyConnection(sqlite3.Connection):
			def close(self):
				cached_while_closing.append(getattr(Database._binding().local, "conn", None))
				super().close()

		monkeypatch.setattr(sqlite3, "connect", functools.partial(sqlite3.connect, factory=SpyConnection))
		Database.configure(":memory:")
		conn = Database._connection()
		assert Database._binding().local.conn is conn
		Database.close_all()
		assert not is_open(conn)
		assert cached_while_closing and all(cached is None for cached in cached_while_closing)

	def test_unusable_database_file_raises_database_error_and_leaks_no_connection(self, tmp_path):
		"""A setup PRAGMA that fails closes the half-configured connection and reports an ORM error everywhere."""
		bad = tmp_path / "rdb_not_a_database.db"
		bad.write_bytes(b"this is not an SQLite database file, only text. " * 50)
		Database.configure(str(bad))
		gc.collect()
		with warnings.catch_warnings(record=True) as caught:
			warnings.simplefilter("always", ResourceWarning)
			with pytest.raises(DatabaseError, match="not a database"):
				Database.fetchall("SELECT 1")
			with pytest.raises(DatabaseError, match="not a database"), Database.transaction():
				pass
			gc.collect()
		assert [str(w.message) for w in caught if issubclass(w.category, ResourceWarning)] == []
		assert not Database._write_lock.locked()
		assert Database.status()["open_connections"] == 0
		os.remove(bad)  # on Windows an open handle makes this fail


# --------------------------------------------------------------------------- operations refused inside a transaction


class TestRefusedInsideTransaction:
	def test_using_inside_an_open_transaction_is_refused(self, tmp_path):
		"""The scope was ignored by every statement in the block: rows meant for it went to the transaction's database."""
		Database.execute("CREATE TABLE rdb_main (v INTEGER)")
		other = str(tmp_path / "rdb_other.db")
		with Database.transaction():
			with pytest.raises(DatabaseError, match="inside an open transaction"), Database.using(other):
				Database.execute("CREATE TABLE rdb_other (v INTEGER)")
			Database.execute("INSERT INTO rdb_main VALUES (1)")  # the transaction itself is unaffected
		assert Database.tables() == ["rdb_main"]
		assert Database.fetch_value("SELECT COUNT(*) FROM rdb_main") == 1
		with Database.using(other), Database.transaction():  # the supported order: scope first, transaction inside
			Database.execute("CREATE TABLE rdb_other (v INTEGER)")
			assert Database.tables() == ["rdb_other"]

	async def test_async_using_inside_an_open_transaction_is_refused(self):
		async with Database.transaction():
			with pytest.raises(DatabaseError, match="inside an open transaction"):
				async with Database.using(":memory:"):
					pass
		async with Database.using(":memory:"), Database.transaction():
			assert await Database.atables() == []

	def test_backup_inside_a_transaction_is_refused(self, tmp_path):
		"""`backup()` inside a transaction never returned: SQLite cannot copy through a connection in a write transaction."""
		Database.execute("CREATE TABLE rdb_backup (v INTEGER)")
		target = tmp_path / "rdb_backup.db"
		with Database.transaction():
			Database.execute("INSERT INTO rdb_backup VALUES (1)")
			with pytest.raises(DatabaseError, match="cannot run inside a transaction"):
				Database.backup(str(target), progress=refuse_progress)
		assert not target.exists()
		Database.backup(str(target))  # outside the block it works and sees the committed row
		with contextlib.closing(sqlite3.connect(target)) as copy:
			assert copy.execute("SELECT v FROM rdb_backup").fetchall() == [(1,)]

	async def test_abackup_inside_a_transaction_is_refused(self, tmp_path):
		target = tmp_path / "rdb_abackup.db"
		async with Database.transaction():
			with pytest.raises(DatabaseError, match="cannot run inside a transaction"):
				await Database.abackup(str(target), progress=refuse_progress)
		assert not target.exists()


class TestLentCursor:
	def test_a_returning_cursor_drained_after_its_thread_exited_keeps_its_write(self, tmp_path):
		"""The thread's exit closed the connection under the cursor, which rolled the INSERT back."""
		Database.configure(str(tmp_path / "lent.db"))
		Database.execute("CREATE TABLE lent (id INTEGER PRIMARY KEY, v INTEGER)")
		cursor = run_in_thread(lambda: Database.execute("INSERT INTO lent (v) VALUES (7) RETURNING id"))
		gc.collect()
		assert [row[0] for row in cursor.fetchall()] == [1]
		del cursor
		assert Database.fetch_value("SELECT count(*) FROM lent") == 1

	def test_a_drained_returning_cursor_does_not_keep_the_connection_open(self, tmp_path):
		"""Only a cursor that is still alive holds the connection back from the thread-exit cleanup."""
		Database.configure(str(tmp_path / "drained.db"))
		Database.execute("CREATE TABLE drained (id INTEGER PRIMARY KEY)")

		def work():
			ids = [row[0] for row in Database.execute("INSERT INTO drained DEFAULT VALUES RETURNING id").fetchall()]
			return Database._connection(), ids

		conn, ids = run_in_thread(work)
		gc.collect()
		assert ids == [1]
		assert not is_open(conn)
