"""`async def` signal receivers are awaited to completion (run these with `-W error`)."""

import asyncio
import concurrent.futures
import contextvars
import threading

import pytest
from obele import Database, IntegerField, Model, Signal, TextField, post_delete, post_save, pre_delete, pre_save

_DEADLINE = 20  # seconds; a deadlock fails the test instead of hanging it

_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("lim_sig_request_id", default=None)


class LimSigOrder(Model):
	table_name = "lim_sig_orders"
	name = TextField()
	total = IntegerField(default=0)


class LimSigAudit(Model):
	table_name = "lim_sig_audits"
	order_name = TextField()
	note = TextField(default="")


class LimSigLocked(Model):
	"""Its `save()` holds a sync root transaction (the process write lock) while it sends the save signals."""

	table_name = "lim_sig_locked"
	name = TextField()

	def save(self) -> None:
		with Database.transaction():
			super().save()


@pytest.fixture(autouse=True)
def tables():
	"""Create the tables and disconnect every receiver a test connected."""
	LimSigOrder.create_table()
	LimSigAudit.create_table()
	LimSigLocked.create_table()
	connected: list[tuple[Signal, object, object]] = []
	yield connected
	for signal, fn, sender in connected:
		signal.disconnect(fn, sender=sender)  # type: ignore[arg-type]


def _connect(connected, signal, fn, sender=LimSigOrder):
	signal.connect(fn, sender=sender)
	connected.append((signal, fn, sender))


def _audit_notes() -> list[str]:
	return [row.note for row in LimSigAudit.all()]


# ----------------------------------------------------------------- pre_save runs before the write


async def test_async_pre_save_modifies_instance_before_asave_writes(tables):
	async def shout(sender, instance, **kwargs):
		await asyncio.sleep(0)
		instance.name = instance.name.upper()

	_connect(tables, pre_save, shout)
	order = LimSigOrder(name="widget")
	await order.asave()
	assert LimSigOrder.get_by_pk(order.pk).name == "WIDGET"


def test_async_pre_save_modifies_instance_before_save_writes(tables):
	ran_in: list[threading.Thread] = []

	async def shout(sender, instance, **kwargs):
		await asyncio.sleep(0)
		ran_in.append(threading.current_thread())
		instance.name = instance.name.upper()

	_connect(tables, pre_save, shout)
	order = LimSigOrder(name="gadget")
	order.save()
	assert LimSigOrder.get_by_pk(order.pk).name == "GADGET"
	assert ran_in == [threading.current_thread()]  # asyncio.run in the sending thread


async def test_async_pre_delete_runs_before_adelete(tables):
	seen: list[int] = []

	async def before(sender, instance, **kwargs):
		seen.append(await LimSigOrder.filter(id=instance.pk).acount())

	_connect(tables, pre_delete, before)
	order = await LimSigOrder.acreate(name="gone")
	await order.adelete()
	assert seen == [1]


# ----------------------------------------------------------------- where the receiver runs


async def test_receiver_of_async_method_runs_on_awaiting_loop_with_caller_context(tables):
	seen: list[tuple[object, object]] = []

	async def record(sender, instance, **kwargs):
		seen.append((asyncio.get_running_loop(), _request_id.get()))

	_connect(tables, post_save, record)
	token = _request_id.set("req-7")
	try:
		await LimSigOrder.acreate(name="ctx")
	finally:
		_request_id.reset(token)
	assert seen == [(asyncio.get_running_loop(), "req-7")]


async def test_async_receiver_sees_scoped_database(tables, tmp_path):
	async def audit(sender, instance, **kwargs):
		await LimSigAudit.acreate(order_name=instance.name, note=Database.current_config()[0])

	_connect(tables, post_save, audit)
	scoped_path = str(tmp_path / "lim_sig_scoped.db")
	async with Database.using(scoped_path):
		await LimSigOrder.acreate_table()
		await LimSigAudit.acreate_table()
		await asyncio.wait_for(LimSigOrder.acreate(name="scoped"), _DEADLINE)
		assert [row.note for row in await LimSigAudit.aall()] == [scoped_path]
	assert _audit_notes() == []  # nothing reached the default database


async def test_save_called_inside_coroutine_runs_async_receiver(tables):
	seen: list[tuple[object, bool]] = []

	async def record(sender, instance, created, **kwargs):
		await asyncio.sleep(0)
		seen.append((threading.current_thread(), created))
		instance.total = 99

	_connect(tables, pre_save, record)
	order = LimSigOrder(name="inline")
	order.save()  # sync API called directly on the event loop's thread
	assert len(seen) == 1
	assert seen[0][0] is not threading.current_thread()  # a helper thread with its own loop
	assert seen[0][1] is True
	assert LimSigOrder.get_by_pk(order.pk).total == 99


def test_send_returns_awaited_result_in_order():
	signal = Signal("lim_sig_custom")
	order: list[str] = []

	async def first(sender, **kwargs):
		await asyncio.sleep(0.01)
		order.append("first")
		return 42

	def second(sender, **kwargs):
		order.append("second")
		return "sync"

	signal.connect(first)
	signal.connect(second)
	assert signal.send(LimSigOrder) == [(first, 42), (second, "sync")]
	assert order == ["first", "second"]


def test_recorded_loop_closed_falls_back_to_asyncio_run(tables):
	from obele.orm.database import _async_origin, _AsyncOrigin

	ran: list[str] = []

	async def record(sender, instance, **kwargs):
		ran.append(instance.name)

	_connect(tables, post_save, record)
	stale = asyncio.new_event_loop()
	stale.close()
	ctx = contextvars.copy_context()
	ctx.run(_async_origin.set, _AsyncOrigin(stale, True))
	ctx.run(LimSigOrder(name="late").save)
	assert ran == ["late"]


# ----------------------------------------------------------------- no deadlock on nested async writes


async def test_async_post_save_awaiting_acreate_outside_transaction(tables):
	async def audit(sender, instance, created, **kwargs):
		await LimSigAudit.acreate(order_name=instance.name, note="created" if created else "updated")

	_connect(tables, post_save, audit)
	order = await asyncio.wait_for(LimSigOrder.acreate(name="a1"), _DEADLINE)
	order.total = 5
	await asyncio.wait_for(order.asave(), _DEADLINE)
	assert _audit_notes() == ["created", "updated"]


async def test_async_receiver_can_open_async_transaction_and_get_or_create(tables):
	async def audit(sender, instance, **kwargs):
		async with Database.transaction():
			await LimSigAudit.acreate(order_name=instance.name, note="txn")

	_connect(tables, post_save, audit)
	order, created = await asyncio.wait_for(LimSigOrder.aget_or_create(name="g1"), _DEADLINE)
	assert created
	await asyncio.wait_for(order.asave(), _DEADLINE)
	assert _audit_notes() == ["txn", "txn"]


async def test_async_post_save_awaiting_acreate_inside_async_transaction(tables):
	in_txn: list[bool] = []

	async def audit(sender, instance, **kwargs):
		in_txn.append(Database.in_transaction())
		await LimSigAudit.acreate(order_name=instance.name, note="in-txn")

	_connect(tables, post_save, audit)

	async def body():
		async with Database.transaction():
			await LimSigOrder.acreate(name="t1")
			await LimSigOrder.acreate(name="t2")

	await asyncio.wait_for(body(), _DEADLINE)
	assert in_txn == [True, True]
	assert _audit_notes() == ["in-txn", "in-txn"]

	async def rolled_back():
		async with Database.transaction():
			await LimSigOrder.acreate(name="t3")
			raise RuntimeError("abort")

	with pytest.raises(RuntimeError, match="abort"):
		await asyncio.wait_for(rolled_back(), _DEADLINE)
	assert _audit_notes() == ["in-txn", "in-txn"]  # the receiver's write belonged to the transaction


async def test_async_post_save_inside_sync_transaction_on_thread(tables):
	def sync_receiver(sender, instance, **kwargs):
		LimSigAudit(order_name=instance.name, note="sync").save()

	async def async_receiver(sender, instance, **kwargs):
		await LimSigAudit.acreate(order_name=instance.name, note="async")

	_connect(tables, post_save, sync_receiver)
	_connect(tables, post_save, async_receiver)

	def work():
		with Database.transaction():
			LimSigOrder(name="s1").save()

	await asyncio.wait_for(asyncio.to_thread(work), _DEADLINE)
	assert _audit_notes() == ["sync", "async"]


# ----------------------------------------------------------------- exceptions


async def test_async_receiver_exception_propagates_from_asave(tables):
	async def refuse(sender, instance, **kwargs):
		await asyncio.sleep(0)
		raise PermissionError("nope")

	_connect(tables, pre_save, refuse)
	with pytest.raises(PermissionError, match="nope"):
		await LimSigOrder(name="x").asave()
	assert LimSigOrder.count() == 0


def test_async_receiver_exception_propagates_from_save(tables):
	async def refuse(sender, instance, **kwargs):
		raise PermissionError("nope")

	_connect(tables, pre_save, refuse)
	with pytest.raises(PermissionError, match="nope"):
		LimSigOrder(name="x").save()
	assert LimSigOrder.count() == 0


# ----------------------------------------------------------------- two event loops at once


def test_receivers_on_two_event_loops_in_two_threads(tables):
	barrier = threading.Barrier(2, timeout=_DEADLINE)
	seen: dict[str, tuple[object, object]] = {}
	errors: list[BaseException] = []

	async def audit(sender, instance, **kwargs):
		await asyncio.sleep(0.05)  # both receivers are in flight together
		seen[instance.name] = (asyncio.get_running_loop(), threading.current_thread())
		await LimSigAudit.acreate(order_name=instance.name, note=instance.name)

	_connect(tables, post_save, audit)
	loops: dict[str, object] = {}

	def run(name: str) -> None:
		async def main():
			loops[name] = asyncio.get_running_loop()
			barrier.wait()
			await asyncio.wait_for(LimSigOrder.acreate(name=name), _DEADLINE)

		try:
			asyncio.run(main())
		except BaseException as exc:
			errors.append(exc)

	threads = [threading.Thread(target=run, args=(name,)) for name in ("left", "right")]
	for thread in threads:
		thread.start()
	for thread in threads:
		thread.join(_DEADLINE * 2)
	assert errors == []
	assert seen["left"][0] is loops["left"] and seen["right"][0] is loops["right"]
	assert seen["left"][1] is threads[0] and seen["right"][1] is threads[1]
	assert sorted(_audit_notes()) == ["left", "right"]


async def test_async_post_delete_awaits_write(tables):
	async def audit(sender, instance, **kwargs):
		await LimSigAudit.acreate(order_name="deleted", note="deleted")

	_connect(tables, post_delete, audit)
	order = await LimSigOrder.acreate(name="d1")
	await asyncio.wait_for(order.adelete(), _DEADLINE)
	assert _audit_notes() == ["deleted"]


def test_receiver_returning_plain_awaitable_is_awaited():
	signal = Signal("lim_sig_awaitable")

	class Ready:
		def __await__(self):
			yield from asyncio.sleep(0).__await__()
			return "ready"

	def returns_awaitable(sender, **kwargs):
		return Ready()

	signal.connect(returns_awaitable)
	assert signal.send(LimSigOrder) == [(returns_awaitable, "ready")]


# ----------------------------------------------------------------- repair round: starvation, write lock, futures, loops


def _run_with_deadline(main) -> None:
	"""Run `main()` with `asyncio.run` on a daemon thread; a deadlock fails the test instead of hanging it."""
	errors: list[BaseException] = []

	def run() -> None:
		try:
			asyncio.run(main())
		except BaseException as exc:
			errors.append(exc)

	thread = threading.Thread(target=run, daemon=True)
	thread.start()
	thread.join(_DEADLINE)
	assert not thread.is_alive(), "deadlock"
	if errors:
		raise errors[0]


def test_concurrent_asaves_in_async_transaction_do_not_starve_small_executor(tables):
	async def audit(sender, instance, **kwargs):
		await LimSigAudit.acreate(order_name=instance.name, note="txn")

	_connect(tables, post_save, audit)
	executor = concurrent.futures.ThreadPoolExecutor(2)

	async def main():
		asyncio.get_running_loop().set_default_executor(executor)
		async with Database.transaction():
			await asyncio.gather(*(LimSigOrder(name=f"o{i}").asave() for i in range(4)))

	_run_with_deadline(main)
	assert LimSigOrder.count() == 4
	assert sorted(row.order_name for row in LimSigAudit.all()) == ["o0", "o1", "o2", "o3"]


def test_receiver_fanning_out_async_writes_does_not_starve_small_executor(tables):
	async def audit(sender, instance, **kwargs):
		if instance.name == "root":
			await asyncio.gather(*(LimSigOrder(name=f"c{i}").asave() for i in range(4)))
		await LimSigAudit.acreate(order_name=instance.name, note="fan")

	_connect(tables, post_save, audit)
	executor = concurrent.futures.ThreadPoolExecutor(1)

	async def main():
		asyncio.get_running_loop().set_default_executor(executor)
		await LimSigOrder.acreate(name="root")

	_run_with_deadline(main)
	assert sorted(row.order_name for row in LimSigAudit.all()) == ["c0", "c1", "c2", "c3", "root"]


def test_async_receiver_under_sync_transaction_while_loop_runs_sync_save(tables):
	# The worker holds the process write lock (a sync root transaction in a `save()` override), so the
	# receiver runs there with `asyncio.run`: the loop's thread may be blocked on that lock meanwhile.
	ran: list[str] = []

	async def slow(sender, instance, **kwargs):
		await asyncio.sleep(0.2)
		ran.append(instance.name)

	_connect(tables, pre_save, slow, LimSigLocked)

	async def sync_write_on_loop():
		await asyncio.sleep(0.05)
		LimSigAudit(order_name="loop", note="sync").save()  # blocks the loop thread on the write lock

	async def main():
		await asyncio.gather(LimSigLocked(name="a").asave(), sync_write_on_loop())

	_run_with_deadline(main)
	assert ran == ["a"]
	assert LimSigLocked.count() == 1 and LimSigAudit.count() == 1


def test_returned_tasks_are_waited_for_only_on_another_threads_loop(tables):
	# A task of a loop running in another thread is waited for, and its result is the response.
	background = asyncio.new_event_loop()
	runner = threading.Thread(target=background.run_forever, daemon=True)
	runner.start()
	try:

		async def slow() -> str:
			await asyncio.sleep(0.05)
			return "background"

		async def start():
			return asyncio.ensure_future(slow())

		task = asyncio.run_coroutine_threadsafe(start(), background).result(_DEADLINE)
		signal = Signal("lim_sig_task")

		def returns_task(sender, **kwargs):
			return task

		signal.connect(returns_task)
		assert signal.send(LimSigOrder) == [(returns_task, "background")]
	finally:
		background.call_soon_threadsafe(background.stop)
		runner.join(_DEADLINE)
		background.close()

	# A fire-and-forget task on the sending thread's own running loop is returned unawaited.
	done: list[str] = []

	async def notify(instance):
		done.append(instance.name)

	def fire_and_forget(sender, instance, **kwargs):
		return asyncio.ensure_future(notify(instance))

	_connect(tables, post_save, fire_and_forget)

	async def main():
		LimSigOrder(name="ff").save()
		assert done == []
		await asyncio.sleep(0.05)

	asyncio.run(main())
	assert done == ["ff"]


def test_sync_save_with_async_receiver_keeps_threads_current_event_loop(tables):
	ran: list[str] = []

	async def record(sender, instance, **kwargs):
		ran.append(instance.name)

	_connect(tables, post_save, record)
	loop = asyncio.new_event_loop()
	asyncio.set_event_loop(loop)
	try:
		LimSigOrder(name="kept").save()
		assert asyncio.get_event_loop() is loop
		assert loop.run_until_complete(asyncio.sleep(0, "usable")) == "usable"
	finally:
		asyncio.set_event_loop(None)
		loop.close()
	assert ran == ["kept"]


def test_worker_gives_up_when_awaiting_loop_stays_stopped(tables):
	started: list[str] = []

	async def slow(sender, instance, **kwargs):
		started.append(instance.name)
		await asyncio.sleep(_DEADLINE)

	_connect(tables, pre_save, slow)
	executor = concurrent.futures.ThreadPoolExecutor(1)
	loop = asyncio.new_event_loop()
	loop.set_default_executor(executor)
	try:
		with pytest.raises(TimeoutError):
			loop.run_until_complete(asyncio.wait_for(LimSigOrder(name="late").asave(), 0.1))
		# The loop is now stopped but not closed; the worker must not wait for it forever.
		closer = threading.Thread(target=executor.shutdown, daemon=True)
		closer.start()
		closer.join(_DEADLINE)
		assert not closer.is_alive(), "worker still waiting on a stopped loop"
		assert started == ["late"]
		assert LimSigOrder.count() == 0  # the pre_save receiver failed, so nothing was written
		loop.run_until_complete(asyncio.sleep(0.01))  # deliver the receiver task's cancellation
	finally:
		loop.close()


# ----------------------------------------------------------------- repair round 2: receivers of aget_or_create, spare threads


async def test_receivers_of_aget_or_create_and_aupdate_or_create_run_on_awaiting_loop(tables):
	# An `asyncio.Event` of the awaiting loop, set by another task: awaiting it from another loop fails.
	gate = asyncio.Event()
	seen: list[tuple[str, bool, bool]] = []

	async def approve(sender, instance, created, **kwargs):
		await asyncio.wait_for(gate.wait(), _DEADLINE)
		seen.append((instance.name, created, asyncio.get_running_loop() is awaiting))

	_connect(tables, post_save, approve)
	awaiting = asyncio.get_running_loop()

	async def opener():
		await asyncio.sleep(0.05)
		gate.set()

	for call in (
		lambda: LimSigOrder.aget_or_create(name="g"),
		lambda: LimSigOrder.aupdate_or_create(name="u"),
		lambda: LimSigOrder.aupdate_or_create(name="u", defaults={"total": 3}),
	):
		gate.clear()
		setter = asyncio.create_task(opener())
		await asyncio.wait_for(call(), _DEADLINE)
		await setter
	assert seen == [("g", True, True), ("u", True, True), ("u", False, True)]
	assert sorted((row.name, row.total) for row in LimSigOrder.all()) == [("g", 0), ("u", 3)]


async def test_aget_or_create_async_receiver_failure_rolls_everything_back(tables):
	loops: list[object] = []

	async def audit_then_refuse(sender, instance, **kwargs):
		loops.append(asyncio.get_running_loop())
		await LimSigAudit.acreate(order_name=instance.name, note="before-refusal")
		raise PermissionError("refused")

	_connect(tables, post_save, audit_then_refuse)
	with pytest.raises(PermissionError, match="refused"):
		await asyncio.wait_for(LimSigOrder.aget_or_create(name="r"), _DEADLINE)
	assert loops == [asyncio.get_running_loop()]
	assert LimSigOrder.count() == 0 and LimSigAudit.count() == 0  # the receiver's write belonged to the transaction
	assert not Database.in_transaction()


async def test_concurrent_aget_or_create_with_async_receiver_creates_once(tables):
	seen: list[tuple[str, bool]] = []

	async def record(sender, instance, created, **kwargs):
		await asyncio.sleep(0.01)
		seen.append((instance.name, asyncio.get_running_loop() is awaiting))

	_connect(tables, pre_save, record)
	awaiting = asyncio.get_running_loop()
	results = await asyncio.wait_for(asyncio.gather(*(LimSigOrder.aget_or_create(name="same") for _ in range(5))), _DEADLINE)
	assert sorted(created for _, created in results) == [False, False, False, False, True]
	assert len({instance.pk for instance, _ in results}) == 1
	assert LimSigOrder.count() == 1
	assert seen == [("same", True)]


class _AsyncCallable:
	def __init__(self, seen: list[tuple[str, bool]]) -> None:
		self.seen = seen

	async def __call__(self, sender, instance, **kwargs):
		self.seen.append(("callable", asyncio.get_running_loop() is _awaiting_loop.get()))

	async def method(self, sender, instance, **kwargs):
		self.seen.append(("method", asyncio.get_running_loop() is _awaiting_loop.get()))


_awaiting_loop: contextvars.ContextVar[object] = contextvars.ContextVar("lim_sig_awaiting_loop", default=None)


async def test_every_kind_of_async_receiver_of_aget_or_create_runs_on_awaiting_loop(tables):
	import functools

	seen: list[tuple[str, bool]] = []

	async def tagged(tag, sender, instance, **kwargs):
		seen.append((tag, asyncio.get_running_loop() is _awaiting_loop.get()))

	def decorate(fn):
		@functools.wraps(fn)
		def wrapper(*args, **kwargs):
			return fn(*args, **kwargs)

		return wrapper

	holder = _AsyncCallable(seen)
	receivers = {
		"partial": functools.partial(tagged, "partial"),
		"method": holder.method,
		"callable": holder,
		"wrapped": decorate(functools.partial(tagged, "wrapped")),
	}
	token = _awaiting_loop.set(asyncio.get_running_loop())
	try:
		for name, fn in receivers.items():
			_connect(tables, post_save, fn)
			seen.clear()
			await asyncio.wait_for(LimSigOrder.aget_or_create(name=name), _DEADLINE)
			assert seen == [(name, True)]
			tables.pop()
			post_save.disconnect(fn, sender=LimSigOrder)
	finally:
		_awaiting_loop.reset(token)


def test_signal_tracks_whether_an_async_receiver_is_connected():
	signal = Signal("lim_sig_tracking")

	def plain(sender, **kwargs):
		return None

	async def coro(sender, **kwargs):
		return None

	signal.connect(plain, sender=LimSigOrder)
	assert not signal._has_async_receivers(LimSigOrder)
	signal.connect(coro, sender=LimSigOrder)
	assert signal._has_async_receivers(LimSigOrder) and not signal._has_async_receivers(LimSigAudit)
	signal.disconnect(coro, sender=LimSigOrder)
	assert not signal._has_async_receivers(LimSigOrder)
	signal.connect(coro)  # every sender
	assert signal._has_async_receivers(LimSigOrder) and signal._has_async_receivers(LimSigAudit)
	signal.disconnect(coro)
	assert not signal._has_async_receivers(LimSigAudit)


async def test_async_receiver_hand_offs_reuse_a_spare_thread_that_exits_when_idle(tables, monkeypatch):
	from obele.orm import database
	from obele.orm.database import athread

	monkeypatch.setattr(database, "_SPARE_IDLE_SECONDS", 0.3)
	threads: list[threading.Thread] = []

	async def audit(sender, instance, **kwargs):
		for _ in range(3):
			threads.append(await athread(threading.current_thread))
			await LimSigAudit.acreate(order_name=instance.name, note="spare")

	_connect(tables, post_save, audit)
	await asyncio.wait_for(LimSigOrder.acreate(name="reuse"), _DEADLINE)
	assert len(threads) == 3 and threads[0] is threads[1] is threads[2]  # one thread served every hand-off
	assert threads[0] is not threading.current_thread()
	opened = Database.status()["open_connections"]  # the idle spare thread's connection included
	await asyncio.to_thread(threads[0].join, _DEADLINE)
	assert not threads[0].is_alive()  # idle for longer than the timeout: it exited
	assert Database.status()["open_connections"] == opened - 1  # and closed its connection
	assert _audit_notes() == ["spare", "spare", "spare"]


_EXIT_SCRIPT = """
import asyncio, sys, threading, time
from obele import Database, Model, TextField, post_save
from obele.orm.database import athread

Database.configure(sys.argv[1])


class ExitItem(Model):
	table_name = "lim_sig_exit_items"
	name = TextField()


ExitItem.create_table()


def slow_write():
	time.sleep(1.0)
	ExitItem.create(name="late")


async def receiver(sender, instance, **kwargs):
	if instance.name == "first":
		asyncio.ensure_future(athread(slow_write))  # still running on a spare thread at exit
		await asyncio.sleep(0.05)  # (the task hands it off)
		await athread(time.sleep, 0)  # on another spare thread, left idle


post_save.connect(receiver, sender=ExitItem)


async def main():
	await ExitItem.acreate(name="first")
	await asyncio.sleep(0.2)
	spare = [t for t in threading.enumerate() if t.name.endswith("receiver-io")]
	print("spare", len(spare), flush=True)


asyncio.run(main())
"""


def test_spare_threads_finish_writes_but_never_delay_interpreter_exit(tmp_path):
	import os
	import subprocess
	import sys
	import time

	import obele

	script = tmp_path / "exit_probe.py"
	script.write_text(_EXIT_SCRIPT)
	db_path = str(tmp_path / "exit_probe.db")
	env = {**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(obele.__file__))}
	started = time.monotonic()
	done = subprocess.run([sys.executable, str(script), db_path], capture_output=True, text=True, timeout=25, env=env)
	elapsed = time.monotonic() - started
	assert done.returncode == 0, done.stderr
	assert "spare 2" in done.stdout  # one idle, one busy (the idle timeout is 30 seconds)
	assert elapsed < 20
	Database.configure(db_path)
	assert [row["name"] for row in Database.fetchall("SELECT name FROM lim_sig_exit_items ORDER BY id")] == ["first", "late"]
