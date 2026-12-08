"""Tests that pin the behavior of the fast paths added by the 2.0.0 performance work.

Each fast path duplicates checks or conversions of the general path; these tests fail if a
fast path drops one of them.
"""

import datetime
import decimal

import pytest
from obele import DateTimeField, DecimalField, FieldValidationError, IntegerField, JSONField, Model, TextField


def even(value):
	"""Validator: reject odd numbers."""
	if value % 2:
		raise FieldValidationError("odd")


class RpfEvent(Model):
	table_name = "rpf_events"
	happened = DateTimeField(column_name="happened_at")
	price = DecimalField()
	meta = JSONField()


class RpfRated(Model):
	table_name = "rpf_rated"
	level = IntegerField(choices=[1, 2])
	score = IntegerField(validators=[even])
	label = TextField(choices=["a", "b"], max_length=1)


WHEN = datetime.datetime(2024, 1, 2, 3, 0)


@pytest.fixture
def event():
	RpfEvent.create_table()
	return RpfEvent.create(happened=WHEN, price=decimal.Decimal("1.50"), meta={"a": [1]})


class TestValuesConversion:
	def test_values_list_converts_every_column(self, event):
		"""The tuple-mode fast path must convert stored text back to the fields' Python types."""
		(row,) = RpfEvent.values_list("happened", "price", "meta").all()
		assert row == (WHEN, decimal.Decimal("1.50"), {"a": [1]})
		assert type(row[0]) is datetime.datetime and type(row[1]) is decimal.Decimal

	def test_values_and_flat_values_list_convert_too(self, event):
		assert RpfEvent.values("happened", "meta").all() == [{"happened": WHEN, "meta": {"a": [1]}}]
		assert RpfEvent.values_list("price", flat=True).all() == [decimal.Decimal("1.50")]


class TestStockFieldValidation:
	def test_choices_and_validators_run_for_exact_ints(self):
		"""The exact-int fast path of a stock IntegerField must still apply choices and validators."""
		RpfRated.create_table()
		with pytest.raises(FieldValidationError):
			RpfRated.create(level=3, score=2, label="a")
		with pytest.raises(FieldValidationError, match="odd"):
			RpfRated.create(level=1, score=3, label="a")
		assert RpfRated.create(level=2, score=4, label="b").level == 2

	def test_choices_and_max_length_run_for_exact_strs(self):
		"""The exact-str fast path of a stock TextField must still apply choices and max_length."""
		RpfRated.create_table()
		with pytest.raises(FieldValidationError):
			RpfRated.create(level=1, score=2, label="c")
		with pytest.raises(FieldValidationError):
			RpfRated.create(level=1, score=2, label="ab")
