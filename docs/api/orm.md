# ORM core

The database connection manager, the model base class, schema helpers, mixins,
and pagination results. Every name on this page is imported from `obele`.

For examples, see the [user guide](../user_guide.md). For how connections,
transactions, and the async methods work, see
[architecture](../architecture.md).

## Database

`Database` is never instantiated: all of its methods are class methods that act
on the active database. That is the global database set by
`Database.configure()`, or the one bound by an enclosing `Database.using()`
block. Without `configure()`, the global database is the path in the
`OBELE_DATABASE` environment variable, or `obele.db`.

::: obele.Database

`Database.using()` returns a `DatabaseScope`, and `Database.transaction()`
returns a `Transaction`. Both work with `with` and `async with`. Inside an
open transaction, entering `Database.using()` and calling `Database.backup()`,
`Database.vacuum()` or `Database.execute_script()` raise `DatabaseError`.

::: obele.DatabaseScope

::: obele.Transaction

`Database.aexecute()` and `Database.aexecutemany()` return an `ExecResult`.

::: obele.ExecResult

## Models

::: obele.Model

## Schema helpers

These functions create or drop the tables of several models in foreign-key
dependency order. Without arguments they act on every registered model.

::: obele.registered_models

::: obele.create_all

::: obele.acreate_all

::: obele.drop_all

::: obele.adrop_all

## Mixins

List a mixin before `Model` in the class bases, for example
`class Post(TimestampMixin, Model)`. A mixin listed after `Model` still adds
its columns, but its `save()` and `delete()` behavior is not applied.

::: obele.TimestampMixin

::: obele.SoftDeleteMixin

## Pagination

`QuerySet.paginate()` returns a `Page`, and `QuerySet.cursor_paginate()`
returns a `CursorPage`. See [queries](queries.md).

::: obele.Page

::: obele.CursorPage

## Package version

`obele.__version__` is the installed version as a string, for example
`"2.0.0"`.

::: obele.__version__
