"""Regression coverage for defects fixed during the whole-library review.

Each test pins a behavior that was previously wrong: data loss in `migrate()`,
case-insensitive `contains`, lost JSON mutations, broken UUID primary keys,
and similar edge cases.
"""

import asyncio
import datetime
import decimal
import enum
import ipaddress
import threading
import uuid

import pytest
from obele import (
	BooleanField,
	Database,
	DatabaseError,
	DateField,
	DecimalField,
	EnumField,
	F,
	FieldValidationError,
	ForeignKeyField,
	IntegerField,
	IntegrityError,
	IPAddressField,
	JSONField,
	KVStore,
	MigrationError,
	Model,
	PickleField,
	RealField,
	SearchIndex,
	Signal,
	TextField,
	TimestampField,
	UUIDField,
	create_all,
)
from obele.orm.cli import _dedupe_models


class RgAuthor(Model):
	table_name = "rg_authors"
	name = TextField()


class RgBook(Model):
	table_name = "rg_books"
	title = TextField(index=True)
	author = ForeignKeyField(to=RgAuthor, related_name="books")


class RgDoc(Model):
	table_name = "rg_docs"
	title = TextField()
	data = JSONField(default=dict)
	tags = JSONField(default=[])
	blob = PickleField(nullable=True)
	day = DateField(nullable=True)


class RgToken(Model):
	table_name = "rg_tokens"
	id = UUIDField(primary_key=True, default=uuid.uuid4)
	label = TextField()


class RgTokenUse(Model):
	table_name = "rg_token_uses"
	token = ForeignKeyField(to=RgToken, related_name="uses")


class RgColor(enum.Enum):
	RED = "red"
	BLUE = "blue"


class RgNumbers(Model):
	table_name = "rg_numbers"
	ratio = RealField(choices=[0.5, 1.0], nullable=True)
	count = IntegerField(nullable=True)
	color = EnumField(enum_class=RgColor, choices=[RgColor.RED], nullable=True)
	ip = IPAddressField(choices=[ipaddress.ip_address("10.0.0.1")], nullable=True)
	flag = BooleanField(default=False)


def seed_library() -> RgAuthor:
	create_all([RgAuthor, RgBook])
	author = RgAuthor.create(name="Ada")
	RgBook.create(title="First", author=author)
	RgBook.create(title="Second", author=author)
	return author


class TestMigrationSafety:
	def test_rebuilding_a_parent_keeps_child_rows_and_references(self):
		seed_library()
		Database.execute("ALTER TABLE rg_authors ADD COLUMN legacy TEXT")  # schema drift forces a rebuild
		RgAuthor.migrate(allow_drop=True)
		assert RgBook.count() == 2
		targets = {row["table"] for row in Database.fetchall("PRAGMA foreign_key_list(rg_books)")}
		assert targets == {"rg_authors"}
		assert Database.fetchall("PRAGMA foreign_key_check") == []

	def test_unchanged_schema_is_not_rebuilt(self):
		seed_library()
		before = Database.fetch_value("SELECT sql FROM sqlite_master WHERE name = 'rg_books'")
		RgBook.migrate()
		assert Database.fetch_value("SELECT sql FROM sqlite_master WHERE name = 'rg_books'") == before

	def test_rebuild_preserves_triggers_custom_indexes_and_views(self):
		seed_library()
		index = SearchIndex(RgBook, fields=["title"])
		index.create()
		Database.execute("CREATE INDEX custom_title_author ON rg_books (title, author)")
		Database.execute("CREATE VIEW rg_book_titles AS SELECT title FROM rg_books")
		Database.execute("CREATE INDEX idx_rg_books_stale ON rg_books (author)")
		Database.execute("ALTER TABLE rg_books ADD COLUMN legacy TEXT")

		RgBook.migrate(allow_drop=True)

		names = {row["name"] for row in Database.fetchall("SELECT name FROM sqlite_master WHERE tbl_name = 'rg_books'")}
		assert {"rg_books_fts_ai", "rg_books_fts_ad", "rg_books_fts_au", "custom_title_author", "idx_rg_books_title"} <= names
		assert "idx_rg_books_stale" not in names
		assert len(Database.fetchall("SELECT * FROM rg_book_titles")) == 2
		RgBook.create(title="Third", author=RgAuthor.get(name="Ada"))
		assert index.search_count("Third") == 1

	def test_backfilled_foreign_key_violation_rolls_back(self):
		seed_library()
		Database.execute("CREATE TABLE rg_reviews (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
		Database.execute("INSERT INTO rg_reviews (body) VALUES ('ok')")

		class RgReview(Model):
			table_name = "rg_reviews"
			body = TextField()
			book = ForeignKeyField(to=RgBook, default=999)

		with pytest.raises(MigrationError, match="foreign-key"):
			RgReview.migrate()
		assert [row["name"] for row in Database.fetchall("PRAGMA table_info(rg_reviews)")] == ["id", "body"]

	def test_existing_rows_violating_new_constraints_raise_migration_error(self):
		seed_library()
		Database.execute("INSERT INTO rg_books (title, author) VALUES ('First', 1)")

		class RgUniqueBook(Model):
			table_name = "rg_books"
			title = TextField(unique=True)
			author = ForeignKeyField(to=RgAuthor)

		with pytest.raises(MigrationError, match="UNIQUE"):
			RgUniqueBook.migrate()
		assert RgBook.count() == 3

	def test_rebuild_of_referenced_table_inside_a_transaction_is_refused(self):
		seed_library()
		Database.execute("ALTER TABLE rg_authors ADD COLUMN legacy TEXT")
		with pytest.raises(MigrationError, match="inside a transaction"), Database.transaction():
			RgAuthor.migrate()
		assert RgBook.count() == 2

	def test_rebuild_of_unreferenced_table_inside_a_transaction_is_allowed(self):
		seed_library()
		Database.execute("ALTER TABLE rg_books ADD COLUMN legacy TEXT")
		with Database.transaction():
			RgBook.migrate(allow_drop=True)
		assert "legacy" not in {row["name"] for row in Database.fetchall("PRAGMA table_info(rg_books)")}
		assert RgBook.count() == 2


class TestTransactions:
	def test_foreign_keys_can_be_suspended_for_a_root_transaction(self):
		seed_library()
		with Database.transaction(foreign_keys=False):
			assert Database.pragma("foreign_keys") == 0
			Database.execute("INSERT INTO rg_books (title, author) VALUES ('orphan', 404)")
		with Database.transaction():
			assert Database.pragma("foreign_keys") == 1

	def test_foreign_keys_cannot_be_suspended_in_a_savepoint(self):
		with pytest.raises(DatabaseError, match="root transaction"), Database.transaction(), Database.transaction(foreign_keys=False):
			pass

	def test_failed_commit_is_rolled_back_before_pooling(self):
		seed_library()
		with pytest.raises(IntegrityError), Database.transaction():
			Database.execute("PRAGMA defer_foreign_keys=ON")
			Database.execute("INSERT INTO rg_books (title, author) VALUES ('orphan', 404)")
		with Database.transaction():  # the pooled connection must not still be inside a transaction
			RgBook.create(title="after", author=RgAuthor.get(name="Ada"))
		assert RgBook.filter(title="orphan").count() == 0
		assert RgBook.filter(title="after").count() == 1

	def test_in_transaction_reports_context(self):
		assert Database.in_transaction() is False
		with Database.transaction():
			assert Database.in_transaction() is True

	def test_each_event_loop_gets_its_own_async_write_lock(self):
		async def lock_pair():
			return Database._get_async_lock(), Database._get_async_lock()

		first, again = asyncio.run(lock_pair())
		second, _ = asyncio.run(lock_pair())
		assert first is again
		assert first is not second

	def test_close_all_invalidates_connections_cached_by_other_threads(self):
		seed_library()
		results = []

		def count_books():
			results.append(RgBook.count())

		worker = threading.Thread(target=count_books)
		worker.start()
		worker.join()
		Database.close_all()
		Database.configure("file::memory:?cache=shared")
		create_all([RgAuthor, RgBook])
		worker = threading.Thread(target=count_books)
		worker.start()
		worker.join()
		assert results == [2, 0]

	def test_scope_can_be_reentered(self, tmp_path):
		scope = Database.using(str(tmp_path / "scoped.db"))
		with scope:
			RgAuthor.create_table()
			RgAuthor.create(name="scoped")
		with scope:
			assert RgAuthor.count() == 1


class TestFieldSemantics:
	def test_json_strings_are_values_not_encoded_documents(self):
		RgDoc.create_table()
		doc = RgDoc.create(title="t", data="hello")
		assert doc.data == "hello"
		assert RgDoc.get_by_pk(doc.pk).data == "hello"
		assert RgDoc.create(title="t", data="123").data == "123"

	def test_in_place_json_mutation_is_saved(self):
		RgDoc.create_table()
		doc = RgDoc.create(title="t", data={"a": 1})
		loaded = RgDoc.get_by_pk(doc.pk)
		assert loaded.is_dirty is False
		loaded.data["b"] = 2
		loaded.tags.append("x")
		assert set(loaded.dirty_fields) == {"data", "tags"}
		loaded.save()
		assert loaded.is_dirty is False
		assert RgDoc.get_by_pk(doc.pk).data == {"a": 1, "b": 2}
		assert RgDoc.get_by_pk(doc.pk).tags == ["x"]

	def test_mutable_literal_defaults_are_not_shared(self):
		assert RgDoc(title="a").tags is not RgDoc(title="b").tags

	def test_pickle_field_keeps_assigned_bytes(self):
		RgDoc.create_table()
		doc = RgDoc.create(title="t", blob=b"raw bytes")
		assert RgDoc.get_by_pk(doc.pk).blob == b"raw bytes"

	def test_date_field_truncates_datetimes(self):
		RgDoc.create_table()
		RgDoc.create(title="t", day=datetime.datetime(2024, 5, 6, 12, 30))
		assert RgDoc.values_list("day", flat=True).get() == datetime.date(2024, 5, 6)
		assert RgDoc.filter(day=datetime.datetime(2024, 5, 6, 23, 59)).count() == 1

	def test_date_field_parses_legacy_datetime_text(self):
		RgDoc.create_table()
		Database.execute("INSERT INTO rg_docs (title, data, tags, day) VALUES ('legacy', '{}', '[]', '2024-01-02T03:04:05')")
		assert RgDoc.get(title="legacy").day == datetime.date(2024, 1, 2)

	def test_choices_apply_to_converted_values(self):
		RgNumbers.create_table()
		with pytest.raises(FieldValidationError, match="must be one of"):
			RgNumbers.create(ratio=0.75)
		with pytest.raises(FieldValidationError, match="must be one of"):
			RgNumbers.create(color=RgColor.BLUE)
		with pytest.raises(FieldValidationError, match="must be one of"):
			RgNumbers.create(ip="10.0.0.2")
		saved = RgNumbers.create(ratio=1, color="red", ip="10.0.0.1")
		assert (saved.ratio, saved.color, saved.ip) == (1.0, RgColor.RED, ipaddress.ip_address("10.0.0.1"))

	def test_integer_field_rejects_lossy_conversion(self):
		RgNumbers.create_table()
		with pytest.raises(FieldValidationError, match="losing precision"):
			RgNumbers.create(count=12.7)
		with pytest.raises(FieldValidationError):
			RgNumbers.create(count=float("inf"))
		assert RgNumbers.create(count=12.0).count == 12
		assert RgNumbers.create(count=decimal.Decimal("7")).count == 7

	def test_bulk_create_and_update_coerce_like_attribute_assignment(self):
		RgNumbers.create_table()
		[row] = RgNumbers.bulk_create([{"count": "5", "flag": "yes"}])
		assert (row.count, row.flag) == (5, True)
		RgNumbers.filter(id=row.pk).update(count="9", flag="off")
		row.refresh()
		assert (row.count, row.flag) == (9, False)
		with pytest.raises(FieldValidationError, match="unknown field"):
			RgNumbers.bulk_create([{"count": 1, "cuont": 2}])


class TestNonIntegerPrimaryKeys:
	def test_uuid_primary_key_crud(self):
		RgToken.create_table()
		token = RgToken.create(label="a")
		token.label = "b"
		token.save()
		token.refresh()
		assert RgToken.get_by_pk(str(token.pk)).label == "b"
		token.delete()
		assert RgToken.count() == 0

	def test_foreign_key_follows_the_target_primary_key_type(self):
		create_all([RgToken, RgTokenUse])
		token = RgToken.create(label="a")
		use = RgTokenUse.create(token=token)
		column_type = Database.fetch_value("SELECT type FROM pragma_table_info('rg_token_uses') WHERE name = 'token'")
		assert column_type == "TEXT"
		assert RgTokenUse.get_by_pk(use.pk).token == token.pk
		assert token.uses.count() == 1
		assert RgTokenUse.select_related("token").get().token.label == "a"
		assert RgToken.prefetch_related("uses").get().uses.count() == 1
		assert RgTokenUse.filter(token=token).count() == 1
		assert RgTokenUse.filter(token=str(token.pk)).count() == 1
		with pytest.raises(FieldValidationError):
			RgTokenUse.create(token="not-a-uuid")


class TestQuerySemantics:
	def seed(self) -> None:
		create_all([RgAuthor, RgBook])
		for name in ("Alice", "alice", "École", "a*b", "a?c", "[x]"):
			RgAuthor.create(name=name)

	def names(self, **lookup) -> list[str]:
		return sorted(RgAuthor.filter(**lookup).values_list("name", flat=True).all())

	def test_contains_family_is_case_sensitive(self):
		self.seed()
		assert self.names(name__contains="lic") == ["Alice", "alice"]
		assert self.names(name__contains="Ali") == ["Alice"]
		assert self.names(name__startswith="a") == ["a*b", "a?c", "alice"]
		assert self.names(name__endswith="E") == []

	def test_case_insensitive_lookups_fold_ascii_and_match_exact_unicode(self):
		self.seed()
		assert self.names(name__iexact="ALICE") == ["Alice", "alice"]
		assert self.names(name__icontains="É") == ["École"]
		assert self.names(name__istartswith="ÉC") == ["École"]

	def test_pattern_metacharacters_are_literal(self):
		self.seed()
		assert self.names(name__contains="*") == ["a*b"]
		assert self.names(name__contains="?") == ["a?c"]
		assert self.names(name__startswith="[") == ["[x]"]
		assert self.names(name__icontains="%") == []
		assert self.names(name__icontains="_") == []

	def test_latest_and_earliest_ignore_existing_ordering(self):
		self.seed()
		ordered = RgAuthor.order_by("name")
		assert ordered.latest().name == "[x]"
		assert ordered.earliest().name == "Alice"

	def test_order_by_without_arguments_clears_ordering(self):
		self.seed()
		assert "ORDER BY" not in RgAuthor.order_by("name").order_by().as_sql()[0]

	def test_count_and_exists_drop_irrelevant_ordering(self, caplog):
		Database.configure("file::memory:?cache=shared", log_queries=True)
		self.seed()
		with caplog.at_level("DEBUG", logger="obele"):
			assert RgAuthor.order_by("name").count() == 6
			assert RgAuthor.order_by("name").exists() is True
			assert RgAuthor.order_by("name").limit(2).count() == 2
		sql = [record.getMessage() for record in caplog.records]
		assert "ORDER BY" not in sql[0] and "ORDER BY" not in sql[1]
		assert "ORDER BY" in sql[2]

	def test_explain_returns_the_plan_tree(self):
		seed_library()
		plan = RgBook.filter(title="First").explain()
		assert "rg_books" in plan and "{" not in plan

	def test_failed_update_does_not_mutate_the_queryset(self):
		seed_library()
		books = RgBook.filter(title="First")
		with pytest.raises(ValueError, match="joined relations"):
			books.update(title=F("author__name"))
		assert "JOIN" not in books.as_sql()[0]
		assert books.update(title="Renamed") == 1

	def test_first_and_get_apply_prefetching(self):
		seed_library()
		author = RgAuthor.prefetch_related("books").first()
		assert "_prefetch_books" in vars(author)
		assert RgAuthor.prefetch_related("books").get().books.count() == 2

	def test_refresh_discards_prefetched_rows(self):
		seed_library()
		author = RgAuthor.prefetch_related("books").get()
		RgBook.create(title="Third", author=author)
		author.refresh()
		assert author.books.count() == 3


class TestSignalsAndStores:
	def test_connecting_twice_registers_once(self):
		calls = []
		signal = Signal("dedupe")

		def handler(sender, **kwargs):
			calls.append(sender)

		signal.connect(handler, sender=RgAuthor)
		signal.connect(handler, sender=RgAuthor)
		signal.send(RgAuthor)
		assert calls == [RgAuthor]
		assert signal.disconnect(handler, sender=RgAuthor) is True
		assert signal.has_receivers() is False

	def test_expired_key_cleanup_is_best_effort(self):
		store = KVStore("rg_best_effort", key_type=str)
		store.set("k", "v", ttl=-1)

		with Database._write_lock:  # another writer is active: the read's cleanup does not wait for it
			assert store.get("k", "gone") == "gone"
			assert "k" not in store
		assert Database.fetch_value("SELECT count(*) FROM rg_best_effort") == 1  # the skipped cleanup left the row

	def test_values_json_cannot_represent_fall_back_to_pickle(self):
		store = KVStore("rg_fallback", key_type=str)
		store.set_many({"nan": float("nan"), "tuple": (1, 2), "text": "x", "int": 7})
		assert store["tuple"] == (1, 2)
		assert store["nan"] != store["nan"]
		stats = store.stats()
		assert (stats["total_keys"], stats["active_keys"], stats["expired_keys"]) == (4, 4, 0)

	def test_cli_dedupe_preserves_first_occurrence_order(self):
		assert _dedupe_models([RgBook, RgAuthor, RgBook]) == [RgBook, RgAuthor]


class RgPriority(enum.IntEnum):
	LOW = 1
	HIGH = 2


class RgPriorityField(IntegerField):
	python_type = RgPriority


class RgTask(Model):
	table_name = "rg_tasks"
	priority = RgPriorityField()


class TestReviewFollowUps:
	"""Edge cases found by an independent review of this refactor."""

	def test_select_related_combines_with_only_and_defer(self):
		seed_library()
		assert [book.title for book in RgBook.select_related("author").only("title").order_by("id")] == ["First", "Second"]
		assert len(RgBook.select_related("author").defer("title").all()) == 2

	def test_duplicate_result_columns_keep_the_first_value(self):
		seed_library()
		books = RgBook.raw("SELECT * FROM rg_books JOIN rg_authors ON rg_authors.id = rg_books.author ORDER BY rg_books.id")
		assert [book.pk for book in books] == [1, 2]

	def test_non_canonical_stored_json_is_not_dirty(self):
		RgDoc.create_table()
		Database.execute("INSERT INTO rg_docs (title, data, tags) VALUES ('spaced', '{\"a\": 1, \"b\": [1, 2]}', '[ ]')")
		doc = RgDoc.get(title="spaced")
		assert doc.dirty_fields == {}
		doc.data["c"] = 3
		assert set(doc.dirty_fields) == {"data"}

	def test_fractional_values_in_integer_columns_still_load(self):
		RgNumbers.create_table()
		row = RgNumbers.create(count=5)
		RgNumbers.filter(id=row.pk).update(count=F("count") * 1.5)
		assert RgNumbers.get_by_pk(row.pk).count == 7
		assert RgNumbers.values_list("count", flat=True).get() == 7

	def test_migrate_skips_custom_objects_that_reference_dropped_columns(self, caplog):
		seed_library()
		Database.execute("CREATE TABLE rg_audit (value TEXT)")
		Database.execute("ALTER TABLE rg_books ADD COLUMN legacy TEXT")
		Database.execute("CREATE INDEX rg_books_legacy ON rg_books (legacy)")
		Database.execute("CREATE TRIGGER rg_books_audit AFTER UPDATE ON rg_books BEGIN INSERT INTO rg_audit VALUES (new.legacy); END")
		with caplog.at_level("WARNING", logger="obele"):
			RgBook.migrate(allow_drop=True)
		assert {"rg_books_legacy", "rg_books_audit"} <= {record.args[1] for record in caplog.records}
		assert RgBook.filter(title="First").update(title="Renamed") == 1
		names = {row["name"] for row in Database.fetchall("SELECT name FROM sqlite_master WHERE tbl_name = 'rg_books'")}
		assert not {"rg_books_legacy", "rg_books_audit"} & names

	def test_reverse_accessor_binds_to_the_latest_redefinition(self):
		def define_post():
			class RgLatePost(Model):
				table_name = "rg_late_posts"
				author = ForeignKeyField(to="RgLateAuthor", related_name="late_posts")

			return RgLatePost

		define_post()
		current = define_post()

		class RgLateAuthor(Model):
			table_name = "rg_late_authors"
			name = TextField()

		assert RgLateAuthor._reverse_relations["late_posts"].related_model is current

	def test_integer_subclasses_can_change_the_python_type(self):
		RgTask.create_table()
		task = RgTask.create(priority=2)
		assert task.priority is RgPriority.HIGH
		assert RgTask.get_by_pk(task.pk).priority is RgPriority.HIGH
		assert RgTask.values_list("priority", flat=True).get() is RgPriority.HIGH


class RgLedger(Model):
	table_name = "rg_ledger"
	amount = DecimalField()
	stamp = TimestampField(nullable=True)
	score = IntegerField(min_value=0, max_value=10, default=0)
	note = TextField(nullable=True)


class TestPreviouslyUntestedPaths:
	"""Public behavior the suite never exercised before this review."""

	def test_decimal_field_round_trips_exactly(self):
		RgLedger.create_table()
		row = RgLedger.create(amount="10.10")
		assert RgLedger.get_by_pk(row.pk).amount == decimal.Decimal("10.10")
		assert RgLedger.filter(amount=decimal.Decimal("10.10")).count() == 1
		with pytest.raises(FieldValidationError):
			RgLedger.create(amount="ten")

	def test_timestamp_field_stores_epoch_seconds(self):
		RgLedger.create_table()
		moment = datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)
		row = RgLedger.create(amount=1, stamp=moment)
		assert Database.fetch_value("SELECT stamp FROM rg_ledger") == int(moment.timestamp())
		assert RgLedger.get_by_pk(row.pk).stamp == moment
		assert RgLedger.create(amount=1, stamp=0).stamp == datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)
		with pytest.raises(FieldValidationError):
			RgLedger.create(amount=1, stamp=True)

	def test_non_nullable_fields_reject_none(self):
		with pytest.raises(FieldValidationError, match="does not allow None"):
			RgLedger(amount=None)

	def test_bounds_are_enforced_and_must_be_ordered(self):
		RgLedger.create_table()
		with pytest.raises(FieldValidationError, match="<= 10"):
			RgLedger.create(amount=1, score=11)
		with pytest.raises(ValueError, match="cannot exceed"):
			IntegerField(min_value=5, max_value=1)
		with pytest.raises(ValueError, match="cannot exceed"):
			RealField(min_value=1.5, max_value=0.5)

	def test_to_dict_modes(self):
		RgLedger.create_table()
		row = RgLedger.create(amount="2.50", note="n")
		annotated = RgLedger.annotate(double=F("score") * 2).get()
		assert row.to_dict() == {"amount": decimal.Decimal("2.50"), "stamp": None, "score": 0, "note": "n", "id": row.pk}
		assert row.to_db_dict()["amount"] == "2.50"
		assert annotated.to_dict()["double"] == 0
		assert "double" not in annotated.to_dict(include_annotations=False)
		with pytest.raises(ValueError, match="mode"):
			row.to_dict(mode="json")

	def test_close_releases_only_the_current_threads_connection(self):
		RgLedger.create_table()
		before = Database.status()["open_connections"]
		Database.close()
		assert Database.status()["open_connections"] == before - 1
		assert RgLedger.count() == 0  # reconnects transparently
