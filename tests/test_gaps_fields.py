"""Tests that kill the surviving test-gap mutations recorded on the review pages `fields.md` and `foundations.md`.

Each test docstring names the handbook page and the source line of the mutation record it closes
(for `foundations.md`, also the module, since that page covers several).
"""

import ast
import datetime
import decimal
import enum
import importlib.metadata
import ipaddress
import pathlib
import sqlite3
import sys
import tomllib
import uuid
import warnings

import obele
import pytest
from obele import (
	KV,
	BlobField,
	BooleanField,
	Database,
	DatabaseError,
	DateField,
	DateTimeField,
	DecimalField,
	EnumField,
	FieldValidationError,
	ForeignKeyField,
	IntegerField,
	IntegrityError,
	IPAddressField,
	JSONField,
	KVStore,
	Model,
	MultipleResultsError,
	ORMError,
	PickleField,
	RealField,
	RecordNotFoundError,
	SearchIndex,
	SlugField,
	TextField,
	TimeField,
	TimestampField,
	UUIDField,
	_identity,
	create_all,
)
from obele.orm.cli import main as cli_main
from obele.orm.sql import validate_identifier

# --------------------------------------------------------------------------- enums and models


class GfLevel(enum.IntEnum):
	LOW = 1
	HIGH = 2


class GfColor(enum.Enum):
	RED = "red"
	GREEN = "green"


class GfPriority(enum.Enum):
	LOW = "low"
	HIGH = "high"


class GfCode(enum.Enum):
	ONE = "1"
	TWO = "2"


class GfMaybe(enum.Enum):
	UNSET = None
	SET = "set"


class GfName(str):
	"""A `str` subclass, to check that assignment keeps subclass instances."""


class GfLiteral(Model):
	table_name = "gf_literals"
	count = IntegerField(default=7)
	blob = BlobField(default=b"\x00\xff")
	maybe = EnumField(enum_class=GfMaybe, default=GfMaybe.UNSET, nullable=True)


class GfQuoted(Model):
	table_name = "gf_quoted"
	title = TextField(default="it's")
	note = TextField(default="x'); DROP TABLE gf_quoted; --")


class GfColumnRules(Model):
	table_name = "gf_column_rules"
	name = TextField()
	label = TextField(nullable=True)
	code = TextField(db_default="'fixed'")
	qty = IntegerField(default=0, check="qty >= 0")


class GfTagged(Model):
	table_name = "gf_tagged"
	meta = JSONField(default={"tags": []})


class GfNoChoice(Model):
	table_name = "gf_no_choice"
	kind = TextField(choices=[])


class GfMeasure(Model):
	table_name = "gf_measures"
	count = IntegerField(default=0)
	score = IntegerField(nullable=True, min_value=0, max_value=10)
	ratio = RealField(nullable=True)


class GfShort(Model):
	table_name = "gf_shorts"
	code = TextField(max_length=3)


class GfPrice(Model):
	table_name = "gf_prices"
	amount = DecimalField(nullable=True)


class GfTokenRow(Model):
	table_name = "gf_token_rows"
	token = UUIDField(nullable=True)


class GfSwitch(Model):
	table_name = "gf_switches"
	on = BooleanField(default=False)


class GfTemporal(Model):
	table_name = "gf_temporals"
	seen = DateTimeField(nullable=True)
	day = DateField(nullable=True)
	at = TimeField(nullable=True)
	stamp = TimestampField(nullable=True)


class GfDoc(Model):
	table_name = "gf_docs"
	data = JSONField(default=dict)
	extra = JSONField(nullable=True)


def require_mapping(value):
	"""Validator for `GfChecked.payload`: only dicts are accepted."""
	if not isinstance(value, dict):
		raise FieldValidationError("payload must be a mapping")


class GfChecked(Model):
	table_name = "gf_checked"
	payload = JSONField(validators=[require_mapping])


class GfLooseDoc(Model):
	"""Its table is created by hand with an untyped `data` column (no affinity)."""

	table_name = "gf_loose_docs"
	data = JSONField(nullable=True)


class GfPickled(Model):
	table_name = "gf_pickled"
	data = PickleField(nullable=True)


class GfAuthor(Model):
	table_name = "gf_authors"
	name = TextField()


class GfEditor(Model):
	table_name = "gf_editors"
	name = TextField()


class GfBook(Model):
	table_name = "gf_books"
	title = TextField()
	author = ForeignKeyField(to=GfAuthor, related_name="books")


class GfLoan(Model):
	table_name = "gf_loans"
	note = TextField()
	author = ForeignKeyField(to=GfAuthor, on_delete="SET NULL", nullable=True, related_name="loans")


class GfArticle(Model):
	table_name = "gf_articles"
	title = TextField()
	writer = ForeignKeyField(to=GfAuthor, related_name="articles")
	editor = ForeignKeyField(to=GfEditor, related_name="edited_articles")


class GfTicket(Model):
	table_name = "gf_tickets"
	priority = EnumField(enum_class=GfPriority, default=GfPriority.LOW)
	level = EnumField(enum_class=GfLevel, nullable=True)
	code = EnumField(enum_class=GfCode, nullable=True)
	color = EnumField(enum_class=GfColor, nullable=True)


class GfHost(Model):
	table_name = "gf_hosts"
	ip = IPAddressField(nullable=True)


class GfNote(Model):
	table_name = "gf_notes"
	body = TextField()


def column_info(table: str, attribute: str) -> dict:
	"""Map each column of `table` to one `pragma_table_info` attribute (`dflt_value`, `notnull`, ...)."""
	return {row[0]: row[1] for row in Database.fetchall(f'SELECT name, "{attribute}" FROM pragma_table_info(?)', [table])}


@pytest.fixture
def library():
	"""Create the foreign-key tables and two authors."""
	create_all([GfAuthor, GfEditor, GfBook, GfLoan, GfArticle])
	return GfAuthor.create(name="Ann"), GfAuthor.create(name="Ben")


# --------------------------------------------------------------------------- identifiers


class TestIdentifierValidation:
	def test_non_string_identifiers_raise_value_error(self):
		"""foundations.md sql.py L12: a non-string name raises the documented `ValueError`, not `TypeError`."""
		for name in (None, 5, b"users"):
			with pytest.raises(ValueError, match="must be a valid SQLite identifier"):
				validate_identifier(name)
		with pytest.raises(ValueError, match="table name must be a valid SQLite identifier"):

			class GfNumericTable(Model):
				table_name = 5

	def test_invalid_column_names_are_rejected_at_class_creation(self):
		"""fields.md L145: `Field.__set_name__` validates an explicit `column_name` before any SQL is built."""
		with pytest.raises(ValueError, match="column name must be a valid SQLite identifier"):

			class GfBadColumn(Model):
				table_name = "gf_bad_columns"
				name = TextField(column_name="a; DROP TABLE gf_authors")


# --------------------------------------------------------------------------- Field base behaviour


class TestFieldBase:
	def test_empty_choices_reject_every_value(self):
		"""fields.md L132: `choices=[]` is a constraint that no value satisfies, not "no constraint"."""
		GfNoChoice.create_table()
		with pytest.raises(FieldValidationError, match=r"must be one of \(\), got 'a'"):
			GfNoChoice.create(kind="a")
		assert GfNoChoice.count() == 0

	def test_nested_mutable_defaults_are_not_shared(self):
		"""fields.md L173: a literal default is deep-copied, so nested containers are not shared between instances."""
		first, second = GfTagged(), GfTagged()
		first.meta["tags"].append("x")
		assert second.meta == {"tags": []}
		assert GfTagged().meta == {"tags": []}
		assert GfTagged.meta.default == {"tags": []}

	def test_assignment_keeps_subclass_instances(self):
		"""fields.md L187: an instance of a subclass of the field's type is stored as given, not rebuilt as the base type."""
		name = GfName("Ann")
		assert GfAuthor(name=name).name is name
		assert GfMeasure(count=GfLevel.HIGH).count is GfLevel.HIGH

	def test_validate_rejects_unconverted_values(self):
		"""fields.md L214: `validate` checks the Python type of a value that never went through `to_python`."""
		with pytest.raises(FieldValidationError, match="Expected str for field 'name', got int"):
			GfAuthor.name.validate(5)
		GfAuthor.name.validate("five")


# --------------------------------------------------------------------------- numeric and text fields


class TestIntegerField:
	def test_nullable_bounded_integer_accepts_none(self):
		"""fields.md L322: bounds are not compared with `None` in a nullable field."""
		GfMeasure.create_table()
		pk = GfMeasure.create().pk
		assert GfMeasure.get_by_pk(pk).score is None

	def test_upper_bound_is_inclusive(self):
		"""fields.md L277: a value equal to `max_value` is accepted."""
		GfMeasure.create_table()
		GfMeasure.create(score=10)
		with pytest.raises(FieldValidationError, match="must be <= 10, got 11"):
			GfMeasure.create(score=11)
		assert [row.score for row in GfMeasure.all()] == [10]

	def test_equal_bounds_are_allowed(self):
		"""fields.md L268: `min_value == max_value` is a valid one-value range; only `min_value > max_value` is refused."""
		field = IntegerField(min_value=5, max_value=5)
		field.__set_name__(None, "n")
		field.validate(5)
		for value in (4, 6):
			with pytest.raises(FieldValidationError):
				field.validate(value)
		with pytest.raises(ValueError, match="cannot exceed"):
			IntegerField(min_value=6, max_value=5)

	def test_infinity_stored_in_an_integer_column_is_a_field_error(self):
		"""fields.md L313: reading a stored infinity raises `FieldValidationError`, not a bare `OverflowError`."""
		GfMeasure.create_table()
		pk = GfMeasure.create(count=1).pk
		Database.execute("UPDATE gf_measures SET count = 9e999 WHERE id = ?", [pk])
		assert Database.fetch_value("SELECT typeof(count) FROM gf_measures") == "real"
		with pytest.raises(FieldValidationError, match="Cannot convert inf to int for field 'count'"):
			GfMeasure.get_by_pk(pk)

	def test_validate_rejects_booleans(self):
		"""fields.md L319: `IntegerField.validate(True)` raises although `bool` is an `int` subclass."""
		with pytest.raises(FieldValidationError, match="Expected int for field 'count', got bool"):
			GfMeasure.count.validate(True)


class TestTextField:
	def test_values_longer_than_max_length_are_rejected(self):
		"""fields.md L343 (`and False`): `max_length` is enforced."""
		GfShort.create_table()
		with pytest.raises(FieldValidationError, match=r"exceeds max_length \(4 > 3\)"):
			GfShort.create(code="abcd")
		assert GfShort.count() == 0

	def test_a_value_of_exactly_max_length_is_accepted(self):
		"""fields.md L343 (`>=`): the limit is inclusive."""
		GfShort.create_table()
		GfShort.create(code="abc")
		assert [row.code for row in GfShort.all()] == ["abc"]


class TestRealField:
	def test_booleans_are_rejected_on_assignment(self):
		"""fields.md L363: assigning `True` to a `RealField` raises instead of storing `1.0`."""
		with pytest.raises(FieldValidationError, match="Expected float for field 'ratio', got bool"):
			GfMeasure(ratio=True)
		assert type(GfMeasure(ratio=1).ratio) is float

	def test_validate_checks_the_type(self):
		"""fields.md L380: `RealField.validate` rejects non-numbers and booleans and accepts an `int`."""
		for value, kind in (("x", "str"), (True, "bool")):
			with pytest.raises(FieldValidationError, match=f"Expected float for field 'ratio', got {kind}"):
				GfMeasure.ratio.validate(value)
		GfMeasure.ratio.validate(2)


# --------------------------------------------------------------------------- text-stored value types


class TestDecimalAndUUIDFields:
	def test_float_input_is_converted_through_its_repr(self):
		"""fields.md L437: `1.1` becomes `Decimal("1.1")`, not the float's binary expansion."""
		GfPrice.create_table()
		pk = GfPrice.create(amount=1.1).pk
		assert Database.fetch_value("SELECT amount FROM gf_prices") == "1.1"
		assert GfPrice.get_by_pk(pk).amount == decimal.Decimal("1.1")

	def test_nullable_decimal_stores_none(self):
		"""fields.md L443: `None` in a nullable `DecimalField` is stored as SQL NULL."""
		GfPrice.create_table()
		GfPrice.create(amount=decimal.Decimal("2.50"))
		pk = GfPrice.create(amount=None).pk
		assert GfPrice.get_by_pk(pk).amount is None
		assert [row.pk for row in GfPrice.filter(amount=None).all()] == [pk]

	def test_nullable_uuid_stores_none(self):
		"""fields.md L465: `None` in a nullable `UUIDField` is stored as SQL NULL."""
		GfTokenRow.create_table()
		token = uuid.uuid4()
		GfTokenRow.create(token=token)
		pk = GfTokenRow.create().pk
		assert GfTokenRow.get_by_pk(pk).token is None
		assert [row.token for row in GfTokenRow.filter(token__is_null=False).all()] == [token]


class TestBooleanField:
	def test_padded_boolean_words_are_accepted(self):
		"""fields.md L481: surrounding whitespace is ignored in boolean words."""
		assert GfSwitch(on=" yes ").on is True
		assert GfSwitch(on="\tOff\n").on is False

	def test_integers_other_than_zero_and_one_are_rejected(self):
		"""fields.md L486: only the integers 0 and 1 are boolean flags."""
		for value in (2, -1):
			with pytest.raises(FieldValidationError, match=f"Cannot convert {value} to bool"):
				GfSwitch(on=value)
		assert GfSwitch(on=1).on is True


# --------------------------------------------------------------------------- date and time fields


class TestISOFields:
	def test_non_temporal_values_are_rejected_on_assignment(self):
		"""fields.md L519: a value that is neither the field's type nor a string raises at assignment."""
		with pytest.raises(FieldValidationError, match="Cannot convert 20240506 to datetime for field 'seen'"):
			GfTemporal(seen=20240506)
		with pytest.raises(FieldValidationError, match="Cannot convert 1234 to time for field 'at'"):
			GfTemporal(at=1234)

	def test_filters_bind_other_values_as_iso_text(self):
		"""fields.md L527: filter values that are not the field's type are bound as text (partial bounds, plain dates)."""
		GfTemporal.create_table()
		GfTemporal.create(day=datetime.date(2024, 4, 30))
		GfTemporal.create(day=datetime.date(2024, 5, 2))
		GfTemporal.create(seen=datetime.datetime(2024, 5, 5, 23, 0))
		GfTemporal.create(seen=datetime.datetime(2024, 5, 6, 10, 0))
		assert [row.day for row in GfTemporal.filter(day__gte="2024-05").all()] == [datetime.date(2024, 5, 2)]
		# A plain date on a DateTimeField must not reach sqlite3's deprecated default date adapter.
		with warnings.catch_warnings():
			warnings.simplefilter("error", DeprecationWarning)
			rows = GfTemporal.filter(seen__gte=datetime.date(2024, 5, 6)).all()
		assert [row.seen for row in rows] == [datetime.datetime(2024, 5, 6, 10, 0)]

	def test_date_field_rejects_non_string_values(self):
		"""fields.md L559: a non-string, non-date value raises `FieldValidationError`, not a bare `TypeError`."""
		with pytest.raises(FieldValidationError, match="Cannot convert 20240506 to date for field 'day'"):
			GfTemporal(day=20240506)

	def test_date_field_rejects_unparseable_strings(self):
		"""fields.md L563: an unparseable date string raises `FieldValidationError`, not a bare `ValueError`."""
		with pytest.raises(FieldValidationError, match="Cannot convert 'garbage' to date for field 'day'"):
			GfTemporal(day="garbage")
		assert GfTemporal(day="2024-05-06T10:30:00").day == datetime.date(2024, 5, 6)


class TestTimestampField:
	def test_epoch_numbers_filter_directly(self):
		"""fields.md L608: an epoch number in a filter binds as integer seconds."""
		GfTemporal.create_table()
		GfTemporal.create(stamp=100)
		GfTemporal.create(stamp=200)
		rows = GfTemporal.filter(stamp__gte=150).all()
		assert [row.stamp for row in rows] == [datetime.datetime.fromtimestamp(200, tz=datetime.UTC)]
		assert GfTemporal.filter(stamp__lt=150.9).count() == 1

	def test_validate_checks_the_type(self):
		"""fields.md L618: `TimestampField.validate` rejects strings and booleans."""
		for value, kind in (("2024-01-01", "str"), (True, "bool")):
			with pytest.raises(FieldValidationError, match=f"Expected datetime or numeric for field 'stamp', got {kind}"):
				GfTemporal.stamp.validate(value)
		GfTemporal.stamp.validate(0)


# --------------------------------------------------------------------------- JSON and pickle fields


class TestJSONField:
	def test_none_in_a_non_nullable_json_field_is_a_field_error(self):
		"""fields.md L641: `None` for a non-nullable JSON field fails validation instead of reaching SQLite."""
		GfDoc.create_table()
		with pytest.raises(FieldValidationError, match="Field 'data' does not allow None"):
			GfDoc.bulk_create([{"data": None}])
		GfDoc.create(data={"a": 1})
		with pytest.raises(FieldValidationError, match="Field 'data' does not allow None"):
			GfDoc.filter(id__gte=1).update(data=None)
		assert [row.data for row in GfDoc.all()] == [{"a": 1}]

	def test_validators_run_on_json_values(self):
		"""fields.md L643: `validators` (and `choices`) apply to JSON fields."""
		GfChecked.create_table()
		with pytest.raises(FieldValidationError, match="payload must be a mapping"):
			GfChecked.create(payload=[1])
		GfChecked.create(payload={"k": 1})
		assert [row.payload for row in GfChecked.all()] == [{"k": 1}]

	def test_non_text_values_in_a_json_column_load_unchanged(self):
		"""fields.md L661: a stored non-text value (possible in an untyped column) is returned as is."""
		Database.execute("CREATE TABLE gf_loose_docs (id INTEGER PRIMARY KEY, data)")
		Database.execute("INSERT INTO gf_loose_docs (id, data) VALUES (1, 5), (2, '{\"a\":1}')")
		assert GfLooseDoc.get_by_pk(1).data == 5
		assert GfLooseDoc.get_by_pk(2).data == {"a": 1}

	def test_none_is_stored_as_sql_null(self):
		"""fields.md L670: `None` is stored as SQL NULL, not as the JSON text `null`."""
		GfDoc.create_table()
		GfDoc.create(extra=None)
		GfDoc.create(extra={"a": 1})
		assert [row[0] for row in Database.fetchall("SELECT extra IS NULL FROM gf_docs ORDER BY id")] == [1, 0]
		assert GfDoc.filter(extra=None).count() == 1

	def test_json_is_stored_compactly(self):
		"""fields.md L673: the stored text has no spaces after separators and keeps non-ASCII characters."""
		GfDoc.create_table()
		GfDoc.create(data={"a": 1, "b": [1, 2], "c": "é"})
		assert Database.fetch_value("SELECT data FROM gf_docs") == '{"a":1,"b":[1,2],"c":"é"}'


class TestPickleField:
	def test_non_blob_values_load_unchanged(self):
		"""fields.md L697: a stored non-blob value is returned as is instead of being unpickled."""
		GfPickled.create_table()
		pk = GfPickled.create(data={"x": 1}).pk
		assert GfPickled.get_by_pk(pk).data == {"x": 1}
		Database.execute("UPDATE gf_pickled SET data = 5 WHERE id = ?", [pk])
		assert GfPickled.get_by_pk(pk).data == 5

	def test_corrupt_bytes_are_a_field_error(self):
		"""fields.md L701: bytes that do not unpickle raise `FieldValidationError`."""
		GfPickled.create_table()
		pk = GfPickled.create(data=[1]).pk
		Database.execute("UPDATE gf_pickled SET data = X'00' WHERE id = ?", [pk])
		with pytest.raises(FieldValidationError, match="Cannot unpickle value for field 'data'"):
			GfPickled.get_by_pk(pk)

	def test_unpicklable_values_are_a_field_error(self):
		"""fields.md L710: saving a value `pickle` refuses raises `FieldValidationError` and writes nothing."""
		GfPickled.create_table()
		with pytest.raises(FieldValidationError, match="Cannot pickle value for field 'data'"):
			GfPickled.create(data=lambda: 1)
		assert GfPickled.count() == 0


# --------------------------------------------------------------------------- foreign keys


class TestForeignKeyField:
	def test_every_sqlite_action_is_accepted(self):
		"""fields.md L40: all five SQLite `ON DELETE` actions are valid."""
		for action in ("CASCADE", "SET NULL", "SET DEFAULT", "RESTRICT", "NO ACTION"):
			assert ForeignKeyField(to=GfAuthor, on_delete=action, nullable=True).on_delete == action

	def test_actions_are_case_insensitive(self):
		"""fields.md L747: `on_delete` is normalised to upper case."""
		assert ForeignKeyField(to=GfAuthor, on_delete="set null", nullable=True).on_delete == "SET NULL"
		assert ForeignKeyField(to=GfAuthor, on_delete="Cascade").on_delete == "CASCADE"

	def test_on_delete_actions_run_in_the_database(self, library):
		"""fields.md L848: `ON DELETE CASCADE` (the default) and `SET NULL` reach the table DDL and act on delete."""
		ann, ben = library
		GfBook.create(title="a1", author=ann)
		GfBook.create(title="b1", author=ben)
		loan = GfLoan.create(note="n", author=ann)
		ann.delete()
		assert [row.title for row in GfBook.all()] == ["b1"]
		assert GfLoan.get_by_pk(loan.pk).author is None

	def test_two_foreign_keys_keep_separate_caches(self, library):
		"""fields.md L757: each foreign key caches its related instance under its own key."""
		ann, _ = library
		eve = GfEditor.create(name="Eve")
		article = GfArticle(title="t", writer=ann, editor=eve)
		assert article.writer is ann
		assert article.editor is eve
		article.save()
		assert (article.writer, article.editor) == (ann, eve)

	def test_class_access_returns_the_field(self):
		"""fields.md L761: reading the descriptor on the class returns the `ForeignKeyField` itself."""
		assert isinstance(GfBook.author, ForeignKeyField)
		assert GfBook.author.related_model is GfAuthor

	def test_nullable_foreign_key_accepts_none(self, library):
		"""fields.md L770 and L831: `None` can be assigned to, validated for, and saved in a nullable foreign key."""
		ann, _ = library
		loan = GfLoan.create(note="n", author=ann)
		loan.author = None
		assert loan.author is None
		loan.save()
		assert GfLoan.get_by_pk(loan.pk).author is None
		assert GfLoan.get_by_pk(GfLoan.create(note="m").pk).author is None

	def test_reassigning_a_raw_key_drops_the_cached_instance(self, library):
		"""fields.md L778: assigning a raw key after an instance replaces the cached instance."""
		ann, ben = library
		book = GfBook(title="t", author=ann)
		assert book.author is ann
		book.author = ben.pk
		assert book.author == ben.pk
		book.save()
		assert GfBook.get_by_pk(book.pk).author == ben.pk

	def test_unsaved_instances_cannot_be_assigned(self, library):
		"""fields.md L784: assigning an instance without a primary key raises."""
		with pytest.raises(FieldValidationError, match="Cannot assign unsaved GfAuthor to 'author'"):
			GfBook(title="t", author=GfAuthor(name="new"))

	def test_a_target_without_a_primary_key_is_reported(self):
		"""fields.md L804: a foreign key to a class without a primary key raises `FieldValidationError`."""
		field = ForeignKeyField(to=Model)
		field.__set_name__(None, "x")
		with pytest.raises(FieldValidationError, match="'x' references a model without a primary key"):
			field.to_python(1)

	def test_rows_load_while_the_target_is_unregistered(self):
		"""fields.md L812: rows with a NULL key load before the string target is registered; a non-NULL key raises."""

		class GfOrphan(Model):
			table_name = "gf_orphans"
			ref = ForeignKeyField(to="GfLateTarget", nullable=True)

		try:
			Database.execute("CREATE TABLE gf_orphans (id INTEGER PRIMARY KEY, ref INTEGER)")
			Database.execute("INSERT INTO gf_orphans (id, ref) VALUES (1, NULL), (2, 5)")
			assert GfOrphan.get_by_pk(1).ref is None
			with pytest.raises(FieldValidationError, match="Model 'GfLateTarget' not found in registry"):
				GfOrphan.get_by_pk(2)
		finally:
			# Register the target, so registry-wide helpers (`registered_models()`, `create_all()`) keep resolving.
			class GfLateTarget(Model):
				table_name = "gf_late_targets"

	def test_instances_are_accepted_by_bulk_create_and_update(self, library):
		"""fields.md L817: `clean` reduces a related instance to its key in `bulk_create` and `QuerySet.update`."""
		ann, ben = library
		(book,) = GfBook.bulk_create([{"title": "t", "author": ann}])
		assert GfBook.get_by_pk(book.pk).author == ann.pk
		assert GfBook.filter(title="t").update(author=ben) == 1
		assert GfBook.get_by_pk(book.pk).author == ben.pk

	def test_validate_accepts_saved_instances(self, library):
		"""fields.md L833: `validate` accepts a saved related instance and rejects an unsaved one."""
		ann, _ = library
		GfBook.author.validate(ann)
		with pytest.raises(FieldValidationError, match="Cannot assign unsaved GfAuthor"):
			GfBook.author.validate(GfAuthor(name="new"))

	def test_validate_rejects_values_of_the_wrong_type(self):
		"""fields.md L837: `validate` requires the target key's type and rejects booleans."""
		for value, kind in (("x", "str"), (True, "bool"), (1.5, "float")):
			with pytest.raises(FieldValidationError, match=f"Expected int for field 'author', got {kind}"):
				GfBook.author.validate(value)
		GfBook.author.validate(3)


# --------------------------------------------------------------------------- enum, slug and IP address fields


class TestEnumField:
	def test_the_member_value_is_stored(self):
		"""fields.md L892: the column holds the member's value, not its name."""
		GfTicket.create_table()
		GfTicket.create(priority=GfPriority.HIGH, color=GfColor.RED)
		assert tuple(Database.fetchone("SELECT priority, color FROM gf_tickets")) == ("high", "red")

	def test_non_string_input_matches_a_string_value(self):
		"""fields.md L876: the `str()` of the input is tried as a member value."""
		assert GfTicket(code=2).code is GfCode.TWO

	def test_member_names_are_accepted(self):
		"""fields.md L882: a member name selects the member."""
		assert GfTicket(color="RED").color is GfColor.RED
		assert GfTicket(color="green").color is GfColor.GREEN

	def test_integer_valued_members_round_trip(self):
		"""fields.md L885: an int-valued member stored as TEXT (`'2'`) reads back as the member."""
		GfTicket.create_table()
		pk = GfTicket.create(level=GfLevel.HIGH).pk
		assert Database.fetch_value("SELECT level FROM gf_tickets") == "2"
		assert GfTicket.get_by_pk(pk).level is GfLevel.HIGH


class TestSlugField:
	def test_hyphens_only_join_alphanumeric_runs(self):
		"""fields.md L895 (Findings row "Module L40, L895"): leading, trailing and doubled hyphens are rejected."""
		field = SlugField()
		field.__set_name__(None, "slug")
		field.validate("a-b-c1")
		for value in ("-a", "a-", "a--b", "a-b\n", "A-b"):
			with pytest.raises(FieldValidationError, match="must be a valid slug"):
				field.validate(value)


class TestIPAddressField:
	def test_invalid_addresses_are_field_errors(self):
		"""fields.md L963: an invalid address raises `FieldValidationError`, not a bare `ValueError`."""
		with pytest.raises(FieldValidationError, match="Cannot convert '999.1.1.1' to IP address for field 'ip'"):
			GfHost(ip="999.1.1.1")
		assert GfHost(ip="10.0.0.1").ip == ipaddress.IPv4Address("10.0.0.1")


# --------------------------------------------------------------------------- DDL: defaults and column options


class TestColumnDefaults:
	def test_text_default_with_a_quote_is_escaped(self):
		"""fields.md L57 and foundations.md sql.py L21: a text default containing quotes renders as one escaped literal."""
		GfQuoted.create_table()
		assert column_info("gf_quoted", "dflt_value")["title"] == "'it''s'"
		Database.execute("INSERT INTO gf_quoted DEFAULT VALUES")
		assert tuple(Database.fetchone("SELECT title, note FROM gf_quoted")) == ("it's", "x'); DROP TABLE gf_quoted; --")

	def test_integer_default_is_a_bare_number(self):
		"""fields.md L49: an `int` default renders as `DEFAULT 7`, not as the text literal `'7'`."""
		GfLiteral.create_table()
		assert column_info("gf_literals", "dflt_value")["count"] == "7"
		Database.execute("INSERT INTO gf_literals DEFAULT VALUES")
		assert tuple(Database.fetchone("SELECT count, typeof(count) FROM gf_literals")) == (7, "integer")

	def test_bytes_default_is_a_blob_literal(self):
		"""fields.md L55: a `bytes` default renders as `X'<hex>'` and stores those bytes."""
		GfLiteral.create_table()
		assert column_info("gf_literals", "dflt_value")["blob"] == "X'00ff'"
		Database.execute("INSERT INTO gf_literals DEFAULT VALUES")
		assert tuple(Database.fetchone("SELECT blob, typeof(blob) FROM gf_literals")) == (b"\x00\xff", "blob")

	def test_a_default_stored_as_none_renders_null(self):
		"""fields.md L45: a default whose storage form is `None` (an enum member valued `None`) renders as `NULL`."""
		GfLiteral.create_table()
		assert column_info("gf_literals", "dflt_value")["maybe"] == "NULL"
		Database.execute("INSERT INTO gf_literals DEFAULT VALUES")
		assert Database.fetch_value("SELECT maybe FROM gf_literals") is None


class TestColumnOptions:
	def test_not_null_is_enforced_by_the_database(self):
		"""fields.md L235: non-nullable columns are `NOT NULL` in SQLite, so `validate=False` writes cannot store NULL."""
		GfColumnRules.create_table()
		assert column_info("gf_column_rules", "notnull") == {"id": 0, "name": 1, "label": 0, "code": 1, "qty": 1}
		with pytest.raises(IntegrityError, match="NOT NULL constraint failed: gf_column_rules.name"):
			GfColumnRules.bulk_create([{"name": None, "code": "c"}], validate=False)
		assert GfColumnRules.count() == 0

	def test_db_default_is_the_column_default(self):
		"""fields.md L239: `db_default` becomes the column `DEFAULT`, used when an insert omits the column."""
		GfColumnRules.create_table()
		(row,) = GfColumnRules.bulk_create([{"name": "a"}])
		assert row.code == "fixed"
		assert Database.fetch_value("SELECT code FROM gf_column_rules") == "fixed"

	def test_column_check_is_enforced(self):
		"""fields.md L243: the column-level `check=` option becomes a `CHECK` constraint."""
		GfColumnRules.create_table()
		GfColumnRules.create(name="ok", code="c", qty=0)
		with pytest.raises(IntegrityError, match="CHECK constraint failed"):
			GfColumnRules.create(name="bad", code="c", qty=-1)
		assert [row.name for row in GfColumnRules.all()] == ["ok"]


# --------------------------------------------------------------------------- foundations: SQL literals, exceptions, facade, identity


class TestQuoteSqlString:
	def test_fts_tokenizer_options_with_quotes(self):
		"""foundations.md sql.py L21: a tokenizer spec containing quotes creates a working FTS5 table."""
		GfNote.create_table()
		index = SearchIndex(GfNote, ["body"], tokenizer="unicode61 tokenchars '-_'")
		index.create()
		GfNote.create(body="well-known fact")
		GfNote.create(body="well known fact")
		assert [row.body for row in index.search("well")] == ["well known fact"]
		assert index.search_count("known") == 1


class TestExceptionHierarchy:
	def test_field_validation_errors_are_orm_errors(self):
		"""foundations.md exceptions.py L8: `FieldValidationError` is caught by `except ORMError`."""
		with pytest.raises(ORMError) as info:
			GfMeasure(count="x")
		assert type(info.value) is FieldValidationError

	def test_record_not_found_is_an_orm_error(self):
		"""foundations.md exceptions.py L15: `RecordNotFoundError` is an `ORMError`, not a `LookupError`."""
		GfAuthor.create_table()
		with pytest.raises(ORMError) as info:
			GfAuthor.get_by_pk(999)
		assert type(info.value) is RecordNotFoundError
		assert not isinstance(info.value, LookupError)

	def test_multiple_results_is_an_orm_error(self):
		"""foundations.md exceptions.py L19: `MultipleResultsError` is caught by `except ORMError`."""
		GfAuthor.create_table()
		GfAuthor.create(name="dup")
		GfAuthor.create(name="dup")
		with pytest.raises(ORMError) as info:
			GfAuthor.get(name="dup")
		assert type(info.value) is MultipleResultsError

	def test_translated_sqlite_errors_are_orm_errors(self):
		"""foundations.md exceptions.py L23: a translated `sqlite3` error is a `DatabaseError` and an `ORMError`."""
		with pytest.raises(ORMError) as info:
			Database.execute("SELECT * FROM gf_no_such_table")
		assert type(info.value) is DatabaseError
		assert type(info.value.__cause__) is sqlite3.OperationalError


class TestPackageFacade:
	def test_version_is_the_installed_distribution_version(self):
		"""foundations.md obele/__init__.py L23 and _identity.py L9: `obele.__version__` matches the installed metadata."""
		assert obele.__version__ == importlib.metadata.version("obele")

	def test_title_is_the_package_name(self):
		"""foundations.md obele/__init__.py L27: `obele.__title__` is the distribution name."""
		assert obele.__title__ == "obele"

	def test_root_exports_the_orm_api_plus_version_and_kv(self):
		"""foundations.md obele/__init__.py L29 and L30: `obele.__all__` is the three root names plus `obele.orm.__all__`."""
		assert obele.__all__ == ["__version__", "KVStore", "KV", *obele.orm.__all__]
		namespace: dict = {}
		exec("from obele import *", namespace)
		assert set(namespace) - {"__builtins__"} == set(obele.__all__)
		assert namespace["KV"] is KV and namespace["KVStore"] is KVStore and namespace["Model"] is Model

	def test_orm_exports_exactly_the_names_it_imports(self):
		"""foundations.md Findings G1 (obele/orm/__init__.py L42-L108): every imported name is exported once, as the defining module's object."""
		tree = ast.parse(pathlib.Path(obele.orm.__file__).read_text(encoding="utf-8"))
		imported = {
			alias.asname or alias.name: node.module for node in tree.body if isinstance(node, ast.ImportFrom) for alias in node.names
		}
		assert len(obele.orm.__all__) == len(set(obele.orm.__all__))
		assert set(obele.orm.__all__) == set(imported)
		for name, module in imported.items():
			defining = importlib.import_module(f"obele.orm.{module}")
			assert getattr(obele, name) is getattr(obele.orm, name) is getattr(defining, name), name

	def test_version_is_single_sourced(self):
		"""foundations.md Findings G1 (_identity.py L8-L9): the build reads the version from `obele._identity.__version__`."""
		pyproject = tomllib.loads((pathlib.Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
		assert pyproject["tool"]["setuptools"]["dynamic"]["version"] == {"attr": "obele._identity.__version__"}
		assert "version" in pyproject["project"]["dynamic"] and "version" not in pyproject["project"]
		assert obele.__version__ is _identity.__version__


class TestMainModule:
	def test_importing_the_main_module_does_not_run_the_cli(self, monkeypatch):
		"""foundations.md Findings G5 (obele/orm/__main__.py L5): a plain import leaves the `__main__` guard false."""
		monkeypatch.setattr(sys, "argv", ["obele-orm"])
		monkeypatch.delitem(sys.modules, "obele.orm.__main__", raising=False)
		module = importlib.import_module("obele.orm.__main__")
		assert module.main is cli_main


class TestIdentity:
	def test_cli_program_is_the_console_script_name(self, capsys, monkeypatch):
		"""foundations.md _identity.py L10: the CLI's usage line and error prefix name the installed console script."""
		monkeypatch.setattr(sys, "path", list(sys.path))  # `main` may add the working directory
		pyproject = tomllib.loads((pathlib.Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
		(script,) = [name for name, target in pyproject["project"]["scripts"].items() if target == "obele.orm.cli:main"]
		with pytest.raises(SystemExit) as info:
			cli_main([])
		assert info.value.code == 2
		err = capsys.readouterr().err
		assert err.startswith(f"usage: {script} ")
		assert f"\n{script}: error: the following arguments are required: command" in err

	def test_database_path_comes_from_the_environment(self, monkeypatch, tmp_path):
		"""foundations.md _identity.py L11 and L17: `OBELE_DATABASE` names the default database."""
		monkeypatch.chdir(tmp_path)
		target = str(tmp_path / "from_env.sqlite3")
		monkeypatch.setenv("OBELE_DATABASE", target)
		Database.configure()
		assert Database.current_config()[0] == target

	def test_database_path_falls_back_to_obele_db(self, monkeypatch, tmp_path):
		"""Unset or empty `OBELE_DATABASE` falls back to `obele.db`."""
		monkeypatch.chdir(tmp_path)
		monkeypatch.delenv("OBELE_DATABASE", raising=False)
		Database.configure()
		assert Database.current_config()[0] == "obele.db"
		monkeypatch.setenv("OBELE_DATABASE", "")
		Database.configure()
		assert Database.current_config()[0] == "obele.db"
		assert list(tmp_path.iterdir()) == []
