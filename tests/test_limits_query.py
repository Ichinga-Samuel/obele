"""NULL-safe negation and lookups, and `in`/`not_in` lists beyond SQLite's variable limit."""

import random
import time

import pytest
from obele import Database, F, Field, ForeignKeyField, IntegerField, Model, Q, RealField, TextField, create_all
from obele.orm import query as query_module

# --------------------------------------------------------------------------- models


class LqRow(Model):
	table_name = "lq_rows"
	a = IntegerField(nullable=True)
	b = IntegerField(nullable=True)
	c = TextField(nullable=True)
	flag = IntegerField(default=0)


class LqAuthor(Model):
	table_name = "lq_authors"
	name = TextField()


class LqPost(Model):
	table_name = "lq_posts"
	author = ForeignKeyField(to=LqAuthor, related_name="lq_posts", nullable=True, on_delete="SET NULL")
	title = TextField()


class LqIndexed(Model):
	table_name = "lq_indexed"
	balance = IntegerField(index=True, nullable=True)


class _NumericField(Field):
	"""A column with NUMERIC affinity whose values are bound unconverted."""

	sql_type = "NUMERIC"


class LqMixed(Model):
	"""One column per affinity; rows hold deliberately mixed storage classes."""

	table_name = "lq_mixed"
	i = IntegerField(nullable=True)
	r = RealField(nullable=True)
	t = TextField(nullable=True)
	n = _NumericField(nullable=True)


def ids(qs):
	return set(qs.values_list("id", flat=True).all())


# --------------------------------------------------------------------------- A: reference semantics


def _atom_true(row, column, lookup, value):
	"""Whether `column__lookup=value` is TRUE for `row` (NULL-safe semantics)."""
	v = row[column]
	if lookup == "exact":
		return v is None if value is None else v is not None and v == value
	if lookup == "ne":
		return v is not None if value is None else v != value
	if lookup in ("in", "not_in"):
		inside = (v is None and None in value) or (v is not None and v in [x for x in value if x is not None])
		return inside if lookup == "in" else not inside
	if v is None:
		return False
	return {"gt": v > value, "gte": v >= value, "lt": v < value, "lte": v <= value}[lookup]


class _Node:
	"""A random condition tree evaluable both as a `Q` and in Python."""

	def __init__(self, kind, children=(), atoms=()):
		self.kind = kind  # "atoms" (a Q with keyword lookups), "and", "or", "not"
		self.children = list(children)
		self.atoms = list(atoms)

	def to_q(self, rng):
		if self.kind == "atoms":
			return Q(
				**{f"{col}__{lookup}": _container(rng, value) if lookup in ("in", "not_in") else value for col, lookup, value in self.atoms}
			)
		if self.kind == "not":
			return ~self.children[0].to_q(rng)
		first, second = (child.to_q(rng) for child in self.children)
		return first & second if self.kind == "and" else first | second

	def holds(self, row):
		if self.kind == "atoms":
			return all(_atom_true(row, *atom) for atom in self.atoms)
		if self.kind == "not":
			return not self.children[0].holds(row)
		first, second = (child.holds(row) for child in self.children)
		return (first and second) if self.kind == "and" else (first or second)


def _container(rng, values):
	"""Present a list of lookup values as a list, tuple, set, or generator."""
	kind = rng.randrange(4)
	if kind == 0:
		return list(values)
	if kind == 1:
		return tuple(values)
	if kind == 2:
		return set(values)
	return (value for value in values)


_DOMAINS = {"a": [0, 1, 2, 3, 4], "b": [0, 1, 2, 3, 4], "c": ["x", "y", "z"]}
_LOOKUPS = ["exact", "ne", "in", "not_in", "gt", "gte", "lt", "lte"]


def _random_atom(rng, column):
	lookup = rng.choice(_LOOKUPS)
	domain = _DOMAINS[column]
	if lookup in ("in", "not_in"):
		values = list(dict.fromkeys(rng.choice([*domain, None]) for _ in range(rng.randrange(4))))
		return column, lookup, values
	if lookup in ("exact", "ne"):
		return column, lookup, rng.choice([*domain, None])
	return column, lookup, rng.choice(domain)


def _random_node(rng, depth):
	if depth == 0 or rng.random() < 0.3:
		columns = rng.sample(sorted(_DOMAINS), rng.randint(1, 2))
		return _Node("atoms", atoms=[_random_atom(rng, column) for column in columns])
	kind = rng.choice(["and", "or", "not", "not"])
	if kind == "not":
		return _Node("not", [_random_node(rng, depth - 1)])
	return _Node(kind, [_random_node(rng, depth - 1), _random_node(rng, depth - 1)])


@pytest.fixture
def rows():
	"""Sixty rows whose `a`, `b`, and `c` are random and often NULL."""
	create_all([LqRow])
	rng = random.Random(1234)
	data = {}
	for _ in range(60):
		values = {
			"a": rng.choice([*_DOMAINS["a"], None, None]),
			"b": rng.choice([*_DOMAINS["b"], None, None]),
			"c": rng.choice([*_DOMAINS["c"], None]),
		}
		data[LqRow.create(**values).id] = values
	return data


class TestNullSafeDifferential:
	def test_random_filters_and_excludes_match_python(self, rows):
		rng = random.Random(42)
		everything = set(rows)
		mismatches = []
		for _ in range(500):
			node = _random_node(rng, 3)
			expected = {pk for pk, row in rows.items() if node.holds(row)}
			other = _random_node(rng, 1)
			expected_other = {pk for pk, row in rows.items() if other.holds(row)}
			checks = {
				"filter": (ids(LqRow.filter(node.to_q(rng))), expected),
				"exclude": (ids(LqRow.exclude(node.to_q(rng))), everything - expected),
				"filter ~": (ids(LqRow.filter(~node.to_q(rng))), everything - expected),
				"filter ~~": (ids(LqRow.filter(~~node.to_q(rng))), expected),
				"exclude ~": (ids(LqRow.exclude(~node.to_q(rng))), expected),
				"filter.exclude": (ids(LqRow.filter(node.to_q(rng)).exclude(other.to_q(rng))), expected - expected_other),
				"nested ~ in |": (ids(LqRow.filter(~node.to_q(rng) | other.to_q(rng))), (everything - expected) | expected_other),
			}
			for label, (got, want) in checks.items():
				if got != want:
					mismatches.append((label, node.to_q(rng), sorted(got ^ want)))
		assert mismatches == []

	def test_exclude_with_keyword_lookups_matches_python(self, rows):
		rng = random.Random(7)
		for _ in range(200):
			atoms = [_random_atom(rng, column) for column in rng.sample(sorted(_DOMAINS), rng.randint(1, 3))]
			kwargs = {f"{col}__{lookup}": value for col, lookup, value in atoms}
			expected = {pk for pk, row in rows.items() if not all(_atom_true(row, *atom) for atom in atoms)}
			assert ids(LqRow.exclude(**kwargs)) == expected, kwargs

	def test_update_and_delete_where_are_null_safe(self, rows):
		rng = random.Random(99)
		for _ in range(60):
			node = _random_node(rng, 2)
			expected = {pk for pk, row in rows.items() if not node.holds(row)}
			LqRow.filter().update(flag=0)
			assert LqRow.exclude(node.to_q(rng)).update(flag=1) == len(expected)
			assert ids(LqRow.filter(flag=1)) == expected
		node = _Node("atoms", atoms=[("a", "exact", 1), ("b", "exact", 2)])
		survivors = {pk for pk, row in rows.items() if node.holds(row)}
		assert LqRow.filter(~node.to_q(rng)).delete() == len(rows) - len(survivors)
		assert ids(LqRow.filter()) == survivors


# --------------------------------------------------------------------------- A: specific behavior


@pytest.fixture
def small():
	"""Rows (a, b): (1, 2), (1, None), (2, 2), (None, None), (None, 3)."""
	create_all([LqRow])
	pks = {}
	for a, b in [(1, 2), (1, None), (2, 2), (None, None), (None, 3)]:
		pks[(a, b)] = LqRow.create(a=a, b=b).id
	return pks


class TestNegation:
	def test_exclude_keeps_rows_where_the_condition_is_unknown(self, small):
		assert ids(LqRow.exclude(a=1, b=2)) == set(small.values()) - {small[(1, 2)]}
		assert small[(1, None)] in ids(LqRow.exclude(a=1, b=2))
		assert ids(LqRow.exclude(a=1)) == {small[(2, 2)], small[(None, None)], small[(None, 3)]}

	def test_double_negation_is_identity(self, small):
		assert ids(LqRow.filter(~Q(b__gt=2))) == {small[(1, 2)], small[(1, None)], small[(2, 2)], small[(None, None)]}
		for q in (Q(a=1), Q(b__gt=2), Q(a__in=[1, None]), Q(a=1) | Q(b=3)):
			assert ids(LqRow.filter(~~q)) == ids(LqRow.filter(q))
			assert ids(LqRow.filter(~Q(~q))) == ids(LqRow.filter(q))

	def test_negated_condition_compiles_null_safe(self, small):
		"""`CASE WHEN c THEN 0 ELSE 1 END` is `NOT COALESCE(c, 0)`; the positive form is unchanged."""
		sql, _ = LqRow.exclude(a=1).as_sql()
		assert "CASE WHEN (lq_rows.a = ?) THEN 0 ELSE 1 END" in sql
		sql, _ = LqRow.filter(a=1).as_sql()
		assert sql.endswith("WHERE (lq_rows.a = ?)")


class TestFragmentPrecedence:
	def test_or_condition_is_grouped_before_the_next_filter(self, small):
		"""`filter(Q | Q).filter(...)` rendered `X OR Y AND Z`, so the second filter bound to Y only."""
		assert ids(LqRow.filter(Q(a=1) | Q(a=2)).filter(b=2)) == {small[(1, 2)], small[(2, 2)]}
		assert ids(LqRow.filter(Q(a=1) | Q(a=2)).exclude(b=2)) == {small[(1, None)]}
		assert ids(LqRow.filter(b=2).filter(Q(a=1) | Q(a=None))) == {small[(1, 2)]}


class TestNe:
	def test_ne_matches_null_rows(self, small):
		assert ids(LqRow.filter(a__ne=1)) == {small[(2, 2)], small[(None, None)], small[(None, 3)]}
		sql, params = LqRow.filter(a__ne=1).as_sql()
		assert "lq_rows.a IS NOT ?" in sql and params == [1]
		# `ne=None` stays `IS NOT NULL`
		assert ids(LqRow.filter(a__ne=None)) == {small[(1, 2)], small[(1, None)], small[(2, 2)]}

	def test_ne_against_a_field_treats_null_as_a_value(self, small):
		# a IS NOT b: (1, 2), (1, None), (None, 3) differ; (2, 2) and (None, None) are equal.
		assert ids(LqRow.filter(a__ne=F("b"))) == {small[(1, 2)], small[(1, None)], small[(None, 3)]}


class TestMembershipLists:
	@pytest.mark.parametrize(
		("lookup", "values", "expected"),
		[
			("in", [1, None], [(1, 2), (1, None), (None, None), (None, 3)]),
			("in", [None], [(None, None), (None, 3)]),
			("in", (None,), [(None, None), (None, 3)]),
			("not_in", [1], [(2, 2), (None, None), (None, 3)]),
			("not_in", {1}, [(2, 2), (None, None), (None, 3)]),
			("not_in", [1, None], [(2, 2)]),
			("not_in", [None], [(1, 2), (1, None), (2, 2)]),
		],
	)
	def test_lists_with_none(self, small, lookup, values, expected):
		want = {small[key] for key in expected}
		assert ids(LqRow.filter(**{f"a__{lookup}": values})) == want
		assert ids(LqRow.filter(**{f"a__{lookup}": (value for value in values)})) == want
		assert ids(LqRow.exclude(**{f"a__{lookup}": values})) == set(small.values()) - want

	def test_empty_and_none_only_lists(self, small):
		everything = set(small.values())
		assert ids(LqRow.filter(a__in=[])) == set()
		assert ids(LqRow.filter(a__not_in=[])) == everything
		assert ids(LqRow.exclude(a__in=[])) == everything
		assert ids(LqRow.exclude(a__not_in=[])) == set()
		assert ids(LqRow.filter(a__in=None)) == {small[(None, None)], small[(None, 3)]}
		assert ids(LqRow.filter(a__not_in=[None])) == everything - {small[(None, None)], small[(None, 3)]}

	def test_annotation_with_parameters_handles_none_in_lists(self, small):
		annotated = LqRow.filter().annotate(a1=F("a") + 1)
		assert ids(annotated.filter(a1__in=[2, None])) == {small[(1, 2)], small[(1, None)], small[(None, None)], small[(None, 3)]}
		assert ids(annotated.filter(a1__not_in=[2])) == {small[(2, 2)], small[(None, None)], small[(None, 3)]}
		assert ids(annotated.filter(a1__not_in=[2, None])) == {small[(2, 2)]}
		assert ids(annotated.exclude(a1__in=[3, None])) == {small[(1, 2)], small[(1, None)]}


@pytest.fixture
def blog():
	"""alice has a post, bob and carol none; one post has no author."""
	create_all([LqAuthor, LqPost])
	alice, bob, carol = (LqAuthor.create(name=name) for name in ("alice", "bob", "carol"))
	LqPost.create(author=alice, title="by alice")
	LqPost.create(author=None, title="anonymous")
	return alice, bob, carol


def names(qs):
	return sorted(qs.values_list("name", flat=True).all())


class TestMembershipSubqueries:
	def test_authors_without_posts_despite_null_authors(self, blog):
		authors = LqPost.values_list("author", flat=True)
		assert names(LqAuthor.exclude(id__in=authors)) == ["bob", "carol"]
		assert names(LqAuthor.filter(id__not_in=authors)) == ["bob", "carol"]
		assert names(LqAuthor.filter(id__in=authors)) == ["alice"]
		assert names(LqAuthor.filter(~Q(id__in=authors))) == ["bob", "carol"]

	def test_not_in_subquery_keeps_rows_whose_value_is_null(self, blog):
		alice = blog[0]
		titles = sorted(LqPost.filter(author__not_in=LqAuthor.filter(id=alice.id)).values_list("title", flat=True).all())
		assert titles == ["anonymous"]
		titles = sorted(LqPost.exclude(author__in=LqAuthor.filter(id=alice.id)).values_list("title", flat=True).all())
		assert titles == ["anonymous"]


class TestNoneRejected:
	@pytest.mark.parametrize(
		("lookup", "value"),
		[
			("gt", None),
			("gte", None),
			("lt", None),
			("lte", None),
			("between", None),
			("between", (None, 3)),
			("range", (1, None)),
			("like", None),
			("glob", None),
			("regex", None),
		],
	)
	def test_lookup_raises_when_built(self, small, lookup, value):
		with pytest.raises(ValueError, match=f"'{lookup}'.*is_null|is_null.*'{lookup}'"):
			LqRow.filter(**{f"a__{lookup}": value})
		with pytest.raises(ValueError, match="is_null"):
			LqRow.exclude(**{f"a__{lookup}": value})


class TestIndexUse:
	def test_positive_filters_still_search_the_index(self):
		create_all([LqIndexed])
		Database.executemany("INSERT INTO lq_indexed(balance) VALUES (?)", [[i % 300 if i % 5 else None] for i in range(3000)])
		Database.execute("ANALYZE")
		assert "USING COVERING INDEX idx_lq_indexed_balance" in LqIndexed.filter(balance=5).explain()
		assert "USING COVERING INDEX idx_lq_indexed_balance" in LqIndexed.filter(balance__in=[1, 2]).explain()
		plan = LqIndexed.filter(balance__in=[1, None]).explain()
		assert "SCAN lq_indexed" not in plan and "idx_lq_indexed_balance" in plan
		assert LqIndexed.filter(balance__in=[1, None]).count() == 600 + 10


# --------------------------------------------------------------------------- B: huge lists


class TestHugeLists:
	def test_100k_values_bind_as_one_json_parameter(self):
		create_all([LqIndexed])
		Database.executemany("INSERT INTO lq_indexed(balance) VALUES (?)", [[i if i % 10 else None] for i in range(5000)])
		Database.execute("ANALYZE")
		values = list(range(0, 200_000, 2))
		qs = LqIndexed.filter(balance__in=values)
		sql, params = qs.as_sql()
		assert "IN (SELECT value FROM json_each(?))" in sql and len(params) == 1
		started = time.process_time()
		assert qs.count() == 2000
		# 4500 non-NULL balances (2000 of them even) and 500 NULLs
		assert LqIndexed.filter(balance__not_in=values).count() == 2500 + 500
		assert LqIndexed.filter(balance__in=[*values, None]).count() == 2000 + 500
		assert LqIndexed.filter(balance__not_in=[*values, None]).count() == 2500
		assert LqIndexed.exclude(balance__in=values).count() == 2500 + 500
		assert time.process_time() - started < 5
		plan = qs.explain()
		assert "USING COVERING INDEX idx_lq_indexed_balance" in plan and "json_each" in plan

	def test_lists_that_cannot_be_json_encoded_keep_the_plain_form(self):
		create_all([LqRow])
		LqRow.create(c="x")
		values = [f"v{i}" for i in range(1000)]
		sql, params = LqRow.filter(c__in=[*values, b"x"]).as_sql()
		assert "json_each" not in sql and len(params) == 1001
		sql, params = LqRow.filter(c__in=values).as_sql()
		assert "json_each" in sql and len(params) == 1
		sql, params = LqRow.filter(c__in=values[:900]).as_sql()
		assert "json_each" not in sql and len(params) == 900

	def test_json_form_matches_plain_form_on_every_affinity(self, monkeypatch):
		create_all([LqMixed])
		stored = [
			None,
			0,
			1,
			5,
			-5,
			5.0,
			5.5,
			2**53 + 1,
			2**63 - 1,
			-(2**63),
			1e20,
			0.1,
			"5",
			"5.0",
			" 5",
			"5.5",
			"abc",
			"",
			"0x10",
			"1e3",
			"-0",
			-0.0,
		]
		rng = random.Random(5)
		for value in stored:
			for column in ("i", "r", "t", "n"):
				Database.execute(f"INSERT INTO lq_mixed({column}) VALUES (?)", [value])
		pool = [value for value in stored if value is not None] + [6, "6", 6.0, "x", 7.25, "7.25", 10**18, "  5  "]
		for _ in range(20):
			values = [rng.choice(pool) for _ in range(rng.randint(901, 1300))]
			if rng.random() < 0.3:
				values.append(None)
			for column in ("i", "r", "t", "n"):
				for lookup in ("in", "not_in"):
					qs = LqMixed.filter(**{f"{column}__{lookup}": values})
					assert "json_each" in qs.as_sql()[0]
					with monkeypatch.context() as patched:
						patched.setattr(query_module, "_IN_CHUNK", 10**9)
						plain = LqMixed.filter(**{f"{column}__{lookup}": values})
						assert "json_each" not in plain.as_sql()[0]
						expected = ids(plain)
						expected_excluded = ids(LqMixed.exclude(**{f"{column}__{lookup}": values}))
					assert ids(qs) == expected, (column, lookup)
					assert ids(LqMixed.exclude(**{f"{column}__{lookup}": values})) == expected_excluded
		# An annotation has no field: its values are bound as given, and only strings use json_each
		# (the expression may have TEXT affinity, which `IN (SELECT ...)` would not apply to numbers).
		for column in ("i", "r", "t", "n"):
			annotated = LqMixed.filter().annotate(x=F(column))
			for values in ([rng.choice(pool) for _ in range(1000)], [str(rng.choice(pool)) for _ in range(1000)]):
				qs = annotated.filter(x__in=values)
				assert ("json_each" in qs.as_sql()[0]) == all(isinstance(value, str) for value in values)
				json_ids = ids(qs)
				with monkeypatch.context() as patched:
					patched.setattr(query_module, "_IN_CHUNK", 10**9)
					assert ids(annotated.filter(x__in=values)) == json_ids, column

	def test_text_column_json_operand_still_uses_the_index(self):
		create_all([LqRow])
		Database.executemany("INSERT INTO lq_rows(c, flag) VALUES (?, 0)", [[str(i)] for i in range(3000)])
		Database.execute("CREATE INDEX lq_rows_c ON lq_rows(c)")
		Database.execute("ANALYZE")
		qs = LqRow.filter(c__in=list(range(0, 2000, 2)))
		assert "CAST(value AS TEXT)" in qs.as_sql()[0]
		assert "USING COVERING INDEX lq_rows_c" in qs.explain() or "USING INDEX lq_rows_c" in qs.explain()
		assert qs.count() == 1000

	def test_floats_sqlite_cannot_parse_exactly_fall_back_or_match(self, monkeypatch):
		create_all([LqMixed])
		rng = random.Random(11)
		floats = [rng.uniform(1, 10) * 10.0 ** rng.randint(-300, 300) for _ in range(1500)]
		for value in floats[::50]:
			Database.execute("INSERT INTO lq_mixed(r) VALUES (?)", [value])
		qs = LqMixed.filter(r__in=floats)
		got = ids(qs)
		with monkeypatch.context() as patched:
			patched.setattr(query_module, "_IN_CHUNK", 10**9)
			assert ids(LqMixed.filter(r__in=floats)) == got
		assert len(got) == 30
		exact = [float(i) / 8 for i in range(1500)]
		assert "json_each" in LqMixed.filter(r__in=exact).as_sql()[0]
