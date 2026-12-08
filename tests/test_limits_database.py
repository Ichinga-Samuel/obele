"""Closing connections while other threads run statements (limitations lifted for 2.0.0).

`close_all()`, `configure()` and leaving a `Database.using()` scope used to close a connection under a
thread that was running a statement on it: the statement failed, or the interpreter crashed with an
access violation.  A connection that is busy is now closed by its own thread right after the statement.

Every ordering here is forced with events.  A statement is held in the middle of its execution by an SQL
function (or a backup progress callback, or a progress handler) that waits on an event.  The spy
connection never really closes a connection while one of its statements is held (that would hang or
crash the test): it records the attempt, and the assertions report it.
"""

import asyncio
import contextlib
import contextvars
import functools
import sqlite3
import threading
import weakref

import pytest
from obele import Database, DatabaseError
from obele.orm import database as database_module

TIMEOUT = 10.0


@pytest.fixture(autouse=True)
def no_leaked_write_lock():
	"""A failing test must not leave the process write lock held and hang the rest of the suite."""
	yield
	if Database._write_lock.locked():
		Database._write_lock.release()


def is_open(conn):
	"""Whether `conn` can still run a statement."""
	try:
		conn.execute("SELECT 1")
	except sqlite3.ProgrammingError:
		return False
	return True


class Hold:
	"""Stops one statement in the middle of its execution until `release` is set.

	As the SQL function `lim_hold()` it stops on its `on_call`-th call; `held` is the connection whose
	statement is stopped right now (`None` when none is).
	"""

	def __init__(self):
		self.entered = threading.Event()
		self.release = threading.Event()
		self.on_call = 1
		self.calls = 0
		self.held = None
		self.timed_out = False

	def stop(self, conn):
		"""Hold the statement running on `conn` until `release` is set."""
		self.held = conn
		self.entered.set()
		self.timed_out = not self.release.wait(TIMEOUT)
		self.held = None

	def function(self, conn_ref):
		"""The body of `lim_hold()` on the connection `conn_ref` points to."""
		self.calls += 1
		if self.calls == self.on_call:
			self.stop(conn_ref())
		return 1


@pytest.fixture
def spy(monkeypatch, tmp_path):
	"""A file database whose connections define `lim_hold()` and record every `close()`.

	Yields `(hold, closes)`; `closes` holds `(thread name, closed while one of its statements was held)`.
	"""
	hold = Hold()
	closes = []

	class SpyConnection(sqlite3.Connection):
		def __init__(self, *args, **kwargs):
			super().__init__(*args, **kwargs)
			self.create_function("lim_hold", 0, functools.partial(hold.function, weakref.ref(self)))

		def close(self):
			held = hold.held is self
			closes.append((threading.current_thread().name, held))
			if not held:
				super().close()

	monkeypatch.setattr(sqlite3, "connect", functools.partial(sqlite3.connect, factory=SpyConnection))
	Database.configure(str(tmp_path / "lim_spy.db"))
	Database.execute("CREATE TABLE lim_rows (v INTEGER)")
	yield hold, closes
	hold.release.set()


def closed_under_a_statement(closes):
	"""The `close()` calls that landed while a statement was running on that connection."""
	return [name for name, held in closes if held]


def start(target, name="lim-worker", context=None):
	"""Start `target` on a daemon thread, recording its result or exception in the returned dict."""
	outcome = {}

	def run():
		try:
			outcome["value"] = target()
		except BaseException as exc:  # noqa: BLE001 - reported by the test
			outcome["error"] = exc

	if context is None:
		thread = threading.Thread(target=run, name=name, daemon=True)
	else:
		thread = threading.Thread(target=context.run, args=(run,), name=name, daemon=True)
	thread.start()
	outcome["thread"] = thread
	return outcome


def finish(outcome):
	"""Join the thread `start()` launched and return its result, re-raising its exception."""
	outcome["thread"].join(TIMEOUT)
	assert not outcome["thread"].is_alive(), "the thread did not finish (deadlock)"
	if "error" in outcome:
		raise outcome["error"]
	return outcome.get("value")


# --------------------------------------------------------------------------- statements on a thread's own connection

ONE_ROW = "SELECT lim_hold()"
TWO_ROWS = "SELECT lim_hold() FROM (SELECT 1 UNION ALL SELECT 2)"

# name -> (statement to run, the call of lim_hold() to stop on, the result to expect)
OPERATIONS = {
	"execute": (lambda: Database.execute("INSERT INTO lim_rows (v) VALUES (lim_hold())").rowcount, 1, 1),
	"execute returning": (lambda: Database.execute("INSERT INTO lim_rows (v) VALUES (lim_hold()) RETURNING v").fetchall()[0][0], 1, 1),
	"executemany": (lambda: Database.executemany("INSERT INTO lim_rows (v) VALUES (lim_hold() + ?)", [[0], [1]]).rowcount, 2, 2),
	"execute_script": (
		lambda: Database.execute_script("INSERT INTO lim_rows (v) VALUES (lim_hold()); INSERT INTO lim_rows VALUES (2);"),
		1,
		None,
	),
	"execute_read": (lambda: Database.execute_read(ONE_ROW) is not None, 1, True),
	"fetchone": (lambda: Database.fetchone(ONE_ROW)[0], 1, 1),
	"fetchone, while fetching": (lambda: Database.fetchone(TWO_ROWS)[0], 2, 1),
	"fetchall, while fetching": (lambda: len(Database.fetchall(TWO_ROWS)), 2, 2),
	"fetch_value": (lambda: Database.fetch_value(ONE_ROW), 1, 1),
	"aexecute": (
		lambda: (
			asyncio.run(
				Database.aexecute("INSERT INTO lim_rows (v) SELECT lim_hold() FROM (SELECT 1 UNION ALL SELECT 2) RETURNING v")
			).rowcount
		),
		2,
		2,
	),
	"afetchall, while fetching": (lambda: len(asyncio.run(Database.afetchall(TWO_ROWS))), 2, 2),
}


@pytest.mark.parametrize("operation", list(OPERATIONS))
def test_close_all_leaves_a_running_statement_to_finish_and_its_thread_closes_the_connection(spy, operation):
	"""`close_all()` returns at once; the busy connection is closed by its own thread right after the statement."""
	hold, closes = spy
	statement, hold.on_call, expected = OPERATIONS[operation]
	connections = []

	def worker():
		Database.fetch_value("SELECT 0")  # the thread's connection exists before close_all() runs
		connections.append(Database._connection())
		first = statement()
		connections.append(Database._connection())
		return first, Database.fetch_value("SELECT 2")

	outcome = start(worker)
	assert hold.entered.wait(TIMEOUT)
	Database.close_all()  # must not wait for the statement either: the statement is released only below
	hold.release.set()
	assert finish(outcome) == (expected, 2)
	assert not hold.timed_out, "close_all() waited for the running statement"
	assert closed_under_a_statement(closes) == []
	if not operation.startswith("a"):  # the async ones run on worker threads with connections of their own
		first, fresh = connections
		assert fresh is not first  # the next statement opened a fresh connection
		assert not is_open(first)
		assert ("lim-worker", False) in closes  # closed by its own thread, after the statement


@pytest.mark.parametrize("read", ["execute returning", "execute_read"])
def test_a_cursor_returned_by_a_statement_close_all_landed_in_keeps_the_connection_until_it_is_dropped(spy, read):
	"""The rows of the statement can still be read; the connection closes when the cursor goes (`... RETURNING` keeps its row)."""
	hold, closes = spy
	sql = "INSERT INTO lim_rows (v) VALUES (lim_hold()) RETURNING v" if read == "execute returning" else TWO_ROWS
	run = Database.execute if read == "execute returning" else Database.execute_read
	dropped = threading.Event()

	def worker():
		Database.fetch_value("SELECT 0")
		conn = Database._connection()
		cursor = run(sql)
		still_open = is_open(conn)
		rows = [row[0] for row in cursor.fetchall()]
		del cursor
		dropped.set()
		return conn, still_open, rows, Database._connection()

	outcome = start(worker)
	assert hold.entered.wait(TIMEOUT)
	Database.close_all()
	hold.release.set()
	conn, still_open, rows, fresh = finish(outcome)
	assert dropped.is_set()
	assert still_open
	assert rows == ([1] if read == "execute returning" else [1, 1])
	assert closed_under_a_statement(closes) == []
	assert not is_open(conn)  # closed when the cursor was dropped
	assert conn not in Database._binding().owned
	assert fresh is not conn
	if read == "execute returning":
		assert Database.fetch_value("SELECT count(*) FROM lim_rows") == 1


def test_configure_leaves_a_running_statement_to_finish(spy, tmp_path):
	"""`configure()` closes the previous configuration's connections the same way."""
	hold, closes = spy

	def worker():
		Database.fetch_value("SELECT 0")
		conn = Database._connection()
		return Database.fetch_value(ONE_ROW), conn

	outcome = start(worker)
	assert hold.entered.wait(TIMEOUT)
	Database.configure(str(tmp_path / "lim_other.db"))
	hold.release.set()
	value, conn = finish(outcome)
	assert value == 1
	assert closed_under_a_statement(closes) == []
	assert not is_open(conn)


def test_leaving_a_using_scope_leaves_a_running_statement_to_finish(spy, tmp_path):
	"""A thread that inherited a `Database.using()` scope may still be running a statement when the scope exits."""
	hold, closes = spy
	with Database.using(str(tmp_path / "lim_scoped.db")):
		Database.fetch_value("SELECT 0")
		outcome = start(lambda: (Database.fetch_value(ONE_ROW), Database._connection()), context=contextvars.copy_context())
		assert hold.entered.wait(TIMEOUT)
	hold.release.set()
	value, conn = finish(outcome)
	assert value == 1
	assert closed_under_a_statement(closes) == []
	assert not is_open(conn)


def test_close_all_leaves_a_running_vacuum_to_finish(spy):
	"""`vacuum()` holds its connection like any statement (held here by a progress handler)."""
	hold, closes = spy
	Database.execute("INSERT INTO lim_rows VALUES (1)")

	def worker():
		conn = Database._connection()
		fired = []

		def progress():
			if not fired:
				fired.append(True)
				hold.stop(conn)
			return 0

		conn.set_progress_handler(progress, 1)
		Database.vacuum()
		return conn

	outcome = start(worker)
	assert hold.entered.wait(TIMEOUT)
	Database.close_all()
	hold.release.set()
	conn = finish(outcome)
	assert not hold.timed_out
	assert closed_under_a_statement(closes) == []
	assert not is_open(conn)


def test_close_all_leaves_a_running_backup_to_finish_and_its_progress_callback_may_run_statements(spy, tmp_path):
	"""A backup progress callback runs statements on the same thread (nested), then is held while `close_all()` runs."""
	hold, closes = spy
	Database.executemany("INSERT INTO lim_rows VALUES (?)", [[i] for i in range(2000)])
	target = tmp_path / "lim_backup_copy.db"
	nested = []

	def worker():
		conn = Database._connection()

		def progress(status, remaining, total):
			if not nested:
				nested.append(Database.fetch_value("SELECT count(*) FROM lim_rows"))  # re-entrant: same thread, same connection
				hold.stop(conn)

		Database.backup(str(target), pages=1, progress=progress)
		return conn

	outcome = start(worker)
	assert hold.entered.wait(TIMEOUT)
	Database.close_all()
	hold.release.set()
	conn = finish(outcome)
	assert not hold.timed_out
	assert nested == [2000]
	assert closed_under_a_statement(closes) == []
	assert not is_open(conn)
	copy = sqlite3.connect(target)
	try:
		assert copy.execute("SELECT count(*) FROM lim_rows").fetchone()[0] == 2000
	finally:
		copy.close()


def test_close_inside_a_backup_progress_callback_waits_for_the_backup(spy, tmp_path):
	"""`Database.close()` from a callback nested in this thread's own statement closes the connection after it."""
	hold, closes = spy
	Database.executemany("INSERT INTO lim_rows VALUES (?)", [[i] for i in range(2000)])
	target = tmp_path / "lim_backup_close.db"
	calls = []

	def worker():
		conn = Database._connection()

		def progress(status, remaining, total):
			calls.append(remaining)
			if len(calls) == 1:
				hold.held = conn  # the backup is running on `conn` while this callback runs
				Database.close()
				hold.held = None

		Database.backup(str(target), pages=1, progress=progress)
		return conn, Database._connection()

	conn, fresh = finish(start(worker))
	assert len(calls) > 1
	assert closed_under_a_statement(closes) == []
	assert not is_open(conn)
	assert fresh is not conn


class GateLockSpy:
	"""Wraps a thread connection's lock; stops the worker right before it claims the connection."""

	def __init__(self, real):
		self.real = real
		self.claiming = threading.Event()
		self.go = threading.Event()

	def acquire(self, blocking=True):
		if blocking and threading.current_thread().name == "lim-worker" and not self.claiming.is_set():
			self.claiming.set()
			assert self.go.wait(TIMEOUT)
		return self.real.acquire(blocking)

	def release(self):
		self.real.release()

	def _is_owned(self):
		return self.real._is_owned()

	def __enter__(self):
		self.acquire()

	def __exit__(self, *exc):
		self.release()


def test_a_statement_whose_connection_close_all_closed_before_it_started_runs_on_a_fresh_one(spy):
	"""`close_all()` between finding the thread's connection and starting the statement: the statement runs on another one."""
	hold, closes = spy
	ready, statement = threading.Event(), threading.Event()
	found = []

	def worker():
		Database.fetch_value("SELECT 0")
		found.append(Database._connection())
		ready.set()
		assert statement.wait(TIMEOUT)
		return found[0], Database.fetch_value("SELECT 5"), Database._connection()

	outcome = start(worker)
	assert ready.wait(TIMEOUT)
	gate = next(gate for gate in Database._binding().gates if gate.conn is found[0])
	gate.lock = spy_lock = GateLockSpy(gate.lock)
	statement.set()
	assert spy_lock.claiming.wait(TIMEOUT)  # the worker found its connection and is about to claim it
	Database.close_all()
	spy_lock.go.set()
	first, value, fresh = finish(outcome)
	assert value == 5
	replacement = gate.conn  # opened for that one statement, closed right after it
	assert replacement is not first and fresh not in (first, replacement)
	assert not is_open(first)
	assert not is_open(replacement)
	assert replacement not in Database._binding().owned
	assert closed_under_a_statement(closes) == []


# --------------------------------------------------------------------------- a thread opening its first connection


@pytest.mark.parametrize("reconfigure", [False, True], ids=["close_all", "configure"])
def test_close_all_while_a_thread_opens_its_connection_does_not_fail_its_statement(monkeypatch, tmp_path, reconfigure):
	"""The statement that opened the connection runs on it; it stays the thread's connection and is closed when the thread exits."""
	path = str(tmp_path / "lim_open.db")
	Database.configure(path)
	Database.execute("CREATE TABLE lim_open (v)")
	opening, closed = threading.Event(), threading.Event()
	opened = []
	original = Database._new_connection.__func__

	def slow_new_connection(cls, binding):
		mine = threading.current_thread().name == "lim-opener"
		if mine and not opening.is_set():
			opening.set()
			assert closed.wait(TIMEOUT)
		conn = original(cls, binding)
		if mine:
			opened.append(conn)
		return conn

	monkeypatch.setattr(Database, "_new_connection", classmethod(slow_new_connection))

	def worker():
		Database.execute("INSERT INTO lim_open VALUES (1)")
		if not reconfigure:
			Database.execute("INSERT INTO lim_open VALUES (2)")
		return Database._connection(), Database.status()["open_connections"]

	outcome = start(worker, name="lim-opener")
	assert opening.wait(TIMEOUT)
	if reconfigure:
		Database.configure(str(tmp_path / "lim_open_next.db"))
	else:
		Database.close_all()
	closed.set()
	last, open_in_thread = finish(outcome)
	assert not is_open(opened[0])  # closed when its thread exited: not leaked
	if reconfigure:
		assert opened[1:] == [last]  # the thread's next statement goes to the new database
		Database.configure(path)  # the row went to the database configured when its statement started
		assert [row[0] for row in Database.fetchall("SELECT v FROM lim_open")] == [1]
	else:
		assert opened == [last]  # the statement that opened it kept it, and the second one reused it
		assert open_in_thread == 1  # tracked by the binding, so a later close_all() would close it too
		assert Database.status()["open_connections"] == 0
		assert [row[0] for row in Database.fetchall("SELECT v FROM lim_open ORDER BY v")] == [1, 2]


# --------------------------------------------------------------------------- transaction connections


class LockSpy:
	"""Wraps a transaction's lock; tells when the `close_all()` thread starts waiting for it."""

	def __init__(self, real):
		self.real = real
		self.waiting = threading.Event()

	def __enter__(self):
		if threading.current_thread().name == "lim-closer":
			self.waiting.set()
		self.real.acquire()

	def __exit__(self, *exc):
		self.real.release()


def pooled_connection_with_progress(stop_on):
	"""A pooled transaction connection whose progress handler calls `stop_on(conn)` once per armed phase."""
	with Database.transaction():
		pass
	conn = Database._binding().txn_pool[-1]
	conn.set_progress_handler(lambda: stop_on(conn) or 0, 1)
	return conn


def test_close_all_does_not_close_a_transaction_connection_in_the_middle_of_begin(spy):
	"""The root `BEGIN` runs under the transaction's lock, so `close_all()` closes the connection after it."""
	hold, closes = spy
	fired = []

	def stop_on(conn):
		if threading.current_thread().name == "lim-worker" and not fired:
			fired.append(True)
			hold.stop(conn)

	conn = pooled_connection_with_progress(stop_on)

	def worker():
		with Database.transaction():
			Database.execute("INSERT INTO lim_rows VALUES (1)")

	outcome = start(worker)
	assert hold.entered.wait(TIMEOUT)
	state = database_module._active_txns[conn]
	spy_lock = state.lock = LockSpy(state.lock)
	closer = start(Database.close_all, name="lim-closer")
	assert spy_lock.waiting.wait(TIMEOUT)
	hold.release.set()
	finish(closer)
	# Once BEGIN releases the lock, `close_all()` or the worker's next statement takes it first (a
	# `threading.Lock` is not FIFO): the statement then finds the connection closed (documented), or
	# the transaction commits before the close.  Either way nothing ran on a closed connection.
	try:
		finish(outcome)
	except DatabaseError as exc:
		assert "closed database" in str(exc)
	assert not hold.timed_out
	assert closed_under_a_statement(closes) == []
	assert not is_open(conn)
	assert not Database._write_lock.locked()


def test_close_all_does_not_close_a_connection_in_the_middle_of_an_abandoned_begin_rollback(spy):
	"""A task cancelled while its `BEGIN` ran: the `ROLLBACK` that undoes it runs under the transaction's lock."""
	hold, closes = spy
	begin_held, finished = threading.Event(), threading.Event()
	fired = []

	def stop_on(conn):
		name = threading.current_thread().name
		if name == "lim-loop":
			if len(fired) == 1:  # the ROLLBACK of the abandoned BEGIN, on the event loop's thread
				fired.append("rollback")
				hold.stop(conn)
		elif name != "MainThread" and not fired:  # the BEGIN, on an executor thread
			fired.append("begin")
			begin_held.set()
			assert release_begin.wait(TIMEOUT)

	release_begin = threading.Event()
	conn = pooled_connection_with_progress(stop_on)

	async def main():
		async def enter():
			async with Database.transaction():
				pass

		task = asyncio.create_task(enter())
		await asyncio.to_thread(begin_held.wait, TIMEOUT)
		task.cancel()
		with contextlib.suppress(asyncio.CancelledError):
			await task
		release_begin.set()  # the BEGIN finishes; its done-callback rolls it back on this loop
		await asyncio.to_thread(finished.wait, TIMEOUT)

	loop_thread = start(lambda: asyncio.run(main()), name="lim-loop")
	assert hold.entered.wait(TIMEOUT)
	state = database_module._active_txns[conn]
	spy_lock = state.lock = LockSpy(state.lock)
	closer = start(Database.close_all, name="lim-closer")
	assert spy_lock.waiting.wait(TIMEOUT)
	hold.release.set()
	finish(closer)
	finished.set()
	finish(loop_thread)
	assert fired == ["begin", "rollback"]
	assert not hold.timed_out
	assert closed_under_a_statement(closes) == []
	assert not is_open(conn)
	assert Database._binding().txn_pool == []


def test_close_all_does_not_close_a_transaction_connection_in_the_middle_of_its_release_rollback(spy):
	"""The safety-net `ROLLBACK` that releasing a connection left inside a transaction runs is under the transaction's lock."""
	hold, closes = spy
	conn = Database._checkout_txn_conn()
	state = database_module._TxnState(conn, Database._binding())
	with Database._lock:
		database_module._active_txns[conn] = state
	conn.execute("BEGIN IMMEDIATE")  # left open, as after a failed COMMIT whose ROLLBACK failed too
	conn.execute("INSERT INTO lim_rows VALUES (1)")
	fired = []

	def progress():
		if not fired:
			fired.append(True)
			hold.stop(conn)
		return 0

	conn.set_progress_handler(progress, 1)
	releaser = start(lambda: Database._release_txn_conn(conn))
	assert hold.entered.wait(TIMEOUT)  # inside the ROLLBACK
	spy_lock = state.lock = LockSpy(state.lock)
	closer = start(Database.close_all, name="lim-closer")
	assert spy_lock.waiting.wait(TIMEOUT)
	hold.release.set()
	finish(closer)
	finish(releaser)
	assert not hold.timed_out
	assert closed_under_a_statement(closes) == []
	assert not is_open(conn)
	assert conn not in Database._binding().txn_pool
	assert conn not in database_module._active_txns
	assert Database.fetch_value("SELECT count(*) FROM lim_rows") == 0


@pytest.mark.parametrize("pooled", [False, True], ids=["new", "pooled"])
def test_close_all_between_checkout_and_begin_starts_the_transaction_on_a_fresh_connection(monkeypatch, tmp_path, pooled):
	"""A connection `close_all()` closed right after a transaction checked it out is not used: the transaction takes another."""
	Database.configure(str(tmp_path / "lim_checkout.db"))
	Database.execute("CREATE TABLE lim_checkout (v INTEGER)")
	if pooled:
		with Database.transaction():
			pass
		assert len(Database._binding().txn_pool) == 1
	original = Database._checkout_txn_conn
	checked_out, closed = threading.Event(), threading.Event()
	taken = []

	def gated_checkout():
		conn = original()
		taken.append(conn)
		if len(taken) == 1:
			checked_out.set()
			assert closed.wait(TIMEOUT)
		return conn

	monkeypatch.setattr(Database, "_checkout_txn_conn", gated_checkout)

	def worker():
		with Database.transaction() as conn:
			Database.execute("INSERT INTO lim_checkout VALUES (1)")
		return conn

	outcome = start(worker)
	assert checked_out.wait(TIMEOUT)
	Database.close_all()
	closed.set()
	used = finish(outcome)
	assert len(taken) == 2
	assert used is taken[1]
	assert not is_open(taken[0])
	assert taken[0] not in Database._binding().owned
	assert Database.fetch_value("SELECT count(*) FROM lim_checkout") == 1
