# Queries

`QuerySet` builds a `SELECT` (or a bulk `UPDATE` / `DELETE`) step by step.
Methods such as `filter()` and `order_by()` return a new `QuerySet` and do not
touch the database. A query runs when you call a method that returns rows or a
value (`all()`, `first()`, `get()`, `count()`, ...), iterate over the
queryset, or index it. Each of those methods has an async twin with an `a`
prefix.

Iterating a queryset with `for` or `async for` fetches every row before the
loop body first runs, so the body may save or delete the rows. Rows are
converted to objects as the loop advances (in `async for`, on a worker thread
2000 rows at a time), but a loop that stops early has still read the whole
result: use `first()`, `exists()` or a slice when you need only the first
rows. `iterator()` and `aiterator()` stream the rows in chunks instead; use
them for large results that you only read.

You normally get a `QuerySet` from a model class, for example
`User.filter(age__gte=18)`. For examples, see the
[user guide](../user_guide.md).

!!! note
    The `contains`, `startswith`, and `endswith` lookups are case-sensitive.
    Use `icontains`, `istartswith`, and `iendswith` to ignore ASCII case.

!!! note
    Negative conditions are NULL-safe: `exclude()`, `~Q(...)`, and the `ne`
    and `not_in` lookups leave out only the rows for which the positive
    condition is true, so rows whose column is `NULL` are kept. See
    [queries in the user guide](../user_guide.md#queries).

::: obele.QuerySet

## Conditions and expressions

`Q` combines filter conditions with `&`, `|`, and `~`. `F` refers to a column
in an expression, so that arithmetic happens in SQL. `Value` wraps a literal,
`Func` calls a SQL function, and `RawSQL` embeds a SQL fragment with bound
parameters. Arithmetic between expressions produces a `CombinedExpression`.

::: obele.Q

::: obele.F

::: obele.Value

::: obele.Func

::: obele.RawSQL

::: obele.CombinedExpression

## Aggregates

Aggregate expressions for `QuerySet.annotate()` and `QuerySet.having()`.

::: obele.Count

::: obele.Sum

::: obele.Avg

::: obele.Min

::: obele.Max

## Subqueries

::: obele.Subquery

## Full-text search

`SearchIndex` maintains an SQLite FTS5 index over text fields of a model. It
requires SQLite built with FTS5 and a model with an integer primary key.
`search()` and `search_count()` apply the model's default queryset, so the
soft-deleted rows of a `SoftDeleteMixin` model are not returned or counted.
The query string is an FTS5 match expression, not free text: punctuation such
as an apostrophe or `+` in user input raises `DatabaseError`.

::: obele.SearchIndex
