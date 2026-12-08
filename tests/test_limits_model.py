"""Limits lifted before 2.0: db_default on single-row inserts, and migrations that refuse to drop data."""

import asyncio
import contextlib
import datetime
import sqlite3
import sys
import textwrap
import threading

import pytest
from obele import (
	BooleanField,
	Database,
	DateTimeField,
	FieldValidationError,
	ForeignKeyField,
	IntegerField,
	JSONField,
	MigrationError,
	Model,
	TextField,
)
from obele.orm.cli import main


def stored(sql: str, params=()) -> list[tuple]:
	return [tuple(row) for row in Database.fetchall(sql, list(params))]


def columns(table: str) -> list[str]:
	return [row["name"] for row in Database.fetchall(f"PRAGMA table_info({table})")]


# --------------------------------------------------------------------------- A: db_default


class LimTicket(Model):
	table_name = "lim_tickets"
	title = TextField()
	status = TextField(db_default="'open'")  # non-nullable, no Python default
	priority = IntegerField(db_default="3", nullable=True)
	tags = JSONField(db_default="'[\"new\"]'")
	flagged = BooleanField(db_default="1")


class LimStamped(Model):
	table_name = "lim_stamped"
	label = TextField(unique=True)
	created = DateTimeField(db_default="'2024-05-06 07:08:09'")
	hits = IntegerField(db_default="10")


class LimOnlyDefaults(Model):
	table_name = "lim_only_defaults"
	state = TextField(db_default="'idle'")


class LimBoth(Model):
	table_name = "lim_both"
	mode = TextField(default="python", db_default="'database'")


class LimKeyed(Model):
	table_name = "lim_keyed"
	code = TextField(primary_key=True)
	level = IntegerField(db_default="5")


class TestCreateAppliesDbDefault:
	def test_create_omits_absent_fields_and_reads_the_defaults_back(self):
		LimTicket.create_table()
		ticket = LimTicket.create(title="a")
		assert (ticket.status, ticket.priority, ticket.tags, ticket.flagged) == ("open", 3, ["new"], True)
		assert stored("SELECT title, status, priority, tags, flagged FROM lim_tickets") == [("a", "open", 3, '["new"]', 1)]
		assert ticket.pk == 1 and not ticket.is_dirty and ticket.dirty_fields == {}

	def test_the_snapshot_includes_the_read_back_values(self):
		LimTicket.create_table()
		ticket = LimTicket.create(title="a")
		ticket.tags.append("triaged")  # in-place change of a mutable value that came from the database
		assert ticket.dirty_fields == {"tags": ["new", "triaged"]}
		ticket.save()
		assert LimTicket.get_by_pk(ticket.pk).tags == ["new", "triaged"]

	def test_an_explicit_none_stays_null(self):
		LimTicket.create_table()
		ticket = LimTicket.create(title="a", priority=None)
		assert ticket.priority is None
		assert stored("SELECT priority, status FROM lim_tickets") == [(None, "open")]
		with pytest.raises(FieldValidationError):  # explicit None on a non-nullable field is still refused
			LimTicket.create(title="b", status=None)
		assert stored("SELECT COUNT(*) FROM lim_tickets") == [(1,)]

	def test_supplied_values_win_over_the_column_default(self):
		LimTicket.create_table()
		ticket = LimTicket.create(title="a", status="closed", priority=9)
		assert stored("SELECT status, priority, tags, flagged FROM lim_tickets") == [("closed", 9, '["new"]', 1)]
		assert (ticket.status, ticket.priority, ticket.tags, ticket.flagged) == ("closed", 9, ["new"], True)

	def test_values_are_converted_with_from_db(self):
		LimStamped.create_table()
		row = LimStamped.create(label="x")
		assert row.created == datetime.datetime(2024, 5, 6, 7, 8, 9) and row.hits == 10
		assert not row.is_dirty

	def test_save_of_an_unsaved_instance(self):
		LimTicket.create_table()
		ticket = LimTicket(title="a")
		ticket.priority = 7
		ticket.save()
		assert (ticket.status, ticket.priority, ticket.flagged) == ("open", 7, True)
		ticket.title = "b"
		ticket.save()
		assert stored("SELECT title, status, priority FROM lim_tickets") == [("b", "open", 7)]

	def test_a_model_whose_only_field_is_left_to_the_database(self):
		LimOnlyDefaults.create_table()
		first = LimOnlyDefaults()
		first.save()
		second = LimOnlyDefaults.create()
		assert [(first.pk, first.state), (second.pk, second.state)] == [(1, "idle"), (2, "idle")]

	def test_a_supplied_primary_key_and_a_python_default_are_kept(self):
		LimKeyed.create_table()
		row = LimKeyed.create(code="k1")
		assert (row.pk, row.level) == ("k1", 5)
		assert stored("SELECT code, level FROM lim_keyed") == [("k1", 5)]
		LimBoth.create_table()
		assert LimBoth.create().mode == "python"
		assert stored("SELECT mode FROM lim_both") == [("python",)]

	def test_get_or_create_and_update_or_create_apply_defaults_when_creating(self):
		LimTicket.create_table()
		made, created = LimTicket.get_or_create(title="a")
		assert created and made.status == "open"
		again, created = LimTicket.get_or_create(title="a")
		assert not created and again.pk == made.pk
		other, created = LimTicket.update_or_create(title="b", defaults={"priority": 1})
		assert created and (other.status, other.priority, other.tags) == ("open", 1, ["new"])
		assert stored("SELECT title, status, priority FROM lim_tickets ORDER BY id") == [("a", "open", 3), ("b", "open", 1)]

	def test_reverse_manager_create(self):
		class LimBoard(Model):
			table_name = "lim_boards"
			name = TextField()

		class LimCard(Model):
			table_name = "lim_cards"
			board = ForeignKeyField(to=LimBoard, related_name="lim_cards")
			column = TextField(db_default="'todo'")

		LimBoard.create_table()
		LimCard.create_table()
		board = LimBoard.create(name="b")
		assert board.lim_cards.create().column == "todo"

	def test_async_create(self):
		LimTicket.create_table()

		async def run():
			return await LimTicket.acreate(title="a")

		assert asyncio.run(run()).status == "open"


class TestUpsertAppliesDbDefault:
	def test_insert_branch_omits_absent_fields(self):
		LimStamped.create_table()
		row = LimStamped.upsert(label="x")
		assert (row.created, row.hits) == (datetime.datetime(2024, 5, 6, 7, 8, 9), 10)
		assert stored("SELECT label, created, hits FROM lim_stamped") == [("x", "2024-05-06 07:08:09", 10)]

	def test_conflict_branch_updates_supplied_fields_only(self):
		LimStamped.create_table()
		LimStamped.create(label="x", hits=42)
		row = LimStamped.upsert(label="x", created=datetime.datetime(2020, 1, 1))
		assert (row.hits, row.created) == (42, datetime.datetime(2020, 1, 1))
		assert stored("SELECT hits FROM lim_stamped") == [(42,)]

	def test_a_non_nullable_db_default_field_need_not_be_supplied(self):
		LimTicket.create_table()
		row = LimTicket.upsert(title="t", conflict_fields="id")
		assert (row.status, row.flagged) == ("open", True)

	def test_nothing_supplied_but_the_conflict_target(self):
		LimOnlyDefaults.create_table()
		row = LimOnlyDefaults.upsert(conflict_fields="id")
		assert (row.pk, row.state) == (1, "idle")

	def test_an_absent_field_named_in_update_fields_is_reset_to_its_default(self):
		class LimCounter(Model):
			table_name = "lim_counters"
			code = TextField(unique=True)
			n = IntegerField(nullable=True, db_default="7")

		LimCounter.create_table()
		LimCounter.create(code="a", n=100)
		# The conflict update copies the row that would have been inserted, whose `n` is the column DEFAULT.
		assert LimCounter.upsert(code="a", update_fields=["n"]).n == 7
		assert stored("SELECT code, n FROM lim_counters") == [("a", 7)]

	def test_an_absent_conflict_field_is_written_as_null(self):
		class LimSlot(Model):
			table_name = "lim_slots"
			code = TextField(unique=True, nullable=True, db_default="'X'")
			n = IntegerField(db_default="5")

		class LimStrictSlot(Model):
			table_name = "lim_strict_slots"
			code = TextField(unique=True, db_default="'X'")

		LimSlot.create_table()
		first = LimSlot.upsert(conflict_fields="code")
		assert (first.code, first.n) == (None, 5)
		# NULLs never conflict, so DO NOTHING inserts again instead of failing to find a row for code=None.
		second = LimSlot.upsert(conflict_fields="code", update_fields=[])
		assert (second.code, second.pk) == (None, 2)
		assert stored("SELECT code, n FROM lim_slots ORDER BY id") == [(None, 5), (None, 5)]
		LimStrictSlot.create_table()
		with pytest.raises(FieldValidationError):
			LimStrictSlot.upsert(conflict_fields="code")
		assert stored("SELECT count(*) FROM lim_strict_slots") == [(0,)]


class TestThreadedCreates:
	def test_concurrent_creates_with_an_absent_db_default_do_not_lock(self):
		class LimThreaded(Model):
			table_name = "lim_threaded"
			name = TextField()
			qty = IntegerField(nullable=True, db_default="7")

		LimThreaded.create_table()
		errors: list[BaseException] = []

		def work():
			try:
				for _ in range(200):
					LimThreaded.create(name="x")
			except BaseException as exc:  # noqa: BLE001 - collected and asserted below
				errors.append(exc)

		threads = [threading.Thread(target=work) for _ in range(4)]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join()
		assert errors == []
		assert stored("SELECT count(*), min(qty), max(qty) FROM lim_threaded") == [(800, 7, 7)]


# --------------------------------------------------------------------------- B: migrations keep data


class LimAuthor(Model):
	table_name = "lim_authors"
	name = TextField()


class TestMigrateRefusesDrops:
	def _legacy_table(self):
		# `NAME` is the model's `name` column: SQLite column names are case-insensitive.
		Database.execute("CREATE TABLE lim_authors (NAME TEXT NOT NULL, legacy TEXT, Notes TEXT, id INTEGER PRIMARY KEY)")
		Database.execute("CREATE INDEX lim_authors_custom ON lim_authors (name)")
		Database.execute("INSERT INTO lim_authors (name, legacy, Notes) VALUES ('ada', 'keep', 'me')")

	def test_a_drop_is_refused_and_nothing_changes(self):
		self._legacy_table()
		before = Database.fetch_value("SELECT sql FROM sqlite_master WHERE name = 'lim_authors'")
		with pytest.raises(MigrationError) as info:
			LimAuthor.migrate()
		message = str(info.value)
		assert "lim_authors" in message and "legacy, Notes" in message
		assert "rename_fields" in message and "allow_drop=True" in message
		assert Database.fetch_value("SELECT sql FROM sqlite_master WHERE name = 'lim_authors'") == before
		assert stored("SELECT name, legacy, Notes FROM lim_authors") == [("ada", "keep", "me")]
		assert stored("SELECT name FROM sqlite_master WHERE name LIKE 'lim_authors%' ORDER BY name") == [
			("lim_authors",),
			("lim_authors_custom",),
		]

	def test_allow_drop_drops(self):
		self._legacy_table()
		LimAuthor.migrate(allow_drop=True)
		assert columns("lim_authors") == ["name", "id"]
		assert stored("SELECT name, id FROM lim_authors") == [("ada", 1)]

	def test_columns_mapped_through_rename_fields_are_kept(self):
		class LimBioAuthor(Model):
			table_name = "lim_bio_authors"
			name = TextField()
			bio = TextField(nullable=True)

		Database.execute("CREATE TABLE lim_bio_authors (name TEXT NOT NULL, old_bio TEXT, id INTEGER PRIMARY KEY)")
		Database.execute("INSERT INTO lim_bio_authors (name, old_bio) VALUES ('ada', 'counts')")
		with pytest.raises(MigrationError, match="old_bio"):
			LimBioAuthor.migrate()
		LimBioAuthor.migrate(rename_fields={"bio": "old_bio"})
		assert stored("SELECT name, bio, id FROM lim_bio_authors") == [("ada", "counts", 1)]

	def test_a_same_named_column_replaced_through_a_rename_counts_as_dropped(self):
		class LimRenamedAuthor(Model):
			table_name = "lim_renamed_authors"
			name = TextField()

		Database.execute("CREATE TABLE lim_renamed_authors (id INTEGER PRIMARY KEY, name TEXT, full_name TEXT NOT NULL)")
		Database.execute("INSERT INTO lim_renamed_authors (name, full_name) VALUES ('IMPORTANT', 'fn')")
		# `name` takes its values from `full_name`, so the stored `name` column would be lost.
		with pytest.raises(MigrationError, match=r"lim_renamed_authors.*drop column\(s\) name\b"):
			LimRenamedAuthor.migrate(rename_fields={"name": "full_name"})
		assert stored("SELECT id, name, full_name FROM lim_renamed_authors") == [(1, "IMPORTANT", "fn")]
		LimRenamedAuthor.migrate(rename_fields={"name": "full_name"}, allow_drop=True)
		assert stored("SELECT name, id FROM lim_renamed_authors") == [("fn", 1)]

	def test_async_migrate_forwards_allow_drop(self):
		self._legacy_table()

		async def run(**kwargs):
			await LimAuthor.amigrate(**kwargs)

		with pytest.raises(MigrationError, match="legacy"):
			asyncio.run(run())
		asyncio.run(run(allow_drop=True))
		assert columns("lim_authors") == ["name", "id"]

	def test_a_refusal_inside_an_outer_transaction_rolls_back_earlier_migrations(self):
		class LimShelf(Model):
			table_name = "lim_shelves"
			label = TextField()
			size = IntegerField(nullable=True)

		Database.execute("CREATE TABLE lim_shelves (label TEXT NOT NULL, id INTEGER PRIMARY KEY)")
		self._legacy_table()
		with pytest.raises(MigrationError, match="legacy"), Database.transaction(foreign_keys=False):
			LimShelf.migrate()
			LimAuthor.migrate()
		assert columns("lim_shelves") == ["label", "id"]
		assert columns("lim_authors") == ["NAME", "legacy", "Notes", "id"]


# --------------------------------------------------------------------------- B: CLI

CLI_V1 = """
from obele import ForeignKeyField, Model, TextField

class LimTeam(Model):
    table_name = "lim_cli_teams"
    name = TextField(index=True)

class LimMember(Model):
    table_name = "lim_cli_members"
    handle = TextField()
    team = ForeignKeyField(to=LimTeam, related_name="members")
"""

# The team gains a column (a plain rebuild); the member loses `handle` (a drop).
CLI_V2 = """
from obele import ForeignKeyField, Model, TextField

class LimTeam(Model):
    table_name = "lim_cli_teams"
    name = TextField(index=True)
    motto = TextField(nullable=True)

class LimMember(Model):
    table_name = "lim_cli_members"
    nick = TextField(nullable=True)
    team = ForeignKeyField(to=LimTeam, related_name="members")
"""

# The team gains a column; the member's handle becomes UNIQUE (fails on duplicate data).
CLI_V3 = CLI_V2.replace("nick = TextField(nullable=True)", "handle = TextField(unique=True)")

# The team gains a column; the member gains `alias` (a rename target for a bad --rename).
CLI_V4 = CLI_V2.replace("nick = TextField(nullable=True)", "handle = TextField()\n    alias = TextField(nullable=True)")


@pytest.fixture(scope="module", autouse=True)
def cli_modules(tmp_path_factory):
	root = tmp_path_factory.mktemp("lim_cli_models")
	for name, source in (("lim_cli_v1", CLI_V1), ("lim_cli_v2", CLI_V2), ("lim_cli_v3", CLI_V3), ("lim_cli_v4", CLI_V4)):
		(root / f"{name}.py").write_text(textwrap.dedent(source), encoding="utf-8")
	sys.path.insert(0, str(root))
	yield
	sys.path.remove(str(root))


@pytest.fixture
def run_cli(capsys):
	def run(*argv: str) -> tuple[int, list[str], str]:
		try:
			status = main(list(argv))
		except SystemExit as exc:
			status = exc.code
		captured = capsys.readouterr()
		return status, captured.out.splitlines(), captured.err

	return run


def query(db_path, sql: str) -> list[tuple]:
	with contextlib.closing(sqlite3.connect(db_path)) as conn:
		return conn.execute(sql).fetchall()


def schema(db_path) -> list[tuple]:
	return query(db_path, "SELECT type, name, sql FROM sqlite_master ORDER BY type, name")


@pytest.fixture
def seeded(tmp_path, run_cli):
	"""A database migrated with v1, holding data, a custom index, and a trigger on the team table."""
	db = str(tmp_path / "lim.db")
	status, out, _ = run_cli("migrate", "--database", db, "--module", "lim_cli_v1")
	assert status == 0
	assert out == ["created lim_cli_v1:LimTeam [lim_cli_teams]", "created lim_cli_v1:LimMember [lim_cli_members]"]
	with contextlib.closing(sqlite3.connect(db)) as conn, conn:
		conn.execute("CREATE TABLE lim_cli_log (msg TEXT)")
		conn.execute("CREATE INDEX lim_cli_teams_custom ON lim_cli_teams (name, id)")
		conn.execute("CREATE TRIGGER lim_cli_teams_log AFTER INSERT ON lim_cli_teams BEGIN INSERT INTO lim_cli_log VALUES (new.name); END")
		conn.execute("INSERT INTO lim_cli_teams (id, name) VALUES (1, 'red')")
		conn.execute("INSERT INTO lim_cli_members (handle, team) VALUES ('ace', 1), ('ace', 1)")
	return db


class TestCliMigrate:
	def test_outcomes_are_reported_per_model(self, seeded, run_cli):
		status, out, _ = run_cli("migrate", "--database", seeded, "--module", "lim_cli_v1")
		assert status == 0
		assert out == ["up to date lim_cli_v1:LimTeam [lim_cli_teams]", "up to date lim_cli_v1:LimMember [lim_cli_members]"]

	def test_a_refused_drop_leaves_every_table_unchanged(self, seeded, run_cli):
		before = schema(seeded)
		status, out, err = run_cli("migrate", "--database", seeded, "--module", "lim_cli_v2")
		assert status == 1 and out == []
		assert "lim_cli_members" in err and "handle" in err and "--allow-drop" in err and "unchanged" in err
		assert schema(seeded) == before  # the team table, migrated first, was rolled back too
		assert query(seeded, "SELECT handle FROM lim_cli_members") == [("ace",), ("ace",)]

	def test_allow_drop_rebuilds_and_lists_dropped_columns(self, seeded, run_cli):
		status, _, err = run_cli("migrate", "--database", seeded, "--module", "lim_cli_v2", "--allow-drop=yes")
		assert status == 2 and "--allow-drop" in err  # a flag: it takes no value
		status, out, _ = run_cli("migrate", "--database", seeded, "--module", "lim_cli_v2", "--allow-drop")
		assert status == 0
		assert out == [
			"rebuilt lim_cli_v2:LimTeam [lim_cli_teams]",
			"rebuilt lim_cli_v2:LimMember [lim_cli_members] (dropped column(s): handle)",
		]
		assert [row[1] for row in query(seeded, "PRAGMA table_info(lim_cli_members)")] == ["nick", "team", "id"]
		assert query(seeded, "SELECT team FROM lim_cli_members") == [(1,), (1,)]  # children kept their parent
		assert query(seeded, "SELECT id, name, motto FROM lim_cli_teams") == [(1, "red", None)]
		names = {row[1] for row in schema(seeded)}
		assert {"lim_cli_teams_custom", "lim_cli_teams_log", "idx_lim_cli_teams_name"} <= names
		assert query(seeded, "PRAGMA foreign_key_check") == []
		with contextlib.closing(sqlite3.connect(seeded)) as conn, conn:
			conn.execute("INSERT INTO lim_cli_teams (name) VALUES ('blue')")
		assert query(seeded, "SELECT msg FROM lim_cli_log") == [("red",), ("blue",)]  # the trigger was restored

	def test_quiet_suppresses_the_lines(self, seeded, run_cli):
		status, out, _ = run_cli("migrate", "--database", seeded, "--module", "lim_cli_v2", "--allow-drop", "--quiet")
		assert status == 0 and out == []

	def test_a_constraint_violation_rolls_back_every_table(self, seeded, run_cli):
		before = schema(seeded)
		status, out, err = run_cli("migrate", "--database", seeded, "--module", "lim_cli_v3")
		assert status == 1 and out == [] and "UNIQUE" in err
		assert schema(seeded) == before

	def test_a_foreign_key_violation_rolls_back_every_table(self, seeded, run_cli):
		with contextlib.closing(sqlite3.connect(seeded)) as conn, conn:
			conn.execute("INSERT INTO lim_cli_members (handle, team) VALUES ('ghost', 99)")
		before = schema(seeded)
		status, out, err = run_cli("migrate", "--database", seeded, "--module", "lim_cli_v2", "--allow-drop")
		assert status == 1 and out == [] and "foreign-key" in err
		assert schema(seeded) == before

	def test_a_bad_rename_rolls_back_every_table(self, seeded, run_cli):
		before = schema(seeded)
		status, out, err = run_cli("migrate", "--database", seeded, "--module", "lim_cli_v4", "--rename", "LimMember.alias=ghost")
		assert status == 1 and out == [] and "no such column" in err
		assert schema(seeded) == before

	def test_a_created_table_is_rolled_back_with_the_rest(self, tmp_path, run_cli):
		db = str(tmp_path / "fresh.db")
		with contextlib.closing(sqlite3.connect(db)) as conn, conn:
			conn.execute("CREATE TABLE lim_cli_members (handle TEXT NOT NULL, team INTEGER, id INTEGER PRIMARY KEY)")
		status, out, _ = run_cli("migrate", "--database", db, "--module", "lim_cli_v2")
		assert status == 1 and out == []
		assert query(db, "SELECT name FROM sqlite_master WHERE type = 'table'") == [("lim_cli_members",)]
