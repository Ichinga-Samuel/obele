"""Regression coverage for validation, pagination, and state-management edges."""

import datetime

import pytest
from obele import (
	BooleanField,
	CombinedExpression,
	Database,
	DateTimeField,
	FieldValidationError,
	Func,
	IntegerField,
	JSONField,
	KVStore,
	MigrationError,
	Model,
	Q,
	SearchIndex,
	Signal,
	TextField,
)


class HardenedItem(Model):
	table_name = "hardened_items"
	name = TextField()
	rank = IntegerField()
	payload = JSONField(default=dict)
	active = BooleanField(default=True)
	created_at = DateTimeField(nullable=True)


class OtherItem(Model):
	table_name = "other_hardened_items"
	name = TextField()


class SearchableItem(Model):
	table_name = "searchable_hardened_items"
	title = TextField()


def seed_items(count: int = 10) -> list[HardenedItem]:
	HardenedItem.create_table()
	return HardenedItem.bulk_create([{"name": f"item-{rank}", "rank": rank} for rank in range(count)])


class TestQueryHardening:
	def test_values_deserialize_declared_field_types(self):
		HardenedItem.create_table()
		now = datetime.datetime(2026, 1, 2, 3, 4, tzinfo=datetime.UTC)
		HardenedItem.create(name="typed", rank=1, payload={"nested": [1]}, active=True, created_at=now)

		result = HardenedItem.values("payload", "active", "created_at").get()

		assert result == {"payload": {"nested": [1]}, "active": True, "created_at": now}

	def test_slicing_respects_an_existing_limit(self):
		seed_items()
		items = HardenedItem.order_by("rank").limit(3)[2:].all()
		assert [item.rank for item in items] == [2]

	def test_first_respects_zero_limit(self):
		seed_items(1)
		assert HardenedItem.limit(0).first() is None

	def test_index_cannot_escape_existing_limit(self):
		seed_items(2)
		with pytest.raises(IndexError):
			_ = HardenedItem.limit(1)[1]

	def test_generator_is_supported_by_in_lookup(self):
		seed_items(5)
		results = HardenedItem.filter(rank__in=(rank for rank in (1, 3))).order_by("rank").all()
		assert [item.rank for item in results] == [1, 3]

	def test_bulk_mutation_rejects_ignored_limits(self):
		seed_items(3)
		with pytest.raises(ValueError, match="limit"):
			HardenedItem.order_by("rank").limit(1).update(name="changed")
		with pytest.raises(ValueError, match="limit"):
			HardenedItem.order_by("rank").limit(1).delete()
		assert HardenedItem.count() == 3

	def test_invalid_dynamic_sql_tokens_are_rejected(self):
		with pytest.raises(ValueError, match="function name"):
			Func("COUNT); DROP TABLE users; --")
		with pytest.raises(ValueError, match="operator"):
			CombinedExpression(1, "); DROP TABLE users; --", 2)
		with pytest.raises(ValueError, match="join type"):
			HardenedItem.join("name", join_type="LEFT; DROP TABLE users")
		condition = Q(name="safe")
		condition.connector = "OR 1=1 --"
		with pytest.raises(ValueError, match="connector"):
			HardenedItem.filter(condition)

	def test_iterator_rejects_non_positive_chunk_size(self):
		HardenedItem.create_table()
		with pytest.raises(ValueError, match="chunk_size"):
			list(HardenedItem.iterator(chunk_size=0))


class TestCursorPaginationHardening:
	def test_before_returns_the_immediately_preceding_window(self):
		seed_items(25)
		page = HardenedItem.order_by("rank").cursor_paginate(per_page=5, cursor_field="rank", before=15)
		assert [item.rank for item in page] == [10, 11, 12, 13, 14]
		assert page.has_prev is True
		assert page.has_next is True

	def test_descending_cursor_pages_follow_display_order(self):
		seed_items(12)
		first = HardenedItem.order_by("-rank").cursor_paginate(per_page=4, cursor_field="rank")
		second = HardenedItem.order_by("-rank").cursor_paginate(per_page=4, cursor_field="rank", after=first.end_cursor)
		assert [item.rank for item in first] == [11, 10, 9, 8]
		assert [item.rank for item in second] == [7, 6, 5, 4]

	def test_cursor_arguments_and_order_are_validated(self):
		seed_items(3)
		with pytest.raises(ValueError, match="mutually exclusive"):
			HardenedItem.cursor_paginate(after=1, before=2)
		with pytest.raises(ValueError, match="leading"):
			HardenedItem.order_by("name").cursor_paginate(cursor_field="rank")

	def test_projected_cursor_values_are_supported(self):
		seed_items(4)
		page = HardenedItem.order_by("rank").values("rank", "name").cursor_paginate(per_page=2, cursor_field="rank")
		assert page.start_cursor == 0
		assert page.end_cursor == 1


class TestModelAndFieldHardening:
	def test_model_rejects_unknown_constructor_fields(self):
		with pytest.raises(TypeError, match="Unexpected field"):
			HardenedItem(name="x", rank=1, typo=True)

	def test_model_definition_rejects_ambiguous_schema(self):
		with pytest.raises(TypeError, match="multiple primary keys"):

			class MultiplePrimaryKeys(Model):
				table_name = "multiple_primary_keys"
				one = IntegerField(primary_key=True)
				two = IntegerField(primary_key=True)

		with pytest.raises(TypeError, match="same database column"):

			class DuplicateColumns(Model):
				table_name = "duplicate_columns"
				one = TextField(column_name="shared")
				two = TextField(column_name="shared")

	def test_non_integer_primary_key_requires_a_value(self):
		class NaturalKey(Model):
			table_name = "natural_keys"
			key = TextField(primary_key=True)

		NaturalKey.create_table()
		with pytest.raises(FieldValidationError, match="requires a value"):
			NaturalKey.create()

	def test_boolean_and_numeric_fields_reject_bool_coercion_surprises(self):
		with pytest.raises(FieldValidationError, match="bool"):
			HardenedItem(name="x", rank=True)
		with pytest.raises(FieldValidationError, match="bool"):
			HardenedItem(name="x", rank=1, active="maybe")

	def test_bulk_update_keeps_non_updated_changes_dirty(self):
		HardenedItem.create_table()
		item = HardenedItem.create(name="original", rank=1)
		item.name = "pending"
		item.rank = 2

		assert HardenedItem.bulk_update([item], fields=["rank"]) == 1
		assert item.dirty_fields == {"name": "pending"}
		stored = HardenedItem.get_by_pk(item.pk)
		assert stored.name == "original"
		assert stored.rank == 2

	def test_bulk_update_validates_fields_and_instance_types(self):
		HardenedItem.create_table()
		OtherItem.create_table()
		item = HardenedItem.create(name="x", rank=1)
		other = OtherItem.create(name="other")
		with pytest.raises(ValueError, match="Unknown field"):
			HardenedItem.bulk_update([item], fields=["missing"])
		with pytest.raises(TypeError, match="expected HardenedItem"):
			HardenedItem.bulk_update([other], fields=["name"])

	def test_migration_rename_identifiers_are_validated(self):
		HardenedItem.create_table()
		with pytest.raises(MigrationError, match="old column name"):
			HardenedItem.migrate(rename_fields={"name": "name; DROP TABLE hardened_items"})
		assert HardenedItem._table_exists()


class TestSignalsAndDatabaseHardening:
	def test_weak_bound_receiver_can_be_disconnected(self):
		class Listener:
			def handle(self, sender, **kwargs):
				return None

		signal = Signal("weak")
		listener = Listener()
		signal.connect(listener.handle, sender=HardenedItem, weak=True)
		assert signal.has_receivers()
		assert signal.disconnect(listener.handle, sender=HardenedItem) is True
		assert signal.has_receivers() is False

	def test_sender_specific_receiver_counts_as_a_receiver(self):
		signal = Signal("specific")
		receiver = lambda sender, **kwargs: None
		signal.connect(receiver, sender=HardenedItem)
		assert signal.has_receivers() is True

	def test_configure_rejects_unsafe_pragmas_before_rebinding(self):
		Database.execute("CREATE TABLE still_connected (id INTEGER)")
		with pytest.raises(ValueError, match="unsafe pragma"):
			Database.configure(":memory:", pragmas={"cache_size": "1; DROP TABLE still_connected"})
		assert "still_connected" in Database.tables()


class TestKVHardening:
	def test_large_multi_key_operations_are_chunked(self):
		store = KVStore("large_kv_batches", key_type=str)
		values = {f"key-{index}": index for index in range(1200)}
		store.set_many(values)
		assert store.get_many(*values) == values
		assert store.delete_many(values) == len(values)
		assert len(store) == 0

	def test_custom_serializer_is_validated(self):
		with pytest.raises(TypeError, match="pair of callables"):
			KVStore("bad_custom_serializer", serializer=(lambda value: b"x", None))

	def test_custom_serializer_must_return_bytes(self):
		store = KVStore("bad_custom_payload", key_type=str, serializer=(lambda value: "not-bytes", lambda payload: payload))
		with pytest.raises(TypeError, match="bytes-like"):
			store["key"] = "value"

	def test_json_store_refuses_existing_pickled_values(self):
		auto = KVStore("mixed_serializers", key_type=str, serializer="auto")
		auto.set("unsafe", {1, 2, 3})
		json_only = KVStore("mixed_serializers", key_type=str, serializer="json")
		with pytest.raises(ValueError, match="JSON-only"):
			_ = json_only["unsafe"]

	def test_invalid_ttl_limit_and_pop_arity_are_rejected(self):
		store = KVStore("validated_kv", key_type=str)
		with pytest.raises(ValueError, match="finite"):
			store.set("key", "value", ttl=float("nan"))
		with pytest.raises(ValueError, match="limit"):
			store.prefix("", limit=-1)
		with pytest.raises(TypeError, match="at most"):
			store.pop("missing", None, None)


class TestSearchHardening:
	def test_search_fields_must_be_text(self):
		with pytest.raises(TypeError, match="TextField"):
			SearchIndex(HardenedItem, fields=["rank"])

	def test_search_limits_are_validated(self):
		SearchableItem.create_table()
		index = SearchIndex(SearchableItem, fields=["title"])
		index.create()
		with pytest.raises(ValueError, match="limit"):
			index.search("anything", limit=-1)
