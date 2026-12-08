# Changelog

## 2.0.0 (2026-12-08)

This release changes behavior in ways that can affect existing code. Read the
"Changed" list before upgrading from 1.x.

### Changed

- Negative conditions are NULL-safe. `exclude()`, `~Q(...)` (also nested in
  other `Q` objects) and the conditions of `update()`, `delete()` and
  `having()` leave out only rows for which the condition is true; rows where
  it is unknown because a column is NULL are kept (`exclude(age__lt=18)` keeps
  rows with a NULL `age`). `field__ne=value` matches NULL rows too.
  `None` inside an `in`/`not_in` list stands for NULL (`in=[1, None]`,
  `not_in=[1, None]`), `not_in=[1]` keeps NULL rows, and NULLs returned by an
  `in`/`not_in` subquery are ignored, so
  `Author.exclude(id__in=Post.values_list("author", flat=True))` returns the
  authors without posts even when some posts have no author.
- `gt`, `gte`, `lt`, `lte`, `between`/`range` (including a `None` bound),
  `like`, `glob` and `regex` raise `ValueError` for `None` when the filter is
  built, instead of silently matching nothing. Use `field__is_null=True`.
- `DateTimeField` stores aware datetimes in UTC and reads them back as aware
  UTC datetimes; filter values are converted the same way, so equality,
  comparisons and `order_by()` compare instants across offsets. Naive
  datetimes are stored unchanged. Rows written by 1.x with other offsets still
  load; `bulk_update()` over them rewrites them in UTC.
- Queries built by the ORM order and compare `IPAddressField` values
  numerically (`order_by()`, `latest()`/`earliest()`, `gt`/`lt`/`range`,
  `Min`/`Max`, `aggregate("MIN"/"MAX")` and cursor pagination, also through
  relations, against `F()`, and for a foreign key to an IP primary key):
  `10.0.0.2` sorts before `10.0.0.10`, IPv4 before IPv6. The column stays
  plain `TEXT`, so existing tables need no migration and other tools can still
  read and write the file. Raw SQL gets this order with
  `ORDER BY ip COLLATE obele_ip` (every obele connection registers the
  collation); equality still compares the text.
- `create()`, `save()` of a new instance, `get_or_create()`,
  `update_or_create()` and `upsert()` leave a field with a `db_default` that
  was never given a value out of the `INSERT`, so the database default
  applies, and read the stored value back. A non-nullable field with a
  `db_default` can therefore be omitted. In `upsert()`, a field named in
  `update_fields` without a value is set to its default on conflict, and the
  conflict fields are always written as given.
- `Model.migrate()` raises `MigrationError` instead of dropping columns
  silently: a rebuild that would discard stored columns no field reads
  (directly or through `rename_fields`) needs `allow_drop=True`.
  `obele-orm migrate` has the matching `--allow-drop` flag, migrates all
  selected models in one transaction (any failure leaves every table
  unchanged) and reports each model as created, rebuilt (with the dropped
  columns) or up to date.
- `async def` signal receivers run. A coroutine function connected to a model
  signal used to be called and never awaited; its awaitable now runs to
  completion before the next receiver and before the write continues, and its
  exceptions propagate. Under the async model methods it runs on the event
  loop that awaited the call (with the same transaction and scoped database)
  and may await other obele async calls; from sync code it runs with
  `asyncio.run()`, or on a helper thread when sync code is called inside a
  running loop. A sync receiver that returns a task of the running loop
  (fire-and-forget) is left unawaited, as before.
- The default database file is now `obele.db` (it was `DB.sqlite3`). It is
  used when neither `Database.configure()` nor the `OBELE_DATABASE`
  environment variable names a database. To keep using an existing file, call
  `Database.configure("DB.sqlite3")` or set `OBELE_DATABASE=DB.sqlite3`.
- `Model.upsert()` updates only the fields you pass when the row already
  exists. Fields left out keep their stored values; they used to be reset to
  their defaults. Pass `update_fields` to name the columns explicitly. As a
  consequence, an upsert that hits a soft-deleted row no longer restores it:
  pass `is_deleted=False, deleted_at=None`, or call `restore()` on the
  returned instance.
- `save()` and `asave()` raise `RecordNotFoundError` when the instance has
  changes but its row no longer exists. They used to report success without
  writing anything. An update that a trigger handles (an `INSTEAD OF UPDATE`
  trigger on a view, or `RAISE(IGNORE)`) is not treated as a missing row.
- Iterating a queryset (`for obj in qs`, `async for obj in qs`) reads every
  row before the loop body runs, so saving or deleting rows inside the loop
  can no longer revisit rows or loop forever. Rows are converted to objects as
  the loop advances, but a loop that stops early has still read the whole
  result: use `first()`, `exists()` or a slice for that, and `iterator()` or
  `aiterator()` to stream a large read-only result.
- A thread or task that outlives the `Database.transaction()` block it was
  started in gets `DatabaseError` for further statements. They used to run on
  the transaction's connection after the block had ended, outside any
  transaction.
- `Database.using()` raises `DatabaseError` when entered inside an open
  transaction. It used to be ignored there, so statements meant for the scoped
  database ran on the transaction's database. Enter the scope first and open
  the transaction inside it.
- `Database.backup()` and `abackup()` raise `DatabaseError` inside a
  transaction, where they used to hang forever. Take the backup before or
  after the transaction.
- Two foreign keys from one model to the same target need distinct
  `related_name` values. Declaring them with the same reverse accessor name
  (including the default `<model>_set`) raises `ValueError` at class
  definition; one accessor used to be dropped silently.
- A subclass with its own table no longer inherits its parent's reverse
  accessors, which returned rows related to the parent table (a subclass that
  keeps its parent's `table_name` still has them). When several bases of a
  model declare a field with the same name, the model uses the one Python
  attribute lookup finds, so `_fields`, the column and the attribute agree.
- `SearchIndex.search()` and `search_count()` apply the model's default
  queryset, so soft-deleted rows of a `SoftDeleteMixin` model are no longer
  returned or counted.
- An empty `Q()` is neutral: `Q() | Q(a=1)` used to match every row, and
  `exclude(Q())` used to match none.
- A `filter()` or `having()` condition on an annotation is bound to the
  expression the alias had when the condition was added; annotating the same
  alias again no longer changes what an earlier condition compares.
- The `regex` lookup rejects an invalid or non-string pattern with
  `ValueError` when the filter is built. `cursor_paginate()` rejects a cursor
  it cannot use with `ValueError` before running a query: a value the cursor
  field cannot convert (this was a `FieldValidationError` for `DecimalField`,
  `UUIDField`, `BooleanField` and `EnumField` cursors), NaN, an integer beyond
  64 bits, or text that is not a number for a numeric field.
- `IPAddressField` rejects `IPv4Interface`/`IPv6Interface` values, and
  `IntegerField` rejects values that would be bound outside SQLite's 64-bit
  range, both with `FieldValidationError`. `TimestampField` rejects NaN,
  infinite and out-of-range epoch numbers and datetimes the same way, and
  drops fractional seconds before 1970 by rounding down instead of up.
- `KVStore` raises `ValueError` for a `ttl` too large to represent and for
  `range()` bounds outside the signed 64-bit range, instead of a raw
  `OverflowError`. Reading an expired key no longer waits for a write
  transaction open elsewhere; the expired row is removed by a later read or by
  `purge_expired()`.
- `obele-orm migrate` rejects an empty `--database` value, and imports the
  model modules with the target database bound, so a module-level `KVStore`
  creates its table there. A run rejected for a usage error leaves the
  caller's database binding untouched.
- `contains`, `startswith`, and `endswith` are now case-sensitive, as
  documented. They previously compiled to SQLite `LIKE`, which ignores ASCII
  case, so `name__contains="ali"` matched `"Alice"`. They now use `GLOB`;
  the `i`-variants keep using `LIKE` (ASCII case folding, as in SQLite).
- `JSONField` and `PickleField` store assigned values as-is. Assigning the
  string `"hello"` to a `JSONField` used to be parsed as JSON (and failed;
  `"123"` silently became the integer `123`), and assigning `bytes` to a
  `PickleField` unpickled them. Decoding now happens only when reading from
  the database, through the new `Field.from_db()` hook.
- `IntegerField` rejects assigned floats and decimals that are not integral
  (`12.7` used to be truncated to `12`). Values already stored in the column
  are still read leniently.
- `bulk_create()` and `QuerySet.update()` coerce values exactly like
  attribute assignment (`"5"` becomes `5` for an `IntegerField`) before
  validating, and `bulk_create()` rejects unknown keys instead of silently
  ignoring them.
- `order_by()` with no arguments clears the existing ordering.
- `first()`, `get()`, and indexing apply `prefetch_related()`.
- Connecting the same signal receiver twice for the same sender registers it
  once.
- `Model.migrate()` no longer rebuilds a table whose stored definition already
  matches the model; it only synchronizes the model-managed indexes.
- `IntegerField` and `RealField` reject `min_value` greater than `max_value`
  when the field is declared, instead of silently rejecting every value.
- `exclude(Q1, Q2)` now excludes rows matching both conditions
  (`NOT (Q1 AND Q2)`), like `exclude(a=..., b=...)`; it used to exclude rows
  matching either.
- `limit()`, `offset()`, slices, and indexes require integers (`TypeError`
  otherwise). `latest()`/`earliest()` refuse a limited or sliced queryset, and
  `last()` on one returns the last row of that window. `latest("-field")`
  now returns the smallest value.
- `annotate()` rejects aliases that reuse a field or column name, `defer()`
  rejects the primary key, `prefetch_related()` rejects unknown relation names
  immediately, and combining `prefetch_related()` with `values()` raises
  `ValueError`.
- `Model` equality and hashing use the concrete class: rows of a subclass
  stored in another table no longer compare equal to parent rows.
- `SearchIndex` requires an integer primary key, and `create()` indexes the
  rows that already exist when it creates the index.
- `RealField` rejects NaN, `BlobField` rejects non-bytes values such as `3`,
  `JSONField` rejects NaN/Infinity (invalid JSON), and a non-finite float
  column default is rejected.
- `KVStore`: reads no longer fix an undeclared key type (only writes do);
  `delete()` raises `KeyError` for an expired key and `delete_many()` counts
  only live keys (expired rows are still removed); `increment()` keeps an
  existing TTL; `-0.0` and `0.0` are one key; namespaces may not contain NUL;
  `int` keys must fit in 64 bits; a `serializer="json"` store rejects keys it
  would have to pickle.
- Invalid PRAGMAs passed to `Database.configure()`/`using()` raise
  `ConfigurationError`, which now subclasses `ValueError`.
- Creating an index whose generated name is already used by another table's
  index (compared case-insensitively) raises `DatabaseError` instead of silently skipping the index.
- `KVStore` rejects unpicklable values with `TypeError`, and the `KV`
  singleton is initialized outside its class lock: when first calls race, the
  first to finish is published.

### Added

- `Model.migrate(allow_drop=...)` / `amigrate()`, and `obele-orm migrate
  --allow-drop`.
- `in`/`not_in` lists of any length: more than 900 values are sent as one
  JSON parameter, so SQLite's limit on bound variables (32,766) no longer
  applies.
- The `obele_ip` collation, registered on every connection obele opens, and
  `Field.order_collation`, the collation the ORM applies when it orders a
  field.
- `Database.transaction(foreign_keys=False)` suspends foreign-key
  enforcement for a root transaction (SQLite's recommended way to rebuild a
  table) and restores the previous setting afterwards.
- `Database.in_transaction()`.
- `Field.from_db()`, `Field.clean()`, `Field.get_default()`, and
  `Field.has_default`; `ForeignKeyField.target_field`.

### Fixed

- `Database.close_all()`, `configure()` and the end of a `Database.using()`
  scope no longer close a connection while another thread runs a statement on
  it, which could fail the statement or crash the interpreter (access
  violation). A busy connection is closed by its own thread right after the
  statement; this covers statements run through obele's API, including the
  key-value store's cleanup of expired keys, but not cursors you keep reading
  from `execute()`/`execute_read()`. A transaction's `BEGIN` and the rollback
  of an abandoned one run under the transaction's lock, and a thread's first
  statement no longer fails when `close_all()` lands while its connection
  opens.
- A `filter()` added after one whose condition contained an OR was joined to
  the OR's last branch only (`X OR Y AND Z`); conditions are parenthesized.
- Awaiting obele's async methods inside many concurrent `async def` receivers
  cannot exhaust the event loop's default thread pool and hang.
- **Found by the release review** (each has a regression test in
  `tests/test_release_*.py`):
  - A transaction block exited from a different context than it was entered in
    (for example an async generator closed by another task) raised
    `ValueError` and left the write lock held forever. A task cancelled while
    its transaction was committing could commit part of the work.
  - Every thread that used the database left its connection open after the
    thread exited, until `Database.close_all()`; the connection is now closed
    when the thread ends. A cursor from `Database.execute()` that still holds
    rows (`... RETURNING`) keeps its connection open until it is collected, so
    its rows can still be fetched; a cursor from `Database.execute_read()` must
    be read before its thread ends.
  - `Database.close_all()`, `configure()` and leaving a `Database.using()`
    scope could close a transaction's connection while a statement was running
    on it in another thread, which could crash the interpreter. They now wait
    for the statement, and the transaction then fails with `DatabaseError`.
  - Opening a transaction on an unusable database file raised a raw
    `sqlite3.DatabaseError` and leaked the connection; a connection whose
    transaction was opened inside a `Database.using()` scope could be returned
    to another database's pool.
  - A typed `KVStore` created over an empty namespace ignored a key type
    written later by another store object or process: iteration and
    `popitem()` used text order, and a first write could mix key types and
    make the store unusable. (Two store objects racing their very first
    writes with different key types can still mix them.)
  - `migrate()` planned its row copy before taking the write lock. When
    several processes migrated at start-up, the one that lost the race could
    regenerate callable defaults over committed values or fail on an
    already-applied rename. It also matched existing table and column names
    case-sensitively, so a table whose columns differed from the model only in
    letter case lost its data and keys.
  - A model class named `Model` was never registered; creating a row through
    a reverse-relation manager left that relation's prefetched rows stale;
    `upsert(update_fields=[])` raised `RecordNotFoundError` when the surviving
    row was soft-deleted; a failed `SoftDeleteMixin.delete()` or `restore()`
    left the instance claiming the new state.
  - `filter()`/`having()` on an annotation whose alias matches a column of a
    joined table compared the joined column and returned wrong rows; a
    queryset filtered on an annotation, or limited and ordered by one, failed
    in `aggregate()`, as a subquery, and in `update()`/`delete()`; evaluating a
    queryset annotated over a relation modified it; `paginate()`, `limit()`,
    `offset()` and slices beyond 64 bits raised `IntegrityError`.
  - `TimestampField` failed with `OSError` on Windows for instants before 1970
    or far in the future; a `ForeignKeyField` ignored the target key's
    `from_db()` and could not reference an `EnumField` primary key; conversion
    hooks supplied by a mixin were skipped when rows were loaded; a `bytearray`
    default produced a text literal in the column `DEFAULT`.
  - `SearchIndex.create()` kept a stale index after the model table was
    dropped and recreated, so searches returned rows that did not match; a
    strong `Signal.connect()` after a weak one left the receiver weakly
    referenced; the CLI reported a `ValueError` from an imported module as an
    argument error without naming the module, and a module-level `KVStore`
    created a stray database file in the current directory during `migrate`.
- **Found by the independent review handbook** (each has a regression test in
  `tests/test_review_findings.py`):
  - A key-value store created with `serializer="json"` but
    `enforce_key_type=False` unpickled stored keys, executing code from a
    hostile database; its docstring promised nothing would be unpickled.
  - `Database.executemany()` left its transaction open when the parameter
    iterator raised a Python exception; later writes on that thread silently
    joined the uncommitted transaction.
  - A transaction whose connection was closed underneath it (for example by
    `configure()` in another thread) never released the write lock, hanging
    every later write. A task cancelled while its async transaction was being
    opened stranded a connection inside an open transaction.
  - Concurrent nested blocks inside one async transaction released each
    other's savepoints and could commit a failed block's writes; overlapping
    exits now raise `DatabaseError`.
  - `migrate()` dropped any existing table named `{table}__new`, checked
    foreign keys only for the rebuilt table (a parent rebuild could break its
    children), evaluated a callable default once for every backfilled row,
    accepted renames from columns that do not exist, and broke views without
    warning.
  - A reverse-relation name conflict made every later model definition in the
    process fail; a second model reusing a `related_name` was silently
    ignored; a redefined model kept a stale reverse accessor.
  - `BooleanField` filters such as `flag="off"` matched the true rows.
  - Foreign keys to a primary key with a custom Python type (for example an
    `IntEnum`-typed `IntegerField`) loaded as plain `int`, so saving the row
    failed.
  - `limit(n).last()` returned a row outside the window; `aggregate()` over a
    relation added a join to the caller's queryset; a subquery over
    `values_list("field")` selected the primary key; `update(col=<queryset>)`
    produced invalid SQL; nested or ordered set operations were grouped
    incorrectly or produced invalid SQL, and dropped annotations; `Count(...)
    + 0` annotations collapsed the query to one row; `having()` broke
    `aggregate()` and subqueries; `distinct()` and `order_by()` on renamed
    columns were ignored or failed after a set operation; `contains=None`
    matched the text "None"; `like` on a `JSONField` never matched; `only()`
    overrode `values()`; an explicit INNER join was downgraded to an implicit
    LEFT join; `in_bulk()` ignored prefetching; prefetching or `in_bulk()` with
    more than SQLite's variable limit failed.
  - Cursor pagination silently mis-paged pre-sliced querysets and projections
    without the cursor field.
  - Signal deduplication treated two built-in methods of one object
    (`bucket.append`, `bucket.extend`) as the same receiver.
  - A search index made every insert into a UUID-keyed model fail.
  - `SoftDeleteMixin.delete()` inserted a deleted row for an unsaved instance
    with an explicit primary key; `TimestampMixin` kept the original
    `created_at` when a loaded row was saved as a copy.
  - Key-value lazy expiry could delete a value another writer had just
    replaced; nested values JSON would retype (such as an `IntEnum` in a list)
    were stored as JSON; lone surrogates and out-of-range `int` keys raised raw
    encoding and overflow errors; the `KV` singleton could be initialized with
    another caller's arguments; typed key iteration could not use the partial
    indexes.
  - `validate_identifier()` and the slug and email validators accepted a
    trailing newline.
  - `file::memory:` without `cache=shared` gave every connection a private
    database; `Database.tables()` hid tables named like `sqlite1`; closed
    event loops leaked through contended async locks; async `RETURNING`
    results were drained after the write lock was released.
  - The CLI could not import models from the current directory when run as
    the installed script, hid the cause of import errors, crashed on relative
    module names, validated rename columns only after migrating earlier
    tables, and rejected `module.Class` references in `--rename`.
  - `TimestampField` filters rejected ISO strings, `RealField` raised a bare
    `OverflowError` for huge integers, and `JSONField` raised a bare
    `UnicodeDecodeError` for undecodable bytes.
  - Found by re-reviewing the fixed code: `KVStore.pop()`/`popitem()` raised
    `KeyError` when a TTL ended between their read and delete; dicts with
    `str`-subclass keys (a `str` Enum) were stored as JSON and came back with
    plain `str` keys; a rejected write still fixed an undeclared key type; an
    unpicklable value raised `AttributeError` instead of `TypeError`; creating
    the `KV` singleton inside `Database.transaction()` while another thread
    created it deadlocked; `bulk_create()` raised `KeyError` for a `None`
    auto key or a key SQLite converts by column affinity; repeating an
    already-applied rename in a later `migrate()` replaced the column with its
    default (data loss); a failed model definition left reverse accessors and
    cached foreign-key targets behind; index-name collisions that differ only in
    letter case were missed; a row whose JSON column held `NaN` (as earlier
    releases stored it) could not be saved; an `int` subclass could format
    itself into `LIMIT`/`OFFSET`; chunked `in_bulk()` applied the queryset's
    `LIMIT` to every chunk; method-wrapper signal receivers were stored twice
    and could not be disconnected; and `SearchIndex` rejected an integer
    foreign-key primary key.
  - Found in the third review round: async tasks sharing one transaction ran
    statements concurrently on its connection ("bad parameter or other API
    misuse"), and racing nested blocks could still commit a failed block (each
    transaction now serializes its connection with its own lock); an async
    transaction being opened or committed when `asyncio.run` shut down was left
    open or released mid-commit (the worker is now an executor future, which
    shutdown does not cancel); pruning closed event loops raced with loops in
    other threads; `bulk_create()` could reorder rows whose keys SQLite converts
    (`"9.0"` into an INTEGER key); a failed model definition could keep
    another model's pending foreign key pointed at the failed class; and a
    `KVStore` write rolled back with its transaction still fixed an undeclared
    key type (a key type inferred inside a transaction that ended without
    storing a row is now fixed afresh by the next write).

- **Data loss in `Model.migrate()`.** Rebuilding a table that other tables
  reference deleted every referencing row through `ON DELETE CASCADE` and
  left the child tables' foreign keys pointing at a dropped `*__old` table.
  The rebuild now follows SQLite's documented procedure with foreign-key
  enforcement suspended, recreates custom indexes and triggers (including
  `SearchIndex` sync triggers, which were silently dropped before) when they
  still compile against the rebuilt table - ones that reference removed
  columns are skipped with a warning on the `obele` logger - keeps dependent
  views working, verifies `PRAGMA foreign_key_check`, and reports failures as
  `MigrationError` after rolling back. Rebuilding a referenced
  table inside an outer transaction, where enforcement cannot be suspended,
  is refused.
- In-place changes to `JSONField`/`PickleField` values
  (`doc.data["key"] = 1`) are now detected by dirty tracking and saved.
- Mutable literal defaults (`JSONField(default=[])`) are copied per instance
  instead of being shared by every instance.
- Models with a non-integer primary key (`UUIDField(primary_key=True)`)
  could not be updated, deleted, refreshed, or referenced: the raw `UUID`
  was bound as a SQL parameter. Primary keys are now serialized by their
  field, and `ForeignKeyField` follows the target key's column type,
  conversion, and validation.
- `latest()` and `earliest()` ignored the requested field when the queryset
  was already ordered; they now order by that field alone.
- `explain()` printed raw row dictionaries instead of the plan text; it now
  returns an indented plan tree.
- A failed `update()` whose expression referenced a joined relation left the
  join on the caller's queryset, making it unusable for later updates.
- `choices` were ignored by `RealField`, and checked against raw instead of
  converted values by `EnumField` and `IPAddressField`.
- `DateField` stored a full timestamp when given a `datetime` in queries, and
  now also reads legacy rows holding datetime text.
- A `COMMIT` that fails (for example on a deferred foreign-key violation) is
  rolled back, so the pooled connection is not left inside a transaction that
  breaks the next `Database.transaction()`.
- Re-entering the same `Database.using()` scope no longer reuses connections
  closed by the previous exit.
- Each event loop now has its own async write lock; previously a second loop
  replaced the shared lock while the first loop could still hold it.
- `IntegerField` conversion of `inf` raised `OverflowError` instead of
  `FieldValidationError`.
- An expired KV key's lazy cleanup no longer fails a read when another
  writer holds the database lock.
- The migration CLI closes every connection it opened, including pooled
  transaction connections, and reports ORM failures such as `MigrationError`
  as a one-line error with exit status 1 instead of a traceback.
- `SoftDeleteMixin.restore()` on an unsaved instance raises
  `RecordNotFoundError` instead of inserting a new row.

### Performance

- ORM hot paths, measured with paired A/B benchmarks (CPU time) against the
  code before the change, with no behavior change: model construction is
  about 23% faster and a `create()` loop about 17%; `get()`,
  `filter(...).first()`, `count()` and `exists()` 12-18%; `values()` and
  `values_list()` 21-29%; `save()` 18-25%; `QuerySet.update()` and `delete()`
  about 9%; `bulk_create()` 6-11%; dirty tracking on models with JSON fields
  about 26%.
- Query results are hydrated by positional loaders compiled once per model
  and column layout, and conversions are skipped when SQLite already returns
  the field's native type: roughly 30% faster `all()`, 40% faster
  `select_related()`, and 45% faster flat `values_list()`.
- `count()`, `exists()`, and `aggregate()` drop an `ORDER BY` that cannot
  change their result, letting SQLite avoid a sort: ordered `count()` is
  about 3x faster and `paginate()` about 10x faster on a 20k-row table.
- `Signal.send()` is lock-free and returns immediately when nothing is
  connected; model classes no longer rescan the whole registry to install
  reverse relations.
- KV iteration and `keys()` no longer load values, scalar JSON values skip
  the round-trip check, and `stats()` runs a single query.

- Cursor pagination now returns the immediately preceding window for
  `before=`, preserves ascending or descending display order, supports
  projected values, and rejects ambiguous cursor/order combinations.
- `values()` and `values_list()` now apply each field's `to_python()`
  conversion instead of leaking raw JSON, date/time, enum, and boolean storage
  values.
- Chained queryset slices, indexing, `first()`, and `get()` no longer escape a
  limit already present on the queryset. Bulk update/delete now reject
  limit/offset and grouping modifiers they cannot honor.
- `Model.bulk_update()` validates its fields and instances and updates only
  the corresponding dirty-state snapshots; unrelated unsaved changes remain
  dirty.
- Weak bound-method signal receivers can be disconnected, dead receivers no
  longer make `has_receivers()` report a false positive, and sender-specific
  receivers count when no sender filter is supplied.
- Generator inputs now work with `__in`/`__not_in`, and `__not_in` supports
  subqueries.
- Large KV `get_many()` and `delete_many()` calls are chunked below SQLite's
  conservative parameter limit; multi-chunk deletes remain atomic.
- PRAGMA setters and SQLite optimizer calls now use the synchronized write
  path in both sync and async code.

### Hardened

- Model definitions reject multiple primary keys, duplicate column mappings,
  and invalid `unique_together`/`index_together` fields. Instances reject
  unknown constructor fields, and non-integer primary keys require a value.
- Generated SQL validates arithmetic operators, function names, join types,
  boolean-query connectors, migration rename columns, and configured PRAGMA
  values before interpolation.
- JSON-only KV stores refuse non-JSON rows and serializer overrides. Custom
  serializers, TTL values, limits, and mapping-style `pop()` arguments now
  receive explicit runtime validation; singleton initialization is serialized.
- Boolean, integer, real, and date/time field coercion now reports invalid
  values consistently as `FieldValidationError`.
- FTS indexes require `TextField` inputs, safely quote tokenizer/content
  options, validate pagination bounds, and create/drop their schema atomically.

### Quality

- Added regression coverage for the corrected edge cases and end-to-end tests
  for the migration CLI (previously executed only at import time); 31 of the
  new regression tests fail against the previous implementation. An independent review of the refactor found seven
  further edge cases, all fixed and covered before release.
- Consolidated duplicated code: one ISO date/time field base, shared
  conversion/validation bases for decimal, UUID, enum, and IP fields, one
  membership-lookup compiler, one aggregate base class, shared KV row and
  prefix helpers, and a re-exporting `obele/__init__.py`.
- Added an independent reviewer guide that inventories every runtime module
  and symbol, defines line-by-line evidence requirements, records current
  uncovered branches, and provides repeatable whole-library sign-off steps.
- Replaced the reviewer guide with an Independent Review Handbook
  (`docs/reviewer_guide.md` and `docs/review/`): a line-by-line review of every
  module with per-line test evidence, executed mutations for every unit with
  decision logic, a strength rating for every test, ten runnable end-to-end
  scenarios, verified fault injection, and consolidated findings with a status
  for each. The tooling that produces and checks this evidence lives in
  `tools/review/` (not shipped in the package); `mutate.py` puts its private
  copy on `PYTHONPATH`, so CLI tests that start a subprocess see the mutation.
- Added `tests/test_review_findings.py` (124 tests): a regression test for
  every defect the handbook found, each failing on the code before its fix,
  plus tests for the most important gaps the surviving mutations exposed.
- Added six `tests/test_gaps_*.py` files (416 tests) that kill every surviving
  mutation a deterministic test can observe; 20 remain, each observable only
  under real concurrency, as memory growth, as timing, or through discarded
  internals. The suite now has 1,287 tests; statement coverage is 98.7% and the
  suite detects 98% of the recorded non-equivalent mutations.
- `tools/review/mutate.py` retries a copy that raced with a vanishing file and
  checks `pyproject.toml`, so a half-made copy can no longer report false
  survivors; `tools/review/check_page.py` now really compares cited SHA-256
  values (its pattern contained backspace characters).
- Python 3.14 is now a required CI target rather than an allowed failure.
- Pyright is now part of the development dependencies and required CI checks;
  the package passes with no errors or warnings.
- Coverage artifacts are ignored and contributor timing guidance reflects the
  current suite.

## 1.0.2 (2026-07-26)

Packaging and hardening release. No API changes.

### Security

- `QuerySet.update()` interpolated any keyword that was not a model field
  directly into the `SET` clause as a raw column name. Such names are now
  validated as SQLite identifiers, closing an injection path for callers
  that build update kwargs from external input
  (`qs.update(**untrusted_dict)`). Passing a real column name that is not
  a declared field still works.
- Documented that `PickleField` and the `KVStore` default `"auto"`
  serializer deserialize with `pickle`, which executes code. Use
  `JSONField` or `KVStore(..., serializer="json")` for data you do not
  control. See the Security section in the README.

### Fixed - model registry

- Models were registered under their bare class name, so two models with
  the same name in different modules silently overwrote each other: the
  first became unreachable and string foreign keys pointing at it
  resolved to the wrong class. The registry is now keyed by
  `module:ClassName`, so same-named models coexist.
- A string `ForeignKeyField(to=...)` still accepts a bare `"User"` when
  exactly one registered model has that name. When several do, it now
  raises a `FieldValidationError` naming the candidates instead of
  silently picking one. Use the qualified form -
  `to="myapp.models:User"` or `to="myapp.models.User"` - to disambiguate.

### Added

- `obele.__version__`, now the single source of truth for the release
  version (`pyproject.toml` reads it from `obele._identity`).
- `MANIFEST.in`, so the sdist ships `LICENSE`, `CHANGELOG.md`,
  `CONTRIBUTING.md`, the docs, and a *runnable* test suite - previously
  the packaged `tests/` directory was missing `conftest.py` and could not
  be collected.

### Fixed

- `pyproject.toml` declared a `dev` extra without `ruff` while the
  `dependency-groups` version had it, so the CI job installing `.[dev]`
  could not lint. The two are now in sync.
- `[tool.ruff] src` pointed at a non-existent `src/` directory.
- License metadata now uses the PEP 639 form (`license = "MIT"` plus
  `license-files`), replacing the deprecated `{text = "MIT"}` table and
  the deprecated `License :: OSI Approved` classifier. Requires
  `setuptools>=77`, which the build-system pin now reflects.
- Cleared 48 lint findings and reformatted 7 files that had drifted from
  `ruff format`.

### Changed

- CI now runs `ruff check` and `ruff format --check`, tests on Linux,
  Windows, and macOS against Python 3.13 and 3.14, runs
  `twine check --strict` on the built artifacts, and refuses to publish
  when the git tag does not match `obele.__version__`.

## 1.0.1 (2026-07-13)

Documentation and tooling release. No library behavior changed.

- Applied `ruff format` across the codebase and expanded API docstrings.
- Removed generated internal documentation from `docs/`.
- Fixed development dependencies and the CI/docs workflows.

## 1.0.0 (2026-07-12)

Major rewrite focused on correctness, features, efficiency, and a much
smaller codebase (~30% fewer lines while adding features). This release
contains breaking changes.

### Architecture

- The vendored `obele.asqlite` package is gone. Async APIs now run the sync
  implementation on a worker thread (`asyncio.to_thread`); context variables
  propagate, so scoped bindings and transactions behave identically in sync
  and async code. Async reads gained real parallelism (per-thread
  connections under WAL) instead of serializing on one shared connection.
- Transactions check out a dedicated connection pinned in a `ContextVar`;
  every statement inside the block - from any helper, sync or async - routes
  to it. Nested transactions become savepoints.
- Plain `":memory:"` databases are upgraded to a named shared-cache database
  held open by an anchor connection, so all threads and async tasks see the
  same data (previously each thread silently got its own empty database and
  the async path broke entirely on `:memory:`).
- A `REGEXP` implementation is registered on every connection, so the
  `field__regex` lookup works out of the box.

### Breaking changes

- Removed `obele.asqlite`, `async_connect`, `AsyncSQLiteConnection`, and
  `AsyncSQLiteCursor`.
- `Database.aexecute()` / `aexecutemany()` return a materialized
  `ExecResult` (`rows`, `rowcount`, `lastrowid`) instead of an async cursor;
  there is nothing to `close()`.
- `Database.configure()` no longer accepts `pool_size` / `max_connection_age`;
  `pool_status()` is replaced by `status()`.
- `Database.transaction()` yields the underlying `sqlite3.Connection`
  (instead of a wrapper) and accepts a `mode` argument
  (`DEFERRED` / `IMMEDIATE` / `EXCLUSIVE`).
- `Database.aclose()` and `Database.aget_connection()` are removed; use
  `Database.aclose_all()`.
- `DateTimeField` no longer silently defaults to `datetime.now` - pass
  `default=datetime.datetime.now` explicitly. (This also fixes
  `SoftDeleteMixin.deleted_at` being set to "now" on creation.)
- Integer primary keys no longer use `AUTOINCREMENT` (plain
  `INTEGER PRIMARY KEY` is the SQLite-recommended rowid alias).
- `Model.aggregate("SUM", ...)`-style calls are unchanged, but bare strings
  passed to expression functions (`Sum("amount")`) now correctly reference
  the column instead of binding a literal string.
- Chaining `filter()` / `annotate()` / `values()` after a set operation
  (`union` / `intersection` / `difference`) raises `ValueError` instead of
  silently ignoring the call; `order_by` / `limit` / `offset` now work on
  combined queries.
- `KVStore` no longer auto-migrates pre-namespace (0.0.x) tables.
- `execute_script()` raises inside a transaction (SQLite would implicitly
  commit it).

### Fixed

- `prefetch_related()` cache is now actually used: prefetched reverse
  managers serve `all()` / `count()` / iteration without extra queries
  (previously it stored the cache and then ignored it, hitting the database
  anyway).
- `KVStore.prefix("")` / `prefix_count("")` / `prefix_delete("")` now match
  all string keys (previously returned nothing).
- `KVStore.apop()` no longer calls sync database code on the event loop and
  correctly round-trips stored `None` values.
- Sync/async divergence bugs eliminated wholesale: every async method is now
  a thin delegate of its sync twin.
- UPDATE/DELETE statements use the primary key's column name (previously the
  attribute name, which broke custom `column_name` PKs).

### Added

- `Model.pk` property (read/write, independent of the PK field name).
- QuerySet: lazy slicing (`qs[:10]`, `qs[3]`), `last()`, `latest()`,
  `earliest()`, `in_bulk()`, and async twins.
- Expressions: `F` arithmetic (`F("views") + 1`), expression values in
  `update()`, `Count()` with no arguments (`COUNT(*)`).
- Model class-level QuerySet proxy: every QuerySet method is reachable as
  `User.order_by(...)`, `await User.aall()`, etc.
- Schema helpers: `create_all()`, `drop_all()`, `registered_models()` (and
  async twins) using FK-dependency ordering.
- Fields: `choices=` on every field, `min_value` / `max_value` on
  `IntegerField` / `RealField`, `on_delete` validation on `ForeignKeyField`.
- `Database`: `transaction(mode=...)`, `tables()`, `vacuum()`, `status()`,
  value-safety validation on `pragma()` writes.
- `KVStore.memoize(ttl=...)` decorator caching sync or async function
  results, and `increment()` starting from zero for missing keys.
- `bulk_create()` uses chunked multi-row `INSERT ... RETURNING` (about 40%
  faster) while preserving input order.

### Performance (vs 0.1.0, in-memory benchmarks)

- `get_by_pk`: ~2.9x faster; instance `save()` updates: ~2.3x faster.
- `create`: ~27% faster; `bulk_create`: ~40% faster; KV writes: ~25% faster.
- Test suite runs in roughly half the time.
