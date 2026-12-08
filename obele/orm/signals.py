"""Signal/hook system for model lifecycle events.

Provides a lightweight publish-subscribe mechanism for decoupled
model lifecycle logic:

    from obele import pre_save, post_save, receiver

    @receiver(pre_save, sender=User)
    def hash_password(sender, instance, **kwargs):
        if 'password' in instance.dirty_fields:
            instance.password = bcrypt.hash(instance.password)

    @receiver(post_save)
    def log_save(sender, instance, created, **kwargs):
        print(f"{'Created' if created else 'Updated'} {sender.__name__} pk={instance.pk}")

    @receiver(post_save, sender=Order)
    async def audit(sender, instance, created, **kwargs):
        await AuditLog.acreate(order_id=instance.pk, created=created)

Receivers may be `async def` (or return any awaitable): the sender waits for
the awaitable to finish before calling the next receiver, so an async
`pre_save` receiver completes before the row is written and its exception
propagates like a sync receiver's.  Where it runs:

- Sent from a worker thread of obele's async API (`asave`, `adelete`,
  `acreate`, ...): on the event loop that awaited that call, in a copy of the
  worker's context (same scoped database, same transaction).  The worker waits
  for it, writes it awaits do not queue behind the write that fired it, and
  obele's async calls it makes run on threads of their own rather than on the
  loop's default executor (whose threads may all be such waiting workers).
  Exceptions: inside the sync transaction of `aget_or_create` and
  `aupdate_or_create` (which holds the process write lock) it runs in the
  worker with `asyncio.run`; and if that loop stops (about a second) or closes
  first, the worker raises `RuntimeError` instead of waiting forever.
- Sent with no event loop running in the thread (sync code): with
  `asyncio.run`, in a copy of the current context.  The thread's current event
  loop (`asyncio.set_event_loop`) is left as it was.
- Sent from a thread whose event loop is running (a sync method called inside
  a coroutine): on a helper thread with its own event loop, waited for.

An asyncio `Task`/`Future` returned by a sync receiver is waited for only when
its loop runs in another thread; a fire-and-forget task on the sending thread's
own loop (or on a loop that is not running) is returned unawaited.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import functools
import inspect
import threading
import weakref
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import copy_context
from types import GeneratorType
from typing import TYPE_CHECKING, Any

from .._identity import PACKAGE_NAME
from .database import Database, _async_origin, _receiver_loop

if TYPE_CHECKING:
	from .model import Model

_Receiver = Callable[..., Any]


def _resolve_receiver(receiver: Any) -> _Receiver | None:
	"""Resolve a stored strong or weak receiver reference."""
	return receiver() if isinstance(receiver, weakref.ReferenceType) else receiver


# How often a worker waiting for a receiver on another thread's event loop checks that the loop is still running.
_LOOP_POLL_SECONDS = 0.25
# Consecutive polls that may find that loop stopped (not closed) before the worker gives up (about a second):
# `run_until_complete` loops stop between calls, but a loop left stopped would otherwise block the worker forever.
_LOOP_STOPPED_POLLS = 4


async def _await(awaitable: Awaitable[Any]) -> Any:
	"""Wrap a non-coroutine awaitable so the event-loop APIs that need a coroutine accept it."""
	return await awaitable


def _run_here(coro: Coroutine[Any, Any, Any]) -> Any:
	"""Run `coro` with `asyncio.run` in a copy of the current context, leaving the thread's current loop alone.

	With a `loop_factory`, `asyncio.run` never calls `set_event_loop`, so a loop the caller set
	(`asyncio.set_event_loop`) is still the thread's current loop afterwards.
	"""
	return copy_context().run(asyncio.run, coro, loop_factory=asyncio.new_event_loop)


def _run_on_helper_thread(coro: Coroutine[Any, Any, Any]) -> Any:
	"""Run `coro` with `asyncio.run` on a new thread, in a copy of the current context, and wait for it."""
	ctx = copy_context()
	outcome: list[tuple[bool, Any]] = []

	def run() -> None:
		"""Run the coroutine to completion and record its result or exception."""
		try:
			outcome.append((True, ctx.run(asyncio.run, coro, loop_factory=asyncio.new_event_loop)))
		except BaseException as exc:  # handed back to the sending thread
			outcome.append((False, exc))

	thread = threading.Thread(target=run, name=f"{PACKAGE_NAME}-signal", daemon=True)
	thread.start()
	thread.join()
	ok, value = outcome[0]
	if ok:
		return value
	try:
		raise value
	finally:
		del value


def _running_loop() -> asyncio.AbstractEventLoop | None:
	"""Return the event loop running in this thread, if any."""
	try:
		return asyncio.get_running_loop()
	except RuntimeError:
		return None


def _wait_on_loop(future: concurrent.futures.Future[Any], loop: asyncio.AbstractEventLoop, what: object) -> Any:
	"""Block until `future` (scheduled on `loop`, running on another thread) finishes and return its result.

	Raises `RuntimeError` instead of hanging if `loop` closes, or stays stopped for about a second,
	first: the task is then cancelled for when the loop runs again.
	"""
	stopped = 0
	while True:
		try:
			return future.result(_LOOP_POLL_SECONDS)
		except TimeoutError:
			if future.done():  # finished meanwhile, or the receiver itself raised TimeoutError
				return future.result()
			if loop.is_running():
				stopped = 0
				continue
			stopped += 1
			if loop.is_closed() or stopped >= _LOOP_STOPPED_POLLS:
				if not loop.is_closed():
					future.cancel()
				state = "closed" if loop.is_closed() else "stopped"
				raise RuntimeError(f"the event loop running an async signal receiver ({what!r}) {state} before it finished") from None


def _schedule_on(loop: asyncio.AbstractEventLoop, coro: Coroutine[Any, Any, Any]) -> concurrent.futures.Future[Any] | None:
	"""Schedule `coro` on `loop` (another thread's) as a receiver task, or return `None` if `loop` closed.

	The task runs in a copy of the current context marked with `loop`, so obele's async calls it
	awaits run on threads of their own rather than on `loop`'s default executor, whose threads may all
	be workers blocked on receivers like this one.
	"""
	ctx = copy_context()
	ctx.run(_receiver_loop.set, loop)
	try:
		return ctx.run(asyncio.run_coroutine_threadsafe, coro, loop)  # the task copies `ctx`
	except RuntimeError:  # closed since the caller's check
		return None


def _run_future(future: asyncio.Future[Any], running: asyncio.AbstractEventLoop | None) -> Any:
	"""Wait for an asyncio future or task a receiver returned, when that can be done without blocking its loop.

	A future of this thread's own loop (a fire-and-forget `asyncio.ensure_future(...)` from a sync
	receiver called inside a coroutine) or of a loop that is not running cannot be waited for here, and
	neither may one be while this thread holds the process write lock; it is returned as is.
	"""
	loop = future.get_loop()
	if loop is running or not loop.is_running() or Database._write_lock_owner == threading.get_ident():
		return future
	scheduled = _schedule_on(loop, _await(future))
	return future if scheduled is None else _wait_on_loop(scheduled, loop, future)


def _run_awaitable(awaitable: Awaitable[Any]) -> Any:
	"""Run a receiver's awaitable to completion from synchronous code and return its result.

	(a) On the event loop recorded by obele's async helpers, when it is still running on another
	thread (the sender is a worker blocked on behalf of that loop) and the sender does not hold the
	process write lock (a sync root transaction, as in `aget_or_create`), since that loop's thread may
	be waiting for the lock; (b) with `asyncio.run` when no loop runs in this thread; (c) on a helper
	thread with its own loop when one does.  Asyncio futures and tasks are handled by `_run_future`.
	"""
	running = _running_loop()
	if asyncio.isfuture(awaitable):
		return _run_future(awaitable, running)
	coro = awaitable if asyncio.iscoroutine(awaitable) else _await(awaitable)
	origin = _async_origin.get()
	if origin is not None:
		loop = origin.loop
		if loop is not running and loop.is_running() and Database._write_lock_owner != threading.get_ident():
			scheduled = _schedule_on(loop, coro)
			if scheduled is not None:
				return _wait_on_loop(scheduled, loop, coro)
	if running is None:
		return _run_here(coro)
	return _run_on_helper_thread(coro)


def _is_async_receiver(receiver: Any) -> bool:
	"""Return whether calling `receiver` returns a coroutine, as far as can be told without calling it.

	Looks through `functools.partial` objects, bound methods, decorators that set `__wrapped__`
	(`functools.wraps`), and objects whose class defines `async def __call__`.
	"""
	while isinstance(receiver, functools.partial):
		receiver = receiver.func
	if inspect.iscoroutinefunction(receiver) or inspect.iscoroutinefunction(getattr(type(receiver), "__call__", None)):
		return True
	try:
		unwrapped = inspect.unwrap(receiver)
	except ValueError:  # a `__wrapped__` cycle
		return False
	return unwrapped is not receiver and _is_async_receiver(unwrapped)


def _same_receiver(left: _Receiver, right: _Receiver) -> bool:
	"""Compare callables, including separately-created bound-method objects."""
	if left is right:
		return True
	left_self = getattr(left, "__self__", None)
	if left_self is None or left_self is not getattr(right, "__self__", None):
		return False
	left_func = getattr(left, "__func__", None)
	if left_func is None:
		# Built-in methods and method-wrappers (`bucket.append`, `partial(...).__call__`) have no
		# `__func__` and are new objects on every attribute access; `==` compares the bound object
		# (by identity) and the method, so `bucket.append` never matches `bucket.extend`.
		return getattr(right, "__func__", None) is None and left == right
	return left_func is getattr(right, "__func__", None)


class Signal:
	"""A signal that receivers can connect to and that senders can emit.

	Thread-safe and supports optional sender filtering.  Receiver lists are
	immutable tuples replaced under a lock, so `send` takes no lock and costs
	almost nothing when no receiver is connected.

	Args:
	    name: Human-readable signal name (used in `repr`).
	    providing_args: Documentation-only list of keyword argument names
	        that `send` will provide to receivers.
	"""

	__slots__ = ("name", "providing_args", "_receivers", "_async_senders", "_lock")

	def __init__(self, name: str = "", providing_args: list[str] | None = None) -> None:
		"""Create an empty signal with no connected receivers."""
		self.name = name
		self.providing_args = providing_args or []
		# Keyed by sender class (`None` = every sender).
		self._receivers: dict[Any, tuple[Any, ...]] = {}
		# The keys of `_receivers` with an `async def` receiver (see `_is_async_receiver`), replaced as a whole.
		self._async_senders: frozenset[Any] = frozenset()
		self._lock = threading.Lock()

	def _store(self, sender: Any, receivers: list[Any]) -> None:
		"""Replace the receiver tuple for `sender`, dropping the key when empty (caller holds the lock)."""
		if receivers:
			self._receivers[sender] = tuple(receivers)
		else:
			self._receivers.pop(sender, None)
		if any(_is_async_receiver(_resolve_receiver(entry)) for entry in receivers):
			self._async_senders = self._async_senders | {sender}
		elif sender in self._async_senders:
			self._async_senders = self._async_senders - {sender}

	def _has_async_receivers(self, sender: type[Model]) -> bool:
		"""Return whether an `async def` receiver is connected for `sender` or for every sender.

		Decided when receivers connect, from what they are (see `_is_async_receiver`): a sync
		function that returns an awaitable is not counted, and one whose weak reference died still is.
		"""
		senders = self._async_senders
		return bool(senders) and (None in senders or sender in senders)

	def connect(self, receiver: _Receiver, *, sender: type[Model] | None = None, weak: bool = False) -> None:
		"""Register `receiver` to be called when this signal is sent.

		Connecting the same receiver for the same sender again is a no-op, except
		that a strong connect replaces an earlier `weak=True` registration.

		Args:
		    receiver: Callable `(sender, instance, **kwargs)`, either a plain
		        function or an `async def` coroutine function (any callable
		        returning an awaitable); `send` runs an awaitable to completion
		        before it moves on (see `send` for where it runs).
		    sender: If given, only calls from this specific model class
		        trigger the receiver.  `None` means all senders.
		    weak: If `True`, store a weak reference so the receiver
		        can be garbage-collected without explicit disconnect.
		"""
		if weak:
			stored: Any = weakref.WeakMethod(receiver) if hasattr(receiver, "__self__") else weakref.ref(receiver)  # type: ignore[arg-type]
		else:
			stored = receiver
		with self._lock:
			live = [entry for entry in self._receivers.get(sender, ()) if _resolve_receiver(entry) is not None]
			for index, entry in enumerate(live):
				if _same_receiver(_resolve_receiver(entry), receiver):  # type: ignore[arg-type]
					if not weak and isinstance(entry, weakref.ReferenceType):
						# The caller now asks the signal to keep the receiver alive; left weak,
						# it would silently stop being called once collected.
						live[index] = stored
					break
			else:
				live.append(stored)
			self._store(sender, live)

	def disconnect(self, receiver: _Receiver, *, sender: type[Model] | None = None) -> bool:
		"""Remove a previously connected receiver.  Returns `True` if found."""
		with self._lock:
			found = False
			kept = []
			for entry in self._receivers.get(sender, ()):
				resolved = _resolve_receiver(entry)
				if resolved is None:
					continue
				if not found and _same_receiver(resolved, receiver):
					found = True
					continue
				kept.append(entry)
			self._store(sender, kept)
			return found

	def send(self, sender: type[Model], **kwargs: Any) -> list[tuple[_Receiver, Any]]:
		"""Emit this signal.  Returns `[(receiver, return_value), ...]`.

		Calls all receivers registered without a sender filter, then those
		registered for the specific `sender`.

		Receivers run one after another in the thread that sends the signal (a
		worker thread for the async model methods such as `asave`).  When a
		receiver returns an awaitable (an `async def` receiver), `send` runs it
		to completion before calling the next receiver and returns, and the
		response list holds the awaited result:

		- sent from a worker thread of obele's async API (`asave`, `adelete`,
		  `acreate`, `aget_or_create`, ...): on the event loop that awaited that
		  call, in a copy of the worker's context, so it sees the same scoped
		  database and transaction.  The worker blocks until it finishes, and
		  async writes it awaits (`await Other.acreate(...)`) do not queue behind
		  the write that sent the signal.  obele's async calls made by the
		  receiver run on threads of their own, not on the loop's default
		  executor, whose threads may all be workers waiting for receivers (a
		  receiver that hands work to that executor itself, with
		  `asyncio.to_thread` or `run_in_executor`, can still exhaust it when many
		  writes wait at once).  If that loop is not running when the signal is
		  sent, or the sending worker holds the process write lock (the sync
		  transaction of `aget_or_create`/`aupdate_or_create`, since the loop's
		  thread may be waiting for that lock), the next two rules apply instead.
		  If the loop closes, or stays stopped for about a second, while the
		  receiver is pending, the receiver task is cancelled and `RuntimeError`
		  is raised instead of waiting forever;
		- no event loop running in this thread: with `asyncio.run`, in a copy of
		  the current context (with a fresh loop that is never made the thread's
		  current loop, so a loop set with `asyncio.set_event_loop` stays set);
		- an event loop running in this thread (a sync method such as `save()`
		  called inside a coroutine): on a helper thread with its own event loop,
		  waited for.

		An asyncio `Task` or `Future` returned by a sync receiver is waited for
		only when its loop is running in another thread.  One bound to the
		sending thread's own running loop (fire-and-forget, such as `return
		asyncio.ensure_future(notify(instance))` in a `save()` called inside a
		coroutine) cannot be waited for without blocking that loop, so it is
		returned unawaited, as is one whose loop is not running.

		An exception raised by a receiver, sync or async, propagates to the caller
		and the remaining receivers are not called.  `save()` and `delete()` do
		not open a transaction of their own, so a failing `post_save`/`post_delete`
		receiver does not undo the write (wrap the call in `Database.transaction()`
		for that).
		"""
		receivers = self._receivers
		if not receivers:
			return []
		to_call = receivers.get(None, ())
		if sender is not None:
			to_call += receivers.get(sender, ())
		responses: list[tuple[_Receiver, Any]] = []
		for entry in to_call:
			resolved = _resolve_receiver(entry)
			if resolved is not None:  # weak references may have been collected
				result = resolved(sender, **kwargs)
				# `inspect.isawaitable`, minus its slow ABC check for the usual non-awaitable result.
				if result is not None and (
					hasattr(type(result), "__await__") or (type(result) is GeneratorType and inspect.isawaitable(result))
				):
					result = _run_awaitable(result)
				responses.append((resolved, result))
		return responses

	def has_receivers(self, sender: type[Model] | None = None) -> bool:
		"""Return `True` if any live receiver would be called (for `sender`, or at all)."""
		receivers = self._receivers
		keys = list(receivers) if sender is None else [None, sender]
		return any(_resolve_receiver(entry) is not None for key in keys for entry in receivers.get(key, ()))

	def __repr__(self) -> str:
		"""Return a debug representation with the live receiver count."""
		total = sum(1 for entries in list(self._receivers.values()) for entry in entries if _resolve_receiver(entry) is not None)
		return f"<Signal {self.name!r} receivers={total}>"


pre_save = Signal("pre_save", providing_args=["instance", "created"])
post_save = Signal("post_save", providing_args=["instance", "created"])
pre_delete = Signal("pre_delete", providing_args=["instance"])
post_delete = Signal("post_delete", providing_args=["instance"])
pre_create = Signal("pre_create", providing_args=["instance"])
post_create = Signal("post_create", providing_args=["instance"])


def receiver(signal: Signal | list[Signal], *, sender: type[Model] | None = None) -> Callable[[_Receiver], _Receiver]:
	"""Decorator to connect a function to one or more signals:

	@receiver(post_save, sender=User)
	def on_user_saved(sender, instance, created, **kwargs):
	    ...

	@receiver([pre_save, pre_delete])
	def audit_all(sender, instance, **kwargs):
	    ...

	@receiver(post_save, sender=Order)
	async def audit_order(sender, instance, created, **kwargs):
	    await AuditLog.acreate(order_id=instance.pk)

	`async def` receivers are awaited to completion by `Signal.send` before the
	operation continues (see `Signal.send` for the event loop they run on).
	"""
	signals = signal if isinstance(signal, (list, tuple)) else [signal]

	def decorator(fn: _Receiver) -> _Receiver:
		"""Connect `fn` to each target signal and return it unchanged."""
		for sig in signals:
			sig.connect(fn, sender=sender)
		return fn

	return decorator


__all__ = ["Signal", "pre_save", "post_save", "pre_delete", "post_delete", "pre_create", "post_create", "receiver"]
