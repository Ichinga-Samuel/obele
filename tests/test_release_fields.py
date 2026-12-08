"""Regression tests for the field defects found in the 2.0.0 release hardening pass."""

import datetime
import enum
import ipaddress
import uuid

import pytest
from obele import (
	BlobField,
	Database,
	EnumField,
	FieldValidationError,
	ForeignKeyField,
	IntegerField,
	IPAddressField,
	Model,
	TextField,
	TimestampField,
	UUIDField,
)

UTC = datetime.UTC


class RlfMoment(Model):
	table_name = "rlf_moment"
	stamp = TimestampField(nullable=True)


class RlfHost(Model):
	table_name = "rlf_host"
	ip = IPAddressField()


class RlfCounter(Model):
	table_name = "rlf_counter"
	n = IntegerField()


class _UpperOnRead:
	"""A mixin that customizes conversion; listed before the field class it wins method resolution."""

	__slots__ = ()

	def from_db(self, value):
		return value.upper()


class RlfUpperText(_UpperOnRead, TextField):
	__slots__ = ()


class RlfShout(Model):
	table_name = "rlf_shout"
	word = RlfUpperText()


class RlfPrefixedKey(TextField):
	"""A key stored with a prefix that `from_db` strips again."""

	__slots__ = ()

	def to_db(self, value):
		return None if value is None else "u-" + value

	def from_db(self, value):
		return value.removeprefix("u-")


class RlfOwner(Model):
	table_name = "rlf_owner"
	code = RlfPrefixedKey(primary_key=True)


class RlfOwned(Model):
	table_name = "rlf_owned"
	owner = ForeignKeyField(to=RlfOwner)


class RlfColor(enum.Enum):
	RED = "red"
	BLUE = "blue"


class RlfPalette(Model):
	table_name = "rlf_palette"
	color = EnumField(enum_class=RlfColor, primary_key=True)


class RlfSwatch(Model):
	table_name = "rlf_swatch"
	palette = ForeignKeyField(to=RlfPalette)


class RlfShade(Model):
	"""A table keyed by its parent: the primary key is itself a foreign key."""

	table_name = "rlf_shade"
	palette = ForeignKeyField(to=RlfPalette, primary_key=True)


class RlfChip(Model):
	table_name = "rlf_chip"
	shade = ForeignKeyField(to=RlfShade)


class RlfAccount(Model):
	table_name = "rlf_account"
	id = UUIDField(primary_key=True, default=uuid.uuid4)


class RlfProfile(Model):
	table_name = "rlf_profile"
	account = ForeignKeyField(to=RlfAccount, primary_key=True)


class RlfBadge(Model):
	table_name = "rlf_badge"
	profile = ForeignKeyField(to=RlfProfile)


class RlfTrackedKey(ForeignKeyField):
	"""Customizes only `to_python`; `from_db` defaults to it, as it does for every field."""

	__slots__ = ()
	seen: list = []

	def to_python(self, value):
		self.seen.append(value)
		return super().to_python(value)


class RlfSession(Model):
	table_name = "rlf_session"
	account = RlfTrackedKey(to=RlfAccount)


class RlfBigInt(IntegerField):
	"""Stores integers of any size as decimal text."""

	sql_type = "TEXT"

	__slots__ = ()

	def to_db(self, value):
		return None if value is None else str(value)

	def from_db(self, value):
		return int(value)


class RlfLedger(Model):
	table_name = "rlf_ledger"
	n = RlfBigInt()


class RlfNegated(IntegerField):
	"""Overrides `to_db` but still binds an integer."""

	__slots__ = ()

	def to_db(self, value):
		return None if value is None else -value

	def from_db(self, value):
		return -value


class RlfMirror(Model):
	table_name = "rlf_mirror"
	n = RlfNegated()


class RlfBlob(Model):
	table_name = "rlf_blob"
	payload = BlobField(default=bytearray(b"\x00ab"))
	label = TextField(default="")


class TestTimestampFieldRange:
	@pytest.mark.parametrize(
		"moment",
		[
			datetime.datetime(1960, 5, 21, tzinfo=UTC),
			datetime.datetime(1, 1, 1, tzinfo=UTC),
			datetime.datetime(3001, 1, 1, tzinfo=UTC),
			datetime.datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC),
		],
	)
	def test_moments_outside_the_platform_range_read_back(self, moment):
		"""A stored instant before 1970 or far in the future made every read of the row raise `OSError` on Windows."""
		RlfMoment.create_table()
		row = RlfMoment.create(stamp=moment)
		assert RlfMoment.get_by_pk(row.pk).stamp == moment
		assert [r.stamp for r in RlfMoment.all()] == [moment]
		assert RlfMoment.filter(stamp=moment).count() == 1

	def test_epoch_numbers_convert_without_platform_time_functions(self):
		"""Negative and large epoch numbers assign and load as UTC datetimes."""
		RlfMoment.create_table()
		assert RlfMoment(stamp=-86400).stamp == datetime.datetime(1969, 12, 31, tzinfo=UTC)
		Database.execute("INSERT INTO rlf_moment (stamp) VALUES (-303782400)")
		assert RlfMoment.all()[0].stamp == datetime.datetime(1960, 5, 17, tzinfo=UTC)
		assert RlfMoment(stamp=1.5).stamp == datetime.datetime(1970, 1, 1, 0, 0, 1, 500000, tzinfo=UTC)

	def test_fraction_before_the_epoch_is_dropped_not_rounded_up(self):
		"""`int()` truncated toward zero, so 23:59:58.5 on 1969-12-31 was stored as the later second 23:59:59."""
		RlfMoment.create_table()
		RlfMoment.create(stamp=datetime.datetime(1969, 12, 31, 23, 59, 58, 500000, tzinfo=UTC))
		assert Database.fetch_value("SELECT stamp FROM rlf_moment") == -2
		assert RlfMoment.stamp.to_db(-1.5) == -2
		assert RlfMoment.stamp.to_db(150.9) == 150
		assert RlfMoment.stamp.to_db(datetime.datetime.max.replace(tzinfo=UTC)) == 253402300799

	@pytest.mark.parametrize("value", [float("nan"), float("inf"), 2**63, 1.7e15])
	def test_unrepresentable_epoch_numbers_raise_a_field_error(self, value):
		"""NaN, infinity, and out-of-range numbers raised bare `ValueError` / `OverflowError` / `OSError`."""
		with pytest.raises(FieldValidationError, match="Cannot convert .* to datetime for field 'stamp'"):
			RlfMoment(stamp=value)

	@pytest.mark.parametrize("value", [float("nan"), float("inf")])
	def test_non_finite_filter_values_raise_a_field_error(self, value):
		RlfMoment.create_table()
		with pytest.raises(FieldValidationError, match="Cannot convert .* to timestamp for field 'stamp'"):
			RlfMoment.filter(stamp__lt=value).count()

	def test_naive_datetime_outside_the_local_range_raises_a_field_error(self):
		"""A naive datetime the platform cannot place in local time raised a bare `OSError` from `timestamp()`."""

		class Unplaceable(datetime.datetime):
			def timestamp(self):
				raise OSError(22, "Invalid argument")

		with pytest.raises(FieldValidationError, match="pass a timezone-aware datetime"):
			RlfMoment.stamp.to_db(Unplaceable(1960, 1, 1))


class TestTimestampFieldOffsetEdges:
	"""An offset can move a datetime in year 1 or 9999 to an instant that no UTC datetime can hold."""

	TOO_EARLY = datetime.datetime(1, 1, 1, tzinfo=datetime.timezone(datetime.timedelta(hours=5)))
	TOO_LATE = datetime.datetime(9999, 12, 31, 23, tzinfo=datetime.timezone(datetime.timedelta(hours=-5)))

	@pytest.mark.parametrize("moment", [TOO_EARLY, TOO_LATE, "0001-01-01T00:00:00+05:00", "9999-12-31T23:00:00-05:00"])
	def test_an_instant_no_read_could_load_is_refused_on_write(self, moment):
		"""Such a value was stored, and from then on every query that loaded the row raised."""
		RlfMoment.create_table()
		kept = RlfMoment.create(stamp=datetime.datetime(2026, 1, 1, tzinfo=UTC))
		with pytest.raises(FieldValidationError, match="Field 'stamp' is outside the range"):
			RlfMoment.create(stamp=moment)
		with pytest.raises(FieldValidationError, match="Field 'stamp' is outside the range"):
			RlfMoment.filter(id=kept.pk).update(stamp=moment)
		with pytest.raises(FieldValidationError, match="Field 'stamp' is outside the range"):
			RlfMoment.bulk_create([{"stamp": moment}])
		kept.stamp = moment
		with pytest.raises(FieldValidationError, match="Field 'stamp' is outside the range"):
			kept.save()
		assert Database.fetchall("SELECT stamp FROM rlf_moment")[0][0] == 1767225600
		assert [row.stamp for row in RlfMoment.all()] == [datetime.datetime(2026, 1, 1, tzinfo=UTC)]

	@pytest.mark.parametrize(
		("moment", "seconds"),
		[
			(datetime.datetime(1, 1, 1, 5, tzinfo=datetime.timezone(datetime.timedelta(hours=5))), -62135596800),
			(datetime.datetime(1, 1, 1, tzinfo=datetime.timezone(datetime.timedelta(hours=-5))), -62135578800),
			(datetime.datetime(9999, 12, 31, 23, 59, 59, tzinfo=datetime.timezone(datetime.timedelta(hours=5))), 253402282799),
			(datetime.datetime(9999, 12, 31, 18, 59, 59, tzinfo=datetime.timezone(datetime.timedelta(hours=-5))), 253402300799),
		],
	)
	def test_offset_values_inside_the_range_still_round_trip(self, moment, seconds):
		RlfMoment.create_table()
		row = RlfMoment.create(stamp=moment)
		assert Database.fetch_value("SELECT stamp FROM rlf_moment") == seconds
		assert RlfMoment.get_by_pk(row.pk).stamp == moment
		assert RlfMoment.filter(stamp=moment).count() == 1

	def test_an_out_of_range_offset_value_still_works_as_a_filter_bound(self):
		"""Only writes are refused: `datetime.min` / `datetime.max` with an offset remain usable as open bounds."""
		RlfMoment.create_table()
		RlfMoment.create(stamp=datetime.datetime(2026, 1, 1, tzinfo=UTC))
		assert RlfMoment.filter(stamp__gte=self.TOO_EARLY, stamp__lte=self.TOO_LATE).count() == 1
		assert RlfMoment.filter(stamp__lt=self.TOO_EARLY).count() == 0


class TestIPAddressFieldInterfaces:
	@pytest.mark.parametrize("value", [ipaddress.IPv4Interface("192.168.1.1/24"), ipaddress.IPv6Interface("2001:db8::1/64")])
	def test_an_interface_is_rejected_instead_of_poisoning_the_row(self, value):
		"""An interface passed the address `isinstance` check and was stored as "address/prefix", which no read could parse."""
		RlfHost.create_table()
		with pytest.raises(FieldValidationError, match="to IP address for field 'ip'"):
			RlfHost.create(ip=value)
		with pytest.raises(FieldValidationError, match="to IP address for field 'ip'"):
			RlfHost.filter(ip=value).count()
		RlfHost.create(ip=value.ip)
		assert [row.ip for row in RlfHost.all()] == [value.ip]


class TestHydrationFastPath:
	def test_a_mixin_conversion_hook_disables_the_fast_path(self):
		"""`class X(Mixin, TextField)` kept the `str` fast path, so the mixin's `from_db` never ran on loaded rows."""
		assert RlfUpperText._passthrough is None
		RlfShout.create_table()
		RlfShout.create(word="quiet")
		assert RlfShout.all()[0].word == "QUIET"
		assert RlfShout.values_list("word", flat=True).all() == ["QUIET"]

	def test_plain_subclasses_keep_the_fast_path(self):
		class RlfPlainText(TextField):
			__slots__ = ()

		class RlfLateMixin(TextField, _UpperOnRead):  # the field's own `from_db` wins here
			__slots__ = ()

		assert RlfPlainText._passthrough is str
		assert RlfLateMixin._passthrough is str


class TestForeignKeyFollowsTheTargetKey:
	def test_hydration_uses_the_target_keys_from_db(self):
		"""The foreign key loaded through the target's `to_python`, returning the raw stored form of a custom key."""
		RlfOwner.create_table()
		RlfOwned.create_table()
		owner = RlfOwner.create(code="1")
		RlfOwned.create(owner=owner)
		assert Database.fetch_value("SELECT owner FROM rlf_owned") == "u-1"
		loaded = RlfOwned.all()[0]
		assert loaded.owner == "1"
		assert RlfOwned.filter(owner=loaded.owner).count() == 1
		assert RlfOwned.select_related("owner").all()[0].owner.code == "1"

	def test_a_key_to_an_enum_primary_key_validates(self):
		"""Validation compared the key against `EnumField.python_type` (`str`), rejecting every enum member."""
		RlfPalette.create_table()
		RlfSwatch.create_table()
		red = RlfPalette.create(color=RlfColor.RED)
		RlfSwatch.create(palette=red)
		RlfSwatch.create(palette=RlfColor.RED)
		RlfSwatch.create(palette="red")
		assert [row.palette for row in RlfSwatch.all()] == [RlfColor.RED] * 3
		assert RlfSwatch.filter(palette=RlfColor.RED).count() == 3
		with pytest.raises(FieldValidationError, match="Expected RlfColor for field 'palette', got str"):
			RlfSwatch.palette.validate("red")

	def test_a_key_to_a_model_keyed_by_its_parent_validates_against_the_final_key_type(self):
		"""The target key was a `ForeignKeyField`, whose `python_type` is `int`, so the real key (an enum member) was rejected."""
		for model in (RlfPalette, RlfShade, RlfChip):
			model.create_table()
		shade = RlfShade.create(palette=RlfPalette.create(color=RlfColor.RED))
		RlfChip.create(shade=shade)
		RlfChip.create(shade=RlfColor.RED)
		RlfChip.create(shade="red")
		RlfChip.bulk_create([{"shade": shade}])
		assert Database.fetchall("SELECT DISTINCT shade FROM rlf_chip")[0][0] == "red"
		assert [row.shade for row in RlfChip.all()] == [RlfColor.RED] * 4
		assert RlfChip.filter(shade=shade).count() == 4
		assert RlfChip.filter(shade=RlfColor.RED).update(shade=RlfColor.RED) == 4
		assert RlfChip.select_related("shade").all()[0].shade.palette == RlfColor.RED
		RlfChip.shade.validate(RlfColor.RED)
		with pytest.raises(FieldValidationError, match="Expected RlfColor for field 'shade', got int"):
			RlfChip.shade.validate(1)

	def test_a_key_to_a_model_keyed_by_a_uuid_parent_validates(self):
		"""The same chain over a UUID key: `Expected int for field 'profile', got UUID`."""
		for model in (RlfAccount, RlfProfile, RlfBadge):
			model.create_table()
		account = RlfAccount.create()
		profile = RlfProfile.create(account=account)
		RlfBadge.create(profile=profile)
		RlfBadge.create(profile=account.id)
		assert [row.profile for row in RlfBadge.all()] == [account.id] * 2
		assert RlfBadge.filter(profile=profile).count() == 2
		with pytest.raises(FieldValidationError, match="Expected UUID for field 'profile', got int"):
			RlfBadge.profile.validate(1)

	def test_a_subclass_to_python_still_runs_when_rows_are_loaded(self):
		"""`from_db` defaults to `to_python`; a subclass customizing only `to_python` must keep seeing loaded keys."""
		RlfAccount.create_table()
		RlfSession.create_table()
		account = RlfAccount.create()
		RlfSession.create(account=account)
		stored = Database.fetch_value("SELECT account FROM rlf_session")
		RlfTrackedKey.seen.clear()
		assert [row.account for row in RlfSession.all()] == [account.id]
		assert RlfTrackedKey.seen == [stored]
		RlfTrackedKey.seen.clear()
		assert RlfSession.values_list("account", flat=True).all() == [account.id]
		assert RlfTrackedKey.seen == [stored]


class TestColumnDefaults:
	def test_a_bytearray_default_renders_as_a_blob_literal(self):
		"""A `bytearray` default became the text literal `'bytearray(b''..'')'` in the column DDL."""
		assert RlfBlob.payload.column_ddl() == "payload BLOB NOT NULL DEFAULT X'006162'"
		RlfBlob.create_table()
		Database.execute("INSERT INTO rlf_blob (label) VALUES ('raw')")
		assert RlfBlob.all()[0].payload == b"\x00ab"


class TestIntegerFieldRange:
	@pytest.mark.parametrize("value", [2**63, -(2**63) - 1, 10**30])
	def test_integers_beyond_64_bits_fail_validation(self, value):
		"""Such a value reached SQLite and surfaced as a bare `OverflowError` from the driver."""
		RlfCounter.create_table()
		with pytest.raises(FieldValidationError, match="Field 'n' is outside SQLite's 64-bit integer range"):
			RlfCounter.create(n=value)
		with pytest.raises(FieldValidationError, match="64-bit integer range"):
			RlfCounter.bulk_create([{"n": value}])

	def test_the_64_bit_extremes_round_trip(self):
		RlfCounter.create_table()
		for value in (2**63 - 1, -(2**63)):
			row = RlfCounter.create(n=value)
			assert RlfCounter.get_by_pk(row.pk).n == value

	def test_a_subclass_that_stores_integers_in_another_form_is_not_limited_to_64_bits(self):
		"""The range applies to what is bound to SQLite: a subclass keeping big integers as text worked in 1.x."""
		RlfLedger.create_table()
		row = RlfLedger.create(n=10**30)
		assert Database.fetch_value("SELECT n FROM rlf_ledger") == "1" + "0" * 30
		assert RlfLedger.get_by_pk(row.pk).n == 10**30
		assert RlfLedger.filter(id=row.pk).update(n=-(10**30)) == 1
		row.n = 2**63
		row.save()
		RlfLedger.bulk_create([{"n": 2**64}])
		assert sorted(r.n for r in RlfLedger.all()) == [2**63, 2**64]
		assert RlfLedger.n.clean(10**30) == 10**30

	@pytest.mark.parametrize("value", [2**63 + 1, -(2**63) - 1, 10**30])
	def test_a_subclass_that_still_binds_an_integer_is_range_checked(self, value):
		"""Overriding `to_db` does not switch the check off when the bound value is still an oversized integer."""
		RlfMirror.create_table()
		with pytest.raises(FieldValidationError, match="Field 'n' is outside SQLite's 64-bit integer range"):
			RlfMirror.create(n=value)
		with pytest.raises(FieldValidationError, match="64-bit integer range"):
			RlfMirror.bulk_create([{"n": value}])
		assert RlfMirror.count() == 0

	def test_the_range_is_judged_on_the_bound_value(self):
		"""`2**63` is beyond 64 bits, but this field binds its negation, which SQLite can hold."""
		RlfMirror.create_table()
		row = RlfMirror.create(n=2**63)
		assert Database.fetch_value("SELECT n FROM rlf_mirror") == -(2**63)
		assert RlfMirror.get_by_pk(row.pk).n == 2**63
