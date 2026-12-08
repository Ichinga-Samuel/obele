"""Tests that close the surviving test-gap mutations recorded on the query review page (`docs/review/query.md`).

Each test kills at least one mutant that the rest of the suite let survive; its docstring names the page
and the source line of the mutation record it closes. The models mirror the page's "findings models".
"""

import decimal
import logging

import pytest
from obele import (
	Avg,
	Count,
	Database,
	DecimalField,
	F,
	ForeignKeyField,
	Func,
	IntegerField,
	Max,
	Min,
	Model,
	Q,
	RecordNotFoundError,
	Subquery,
	Sum,
	TextField,
	create_all,
)
from obele.orm.query import Expression

# --------------------------------------------------------------------------- models


class GqAuthor(Model):
	table_name = "gq_authors"
	name = TextField()
	age = IntegerField(column_name="age_years", default=0)


class GqBook(Model):
	table_name = "gq_books"
	title = TextField()
	pages = IntegerField(default=100)
	author = ForeignKeyField(to=GqAuthor, related_name="books")


class GqNote(Model):
	table_name = "gq_notes"
	body = TextField(nullable=True)
	score = IntegerField(nullable=True)
	author = ForeignKeyField(to=GqAuthor, nullable=True, related_name="notes")


class GqMixed(Model):
	table_name = "gq_mixed"
	dayCount = IntegerField(default=0)
	bonus = IntegerField(default=0)


class GqOdd(Model):
	table_name = "gq_odd"
	range = IntegerField(default=0)
	regex = TextField(default="")


class GqPrice(Model):
	table_name = "gq_prices"
	label = TextField()
	price = DecimalField()


class GqRank(Model):
	table_name = "gq_ranks"
	rank = IntegerField()


class GqCode(Model):
	table_name = "gq_codes"
	code = TextField(primary_key=True)
	label = TextField()


class GqItem(Model):
	table_name = "gq_items"
	name = TextField()
	code = ForeignKeyField(to=GqCode, nullable=True, related_name="items")


def seed() -> None:
	"""The page's findings rows: Alice (30), Bob (40), Carol (50); books B1 (100) and B2 (200) by Bob."""
	create_all([GqAuthor, GqBook, GqNote])
	GqAuthor.create(name="Alice", age=30)  # id 1
	bob = GqAuthor.create(name="Bob", age=40)  # id 2
	GqAuthor.create(name="Carol", age=50)  # id 3
	GqBook.create(title="B1", pages=100, author=bob)  # id 1
	GqBook.create(title="B2", pages=200, author=bob)  # id 2


def add_alice_book() -> None:
	"""Give Alice a book, so a relation filter or grouping has a row to exclude or a second group."""
	GqBook.create(title="A1", pages=50, author=GqAuthor.get(name="Alice"))


def names(qs) -> list[str]:
	"""Names of the authors of `qs`, in query order."""
	return [author.name for author in qs.all()]


def ages() -> list[int]:
	"""Every author's age, by id (to show that a refused bulk mutation changed nothing)."""
	return GqAuthor.order_by("id").values_list("age", flat=True).all()


def union_of_alice_and_bob():
	"""A set-operation queryset over two authors."""
	return GqAuthor.filter(name="Alice").union(GqAuthor.filter(name="Bob"))


class StatementLog(logging.Handler):
	def __init__(self) -> None:
		super().__init__(logging.DEBUG)
		self.messages: list[str] = []

	def emit(self, record: logging.LogRecord) -> None:
		self.messages.append(record.getMessage())

	def statements(self) -> list[str]:
		"""The logged SQL statements (messages start with `SQL [<secs>s]:`)."""
		return [m for m in self.messages if m.startswith("SQL")]


@pytest.fixture
def sql_log():
	"""Capture every SQL statement the library logs."""
	Database.configure("file::memory:?cache=shared", log_queries=True)
	handler = StatementLog()
	logger = logging.getLogger("obele")
	logger.addHandler(handler)
	previous = logger.level
	logger.setLevel(logging.DEBUG)
	yield handler
	logger.removeHandler(handler)
	logger.setLevel(previous)


# ------------------------------------------------------------ module tables and expressions


class TestModuleTables:
	def test_left_outer_join_type_is_accepted(self):
		"""query.md L54: `join(..., join_type="left outer")` is whitelisted and keeps parents without children."""
		seed()
		qs = GqAuthor.join("books", join_type="left outer").order_by("id")
		assert "LEFT OUTER JOIN gq_books AS jt0" in qs.as_sql()[0]
		assert names(qs) == ["Alice", "Bob", "Bob", "Carol"]


class TestExpressions:
	def test_bare_expression_cannot_render(self):
		"""query.md L122: the base `Expression.as_sql` raises `NotImplementedError` instead of rendering SQL."""
		seed()

		class Bare(Expression):
			__slots__ = ()

		with pytest.raises(NotImplementedError):
			GqAuthor.annotate(x=Bare()).all()

	def test_field_reference_is_not_an_aggregate(self):
		"""query.md L127: a plain `F()` annotation across a reverse join adds no GROUP BY, so joined rows stay."""
		seed()
		qs = GqAuthor.annotate(t=F("books__title"))
		assert qs.count() == 4
		assert [(a.name, a.t) for a in qs.order_by("id", "t").all()] == [("Alice", None), ("Bob", "B1"), ("Bob", "B2"), ("Carol", None)]

	def test_subtraction_keeps_its_operator_and_operand_order(self):
		"""query.md L131, L143: `F("age") - 10` renders `(age - ?)`, and `100 - F("age")` the reflected form."""
		seed()
		rows = GqAuthor.annotate(d=F("age") - 10, r=100 - F("age")).order_by("id").all()
		assert [(a.d, a.r) for a in rows] == [(20, 70), (30, 60), (40, 50)]

	def test_modulo_operator(self):
		"""query.md L167: `F("age") % 7` renders the `%` operator."""
		seed()
		assert [a.m for a in GqAuthor.annotate(m=F("age") % 7).order_by("id").all()] == [2, 5, 1]

	def test_division_and_reflected_operators(self):
		"""query.md Findings (`Expression` L131-L171): `/`, reflected `/`, and reflected `*` keep operator and order."""
		seed()
		rows = GqAuthor.annotate(h=F("age") / 10, q=600 / F("age"), t=2 * F("age")).order_by("id").all()
		assert [(a.h, a.q, a.t) for a in rows] == [(3, 20, 60), (4, 15, 80), (5, 12, 100)]  # integer division

	def test_aggregate_on_the_right_of_an_operator_groups_per_row(self):
		"""query.md L190: `1 + Count(...)` has its aggregate on the right and still groups by author."""
		seed()
		rows = GqAuthor.annotate(n=1 + Count("books__id")).order_by("id").all()
		assert [(a.name, a.n) for a in rows] == [("Alice", 1), ("Bob", 3), ("Carol", 1)]

	def test_mixed_case_field_names_resolve(self):
		"""query.md L220: `F()` keeps the case of the field path, so a mixed-case field name resolves."""
		GqMixed.create_table()
		GqMixed.create(dayCount=3, bonus=1)
		GqMixed.create(dayCount=1, bonus=2)
		rows = GqMixed.filter(dayCount__gt=F("bonus")).annotate(twice=F("dayCount") * 2).all()
		assert [m.twice for m in rows] == [6]

	def test_function_around_an_aggregate_groups_per_row(self):
		"""query.md L257: `Func("COALESCE", Count(...), 0)` wraps an aggregate, so rows are grouped per author."""
		seed()
		rows = GqAuthor.annotate(n=Func("COALESCE", Count("books__id"), 0)).order_by("id").all()
		assert [(a.name, a.n) for a in rows] == [("Alice", 0), ("Bob", 2), ("Carol", 0)]

	def test_function_arguments_bind_their_parameters(self):
		"""query.md L266: a literal `Func` argument is bound as a parameter of the statement."""
		seed()
		GqNote.create(body="empty", score=None)
		GqNote.create(body="scored", score=5)
		rows = GqNote.annotate(s=Func("COALESCE", F("score"), 7)).order_by("id").all()
		assert [(n.body, n.s) for n in rows] == [("empty", 7), ("scored", 5)]

	def test_avg_min_and_max_render_their_own_functions(self):
		"""query.md L303, L310, L317: the `Avg`, `Min`, and `Max` classes render `AVG`, `MIN`, and `MAX`."""
		seed()
		bob = GqAuthor.annotate(a=Avg("books__pages"), lo=Min("books__pages"), hi=Max("books__pages")).get(name="Bob")
		assert (bob.a, bob.lo, bob.hi) == (150.0, 100, 200)


# ------------------------------------------------------------------ Subquery


class TestSubquery:
	def test_field_argument_selects_that_column(self):
		"""query.md L328, L337: `Subquery(qs, field="author")` selects the book's author, not the book's primary key."""
		seed()
		author_of_b1 = Subquery(GqBook.filter(title="B1"), field="author")  # book 1, written by author 2
		assert names(GqAuthor.filter(id__in=author_of_b1)) == ["Bob"]

	def test_relation_column_leaves_the_wrapped_queryset_unjoined(self):
		"""query.md L336: compiling a subquery whose column crosses a relation adds the join to a clone only."""
		seed()
		books = GqBook.filter(pages__gte=200)
		before = books.as_sql()
		assert names(GqAuthor.filter(name__in=Subquery(books, field="author__name"))) == ["Bob"]
		assert books.as_sql() == before and "JOIN" not in before[0]

	def test_multi_field_projection_selects_the_primary_key(self):
		"""query.md L340: a subquery over a two-field projection selects the primary key, not the first field."""
		seed()
		book_ids = Subquery(GqBook.values_list("author", "title"))  # books 1 and 2, both by author 2
		assert names(GqAuthor.filter(id__in=book_ids).order_by("id")) == ["Alice", "Bob"]

	def test_subquery_over_a_set_operation(self):
		"""query.md L341: a subquery over `union()` selects one column of the compound result."""
		seed()
		combined = GqAuthor.filter(name="Alice").union(GqAuthor.filter(name="Carol"))
		assert names(GqAuthor.filter(id__in=Subquery(combined)).order_by("id")) == ["Alice", "Carol"]
		assert names(GqAuthor.filter(age__in=Subquery(combined, field="age")).order_by("id")) == ["Alice", "Carol"]

	def test_set_operation_subquery_rejects_relation_paths(self):
		"""query.md L343: a set-operation subquery over a relation path raises the `ValueError`."""
		seed()
		combined = GqBook.filter(title="B1").union(GqBook.filter(title="B2"))
		with pytest.raises(ValueError, match="only a direct model field"):
			GqAuthor.filter(name__in=Subquery(combined, field="author__name"))

	def test_subquery_selects_an_annotation_alias(self):
		"""query.md L347: `Subquery(qs, field=<annotation alias>)` selects the annotation's values."""
		seed()
		book_counts = Subquery(GqAuthor.annotate(n=Count("books__id")), field="n")  # 0, 2, 0
		assert names(GqAuthor.filter(id__in=book_counts)) == ["Bob"]

	def test_annotated_queryset_subquery_selects_one_column(self):
		"""query.md L355, L798: a subquery over an annotated queryset without `having()` selects only its column."""
		seed()
		annotated = GqAuthor.annotate(n=Count("books__id"), d=F("age") * 2).filter(age__gte=40)
		assert names(GqAuthor.filter(id__in=Subquery(annotated)).order_by("id")) == ["Bob", "Carol"]


# ----------------------------------------------------------- QuerySet protocols


class TestQuerySetProtocols:
	def test_distinct_removes_parents_repeated_by_a_join(self):
		"""query.md L430: the default select list is `<table>.*`, so `distinct()` collapses a reverse-join filter."""
		seed()
		qs = GqAuthor.filter(books__title__startswith="B").distinct()
		assert qs.count() == 1
		assert names(qs) == ["Bob"]

	def test_for_loop_fills_the_prefetch_cache(self, sql_log):
		"""query.md L447: iterating a prefetched queryset with `for` prefetches, so the managers run no query."""
		seed()
		authors = [author for author in GqAuthor.prefetch_related("books").order_by("id")]
		sql_log.messages.clear()
		assert [sorted(b.title for b in a.books.all()) for a in authors] == [[], ["B1", "B2"], []]
		assert sql_log.statements() == []

	async def test_async_for_fills_the_prefetch_cache(self, sql_log):
		"""query.md L453: `async for` over a prefetched queryset prefetches, so the managers run no query."""
		seed()
		authors = [author async for author in GqAuthor.prefetch_related("books").order_by("id")]
		sql_log.messages.clear()
		assert [sorted(b.title for b in a.books.all()) for a in authors] == [[], ["B1", "B2"], []]
		assert sql_log.statements() == []

	def test_truthiness_is_existence(self):
		"""query.md L470: a queryset is truthy exactly when a row matches."""
		seed()
		assert GqAuthor.filter(name="Alice")
		assert not GqAuthor.filter(name="nobody")

	def test_slicing_with_a_step_is_rejected(self):
		"""query.md L475: `qs[::2]` raises `ValueError` instead of ignoring the step."""
		seed()
		with pytest.raises(ValueError, match="step"):
			GqAuthor.order_by("id")[::2]

	def test_slicing_an_offset_queryset_adds_the_offsets(self):
		"""query.md L484: `offset(1)[1:3]` skips two rows (`OFFSET 2`)."""
		seed()
		window = GqAuthor.order_by("id").offset(1)[1:3]
		assert window.as_sql()[0].endswith(" LIMIT 2 OFFSET 2")
		assert names(window) == ["Carol"]

	def test_slice_stop_never_widens_an_existing_limit(self):
		"""query.md L488: `limit(2)[0:5]` keeps `LIMIT 2`."""
		seed()
		window = GqAuthor.order_by("id").limit(2)[0:5]
		assert window.as_sql()[0].endswith(" LIMIT 2")
		assert names(window) == ["Alice", "Bob"]

	def test_indexing_an_offset_queryset(self):
		"""query.md L495: `offset(1)[0]` is the second row."""
		seed()
		skipped = GqAuthor.order_by("id").offset(1)
		assert (skipped[0].name, skipped[1].name) == ("Bob", "Carol")

	def test_repr_shows_the_sql_and_its_params(self):
		"""query.md L508: the repr shows the built SQL and then its parameters."""
		seed()
		text = repr(GqAuthor.filter(name="Alice"))
		assert text == "<QuerySet sql='SELECT gq_authors.* FROM gq_authors WHERE (gq_authors.name = ?)' params=['Alice']>"


# --------------------------------------------------------------------- _clone


class TestClone:
	def test_order_by_on_a_derived_queryset_leaves_the_parent(self):
		"""query.md L515: `order_by` on a derived queryset leaves the parent's ordering unchanged."""
		seed()
		parent = GqAuthor.order_by("-age")
		before = parent.as_sql()
		parent.order_by("name")
		assert parent.as_sql() == before
		assert names(parent) == ["Carol", "Bob", "Alice"]

	def test_select_related_on_a_derived_queryset_leaves_the_parent(self):
		"""query.md L520: `select_related` on a derived queryset adds no joined columns to the parent."""
		seed()
		parent = GqBook.filter(pages__gte=100)
		before = parent.as_sql()
		parent.select_related("author")
		assert parent.as_sql() == before
		assert [b.title for b in parent.order_by("id").all()] == ["B1", "B2"]

	def test_annotate_on_a_derived_queryset_leaves_the_parent(self):
		"""query.md L522: `annotate` on a derived queryset leaves the parent without the annotation."""
		seed()
		parent = GqAuthor.filter(age__gte=30)
		before = parent.as_sql()
		parent.annotate(n=Count("books__id"))
		assert parent.as_sql() == before
		assert parent.count() == 3

	def test_group_by_on_a_derived_queryset_leaves_the_parent(self):
		"""query.md L524: `group_by` on a derived queryset leaves the parent ungrouped."""
		seed()
		parent = GqBook.filter(pages__gte=100)
		before = parent.as_sql()
		parent.group_by("author")
		assert parent.as_sql() == before
		assert parent.count() == 2

	def test_having_on_a_derived_queryset_leaves_the_parent(self):
		"""query.md L525: `having` on a derived queryset leaves the parent without the HAVING condition."""
		seed()
		parent = GqAuthor.annotate(n=Count("books__id"))
		before = parent.as_sql()
		parent.having(n__gte=1)
		assert parent.as_sql() == before
		assert parent.count() == 3

	def test_two_field_values_list_survives_chaining(self):
		"""query.md L527: `values_list("a", "b")` followed by a chaining call still returns tuples."""
		seed()
		assert GqAuthor.values_list("name", "age").order_by("id").first() == ("Alice", 30)


# ------------------------------------------------------------ chaining methods


class TestChaining:
	def test_filter_rejects_non_q_positional_arguments(self):
		"""query.md L548: a dict passed positionally to `filter()` raises the `TypeError`."""
		seed()
		with pytest.raises(TypeError, match="positional arguments must be Q objects"):
			GqAuthor.filter({"name": "Alice"})

	def test_order_by_an_annotation_alias(self):
		"""query.md L592: `order_by("-n")` orders by the annotation alias."""
		seed()
		rows = GqAuthor.annotate(n=Count("books__id")).order_by("-n", "id").all()
		assert [(a.name, a.n) for a in rows] == [("Bob", 2), ("Alice", 0), ("Carol", 0)]

	def test_order_combined_rows_by_a_result_column_name(self):
		"""query.md L587: after `union()`, `order_by` accepts result-column names that are not field paths."""
		seed()
		add_alice_book()
		joined = GqBook.select_related("author")
		combined = joined.filter(title="B1").union(joined.filter(title="A1"))
		assert [b.title for b in combined.order_by("author__age_years").all()] == ["A1", "B1"]
		assert [b.title for b in combined.order_by("-author__age_years").all()] == ["B1", "A1"]

	def test_order_after_a_set_operation_validates_the_name(self):
		"""query.md L589: an order name after a set operation must be an identifier (injection barrier)."""
		seed()
		with pytest.raises(ValueError, match="order field must be a valid SQLite identifier"):
			union_of_alice_and_bob().order_by("name; DROP TABLE gq_books")
		assert GqBook.count() == 2

	def test_flat_values_list_needs_exactly_one_field(self):
		"""query.md L634: `values_list("a", "b", flat=True)` raises `ValueError`."""
		with pytest.raises(ValueError, match="flat=True requires exactly one field"):
			GqAuthor.values_list("name", "age", flat=True)

	def test_select_related_rejects_nested_paths(self):
		"""query.md L674: `select_related("a__b")` raises the direct-foreign-key `ValueError`."""
		with pytest.raises(ValueError, match="only direct foreign keys"):
			GqBook.select_related("author__books")

	def test_select_related_rejects_fields_that_are_not_foreign_keys(self):
		"""query.md L677: `select_related()` of a plain field or a reverse relation raises `ValueError`."""
		seed()
		with pytest.raises(ValueError, match="'title' is not a ForeignKeyField"):
			GqBook.select_related("title")
		with pytest.raises(ValueError, match="'books' is not a ForeignKeyField"):
			GqAuthor.select_related("books")

	def test_select_related_keeps_rows_with_a_null_foreign_key(self):
		"""query.md L679: `select_related()` LEFT-joins, so a row whose foreign key is NULL is kept."""
		seed()
		GqNote.create(body="orphan")
		GqNote.create(body="owned", author=GqAuthor.get(name="Bob"))
		notes = GqNote.select_related("author").order_by("id").all()
		assert [n.body for n in notes] == ["orphan", "owned"]
		assert notes[1].author.name == "Bob"

	def test_chained_prefetch_related_calls_accumulate(self, sql_log):
		"""query.md L701: a second `prefetch_related()` call keeps the first call's relations; repeats run once."""
		seed()
		GqNote.create(body="note", author=GqAuthor.get(name="Bob"))
		sql_log.messages.clear()
		authors = GqAuthor.prefetch_related("books", "books").prefetch_related("notes").order_by("id").all()
		assert len(sql_log.statements()) == 3  # authors, books once, notes
		sql_log.messages.clear()
		loaded = [(sorted(b.title for b in a.books.all()), [n.body for n in a.notes.all()]) for a in authors]
		assert loaded == [([], []), (["B1", "B2"], ["note"]), ([], [])]
		assert sql_log.statements() == []

	def test_annotation_aliases_must_be_identifiers(self):
		"""query.md L713: an annotation alias that is not an identifier raises `ValueError` (injection barrier)."""
		with pytest.raises(ValueError, match="annotation alias must be a valid SQLite identifier"):
			GqAuthor.annotate(**{"n FROM gq_authors; --": Count("books__id")})

	def test_annotate_accepts_literals_and_field_names(self):
		"""query.md L716: `annotate()` coerces a plain value and a field-name string into expressions."""
		seed()
		alice = GqAuthor.annotate(one=1, years="age").get(name="Alice")
		assert (alice.one, alice.years) == (1, 30)

	def test_group_by_across_a_relation(self):
		"""query.md L724: `group_by("author__name")` resolves the relation path."""
		seed()
		add_alice_book()
		per_author = GqBook.annotate(total=Sum("pages")).group_by("author__name").order_by("author__name")
		assert [(b.author, b.total) for b in per_author.all()] == [(1, 50), (2, 300)]


class TestSetOperationGuards:
	def test_values_after_a_set_operation(self):
		"""query.md L621: `values()`/`values_list()` after `union()` raise `ValueError`."""
		seed()
		with pytest.raises(ValueError, match=r"values\(\) is not supported after a set operation"):
			union_of_alice_and_bob().values("name")
		with pytest.raises(ValueError, match=r"values_list\(\) is not supported after a set operation"):
			union_of_alice_and_bob().values_list("name")

	def test_only_and_defer_after_a_set_operation(self):
		"""query.md L640: `only()`/`defer()` after `union()` raise `ValueError`."""
		seed()
		with pytest.raises(ValueError, match=r"only\(\) is not supported after a set operation"):
			union_of_alice_and_bob().only("name")
		with pytest.raises(ValueError, match=r"defer\(\) is not supported after a set operation"):
			union_of_alice_and_bob().defer("name")

	def test_join_after_a_set_operation(self):
		"""query.md L664: `join()` after `union()` raises instead of dropping the join."""
		seed()
		with pytest.raises(ValueError, match=r"join\(\) is not supported after a set operation"):
			union_of_alice_and_bob().join("books")

	def test_select_related_after_a_set_operation(self):
		"""query.md L671: `select_related()` after `union()` raises `ValueError`."""
		seed()
		combined = GqBook.filter(title="B1").union(GqBook.filter(title="B2"))
		with pytest.raises(ValueError, match=r"select_related\(\) is not supported after a set operation"):
			combined.select_related("author")

	def test_prefetch_related_after_a_set_operation(self):
		"""query.md L695: `prefetch_related()` after `union()` raises `ValueError`."""
		seed()
		with pytest.raises(ValueError, match=r"prefetch_related\(\) is not supported after a set operation"):
			union_of_alice_and_bob().prefetch_related("books")

	def test_annotate_after_a_set_operation(self):
		"""query.md L709: `annotate()` after `union()` raises `ValueError`."""
		seed()
		with pytest.raises(ValueError, match=r"annotate\(\) is not supported after a set operation"):
			union_of_alice_and_bob().annotate(n=Count("books__id"))

	def test_update_and_delete_after_a_set_operation(self):
		"""query.md L1142: `delete()`/`update()` after `union()` raise instead of changing every row."""
		seed()
		with pytest.raises(ValueError, match=r"delete\(\) is not supported after a set operation"):
			union_of_alice_and_bob().delete()
		with pytest.raises(ValueError, match=r"update\(\) is not supported after a set operation"):
			union_of_alice_and_bob().update(age=1)
		assert ages() == [30, 40, 50]


# ------------------------------------------------------------ set operations


class TestSetOperations:
	def test_values_survive_a_set_operation(self):
		"""query.md L749: a set operation over `values()` querysets returns dicts."""
		seed()
		combined = GqAuthor.filter(name="Alice").values("name").union(GqAuthor.filter(name="Bob").values("name"))
		assert combined.order_by("name").all() == [{"name": "Alice"}, {"name": "Bob"}]

	def test_values_list_tuples_survive_a_set_operation(self):
		"""query.md L750: a set operation over two-field `values_list()` querysets returns tuples."""
		seed()
		left, right = (GqAuthor.filter(name=n).values_list("name", "age") for n in ("Alice", "Bob"))
		assert left.union(right).order_by("name").all() == [("Alice", 30), ("Bob", 40)]

	def test_flat_values_list_survives_a_set_operation(self):
		"""query.md L751: a set operation over flat `values_list()` querysets returns bare values."""
		seed()
		left, right = (GqAuthor.filter(name=n).values_list("name", flat=True) for n in ("Alice", "Bob"))
		assert left.union(right).order_by("name").all() == ["Alice", "Bob"]

	def test_select_related_survives_a_set_operation(self):
		"""query.md L753: combined `select_related()` querysets still hydrate the relation."""
		seed()
		joined = GqBook.select_related("author")
		rows = joined.filter(title="B1").union(joined.filter(title="B2")).order_by("title").all()
		assert [(b.title, b.author.name) for b in rows] == [("B1", "Bob"), ("B2", "Bob")]

	def test_ordered_operand_without_a_limit(self):
		"""query.md L765 (`or self._order_fields`): an ordered operand is wrapped, so the compound is valid SQL."""
		seed()
		combined = GqAuthor.order_by("age").union(GqAuthor.filter(name="Bob"))
		assert sorted(names(combined)) == ["Alice", "Bob", "Carol"]

	def test_limited_operand_without_ordering(self):
		"""query.md L765 (`or self._limit_val is not None`): a limited operand is wrapped and keeps its limit."""
		seed()
		combined = GqAuthor.filter(age__gte=40).limit(1).union(GqAuthor.filter(name="Alice"))
		assert combined.count() == 2

	def test_offset_operand_without_ordering(self):
		"""query.md L765 (`or self._offset_val is not None`): an offset operand is wrapped and keeps its offset."""
		seed()
		combined = GqAuthor.filter(age__gte=40).offset(1).union(GqAuthor.filter(name="Alice"))
		assert combined.count() == 2

	def test_get_without_arguments_after_a_set_operation(self):
		"""query.md L976: `get()` with no lookups works on a set-operation queryset."""
		seed()
		combined = GqAuthor.filter(name="Alice").union(GqAuthor.filter(name="nobody"))
		assert combined.get().name == "Alice"

	def test_aggregate_after_a_set_operation_rejects_relation_paths(self):
		"""query.md L1089: `aggregate()` over a relation path after `union()` raises the `ValueError`."""
		seed()
		with pytest.raises(ValueError, match="direct model fields only"):
			union_of_alice_and_bob().aggregate("SUM", "books__pages")


# ------------------------------------------------------------ SELECT assembly


class TestSelectAssembly:
	def test_values_rejects_unknown_names(self):
		"""query.md L778: `values()` with a name that is neither a field nor an annotation raises `ValueError`."""
		seed()
		with pytest.raises(ValueError, match="Unknown field or annotation 'nope'"):
			GqAuthor.values("name", "nope").all()

	def test_annotation_does_not_group_an_aggregate_over_a_relation(self):
		"""query.md L812: `aggregate()` on an aggregate-annotated queryset adds no GROUP BY to its inner select."""
		seed()
		assert GqAuthor.aggregate("SUM", "books__pages") == 300
		assert GqAuthor.annotate(n=Count("books__id")).aggregate("SUM", "books__pages") == 300

	def test_where_parameters_precede_having_parameters(self):
		"""query.md L819: WHERE parameters are bound before HAVING parameters."""
		seed()
		qs = GqAuthor.filter(age__gte=35).annotate(n=Count("books__id")).having(n__gte=1)
		assert names(qs) == ["Bob"]

	def test_offset_window_keeps_its_ordering_under_aggregate(self):
		"""query.md L835: an offset-only window keeps its ORDER BY when it is wrapped by `aggregate()`/`count()`."""
		GqRank.create_table()
		GqRank.bulk_create([{"rank": rank} for rank in range(10)])
		window = GqRank.order_by("-rank").offset(8)
		assert window.aggregate("SUM", "rank") == 1  # ranks 1 and 0
		assert window.count() == 2

	def test_explain_indents_by_plan_depth(self):
		"""query.md L851: `explain()` indents each plan row two spaces per level below the virtual root."""
		seed()
		qs = GqAuthor.filter(name="Alice").union(GqAuthor.filter(name="Bob"))
		sql, params = qs.as_sql()
		rows = Database.fetchall(f"EXPLAIN QUERY PLAN {sql}", params)
		level = {0: 0}
		expected = []
		for row in rows:
			level[row["id"]] = level[row["parent"]] + 1
			expected.append("  " * level[row["id"]] + row["detail"])
		assert max(level.values()) >= 2  # the compound query has nested steps
		assert qs.explain().split("\n") == expected


# ------------------------------------------------------------ row conversion


class TestRowConversion:
	def test_null_foreign_key_leaves_the_relation_none(self):
		"""query.md L885: `select_related()` over a NULL foreign key leaves the relation `None`, not an empty instance."""
		seed()
		GqNote.create(body="orphan")
		(note,) = GqNote.select_related("author").all()
		assert note.author is None

	def test_projections_include_annotation_aliases(self):
		"""query.md L902: `values()`/`values_list()` return the value of an annotation alias."""
		seed()
		counted = GqAuthor.annotate(n=Count("books__id")).order_by("id")
		assert counted.values("name", "n").all() == [{"name": "Alice", "n": 0}, {"name": "Bob", "n": 2}, {"name": "Carol", "n": 0}]
		assert counted.values_list("n", flat=True).all() == [0, 2, 0]

	def test_projected_null_values_stay_none(self):
		"""query.md L909: a NULL in a projection is returned as `None` without calling the field's `from_db`."""
		seed()
		GqNote.create(body=None, score=None)
		assert GqNote.values_list("body", flat=True).all() == [None]
		assert GqNote.values("score").all() == [{"score": None}]


# ------------------------------------------------------------ evaluation


class TestEvaluation:
	def test_last_reverses_a_descending_ordering(self):
		"""query.md L970: `last()` on a descending ordering returns the row with the smallest value."""
		seed()
		assert GqAuthor.order_by("-age").last().name == "Alice"

	async def test_aiterator_rejects_a_zero_chunk_size(self):
		"""query.md L1054: `aiterator(chunk_size=0)` raises `ValueError` on the first `__anext__()`."""
		seed()
		stream = GqAuthor.filter().aiterator(chunk_size=0)
		with pytest.raises(ValueError, match="chunk_size must be >= 1"):
			await stream.__anext__()

	def test_aggregate_names_are_case_insensitive(self):
		"""query.md L1081: `aggregate("sum", ...)` is upper-cased before the whitelist check."""
		seed()
		assert GqAuthor.aggregate("sum", "age") == 120
		assert GqAuthor.aggregate("max", "age") == 50

	def test_aggregate_rejects_unlisted_functions(self):
		"""query.md L1082: the aggregate whitelist keeps arbitrary `func` text out of the SQL (injection barrier)."""
		seed()
		for func in ("total", "count(*) + (select count(*) from gq_books) + count"):
			with pytest.raises(ValueError, match="Unsupported aggregate function"):
				GqAuthor.aggregate(func, "age")

	def test_aggregate_leaves_annotations_out_without_having(self):
		"""query.md L1095: `aggregate()` on an annotated queryset without `having()` does not compile the annotations."""
		seed()
		assert GqAuthor.annotate(t=F("books__title")).aggregate("SUM", "age") == 120

	def test_prefetch_skips_parents_without_a_key(self, sql_log):
		"""query.md L1128, L1129: parents whose primary key is NULL get no child query and no prefetch cache."""
		create_all([GqCode, GqItem])
		Database.execute("INSERT INTO gq_codes (code, label) VALUES (NULL, 'keyless')")
		GqItem.create(name="orphan")
		sql_log.messages.clear()
		(parent,) = GqCode.prefetch_related("items").all()
		assert parent.pk is None and parent.label == "keyless"
		assert [s for s in sql_log.statements() if "gq_items" in s] == []
		with pytest.raises(RecordNotFoundError, match="unsaved instance"):
			parent.items.all()


# ------------------------------------------------------------ bulk mutation


class TestBulkMutation:
	def test_offset_querysets_cannot_update_or_delete(self):
		"""query.md L1143: `update()`/`delete()` on an offset-only queryset raise instead of touching every row."""
		seed()
		window = GqAuthor.order_by("id").offset(1)
		with pytest.raises(ValueError, match=r"update\(\) does not support limit\(\) or offset\(\)"):
			window.update(age=0)
		with pytest.raises(ValueError, match=r"delete\(\) does not support limit\(\) or offset\(\)"):
			window.delete()
		assert ages() == [30, 40, 50]

	def test_grouped_querysets_cannot_update_or_delete(self):
		"""query.md L1145: `update()`/`delete()` after `having()` or `group_by()` raise instead of dropping them."""
		seed()
		with pytest.raises(ValueError, match=r"delete\(\) does not support group_by\(\) or having\(\)"):
			GqAuthor.annotate(n=Count("books__id")).having(n__gte=1).delete()
		with pytest.raises(ValueError, match=r"update\(\) does not support group_by\(\) or having\(\)"):
			GqAuthor.group_by("name").update(age=0)
		assert ages() == [30, 40, 50]

	def test_joined_filters_cannot_update_or_delete(self):
		"""query.md L1147: `update()`/`delete()` with a filter across a relation raise the `ValueError`."""
		seed()
		with pytest.raises(ValueError, match=r"delete\(\) does not support joined filters"):
			GqAuthor.filter(books__title="B1").delete()
		with pytest.raises(ValueError, match=r"update\(\) does not support joined filters"):
			GqBook.filter(author__name="Bob").update(pages=1)
		assert ages() == [30, 40, 50]
		assert GqBook.order_by("id").values_list("pages", flat=True).all() == [100, 200]

	def test_update_requires_a_field(self):
		"""query.md L1159: `update()` with no keywords raises `ValueError`."""
		seed()
		with pytest.raises(ValueError, match="update\\(\\) requires at least one field"):
			GqAuthor.filter(name="Alice").update()


# ------------------------------------------------------------ condition compilation


class TestCompilation:
	def test_fields_named_like_lookups(self):
		"""query.md L1203: a single-component key that names a lookup (`range`, `regex`) is a field, not a lookup."""
		GqOdd.create_table()
		GqOdd.create(range=1, regex="a")
		GqOdd.create(range=2, regex="b")
		assert GqOdd.filter(range=1).values_list("regex", flat=True).all() == ["a"]
		assert GqOdd.filter(regex="b").values_list("range", flat=True).all() == [2]

	def test_empty_q_matches_every_row(self):
		"""query.md L1221: an empty `Q()` compiles to `1=1`."""
		seed()
		assert GqAuthor.filter(Q()).count() == 3
		assert names(GqAuthor.filter(Q() & Q(name="Bob"))) == ["Bob"]

	def test_queryset_as_a_comparison_value(self):
		"""query.md L1243: a `QuerySet` passed as a comparison value becomes a scalar subquery."""
		seed()
		b1_pages = GqBook.filter(title="B1").values_list("pages")
		assert GqBook.filter(pages__gt=b1_pages).values_list("title", flat=True).all() == ["B2"]

	def test_queryset_as_an_expression_operand(self):
		"""query.md L1259: a `QuerySet` in `annotate()` or arithmetic becomes a scalar subquery."""
		seed()
		b2_pages = GqBook.filter(title="B2").values_list("pages")
		alice = GqAuthor.annotate(total=b2_pages, more=F("age") + b2_pages).get(name="Alice")
		assert (alice.total, alice.more) == (200, 230)

	def test_field_name_strings_become_column_references(self):
		"""query.md L1264: a string naming a field is coerced to that column, not to a text constant."""
		seed()
		upper = GqAuthor.annotate(u=Func("UPPER", "name")).order_by("id")
		assert upper.values_list("u", flat=True).all() == ["ALICE", "BOB", "CAROL"]

	def test_unknown_field_names_raise_value_error(self):
		"""query.md L1287: an unknown field raises the `ValueError` naming the path."""
		seed()
		with pytest.raises(ValueError, match="Unknown field path 'nope' for GqAuthor"):
			GqAuthor.filter(nope=1)
		with pytest.raises(ValueError, match="Unknown field path 'books__nope' for GqAuthor"):
			GqAuthor.filter(books__nope=1)

	def test_two_hop_relation_paths(self):
		"""query.md L1315: `author__books__title` joins the author first, then the author's books."""
		seed()
		add_alice_book()
		siblings = GqBook.filter(author__books__title="B2").order_by("id")
		assert [b.title for b in siblings.all()] == ["B1", "B2"]

	def test_distinct_joins_get_distinct_aliases(self):
		"""query.md L1320: two joins in one query are aliased `jt0` and `jt1`."""
		seed()
		GqNote.create(body="note", author=GqAuthor.get(name="Bob"))
		qs = GqAuthor.filter(books__title="B1", notes__body="note")
		sql = qs.as_sql()[0]
		assert "LEFT JOIN gq_books AS jt0" in sql and "LEFT JOIN gq_notes AS jt1" in sql
		assert names(qs) == ["Bob"]

	def test_joining_an_unknown_relation(self):
		"""query.md L1331: `join()` of an unknown relation raises `ValueError`."""
		seed()
		with pytest.raises(ValueError, match="'nope' is not a joinable relation on GqBook"):
			GqBook.join("nope")

	def test_joining_the_same_path_twice_after_an_upgrade(self):
		"""query.md L1304: after a LEFT join is upgraded to INNER, a second `join()` of the path reuses it."""
		seed()
		qs = GqBook.filter(author__name="Bob").join("author").join("author")
		sql = qs.as_sql()[0]
		assert sql.count(" JOIN ") == 1 and "INNER JOIN gq_authors AS jt0" in sql
		assert [b.title for b in qs.order_by("id").all()] == ["B1", "B2"]


# ------------------------------------------------------------ lookup compilers


class TestLookupCompilers:
	def test_like_escape_makes_percent_literal(self):
		"""query.md L1359: `ESCAPE '\\'` makes an escaped `%` in an `i*` lookup match only a literal `%`."""
		seed()
		GqAuthor.create(name="50% off")
		GqAuthor.create(name="500 off")
		assert names(GqAuthor.filter(name__icontains="%")) == ["50% off"]
		assert names(GqAuthor.filter(name__istartswith="50%")) == ["50% off"]

	def test_bare_string_is_one_membership_value(self):
		"""query.md L1373: a bare string passed to `__in` is one value, not a sequence of characters."""
		seed()
		GqAuthor.create(name="A")
		assert names(GqAuthor.filter(name__in="Alice")) == ["Alice"]
		assert names(GqAuthor.filter(name__not_in="Alice").order_by("id")) == ["Bob", "Carol", "A"]

	def test_between_rejects_malformed_bounds(self):
		"""query.md L1403: a `between` value that is not a 2-element list or tuple raises the `ValueError`."""
		seed()
		for bad in ((30, 40, 50), 30, "ab"):
			with pytest.raises(ValueError, match="'between' lookup requires a 2-element tuple/list"):
				GqAuthor.filter(age__between=bad)

	def test_between_converts_bounds_with_the_field(self):
		"""query.md L1406: `between` bounds go through the field's `to_db` (a `Decimal` is stored as text)."""
		GqPrice.create_table()
		for label, price in (("low", "1.50"), ("mid", "2.00"), ("high", "3.00")):
			GqPrice.create(label=label, price=decimal.Decimal(price))
		in_range = GqPrice.filter(price__between=(decimal.Decimal("1.75"), decimal.Decimal("2.50")))
		assert in_range.values_list("label", flat=True).all() == ["mid"]
