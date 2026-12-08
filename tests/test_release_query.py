"""Regression tests for the query and pagination defects fixed during the 2.0.0 release hardening."""

import array
import asyncio
import decimal
import enum
import functools
import itertools
import operator
import sqlite3
import sys
import threading
import uuid

import pytest
from obele import (
	BlobField,
	BooleanField,
	Count,
	Database,
	DecimalField,
	EnumField,
	F,
	ForeignKeyField,
	Func,
	IntegerField,
	Model,
	Q,
	Sum,
	TextField,
	UUIDField,
	Value,
	create_all,
)
from obele.orm.query import QuerySet

# --------------------------------------------------------------------------- models


class RqAuthor(Model):
	table_name = "rq_authors"
	name = TextField()
	age = IntegerField(nullable=True)


class RqPost(Model):
	table_name = "rq_posts"
	author = ForeignKeyField(to=RqAuthor, related_name="rq_posts", nullable=True, on_delete="SET NULL")
	title = TextField()
	views = IntegerField(default=0)


class RqAccount(Model):
	table_name = "rq_accounts"
	name = TextField()
	balance = IntegerField(index=True)


class RqColor(enum.Enum):
	RED = "red"
	BLUE = "blue"


class RqEvent(Model):
	table_name = "rq_events"
	name = TextField()
	price = DecimalField()
	uid = UUIDField()
	flag = BooleanField(default=False)
	color = EnumField(enum_class=RqColor)
	blob = BlobField(nullable=True)


@pytest.fixture
def events():
	"""Five events n0..n4 whose price, uid and blob all sort in the same order as the name."""
	create_all([RqEvent])
	for i in range(5):
		RqEvent.create(
			name=f"n{i}",
			price=decimal.Decimal(f"{i}.50"),
			uid=uuid.UUID(int=i + 1),
			flag=bool(i % 2),
			color=RqColor.RED if i % 2 else RqColor.BLUE,
			blob=bytes([i]),
		)


class _CursorSpy:
	"""Stands in for the cursor of a read and records how its rows are fetched."""

	def __init__(self, cursor, log):
		self._cursor = cursor
		self._log = log
		self.description = cursor.description

	def fetchmany(self, size):
		rows = self._cursor.fetchmany(size)
		self._log.append(("fetchmany", len(rows)))
		return rows

	def fetchall(self):
		rows = self._cursor.fetchall()
		self._log.append(("fetchall", len(rows)))
		return rows

	def fetchone(self):
		row = self._cursor.fetchone()
		self._log.append(("fetchone", 0 if row is None else 1))
		return row


@pytest.fixture
def fetches(monkeypatch):
	"""Every fetch from a read cursor, as `(method, rows returned)`, in order."""
	log = []
	original = Database.execute_read
	monkeypatch.setattr(Database, "execute_read", lambda sql, params=None: _CursorSpy(original(sql, params), log))
	return log


@pytest.fixture
def hydrated(monkeypatch):
	"""One entry (the converting thread) for every raw row that was converted into a result."""
	log = []
	original = QuerySet._converter

	def counting(self, columns):
		convert = original(self, columns)

		def counted(row):
			log.append(threading.get_ident())
			return convert(row)

		return counted

	monkeypatch.setattr(QuerySet, "_converter", counting)
	return log


@pytest.fixture
def blog():
	"""Three authors; alice has two posts (views 10 + 20), bob one (30), carol none."""
	create_all([RqAuthor, RqPost])
	alice = RqAuthor.create(name="alice", age=30)
	bob = RqAuthor.create(name="bob", age=30)
	RqAuthor.create(name="carol", age=40)
	RqPost.create(author=alice, title="a1", views=10)
	RqPost.create(author=alice, title="a2", views=20)
	RqPost.create(author=bob, title="b1", views=30)


def names(queryset):
	return sorted(row.name for row in queryset.all())


# --------------------------------------------------------------------------- iteration


class TestIterationWhileWriting:
	"""`for obj in qs` used to stream on the writing connection, so updated rows came back again."""

	ROWS = 2500  # more than one fetch chunk (2000), which is when the SELECT was still running

	def _fill(self):
		create_all([RqAccount])
		RqAccount.bulk_create([{"name": f"n{i}", "balance": i} for i in range(self.ROWS)])

	def test_saving_rows_inside_a_for_loop_visits_each_row_once(self):
		self._fill()
		visits = 0
		for account in RqAccount.filter(balance__gte=0):
			visits += 1
			assert visits <= self.ROWS, "the loop is revisiting rows it already updated"
			account.balance += 100_000
			account.save()
		assert visits == self.ROWS
		assert RqAccount.aggregate("SUM", "balance") == sum(range(self.ROWS)) + 100_000 * self.ROWS

	@pytest.mark.asyncio
	async def test_saving_rows_inside_an_async_for_loop_visits_each_row_once(self):
		self._fill()
		visits = 0
		async for account in RqAccount.filter(balance__gte=0):
			visits += 1
			assert visits <= self.ROWS, "the loop is revisiting rows it already updated"
			account.balance += 100_000
			await account.asave()  # raised "database table is locked" while the SELECT was open
		assert visits == self.ROWS
		assert await RqAccount.filter(balance__lt=100_000).acount() == 0

	def test_for_loop_reads_every_row_first_but_converts_them_one_by_one(self, fetches, hydrated):
		"""The safety needs the SELECT finished before the loop body, not 2500 model instances built up front."""
		self._fill()
		fetches.clear()
		rows = iter(RqAccount.order_by("id"))
		assert fetches == [("fetchall", self.ROWS)]
		assert next(rows).balance == 0
		assert len(hydrated) == 1, "leaving the loop early paid for converting every row"
		assert [account.balance for account in rows] == list(range(1, self.ROWS))
		assert len(hydrated) == self.ROWS
		assert fetches == [("fetchall", self.ROWS)]

	async def test_async_for_loop_reads_every_row_first_but_converts_them_a_chunk_at_a_time(self, fetches, hydrated):
		self._fill()
		fetches.clear()
		rows = aiter(RqAccount.order_by("id"))
		assert (await anext(rows)).balance == 0
		assert fetches == [("fetchall", self.ROWS)]
		assert len(hydrated) == 2000, "leaving the loop early paid for converting every row"
		assert [account.balance async for account in rows] == list(range(1, self.ROWS))
		assert len(hydrated) == self.ROWS

	async def test_async_for_loop_whose_body_never_awaits_does_not_hold_the_event_loop(self, monkeypatch, hydrated):
		"""The rows are converted on a worker thread, and other tasks get a turn between the chunks."""
		monkeypatch.setattr("obele.orm.query._ASYNC_CHUNK", 100)
		self._fill()
		turns = 0

		async def other_task():
			nonlocal turns
			while True:
				await asyncio.sleep(0)
				turns += 1

		task = asyncio.create_task(other_task())
		turns_seen = []
		async for account in RqAccount.order_by("id"):
			turns_seen.append((account.balance // 100, turns))
		task.cancel()
		assert len(turns_seen) == len(hydrated) == self.ROWS
		assert threading.get_ident() not in hydrated, "rows were converted on the event-loop thread"
		assert len(set(turns_seen)) == len({turn for _, turn in turns_seen}) == self.ROWS // 100, (
			"the other task did not run between two chunks of rows"
		)

	def test_for_loop_over_projected_values(self):
		self._fill()
		balances = RqAccount.order_by("id").values_list("balance", flat=True)
		assert [balance for balance in balances] == list(range(self.ROWS))
		assert next(iter(RqAccount.order_by("-id").values("balance"))) == {"balance": self.ROWS - 1}

	async def test_loops_over_a_prefetched_queryset_still_prefetch(self, blog, fetches):
		expected = [("alice", ["a1", "a2"]), ("bob", ["b1"]), ("carol", [])]
		authors = [author for author in RqAuthor.order_by("id").prefetch_related("rq_posts")]
		authors += [author async for author in RqAuthor.order_by("id").prefetch_related("rq_posts")]
		queries = len(fetches)
		assert [(a.name, sorted(p.title for p in a.rq_posts.all())) for a in authors] == expected * 2
		assert len(fetches) == queries, "the related rows were not prefetched"

	def test_iterator_fetches_one_chunk_at_a_time(self, fetches):
		"""`iterator()` is the documented way to stream: it must not read ahead of the loop."""
		self._fill()
		fetches.clear()
		stream = RqAccount.order_by("id").iterator(chunk_size=10)
		assert next(stream).balance == 0
		assert fetches == [("fetchmany", 10)]
		assert [account.balance for account in itertools.islice(stream, 10)] == list(range(1, 11))
		assert fetches == [("fetchmany", 10)] * 2
		assert sum(1 for _ in stream) == self.ROWS - 11
		assert set(fetches) == {("fetchmany", 10), ("fetchmany", 0)}

	async def test_aiterator_fetches_one_chunk_at_a_time(self, fetches):
		self._fill()
		fetches.clear()
		stream = RqAccount.order_by("id").aiterator(chunk_size=10)
		assert (await anext(stream)).balance == 0
		assert fetches == [("fetchmany", 10)]
		assert [account.balance async for account in stream][-1] == self.ROWS - 1
		assert set(fetches) == {("fetchmany", 10), ("fetchmany", 0)}


# --------------------------------------------------------------------------- annotations in conditions


class TestAnnotationConditions:
	def test_having_on_an_alias_named_like_a_joined_column(self, blog):
		"""`HAVING views > ?` resolved to the joined `rq_posts.views` column, not to `SUM(...) AS views`."""
		totals = RqAuthor.annotate(views=Sum("rq_posts__views")).having(views__gt=25)
		assert sorted((a.name, a.views) for a in totals.all()) == [("alice", 30), ("bob", 30)]
		assert totals.count() == 2

	def test_filter_on_an_alias_named_like_a_joined_column(self, blog):
		upper = RqAuthor.annotate(title=Func("UPPER", "name")).filter(rq_posts__views__gte=0)
		assert sorted(set(a.name for a in upper.filter(title="ALICE").all())) == ["alice"]

	def test_filter_on_an_annotation_then_aggregate_and_subquery(self, blog):
		"""Both built statements without the alias and failed with "no such column"."""
		older = RqAuthor.annotate(double=F("age") * 2).filter(double__gt=70)
		assert names(older) == ["carol"]
		assert older.aggregate("SUM", "age") == 40
		assert names(RqAuthor.filter(id__in=older)) == ["carol"]
		assert names(RqAuthor.exclude(id__in=older)) == ["alice", "bob"]

	def test_filter_on_an_annotation_then_update_and_delete(self, blog):
		older = RqAuthor.annotate(double=F("age") * 2).filter(double__gt=70)
		assert older.update(name="CAROL") == 1
		assert names(RqAuthor.filter()) == ["CAROL", "alice", "bob"]
		assert older.delete() == 1
		assert names(RqAuthor.filter()) == ["alice", "bob"]

	def test_ordering_by_an_annotation_in_a_window_then_aggregate_and_subquery(self, blog):
		"""A limited queryset keeps its ORDER BY, which named an alias the wrapped select had dropped."""
		oldest_two = RqAuthor.annotate(double=F("age") * 2).order_by("-double", "id").limit(2)
		assert [a.name for a in oldest_two.all()] == ["carol", "alice"]
		assert oldest_two.aggregate("MIN", "age") == 30
		assert oldest_two.aggregate("COUNT", "id") == 2
		assert names(RqAuthor.filter(id__in=oldest_two)) == ["alice", "carol"]
		busiest = RqAuthor.annotate(n=Count("rq_posts__id")).order_by("-n").limit(1)
		assert busiest.aggregate("MAX", "age") == 30
		assert names(RqAuthor.filter(id__in=busiest)) == ["alice"]

	def test_annotation_parameters_are_bound_in_statement_order(self, blog):
		"""The annotation's own parameters precede the lookup's, in WHERE as in the select list."""
		shifted = RqAuthor.annotate(shifted=F("age") + Value(5)).filter(name__ne="bob", shifted__in=[35, 99])
		assert names(shifted) == ["alice"]
		assert names(RqAuthor.annotate(shifted=F("age") + Value(5)).filter(shifted__in=[])) == []
		assert names(RqAuthor.annotate(shifted=F("age") + Value(5)).filter(shifted__between=(40, 50))) == ["carol"]

	def test_evaluating_an_annotated_queryset_does_not_change_it(self, blog):
		"""Building the SELECT registered the annotation's join on the queryset, so update() then refused it."""
		counted = RqAuthor.annotate(n=Count("rq_posts__id"))
		before = counted.as_sql()
		assert sorted((a.name, a.n) for a in counted.all()) == [("alice", 2), ("bob", 1), ("carol", 0)]
		assert counted.count() == 3
		assert counted._join_specs == []
		assert counted.as_sql() == before
		assert counted.update(age=50) == 3
		assert counted.filter(name="nobody").delete() == 0

	def test_one_annotated_queryset_built_from_several_threads(self, blog):
		counted = RqAuthor.annotate(n=Count("rq_posts__id"))
		expected = counted.as_sql()
		seen, errors = [], []

		def build():
			try:
				for _ in range(200):
					seen.append(counted.as_sql() == expected)
			except Exception as exc:  # noqa: BLE001 - reported through the assertion below
				errors.append(exc)

		threads = [threading.Thread(target=build) for _ in range(4)]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join()
		assert not errors
		assert all(seen)


# --------------------------------------------------------------------------- empty Q


class TestEmptyQ:
	def test_empty_q_is_neutral_under_or(self, blog):
		"""`Q() | Q(name="bob")` compiled to `1=1 OR name = ?` and matched every row."""
		assert names(RqAuthor.filter(Q() | Q(name="bob"))) == ["bob"]
		assert names(RqAuthor.filter(Q(name="bob") | Q())) == ["bob"]
		condition = Q()
		for wanted in ("alice", "carol"):
			condition |= Q(name=wanted)
		assert names(RqAuthor.filter(condition)) == ["alice", "carol"]

	def test_empty_q_is_neutral_under_and_and_alone(self, blog):
		assert names(RqAuthor.filter(Q() & Q(name="bob"))) == ["bob"]
		assert RqAuthor.filter(Q()).count() == 3
		assert RqAuthor.filter(Q(Q(), Q())).count() == 3

	def test_excluding_an_empty_q_excludes_nothing(self, blog):
		"""`exclude(Q())` returned no rows although `exclude()` returns all of them."""
		assert RqAuthor.exclude(Q()).count() == 3
		assert RqAuthor.filter(~Q()).count() == 3
		assert names(RqAuthor.exclude(Q() | Q(name="bob"))) == ["alice", "carol"]
		assert RqAuthor.exclude(Q()).delete() == 3

	def test_negation_of_a_real_condition_is_unchanged(self, blog):
		assert names(RqAuthor.filter(~Q(name="bob"))) == ["alice", "carol"]
		assert names(RqAuthor.filter(~(Q(name="bob") | Q(name="alice")))) == ["carol"]

	def test_a_long_chain_of_conditions_still_compiles(self, blog):
		"""Checking each child for emptiness in a second recursion halved the usable depth (RecursionError at ~500)."""
		grown = Q()
		for wanted in range(800):
			grown |= Q(id=wanted)
		assert RqAuthor.filter(grown).count() == 3
		assert RqAuthor.exclude(grown).count() == 0
		reduced = functools.reduce(operator.or_, [Q(id=wanted) for wanted in range(800)])
		assert RqAuthor.filter(reduced).count() == 3
		assert RqAuthor.filter(functools.reduce(operator.and_, [Q(id__gte=0)] * 800)).count() == 3

	def test_compiling_a_chain_of_conditions_takes_linear_work(self, blog):
		"""The emptiness check walked the whole remaining chain at every level: twice the terms, four times the work."""

		def function_calls(terms):
			condition = functools.reduce(operator.or_, [Q(id=wanted) for wanted in range(terms)])
			calls = 0

			def count(frame, event, arg):
				nonlocal calls
				calls += event == "call"

			previous = sys.getprofile()
			sys.setprofile(count)
			try:
				RqAuthor.filter(condition)
			finally:
				sys.setprofile(previous)
			return calls

		assert function_calls(200) < 2.5 * function_calls(100)


# --------------------------------------------------------------------------- limits and pages


class TestHugeRowCounts:
	"""A LIMIT/OFFSET beyond 64 bits raised `IntegrityError: datatype mismatch`."""

	def test_page_far_past_the_end_is_empty(self, blog):
		page = RqAuthor.order_by("id").paginate(page=10**30, per_page=10)
		assert page.items == []
		assert page.total == 3
		assert not page.has_next

	def test_huge_limit_offset_and_slices(self, blog):
		assert len(RqAuthor.limit(10**30).all()) == 3
		assert RqAuthor.offset(10**30).all() == []
		assert RqAuthor.filter()[10**30 :].all() == []
		assert len(RqAuthor.filter()[: 2**64].all()) == 3
		assert RqAuthor.limit(2**63).count() == 3
		with pytest.raises(IndexError):
			RqAuthor.filter()[2**63]


# --------------------------------------------------------------------------- cursors


class TestCursorValidation:
	@pytest.mark.parametrize("bad", [[1, 2], {"id": 1}, object(), 10**30, -(10**30), float("nan"), (1,)])
	def test_unusable_cursor_raises_value_error_before_any_query(self, blog, bad):
		"""These leaked `OverflowError` or a parameter-binding `DatabaseError` from inside the page queries."""
		from obele import Database

		executed = []
		original = Database.execute_read

		def spy(sql, params=None):
			executed.append(sql)
			return original(sql, params)

		Database.execute_read = spy
		try:
			for argument in ("after", "before"):
				with pytest.raises(ValueError, match=f"Invalid {argument} cursor"):
					RqAuthor.order_by("id").cursor_paginate(per_page=2, **{argument: bad})
		finally:
			Database.execute_read = original
		assert executed == []

	def test_valid_cursors_still_page(self, blog):
		first = RqAuthor.order_by("id").cursor_paginate(per_page=2)
		assert [a.name for a in first.items] == ["alice", "bob"]
		second = RqAuthor.order_by("id").cursor_paginate(per_page=2, after=first.end_cursor)
		assert [a.name for a in second.items] == ["carol"]
		assert second.has_prev and not second.has_next
		back = RqAuthor.order_by("id").cursor_paginate(per_page=2, before=second.start_cursor)
		assert [a.name for a in back.items] == ["alice", "bob"]
		by_name = RqAuthor.order_by("-name").cursor_paginate(per_page=1, cursor_field="name", after="carol")
		assert [a.name for a in by_name.items] == ["bob"]

	def test_foreign_key_cursor_accepts_an_instance(self, blog):
		alice = RqAuthor.get(name="alice")
		page = RqPost.order_by("author").cursor_paginate(per_page=5, cursor_field="author", after=alice)
		assert [p.title for p in page.items] == ["b1"]

	@pytest.mark.parametrize("bad", ["x", "", "1_0", "nan", "inf", "0x10"])
	def test_text_that_is_not_a_number_is_rejected_as_a_cursor_on_a_numeric_field(self, blog, bad):
		"""It bound as text, which sorts after every number, so the page silently came back empty."""
		for argument in ("after", "before"):
			with pytest.raises(ValueError, match=f"Invalid {argument} cursor"):
				RqAuthor.order_by("id").cursor_paginate(per_page=2, **{argument: bad})

	def test_a_numeric_string_cursor_still_pages_a_numeric_field(self, blog):
		"""Cursors usually arrive as text from a query string; SQLite compares `"1"` with the column numerically."""
		first = RqAuthor.order_by("id").cursor_paginate(per_page=2)
		page = RqAuthor.order_by("id").cursor_paginate(per_page=2, after=str(first.items[0].pk))
		assert [a.name for a in page.items] == ["bob", "carol"]

	@pytest.mark.parametrize(
		("field", "bad"),
		[
			("price", "garbage"),
			("price", [1]),
			("uid", "garbage"),
			("uid", 5),
			("flag", "garbage"),
			("flag", 2),
			("color", "garbage"),
			("color", 5),
		],
	)
	def test_damaged_cursor_on_a_converting_field_raises_value_error(self, events, fetches, field, bad):
		"""These fields reject the value themselves, with `FieldValidationError`, which is not a `ValueError`."""
		fetches.clear()
		for argument in ("after", "before"):
			with pytest.raises(ValueError, match=f"Invalid {argument} cursor"):
				RqEvent.order_by(field).cursor_paginate(per_page=2, cursor_field=field, **{argument: bad})
		assert fetches == []

	@pytest.mark.parametrize(
		("field", "cursor"),
		[
			("price", decimal.Decimal("1.50")),
			("price", "1.50"),
			("uid", uuid.UUID(int=2)),
			("uid", str(uuid.UUID(int=2))),
			("blob", b"\x01"),
			("blob", bytearray(b"\x01")),
			("blob", memoryview(b"\x01")),
			("blob", array.array("B", [1])),
		],
	)
	def test_cursors_in_every_form_the_column_accepts_still_page(self, events, field, cursor):
		"""sqlite3 binds every buffer (`bytearray`, `memoryview`, `array`) like `bytes`; they were rejected as damaged."""
		after = RqEvent.order_by(field).cursor_paginate(per_page=10, cursor_field=field, after=cursor)
		assert [event.name for event in after.items] == ["n2", "n3", "n4"]
		before = RqEvent.order_by(field).cursor_paginate(per_page=10, cursor_field=field, before=cursor)
		assert [event.name for event in before.items] == ["n0"]

	def test_cursor_of_a_type_with_a_registered_sqlite_adapter_still_pages(self, events):
		"""Only a value sqlite3 cannot bind is damaged; one it adapts (as it does `date`) paged before."""

		class Label:
			def __init__(self, text):
				self.text = text

		def page():
			return RqEvent.order_by("name").cursor_paginate(per_page=10, cursor_field="name", after=Label("n1"))

		with pytest.raises(ValueError, match="Invalid after cursor"):
			page()
		sqlite3.register_adapter(Label, lambda label: label.text)
		try:
			assert [event.name for event in page().items] == ["n2", "n3", "n4"]
		finally:
			del sqlite3.adapters[Label, sqlite3.PrepareProtocol]

		class Conforming(Label):
			def __conform__(self, protocol):
				return self.text

		page = RqEvent.order_by("name").cursor_paginate(per_page=10, cursor_field="name", before=Conforming("n1"))
		assert [event.name for event in page.items] == ["n0"]


# --------------------------------------------------------------------------- regex


class TestRegexLookup:
	def test_invalid_pattern_raises_value_error_when_the_filter_is_built(self, blog):
		"""It surfaced on evaluation as `DatabaseError: user-defined function raised exception`."""
		with pytest.raises(ValueError, match="invalid pattern"):
			RqAuthor.filter(name__regex="(")
		with pytest.raises(ValueError, match="string pattern"):
			RqAuthor.filter(name__regex=None)
		with pytest.raises(ValueError, match="string pattern"):
			RqAuthor.exclude(name__regex=5)

	def test_valid_pattern_and_expression_still_work(self, blog):
		assert names(RqAuthor.filter(name__regex=r"^[ab]")) == ["alice", "bob"]
		assert names(RqAuthor.filter(name__regex=Value("^c"))) == ["carol"]
