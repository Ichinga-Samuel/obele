"""Release-hardening regressions for the service modules: search, signals, and the migration CLI."""

import contextlib
import gc
import os
import sqlite3
import sys
import textwrap
import weakref

import pytest
from obele import (
	BooleanField,
	Database,
	F,
	IntegerField,
	Model,
	QuerySet,
	SearchIndex,
	Signal,
	SoftDeleteMixin,
	TextField,
	create_all,
	drop_all,
)
from obele.orm.cli import main

# --------------------------------------------------------------------------- models


class RsNote(Model):
	table_name = "rs_notes"
	text = TextField()


class RsDoc(SoftDeleteMixin, Model):
	table_name = "rs_docs"
	title = TextField()


class RsAnnotated(Model):
	"""The default queryset selects an extra column."""

	table_name = "rs_annotated"
	title = TextField()
	weight = IntegerField(default=0)
	hidden = BooleanField(default=False)

	@classmethod
	def _queryset(cls):
		return QuerySet(cls).filter(hidden=False).annotate(double=F("weight") * 2)


class RsCombined(Model):
	"""The default queryset is a set operation, which takes no further conditions."""

	table_name = "rs_combined"
	title = TextField()
	weight = IntegerField(default=0)
	hidden = BooleanField(default=False)

	@classmethod
	def _queryset(cls):
		return QuerySet(cls).filter(hidden=False, weight=0).union(QuerySet(cls).filter(hidden=False, weight__gte=1))


class RsSliced(Model):
	"""The default queryset is the first two visible rows: one more condition would change which rows those are."""

	table_name = "rs_sliced"
	title = TextField()
	weight = IntegerField(default=0)
	hidden = BooleanField(default=False)

	@classmethod
	def _queryset(cls):
		return QuerySet(cls).filter(hidden=False).order_by("id").limit(2)


class RsStatic(Model):
	"""The override is a static method, not a class method."""

	table_name = "rs_static"
	title = TextField()
	weight = IntegerField(default=0)
	hidden = BooleanField(default=False)

	@staticmethod
	def _queryset():
		return QuerySet(RsStatic).filter(hidden=False)


class RsUnscoped(Model):
	"""A broken override that returns no queryset: there is nothing to scope the search with."""

	table_name = "rs_unscoped"
	title = TextField()

	@staticmethod
	def _queryset():
		return None


def texts(rows) -> list[str]:
	return [row.text for row in rows]


def titles(rows) -> list[str]:
	return sorted(row.title for row in rows)


def query_plans(call) -> list[tuple[str, list[str]]]:
	"""Run `call` and return each statement it read with, next to that statement's query plan."""
	statements: list[tuple] = []
	fetchall, fetchone = Database.fetchall, Database.fetchone
	with pytest.MonkeyPatch.context() as patch:
		patch.setattr(Database, "fetchall", lambda sql, params=None: statements.append((sql, params)) or fetchall(sql, params))
		patch.setattr(Database, "fetchone", lambda sql, params=None: statements.append((sql, params)) or fetchone(sql, params))
		call()
	return [(sql, [row["detail"] for row in Database.fetchall(f"EXPLAIN QUERY PLAN {sql}", params)]) for sql, params in statements]


def fts_constraints(plan: list[str]) -> list[str]:
	"""Return what the plan hands the FTS5 table: the text after the index number (`M1` is the MATCH alone).

	An `=` in it is a row id lookup, which makes SQLite run the full-text query once for every
	row id it has to look up.
	"""
	return [line.rsplit(":", 1)[1] for line in plan if "VIRTUAL TABLE INDEX" in line]


# --------------------------------------------------------------------------- search


class TestSearchIndexOutlivesItsTable:
	"""The sync triggers are dropped with the model table; the FTS table is not."""

	def test_create_rebuilds_an_index_whose_table_was_recreated(self):
		RsNote.create_table()
		index = SearchIndex(RsNote, fields=["text"])
		index.create()
		RsNote.create(text="python tips")
		RsNote.drop_table()
		RsNote.create_table()
		index.create()
		RsNote.create(text="cooking recipes")  # reuses row id 1
		assert index.search("python") == []
		assert index.search_count("python") == 0
		assert texts(index.search("cooking")) == ["cooking recipes"]

	def test_create_indexes_rows_added_while_the_triggers_were_gone(self):
		RsNote.create_table()
		index = SearchIndex(RsNote, fields=["text"])
		index.create()
		drop_all([RsNote])
		create_all([RsNote])
		RsNote.create(text="written before the index was repaired")
		index.create()
		assert texts(index.search("repaired")) == ["written before the index was repaired"]
		row = RsNote.get(text="written before the index was repaired")
		row.text = "edited afterwards"
		row.save()
		assert index.search_count("repaired") == 0
		assert index.search_count("edited") == 1

	def test_create_leaves_a_healthy_index_alone(self, monkeypatch):
		RsNote.create_table()
		index = SearchIndex(RsNote, fields=["text"])
		index.create()
		RsNote.create(text="steady state")
		rebuilds: list[bool] = []
		monkeypatch.setattr(SearchIndex, "rebuild", lambda self: rebuilds.append(True))
		index.create()
		assert rebuilds == []
		assert index.search_count("steady") == 1


class TestSearchHonorsTheDefaultQueryset:
	def seed(self) -> SearchIndex:
		RsDoc.create_table()
		index = SearchIndex(RsDoc, fields=["title"])
		index.create()
		RsDoc.create(title="public roadmap")
		RsDoc.create(title="secret roadmap").delete()  # soft delete: the row stays in the table
		return index

	def test_soft_deleted_rows_are_not_returned(self):
		index = self.seed()
		assert [doc.title for doc in index.search("roadmap")] == ["public roadmap"]
		assert [doc.title for doc in index.search("roadmap", limit=5, offset=0)] == ["public roadmap"]
		assert index.search("secret") == []

	def test_soft_deleted_rows_are_not_counted(self):
		index = self.seed()
		assert index.search_count("roadmap") == 1
		assert index.search_count("secret") == 0

	def test_restored_rows_are_found_again(self):
		index = self.seed()
		RsDoc.only_deleted().get(title="secret roadmap").restore()
		assert index.search_count("roadmap") == 2
		assert sorted(doc.title for doc in index.search("roadmap")) == ["public roadmap", "secret roadmap"]

	def test_every_page_of_a_larger_result_skips_the_soft_deleted_rows(self):
		RsDoc.create_table()
		index = SearchIndex(RsDoc, fields=["title"])
		index.create()
		with Database.transaction():
			for number in range(60):
				doc = RsDoc.create(title=f"roadmap entry{number}")
				if number % 3 == 0:
					doc.delete()
		live = sorted(f"roadmap entry{number}" for number in range(60) if number % 3)
		assert index.search_count("roadmap") == len(live) == 40
		assert titles(index.search("roadmap")) == live
		pages = [index.search("roadmap", limit=7, offset=offset) for offset in range(0, 49, 7)]
		assert [len(page) for page in pages] == [7, 7, 7, 7, 7, 5, 0]
		assert titles(doc for page in pages for doc in page) == live
		assert index.search("entry30") == []
		assert titles(index.search("entry31")) == ["roadmap entry31"]


class TestSearchScopeIsCheckedPerMatch:
	"""The scope must not turn one full-text query into one per visible row of the model table."""

	def seed(self, model) -> SearchIndex:
		model.create_table()
		index = SearchIndex(model, fields=["title"])
		index.create()
		for number in range(4):
			model.create(title=f"roadmap item{number}")
		return index

	def plan(self, call) -> list[str]:
		plans = query_plans(call)
		assert len(plans) == 1  # one statement per search
		return plans[0][1]

	@pytest.mark.parametrize("model", [RsDoc, RsAnnotated, RsCombined, RsSliced, RsStatic])
	def test_the_full_text_index_is_given_no_row_ids_to_look_up(self, model):
		index = self.seed(model)
		for call in (lambda: index.search("roadmap", limit=10), lambda: index.search("roadmap"), lambda: index.search_count("roadmap")):
			constraints = fts_constraints(self.plan(call))
			assert len(constraints) == 1
			assert "M" in constraints[0] and "=" not in constraints[0]

	@pytest.mark.parametrize("model", [RsDoc, RsAnnotated, RsStatic])
	def test_a_filtering_scope_does_not_list_every_visible_key(self, model):
		index = self.seed(model)
		for call in (lambda: index.search("roadmap", limit=10), lambda: index.search_count("roadmap")):
			plan = self.plan(call)
			assert not any("LIST SUBQUERY" in line for line in plan), plan

	def test_a_plain_model_is_searched_without_a_scope(self):
		RsNote.create_table()
		index = SearchIndex(RsNote, fields=["text"])
		index.create()
		RsNote.create(text="steady state")
		statements = [sql for sql, _ in query_plans(lambda: index.search("steady")) + query_plans(lambda: index.search_count("steady"))]
		assert len(statements) == 2
		assert not any("EXISTS" in sql or " IN " in sql for sql in statements)


class TestSearchWithAnyDefaultQueryset:
	"""Search follows the default queryset whatever its shape, as `Model.all()` does."""

	def seed(self, model) -> SearchIndex:
		model.create_table()
		index = SearchIndex(model, fields=["title"])
		index.create()
		for number in range(4):
			model.create(title=f"roadmap item{number}", weight=number, hidden=number == 3)
		return index

	@pytest.mark.parametrize(
		("model", "visible"), [(RsAnnotated, [0, 1, 2]), (RsCombined, [0, 1, 2]), (RsSliced, [0, 1]), (RsStatic, [0, 1, 2])]
	)
	def test_search_returns_the_rows_of_the_default_queryset(self, model, visible):
		index = self.seed(model)
		expected = [f"roadmap item{number}" for number in visible]
		assert titles(model.all()) == expected
		assert titles(index.search("roadmap")) == expected
		assert index.search_count("roadmap") == len(expected)
		assert len(index.search("roadmap", limit=1, offset=1)) == 1
		assert len(index.search("roadmap", offset=1)) == len(expected) - 1
		assert index.search("roadmap", offset=len(expected)) == []
		assert index.search("item3") == []
		assert index.search_count("item3") == 0
		assert titles(index.search("item1")) == ["roadmap item1"]

	def test_a_sliced_default_queryset_is_not_widened(self):
		index = self.seed(RsSliced)
		# item2 is visible to a filter on `hidden` but is not one of the first two rows.
		assert index.search("item2") == []
		assert index.search_count("item2") == 0

	def test_an_override_that_returns_no_queryset_searches_unscoped(self):
		RsUnscoped.create_table()
		index = SearchIndex(RsUnscoped, fields=["title"])
		index.create()
		Database.execute("INSERT INTO rs_unscoped(title) VALUES (?)", ["roadmap item"])
		assert [row.title for row in index.search("roadmap")] == ["roadmap item"]
		assert index.search_count("roadmap") == 1


# --------------------------------------------------------------------------- signals


class RsListener:
	def __init__(self) -> None:
		self.calls = 0

	def handle(self, sender, **kwargs) -> None:
		self.calls += 1


class TestSignalWeakThenStrong:
	def test_a_strong_connect_replaces_a_weak_registration(self):
		signal = Signal("rs_upgrade")
		listener = RsListener()
		calls = weakref.ref(listener)
		signal.connect(listener.handle, weak=True)
		signal.connect(listener.handle)  # the signal is now asked to keep the receiver alive
		del listener
		gc.collect()
		assert calls() is not None
		assert len(signal.send(RsNote)) == 1
		assert calls().calls == 1

	def test_a_weak_connect_does_not_downgrade_a_strong_registration(self):
		signal = Signal("rs_no_downgrade")
		listener = RsListener()
		calls = weakref.ref(listener)
		signal.connect(listener.handle)
		signal.connect(listener.handle, weak=True)
		del listener
		gc.collect()
		assert calls() is not None
		assert len(signal.send(RsNote)) == 1

	def test_the_receiver_is_still_registered_once(self):
		signal = Signal("rs_once")
		listener = RsListener()
		signal.connect(listener.handle, weak=True)
		signal.connect(listener.handle)
		signal.send(RsNote)
		assert listener.calls == 1
		assert signal.disconnect(listener.handle) is True
		assert not signal.has_receivers()


# --------------------------------------------------------------------------- CLI

CLI_MODULES = {
	"rs_cli_plain": """
		from obele import Model, TextField

		class RsCliThing(Model):
			table_name = "rs_cli_things"
			name = TextField()
	""",
	# The README pattern: a store created next to the models, at import time.
	"rs_cli_kv": """
		from obele import KVStore, Model, TextField

		settings = KVStore("rs_cli_settings", key_type=str)

		class RsCliUser(Model):
			table_name = "rs_cli_users"
			name = TextField()
	""",
	"rs_cli_selfconf": """
		from obele import Database, Model, TextField

		Database.configure("rs_cli_own.db")

		class RsCliOwned(Model):
			table_name = "rs_cli_owned"
			name = TextField()
	""",
	"rs_cli_boom": """
		raise ValueError("settings are incomplete")
	""",
}


@pytest.fixture(scope="module", autouse=True)
def cli_modules(tmp_path_factory):
	"""Write the importable CLI fixture modules and put them on `sys.path`."""
	root = tmp_path_factory.mktemp("rs_cli_modules")
	for name, source in CLI_MODULES.items():
		(root / f"{name}.py").write_text(textwrap.dedent(source), encoding="utf-8")
	sys.path.insert(0, str(root))
	yield
	sys.path.remove(str(root))


@pytest.fixture
def workdir(tmp_path, monkeypatch):
	"""Run in an empty directory with no `OBELE_DATABASE`, so a stray default database file is visible."""
	monkeypatch.chdir(tmp_path)
	monkeypatch.delenv("OBELE_DATABASE", raising=False)
	return tmp_path


def table_names(db_path) -> set[str]:
	with contextlib.closing(sqlite3.connect(db_path)) as conn:
		return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


class TestCliMigrateTarget:
	def test_import_time_database_work_lands_in_the_target(self, workdir, capsys):
		target = workdir / "target.db"
		assert main(["migrate", "--database", str(target), "--module", "rs_cli_kv", "--quiet"]) == 0
		assert not (workdir / "obele.db").exists()  # the store's table used to land in a stray default database
		assert table_names(target) == {"rs_cli_settings", "rs_cli_users"}

	def test_the_target_wins_over_a_database_the_module_configures(self, workdir, capsys):
		target = workdir / "target.db"
		assert main(["migrate", "--database", str(target), "--module", "rs_cli_selfconf", "--quiet"]) == 0
		assert table_names(target) == {"rs_cli_owned"}
		assert not (workdir / "rs_cli_own.db").exists()

	@pytest.mark.parametrize("database", ["", "   "])
	def test_an_empty_database_path_is_rejected(self, database, workdir, capsys):
		with pytest.raises(SystemExit) as excinfo:
			main(["migrate", "--database", database, "--module", "rs_cli_plain"])
		assert excinfo.value.code == 2
		captured = capsys.readouterr()
		assert "--database must not be empty" in captured.err
		assert "migrated" not in captured.out


class TestCliUsageErrorsLeaveTheCallerAlone:
	"""Called in-process, a `migrate` that is rejected must not rebind or close the caller's database."""

	@pytest.mark.parametrize(
		"selection",
		[
			["--module", "rs_cli_no_such_module"],
			["--module", "rs_cli_boom"],
			["--model", "os.path"],
			["--module", "rs_cli_plain", "--rename", "Nope.name=old_name"],
			["--module", "rs_cli_plain", "--rename", "RsCliThing.nope=old_name"],
			["--module", "rs_cli_plain", "--rename", "RsCliThing.name=old name"],
		],
	)
	def test_a_rejected_migrate_keeps_the_callers_database(self, selection, workdir, capsys):
		RsNote.create_table()
		RsNote.create(text="still here")  # in memory: closing the connections would destroy it
		before = Database.current_config()
		with pytest.raises(SystemExit) as excinfo:
			main(["migrate", "--database", "target.db", *selection])
		assert excinfo.value.code == 2
		assert Database.current_config() == before
		assert texts(RsNote.all()) == ["still here"]
		assert os.listdir(workdir) == []

	def test_a_migrate_that_runs_still_rebinds_the_global_database(self, workdir, capsys):
		target = workdir / "target.db"
		assert main(["migrate", "--database", str(target), "--module", "rs_cli_plain", "--quiet"]) == 0
		assert Database.current_config()[0] == str(target)
		assert table_names(target) == {"rs_cli_things"}


class TestCliImportErrors:
	@pytest.mark.parametrize("argv", [["list-models"], ["migrate", "--database", "unused.db"]])
	def test_a_value_error_raised_by_the_module_names_the_module(self, argv, workdir, capsys):
		with pytest.raises(SystemExit) as excinfo:
			main([*argv, "--module", "rs_cli_boom"])
		assert excinfo.value.code == 2
		assert "Could not import module 'rs_cli_boom': ValueError: settings are incomplete" in capsys.readouterr().err
		assert os.listdir(workdir) == []
