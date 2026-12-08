"""Tests that close the surviving test-gap mutations of the models page (`docs/review/model.md`).

Each test kills at least one mutation that the suite did not notice before, or covers the rest of a
test-gap row of the page's Findings; the docstring names the page and the source line (`model.md
L<n>`) of the mutation or of the uncovered code.  Models and tables use the `Gmd` /
`gmd_` prefix.  Models whose definition a mutation can break are defined inside the test, so the
mutant fails that test instead of the collection.
"""

import itertools
import sqlite3
import uuid

import pytest
from obele import (
	Database,
	DatabaseError,
	DateTimeField,
	F,
	FieldValidationError,
	ForeignKeyField,
	IntegerField,
	IntegrityError,
	JSONField,
	MigrationError,
	Model,
	PickleField,
	RealField,
	RecordNotFoundError,
	ReverseRelationDescriptor,
	ReverseRelationManager,
	SoftDeleteMixin,
	TextField,
	UUIDField,
	create_all,
	drop_all,
	post_save,
)
from obele.orm import model as model_module
from obele.orm.model import _model_key, _toposort_models

# --------------------------------------------------------------------------- models


class GmdAuthor(Model):
	table_name = "gmd_authors"
	name = TextField()
	age = IntegerField(default=0)
	nick = TextField(nullable=True)


class GmdBook(Model):
	table_name = "gmd_books"
	title = TextField()
	author = ForeignKeyField(to=GmdAuthor, related_name="books")


class GmdNote(Model):
	table_name = "gmd_notes"
	body = TextField()
	author = ForeignKeyField(to=GmdAuthor)  # default accessor name: gmdnote_set


class GmdReview(Model):
	table_name = "gmd_reviews"
	stars = IntegerField()
	book = ForeignKeyField(to=GmdBook, related_name="reviews")


class GmdNode(Model):
	table_name = "gmd_nodes"
	label = TextField()
	parent = ForeignKeyField(to="GmdNode", nullable=True, related_name="children")


class GmdCycleP(Model):
	table_name = "gmd_cycle_p"
	partner = ForeignKeyField(to="GmdCycleQ", nullable=True)


class GmdCycleQ(Model):
	table_name = "gmd_cycle_q"
	partner = ForeignKeyField(to=GmdCycleP, nullable=True)


class GmdDoc(Model):
	table_name = "gmd_docs"
	title = TextField()
	data = JSONField(default=dict)


class GmdOnlyId(Model):
	table_name = "gmd_only_id"


class GmdCategory(Model):
	table_name = "gmd_categories"
	name = TextField(unique=True)
	label = TextField(default="")
	meta = JSONField(nullable=True)


class GmdArticle(SoftDeleteMixin, Model):
	table_name = "gmd_articles"
	title = TextField()


class GmdStock(Model):
	table_name = "gmd_stock"
	name = TextField()
	rank = IntegerField(default=0, max_value=10)
	ratio = RealField(nullable=True, min_value=0, max_value=1)


class GmdGauge(Model):
	table_name = "gmd_gauges"
	level = IntegerField()
	label = TextField(default="")
	check_constraints = ["level >= 0"]
	index_together = [("level", "label")]


class GmdCode(Model):
	table_name = "gmd_codes"
	code = TextField(primary_key=True, index=True)
	label = TextField()


class GmdToken(Model):
	table_name = "gmd_tokens"
	id = UUIDField(primary_key=True, default=uuid.uuid4)
	label = TextField()


class GmdScore(Model):
	table_name = "gmd_scores"
	points = IntegerField()


class GmdMemo(Model):
	table_name = "gmd_memos"
	a = IntegerField()
	note = TextField(nullable=True)


class GmdWide(Model):
	table_name = "gmd_wide"
	a = IntegerField()
	b = IntegerField()
	c = IntegerField()


class GmdTagged(Model):
	table_name = "gmd_tagged"
	tag = TextField(index=True)


class GmdParent(Model):
	table_name = "gmd_parents"
	name = TextField()


class GmdChild(Model):
	table_name = "gmd_children"
	parent = ForeignKeyField(to=GmdParent, on_delete="RESTRICT", related_name="kids")


class GmdEvent(Model):
	table_name = "gmd_events"
	happened = DateTimeField()


class GmdOpaque:
	"""A picklable value with identity equality: a decoded copy never equals the original."""

	def __init__(self, label):
		self.label = label


class GmdBlobbed(Model):
	table_name = "gmd_blobbed"
	payload = PickleField()


# --------------------------------------------------------------------------- helpers


def seed_authors():
	"""Create the author tables; Ann has books `a1` and `a2`."""
	create_all([GmdAuthor, GmdBook, GmdNote])
	ann = GmdAuthor.create(name="Ann")
	GmdBook.create(title="a1", author=ann)
	GmdBook.create(title="a2", author=ann)
	return ann


def prefetched_ann():
	"""Return Ann loaded with `prefetch_related("books")`, after the book rows were deleted out of band."""
	seed_authors()
	owner = GmdAuthor.prefetch_related("books").all()[0]
	Database.execute("DELETE FROM gmd_books")
	return owner


def columns(table):
	"""Column names of `table` in declaration order."""
	return [row["name"] for row in Database.fetchall(f"PRAGMA table_info({table})")]


def index_names(table):
	"""Names of the explicitly created indexes of `table` (autoindexes excluded)."""
	rows = Database.fetchall("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL", [table])
	return sorted(row["name"] for row in rows)


def trigger_names(table):
	"""Names of the triggers of `table`."""
	return sorted(
		row["name"] for row in Database.fetchall("SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = ?", [table])
	)


def rows_of(sql, params=None):
	"""All rows of `sql` as tuples."""
	return [tuple(row) for row in Database.fetchall(sql, params)]


# --------------------------------------------------------------------------- reverse relations


class TestReverseRelationManager:
	def test_unsaved_owner_raises(self):
		"""model.md L136: a reverse accessor on an unsaved owner raises instead of filtering on `author IS NULL`."""
		seed_authors()
		with pytest.raises(RecordNotFoundError, match="unsaved instance"):
			GmdAuthor(name="x").books.all()
		with pytest.raises(RecordNotFoundError, match="unsaved instance"):
			GmdAuthor(name="x").books.count()

	async def test_aall_serves_prefetched_rows(self):
		"""model.md L152: `aall()` on a prefetched owner serves the cache without a query."""
		owner = prefetched_ann()
		assert sorted(book.title for book in await owner.books.aall()) == ["a1", "a2"]
		assert await GmdAuthor.get(name="Ann").books.aall() == []  # not prefetched: queries

	async def test_acount_serves_prefetched_rows(self):
		"""model.md L162: `acount()` on a prefetched owner counts the cache without a query."""
		owner = prefetched_ann()
		assert await owner.books.acount() == 2
		assert await GmdAuthor.get(name="Ann").books.acount() == 0

	def test_iteration_serves_prefetched_rows(self):
		"""model.md L177: iterating a prefetched manager serves the cache; an unprefetched one queries."""
		owner = prefetched_ann()
		assert sorted(book.title for book in owner.books) == ["a1", "a2"]
		fresh = GmdAuthor.get(name="Ann")
		assert list(fresh.books) == []
		GmdBook.create(title="a3", author=fresh)
		assert [book.title for book in fresh.books] == ["a3"]

	async def test_async_iteration_serves_prefetched_rows(self):
		"""model.md L182: `async for` over a prefetched manager serves the cache; an unprefetched one queries."""
		owner = prefetched_ann()
		assert sorted([book.title async for book in owner.books]) == ["a1", "a2"]
		fresh = GmdAuthor.get(name="Ann")
		assert [book async for book in fresh.books] == []
		GmdBook.create(title="a3", author=fresh)
		assert [book.title async for book in fresh.books] == ["a3"]

	def test_repr_names_owner_related_model_field_and_pk(self):
		"""model.md L119: the manager's debug representation, which runs no query."""
		ann = seed_authors()
		assert repr(ann.books) == "<ReverseRelationManager owner=GmdAuthor related=GmdBook field='author' pk=1>"
		assert repr(GmdAuthor(name="x").books).endswith("pk=None>")


class TestReverseRelationDescriptor:
	def test_class_access_returns_the_descriptor(self):
		"""model.md L203: class access returns the descriptor, instance access a bound manager."""
		assert isinstance(GmdAuthor.books, ReverseRelationDescriptor)
		assert GmdAuthor.books.related_model is GmdBook and GmdAuthor.books.field_name == "author"
		assert isinstance(GmdAuthor(name="x").books, ReverseRelationManager)


class TestInstallReverseRelation:
	def test_default_accessor_name_is_model_set(self):
		"""model.md L223: an FK without `related_name` installs `<model>_set` on its target."""
		ann = seed_authors()
		GmdNote.create(body="n", author=ann)
		assert ann.gmdnote_set.count() == 1
		assert [note.body for note in GmdAuthor.prefetch_related("gmdnote_set").all()[0].gmdnote_set.all()] == ["n"]

	def test_concrete_subclass_keeps_the_parents_accessor(self):
		"""model.md L228: a concrete subclass inheriting an FK is accepted, and the accessor keeps serving the parent."""

		class GmdLetter(Model):
			table_name = "gmd_letters"
			body = TextField()
			author = ForeignKeyField(to=GmdAuthor, related_name="letters")

		class GmdDraftLetter(GmdLetter):
			table_name = "gmd_draft_letters"

		assert GmdAuthor.letters.related_model is GmdLetter
		create_all([GmdAuthor, GmdLetter, GmdDraftLetter])
		ann = GmdAuthor.create(name="Ann")
		GmdLetter.create(body="sent", author=ann)
		GmdDraftLetter.create(body="draft", author=ann)
		assert [letter.body for letter in ann.letters.all()] == ["sent"]

	def test_a_failed_redefinition_restores_the_rebound_accessor_and_the_registry(self):
		"""model.md L245, L288 and L366: a failed redefinition puts the first class's accessor and registry entry back."""

		def define_item(conflicting):
			if conflicting:

				class GmdItem(Model):
					table_name = "gmd_items"
					shelf = ForeignKeyField(to=GmdParent, related_name="entries")
					owner = ForeignKeyField(to=GmdAuthor, related_name="name")  # collides with GmdAuthor.name

			else:

				class GmdItem(Model):
					table_name = "gmd_items"
					shelf = ForeignKeyField(to=GmdParent, related_name="entries")

			return GmdItem

		first = define_item(conflicting=False)
		with pytest.raises(ValueError, match="attribute already exists"):
			define_item(conflicting=True)
		assert isinstance(GmdParent.entries, ReverseRelationDescriptor)
		assert GmdParent.entries.related_model is first
		assert model_module._model_registry.get(_model_key(first)) is first
		create_all([GmdParent, first])
		shelf = GmdParent.create(name="s")
		first.create(shelf=shelf)
		assert shelf.entries.count() == 1

	def test_a_failed_definition_restores_the_targets_relation_map(self):
		"""model.md L246: undoing a failed definition restores the target's own relation map, not an empty one."""
		before = sorted(GmdAuthor._reverse_relations)
		with pytest.raises(ValueError, match="attribute already exists"):

			class GmdPet(Model):
				table_name = "gmd_pets"
				author = ForeignKeyField(to=GmdAuthor, related_name="pets")
				owner = ForeignKeyField(to=GmdAuthor, related_name="name")

		assert not hasattr(GmdAuthor, "pets")
		assert sorted(GmdAuthor._reverse_relations) == before
		seed_authors()
		owner = GmdAuthor.prefetch_related("books").all()[0]  # prefetch reads the relation map
		assert sorted(book.title for book in owner.books.all()) == ["a1", "a2"]


class TestRegisterReverseRelations:
	def test_a_redefined_pending_source_does_not_install_its_old_accessor(self):
		"""model.md L270: a pending entry of a redefined source class is discarded, so its old accessor never appears."""

		def define_source(accessor):
			class GmdSrc(Model):
				table_name = "gmd_srcs"
				target = ForeignKeyField(to="GmdLateTarget", related_name=accessor)

			return GmdSrc

		define_source("old_name")
		second = define_source("new_name")

		class GmdLateTarget(Model):
			table_name = "gmd_late_targets"
			label = TextField()

		assert not hasattr(GmdLateTarget, "old_name")
		assert sorted(GmdLateTarget._reverse_relations) == ["new_name"]
		assert GmdLateTarget.new_name.related_model is second


# --------------------------------------------------------------------------- metaclass


class TestMetaModel:
	def test_table_name_defaults_to_the_lower_case_class_name(self):
		"""model.md L323: a model without `table_name` uses its class name in lower case."""

		class GmdNoTable(Model):
			label = TextField()

		assert GmdNoTable.table_name == "gmdnotable"
		GmdNoTable.create_table()
		assert "gmdnotable" in Database.tables()

	def test_together_options_must_name_existing_fields(self):
		"""model.md L355: `unique_together`/`index_together` with an unknown field raise `TypeError` before registration."""
		with pytest.raises(TypeError, match=r"GmdBadUnique\.unique_together references unknown field\(s\): \['nope'\]"):

			class GmdBadUnique(Model):
				table_name = "gmd_bad_unique"
				name = TextField()
				unique_together = [("name", "nope")]

		with pytest.raises(TypeError, match=r"GmdBadIndex\.index_together references unknown field\(s\): \['ghost'\]"):

			class GmdBadIndex(Model):
				table_name = "gmd_bad_index"
				name = TextField()
				index_together = [("ghost",)]

		assert not any(key.endswith((":GmdBadUnique", ":GmdBadIndex")) for key in model_module._model_registry)

	def test_unknown_together_fields_are_reported_sorted(self):
		"""The unknown-field error lists names sorted, so the message is the same on every run."""
		with pytest.raises(TypeError, match=r"references unknown field\(s\): \['alpha', 'mid', 'zeta'\]"):

			class GmdBadMany(Model):
				table_name = "gmd_bad_many"
				name = TextField()
				unique_together = [("zeta", "name", "alpha"), ("mid", "zeta")]

	def test_every_proxied_queryset_name_exists_on_queryset(self):
		"""Each name in `_QUERYSET_PROXY` is a real `QuerySet` attribute (catches typos in the split string)."""
		from obele.orm.query import QuerySet

		assert sorted(name for name in model_module._QUERYSET_PROXY if not hasattr(QuerySet, name)) == []

	def test_the_base_model_is_not_registered(self):
		"""model.md L358: the base `Model` class never enters the registry."""
		assert Model not in model_module._model_registry.values()
		assert not any(key.endswith(":Model") for key in model_module._model_registry)


class TestBuildPlans:
	def test_bulk_update_without_fields_writes_every_non_pk_field(self):
		"""model.md L383: the default `bulk_update` field list excludes the primary key."""
		GmdAuthor.create_table()
		ann = GmdAuthor.create(name="Ann")
		ann.name, ann.age, ann.nick = "Anna", 7, "A"
		assert GmdAuthor.bulk_update([ann]) == 1
		assert rows_of("SELECT id, name, age, nick FROM gmd_authors") == [(1, "Anna", 7, "A")]
		assert not ann.is_dirty

	def test_a_model_without_other_fields_inserts_default_values(self):
		"""model.md L394: saving an auto-PK model with no other field uses `INSERT ... DEFAULT VALUES`."""
		GmdOnlyId.create_table()
		assert [GmdOnlyId.create().pk, GmdOnlyId.create().pk] == [1, 2]
		assert rows_of("SELECT id FROM gmd_only_id") == [(1,), (2,)]


# --------------------------------------------------------------------------- instance state and dirty tracking


class TestDirtyTracking:
	def test_a_hand_built_persisted_instance_takes_a_snapshot(self):
		"""model.md L464: `Model(..., _persisted=True)` snapshots its values, so only later changes are dirty."""
		ann = GmdAuthor(id=1, name="a", _persisted=True)
		assert ann.dirty_fields == {}
		ann.name = "b"
		assert ann.dirty_fields == {"name": "b"}

	def test_in_place_change_after_create_is_dirty(self):
		"""model.md L493: after an insert the snapshot of a mutable field is serialized, so in-place changes show."""
		GmdDoc.create_table()
		doc = GmdDoc.create(title="t", data={"a": 1})
		doc.data["b"] = 2
		assert doc.dirty_fields == {"data": {"a": 1, "b": 2}}
		doc.save()
		assert GmdDoc.get_by_pk(doc.pk).data == {"a": 1, "b": 2}

	def test_unsaved_instance_reports_every_non_pk_field(self):
		"""model.md L505: an unsaved instance reports every non-PK field as dirty, including `None` values."""
		assert GmdAuthor(name="a").dirty_fields == {"name": "a", "age": 0, "nick": None}

	def test_loaded_pickled_value_with_identity_equality_is_clean(self):
		"""model.md L516: a loaded pickled object that equals only itself is not dirty; an in-place change is."""
		GmdBlobbed.create_table()
		GmdBlobbed.create(payload=GmdOpaque("x"))
		loaded = GmdBlobbed.get_by_pk(1)
		assert loaded.payload.label == "x"
		assert loaded.dirty_fields == {}
		loaded.payload.label = "y"
		assert list(loaded.dirty_fields) == ["payload"]
		loaded.save()
		assert GmdBlobbed.get_by_pk(1).payload.label == "y"


class TestEquality:
	def test_unsaved_instances_are_equal_only_to_themselves(self):
		"""model.md L539: two unsaved instances with equal values are not equal; an instance equals itself."""
		first, second = GmdAuthor(name="x"), GmdAuthor(name="x")
		assert first != second
		assert first == first
		GmdAuthor.create_table()
		first.save()
		assert first != second and second != first

	def test_repr_names_the_class_and_pk(self):
		"""model.md L533: an instance's debug representation names its class and primary key."""
		assert repr(GmdAuthor(name="x")) == "<GmdAuthor pk=None>"
		GmdAuthor.create_table()
		assert repr(GmdAuthor.create(name="x")) == "<GmdAuthor pk=1>"


# --------------------------------------------------------------------------- schema


class TestSchema:
	def test_check_constraints_are_enforced(self):
		"""model.md L555: `check_constraints` become `CHECK` clauses of the table."""
		GmdGauge.create_table()
		GmdGauge.create(level=1)
		with pytest.raises(IntegrityError, match="CHECK constraint failed"):
			GmdGauge.create(level=-1)
		assert rows_of("SELECT level FROM gmd_gauges") == [(1,)]

	def test_create_table_without_if_not_exists_fails_on_an_existing_table(self):
		"""model.md L556: `create_table(if_not_exists=False)` raises when the table exists."""
		GmdAuthor.create_table()
		with pytest.raises(DatabaseError, match="already exists"):
			GmdAuthor.create_table(if_not_exists=False)

	def test_index_together_creates_a_composite_index(self):
		"""model.md L564: an `index_together` group becomes `idx_<table>_<a>_<b>`."""
		GmdGauge.create_table()
		assert index_names("gmd_gauges") == ["idx_gmd_gauges_level_label"]
		sql = Database.fetch_value("SELECT sql FROM sqlite_master WHERE name = 'idx_gmd_gauges_level_label'")
		assert sql.endswith("ON gmd_gauges (level, label)")

	def test_an_indexed_primary_key_gets_no_extra_index(self):
		"""model.md L563: `index=True` on a primary key creates no redundant index."""
		GmdCode.create_table()
		assert index_names("gmd_codes") == []

	def test_drop_table_without_if_exists_fails_on_a_missing_table(self):
		"""model.md L601: `drop_table(if_exists=False)` raises for a missing table and drops an existing one."""
		with pytest.raises(DatabaseError, match="no such table"):
			GmdAuthor.drop_table(if_exists=False)
		GmdAuthor.create_table()
		GmdAuthor.drop_table(if_exists=False)
		assert "gmd_authors" not in Database.tables()


# --------------------------------------------------------------------------- migration


class TestMigrationDefaults:
	def test_a_new_db_default_column_is_filled_by_sqlite(self):
		"""model.md L623 and L756: a new column with `db_default` is left to SQLite's `DEFAULT`."""
		Database.execute("CREATE TABLE gmd_mig_dbdef (name TEXT NOT NULL, id INTEGER PRIMARY KEY)")
		Database.execute("INSERT INTO gmd_mig_dbdef (name) VALUES ('a'), ('b')")

		class GmdMigDbDefault(Model):
			table_name = "gmd_mig_dbdef"
			name = TextField()
			status = TextField(db_default="'new'")

		GmdMigDbDefault.migrate()
		assert rows_of("SELECT id, name, status FROM gmd_mig_dbdef ORDER BY id") == [(1, "a", "new"), (2, "b", "new")]

	def test_new_nullable_and_primary_key_columns_are_left_to_sqlite(self):
		"""model.md L627 (and L623's primary-key operand): a new nullable column reads `None`, a new key gets rowids."""
		Database.execute("CREATE TABLE gmd_mig_null (title TEXT NOT NULL)")
		Database.execute("INSERT INTO gmd_mig_null (title) VALUES ('a'), ('b')")

		class GmdMigNullable(Model):
			table_name = "gmd_mig_null"
			title = TextField()
			note = TextField(nullable=True)

		GmdMigNullable.migrate()
		assert columns("gmd_mig_null") == ["title", "note", "id"]
		assert rows_of("SELECT id, title, note FROM gmd_mig_null ORDER BY id") == [(1, "a", None), (2, "b", None)]

	def test_defaults_are_coerced_like_an_assignment(self):
		"""model.md L626 and L1341: literal and callable backfill defaults are coerced before they are stored."""
		Database.execute("CREATE TABLE gmd_mig_coerce (name TEXT NOT NULL, id INTEGER PRIMARY KEY)")
		Database.execute("INSERT INTO gmd_mig_coerce (name) VALUES ('a'), ('b')")

		class GmdMigCoerce(Model):
			table_name = "gmd_mig_coerce"
			name = TextField()
			stamp = DateTimeField(default="2024-01-02 03:04:05")
			made = DateTimeField(default=lambda: "2024-05-06 07:08:09")

		GmdMigCoerce.migrate()
		assert rows_of("SELECT stamp, made FROM gmd_mig_coerce ORDER BY id") == [("2024-01-02T03:04:05", "2024-05-06T07:08:09")] * 2

	def test_an_invalid_literal_default_is_rejected_before_the_rebuild(self):
		"""model.md L626: a literal backfill default is validated, so an out-of-range value never reaches the table."""
		Database.execute("CREATE TABLE gmd_mig_bounds (name TEXT NOT NULL, id INTEGER PRIMARY KEY)")
		Database.execute("INSERT INTO gmd_mig_bounds (name) VALUES ('a')")

		class GmdMigBounds(Model):
			table_name = "gmd_mig_bounds"
			name = TextField()
			rank = IntegerField(default=11, max_value=10)

		with pytest.raises(FieldValidationError, match="must be <= 10"):
			GmdMigBounds.migrate()
		assert columns("gmd_mig_bounds") == ["name", "id"]

	def test_every_per_row_default_is_validated(self):
		"""model.md L1341: each value of a callable default is validated, not only the first one checked up front."""
		Database.execute("CREATE TABLE gmd_mig_rows (name TEXT NOT NULL, id INTEGER PRIMARY KEY)")
		Database.execute("INSERT INTO gmd_mig_rows (name) VALUES ('a'), ('b')")

		class GmdMigRows(Model):
			table_name = "gmd_mig_rows"
			name = TextField()
			rank = IntegerField(default=itertools.count(10).__next__, max_value=10)  # 10 up front, then 11, 12

		with pytest.raises(MigrationError, match="user-defined function raised exception"):
			GmdMigRows.migrate()
		assert columns("gmd_mig_rows") == ["name", "id"]
		assert rows_of("SELECT name FROM gmd_mig_rows ORDER BY id") == [("a",), ("b",)]

	def test_a_new_required_column_without_default_is_refused(self):
		"""model.md L629: a new non-nullable column without any default raises before the table is touched."""
		Database.execute("CREATE TABLE gmd_mig_req (name TEXT NOT NULL, id INTEGER PRIMARY KEY)")
		Database.execute("INSERT INTO gmd_mig_req (name) VALUES ('a')")

		class GmdMigRequired(Model):
			table_name = "gmd_mig_req"
			name = TextField()
			extra = TextField()

		with pytest.raises(MigrationError, match="Cannot migrate GmdMigRequired: new non-nullable column 'extra' has no default"):
			GmdMigRequired.migrate()
		assert columns("gmd_mig_req") == ["name", "id"]
		assert rows_of("SELECT name, id FROM gmd_mig_req") == [("a", 1)]


class TestMigrate:
	def test_unknown_rename_target_is_rejected(self):
		"""model.md L636: a rename key that is neither a field nor a column name raises, even on an unchanged table."""
		GmdAuthor.create_table()
		with pytest.raises(MigrationError, match=r"Unknown migration field\(s\) for GmdAuthor: \['nope'\]"):
			GmdAuthor.migrate(rename_fields={"nope": "name"})

	def test_unchanged_table_index_sync_is_atomic(self):
		"""model.md L676: on an unchanged table, a failing index creation rolls back the stale-index drop."""

		class GmdIxPlain(Model):
			table_name = "gmd_ix"
			x_y = TextField()

		class GmdIxWanted(Model):
			table_name = "gmd_ix"
			x_y = TextField(index=True)  # wants idx_gmd_ix_x_y, which gmd_ix_x already owns

		GmdIxPlain.create_table()
		Database.execute("CREATE INDEX idx_gmd_ix_stale ON gmd_ix (x_y)")
		Database.execute("CREATE TABLE gmd_ix_x (y TEXT)")
		Database.execute("CREATE INDEX idx_gmd_ix_x_y ON gmd_ix_x (y)")
		with pytest.raises(MigrationError, match="already used by table 'gmd_ix_x'"):
			GmdIxWanted.migrate()
		assert index_names("gmd_ix") == ["idx_gmd_ix_stale"]


class TestSyncIndexes:
	def test_stale_managed_indexes_are_dropped_on_an_unchanged_table(self):
		"""model.md L700 and L702: `migrate()` of an unchanged table drops stale `idx_<table>_*` indexes only."""
		GmdTagged.create_table()
		Database.execute("CREATE INDEX idx_gmd_tagged_stale ON gmd_tagged (tag)")
		Database.execute("CREATE INDEX gmd_tagged_custom ON gmd_tagged (tag)")
		assert index_names("gmd_tagged") == ["gmd_tagged_custom", "idx_gmd_tagged_stale", "idx_gmd_tagged_tag"]
		GmdTagged.migrate()
		assert index_names("gmd_tagged") == ["gmd_tagged_custom", "idx_gmd_tagged_tag"]


class TestCompileTriggers:
	def test_stale_insert_and_delete_triggers_are_not_restored(self, caplog):
		"""model.md L728 and L730: INSERT and DELETE triggers that read a dropped column are rejected by the rebuild."""
		Database.execute("CREATE TABLE gmd_trig (name TEXT NOT NULL, legacy TEXT, id INTEGER PRIMARY KEY)")
		Database.execute("CREATE TABLE gmd_trig_audit (v TEXT)")
		Database.execute("CREATE TRIGGER gmd_trig_ins AFTER INSERT ON gmd_trig BEGIN INSERT INTO gmd_trig_audit VALUES (new.legacy); END")
		Database.execute("CREATE TRIGGER gmd_trig_del AFTER DELETE ON gmd_trig BEGIN INSERT INTO gmd_trig_audit VALUES (old.legacy); END")
		Database.execute("CREATE TRIGGER gmd_trig_ok AFTER INSERT ON gmd_trig BEGIN INSERT INTO gmd_trig_audit VALUES (new.name); END")

		class GmdTrig(Model):
			table_name = "gmd_trig"
			name = TextField()

		with caplog.at_level("WARNING", logger="obele"):
			GmdTrig.migrate(allow_drop=True)
		assert trigger_names("gmd_trig") == ["gmd_trig_ok"]
		warned = " ".join(record.getMessage() for record in caplog.records)
		assert "gmd_trig_ins" in warned and "gmd_trig_del" in warned
		row = GmdTrig.create(name="x")
		row.delete()
		assert rows_of("SELECT v FROM gmd_trig_audit") == [("x",)]


class TestRebuildTable:
	def test_rename_keyed_by_column_name_carries_the_data(self):
		"""model.md L748: a rename keyed by the field's column name copies the old column."""
		Database.execute("CREATE TABLE gmd_players (handle TEXT NOT NULL, id INTEGER PRIMARY KEY)")
		Database.execute("INSERT INTO gmd_players (handle) VALUES ('ace')")

		class GmdPlayer(Model):
			table_name = "gmd_players"
			nick = TextField(column_name="nick_col")
			level = IntegerField(default=1)

		GmdPlayer.migrate(rename_fields={"nick_col": "handle"})
		assert rows_of("SELECT nick_col, level, id FROM gmd_players") == [("ace", 1, 1)]

	def test_nested_rebuild_is_allowed_when_enforcement_is_off(self):
		"""model.md L769: inside a transaction with foreign keys off, a referenced table may be rebuilt."""
		create_all([GmdParent, GmdChild])
		parent = GmdParent.create(name="p")
		GmdChild.create(parent=parent)
		GmdChild.create(parent=parent)

		class GmdParentWide(Model):
			table_name = "gmd_parents"
			name = TextField()
			extra = TextField(nullable=True)

		with Database.transaction(foreign_keys=False):
			GmdParentWide.migrate()
		assert columns("gmd_parents") == ["name", "extra", "id"]
		assert rows_of("SELECT parent FROM gmd_children ORDER BY id") == [(1,), (1,)]
		assert rows_of("SELECT * FROM pragma_foreign_key_check") == []

	def test_rebuild_without_any_copied_column(self):
		"""model.md L784: a rebuild in which no column survives and none is backfilled issues no copy statement."""
		Database.execute("CREATE TABLE gmd_blank (legacy TEXT)")
		Database.execute("INSERT INTO gmd_blank (legacy) VALUES ('x')")

		class GmdBlank(Model):
			table_name = "gmd_blank"
			note = TextField(nullable=True)

		GmdBlank.migrate(allow_drop=True)
		assert columns("gmd_blank") == ["note", "id"]
		GmdBlank.create(note="n")
		assert [row.note for row in GmdBlank.all()] == ["n"]  # no column survives, so no old row is copied

	def test_a_rebuild_that_orphans_child_rows_is_rolled_back(self):
		"""model.md L803-L805: a parent rebuild that leaves a referencing table's rows dangling is refused and undone."""
		Database.execute("CREATE TABLE gmd_code_parents (code TEXT NOT NULL UNIQUE, alt TEXT NOT NULL, id INTEGER PRIMARY KEY)")
		Database.execute("CREATE TABLE gmd_code_kids (code TEXT REFERENCES gmd_code_parents(code), id INTEGER PRIMARY KEY)")
		Database.execute("INSERT INTO gmd_code_parents (code, alt) VALUES ('a', 'x')")
		Database.execute("INSERT INTO gmd_code_kids (code) VALUES ('a')")

		class GmdCodeParent(Model):
			table_name = "gmd_code_parents"
			code = TextField(unique=True)

		with pytest.raises(MigrationError, match="would leave rows of 'gmd_code_kids' violating foreign-key constraints"):
			# the kid's 'a' would no longer exist (allow_drop: the stored `code` column is replaced by `alt`)
			GmdCodeParent.migrate(rename_fields={"code": "alt"}, allow_drop=True)
		assert columns("gmd_code_parents") == ["code", "alt", "id"]
		assert rows_of("SELECT code, alt FROM gmd_code_parents") == [("a", "x")]

	def test_rebuild_leaves_the_pooled_connection_clean(self):
		"""model.md L789 and L798: after a rebuild, the pooled connection has no backfill function and legacy mode is off."""
		Database.execute("CREATE TABLE gmd_backfill (name TEXT NOT NULL, id INTEGER PRIMARY KEY)")
		Database.execute("INSERT INTO gmd_backfill (name) VALUES ('a')")

		class GmdBackfill(Model):
			table_name = "gmd_backfill"
			name = TextField()
			token = UUIDField(default=uuid.uuid4)

		GmdBackfill.migrate()
		assert Database.status()["pooled_txn_connections"] == 1  # the connection the rebuild used
		with Database.transaction():
			assert Database.pragma("legacy_alter_table") == 0
			with pytest.raises(DatabaseError):
				Database.fetch_value("SELECT obele_backfill_0()")
		assert len(Database.fetch_value("SELECT token FROM gmd_backfill")) == 36


class TestReferencingTables:
	def test_references_in_other_letter_case_count(self):
		"""model.md L812: a hand-written `REFERENCES GMD_PARENTS` makes the table referenced, so a nested rebuild is refused."""
		GmdParent.create_table()
		Database.execute("CREATE TABLE gmd_upper_kid (p INTEGER REFERENCES GMD_PARENTS(id))")

		class GmdParentAlt(Model):
			table_name = "gmd_parents"
			name = TextField()
			extra = TextField(nullable=True)

		with Database.transaction():
			with pytest.raises(MigrationError, match="inside a transaction while foreign keys reference it"):
				GmdParentAlt.migrate()
		assert columns("gmd_parents") == ["name", "id"]


class TestWarnBrokenViews:
	def test_views_over_other_tables_are_not_reported(self, caplog):
		"""model.md L825: a broken view that does not mention the rebuilt table is not reported by its rebuild."""
		Database.execute("CREATE TABLE gmd_other (a TEXT)")
		Database.execute("CREATE VIEW gmd_other_view AS SELECT a FROM gmd_other")
		Database.execute("DROP TABLE gmd_other")  # the view is broken before the rebuild
		Database.execute("CREATE TABLE gmd_viewed (name TEXT NOT NULL, id INTEGER PRIMARY KEY)")
		Database.execute("CREATE VIEW gmd_viewed_names AS SELECT name FROM gmd_viewed")

		class GmdViewed(Model):
			table_name = "gmd_viewed"
			name = TextField()
			extra = TextField(nullable=True)

		with caplog.at_level("WARNING", logger="obele"):
			GmdViewed.migrate()
		assert columns("gmd_viewed") == ["name", "extra", "id"]
		assert [record.getMessage() for record in caplog.records if "view" in record.getMessage()] == []


# --------------------------------------------------------------------------- persistence


class TestSave:
	def test_saving_with_a_cleared_pk_is_reported_as_a_create(self):
		"""model.md L854: `obj.pk = None; obj.save()` inserts a new row and signals `created=True`."""
		GmdAuthor.create_table()
		events = []

		def on_save(sender, instance, created, **kwargs):
			events.append((instance.pk, created))

		post_save.connect(on_save, sender=GmdAuthor)
		try:
			ann = GmdAuthor.create(name="Ann")
			ann.pk = None
			ann.save()
		finally:
			post_save.disconnect(on_save, sender=GmdAuthor)
		assert events == [(1, True), (2, True)]
		assert rows_of("SELECT id, name FROM gmd_authors ORDER BY id") == [(1, "Ann"), (2, "Ann")]


class TestUpdate:
	def test_saving_a_clean_instance_issues_no_update(self):
		"""model.md L886: `save()` of a clean persisted instance sends no `UPDATE`."""
		GmdAuthor.create_table()
		Database.execute("CREATE TABLE gmd_update_log (v TEXT)")
		Database.execute("CREATE TRIGGER gmd_authors_upd AFTER UPDATE ON gmd_authors BEGIN INSERT INTO gmd_update_log VALUES ('u'); END")
		ann = GmdAuthor.create(name="Ann")
		ann.save()
		assert rows_of("SELECT v FROM gmd_update_log") == []
		ann.age = 3
		ann.save()
		assert rows_of("SELECT v FROM gmd_update_log") == [("u",)]

	def test_a_second_in_place_change_after_an_update_is_dirty(self):
		"""model.md L894: after an update the snapshot of a mutable field is serialized, so a later in-place change shows."""
		GmdDoc.create_table()
		doc = GmdDoc.create(title="t")
		doc.data["a"] = 1
		doc.save()
		doc.data["b"] = 2
		assert doc.dirty_fields == {"data": {"a": 1, "b": 2}}
		doc.save()
		assert GmdDoc.get_by_pk(doc.pk).data == {"a": 1, "b": 2}


class TestDelete:
	def test_a_deleted_instance_is_no_longer_persisted(self):
		"""model.md L904: after `delete()` the instance is unsaved again: every field is dirty and `save()` inserts."""
		GmdAuthor.create_table()
		ann = GmdAuthor.create(name="Ann")
		ann.delete()
		assert ann.dirty_fields == {"name": "Ann", "age": 0, "nick": None}
		ann.save()
		assert rows_of("SELECT id, name FROM gmd_authors") == [(ann.pk, "Ann")]


class TestRefresh:
	def test_refreshing_a_deleted_row_raises(self):
		"""model.md L916: refreshing an instance whose row is gone raises `RecordNotFoundError`."""
		GmdAuthor.create_table()
		ann = GmdAuthor.create(name="Ann")
		Database.execute("DELETE FROM gmd_authors")
		with pytest.raises(RecordNotFoundError, match="GmdAuthor with pk=1 not found"):
			ann.refresh()

	def test_refresh_resets_the_dirty_baseline(self):
		"""model.md L924: after `refresh()` the instance is clean relative to the re-read row."""
		GmdAuthor.create_table()
		ann = GmdAuthor.create(name="Ann")
		Database.execute("UPDATE gmd_authors SET name = 'Zed'")
		ann.age = 5
		ann.refresh()
		assert (ann.name, ann.age) == ("Zed", 0)
		assert ann.dirty_fields == {}


# --------------------------------------------------------------------------- loading


class TestLoader:
	def test_raw_rows_do_not_reuse_an_annotated_loader(self):
		"""model.md L960: the same columns loaded with and without annotations use different loaders."""
		GmdScore.create_table()
		GmdScore.create(points=5)
		annotated = GmdScore.annotate(double=F("points") * 2).all()
		assert annotated[0].double == 10
		raw = GmdScore.raw("SELECT *, points * 2 AS double FROM gmd_scores")
		assert raw[0].to_dict() == {"points": 5, "id": 1}


# --------------------------------------------------------------------------- class-level lookups


class TestGetters:
	def test_get_or_none(self):
		"""model.md L1066: `get_or_none` returns the match, or `None` when nothing matches."""
		GmdAuthor.create_table()
		ann = GmdAuthor.create(name="Ann")
		assert GmdAuthor.get_or_none(name="Ann") == ann
		assert GmdAuthor.get_or_none(name="Bob") is None

	def test_get_by_pk_honors_the_soft_delete_scope(self):
		"""model.md L1077: `get_by_pk` on a `SoftDeleteMixin` model does not return a soft-deleted row."""
		GmdArticle.create_table()
		article = GmdArticle.create(title="t")
		assert GmdArticle.get_by_pk(article.pk).title == "t"
		article.delete()
		with pytest.raises(RecordNotFoundError):
			GmdArticle.get_by_pk(article.pk)
		assert GmdArticle.with_deleted().get(id=article.pk).is_deleted is True

	def test_get_by_pk_with_a_missing_pk_raises(self):
		"""model.md L1080: `get_by_pk` of a missing key raises `RecordNotFoundError`."""
		GmdAuthor.create_table()
		with pytest.raises(RecordNotFoundError, match="No GmdAuthor matches the given query"):
			GmdAuthor.get_by_pk(999)


# --------------------------------------------------------------------------- upsert


class TestUpsert:
	def test_upsert_defaults_to_the_first_supplied_unique_field(self):
		"""model.md L1099: without a PK, the conflict target is the first unique field supplied."""
		GmdCategory.create_table()
		first = GmdCategory.upsert(name="Books", label="a")
		second = GmdCategory.upsert(name="Books", label="b")
		assert second.pk == first.pk
		assert rows_of("SELECT id, name, label FROM gmd_categories") == [(first.pk, "Books", "b")]

	def test_conflict_fields_may_be_a_string(self):
		"""model.md L1103: a string `conflict_fields` names one field, not its characters."""
		GmdCategory.create_table()
		GmdCategory.create(name="Books", label="a")
		updated = GmdCategory.upsert(conflict_fields="name", name="Books", label="c")
		assert (updated.pk, updated.label) == (1, "c")
		assert rows_of("SELECT id, label FROM gmd_categories") == [(1, "c")]

	def test_upsert_without_a_conflict_target_raises(self):
		"""model.md L1107: no PK, no unique field and no `conflict_fields` raise `ValueError`."""
		GmdAuthor.create_table()
		with pytest.raises(ValueError, match="needs conflict_fields or a supplied primary/unique field"):
			GmdAuthor.upsert(name="x")
		assert rows_of("SELECT * FROM gmd_authors") == []

	def test_unknown_conflict_or_update_fields_raise(self):
		"""model.md L1111: unknown names in `conflict_fields` or `update_fields` raise `ValueError`."""
		GmdCategory.create_table()
		with pytest.raises(ValueError, match=r"Unknown field\(s\) \['nope'\]"):
			GmdCategory.upsert(conflict_fields=["nope"], name="Books")
		with pytest.raises(ValueError, match=r"Unknown field\(s\) \['ghost'\]"):
			GmdCategory.upsert(update_fields=["ghost"], name="Books")
		assert rows_of("SELECT * FROM gmd_categories") == []

	def test_a_unique_field_conflict_never_rekeys_the_row(self):
		"""model.md L1122: with a unique-field conflict and an explicit PK, the default update set excludes the PK."""
		GmdCategory.create_table()
		GmdCategory.create(name="Books", label="a")
		updated = GmdCategory.upsert(conflict_fields=["name"], id=5, name="Books", label="z")
		assert (updated.pk, updated.label) == (1, "z")
		assert rows_of("SELECT id, name, label FROM gmd_categories") == [(1, "Books", "z")]

	def test_do_nothing_returns_the_existing_row(self):
		"""model.md L1150: `update_fields=[]` takes `DO NOTHING` and returns the surviving row."""
		GmdCategory.create_table()
		existing = GmdCategory.create(name="Books", label="a")
		kept = GmdCategory.upsert(name="Books", label="b", update_fields=[])
		assert (kept.pk, kept.label) == (existing.pk, "a")
		assert rows_of("SELECT id, label FROM gmd_categories") == [(1, "a")]

	def test_a_failure_after_the_write_rolls_the_upsert_back(self):
		"""model.md L1148: the upsert runs in a transaction, so an error loading the returned row undoes the write."""
		GmdCategory.create_table()
		Database.execute("INSERT INTO gmd_categories (name, label, meta) VALUES ('Books', 'old', 'not json')")
		with pytest.raises(FieldValidationError, match="Invalid JSON"):
			GmdCategory.upsert(name="Books", label="new", update_fields=["label"])
		assert rows_of("SELECT label FROM gmd_categories") == [("old",)]


# --------------------------------------------------------------------------- bulk operations


class TestBulkCreate:
	def test_a_defaulted_non_integer_key_may_be_omitted(self):
		"""model.md L1175: items may omit a UUID primary key that has a default."""
		GmdToken.create_table()
		created = GmdToken.bulk_create([{"label": "a"}, {"label": "b"}])
		assert [token.label for token in created] == ["a", "b"]
		assert len({token.pk for token in created}) == 2
		assert sorted(rows_of("SELECT id, label FROM gmd_tokens")) == sorted((str(t.pk), t.label) for t in created)

	def test_an_item_with_two_bad_fields_is_reported_once(self):
		"""model.md L1192: only the first bad field of an item is reported, and the item counts once."""
		GmdStock.create_table()
		with pytest.raises(FieldValidationError) as excinfo:
			GmdStock.bulk_create([{"name": "x", "rank": "abc", "ratio": 5.0}, {"name": "ok"}])
		message = str(excinfo.value)
		assert message.startswith("Validation failed for 1 item(s) in bulk_create:")
		assert message.count("Item 0") == 1 and "field 'rank'" in message and "ratio" not in message
		assert rows_of("SELECT * FROM gmd_stock") == []

	def test_rows_without_columns_use_default_values(self):
		"""model.md L1215: items that supply no column are inserted with `DEFAULT VALUES`."""
		GmdOnlyId.create_table()
		created = GmdOnlyId.bulk_create([{}, {}])
		assert [row.pk for row in created] == [1, 2]
		assert rows_of("SELECT id FROM gmd_only_id") == [(1,), (2,)]

	def test_chunks_stay_below_the_historical_parameter_limit(self):
		"""model.md L1221: each statement binds at most 900 parameters, which fits SQLite's historical limit of 999."""
		GmdWide.create_table()
		items = [{"a": i, "b": i + 1, "c": i + 2} for i in range(1000)]
		with Database.transaction() as conn:
			previous = conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
			try:
				created = GmdWide.bulk_create(items)
			finally:
				conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, previous)
		assert [row.a for row in created] == list(range(1000))
		assert Database.fetch_value("SELECT count(*) FROM gmd_wide") == 1000

	def test_values_are_coerced_unless_validation_is_off(self):
		"""model.md L1187: `bulk_create` coerces each value like an assignment; `validate=False` stores the raw input."""
		GmdEvent.create_table()
		GmdEvent.bulk_create([{"happened": "2024-01-02 03:04:05"}])
		GmdEvent.bulk_create([{"happened": "2024-01-02 03:04:05"}], validate=False)
		assert rows_of("SELECT happened FROM gmd_events ORDER BY id") == [("2024-01-02T03:04:05",), ("2024-01-02 03:04:05",)]

	def test_mixed_column_signatures_keep_input_order(self):
		"""model.md L1227: items grouped into two column signatures come back in input order."""
		GmdMemo.create_table()
		created = GmdMemo.bulk_create([{"a": 1, "note": "x"}, {"a": 2}, {"a": 3, "note": "y"}])
		assert [(row.a, row.note) for row in created] == [(1, "x"), (2, None), (3, "y")]
		assert rows_of("SELECT a, note FROM gmd_memos ORDER BY a") == [(1, "x"), (2, None), (3, "y")]


class TestBulkUpdate:
	def test_no_instances_returns_zero_before_checking_fields(self):
		"""model.md L1271: `bulk_update([])` returns 0 without validating the field names."""
		assert GmdAuthor.bulk_update([], fields=["nope"]) == 0

	def test_an_empty_field_list_writes_nothing(self):
		"""model.md L1274: `bulk_update(objs, fields=[])` returns 0 and writes nothing."""
		GmdAuthor.create_table()
		ann = GmdAuthor.create(name="Ann")
		ann.name = "Anna"
		assert GmdAuthor.bulk_update([ann], fields=[]) == 0
		assert rows_of("SELECT name FROM gmd_authors") == [("Ann",)]
		assert ann.dirty_fields == {"name": "Anna"}

	def test_primary_key_fields_are_refused(self):
		"""model.md L1279: a primary-key field in `fields` raises `ValueError` before any write."""
		GmdAuthor.create_table()
		ann = GmdAuthor.create(name="Ann")
		with pytest.raises(ValueError, match="cannot update primary-key fields"):
			GmdAuthor.bulk_update([ann], fields=["id", "name"])
		assert rows_of("SELECT id, name FROM gmd_authors") == [(1, "Ann")]

	def test_values_are_validated_before_the_write(self):
		"""model.md L1286: the written values are validated, so an out-of-range value raises and nothing is written."""
		GmdStock.create_table()
		stock = GmdStock.create(name="s")
		stock.rank = 11  # the descriptor coerces; bounds are checked by validation
		with pytest.raises(FieldValidationError, match="must be <= 10"):
			GmdStock.bulk_update([stock], fields=["rank"])
		assert rows_of("SELECT rank FROM gmd_stock") == [(0,)]

	def test_an_instance_whose_row_is_gone_stays_dirty(self):
		"""model.md L1299: an instance whose row was deleted elsewhere is not counted and keeps its changes dirty."""
		GmdAuthor.create_table()
		ann = GmdAuthor.create(name="Ann")
		bob = GmdAuthor.create(name="Bob")
		ann.name, bob.name = "Anna", "Bobby"
		Database.execute("DELETE FROM gmd_authors WHERE id = 1")
		assert GmdAuthor.bulk_update([ann, bob], ["name"]) == 1
		assert ann.dirty_fields == {"name": "Anna"}
		assert bob.dirty_fields == {}
		assert rows_of("SELECT id, name FROM gmd_authors") == [(2, "Bobby")]


class TestAffinity:
	def test_numbers_for_a_text_key_are_matched_as_text(self, monkeypatch):
		"""model.md L1331: ints bound to a TEXT key are matched in their stored text form, whatever the RETURNING order."""
		GmdCode.create_table()
		original = GmdCode._load_rows.__func__
		monkeypatch.setattr(GmdCode, "_load_rows", classmethod(lambda cls, rows: list(reversed(original(cls, rows)))))
		created = GmdCode.bulk_create([{"code": 9, "label": "nine"}, {"code": 3, "label": "three"}], validate=False)
		assert [(row.pk, row.label) for row in created] == [("9", "nine"), ("3", "three")]


# --------------------------------------------------------------------------- schema ordering


class TestToposort:
	def test_children_listed_first_come_after_their_parents(self):
		"""model.md L1360 and L1367: a chain given child first is emitted parent first."""
		assert _toposort_models([GmdReview, GmdBook, GmdAuthor]) == [GmdAuthor, GmdBook, GmdReview]

	def test_a_self_reference_does_not_block_its_model(self):
		"""model.md L1355: a self-referencing model is ready at once instead of falling back to the end."""
		assert _toposort_models([GmdBook, GmdNode, GmdAuthor]) == [GmdNode, GmdAuthor, GmdBook]

	def test_references_outside_the_selection_are_ignored(self):
		"""model.md L1355: a reference to a model outside the selection does not delay the referencing model."""
		assert _toposort_models([GmdBook, GmdNode]) == [GmdBook, GmdNode]

	def test_independent_models_keep_input_order(self):
		"""model.md L1362: ties are emitted in input order."""
		assert _toposort_models([GmdAuthor, GmdCategory, GmdScore]) == [GmdAuthor, GmdCategory, GmdScore]

	def test_cycles_fall_back_to_input_order(self):
		"""model.md L1371: models in a reference cycle are appended in input order."""
		assert _toposort_models([GmdCycleQ, GmdAuthor, GmdCycleP]) == [GmdAuthor, GmdCycleQ, GmdCycleP]


class TestCreateAllDropAll:
	def test_no_argument_means_every_registered_model(self, monkeypatch):
		"""model.md L1383 and L1395: `create_all()` and `drop_all()` default to the registry, in FK order."""
		registry = {_model_key(GmdChild): GmdChild, _model_key(GmdParent): GmdParent}
		monkeypatch.setattr(model_module, "_model_registry", registry)
		create_all()
		assert {"gmd_parents", "gmd_children"} <= set(Database.tables())
		GmdChild.create(parent=GmdParent.create(name="p"))
		drop_all()
		assert not {"gmd_parents", "gmd_children"} & set(Database.tables())

	def test_create_all_forwards_if_not_exists(self):
		"""model.md L1385: `create_all(..., if_not_exists=False)` fails on an existing table."""
		create_all([GmdAuthor], if_not_exists=False)
		with pytest.raises(DatabaseError, match="already exists"):
			create_all([GmdAuthor], if_not_exists=False)

	def test_drop_all_drops_children_first(self):
		"""model.md L1396: `drop_all` drops a RESTRICT child before its parent, so rows do not block it."""
		create_all([GmdParent, GmdChild])
		GmdChild.create(parent=GmdParent.create(name="p"))
		with pytest.raises(IntegrityError):
			GmdParent.drop_table()  # the parent alone is blocked by the child row
		drop_all([GmdParent, GmdChild])
		assert not {"gmd_parents", "gmd_children"} & set(Database.tables())
