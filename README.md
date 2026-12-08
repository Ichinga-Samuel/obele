# Obele

Obele is a lightweight SQLite ORM and key-value store for Python. It has a
small, Django-like API for models and queries, and every blocking call has an
async twin for asyncio code.

## Highlights

- Sync and async APIs for models, queries, raw SQL, search, and KV operations.
  The async twin of a method has the same name with an `a` prefix (`all` /
  `aall`). It runs the sync code on a worker thread and carries the scoped
  database binding and the open transaction with it.
- Thread-safe SQLite connection management: per-thread connections under WAL
  mode, transactions with savepoint nesting, scoped database bindings, and
  query logging. Plain `":memory:"` databases are shared across threads.
- Declarative models with field validation, foreign keys, reverse relations,
  expressions (`F("views") + 1`), lazy slicing, prefetching, mixins, signals,
  pagination, FTS5 search indexes, and a foreign-key-safe schema sync
  (`Model.migrate()` / `obele-orm migrate`).
- Persistent dict-like `KVStore` with namespaces, TTL, atomic operations,
  range/prefix/scan queries, memoization, serializers, and async methods.

## Requirements

- Python 3.13 or newer. There are no other runtime dependencies.
- SQLite with FTS5 enabled for the full-text search features.

## Installation

```bash
pip install obele
```

For local development, clone the repository and install it in editable mode
with the `dev` extra:

```bash
git clone https://github.com/ichinga-samuel/obele.git
cd obele
python -m pip install -e ".[dev]"
```

## Quickstart

```python
import asyncio

from obele import Database, IntegerField, Model, TextField

Database.configure("app.db")

class User(Model):
    table_name = "users"
    name = TextField()
    age = IntegerField(nullable=True)

async def main():
    await User.acreate_table()
    await User.acreate(name="Alice", age=30)
    await User.acreate(name="Bob", age=25)

    users = await User.filter(age__gte=18).order_by("name").aall()
    for user in users:
        print(user.name, user.age)

    await Database.aclose_all()

asyncio.run(main())
```

This prints `Alice 30` and `Bob 25`. The same API is available synchronously
by omitting the `a` prefix:

```python
User.create_table()
User.create(name="Ada", age=36)
adults = User.filter(age__gte=18).all()
```

`Database.configure()` without a path, or any query made before `configure()`
is called, uses the file named by the `OBELE_DATABASE` environment variable,
or `obele.db` in the current directory when the variable is unset or empty.
The `obele-orm migrate` command does not use this default; it requires
`--database`.

## Direct SQL

Use the `Database` helpers when you need lower-level access:

```python
cursor = Database.execute("INSERT INTO users (name, age) VALUES (?, ?)", ["Grace", 40])
print(cursor.lastrowid)
row = Database.fetchone("SELECT name, age FROM users WHERE id = ?", [cursor.lastrowid])
print(row["name"], row["age"])
print(Database.fetch_value("SELECT COUNT(*) FROM users"))
```

`execute()` returns the `sqlite3.Cursor`. `fetchone()` returns a `sqlite3.Row`
or `None`, `fetchall()` a list of rows, and `fetch_value()` one column of the
first row. The async helpers return materialized results:

```python
result = await Database.aexecute("INSERT INTO users (name, age) VALUES (?, ?)", ["Linus", 33])
print(result.lastrowid)

row = await Database.afetchone("SELECT name FROM users WHERE age > ? ORDER BY age", [36])
```

`Database.aexecute()` and `Database.aexecutemany()` return an `ExecResult`
with `rows`, `rowcount`, and `lastrowid`; there is no async cursor to close.

## Transactions and scoped databases

```python
with Database.transaction():
    User.create(name="One")
    User.create(name="Two")

async with Database.transaction(mode="DEFERRED"):
    await User.acreate(name="Async One")
    await User.acreate(name="Async Two")
```

The block commits when it exits normally and rolls back when an exception
leaves it. Transaction modes are `DEFERRED`, `IMMEDIATE` (the default), and
`EXCLUSIVE`; any other value raises `ValueError`. A transaction opened inside
another one becomes a savepoint, so it can roll back on its own.
`Database.in_transaction()` reports whether the current context is inside one.

Use a scoped binding for tests, tenants, or a short-lived alternate database.
It works as `with` and as `async with`:

```python
with Database.using("tenant.db"):
    User.create_table()
    User.create(name="Tenant User")
```

## Key-value store

```python
from obele import KVStore

settings = KVStore("settings", key_type=str, namespace="app")
settings["theme"] = "dark"
settings.set("session:1", {"user_id": 1}, ttl=3600)

print(settings["theme"])  # dark
print(settings.get("missing", "fallback"))  # fallback
print(settings.prefix("session:"))  # {'session:1': {'user_id': 1}}
```

Async KV methods are prefixed with `a`:

```python
await settings.aset("feature:search", True)
enabled = await settings.aget("feature:search")
```

## Security

Obele builds SQL with bound parameters and validates every identifier it
interpolates (table, column, pragma, and annotation names), so ordinary
queries are safe against injection. Two features deserve care:

- `PickleField` and the `KVStore` default `"auto"` serializer fall back to
  `pickle`, and reading those values deserializes them, which executes code.
  Point them only at databases you control. Use `JSONField` or
  `KVStore(..., serializer="json")` when the data may come from elsewhere. A
  JSON-only store refuses to write a value JSON cannot represent (`TypeError`)
  and refuses to read a pickled row (`ValueError`) instead of deserializing it.
- `RawSQL` and `Database.execute()` pass your SQL through verbatim. Bind
  user input as parameters rather than formatting it into the string.

## Upgrading from 1.x

2.0.0 changes behavior that existing code may rely on. The changes most likely
to matter:

- `exclude()`, `~Q`, `ne` and `not_in` keep rows where the column is NULL
  (only rows for which the condition is true are excluded), and `None` in an
  `in`/`not_in` list stands for NULL. `gt`/`lt`-style and pattern lookups
  reject `None` with `ValueError`.
- `DateTimeField` stores aware datetimes in UTC and returns them in UTC.
- The ORM sorts and compares `IPAddressField` values numerically.
- `create()`/`save()` let the database fill a `db_default` field you did not
  set, instead of writing NULL.
- `Model.migrate()` and `obele-orm migrate` refuse to drop columns unless
  you pass `allow_drop=True` / `--allow-drop`, and the CLI migrates all
  models in one transaction.
- `async def` signal receivers now run, and their exceptions propagate.

- The default database file is `obele.db` (it was `DB.sqlite3`). To keep the
  old file, pass its path to `Database.configure()` or set `OBELE_DATABASE`.
- `Model.upsert()` updates only the fields you pass when the row already
  exists; fields left out keep their stored values instead of being reset to
  their defaults. A soft-deleted row it hits is therefore no longer restored.
- `save()` raises `RecordNotFoundError` when the instance has changes but its
  row no longer exists.
- Iterating a queryset (`for` / `async for`) fetches all rows before the loop
  body runs, also when the loop stops early. Use `first()` or a slice for the
  first rows, and `iterator()` / `aiterator()` to stream a large result.
- Two foreign keys from one model to the same target need distinct
  `related_name` values; otherwise the class definition raises `ValueError`.
- `Database.using()` and `Database.backup()` raise `DatabaseError` inside a
  transaction. Enter the scope before the transaction; back up outside it.
- `contains`, `startswith`, and `endswith` lookups are case-sensitive; use
  `icontains`, `istartswith`, and `iendswith` to ignore ASCII case.
- `JSONField` and `PickleField` store what you assign: a string assigned to a
  `JSONField` is stored as a string, not parsed as JSON.
- `IntegerField` rejects non-integral numbers such as `12.7` instead of
  truncating them, and `bulk_create()` rejects unknown keys.
- `exclude(Q1, Q2)` excludes rows that match both conditions. Write
  `exclude(Q1 | Q2)` to exclude rows that match either.
- `order_by()` with no arguments clears the ordering, and `latest()` /
  `earliest()` raise `ValueError` on a limited or sliced queryset.
- `KVStore.delete()` raises `KeyError` for an expired key.
- Invalid PRAGMAs passed to `Database.configure()` or `Database.using()`
  raise `ConfigurationError` (now a `ValueError` subclass).

See the [changelog](https://github.com/ichinga-samuel/obele/blob/main/CHANGELOG.md)
for the full list.

## Documentation

The documentation is published at <https://ichinga-samuel.github.io/obele/>:

- [User guide](https://ichinga-samuel.github.io/obele/user_guide/)
- [Architecture and execution model](https://ichinga-samuel.github.io/obele/architecture/)
- [Migration CLI](https://ichinga-samuel.github.io/obele/cli/)
- API reference:
  [ORM](https://ichinga-samuel.github.io/obele/api/orm/),
  [queries](https://ichinga-samuel.github.io/obele/api/queries/),
  [fields](https://ichinga-samuel.github.io/obele/api/fields/),
  [key-value store](https://ichinga-samuel.github.io/obele/api/kv/),
  [signals and errors](https://ichinga-samuel.github.io/obele/api/signals_errors/)

To preview the docs locally, run `python -m pip install -e ".[docs]"` and then
`mkdocs serve`.

## Testing

The test suite runs against the local checkout. These are the checks CI runs:

```bash
pytest -q
ruff check .
ruff format --check .
pyright obele
```

## License

Obele is released under the [MIT License](https://github.com/ichinga-samuel/obele/blob/main/LICENSE).
