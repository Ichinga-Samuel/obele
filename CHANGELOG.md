# Changelog

## Unreleased

### Fixed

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

- Added regression coverage for the corrected edge cases, bringing the suite
  to 669 passing tests.
- Added an independent reviewer guide that inventories every runtime module
  and symbol, defines line-by-line evidence requirements, records current
  uncovered branches, and provides repeatable whole-library sign-off steps.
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
