# obele

obele is an ORM and a persistent key-value store for SQLite. It is written in
pure Python, depends only on the standard library, and requires Python 3.13 or
later.

Models are classes with declared fields, and queries are chainable
`QuerySet` objects with Django-style lookups (`age__gte=18`). Every method
that touches the database has an async twin with an `a` prefix (`all` /
`aall`, `create` / `acreate`, `save` / `asave`). The async methods run the same
synchronous code on a worker thread, so transactions and scoped database
bindings behave the same way in sync and async code.

## Install

```bash
pip install obele
```

There is nothing else to install: obele uses the `sqlite3` module that ships
with Python.

## Quickstart

Define a model, create its table, and query it:

```python
from obele import Database, IntegerField, Model, TextField

Database.configure("my_app.db")


class User(Model):
    table_name = "users"
    name = TextField()
    age = IntegerField(nullable=True)


User.create_table()
User.create(name="Alice", age=30)
User.create(name="Bob", age=25)
User.create(name="Carol", age=17)

adults = User.filter(age__gte=18).order_by("name").all()
for user in adults:
    print(user.id, user.name, user.age)

alice = User.get(name="Alice")
alice.age = 31
alice.save()

print(User.filter(name__startswith="A").count())
print(User.filter(name__contains="ali").exists())   # lookups are case-sensitive
print(User.filter(name__icontains="ali").exists())  # the i-variants are not

Database.close_all()
```

Output:

```text
1 Alice 30
2 Bob 25
1
False
True
```

A model without an explicit primary key gets an integer `id`. `create_table()`
does nothing when the table already exists.

### Async

The same program with the async API. Building a query (`filter`, `order_by`)
is synchronous and does no I/O; only the call that runs it is awaited.

```python
import asyncio

from obele import Database, IntegerField, Model, TextField

Database.configure("my_app_async.db")


class User(Model):
    table_name = "users"
    name = TextField()
    age = IntegerField(nullable=True)


async def main():
    await User.acreate_table()
    await User.acreate(name="Alice", age=30)
    await User.acreate(name="Bob", age=25)

    adults = await User.filter(age__gte=18).order_by("name").aall()
    for user in adults:
        print(user.id, user.name, user.age)

    async with Database.transaction():
        bob = await User.aget(name="Bob")
        bob.age = 26
        await bob.asave()

    print(await User.filter(age__gt=25).acount())
    await Database.aclose_all()


asyncio.run(main())
```

Output:

```text
1 Alice 30
2 Bob 25
2
```

### Key-value store

`KVStore` is a dictionary that persists to a table in the same database:

```python
from obele import Database, KVStore

Database.configure("my_app_kv.db")

cache = KVStore("cache")
cache["greeting"] = "hello"
cache.set("session", {"user_id": 1}, ttl=60)

print(cache["greeting"])
print(cache.get("session"))
print(cache.get("missing", "default"))
print(len(cache))

Database.close_all()
```

Output:

```text
hello
{'user_id': 1}
default
2
```

### Which database file is used

`Database.configure(path)` selects the database. If you never call it, or call
it without a path, obele uses the path in the `OBELE_DATABASE` environment
variable when that is set and non-empty, and `obele.db` in the current working
directory otherwise. Pass `":memory:"` for an in-memory database.

The `obele-orm migrate` command does not use this default: it requires a
`--database` argument. See [Migration CLI](cli.md).

## Features

**Database**

- One global database, plus `Database.using()` for a temporary scoped binding
  (tests, per-tenant files).
- Connections are opened and reused for you, per thread, with foreign-key
  enforcement turned on and WAL journal mode for file databases.
- `Database.transaction()` works as both `with` and `async with`; nested
  blocks become savepoints.
- Raw SQL through `Database.execute()`, `fetchone()`, `fetchall()`, and
  `fetch_value()`, each with an async twin. The fetch helpers return complete
  results. `execute()` returns the `sqlite3.Cursor`; its async twin
  `aexecute()` returns an `ExecResult` with `rows`, `rowcount`, and
  `lastrowid`.
- Maintenance helpers: `backup()`, `vacuum()`, `optimize()`,
  `integrity_check()`, `tables()`, `pragma()`.

**Models and fields**

- Eighteen field types, including `DecimalField`, `UUIDField`,
  `DateTimeField`, `JSONField`, `EnumField`, `EmailField`, and
  `ForeignKeyField`. Values are converted when assigned and validated before
  they are written.
- Foreign keys with `on_delete` actions and reverse accessors
  (`author.posts`). Two foreign keys from one model to the same target need
  distinct `related_name` values.
- `create`, `get_or_create`, `update_or_create`, `upsert`, `bulk_create`,
  `bulk_update`, and dirty-field tracking so `save()` writes only what
  changed.
- `TimestampMixin` (`created_at`, `updated_at`) and `SoftDeleteMixin`
  (`delete()` marks the row instead of removing it).
- Signals: `pre_save`, `post_save`, `pre_create`, `post_create`,
  `pre_delete`, `post_delete`.
- Schema synchronization with `Model.migrate()` and the `obele-orm` command.

**Queries**

- Chainable, lazy `QuerySet`: `filter`, `exclude`, `order_by`, `limit`,
  `offset`, slicing, `distinct`, `values`, `values_list`, `only`, `defer`.
- Iterating a queryset fetches all rows before the loop body runs, so the
  loop may save or delete them. A loop that stops early has still read every
  row; `iterator()` streams large read-only results.
- `Q` objects for `AND` / `OR` / `NOT`, `F` expressions
  (`update(views=F("views") + 1)`), `Func`, `Value`, `RawSQL`, and
  subqueries.
- Joins across foreign keys, `select_related`, `prefetch_related`,
  `annotate` with `Count` / `Sum` / `Avg` / `Min` / `Max`, `group_by`,
  `having`, and `union` / `intersection` / `difference`.
- Offset pagination (`paginate`) and cursor pagination (`cursor_paginate`).
- Full-text search over model fields with `SearchIndex` (SQLite FTS5).

**Key-value store**

- `KVStore` is a `MutableMapping` with namespaces, per-key TTL, typed keys,
  and JSON or pickle serialization.
- Atomic `increment` and `compare_and_swap`, batch `set_many` / `get_many` /
  `delete_many`, prefix, range, and scan queries, and a `memoize` decorator.
- `KV` is a process-wide singleton `KVStore`.

## Requirements

- Python 3.13 or later.
- No third-party packages.
- The SQLite library that Python is linked against. `SearchIndex` needs
  SQLite built with the FTS5 extension, which is the case for the python.org
  installers and most distributions. To check:

    ```python
    import sqlite3

    conn = sqlite3.connect(":memory:")
    print(conn.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0])
    ```

    This prints `1` when FTS5 is available.

## Where to go next

- [User guide](user_guide.md): models, fields, queries, relationships,
  transactions, search, and the key-value store, with examples.
- [Architecture](architecture.md): how database routing, connections,
  transactions, and the async layer work.
- [Migration CLI](cli.md): keep tables in sync with models using
  `obele-orm`.
- API reference: [ORM core](api/orm.md), [fields](api/fields.md),
  [queries](api/queries.md), [key-value store](api/kv.md),
  [signals, relationships, and errors](api/signals_errors.md).
