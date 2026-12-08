"""End-to-end coverage for the `obele-orm` migration CLI."""

import contextlib
import runpy
import sqlite3
import sys
import textwrap

import pytest
from obele.orm.cli import _coerce_scalar, main

MODELS_V1 = """
from obele import ForeignKeyField, Model, TextField

class CliTeam(Model):
    table_name = "cli_teams"
    name = TextField()

class CliPlayer(Model):
    table_name = "cli_players"
    handle = TextField()
    team = ForeignKeyField(to=CliTeam, related_name="players")
"""

# Same tables, with the player's `handle` column renamed to `nick`.
MODELS_V2 = MODELS_V1.replace("handle = TextField()", "nick = TextField()")


@pytest.fixture(scope="module", autouse=True)
def model_modules(tmp_path_factory):
	"""Write two importable model modules and put them on `sys.path`."""
	root = tmp_path_factory.mktemp("cli_models")
	(root / "cli_models_v1.py").write_text(textwrap.dedent(MODELS_V1), encoding="utf-8")
	(root / "cli_models_v2.py").write_text(textwrap.dedent(MODELS_V2), encoding="utf-8")
	sys.path.insert(0, str(root))
	yield
	sys.path.remove(str(root))


def table_columns(db_path, table: str) -> list[str]:
	with contextlib.closing(sqlite3.connect(db_path)) as conn, conn:
		return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


class TestListModels:
	def test_models_are_listed_in_dependency_order(self, capsys):
		assert main(["list-models", "--module", "cli_models_v1"]) == 0
		assert capsys.readouterr().out.splitlines() == ["cli_models_v1:CliTeam [cli_teams]", "cli_models_v1:CliPlayer [cli_players]"]

	def test_explicit_model_specs_are_deduplicated(self, capsys):
		assert main(["list-models", "--model", "cli_models_v1:CliTeam", "--model", "cli_models_v1.CliTeam"]) == 0
		assert capsys.readouterr().out.splitlines() == ["cli_models_v1:CliTeam [cli_teams]"]


class TestMigrate:
	def test_migrate_creates_tables_and_is_idempotent(self, tmp_path, capsys):
		db_path = str(tmp_path / "app.db")
		assert main(["migrate", "--database", db_path, "--module", "cli_models_v1", "--pragma", "cache_size=-4000"]) == 0
		assert capsys.readouterr().out.splitlines() == [
			"created cli_models_v1:CliTeam [cli_teams]",
			"created cli_models_v1:CliPlayer [cli_players]",
		]
		assert table_columns(db_path, "cli_players") == ["handle", "team", "id"]

		assert main(["migrate", "--database", db_path, "--module", "cli_models_v1", "--quiet"]) == 0
		assert capsys.readouterr().out == ""

	def test_rename_carries_column_data(self, tmp_path):
		db_path = str(tmp_path / "app.db")
		assert main(["migrate", "--database", db_path, "--module", "cli_models_v1", "--quiet"]) == 0
		with contextlib.closing(sqlite3.connect(db_path)) as conn, conn:
			conn.execute("INSERT INTO cli_teams (id, name) VALUES (1, 'red')")
			conn.execute("INSERT INTO cli_players (handle, team) VALUES ('ace', 1)")

		assert main(["migrate", "--database", db_path, "--module", "cli_models_v2", "--rename", "CliPlayer.nick=handle", "--quiet"]) == 0

		with contextlib.closing(sqlite3.connect(db_path)) as conn, conn:
			assert conn.execute("SELECT nick, team FROM cli_players").fetchall() == [("ace", 1)]
		assert table_columns(db_path, "cli_players") == ["nick", "team", "id"]

	def test_orm_failures_are_reported_without_a_traceback(self, tmp_path, capsys):
		db_path = str(tmp_path / "empty.db")
		assert main(["migrate", "--database", db_path, "--module", "cli_models_v1", "--no-create-if-missing"]) == 1
		assert "does not exist" in capsys.readouterr().err


class TestArgumentErrors:
	@pytest.mark.parametrize(
		("argv", "message"),
		[
			(["list-models"], "At least one --module or --model"),
			(["list-models", "--module", "no_such_module_for_cli"], "Could not import module"),
			(["list-models", "--model", "NoDots"], "package.module:ClassName"),
			(["list-models", "--model", "cli_models_v1:Missing"], "does not resolve to a Model"),
			(["migrate", "--database", "x.db", "--module", "cli_models_v1", "--rename", "bad"], "MODEL.FIELD=OLD_COLUMN"),
			(["migrate", "--database", "x.db", "--module", "cli_models_v1", "--rename", "Nope.f=g"], "Unknown model reference"),
			(["migrate", "--database", "x.db", "--module", "cli_models_v1", "--rename", "CliTeam.nope=g"], "Unknown field"),
			(["migrate", "--database", "x.db", "--module", "cli_models_v1", "--pragma", "novalue"], "KEY=VALUE"),
		],
	)
	def test_invalid_arguments_exit_with_status_2(self, argv, message, capsys):
		with pytest.raises(SystemExit) as exc_info:
			main(argv)
		assert exc_info.value.code == 2
		assert message in capsys.readouterr().err

	@pytest.mark.parametrize(
		("raw", "expected"), [("true", True), ("FALSE", False), ("null", None), ("12", 12), ("-1.5", -1.5), ("WAL", "WAL")]
	)
	def test_scalar_coercion(self, raw, expected):
		assert _coerce_scalar(raw) == expected


def test_module_entry_point_runs_the_cli(monkeypatch, capsys):
	monkeypatch.setattr(sys, "argv", ["obele-orm", "list-models", "--module", "cli_models_v1"])
	with pytest.raises(SystemExit) as exc_info:
		runpy.run_module("obele.orm", run_name="__main__")
	assert exc_info.value.code == 0
	assert "cli_models_v1:CliTeam" in capsys.readouterr().out
