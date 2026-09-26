# Independent Review and Verification Guide

This guide is for a reviewer who did not design or write Obele. It defines a
repeatable way to inspect every source module, executable statement, branch,
class, function, method, public export, and distribution artifact without
depending on the author's intent.

The guide is deliberately stricter than ordinary API documentation. It tells
the reviewer what each unit is responsible for, which invariants must hold,
where the existing evidence lives, and what still has to be demonstrated
before making an “every line works” claim.

## What “prove” means here

Finite tests cannot mathematically prove a general Python program correct for
all inputs, Python builds, operating systems, SQLite builds, thread schedules,
or failures. A defensible engineering proof is a chain of independently
repeatable evidence:

1. **Provenance:** the exact commit, diff, Python version, SQLite version, and
   dependency lock are recorded.
2. **Static validity:** every file parses; lint, formatting, and type checks
   pass.
3. **Statement and branch execution:** every executable source line and both
   sides of every feasible branch are exercised by an asserting test.
4. **Behavioral validity:** tests assert results, persisted state, errors, and
   side effects—not merely that code executes.
5. **Boundary validity:** invalid input, empty input, limits, rollback paths,
   serialization boundaries, SQL identifier boundaries, and sync/async parity
   are challenged.
6. **Artifact validity:** documentation and both distribution formats build;
   the installed wheel is smoke-tested outside the checkout.
7. **Independent sign-off:** the reviewer records evidence and unresolved
   risk. A passing command without retained output is not a review record.

Coverage is necessary for a line-by-line claim, but it is not sufficient. A
test can execute a line without detecting a wrong operator or missing side
effect. The reviewer must pair coverage with meaningful assertions and, for
critical logic, mutation or deliberate fault injection.

## Current evidence baseline

The following results were reproduced on 2026-09-26 from base commit
`763c4c33054a069315a57cd426064a951e8eb688` plus the working-tree changes
described in the Unreleased changelog:

| Gate | Observed result |
| --- | --- |
| Runtime | CPython 3.13.8, SQLite 3.50.4, FTS5 enabled |
| Tests | 669 passed |
| Ruff lint | Passed |
| Ruff format check | Passed |
| Pyright | 0 errors, 0 warnings |
| MkDocs strict build | Passed |
| Wheel and source distribution | Built; strict metadata check passed |
| Branch-aware source coverage | 80% total; 589 statements and 172 partial branches remain |

**Decision:** the suite demonstrates broad library behavior, but the current
evidence does **not** justify saying that every executable line works. In
particular, the CLI is not dynamically covered and field/model edge branches
remain. Do not sign the final line-level assertion until the uncovered-line
ledger below is empty and the added tests survive mutation review.

Re-run every command; never treat the numbers above as permanent.

## Freeze the review target

Run these before reading code or executing tests and attach the output to the
review record:

```bash
git rev-parse HEAD
git status --short
git diff --stat
git diff --check
python --version
uv --version
uv run python -c "import sqlite3; print(sqlite3.sqlite_version); print([r[0] for r in sqlite3.connect(':memory:').execute('PRAGMA compile_options') if 'FTS5' in r[0]])"
```

Record uncommitted changes. A result obtained from a dirty tree applies to
that exact tree, not merely to the printed commit. Review `uv.lock` and
`pyproject.toml` together; a dependency declaration without a matching lock
change is incomplete.

Create a clean environment from the lock and install all review tooling:

```bash
uv sync --all-extras --group dev
```

## Run the automated gates

Run the fast structural gates first, then behavior, coverage, documentation,
and packaging:

```bash
uv run ruff check .
uv run ruff format --check .
uv run pyright obele
uv run pytest -q

uv run --with coverage coverage erase
uv run --with coverage coverage run --branch --source=obele -m pytest -q
uv run --with coverage coverage report -m
uv run --with coverage coverage html -d build/coverage-html
uv run --with coverage coverage json -o build/coverage.json

uv run --extra docs mkdocs build --strict --site-dir build/review-site
uv build --out-dir build/review-dist
uv run --with twine python -m twine check --strict build/review-dist/*
```

For a final “every executable line” gate, the coverage command must succeed:

```bash
uv run --with coverage coverage report --show-missing --fail-under=100
```

The project currently fails that last gate. Treat this as useful evidence,
not as a reason to lower the threshold. Open `build/coverage-html/index.html`,
inspect every red and yellow line, and add an assertion-driven test for each
feasible path. If a branch is truly unreachable, document the proof next to a
narrow exclusion; never blanket-exclude a file or a public method.

Run the same suite on Python 3.13 and 3.14 on Linux, Windows, and macOS. The CI
matrix is the canonical portability check. SQLite behavior and file locking
can differ by platform, so one local run is not equivalent to the matrix.

## Per-line review protocol

Use this procedure for every physical line in `obele/`:

1. Read the complete function and its callers before judging a line in
   isolation.
2. Classify the line using the table below.
3. Identify the test node that executes it and the assertion that would fail
   if the line were deleted or changed.
4. Inspect the coverage HTML to confirm the statement and branch outcome were
   actually reached.
5. For SQL, serialization, transaction, migration, validation, concurrency,
   and security lines, introduce a small mutation and confirm a test fails.
6. Record the result as `PASS`, `GAP`, `N/A`, or `RISK ACCEPTED`; include the
   file, line, symbol, test node, and reason.

| Line category | Evidence required |
| --- | --- |
| Import or re-export | Import succeeds in a clean wheel install; exported name points to the intended object; `__all__` contains no missing or accidental names. |
| Constant/type alias | Consumers and boundary values are tested; public value is documented. |
| Descriptor/metaclass | Class creation, inheritance, get/set, invalid definitions, and generated metadata are asserted. |
| Conditional/match | Every feasible outcome is covered; infeasible outcomes have a written invariant. |
| Loop/comprehension | Empty, one-item, many-item, and early-exit behavior are covered. |
| Exception handler | The triggering failure is induced; exception type, message, rollback, and cleanup are asserted. |
| SQL construction | Identifiers are validated/quoted, values are bound, generated SQL is inspected, and the query is executed. |
| Database write | Commit and rollback are separately asserted; nested and async transaction behavior is included. |
| Conversion/serialization | Round-trip, null, wrong-type, boundary, corrupt-data, and untrusted-data behavior are asserted. |
| Async delegate | Result/exception parity with sync code, context propagation, and non-blocking execution are demonstrated. |
| Cleanup/finally | Force the protected operation to fail and prove resources are still released. |
| Documentation-only line | Check accuracy against code; dynamic coverage is not applicable. |

An evidence row should look like this:

```text
PASS | obele/orm/database.py:258 | Transaction._finish rollback branch
     | tests/test_database.py::<node id>
     | induced IntegrityError; row count unchanged; connection reusable
```

## Repository and artifact map

| Path | Review purpose |
| --- | --- |
| `obele/` | All shipped runtime code; the detailed ledger follows. |
| `tests/` | Executable behavioral evidence. Tests are not proof merely because they pass; inspect assertions and isolation. |
| `pyproject.toml` | Package metadata, Python floor, dependencies, scripts, tool policy, package discovery. |
| `uv.lock` | Reproducible development/docs dependency resolution. |
| `MANIFEST.in` | Source-distribution inclusion policy. Compare its contents with the built archive. |
| `.github/workflows/ci.yml` | Enforced OS/Python matrix, lint, type, test, build, and publish policy. |
| `docs/`, `README.md` | User-visible contracts. Examples must execute against the installed wheel. |
| `CHANGELOG.md` | Compatibility and release claims. Match every Unreleased item to a regression test. |
| `LICENSE` | Distribution licensing evidence. Confirm it is present in wheel and sdist. |

## Complete runtime module ledger

Line numbers refer to the reviewed snapshot. If code moves, regenerate
coverage and update this ledger in the same change.

### Public facades and identity

| Unit | Contract and review test |
| --- | --- |
| `obele/__init__.py` | Root public facade. Import every name in `__all__`, assert uniqueness, assert `getattr(obele, name)` succeeds, and compare the list with documented public APIs. It must not configure a database or perform I/O on import. |
| `obele/orm/__init__.py` | ORM facade. Apply the same export checks and confirm each object is identical to its defining-module object. |
| `obele/kv/__init__.py` | KV facade exposing only `KVStore` and `KV`. Confirm import has no table-creation side effect. |
| `obele/_identity.py:15 default_database_path` | Returns the default database filename. Test the exact value and `obele.__version__`/package metadata agreement. |
| `obele/orm/__main__.py:3-6` | `python -m obele.orm` delegates to `cli.main()` and propagates its exit code. Test it as a subprocess, including `--help`, success, and parse failure. |

### SQL safety and exceptions

| Unit | Contract and review test |
| --- | --- |
| `orm/sql.py:10 validate_identifier` | Accepts valid SQLite identifiers and rejects empty, punctuated, quoted, whitespace, keyword-shaped attack payloads before interpolation. Verify every caller uses the returned value. |
| `orm/sql.py:19 quote_sql_string` | Produces a SQLite string literal by doubling embedded apostrophes. Test empty, apostrophe, Unicode, newline, and injection-shaped input by executing the resulting literal. |
| `orm/exceptions.py` | Defines `ORMError`, `FieldValidationError`, `RecordNotFoundError`, `MultipleResultsError`, `DatabaseError`, `IntegrityError`, `MigrationError`, and `ConfigurationError`. Assert inheritance exactly matches the source and public APIs raise the documented subtype, not merely a base exception. |

### Database execution: `obele/orm/database.py`

| Lines / units | Responsibility and required evidence |
| --- | --- |
| 53 `_pragma_assignment`; 68 `_compile_regex`; 73 `_regexp`; 80 `_normalize_path` | Validate PRAGMA writes, cache compiled regexes, implement SQLite `REGEXP`, and turn plain in-memory paths into shared-cache URIs. Test invalid names/values, bad patterns, `None`, filesystem paths, URI paths, and cross-thread `:memory:` visibility. |
| 87 `athread`; 92 `awrite` | Move sync work to a worker thread; serialize async writes through the database gate. Prove context variables propagate and concurrent writes do not produce locking failures. |
| 99 `ExecResult` (`__iter__`, `__len__`, `first`) | Immutable materialized async result contract. Assert rows, row count, insert id, iteration, length, and empty first result. |
| 121 `_Binding.close_all`; 144 `_TxnState`; 151 `_NullGate` | Internal ownership and no-op gate. Force normal and exceptional cleanup; show every connection and memory anchor closes once. |
| 166 `DatabaseScope` (`__init__`, sync/async enter/exit, `_close_binding`) | Context-local temporary configuration. Test nesting, exception exit, async entry, isolation between tasks, and restoration of the outer binding. |
| 209 `Transaction` (`__init__`, `_begin_nested`, `_begin_root`, `_finish`, `_cleanup_root`, sync/async enter/exit) | Validate modes; pin one connection; map nesting to savepoints; commit/rollback correctly; always restore context and release locks. Test root/nested success, inner failure caught by outer, outer failure, invalid mode, sync and async. |
| 340 `_wrap_errors` | Translate `sqlite3.IntegrityError` to Obele `IntegrityError` and other SQLite errors to `DatabaseError` while preserving chaining. Induce both classes of failure. |
| 358 `Database.configure` / `aconfigure`; `using`; `transaction`; `current_config` | Establish and expose binding configuration without leaking previous connections. Test reconfiguration, custom pragmas, scoped paths, and async parity. |
| `_binding`; `_new_connection`; `_connection`; `_checkout_txn_conn`; `_release_txn_conn`; `_get_async_lock`; `_async_gate` | Own per-thread connections, initialize row factory/REGEXP/pragmas, honor transaction pinning, and choose the correct lock. Inspect connection IDs across threads and within a transaction. |
| `close`; `close_all`; `aclose_all`; `status`; `_log_query` | Deterministic resource closure and optional timing logs. Test repeated close, multiple threads, status before/after, disabled logging, and slow-query threshold. |
| `execute`; `executemany`; `execute_script`; `execute_read`; `fetchone`; `fetchall`; `fetch_value` | Core sync I/O. Verify binding, result types, commits, rollback under transactions, script rejection inside transactions, empty results, named/indexed value reads, and error translation. |
| `_execute_result`; `_executemany_result`; `aexecute`; `aexecutemany`; `aexecute_script`; `afetchone`; `afetchall`; `afetch_value` | Fully materialized async twins. Compare data and errors with sync methods and prove event-loop progress while work runs. |
| `pragma` / `apragma`; `optimize` / `aoptimize`; `vacuum` / `avacuum`; `integrity_check` / `aintegrity_check`; `tables` / `atables`; `backup` / `abackup` | Administrative APIs. Test getters/setters, unsafe values, transaction restrictions, table filtering, valid backup content, progress callback, invalid target, and sync/async parity. |

Primary evidence: `tests/test_database.py`, database/transaction sections of
`tests/test_orm.py`, async database use throughout `tests/test_async.py`, and
security regressions in `tests/test_hardening.py`.

### Fields: `obele/orm/fields.py`

| Lines / units | Responsibility and required evidence |
| --- | --- |
| 32 `_sql_literal` | Converts safe default values to DDL literals. Test null, bool, numbers, strings with apostrophes, and rejection of unsupported objects. |
| 45 `Field`: `__init__`, `__set_name__`, `__get__`, `__set__`, `_reject_null`, `to_python`, `to_db`, `validate`, `_run_extra_validation`, `column_ddl`, `__repr__` | Base descriptor lifecycle, default/null/choice/custom validation, dirty tracking, conversion, DDL generation, and diagnostics. Test class access, instance access, callable defaults, duplicate constraints, defaults, and validation exceptions. |
| 188 `_BoundedNumericMixin`: `_init_bounds`, `_check_bounds` | Validates bound definitions and inclusive min/max values. Test inverted bounds, exact endpoints, and out-of-range values. |
| 209 `IntegerField` and 257 `RealField` | Constructors, coercion, validation, bool rejection, finite/non-finite and bound behavior. Exercise native values, strings, wrong types, `nan`, and infinities where applicable. |
| 237 `TextField`; 290 `BlobField` | Text length and raw byte storage. Test empty/Unicode/maximum/over-maximum text, bytes-like inputs, and wrong types. |
| 297 `DecimalField`; 324 `UUIDField`; 351 `BooleanField` | Exact decimal, UUID, and boolean round-trips. Test native and string forms, null, malformed input, decimal precision, and strict boolean spellings/numbers. |
| 376 `DateTimeField`; 406 `DateField`; 434 `TimeField`; 460 `TimestampField` | ISO or Unix timestamp conversion and validation. Test native/string forms, timezone-aware data, malformed values, dates versus datetimes, null, and pre-epoch/fractional timestamps. |
| 501 `JSONField` | JSON encode/decode and serializability validation. Test all JSON scalar/container types, Unicode, null distinction, and unsupported/cyclic values. |
| 536 `ForeignKeyField`: constructor, `cache_attr_name`, descriptor get/set, `_instance_pk`, `related_model`, `column_ddl`, `validate`, `to_db` | Lazy relation resolution, cached instance semantics, FK DDL, `on_delete`, nullable values, and type/PK validation. Test object and raw-PK assignment, cache invalidation, missing/ambiguous string models, unsaved targets, and every allowed delete action. |
| 648 `EnumField`: constructor, `to_python`, `to_db`, `validate`, `__set__` | Enum member/value conversion while preserving descriptor behavior. Test aliases, invalid values, native members, storage types, choices interaction, and null. |
| 715 `SlugField`; 742 `EmailField` | Text specialization and format validation. Test boundary lengths, Unicode policy, malformed separators/domains, and valid representative values. |
| 762 `PickleField` | Pickle round-trip and byte validation. Test controlled objects, corrupt bytes, null, and document that unpickling an untrusted database is code execution. |
| 803 `IPAddressField` | IPv4/IPv6 native/string conversion and canonical storage. Test compressed IPv6, boundaries, invalid text, wrong types, and null. |

Primary evidence: `tests/test_features.py`, field sections of
`tests/test_v02_features.py`, and model/field regressions in
`tests/test_hardening.py`. The coverage ledger shows that this module needs the
largest focused expansion.

### Models and relations: `obele/orm/model.py`

| Lines / units | Responsibility and required evidence |
| --- | --- |
| 31 `_model_key`; 36 `_lookup_model` | Register and resolve qualified or unambiguous bare model references. Test same-named classes across modules, missing and ambiguous names. |
| 121 `ReverseRelationManager`: constructor, `__repr__`, `_prefetched`, `_queryset`, `__getattr__`, `all`/`aall`, `count`/`acount`, `create`/`acreate`, sync/async iteration | Bind a reverse FK relation and use prefetched data when available. Assert filter correctness, no extra query after prefetch, creation sets the FK, and unsaved parents fail clearly. |
| 215 `ReverseRelationDescriptor`: constructor and `__get__`; 233 `_register_reverse_relations` | Install reverse accessors once targets resolve. Test class/instance access, custom/default names, collisions, declaration order, and string references. |
| 262 `MetaModel.__new__`, `__getattr__`, `_build_plans`, nested `insert_sql` | Collect inherited fields, validate schema metadata, select a primary key, register models, proxy queryset methods, and cache SQL plans. Test abstract/base models, invalid duplicate PK/columns/index fields, custom table/column names, inheritance, and proxy errors. |
| 352 `Model.__init__`; `pk` getter/setter; `_take_snapshot`; `dirty_fields`; `is_dirty`; representation/equality/hash | Create validated in-memory state and track changes. Test defaults, unknown kwargs, saved/unsaved identity, hash behavior, annotations, custom PK, and mutation back to the snapshot value. |
| `_create_table_sql`; `_create_index_sqls`; `create_table`/`acreate_table`; `drop_table`/`adrop_table`; `_table_exists` | Generate and execute schema/index DDL. Inspect exact quoting, composite constraints, custom columns, idempotence, missing-table behavior, and async parity. |
| `_migration_default_value`; `migrate`/`amigrate` | Transactionally rebuild schema while preserving/renaming data. Test create-if-missing, added nullable/defaulted/required fields, rename, dropped columns, indexes, rollback on copy failure, FK involvement, and temporary-table cleanup. |
| `_validate_all`; `save`/`asave`; `_insert`; `_update`; `delete`/`adelete`; `refresh`/`arefresh` | Instance persistence lifecycle and signals. Test insert/update/no-op update, custom PKs, stale/deleted rows, validation failure, rollback, snapshots, and sync/async signal ordering. |
| `to_dict`; `to_db_dict`; `_from_row` | Convert instances at Python/storage boundaries and hydrate annotations. Test every field type, partial selection, deferred fields, annotation collisions, and round-trip equivalence. |
| `create`/`acreate`; `get_or_create`/`aget_or_create`; `update_or_create`/`aupdate_or_create`; `get_or_none`/`aget_or_none`; `get_by_pk`/`aget_by_pk` | Convenience CRUD contracts. Test found/not-found/multiple rows, defaults precedence, races/uniqueness, custom PK, validation, and parity. |
| `_build_upsert`; `upsert`/`aupsert` | Validate conflict targets and generate parameterized SQLite upserts. Test insert/update paths, composite unique targets, update-field selection, invalid fields, and returned hydration. |
| `_bulk_rows`; `bulk_create`/`abulk_create`; `bulk_update`/`abulk_update` | Group insert shapes, chunk below SQLite limits, preserve input order, validate instances/fields, and maintain snapshots. Test empty input, generators if accepted, mixed defaults, rollback, large batches, dirty unrelated fields, custom PKs, and async parity. |
| `raw`/`araw`; `_queryset` | Explicit SQL hydration and the default queryset factory. Test bound parameters, annotations, malformed/missing columns, and document raw-SQL trust boundaries. |
| 987 `_toposort_models`; `registered_models`; `create_all`/`acreate_all`; `drop_all`/`adrop_all` | Dependency-order schema helpers. Test chains, diamonds, cycles, subsets, deterministic registry output, reverse drop order, and async parity. |

Primary evidence: `tests/test_orm.py`, `tests/test_model_registry.py`,
`tests/test_query_expressions.py`, `tests/test_v02_features.py`,
`tests/test_async.py`, and `tests/test_hardening.py`.

### Query construction and evaluation: `obele/orm/query.py`

| Lines / units | Responsibility and required evidence |
| --- | --- |
| 64 `_escape_like`; 71 `Q` (`__init__`, `_combine`, `__and__`, `__or__`, `__invert__`) | Escape LIKE metacharacters and build immutable boolean trees. Test empty/nested/negated groups, invalid operand/connector, `%`, `_`, and escape characters. |
| 111 `Expression`; 165 `CombinedExpression`; 185 `Value`; 199 `F`; 214 `RawSQL`; 229 `Func` | Compile parameterized values, field references, validated arithmetic/functions, and explicitly trusted raw fragments. Exercise every forward/reverse arithmetic operator, nested expressions, invalid operators/names/fields, and parameter ordering. |
| 251 `Count`; 259 `Sum`; 267 `Avg`; 275 `Min`; 283 `Max`; 291 `Subquery` | Aggregate and scalar subquery expressions. Test `Count(*)`, field args, aliases, empty aggregates, grouped results, invalid projection cardinality, and parameter propagation. |
| 312 `_JoinSpec`; 324 `QuerySet.__init__`, iteration, async iteration, length, truth, indexing/slicing, representation, `_clone`, `_assert_composable` | Hold immutable query state and lazy evaluation. Test clone independence, cache behavior, negative/stepped/combined slices, bounds, set-operation guards, sync/async iteration, and query-free repr expectations. |
| `filter`; `exclude`; `order_by`; `limit`; `offset`; `distinct` | Compose predicates and row-shaping modifiers. Test chaining, immutability, invalid fields/directions/counts, Q plus kwargs, no-op inputs, and stable ordering. |
| `values`; `values_list`; `only`; `defer` | Projection contracts and field conversion. Test zero/one/many fields, flat restrictions, custom columns, all converter types, annotations, invalid/deferred PK fields, and result shapes. |
| `join`; `select_related`; `prefetch_related`; `_do_prefetch`; `_ensure_join`; `_resolve_field_reference` | Resolve relation paths, generate validated joins, hydrate/cache relations, and avoid N+1 queries. Test multiple paths, repeated joins, nullable FKs, reverse relations, invalid relations/types, and query counts. |
| `annotate`; `group_by`; `having` | Aggregate projection and grouping. Test aliases, invalid alias injection, expressions, aggregate/nonaggregate combinations, HAVING parameters, and converted results. |
| `union`; `intersection`; `difference`; `_set_operation` | Compatible compound queries with outer order/limit support. Test model/projection mismatch, composability restrictions, duplicates versus `UNION ALL`, and each operation's result. |
| `_get_select_columns`; `_build_select`; `_limit_offset_sql`; `as_sql`; `explain` | Produce deterministic SQL and ordered parameters. Compare generated SQL/params, execute it, validate identifiers, and examine plans for representative indexed queries. |
| `_row_to_instance`; `_row_to_values` and nested `value_of`; `_converter` | Convert SQLite rows to instances/dicts/tuples/scalars with annotations and field converters. Test missing/deferred columns and each projection mode. |
| `all`/`aall`; `first`/`afirst`; `last`/`alast`; `_reversed`; `get`/`aget`; `latest`/`alatest`; `earliest`/`aearliest`; `in_bulk`/`ain_bulk`; `iterator`/`aiterator`; `count`/`acount`; `exists`/`aexists`; `aggregate`/`aaggregate` | Terminal reads. Test empty/one/many rows, limits already present, custom ordering/PKs, duplicate get, chunk sizes, partial consumer exit, aggregate validation, and exact sync/async parity. |
| `paginate`/`apaginate`; `cursor_paginate`/`acursor_paginate` | Delegate to pagination while preserving query state. Use the pagination checklist below. |
| `update`/`aupdate`; `delete`/`adelete`; `_assert_bulk_mutation_supported` | Parameterized bulk mutation with validation and rejection of unsupported limits/grouping/set operations. Test expressions, raw physical columns, identifier attacks, rollback, row counts, and signal expectations. |
| `_split_lookup`; `_compile_q`; `_compile_condition`; `_compile_like`; `_coerce_expression` | Resolve lookup syntax and compile predicates. Exercise exact, comparisons, contains variants, starts/ends variants, `in`, `not_in`, subqueries, `is_null`, `between`, regex, relations, iterators, empty collections, invalid lookup, and null semantics. |
| 1187 `_compile_in`; 1202 `_compile_not_in`; 1217 `_compile_is_null`; 1222 `_compile_between` | Specialized lookup compilers. Assert SQL and parameter order for lists, generators, subqueries, empty input, malformed pairs, and true/false null checks. |

Primary evidence: `tests/test_query_expressions.py`, query sections of
`tests/test_orm.py` and `tests/test_v02_features.py`, async query sections of
`tests/test_async.py`, and `tests/test_hardening.py`.

### Pagination: `obele/orm/pagination.py`

| Lines / units | Responsibility and required evidence |
| --- | --- |
| 22 `Page` (`__iter__`, `__len__`, `__repr__`) | Carries one numbered page plus total/page metadata. Assert empty, first, middle, last, single-page, exact-multiple, and representation behavior. |
| 47 `CursorPage` (`__iter__`, `__len__`, `__repr__`) | Carries a cursor window and next/previous tokens. Assert empty and boundary windows, tokens, iteration, length, and representation. |
| 70 `paginate_queryset` | Validates positive integers, counts the unpaginated query, applies offset/limit, and computes page flags/counts. Test bools, zero/negative inputs, out-of-range pages, and an already-modified queryset. |
| 84 `cursor_paginate_queryset` and nested `cursor_value` | Implements keyset windows for model, dict, tuple, and scalar projections while respecting ascending/descending order. Test `after`, `before`, both rejected together, duplicate cursor values, explicit/conflicting order, nullable cursor data, and sync/async delegates. |

Primary evidence: pagination sections of
`tests/test_signals_search_pagination.py`, `tests/test_features.py`,
`tests/test_async.py`, and cursor regressions in `tests/test_hardening.py`.

### Signals: `obele/orm/signals.py`

| Lines / units | Responsibility and required evidence |
| --- | --- |
| 32 `_resolve_receiver`; 37 `_same_receiver` | Resolve weak references and compare free or bound callables correctly. Test live/dead free functions and bound methods. |
| 46 `Signal.__init__`; `connect`; `disconnect`; `send`; `has_receivers`; `__repr__` | Register ordered receivers, optionally filtered by sender and weakly held; dispatch results and prune dead entries. Test duplicates, sender matching, exceptions, return values, weak collection, bound-method disconnect, mutation during send, and no-receiver state. |
| 146 `receiver` and nested `decorator` | Attach one function to one or many signals and return the original callable. Test sender filtering, multiple signals, invalid inputs, and decorator identity. |
| Module singletons `pre_save`, `post_save`, `pre_delete`, `post_delete`, `pre_create`, `post_create` | Stable process-wide signal objects. Assert lifecycle order, arguments, created flag, cancellation semantics if any, and isolation between model senders. |

The functions shown at lines 9, 14, 150, and 154 are docstring examples,
not runtime declarations. Review their accuracy, but do not count them as
executable definitions.

Primary evidence: `tests/test_signals_search_pagination.py`,
`tests/test_features.py`, and signal regressions in `tests/test_hardening.py`.

### Full-text search: `obele/orm/search.py`

| Lines / units | Responsibility and required evidence |
| --- | --- |
| 32 `SearchIndex.__init__` | Validate model, text fields, FTS table name, tokenizer, and content mode. Test missing/non-text fields, invalid identifiers, quoted tokenizer options, and custom table names. |
| `_create_sqls`; `create`/`acreate`; `drop`/`adrop` | Generate and atomically manage FTS5 virtual table and synchronization triggers. Inspect SQL, test repeated creation/drop, forced mid-schema failure rollback, and async parity. |
| `rebuild`/`arebuild`; `optimize`/`aoptimize` | Invoke FTS maintenance commands. Test indexed content after out-of-band changes and valid operation on empty/large indexes. |
| `search`/`asearch`; `search_count`/`asearch_count` | Parameterize MATCH queries, hydrate model rows, calculate rank, validate limit/offset, and count consistently. Test phrases/operators, empty query, Unicode, no matches, pagination, deleted/updated content, malformed FTS syntax, and async parity. |
| `__repr__` | Exposes useful model/field/table diagnostics without database I/O. |

Primary evidence: FTS sections of `tests/test_signals_search_pagination.py`,
`tests/test_features.py`, `tests/test_async.py`, and
`tests/test_hardening.py`.

### Model mixins: `obele/orm/mixins.py`

| Lines / units | Responsibility and required evidence |
| --- | --- |
| 35 `_utcnow`; 40 `TimestampMixin.save` | Produce UTC-aware timestamps and update creation/modification fields without overriding explicit creation data incorrectly. Test first save, subsequent save, timezone, rollback, and multiple inheritance. |
| 55 `SoftDeleteMixin.delete`; `restore`/`arestore`; `hard_delete`/`ahard_delete`; `_queryset`; `with_deleted`; `only_deleted` | Replace deletion with timestamping, provide restoration/permanent deletion, and filter default/all/deleted querysets. Test repeated delete/restore, hard delete, class proxy behavior, reverse relations, async parity, and composition with timestamp mixin. |

Primary evidence: mixin sections of `tests/test_features.py` and
`tests/test_async.py`.

### Key-value encoding and store: `obele/kv/store.py`

| Lines / units | Responsibility and required evidence |
| --- | --- |
| 53 `_ensure_hashable`; 59 `_json_safe_encode`; 71 `_prefix_upper`; 87 `_EncodedKey`; 100 `_EncodedValue`; 108 `_upsert_sql` | Validate keys, make canonical JSON bytes, compute prefix bounds, carry encoded values, and produce validated upsert SQL. Test unhashable keys, Unicode/canonical JSON, empty/all-high-codepoint prefixes, and unsafe table names. |
| 131 `KVStore.__init__`; `table_name`, `key_type`, `namespace` properties; `__repr__` | Validate configuration and expose identity. Test invalid table/namespace/key type/serializer, lazy table creation, and representation. |
| `_ensure_table`; `_load_existing_key_type`; `create_table`/`acreate_table`; `drop_table`/`adrop_table` | Create/inspect metadata-backed schema and enforce compatible key typing. Test existing legacy/malformed tables, conflicting type declarations, namespace isolation, idempotence, drops, and parity. |
| `_encode_key`; `_encode_sortable_key`; `_encode_flexible_key`; `_build_sortable_key`; `_decode_key` | Round-trip supported typed and flexible keys while preserving sortable order where promised. Test `str`, `bytes`, `int` including negatives/bounds, `float`, `bool`, tuples/flexible data, wrong types, corrupt rows, and ordering. |
| `_encode_value`; `_decode_value`; `_decode_pair`; `_format_pairs` | Enforce `auto`/`json`/`pickle` formats and requested collection shape. Test each JSON type, pickle fallback, corrupt/unknown formats, JSON-only rejection of existing pickle rows, and untrusted-pickle warning. |
| `_now`; `_expires_at`; `_validate_limit`; `_delete_by_lookup`; `_live_row`; `_select_rows` | Centralize expiry/limit rules and live-row retrieval. Freeze time; test no expiry, zero/negative/non-finite TTL, exact expiry boundary, invalid/bool limits, lazy deletion, and ordering. |
| `__getitem__`; `__setitem__`; `__delitem__`; `__contains__`; `__len__`; `__bool__`; `__iter__`; `__aiter__` | MutableMapping semantics over live namespace rows. Compare with `dict` for present/missing/`None` values, expired entries, mutation during iteration, and async snapshots. |
| `get`; `set`; `delete`; `pop`; `popitem`; `setdefault`; `update`; `clear`; `keys`; `values`; `items` | Complete dict-like API. Test all documented arguments, default/no-default pop, invalid extra arguments, empty popitem, mapping and iterable update, keyword merge, overwrite behavior, and namespace containment. |
| `ttl`; `expire`; `persist`; `purge_expired` | Expiration management. Use a controlled clock and assert missing/live/expired return values, persistence, count, and no cross-namespace deletion. |
| `increment`; `compare_and_swap` | Atomic numeric and compare/exchange operations. Test missing values, int/float deltas, nonnumeric values, concurrent callers, stored `None`, success/failure, and optional TTL. |
| `set_many`; `delete_many`; `get_many` | Atomic/chunked batch operations below SQLite parameter limits. Test empty/generator/duplicate/large inputs, return modes, missing keys, order, rollback on one invalid item, and namespace safety. |
| `range`; `keys_slice`; `values_slice` | Ordered key windows and slice facades. Test open/closed bounds, reverse, limit, step rules, each key type, empty windows, and unsortable flexible keys. |
| `_prefix_where`; `prefix`; `prefix_keys`; `prefix_count`; `prefix_delete` | Efficient string-prefix operations. Test empty prefix, Unicode, percent/underscore characters, no matches, limits/return modes, non-string key stores, and namespace isolation. |
| `scan` | Shell-style scan over keys. Test `*`, `?`, character sets, escapes, limits, return modes, typed-key restrictions, and expired rows. |
| `memoize` and nested `decorator`, `cache_key`, `async_wrapper`, `wrapper` | Deterministically cache sync/async function results by arguments. Test kwargs order, equal/distinct calls, `None`, exceptions not cached, TTL expiry, custom prefix, concurrency expectations, and wrapped metadata. |
| `stats` | Report live/expired counts, storage bytes, namespaces/formats as documented. Verify against direct SQL before/after expiry and purge. |
| `aget`; `aset`; `adelete`; `apop`; `apopitem`; `asetdefault`; `aupdate`; `aclear`; `akeys`; `avalues`; `aitems`; `alen`; `acontains`; `attl`; `aexpire`; `apersist`; `apurge_expired`; `aincrement`; `acompare_and_swap`; `aset_many`; `adelete_many`; `aget_many`; `arange`; `akeys_slice`; `avalues_slice`; `aprefix`; `aprefix_keys`; `aprefix_count`; `aprefix_delete`; `ascan`; `astats` | Async twins must delegate complete work off the event loop, preserve return/error semantics, and avoid sync calls after returning to the loop. Parameterize parity tests over every pair and run concurrent writers/readers. |

Primary evidence: `tests/test_kv_comprehensive.py`, `tests/test_kv.py`, KV
sections of `tests/test_async.py` and `tests/test_v02_features.py`, and
`tests/test_hardening.py`.

### Global KV singleton: `obele/kv/globals.py`

| Unit | Contract and review test |
| --- | --- |
| `KV.__new__` | Returns one instance per effective configuration under concurrent construction. Test identical and different arguments from many threads. |
| `KV.__init__` | Initializes an instance exactly once without exposing partial state. Force slow/failing construction and retry. |
| `KV.reset` | Clears singleton state for tests/reconfiguration without leaving live references in a corrupt state. Test repeated reset and recreation. |
| `KV.__repr__` | Identifies the singleton and inherited store configuration without mutation. |

Primary evidence: singleton sections of `tests/test_kv_comprehensive.py` and
hardening coverage in `tests/test_hardening.py`.

### Migration CLI: `obele/orm/cli.py`

| Lines / units | Responsibility and required evidence |
| --- | --- |
| 16 `_coerce_scalar`; 35 `_parse_key_value`; 51 `_parse_rename_spec` | Parse boolean/null/int/float/string PRAGMA values and strict `KEY=VALUE` / `MODEL.FIELD=OLD_COLUMN` syntax. Test whitespace, empty segments, signs/exponents, repeated equals, and invalid identifiers. |
| 66 `_qualified_model_name`; 71 `_import_modules`; 86 `_models_from_module`; 95 `_resolve_model_spec` | Discover only intended model classes and resolve colon/dotted paths with actionable errors. Test missing modules/attributes, non-model objects, imported versus declared models, and same-named models. |
| 116 `_dedupe_models`; 129 `_discover_models`; 146 `_resolve_model_reference`; 160 `_group_renames` | Merge selectors deterministically, resolve qualified/unique names, and group rename maps. Test order, duplicates, ambiguity, unknown models/fields, and conflicting repeats. |
| 176 `_build_parser` and nested `add_model_args`; 213 `_ensure_selection`; 223 `_parse_pragmas` | Define the complete command grammar and validate required selectors. Snapshot `--help`; test every option alone/in combination and parse-error exit 2. |
| 232 `_run_list_models` | Print dependency-ordered qualified names and table names with no database mutation. Capture exact stdout. |
| 240 `_run_migrate` | Configure, topologically migrate, print unless quiet, apply pragmas/renames, honor missing-table policy, and close even on failure. Inspect resulting schema/data and force an exception to prove cleanup. |
| 262 `main` | Dispatch known commands, translate value errors through argparse, return 0 on success and 1 only for defensive fallthrough. Test direct invocation and both installed entry points as subprocesses. |

This module currently has 0% dynamic coverage and is the first blocking item
for any whole-library proof claim. The user documentation in `docs/cli.md` is
not a substitute for executable tests.

## Test-suite evidence ledger

Read each test, not only its filename. A test is useful evidence only if its
assertions would detect the relevant defect.

| Test file | Primary evidence supplied |
| --- | --- |
| `tests/conftest.py` | Automatic database/model-state isolation. Verify it cannot conceal connection leaks or order dependence. |
| `tests/test_database.py` | Sync/async database configuration, connections, direct SQL, transactions, pragmas, maintenance, backup, and errors. |
| `tests/test_orm.py` | Core model CRUD, dirty tracking, queries, aggregation, foreign keys, bulk operations, and transactions. |
| `tests/test_query_expressions.py` | Lookup compiler, Q trees, expressions, grouping, joins/relations, queryset methods, set operations, and chaining. |
| `tests/test_model_registry.py` | Qualified registry keys, ambiguity, lookup, and string foreign keys. |
| `tests/test_features.py` | Advanced fields, constraints, signals, mixins, pagination, FTS, and database features. |
| `tests/test_signals_search_pagination.py` | Detailed signal lifecycle, receiver behavior, FTS lifecycle/search, numbered pagination, and cursor pagination. |
| `tests/test_v02_features.py` | PK proxy, queryset proxy, slicing, arithmetic, count-star, terminal helpers, prefetch, regex, guards, field enhancements, schema helpers, bulk order, async parity, and KV additions. |
| `tests/test_async.py` | Async model/query/pagination/iterator/mixin/relation/search/KV parity and concurrency-facing behavior. |
| `tests/test_kv.py` | Concise public KV smoke coverage. |
| `tests/test_kv_comprehensive.py` | CRUD, mapping contract, batches, ordered ranges, TTL, prefix/scan, atomics, stats, namespaces, key types, serializers, edge cases, singleton, schema, and async behavior. |
| `tests/test_hardening.py` | Security and correctness regressions for queries, cursors, models, fields, signals, database, KV, and FTS. |

### Tests still required for line-level sign-off

At minimum, add dedicated suites for:

- CLI unit and subprocess behavior, including both entry points and failure
  cleanup;
- every missing conversion/validation branch in `fields.py`;
- migration failures, cleanup, model identity/hash, bulk rollback, schema
  cycles, and async schema helpers in `model.py`;
- database logging/cleanup/error branches and administrative async twins;
- QuerySet protocol, reverse arithmetic, iterator cleanup, invalid projections,
  relation errors, and all lookup compiler boundary branches;
- KV corrupt-row decoding, flexible/sortable key edges, generator updates,
  prefixes/ranges, and all thin async delegates;
- pagination invalid arguments and projection/cursor ambiguity;
- signal receiver exception/dead-reference paths.

## Current uncovered-line ledger

This is the output summary from branch coverage at the baseline above. A
range means executable statements were not run; `A->B` means a branch outcome
was not observed. Regenerate it after every test change.

| Module | Coverage | Missing lines/branches |
| --- | ---: | --- |
| `_identity.py` | 89% | 17 |
| `kv/globals.py` | 89% | 67, 104 |
| `kv/store.py` | 91% | 78->76, 81, 247, 250, 252, 262, 271, 287, 299-303, 326, 328, 331, 354, 356, 367-373, 386, 434-436, 464-465, 564->exit, 742-744, 748, 755, 778, 820, 824->827, 839, 958, 1026, 1030, 1038, 1042, 1046 |
| `orm/__main__.py` | 0% | 3-6 |
| `orm/cli.py` | 0% | 3-284 |
| `orm/database.py` | 86% | 57, 60, 64, 76, 108, 176, 187->190, 198->201, 252-254, 264, 295-298, 322-325, 355, 390-393, 421, 436-437, 449-452, 467-468, 479, 521-524, 545-553, 567, 587, 589, 611-612, 723, 728, 734, 777 |
| `orm/fields.py` | 70% | 35, 37, 41, 132, 138-141, 153, 161, 175, 179, 185, 231, 254, 273, 276, 281, 283, 286, 305-310, 314, 318-321, 332-337, 341, 345-348, 364, 366, 393-395, 403, 414-423, 427-431, 447-449, 457, 471-480, 484-490, 494-498, 516-517, 526-527, 581, 590-593, 599-600, 606, 633, 635-636, 642, 644, 676-687, 692, 698, 701, 706-708, 783-784, 793-794, 820-821 |
| `orm/mixins.py` | 93% | 68, 110-112 |
| `orm/model.py` | 78% | 144, 162, 201-202, 206-212, 229, 251, 313, 411, 431, 442, 446-450, 454, 462->460, 477-479, 519-527, 540-543, 549, 555-585, 590, 635, 636->638, 644, 671, 675->674, 688-696, 700, 761, 766-769, 774, 783, 785, 790, 804-808, 810, 814, 825, 830, 854, 859, 875->881, 878-880, 886, 897, 903-906, 932, 935, 940, 944->941, 954, 959->952, 969, 974, 979, 998->995, 1010->1007, 1015, 1033, 1045 |
| `orm/pagination.py` | 81% | 43, 67, 73, 75, 92, 98, 102, 114-118 |
| `orm/query.py` | 89% | 122, 134, 138, 142, 150, 154, 158, 162, 272, 280, 288, 358, 363-368, 376, 382, 385, 456, 464->466, 468, 489, 497, 520, 561, 564, 611->613, 615, 658-659, 735->733, 738, 742, 751, 759, 800, 842, 847, 879, 912, 944, 948, 952, 966, 970, 983->985, 988, 992->996, 1007, 1010->1014, 1021, 1073, 1075-1076, 1097, 1101->1103, 1108, 1120, 1129, 1137-1139, 1147, 1165, 1190, 1205, 1207-1208, 1225, 1227->1229 |
| `orm/search.py` | 97% | 152, 189 |
| `orm/signals.py` | 96% | 93, 115 |

The facade modules, exception module, and SQL helper module measured 100%.
That only establishes execution; retain the semantic checks described above.

## Manual end-to-end review scenarios

Automated unit tests should be supplemented by these black-box runs against
the installed wheel:

1. **Clean install:** build a wheel, create a fresh virtual environment
   outside the repository, install only that wheel, import every public name,
   print `obele.__version__`, and run a minimal ORM plus KV workflow.
2. **Database lifecycle:** create a file database, run nested commit/rollback,
   close all connections, reopen it, run `integrity_check`, back it up, and
   compare schema and rows in source and backup.
3. **Async isolation:** run concurrent readers/writers and two `Database.using`
   scopes; include an event-loop heartbeat to detect blocking.
4. **Schema migration:** migrate a populated old model to renamed/added/dropped
   fields, inspect `sqlite_master` and `PRAGMA table_info`, and deliberately
   fail a migration to prove original data remains intact.
5. **Query safety:** feed injection-shaped identifiers to every API that can
   influence SQL structure and injection-shaped values to predicates. The
   former must be rejected and the latter must be harmless bound data.
6. **Field round-trip:** store boundary values for every field, close/reopen
   the database, rehydrate them through model, `values`, and `values_list`, and
   compare types and values.
7. **Relations and prefetch:** use custom PK/column names and nullable FKs;
   count SQL statements to prove `select_related`/`prefetch_related` behavior.
8. **FTS:** create, search, update, delete, rebuild, optimize, and drop an index
   containing Unicode and punctuation-heavy text.
9. **KV:** cover each key type and serializer, namespaces, TTL with controlled
   time, more than 999 batch keys, atomic operations under concurrency,
   prefixes/ranges/scans, and reopen persistence.
10. **CLI:** run installed `obele-orm` and `python -m obele.orm` for help,
    listing, migration, rename, pragmas, quiet mode, malformed selectors, and
    forced migration failure.

For each scenario retain command, stdout/stderr, exit status, database schema,
and relevant test data. Delete secrets and personal data before attaching it.

## Mutation and fault-injection review

For critical lines, temporarily make one plausible defect at a time and run
the narrowest relevant tests, followed by the full suite. Examples:

- change `AND` to `OR` in predicate compilation;
- remove a bound parameter or identifier validation call;
- swap commit and rollback conditions;
- omit a savepoint release;
- bypass a field's `to_python()` conversion;
- change `<` to `<=` at cursor or TTL boundaries;
- remove the signal dead-reference cleanup;
- remove a KV batch chunk or transaction;
- skip connection closure in a `finally` block.

The review passes only if a meaningful assertion fails for each mutation. Do
not retain mutation changes. Automated mutation tools may help, but inspect
surviving mutants manually; generated/defensive code can require targeted
fault injection.

## Performance and concurrency evidence

Correctness comes first, but the library also claims lightweight sync/async
behavior. Benchmark outside coverage instrumentation and record data size,
repetitions, warm-up, OS, disk type, Python, and SQLite versions. At minimum
measure single create/get/update, 1,000-row bulk create, representative joined
queries, KV get/set/batch, and concurrent async readers/writers. Check for
unbounded query counts, unbounded memory during iterators, event-loop stalls,
database-lock errors, and connection growth after tasks complete.

Never turn a noisy microbenchmark into a release gate without repeated
measurements and an agreed tolerance. A performance result does not replace a
correctness assertion.

## Final approval checklist

The reviewer may sign a whole-library verification only when every box is
true for the exact reviewed tree:

- [ ] Commit, diff, environment, SQLite options, and lockfile are recorded.
- [ ] Ruff lint and format, Pyright, and all tests pass.
- [ ] Tests pass on the full CI operating-system and Python matrix.
- [ ] Statement **and branch** coverage are 100% for feasible runtime code.
- [ ] Every exclusion has a narrow, reviewed, written justification.
- [ ] Every source symbol in this ledger has positive, negative, boundary,
      and failure-path evidence appropriate to its contract.
- [ ] Critical SQL, transaction, conversion, migration, async, and cleanup
      lines have mutation/fault-injection evidence.
- [ ] Sync/async pairs return equivalent values and equivalent exceptions.
- [ ] Generated SQL uses validated identifiers and bound data values unless an
      API is explicitly documented as trusted raw SQL.
- [ ] Wheel and sdist metadata pass; both contain the intended files only.
- [ ] A fresh wheel install passes public-export and end-to-end smoke tests.
- [ ] Documentation builds strictly and every runnable example was executed.
- [ ] Security warnings for raw SQL and pickle deserialization are visible.
- [ ] Coverage, test, build, and manual-review artifacts are attached.
- [ ] All gaps are fixed or explicitly accepted by a named reviewer with a
      reason and expiration/revisit condition.

Suggested sign-off record:

```text
Reviewed tree: <commit plus diff identifier>
Reviewer: <name>
Date/UTC: <timestamp>
Platforms: <CI run URL or exact environments>
Tests: <count and artifact>
Branch coverage: <percentage and artifact>
Mutation/fault review: <artifact>
Wheel/sdist: <hashes>
Open risks: <none or enumerated items>
Decision: APPROVE / REJECT / APPROVE WITH RECORDED RISK
```

Until the coverage and CLI gaps recorded in this document are closed, the
accurate decision is: **the tested behavior passes, but every-line assurance
is not yet established**.
