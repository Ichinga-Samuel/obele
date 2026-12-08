"""Regression tests for the findings of the independent review handbook (`docs/review/`).

Each test reproduces a recorded defect or closes a recorded test gap; the docstring names the
handbook page and finding.
"""

import asyncio
import contextlib
import datetime
import enum
import functools
import gc
import logging
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
import uuid
import weakref

import pytest
from obele import (
	KV,
	BlobField,
	BooleanField,
	ConfigurationError,
	Count,
	Database,
	DatabaseError,
	EmailField,
	F,
	FieldValidationError,
	ForeignKeyField,
	IntegerField,
	JSONField,
	KVStore,
	MigrationError,
	Model,
	Q,
	RealField,
	SearchIndex,
	Signal,
	SlugField,
	SoftDeleteMixin,
	Subquery,
	TextField,
	TimestampField,
	TimestampMixin,
	UUIDField,
	create_all,
)
from obele.orm.exceptions import ORMError, RecordNotFoundError
from obele.orm.signals import _same_receiver
from obele.orm.sql import validate_identifier

# --------------------------------------------------------------------------- models


class RfAuthor(Model):
	table_name = "rf_authors"
	name = TextField()
	age = IntegerField(default=0)


class RfBook(Model):
	table_name = "rf_books"
	title = TextField()
	pages = IntegerField(default=100)
	author = ForeignKeyField(to=RfAuthor, related_name="books")


class RfPerson(Model):
	table_name = "rf_people"
	name = TextField()
	age = IntegerField(column_name="age_years", default=0)
	data = JSONField(default=dict)


class RfFlags(Model):
	table_name = "rf_flags"
	name = TextField()
	flag = BooleanField(default=False)
	ratio = RealField(nullable=True, min_value=0)
	stamp = TimestampField(nullable=True)
	blob = BlobField(nullable=True)


class RfLevel(enum.IntEnum):
	LOW = 1
	HIGH = 2


class RfColor(str, enum.Enum):
	RED = "red"


class RfLevelField(IntegerField):
	python_type = RfLevel


class RfTier(Model):
	table_name = "rf_tiers"
	id = RfLevelField(primary_key=True)
	label = TextField()


class RfMember(Model):
	table_name = "rf_members"
	name = TextField()
	tier = ForeignKeyField(to=RfTier)


class RfArticle(TimestampMixin, SoftDeleteMixin, Model):
	table_name = "rf_articles"
	title = TextField()


def in_transaction(conn: sqlite3.Connection) -> bool:
	"""Whether `conn` has an open transaction (False once it is closed)."""
	try:
		return conn.in_transaction
	except sqlite3.ProgrammingError:
		return False


def seed_people() -> None:
	RfPerson.create_table()
	for name, age in (("Alice", 30), ("Bob", 25), ("Carol", 35)):
		RfPerson.create(name=name, age=age)


def seed_library() -> tuple[RfAuthor, RfAuthor]:
	create_all([RfAuthor, RfBook])
	ann = RfAuthor.create(name="Ann", age=40)
	ben = RfAuthor.create(name="Ben", age=50)
	RfAuthor.create(name="Cid", age=60)  # author 3 with no books, so author ids differ from book ids below
	for title, pages, author in (("a1", 100, ann), ("a2", 200, ann), ("b1", 300, ben)):
		RfBook.create(title=title, pages=pages, author=author)
	return ann, ben


class StatementLog(logging.Handler):
	def __init__(self) -> None:
		super().__init__(logging.DEBUG)
		self.statements: list[str] = []

	def emit(self, record: logging.LogRecord) -> None:
		self.statements.append(record.getMessage())


@pytest.fixture
def sql_log():
	"""Capture every SQL statement the library logs."""
	Database.configure("file::memory:?cache=shared", log_queries=True)
	handler = StatementLog()
	logger = logging.getLogger("obele")
	logger.addHandler(handler)
	previous = logger.level
	logger.setLevel(logging.DEBUG)
	yield handler.statements
	logger.removeHandler(handler)
	logger.setLevel(previous)


# ---------------------------------------------------------------- foundations


class TestFoundations:
	def test_identifiers_must_match_exactly(self):
		"""Foundations F1: `$` with `re.match` accepted a trailing newline."""
		with pytest.raises(ValueError):
			validate_identifier("users\n")
		with pytest.raises(ValueError):
			KVStore("kv\n")

	def test_configuration_error_is_an_orm_error(self):
		"""Foundations test gap: `ConfigurationError` must stay catchable as both `ORMError` and `ValueError`."""
		with pytest.raises(ORMError):
			Database.configure(":memory:", pragmas={"cache_size": "1;DROP"})

	def test_unsafe_pragmas_raise_configuration_error(self):
		"""Foundations F3: `ConfigurationError` was exported but never raised; it stays a `ValueError`."""
		with pytest.raises(ConfigurationError, match="unsafe pragma"):
			Database.configure(":memory:", pragmas={"cache_size": "1; DROP"})
		assert issubclass(ConfigurationError, ValueError)


# ------------------------------------------------------------------- database


class TestDatabase:
	def test_closed_connection_does_not_leave_the_write_lock_held(self, tmp_path):
		"""Database F1: `_release_txn_conn` raised on a closed connection before the lock was released."""
		Database.configure(str(tmp_path / "f1.db"))
		Database.execute("CREATE TABLE t (x INTEGER)")
		with pytest.raises(DatabaseError), Database.transaction():
			Database.execute("INSERT INTO t VALUES (1)")
			Database.close_all()
		assert not Database._write_lock.locked()
		Database.execute("INSERT INTO t VALUES (2)")
		assert Database.fetch_value("SELECT count(*) FROM t") == 1

	def test_cancelling_during_begin_leaves_no_open_transaction(self, tmp_path, monkeypatch):
		"""Database F2: a task cancelled during BEGIN stranded a connection in an open transaction."""
		Database.configure(str(tmp_path / "f2.db"))
		Database.execute("CREATE TABLE t (x INTEGER)")
		original = Database._checkout_txn_conn

		def slow_checkout():
			time.sleep(0.2)
			return original()

		async def main():
			with monkeypatch.context() as patch:
				patch.setattr(Database, "_checkout_txn_conn", slow_checkout)
				with pytest.raises(TimeoutError):
					await asyncio.wait_for(Database.transaction().__aenter__(), 0.05)
				# The worker finishes in the background; its transaction is then rolled back and released.
				deadline = time.monotonic() + 10
				while Database._get_async_lock().locked() and time.monotonic() < deadline:
					await asyncio.sleep(0.05)
			assert not Database._get_async_lock().locked()
			async with Database.transaction():
				await Database.aexecute("INSERT INTO t VALUES (1)")

		asyncio.run(main())
		assert Database.fetch_value("SELECT count(*) FROM t") == 1
		binding = Database._global_binding
		# The cancelled BEGIN's connection must not be left inside a transaction, pooled or not.
		assert not any(in_transaction(conn) for conn in (*binding.owned, *binding.txn_pool))

	def test_tasks_sharing_a_transaction_run_statements_one_at_a_time(self):
		"""Database F12: tasks sharing one async transaction ran statements concurrently on its connection."""

		async def main():
			await Database.aexecute("CREATE TABLE t (v INTEGER)")
			failures = []
			for _ in range(10):
				async with Database.transaction():
					results = await asyncio.gather(
						*(Database.aexecute("INSERT INTO t VALUES (?)", [i]) for i in range(20)), return_exceptions=True
					)
					failures += [r for r in results if isinstance(r, BaseException)]
					assert await Database.afetch_value("SELECT count(*) FROM t") > 0
			return failures, await Database.afetch_value("SELECT count(*) FROM t")

		failures, rows = asyncio.run(main())
		assert failures == [] and rows == 200

	def test_concurrent_nested_blocks_never_commit_a_failed_block(self):
		"""Database F13: SAVEPOINT and its stack entry were separate steps, so racing blocks could commit a failure."""

		async def trial():
			await Database.aexecute("DELETE FROM t")
			blocks = {1: Database.transaction(), 2: Database.transaction()}
			both_entered, top_left = asyncio.Event(), asyncio.Event()
			entered: list[int] = []

			async def child(v):
				block = blocks[v]
				try:
					async with block:  # both SAVEPOINTs are issued at once from two worker threads
						entered.append(v)
						if len(entered) == 2:
							both_entered.set()
						await both_entered.wait()
						if Database._txn.get().open_savepoints[-1] == block._savepoint:
							return  # the innermost block exits first
						await top_left.wait()
						await Database.aexecute("INSERT INTO t VALUES (?)", [v])
						raise RuntimeError("block fails")
				except (RuntimeError, DatabaseError):
					pass
				finally:
					both_entered.set()
					if block._savepoint is None:
						top_left.set()

			async with Database.transaction():
				await asyncio.gather(child(1), child(2))
			return await Database.afetch_value("SELECT count(*) FROM t")

		async def main():
			await Database.aexecute("CREATE TABLE t (v INTEGER)")
			return [await trial() for _ in range(100)]

		assert set(asyncio.run(main())) == {0}

	def test_event_loop_shutdown_while_a_transaction_is_opening(self, tmp_path, monkeypatch):
		"""Database F14: `asyncio.run` shutdown cancelled the worker, so its open transaction was never rolled back."""
		Database.configure(str(tmp_path / "f14.db"), pragmas={"busy_timeout": 1000})
		Database.execute("CREATE TABLE t (v INTEGER)")
		original = Database._checkout_txn_conn
		opening = threading.Event()

		def slow_checkout():
			opening.set()
			time.sleep(0.2)  # the worker is still opening the transaction when the loop shuts down
			return original()

		monkeypatch.setattr(Database, "_checkout_txn_conn", slow_checkout)

		async def main():
			async def writer():
				async with Database.transaction():
					await Database.aexecute("INSERT INTO t VALUES (1)")

			asyncio.create_task(writer())
			await asyncio.to_thread(opening.wait, 10)  # return while writer() is inside __aenter__

		asyncio.run(main())
		monkeypatch.undo()
		Database.execute("INSERT INTO t VALUES (2)")  # raised `database is locked` when the connection was stranded
		binding = Database._global_binding
		assert not any(in_transaction(conn) for conn in (*binding.owned, *binding.txn_pool))

	def test_event_loop_shutdown_while_a_transaction_commits(self, tmp_path, monkeypatch):
		"""Database F14: at shutdown the connection was released (and rolled back) while its COMMIT still ran."""
		from obele.orm.database import Transaction

		Database.configure(str(tmp_path / "f14_exit.db"))
		Database.execute("CREATE TABLE t (v INTEGER)")
		events = []
		original_finish = Transaction._finish
		original_release = Database._release_txn_conn.__func__
		committing = threading.Event()

		def slow_finish(self, exc_type):
			committing.set()
			time.sleep(0.2)  # the worker is about to COMMIT when the loop shuts down
			original_finish(self, exc_type)
			events.append("committed")

		def traced_release(cls, conn):
			events.append("released")
			original_release(cls, conn)

		monkeypatch.setattr(Transaction, "_finish", slow_finish)
		monkeypatch.setattr(Database, "_release_txn_conn", classmethod(traced_release))

		async def main():
			async def writer():
				async with Database.transaction():
					await Database.aexecute("INSERT INTO t VALUES (1)")

			asyncio.create_task(writer())
			await asyncio.to_thread(committing.wait, 10)  # return while writer() is inside __aexit__

		asyncio.run(main())
		assert events == ["committed", "released"]
		assert Database.fetch_value("SELECT count(*) FROM t") == 1

	def test_async_lock_registry_is_safe_across_threads(self, monkeypatch):
		"""Database F15: pruning closed loops iterated the shared registry while another thread added its loop."""
		errors: list[BaseException] = []
		others: list[threading.Thread] = []

		async def gate():
			Database._get_async_lock()

		def register_from_another_thread():
			try:
				asyncio.run(gate())
			except BaseException as exc:  # pragma: no cover - the failure being tested for
				errors.append(exc)

		class Registry(weakref.WeakKeyDictionary):
			def __iter__(self):
				keys = super().__iter__()
				yield next(keys)
				if not others:  # pause mid-iteration while another thread registers its loop
					others.append(threading.Thread(target=register_from_another_thread, daemon=True))
					others[0].start()
					others[0].join(0.3)  # with the registry lock it waits; without, it inserts now
				yield from keys

		registry = Registry()
		existing = asyncio.new_event_loop()
		registry[existing] = asyncio.Lock()
		monkeypatch.setattr(Database, "_async_locks", registry)
		try:
			asyncio.run(gate())  # "dictionary changed size during iteration" without the lock
			others[0].join(10)
		finally:
			existing.close()
		assert errors == [] and not others[0].is_alive()

	def test_overlapping_nested_blocks_fail_loudly(self):
		"""Database F3: concurrent nested blocks released each other's savepoints and committed a failed block."""
		Database.execute("CREATE TABLE t (x INTEGER)")

		async def main():
			a_entered, b_entered = asyncio.Event(), asyncio.Event()

			async def first():
				async with Database.transaction():
					await Database.aexecute("INSERT INTO t VALUES (1)")
					a_entered.set()
					await b_entered.wait()

			async def second():
				await a_entered.wait()
				async with Database.transaction():
					await Database.aexecute("INSERT INTO t VALUES (2)")
					b_entered.set()
					await asyncio.sleep(0.05)
					raise RuntimeError("second block fails")

			async with Database.transaction():
				return await asyncio.gather(first(), second(), return_exceptions=True)

		results = asyncio.run(main())
		assert isinstance(results[0], DatabaseError) and "innermost" in str(results[0])
		assert isinstance(results[1], RuntimeError)
		assert [row[0] for row in Database.fetchall("SELECT x FROM t")] == [1], "the failed block's row must not commit"

	def test_executemany_rolls_back_when_the_parameters_raise(self, tmp_path):
		"""Database F4: a Python exception from the parameter iterator left BEGIN IMMEDIATE open."""
		path = str(tmp_path / "f4.db")
		Database.configure(path)
		Database.execute("CREATE TABLE t (x INTEGER)")

		def rows():
			yield (1,)
			raise ValueError("bad row")

		with pytest.raises(ValueError):
			Database.executemany("INSERT INTO t VALUES (?)", rows())
		assert not Database._connection().in_transaction
		Database.execute("INSERT INTO t VALUES (2)")
		with contextlib.closing(sqlite3.connect(path)) as other:
			assert other.execute("SELECT x FROM t").fetchall() == [(2,)]

	def test_async_returning_results_are_drained_under_the_write_lock(self):
		"""Database F5: concurrent autocommit RETURNING statements hit `database table is locked`."""
		Database.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x INTEGER)")
		errors: list[BaseException] = []

		def work():
			try:
				for i in range(150):
					Database._execute_result("INSERT INTO t (x) VALUES (?) RETURNING id", [i])
			except BaseException as exc:
				errors.append(exc)

		threads = [threading.Thread(target=work) for _ in range(4)]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join()
		assert errors == []
		assert Database.fetch_value("SELECT count(*) FROM t") == 600

	def test_anonymous_memory_uri_is_shared_by_all_connections(self):
		"""Database F6: `file::memory:` without cache=shared gave every connection a private database."""
		Database.configure("file::memory:")
		Database.execute("CREATE TABLE t (x INTEGER)")
		with Database.transaction():
			Database.execute("INSERT INTO t VALUES (1)")
		seen = []
		worker = threading.Thread(target=lambda: seen.append(Database.fetch_value("SELECT count(*) FROM t")))
		worker.start()
		worker.join()
		assert seen == [1]

	def test_tables_lists_names_that_only_look_reserved(self):
		"""Database F7: `NOT LIKE 'sqlite_%'` hid tables such as `sqlite1`."""
		Database.execute("CREATE TABLE sqlite1 (x)")
		assert "sqlite1" in Database.tables()

	def test_active_context_objects_cannot_be_reentered(self):
		"""Database F8: re-entering a Transaction or DatabaseScope object corrupted it."""
		transaction = Database.transaction()
		with transaction, pytest.raises(RuntimeError), transaction:
			pass
		with transaction:  # sequential reuse is fine
			pass
		scope = Database.using(":memory:")
		with scope, pytest.raises(RuntimeError), scope:
			pass

	def test_database_class_repr_shows_the_binding(self):
		"""Database F10: the diagnostic repr lived on instances, which the library never creates."""
		Database.configure(":memory:")
		assert repr(Database).startswith("<Database path='file:obele_mem_")

	def test_locks_of_closed_event_loops_are_released(self):
		"""Database F11: a contended per-loop lock kept its closed loop alive forever."""
		Database.execute("CREATE TABLE t (x INTEGER)")

		async def contended():
			await asyncio.gather(*(Database.aexecute("INSERT INTO t VALUES (1)") for _ in range(5)))

		asyncio.run(contended())
		asyncio.run(contended())
		gc.collect()

		async def count_locks():
			Database._get_async_lock()
			return len(Database._async_locks)

		assert asyncio.run(count_locks()) == 1


# --------------------------------------------------------------------- fields


class TestFields:
	def test_boolean_filters_use_the_assignment_vocabulary(self):
		"""Fields F1: `filter(flag="off")` matched the true rows (`to_db` used truthiness)."""
		RfFlags.create_table()
		RfFlags.create(name="on", flag=True)
		RfFlags.create(name="off", flag=False)
		for word in ("off", "false", "no", "0"):
			assert RfFlags.filter(flag=word).values_list("name", flat=True).all() == ["off"]
		RfFlags.filter(name="on").update(flag="off", validate=False)
		assert RfFlags.filter(flag=True).count() == 0

	def test_foreign_key_to_a_custom_integer_key_round_trips(self):
		"""Fields F4: loaded FK values skipped the target's conversion, so saving a loaded row failed."""
		create_all([RfTier, RfMember])
		RfTier.create(id=2, label="high")
		RfMember.create(name="m", tier=RfLevel.HIGH)
		member = RfMember.get(name="m")
		assert member.tier is RfLevel.HIGH
		member.name = "renamed"
		member.save()
		assert RfMember.get(name="renamed").tier is RfLevel.HIGH

	def test_real_field_rejects_nan_and_overflow(self):
		"""Fields F3: NaN passed bounds and SQLite stored NULL; huge ints raised a bare OverflowError."""
		RfFlags.create_table()
		with pytest.raises(FieldValidationError, match="NaN"):
			RfFlags.create(name="x", ratio=float("nan"))
		with pytest.raises(FieldValidationError):
			RfFlags.create(name="x", ratio=10**400)
		with pytest.raises(FieldValidationError, match=">= 0"):
			RfFlags.create(name="x", ratio=-1.0)

	def test_timestamp_filters_accept_iso_strings(self):
		"""Fields F6: ISO strings worked on assignment but raised in filters."""
		RfFlags.create_table()
		RfFlags.create(name="t", stamp=datetime.datetime(2024, 1, 2, tzinfo=datetime.UTC))
		assert RfFlags.filter(stamp="2024-01-02T00:00:00+00:00").count() == 1

	def test_slug_and_email_reject_a_trailing_newline(self):
		"""Fields F7: `re.match` with `$` accepted `"my-slug\\n"`."""
		with pytest.raises(FieldValidationError):
			SlugField().validate("my-slug\n")
		with pytest.raises(FieldValidationError):
			EmailField().validate("a@example.com\n")

	def test_json_field_errors_are_field_errors(self):
		"""Fields F8/F9: undecodable bytes raised UnicodeDecodeError; NaN produced invalid JSON."""
		field = JSONField()
		field.__set_name__(object, "data")
		with pytest.raises(FieldValidationError):
			field.from_db(b"\xff\xfe\x00")
		with pytest.raises(FieldValidationError):
			field.to_db({"x": float("nan")})

	def test_non_finite_float_defaults_are_rejected_in_ddl(self):
		"""Fields F9: an `inf` default was stored as the text 'inf'."""
		field = RealField(default=float("inf"))
		field.__set_name__(object, "score")
		with pytest.raises(ValueError, match="non-finite"):
			field.column_ddl()

	def test_real_field_nan_is_rejected_at_assignment_and_validation(self):
		"""Fields test gap: the NaN checks in `to_python` and `validate` were each masked by the other."""
		with pytest.raises(FieldValidationError):
			RfFlags(name="x", ratio=float("nan"))
		with pytest.raises(FieldValidationError):
			RfFlags._fields["ratio"].validate(float("nan"))

	def test_nullable_boolean_round_trips_none(self):
		"""Fields test gap: `BooleanField.to_db(None)` was never exercised."""

		class RfMaybe(Model):
			table_name = "rf_maybe"
			flag = BooleanField(nullable=True)

		RfMaybe.create_table()
		RfMaybe.create(flag=None)
		assert RfMaybe.get(id=1).flag is None and RfMaybe.filter(flag=None).count() == 1

	def test_blob_field_rejects_integers(self):
		"""Fields F10: assigning `3` stored three zero bytes."""
		RfFlags.create_table()
		with pytest.raises(FieldValidationError):
			RfFlags(name="x", blob=3)
		stored = RfFlags.create(name="y", blob=bytearray(b"ok")).blob
		assert type(stored) is bytes and stored == b"ok"
		raw = RfFlags.create(name="z", blob=b"raw")
		assert raw.blob == b"raw" and RfFlags.get(name="z").blob == b"raw"

	def test_validators_run_on_save_and_bulk_create(self):
		"""Fields test gap: the documented `validators=` option was never exercised."""

		def no_bob(value):
			if value == "Bob":
				raise FieldValidationError("no Bob")

		class RfValidated(Model):
			table_name = "rf_validated"
			name = TextField(validators=[no_bob])

		RfValidated.create_table()
		with pytest.raises(FieldValidationError, match="no Bob"):
			RfValidated.create(name="Bob")
		with pytest.raises(FieldValidationError, match="no Bob"):
			RfValidated.bulk_create([{"name": "Bob"}])
		assert RfValidated.create(name="Ann").name == "Ann"


# --------------------------------------------------------------------- models


class TestModels:
	def test_related_name_conflict_does_not_poison_later_definitions(self):
		"""Models F1: after one accessor conflict every later model definition failed."""

		class RfOwner(Model):
			table_name = "rf_owners"
			name = TextField()

		with pytest.raises(ValueError, match="already exists"):

			class RfPet(Model):
				table_name = "rf_pets"
				owner = ForeignKeyField(to=RfOwner, related_name="name")

		class RfUnrelated(Model):
			table_name = "rf_unrelated"
			x = TextField()

		from obele.orm.model import _model_registry

		assert not any(key.endswith(":RfPet") for key in _model_registry)

	def test_a_failed_definition_is_undone_completely(self):
		"""Models F15: accessors and cached targets of a failed definition survived it."""

		class RfTag(Model):
			table_name = "rf_tags"
			name = TextField()

		class RfShelter(Model):
			table_name = "rf_shelters"
			name = TextField()

		# (a) the first key installs `Tag.pets`, the second collides; `Tag.pets` must be removed again.
		with pytest.raises(ValueError, match="already exists"):

			class RfPet2(Model):
				table_name = "rf_pets2"
				tag = ForeignKeyField(to=RfTag, related_name="pets")
				shelter = ForeignKeyField(to=RfShelter, related_name="name")

		assert "pets" not in RfTag.__dict__ and "pets" not in RfTag.__dict__.get("_reverse_relations", {})

		class RfAnimal(Model):
			table_name = "rf_animals"
			tag = ForeignKeyField(to=RfTag, related_name="pets")

		assert RfTag.pets.related_model is RfAnimal

		# (c) a string key that resolved to the failed class re-resolves to the corrected one.
		class RfCollar(Model):
			table_name = "rf_collars"
			dog = ForeignKeyField(to="RfDog", related_name="collars")

		with pytest.raises(ValueError, match="already exists"):

			class RfDog(Model):
				table_name = "rf_dogs"
				shelter = ForeignKeyField(to=RfShelter, related_name="name")

		class RfDog(Model):  # noqa: F811 - the corrected definition
			table_name = "rf_dogs"
			shelter = ForeignKeyField(to=RfShelter, related_name="dogs")

		assert RfCollar._fields["dog"].related_model is RfDog
		assert RfDog.collars.related_model is RfCollar

		# Models F17: the failing entry is another model's pending key (its accessor collides with a field).
		class RfLeash(Model):
			table_name = "rf_leashes"
			cat = ForeignKeyField(to="RfCat", related_name="name")

		with pytest.raises(ValueError, match="already exists"):

			class RfCat(Model):
				table_name = "rf_cats"
				name = TextField()

		class RfCat(Model):  # noqa: F811 - the corrected definition
			table_name = "rf_cats"
			title = TextField()

		assert RfLeash._fields["cat"].related_model is RfCat
		assert RfCat.name.related_model is RfLeash

	def test_two_models_cannot_claim_one_accessor(self):
		"""Models F2: a second model using the same related_name was silently ignored."""

		class RfBlog(Model):
			table_name = "rf_blogs"
			name = TextField()

		class RfPost(Model):
			table_name = "rf_posts"
			blog = ForeignKeyField(to=RfBlog, related_name="items")

		with pytest.raises(ValueError, match="already used by RfPost"):

			class RfComment(Model):
				table_name = "rf_comments"
				blog = ForeignKeyField(to=RfBlog, related_name="items")

	def test_redefined_source_rebinds_an_existing_accessor(self):
		"""Models F3: with the target defined first, a redefined source kept the stale accessor."""

		class RfShelf(Model):
			table_name = "rf_shelves"
			name = TextField()

		def define():
			class RfItem(Model):
				table_name = "rf_items"
				shelf = ForeignKeyField(to=RfShelf, related_name="entries")

			return RfItem

		define()
		current = define()
		assert RfShelf._reverse_relations["entries"].related_model is current

	def test_migrate_never_drops_a_table_named_like_its_scratch_table(self):
		"""Models F4: `DROP TABLE IF EXISTS {table}__new` destroyed a user table."""
		RfAuthor.create_table()
		Database.execute("CREATE TABLE rf_authors__new (precious TEXT)")
		Database.execute("INSERT INTO rf_authors__new VALUES ('keep')")
		Database.execute("ALTER TABLE rf_authors ADD COLUMN legacy TEXT")
		with pytest.raises(MigrationError, match="Cannot rebuild 'rf_authors': a table named 'rf_authors__new' already exists"):
			RfAuthor.migrate(allow_drop=True)
		assert Database.fetch_value("SELECT precious FROM rf_authors__new") == "keep"

	def test_rebuilding_a_parent_checks_its_children(self):
		"""Models F5: renaming a referenced parent key 'succeeded' and broke the child table."""
		Database.execute_script(
			"""
			CREATE TABLE rf_parent (pid INTEGER PRIMARY KEY, name TEXT NOT NULL);
			CREATE TABLE rf_child (id INTEGER PRIMARY KEY, parent INTEGER REFERENCES rf_parent(pid));
			INSERT INTO rf_parent VALUES (1, 'p');
			INSERT INTO rf_child VALUES (1, 1);
			"""
		)

		class RfParent(Model):
			table_name = "rf_parent"
			name = TextField()

		with pytest.raises(MigrationError):
			RfParent.migrate(rename_fields={"id": "pid"})
		assert [row["name"] for row in Database.fetchall("PRAGMA table_info(rf_parent)")] == ["pid", "name"]

	def test_equality_and_hash_follow_the_concrete_class(self):
		"""Models F6: a subclass row in another table compared equal but hashed differently."""

		class RfBase(Model):
			table_name = "rf_base"
			name = TextField()

		class RfSub(RfBase):
			table_name = "rf_sub"

		base = RfBase(id=1, name="a", _persisted=True)
		sub = RfSub(id=1, name="a", _persisted=True)
		assert base != sub and sub != base
		twin = RfBase(id=1, name="b", _persisted=True)
		assert base == twin and hash(base) == hash(twin)

	def test_colliding_index_names_are_reported(self):
		"""Models F7: `ord.item_sku` and `ord_item.sku` both mapped to `idx_ord_item_sku`."""

		class RfOrd(Model):
			table_name = "ord"
			item_sku = TextField(index=True)

		class RfOrdItem(Model):
			table_name = "ord_item"
			sku = TextField(index=True)

		RfOrd.create_table()
		with pytest.raises(DatabaseError, match="already used by table 'ord'"):
			RfOrdItem.create_table()

	def test_callable_defaults_backfill_each_row(self):
		"""Models F8: a callable default was evaluated once for the whole backfill."""
		Database.execute_script(
			"CREATE TABLE rf_tokens (id INTEGER PRIMARY KEY, name TEXT NOT NULL); INSERT INTO rf_tokens (name) VALUES ('a'), ('b'), ('c');"
		)

		class RfToken(Model):
			table_name = "rf_tokens"
			name = TextField()
			token = UUIDField(default=uuid.uuid4, unique=True)

		RfToken.migrate()
		assert len(set(RfToken.values_list("token", flat=True).all())) == 3

	def test_a_completed_rename_passed_again_keeps_the_data(self):
		"""Models F14: repeating an applied rename in a later rebuild replaced the column with its default."""
		Database.execute_script(
			"CREATE TABLE rf_renamed (id INTEGER PRIMARY KEY, handle TEXT); INSERT INTO rf_renamed (handle) VALUES ('ace');"
		)

		class RfRenamed(Model):
			table_name = "rf_renamed"
			nick = TextField(nullable=True)

		RfRenamed.migrate(rename_fields={"nick": "handle"})

		class RfRenamed(Model):  # noqa: F811 - a later version of the model adds a column
			table_name = "rf_renamed"
			nick = TextField(nullable=True)
			score = IntegerField(default=0)

		RfRenamed.migrate(rename_fields={"nick": "handle"})
		assert Database.fetchall("SELECT nick, score FROM rf_renamed")[0][:] == ("ace", 0)

	def test_index_name_collisions_ignore_letter_case(self):
		"""Models F16: index names were compared case-sensitively although SQLite names are not."""

		class RfOrdUpper(Model):
			table_name = "ORDX"
			item_sku = TextField(index=True)

		class RfOrdxItem(Model):
			table_name = "ordx_item"
			sku = TextField(index=True)

		RfOrdUpper.create_table()
		with pytest.raises(DatabaseError, match="already used by table 'ORDX'"):
			RfOrdxItem.create_table()
		Database.execute("CREATE TABLE NOTEX (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")

		class RfNote(Model):
			table_name = "notex"
			body = TextField(index=True)

		RfNote.migrate()
		RfNote.migrate()  # the model's own index, stored under another letter case, is not foreign
		assert Database.fetch_value("SELECT count(*) FROM sqlite_master WHERE type = 'index' AND name = 'idx_notex_body'") == 1

	def test_mistyped_rename_is_rejected(self):
		"""Models F9: a rename from a missing column silently dropped the old column's data."""
		Database.execute_script(
			"CREATE TABLE rf_handles (id INTEGER PRIMARY KEY, handle TEXT); INSERT INTO rf_handles (handle) VALUES ('ace');"
		)

		class RfHandle(Model):
			table_name = "rf_handles"
			nick = TextField(nullable=True)

		with pytest.raises(MigrationError, match="no such column"):
			RfHandle.migrate(rename_fields={"nick": "handel"})
		assert Database.fetch_value("SELECT handle FROM rf_handles") == "ace"

	def test_rebuild_reports_views_it_breaks(self, caplog):
		"""Models F10: a view using a removed column broke silently."""
		RfAuthor.create_table()
		Database.execute("ALTER TABLE rf_authors ADD COLUMN legacy TEXT")
		Database.execute("CREATE VIEW rf_legacy AS SELECT legacy FROM rf_authors")
		with caplog.at_level("WARNING", logger="obele"):
			RfAuthor.migrate(allow_drop=True)
		assert any("rf_legacy" in record.getMessage() for record in caplog.records)

	def test_bulk_create_pairs_keys_as_sqlite_stores_them(self):
		"""Models F13: a NULL auto key, or a key SQLite converts by column affinity, raised KeyError."""
		RfAuthor.create_table()
		created = RfAuthor.bulk_create([RfAuthor(name="a").to_dict(), RfAuthor(name="b").to_dict()])
		assert [(a.pk, a.name) for a in created] == [(1, "a"), (2, "b")]
		mixed = RfAuthor.bulk_create([{"id": 10, "name": "ten"}, {"id": None, "name": "auto"}], validate=False)
		assert [(a.pk, a.name) for a in mixed] == [(10, "ten"), (11, "auto")]
		assert [(a.pk, a.name) for a in RfAuthor.bulk_create([{"id": "7", "name": "seven"}], validate=False)] == [(7, "seven")]
		# Models F18: keys SQLite converts in ways `_affinity` does not model keep input order.
		several = RfAuthor.bulk_create([{"id": "9.0", "name": "nine"}, {"id": "3.0", "name": "three"}], validate=False)
		assert [(a.pk, a.name) for a in several] == [(9, "nine"), (3, "three")]
		strings = RfAuthor.bulk_create([{"id": "27", "name": "b"}, {"id": "23", "name": "a"}], validate=False)
		assert [(a.pk, a.name) for a in strings] == [(27, "b"), (23, "a")]

		class RfSku(Model):
			table_name = "rf_skus"
			code = TextField(primary_key=True)
			label = TextField()

		RfSku.create_table()
		assert [(c.code, c.label) for c in RfSku.bulk_create([{"code": 7, "label": "x"}], validate=False)] == [("7", "x")]
		converted = RfSku.bulk_create([{"code": 9, "label": "n"}, {"code": 3, "label": "t"}, {"code": True, "label": "b"}], validate=False)
		assert [(c.code, c.label) for c in converted] == [("9", "n"), ("3", "t"), ("1", "b")]

	def test_bulk_create_does_not_rely_on_returning_order(self, monkeypatch):
		"""Models F11: `bulk_create` must pair rows by key even when RETURNING rows come back reversed."""
		RfAuthor.create_table()
		original = RfAuthor._load_rows.__func__
		monkeypatch.setattr(RfAuthor, "_load_rows", classmethod(lambda cls, rows: list(reversed(original(cls, rows)))))
		keyed = RfAuthor.bulk_create([{"id": 5, "name": "five"}, {"id": 2, "name": "two"}])
		assert [(a.pk, a.name) for a in keyed] == [(5, "five"), (2, "two")]
		auto = RfAuthor.bulk_create([{"name": "p"}, {"name": "q"}])
		assert [a.name for a in auto] == ["p", "q"] and auto[0].pk < auto[1].pk
		converted = RfAuthor.bulk_create([{"id": "27", "name": "b"}, {"id": "23", "name": "a"}], validate=False)
		assert [(a.pk, a.name) for a in converted] == [(27, "b"), (23, "a")]  # matched through `_affinity`
		nulls = RfAuthor.bulk_create([{"id": 40, "name": "x"}, {"id": None, "name": "y"}, {"id": None, "name": "z"}])
		assert [(a.pk, a.name) for a in nulls] == [(40, "x"), (41, "y"), (42, "z")]  # NULL keys sorted as rowids

	def test_unwritable_loaded_json_does_not_block_saving_other_fields(self):
		"""Fields F12: a row with NaN in a JSON column (as older releases stored it) could not be saved at all."""
		RfPerson.create_table()
		Database.execute("INSERT INTO rf_people (name, age_years, data) VALUES (?, ?, ?)", ["a", 1, '{"x":NaN}'])
		person = RfPerson.get(name="a")
		assert not person.is_dirty
		person.name = "b"
		person.save()
		assert Database.fetch_value("SELECT name FROM rf_people") == "b"
		Database.execute("UPDATE rf_people SET data = 'NaN'")
		bare = RfPerson.get(name="b")
		bare.age = 2
		bare.save()
		assert Database.fetch_value("SELECT age_years FROM rf_people") == 2
		person.data = {"y": float("nan")}  # a changed value containing NaN is still rejected when written
		with pytest.raises(FieldValidationError):
			person.save()

	def test_bulk_create_pairs_rows_by_primary_key(self):
		"""Models F11: RETURNING rows were paired with inputs by position, which SQLite does not guarantee."""
		RfAuthor.create_table()
		created = RfAuthor.bulk_create([{"id": 9, "name": "nine"}, {"id": 3, "name": "three"}, {"id": 5, "name": "five"}])
		assert [(a.pk, a.name) for a in created] == [(9, "nine"), (3, "three"), (5, "five")]

		class RfCode(Model):
			table_name = "rf_codes"
			code = TextField(primary_key=True)
			label = TextField()

		RfCode.create_table()
		with pytest.raises(FieldValidationError, match="requires a value"):
			RfCode.bulk_create([{"label": "no key"}])
		assert [c.code for c in RfCode.bulk_create([{"code": "b", "label": "x"}, {"code": "a", "label": "y"}])] == ["b", "a"]
		# This SQLite returns RETURNING rows in insert order, so feed the pairing step a reversed list.
		chunk = [(0, [9, "nine"]), (1, [3, "three"])]
		returned = [RfAuthor(id=3, name="three"), RfAuthor(id=9, name="nine")]
		assert [(i, a.name) for i, a in RfAuthor._pair_returned(("id", "name"), chunk, returned)] == [(0, "nine"), (1, "three")]
		auto = RfAuthor._pair_returned(("name",), [(0, ["p"]), (1, ["q"])], [RfAuthor(id=8, name="q"), RfAuthor(id=7, name="p")])
		assert [(i, a.name) for i, a in auto] == [(0, "p"), (1, "q")]

	def test_annotation_aliases_cannot_shadow_columns(self):
		"""Models F12 / Queries P10: an alias equal to a column silently returned the column."""
		seed_people()
		with pytest.raises(ValueError, match="conflicts"):
			RfPerson.annotate(age=F("age") * 2)
		with pytest.raises(ValueError, match="conflicts"):
			RfPerson.annotate(age_years=F("age") * 2)


# -------------------------------------------------------------------- queries


class TestQueries:
	def names(self, qs) -> list[str]:
		return sorted(person.name for person in qs.all())

	def test_nested_set_operations_are_grouped(self):
		"""Queries P1: `a.difference(b.union(c))` was evaluated left to right."""
		seed_people()
		everyone = RfPerson.filter()
		combined = everyone.difference(RfPerson.filter(name="Alice").union(RfPerson.filter(name="Bob")))
		assert self.names(combined) == ["Carol"]

	def test_ordered_and_limited_operands_are_allowed(self):
		"""Queries P2: ordered or sliced operands produced invalid compound SQL."""
		seed_people()
		youngest = RfPerson.order_by("age")[:1]
		oldest = RfPerson.order_by("-age")[:1]
		assert self.names(youngest.union(oldest)) == ["Bob", "Carol"]

	def test_annotations_survive_set_operations(self):
		"""Queries P3: annotations were dropped after `union()`."""
		seed_people()
		doubled = RfPerson.annotate(twice=F("age") * 2)
		rows = doubled.filter(name="Alice").union(doubled.filter(name="Bob")).all()
		assert sorted(row._annotations["twice"] for row in rows) == [50, 60]

	def test_wrapped_aggregates_group_per_row(self):
		"""Queries P4: `Count(...) + 0` aggregated the whole table into one row."""
		seed_library()
		rows = RfAuthor.annotate(n=Count("books__id") + 0).order_by("name").all()
		assert [(a.name, a.n) for a in rows] == [("Ann", 2), ("Ben", 1), ("Cid", 0)]

	def test_having_works_with_aggregate_and_subquery(self):
		"""Queries P5: `having()` then `aggregate()`/`Subquery` failed with `no such column`."""
		seed_library()
		prolific = RfAuthor.annotate(cnt=Count("books__id")).having(cnt__gte=2)
		assert prolific.aggregate("SUM", "age") == 40
		assert RfAuthor.filter(id__in=Subquery(prolific)).values_list("name", flat=True).all() == ["Ann"]

	def test_defer_rejects_the_primary_key(self):
		"""Queries P6: `defer("id")` made saved instances insert duplicates."""
		seed_people()
		with pytest.raises(ValueError, match="primary key"):
			RfPerson.defer("id")

	def test_exclude_spellings_agree(self):
		"""Queries P7: `exclude(Q1, Q2)` negated each condition, `exclude(a=, b=)` their conjunction."""
		seed_people()
		RfPerson.create(name="Dave", age=30)  # matches only one of the two conditions, so it must stay
		by_q = RfPerson.exclude(Q(name="Alice"), Q(age=30))
		by_kwargs = RfPerson.exclude(name="Alice", age=30)
		assert self.names(by_q) == self.names(by_kwargs) == ["Bob", "Carol", "Dave"]
		assert RfPerson.exclude().count() == 4

	def test_order_by_after_union_uses_column_names(self):
		"""Queries P8: ordering a set operation by a renamed field failed."""
		seed_people()
		combined = RfPerson.filter(name="Alice").union(RfPerson.filter(name="Bob"))
		assert [p.name for p in combined.order_by("age").all()] == ["Bob", "Alice"]

	def test_row_counts_must_be_integers(self):
		"""Queries P11 / Foundations F2: `limit(1.5)` reached the SQL text."""
		seed_people()
		with pytest.raises(TypeError):
			RfPerson.limit(1.5)
		with pytest.raises(TypeError):
			RfPerson.offset("2")
		with pytest.raises(TypeError):
			RfPerson.filter()[0.5:2]
		with pytest.raises(TypeError):
			RfPerson.filter()[True]

	def test_q_rejects_non_q_operands(self):
		"""Queries P12: `Q & 1` failed later with an internal error."""
		with pytest.raises(TypeError):
			Q(name="x") & 1

	def test_distinct_applies_after_union_all(self):
		"""Queries P13: `distinct()` was ignored after a set operation."""
		seed_people()
		alice = RfPerson.filter(name="Alice")
		assert alice.union(alice, all=True).count() == 2
		assert alice.union(alice, all=True).distinct().count() == 1

	def test_reflected_modulo(self):
		"""Queries P14: `7 % F("x")` raised TypeError."""
		seed_people()
		assert RfPerson.annotate(r=100 % F("age")).get(name="Alice").r == 10

	def test_last_and_latest_respect_windows(self):
		"""Queries F1/F15: `limit(2).last()` returned a row outside the window; `latest("-age")` ignored the sign."""
		seed_people()
		window = RfPerson.order_by("id").limit(2)
		assert window.last().name == "Bob"
		with pytest.raises(ValueError):
			window.latest("age")
		assert RfPerson.latest("-age").name == "Bob"
		assert RfPerson.earliest("-age").name == "Carol"

	def test_aggregate_does_not_change_the_callers_queryset(self):
		"""Queries F2: aggregating over a relation added a join to the caller's queryset."""
		seed_library()
		authors = RfAuthor.filter()
		before = authors.as_sql()
		assert authors.aggregate("SUM", "books__pages") == 600
		assert authors.as_sql() == before and authors.count() == 3

	def test_subquery_selects_the_projected_field(self):
		"""Queries F3: `Subquery(values_list("author"))` selected the primary key instead."""
		seed_library()
		big_books = RfBook.filter(pages__gte=300).values_list("author")
		assert RfAuthor.filter(id__in=big_books).values_list("name", flat=True).all() == ["Ben"]

	def test_update_from_a_scalar_subquery(self):
		"""Queries F4: `update(col=<queryset>)` produced invalid SQL."""
		seed_library()
		total = Subquery(RfBook.filter(title="b1").values_list("pages"))
		assert RfAuthor.filter(name="Cid").update(age=total) == 1
		assert RfAuthor.get(name="Cid").age == 300

	def test_pattern_lookups_reject_none(self):
		"""Queries F5: `contains=None` matched the text 'None'."""
		seed_people()
		with pytest.raises(ValueError, match="is_null"):
			RfPerson.filter(name__contains=None)

	def test_prefetch_cannot_combine_with_projections(self):
		"""Queries F6: `prefetch_related(...).values(...)` raised AttributeError."""
		seed_library()
		with pytest.raises(ValueError, match="values"):
			RfAuthor.prefetch_related("books").values("name").all()

	def test_row_counts_render_as_plain_integers(self):
		"""Queries F17: an `int` subclass could format itself into the LIMIT/OFFSET clause."""

		class Sneaky(int):
			def __format__(self, spec):
				return "(SELECT 100)"

		seed_people()
		sql = RfPerson.order_by("id").limit(Sneaky(1)).offset(Sneaky(1)).as_sql()[0]
		assert sql.endswith("LIMIT 1 OFFSET 1")
		assert self.names(RfPerson.order_by("id").limit(Sneaky(1))) == ["Alice"]

	def test_in_bulk_applies_a_window_once(self):
		"""Queries F18: chunked `in_bulk` applied the queryset's LIMIT to every chunk."""
		RfAuthor.create_table()
		RfAuthor.bulk_create([{"name": f"x{i}"} for i in range(1500)])
		assert len(RfAuthor.order_by("id").limit(1).in_bulk(list(range(1, 1504)))) == 1
		assert len(RfAuthor.order_by("id").offset(1499).in_bulk(list(range(1, 1504)))) == 1
		assert len(RfAuthor.in_bulk()) == 1500

	def test_row_count_edge_values(self):
		"""Queries test gap: negative, boolean and zero windows, and windows on `last`/`earliest`."""
		seed_people()
		for bad in (lambda: RfPerson.limit(-1), lambda: RfPerson.offset(-1), lambda: RfPerson.filter()[-1:]):
			with pytest.raises(ValueError):
				bad()
		with pytest.raises(TypeError):
			RfPerson.limit(True)
		assert RfPerson.order_by("id").limit(0).last() is None
		assert RfPerson.order_by("id").offset(1).last().name == "Carol"
		with pytest.raises(ValueError):
			RfPerson.order_by("id")[1:].earliest("age")
		with pytest.raises(TypeError):
			Q(name="x") | 1

	def test_in_bulk_prefetches_and_chunks(self, sql_log):
		"""Queries F7/F9: `in_bulk` ignored prefetch; long IN lists were not chunked."""
		ann, _ = seed_library()
		found = RfAuthor.prefetch_related("books").in_bulk([ann.pk])
		assert "_prefetch_books" in vars(found[ann.pk])
		RfAuthor.bulk_create([{"name": f"x{i}"} for i in range(1500)])
		sql_log.clear()
		assert len(RfAuthor.in_bulk(list(range(1, 1504)))) == 1503
		selects = [q for q in sql_log if q.startswith("SQL") and "FROM rf_authors" in q]
		assert len(selects) == 2 and all(q.count("?") <= 900 for q in selects)

	def test_like_patterns_are_not_serialized(self):
		"""Queries F8: `data__like` JSON-encoded the pattern and matched nothing."""
		RfPerson.create_table()
		RfPerson.create(name="x", data={"key": 1})
		RfPerson.create(name="y", data={"other": 2})
		assert [p.name for p in RfPerson.filter(data__like="%key%")] == ["x"]

	def test_prefetch_chunks_many_parents(self, sql_log):
		"""Queries F9: prefetching more parents than the SQLite variable limit failed."""
		create_all([RfAuthor, RfBook])
		authors = RfAuthor.bulk_create([{"name": f"a{i}"} for i in range(1000)])
		RfBook.bulk_create([{"title": f"t{i}", "author": authors[i].pk} for i in range(0, 1000, 10)])
		sql_log.clear()
		loaded = RfAuthor.prefetch_related("books").all()
		assert sum(len(a.books.all()) for a in loaded) == 100
		# 1000 parent keys go out in IN lists of at most 900, below SQLite's historical 999-variable limit.
		book_selects = [s for s in sql_log if s.startswith("SQL") and "FROM rf_books" in s]
		assert len(book_selects) == 2 and all(s.count("?") <= 900 for s in book_selects)

	def test_values_wins_over_only(self):
		"""Queries F10: `values(...).only(...)` silently returned None for requested fields."""
		seed_people()
		assert RfPerson.values("name", "age").only("name").get(name="Alice") == {"name": "Alice", "age": 30}

	def test_aggregate_after_union(self):
		"""Queries F11: `aggregate()` after `union()` failed with `no such column`."""
		seed_people()
		combined = RfPerson.filter(name="Alice").union(RfPerson.filter(name="Bob"))
		assert combined.aggregate("SUM", "age") == 55

	def test_explicit_inner_join_wins(self):
		"""Queries F14: an existing LEFT join was reused when INNER was requested."""
		seed_library()
		assert "INNER JOIN" in RfBook.filter(author__name="Ann").join("author").as_sql()[0]
		assert "INNER JOIN" in RfBook.join("author").filter(author__name="Ann").as_sql()[0]

	def test_unknown_prefetch_names_fail_immediately(self):
		"""Queries finding: an unknown prefetch name was only reported when rows came back."""
		create_all([RfAuthor, RfBook])
		with pytest.raises(ValueError, match="Unknown reverse relation"):
			RfAuthor.prefetch_related("bookz")

	def test_misspelled_lookup_names_the_lookups(self):
		"""Queries finding: `age__gtx` was reported as a relation problem."""
		seed_people()
		with pytest.raises(ValueError, match="gte"):
			RfPerson.filter(age__gtx=1)

	# ---- test gaps from the test-suite evidence map

	def test_reverse_managers_and_prefetch_separate_parents(self):
		"""Tests gap: reverse relations and prefetch were only tested with one parent."""
		ann, ben = seed_library()
		assert sorted(b.title for b in ann.books.all()) == ["a1", "a2"]
		assert [b.title for b in ben.books.all()] == ["b1"]
		loaded = {a.name: sorted(b.title for b in a.books.all()) for a in RfAuthor.prefetch_related("books").all()}
		assert loaded == {"Ann": ["a1", "a2"], "Ben": ["b1"], "Cid": []}

	def test_queryset_update_validates_plain_values(self):
		"""Tests gap: nothing checked that `QuerySet.update()` validates values, not only converts them."""
		RfFlags.create_table()
		RfFlags.create(name="a", ratio=1.0)
		with pytest.raises(FieldValidationError):
			RfFlags.filter(name="a").update(ratio=-1.0)
		assert RfFlags.get(name="a").ratio == 1.0
		assert RfFlags.filter(name="a").update(ratio=-1.0, validate=False) == 1
		assert RfFlags.get(name="a").ratio == -1.0

	def test_update_writes_only_dirty_columns(self, sql_log):
		"""Tests gap: nothing checked that UPDATE sends only the changed columns."""
		RfPerson.create_table()
		person = RfPerson.create(name="Alice", age=30)
		sql_log.clear()
		person.age = 31
		person.save()
		updates = [s for s in sql_log if s.startswith("SQL") and "UPDATE" in s]
		assert len(updates) == 1 and "age_years = ?" in updates[0] and "name" not in updates[0].split("WHERE")[0]

	def test_only_and_defer_narrow_the_select(self):
		"""Tests gap: `only()`/`defer()` could have done nothing without a test failing."""
		seed_people()
		only_sql, defer_sql = RfPerson.only("name").as_sql()[0], RfPerson.defer("data").as_sql()[0]
		assert "rf_people.*" not in only_sql and "rf_people.name" in only_sql and "rf_people.data" not in only_sql
		assert "rf_people.*" not in defer_sql and "rf_people.age_years" in defer_sql and "rf_people.data" not in defer_sql
		assert RfPerson.only("name").get(name="Alice").age is None
		deferred = RfPerson.defer("data").get(name="Alice")
		assert deferred.age == 30 and deferred.data is None  # deferred columns load as None

	def test_union_removes_duplicates_and_union_all_keeps_them(self):
		"""Tests gap: UNION and UNION ALL were not distinguished."""
		seed_people()
		alice = RfPerson.filter(name="Alice")
		assert alice.union(alice).count() == 1
		assert alice.union(alice, all=True).count() == 2

	def test_comparison_lookups_at_the_boundary(self):
		"""Tests gap: no `gt`/`lt` test had a row equal to the threshold."""
		seed_people()
		assert self.names(RfPerson.filter(age__gt=30)) == ["Carol"]
		assert self.names(RfPerson.filter(age__gte=30)) == ["Alice", "Carol"]
		assert self.names(RfPerson.filter(age__lt=30)) == ["Bob"]
		assert self.names(RfPerson.filter(age__lte=30)) == ["Alice", "Bob"]


# -------------------------------------------------------- services and store


class TestServices:
	def test_cursor_pagination_rejects_limits_and_slices(self):
		"""Pagination test gap: only `offset()` was checked among the pre-sliced querysets."""
		seed_people()
		with pytest.raises(ValueError, match="sliced"):
			RfPerson.order_by("id").limit(2).cursor_paginate(per_page=2)
		with pytest.raises(ValueError, match="sliced"):
			RfPerson.order_by("id")[:2].cursor_paginate(per_page=2)

	def test_created_at_is_kept_by_later_saves(self):
		"""Mixins test gap: nothing checked that `created_at` survives an update."""
		RfArticle.create_table()
		article = RfArticle.create(title="one")
		first = article.created_at
		time.sleep(0.01)
		article.title = "two"
		article.save()
		reloaded = RfArticle.get(id=article.pk)
		assert reloaded.created_at == first and reloaded.updated_at > first

	def test_cursor_pagination_rejects_sliced_querysets_and_missing_cursors(self):
		"""Pagination F2/F3: pre-sliced querysets and projections without the cursor were mis-paged."""
		seed_people()
		with pytest.raises(ValueError, match="sliced"):
			RfPerson.order_by("id").offset(1).cursor_paginate(per_page=2)
		with pytest.raises(ValueError, match="cursor_field"):
			RfPerson.order_by("id").values("name").cursor_paginate(per_page=2)

	def test_method_wrappers_are_deduplicated_and_disconnected(self):
		"""Signals F8: `partial(...).__call__` receivers were stored twice and could not be disconnected."""
		bucket: list = []
		call = functools.partial(bucket.append, 1)
		signal = Signal("wrappers")
		signal.connect(call.__call__)
		signal.connect(call.__call__)
		assert "receivers=1" in repr(signal)
		assert signal.disconnect(call.__call__) is True and "receivers=0" in repr(signal)
		d: dict = {}
		assert not _same_receiver(d.__setitem__, d.__delitem__)
		assert _same_receiver(d.__setitem__, d.__setitem__)

	def test_bound_methods_of_two_objects_are_distinct(self):
		"""Signals test gap: receivers were never compared across methods and instances."""

		class Handler:
			def h(self, **kwargs):
				pass

			def g(self, **kwargs):
				pass

		a, b = Handler(), Handler()
		signal = Signal("bound")
		for receiver in (a.h, a.g, b.h, a.h):
			signal.connect(receiver)
		assert "receivers=3" in repr(signal)

	def test_builtin_methods_are_distinct_receivers(self):
		"""Signals F1: `bucket.append` and `bucket.extend` counted as the same receiver."""
		bucket: list = []
		signal = Signal("builtins")
		signal.connect(bucket.append)
		signal.connect(bucket.extend)
		assert "receivers=2" in repr(signal)
		assert signal.disconnect(bucket.extend) is True
		assert signal.has_receivers()

	def test_weak_receivers_are_called_and_released(self):
		"""Signals test gap: no test sent a signal to a weakly connected receiver."""

		class Listener:
			def __init__(self) -> None:
				self.calls = 0

			def handle(self, sender, **kwargs):
				self.calls += 1

		signal = Signal("weak-send")
		listener = Listener()
		signal.connect(listener.handle, weak=True)
		signal.send(RfAuthor)
		assert listener.calls == 1
		del listener
		gc.collect()
		assert signal.send(RfAuthor) == []

	def test_search_index_accepts_an_integer_foreign_key_primary_key(self):
		"""Search F8: a `ForeignKeyField` primary key is an INTEGER rowid alias but was rejected."""

		class RfProfile(Model):
			table_name = "rf_profiles"
			author = ForeignKeyField(to=RfAuthor, primary_key=True)
			bio = TextField()

		create_all([RfAuthor, RfProfile])
		ann = RfAuthor.create(name="Ann")
		index = SearchIndex(RfProfile, fields=["bio"])
		index.create()
		RfProfile.create(author=ann.pk, bio="loves sqlite")
		assert index.search_count("sqlite") == 1

	def test_search_index_requires_an_integer_primary_key(self):
		"""Search F3: a UUID-keyed model became un-insertable once indexed."""

		class RfDoc(Model):
			table_name = "rf_docs"
			id = UUIDField(primary_key=True, default=uuid.uuid4)
			title = TextField()

		with pytest.raises(TypeError, match="integer primary key"):
			SearchIndex(RfDoc, fields=["title"])

	def test_new_search_index_covers_existing_rows(self):
		"""Search finding: rows present before `create()` were not searchable until `rebuild()`."""
		seed_people()
		index = SearchIndex(RfPerson, fields=["name"])
		index.create()
		assert index.search_count("Alice") == 1
		index.create()  # an existing index is left alone
		index.optimize()
		assert [p.name for p in index.search("Carol")] == ["Carol"]

	def test_soft_delete_requires_a_persisted_instance(self):
		"""Mixins F1: an unsaved instance with an explicit pk was inserted as a deleted row."""
		RfArticle.create_table()
		with pytest.raises(RecordNotFoundError, match="unsaved"):
			RfArticle(id=999, title="ghost").delete()
		assert RfArticle.with_deleted().count() == 0
		loaded = RfArticle.create(title="kept")
		loaded.pk = None  # persisted, but no key to update
		with pytest.raises(RecordNotFoundError):
			loaded.delete()
		assert RfArticle.with_deleted().count() == 1 and RfArticle.count() == 1

	def test_timestamp_copy_idiom_gets_a_new_created_at(self):
		"""Mixins F2: a loaded instance re-saved with pk=None kept the original created_at."""
		RfArticle.create_table()
		original = RfArticle.create(title="a")
		RfArticle.filter(id=original.pk).update(created_at=datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC))
		copy = RfArticle.get_by_pk(original.pk)
		copy.pk = None
		copy.save()
		assert copy.pk != original.pk and copy.created_at.year != 2000


class TestKeyValueStore:
	def test_json_store_never_unpickles_keys(self):
		"""KV F1 (security): a JSON store with flexible keys unpickled hostile key rows."""
		import pickle

		store = KVStore("rf_json_keys", enforce_key_type=False, serializer="json")
		with pytest.raises(TypeError, match="JSON-only"):
			store[("tuple", 1)] = 1
		Database.execute(
			"INSERT INTO rf_json_keys (lookup_key, namespace, key_format, key_payload, value_format, value_payload) VALUES (?, '', 'pickle', ?, 'json', ?)",
			[b"pickle:x", pickle.dumps(("x",)), b"1"],
		)
		with pytest.raises(ValueError, match="refuses pickled key"):
			store.keys()

	def test_signed_zero_is_one_key(self):
		"""KV F2: `0.0` and `-0.0` were two rows."""
		store = KVStore("rf_zero", key_type=float)
		store[0.0] = "zero"
		store[-0.0] = "neg"
		assert len(store) == 1 and store[0.0] == "neg"

	def test_namespaces_reject_nul(self):
		"""KV F3: a namespace with NUL could collide with another namespace."""
		with pytest.raises(ValueError, match="NUL"):
			KVStore("rf_ns", key_type=str, namespace="a\0str:x")

	def test_lazy_expiry_keeps_a_value_rewritten_concurrently(self, monkeypatch):
		"""KV F4: the lazy DELETE could remove a value written after the expired SELECT."""
		store = KVStore("rf_race", key_type=str)
		store.set("k", "old", ttl=-1)
		original_fetchone = Database.fetchone

		def fetch_then_rewrite(sql, params=None):
			row = original_fetchone(sql, params)
			if "rf_race" in sql:
				monkeypatch.setattr(Database, "fetchone", original_fetchone)
				store.set("k", "new", ttl=60)  # another writer replaces the value before the DELETE
			return row

		monkeypatch.setattr(Database, "fetchone", fetch_then_rewrite)
		assert store.get("k") is None  # the stale read saw the expired row
		assert store["k"] == "new"

	def test_reads_do_not_fix_the_key_type(self):
		"""KV F5: `5 in store` locked an undeclared store to int keys."""
		store = KVStore("rf_lock")
		assert 5 not in store
		store["a"] = 1
		assert store.key_type is str

	def test_increment_keeps_the_ttl(self):
		"""KV F6: `increment` cleared an existing TTL."""
		store = KVStore("rf_ttl_counter", key_type=str)
		store.set("hits", 1, ttl=60)
		store.increment("hits")
		assert store["hits"] == 2 and 0 < store.ttl("hits") <= 60

	def test_expired_keys_count_as_absent_for_deletes(self):
		"""KV F7: deleting an expired key succeeded while `in` said it was absent."""
		store = KVStore("rf_expired", key_type=str)
		store.set("gone", 1, ttl=-1)
		store.set("live", 2)
		with pytest.raises(KeyError):
			store.delete("gone")
		assert Database.fetch_value("SELECT count(*) FROM rf_expired") == 1
		store.set("gone", 1, ttl=-1)
		assert store.delete_many(["gone", "live"]) == 1

	def test_nested_types_survive_auto_serialization(self):
		"""KV F8: nested values JSON would retype (IntEnum in a list) were stored as JSON."""
		store = KVStore("rf_nested", key_type=str)
		store["levels"] = [RfLevel.HIGH]
		assert type(store["levels"][0]) is RfLevel

	def test_surrogates_and_out_of_range_keys(self):
		"""KV F9/F11: lone surrogates and 65-bit ints raised raw encoding/overflow errors."""
		store = KVStore("rf_edge", key_type=str)
		store["value"] = "\ud800"
		assert store["value"] == "\ud800"
		with pytest.raises(ValueError, match="surrogate"):
			store["\ud800"] = 1
		with pytest.raises(TypeError):
			KVStore("rf_edge_json", key_type=str, serializer="json")["k"] = "\ud800"
		with pytest.raises(ValueError, match="64-bit"):
			KVStore("rf_edge_int", key_type=int)[2**64] = 1

	def test_hashability_and_pickling_errors_are_type_errors(self):
		"""KV F12: `(1, [2])` passed the hashability check; unpicklable keys raised AttributeError."""
		store = KVStore("rf_flex", enforce_key_type=False)
		with pytest.raises(TypeError):
			store[(1, [2])] = 1

		class Local:
			def __hash__(self) -> int:
				return 1

		with pytest.raises(TypeError, match="picklable"):
			store[Local()] = 1
		assert Local() not in store

	def test_key_iteration_uses_the_partial_index(self, monkeypatch):
		"""KV F15: typed `keys()` sorted the whole namespace in a temporary B-tree."""
		store = KVStore("rf_plan", key_type=str)
		store.set_many({f"k{i}": i for i in range(10)})
		captured = []
		original = Database.fetchall
		monkeypatch.setattr(Database, "fetchall", lambda sql, params=None: captured.append((sql, params)) or original(sql, params))
		store.keys()
		sql, params = captured[-1]
		plan = " ".join(row["detail"] for row in original(f"EXPLAIN QUERY PLAN {sql}", params))
		assert "TEMP B-TREE" not in plan and "idx_rf_plan_namespace_key_text" in plan

	def test_limit_renders_as_a_plain_integer(self):
		"""KV F13: an `int` subclass could format itself into the LIMIT clause."""

		class Sneaky(int):
			def __format__(self, spec):
				return "1; DROP TABLE rf_limit"

		store = KVStore("rf_limit", key_type=str)
		for key in "abc":
			store[key] = key
		assert store.prefix_keys("", limit=Sneaky(2)) == ["a", "b"]
		assert store._validate_limit(Sneaky(2)) == " LIMIT 2"

	def test_pop_and_popitem_remove_the_row_they_read(self, monkeypatch):
		"""KV F43: a TTL ending between the read and the delete made `pop`/`popitem` raise KeyError."""
		store = KVStore("rf_pop_race", key_type=str)
		store.set("a", "va", ttl=100)
		store.set("b", "vb", ttl=100)
		expiry = Database.fetch_value("SELECT MAX(expires_at) FROM rf_pop_race")
		for call, expected in ((lambda: store.pop("a", "default"), "va"), (store.popitem, ("b", "vb"))):
			readings = iter([expiry - 1])  # live when read; expired at any later clock reading
			monkeypatch.setattr(store, "_now", lambda readings=readings: next(readings, expiry + 1))
			assert call() == expected
		assert Database.fetch_value("SELECT count(*) FROM rf_pop_race") == 0

	def test_str_subclass_dict_keys_are_not_stored_as_json(self):
		"""KV F44: `auto` stored dicts with `str`-Enum keys as JSON and returned plain `str` keys."""

		store = KVStore("rf_json_keys", key_type=str)
		store["d"] = {RfColor.RED: 1}
		assert type(next(iter(store["d"]))) is RfColor
		assert Database.fetch_value("SELECT value_format FROM rf_json_keys") == "pickle"
		store["levels"] = {"level": RfLevel.HIGH}
		assert type(store["levels"]["level"]) is RfLevel
		store["ints"] = {1: "a"}
		assert store["ints"] == {1: "a"}
		with pytest.raises(TypeError):
			KVStore("rf_json_nan", key_type=str, serializer="json")["x"] = float("nan")

	def test_unpicklable_values_raise_type_error(self):
		"""KV: an unpicklable value raised a raw AttributeError, while unpicklable keys raise TypeError."""

		class Local:
			pass

		store = KVStore("rf_unpicklable", key_type=str)
		with pytest.raises(TypeError, match="not picklable"):
			store["x"] = Local()
		assert "x" not in store

	def test_reading_an_expired_key_deletes_it(self):
		"""KV test gap (F45): nothing checked that a read removes an expired row."""
		store = KVStore("rf_lazy", key_type=str)
		store.set("k", "v", ttl=-1)
		assert store.get("k", "gone") == "gone"
		assert Database.fetch_value("SELECT count(*) FROM rf_lazy") == 0

	def test_deleting_live_keys_that_have_a_ttl(self):
		"""KV test gap: `delete`/`delete_many` were only tested on keys without a TTL or expired ones."""
		store = KVStore("rf_live_ttl", key_type=str)
		store.set_many({"a": 1, "b": 2, "c": 3}, ttl=100)
		store.delete("a")
		assert store.delete_many(["b", "c"]) == 2 and len(store) == 0

	def test_int_keys_at_the_64_bit_boundaries(self):
		"""KV test gap: the int64 range check was only probed far outside the range."""
		store = KVStore("rf_int64", key_type=int)
		store[2**63 - 1] = "max"
		store[-(2**63)] = "min"
		assert store[2**63 - 1] == "max" and store[-(2**63)] == "min"
		for key in (2**63, -(2**63) - 1):
			with pytest.raises(ValueError, match="64-bit"):
				store[key] = "out"
		with pytest.raises(ValueError) as raised:
			KVStore("rf_surrogate_key", key_type=str)["\ud800"] = 1
		assert not isinstance(raised.value, UnicodeError)

	def test_a_rejected_write_does_not_fix_the_key_type(self):
		"""KV F47: a write whose value was rejected still fixed an undeclared key type."""
		store = KVStore("rf_key_type_rollback", serializer="json")
		with pytest.raises(TypeError):
			store["a"] = {1, 2}
		assert store.key_type is None
		with pytest.raises(TypeError):
			store.set_many({"a": {1, 2}})
		assert store.key_type is None
		store[1] = "x"
		assert store.key_type is int and store[1] == "x"
		declared = KVStore("rf_key_type_declared", key_type=str, serializer="json")
		with pytest.raises(TypeError):
			declared["a"] = {1, 2}
		assert declared.key_type is str  # a failed write restores, never erases, the key type

	def test_a_rolled_back_write_does_not_fix_the_key_type(self):
		"""KV F49: a write rolled back with its transaction still fixed an undeclared key type."""
		store = KVStore("rf_type_rollback")
		with contextlib.suppress(RuntimeError), Database.transaction():
			store["a"] = "x"
			raise RuntimeError("roll back")
		assert len(store) == 0
		store[1] = "y"  # raised `expected str keys, got int` although nothing was stored
		assert store.key_type is int and store[1] == "y"
		with pytest.raises(TypeError, match="expected int keys"):
			store["b"] = "z"  # a stored key still fixes the type
		with pytest.raises(TypeError, match="expected str keys"):
			KVStore("rf_type_declared", key_type=str)[1] = "y"  # a declared type never changes

	def test_one_batch_cannot_mix_key_types(self):
		"""KV F50: `set_many` over an empty namespace wrote an `int` key after a `str` key of the same batch."""
		store = KVStore("rf_f50_batch")
		with pytest.raises(TypeError, match="expected str keys, got int"):
			store.set_many([("a", 1), (2, "b")])
		assert len(store) == 0 and store.key_type is None
		store["a"] = 1
		with pytest.raises(TypeError, match="expected str keys, got int"):
			store[2] = "b"  # fixed outside a transaction: the type never changes

	def test_a_type_fixed_in_another_threads_open_transaction_stays_fixed(self, tmp_path):
		"""KV F50: another thread's uncommitted row was invisible, so a second key type was accepted."""
		Database.configure(str(tmp_path / "f50.db"))
		store = KVStore("rf_f50_threads")
		fixed, release = threading.Event(), threading.Event()

		def writer():
			with Database.transaction():
				store["a"] = "x"
				fixed.set()
				release.wait(2)

		thread = threading.Thread(target=writer, daemon=True)
		thread.start()
		try:
			assert fixed.wait(10)
			with pytest.raises(TypeError, match="expected str keys, got int"):
				store[1] = "y"  # the fixing transaction is still open in the other thread
		finally:
			release.set()
			thread.join(10)
		assert store.keys() == ["a"]

	def test_a_retry_in_a_new_transaction_may_fix_the_key_type_afresh(self):
		"""KV F51: the pool gave the rolled-back transaction's connection to the retry, which then still refused."""
		store = KVStore("rf_f51_retry")
		with contextlib.suppress(RuntimeError), Database.transaction():
			store["a"] = "x"
			raise RuntimeError("roll back")
		with Database.transaction():
			store[1] = "y"  # the new transaction may reuse the pooled connection
		assert store.key_type is int and store.keys() == [1]
		with Database.transaction():
			store[2] = "z"
			with pytest.raises(TypeError, match="expected int keys"):
				store["b"] = "w"  # fixed by a committed write whose row is stored

	def test_kv_creation_inside_a_transaction_does_not_deadlock(self, tmp_path):
		"""KV F46: creating the singleton held its lock across DDL that waits for the write lock."""
		script = textwrap.dedent(
			"""
			import os, sys, threading, time
			from obele import KV, Database

			Database.configure(sys.argv[1])
			in_transaction, results = threading.Event(), {}

			def creator():
			    in_transaction.wait()
			    results["creator"] = KV("rf_kv_deadlock")

			def holder():
			    with Database.transaction():
			        in_transaction.set()
			        time.sleep(0.3)  # the creator is now waiting for the write lock
			        results["holder"] = KV("rf_kv_deadlock")

			threads = [threading.Thread(target=f, daemon=True) for f in (creator, holder)]
			for thread in threads:
			    thread.start()
			for thread in threads:
			    thread.join(timeout=10)
			if any(thread.is_alive() for thread in threads):
			    print("deadlock", flush=True)
			    os._exit(3)
			print("same" if results["creator"] is results["holder"] else "different", flush=True)
			"""
		)
		# A subprocess, so a regression reports a deadlock instead of leaving this process's locks held.
		result = subprocess.run([sys.executable, "-c", script, str(tmp_path / "kv46.db")], capture_output=True, text=True, timeout=60)
		assert result.stdout.strip() == "same", result.stdout + result.stderr

	def test_kv_singleton_is_initialized_before_it_is_shared(self):
		"""KV F14: the singleton was published before initialization."""
		KV.reset()
		try:
			# `__new__` is where the instance becomes visible to other threads; it must already be usable there.
			published = KV.__new__(KV, "rf_singleton", key_type=str)
			assert published.table_name == "rf_singleton"
			first = KV("rf_singleton", key_type=str)
			assert first is published
			assert KV("bad-name") is first  # later arguments are ignored, not even validated
			assert KV("rf_other") is first and first.table_name == "rf_singleton"
			assert "rf_other" not in Database.tables()  # a later call creates no table of its own
		finally:
			KV.reset()


class TestCli:
	MODELS = """
	from obele import Model, TextField

	class RfCliThing(Model):
	    table_name = "rf_cli_things"
	    name = TextField()
	"""

	def run(self, tmp_path, *args):
		return subprocess.run([sys.executable, "-m", "obele.orm", *args], capture_output=True, text=True, cwd=tmp_path)

	def test_import_errors_show_their_cause(self, tmp_path):
		"""CLI F3: a missing dependency inside a models module was hidden."""
		(tmp_path / "broken_models.py").write_text("import definitely_missing_dependency_xyz\n", encoding="utf-8")
		result = self.run(tmp_path, "list-models", "--module", "broken_models")
		assert result.returncode == 2 and "definitely_missing_dependency_xyz" in result.stderr

	def test_relative_module_names_are_usage_errors(self, tmp_path):
		"""CLI F4: `--module .models` ended in a TypeError traceback."""
		result = self.run(tmp_path, "list-models", "--module", ".models")
		assert result.returncode == 2 and "absolute" in result.stderr and "Traceback" not in result.stderr

	def test_invalid_rename_columns_fail_before_migrating(self, tmp_path):
		"""CLI F5: an invalid old column left a partially migrated database."""
		(tmp_path / "rf_cli_models.py").write_text(textwrap.dedent(self.MODELS), encoding="utf-8")
		db = tmp_path / "cli.db"
		result = self.run(tmp_path, "migrate", "--database", str(db), "--module", "rf_cli_models", "--rename", "RfCliThing.name=bad-col")
		assert result.returncode == 2 and "old column name" in result.stderr
		assert not db.exists()

	def test_dotted_model_references_in_renames(self, tmp_path):
		"""CLI F8: `--rename module.Class.field=old` was rejected although `--model` accepts the dotted form."""
		(tmp_path / "rf_cli_models.py").write_text(textwrap.dedent(self.MODELS), encoding="utf-8")
		db = str(tmp_path / "cli.db")
		result = self.run(
			tmp_path, "migrate", "--database", db, "--module", "rf_cli_models", "--rename", "rf_cli_models.RfCliThing.name=name", "--quiet"
		)
		assert result.returncode == 0, result.stderr
		with contextlib.closing(sqlite3.connect(db)) as conn:
			assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'rf_cli_things'").fetchone() == ("rf_cli_things",)
		colon = self.run(
			tmp_path, "migrate", "--database", db, "--module", "rf_cli_models", "--rename", "rf_cli_models:RfCliThing.name=name", "--quiet"
		)
		assert colon.returncode == 0, colon.stderr

	def test_installed_script_imports_from_the_current_directory(self, tmp_path):
		"""CLI F1: the installed script could not import models from the project root."""
		import shutil

		script = shutil.which("obele-orm") or shutil.which("obele-orm", path=os.path.dirname(sys.executable))
		if script is None:
			pytest.skip("obele-orm script not installed")
		(tmp_path / "rf_cli_models.py").write_text(textwrap.dedent(self.MODELS), encoding="utf-8")
		result = subprocess.run([script, "list-models", "--module", "rf_cli_models"], capture_output=True, text=True, cwd=tmp_path)
		assert result.returncode == 0 and "RfCliThing" in result.stdout, result.stderr
