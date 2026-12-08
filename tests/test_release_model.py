"""Regression tests for the 2.0.0 release hardening of `obele/orm/model.py` and `obele/orm/mixins.py`.

Each test fails on the code before its fix.  Models and tables use the `Rlm` / `rlm_` prefix.
Models whose definition is the thing under test are defined inside the test.
"""

import datetime
import inspect
import threading
import uuid

import pytest
from obele import (
	Database,
	DateTimeField,
	FieldValidationError,
	ForeignKeyField,
	IntegerField,
	Model,
	RecordNotFoundError,
	SoftDeleteMixin,
	TextField,
	TimestampMixin,
	post_save,
	registered_models,
)
from obele.orm.model import _model_registry

_BaseModel = Model  # lets a test define a model class that is itself named `Model`


def rows_of(sql: str, params: list | None = None) -> list[tuple]:
	"""Return the result rows of `sql` as plain tuples."""
	return [tuple(row) for row in Database.fetchall(sql, params)]


class RlmUser(Model):
	table_name = "rlm_users"
	email = TextField(unique=True)
	name = TextField()
	age = IntegerField(nullable=True)
	bio = TextField(default="")


class RlmDoc(TimestampMixin, SoftDeleteMixin, Model):
	table_name = "rlm_docs"
	slug = TextField(unique=True)
	title = TextField(default="", max_length=10)


class RlmAuthor(Model):
	table_name = "rlm_authors"
	name = TextField()


class RlmBook(Model):
	table_name = "rlm_books"
	author = ForeignKeyField(to=RlmAuthor, related_name="rlm_books")
	title = TextField()


class RlmEditor(RlmAuthor):
	table_name = "rlm_editors"


# --------------------------------------------------------------------------- upsert


class TestUpsertKeepsUnsuppliedFields:
	def test_a_conflict_updates_only_the_supplied_fields(self):
		"""upsert() reset every field the caller left out to its default on a conflict (data loss)."""
		RlmUser.create_table()
		RlmUser.create(email="a@x", name="Alice", age=30, bio="hello")
		updated = RlmUser.upsert(email="a@x", name="Alicia")
		assert rows_of("SELECT email, name, age, bio FROM rlm_users") == [("a@x", "Alicia", 30, "hello")]
		assert (updated.name, updated.age, updated.bio) == ("Alicia", 30, "hello")
		assert not updated.is_dirty

	def test_only_the_conflict_field_supplied_keeps_the_row(self):
		"""With nothing but the conflict target supplied there is nothing to update: the stored row is returned."""
		RlmUser.create_table()
		existing = RlmUser.create(email="a@x", name="Alice", age=30, bio="hello")
		with pytest.raises(FieldValidationError):
			RlmUser.upsert(email="a@x")  # `name` is required for the insert half
		kept = RlmUser.upsert(conflict_fields="email", email="a@x", name="Alice")
		assert kept.pk == existing.pk
		assert rows_of("SELECT name, age, bio FROM rlm_users") == [("Alice", 30, "hello")]

	def test_explicit_update_fields_are_still_honored(self):
		"""`update_fields` keeps its meaning: exactly those columns are written, supplied or not."""
		RlmUser.create_table()
		RlmUser.create(email="a@x", name="Alice", age=30, bio="hello")
		RlmUser.upsert(email="a@x", name="Zed", age=99, update_fields=["age", "bio"])
		assert rows_of("SELECT name, age, bio FROM rlm_users") == [("Alice", 99, "")]

	def test_a_new_row_still_gets_its_defaults(self):
		"""The insert half is unchanged: fields left out take their defaults."""
		RlmUser.create_table()
		created = RlmUser.upsert(email="n@x", name="New")
		assert (created.age, created.bio) == (None, "")
		assert rows_of("SELECT email, name, age, bio FROM rlm_users") == [("n@x", "New", None, "")]

	def test_do_nothing_returns_a_soft_deleted_row(self):
		"""The DO NOTHING path looked the survivor up through the default queryset and raised for a soft-deleted row."""
		RlmDoc.create_table()
		doc = RlmDoc.create(slug="s", title="old")
		doc.delete()
		kept = RlmDoc.upsert(slug="s", title="new", update_fields=[])
		assert (kept.pk, kept.title, kept.is_deleted) == (doc.pk, "old", True)
		assert rows_of("SELECT title, is_deleted FROM rlm_docs") == [("old", 1)]

	def test_a_soft_deleted_row_stays_deleted_unless_the_flags_are_supplied(self):
		"""Pins a consequence of "only the supplied fields": upsert() no longer revives a soft-deleted row by itself."""
		RlmDoc.create_table()
		doc = RlmDoc.create(slug="s", title="old")
		doc.delete()
		hit = RlmDoc.upsert(slug="s", title="new")
		assert (hit.pk, hit.title, hit.is_deleted) == (doc.pk, "new", True)
		assert rows_of("SELECT title, is_deleted, deleted_at IS NULL FROM rlm_docs") == [("new", 1, 0)]
		assert RlmDoc.count() == 0
		revived = RlmDoc.upsert(slug="s", title="again", is_deleted=False, deleted_at=None)
		assert (revived.pk, revived.is_deleted, revived.deleted_at) == (doc.pk, False, None)
		assert rows_of("SELECT title, is_deleted, deleted_at FROM rlm_docs") == [("again", 0, None)]
		assert RlmDoc.get(slug="s").pk == doc.pk


# --------------------------------------------------------------------------- save() of a vanished row


class TestSaveOfAVanishedRow:
	def test_save_raises_when_the_row_was_deleted_elsewhere(self):
		"""save() ran an UPDATE that matched no row and reported success (post_save sent, instance marked clean)."""
		RlmUser.create_table()
		user = RlmUser.create(email="a@x", name="Alice")
		sent = []

		def on_save(sender, instance, created, **kwargs):
			sent.append(created)

		post_save.connect(on_save, sender=RlmUser)
		try:
			Database.execute("DELETE FROM rlm_users WHERE id = ?", [user.pk])
			user.name = "Alicia"
			with pytest.raises(RecordNotFoundError, match="no longer exists"):
				user.save()
		finally:
			post_save.disconnect(on_save, sender=RlmUser)
		assert sent == []
		assert user.dirty_fields == {"name": "Alicia"}
		assert rows_of("SELECT * FROM rlm_users") == []

	async def test_asave_raises_too(self):
		"""The async twin runs the same code."""
		await RlmUser.acreate_table()
		user = await RlmUser.acreate(email="a@x", name="Alice")
		await Database.aexecute("DELETE FROM rlm_users")
		user.name = "Alicia"
		with pytest.raises(RecordNotFoundError, match="no longer exists"):
			await user.asave()

	def test_an_existing_row_and_a_clean_instance_still_save(self):
		"""A matched UPDATE, and a save with nothing to write, are unaffected."""
		RlmUser.create_table()
		user = RlmUser.create(email="a@x", name="Alice")
		user.name = "Alicia"
		user.save()
		assert rows_of("SELECT name FROM rlm_users") == [("Alicia",)]
		user.save()  # nothing dirty: no statement, no error
		instance, created = RlmUser.update_or_create(defaults={"name": "Al"}, email="a@x")
		assert (created, instance.name) == (False, "Al")

	def test_soft_delete_of_a_vanished_row_raises_and_keeps_the_instance_undeleted(self):
		"""SoftDeleteMixin.delete() on a row that is gone reported success and left `is_deleted=True` in memory."""
		RlmDoc.create_table()
		doc = RlmDoc.create(slug="s", title="t")
		Database.execute("DELETE FROM rlm_docs")
		with pytest.raises(RecordNotFoundError):
			doc.delete()
		assert (doc.is_deleted, doc.deleted_at) == (False, None)

	def test_a_failed_soft_delete_does_not_mark_the_instance_deleted(self):
		"""When the save behind delete() failed validation, the instance still claimed to be deleted."""
		RlmDoc.create_table()
		doc = RlmDoc.create(slug="s", title="t")
		doc.title = "x" * 11  # exceeds max_length, so the save inside delete() fails
		with pytest.raises(FieldValidationError):
			doc.delete()
		assert (doc.is_deleted, doc.deleted_at) == (False, None)
		assert rows_of("SELECT is_deleted FROM rlm_docs") == [(0,)]
		doc.title = "ok"
		doc.delete()
		assert doc.is_deleted and rows_of("SELECT is_deleted FROM rlm_docs") == [(1,)]
		doc.title = "y" * 11
		with pytest.raises(FieldValidationError):
			doc.restore()
		assert doc.is_deleted and doc.deleted_at is not None

	def test_a_written_soft_delete_stays_deleted_when_a_post_save_receiver_raises(self):
		"""The rollback of a failed delete() also ran after the UPDATE had committed, so the next save() undeleted the row."""
		RlmDoc.create_table()
		doc = RlmDoc.create(slug="s", title="t")

		def failing_receiver(sender, instance, created, **kwargs):
			raise RuntimeError("receiver failed")

		post_save.connect(failing_receiver, sender=RlmDoc)
		try:
			with pytest.raises(RuntimeError, match="receiver failed"):
				doc.delete()
		finally:
			post_save.disconnect(failing_receiver, sender=RlmDoc)
		assert rows_of("SELECT is_deleted, deleted_at IS NULL FROM rlm_docs") == [(1, 0)]
		assert doc.is_deleted is True and doc.deleted_at is not None
		assert not {"is_deleted", "deleted_at"} & doc.dirty_fields.keys()
		doc.title = "edited"
		doc.save()  # an unrelated save must not write the flags back
		assert rows_of("SELECT title, is_deleted, deleted_at IS NULL FROM rlm_docs") == [("edited", 1, 0)]

	def test_a_written_restore_stays_restored_when_a_post_save_receiver_raises(self):
		"""The same for restore(): the row is restored in the database, so the instance must say so too."""
		RlmDoc.create_table()
		doc = RlmDoc.create(slug="s", title="t")
		doc.delete()

		def failing_receiver(sender, instance, created, **kwargs):
			raise RuntimeError("receiver failed")

		post_save.connect(failing_receiver, sender=RlmDoc)
		try:
			with pytest.raises(RuntimeError, match="receiver failed"):
				doc.restore()
		finally:
			post_save.disconnect(failing_receiver, sender=RlmDoc)
		assert rows_of("SELECT is_deleted, deleted_at FROM rlm_docs") == [(0, None)]
		assert (doc.is_deleted, doc.deleted_at) == (False, None)
		doc.title = "edited"
		doc.save()
		assert rows_of("SELECT title, is_deleted, deleted_at FROM rlm_docs") == [("edited", 0, None)]

	def test_save_through_a_view_with_an_instead_of_trigger_succeeds(self):
		"""SQLite counts 0 changed rows for an UPDATE an INSTEAD OF trigger handles; save() took that for a vanished row."""
		Database.execute("CREATE TABLE rlm_real (id INTEGER PRIMARY KEY, name TEXT NOT NULL, hidden INTEGER DEFAULT 0)")
		Database.execute("CREATE VIEW rlm_view AS SELECT id, name FROM rlm_real WHERE hidden = 0")
		Database.execute(
			"CREATE TRIGGER rlm_view_upd INSTEAD OF UPDATE ON rlm_view BEGIN UPDATE rlm_real SET name = NEW.name WHERE id = OLD.id; END"
		)
		Database.execute("INSERT INTO rlm_real (name) VALUES ('x')")

		class RlmViewRow(Model):
			table_name = "rlm_view"
			name = TextField()

		sent = []

		def on_save(sender, instance, created, **kwargs):
			sent.append(created)

		row = RlmViewRow.get(id=1)
		row.name = "y"
		post_save.connect(on_save, sender=RlmViewRow)
		try:
			row.save()
		finally:
			post_save.disconnect(on_save, sender=RlmViewRow)
		assert rows_of("SELECT id, name FROM rlm_real") == [(1, "y")]
		assert sent == [False]
		assert row.dirty_fields == {}
		# A row that left the view is still reported as gone.
		Database.execute("UPDATE rlm_real SET hidden = 1")
		row.name = "z"
		with pytest.raises(RecordNotFoundError, match="no longer exists"):
			row.save()
		assert rows_of("SELECT name FROM rlm_real") == [("y",)]

	async def test_asave_through_a_view_succeeds_too(self):
		"""The async twin runs the same code."""
		await Database.aexecute("CREATE TABLE rlm_real (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
		await Database.aexecute("CREATE VIEW rlm_view AS SELECT id, name FROM rlm_real")
		await Database.aexecute(
			"CREATE TRIGGER rlm_view_upd INSTEAD OF UPDATE ON rlm_view BEGIN UPDATE rlm_real SET name = NEW.name WHERE id = OLD.id; END"
		)
		await Database.aexecute("INSERT INTO rlm_real (name) VALUES ('x')")

		class RlmViewRow(Model):
			table_name = "rlm_view"
			name = TextField()

		row = await RlmViewRow.aget(id=1)
		row.name = "y"
		await row.asave()
		assert rows_of("SELECT id, name FROM rlm_real") == [(1, "y")]
		assert not row.is_dirty

	def test_an_update_a_trigger_ignores_is_not_reported_as_a_vanished_row(self):
		"""A BEFORE UPDATE trigger using RAISE(IGNORE) also yields 0 changed rows while the row exists: no false error."""
		Database.execute("CREATE TABLE rlm_locked (id INTEGER PRIMARY KEY, name TEXT NOT NULL, locked INTEGER DEFAULT 0)")
		Database.execute("CREATE TRIGGER rlm_lock BEFORE UPDATE ON rlm_locked WHEN OLD.locked = 1 BEGIN SELECT RAISE(IGNORE); END")
		Database.execute("INSERT INTO rlm_locked (name, locked) VALUES ('x', 1)")

		class RlmLocked(Model):
			table_name = "rlm_locked"
			name = TextField()

		row = RlmLocked.get(id=1)
		row.name = "z"
		row.save()  # as before the check existed: the trigger's decision, not an error
		assert rows_of("SELECT name FROM rlm_locked") == [("x",)]

	def test_a_vanished_row_is_still_detected_inside_a_transaction(self):
		"""The existence lookup reads through the open transaction, so a row deleted earlier in it counts as gone."""
		RlmUser.create_table()
		user = RlmUser.create(email="a@x", name="Alice")
		with Database.transaction():
			Database.execute("DELETE FROM rlm_users WHERE id = ?", [user.pk])
			user.name = "Alicia"
			with pytest.raises(RecordNotFoundError, match="no longer exists"):
				user.save()
		assert user.dirty_fields == {"name": "Alicia"}


# --------------------------------------------------------------------------- reverse relations


class TestReverseRelations:
	def test_two_keys_to_one_target_need_distinct_related_names(self):
		"""Two FKs from one model to the same target installed one accessor and silently dropped the other."""

		class RlmPerson(Model):
			table_name = "rlm_people"
			name = TextField()

		with pytest.raises(ValueError, match=r"already used by RlmMessage\.sender; give RlmMessage\.recipient a distinct related_name"):

			class RlmMessage(Model):
				table_name = "rlm_messages"
				sender = ForeignKeyField(to=RlmPerson)
				recipient = ForeignKeyField(to=RlmPerson)

		assert RlmPerson._reverse_relations == {}
		assert not hasattr(RlmPerson, "rlmmessage_set")
		assert f"{__name__}:RlmMessage" not in _model_registry

		with pytest.raises(ValueError, match="already used by RlmGame.home"):

			class RlmGame(Model):
				table_name = "rlm_games"
				home = ForeignKeyField(to=RlmPerson, related_name="rlm_games")
				away = ForeignKeyField(to=RlmPerson, related_name="rlm_games")

		assert RlmPerson._reverse_relations == {}

		class RlmMessage(Model):  # the corrected definition gets both accessors
			table_name = "rlm_messages"
			sender = ForeignKeyField(to=RlmPerson, related_name="rlm_sent")
			recipient = ForeignKeyField(to=RlmPerson, related_name="rlm_received")
			body = TextField()

		RlmPerson.create_table()
		RlmMessage.create_table()
		ann, bob = RlmPerson.create(name="ann"), RlmPerson.create(name="bob")
		RlmMessage.create(sender=ann, recipient=bob, body="1")
		RlmMessage.create(sender=bob, recipient=ann, body="2")
		RlmMessage.create(sender=bob, recipient=ann, body="3")
		assert (ann.rlm_sent.count(), ann.rlm_received.count()) == (1, 2)
		assert (bob.rlm_sent.count(), bob.rlm_received.count()) == (2, 1)

	def test_a_self_referential_pair_of_keys_is_checked_too(self):
		"""The same check covers two keys that point back at their own model."""
		with pytest.raises(ValueError, match="distinct related_name"):

			class RlmNode(Model):
				table_name = "rlm_nodes"
				parent = ForeignKeyField(to="RlmNode", nullable=True)
				origin = ForeignKeyField(to="RlmNode", nullable=True)

	def test_an_inherited_key_still_shares_its_parents_accessor(self):
		"""A concrete subclass inheriting one FK (same field name) is not a conflict."""

		class RlmOwner(Model):
			table_name = "rlm_owners"
			name = TextField()

		class RlmPet(Model):
			table_name = "rlm_pets"
			owner = ForeignKeyField(to=RlmOwner, related_name="rlm_pets")

		class RlmDog(RlmPet):
			table_name = "rlm_dogs"

		assert RlmOwner._reverse_relations["rlm_pets"].related_model is RlmPet

	def test_a_subclass_of_the_target_does_not_inherit_the_accessor(self):
		"""A concrete subclass of the target has its own table, yet its instances served the parent table's related rows."""
		for model in (RlmAuthor, RlmBook, RlmEditor):
			model.create_table()
		author = RlmAuthor.create(name="author")
		editor = RlmEditor.create(name="editor")
		RlmBook.create(author=author, title="by the author")
		assert editor.pk == author.pk  # same key value, different table
		assert [book.title for book in author.rlm_books.all()] == ["by the author"]
		assert not hasattr(editor, "rlm_books")
		with pytest.raises(AttributeError, match="rlm_books"):
			editor.rlm_books.all()
		assert "rlm_books" not in RlmEditor._reverse_relations

	def test_create_through_the_manager_drops_the_prefetched_rows(self):
		"""After `owner.books.create(...)` the manager kept serving the prefetched list without the new row."""
		RlmAuthor.create_table()
		RlmBook.create_table()
		RlmBook.create(author=RlmAuthor.create(name="a"), title="one")
		author = RlmAuthor.prefetch_related("rlm_books").all()[0]
		assert author.rlm_books.count() == 1
		author.rlm_books.create(title="two")
		assert author.rlm_books.count() == 2
		assert sorted(book.title for book in author.rlm_books.all()) == ["one", "two"]

	async def test_acreate_through_the_manager_drops_the_prefetched_rows(self):
		"""The async twin of the manager's create does the same."""
		await RlmAuthor.acreate_table()
		await RlmBook.acreate_table()
		await RlmBook.acreate(author=await RlmAuthor.acreate(name="a"), title="one")
		author = (await RlmAuthor.prefetch_related("rlm_books").aall())[0]
		await author.rlm_books.acreate(title="two")
		assert await author.rlm_books.acount() == 2
		assert sorted(book.title for book in await author.rlm_books.aall()) == ["one", "two"]

	def test_a_subclass_sharing_the_targets_table_keeps_the_accessor(self):
		"""A proxy-style subclass (same `table_name` as its parent) holds the rows the key references; it lost the accessor."""

		class RlmStaffAuthor(RlmAuthor):
			table_name = "rlm_authors"

			def label(self):
				return f"staff:{self.name}"

		class RlmShoutingAuthor(RlmAuthor):
			table_name = "RLM_AUTHORS"  # SQLite table names are case-insensitive: still the same table

		for model in (RlmAuthor, RlmBook, RlmEditor):
			model.create_table()
		author = RlmAuthor.create(name="ann")
		RlmBook.create(author=author, title="one")
		proxy = RlmStaffAuthor.get_by_pk(author.pk)
		assert proxy.label() == "staff:ann"
		assert hasattr(proxy, "rlm_books")
		assert [book.title for book in proxy.rlm_books.all()] == ["one"]
		proxy.rlm_books.create(title="two")
		assert sorted(book.title for book in author.rlm_books.all()) == ["one", "two"]
		assert RlmShoutingAuthor.get_by_pk(author.pk).rlm_books.count() == 2
		# A subclass with its own table still has no accessor, and so does a same-table subclass of it.
		editor = RlmEditor.create(name="editor")

		class RlmStaffEditor(RlmEditor):
			table_name = "rlm_editors"

		assert not hasattr(editor, "rlm_books")
		assert not hasattr(RlmStaffEditor.get_by_pk(editor.pk), "rlm_books")


# --------------------------------------------------------------------------- metaclass


class TestMetaclass:
	def test_a_model_class_named_model_is_registered(self):
		"""A user model named `Model` was skipped by the registry: no string FK to it, no reverse accessor from it."""
		key = f"{__name__}:Model"
		try:

			class RlmTag(_BaseModel):
				table_name = "rlm_tags"
				label = TextField()

			class Model(_BaseModel):
				table_name = "rlm_named_model"
				label = TextField()
				tag = ForeignKeyField(to=RlmTag, related_name="rlm_named", nullable=True)

			assert _model_registry.get(key) is Model
			assert Model in registered_models()
			assert RlmTag._reverse_relations["rlm_named"].related_model is Model

			class RlmPart(_BaseModel):
				table_name = "rlm_parts"
				owner = ForeignKeyField(to=key, related_name="rlm_parts")

			for model in (RlmTag, Model, RlmPart):
				model.create_table()
			owner = Model.create(label="m", tag=RlmTag.create(label="t"))
			RlmPart.create(owner=owner)
			assert owner.rlm_parts.count() == 1
			assert owner.tag.rlm_named.count() == 1
		finally:
			_model_registry.pop(key, None)

	def test_fields_resolve_in_attribute_lookup_order(self):
		"""Two bases declaring one field name: `_fields` took the last base while attribute access used the first."""

		class RlmStampA:
			stamp = DateTimeField(nullable=True)

		class RlmStampB:
			stamp = TextField(nullable=True)
			note = TextField(nullable=True)

		class RlmBoth(RlmStampA, RlmStampB, Model):
			table_name = "rlm_both"
			name = TextField()

		assert RlmBoth._fields["stamp"] is inspect.getattr_static(RlmBoth, "stamp")
		assert isinstance(RlmBoth._fields["stamp"], DateTimeField)
		assert list(RlmBoth._fields) == ["stamp", "note", "name", "id"]
		RlmBoth.create_table()
		when = datetime.datetime(2024, 5, 6, 7, 8, 9, tzinfo=datetime.UTC)
		pk = RlmBoth.create(name="x", stamp=when, note="n").pk
		assert RlmBoth.get_by_pk(pk).stamp == when

	def test_a_concrete_parent_listed_first_keeps_its_field(self):
		"""A concrete parent listed before a mixin wins, exactly as Python resolves the attribute."""

		class RlmCounted(Model):
			table_name = "rlm_counted"
			amount = IntegerField(default=1)

		class RlmAmountMixin:
			amount = TextField(default="text")
			extra = TextField(default="e")

		class RlmCountedChild(RlmCounted, RlmAmountMixin):
			table_name = "rlm_counted_child"

		assert RlmCountedChild._fields["amount"] is inspect.getattr_static(RlmCountedChild, "amount")
		assert isinstance(RlmCountedChild._fields["amount"], IntegerField)
		RlmCountedChild.create_table()
		child = RlmCountedChild.create()
		assert (child.amount, child.extra) == (1, "e")
		assert rows_of("SELECT amount, extra FROM rlm_counted_child") == [(1, "e")]

	def test_a_diamond_of_models_resolves_fields_along_the_mro(self):
		"""In `C(A, B)` with a shared ancestor, `C.x` is B's override (the MRO is C, A, B, Base), not the first base's."""

		class RlmDiaBase(Model):
			table_name = "rlm_dia_base"
			x = TextField(default="t")
			y = TextField(default="y")

		class RlmDiaA(RlmDiaBase):
			table_name = "rlm_dia_a"

		class RlmDiaB(RlmDiaBase):
			table_name = "rlm_dia_b"
			x = IntegerField(default=5)

		class RlmDiaC(RlmDiaA, RlmDiaB):
			table_name = "rlm_dia_c"

		class RlmDiaD(RlmDiaB, RlmDiaA):
			table_name = "rlm_dia_d"

		for model in (RlmDiaC, RlmDiaD):
			assert [klass.__name__ for klass in model.__mro__[1:4]] in (
				["RlmDiaA", "RlmDiaB", "RlmDiaBase"],
				["RlmDiaB", "RlmDiaA", "RlmDiaBase"],
			)
			for name in model._fields:
				assert model._fields[name] is inspect.getattr_static(model, name), (model.__name__, name)
			assert model._fields["x"] is RlmDiaB._fields["x"]
			assert list(model._fields) == ["x", "y", "id"]  # the column order is unchanged
			model.create_table()
			row = model.create()
			assert (row.x, row.y) == (5, "y")
			row.x = 7
			row.save()
			assert rows_of(f"SELECT x, typeof(x), y FROM {model.table_name}") == [(7, "integer", "y")]

	def test_a_diamond_of_mixins_resolves_fields_along_the_mro(self):
		"""The same for plain mixins: `E(M1, M2, Model)` with M2 overriding their shared base's field."""

		class RlmMix0:
			y = TextField(default="m0")
			z = TextField(default="z")

		class RlmMix1(RlmMix0):
			pass

		class RlmMix2(RlmMix0):
			y = IntegerField(default=3)

		class RlmMixE(RlmMix1, RlmMix2, Model):
			table_name = "rlm_mix_e"

		class RlmMixF(RlmMix2, RlmMix1, Model):
			table_name = "rlm_mix_f"

		for model in (RlmMixE, RlmMixF):
			for name in model._fields:
				assert model._fields[name] is inspect.getattr_static(model, name), (model.__name__, name)
			assert isinstance(model._fields["y"], IntegerField)
			assert list(model._fields) == ["y", "z", "id"]
			model.create_table()
			assert (model.create().y, model.create(y=9).z) == (3, "z")
			assert rows_of(f"SELECT y, typeof(y) FROM {model.table_name}") == [(3, "integer"), (9, "integer")]

	def test_a_field_redeclared_in_the_class_body_still_wins(self):
		"""The class's own declaration beats every base, diamond or not."""

		class RlmOwnBase(Model):
			table_name = "rlm_own_base"
			x = TextField(default="t")

		class RlmOwnA(RlmOwnBase):
			table_name = "rlm_own_a"

		class RlmOwnB(RlmOwnBase):
			table_name = "rlm_own_b"
			x = IntegerField(default=5)

		class RlmOwnC(RlmOwnA, RlmOwnB):
			table_name = "rlm_own_c"
			x = DateTimeField(nullable=True)

		assert isinstance(RlmOwnC._fields["x"], DateTimeField)
		assert RlmOwnC._fields["x"] is inspect.getattr_static(RlmOwnC, "x")


# --------------------------------------------------------------------------- migrate


class TestMigrateNameCase:
	def test_columns_that_differ_only_in_case_keep_their_data(self):
		"""SQLite column names are case-insensitive, but migrate() treated `Name` as absent and dropped its data and keys."""
		Database.execute("CREATE TABLE rlm_legacy (ID INTEGER PRIMARY KEY, Name TEXT NOT NULL, Email TEXT)")
		Database.execute("INSERT INTO rlm_legacy (ID, Name, Email) VALUES (10, 'Ann', 'ann@x'), (20, 'Bob', 'bob@x')")

		class RlmLegacy(Model):
			table_name = "rlm_legacy"
			name = TextField()
			email = TextField(nullable=True)
			age = IntegerField(nullable=True)

		RlmLegacy.migrate()
		assert rows_of("SELECT id, name, email, age FROM rlm_legacy ORDER BY id") == [
			(10, "Ann", "ann@x", None),
			(20, "Bob", "bob@x", None),
		]
		assert [row["name"] for row in Database.fetchall("PRAGMA table_info(rlm_legacy)")] == ["name", "email", "age", "id"]
		assert [(row.pk, row.name, row.email) for row in RlmLegacy.order_by("id").all()] == [(10, "Ann", "ann@x"), (20, "Bob", "bob@x")]

	def test_a_rename_matches_the_old_column_in_any_case(self):
		"""`rename_fields` naming the old column in another letter case was rejected as 'no such column'."""
		Database.execute("CREATE TABLE rlm_headed (id INTEGER PRIMARY KEY, Title TEXT)")
		Database.execute("INSERT INTO rlm_headed (Title) VALUES ('hello')")

		class RlmHeaded(Model):
			table_name = "rlm_headed"
			heading = TextField(nullable=True)

		RlmHeaded.migrate(rename_fields={"heading": "title"})
		assert rows_of("SELECT id, heading FROM rlm_headed") == [(1, "hello")]

	def test_a_table_name_that_differs_only_in_case_is_migrated(self):
		"""migrate() did not find `RLM_Gadget` for a model named `rlm_gadget`, so it silently left the old schema in place."""
		Database.execute("CREATE TABLE RLM_Gadget (id INTEGER PRIMARY KEY, label TEXT)")
		Database.execute("CREATE INDEX rlm_gadget_custom ON RLM_Gadget (label)")
		Database.execute("INSERT INTO RLM_Gadget (label) VALUES ('g1')")

		class RlmGadget(Model):
			table_name = "rlm_gadget"
			label = TextField(nullable=True)
			qty = IntegerField(default=7)

		assert RlmGadget._table_exists()
		RlmGadget.migrate()
		assert rows_of("SELECT id, label, qty FROM rlm_gadget") == [(1, "g1", 7)]
		assert rows_of("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'rlm_gadget' COLLATE NOCASE") == [
			("rlm_gadget_custom",)
		]
		assert RlmGadget.create(label="g2").qty == 7


class TestMigrateRace:
	def test_the_copy_is_planned_after_the_write_lock_is_taken(self, tmp_path, monkeypatch):
		"""Two processes migrating at start-up: the loser copied from a stale column list and regenerated committed values."""
		Database.configure(str(tmp_path / "rlm_race.sqlite3"))
		Database.execute("CREATE TABLE rlm_race (name TEXT NOT NULL, id INTEGER PRIMARY KEY)")
		Database.executemany("INSERT INTO rlm_race (name) VALUES (?)", [("a",), ("b",), ("c",)])

		class RlmRace(Model):
			table_name = "rlm_race"
			name = TextField()
			token = TextField(default=lambda: uuid.uuid4().hex, unique=True)

		committed: list[list[tuple]] = []
		errors: list[BaseException] = []
		real_in_transaction = Database.in_transaction

		def other_process() -> None:
			try:
				RlmRace.migrate()
				committed.append(rows_of("SELECT id, name, token FROM rlm_race ORDER BY id"))
			except BaseException as exc:
				errors.append(exc)

		def racing_in_transaction() -> bool:
			# The first caller is this thread's migrate(), which has already read the old schema:
			# let a competitor finish the same migration before it takes the write lock.
			if not committed and not errors and threading.current_thread() is threading.main_thread():
				worker = threading.Thread(target=other_process)
				worker.start()
				worker.join()
			return real_in_transaction()

		monkeypatch.setattr(Database, "in_transaction", racing_in_transaction)
		RlmRace.migrate()
		monkeypatch.undo()
		assert errors == [] and len(committed) == 1
		assert len({token for _, _, token in committed[0]}) == 3
		assert rows_of("SELECT id, name, token FROM rlm_race ORDER BY id") == committed[0]

	def test_a_stale_decision_to_rebuild_is_rechecked(self):
		"""_rebuild_table() entered for a table that already matches (the caller's read was stale) only syncs indexes."""
		Database.execute("CREATE TABLE rlm_fresh (name TEXT NOT NULL, id INTEGER PRIMARY KEY)")
		Database.execute("CREATE TRIGGER rlm_fresh_guard BEFORE DELETE ON rlm_fresh BEGIN SELECT RAISE(ABORT, 'no deletes'); END")
		Database.execute("INSERT INTO rlm_fresh (name) VALUES ('kept')")

		class RlmFresh(Model):
			table_name = "rlm_fresh"
			name = TextField(index=True)

		before = rows_of("SELECT rootpage FROM sqlite_master WHERE name = 'rlm_fresh'")
		RlmFresh._rebuild_table({})
		assert rows_of("SELECT rootpage FROM sqlite_master WHERE name = 'rlm_fresh'") == before, "the table must not be rebuilt"
		assert rows_of("SELECT name FROM rlm_fresh") == [("kept",)]
		assert rows_of("SELECT name FROM sqlite_master WHERE tbl_name = 'rlm_fresh' AND type != 'table' ORDER BY name") == [
			("idx_rlm_fresh_name",),
			("rlm_fresh_guard",),
		]


class TestBulkCreateItemTypes:
	def test_an_item_whose_keys_are_a_list_is_accepted(self):
		"""Any mapping works as an item; one whose `keys()` returns a list raised `TypeError`."""
		RlmUser.create_table()

		class Item(dict):
			def keys(self):
				return list(super().keys())

		created = RlmUser.bulk_create([Item(email="list@x", name="List")])
		assert [user.email for user in created] == ["list@x"]
		with pytest.raises(FieldValidationError, match=r"unknown field\(s\) \['nope'\]"):
			RlmUser.bulk_create([Item(email="bad@x", name="Bad", nope=1)])
