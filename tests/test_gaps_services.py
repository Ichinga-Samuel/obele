"""Tests that kill the surviving test-gap mutations of the service pages of the review handbook.

Covers `docs/review/cli.md`, `pagination.md`, `signals.md`, `search.md`, and `mixins.md`; each
docstring names the page and the mutated source line it closes.
"""

import contextlib
import datetime
import gc
import sqlite3
import sys
import textwrap
import threading

import pytest
from obele import Database, DatabaseError, IntegerField, Model, SearchIndex, Signal, SoftDeleteMixin, TextField, TimestampMixin, receiver
from obele.orm import cli
from obele.orm.cli import _coerce_scalar, main

# --------------------------------------------------------------------------- models


class GsRow(Model):
	table_name = "gs_rows"
	name = TextField()


class GsCoded(Model):
	table_name = "gs_coded"
	code = IntegerField(primary_key=True)
	label = TextField()


class GsNote(Model):
	table_name = "gs_notes"
	title = TextField()
	body = TextField(column_name="body_text")


class GsMissing(Model):
	table_name = "gs_missing"  # its table is never created
	title = TextField()


class GsArticle(TimestampMixin, SoftDeleteMixin, Model):
	table_name = "gs_articles"
	title = TextField()


def seed_rows(count: int = 10) -> None:
	"""Create `gs_rows` with ids 1..count."""
	GsRow.create_table()
	for i in range(1, count + 1):
		GsRow.create(name=f"r{i}")


def ids(page) -> list[int]:
	return [row.id for row in page.items]


def schema_names(pattern: str) -> list[str]:
	return [row["name"] for row in Database.fetchall("SELECT name FROM sqlite_master WHERE name LIKE ? ORDER BY name", [pattern])]


# ----------------------------------------------------------------------- CLI

CLI_MODULES = {
	# The referencing model is declared first, so only a topological sort puts the team first.
	"gs_cli_order": """
		from obele import ForeignKeyField, Model, TextField

		class GsCliPlayer(Model):
		    table_name = "gs_cli_players"
		    handle = TextField()
		    team = ForeignKeyField(to="gs_cli_order:GsCliTeam")

		class GsCliTeam(Model):
		    table_name = "gs_cli_teams"
		    name = TextField()
	""",
	# Imports a model declared elsewhere next to one of its own.
	"gs_cli_importer": """
		from gs_cli_order import GsCliTeam
		from obele import Model, TextField

		class GsCliCoach(Model):
		    table_name = "gs_cli_coaches"
		    name = TextField()
	""",
	# Two modules that declare a model with the same class name.
	"gs_cli_dup_a": """
		from obele import Model, TextField

		class GsCliDup(Model):
		    table_name = "gs_cli_dup_a"
		    name = TextField()
	""",
	"gs_cli_dup_b": """
		from obele import Model, TextField

		class GsCliDup(Model):
		    table_name = "gs_cli_dup_b"
		    name = TextField()
	""",
	# Exists, but raises a plain ImportError (not ModuleNotFoundError) while importing.
	"gs_cli_bad_import": """
		from os import gs_definitely_missing_name
	""",
	"gs_cli_no_models": """
		VALUE = 1
	""",
	# Two fields whose columns are both renamed by one migration.
	"gs_cli_pair": """
		from obele import Model, TextField

		class GsCliPair(Model):
		    table_name = "gs_cli_pairs"
		    first = TextField()
		    second = TextField()
	""",
}


@pytest.fixture(scope="module")
def cli_modules(tmp_path_factory):
	"""Write the CLI model modules and put their directory on `sys.path`."""
	root = tmp_path_factory.mktemp("gs_cli_modules")
	for name, source in CLI_MODULES.items():
		(root / f"{name}.py").write_text(textwrap.dedent(source), encoding="utf-8")
	sys.path.insert(0, str(root))
	yield root
	sys.path.remove(str(root))


@pytest.fixture
def run_cli(cli_modules, monkeypatch, capsys):
	"""Run `main` in-process; return `(exit status, stdout lines, stderr)`; `sys.path` is restored afterwards."""
	monkeypatch.setattr(sys, "path", list(sys.path))

	def run(*argv: str) -> tuple[int, list[str], str]:
		try:
			status = main(list(argv))
		except SystemExit as exc:
			status = exc.code
		captured = capsys.readouterr()
		return status, captured.out.splitlines(), captured.err

	return run


def table_rows(db_path, sql: str) -> list[tuple]:
	with contextlib.closing(sqlite3.connect(db_path)) as conn:
		return conn.execute(sql).fetchall()


class TestCliCoercion:
	def test_module_exports_main(self):
		"""cli.md L292: `from obele.orm.cli import *` must provide `main`."""
		namespace: dict = {}
		exec("from obele.orm.cli import *", namespace)
		assert namespace["main"] is main and cli.__all__ == ["main"]

	def test_keywords_are_case_insensitive(self):
		"""cli.md L23, L27: `TRUE` and `NULL` are keywords in any case."""
		assert _coerce_scalar("TRUE") is True
		assert _coerce_scalar("True") is True
		assert _coerce_scalar("NULL") is None
		assert _coerce_scalar("Null") is None

	def test_integers_stay_integers(self):
		"""cli.md L30: `12` becomes an `int`, not the equal float `12.0`."""
		result = _coerce_scalar("-4000")
		assert result == -4000 and type(result) is int
		assert type(_coerce_scalar("1.5")) is float


class TestCliArguments:
	def test_a_command_is_required(self, run_cli):
		"""cli.md L181: `main([])` is a usage error (exit 2), not a silent exit 1."""
		status, _, err = run_cli()
		assert status == 2 and "the following arguments are required: command" in err

	def test_migrate_requires_a_database(self, run_cli, tmp_path, monkeypatch):
		"""cli.md L186: omitting `--database` is a usage error; nothing is migrated into a default path."""
		monkeypatch.chdir(tmp_path)
		monkeypatch.delenv("OBELE_DATABASE", raising=False)
		status, _, err = run_cli("migrate", "--module", "gs_cli_dup_a", "--quiet")
		assert status == 2 and "the following arguments are required: --database" in err
		assert list(tmp_path.iterdir()) == []

	def test_migrate_requires_a_selector(self, run_cli, tmp_path):
		"""cli.md L244: `migrate` without `--module`/`--model` names the missing selector."""
		db = tmp_path / "none.db"
		status, _, err = run_cli("migrate", "--database", str(db))
		assert status == 2 and "At least one --module or --model argument is required" in err
		assert not db.exists()

	@pytest.mark.parametrize("pragma", [pytest.param("novalue", id="no-sign"), pytest.param("=5", id="empty-key")])
	def test_malformed_pragmas_name_the_option(self, run_cli, tmp_path, pragma):
		"""cli.md L50, L227: a pragma without `=` or without a key is reported as a `--pragma` format error."""
		status, _, err = run_cli("migrate", "--database", str(tmp_path / "p.db"), "--module", "gs_cli_dup_a", "--pragma", pragma)
		assert status == 2 and "--pragma must be in KEY=VALUE format" in err

	@pytest.mark.parametrize(
		"spec",
		[
			pytest.param("GsCliDup=name", id="no-dot"),
			pytest.param(".name=old", id="empty-model"),
			pytest.param("GsCliDup.=old", id="empty-field"),
			pytest.param("GsCliDup.name=", id="empty-old-column"),
		],
	)
	def test_malformed_rename_specs_are_format_errors(self, run_cli, tmp_path, spec):
		"""cli.md L62, L65: rename specs without a dot, or with an empty part, fail with the format message."""
		db = tmp_path / "r.db"
		status, _, err = run_cli("migrate", "--database", str(db), "--module", "gs_cli_dup_a", "--rename", spec)
		assert status == 2 and "--rename must be in MODEL.FIELD=OLD_COLUMN format" in err
		assert not db.exists()

	def test_import_errors_inside_a_module_are_usage_errors(self, run_cli):
		"""cli.md L82: a module raising a plain `ImportError` gives exit 2, not a traceback."""
		status, _, err = run_cli("list-models", "--module", "gs_cli_bad_import")
		assert status == 2
		assert "Could not import module 'gs_cli_bad_import'" in err and "gs_definitely_missing_name" in err


class TestCliDiscovery:
	def test_imported_models_are_not_listed(self, run_cli):
		"""cli.md L92: a model imported into a scanned module belongs to its own module, not this one."""
		status, out, _ = run_cli("list-models", "--module", "gs_cli_importer")
		assert status == 0 and out == ["gs_cli_importer:GsCliCoach [gs_cli_coaches]"]

	def test_a_module_without_models_is_a_usage_error(self, run_cli):
		"""cli.md L137: selecting only a module without models exits 2 instead of printing nothing."""
		status, out, err = run_cli("list-models", "--module", "gs_cli_no_models")
		assert status == 2 and out == [] and "No models were discovered" in err

	def test_the_model_base_class_is_never_discovered(self, run_cli):
		"""cli.md L92, L112: `Model` itself is neither discovered in `obele.orm.model` nor accepted by `--model`."""
		status, out, err = run_cli("list-models", "--module", "obele.orm.model")
		assert status == 2 and out == [] and "No models were discovered" in err
		for spec in ("obele:Model", "obele.orm.model.Model"):
			status, out, err = run_cli("list-models", "--model", spec)
			assert status == 2 and out == [] and "does not resolve to a Model subclass" in err

	def test_same_named_models_from_two_modules_are_both_kept(self, run_cli):
		"""cli.md L121: deduplication keys on `module:Class`, so equal class names do not collide."""
		status, out, _ = run_cli("list-models", "--module", "gs_cli_dup_a", "--module", "gs_cli_dup_b")
		assert status == 0 and out == ["gs_cli_dup_a:GsCliDup [gs_cli_dup_a]", "gs_cli_dup_b:GsCliDup [gs_cli_dup_b]"]

	def test_list_models_prints_dependency_order(self, run_cli):
		"""cli.md L233: a referencing model declared first is still listed after its target."""
		status, out, _ = run_cli("list-models", "--module", "gs_cli_order")
		assert status == 0 and out == ["gs_cli_order:GsCliTeam [gs_cli_teams]", "gs_cli_order:GsCliPlayer [gs_cli_players]"]


class TestCliMigrate:
	def test_migrate_runs_in_dependency_order(self, run_cli, tmp_path):
		"""cli.md L245: the FK target is migrated before the model that references it."""
		db = str(tmp_path / "order.db")
		status, out, _ = run_cli("migrate", "--database", db, "--module", "gs_cli_order")
		assert status == 0
		assert out == ["created gs_cli_order:GsCliTeam [gs_cli_teams]", "created gs_cli_order:GsCliPlayer [gs_cli_players]"]
		tables = "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'gs_cli_%' ORDER BY name"
		assert table_rows(db, tables) == [("gs_cli_players",), ("gs_cli_teams",)]

	def test_migrate_closes_every_connection(self, run_cli, tmp_path):
		"""cli.md L257: `migrate` leaves no connection of the configured database open."""
		db = str(tmp_path / "closed.db")
		status, _, _ = run_cli("migrate", "--database", db, "--module", "gs_cli_order", "--quiet")
		assert status == 0
		assert Database.status()["db_path"] == db and Database.status()["open_connections"] == 0

	def test_pragmas_are_coerced_and_applied(self, run_cli, tmp_path):
		"""cli.md L52, L249: `--pragma cache_size=-4321` reaches the connection as the integer -4321."""
		db = str(tmp_path / "pragma.db")
		status, _, _ = run_cli("migrate", "--database", db, "--module", "gs_cli_dup_a", "--pragma", "cache_size=-4321", "--quiet")
		assert status == 0
		path, pragmas = Database.current_config()
		assert path == db and pragmas == {"cache_size": -4321} and type(pragmas["cache_size"]) is int
		assert Database.fetch_value("PRAGMA cache_size") == -4321

	def test_unsafe_pragma_values_are_usage_errors(self, run_cli, tmp_path):
		"""cli.md L249: an unsafe pragma value is rejected (exit 2) before the database file is created."""
		db = tmp_path / "unsafe.db"
		status, _, err = run_cli("migrate", "--database", str(db), "--module", "gs_cli_dup_a", "--pragma", "cache_size=1;DROP")
		assert status == 2 and "unsafe pragma value" in err
		assert not db.exists()

	def test_ambiguous_rename_references_are_rejected(self, run_cli, tmp_path):
		"""cli.md L155: a bare class name matching two models is a usage error; nothing is migrated."""
		db = tmp_path / "ambiguous.db"
		status, _, err = run_cli(
			"migrate", "--database", str(db), "--module", "gs_cli_dup_a", "--module", "gs_cli_dup_b", "--rename", "GsCliDup.name=old"
		)
		assert status == 2 and "Ambiguous model reference 'GsCliDup'" in err
		assert not db.exists()

	def test_two_renames_for_one_model_are_both_applied(self, run_cli, tmp_path):
		"""cli.md L174: two `--rename` options for the same model carry both columns' data."""
		db = str(tmp_path / "pair.db")
		with contextlib.closing(sqlite3.connect(db)) as conn, conn:
			conn.execute("CREATE TABLE gs_cli_pairs (id INTEGER PRIMARY KEY AUTOINCREMENT, a TEXT NOT NULL, b TEXT NOT NULL)")
			conn.execute("INSERT INTO gs_cli_pairs (a, b) VALUES ('x', 'y')")
		status, _, err = run_cli(
			"migrate", "--database", db, "--module", "gs_cli_pair", "--rename", "GsCliPair.first=a", "--rename", "GsCliPair.second=b"
		)
		assert status == 0, err
		assert table_rows(db, "SELECT id, first, second FROM gs_cli_pairs") == [(1, "x", "y")]


# ---------------------------------------------------------------- pagination


class TestOffsetPaginationArguments:
	def test_page_zero_is_rejected(self):
		"""pagination.md L76: `page=0` raises the argument error, not a slicing error."""
		seed_rows(3)
		with pytest.raises(ValueError, match=r"^page must be >= 1$"):
			GsRow.order_by("id").paginate(page=0)

	def test_per_page_zero_is_rejected(self):
		"""pagination.md L78: `per_page=0` raises `ValueError`, not `ZeroDivisionError`."""
		seed_rows(3)
		with pytest.raises(ValueError, match=r"^per_page must be >= 1$"):
			GsRow.order_by("id").paginate(per_page=0)


class TestCursorPaginationArguments:
	def test_per_page_zero_is_rejected(self):
		"""pagination.md L97: `cursor_paginate(per_page=0)` raises instead of returning an empty page."""
		seed_rows(3)
		with pytest.raises(ValueError, match=r"^per_page must be >= 1$"):
			GsRow.order_by("id").cursor_paginate(per_page=0)

	def test_default_cursor_is_a_custom_named_primary_key(self):
		"""pagination.md L104: the default cursor field is the model's PK (`code`), not `id`."""
		GsCoded.create_table()
		for code in (30, 10, 20):
			GsCoded.create(code=code, label=f"c{code}")
		first = GsCoded.order_by("code").cursor_paginate(per_page=2)
		assert [row.code for row in first] == [10, 20] and first.end_cursor == 20 and first.has_next
		second = GsCoded.order_by("code").cursor_paginate(per_page=2, after=first.end_cursor)
		assert [row.code for row in second] == [30] and not second.has_next and second.has_prev

	def test_unknown_cursor_field_is_rejected(self):
		"""pagination.md L105: an unknown cursor field is named in the error."""
		seed_rows(3)
		with pytest.raises(ValueError, match="Unknown cursor field 'nope' on GsRow"):
			GsRow.order_by("id").cursor_paginate(per_page=2, cursor_field="nope")

	def test_unordered_queryset_is_ordered_by_the_cursor(self):
		"""pagination.md L109: a queryset without `order_by()` is paged in cursor order."""
		seed_rows(5)
		page = GsRow.filter(id__gte=1).cursor_paginate(per_page=2)
		assert ids(page) == [1, 2] and page.end_cursor == 2 and page.has_next
		page = GsRow.filter(id__gte=1).cursor_paginate(per_page=2, after=page.end_cursor)
		assert ids(page) == [3, 4]


class TestCursorPaginationBoundaries:
	def test_forward_page_ending_on_the_last_row(self):
		"""pagination.md L143: a full last page has `has_next=False`."""
		seed_rows(10)
		page = GsRow.order_by("id").cursor_paginate(per_page=5, after=5)
		assert ids(page) == [6, 7, 8, 9, 10] and page.has_next is False and page.has_prev is True

	def test_after_the_first_row_has_a_previous_page(self):
		"""pagination.md L148: `after=` the first row's cursor sets `has_prev` (that row precedes)."""
		seed_rows(10)
		page = GsRow.order_by("id").cursor_paginate(per_page=3, after=1)
		assert ids(page) == [2, 3, 4] and page.has_prev is True and page.has_next is True

	def test_before_with_exactly_one_page_of_preceding_rows(self):
		"""pagination.md L133: `before=` with exactly `per_page` earlier rows has `has_prev=False`."""
		seed_rows(10)
		page = GsRow.order_by("id").cursor_paginate(per_page=3, before=4)
		assert ids(page) == [1, 2, 3] and page.has_prev is False and page.has_next is True

	def test_before_the_last_row_has_a_next_page(self):
		"""pagination.md L135: `before=` the last row's cursor sets `has_next` (that row follows)."""
		seed_rows(10)
		page = GsRow.order_by("id").cursor_paginate(per_page=3, before=10)
		assert ids(page) == [7, 8, 9] and page.has_next is True and page.has_prev is True

	def test_descending_before(self):
		"""pagination.md L130: `before=` on a descending order returns the rows that precede the cursor there."""
		seed_rows(10)
		page = GsRow.order_by("-id").cursor_paginate(per_page=3, before=5)
		assert ids(page) == [8, 7, 6] and page.has_prev is True and page.has_next is True
		assert page.start_cursor == 8 and page.end_cursor == 6

	def test_descending_before_the_last_row(self):
		"""pagination.md L135: descending `before=` the last row (id 1) sets `has_next`."""
		seed_rows(10)
		page = GsRow.order_by("-id").cursor_paginate(per_page=3, before=1)
		assert ids(page) == [4, 3, 2] and page.has_next is True and page.has_prev is True

	def test_descending_after_the_first_row(self):
		"""pagination.md L148: descending `after=` the first row (id 10) sets `has_prev`."""
		seed_rows(10)
		page = GsRow.order_by("-id").cursor_paginate(per_page=3, after=10)
		assert ids(page) == [9, 8, 7] and page.has_prev is True and page.has_next is True


class TestCursorPaginationProjections:
	def test_values_list_tuples(self):
		"""pagination.md L123: the cursor of a `values_list()` row is read from its tuple position."""
		seed_rows(5)
		qs = GsRow.order_by("id").values_list("name", "id")
		page = qs.cursor_paginate(per_page=2)
		assert page.items == [("r1", 1), ("r2", 2)] and page.start_cursor == 1 and page.end_cursor == 2
		assert qs.cursor_paginate(per_page=2, after=page.end_cursor).items == [("r3", 3), ("r4", 4)]

	def test_flat_values_list(self):
		"""pagination.md L124: the cursor of a flat `values_list()` row is the value itself."""
		seed_rows(5)
		qs = GsRow.order_by("id").values_list("id", flat=True)
		page = qs.cursor_paginate(per_page=2)
		assert page.items == [1, 2] and page.start_cursor == 1 and page.end_cursor == 2
		assert qs.cursor_paginate(per_page=2, after=page.end_cursor).items == [3, 4]


# -------------------------------------------------------------------- signals


class RecordingLock:
	"""Stands in for `Signal._lock` and counts how often it is taken."""

	def __init__(self) -> None:
		self._lock = threading.Lock()
		self.acquired = 0

	def __enter__(self) -> "RecordingLock":
		self._lock.acquire()
		self.acquired += 1
		return self

	def __exit__(self, *exc_info) -> None:
		self._lock.release()


class TestSignalReceivers:
	def test_providing_args_defaults_to_an_empty_list(self):
		"""signals.md L70: `Signal().providing_args` is `[]`, not `None`."""
		assert Signal().providing_args == []
		assert Signal("named", providing_args=["instance"]).providing_args == ["instance"]

	def test_equal_callable_objects_are_distinct_receivers(self):
		"""signals.md L41: two callables without `__self__` match only by identity, even if they compare equal."""
		calls: list[str] = []

		class Handler:
			def __init__(self, tag: str) -> None:
				self.tag = tag

			def __call__(self, sender, **kwargs):
				calls.append(self.tag)

			def __eq__(self, other):
				return True

			__hash__ = object.__hash__

		first, second = Handler("first"), Handler("second")
		signal = Signal("equal")
		signal.connect(first)
		signal.connect(second)
		signal.send(GsRow)
		assert calls == ["first", "second"]

	def test_connect_and_disconnect_take_the_signal_lock(self):
		"""signals.md L98, L106: both mutations of the receiver registry run under the signal's own lock."""
		signal = Signal("locked")
		lock = signal._lock = RecordingLock()

		def handler(sender, **kwargs):
			pass

		signal.connect(handler)
		assert lock.acquired == 1
		assert signal.disconnect(handler) is True
		assert lock.acquired == 2

	def test_send_with_no_sender_calls_global_receivers_once(self):
		"""signals.md L130: `send(None)` calls each global receiver exactly once."""
		calls: list = []
		signal = Signal("none")
		signal.connect(lambda sender, **kwargs: calls.append(sender))
		assert len(signal.send(None)) == 1
		assert calls == [None]

	def test_global_receivers_run_before_sender_receivers(self):
		"""signals.md L131: global receivers are called first, then those for the sender."""
		calls: list[str] = []

		def specific(sender, **kwargs):
			calls.append("specific")
			return "s"

		def everyone(sender, **kwargs):
			calls.append("global")
			return "g"

		signal = Signal("order")
		signal.connect(specific, sender=GsRow)  # connected first, still called second
		signal.connect(everyone)
		assert signal.send(GsRow) == [(everyone, "g"), (specific, "s")]
		assert calls == ["global", "specific"]

	def test_repr_counts_only_live_weak_receivers(self):
		"""signals.md L147: a collected weak receiver is not counted by `repr`."""

		class Listener:
			def handle(self, sender, **kwargs):
				pass

		signal = Signal("weak-repr")
		listener = Listener()
		signal.connect(listener.handle, weak=True)
		assert repr(signal) == "<Signal 'weak-repr' receivers=1>"
		del listener
		gc.collect()
		assert repr(signal) == "<Signal 'weak-repr' receivers=0>"


class TestReceiverDecorator:
	def test_sender_filter_is_kept(self):
		"""signals.md L175: `@receiver(sig, sender=X)` ignores other senders."""
		calls: list = []
		signal = Signal("decorated")

		@receiver(signal, sender=GsRow)
		def on_row(sender, **kwargs):
			calls.append(sender)

		signal.send(GsCoded)
		signal.send(GsRow)
		assert calls == [GsRow]
		assert signal.has_receivers(GsRow) and not signal.has_receivers(GsCoded)

	def test_decorator_returns_the_function(self):
		"""signals.md L176: the decorator returns the decorated function unchanged."""
		signal = Signal("returned")

		def handler(sender, **kwargs):
			return "ok"

		assert receiver([signal])(handler) is handler
		assert signal.send(GsRow) == [(handler, "ok")]


# --------------------------------------------------------------------- search


class TestSearchIndexDefinition:
	def test_invalid_fts_table_names_are_rejected(self):
		"""search.md L66: a custom FTS table name must be a valid identifier."""
		with pytest.raises(ValueError, match="FTS table name"):
			SearchIndex(GsNote, ["title"], fts_table="gs_x; DROP TABLE gs_notes")

	def test_indexed_columns_use_the_column_name(self):
		"""search.md L77: a field stored under another column name (`body_text`) is indexed by that column."""
		GsNote.create_table()
		GsNote.create(title="first", body="about sqlite")
		index = SearchIndex(GsNote, ["title", "body"])
		index.create()
		GsNote.create(title="second", body="sqlite again")
		assert [note.title for note in index.search("sqlite")] == ["first", "second"]
		assert index.search_count("again") == 1

	def test_multi_word_tokenizers_are_quoted(self):
		"""search.md L85: a tokenizer spec with a space (`porter unicode61`) is passed as one literal."""
		GsNote.create_table()
		index = SearchIndex(GsNote, ["title"], tokenizer="porter unicode61")
		index.create()
		GsNote.create(title="running fast", body="x")
		GsNote.create(title="walking slowly", body="x")
		assert [note.title for note in index.search("runs")] == ["running fast"]  # the porter stemmer is in effect


class TestSearchIndexAtomicity:
	def test_failed_create_leaves_nothing_behind(self):
		"""search.md L115: when `create()` fails part-way, the FTS table it created is rolled back."""
		index = SearchIndex(GsMissing, ["title"])
		with pytest.raises(DatabaseError, match="gs_missing"):
			index.create()
		assert schema_names("gs_missing%") == []

	def test_failed_drop_keeps_the_triggers(self):
		"""search.md L128: when `drop()` fails part-way, the triggers it dropped are restored."""
		GsNote.create_table()
		index = SearchIndex(GsNote, ["title"], fts_table="gs_view_fts")
		Database.execute("CREATE VIEW gs_view_fts AS SELECT 1 AS x")  # DROP TABLE fails on a view
		Database.execute("CREATE TRIGGER gs_view_fts_ai AFTER INSERT ON gs_notes BEGIN SELECT 1; END")
		with pytest.raises(DatabaseError, match="DROP VIEW"):
			index.drop()
		assert schema_names("gs_view_fts%") == ["gs_view_fts", "gs_view_fts_ai"]


class TestSearchQueries:
	def test_negative_offset_is_rejected(self):
		"""search.md L165: `offset=-1` raises instead of behaving like `offset=0`."""
		GsNote.create_table()
		index = SearchIndex(GsNote, ["title"])
		index.create()
		GsNote.create(title="python", body="x")
		with pytest.raises(ValueError, match="offset must be >= 0"):
			index.search("python", offset=-1)

	def test_results_are_ordered_by_relevance(self):
		"""search.md L172: the best match comes first even though it has the larger rowid."""
		GsNote.create_table()
		index = SearchIndex(GsNote, ["title"])
		index.create()
		GsNote.create(title="python and a long list of other unrelated words in this title", body="x")
		GsNote.create(title="python python python", body="x")
		assert [note.id for note in index.search("python")] == [2, 1]


# --------------------------------------------------------------------- mixins


class TestMixins:
	def test_timestamps_are_utc_aware(self):
		"""mixins.md L45: `created_at` and `updated_at` are timezone-aware UTC datetimes."""
		GsArticle.create_table()
		article = GsArticle.create(title="t")
		for stamp in (article.created_at, article.updated_at, GsArticle.get(id=article.pk).created_at):
			assert stamp.tzinfo is not None and stamp.utcoffset() == datetime.timedelta(0)

	def test_only_deleted_returns_soft_deleted_rows(self):
		"""mixins.md L114: `only_deleted()` returns exactly the soft-deleted rows."""
		GsArticle.create_table()
		GsArticle.create(title="kept")
		gone = GsArticle.create(title="gone")
		gone.delete()
		assert [a.title for a in GsArticle.only_deleted().all()] == ["gone"]
		assert [a.title for a in GsArticle.all()] == ["kept"]
