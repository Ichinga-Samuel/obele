# User guide

This guide walks through obele by task: setting up a database, defining
models, reading and writing rows, querying, transactions, async use, and the
key-value store. It describes obele 2.0.0 and needs Python 3.13 or newer.

Every sync method that touches the database has an async twin with the same
name prefixed by `a` (`save` / `asave`, `all` / `aall`). The guide uses the
sync API throughout; [Async usage](#async-usage) explains how the twins work.

For exact signatures see the API reference: [models and database](api/orm.md),
[queries](api/queries.md), [fields](api/fields.md), [key-value store](api/kv.md),
and [signals and errors](api/signals_errors.md). The command-line tool is
covered in [cli.md](cli.md) and the internals in [architecture.md](architecture.md).

Code lines that end in `# -> value` show the `repr()` of the expression on
that line.

## Database setup

`Database` is a class you never instantiate: it holds one process-wide
configuration and every method on it is a class method. Configure it once at
startup.

```python
from obele import Database

Database.configure("app.db")
```

`configure()` opens nothing by itself. Each thread opens its own connection
the first time it runs a statement. Calling `configure()` again closes every
connection of the previous configuration and switches to the new one.

### The default file and `OBELE_DATABASE`

If you call `configure()` without a path, or never call it at all, obele uses
the path in the `OBELE_DATABASE` environment variable when it is set and
non-empty, and `obele.db` in the current working directory otherwise. The
variable is read when the configuration is created, not at import time.

```python
import os

Database.configure()
Database.current_config()  # -> ('obele.db', {})

os.environ["OBELE_DATABASE"] = "from_env.db"
Database.configure()
Database.current_config()  # -> ('from_env.db', {})
```

`current_config()` returns the active `(path, pragmas)` pair.

### Pragmas

Every new connection gets `foreign_keys=ON`, `busy_timeout=5000` and
`cache_size=-8000`. File databases also get `journal_mode=WAL`,
`synchronous=NORMAL` and `mmap_size=268435456`. Pass `pragmas` to add to these
or override them; they are applied last, on every connection.

```python
Database.configure("app.db", pragmas={"cache_size": -16000, "busy_timeout": 10000})

Database.pragma("cache_size")    # -> -16000
Database.pragma("journal_mode")  # -> 'wal'
Database.pragma("foreign_keys")  # -> 1
```

Pragma names must be identifiers and values must be numbers or simple words.
Anything else raises `ConfigurationError` (a subclass of both `ORMError` and
`ValueError`) before any connection is touched:

```python
from obele import ConfigurationError

try:
    Database.configure("app.db", pragmas={"cache_size": "1; DROP TABLE users"})
except ConfigurationError as exc:
    print(exc)
```

```text
unsafe pragma value '1; DROP TABLE users'
```

### Query logging and slow queries

obele logs to the standard `logging` logger named `obele`.

- `log_queries=True` logs every statement at `DEBUG` level with its duration
  and parameters.
- `slow_query_threshold=<seconds>` logs a `WARNING` for each statement that
  takes longer than the threshold. `0` (the default) turns it off.

Both settings are process-wide and are replaced by the next `configure()` call.

```python
import logging

logging.basicConfig(level=logging.DEBUG, format="%(levelname)s %(name)s: %(message)s")

Database.configure("app.db", log_queries=True, slow_query_threshold=0.5)
Database.fetch_value("SELECT ?", [42])  # -> 42
```

The log line looks like this (the duration varies):

```console
DEBUG obele: SQL [0.0003s]: SELECT ? | params=[42]
```

A slow statement produces `SLOW QUERY [0.7312s > 0.5000s]: <sql> | params=[...]`.

### In-memory databases

Pass `":memory:"` for a database that lives only in the process. Unlike a
plain `sqlite3.connect(":memory:")`, the database is shared by every thread
and async task in the process:

```python
import threading

Database.configure(":memory:")
Database.execute("CREATE TABLE notes (body TEXT)")
Database.execute("INSERT INTO notes VALUES ('hello')")

seen = []
worker = threading.Thread(target=lambda: seen.append(Database.fetch_value("SELECT body FROM notes")))
worker.start()
worker.join()
seen  # -> ['hello']
```

An in-memory database is discarded when its configuration is closed, that is
by `close_all()` or by the next `configure()` call.

### Status and closing connections

`Database.status()` returns a dictionary describing the active configuration:

```python
Database.configure("app.db")
Database.execute("CREATE TABLE IF NOT EXISTS notes (body TEXT)")
print(Database.status())
```

```text
{'db_path': 'app.db', 'is_memory': False, 'open_connections': 1, 'pooled_txn_connections': 0, 'scoped': False}
```

- `Database.close()` closes the connection the current thread opened. A
  thread's connection is also closed when the thread exits, so you only need
  this call to release the connection earlier.
- `Database.close_all()` closes every connection of the global configuration,
  from any thread. Call it at shutdown.

Neither call ends the configuration: the next statement opens a new connection.

!!! note "Closing connections that other threads are using"
    `Database.close_all()`, `Database.configure()` and the end of a
    `Database.using()` block close connections that other threads opened, but
    never in the middle of a statement: a connection that is running a
    statement is closed by its own thread as soon as the statement finishes,
    and that thread's next statement opens a new connection. A transaction
    open in another thread loses its connection between two statements; the
    transaction then fails with `DatabaseError` and nothing it did is
    committed. Cursors returned by `Database.execute()` and
    `Database.execute_read()` are not covered: finish reading them before you
    close connections. A query whose rows are being read at that moment can
    fail too, so close connections that other threads are reading from only
    when an error there is acceptable, for example at shutdown.

```python
Database.close_all()
Database.status()["open_connections"]  # -> 0
Database.tables()                      # -> ['notes']
Database.status()["open_connections"]  # -> 1
Database.close_all()
```

## Defining models

A model is a subclass of `Model` whose class attributes are field instances.
Each model maps to one table and each field to one column.

```python
import datetime
import enum

from obele import (
    BooleanField, Database, DateTimeField, EnumField, IntegerField,
    JSONField, Model, RealField, SlugField, TextField,
)

Database.configure(":memory:")


class Status(enum.Enum):
    DRAFT = "draft"
    PUBLISHED = "published"


class Article(Model):
    table_name = "articles"

    slug = SlugField(unique=True)
    title = TextField(max_length=200)
    section = TextField(default="news", index=True)
    status = EnumField(enum_class=Status, default=Status.DRAFT)
    rating = IntegerField(min_value=1, max_value=5, nullable=True)
    price = RealField(default=0.0)
    featured = BooleanField(default=False)
    tags = JSONField(default=list)
    created = DateTimeField(default=datetime.datetime.now)

    unique_together = [("section", "title")]
    index_together = [("section", "created")]
    check_constraints = ["price >= 0"]


Article.create_table()
```

`create_table()` runs this statement (reformatted here) and then creates the
indexes `idx_articles_section` and `idx_articles_section_created`:

```sql
CREATE TABLE IF NOT EXISTS articles (
    slug TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    section TEXT NOT NULL DEFAULT 'news',
    status TEXT NOT NULL DEFAULT 'draft',
    rating INTEGER,
    price REAL NOT NULL DEFAULT 0.0,
    featured INTEGER NOT NULL DEFAULT 0,
    tags TEXT NOT NULL,
    created TEXT NOT NULL,
    id INTEGER PRIMARY KEY,
    UNIQUE (section, title),
    CHECK (price >= 0)
)
```

### Model options

| Class attribute | Meaning |
| --- | --- |
| `table_name` | Table name. Defaults to the class name in lower case. Must be a plain identifier (letters, digits, underscores) that is not an SQL keyword: obele does not quote names, so a class named `Order` or `Group` needs a `table_name` such as `orders`, and a field named after a keyword (`when`, `order`, `group`, ...) needs a `column_name`. |
| `unique_together` | List of tuples of field names. Each tuple becomes a table-level `UNIQUE` constraint. |
| `index_together` | List of tuples of field names. Each tuple becomes a multi-column index named `idx_<table>_<col>_<col>`. |
| `check_constraints` | List of raw SQL expressions. Each becomes a table-level `CHECK`. The text is placed in the statement as written, so never build it from user input. |

A name in `unique_together` or `index_together` that is not a field raises
`TypeError` when the class is defined.

### Field types

| Field | Column type | Python value | Extra options |
| --- | --- | --- | --- |
| `IntegerField` | `INTEGER` | `int` | `min_value`, `max_value` |
| `RealField` | `REAL` | `float` | `min_value`, `max_value` |
| `TextField` | `TEXT` | `str` | `max_length` |
| `BlobField` | `BLOB` | `bytes` | |
| `BooleanField` | `INTEGER` (0 or 1) | `bool` | |
| `DecimalField` | `TEXT` | `decimal.Decimal` | |
| `UUIDField` | `TEXT` | `uuid.UUID` | |
| `DateTimeField` | `TEXT` (ISO 8601) | `datetime.datetime` | |
| `DateField` | `TEXT` (ISO 8601) | `datetime.date` | |
| `TimeField` | `TEXT` (ISO 8601) | `datetime.time` | |
| `TimestampField` | `INTEGER` (Unix seconds) | `datetime.datetime` | |
| `JSONField` | `TEXT` (JSON) | any JSON value | |
| `PickleField` | `BLOB` (pickle) | any picklable object | |
| `EnumField` | `TEXT` (the member's value) | member of `enum_class` | `enum_class` (required) |
| `SlugField` | `TEXT` | `str`, lower-case words joined by hyphens | `max_length` (default 255) |
| `EmailField` | `TEXT` | `str` in e-mail address form | `max_length` (default 254) |
| `IPAddressField` | `TEXT` | `ipaddress.IPv4Address` or `IPv6Address` | |
| `ForeignKeyField` | type of the target's primary key | the target's key value, or the related instance | `to` (required), `on_delete`, `related_name` |

Points that are easy to get wrong:

- `DecimalField` stores text, so SQL compares and sorts it as text:
  `"10.10"` sorts before `"9"`, and `Decimal("10.1")` does not match a stored
  `"10.10"`. Store values at a fixed scale if you filter on equality, and sort
  numerically in Python.
- `TimestampField` stores whole seconds. The fraction is dropped, always
  rounding down, also for instants before 1970. A naive `datetime` is read as
  local time when stored; values loaded from the database are timezone-aware
  UTC datetimes. Instants before 1970 and far in the future work on every
  platform. The field also accepts a Unix epoch number; NaN, infinity and
  numbers outside the years 1 to 9999 raise `FieldValidationError`. A
  `datetime` whose UTC offset places it before 0001-01-01 or after 9999-12-31
  in UTC cannot be stored: `save()`, `create()`, `update()` and
  `bulk_create()` raise `FieldValidationError`. It is still accepted as a
  filter value.
- `IPAddressField` takes an `ipaddress` address object or an address string.
  A value with a prefix length, such as `"10.0.0.1/24"` or an
  `IPv4Interface`, raises `FieldValidationError`.
- `DateTimeField` has no automatic default. Use `default=datetime.datetime.now`
  (or see [`TimestampMixin`](#mixins)).
- `JSONField` and `PickleField` keep the value you assign unchanged and detect
  in-place changes (`article.tags.append("x")`) when you save.
- `PickleField` unpickles whatever the column holds. Read the
  [security notes](#security-notes) before using it.

!!! note "How `DateTimeField` and `IPAddressField` compare and sort"
    Both fields store text, chosen so that comparisons work:

    - `DateTimeField` stores an aware `datetime` in UTC and returns it as an
      aware UTC `datetime` for the same instant. Filter values are converted
      the same way, so equality, `gt`/`lt` and `order_by()` compare instants
      whatever offset you pass. A naive `datetime` is stored as it is; do not
      mix naive and aware values in one column. Rows written by obele 1.x
      with other offsets still load, and `bulk_update()` over them rewrites
      them in UTC.
    - `IPAddressField` stores the address's usual text form. Queries built by
      obele order and compare it numerically (`order_by()`, `gt`/`lt`/`range`,
      `Min`/`Max`, cursor pagination): IPv4 before IPv6, `"9.0.0.1"` before
      `"10.0.0.2"`. Equality compares the text. In raw SQL, ask for this
      order with `COLLATE obele_ip` (`ORDER BY ip COLLATE obele_ip`); every
      connection obele opens knows that collation. Sorting calls Python for
      each comparison, so it is slower than a text sort over many rows; an
      index created as `CREATE INDEX ... ON visit (ip COLLATE obele_ip)`
      serves this order and range filters, but tools that do not register
      the collation can then no longer write to the table.

    ```python
    from obele import IPAddressField

    utc = datetime.timezone.utc
    plus_two = datetime.timezone(datetime.timedelta(hours=2))


    class Visit(Model):
        at = DateTimeField()
        ip = IPAddressField()


    Visit.create_table()
    Visit.create(at=datetime.datetime(2026, 1, 1, 12, 0, tzinfo=utc), ip="10.0.0.2")
    Visit.create(at=datetime.datetime(2026, 1, 1, 13, 0, tzinfo=plus_two), ip="9.0.0.1")  # 11:00 UTC

    noon = datetime.datetime(2026, 1, 1, 14, 0, tzinfo=plus_two)  # the same instant as 12:00 UTC
    Visit.filter(at=noon).count()                    # -> 1
    Visit.get(ip="9.0.0.1").at.hour                  # -> 11

    [str(visit.ip) for visit in Visit.order_by("at").all()]   # -> ['9.0.0.1', '10.0.0.2']
    [str(visit.ip) for visit in Visit.order_by("ip").all()]   # -> ['9.0.0.1', '10.0.0.2']
    [str(visit.ip) for visit in Visit.filter(ip__gt="9.255.255.255").all()]  # -> ['10.0.0.2']
    ```

### Common field options

All options are keyword-only.

| Option | Default | Meaning |
| --- | --- | --- |
| `primary_key` | `False` | Make this column the table's primary key. |
| `nullable` | `False` | Allow `None`. Columns are `NOT NULL` unless you set this. |
| `default` | none | Value used when the field is not passed to the constructor, or a zero-argument callable called for each new instance. A `list`, `dict` or `set` default is copied for each instance. Simple values are also written to the column's `DEFAULT` clause. |
| `db_default` | `None` | Raw SQL expression for the column's `DEFAULT` clause, for example `"CURRENT_TIMESTAMP"`. It applies to rows inserted without the column: rows created through the model when the field was never given a value, `bulk_create()` rows without the key, rows added by other programs or by `migrate()`. |
| `unique` | `False` | Add a `UNIQUE` constraint. |
| `index` | `False` | Create an index named `idx_<table>_<column>`. |
| `column_name` | attribute name | Column name, when it differs from the attribute. |
| `choices` | `None` | Permitted values. |
| `validators` | `None` | Callables that take the value and raise `FieldValidationError` to reject it. |
| `check` | `None` | Raw SQL `CHECK` expression for the column. |

!!! note "`db_default` and rows created through the model"
    `create()`, `save()` of a new instance, `get_or_create()`,
    `update_or_create()` and `upsert()` leave a field with a `db_default` out
    of the `INSERT` when it was never given a value, so the database applies
    its default, and they read the stored value back onto the instance. Such
    a field may be omitted even when it is not nullable. Assigning `None`
    explicitly stores NULL.

    ```python
    class Draft(Model):
        title = TextField()
        state = TextField(db_default="'new'")


    Draft.create_table()
    Draft.create(title="one").state                 # -> 'new'
    Draft.bulk_create([{"title": "two"}])[0].state  # -> 'new'
    ```

### When values are checked

Assigning to a field (or passing it to the constructor) converts the value to
the field's Python type at once and raises `FieldValidationError` if that is
impossible or if `None` is given to a non-nullable field. The remaining rules
(`choices`, `validators`, `min_value`, `max_value`, `max_length`, slug and
e-mail format, and required fields that were never set) are checked by
`save()`. `save()` also rejects an `IntegerField` value outside SQLite's
64-bit integer range. The check applies to the value that is bound to SQLite,
so a subclass whose `to_db()` stores the integer in another form, such as
text, is not limited.

```python
from obele import FieldValidationError

article = Article(slug="first-post", title="First post", rating="4")
article.rating  # -> 4
article.status  # -> <Status.DRAFT: 'draft'>
article.tags    # -> []

try:
    article.rating = "four"
except FieldValidationError as exc:
    print(exc)

article.rating = 9  # accepted here, rejected by save()
try:
    article.save()
except FieldValidationError as exc:
    print(exc)
```

```text
Cannot convert 'four' to int for field 'rating'
Field 'rating' must be <= 5, got 9
```

`IntegerField` accepts `"4"` and `4.0` but rejects `4.5` and booleans.
`BooleanField` accepts `True`/`False`, `0`/`1` and the strings `"1"`, `"true"`,
`"yes"`, `"on"`, `"0"`, `"false"`, `"no"`, `"off"` in any case.

Passing a name that is not a field to the constructor raises `TypeError`.

### Primary keys

A model that declares no primary key gets an integer field named `id`. SQLite
assigns its value on insert.

To choose the key yourself, set `primary_key=True` on one field. Only one
field may be the primary key; declaring two raises `TypeError`.

- An integer key left as `None` is assigned by SQLite.
- Any other key type must have a value before `save()`: pass it, or give the
  field a `default`.

Every instance has a `pk` property that reads and writes the primary key
whatever the field is called.

```python
import uuid

from obele import UUIDField


class Token(Model):
    key = UUIDField(primary_key=True, default=uuid.uuid4)
    label = TextField()


Token.create_table()
token = Token.create(label="api")
token.pk == token.key          # -> True
type(token.pk).__name__        # -> 'UUID'

article = Article.create(slug="second-post", title="Second post")
article.pk  # -> 1
article.id  # -> 1
```

Two instances are equal when they have the same class and the same primary
key. An unsaved instance is equal only to itself.

## Creating, reading, updating and deleting rows

The examples in this section use this model:

```python
from obele import BooleanField, Database, IntegerField, JSONField, Model, TextField

Database.configure(":memory:")


class User(Model):
    table_name = "users"

    email = TextField(unique=True)
    name = TextField()
    age = IntegerField(nullable=True)
    active = BooleanField(default=True)
    settings = JSONField(default=dict)


User.create_table()
```

### Creating

`Model.create(**fields)` builds an instance, saves it and returns it. Building
an instance yourself and calling `save()` does the same in two steps.

```python
alice = User.create(email="alice@example.com", name="Alice", age=30)
alice.pk  # -> 1

bob = User(email="bob@example.com", name="Bob")
bob.pk  # -> None
bob.save()
bob.pk  # -> 2
```

`save()` returns `None`. It raises `FieldValidationError` when a value fails
validation and `IntegrityError` when SQLite rejects the row, for example for a
duplicate value in a unique column:

```python
from obele import IntegrityError

try:
    User.create(email="alice@example.com", name="Another Alice")
except IntegrityError as exc:
    print(exc)
```

```text
UNIQUE constraint failed: users.email
```

### Updating and dirty tracking

Change attributes and call `save()`. An instance remembers the values it was
loaded or last saved with, and `save()` writes only the columns that changed.
If nothing changed, no statement is sent.

```python
alice.age = 31
alice.dirty_fields  # -> {'age': 31}
alice.is_dirty      # -> True
alice.save()        # UPDATE users SET age = ? WHERE id = ?
alice.is_dirty      # -> False

alice.settings["theme"] = "dark"  # in-place change to a JSON value
alice.dirty_fields  # -> {'settings': {'theme': 'dark'}}
alice.save()
```

For an unsaved instance `dirty_fields` lists every field except the primary
key.

If the instance has changes but its row no longer exists, for example because
another part of the program deleted it, `save()` raises `RecordNotFoundError`
and writes nothing. An instance without changes sends no statement, so it
does not notice the missing row. An update that a trigger handles (an
`INSTEAD OF UPDATE` trigger on a view, or `RAISE(IGNORE)`) is not a missing
row: `save()` succeeds, even when the trigger left the row unchanged.

```python
from obele import RecordNotFoundError

temp = User.create(email="temp@example.com", name="Temp")
User.filter(id=temp.pk).delete()  # removes the row, not the instance
temp.name = "Renamed"
try:
    temp.save()
except RecordNotFoundError as exc:
    print(exc)
```

```text
User with pk=3 no longer exists; its changes were not saved
```

### Refreshing

`refresh()` reloads all fields of an instance from the database and drops any
unsaved changes and cached related objects. It raises `RecordNotFoundError`
if the instance was never saved or its row no longer exists.

```python
User.filter(id=alice.pk).update(name="Alicia")  # changes the row, not the instance
alice.name  # -> 'Alice'
alice.refresh()
alice.name  # -> 'Alicia'
```

### Deleting

`delete()` removes the row. Afterwards the instance has no primary key and
counts as unsaved, so calling `save()` on it would insert a new row.
Deleting an unsaved instance raises `RecordNotFoundError`.

```python
bob.delete()
bob.pk        # -> None
User.count()  # -> 1
```

SQLite assigns integer keys as "largest existing key plus one", so the key of
a deleted last row is given out again: the next user created here gets the
primary key 2 that Bob had.

### Fetching one row

| Call | Returns | Raises |
| --- | --- | --- |
| `Model.get(**lookups)` | the single matching instance | `RecordNotFoundError` if none match, `MultipleResultsError` if several do |
| `Model.get_or_none(**lookups)` | the instance, or `None` if none match | `MultipleResultsError` if several match |
| `Model.get_by_pk(value)` | the instance with that primary key | `RecordNotFoundError` |

The keyword arguments are the same lookups that [`filter()`](#queries) takes.

```python
from obele import RecordNotFoundError

User.get(email="alice@example.com")          # -> <User pk=1>
User.get_or_none(email="nobody@example.com") # -> None
User.get_by_pk(1).name                       # -> 'Alicia'

try:
    User.get(age__gt=100)
except RecordNotFoundError as exc:
    print(exc)
```

```text
No User matches the given query
```

### Get or create, update or create

Both take the fields to look up as keyword arguments and extra values in
`defaults`, run inside a transaction, and return `(instance, created)`.

- `get_or_create` returns the matching row. If there is none, it creates one
  from the lookup fields plus `defaults`.
- `update_or_create` applies `defaults` to the matching row and saves it. If
  there is none, it creates one the same way.

```python
carol, created = User.get_or_create(email="carol@example.com", defaults={"name": "Carol"})
created  # -> True
carol, created = User.get_or_create(email="carol@example.com", defaults={"name": "Ignored"})
(carol.name, created)  # -> ('Carol', False)

carol, created = User.update_or_create(email="carol@example.com", defaults={"age": 41})
(carol.pk, carol.age, created)  # -> (2, 41, False)
```

Use plain field names as keyword arguments here: they are also passed to the
constructor when the row has to be created.

### Upsert

`upsert()` inserts a row or, if it conflicts with an existing one, updates
that row, in a single `INSERT ... ON CONFLICT` statement. It returns the
stored row as a new instance.

- `conflict_fields` names the unique column or columns that identify a
  conflict. It defaults to the primary key when you pass one, otherwise to the
  first `unique=True` field among the keyword arguments. With neither,
  `upsert()` raises `ValueError`.
- `update_fields` lists the fields to overwrite on conflict. By default only
  the fields you pass are overwritten (the conflict fields and the primary
  key never are); fields you leave out keep their stored values. An empty
  list leaves the existing row unchanged.
- The keyword arguments must describe a complete row, because they are
  inserted as they are when there is no conflict. Leaving out a required
  field raises `FieldValidationError`.

```python
carol = User.upsert(email="carol@example.com", name="Caroline")
(carol.pk, carol.name, carol.age)  # -> (2, 'Caroline', 41)

carol = User.upsert(email="carol@example.com", name="Not used", age=42, update_fields=["age"])
(carol.name, carol.age)  # -> ('Caroline', 42)

dave = User.upsert(email="dave@example.com", name="Dave")
dave.pk  # -> 3

same = User.upsert(email="dave@example.com", name="Changed", update_fields=[])
same.name  # -> 'Dave'
```

`upsert()` does not send [signals](#signals) and does not run the `save()`
method, so [mixins](#mixins) that hook into `save()` do not apply.

An `upsert()` that hits a soft-deleted row of a
[`SoftDeleteMixin`](#softdeletemixin) model updates the fields you pass but
does not restore the row: it stays deleted and hidden from the default
queries. Pass `is_deleted=False, deleted_at=None` in the same call, or call
`restore()` on the returned instance, to bring it back.

### Bulk create and bulk update

`bulk_create()` takes a list of dictionaries and inserts them with multi-row
`INSERT` statements in one transaction. It returns the created instances in
input order, with primary keys set. Values are converted and validated like
attribute assignment unless you pass `validate=False`. All problems, including
unknown keys, are reported together in one `FieldValidationError`, and nothing
is inserted. Dictionaries with the same set of keys are inserted together, so
when the key sets differ, primary keys are not necessarily assigned in input
order.

`bulk_update()` takes instances, writes the named fields (all non-key fields
when `fields` is omitted) for each one in a single transaction, and returns
the number of rows updated. Instances without a primary key are skipped.

Neither sends signals.

```python
new_users = User.bulk_create([
    {"email": "erin@example.com", "name": "Erin", "age": 25},
    {"email": "frank@example.com", "name": "Frank"},
])
[user.pk for user in new_users]  # -> [4, 5]

for user in new_users:
    user.active = False
User.bulk_update(new_users, fields=["active"])  # -> 2
User.filter(active=False).count()               # -> 2
```

### Converting to a dictionary

`to_dict()` returns `{field_name: value}` with Python values.
`to_dict(mode="db")`, or the shorthand `to_db_dict()`, returns the values as
they are stored. [Annotations](#expressions-and-aggregates) are included unless
you pass `include_annotations=False`.

```python
print(alice.to_dict())
print(alice.to_db_dict())
```

```text
{'email': 'alice@example.com', 'name': 'Alicia', 'age': 31, 'active': True, 'settings': {'theme': 'dark'}, 'id': 1}
{'email': 'alice@example.com', 'name': 'Alicia', 'age': 31, 'active': 1, 'settings': '{"theme":"dark"}', 'id': 1}
```

## Queries

Queries are built with `QuerySet` objects. `Model.filter()`, `Model.exclude()`,
`Model.order_by()` and the other building methods each return a new
`QuerySet`; nothing is sent to the database until you ask for results. A
`QuerySet` is never changed by the methods you call on it, so you can keep a
partial query and extend it several ways.

All `QuerySet` methods except `update()`, `delete()` and the set operations
are also available on the model class: `Product.count()` is short for "count
all rows". To update or delete through the class, start with an empty
`filter()`: `Product.filter().delete()`.

!!! note
    `all()` runs the query and returns a `list`. It is not a query builder
    step, so `Product.all().filter(...)` does not work. Use
    `Product.filter(...).all()`.

The examples in this section use this data. [Expressions and aggregates](#expressions-and-aggregates) and
[Pagination](#pagination) use it as well:

```python
from obele import BooleanField, Database, IntegerField, Model, RealField, TextField

Database.configure(":memory:")


class Product(Model):
    table_name = "products"

    name = TextField()
    category = TextField()
    price = RealField()
    stock = IntegerField(default=0)
    discontinued = BooleanField(default=False)
    note = TextField(nullable=True)


Product.create_table()
Product.bulk_create([
    {"name": "Laptop", "category": "computers", "price": 1200.0, "stock": 5},
    {"name": "Mouse", "category": "accessories", "price": 25.0, "stock": 150},
    {"name": "Keyboard", "category": "accessories", "price": 75.0, "stock": 40},
    {"name": "Monitor", "category": "computers", "price": 300.0, "stock": 0},
    {"name": "USB cable", "category": "accessories", "price": 8.5, "stock": 500},
])
Product.filter(name="Keyboard").update(note="50% off")
Product.filter(name="Monitor").update(discontinued=True)


def names(queryset):
    """Return the product names of a queryset, in primary-key order."""
    return queryset.order_by("id").values_list("name", flat=True).all()
```

### Filtering

`filter()` keeps the rows that match all the given conditions. `exclude()`
drops the rows that match all the given conditions together, that is
`NOT (a AND b)`. Chained calls are combined with `AND`.

```python
names(Product.filter(category="accessories", price__lt=50))   # -> ['Mouse', 'USB cable']
names(Product.exclude(category="accessories", price__lt=50))  # -> ['Laptop', 'Keyboard', 'Monitor']
names(Product.filter(category="computers").exclude(discontinued=True))  # -> ['Laptop']
```

A condition is written `field__lookup=value`. Without a lookup, `exact` is
used. Values are converted the way the field stores them, so you can pass an
enum member, a `datetime`, a `Decimal` or a model instance.

### Lookups

| Lookup | SQL | Notes |
| --- | --- | --- |
| `exact` (default) | `=` | `None` becomes `IS NULL`. |
| `ne` | `IS NOT` | Rows where the field is NULL match too. `None` becomes `IS NOT NULL`. |
| `gt`, `gte`, `lt`, `lte` | `>`, `>=`, `<`, `<=` | `None` raises `ValueError`. |
| `between`, `range` | `BETWEEN ? AND ?` | Takes a two-element list or tuple. Both ends are included. A `None` end raises `ValueError`. |
| `in` | `IN (...)` | Takes an iterable, a `QuerySet` or a `Subquery`. A `None` in the iterable matches NULL. An empty iterable matches no rows. Lists of any length work. |
| `not_in` | `NOT IN (...)` | Same arguments. Matches exactly the rows `in` does not, so NULL rows match unless the list holds `None`. An empty iterable matches every row. |
| `is_null` | `IS NULL` / `IS NOT NULL` | `True` selects NULL, `False` selects non-NULL. |
| `contains` | `GLOB '*value*'` | Case-sensitive substring. |
| `startswith` | `GLOB 'value*'` | Case-sensitive prefix. |
| `endswith` | `GLOB '*value'` | Case-sensitive suffix. |
| `icontains` | `LIKE '%value%'` | Substring, ignoring ASCII case. |
| `istartswith` | `LIKE 'value%'` | Prefix, ignoring ASCII case. |
| `iendswith` | `LIKE '%value'` | Suffix, ignoring ASCII case. |
| `iexact` | `LIKE 'value'` | Whole value, ignoring ASCII case. |
| `like` | `LIKE` | Your own pattern: `%` matches any run of characters, `_` one character. Ignores ASCII case. |
| `glob` | `GLOB` | Your own pattern: `*`, `?` and `[...]`. Case-sensitive. |
| `regex` | `REGEXP` | A Python regular expression, applied with `re.search` to the text form of the value. Case-sensitive unless the pattern says otherwise. Never matches NULL. A pattern that does not compile, or is not a string, raises `ValueError` when the filter is built. |

Case rules in detail:

- `contains`, `startswith` and `endswith` are case-sensitive.
  `name__contains="ali"` does not match `"Alice"`. (In obele 1.x these
  lookups ignored ASCII case.)
- The `i` variants and `like` fold case for the ASCII letters A to Z only,
  as SQLite's `LIKE` does. `"É"` and `"é"` are different to them.
- In the eight `contains`-style lookups the value is always literal text:
  `%`, `_`, `*`, `?` and `[` have no special meaning. Only `like`, `glob`
  and `regex` take patterns.
- The `contains`-style lookups, `like`, `glob` and `regex` reject `None` with
  `ValueError`; use `is_null`.

```python
names(Product.filter(name__contains="m"))       # -> []
names(Product.filter(name__icontains="m"))      # -> ['Mouse', 'Monitor']
names(Product.filter(name__startswith="M"))     # -> ['Mouse', 'Monitor']
names(Product.filter(name__endswith="e"))       # -> ['Mouse', 'USB cable']
names(Product.filter(name__iexact="laptop"))    # -> ['Laptop']
names(Product.filter(note__contains="50%"))     # -> ['Keyboard']

names(Product.filter(name__like="m%"))          # -> ['Mouse', 'Monitor']
names(Product.filter(name__glob="[KL]*"))       # -> ['Laptop', 'Keyboard']
names(Product.filter(name__regex=r"^[A-Z]{3}\b"))  # -> ['USB cable']

names(Product.filter(price__between=(25, 300)))            # -> ['Mouse', 'Keyboard', 'Monitor']
names(Product.filter(name__in=["Mouse", "Laptop"]))        # -> ['Laptop', 'Mouse']
names(Product.filter(category__not_in=["accessories"]))    # -> ['Laptop', 'Monitor']
names(Product.filter(note__is_null=False))                 # -> ['Keyboard']
names(Product.filter(note=None))                           # -> ['Laptop', 'Mouse', 'Monitor', 'USB cable']
names(Product.filter(stock__ne=0))                         # -> ['Laptop', 'Mouse', 'Keyboard', 'USB cable']
```

!!! note "Negative conditions and NULL"
    A negative condition leaves out only the rows for which the positive
    condition is true. `exclude(note="x")`, `filter(~Q(note="x"))`,
    `filter(note__ne="x")` and `filter(note__not_in=["x"])` therefore keep
    the rows where `note` is NULL, and `~~Q(x)` matches the same rows as
    `Q(x)`. A `None` inside an `in`/`not_in` list stands for NULL, and NULLs
    returned by an `in`/`not_in` subquery are ignored.

    ```python
    from obele import Q

    names(Product.exclude(note="50% off"))                  # -> ['Laptop', 'Mouse', 'Monitor', 'USB cable']
    names(Product.filter(note__ne="50% off"))               # -> ['Laptop', 'Mouse', 'Monitor', 'USB cable']
    names(Product.filter(note__not_in=["50% off", None]))   # -> []
    names(Product.filter(note__in=["50% off", None]))       # -> ['Laptop', 'Mouse', 'Keyboard', 'Monitor', 'USB cable']
    ```

An `in` or `not_in` list can be as long as you like: a list of more than 900
numbers or strings is sent to SQLite as one JSON parameter, so SQLite's limit
on bound parameters does not apply.

A name that is neither a field nor a lookup raises `ValueError`.

Conditions can follow a foreign key in either direction with `__`; see
[Relationships](#relationships).

### Q objects

`Q` objects hold conditions that you combine with `|` (OR), `&` (AND) and
`~` (NOT). Pass them to `filter()` or `exclude()` as positional arguments,
before any keyword conditions.

```python
from obele import Q

names(Product.filter(Q(price__lt=10) | Q(price__gt=1000)))             # -> ['Laptop', 'USB cable']
names(Product.filter(~Q(category="computers"), stock__gte=100))        # -> ['Mouse', 'USB cable']
names(Product.filter(Q(note__ne="50% off") | Q(note__is_null=True)))   # -> ['Laptop', 'Mouse', 'Monitor', 'USB cable']
```

An empty `Q()` adds no condition, wherever it appears: filtered on, excluded,
negated or combined with another `Q`. That makes it a safe starting value
when you build a condition in a loop.

```python
wanted = Q()
for name in ["Mouse", "Laptop"]:
    wanted |= Q(name=name)
names(Product.filter(wanted))   # -> ['Laptop', 'Mouse']

Product.filter(Q()).count()     # -> 5
Product.exclude(Q()).count()    # -> 5
Product.filter(~Q()).count()    # -> 5
```

### Ordering

`order_by()` takes field names; prefix a name with `-` for descending order.
Each call adds to the existing ordering, and calling it with no arguments
clears the ordering. Without `order_by()` the row order is whatever SQLite
produces.

```python
ordered = Product.order_by("category", "-price")
ordered.values_list("name", flat=True).all()  # -> ['Keyboard', 'Mouse', 'USB cable', 'Laptop', 'Monitor']
ordered.order_by().as_sql()[0]                # -> 'SELECT products.* FROM products'
```

You can also order by an [annotation](#expressions-and-aggregates) or by a
field of a related model (`order_by("author__name")`).

### Limiting and slicing

`limit(n)` and `offset(n)` set `LIMIT` and `OFFSET`. Slices do the same and
return a new `QuerySet` without running it. An integer index runs the query
and returns one row.

```python
by_price = Product.order_by("price")

by_price.limit(2).values_list("name", flat=True).all()            # -> ['USB cable', 'Mouse']
by_price.offset(1).limit(2).values_list("name", flat=True).all()  # -> ['Mouse', 'Keyboard']
by_price[1:3].values_list("name", flat=True).all()                # -> ['Mouse', 'Keyboard']
by_price[0].name                                                  # -> 'USB cable'
```

Limits, offsets, slice bounds and indexes must be non-negative integers:
other types raise `TypeError`, negative numbers and slice steps raise
`ValueError`, and an index past the last row raises `IndexError`.

### Getting results

| Call | Returns |
| --- | --- |
| `all()` | A `list` of all rows. |
| iteration (`for row in qs`) | Every row. The whole result is fetched before the loop body first runs, so the body may save or delete the rows. Rows become objects as the loop advances, but a loop that stops early has still read every row: use `first()`, `exists()`, a slice or `iterator()` when you need only the first rows. |
| `iterator(chunk_size=2000)` | Rows streamed in chunks of `chunk_size` while the query is still running. For large results that you only read. |
| `first()` | The first row, or `None`. |
| `last()` | The last row, or `None`. Reverses the ordering (primary-key order when there is none). On a limited or offset queryset, the last row of that window. |
| `get(**lookups)` | Exactly one row; raises `RecordNotFoundError` or `MultipleResultsError`. |
| `latest(field=None)` | The row with the largest value of `field` (default: the primary key), ignoring any `order_by()`. Raises `RecordNotFoundError` when there are no rows and `ValueError` on a limited or sliced queryset. |
| `earliest(field=None)` | The row with the smallest value; otherwise like `latest()`. |
| `count()` | The number of rows, from `SELECT COUNT(*)`. |
| `exists()` | `True` if at least one row matches. |
| `in_bulk(values=None, field=None)` | A `dict` mapping `field` (default: the primary key) to the row, for the given values or for all rows. |

`len(qs)` calls `count()` and `bool(qs)` calls `exists()`. Because of that,
`list(qs)` sends a `COUNT` query in addition to the `SELECT`; prefer
`qs.all()`.

```python
cheap = Product.filter(price__lt=100)

cheap.count()                           # -> 3
cheap.exists()                          # -> True
cheap.order_by("price").first().name    # -> 'USB cable'
cheap.order_by("price").last().name     # -> 'Keyboard'
Product.latest("price").name            # -> 'Laptop'
Product.earliest("price").name          # -> 'USB cable'
Product.filter(price__gt=5000).first()  # -> None
Product.in_bulk([1, 4])                 # -> {1: <Product pk=1>, 4: <Product pk=4>}

for product in Product.order_by("id").iterator(chunk_size=2):
    print(product.id, product.name)
```

```text
1 Laptop
2 Mouse
3 Keyboard
4 Monitor
5 USB cable
```

Iterating the queryset itself is the form to use when the loop changes rows:

```python
for product in Product.filter(category="computers"):  # both rows are fetched first
    product.note = "checked"
    product.save()

Product.filter(note="checked").count()  # -> 2
```

!!! warning "Do not write inside an `iterator()` loop"
    `iterator()` and `aiterator()` read from a `SELECT` that is still
    running. Saving or deleting rows of the same table inside the loop can
    return a changed row again, and in async code it can fail with a
    "database table is locked" error. Use them for reading only; iterate the
    queryset itself, or call `all()`, when the loop writes.

### Choosing columns

`values()` returns dictionaries and `values_list()` returns tuples instead of
model instances. Name the fields you want; with no names you get every field.
`values_list(field, flat=True)` returns bare values.

```python
Product.filter(stock=0).values("name", "price").all()  # -> [{'name': 'Monitor', 'price': 300.0}]
Product.order_by("id").limit(2).values_list("id", "name").all()  # -> [(1, 'Laptop'), (2, 'Mouse')]
Product.order_by("category").distinct().values_list("category", flat=True).all()  # -> ['accessories', 'computers']
```

`distinct()` adds `SELECT DISTINCT`, which removes duplicate result rows.

`only()` and `defer()` still return model instances but load fewer columns.
`only("name")` loads the named fields plus the primary key; `defer("note")`
loads everything except the named fields. Fields that were not loaded are
`None` on the instance and are not fetched later; call `refresh()` to load
them. `defer()` refuses the primary key with `ValueError`.

```python
light = Product.only("name").get(id=1)
(light.name, light.price)  # -> ('Laptop', None)
light.refresh()
light.price  # -> 1200.0
```

### Updating and deleting many rows

`QuerySet.update(**fields)` runs one `UPDATE` for all matching rows and
returns the number of rows changed. Values are converted and validated like
attribute assignment (pass `validate=False` to skip that), or can be
[expressions](#expressions-and-aggregates). `QuerySet.delete()` runs one
`DELETE` and returns the number of rows removed.

```python
Product.filter(category="accessories").update(note="clearance")  # -> 3
Product.filter(discontinued=True).delete()                        # -> 1
Product.count()                                                   # -> 4
```

Both work on a filtered queryset only: they raise `ValueError` after
`limit()`, `offset()`, `group_by()`, `having()`, or a condition that follows a
relationship. To restrict by a related table, use an `in` lookup with a
queryset, as shown under [Relationships](#relationships).

Neither sends signals or calls `save()` or `delete()` on instances, and
loaded instances are not refreshed.

### Raw SQL that returns models

`Model.raw(sql, params)` runs a `SELECT` and returns a list of model
instances. Result columns are matched to fields by column name; fields without
a matching column are `None`.

```python
Product.raw("SELECT * FROM products WHERE price > ? ORDER BY price", [50])  # -> [<Product pk=3>, <Product pk=1>]
```

### Inspecting a query

`as_sql()` returns the `(sql, params)` pair a queryset would run, and
`explain()` returns SQLite's `EXPLAIN QUERY PLAN` output as indented text
(its wording depends on the SQLite version).

```python
query = Product.filter(price__gt=100).order_by("-price").limit(2)
print(query.as_sql())
print(query.explain())
```

```text
('SELECT products.* FROM products WHERE (products.price > ?) ORDER BY products.price DESC LIMIT 2', [100])
  SCAN products
  USE TEMP B-TREE FOR ORDER BY
```

## Expressions and aggregates

Expressions let the database compute values: in conditions, in updates and as
extra result columns. This section uses the products from [Queries](#queries).

### Field references and arithmetic

`F("field")` stands for a column of the current row. Expressions combine with
`+`, `-`, `*`, `/` and `%`, with each other or with plain Python values.

```python
from obele import F

names(Product.filter(stock__gt=F("price")))      # -> ['Mouse', 'USB cable']
names(Product.filter(price__gt=F("stock") * 2))  # -> ['Laptop', 'Monitor']

Product.filter(name="Mouse").update(stock=F("stock") - 1)  # -> 1
Product.get(name="Mouse").stock                             # -> 149
```

An update with `F()` is computed by SQLite in one statement, so concurrent
writers cannot lose each other's changes the way read-modify-write code can.

### Annotations

`annotate(alias=expression)` adds a computed column to each result. The value
is available as an attribute of the instance, appears in `to_dict()`, and can
be named in `values()`, `values_list()` and `order_by()`. A condition on the
alias works in `filter()` when the expression is computed per row; use
`having()` when it is an aggregate.

The building blocks are:

| Expression | Produces |
| --- | --- |
| `F("field")` | A column. `F("author__name")` follows a relationship. |
| `Value(x)` | The Python value `x`, passed as a bound parameter. |
| `Func("NAME", *args)` | A call to the SQL function `NAME`. |
| `RawSQL("sql", params)` | The SQL text as written, with optional parameters. |
| `Count`, `Sum`, `Avg`, `Min`, `Max` | The SQL aggregate functions. `Count()` with no argument is `COUNT(*)`. |
| `Subquery(queryset, field=None)` | A queryset as a single-column subquery. |

Where an expression is expected, a plain string is read as a field reference
if it names a field of the model or contains `__`. Any other string, and any
other Python value, is a literal. Write `F(...)` or `Value(...)` when you want
to be explicit.

```python
from obele import Func, RawSQL, Value

rows = (
    Product.annotate(
        label=Func("UPPER", "name"),
        worth=F("price") * F("stock"),
        remark=Func("COALESCE", "note", Value("none")),
        band=RawSQL("CASE WHEN price >= ? THEN 'high' ELSE 'low' END", [100]),
    )
    .filter(worth__gt=3500)
    .order_by("-worth")
    .all()
)
for row in rows:
    print(row.label, row.worth, row.remark, row.band)
```

```text
LAPTOP 6000.0 none high
USB CABLE 4250.0 none low
MOUSE 3725.0 none low
```

An alias must be a plain identifier and must not be the name of a field or
column of the model; otherwise `annotate()` raises `ValueError`.

A `filter()` or `having()` condition on an alias is bound to the expression
the alias has when the condition is added. Calling `annotate()` again with the
same alias changes the value in the results, not what the earlier condition
compares:
`Product.annotate(x=F("stock") * 2).filter(x__gt=100).annotate(x=F("stock") * 3)`
still filters on `stock * 2`.

### Aggregates

For one number over a whole queryset, call
`aggregate(function, field)`. The function is one of `"SUM"`, `"AVG"`,
`"MIN"`, `"MAX"` or `"COUNT"`, and the result is a single value (`None` for
an empty set, except for `COUNT`).

```python
Product.aggregate("SUM", "stock")                                  # -> 694
Product.filter(category="computers").aggregate("AVG", "price")     # -> 750.0
Product.filter(price__gt=5000).aggregate("MAX", "price")           # -> None
```

For one row per group, combine `group_by()` with aggregate annotations and
read the result with `values()` or `values_list()`. `having()` filters the
groups; it takes the same conditions as `filter()` and can name annotation
aliases.

```python
from obele import Avg, Count, Max, Min, Sum

summary = Product.group_by("category").annotate(
    items=Count(),
    units=Sum("stock"),
    average=Avg("price"),
    cheapest=Min("price"),
    dearest=Max("price"),
)
for row in summary.order_by("category").values("category", "items", "units", "average", "cheapest", "dearest").all():
    print(row)

summary.having(items__gt=2).values_list("category", flat=True).all()  # -> ['accessories']
```

```text
{'category': 'accessories', 'items': 3, 'units': 689, 'average': 36.166666666666664, 'cheapest': 8.5, 'dearest': 75.0}
{'category': 'computers', 'items': 2, 'units': 5, 'average': 750.0, 'cheapest': 300.0, 'dearest': 1200.0}
```

If you annotate with an aggregate and do not call `group_by()`, the query is
grouped by the model's primary key. That gives one result per model row, which
is what you want when the aggregate runs over a relationship, for example the
number of books per author in [Relationships](#relationships).

### Subqueries

A `QuerySet` can be used as the value of a condition; it becomes a subquery.
By default the subquery selects the primary key, or the single field of a
`values()` or `values_list()` projection. `Subquery(queryset, "field")` picks
the column explicitly.

```python
from obele import Subquery

out_of_stock = Product.filter(stock=0)

names(Product.filter(id__in=out_of_stock))                                    # -> ['Monitor']
names(Product.filter(category__in=out_of_stock.values_list("category")))      # -> ['Laptop', 'Monitor']
names(Product.filter(category__in=Subquery(out_of_stock, "category")))        # -> ['Laptop', 'Monitor']

dearest_accessory = Product.filter(category="accessories").order_by("-price").limit(1)
names(Product.filter(price__gt=Subquery(dearest_accessory, "price")))         # -> ['Laptop', 'Monitor']
```

### Set operations

`union()`, `intersection()` and `difference()` combine two querysets of the
same model with SQL `UNION`, `INTERSECT` and `EXCEPT`. `union(other, all=True)`
keeps duplicates (`UNION ALL`).

```python
cheap = Product.filter(price__lt=50)
accessories = Product.filter(category="accessories")

[p.name for p in cheap.union(accessories).order_by("id").all()]         # -> ['Mouse', 'Keyboard', 'USB cable']
[p.name for p in accessories.difference(cheap).all()]                   # -> ['Keyboard']
[p.name for p in accessories.intersection(cheap).order_by("-id").all()] # -> ['USB cable', 'Mouse']
cheap.union(accessories, all=True).count()                              # -> 5
```

A combined queryset can be ordered, limited, sliced, counted, made distinct
and fetched. Methods that would have to change the inner queries (`filter()`,
`exclude()`, `annotate()`, `values()`, `only()`, `update()`, `delete()` and
similar) raise `ValueError`; apply them to the operands before combining.

## Relationships

`ForeignKeyField` links a row to a row of another model. The column takes the
type of the target's primary key and has the same name as the field (`author`,
not `author_id`). The target's primary key may itself be a foreign key (a
table keyed by its parent); the column then takes the type of the key at the
end of that chain.

```python
from obele import Database, ForeignKeyField, IntegerField, Model, TextField, create_all

Database.configure(":memory:")


class Author(Model):
    name = TextField()
    country = TextField(default="GB")


class Book(Model):
    title = TextField()
    year = IntegerField()
    author = ForeignKeyField(to=Author, related_name="books")
    editor = ForeignKeyField(to=Author, nullable=True, on_delete="SET NULL", related_name="edited_books")


create_all([Author, Book])

austen = Author.create(name="Jane Austen")
achebe = Author.create(name="Chinua Achebe", country="NG")

emma = Book.create(title="Emma", year=1815, author=austen)
Book.create(title="Persuasion", year=1817, author=austen.pk, editor=achebe)
Book.create(title="Things Fall Apart", year=1958, author=achebe)
```

### Assigning and reading a foreign key

Assign either a saved instance of the target model or a primary-key value.
Assigning an unsaved instance raises `FieldValidationError`. A key that does
not exist in the target table is rejected by SQLite when the row is saved,
as `IntegrityError`.

Reading the attribute returns the related instance only if obele already has
it: because you assigned an instance, or because the row was loaded with
`select_related()`. Otherwise it returns the stored key. obele never runs a
query when you read an attribute.

```python
emma.author                # -> <Author pk=1>

loaded = Book.get(title="Emma")
loaded.author              # -> 1
Author.get_by_pk(loaded.author).name  # -> 'Jane Austen'
```

### Loading related rows with the query

`select_related()` joins the target table and builds the related instances in
the same query. It takes the names of foreign-key fields of the model itself;
paths through several relationships are not supported.

```python
for book in Book.select_related("author").order_by("year").all():
    print(book.title, "by", book.author.name)
```

```text
Emma by Jane Austen
Persuasion by Jane Austen
Things Fall Apart by Chinua Achebe
```

### Conditions across relationships

Use `field__otherfield` to follow a foreign key in conditions, ordering and
expressions. obele adds the `LEFT JOIN`.

```python
Book.filter(author=austen).count()                                   # -> 2
Book.filter(author__country="NG").values_list("title", flat=True).all()  # -> ['Things Fall Apart']
Book.order_by("author__name", "year").values_list("title", flat=True).all()  # -> ['Things Fall Apart', 'Emma', 'Persuasion']
```

The reverse direction uses the relation name (see below). A join to several
child rows repeats the parent row, so add `distinct()`:

```python
Author.filter(books__year__lt=1900).distinct().values_list("name", flat=True).all()  # -> ['Jane Austen']
```

`update()` and `delete()` cannot follow relationships. Use an `in` lookup
with a queryset instead:

```python
Book.filter(author__in=Author.filter(country="NG")).update(year=1959)  # -> 1
```

### Reverse relations

Each foreign key adds an attribute to the target model that gives the rows
pointing at an instance. Its name is `related_name`, or the lower-case name of
the model with the foreign key plus `_set` when you give none (`book_set`).

A model with two foreign keys to the same target must give them different
`related_name`s, as `Book` does above. Otherwise both would claim the same
accessor, and the class definition raises `ValueError`. The same happens when
two models try to install the same name on one target.

```python
try:
    class Review(Model):
        author = ForeignKeyField(to=Author)
        approver = ForeignKeyField(to=Author)
except ValueError as exc:
    print(exc)
```

```text
Cannot register reverse relation 'review_set' on Author: already used by Review.author; give Review.approver a distinct related_name
```

The accessor belongs to the model the foreign key points at. A subclass of
that model with its own table does not inherit it: reading it on an instance
of the subclass raises `AttributeError`. A subclass that keeps the parent's
`table_name` (a second class over the same rows) still has the accessor, but
`prefetch_related()` does not accept the relation on such a subclass.

The attribute is a manager. It accepts every `QuerySet` method, already
filtered to the owner's rows, and adds `create()`, which sets the foreign key
for you. Using it on an unsaved instance raises `RecordNotFoundError`.

```python
austen.books.count()                                     # -> 2
austen.books.filter(year__gt=1815).first().title         # -> 'Persuasion'
[book.title for book in achebe.edited_books.all()]       # -> ['Persuasion']

sanditon = austen.books.create(title="Sanditon", year=1817)
sanditon.author                                          # -> <Author pk=1>
```

To load the related rows of many instances, use `prefetch_related()` with
reverse relation names. It runs one extra query per relation instead of one
per instance. On the instances it returns, `all()`, `count()` and iteration
over the manager use the loaded rows; other manager methods query the
database as usual. The manager's `create()` discards the loaded rows of its
relation, so `all()` and `count()` include the new row. A name that is not a
reverse relation raises `ValueError`.

```python
for author in Author.prefetch_related("books").order_by("name").all():
    print(author.name, [book.title for book in author.books.all()])
```

```text
Chinua Achebe ['Things Fall Apart']
Jane Austen ['Emma', 'Persuasion', 'Sanditon']
```

Aggregates can run over a relation. The query is grouped by the model's
primary key, giving one row per author:

```python
from obele import Count

counted = Author.annotate(book_count=Count("books__id")).order_by("-book_count").all()
[(author.name, author.book_count) for author in counted]  # -> [('Jane Austen', 3), ('Chinua Achebe', 1)]
```

### What happens on delete

`on_delete` sets the SQL action for rows that point at a deleted row. SQLite
enforces it, because obele turns `foreign_keys` on for every connection.

| `on_delete` | Effect on referencing rows |
| --- | --- |
| `"CASCADE"` (default) | They are deleted too. |
| `"SET NULL"` | The foreign key becomes NULL. The field must be `nullable=True`. |
| `"SET DEFAULT"` | The foreign key is set to the column default. |
| `"RESTRICT"`, `"NO ACTION"` | The delete fails with `IntegrityError`. |

Any other value raises `ValueError` when the field is declared.

```python
achebe.delete()
Book.count()                         # -> 3
Book.get(title="Persuasion").editor  # -> None
```

Rows removed or changed by these actions are handled inside SQLite: no
[signals](#signals) are sent for them.

### Referring to a model by name

`to` also accepts the model's class name as a string, which lets a model
refer to itself or to a model defined later. If two modules define models with
the same class name, use `"package.module:ClassName"`.

```python
class Category(Model):
    name = TextField()
    parent = ForeignKeyField(to="Category", nullable=True, related_name="children")


Category.create_table()
tools = Category.create(name="Tools")
tools.children.create(name="Hammers")
[child.name for child in tools.children.all()]  # -> ['Hammers']
```

A name that matches no model raises `FieldValidationError` when the
relationship is first used, for example in `create_table()`.

## Schema management

### Creating and dropping tables

| Call | Effect |
| --- | --- |
| `Model.create_table(if_not_exists=True)` | Creates the table and the model's indexes. |
| `Model.drop_table(if_exists=True)` | Drops the table. |
| `create_all(models=None, if_not_exists=True)` | Creates the tables of the given models, or of every model defined so far, with foreign-key targets first. |
| `drop_all(models=None)` | Drops them in the opposite order. |
| `registered_models()` | Returns every model class defined so far, with foreign-key targets first. |

Index names are generated as `idx_<table>_<columns>`. If that name already
belongs to an index of another table, `create_table()` raises `DatabaseError`.

```python
from obele import Database, DateField, ForeignKeyField, Model, TextField, create_all, drop_all, registered_models

Database.configure(":memory:")


class Customer(Model):
    table_name = "customers"

    fullname = TextField()
    phone = TextField(nullable=True)


class Order(Model):
    table_name = "orders"

    customer = ForeignKeyField(to=Customer, related_name="orders")
    reference = TextField(unique=True)


registered_models()  # -> [<class '__main__.Customer'>, <class '__main__.Order'>]
create_all()
Database.tables()    # -> ['customers', 'orders']

ada = Customer.create(fullname="Ada Lovelace", phone="555-0100")
Order.create(customer=ada, reference="A-1")
```

### Migrating a table

`Model.migrate()` changes one existing table so that it matches the current
model definition.

- If the table does not exist, it is created. With
  `create_if_missing=False`, `MigrationError` is raised instead.
- If the table's stored definition already equals the one the model would
  create, only indexes are synchronized: missing model indexes are created and
  indexes named `idx_<table>_...` that the model no longer declares are
  dropped.
- Otherwise the table is rebuilt inside one transaction: a new table is
  created from the model, the rows are copied, the old table is dropped and
  the new one takes its name.

During a rebuild:

- Columns with the same name in the old and new table keep their data.
- Columns the model no longer has are dropped, with their data, only when
  you pass `allow_drop=True`. Otherwise `migrate()` raises `MigrationError`
  naming them and changes nothing, so a forgotten rename cannot lose data.
- A new column is filled with the field's `default` (a callable default is
  called once per row), or left to `db_default`, or NULL when the field is
  nullable. A new non-nullable column with no default raises `MigrationError`.
- A renamed column keeps its data only if you say so with
  `rename_fields={"new_field_name": "old_column_name"}`. Without it, a rename
  looks like one column dropped and another added.
- Changed types and constraints take effect through the new definition.
  Existing rows that violate it make the migration fail.
- Indexes and triggers you created yourself are recreated. Those that no
  longer fit the table are skipped with a warning on the `obele` logger, as
  are views that stop working.
- Foreign-key enforcement is suspended while the table is swapped, so rows in
  other tables that reference it are neither deleted nor changed. The result
  is checked afterwards, and the migration fails if it would leave dangling
  references.

Every failure raises `MigrationError` and leaves the table as it was.

Existing table and column names are matched without regard to letter case, as
SQLite itself does: a table whose column is called `Name` keeps its data when
the model's field is `name`. `migrate()` decides what to do after it has taken
the database write lock, so several processes can call it at start-up; the
ones that wait find the table already up to date.

```python
class Customer(Model):  # the edited model: fullname renamed, phone removed, two fields added
    table_name = "customers"

    name = TextField()
    tier = TextField(default="standard", index=True)
    joined = DateField(nullable=True)


Customer.migrate(rename_fields={"name": "fullname"}, allow_drop=True)  # drops phone

[row["name"] for row in Database.fetchall("PRAGMA table_info(customers)")]  # -> ['name', 'tier', 'joined', 'id']
Customer.get(id=1).to_dict()  # -> {'name': 'Ada Lovelace', 'tier': 'standard', 'joined': None, 'id': 1}
Order.count()                 # -> 1
```

What `migrate()` does not do:

- It keeps no migration history and has no versions or rollbacks. It compares
  the model with the table each time it runs.
- It does not detect renames. You pass them.
- It does not transform data. Run your own `UPDATE` statements before or after.
- It handles one table. Call it for each model, parents first, or use the
  [command-line tool](cli.md). It never drops the table of a model you
  deleted from your code.
- Inside your own `Database.transaction()` block it refuses to rebuild a
  table that other tables reference, because foreign keys cannot be suspended
  there. Call it outside the transaction.

```python
from obele import IntegerField, MigrationError


class Customer(Model):
    table_name = "customers"

    name = TextField()
    tier = TextField(default="standard", index=True)
    joined = DateField(nullable=True)
    credit = IntegerField()  # new, required, no default


try:
    Customer.migrate()
except MigrationError as exc:
    print(exc)

drop_all()
Database.tables()  # -> []
```

```text
Cannot migrate Customer: new non-nullable column 'credit' has no default
```

## Transactions

Outside a transaction every statement commits on its own.
`Database.transaction()` is a context manager that groups statements: the
block commits when it ends normally and rolls back when an exception leaves
it. The exception is then re-raised.

```python
from obele import Database, F, IntegerField, IntegrityError, Model, TextField

Database.configure(":memory:")


class Account(Model):
    owner = TextField(unique=True)
    balance = IntegerField(check="balance >= 0")


Account.create_table()
Account.create(owner="ann", balance=100)
Account.create(owner="ben", balance=0)


def transfer(source, target, amount):
    with Database.transaction():
        Account.filter(owner=target).update(balance=F("balance") + amount)
        Account.filter(owner=source).update(balance=F("balance") - amount)


transfer("ann", "ben", 30)
try:
    transfer("ann", "ben", 500)  # the second UPDATE violates the CHECK
except IntegrityError as exc:
    print(exc)

Account.order_by("owner").values_list("owner", "balance").all()  # -> [('ann', 70), ('ben', 30)]
```

```text
CHECK constraint failed: balance >= 0
```

Everything you do inside the block, through models, querysets or
`Database.execute()`, runs on the transaction's own connection. Reads inside
the block see its uncommitted changes; other threads see them after the
commit. Only one transaction runs at a time in a process; a second thread
that opens one waits for the first to finish.

`Database.in_transaction()` tells you whether the current code runs inside a
transaction block.

### Modes

`transaction(mode=...)` chooses how SQLite begins the transaction. The value
is case-insensitive; anything else raises `ValueError`.

| Mode | Behavior |
| --- | --- |
| `"IMMEDIATE"` (default) | Takes the database write lock at once. Other connections can still read. |
| `"DEFERRED"` | Takes no lock until the first statement. A later write can fail with a busy error if another process holds the lock. |
| `"EXCLUSIVE"` | Like `IMMEDIATE`, and in rollback-journal mode also blocks readers. In WAL mode, the default for file databases, it behaves like `IMMEDIATE`. |

### Nesting

A `transaction()` block inside another becomes a savepoint. If the inner block
fails and you catch the exception outside it, only the inner block's changes
are undone. Nothing is committed until the outermost block ends.

```python
with Database.transaction():
    Account.create(owner="cat", balance=5)
    try:
        with Database.transaction():
            Account.create(owner="dan", balance=5)
            raise RuntimeError("undo dan")
    except RuntimeError:
        pass
    Database.in_transaction()  # -> True

Database.in_transaction()  # -> False
Account.filter(owner__in=["cat", "dan"]).values_list("owner", flat=True).all()  # -> ['cat']
```

The `mode` of a nested block is ignored.

### Suspending foreign keys

`transaction(foreign_keys=False)` turns off foreign-key enforcement for the
duration of the block and restores the previous setting afterwards. SQLite
recommends this when you rebuild a table by hand. It applies to an outermost
block only: on a nested block it raises `DatabaseError`. Check the result with
`PRAGMA foreign_key_check` before the block ends, as nothing does that for you.

```python
with Database.transaction(foreign_keys=False):
    Database.pragma("foreign_keys")  # -> 0
    Database.fetchall("PRAGMA foreign_key_check")  # -> []

with Database.transaction():
    Database.pragma("foreign_keys")  # -> 1
```

### What cannot run inside a transaction

`Database.execute_script()`, `Database.vacuum()`, `Database.backup()` and
entering `Database.using()` raise `DatabaseError` inside a transaction block.
Take a backup before or after the transaction, and enter a
[scope](#scoped-databases) first and open the transaction inside it.

### Work that outlives the block

A thread you start inside a `with Database.transaction()` block is not part of
the transaction: it uses its own connection, and its writes wait until the
block has ended. A task created inside an `async with` block, and any call
that carries the block's context to another thread (such as
`asyncio.to_thread()`), is part of the transaction and must finish before the
block ends. If it is still running afterwards, its next statement raises
`DatabaseError` instead of being committed outside the transaction.

```python
import contextvars
import threading

from obele import DatabaseError

release = threading.Event()
errors = []


def late_write():
    release.wait()
    try:
        Account.create(owner="late", balance=1)
    except DatabaseError as exc:
        errors.append(str(exc))


with Database.transaction():
    # The copied context makes the thread part of the transaction.
    worker = threading.Thread(target=contextvars.copy_context().run, args=(late_write,))
    worker.start()

release.set()
worker.join()
print(errors[0].split(";")[0])
Account.filter(owner="late").count()  # -> 0
```

```text
the transaction this statement belongs to has already ended
```

### Async transactions

In async code use `async with`. Every awaited obele call inside the block runs
in the transaction.

```python
import asyncio


async def main():
    async with Database.transaction():
        eve = await Account.acreate(owner="eve", balance=1)
        # Tasks started inside the block share its transaction.
        await asyncio.gather(
            Account.filter(owner="eve").aupdate(balance=F("balance") + 1),
            Account.filter(owner="eve").aupdate(balance=F("balance") + 1),
        )
        await eve.arefresh()
    return eve.balance


asyncio.run(main())  # -> 3
```

Rules for async transactions:

- Tasks that are created inside the block (by `asyncio.gather`,
  `asyncio.create_task` or a `TaskGroup`) share the transaction and its
  connection. Their statements run one at a time.
- Nested blocks that share a transaction must not run concurrently.
  Savepoints form a stack, so nested blocks have to end in the reverse order
  they began. If two tasks each open a nested `async with
  Database.transaction()` and their blocks overlap, the block that ends out of
  order raises `DatabaseError`. Run nested blocks one after another, or keep
  them in a single task.
- A task that was started outside the block and writes to the database waits
  until the transaction ends. Do not await such a task from inside the block:
  neither side could continue.
- A plain `with Database.transaction()` also works inside a coroutine, but it
  blocks the event loop while it waits for the write lock. Prefer `async with`.

## Scoped databases

`Database.using(path, pragmas=None)` is a context manager that points every
obele call inside the block at another database, without touching the global
configuration. Use it for tests, per-tenant files and one-off scripts.

```python
from obele import Database, Model, TextField

Database.configure("main.db")


class Note(Model):
    body = TextField()


Note.create_table()
Note.create(body="in main.db")

for tenant in ("tenant_a.db", "tenant_b.db"):
    with Database.using(tenant) as db:
        Note.create_table()
        Note.create(body=f"in {tenant}")
        Note.create(body="second note")
        db.status()["scoped"]  # -> True

with Database.using("tenant_a.db"):
    Note.count()  # -> 2

Note.count()  # -> 1
Database.close_all()
```

How a scope behaves:

- The value bound by `as` is the `Database` class itself.
- The scope applies to the current thread or async task, and to obele's own
  async calls made from it. Other threads keep using the global database.
- Scopes can be nested; the innermost one wins.
- With no path, the default file is used (see
  [Database setup](#database-setup)). `pragmas` works as in `configure()`.
- When the block ends, the scope's connections are closed. A scoped
  `":memory:"` database is therefore gone at the end of the block.
- A scope cannot be entered inside an open transaction: `Database.using()`
  raises `DatabaseError` there, because the transaction's statements would
  keep running on the transaction's database. Enter the scope first and open
  the transaction inside it.
- Tables are not created for you. A model's table has to exist in each
  database you use it with.
- In async code, write `async with Database.using(path):`.

## Direct SQL

When the ORM is not the right tool, run SQL through `Database`. These calls
use the same connections, transactions and scopes as the models. Always pass
values as parameters (`?` placeholders), never by formatting them into the
string.

```python
from obele import Database

Database.configure("events.db")

Database.execute_script("""
    CREATE TABLE events (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, user TEXT);
    CREATE INDEX events_kind ON events (kind);
""")

cursor = Database.execute("INSERT INTO events (kind, user) VALUES (?, ?)", ["login", "ann"])
cursor.lastrowid  # -> 1

cursor = Database.executemany(
    "INSERT INTO events (kind, user) VALUES (?, ?)",
    [("login", "ben"), ("logout", "ann")],
)
cursor.rowcount  # -> 2

row = Database.fetchone("SELECT * FROM events WHERE id = ?", [1])
(row["kind"], row["user"])  # -> ('login', 'ann')
Database.fetchone("SELECT * FROM events WHERE id = ?", [99])  # -> None

rows = Database.fetchall("SELECT kind, COUNT(*) AS n FROM events GROUP BY kind ORDER BY kind")
[(row["kind"], row["n"]) for row in rows]  # -> [('login', 2), ('logout', 1)]

Database.fetch_value("SELECT COUNT(*) FROM events")                             # -> 3
Database.fetch_value("SELECT id, kind FROM events ORDER BY id", column="kind")  # -> 'login'
Database.fetch_value("SELECT id FROM events WHERE id = 99")                     # -> None
```

| Call | Use it for | Returns |
| --- | --- | --- |
| `execute(sql, params=None)` | One statement that writes. | The `sqlite3.Cursor` (`rowcount`, `lastrowid`). |
| `executemany(sql, rows)` | One statement run for many parameter sets, as one atomic unit. | The `sqlite3.Cursor`. |
| `execute_script(sql)` | Several statements separated by `;`, without parameters. Not allowed inside a transaction. | `None` |
| `fetchone(sql, params=None)` | A query. | The first row as `sqlite3.Row`, or `None`. |
| `fetchall(sql, params=None)` | A query. | A `list` of `sqlite3.Row`. |
| `fetch_value(sql, params=None, column=0)` | A query for a single value. | One column (by position or name) of the first row, or `None` when there is no row. |
| `execute_read(sql, params=None)` | A query whose rows you want to fetch yourself. | The `sqlite3.Cursor`. |

A `sqlite3.Row` can be indexed by column name or position.

Send statements that write through `execute()`, `executemany()` or
`execute_script()`: these take the process's write lock, which is what keeps
writers in different threads from colliding. If you use `execute()` for a
statement with a `RETURNING` clause, fetch its rows immediately.

Errors from SQLite are raised as obele exceptions: `IntegrityError` for
constraint violations and `DatabaseError` for everything else, such as a
syntax error or a missing table.

```python
from obele import DatabaseError

try:
    Database.execute("INSERT INTO events (kind) VALUES (NULL)")
except DatabaseError as exc:
    print(type(exc).__name__, "-", exc)

try:
    Database.fetchall("SELECT * FROM missing")
except DatabaseError as exc:
    print(type(exc).__name__, "-", exc)
```

```text
IntegrityError - NOT NULL constraint failed: events.kind
DatabaseError - no such table: missing
```

obele registers a `REGEXP` function on every connection, so
`WHERE user REGEXP ?` works in your own SQL. It uses Python's `re.search`.

### Async calls and `ExecResult`

`aexecute()` and `aexecutemany()` return an `ExecResult` instead of a cursor.
It is a finished, immutable result with the attributes `rows` (a list of
`sqlite3.Row`, filled by statements with `RETURNING`), `rowcount`,
`lastrowid`, and `first` (the first row or `None`). You can iterate it and
take its `len()`.

```python
import asyncio


async def main():
    result = await Database.aexecute("INSERT INTO events (kind, user) VALUES (?, ?) RETURNING id, kind", ["signup", "cat"])
    print(result.lastrowid, len(result), dict(result.first))

    result = await Database.aexecute("UPDATE events SET user = 'ann2' WHERE user = ?", ["ann"])
    print(result.rowcount, result.rows)

    print(await Database.afetch_value("SELECT COUNT(*) FROM events"))


asyncio.run(main())
```

```text
4 1 {'id': 4, 'kind': 'signup'}
2 []
4
```

`afetchone()`, `afetchall()`, `afetch_value()` and `aexecute_script()` return
what their sync versions return.

### Maintenance

| Call | Effect |
| --- | --- |
| `Database.pragma(name)` | Returns the value of a PRAGMA. |
| `Database.pragma(name, value)` | Sets a PRAGMA on the current connection and returns `value`. Use the `pragmas` argument of `configure()` for settings that every connection needs. |
| `Database.tables()` | Returns the names of the user tables, sorted. |
| `Database.integrity_check()` | Runs `PRAGMA integrity_check` and returns its verdict, `"ok"` for a healthy database. |
| `Database.optimize()` | Runs `PRAGMA optimize`, which refreshes query-planner statistics where SQLite thinks it useful. |
| `Database.vacuum()` | Rebuilds the database file to reclaim free space. Not allowed inside a transaction. |
| `Database.backup(target_path, pages=-1, progress=None)` | Copies the database to another file with SQLite's online backup, while it stays in use. `pages` is the number of pages copied per step (`-1` for all at once) and `progress` an optional callback `(status, remaining, total)`. Not allowed inside a transaction. |

```python
Database.tables()           # -> ['events']
Database.integrity_check()  # -> 'ok'
Database.pragma("user_version", 7)
Database.pragma("user_version")  # -> 7
Database.optimize()
Database.vacuum()

Database.backup("events_backup.db")
with Database.using("events_backup.db"):
    Database.fetch_value("SELECT COUNT(*) FROM events")  # -> 4
Database.close_all()
```

## Async usage

Everything that touches the database has an async twin named with an `a`
prefix. The twins take the same arguments, return the same values and raise
the same exceptions as the sync methods.

```python
import asyncio

from obele import BooleanField, Database, Model, TextField


class Task(Model):
    title = TextField()
    done = BooleanField(default=False)


async def main():
    await Database.aconfigure(":memory:")
    await Task.acreate_table()

    first = await Task.acreate(title="write docs")
    await Task.abulk_create([{"title": "review"}, {"title": "ship"}])

    first.done = True
    await first.asave()

    # Build the query with the normal methods; await only the call that runs it.
    open_tasks = await Task.filter(done=False).order_by("id").aall()
    print([task.title for task in open_tasks])
    print(await Task.filter(done=True).acount())

    # Run independent reads concurrently.
    total, newest = await asyncio.gather(Task.acount(), Task.alatest())
    print(total, newest.title)

    # Stream rows.
    async for task in Task.order_by("id").aiterator(chunk_size=100):
        print(task.id, task.title, task.done)

    await Database.aclose_all()


asyncio.run(main())
```

```text
['review', 'ship']
1
3 ship
1 write docs True
2 review False
3 ship False
```

### What to await

- Methods that build a query (`filter`, `exclude`, `order_by`, `limit`,
  `annotate`, `values`, slicing, and so on) are ordinary calls. They do no
  I/O.
- Methods that run something are awaited in their `a` form: `aall`, `afirst`,
  `alast`, `aget`, `acount`, `aexists`, `aaggregate`, `ain_bulk`, `alatest`,
  `aearliest`, `apaginate`, `acursor_paginate`, `aupdate` and `adelete` on
  querysets; `acreate`, `asave`, `adelete`, `arefresh`, `aget_or_none`,
  `aget_by_pk`, `aget_or_create`, `aupdate_or_create`, `aupsert`,
  `abulk_create`, `abulk_update`, `araw`, `acreate_table`, `adrop_table` and
  `amigrate` on models; `acreate_all` and `adrop_all`; and the `Database`
  calls `aconfigure`, `aclose_all`, `aexecute`, `aexecutemany`,
  `aexecute_script`, `afetchone`, `afetchall`, `afetch_value`, `apragma`,
  `atables`, `aintegrity_check`, `aoptimize`, `avacuum` and `abackup`.
- `aiterator()` and querysets themselves are used with `async for`, not
  `await`. Reverse-relation managers support `async for` as well.
  `async for row in queryset` fetches every row before the loop body first
  runs, as `for` does, so the body may save or delete rows. The rows are
  converted to objects on a worker thread, 2000 at a time, so the loop does
  not hold the event loop for the whole result. A loop that stops early has
  still read every row. `aiterator()` streams the rows and is for reading
  only.
- `Database.transaction()` and `Database.using()` are used with `async with`.
- `Database.status()`, `current_config()`, `in_transaction()`, `close()` and
  `QuerySet.as_sql()` do no blocking work and have no twin.
  `QuerySet.explain()` and `Database.execute_read()` have none either; wrap
  them in `asyncio.to_thread()` if you need them in async code.

`SearchIndex`, the mixins and `KVStore` follow the same naming; their async
methods are listed in their sections.

### How the async methods run

obele does not use an async SQLite driver. Each `a` method runs its sync
counterpart on a worker thread with `asyncio.to_thread()` and awaits the
result. What follows from that:

- The event loop is never blocked by database work, and reads from several
  tasks run in parallel on separate connections.
- Writes are queued: one write, or one transaction, runs at a time per event
  loop.
- The active transaction and `Database.using()` scope travel with the call,
  so async code inside `async with Database.transaction()` behaves like sync
  code inside `with Database.transaction()`.
- [Signal](#signals) receivers and field validators are called on the worker
  thread. An `async def` receiver is run on the event loop that awaited the
  call, while the worker waits for it.
- The number of database calls running at once is limited by the size of the
  event loop's default thread pool.

## Pagination

This section uses the products from [Queries](#queries).

### Page numbers

`paginate(page=1, per_page=20)` returns a `Page`. It runs two queries: a
count and a `SELECT` with `LIMIT` and `OFFSET`.

```python
page = Product.order_by("name").paginate(page=2, per_page=2)

page                                    # -> <Page 2/3 items=2 total=5>
[product.name for product in page]      # -> ['Monitor', 'Mouse']
(page.total, page.pages)                # -> (5, 3)
(page.has_prev, page.has_next)          # -> (True, True)
```

| `Page` attribute | Meaning |
| --- | --- |
| `items` | The rows of this page, as a list. |
| `page` | The page number you asked for, starting at 1. |
| `per_page` | The page size you asked for. |
| `total` | The number of rows in the whole queryset. |
| `pages` | The number of pages, at least 1. |
| `has_next`, `has_prev` | Whether a later or earlier page exists. |

Iterating a `Page` iterates its items and `len(page)` is the number of items
on it. A page number past the end gives a page with no items. `page` or
`per_page` below 1 raises `ValueError`. Give the queryset an `order_by()`, or
the pages are not guaranteed to be stable.

### Cursors

Offset pagination gets slower the deeper you go and can skip or repeat rows
when data changes between requests. `cursor_paginate()` avoids both by
continuing from the last value seen.

```python
ordered = Product.order_by("id")

first = ordered.cursor_paginate(per_page=2)
[product.name for product in first]        # -> ['Laptop', 'Mouse']
(first.start_cursor, first.end_cursor)     # -> (1, 2)
(first.has_prev, first.has_next)           # -> (False, True)

second = ordered.cursor_paginate(per_page=2, after=first.end_cursor)
[product.name for product in second]       # -> ['Keyboard', 'Monitor']

back = ordered.cursor_paginate(per_page=2, before=second.start_cursor)
[product.name for product in back]         # -> ['Laptop', 'Mouse']

by_price = Product.order_by("-price").cursor_paginate(per_page=2, cursor_field="price")
[product.name for product in by_price]     # -> ['Laptop', 'Monitor']
by_price.end_cursor                        # -> 300.0

try:
    ordered.cursor_paginate(per_page=2, after=float("nan"))
except ValueError as exc:
    print(exc)
```

```text
Invalid after cursor nan for field 'id'
```

| `CursorPage` attribute | Meaning |
| --- | --- |
| `items` | The rows of this page, in the queryset's order. |
| `per_page` | The page size you asked for. |
| `start_cursor`, `end_cursor` | The cursor-field values of the first and last item, or `None` for an empty page. |
| `has_next`, `has_prev` | Whether rows exist after or before this page. |

Arguments and rules:

- `after=value` returns the rows that follow `value`; `before=value` returns
  the rows that precede it. Passing both raises `ValueError`.
- A cursor that cannot be compared with the cursor field raises `ValueError`
  before any query runs: a list, NaN, an integer beyond 64 bits, or a value
  the field cannot convert, such as a malformed string for a `DecimalField`,
  `UUIDField`, `BooleanField` or `EnumField`. Cursors usually come back from
  a client, so treat that error as a bad request.
- `cursor_field` defaults to the primary key. It must be a field of the model
  and the first field of the queryset's `order_by()`, ascending or
  descending. A queryset with no ordering is ordered by the cursor field.
- The cursor field must be unique and never NULL. Rows that share a cursor
  value are skipped at page boundaries.
- The queryset must not be limited, offset or sliced, and a `values()`
  projection must include the cursor field. Otherwise `ValueError` is raised.

## Full-text search

`SearchIndex` maintains an SQLite FTS5 index over text fields of a model and
returns matching rows as model instances, best match first. It needs an SQLite
build with FTS5, which the Python builds from python.org include.

```python
from obele import Database, IntegerField, Model, SearchIndex, TextField

Database.configure(":memory:")


class Recipe(Model):
    title = TextField()
    body = TextField()
    minutes = IntegerField(default=30)


Recipe.create_table()
Recipe.create(title="Tomato soup", body="Simmer tomatoes with basil and garlic.")

index = SearchIndex(Recipe, fields=["title", "body"])
index.create()  # also indexes the row that already exists

Recipe.create(title="Garlic bread", body="Toast the bread with garlic butter.")
Recipe.create(title="Basil pesto", body="Blend basil, pine nuts and oil.")

[recipe.title for recipe in index.search("garlic")]            # -> ['Garlic bread', 'Tomato soup']
[recipe.title for recipe in index.search("basil AND garlic")]  # -> ['Tomato soup']
[recipe.title for recipe in index.search("title:basil")]       # -> ['Basil pesto']
[recipe.title for recipe in index.search("tomat*")]            # -> ['Tomato soup']
[recipe.title for recipe in index.search('"garlic butter"')]   # -> ['Garlic bread']
index.search_count("basil")                                    # -> 2
[recipe.title for recipe in index.search("basil", limit=1, offset=1)]  # -> ['Tomato soup']
```

`create()` makes a virtual table named `<table>_fts` and three triggers on the
model's table. The triggers keep the index current for every insert, update
and delete, whether it comes from `save()`, a bulk operation, a queryset or
your own SQL.

```python
Recipe.filter(title="Garlic bread").delete()
Recipe.filter(title="Basil pesto").update(body="Blend basil, garlic, pine nuts and oil.")
[recipe.title for recipe in index.search("garlic")]  # -> ['Tomato soup', 'Basil pesto']
```

### Constructor arguments

| Argument | Default | Meaning |
| --- | --- | --- |
| `model_cls` | required | The model to index. Its primary key must be an integer; otherwise `TypeError`. |
| `fields` | required | Names of the fields to index. They must be `TextField`s (including `SlugField` and `EmailField`); otherwise `TypeError`. An unknown name or an empty list raises `ValueError`. |
| `fts_table` | `"<table>_fts"` | Name of the virtual table. |
| `tokenizer` | `"unicode61"` | FTS5 tokenizer. `"porter unicode61"` adds English stemming, `"trigram"` allows substring matches. |
| `content_sync` | `True` | With `False`, obele creates a standalone FTS table and no triggers, and you insert the text yourself, using the model's primary key as `rowid`. |

Creating a `SearchIndex` object does not touch the database. The object holds
no state of its own, so build it once at import time next to the model.

### Methods

| Method | Effect |
| --- | --- |
| `create()` | Creates the virtual table and triggers if they are missing. When it creates the index, it indexes the rows already in the table. If the index exists but its triggers are gone, because the model's table was dropped and created again, it rebuilds the index. |
| `drop()` | Drops the triggers and the virtual table. |
| `rebuild()` | Rebuilds the whole index from the model's table. |
| `optimize()` | Merges the index's internal segments. Worth running after large imports. |
| `search(query, limit=None, offset=None)` | Returns a list of model instances ordered by FTS5 rank. |
| `search_count(query)` | Returns the number of matching rows. |

Each has an async twin: `acreate`, `adrop`, `arebuild`, `aoptimize`,
`asearch` and `asearch_count`.

`search()` and `search_count()` read the rows through the model's default
queryset. On a model with [`SoftDeleteMixin`](#softdeletemixin) they leave
out soft-deleted rows. The same holds for any other default queryset a model
defines.

### Queries

`query` is an FTS5 match expression: words, `"quoted phrases"`, `prefix*`,
`column:word`, and the operators `AND`, `OR` and `NOT`. Matching ignores case.
An empty or blank query returns `[]` (or `0`) without touching the database.
A malformed expression, such as an unclosed quote, raises `DatabaseError`.

Text typed by end users can contain FTS5 syntax by accident. To search for it
as a literal phrase, wrap it in double quotes and double any quotes inside:

```python
def phrase(text):
    return '"' + text.replace('"', '""') + '"'


[recipe.title for recipe in index.search(phrase('basil, "garlic"'))]  # -> ['Basil pesto']
```

`Model.migrate()` keeps the triggers when it rebuilds the table.

## Mixins

A mixin is a plain class, not a `Model` subclass, that contributes fields and
methods to the models that inherit from it. List mixins before `Model` in the
bases; placed after it, their methods are never called.

```python
import datetime

from obele import Database, Model, RecordNotFoundError, SoftDeleteMixin, TextField, TimestampMixin

Database.configure(":memory:")


class Article(TimestampMixin, SoftDeleteMixin, Model):
    title = TextField()


Article.create_table()
```

### `TimestampMixin`

Adds two nullable, indexed `DateTimeField`s. `save()` sets `created_at` when
the row is inserted and `updated_at` on every save. Both are timezone-aware
UTC datetimes.

```python
article = Article.create(title="Hello")
article.created_at.tzinfo                  # -> datetime.timezone.utc
article.updated_at == article.created_at   # -> True

article.title = "Hello again"
article.save()
article.updated_at > article.created_at    # -> True
```

### `SoftDeleteMixin`

Adds `is_deleted` (boolean, default `False`, indexed) and `deleted_at`
(nullable datetime), and changes what deleting means:

| Call | Effect |
| --- | --- |
| `instance.delete()` | Marks the row deleted (`is_deleted=True`, `deleted_at` set to now) and keeps it. |
| `instance.restore()` | Clears both fields. |
| `instance.hard_delete()` | Removes the row for good. |
| `Model.filter()`, `Model.all()`, `Model.get()`, `Model.get_by_pk()` and every other query started from the class | Leave out soft-deleted rows. |
| `Model.with_deleted()` | Returns a `QuerySet` over all rows. |
| `Model.only_deleted()` | Returns a `QuerySet` over the soft-deleted rows. |

`delete()` and `restore()` raise `RecordNotFoundError` on an unsaved instance.
The async twins are `adelete`, `arestore` and `ahard_delete`.

```python
article.delete()
(article.pk, article.is_deleted)            # -> (1, True)

Article.count()                             # -> 0
Article.get_or_none(title="Hello again")    # -> None
Article.with_deleted().count()              # -> 1
Article.only_deleted().first().title        # -> 'Hello again'

article.restore()
Article.count()                             # -> 1

article.hard_delete()
Article.with_deleted().count()              # -> 0
```

A [search index](#full-text-search) on the model hides soft-deleted rows too:

```python
from obele import SearchIndex

index = SearchIndex(Article, fields=["title"])
index.create()

draft = Article.create(title="Draft notes")
index.search_count("draft")                        # -> 1
draft.delete()
index.search_count("draft")                        # -> 0
index.search("draft")                              # -> []
draft.restore()
[found.title for found in index.search("draft")]   # -> ['Draft notes']
```

### What the mixins do not cover

Both mixins work by overriding `save()` and `delete()` on instances.
Operations that do not call those methods bypass them:

- `bulk_create()`, `bulk_update()`, `upsert()` and `QuerySet.update()` do not
  set the timestamps.
- `QuerySet.delete()` removes rows permanently, also on a soft-delete model.
  To soft-delete many rows, update them:
  `Article.filter(...).update(is_deleted=True, deleted_at=now)`.
- A soft delete is a save, so it sends the save [signals](#signals), not the
  delete signals, and SQLite applies no `on_delete` action to rows that
  reference the soft-deleted row.
- Unique constraints still count soft-deleted rows. `get_or_create()` and
  `update_or_create()` do not see a soft-deleted row, so they try to insert
  a duplicate of it and raise `IntegrityError`. `upsert()` finds the row
  through its conflict fields and updates or returns it, still marked
  deleted. To restore it in the same call, pass
  `is_deleted=False, deleted_at=None`.

### Writing your own

Declare fields as class attributes and call `super()` from overridden methods:

```python
from obele import IntegerField


class RevisionMixin:
    revision = IntegerField(default=0)

    def save(self):
        self.revision += 1
        super().save()


class Page(RevisionMixin, Model):
    title = TextField()


Page.create_table()
page = Page.create(title="Home")
page.title = "Start"
page.save()
Page.get(id=page.pk).revision  # -> 2
```

The async methods call the sync ones, so overriding `save()` also covers
`asave()` and `acreate()`.

## Signals

Signals call your functions when model instances are saved or deleted.

| Signal | Sent | Keyword arguments |
| --- | --- | --- |
| `pre_save` | by `save()`, after validation and before the statement | `instance`, `created` |
| `pre_create` | after `pre_save`, when the row is being inserted | `instance` |
| `post_save` | after the statement | `instance`, `created` |
| `post_create` | after `post_save`, when the row was inserted | `instance` |
| `pre_delete` | by `delete()`, before the statement | `instance` |
| `post_delete` | after the statement | `instance` |

`created` is `True` for an insert and `False` for an update. A receiver is
called as `receiver(sender, **kwargs)`, where `sender` is the model class.
Declare the arguments you use and end the signature with `**kwargs`.

```python
from obele import Database, Model, TextField, post_delete, post_save, pre_save, receiver

Database.configure(":memory:")


class Customer(Model):
    name = TextField()
    email = TextField()


Customer.create_table()
log = []


@receiver(pre_save, sender=Customer)
def normalize_email(sender, instance, **kwargs):
    instance.email = instance.email.strip().lower()


@receiver([post_save, post_delete])
def audit(sender, instance, **kwargs):
    action = "deleted" if "created" not in kwargs else ("created" if kwargs["created"] else "updated")
    log.append(f"{sender.__name__} {action}")


ada = Customer.create(name="Ada", email="  Ada@Example.COM ")
ada.email  # -> 'ada@example.com'
ada.name = "Ada L."
ada.save()
ada.delete()
log  # -> ['Customer created', 'Customer updated', 'Customer deleted']
```

### Connecting and disconnecting

`@receiver(signal, sender=None)` connects a function to one signal or a list
of signals. With `sender`, the function is called only for that model class;
without it, for every model. The same can be done with methods of the signal:

| Method | Effect |
| --- | --- |
| `signal.connect(fn, sender=None, weak=False)` | Connects `fn`. Connecting the same function for the same sender twice has no effect, except that a receiver connected with `weak=True` becomes a normal, strong one when you connect it again without `weak`. With `weak=True` the signal keeps only a weak reference, so the receiver disappears when nothing else refers to it. |
| `signal.disconnect(fn, sender=None)` | Disconnects `fn`; returns `True` if it was connected. Pass the same `sender` you connected with. |
| `signal.has_receivers(sender=None)` | Returns whether any receiver would be called. |
| `signal.send(sender, **kwargs)` | Calls the receivers and returns a list of `(receiver, return_value)` pairs. |

```python
post_save.disconnect(audit)                  # -> True
post_save.has_receivers(Customer)            # -> False
pre_save.disconnect(normalize_email)         # -> False
pre_save.disconnect(normalize_email, sender=Customer)  # -> True
```

### Rules

- Receivers run synchronously, inside `save()` or `delete()`, in this order:
  those connected without a sender first, then those for the specific model,
  each group in connection order.
- An exception raised by a receiver propagates to the caller of `save()` or
  `delete()`. Raised from a `pre_` signal, it prevents the write. Raised from
  a `post_` signal, it does not undo the write unless the call runs inside a
  [transaction](#transactions) that the exception rolls back.
- Signals are sent by `save()`, `delete()` and the methods built on them:
  `create()`, `get_or_create()`, `update_or_create()` and a reverse manager's
  `create()`.
- Signals are not sent by `bulk_create()`, `bulk_update()`, `upsert()`,
  `QuerySet.update()`, `QuerySet.delete()`, direct SQL, or for rows changed
  by a foreign key's `on_delete` action.

### `async def` receivers

A receiver may be a coroutine function. Its coroutine runs to completion
before the next receiver is called and before the write continues, and an
exception it raises propagates like one from a plain receiver. Where it runs:

- Under the async methods (`asave()`, `acreate()`, `adelete()`,
  `aget_or_create()`, ...): on the event loop that awaited the method, with
  the same transaction and `Database.using()` scope. It may await other
  obele async methods, such as `await AuditLog.acreate(...)`.
- Under the sync methods: with `asyncio.run()` on the calling thread, or on
  a helper thread with its own event loop when the sync method is called
  inside a running event loop.

A plain receiver that returns a task of the event loop running on its own
thread (fire-and-forget) is not waited for.

```python
calls = []


@receiver(post_save, sender=Customer)
async def notify(sender, instance, **kwargs):
    await asyncio.sleep(0)
    calls.append(instance.name)


Customer.create(name="Bea", email="bea@example.com")
calls                                          # -> ['Bea']
post_save.disconnect(notify, sender=Customer)  # -> True
```

### Your own signals

`Signal(name)` creates a signal you send yourself.

```python
from obele import Signal

customer_merged = Signal("customer_merged")


@receiver(customer_merged)
def on_merge(sender, kept, removed, **kwargs):
    return f"{removed} merged into {kept}"


responses = customer_merged.send(Customer, kept=1, removed=2)
[result for _, result in responses]  # -> ['2 merged into 1']
```

## Custom fields

To store a Python type that has no built-in field, subclass `Field` (or a
built-in field) and override the conversion hooks.

| Member | Purpose |
| --- | --- |
| `sql_type` | The column type used in `CREATE TABLE`: `"INTEGER"`, `"REAL"`, `"TEXT"` or `"BLOB"`. |
| `python_type` | The Python type of the field's values. The default `validate()` requires an instance of it. |
| `to_python(value)` | Called when a value is assigned or passed to the constructor; never with `None`. Returns the value in the field's Python type, or raises `FieldValidationError`. |
| `from_db(value)` | Called for each non-NULL value read from the database. Defaults to `to_python`. Override it when the stored form differs from what callers may assign. |
| `to_db(value)` | Returns what is stored: an `int`, `float`, `str`, `bytes` or `None`. Also applied to values in query conditions, so it must accept anything a caller could reasonably filter by, and `None`. |
| `validate(value)` | Called by `save()`. Raises `FieldValidationError` for a bad value. The default checks nullability, the type, `choices` and `validators`; call `super().validate(value)` to keep those checks. |
| `clean(value)` | Runs `to_python` then `validate` and returns the result. `bulk_create()` and `QuerySet.update()` use it. You normally call it rather than override it. |
| `mutable` | Set to `True` if values can change in place (lists, dicts). Dirty tracking then compares the stored form instead of the object. |

This field stores money as integer cents and exposes it as `Decimal`:

```python
from decimal import Decimal, InvalidOperation

from obele import Database, Field, FieldValidationError, Model, TextField

Database.configure(":memory:")


class CentsField(Field):
    """An amount stored as integer cents and exposed as a Decimal with two places."""

    sql_type = "INTEGER"
    python_type = Decimal

    def to_python(self, value):
        try:
            return Decimal(str(value)).quantize(Decimal("0.01"))
        except InvalidOperation as exc:
            raise FieldValidationError(f"Cannot convert {value!r} to an amount for field '{self.column_name}'") from exc

    def from_db(self, value):
        return Decimal(value) / 100

    def to_db(self, value):
        return None if value is None else int(self.to_python(value) * 100)

    def validate(self, value):
        super().validate(value)
        if value is not None and value < 0:
            raise FieldValidationError(f"Field '{self.column_name}' cannot be negative")


class Item(Model):
    name = TextField()
    price = CentsField()


Item.create_table()
pen = Item.create(name="Pen", price="19.99")

pen.price                                             # -> Decimal('19.99')
Database.fetch_value("SELECT price FROM item")        # -> 1999
Item.get(name="Pen").price                            # -> Decimal('19.99')
Item.filter(price__gte=10).count()                    # -> 1
Item.filter(price__gte="20.00").count()               # -> 0

Item.price.clean("5")                                 # -> Decimal('5.00')
try:
    Item.create(name="Refund", price=-1)
except FieldValidationError as exc:
    print(exc)
```

```text
Field 'price' cannot be negative
```

To add options of your own, accept them as keyword-only arguments in
`__init__` and pass the rest to `super().__init__(**kwargs)`. On the class,
the attribute is the field object itself (`Item.price`), which gives access to
`clean()`, `get_default()`, `has_default` and the options it was created with.

## The key-value store

`KVStore` is a persistent dictionary kept in one SQLite table. It uses the
same `Database` configuration, transactions and scopes as the models, and you
can use it without defining any model.

```python
from obele import Database, KVStore

Database.configure(":memory:")

settings = KVStore("settings")
settings["theme"] = "dark"
settings["retries"] = 3

settings["theme"]                    # -> 'dark'
settings.get("missing", "fallback")  # -> 'fallback'
"theme" in settings                  # -> True
len(settings)                        # -> 2
list(settings)                       # -> ['retries', 'theme']
settings.items()                     # -> [('retries', 3), ('theme', 'dark')]

del settings["retries"]
settings.pop("theme")                # -> 'dark'
settings.pop("theme", None)          # -> None
```

`KVStore` implements `collections.abc.MutableMapping`, so the usual `dict`
methods work: `get`, `setdefault`, `update`, `pop`, `popitem`, `clear`,
`keys`, `values`, `items`. Three things differ from a `dict`:

- `keys()`, `values()` and `items()` return lists, sorted by key.
- `popitem(last=True)` removes the pair with the largest key, or the smallest
  with `last=False`.
- `store[key]`, `del store[key]` and `store.delete(key)` raise `KeyError` for
  a missing or expired key.

### Creating a store

| Argument | Default | Meaning |
| --- | --- | --- |
| `table_name` | `"kv_store"` | The table. Must be a plain identifier that is not an SQL keyword. |
| `key_type` | `None` | `int`, `float`, `str` or `bytes`. Declares the type of all keys. |
| `enforce_key_type` | `True` | Require all keys of the store to have one type. See [Key types](#key-types). |
| `serializer` | `"auto"` | How values are encoded. See [Serializers](#serializers). |
| `namespace` | `None` | A name that separates this store's keys from other stores in the same table. |

Creating a store creates its table, in the database that is active at that
moment, if the table does not exist. Configure the database first. To use the
same store object with another database (for example inside
`Database.using()`), call `store.create_table()` there once.
`store.drop_table()` drops the table with the data of all its namespaces.

!!! note "Table names that are SQL keywords"
    A name such as `select`, `table`, `order`, `group`, `index` or `values`
    passes the identifier check but is not usable: `KVStore("order")` raises
    `DatabaseError` with SQLite's message (`near "order": syntax error`).
    Choose another name, for example `orders` or `kv_order`.

### Key types

By default a store is typed: all its keys are `int`, all `float`, all `str`
or all `bytes`. Pass `key_type` to declare the type; otherwise the first write
decides, including a write made through another store object or by another
process that uses the same table and namespace. A typed store keeps its keys
in order and supports range queries.

```python
scores = KVStore("scores", key_type=int)
scores.update({30: "c", 10: "a", 20: "b"})
scores.keys()  # -> [10, 20, 30]

try:
    scores["forty"] = "d"
except TypeError as exc:
    print(exc)
```

```text
expected int keys, got str
```

Reads with a key of the wrong type raise `TypeError` too, except the `in`
operator, which returns `False`. Opening an existing table whose keys have
another type than `key_type` raises `ValueError`.

With `enforce_key_type=False` a store accepts any hashable, picklable key,
such as tuples, and keys of mixed types. Such a store has no range queries,
iterates in the byte order of its encoded keys, and treats `1`, `1.0` and
`True` as three different keys.

```python
flexible = KVStore("flexible", enforce_key_type=False)
flexible[("user", 7)] = "tuple key"
flexible["plain"] = "string key"
flexible[("user", 7)]  # -> 'tuple key'
```

### Namespaces

Stores with different namespaces share a table without seeing each other's
keys. Each namespace has its own key type, length and `clear()`.

```python
users = KVStore("cache", namespace="users")
orders = KVStore("cache", namespace="orders")

users["1"] = "ann"
orders["1"] = "three books"
orders["2"] = "one pen"

(users["1"], orders["1"])  # -> ('ann', 'three books')
(len(users), len(orders))  # -> (1, 2)
orders.clear()
(len(users), len(orders))  # -> (1, 0)
```

### Expiry

`set(key, value, ttl=seconds)` stores a value that expires. An expired key
behaves as if it were absent: reads miss it, `len()` does not count it and
iteration skips it. Its row is removed when the key is next read or written,
or by `purge_expired()`. A read never waits for a writer to do this: while
another thread, task or process is writing, the read reports the key as
absent and leaves the row for a later read or `purge_expired()`.

| Call | Effect |
| --- | --- |
| `set(key, value, ttl=None)` | Stores the value. Without `ttl` the key does not expire; setting a key again without `ttl` removes an earlier expiry. |
| `ttl(key)` | Returns the seconds left, or `None` if the key does not expire. Raises `KeyError` if the key is absent. |
| `expire(key, ttl)` | Gives an existing key a new time to live. Returns `True` if the key exists. |
| `persist(key)` | Removes the expiry. Returns `True` if the key exists. |
| `purge_expired()` | Deletes all expired rows of the namespace and returns how many. |

`ttl` is a number of seconds and may be fractional. Anything that is not a
finite number raises `ValueError`, including an integer too large for a
float.

```python
import time

sessions = KVStore("sessions", key_type=str)
sessions.set("ann", {"cart": [1, 2]}, ttl=3600)
sessions.set("ben", {"cart": []}, ttl=0.05)
sessions["cat"] = {"cart": [9]}

0 < sessions.ttl("ann") <= 3600  # -> True
sessions.ttl("cat")              # -> None
sessions.expire("cat", 60)       # -> True
sessions.persist("cat")          # -> True
sessions.expire("nobody", 60)    # -> False

time.sleep(0.1)
sessions.get("ben")              # -> None
sessions.keys()                  # -> ['ann', 'cat']
sessions.purge_expired()         # -> 0
```

The last call returns `0` because reading `"ben"` had already removed its
expired row.

### Atomic operations

Each of these reads and writes in one transaction, so concurrent callers
cannot interleave.

| Call | Effect |
| --- | --- |
| `increment(key, delta=1)` | Adds `delta` to a numeric value and returns the new value. A missing key counts as `0`. An existing expiry is kept. Raises `TypeError` for a non-numeric value. |
| `compare_and_swap(key, expected, new_value, ttl=None)` | Sets the key to `new_value` only if its current value equals `expected`. Returns whether it did. A missing key never matches. A successful swap replaces the expiry as `set()` does: without `ttl` the key no longer expires. |
| `setdefault(key, default=None)` | Returns the value, storing `default` first if the key is missing. An existing key keeps its expiry. |
| `pop(key[, default])` | Removes the key and returns its value. |
| `popitem(last=True)` | Removes and returns the pair with the largest (or smallest) key. Raises `KeyError` on an empty store. |

```python
counters = KVStore("counters", key_type=str)

counters.increment("hits")       # -> 1
counters.increment("hits", 10)   # -> 11
counters.increment("load", 0.5)  # -> 0.5

counters["state"] = "pending"
counters.compare_and_swap("state", "pending", "running")  # -> True
counters.compare_and_swap("state", "pending", "failed")   # -> False
counters["state"]                                          # -> 'running'
counters.setdefault("owner", "nobody")                     # -> 'nobody'
```

!!! note "`compare_and_swap()` and expiry"
    A counter or lock that relies on a TTL becomes permanent after a
    `compare_and_swap()` without `ttl`. Pass `ttl` again on every swap that
    should keep expiring. `increment()` and `setdefault()` do not change the
    expiry of an existing key.

Store calls made inside `Database.transaction()` belong to that transaction
and are rolled back with it:

```python
try:
    with Database.transaction():
        counters.increment("hits")
        raise RuntimeError("abort")
except RuntimeError:
    pass
counters["hits"]  # -> 11
```

### Bulk operations

| Call | Effect |
| --- | --- |
| `set_many(items, ttl=None)` | Stores a mapping or an iterable of pairs, all or nothing. `update()` does the same without a `ttl`. |
| `get_many(*keys, default=..., skip_missing=False, return_type="dict")` | Fetches several keys in one query. A missing key raises `KeyError` unless you pass `default` (used as its value) or `skip_missing=True` (leaves it out). |
| `delete_many(keys)` | Deletes the keys that exist and returns how many live keys were removed. |

Methods with a `return_type` argument return a `dict` by default and a tuple
of `(key, value)` pairs with `return_type="tuple"`.

```python
stock = KVStore("stock", key_type=str)
stock.set_many({"fruit:apple": 5, "fruit:pear": 2, "veg:leek": 7, "veg:kale": 0})

stock.get_many("fruit:apple", "veg:leek")                     # -> {'fruit:apple': 5, 'veg:leek': 7}
stock.get_many("fruit:apple", "fruit:fig", default=0)         # -> {'fruit:apple': 5, 'fruit:fig': 0}
stock.get_many("fruit:fig", "veg:kale", skip_missing=True, return_type="tuple")  # -> (('veg:kale', 0),)
stock.delete_many(["veg:kale", "veg:none"])                   # -> 1
```

### Prefix, pattern and range queries

For stores with `str` keys:

| Call | Returns |
| --- | --- |
| `prefix(prefix, limit=None, reverse=False, return_type="dict")` | The pairs whose key starts with `prefix`, in key order. |
| `prefix_keys(prefix, limit=None)` | A list of those keys. |
| `prefix_count(prefix)` | Their number. |
| `prefix_delete(prefix)` | Deletes them and returns the number of rows removed, expired rows included. |
| `scan(pattern="*", limit=None, return_type="dict")` | The pairs whose key matches a GLOB pattern (`*`, `?`, `[...]`, case-sensitive). |

They raise `TypeError` on a store whose keys are not strings. `scan()` uses
SQLite's `GLOB`, which stops reading a key or a pattern at a NUL character,
so keys that contain NUL are matched only up to it; use `prefix()` or plain
lookups for such keys.

```python
stock.prefix("fruit:")        # -> {'fruit:apple': 5, 'fruit:pear': 2}
stock.prefix_keys("veg:")     # -> ['veg:leek']
stock.prefix_count("fruit:")  # -> 2
stock.scan("*:[lp]e*")        # -> {'fruit:pear': 2, 'veg:leek': 7}
stock.prefix_delete("veg:")   # -> 1
```

For any typed store, `range(start=None, stop=None)` returns the pairs with
`start <= key < stop` in key order. Slicing the store is a shorthand for it.
`keys_slice()` and `values_slice()` take the same arguments and return tuples
of keys or values. All accept `reverse=True` and a positive `step`; `range()`
also accepts `return_type`. Bounds must have the store's key type, otherwise
`TypeError`; an integer bound outside the signed 64-bit range raises
`ValueError`. A store with `enforce_key_type=False` raises `TypeError` for
all of these.

```python
scores.range(10, 30)                # -> {10: 'a', 20: 'b'}
scores[20:]                         # -> {20: 'b', 30: 'c'}
scores.keys_slice(reverse=True)     # -> (30, 20, 10)
scores.values_slice(stop=30)        # -> ('a', 'b')
```

### Serializers

The `serializer` argument decides how values are stored.

| Value | Behavior |
| --- | --- |
| `"auto"` (default) | Values that survive a JSON round trip unchanged (strings, numbers, booleans, `None`, and lists and string-keyed dicts of those) are stored as JSON. Everything else, such as tuples, sets, `datetime` objects and instances of your classes, is pickled. |
| `"json"` | Only JSON. Other values raise `TypeError`. Such a store never unpickles anything: it refuses to read pickled values or keys that a differently configured store wrote to the table. |
| `"pickle"` | Always pickle. |
| `(dumps, loads)` | Your own pair of functions. `dumps(value)` must return `bytes`; `loads(bytes)` returns the value. |

`set()` and `set_many()` accept `serializer="json"` or `"pickle"` for a
single call, except on a `"json"` store, which raises `ValueError`.

```python
import json
import zlib

auto = KVStore("values_auto")
auto["point"] = (1, 2)
auto["point"]  # -> (1, 2)

strict = KVStore("values_json", serializer="json")
strict["point"] = [1, 2]
try:
    strict["point"] = (1, 2)
except TypeError as exc:
    print(exc)

packed = KVStore(
    "values_packed",
    serializer=(lambda value: zlib.compress(json.dumps(value).encode()), lambda data: json.loads(zlib.decompress(data))),
)
packed["report"] = {"rows": list(range(5))}
packed["report"]  # -> {'rows': [0, 1, 2, 3, 4]}
```

```text
JSON serialization would not preserve the original value types
```

Pickle runs code when it loads data. See the
[security notes](#security-notes) before using `"auto"` or `"pickle"` with a
database file other people can write to.

### Memoization

`store.memoize(ttl=None, key_prefix=None)` is a decorator that caches a
function's results in the store. It works on plain functions and on coroutine
functions. The store must accept `str` keys.

```python
cache = KVStore("cache", key_type=str)
calls = []


@cache.memoize(ttl=300)
def area(width, height=1):
    calls.append((width, height))
    return width * height


(area(3, height=4), area(3, height=4))  # -> (12, 12)
calls                                   # -> [(3, 4)]
```

The cache key is built from the function's module and qualified name (or
`key_prefix`) and the `repr()` of the arguments. Arguments therefore need a
`repr()` that identifies their value. Objects with the default `repr()`,
which contains a memory address, do not work as arguments; that includes
`self` when you decorate a method. Results must be storable by the store's
serializer. To drop cached results, use `cache.prefix_delete("memo:")` or a
narrower prefix.

### Async methods and statistics

Every method has an async twin with an `a` prefix: `aget`, `aset`, `adelete`,
`apop`, `apopitem`, `asetdefault`, `aupdate`, `aclear`, `akeys`, `avalues`,
`aitems`, `attl`, `aexpire`, `apersist`, `apurge_expired`, `aincrement`,
`acompare_and_swap`, `aset_many`, `aget_many`, `adelete_many`, `arange`,
`akeys_slice`, `avalues_slice`, `aprefix`, `aprefix_keys`, `aprefix_count`,
`aprefix_delete`, `ascan`, `astats`, `acreate_table` and `adrop_table`. The
operators have named twins: `alen()` for `len(store)` and `acontains(key)` for
`key in store`. `async for key in store` iterates the keys.

`stats()` returns counts for monitoring.

```python
import asyncio


async def main():
    await cache.aset("greeting", "hello", ttl=60)
    print(await cache.aget("greeting"), await cache.alen(), await cache.acontains("nope"))
    print([key async for key in cache])
    print(await cache.astats())


asyncio.run(main())
```

```text
hello 2 False
['greeting', "memo:__main__.area:(3,):[('height', 4)]"]
{'total_keys': 2, 'expired_keys': 0, 'active_keys': 2, 'key_format_counts': {'str': 2}, 'namespace': '', 'table': 'cache', 'serializer': 'auto', 'key_type': 'str', 'enforce_key_type': True}
```

### The `KV` singleton

`KV` is a `KVStore` subclass with one instance per process. The first
`KV(...)` call creates the store from its arguments (the default table is
`kv_default`). Every later call returns the same object and ignores its
arguments. `KV.reset()` forgets the instance, so the next call creates a new
one; it does not delete any data.

```python
from obele import KV

kv = KV("app_state", key_type=str)
kv["mode"] = "maintenance"

KV("ignored_name") is kv  # -> True
KV()["mode"]              # -> 'maintenance'

KV.reset()
KV("app_state")["mode"]   # -> 'maintenance'
KV.reset()
```

!!! note "After `Database.configure()`"
    The instance, and the key type a store has inferred, stay bound to the
    database they were created on. After `Database.configure()` switches to
    another database, `KV()` raises `DatabaseError` (`no such table`) until
    you call `KV.reset()`; it never writes to the wrong database. Create
    stores after the database is configured, and create new ones when you
    switch.

## Errors

All exceptions that obele defines derive from `ORMError`.

```text
ORMError
├── FieldValidationError
├── RecordNotFoundError
├── MultipleResultsError
├── DatabaseError
│   └── IntegrityError
├── MigrationError
└── ConfigurationError   (also a ValueError)
```

| Exception | Raised when |
| --- | --- |
| `FieldValidationError` | A value cannot be converted to its field's type or fails validation: on assignment, in `save()`, `bulk_create()`, `bulk_update()`, `upsert()` and `QuerySet.update()`. Also when a foreign key names a model that does not exist, and when stored JSON or pickle data cannot be decoded. |
| `RecordNotFoundError` | `get()`, `get_by_pk()`, `latest()` or `earliest()` find no row; `refresh()` finds the row gone; `save()` finds that the row of a changed instance no longer exists; `delete()`, `refresh()` or a reverse manager is used on an unsaved instance. |
| `MultipleResultsError` | `get()` or `get_or_none()` match more than one row. |
| `DatabaseError` | SQLite reports an error: invalid SQL, a missing table or column, a locked database, a file that cannot be opened. Also raised by obele for operations it refuses, such as `execute_script()`, `vacuum()`, `backup()` or `Database.using()` inside a transaction, a statement sent to a transaction that has already ended, overlapping nested transactions, and index-name collisions. |
| `IntegrityError` | SQLite rejects a statement because of a constraint: `UNIQUE`, `NOT NULL`, `CHECK`, a foreign key, or a primary key that already exists. |
| `MigrationError` | `migrate()` cannot bring the table in line with the model. |
| `ConfigurationError` | `Database.configure()` or `Database.using()` receive an invalid PRAGMA name or value. |

`sqlite3` exceptions do not escape from obele calls. They are converted to
`DatabaseError` or `IntegrityError`, and the original exception is available
as `__cause__`.

```python
import sqlite3

from obele import Database, DatabaseError, IntegrityError, Model, ORMError, TextField

Database.configure(":memory:")


class Tag(Model):
    name = TextField(unique=True)


Tag.create_table()
Tag.create(name="python")

try:
    Tag.create(name="python")
except IntegrityError as exc:
    isinstance(exc, DatabaseError)                   # -> True
    isinstance(exc, ORMError)                        # -> True
    isinstance(exc.__cause__, sqlite3.IntegrityError)  # -> True
```

obele raises built-in exceptions for mistakes in how a call is written:

- `ValueError` for invalid arguments, such as an unknown field name in a
  query, a negative limit, an unsupported combination of queryset methods,
  an invalid `regex` pattern, an unusable pagination cursor, an invalid
  transaction mode, or two foreign keys that claim the same reverse relation
  name.
- `TypeError` for arguments of the wrong type, such as an unknown keyword in
  a model constructor, a non-integer limit, or a `KVStore` key of the wrong
  type.
- `KeyError` for a missing `KVStore` key, and `IndexError` for a queryset
  index past the last row.

## Testing patterns

Tests should not share data. Give each test its own database with
`Database.using()`: the code under test needs no changes, the global
configuration is not touched, and an in-memory database disappears when the
block ends.

With pytest, a fixture that wraps every test:

```python
import pytest

from obele import Database, Model, TextField, create_all


class Note(Model):  # in a real project, import your models instead
    body = TextField()


@pytest.fixture(autouse=True)
def database():
    with Database.using(":memory:"):
        create_all()  # tables for every model imported so far
        yield


def test_create_note():
    Note.create(body="first")
    assert Note.count() == 1


def test_starts_empty():
    assert Note.count() == 0
```

Notes on this pattern:

- A scope applies to the thread or task that entered it. It covers the test
  function and everything it calls directly. For an async test, enter the
  scope inside the test itself with `async with Database.using(":memory:")`,
  because a fixture may run in a different task.
- To test against a real file, for example to check behavior across
  connections, use `Database.using(str(tmp_path / "test.db"))`.
- `create_all()` only knows the models whose modules have been imported.
- A `KVStore` creates its table when the object is created. For a store that
  is created at import time, call `store.create_table()` in the fixture.
- [Signal](#signals) receivers are global. A test that connects one should
  disconnect it afterwards.

With `unittest`, or when the code under test starts its own threads,
reconfigure the global database instead. All threads then see the same
in-memory database.

```python
import unittest

from obele import Database, Model, TextField, create_all


class Note(Model):
    body = TextField()


class NoteTests(unittest.TestCase):
    def setUp(self):
        Database.configure(":memory:")
        create_all()

    def tearDown(self):
        Database.close_all()

    def test_create_note(self):
        Note.create(body="first")
        self.assertEqual(Note.count(), 1)

    def test_starts_empty(self):
        self.assertEqual(Note.count(), 0)


result = unittest.main(argv=["notes"], exit=False).result
(result.testsRun, result.wasSuccessful())  # -> (2, True)
```

## Security notes

### Pickle

`PickleField` and `KVStore` (with the default `"auto"` serializer, with
`"pickle"`, and for non-scalar keys when `enforce_key_type=False`) store data
with `pickle`. Loading pickled data can run arbitrary code. Anyone who can
write to the database file can therefore run code in every process that reads
it.

- Use them only with database files that your application alone writes.
- For data that comes from, or is shared with, other parties, use `JSONField`
  and `KVStore(..., serializer="json")`. A JSON-only store never unpickles
  values or keys, whatever the table contains.

### SQL text

obele passes values as bound parameters and checks the names it puts into
SQL. Values given to `create()`, `filter()`, `exclude()`, `update()`, the
lookups and `Value()` cannot change the statement, and table names, column
names, annotation aliases, function names and PRAGMA names must be plain
identifiers.

The following take SQL text and use it as written. Never build that text from
untrusted input; pass values through the `params` argument instead:

- `Database.execute()`, `executemany()`, `execute_script()`, `execute_read()`,
  `fetchone()`, `fetchall()`, `fetch_value()` and their async twins
- `Model.raw()`
- `RawSQL()`
- the field options `check` and `db_default`, and the model option
  `check_constraints`

```python
from obele import Database, Model, RawSQL, TextField

Database.configure(":memory:")


class Tag(Model):
    name = TextField()


Tag.create_table()
Tag.create(name="python")

user_input = "x' OR '1'='1"

Tag.filter(name=user_input).count()                                # -> 0
Tag.raw("SELECT * FROM tag WHERE name = ?", [user_input])          # -> []
Tag.annotate(hit=RawSQL("name = ?", [user_input])).first().hit     # -> 0
```

### Input that selects fields or patterns

- Passing a user-supplied dictionary as `filter(**params)` cannot inject SQL,
  but it lets the user choose which fields, relationships and lookups are
  queried. Accept only the keys you intend to expose. The same goes for
  user-supplied `order_by()` names.
- `like`, `glob` and `regex` lookups and `KVStore.scan()` treat their value as
  a pattern. A user-supplied regular expression runs in Python's `re` module
  and can be made very slow; prefer `contains`, `startswith` and `endswith`,
  which take literal text.
- `SearchIndex.search()` takes FTS5 query syntax. Quote user text as shown in
  [Full-text search](#full-text-search).
