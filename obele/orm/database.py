"""Thread-safe SQLite connection manager with sync and async APIs.

Architecture
------------
- Every thread gets its own connection per database binding (a
  `threading.local` owned by the binding), giving true concurrent reads
  under WAL journal mode.  The connection is closed when its thread exits.
- Writes outside a transaction run in autocommit mode and are serialized by
  a process-wide write lock.
- `Database.transaction()` checks out a dedicated connection and pins it
  in a `ContextVar`; every statement issued inside the
  block - sync or async - is routed to that connection.  Nested transactions
  become savepoints.  When the root block ends, the connection goes back to
  the pool of the database it came from and the block's state is closed: a
  task or worker thread that inherited the block's context and is still
  running gets `DatabaseError` for any further statement instead of reaching
  the pooled connection.
- `Database.using()` cannot be entered inside an open transaction (the
  transaction's connection would keep receiving every statement), and
  `backup()`, `vacuum()` and `execute_script()` cannot run inside one.
- `close_all()` (also run by `configure()` and on leaving a `using()` scope)
  never closes a connection while a statement issued through `Database` runs
  on it.  A thread's own connection that is busy is closed by that thread
  right after its statement (fetching included for `fetchone`, `fetchall` and
  the async methods), and the thread's next statement opens a fresh
  connection.  A connection checked out by a transaction is closed between
  two of its statements; statements issued on it afterwards raise
  `DatabaseError`.  A cursor returned by `execute()` or `execute_read()` is
  outside this guarantee: read its rows before another thread may close the
  connections (or use the `fetch*` methods, which read them under the guard).
- Async methods delegate their sync counterparts to a worker thread via
  `athread`/`awrite` (like `asyncio.to_thread`).  Context variables propagate
  into the thread, so scoped bindings and transactions behave identically in
  both worlds.  The worker's context also records the event loop that awaited
  the call, so an `async def` signal receiver fired by the worker runs on that
  loop (see `obele.orm.signals`).
- A plain `":memory:"` path is upgraded to a named shared-cache URI held
  open by an anchor connection, so all threads see the same in-memory data.

Concurrency guarantees: writers within one domain (sync threads, or tasks on
one event loop) never contend at the SQLite level.  A sync writer racing an
open `async` transaction is arbitrated by SQLite's `busy_timeout` for file
databases; shared-cache in-memory databases report table locks immediately
(`database table is locked`), because SQLite's busy handler does not apply to them.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import functools
import ipaddress
import itertools
import logging
import math
import os
import queue
import re
import sqlite3
import threading
import time
import weakref
from collections.abc import Callable, Iterator, Sequence
from contextvars import ContextVar, Token, copy_context
from dataclasses import dataclass, field
from typing import Any, Literal

from .._identity import PACKAGE_NAME, SAVEPOINT_PREFIX, default_database_path
from .exceptions import ConfigurationError, DatabaseError, IntegrityError
from .sql import IP_COLLATION, validate_identifier

logger = logging.getLogger(PACKAGE_NAME)

_mem_seq = itertools.count(1)
_PRAGMA_VALUE_RE = re.compile(r"[A-Za-z0-9_\-.]+")
_TXN_POOL_SIZE = 2

TransactionMode = str  # "DEFERRED" | "IMMEDIATE" | "EXCLUSIVE"


class _AsyncOrigin:
	"""The event loop an async API call was awaited on, as seen by the worker thread running it.

	`gate_held` is `True` while an `awrite` on `loop` holds that loop's async write gate on behalf of
	this context chain: the outer write is suspended in its worker (waiting for an async signal
	receiver), so a nested `awrite` from the receiver must not queue behind it.
	"""

	__slots__ = ("loop", "gate_held")

	def __init__(self, loop: asyncio.AbstractEventLoop, gate_held: bool = False) -> None:
		"""Record `loop` and whether this chain holds its async write gate."""
		self.loop = loop
		self.gate_held = gate_held


# Set only in the contexts handed to worker threads (never in the awaiting task's own context).
_async_origin: ContextVar[_AsyncOrigin | None] = ContextVar(f"{PACKAGE_NAME}_async_origin", default=None)

# The event loop an `async def` signal receiver was scheduled on by a blocked worker thread (set only
# in the receiver task's context).  Hand-offs from that context to that loop bypass its default
# executor: its threads may all be workers blocked on receivers, and the receivers' own hand-offs
# would then never get a thread.
_receiver_loop: ContextVar[asyncio.AbstractEventLoop | None] = ContextVar(f"{PACKAGE_NAME}_receiver_loop", default=None)


# Seconds a spare thread waits for its next hand-off before it exits (closing its thread-local connections).
_SPARE_IDLE_SECONDS = 30.0
# Idle spare threads kept for reuse (the default executor's largest size); one finishing beyond it exits at once.
_SPARE_MAX_IDLE = 32
# A spare-thread job: runs the work and returns the step that reports its outcome.
_SpareCall = Callable[[], Callable[[], None]]


class _SpareThreads:
	"""Elastic thread pool for the hand-offs made inside `async def` signal receivers (see `_hand_off`).

	A hand-off takes the most recently idled thread and starts a new one only when none is idle, so it
	never waits for a thread that may itself be blocked on a receiver.  An idle thread exits after
	`_SPARE_IDLE_SECONDS`, closing its thread-local connections.  The threads are not daemons, so a call
	in progress is never cut short at interpreter exit; idle ones are released then before Python waits
	for its threads (`close`, registered with `threading._register_atexit`), so they never delay it.
	"""

	__slots__ = ("_lock", "_idle", "_closing")

	def __init__(self) -> None:
		"""Start with no threads."""
		self._lock = threading.Lock()
		# The inboxes of the idle threads, most recently idled last.
		self._idle: list[queue.SimpleQueue[_SpareCall | None]] = []
		self._closing = False

	def submit(self, call: _SpareCall) -> None:
		"""Run `call` on an idle thread, or on a new one when none is idle.

		`call` must not raise.  It returns a function that reports its outcome; that function runs
		only once the thread is idle again, so the hand-off the outcome resumes can reuse the thread.
		"""
		with self._lock:
			if self._idle:
				self._idle.pop().put(call)
				return
		# Not a daemon even when started from one: a write in progress must finish at interpreter exit.
		threading.Thread(target=self._serve, args=(queue.SimpleQueue(), call), name=f"{PACKAGE_NAME}-receiver-io", daemon=False).start()

	def _serve(self, inbox: queue.SimpleQueue[_SpareCall | None], call: _SpareCall | None) -> None:
		"""Run calls handed to this thread until it stays idle too long or the interpreter exits."""
		while call is not None:
			report = call()
			call = None  # drop the finished call's references before idling
			with self._lock:
				keep = not self._closing and len(self._idle) < _SPARE_MAX_IDLE
				if keep:
					self._idle.append(inbox)
			report()
			report = None
			if not keep:
				return
			try:
				call = inbox.get(timeout=_SPARE_IDLE_SECONDS)
			except queue.Empty:
				with self._lock:
					if inbox in self._idle:
						self._idle.remove(inbox)
						return
				call = inbox.get()  # `submit` took this thread just as it timed out: the call is on its way

	def close(self) -> None:
		"""Release the idle threads and let busy ones exit when their call finishes (interpreter exit)."""
		with self._lock:
			self._closing = True
			idle, self._idle = self._idle, []
		for inbox in idle:
			inbox.put(None)

	def forget(self) -> None:
		"""Drop the threads of the parent process (in a child created by `os.fork`, where they do not exist)."""
		self._lock = threading.Lock()
		self._idle = []


_spare_threads = _SpareThreads()
# Runs before Python joins its non-daemon threads (as `concurrent.futures` does); `atexit` would run after it.
getattr(threading, "_register_atexit", atexit.register)(_spare_threads.close)
_register_at_fork = getattr(os, "register_at_fork", None)  # POSIX only
if _register_at_fork is not None:
	_register_at_fork(after_in_child=_spare_threads.forget)


def _on_spare_thread(loop: asyncio.AbstractEventLoop, call: Callable[[], Any]) -> asyncio.Future[Any]:
	"""Run `call` on a spare thread (see `_SpareThreads`) and return a `loop` future resolved with its outcome."""
	future = loop.create_future()

	def settle(ok: bool, value: Any) -> None:
		"""Copy the thread's outcome onto the future unless the awaiting side gave up on it."""
		if not future.done():
			if ok:
				future.set_result(value)
			else:
				future.set_exception(value)

	def work() -> Callable[[], None]:
		"""Run the call; return the step that hands its result or exception back to the loop."""
		try:
			outcome: tuple[bool, Any] = (True, call())
		except BaseException as exc:  # handed to the awaiting task
			outcome = (False, exc)

		def report() -> None:
			"""Resolve the loop's future with the outcome."""
			with contextlib.suppress(RuntimeError):  # the loop closed meanwhile: nobody is waiting
				loop.call_soon_threadsafe(settle, *outcome)

		return report

	_spare_threads.submit(work)
	return future


def _hand_off(
	loop: asyncio.AbstractEventLoop,
	fn: Callable[..., Any],
	args: tuple[Any, ...],
	kwargs: dict[str, Any],
	origin: _AsyncOrigin | None = None,
) -> asyncio.Future[Any]:
	"""Run `fn` on `loop`'s default executor in a copy of the current context that records `loop`.

	Inside an `async def` signal receiver scheduled on `loop` by a blocked worker, `fn` runs on a
	spare thread instead (an idle one, or a new one when none is idle), so it never waits for an
	executor thread held by that worker.
	"""
	ctx = copy_context()
	if origin is not None:
		ctx.run(_async_origin.set, origin)
	else:
		current = _async_origin.get()
		if current is None or current.loop is not loop:
			ctx.run(_async_origin.set, _AsyncOrigin(loop))
	call = functools.partial(ctx.run, fn, *args, **kwargs)
	if _receiver_loop.get() is loop:
		return _on_spare_thread(loop, call)
	return loop.run_in_executor(None, call)


async def athread(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
	"""Run a blocking call on a worker thread, like `asyncio.to_thread`.

	Context variables propagate into the thread, and the thread's context records the awaiting
	event loop so an `async def` signal receiver fired there runs on that loop.
	"""
	return await _hand_off(asyncio.get_running_loop(), fn, args, kwargs)


def _pragma_assignment(name: str, value: Any) -> str:
	"""Validate and render one SQLite PRAGMA assignment."""
	validate_identifier(name, kind="pragma name")
	if isinstance(value, bool):
		return f"{name}={int(value)}"
	if isinstance(value, float) and not math.isfinite(value):
		raise ValueError(f"unsafe pragma value {value!r}")
	if not isinstance(value, (int, float)) and not (isinstance(value, str) and _PRAGMA_VALUE_RE.fullmatch(value)):
		raise ValueError(f"unsafe pragma value {value!r}")
	return f"{name}={value}"


@functools.lru_cache(maxsize=256)
def _compile_regex(pattern: str) -> re.Pattern[str]:
	"""Return a compiled, LRU-cached `re.Pattern` for `pattern`."""
	return re.compile(pattern)


def _regexp(pattern: str, value: Any) -> bool | None:
	"""SQLite `REGEXP` operator (`X REGEXP Y` calls `regexp(Y, X)`)."""
	if value is None:
		return None
	return _compile_regex(pattern).search(str(value)) is not None


_IPV6_RANK = 1 << 32  # IPv6 ranks start after every IPv4 address
_INVALID_IP_RANK = 1 << 129  # past every IPv6 address


# Sized to hold the distinct values of a sizeable column: a sort over more values than
# the cache holds keeps evicting keys it is about to need again.
@functools.lru_cache(maxsize=1 << 17)
def _ip_sort_key(text: str) -> tuple[int, str, str]:
	"""Sort key of one `obele_ip` operand: (IP version, numeric address, scope id), invalid text after every address.

	The version and the address share one integer rank (IPv4 addresses, then IPv6 ones,
	then invalid text), which keeps the comparison to a single integer in the usual case.
	"""
	try:
		address = ipaddress.ip_address(text)
	except ValueError:
		return (_INVALID_IP_RANK, "", text)
	if isinstance(address, ipaddress.IPv4Address):
		return (int(address), "", text)
	# The text breaks the remaining ties, so the collation's equality stays plain text equality.
	return (_IPV6_RANK + int(address), address.scope_id or "", text)


def _collate_ip(left: str, right: str) -> int:
	"""SQLite `obele_ip` collation: order IP-address text numerically (see `IPAddressField`)."""
	if left == right:
		return 0
	return -1 if _ip_sort_key(left) < _ip_sort_key(right) else 1


def _register_functions(conn: sqlite3.Connection) -> None:
	"""Register the SQL functions and collations obele's schema and queries rely on."""
	conn.create_function("REGEXP", 2, _regexp, deterministic=True)
	conn.create_collation(IP_COLLATION, _collate_ip)


async def awrite(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
	"""Run a blocking write on a worker thread, queuing behind the loop's open async transaction.

	A write issued inside a transaction belongs to it and skips the queue: the transaction holds
	the loop's non-reentrant async write lock until it exits, so waiting here would deadlock.
	Those writes are serialized by the transaction's own lock instead.

	A write issued by an `async def` signal receiver of an outer `awrite` on the same loop (which
	holds the gate while its worker waits for the receiver) skips the queue too, for the same reason.
	"""
	loop = asyncio.get_running_loop()
	if Database._txn.get() is not None:
		return await _hand_off(loop, fn, args, kwargs)
	current = _async_origin.get()
	if current is not None and current.gate_held and current.loop is loop:
		return await _hand_off(loop, fn, args, kwargs)
	async with Database._get_async_lock():
		origin = _AsyncOrigin(loop, True)
		try:
			return await _hand_off(loop, fn, args, kwargs, origin)
		finally:
			# Tasks a receiver spawned that outlive this write queue normally again.
			origin.gate_held = False


@dataclass(frozen=True, slots=True)
class ExecResult:
	"""Materialized result of an async statement (no live cursor to manage)."""

	rows: list[sqlite3.Row]
	rowcount: int
	lastrowid: int | None

	def __iter__(self) -> Iterator[sqlite3.Row]:
		"""Iterate over the materialized rows."""
		return iter(self.rows)

	def __len__(self) -> int:
		"""Return the number of rows in the result."""
		return len(self.rows)

	@property
	def first(self) -> sqlite3.Row | None:
		"""The first row, or `None` when the result is empty."""
		return self.rows[0] if self.rows else None


@dataclass(slots=True, eq=False)
class _Binding:
	"""One database target: the global default or a scoped override.

	`local` caches each thread's connection (`conn`) and its `_ThreadConnection` (`gate`);
	`close_all` replaces it, which invalidates every thread's cached connection at once.
	`gates` holds every live `_ThreadConnection` weakly, so `close_all` can reach a thread
	that is running a statement while a thread that exits still closes its connection.
	"""

	db_path: str
	pragmas: dict[str, Any]
	is_memory: bool
	local: threading.local = field(default_factory=threading.local)
	anchor: sqlite3.Connection | None = None
	txn_pool: list[sqlite3.Connection] = field(default_factory=list)
	owned: list[sqlite3.Connection] = field(default_factory=list)
	gates: weakref.WeakSet[_ThreadConnection] = field(default_factory=weakref.WeakSet)

	@classmethod
	def create(cls, db_path: str, pragmas: dict[str, Any] | None) -> _Binding:
		"""Validate `pragmas` and build a binding whose in-memory databases are shared by all its connections.

		`:memory:` and an anonymous `file::memory:` become a uniquely named shared-cache URI;
		any other in-memory URI gets `cache=shared` added, because every thread and every
		transaction uses its own connection and must see the same database.

		Raises:
			ConfigurationError: If a PRAGMA name or value is unsafe.
		"""
		pragmas = dict(pragmas or {})
		for name, value in pragmas.items():
			try:
				_pragma_assignment(name, value)
			except ValueError as exc:
				raise ConfigurationError(str(exc)) from exc
		shared = "cache=shared" in db_path
		# Every thread and every root transaction opens its own connection, and a plain in-memory
		# connection gets a private database. Shared cache lets every connection that opens the same
		# named URI see one database; the unique name keeps separate bindings apart, and
		# `_new_connection` pins an anchor connection so the database outlives per-thread connections.
		if db_path == ":memory:" or (db_path.partition("?")[0] == "file::memory:" and not shared):
			return cls(f"file:{PACKAGE_NAME}_mem_{next(_mem_seq)}?mode=memory&cache=shared", pragmas, True)
		is_memory = ":memory:" in db_path or "mode=memory" in db_path
		if is_memory and db_path.startswith("file:") and not shared:
			db_path += ("&" if "?" in db_path else "?") + "cache=shared"
		return cls(db_path, pragmas, is_memory)

	def close_all(self) -> None:
		"""Close every connection held by this binding and clear its pools (call with `Database._lock` held).

		Closing a connection while another thread runs a statement on it fails that statement or
		crashes the interpreter, so a busy connection is never closed here: a thread's own
		connection that is running a statement is closed by that thread right after it, and a
		connection checked out by a transaction is closed between two of its statements (under the
		transaction's lock).  Cursors handed to the caller are not covered.
		"""
		gates = list(self.gates)
		conns = (*self.owned, *self.txn_pool, self.anchor)
		# Forget every thread's cached connection first: a thread that is running a statement right now must
		# open a fresh connection for its next one, not start it on a connection that is being closed.
		self.local = threading.local()
		self.gates = weakref.WeakSet()
		self.owned.clear()
		self.txn_pool.clear()
		self.anchor = None
		for gate in gates:
			gate.retire()
		thread_conns = {id(gate.conn) for gate in gates}
		for conn in conns:
			if conn is not None and id(conn) not in thread_conns:
				# A connection checked out by an open transaction is closed between two of its statements,
				# never while another thread is running one on it (that crashes the interpreter).
				state = _active_txns.get(conn)
				with state.lock if state is not None else contextlib.nullcontext(), contextlib.suppress(sqlite3.Error):
					conn.close()


@dataclass(slots=True)
class _TxnState:
	"""Per-context state of an open transaction.

	`open_savepoints` is the stack of savepoints currently open on `conn`;
	`savepoint_ids` hands out unique savepoint numbers without a read-modify-write race.
	`lock` serializes every use of the shared connection: async tasks that share one
	transaction run their statements on worker threads, and an `sqlite3` connection must
	not run two statements at once; it also keeps each savepoint and its stack entry in step.
	`binding` is the database the connection was checked out from and must be returned to.
	`closed` is set (under `lock`) when the root block ends: a task or worker thread that
	inherited this state and outlives the block must not keep using the connection, which
	by then is back in the pool or serving another transaction.
	"""

	conn: sqlite3.Connection
	binding: _Binding | None = None
	savepoint_ids: Iterator[int] = field(default_factory=lambda: itertools.count(1))
	open_savepoints: list[str] = field(default_factory=list)
	restore_foreign_keys: int | None = None
	lock: threading.RLock = field(default_factory=threading.RLock)
	closed: bool = False

	def check_open(self) -> None:
		"""Refuse to use the connection once the root block has ended (call with `lock` held).

		Raises:
			DatabaseError: If the transaction has already been committed or rolled back.
		"""
		if self.closed:
			raise DatabaseError(
				"the transaction this statement belongs to has already ended; a task or thread started inside "
				"a transaction block must finish before the block exits (start independent work outside the block)"
			)


# Root transactions currently holding a checked-out connection, guarded by `Database._lock`.
_active_txns: dict[sqlite3.Connection, _TxnState] = {}


class _ThreadConnection:
	"""Owns one thread's cached connection: keeps it open while a statement runs on it, closes it when the thread exits.

	The instance lives in the binding's `threading.local`, so it is dropped when its thread
	ends (or when the binding replaces its `local`); without it every short-lived thread
	would leave an open connection behind in `owned`.  It references the `owned` list
	rather than the binding, so no reference cycle delays the finalizer.

	Every statement the thread runs on it through `Database` holds `lock` (re-entrant: a
	callback may run a statement inside another).  `retire()` (from `close_all()` or `close()`)
	closes the connection at once when no statement holds `lock`; otherwise the thread closes
	it right after the statement (`settle()`, called when `retired` is set).  `closed` tells a
	statement that found the instance just before `close_all()` closed its connection to open
	a replacement (`reopen()`), which is closed right after that statement.

	A cursor that `Database.execute()` handed out while it still held rows (`... RETURNING`)
	may be drained after the thread has gone, or after the statement during which the
	connection was retired; closing the connection under it would roll its write back.  While
	such a cursor is alive the connection stays in `owned`: after the thread exits it is left to
	`close_all()`; once retired, it is closed when the last such cursor is dropped (or by the
	next `close_all()`).  `Database.execute_read()` lends its cursor the same way when the
	connection was retired during the query.
	"""

	__slots__ = ("conn", "owned", "lent", "lock", "retired", "closed", "__weakref__")

	def __init__(self, conn: sqlite3.Connection, owned: list[sqlite3.Connection]) -> None:
		"""Remember `conn` and the `owned` list that keeps it alive."""
		self.conn = conn
		self.owned = owned
		self.lent: list[weakref.ref[sqlite3.Cursor]] = []
		self.lock = threading.RLock()
		self.retired = False
		self.closed = False

	def lend(self, cursor: sqlite3.Cursor) -> None:
		"""Remember a cursor that still holds rows and has been handed to the caller."""
		if len(self.lent) >= 16:
			self.lent = [ref for ref in self.lent if ref() is not None]
		self.lent.append(weakref.ref(cursor))

	def retire(self) -> None:
		"""Close the connection now if no statement runs on it, else leave it to its thread, right after the statement."""
		self.retired = True
		lock = self.lock
		if _held_here(lock) or not lock.acquire(blocking=False):
			return
		try:
			self._close()
		finally:
			lock.release()

	def settle(self) -> None:
		"""After a statement on a retired connection: close it, unless an enclosing statement of this thread still runs on it."""
		if _held_here(self.lock):
			return
		with self.lock:
			if self.closed:
				return
			cursors = [cursor for ref in self.lent if (cursor := ref()) is not None]
			if not cursors:
				self._close()
				return
			# A cursor handed to the caller has rows still to read: closing now would fail the read, or discard
			# the write of a `... RETURNING` statement. Close the connection once the last such cursor is
			# dropped; until then it is back in `owned`, so the next `close_all()` closes it at the latest.
			with Database._lock:
				if self.conn not in self.owned:
					self.owned.append(self.conn)
			for cursor in cursors:
				weakref.finalize(cursor, self._close_unlent)

	def reopen(self) -> sqlite3.Connection:
		"""Open a connection for one statement that found this one closed by `close_all()` (call with `lock` held).

		The replacement stays retired, so the statement's thread closes it right after the statement.
		"""
		binding = Database._binding()
		while True:
			conn = Database._new_connection(binding)
			with Database._lock:
				if conn in binding.owned:  # else a `close_all()` closed it while it was opening
					binding.gates.add(self)  # a `close_all()` during the statement leaves it to this thread
					self.conn, self.owned, self.closed = conn, binding.owned, False
					return conn
			with contextlib.suppress(sqlite3.Error):
				conn.close()

	def _close(self) -> None:
		"""Close and forget the connection (call with `lock` held)."""
		self.closed = True
		with contextlib.suppress(ValueError):
			self.owned.remove(self.conn)
		with contextlib.suppress(sqlite3.Error):
			self.conn.close()

	def _close_unlent(self) -> None:
		"""Close a retired connection when the last cursor it lent is dropped (unless `close_all()` already did)."""
		if any(ref() is not None for ref in self.lent):
			return
		# This runs wherever the cursor is collected, maybe on a thread holding a transaction's lock that a
		# `close_all()` holding `Database._lock` waits for: never wait here; a busy lock leaves it to `close_all()`.
		if not Database._lock.acquire(blocking=False):
			return
		try:
			if self.conn in self.owned:
				self.owned.remove(self.conn)
				with contextlib.suppress(sqlite3.Error):
					self.conn.close()
		finally:
			Database._lock.release()

	def __del__(self) -> None:
		"""Forget and close the connection unless `close()`/`close_all()` already did, or a lent cursor still uses it."""
		try:
			if any(ref() is not None for ref in self.lent):
				return  # left in `owned`: closed by `close_all()`, as before 2.0
			self.owned.remove(self.conn)
			self.conn.close()
		except Exception:  # noqa: BLE001, S110 - already removed, or the interpreter is shutting down
			pass


def _held_here(lock: Any) -> bool:
	"""Whether the calling thread holds the `threading.RLock` `lock` (the check `threading.Condition` relies on)."""
	return lock._is_owned()


class DatabaseScope:
	"""Context manager binding a temporary database for the current context."""

	__slots__ = ("binding", "token")

	def __init__(self, db_path: str, pragmas: dict[str, Any] | None) -> None:
		"""Build the scope's private `_Binding` from `db_path` and `pragmas`."""
		self.binding = _Binding.create(db_path, pragmas)
		self.token: Token[_Binding | None] | None = None

	def __enter__(self) -> type[Database]:
		"""Activate the scoped binding and return the `Database` class.

		Raises:
			RuntimeError: If this scope object is already active.
		"""
		if self.token is not None:
			raise RuntimeError("this database scope is already active; create another with Database.using()")
		state = Database._txn.get()
		if state is not None and not state.closed:
			# Statements inside a transaction always run on its connection, so the scope would be ignored
			# and rows meant for this database would be written to the transaction's database instead.
			raise DatabaseError("Database.using() cannot switch databases inside an open transaction; enter it before the transaction")
		self.token = Database._scoped.set(self.binding)
		return Database

	def __exit__(self, *exc: Any) -> None:
		"""Restore the previous binding and close the scope's connections (a running statement finishes first, see `Database.close_all`)."""
		self._deactivate()
		self._close_binding()

	async def __aenter__(self) -> type[Database]:
		"""Async version of `__enter__`."""
		return self.__enter__()

	async def __aexit__(self, *exc: Any) -> None:
		"""Async version of `__exit__`; closes connections off-thread."""
		self._deactivate()
		await asyncio.to_thread(self._close_binding)

	def _deactivate(self) -> None:
		"""Restore the binding that was active before this scope was entered."""
		if self.token is not None:
			Database._scoped.reset(self.token)
			self.token = None

	def _close_binding(self) -> None:
		"""Close every connection owned by the scope's binding under the lock."""
		with Database._lock:
			self.binding.close_all()


class Transaction:
	"""Sync/async transaction context manager with savepoint nesting.

	Yields the underlying `sqlite3.Connection`; inside the block you
	normally keep using `Database.execute` / `Database.aexecute`, which
	route to it automatically.

	Nested blocks become savepoints and must exit in the reverse order of
	entry.  Tasks that share one async transaction must therefore not run
	nested blocks concurrently; an out-of-order exit raises `DatabaseError`
	instead of silently releasing another block's savepoint.
	"""

	__slots__ = ("mode", "foreign_keys", "_savepoint", "_state", "_token", "_held")

	def __init__(self, mode: TransactionMode = "IMMEDIATE", *, foreign_keys: bool = True) -> None:
		"""Initialize the transaction with a BEGIN `mode`.

		Args:
			mode: One of `DEFERRED`, `IMMEDIATE`, or `EXCLUSIVE`.
			foreign_keys: `False` suspends foreign-key enforcement for the
				duration of a root transaction.  SQLite ignores that pragma
				inside a transaction, so it cannot apply to a nested savepoint.

		Raises:
			ValueError: If `mode` is not a recognized transaction mode.
		"""
		if (mode := mode.upper()) not in ("DEFERRED", "IMMEDIATE", "EXCLUSIVE"):
			raise ValueError(f"invalid transaction mode {mode!r}")
		self.mode = mode
		self.foreign_keys = foreign_keys
		self._savepoint: str | None = None
		self._state: _TxnState | None = None
		self._token: Token[_TxnState | None] | None = None
		self._held: Any = None  # the sync or async write lock a root block acquired

	def _check_inactive(self) -> None:
		"""Refuse to enter an object that is already inside its block."""
		if self._state is not None or self._held is not None:
			raise RuntimeError("this transaction is already active; create another with Database.transaction()")

	def _begin_nested(self, state: _TxnState) -> sqlite3.Connection:
		"""Open a savepoint inside the already-running transaction `state`."""
		state.check_open()
		if not self.foreign_keys:
			raise DatabaseError("foreign_keys=False requires a root transaction, not a nested savepoint")
		name = f"{SAVEPOINT_PREFIX}{next(state.savepoint_ids)}"
		with state.lock:  # the savepoint and its stack entry change together
			state.check_open()
			with _wrap_errors:
				state.conn.execute(f"SAVEPOINT {name}")
			state.open_savepoints.append(name)
		self._savepoint = name
		self._state = state
		return state.conn

	def _begin_root(self) -> sqlite3.Connection:
		"""Check out a dedicated connection and issue the outermost `BEGIN`."""
		binding = Database._binding()
		while True:
			conn = Database._checkout_txn_conn()
			state = _TxnState(conn, binding)
			with Database._lock:
				# A `close_all()` between the checkout and here closed and forgot the connection: take another.
				if conn in binding.owned:
					_active_txns[conn] = state
					break
			with contextlib.suppress(sqlite3.Error):
				conn.close()
		try:
			# Under the state's lock, like every statement on a checked-out connection: `close_all()` must not
			# close the connection in the middle of `BEGIN` (which may wait for SQLite's busy timeout).
			with state.lock, _wrap_errors:
				try:
					if not self.foreign_keys:
						state.restore_foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
						conn.execute("PRAGMA foreign_keys=OFF")
					conn.execute(f"BEGIN {self.mode}")
				except BaseException:
					_restore_foreign_keys(state)
					raise
		except BaseException:
			Database._release_txn_conn(conn)
			raise
		self._state = state
		return conn

	def _finish(self, exc_type: type | None) -> None:
		"""Commit or roll back the block, releasing the savepoint when nested.

		Rolls back when `exc_type` is set, otherwise commits.  A failed
		`COMMIT` is rolled back so the connection never returns to the pool
		with a transaction still open.

		Raises:
			RuntimeError: If the transaction was never entered.
			DatabaseError: If a nested block exits while a savepoint opened after
				it is still open (overlapping nested blocks), or SQLite fails.
		"""
		state = self._state
		if state is None:
			raise RuntimeError("transaction has not been entered")
		conn = state.conn
		if self._savepoint is not None:
			with state.lock:
				if not state.open_savepoints or state.open_savepoints[-1] != self._savepoint:
					raise DatabaseError(
						f"savepoint {self._savepoint} is not the innermost open savepoint; nested transactions that share "
						"a connection must exit in reverse order of entry (do not run them concurrently)"
					)
				state.check_open()  # opened while the root block was ending: the savepoint went with it
				with _wrap_errors:
					if exc_type is not None:
						conn.execute(f"ROLLBACK TO SAVEPOINT {self._savepoint}")
					conn.execute(f"RELEASE SAVEPOINT {self._savepoint}")
				state.open_savepoints.pop()
			return
		state.open_savepoints.clear()
		with state.lock, _wrap_errors:
			try:
				conn.execute("COMMIT" if exc_type is None else "ROLLBACK")
			except sqlite3.Error:
				if _in_transaction(conn):
					with contextlib.suppress(sqlite3.Error):
						conn.execute("ROLLBACK")
				raise
			finally:
				_restore_foreign_keys(state)
				state.closed = True  # under the lock: whoever still holds this state must stop using `conn`

	def _reset_context(self) -> None:
		"""Restore the transaction context variable to its value before a root block.

		A block left from another `contextvars.Context` than it was entered in (a generator
		finalized by another task, the two halves run through separate context copies) cannot
		reset the entering context; its state is closed by then, so statements issued there are
		refused instead of reaching a pooled connection, and the locks are still released.
		"""
		if self._token is not None:
			token, self._token = self._token, None
			with contextlib.suppress(ValueError):
				Database._txn.reset(token)

	def _release_resources(self) -> None:
		"""Return a root block's connection to the pool, release its lock, and make the object reusable."""
		try:
			if self._state is not None and self._savepoint is None:
				Database._release_txn_conn(self._state.conn)
		finally:
			if self._held is not None:
				if self._held is Database._write_lock:
					Database._write_lock_owner = None
				self._held.release()
			self._held = None
			self._state = None
			self._savepoint = None

	def _abandon(self, worker: asyncio.Future[Any]) -> None:
		"""Undo the work of a `BEGIN`/`SAVEPOINT` whose awaiting task was cancelled, once it completes."""
		if not worker.cancelled() and worker.exception() is None and self._state is not None:
			conn = self._state.conn
			if self._savepoint is not None:
				with self._state.lock:
					with contextlib.suppress(sqlite3.Error):
						conn.execute(f"ROLLBACK TO SAVEPOINT {self._savepoint}")
						conn.execute(f"RELEASE SAVEPOINT {self._savepoint}")
					if self._state.open_savepoints[-1:] == [self._savepoint]:
						self._state.open_savepoints.pop()
			else:
				with self._state.lock:  # `close_all()` must not close the connection in the middle of the ROLLBACK
					with contextlib.suppress(sqlite3.Error):
						if _in_transaction(conn):
							conn.execute("ROLLBACK")
					_restore_foreign_keys(self._state)
					self._state.closed = True
		self._release_resources()

	def __enter__(self) -> sqlite3.Connection:
		"""Begin the transaction, nesting as a savepoint if one is already open."""
		self._check_inactive()
		state = Database._txn.get()
		if state is not None:
			return self._begin_nested(state)
		Database._write_lock.acquire()
		self._held = Database._write_lock
		Database._write_lock_owner = threading.get_ident()
		try:
			conn = self._begin_root()
		except BaseException:
			self._release_resources()
			raise
		self._token = Database._txn.set(self._state)
		return conn

	def __exit__(self, exc_type: type | None, *exc: Any) -> None:
		"""Finish the transaction and always release the connection and the write lock."""
		try:
			self._finish(exc_type)
		finally:
			self._reset_context()
			self._release_resources()

	async def __aenter__(self) -> sqlite3.Connection:
		"""Async version of `__enter__`; gates on the event loop's async write lock.

		If the awaiting task is cancelled while the worker thread is opening the
		transaction, the worker is left to finish and its transaction is rolled
		back and released afterwards, so no connection is stranded mid-transaction.
		"""
		self._check_inactive()
		state = Database._txn.get()
		origin = _async_origin.get()
		if state is None and not (origin is not None and origin.gate_held and origin.loop is asyncio.get_running_loop()):
			# (An async signal receiver of a write that holds this loop's gate opens it without the gate, like `awrite`.)
			gate = Database._get_async_lock()
			await gate.acquire()
			self._held = gate
		worker = _in_worker(self._begin_nested, state) if state is not None else _in_worker(self._begin_root)
		try:
			conn = await asyncio.shield(worker)
		except asyncio.CancelledError:
			if worker.done():
				self._abandon(worker)
			else:
				worker.add_done_callback(self._abandon)
			raise
		except BaseException:
			self._release_resources()
			raise
		if state is None:
			self._token = Database._txn.set(self._state)
		return conn

	async def __aexit__(self, exc_type: type | None, *exc: Any) -> None:
		"""Async version of `__exit__`; releases the connection and the async write gate.

		A cancellation while the worker commits waits for nothing: the context is
		restored at once and the connection and gate are released when the worker
		finishes, never while it is still using the connection.
		"""
		worker = _in_worker(self._finish, exc_type)
		try:
			await asyncio.shield(worker)
		except asyncio.CancelledError:
			self._reset_context()
			if worker.done():
				self._release_resources()
			else:
				worker.add_done_callback(lambda _: self._release_resources())
			raise
		except BaseException:
			self._reset_context()
			self._release_resources()
			raise
		self._reset_context()
		self._release_resources()


def _in_worker(func: Callable[..., Any], *args: Any) -> asyncio.Future[Any]:
	"""Run `func` on the default executor with the current context, like `athread`.

	The result is a plain future, not a task: `asyncio.run` cancels the pending tasks at
	shutdown but not executor futures, so callbacks still see how the thread really ended.
	"""
	return _hand_off(asyncio.get_running_loop(), func, args, {})


def _in_transaction(conn: sqlite3.Connection) -> bool:
	"""Return whether `conn` has an open transaction (`False` if it was closed underneath us)."""
	try:
		return conn.in_transaction
	except sqlite3.ProgrammingError:
		return False


def _restore_foreign_keys(state: _TxnState) -> None:
	"""Re-apply the foreign-key setting a `foreign_keys=False` transaction suspended."""
	if state.restore_foreign_keys is not None:
		with contextlib.suppress(sqlite3.Error):
			state.conn.execute(f"PRAGMA foreign_keys={int(state.restore_foreign_keys)}")
		state.restore_foreign_keys = None


class _ErrorTranslator:
	"""Reusable context manager mapping `sqlite3` exceptions onto the ORM hierarchy."""

	__slots__ = ()

	def __enter__(self) -> None:
		"""Enter the error-translating block."""
		return None

	def __exit__(self, exc_type: type | None, exc: BaseException | None, tb: Any) -> Literal[False]:
		"""Translate a raised `sqlite3` error into the matching ORM exception."""
		if exc_type is None:
			return False
		if issubclass(exc_type, sqlite3.IntegrityError):
			raise IntegrityError(str(exc)) from exc
		if issubclass(exc_type, sqlite3.Error):
			raise DatabaseError(str(exc)) from exc
		return False


_wrap_errors = _ErrorTranslator()


class _DatabaseMeta(type):
	"""Metaclass giving the `Database` class itself a diagnostic `repr`."""

	def __repr__(cls) -> str:
		"""Return a debug string with the active path and whether it is scoped."""
		scoped = Database._scoped.get()
		binding = scoped or Database._global_binding
		path = binding.db_path if binding else "<unconfigured>"
		return f"<Database path={path!r} scoped={scoped is not None}>"


class Database(metaclass=_DatabaseMeta):
	"""Process-wide SQLite access point with sync and async APIs.

	Configuration:

	    Database.configure(
	        "app.db",
	        pragmas={"cache_size": -16000},
	        log_queries=True,          # log all SQL to the 'obele' logger
	        slow_query_threshold=0.5,  # warn on queries slower than 500ms
	    )

	Use `using` for a temporary scoped binding (tests, tenants) and
	`transaction` for atomic multi-statement work.
	"""

	_lock = threading.RLock()
	_write_lock = threading.Lock()
	# Thread ident of the sync root transaction holding `_write_lock` across statements (an `async def`
	# signal receiver it sends must not wait for an event loop whose thread may block on that lock).
	_write_lock_owner: int | None = None
	_global_binding: _Binding | None = None
	_log_queries = False
	_slow_query_threshold = 0.0

	_scoped: ContextVar[_Binding | None] = ContextVar(f"{PACKAGE_NAME}_scoped", default=None)
	_txn: ContextVar[_TxnState | None] = ContextVar(f"{PACKAGE_NAME}_txn", default=None)

	# One async write lock per event loop, so separate loops never share (or replace) a lock.
	_async_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()
	_async_locks_guard = threading.Lock()

	@classmethod
	def configure(
		cls,
		db_path: str | None = None,
		pragmas: dict[str, Any] | None = None,
		*,
		log_queries: bool = False,
		slow_query_threshold: float = 0.0,
	) -> None:
		"""Configure (or reconfigure) the global database.

		Closes every connection opened for the previous configuration, as `close_all()` does:
		a statement another thread is running finishes on the previous database first, and its
		thread's next statement goes to the new one.
		"""
		binding = _Binding.create(db_path if db_path is not None else default_database_path(), pragmas)
		with cls._lock:
			cls.close_all()
			cls._global_binding = binding
			cls._log_queries = log_queries
			cls._slow_query_threshold = slow_query_threshold

	@classmethod
	async def aconfigure(cls, *args: Any, **kwargs: Any) -> None:
		"""Async version of `configure`."""
		await asyncio.to_thread(cls.configure, *args, **kwargs)

	@classmethod
	def using(cls, db_path: str | None = None, pragmas: dict[str, Any] | None = None) -> DatabaseScope:
		"""Return a sync/async context manager binding a temporary database.

		Leaving the scope closes its connections like `close_all()`: a statement that a thread
		which inherited the scope is still running finishes first.
		"""
		return DatabaseScope(db_path if db_path is not None else default_database_path(), pragmas)

	@classmethod
	def transaction(cls, mode: TransactionMode = "IMMEDIATE", *, foreign_keys: bool = True) -> Transaction:
		"""Return a sync/async transaction context manager.

		Pass `foreign_keys=False` to suspend foreign-key enforcement for a
		root transaction, as SQLite recommends for table rebuilds.
		"""
		return Transaction(mode, foreign_keys=foreign_keys)

	@classmethod
	def in_transaction(cls) -> bool:
		"""Return whether the current context is inside `Database.transaction()`."""
		return cls._txn.get() is not None

	@classmethod
	def current_config(cls) -> tuple[str, dict[str, Any]]:
		"""Return the active `(db_path, pragmas)` pair."""
		binding = cls._binding()
		return binding.db_path, dict(binding.pragmas)

	@classmethod
	def _binding(cls) -> _Binding:
		"""Return the active binding: the scoped override, else the global default.

		Lazily creates the global binding from `default_database_path` on first use.
		"""
		binding = cls._scoped.get()
		if binding is not None:
			return binding
		if cls._global_binding is None:
			with cls._lock:
				if cls._global_binding is None:
					cls._global_binding = _Binding.create(default_database_path(), None)
		return cls._global_binding

	@classmethod
	def _new_connection(cls, binding: _Binding) -> sqlite3.Connection:
		"""Open and configure a fresh connection for `binding`.

		Applies the standard PRAGMAs, registers the `REGEXP` function and the
		`obele_ip` collation (used by queries on `IPAddressField` columns), records
		the connection as owned, and pins a shared in-memory anchor when needed.

		Raises:
			DatabaseError: If the underlying `sqlite3.connect` fails.
		"""
		try:
			conn = sqlite3.connect(binding.db_path, check_same_thread=False, isolation_level=None, uri=binding.db_path.startswith("file:"))
		except sqlite3.Error as exc:
			raise DatabaseError(f"Could not connect to {binding.db_path}") from exc

		conn.row_factory = sqlite3.Row
		try:
			if not binding.is_memory:
				conn.execute("PRAGMA journal_mode=WAL")
				conn.execute("PRAGMA mmap_size=268435456")
				conn.execute("PRAGMA synchronous=NORMAL")
			conn.execute("PRAGMA foreign_keys=ON")
			conn.execute("PRAGMA busy_timeout=5000")
			conn.execute("PRAGMA cache_size=-8000")
			for pragma, value in binding.pragmas.items():
				conn.execute(f"PRAGMA {_pragma_assignment(pragma, value)}")
			_register_functions(conn)
		except BaseException as exc:
			# SQLite opens lazily: an unusable file (not a database, locked, read-only) fails here.
			conn.close()
			if isinstance(exc, sqlite3.Error):
				raise DatabaseError(str(exc)) from exc
			raise
		with cls._lock:
			if binding.is_memory and binding.anchor is None:
				# Keep the shared in-memory database alive independently of per-thread connection lifetimes.
				binding.anchor = sqlite3.connect(binding.db_path, check_same_thread=False, uri=True)
			binding.owned.append(conn)
		return conn

	@classmethod
	def _connection(cls) -> sqlite3.Connection:
		"""Return the connection for the current context (txn > thread-local).

		Outside a transaction, running a statement on the result directly is not covered by the
		guarantee of `close_all()`: `Database` methods hold the thread's `_ThreadConnection` lock instead.
		"""
		txn = cls._txn.get()
		if txn is not None:
			txn.check_open()
			return txn.conn
		return cls._gate().conn

	@classmethod
	def _gate(cls) -> _ThreadConnection:
		"""Return the calling thread's `_ThreadConnection` for the active binding, opening its connection on first use.

		Run statements on it as `with gate.lock:` on `gate.conn if not gate.closed else gate.reopen()`,
		then call `gate.settle()` (in a `finally`) when `gate.retired` is set.
		"""
		binding = cls._scoped.get() or cls._global_binding or cls._binding()  # `_binding()`, inlined: runs per statement
		gate = getattr(binding.local, "gate", None)
		return gate if gate is not None else cls._open_thread_connection(binding)

	@classmethod
	def _open_thread_connection(cls, binding: _Binding) -> _ThreadConnection:
		"""Open the calling thread's connection for `binding` and cache it in the binding's current `local`."""
		while True:
			conn = cls._new_connection(binding)
			gate = _ThreadConnection(conn, binding.owned)  # closes `conn` when this thread exits
			with cls._lock:
				# `close_all()` may have run while the connection was opening. It replaced `local`: caching the
				# connection in the one read before would drop it at once (closing it under the statement that
				# opened it). It also closed and forgot every connection in `owned`, maybe this one: open another.
				if conn in binding.owned:
					local = binding.local
					local.conn = conn
					local.gate = gate
					binding.gates.add(gate)
					return gate
			with contextlib.suppress(sqlite3.Error):
				conn.close()

	@classmethod
	def _checkout_txn_conn(cls) -> sqlite3.Connection:
		"""Take a connection from the binding's transaction pool, or open a new one."""
		binding = cls._binding()
		with cls._lock:
			if binding.txn_pool:
				return binding.txn_pool.pop()
		return cls._new_connection(binding)

	@classmethod
	def _release_txn_conn(cls, conn: sqlite3.Connection) -> None:
		"""Return `conn` to the transaction pool of the binding it came from, closing it once the pool is full."""
		state = _active_txns.get(conn)  # registered and removed only by the transaction that checked `conn` out
		# The scope may have changed since checkout; a connection must never land in another database's pool.
		binding = state.binding if state is not None and state.binding is not None else cls._binding()
		# Still registered, so `close_all()` closes the connection only outside this block (it takes the state's
		# lock while holding `Database._lock`: never take `Database._lock` while holding the state's lock).
		with state.lock if state is not None else contextlib.nullcontext():
			try:
				open_transaction = conn.in_transaction
			except sqlite3.ProgrammingError:  # closed underneath us (configure()/close_all() elsewhere)
				open_transaction = None
			if open_transaction:
				# Safety net: the transaction was left open (COMMIT and its fallback ROLLBACK both failed,
				# or an interrupt landed right after BEGIN). Discard its uncommitted writes so the next
				# borrower starts clean.
				with contextlib.suppress(sqlite3.Error):
					conn.execute("ROLLBACK")
			# Closed, or still stuck in a transaction: close it (closing rolls back) rather than pool it.
			reusable = open_transaction is not None and not _in_transaction(conn)
		with cls._lock:
			_active_txns.pop(conn, None)
			if conn in binding.owned:
				if reusable and len(binding.txn_pool) < _TXN_POOL_SIZE:
					binding.txn_pool.append(conn)
					return
				binding.owned.remove(conn)
		with contextlib.suppress(sqlite3.Error):
			conn.close()

	@classmethod
	def _get_async_lock(cls) -> asyncio.Lock:
		"""Return the async write lock belonging to the running event loop."""
		loop = asyncio.get_running_loop()
		with cls._async_locks_guard:  # event loops in other threads use the same registry
			for stale in [other for other in cls._async_locks if other.is_closed()]:
				cls._async_locks.pop(stale, None)
			lock = cls._async_locks.get(loop)
			if lock is None:
				lock = cls._async_locks[loop] = asyncio.Lock()
			return lock

	@classmethod
	def close(cls) -> None:
		"""Close the connections the current thread opened for the active bindings.

		Called from a callback that runs inside one of this thread's statements (an SQL function,
		a backup progress callback), it closes that statement's connection right after the statement.
		"""
		for binding in (cls._global_binding, cls._scoped.get()):
			if binding is None:
				continue
			local = binding.local
			gate = getattr(local, "gate", None)
			if gate is None:
				continue
			del local.gate, local.conn
			with cls._lock:
				binding.gates.discard(gate)
				if gate.conn in binding.owned:
					binding.owned.remove(gate.conn)
			gate.retire()

	@classmethod
	def close_all(cls) -> None:
		"""Close every connection opened for the global configuration.

		A connection another thread is running a statement on is not closed under it: a thread's
		own connection is closed by that thread right after the statement (fetching included for
		`fetchone`, `fetchall` and the async methods), and its next statement opens a fresh
		connection; a connection checked out by a transaction is closed between two of its
		statements, and the transaction's next statement raises `DatabaseError`.  Rows still to be
		read from a cursor that `execute()` or `execute_read()` returned are not covered: read
		them before another thread may call `close_all()`.
		"""
		with cls._lock:
			if cls._global_binding is not None:
				cls._global_binding.close_all()

	@classmethod
	async def aclose_all(cls) -> None:
		"""Async version of `close_all`."""
		await asyncio.to_thread(cls.close_all)

	@classmethod
	def status(cls) -> dict[str, Any]:
		"""Return a snapshot of connection bookkeeping for diagnostics."""
		binding = cls._binding()
		with cls._lock:
			return {
				"db_path": binding.db_path,
				"is_memory": binding.is_memory,
				"open_connections": len(binding.owned),
				"pooled_txn_connections": len(binding.txn_pool),
				"scoped": cls._scoped.get() is not None,
			}

	@classmethod
	def _log_query(cls, sql: str, params: Any, started: float) -> None:
		"""Log the query when enabled and warn if it exceeds the slow-query threshold."""
		if not (cls._log_queries or cls._slow_query_threshold > 0):
			return
		elapsed = time.monotonic() - started
		if cls._log_queries:
			logger.debug("SQL [%.4fs]: %s | params=%r", elapsed, sql.strip(), params)
		if 0 < cls._slow_query_threshold < elapsed:
			logger.warning("SLOW QUERY [%.4fs > %.4fs]: %s | params=%r", elapsed, cls._slow_query_threshold, sql.strip(), params)

	@classmethod
	def _run(cls, sql: str, params: Sequence[Any] | None, *, drain: bool) -> tuple[sqlite3.Cursor, list[sqlite3.Row]]:
		"""Execute a write statement on the right connection, optionally fetching its rows under the lock."""
		txn = cls._txn.get()
		started = time.monotonic()
		rows: list[sqlite3.Row] = []
		if txn is not None:
			with txn.lock, _wrap_errors:
				txn.check_open()
				cursor = txn.conn.execute(sql, params or ())
				if drain:
					rows = cursor.fetchall()
		else:
			gate = cls._gate()
			try:
				with cls._write_lock, gate.lock, _wrap_errors:
					cursor = (gate.conn if not gate.closed else gate.reopen()).execute(sql, params or ())
					if drain:
						rows = cursor.fetchall()
					elif cursor.description is not None:
						# The caller gets a cursor with rows still to read; keep its thread's connection open for it.
						gate.lend(cursor)
			finally:
				if gate.retired:
					gate.settle()
		cls._log_query(sql, params, started)
		return cursor, rows

	@classmethod
	def execute(cls, sql: str, params: Sequence[Any] | None = None) -> sqlite3.Cursor:
		"""Execute a write statement and return its cursor.

		Outside a transaction, a statement that returns rows (`... RETURNING`)
		keeps SQLite's write lock until its cursor is exhausted, after the
		process write lock has been released; fetch its rows immediately, or use
		`aexecute`, which returns them already materialized.  While such a
		cursor is alive, its thread's connection stays open even after the
		thread exits (until `close_all()`), so the rows can still be fetched.

		The statement itself never has its connection closed under it by
		another thread (see `close_all()`); the returned cursor is outside
		that guarantee.  When a `close_all()` lands during the statement, the
		connection stays open while such a cursor is alive and is closed when
		it is dropped (or by the next `close_all()`).
		"""
		return cls._run(sql, params, drain=False)[0]

	@classmethod
	def executemany(cls, sql: str, params_seq: Sequence[Sequence[Any]]) -> sqlite3.Cursor:
		"""Execute a statement against many parameter sets atomically."""
		txn = cls._txn.get()
		started = time.monotonic()
		if txn is not None:
			with txn.lock, _wrap_errors:
				txn.check_open()
				cursor = txn.conn.executemany(sql, params_seq)
		else:
			gate = cls._gate()
			try:
				with cls._write_lock, gate.lock, _wrap_errors:
					conn = gate.conn if not gate.closed else gate.reopen()
					conn.execute("BEGIN IMMEDIATE")
					try:
						cursor = conn.executemany(sql, params_seq)
						conn.execute("COMMIT")
					except BaseException:  # includes errors raised by the parameter iterator itself
						with contextlib.suppress(sqlite3.Error):
							conn.execute("ROLLBACK")
						raise
			finally:
				if gate.retired:
					gate.settle()
		cls._log_query(sql, params_seq, started)
		return cursor

	@classmethod
	def execute_script(cls, sql_script: str) -> None:
		"""Execute multiple `;`-separated statements (not usable inside a transaction)."""
		if cls._txn.get() is not None:
			raise DatabaseError("execute_script() cannot run inside a transaction")
		started = time.monotonic()
		gate = cls._gate()
		try:
			with cls._write_lock, gate.lock, _wrap_errors:
				(gate.conn if not gate.closed else gate.reopen()).executescript(sql_script)
		finally:
			if gate.retired:
				gate.settle()
		cls._log_query(sql_script, None, started)

	@classmethod
	def execute_read(cls, sql: str, params: Sequence[Any] | None = None) -> sqlite3.Cursor:
		"""Execute a read-only query and return its cursor.

		Inside a transaction shared by several async tasks, fetch the rows before
		another task uses the connection (`fetchone`/`fetchall` do so under its lock).
		Outside a transaction the cursor belongs to the calling thread's connection,
		which is closed when that thread exits: read the rows before the thread ends.
		The query itself never has its connection closed under it by another thread
		(see `close_all()`; one that lands during the query leaves the connection open
		until the returned cursor is dropped), but reading rows from the cursor afterwards
		is outside that guarantee; `fetchone`/`fetchall` read them inside it.
		"""
		txn = cls._txn.get()
		if txn is not None:
			with txn.lock:
				txn.check_open()
				return cls._query(txn.conn, sql, params)
		gate = cls._gate()
		try:
			with gate.lock:
				cursor = cls._query(gate.conn if not gate.closed else gate.reopen(), sql, params)
				if gate.retired and cursor.description is not None:
					# `close_all()` ran during the query: keep the connection open for the rows the caller reads next.
					gate.lend(cursor)
				return cursor
		finally:
			if gate.retired:
				gate.settle()

	@classmethod
	def _query(cls, conn: sqlite3.Connection, sql: str, params: Sequence[Any] | None) -> sqlite3.Cursor:
		"""Run a read-only query on `conn` (whose lock the caller holds), translating errors and logging it."""
		started = time.monotonic()
		with _wrap_errors:
			cursor = conn.execute(sql, params or ())
		cls._log_query(sql, params, started)
		return cursor

	@classmethod
	def fetchone(cls, sql: str, params: Sequence[Any] | None = None) -> sqlite3.Row | None:
		"""Execute a read-only query and return the first row."""
		txn = cls._txn.get()
		if txn is not None:
			with txn.lock:  # rows come off a shared connection
				txn.check_open()
				return cls._query(txn.conn, sql, params).fetchone()
		gate = cls._gate()
		try:
			with gate.lock:  # the connection stays open until the row is read
				return cls._query(gate.conn if not gate.closed else gate.reopen(), sql, params).fetchone()
		finally:
			if gate.retired:
				gate.settle()

	@classmethod
	def fetchall(cls, sql: str, params: Sequence[Any] | None = None) -> list[sqlite3.Row]:
		"""Execute a read-only query and return all rows."""
		txn = cls._txn.get()
		if txn is not None:
			with txn.lock:
				txn.check_open()
				return cls._query(txn.conn, sql, params).fetchall()
		gate = cls._gate()
		try:
			with gate.lock:
				return cls._query(gate.conn if not gate.closed else gate.reopen(), sql, params).fetchall()
		finally:
			if gate.retired:
				gate.settle()

	@classmethod
	def fetch_value(cls, sql: str, params: Sequence[Any] | None = None, *, column: int | str = 0) -> Any:
		"""Execute a read-only query and return a single column of the first row."""
		row = cls.fetchone(sql, params)
		return row[column] if row is not None else None

	@classmethod
	def _execute_result(cls, sql: str, params: Sequence[Any] | None = None) -> ExecResult:
		"""Run a statement like `execute`, fetching its rows under the write lock, as an `ExecResult`."""
		cursor, rows = cls._run(sql, params, drain=True)
		return ExecResult(rows, cursor.rowcount, cursor.lastrowid)

	@classmethod
	def _executemany_result(cls, sql: str, params_seq: Sequence[Sequence[Any]]) -> ExecResult:
		"""Run `executemany` and return an `ExecResult` carrying no rows."""
		cursor = cls.executemany(sql, params_seq)
		return ExecResult([], cursor.rowcount, cursor.lastrowid)

	@classmethod
	async def aexecute(cls, sql: str, params: Sequence[Any] | None = None) -> ExecResult:
		"""Async `execute`; returns a fully materialized `ExecResult`."""
		return await awrite(cls._execute_result, sql, params)

	@classmethod
	async def aexecutemany(cls, sql: str, params_seq: Sequence[Sequence[Any]]) -> ExecResult:
		"""Async version of `executemany`."""
		return await awrite(cls._executemany_result, sql, params_seq)

	@classmethod
	async def aexecute_script(cls, sql_script: str) -> None:
		"""Async version of `execute_script`."""
		await awrite(cls.execute_script, sql_script)

	@classmethod
	async def afetchone(cls, sql: str, params: Sequence[Any] | None = None) -> sqlite3.Row | None:
		"""Async version of `fetchone`."""
		return await athread(cls.fetchone, sql, params)

	@classmethod
	async def afetchall(cls, sql: str, params: Sequence[Any] | None = None) -> list[sqlite3.Row]:
		"""Async version of `fetchall`."""
		return await athread(cls.fetchall, sql, params)

	@classmethod
	async def afetch_value(cls, sql: str, params: Sequence[Any] | None = None, *, column: int | str = 0) -> Any:
		"""Async version of `fetch_value`."""
		return await athread(cls.fetch_value, sql, params, column=column)

	@classmethod
	def pragma(cls, name: str, value: Any = None) -> Any:
		"""Read (`value=None`) or set a SQLite PRAGMA on the active connection."""
		if value is None:
			return cls.fetch_value(f"PRAGMA {validate_identifier(name, kind='pragma name')}")
		cls.execute(f"PRAGMA {_pragma_assignment(name, value)}")
		return value

	@classmethod
	async def apragma(cls, name: str, value: Any = None) -> Any:
		"""Async version of `pragma`."""
		if value is None:
			return await athread(cls.pragma, name)
		return await awrite(cls.pragma, name, value)

	@classmethod
	def optimize(cls) -> None:
		"""Run SQLite's best-effort query-planner optimizer."""
		cls.execute("PRAGMA optimize")

	@classmethod
	async def aoptimize(cls) -> None:
		"""Async version of `optimize`."""
		await awrite(cls.optimize)

	@classmethod
	def vacuum(cls) -> None:
		"""Rebuild the database file, reclaiming free space."""
		if cls._txn.get() is not None:
			raise DatabaseError("vacuum() cannot run inside a transaction")
		gate = cls._gate()
		try:
			with cls._write_lock, gate.lock, _wrap_errors:
				(gate.conn if not gate.closed else gate.reopen()).execute("VACUUM")
		finally:
			if gate.retired:
				gate.settle()

	@classmethod
	async def avacuum(cls) -> None:
		"""Async version of `vacuum`."""
		await awrite(cls.vacuum)

	@classmethod
	def integrity_check(cls) -> str:
		"""Run `PRAGMA integrity_check` and return SQLite's verdict."""
		return str(cls.fetch_value("PRAGMA integrity_check") or "")

	@classmethod
	async def aintegrity_check(cls) -> str:
		"""Async version of `integrity_check`."""
		return await athread(cls.integrity_check)

	@classmethod
	def tables(cls) -> list[str]:
		"""Return the names of all user tables in the active database."""
		rows = cls.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name")
		return [row["name"] for row in rows]

	@classmethod
	async def atables(cls) -> list[str]:
		"""Async version of `tables`."""
		return await athread(cls.tables)

	@classmethod
	def backup(cls, target_path: str, *, pages: int = -1, progress: Callable[[int, int, int], object] | None = None) -> None:
		"""Create a consistent online backup of the active database (not usable inside a transaction).

		Raises:
			DatabaseError: If called inside a transaction (SQLite cannot back up through a connection
				that holds uncommitted writes; the copy would never finish), or SQLite fails.
		"""
		if cls._txn.get() is not None:
			raise DatabaseError("backup() cannot run inside a transaction")
		with _wrap_errors:
			target = sqlite3.connect(target_path)
			try:
				# Held for the whole copy; `progress` runs on this thread and may itself run statements.
				gate = cls._gate()
				try:
					with gate.lock:
						(gate.conn if not gate.closed else gate.reopen()).backup(target, pages=pages, progress=progress)
				finally:
					if gate.retired:
						gate.settle()
			finally:
				target.close()

	@classmethod
	async def abackup(cls, target_path: str, *, pages: int = -1, progress: Callable[[int, int, int], object] | None = None) -> None:
		"""Async version of `backup`."""
		await athread(cls.backup, target_path, pages=pages, progress=progress)
