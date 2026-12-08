# Architecture and execution model

This page explains how obele works inside: which connection a statement runs
on, what is locked while it runs, when work is committed, and how rows become
Python objects. Read it when you need to reason about concurrency, performance
or failure behavior. For task-oriented documentation see the
[user guide](user_guide.md); for signatures see the API reference
([ORM](api/orm.md), [queries](api/queries.md), [fields](api/fields.md),
[key-value store](api/kv.md), [signals and errors](api/signals_errors.md)).

Names that start with an underscore are private. They are mentioned here only
so that you can find the relevant code; do not call them.

## Overview

obele has four layers. Each one uses only the layers above it in this table.

| Layer | Public names | Role |
|---|---|---|
| Database | `Database`, `Transaction`, `DatabaseScope`, `ExecResult` | Bindings, connections, locking, transactions, raw SQL |
| Mapping | `Model`, `Field` and its subclasses | Turns classes into tables and rows into instances |
| Query | `QuerySet`, `Q`, `F`, `Value`, `Func`, aggregates, `Subquery`, `RawSQL` | Holds a query as Python state and compiles it to SQL |
| Services | `SearchIndex`, signals, `Page`, `CursorPage`, mixins, `KVStore`, `KV`, the CLI | Built on the three layers above |

Two design decisions explain most of the behavior described below:

- **Every statement goes through `Database`.** Models, querysets, search
  indexes and key-value stores have no connection of their own. A scoped
  database or an open transaction therefore applies to all of them at once.
- **There is one implementation, and it is synchronous.** Every async method
  (prefixed with `a`) runs the sync method on a worker thread. SQL generation,
  validation, signals and error handling are identical in both worlds.

## Package layout

| Module | Responsibility |
|---|---|
| `obele` | Public facade. Re-exports everything in `obele.orm.__all__`, plus `KVStore`, `KV` and `__version__`. |
| `obele._identity` | Constants shared by the package: version, default database path (`obele.db`), the `OBELE_DATABASE` variable name, the CLI program name, the savepoint prefix. |
| `obele.orm.database` | `Database`, `Transaction`, `DatabaseScope`, `ExecResult`: bindings, per-thread connections, the write lock, transactions, error translation, query logging. |
| `obele.orm.fields` | `Field` and the concrete field types: conversion, validation, column DDL. |
| `obele.orm.model` | `Model` and its metaclass, the model registry, reverse relations, persistence, bulk operations, `migrate()`, `create_all()`, `drop_all()`, `registered_models()`. |
| `obele.orm.query` | `QuerySet`, `Q`, the expression classes, lookup compilation, joins, row conversion. |
| `obele.orm.pagination` | `Page`, `CursorPage` and the two pagination algorithms. |
| `obele.orm.signals` | `Signal`, the six model signals, `receiver`. |
| `obele.orm.search` | `SearchIndex` (FTS5). |
| `obele.orm.mixins` | `TimestampMixin`, `SoftDeleteMixin`. |
| `obele.orm.sql` | Identifier validation and string-literal quoting for generated SQL. |
| `obele.orm.exceptions` | The exception hierarchy. |
| `obele.orm.cli`, `obele.orm.__main__` | The `obele-orm` command and `python -m obele.orm`. |
| `obele.kv.store` | `KVStore`. |
| `obele.kv.globals` | `KV`, the process-wide singleton store. |

Import from `obele`; the submodule paths are not part of the public API.

## Database bindings

`Database` is never instantiated. All of its methods are class methods and its
state lives on the class, so there is one `Database` per process.

A *binding* is one database target: a path, extra PRAGMAs, the connections
opened for it, and a small pool of transaction connections. There are two
kinds.

**The global binding** is set by `Database.configure(db_path=None,
pragmas=None, *, log_queries=False, slow_query_threshold=0.0)`. If you never
call `configure()`, the binding is created on first use with the default path.
The default path is the value of the `OBELE_DATABASE` environment variable when
it is set and non-empty, otherwise `obele.db` in the current working directory.
The same default applies when `db_path` is `None`.

`configure()` closes every connection of the previous global binding, in every
thread. Call it once at startup, not while other threads are working.

`log_queries` and `slow_query_threshold` are process-wide settings, not part
of a binding, so `using()` does not change them. The time they report covers
the call that executes a statement, not the later fetching of rows from its
cursor.

**A scoped binding** is created by `Database.using(db_path=None,
pragmas=None)`, which returns a `DatabaseScope`. It works with both `with` and
`async with`. Entering the scope stores its binding in a context variable and
returns the `Database` class; leaving it restores the previous binding and
closes every connection the scope opened. Because the binding lives in a
context variable, it applies to the current thread or asyncio task, and to the
tasks and worker-thread calls started from it. Other threads and tasks keep
using their own binding. Scopes nest. Entering a scope object that is already
active raises `RuntimeError`.

Both calls raise `ConfigurationError` (a subclass of `ORMError` and of
`ValueError`) when a PRAGMA name or value is not acceptable; see
[Connections](#connections).

### How the active connection is chosen

Every statement resolves its connection in this order:

1. If the current context is inside a `Database.transaction()` block, use that
   transaction's connection.
2. Otherwise pick the binding: the scoped binding if a `using()` scope is
   active, else the global binding.
3. Use the calling thread's connection for that binding, opening it on first
   use.

A consequence of step 1: a `using()` scope cannot redirect the statements of a
transaction that is already open, because the transaction's connection takes
precedence. Entering `Database.using()` inside an open transaction therefore
raises `DatabaseError`. Enter the scope first and open the transaction inside
it.

### In-memory databases

In SQLite, every connection to `:memory:` gets its own private database. obele
opens several connections per binding (one per thread, plus one per concurrent
transaction), so it rewrites in-memory paths:

- `:memory:` and `file::memory:` become
  `file:obele_mem_<n>?mode=memory&cache=shared`, where `<n>` is unique per
  binding. Two bindings never share data.
- Any other in-memory `file:` URI (one containing `mode=memory`) gets
  `cache=shared` added if it is missing.

The first connection of an in-memory binding also opens an *anchor* connection
that stays open until the binding is closed. Without it, SQLite would discard
the database whenever the last ordinary connection closed. The data is gone
when the binding is closed: by `configure()`, by `Database.close_all()`, or by
leaving the scope.

Shared-cache databases lock differently from files. See
[Concurrency guarantees and their limits](#concurrency-guarantees-and-their-limits).

## Connections

obele keeps **one connection per thread per binding**, opened the first time
that thread runs a statement, plus dedicated connections for transactions.
Each connection is opened with `isolation_level=None`, which is SQLite's
autocommit mode: obele issues `BEGIN`, `COMMIT` and `ROLLBACK` itself and the
`sqlite3` module never opens a transaction implicitly. Rows are returned as
`sqlite3.Row`.

These PRAGMAs are applied to every new connection:

| PRAGMA | Value | Applies to | Why |
|---|---|---|---|
| `journal_mode` | `WAL` | File databases | Readers do not block the writer and the writer does not block readers. |
| `mmap_size` | `268435456` (256 MiB) | File databases | Pages are read through memory-mapped I/O instead of `read()` calls. |
| `synchronous` | `NORMAL` | File databases | With WAL, the database file is synced at checkpoints only. A crash of the application loses nothing; a power failure can lose the most recent commits but cannot corrupt the database. |
| `foreign_keys` | `ON` | All | SQLite does not enforce foreign keys unless each connection asks for it. |
| `busy_timeout` | `5000` (ms) | All | A statement waits up to five seconds for a lock held by another connection or process before failing with `database is locked`. |
| `cache_size` | `-8000` (about 8 MB) | All | A larger page cache than SQLite's default. |

The PRAGMAs you pass to `configure()` or `using()` are applied afterwards, so
they override the defaults. A PRAGMA name must be a plain identifier. A value
must be a `bool`, a finite number, or a string made of letters, digits, `_`,
`-` and `.`. Anything else raises `ConfigurationError` before a connection is
opened.

Each connection also registers a `REGEXP` SQL function, implemented with
Python's `re.search`, which the `regex` lookup uses. Compiled patterns are
cached (256 entries).

If SQLite cannot open the database, the statement that needed the connection
raises `DatabaseError`.

### Connection lifetime

These calls close connections:

| Call | Closes |
|---|---|
| `Database.close()` | The calling thread's connections for the global binding and the active scope |
| `Database.close_all()` | Every connection of the global binding, in all threads, including pooled transaction connections and the in-memory anchor |
| `Database.configure(...)` | The same as `close_all()`, then installs the new binding |
| Leaving a `using()` scope | Every connection of that scope |

A thread's connections are also closed when the thread exits, so short-lived
threads do not accumulate open connections. Call `Database.close()` to release
them earlier.

`close_all()`, `configure()` and leaving a `using()` scope wait for a statement
that is running inside another thread's transaction before they close that
transaction's connection. The transaction then fails: its next statement and
its exit raise `DatabaseError`, and nothing it did is committed.

A statement that another thread is running **outside** a transaction is not
closed under either. Each thread's connection has a lock that every statement
obele runs on it holds (`execute`, the fetch of `fetchone`/`fetchall`,
`pragma`, `backup`, the key-value store's expired-key cleanup, ...).
`close_all()` closes an idle connection at once and marks a busy one retired;
its owner closes it right after the statement, and the thread's next
statement opens a new connection. A thread whose first statement is opening
its connection while `close_all()` runs keeps that connection for the
statement. Cursors that `execute()` and `execute_read()` return to your code
are outside this guarantee: a cursor still being read when its connection is
closed raises `sqlite3.ProgrammingError`. A `RETURNING` cursor still open
keeps its connection alive until it is dropped. A queryset reads its rows
from such a cursor: when `close_all()` lands while its `SELECT` runs, the
connection stays open until the rows are read, but when it lands after the
`SELECT` and before the rows are read, the read fails (it does not crash).

`Database.status()` returns a snapshot for diagnostics: `db_path`, `is_memory`,
`open_connections`, `pooled_txn_connections` and `scoped`.

### The transaction connection pool

A root transaction does not use the thread's connection. It takes a dedicated
connection from the binding's pool, or opens a new one when the pool is empty,
and returns it when the block ends. The pool keeps at most two idle
connections; a connection returned to a full pool is closed. A connection that
still has a transaction open when it comes back is rolled back first, and
closed if that fails, so the next borrower always starts clean.

The transaction needs its own connection because, in async code, its
statements run on several worker threads over time, while each thread's own
connection keeps serving statements that do not belong to the transaction.

```python
import os
import tempfile
import threading

from obele import Database

Database.configure(os.path.join(tempfile.mkdtemp(), "app.db"), pragmas={"busy_timeout": 2000})
print(Database.pragma("journal_mode"), Database.pragma("busy_timeout"))

Database.execute("CREATE TABLE t (x INTEGER)")
ready = threading.Barrier(4)
done = threading.Event()


def reader():
    Database.fetchall("SELECT * FROM t")  # opens this thread's connection
    ready.wait()
    done.wait()
    Database.close()


threads = [threading.Thread(target=reader) for _ in range(3)]
for thread in threads:
    thread.start()
ready.wait()
print(Database.status()["open_connections"])
done.set()
for thread in threads:
    thread.join()
print(Database.status()["open_connections"])

with Database.transaction():
    Database.execute("INSERT INTO t VALUES (1)")
status = Database.status()
print(status["open_connections"], status["pooled_txn_connections"])
Database.close_all()
```

```text
wal 2000
4
1
2 1
```

While the three reader threads are alive there are four connections: theirs
and the main thread's. Each reader closes its own before it ends. The
transaction then opens one more connection, which stays idle in the pool
afterwards.

## The write path

`Database.execute(sql, params=None)` runs one write statement and returns the
`sqlite3.Cursor`. Outside a transaction it does this:

1. Acquire the process-wide write lock (a `threading.Lock`).
2. Execute the statement on the calling thread's connection. The connection is
   in autocommit mode, so the change is committed when the statement finishes.
3. Release the lock. A `sqlite3` error is translated into an obele exception
   (see [Error translation](#error-translation-and-the-exception-hierarchy)).

The write lock is one lock for the whole process. It serializes writes from
all threads, to all bindings, so two sync writers never compete for SQLite's
own write lock.

The cursor gives you `lastrowid` and `rowcount`, and the rows of a
`... RETURNING` statement. Fetch those rows immediately: until its cursor is
exhausted, a `RETURNING` statement is not finished and keeps SQLite's write
lock, although the process write lock has already been released.

The other write methods follow the same path:

- `executemany(sql, params_seq)` runs `BEGIN IMMEDIATE`, all parameter sets,
  then `COMMIT`, under the write lock. If anything fails, including an
  exception raised by the parameter iterator, it rolls back: all rows or
  none.
- `execute_script(sql_script)` and `vacuum()` raise `DatabaseError` inside a
  transaction.
- `pragma(name, value)` sets a PRAGMA on the active connection only, and
  reads it when `value` is `None`.

Inside a transaction, `execute()` and `executemany()` skip the process write
lock, which the transaction already accounts for, and run on the transaction's
connection. Nothing is committed until the block ends.

## The read path

`execute_read()`, `fetchall()`, `fetchone()` and `fetch_value()` are the read
methods.

Outside a transaction a read takes no obele lock. It runs on the calling
thread's connection, so reads from different threads run in parallel. On a
file database in WAL mode a read sees the last committed state and is not
blocked by a writer.

Inside a transaction a read runs on the transaction's connection and sees the
transaction's uncommitted changes.

`execute_read()` does not check that the statement is read-only. A write sent
through it bypasses the write lock; use `execute()` for writes.

`Database.tables()`, `Database.integrity_check()` and
`Database.backup(target_path, *, pages=-1, progress=None)` are reads in this
sense. `backup()` copies the active database to another file with SQLite's
online backup API while other connections keep working. Inside a transaction
block `backup()` and `abackup()` raise `DatabaseError`; take the backup before
or after the transaction.

## Transactions

`Database.transaction(mode="IMMEDIATE", *, foreign_keys=True)` returns a
`Transaction`, a context manager for both `with` and `async with`. The `as`
target is the raw `sqlite3.Connection`; you rarely need it, because every
`Database`, model, queryset, search and key-value call made inside the block is
routed to that connection automatically.

`mode` is `"DEFERRED"`, `"IMMEDIATE"` or `"EXCLUSIVE"` (case-insensitive);
anything else raises `ValueError`. `Database.in_transaction()` returns whether
the current context is inside a block.

### A root transaction, step by step

1. **Lock.** Acquire the process write lock. If another thread holds it, wait;
   there is no timeout.
2. **Connection.** Take a dedicated connection from the pool.
3. **Begin.** Run `BEGIN <mode>`. The default `IMMEDIATE` takes SQLite's write
   lock at once, so a later statement in the block cannot fail because another
   process started writing in the meantime. If another process holds the lock,
   `BEGIN` waits up to `busy_timeout`.
4. **Pin.** Store the transaction state in a context variable.
5. **Body.** Every statement issued in this context runs on the pinned
   connection.
6. **Finish.** Run `COMMIT` if the block ended normally, `ROLLBACK` if an
   exception is leaving it.
7. **Release.** Clear the context variable, return the connection to the pool
   and release the write lock. This happens even when step 6 fails.

Steps 1 to 3 describe the sync form. The async form is the same except for the
lock; see [The async model](#the-async-model).

### Nested blocks are savepoints

A `Database.transaction()` block entered while one is already open in the
current context does not begin a second transaction. It runs
`SAVEPOINT obele_sp_<n>` on the same connection. On normal exit the savepoint
is released; when an exception leaves the block, obele rolls back to the
savepoint and then releases it. If you catch that exception in the outer block,
the outer transaction continues. The `mode` of a nested block is ignored.

Nested blocks must exit in the reverse order of entry. Exiting one while a
later savepoint is still open raises `DatabaseError`.

Library operations that must be atomic open their own block: `get_or_create()`,
`update_or_create()`, `upsert()`, `bulk_create()`, `bulk_update()`, `migrate()`,
`SearchIndex.create()` and `drop()`, and the `KVStore` operations listed under
[Key-value storage](#key-value-storage). Called inside your transaction they
become savepoints; called outside they are root transactions.

### Commit and rollback rules

| Event | Result |
|---|---|
| The block ends normally | `COMMIT` (root) or `RELEASE SAVEPOINT` (nested) |
| An exception leaves the block | `ROLLBACK` (root) or `ROLLBACK TO SAVEPOINT` then `RELEASE` (nested). The exception propagates; obele never swallows it. This includes `KeyboardInterrupt` and `asyncio.CancelledError`. |
| A statement fails and you catch the exception inside the block | Only that statement has no effect. The transaction stays open and usable. Whether to continue is your decision. |
| `COMMIT` itself fails (for example on a deferred foreign-key violation) | obele rolls the transaction back and raises `IntegrityError` or `DatabaseError`. Nothing was committed. |
| The connection was closed underneath the block (`configure()`, `close_all()` or the end of a `using()` scope in another thread) | The remaining statements and the exit raise `DatabaseError`, and nothing is committed. The write lock is still released and the connection is discarded. |
| The database file cannot be used (for example it is not a SQLite database) | Entering the block raises `DatabaseError`. The connection that failed is closed. |

### Suspending foreign keys: `foreign_keys=False`

SQLite ignores `PRAGMA foreign_keys` inside a transaction, so enforcement can
only be switched off before `BEGIN`. `Database.transaction(foreign_keys=False)`
does that for a root transaction: it reads the connection's current setting,
turns enforcement off, begins, and restores the previous setting after the
commit or rollback. Only the transaction's own connection is affected; other
connections keep enforcing.

Nothing is checked at commit. If the block may leave dangling references,
query `PRAGMA foreign_key_check` yourself before the block ends, as
`Model.migrate()` does.

Passing `foreign_keys=False` to a nested block raises `DatabaseError`, because
a savepoint cannot change the setting.

### Other rules

- A `Transaction` object can be used again after its block has ended, but
  entering it while it is active raises `RuntimeError`.
- The transaction belongs to the context that opened it. A thread you start
  inside a sync block does not join the transaction: its statements use that
  thread's own connection, and its writes wait for the write lock until the
  block ends. Do not `join()` such a thread inside the block.
- A task, or a thread started with a copy of the context
  (`asyncio.to_thread`, `contextvars.copy_context().run`), does join the
  transaction, and must finish before the block ends. If it outlives the
  block, each further statement it sends raises `DatabaseError` ("the
  transaction this statement belongs to has already ended"); the statement is
  not run outside the transaction.
- `Database.using()`, `Database.backup()`, `Database.vacuum()` and
  `Database.execute_script()` raise `DatabaseError` inside a transaction.

!!! note "A block exited from another context"
    A block may be exited from a different context than it was entered in. The
    usual case is an async generator that holds a transaction open across a
    `yield`: the consumer breaks out of its loop early and the event loop
    finalizes the generator in another task. The transaction is rolled back
    and the write lock released, but the consumer task keeps the ended
    transaction: `Database.in_transaction()` stays `True` there and its later
    statements raise the "already ended" `DatabaseError`. Close such a
    generator in the task that iterates it, with `contextlib.aclosing()` or an
    explicit `await generator.aclose()`.

## The async model

Every method whose name starts with `a` wraps the sync method of the same name
in one of two ways.

| Kind | Examples | What the wrapper does |
|---|---|---|
| Read | `aall()`, `afirst()`, `aget()`, `acount()`, `arefresh()`, `Database.afetchall()`, `SearchIndex.asearch()`, `KVStore.aget()` | `await asyncio.to_thread(sync_method, ...)` |
| Write | `asave()`, `acreate()`, `adelete()`, `aupdate()`, `abulk_create()`, `aget_or_create()`, `Database.aexecute()`, `amigrate()`, `KVStore.aset()` | Wait for the event loop's *write gate*, then `await asyncio.to_thread(sync_method, ...)` |

What follows from this:

- **The whole sync method runs in one worker-thread call.** `aget_or_create()`
  is one hop to a thread, inside which the sync code opens its transaction,
  reads and writes. Validators and signal receivers triggered by an `a` method
  run on that worker thread.
- **Context variables travel with the call.** `asyncio.to_thread` copies the
  current context, so a `using()` scope and an open transaction apply inside
  the worker thread exactly as they do in the calling task.
- **Worker threads are ordinary obele threads.** They come from the event
  loop's default executor, and each one keeps its own connection per binding.
  The executor's size (in CPython, `min(32, os.cpu_count() + 4)` by default)
  bounds how many async reads run in parallel.
- **Sync methods still work in a coroutine, and block the event loop** for as
  long as they run.
- **Async iteration.** `async for row in queryset` makes one worker-thread
  call that fetches every raw row before the loop body first runs, so a loop
  that stops early still reads the whole result. It then makes one
  worker-thread call per 2000 rows to convert them to objects, and the event
  loop is free between chunks. With `prefetch_related()` it awaits `aall()`.
  `aiterator(chunk_size=2000)` streams instead: it opens the cursor and
  fetches each chunk in a separate worker-thread call.

### The write gate

Each event loop has one `asyncio.Lock`, created the first time that loop
writes. An autocommit `a` write holds it for the duration of its worker-thread
call. A root `async with Database.transaction()` block holds it from entry to
exit.

The gate makes tasks queue on the event loop, where waiting is free, instead
of sending several writers into worker threads to wait on SQLite. Tasks on one
loop therefore write one at a time, and a write issued while another task's
transaction is open waits until that transaction ends.

The gate is not re-entrant. An `a` write issued inside a transaction block
belongs to that transaction and skips the gate.

### Async transactions

`async with Database.transaction():` follows the steps of a sync transaction
with these differences:

1. It waits for the event loop's write gate instead of the process write lock.
   The process write lock is not taken.
2. `BEGIN`, and later `COMMIT` or `ROLLBACK`, run on worker threads.
3. The transaction state is pinned in the context of the current task. Every
   `await` of an `a` method inside the block carries that context to its worker
   thread, so the statement runs on the transaction's connection.
4. A task created inside the block (for example by `asyncio.gather`) inherits
   the context and takes part in the transaction. Because such tasks run their
   statements on different worker threads, each transaction has its own lock
   that lets one statement at a time use the connection. Such a task must
   finish before the block ends.

```python
import asyncio

from obele import Database, IntegerField, Model, TextField


class Counter(Model):
    name = TextField(unique=True)
    value = IntegerField(default=0)


async def main():
    await Database.aconfigure(":memory:")
    await Counter.acreate_table()

    # Autocommit writes from many tasks queue on the loop's write gate.
    await asyncio.gather(*(Counter.acreate(name=f"c{i}") for i in range(20)))
    print(await Counter.acount())

    # Statements awaited inside the block run on the transaction's connection.
    async with Database.transaction():
        hits = await Counter.acreate(name="hits")
        hits.value = 5
        await hits.asave()
        print(Database.in_transaction())

    # A task created inside the block inherits the transaction.
    try:
        async with Database.transaction():
            await asyncio.gather(Counter.acreate(name="a"), Counter.acreate(name="b"))
            raise RuntimeError("roll back both")
    except RuntimeError:
        pass
    print(await Counter.filter(name__in=["a", "b"]).acount())

    result = await Database.aexecute("UPDATE counter SET value = value + 1 WHERE name = ? RETURNING value", ["hits"])
    print(result.rows[0]["value"], result.rowcount)


asyncio.run(main())
```

```text
20
True
0
6 1
```

!!! warning "Two ways to block yourself"
    - Inside a transaction block, do not await a task that was created
      *outside* the block and that writes. That task waits for the write gate,
      the gate is held by your transaction, and your transaction waits for the
      task.
    - Tasks that share one transaction must not run nested
      `Database.transaction()` blocks concurrently. Savepoints must be released
      in reverse order, and an overlapping exit raises `DatabaseError`.

### `ExecResult`

A cursor created on a worker thread cannot safely be handed back to the event
loop while its statement is unfinished. `Database.aexecute()` therefore
fetches all rows on the worker thread, while the lock is still held, and
returns an `ExecResult` with `rows`, `rowcount` and `lastrowid`.
`aexecutemany()` returns one without rows.

### Cancellation

A worker thread cannot be interrupted, so cancelling a task never stops a
statement that has started. obele makes sure the transaction, the connection
and the gate end up in a defined state.

| The task is cancelled while | What happens |
|---|---|
| Waiting for the write gate | Nothing has started. `CancelledError` propagates. |
| The worker thread is opening the transaction | The worker finishes; the new transaction is then rolled back and the connection and gate are released. `CancelledError` propagates. |
| Running the body of the block | The block exits with `CancelledError`, so the transaction is rolled back. |
| The worker thread is committing | The commit is not interrupted: it completes, or fails, on the worker thread. The connection and gate are released when it has finished. `CancelledError` propagates, although the commit may have been applied. |
| An autocommit `a` call is running | The statement runs to completion on the worker thread and stays committed. `CancelledError` propagates. |

## Concurrency guarantees and their limits

obele serializes writers *within one domain*: among sync threads, and among
the tasks of one event loop. Across domains, and across processes, SQLite's
own locking decides.

| Situation | Arbitrated by | Behavior |
|---|---|---|
| Sync threads issue autocommit writes | Process write lock | One at a time. No SQLite lock contention. |
| A sync thread writes while another sync thread is in a transaction | Process write lock | The writer waits, without a timeout, until the transaction ends. |
| Any thread reads a file database | Nothing | Reads run in parallel and see the last committed state, also while a write or a transaction is in progress. |
| Tasks on one event loop issue `a` writes | The loop's write gate | One at a time. |
| A task writes while another task on the same loop is in an async transaction | The loop's write gate | The writer waits until the transaction ends. Reads do not wait. |
| A sync thread writes while an async transaction is open | SQLite | See below. |
| Async transactions on two event loops in different threads | SQLite | See below. |
| Another process writes to the same file | SQLite | See below. |

### When SQLite arbitrates

An async transaction holds its loop's write gate but not the process write
lock. A sync writer in another thread is therefore free to start, and meets
the transaction at SQLite's write lock. The same happens between event loops
and between processes.

On a **file database**, the second writer waits up to `busy_timeout` (five
seconds by default) for the first to finish. If the lock is still held, the
statement fails with `DatabaseError: database is locked`. obele does not retry.
Raise the timeout with `pragmas={"busy_timeout": ...}` if your transactions
are long, and keep transactions short: a transaction held open across slow
awaits blocks every other writer for that time.

On an **in-memory database**, SQLite's shared-cache mode uses table-level
locks and never waits, so `busy_timeout` has no effect:

- While a transaction has uncommitted changes in a table, statements on other
  connections that touch that table fail at once with
  `DatabaseError: database table is locked`. This includes reads.
- An unfinished read cursor on one connection, such as a partly consumed
  `iterator()`, makes a transaction's write to the same table fail the same
  way.

Single-threaded code that issues all its statements either inside or outside a
transaction is not affected. Use a file database to test concurrent behavior.

### Other limits

- The process write lock covers all bindings and has no timeout. Writes to
  two different databases are still serialized, and a sync transaction that
  never ends blocks all sync writers.
- Locks are per process. Several processes sharing a database file rely on
  SQLite's file locking and `busy_timeout` alone.

## From a model class to a table

A model is a class whose attributes are `Field` objects. The work of turning it
into a table definition happens once, when the class statement runs, in the
metaclass of `Model`.

### What happens when the class is defined

1. **Collect fields.** The bases are read in the order they are listed: a
   model base contributes its fields, a mixin base (a class that is not a
   model, such as `TimestampMixin`) the `Field` attributes found on it. When
   several bases define the same name, the model uses the field that Python
   attribute lookup finds, that is, the first one along the method resolution
   order. This also holds for diamond inheritance, so `_fields`, the column
   and the class attribute always agree. The fields declared in the class
   body come last, in source order, and replace an inherited field of the
   same name.
2. **Name the table.** `table_name` is used if the class body sets it,
   otherwise the lower-cased class name. A subclass does not inherit its
   parent's `table_name`. The name must be a plain identifier.
3. **Name the columns.** Python calls each field's `__set_name__`, which
   records the attribute name and sets the column name to it unless
   `column_name` was given.
4. **Resolve the primary key.** If no field has `primary_key=True`, an
   `IntegerField(primary_key=True)` named `id` is added after the declared
   fields. Composite primary keys are not supported.
5. **Precompute plans.** The `INSERT` statements, the `RETURNING` column list,
   the per-column conversion plan used to load rows and the list of fields
   that take part in dirty tracking are built once and stored on the class.
6. **Register.** The class is stored in the model registry and its foreign
   keys are linked (see below).

Definition fails with `TypeError` for more than one primary key, two fields
mapped to the same column, or a `unique_together` / `index_together` entry
that names an unknown field. It fails with `ValueError` for an invalid table
or column name, or a reverse-relation name that is already taken on the
target. Two foreign keys from one model to the same target would both get the
default reverse name, so at least one of them needs its own `related_name`. A
class whose definition fails is not registered.

An integer primary key is an alias of SQLite's rowid, so SQLite assigns it on
insert when you leave it as `None`. Any other primary key type must be given a
value (or a `default`) before the row is saved.

### The registry and reverse relations

The registry maps `"module:ClassName"` to the class. It serves three purposes:

- `ForeignKeyField(to="Author")` is resolved through it the first time the
  target is needed, so models can refer to each other before both exist. A
  bare class name must be unique among registered models; otherwise use
  `"package.module:Author"` or `"package.module.Author"`. An unknown or
  ambiguous name raises `FieldValidationError`.
- `registered_models()` returns every model with foreign-key targets first.
  `create_all()` creates tables in that order and `drop_all()` drops them in
  the reverse order. Models in a foreign-key cycle keep their definition order.
- Defining a class with the same module and name again (a module reload)
  replaces the registry entry.

When a model is registered, each of its foreign keys installs a
`ReverseRelationDescriptor` on the target class. Its name is the key's
`related_name`, or `<lower-cased model name>_set` when none is given. A key
whose string target is not registered yet is kept pending and installed when
the target appears.

Reading that attribute on an instance returns a new `ReverseRelationManager`.
The manager holds no rows. Each call builds `Related.filter(<fk>=owner.pk)`
and forwards to that queryset; `create()` additionally sets the foreign key
and discards the rows a `prefetch_related()` stored for that relation. Using
the manager on an unsaved instance raises `RecordNotFoundError`.

The accessor belongs to the target's table. A subclass of the target that has
its own table is a separate model, which the foreign key does not reference,
so reading the accessor on an instance of that subclass raises
`AttributeError`. A subclass that sets the parent's `table_name` reads the
same rows and keeps the parent's accessors; `prefetch_related()` on such a
subclass still raises `ValueError`, so prefetch through the parent class.

### The generated DDL

`create_table(if_not_exists=True)` executes one `CREATE TABLE` statement and
then one `CREATE INDEX IF NOT EXISTS` per index. Each statement is an
autocommit write unless you call it inside a transaction.

| Declaration | DDL |
|---|---|
| Any field | `column TYPE` |
| `primary_key=True` | `PRIMARY KEY` |
| `nullable=False` (the default) | `NOT NULL` |
| `unique=True` | `UNIQUE` |
| `db_default="..."` | `DEFAULT <the expression as written>` |
| `default=<constant>` | `DEFAULT <SQL literal of the stored form>`. A callable default or `None` adds nothing: Python supplies the value. |
| `check="..."` | `CHECK (<the expression as written>)` |
| `ForeignKeyField` | The column type of the target's primary key, then `REFERENCES table(pk) ON DELETE <action>` |
| `unique_together` | `UNIQUE (a, b)` table constraint |
| `check_constraints` | `CHECK (...)` table constraint |
| `index=True`, `index_together` | `CREATE INDEX idx_<table>_<columns> ON <table> (<columns>)` |

If a generated index name is already used by an index of another table,
`create_table()` raises `DatabaseError` instead of silently skipping the index.

```python
from obele import Database, ForeignKeyField, IntegerField, JSONField, Model, TextField, registered_models

Database.configure(":memory:")


class Author(Model):
    table_name = "authors"
    name = TextField(index=True)
    age = IntegerField(nullable=True)


class Post(Model):
    table_name = "posts"
    title = TextField()
    views = IntegerField(default=0)
    meta = JSONField(default=dict)
    author = ForeignKeyField(to=Author, related_name="posts", column_name="author_id")


print([model.__name__ for model in registered_models()])
print(type(Author.posts).__name__)

Author.create_table()
Post.create_table()
for row in Database.fetchall("SELECT sql FROM sqlite_master WHERE tbl_name IN ('authors', 'posts') ORDER BY rowid"):
    print(row["sql"])
```

```text
['Author', 'Post']
ReverseRelationDescriptor
CREATE TABLE authors (name TEXT NOT NULL, age INTEGER, id INTEGER PRIMARY KEY)
CREATE INDEX idx_authors_name ON authors (name)
CREATE TABLE posts (title TEXT NOT NULL, views INTEGER NOT NULL DEFAULT 0, meta TEXT NOT NULL, author_id INTEGER NOT NULL REFERENCES authors(id) ON DELETE CASCADE, id INTEGER PRIMARY KEY)
```

### Query methods on the class

`Author.filter(...)`, `Author.all()` and the other queryset methods are not
defined on `Model`. Looking one up on the class asks the model for a fresh
`QuerySet` and returns that queryset's method. A model can change its default
queryset at this point; `SoftDeleteMixin` does so to hide soft-deleted rows,
which is why its filter also applies to reverse relations and `get_by_pk()`.

## Field conversion

A field is a data descriptor: it intercepts reads and writes of the attribute
and keeps the value in the instance's `__dict__`. Five hooks convert and check
values. A custom field overrides the ones it needs.

| Hook | Called | Purpose |
|---|---|---|
| `to_python(value)` | When a non-`None` value is assigned to the attribute, including in the constructor | Coerce to the field's Python type, or raise `FieldValidationError` |
| `validate(value)` | By `save()`, `upsert()` and `bulk_update()` for each field | Check nullability, type, bounds, length, `choices` and `validators`; raise `FieldValidationError` |
| `clean(value)` | By `bulk_create(validate=True)`, `QuerySet.update(validate=True)` and the `migrate()` backfill | `to_python()` then `validate()`; returns the converted value |
| `to_db(value)` | When a row is written, and for values compared in lookups | Convert to a value SQLite stores |
| `from_db(value)` | For each non-NULL column value read into a model, `values()` or `values_list()` | Convert the stored value to Python. Defaults to `to_python()`; `JSONField` and `PickleField` decode here and nowhere else. |

`get_default()` returns a fresh default (it calls a callable default and
deep-copies a list, dict, set or bytearray literal) and `has_default` tells
whether one was declared.

The order of events matters when you reason about failures:

- **Assignment converts, saving validates.** `event.seats = "40"` stores `40`
  at once; an unconvertible value raises at the assignment. Constraints such
  as `max_length`, `min_value`, `choices` and custom validators are checked
  when the row is saved, before any SQL is sent.
- **`None` is checked on assignment.** Assigning `None` to a field that is
  neither nullable nor the primary key raises `FieldValidationError`.
- **Loading does not validate.** A stored value that violates a constraint
  declared later still loads. Only a value that cannot be decoded at all (for
  example invalid JSON in a `JSONField` column) raises `FieldValidationError`.

### Storage forms

The user guide lists the column type and Python type of every field. Two
properties of the stored form affect queries:

- **Values stored as text compare and sort as text in SQL.** This applies to
  `DecimalField` (`"10.10"` sorts before `"9"`). `DateTimeField` avoids it by
  storing aware values in UTC (`to_db()` converts them, also in filters), so
  the text order is the order of instants. `IPAddressField` keeps the
  address's text, and the ORM applies the `obele_ip` collation
  (`Field.order_collation`, registered on every connection) wherever it orders
  or order-compares the column: `ORDER BY`, `gt`/`lt`/`range`, `MIN`/`MAX`
  and cursor pagination. The DDL stays plain `TEXT`, so the file does not
  depend on the collation; raw SQL must ask for it.
- **A `ForeignKeyField` column has the type of the target's primary key** and
  stores the key as the target's primary-key field serializes it. When the
  target's primary key is itself a foreign key (a table keyed by its parent),
  the type and the conversion are those of the key at the end of the chain.

### The hydration fast path

Converting every column of every row through a Python call is the main cost of
loading models. For `IntegerField`, `RealField`, `TextField` (with `SlugField`
and `EmailField`) and `BlobField`, `from_db()` is the identity when SQLite
returns exactly the field's type (`int`, `float`, `str`, `bytes`). The row
loader checks the type and stores the value without calling the field. A
`ForeignKeyField` follows the primary-key field it targets.

A field subclass that defines `to_python()`, `from_db()` or `python_type`, in
its own body or through a mixin listed before the field class, loses the fast
path automatically, so custom conversion is never skipped.

## Instance lifecycle and dirty tracking

### Construction

`Model(**kwargs)` walks the fields in order. A field given in `kwargs` is
assigned through its descriptor, so it is converted. Otherwise the field's
default is used if it has one. A primary key with neither is set to `None`. A
field with neither is left unset, reads as `None`, and fails validation on save
unless it is nullable. An unknown keyword raises `TypeError`.

The new instance is not persisted. Nothing has touched the database.

### Saving

`save()` runs these steps and returns `None`:

1. Validate every field. A missing value for a non-integer primary key raises
   `FieldValidationError`.
2. Decide between insert and update: the instance is *created* if it was never
   loaded or saved, or its primary key is `None`.
3. Send `pre_save` (with `created`), then `pre_create` if created.
4. Insert or update.
    - **Insert** uses a precomputed `INSERT`. With an integer key that is
      `None`, the key column is omitted and the instance takes
      `cursor.lastrowid` afterwards.
    - **Update** writes only the dirty fields:
      `UPDATE t SET <dirty columns> WHERE pk = ?`. If the statement reports
      no changed row, `save()` looks the primary key up; when the row is gone
      (it was deleted elsewhere) it raises `RecordNotFoundError`. An update
      that a trigger handled (an `INSTEAD OF UPDATE` trigger on a view, or
      `RAISE(IGNORE)`) leaves the row in place and counts as saved, also
      when the trigger suppressed the change. When nothing is dirty, no SQL
      is sent, so a missing row is not noticed. The signals are still sent.
5. Record the new baseline for dirty tracking.
6. Send `post_save` (with `created`), then `post_create` if created.

Each `save()` is one autocommit statement unless it runs inside a transaction.
A receiver that raises in step 3 prevents the write. A receiver that raises in
step 6 does not undo it, unless an enclosing transaction rolls back.

`delete()` raises `RecordNotFoundError` on an unsaved instance. Otherwise it
sends `pre_delete`, deletes the row, sets the primary key to `None`, marks the
instance as not persisted, and sends `post_delete`.

`refresh()` reloads all fields from the row, drops cached related objects and
prefetched relations, and resets the baseline. It raises `RecordNotFoundError`
if the instance is unsaved or the row is gone.

Two instances are equal when they have the same concrete class and the same
non-`None` primary key. An instance without a primary key is equal only to
itself.

### Dirty tracking

Every persisted instance carries a *snapshot*: the value of each non-key field
at the moment the row was loaded or last saved. `dirty_fields` returns a dict
of the fields whose current value differs from the snapshot, and `is_dirty`
tells whether there are any. For an instance that is not persisted, every
non-key field is dirty.

Comparing values is enough for immutable types. It is not enough for
`JSONField` and `PickleField`, whose values can change in place: after
`doc.meta["k"] = 1` the attribute still holds the same object. For these
*mutable fields* the snapshot stores the serialized form instead (the JSON
text or the pickle bytes, taken directly from the row when loading). A field
is dirty when serializing its current value gives a different result, and the
decoded snapshot is also unequal to the current value. The second test avoids
false positives when the stored text is not in obele's canonical form.

Costs and limits that follow from this design:

- `dirty_fields` serializes every mutable field each time it is read, and
  `save()` reads it. A model with a large JSON document pays that cost on
  every save, changed or not.
- The primary key is not part of the snapshot. Changing the key of a persisted
  instance and saving it sends the `UPDATE` with the new key value in the
  `WHERE` clause. That raises `RecordNotFoundError` when no row has that key,
  and overwrites the other row when one does.
- `bulk_update()` and `QuerySet.update()` do not look at dirty state.
  `bulk_update()` writes the listed fields of every instance and refreshes
  their snapshots; `QuerySet.update()` does not touch instances in memory.

### Compound and bulk operations

| Operation | Statements | Transaction | Signals |
|---|---|---|---|
| `create()` | One `INSERT` | None of its own | Yes |
| `get_or_create()`, `update_or_create()` | `SELECT`, then `INSERT` or `UPDATE` | Own block | Yes |
| `upsert()` | One `INSERT ... ON CONFLICT ... RETURNING` (plus a `SELECT` when the conflict action is `DO NOTHING`) | Own block | No |
| `bulk_create()` | Multi-row `INSERT ... RETURNING`, about 900 bound values per statement | Own block: all rows or none | No |
| `bulk_update()` | One `UPDATE` per instance | Own block | No |
| `QuerySet.update()`, `QuerySet.delete()` | One statement | None of its own | No |

"Own block" means a `Database.transaction()` block: a root `IMMEDIATE`
transaction, or a savepoint inside yours. Because the block takes the write
lock before its first read, `get_or_create()` and `update_or_create()` cannot
interleave with another writer of the same process.

`upsert()` inserts a full row, with defaults for the fields you did not pass.
On a conflict it updates only the fields you passed (or exactly
`update_fields`), so the other columns of the existing row keep their stored
values. When there is nothing to update, the conflict action is `DO NOTHING`
and the existing row is fetched and returned, also when the model's default
queryset would hide it.

`bulk_create()` validates every item before it sends any SQL and reports all
failures in one `FieldValidationError`. It returns instances in input order.

## QuerySet state, laziness and cloning

A `QuerySet` is a description of a query, not a result. It holds:

| State | Set by |
|---|---|
| `WHERE` fragments, each a compiled SQL string with its parameters | `filter()`, `exclude()` |
| `HAVING` fragments | `having()` |
| Ordering | `order_by()` |
| Limit and offset | `limit()`, `offset()`, slicing |
| Joins | `join()`, `select_related()`, and any lookup, ordering or expression that crosses a relation |
| Annotations | `annotate()` |
| `DISTINCT` flag, `GROUP BY` columns | `distinct()`, `group_by()` |
| Projection | `values()`, `values_list()`, `only()`, `defer()` |
| Relations to load | `select_related()`, `prefetch_related()` |
| Combined SQL | `union()`, `intersection()`, `difference()` |

Three rules govern its behavior.

**Chaining clones.** Every chaining method copies the queryset, changes the
copy and returns it. The original is unchanged and can be reused as a base for
other queries. A copy is a handful of shallow list and dict copies.

**Compilation is eager, execution is lazy.** Field paths are resolved, values
are converted with `to_db()` and SQL fragments are built when the chaining
method is called. A misspelled field therefore raises `ValueError` at the
`filter()` call, not when the query runs. No SQL is sent until a method that
needs rows or a number is called.

**Nothing is cached.** Each evaluation sends SQL again. Keep the list returned
by `all()` if you need the rows twice.

| Evaluation | SQL sent |
|---|---|
| `all()`, iteration (`for`, `async for`) | The `SELECT`; every row is fetched before the first one is returned |
| `iterator()`, `aiterator()` | The `SELECT`; rows are fetched in chunks while you iterate |
| `first()` | The `SELECT` with `LIMIT 1` |
| `get()` | The `SELECT` with `LIMIT 2`, to detect a second match |
| `qs[i]` | The `SELECT` with `LIMIT 1 OFFSET i`. `qs[a:b]` sends nothing and returns a queryset. |
| `last()` | The `SELECT` with the ordering reversed (primary key descending when unordered) and `LIMIT 1` |
| `count()`, `len(qs)` | `SELECT COUNT(*) FROM (<select without ORDER BY>)` |
| `exists()`, `bool(qs)` | `SELECT 1 FROM (<select without ORDER BY>) LIMIT 1` |
| `aggregate(func, field)` | `SELECT FUNC(x) FROM (<select of that column>)` |
| `update()`, `delete()` | One `UPDATE` or `DELETE` with the queryset's `WHERE` clause |
| `explain()` | `EXPLAIN QUERY PLAN <select>` |
| `as_sql()` | Nothing; returns `(sql, params)` |

Two consequences are easy to miss: `list(qs)` also asks for the length and so
sends a `COUNT` in addition to the `SELECT` (use `qs.all()`), and `if qs:`
sends an `EXISTS`-style query.

`update()` and `delete()` operate on a single table. They raise `ValueError`
on a queryset that has a limit or offset, `group_by()` or `having()`, a join
(including one added by a filter across a relation), or a set operation. To
restrict them by a related table, filter on a subquery:
`Post.filter(id__in=Post.filter(author__name="Ada")).delete()`.

## How lookups and expressions compile to SQL

### Assembly

A `SELECT` is assembled in a fixed order, and the parameters are collected in
the order of their placeholders:

```text
SELECT [DISTINCT] <columns>, <annotation> AS <alias>, ...
FROM <table> <joins>
WHERE (<fragment>) AND (<fragment>) ...
GROUP BY ...  HAVING ...  ORDER BY ...  LIMIT n OFFSET m
```

- Each `filter()` call adds one parenthesized fragment; fragments are joined
  with `AND`. `exclude(a=1, b=2)` adds `NOT ((a) AND (b))`.
- An annotation that contains an aggregate adds `GROUP BY <table>.<pk>` unless
  you called `group_by()`.
- An offset without a limit is emitted as `LIMIT -1 OFFSET m`.
- A set operation stores the two rendered `SELECT` statements joined by
  `UNION`, `UNION ALL`, `INTERSECT` or `EXCEPT`. Afterwards only `order_by()`,
  `limit()`, `offset()`, slicing, `distinct()` and evaluation are accepted;
  the other chaining methods raise `ValueError`.

### Conditions

A `Q` object is a tree: leaves are `field__lookup=value` pairs, inner nodes
are `AND` or `OR`, and any node can be negated with `~`. The compiler walks the
tree and wraps every child in parentheses.

A keyword is split on `__`. If the last part is a lookup name it is the lookup;
otherwise the lookup is `exact`. The remaining parts are a path: zero or more
relation names followed by a field name. An annotation alias can be used in
place of a field; the condition is then compiled against the annotation's
expression, not its alias, so it also works in `update()`, `delete()`,
`aggregate()` and subqueries. An empty `Q()` adds no condition, also when
it is negated or combined with `|`.

The user guide lists every lookup with the SQL it produces. The points that
matter for correctness and performance:

- **NULL.** `exact` and `ne` with `None` compile to `IS NULL` and
  `IS NOT NULL`; `ne` with a value compiles to `IS NOT ?`, so NULL rows
  match. A negated condition (`exclude()`, `~Q`, `not_in`) compiles to
  `CASE WHEN <condition> THEN 0 ELSE 1 END`, which is true when the condition
  is false or unknown, so negation never drops NULL rows and `~~Q(x)` equals
  `Q(x)`. Positive conditions keep their plain SQL, so index use is
  unchanged. The ordering and pattern lookups reject `None` when the filter
  is built.
- **`in` and `not_in`** bind one parameter per value. A `None` in the list
  stands for NULL; NULLs from a subquery are ignored. A list of more than 900
  ints, floats or strings is bound as one JSON parameter and read with
  `json_each()` (with a `CAST` for TEXT-affinity columns, so the result is
  the same as the plain form), which removes SQLite's limit on parameters per
  statement. An empty list compiles to `0=1` or `1=1`; a queryset becomes a
  subquery.
- **Patterns.** `contains`, `startswith` and `endswith` compile to `GLOB`
  (case-sensitive); `iexact` and the `i` variants compile to
  `LIKE ? ESCAPE '\'` (case-insensitive for ASCII letters only). Wildcard
  characters in the value are escaped. `like` and `glob` use the value as the
  pattern. A prefix `GLOB` can use an ordinary index on the column; a prefix
  `LIKE` can only use an index declared with `COLLATE NOCASE`.
- **`regex`** compiles to `col REGEXP ?`, which calls Python's `re.search`
  for each candidate row and cannot use an index. An invalid pattern raises
  `ValueError` when the filter is built.
- **Values.** For the comparison lookups, `in` and `between`, the value goes
  through the field's `to_db()`, so you pass Python values (a `datetime`, a
  `UUID`, an enum member, a model instance for a foreign key) and they are
  compared in their stored form. Pattern lookups bind the text unchanged. The
  right-hand side can also be an expression (`F("other") * 2`) or a queryset.

### Expressions

| Expression | SQL |
|---|---|
| `Value(x)` | `?`, with `x` bound |
| `F("field")`, `F("relation__field")` | `table.column` or `alias.column`; adds the joins the path needs |
| `Func("NAME", a, b)` | `NAME(a, b)` |
| `Count()`, `Sum(x)`, `Avg(x)`, `Min(x)`, `Max(x)` | The aggregate call; `Count()` is `COUNT(*)` |
| `a + b`, `-`, `*`, `/`, `%` on expressions (`CombinedExpression`) | `(a op b)` |
| `Subquery(queryset, field=None)` | `(SELECT col ...)`: `field`, else the single field of a `values()` projection, else the primary key |
| `RawSQL(sql, params)` | `sql` as written, with `params` bound |

Plain arguments to `annotate()`, `Func`, aggregates and arithmetic are
interpreted as follows: a queryset becomes a subquery; a string that names a
field of the model or contains `__` becomes an `F` reference; `"*"` is `*`;
anything else is bound as a value. Wrap a string in `Value()` when it must be a
literal although it matches a field name.

```python
from obele import Count, Database, F, ForeignKeyField, IntegerField, Model, Q, TextField

Database.configure(":memory:")


class Author(Model):
    table_name = "authors"
    name = TextField()
    age = IntegerField(nullable=True)


class Post(Model):
    table_name = "posts"
    title = TextField()
    views = IntegerField(default=0)
    author = ForeignKeyField(to=Author, related_name="posts", column_name="author_id")


def show(queryset):
    sql, params = queryset.as_sql()
    print(sql, params)


show(Author.filter(name__contains="da", age__gte=18))
show(Author.filter(Q(name__istartswith="a") | ~Q(age__in=[1, 2])))
show(Author.filter(age__in=[]))
show(Post.filter(author__name="Ada").order_by("-views").limit(5))
show(Post.filter(views__gt=F("id") * 2))
show(Author.annotate(n=Count("posts__id")))
show(Post.select_related("author"))

adults = Author.filter(age__gte=18)
adults_named_ada = adults.filter(name="Ada")  # a new queryset; `adults` is unchanged
print(adults.as_sql()[1], adults_named_ada.as_sql()[1])
```

```text
SELECT authors.* FROM authors WHERE (authors.name GLOB ?) AND (authors.age >= ?) ['*da*', 18]
SELECT authors.* FROM authors WHERE ((authors.name LIKE ? ESCAPE '\')) OR (CASE WHEN (authors.age IN (?, ?)) THEN 0 ELSE 1 END) ['a%', 1, 2]
SELECT authors.* FROM authors WHERE (0=1) []
SELECT posts.* FROM posts LEFT JOIN authors AS jt0 ON posts.author_id = jt0.id WHERE (jt0.name = ?) ORDER BY posts.views DESC LIMIT 5 ['Ada']
SELECT posts.* FROM posts WHERE (posts.views > (posts.id * ?)) [2]
SELECT authors.*, COUNT(jt0.id) AS n FROM authors LEFT JOIN posts AS jt0 ON jt0.author_id = authors.id GROUP BY authors.id []
SELECT posts.*, jt0.name AS author__name, jt0.age AS author__age, jt0.id AS author__id FROM posts LEFT JOIN authors AS jt0 ON posts.author_id = jt0.id []
[18] [18, 'Ada']
```

### What is bound and what is interpolated

SQL parameters can carry values but not names. obele treats the two
differently:

- **Values are always bound** as `?` parameters: lookup values, `Value`,
  update values, primary keys, key-value keys and payloads.
- **Identifiers are interpolated after validation.** Table names, column
  names, annotation aliases, function names, PRAGMA names, FTS and key-value
  table names must match `[A-Za-z_][A-Za-z0-9_]*`; anything else raises
  `ValueError` when the model, field, queryset or store is defined. Field
  names in lookups are not interpolated at all: they are looked up among the
  model's fields, and an unknown name raises `ValueError`.
- **`LIMIT` and `OFFSET` must be non-negative `int` values** (`TypeError` or
  `ValueError` otherwise) and are written as digits. A value beyond SQLite's
  64-bit range is written as the largest 64-bit integer.
- **Raw SQL is trusted.** `RawSQL`, a field's `check` and `db_default`,
  `check_constraints`, `Model.raw()` and the `Database.execute*` and
  `fetch*` methods send what you give them. Never build these strings from
  untrusted input; pass values as parameters.

## Joins, select_related and prefetch_related

### Joins

A join is described by a relation path such as `("author",)` or
`("author", "publisher")`. Each path is joined once per queryset and gets an
alias `jt0`, `jt1`, ... in order of creation.

| Step of the path | Join condition |
|---|---|
| A `ForeignKeyField` of the current model (forward) | `current.fk_column = alias.pk` |
| A reverse-relation name of the current model | `alias.fk_column = current.pk` |

Joins appear in three ways:

- **Implicitly**, as `LEFT JOIN`, when a lookup, `order_by()`, `group_by()` or
  an expression crosses a relation (`author__name="Ada"`,
  `Count("posts__id")`).
- **Explicitly**, with `join("relation", join_type="INNER")`. `join_type` is
  `"INNER"`, `"LEFT"` or `"LEFT OUTER"`. An explicit `INNER` join replaces an
  implicit `LEFT` join on the same path.
- **Through `select_related()`**, as `LEFT JOIN`.

A join across a reverse relation returns one row per matching child, so a
parent can appear several times. Use `distinct()`, or aggregate over the
relation with `annotate()`, which groups by the parent's primary key.

### Foreign-key attributes do not load lazily

Reading `post.author` never sends a query. It returns the related instance if
one is cached on the row, and the stored key otherwise. An instance is cached
when you assign one (`post.author = ada`) or load the row with
`select_related()`. Assigning a key, or `refresh()`, clears the cache.

### `select_related()`

`select_related("author")` accepts direct foreign keys of the model only. It
adds a `LEFT JOIN` and selects every column of the related table under the
alias `<fk name>__<column>`. One row then builds two instances; the related
one is stored in the foreign key's cache. When the key is NULL no related
instance is built and the attribute reads `None`.

### `prefetch_related()`

`prefetch_related("posts")` accepts reverse-relation names only; an unknown
name raises `ValueError` at the call. It does not change the main query. After
the main rows are loaded, obele sends one query per relation,
`SELECT ... FROM child WHERE fk IN (<parent keys>)`, with at most 900 keys per
statement, groups the children by key in Python, and stores each group on its
parent. The parent's manager then answers `all()`, `count()` and iteration
from that list. Other manager methods, such as `filter()`, query the database
as usual.

Prefetching is applied by `all()`, `first()`, `get()`, indexing, iteration and
`in_bulk()`, which all have the complete parent list. `iterator()` and
`aiterator()` stream and do not prefetch: each parent's manager then queries
the database. Combining `prefetch_related()` with `values()` or
`values_list()` raises `ValueError`.

```python
import logging
import re

from obele import Database, ForeignKeyField, Model, TextField


class Author(Model):
    table_name = "authors"
    name = TextField()


class Post(Model):
    table_name = "posts"
    title = TextField()
    author = ForeignKeyField(to=Author, related_name="posts", column_name="author_id")


Database.configure(":memory:", log_queries=True)
Author.create_table()
Post.create_table()
for name in ("Ada", "Grace"):
    author = Author.create(name=name)
    author.posts.create(title=f"{name} 1")
    author.posts.create(title=f"{name} 2")


class PrintSQL(logging.Handler):
    def emit(self, record):
        print(re.sub(r" \[.*?\]", "", record.getMessage()))  # drop the timing


logger = logging.getLogger("obele")
logger.setLevel(logging.DEBUG)
logger.addHandler(PrintSQL())

post = Post.order_by("id").first()
print(post.author)  # the stored key; no query is issued

post = Post.select_related("author").order_by("id").first()
print(post.author.name)

authors = Author.prefetch_related("posts").order_by("id").all()
print([(author.name, author.posts.count()) for author in authors])
```

```text
SQL: SELECT posts.* FROM posts ORDER BY posts.id ASC LIMIT 1 | params=[]
1
SQL: SELECT posts.*, jt0.name AS author__name, jt0.id AS author__id FROM posts LEFT JOIN authors AS jt0 ON posts.author_id = jt0.id ORDER BY posts.id ASC LIMIT 1 | params=[]
Ada
SQL: SELECT authors.* FROM authors ORDER BY authors.id ASC | params=[]
SQL: SELECT posts.* FROM posts WHERE (posts.author_id IN (?, ?)) | params=[1, 2]
[('Ada', 2), ('Grace', 2)]
```

## Row loading

Evaluating a queryset goes through the [read path](#the-read-path) and then
converts each `sqlite3.Row`:

1. Build the SQL and call `Database.execute_read()`.
2. Read the column names from the cursor and get a *row loader* for that
   layout. The model caches up to 64 loaders, keyed by the column names, so
   the layout is analyzed once per distinct query shape, not once per row.
3. For each row the loader creates the instance without calling `__init__`
   (no defaults, no validation), fills every field by column position using
   `from_db()` or the [fast path](#the-hydration-fast-path), takes the
   snapshot, marks the instance as persisted and attaches annotation values.

What each kind of query produces:

| Query | Result per row |
|---|---|
| Plain | A model instance |
| `only()` / `defer()` | A model instance; fields that were not selected are `None`. The primary key is always selected. |
| `annotate(n=...)` | A model instance with `n` as an attribute, also included by `to_dict()` |
| `select_related()` | A model instance plus one related instance per joined key that is not NULL |
| `values()` | A `dict`; model fields are converted with `from_db()` |
| `values_list()` | A `tuple`, or the bare value with `flat=True` |
| `Model.raw(sql, params)` | A model instance; columns are matched by name and missing fields are `None` |

`all()` fetches every row and returns a list. Plain iteration
(`for row in queryset`, `async for row in queryset`) does the same before the
loop body runs for the first time, so the body may save or delete the rows it
visits. Memory use grows with the result. Rows are converted to objects as the
loop advances (one at a time in `for`, 2000 at a time on a worker thread in
`async for`), so a loop that stops early skips the conversion but not the
read. To read only the first rows, use `first()`, `exists()`, a slice or the
streaming forms.

`iterator(chunk_size=2000)` and `aiterator(chunk_size=2000)` are the streaming
forms: they keep the cursor open and fetch `chunk_size` rows at a time, so
memory use is bounded by the chunk. The `SELECT` is still running while your
loop body executes, which has three consequences:

- Do not write to the rows being read from inside the loop. A row that an
  update moves within the index SQLite is scanning can be returned again.
- Until the iterator is exhausted or closed, the open cursor pins the
  thread's connection. On a file database, other reads on that thread keep
  seeing the snapshot taken when the iterator started and miss rows that
  other connections commit meanwhile. On an in-memory database the cursor
  holds a table lock; see [When SQLite arbitrates](#when-sqlite-arbitrates).
- Relations are not prefetched; see
  [`prefetch_related()`](#prefetch_related).

## Pagination

Both paginators are plain functions over a queryset. Their async forms,
`apaginate()` and `acursor_paginate()`, run the whole algorithm in one
worker-thread call. `Page` and `CursorPage` are frozen dataclasses that can be
iterated and measured with `len()`.

**`paginate(page=1, per_page=20)`** sends two statements: the queryset's
`count()`, then the `SELECT` with `LIMIT per_page OFFSET (page - 1) * per_page`.
`pages` is `max(1, ceil(total / per_page))`. A page past the end is empty, not
an error; `page < 1` or `per_page < 1` raises `ValueError`. The cost grows
with the page number, because SQLite reads and discards the skipped rows, and
the count reads every matching row. The two statements are separate reads, so
a concurrent write can make `total` and `items` disagree.

**`cursor_paginate(per_page=20, cursor_field="", after=None, before=None)`**
replaces the offset by a comparison on one column, which an index can answer
directly:

1. The cursor field is `cursor_field`, or the primary key. It must be a field
   of the model and the leading `order_by()` field; an unordered queryset is
   ordered by it, ascending. A limited, offset or sliced queryset raises
   `ValueError`.
2. `after` and `before` are checked before any SQL is sent. A value the field
   cannot convert, NaN, or an integer beyond 64 bits raises `ValueError`.
3. The page query adds `field > after` (`<` for descending order) and fetches
   `per_page + 1` rows. The extra row is dropped and only tells `has_next`.
   With `before`, the ordering is reversed, the filter is `field < before`,
   and the rows are put back in order in Python.
4. When a cursor was given, a second `EXISTS`-style query looks for a row on
   the other side of it to set `has_prev` (or `has_next` for `before`). The
   first page sends one statement.
5. `start_cursor` and `end_cursor` are the cursor-field values of the first
   and last item, or `None` for an empty page. With `values()` or
   `values_list()` the cursor field must be among the selected fields.

The cursor field must be unique and non-NULL. Rows that share a cursor value
with the last row of a page are skipped, because the next page starts strictly
after that value.

## Signals

A `Signal` holds a dict that maps a sender class (or `None` for "any sender")
to a tuple of receivers. `connect()` and `disconnect()` build a new tuple under
the signal's lock; `send()` reads the dict without locking. Sending a signal
that has no receivers costs one dict check, and signals are safe to connect
and send from several threads.

`send(sender, **kwargs)` calls the receivers connected without a sender first,
then those connected for exactly that class (a receiver connected for a parent
model is not called for a subclass), each in connection order. It returns
`[(receiver, return_value), ...]`.

- **Receivers run synchronously in the sending thread**, inside the operation
  that sends the signal. For an `a` method that is the worker thread.
- **An exception raised by a receiver propagates** to the caller of `save()`
  or `delete()`, and the remaining receivers are not called. A `pre_*`
  receiver that raises prevents the write. A `post_*` receiver that raises
  does not undo it unless an enclosing transaction rolls back.
- **An awaitable a receiver returns is run to completion** before the next
  receiver. In a worker thread of an `a` method it is scheduled on the event
  loop that awaited the method (recorded by `athread`/`awrite` in a context
  variable), in a copy of the worker's context, while the worker waits; the
  receiver's own async calls skip that loop's write gate and run on reusable
  spare threads, so they cannot deadlock or starve the default executor.
  Without a running loop it runs with `asyncio.run()`; with one running in
  the thread, on a helper thread. A loop that closes or stops while a
  receiver is pending makes the worker raise `RuntimeError` instead of
  hanging. `aget_or_create()`/`aupdate_or_create()` run inside an async
  transaction when an `async def` receiver is connected, so their receivers
  also run on the awaiting loop; sync code that holds a sync transaction in a
  thread runs its receivers with `asyncio.run()` in that thread.
- **References are strong by default.** With `weak=True` the signal keeps a
  weak reference (to the object and function, for a bound method) and skips
  the receiver once it has been garbage-collected. Connecting the same
  receiver for the same sender twice is a no-op, except that a strong
  `connect()` replaces an earlier weak one. The `receiver` decorator connects
  strongly.
- `disconnect(receiver, sender=...)` returns whether the receiver was found;
  pass the same `sender` as in `connect()`. `has_receivers(sender=None)` tells
  whether a live receiver would be called.

Model signals are sent by the instance methods only:

| Operation | Signals, in order |
|---|---|
| `save()` that inserts; `create()`; the create branch of `get_or_create()` and `update_or_create()`; `create()` on a reverse relation | `pre_save(created=True)`, `pre_create`, the `INSERT`, `post_save(created=True)`, `post_create` |
| `save()` of a persisted instance; the update branch of `update_or_create()`; `SoftDeleteMixin.delete()` and `restore()` | `pre_save(created=False)`, the `UPDATE`, `post_save(created=False)`. Both are sent even when nothing is dirty and no SQL is sent. |
| `delete()`; `SoftDeleteMixin.hard_delete()` | `pre_delete`, the `DELETE`, `post_delete` |
| `upsert()`, `bulk_create()`, `bulk_update()`, `QuerySet.update()`, `QuerySet.delete()`, raw SQL, rows removed by `ON DELETE CASCADE` | None |

Every model signal passes `instance`; the two save signals also pass `created`.

## Full-text search

`SearchIndex(model, fields, *, fts_table=None, tokenizer="unicode61",
content_sync=True)` describes an FTS5 index; constructing it sends no SQL. It
raises `TypeError` unless the model has an integer primary key (FTS5 row ids
are integers) and every listed field is a `TextField`, and `ValueError` for an
unknown field or an invalid table name.

`create()` runs in its own transaction block and creates:

- **An external-content FTS5 table**, `<table>_fts` unless `fts_table` names
  it: `fts5(<columns>, content='<table>', content_rowid='<pk column>',
  tokenize='<tokenizer>')`. It stores the search index only; the text stays in
  the model table.
- **Three triggers on the model table**: `<fts>_ai` (after insert) adds the
  row to the index, `<fts>_ad` (after delete) removes it, and `<fts>_au`
  (after update) removes the old text and adds the new.

Because SQLite runs the triggers, the index follows every write to the model
table, whatever sends it: `save()`, `bulk_create()`, `QuerySet.update()` and
`delete()`, `upsert()` and raw SQL. The index change is part of the writing
statement and is committed or rolled back with it. The update trigger fires on
every `UPDATE` of a row, also when no indexed column changed, so each update
of an indexed model costs an index delete and insert.

When `create()` has just created the index, it indexes the rows that already
exist (an FTS5 `rebuild`). On an index that already exists it changes nothing,
with one exception: the triggers belong to the model table and are dropped
with it, so if one is missing (the table was dropped and recreated) the
triggers are created again and the index is rebuilt from the current rows. A
table rebuild by `Model.migrate()` restores the triggers itself.

| Method | SQL |
|---|---|
| `rebuild()` | `INSERT INTO <fts>(<fts>) VALUES ('rebuild')`: discards the index and reads the model table again |
| `optimize()` | `INSERT INTO <fts>(<fts>) VALUES ('optimize')`: merges the index's internal segments |
| `drop()` | Drops the three triggers and the FTS table, in one transaction block |

With `content_sync=False` the FTS table is a standalone table without
triggers. You insert its rows yourself, with `rowid` set to the model's
primary key, and `rebuild()` does not read the model table.

`search(query, *, limit=None, offset=None)` sends one statement and returns
model instances through the normal [row loader](#row-loading):

```text
SELECT <table>.* FROM <table> INNER JOIN <fts> ON <table>.<pk> = <fts>.rowid
WHERE <fts> MATCH ? [AND EXISTS (<default queryset> AND <pk> = <fts>.rowid)]
ORDER BY <fts>.rank [LIMIT ? [OFFSET ?]]
```

`search_count(query)` counts the matching index rows with the same conditions.
An empty or blank query returns `[]` or `0` without sending SQL.

- **The query is an FTS5 match expression**, bound as a parameter. It cannot
  inject SQL, but FTS5 syntax applies: `title:word` restricts a column, and
  text such as `don't` or `c++` is a syntax error that raises `DatabaseError`.
  Quote text typed by end users as an FTS5 string before you pass it.
- **Default-queryset scoping.** If the model changes its default queryset, as
  `SoftDeleteMixin` does, `search()` and `search_count()` add the `EXISTS`
  condition shown above, built from that queryset: each match is checked by
  primary key against it. A default queryset that is sliced, grouped or a set
  operation cannot take one more condition, so its keys are listed instead
  (`AND <fts>.rowid IN (<default queryset keys>)`), once per search.
  Soft-deleted rows stay in the index (a soft delete is an `UPDATE`) but are
  not returned, and they are found again after `restore()`. On a scoped model
  `search_count()` costs one key lookup per match, so counting a term that
  matches a large part of the table is slower than on an unscoped model.

`create()`, `drop()`, `rebuild()` and `optimize()` are writes; `search()` and
`search_count()` are reads, with async twins of the matching kind.

```python
from obele import Database, Model, SearchIndex, TextField

Database.configure(":memory:")


class Article(Model):
    title = TextField()
    body = TextField()


Article.create_table()
Article.create(title="Python async", body="asyncio runs coroutines")

index = SearchIndex(Article, fields=["title", "body"])
index.create()  # also indexes the row that already exists
Article.create(title="SQLite", body="write-ahead logging")  # indexed by the insert trigger

for row in Database.fetchall("SELECT type, name FROM sqlite_master WHERE name LIKE 'article_fts%' ORDER BY type, name"):
    print(row["type"], row["name"])
print([article.title for article in index.search("asyncio")], index.search_count("logging"))
```

```text
table article_fts
table article_fts_config
table article_fts_data
table article_fts_docsize
table article_fts_idx
trigger article_fts_ad
trigger article_fts_ai
trigger article_fts_au
['Python async'] 1
```

The four extra tables are FTS5's own storage.

## Key-value storage

A `KVStore` is a mapping stored in one SQLite table. Like a model it has no
connection: every statement goes through `Database`, so `using()` scopes and
transactions apply to it. The constructor creates the table and its indexes if
they are missing, which makes constructing a store a write; a module-level
store writes to whichever database is active when the module is imported.

### Table layout

The table is `WITHOUT ROWID`, clustered on `lookup_key`.

| Column | Content |
|---|---|
| `lookup_key BLOB PRIMARY KEY` | The key's identity: optional namespace prefix, type tag, key bytes |
| `namespace TEXT` | The store's namespace, `''` when none |
| `key_format TEXT` | `int`, `float`, `str`, `bytes` or `pickle` |
| `key_payload BLOB` | The key bytes: decimal text, UTF-8 text, raw bytes or a pickle |
| `key_int`, `key_real`, `key_text`, `key_blob` | The key in its native SQLite type. One is filled for a sortable key, none for a pickled key. Used for ordering and ranges. |
| `value_format TEXT` | `json`, `pickle` or `custom` |
| `value_payload BLOB` | The serialized value |
| `expires_at REAL` | Unix time of expiry, `NULL` for no expiry |

There is one index on `namespace` and four partial indexes on
`(namespace, key_<type>) WHERE key_<type> IS NOT NULL`.

Stores constructed with the same `table_name` and different `namespace`
values share the table. Each one reads, counts and clears only its own rows;
`drop_table()` drops the table for all of them.

### Key encoding and ordering

`lookup_key` is `<format>:<payload>`, preceded by `ns:<namespace>` and a NUL
byte when the store has a namespace: the string key `theme` in namespace `app`
is `b'ns:app\x00str:theme'`.

| | Typed store (`enforce_key_type=True`, the default) | Flexible store (`enforce_key_type=False`) |
|---|---|---|
| Accepted keys | Exactly `int`, `float`, `str` or `bytes` (not `bool`), and one type per store | Any hashable key; other types are pickled |
| Key type | `key_type`, else the type of the rows already stored, else fixed by the first write, including a write made later by another store object or process. Another type raises `TypeError`. | Not checked |
| Identity | The Python value; `-0.0` is stored as `0.0` | The encoded form: `1`, `1.0` and `True` are three keys |
| Order | The typed column: numbers numerically, `str` in code-point order (`"B"` before `"a"`), `bytes` bytewise | Byte order of `lookup_key`, so keys group by type tag |
| Ranges and slices | `key >= start AND key < stop` on the typed column, answered by its partial index | `TypeError` |

`int` keys must fit in 64 bits, `float` keys must be finite and `str` keys must
be valid Unicode; otherwise `ValueError`.

`keys()`, `values()`, `items()` and iteration return lists in key order,
loaded in one statement. Iterating a store iterates a snapshot of its keys.
`prefix()` and its variants are range scans on `key_text`; `scan()` is a
`GLOB` on `key_text`.

### Serializers

The format is recorded per row in `value_format`, so one table can hold rows
written with different serializers.

| `serializer` | Writes | Reads |
|---|---|---|
| `"auto"` (default) | Compact JSON when the value survives a JSON round trip with the same types at every level, otherwise pickle. A tuple, a set, NaN or a dict with non-string keys is pickled. | JSON and pickle |
| `"json"` | JSON only; `TypeError` for a value that does not round-trip | JSON only; `ValueError` for a pickled value or key |
| `"pickle"` | Always pickle | JSON and pickle |
| `(dumps, loads)` | `dumps(value)`, which must return bytes; stored as `custom` | JSON, pickle and `custom` |

`set()` and `set_many()` accept a per-call `serializer`. A JSON-only store
accepts no other.

!!! warning
    Reading a pickled value or key unpickles it, which can execute code. Use
    stores with the `auto` or `pickle` serializer only on database files you
    control, or pass `serializer="json"`.

### TTL handling

`set(key, value, ttl=seconds)` stores `expires_at = time.time() + ttl`,
computed in Python from the wall clock. There is no background thread:

- **Every read filters on `expires_at`**, so an expired entry is invisible at
  once to lookups, `len()`, iteration, ranges and `stats()["active_keys"]`.
- **The row is removed later**: when a single-key read (`get()`, `[]`, `in`,
  `ttl()`, a `memoize()` lookup) finds it expired and deletes it; by
  `purge_expired()`; or when the key is written or deleted. The cleanup in a
  read is a write statement that never waits: while another thread, task or
  process is writing, the read leaves the row for a later read or
  `purge_expired()` and still reports the key as missing.
- **Writing a key replaces its expiry.** `set()` without `ttl` makes the key
  permanent, and so do `update()` and a successful `compare_and_swap()`
  without `ttl`. `increment()` and `setdefault()` on an existing key keep its
  expiry; `expire()` and `persist()` change only the expiry.

A store that is written often but rarely read by key should call
`purge_expired()` periodically.

`ttl` must be a finite number of seconds; anything else, including an integer
too large for a float, raises `ValueError`.

### Atomic operations

| Operations | How they are atomic |
|---|---|
| `set()`, `clear()`, `expire()`, `persist()`, `purge_expired()` | One statement. `set()` is `INSERT ... ON CONFLICT(lookup_key) DO UPDATE`. |
| `set_many()`, `update()` | One `executemany()` transaction: all pairs or none |
| `delete()`, `pop()`, `popitem()`, `setdefault()`, `increment()`, `compare_and_swap()`, `delete_many()` | A `Database.transaction()` block around the read and the write |

A root block is an `IMMEDIATE` transaction, so the write lock is held before
the value is read and no other writer can come between the read and the
write. `increment()` called from several threads or processes loses no update.
Inside your own transaction these operations are savepoints and roll back
with it.

`memoize()` is a `get()` followed by a `set()`, not a transaction: two
concurrent callers can both compute the value.

```python
from obele import Database, KVStore

Database.configure(":memory:")

store = KVStore("settings", namespace="app")
store["theme"] = "dark"
store.set("visits", 41, ttl=3600)
store["seen"] = {1, 2}  # a set is not JSON: the "auto" serializer pickles it
print(store.increment("visits"), store.ttl("visits") > 3590)

sql = "SELECT lookup_key, namespace, key_format, key_text, value_format, value_payload, expires_at FROM settings ORDER BY key_text"
for row in Database.fetchall(sql):
    payload = row["value_payload"] if row["value_format"] == "json" else "<pickle bytes>"
    print(row["lookup_key"], row["namespace"], row["key_format"], row["key_text"], row["value_format"], payload, row["expires_at"] is not None)

print(store.keys(), store.key_type.__name__)
print(store.compare_and_swap("theme", "dark", "light"), store.compare_and_swap("theme", "dark", "blue"))

numbers = KVStore("numbers", key_type=int)
numbers.set_many({10: "ten", 2: "two", 33: "thirty-three"})
print(numbers.keys(), numbers[2:20])
```

```text
42 True
b'ns:app\x00str:seen' app str seen pickle <pickle bytes> False
b'ns:app\x00str:theme' app str theme json b'"dark"' False
b'ns:app\x00str:visits' app str visits json b'42' True
['seen', 'theme', 'visits'] str
True False
[2, 10, 33] {2: 'two', 10: 'ten'}
```

## Migrations

obele has no migration files and no version table. `Model.migrate()` compares
the table in the database with the model and changes the table to match. It is
idempotent, so it can run at every start-up.

### `Model.migrate()`

`migrate(*, rename_fields=None, create_if_missing=True)` works in this order:

1. **Read the stored `CREATE TABLE` statement.** If the table does not exist,
   call `create_table()` and stop, or raise `MigrationError` when
   `create_if_missing=False`. Table and column names are matched without
   regard to letter case, as in SQLite.
2. **Check `rename_fields`**, a `{field name or new column: old column}` map.
   An unknown field or an invalid column name raises `MigrationError`.
3. **Compare.** If the stored column and constraint list equals the one the
   model generates, only the indexes are synchronized, in one transaction
   block: indexes named `idx_<table>_...` that the model no longer declares
   are dropped and missing ones are created. Indexes with other names are
   yours and are left alone.
4. **Otherwise rebuild the table** in one root transaction opened with
   [`foreign_keys=False`](#suspending-foreign-keys-foreign_keysfalse), so that
   dropping the old table neither cascades to nor fails on the rows that
   reference it:
    1. Read the stored definition again. The first read was made before the
       write lock was held, and another process may have migrated the table
       in between; if it now matches, synchronize the indexes and stop.
    2. Plan the copy, column by column (see the table below).
    3. Create `<table>__new` from the model, copy with one
       `INSERT INTO <table>__new (...) SELECT ... FROM <table>`, drop the old
       table, and rename the new one.
    4. Create the model's indexes, then execute again the stored SQL of every
       other index and trigger the old table had (a search index's triggers,
       for example). One that no longer fits the table is skipped with a
       warning on the `obele` logger. A view that no longer compiles is also
       reported with a warning.
    5. Run `PRAGMA foreign_key_check` on the table and on every table that
       references it. A violation raises `MigrationError`.

| Model column | Value in the rebuilt table |
|---|---|
| Exists in the old table | Copied. SQLite converts the value to the new column type where it can. |
| Listed in `rename_fields` | Copied from the old column. If the old column is gone and the new one exists, the rename is taken as already applied. If neither exists: `MigrationError`. |
| New, with a constant `default` | The default, validated and converted once |
| New, with a callable `default` | The callable is run once per copied row, so `uuid.uuid4` gives each row its own value |
| New, with `db_default`, or nullable without a default | Left to the database: the `DEFAULT` expression, or `NULL` |
| New, non-nullable, no default | `MigrationError` |

A column of the old table that no field maps to is not copied: its data is
lost.

!!! warning
    A renamed field without a `rename_fields` entry is a dropped column plus a
    new column. The old column's data is discarded and cannot be recovered by
    running `migrate()` again with the entry.

Failure and concurrency behavior:

- **A failed migration changes nothing.** Any `DatabaseError` raised on the
  way, including an `IntegrityError` from rows that violate a new `NOT NULL`,
  `UNIQUE` or `CHECK` constraint, rolls the transaction back and is raised
  again as `MigrationError` with the original error as `__cause__`.
- **Several processes may migrate the same table at start-up.** The rebuild
  is planned after the write lock is taken, so the process that loses the
  race finds the table already migrated and only synchronizes the indexes.
- **Inside your own transaction** the rebuild is a savepoint and cannot
  suspend foreign keys. If foreign keys are enforced and any table references
  the one being rebuilt, `migrate()` raises `MigrationError` before changing
  anything. Call it outside the transaction.
- The rebuild holds the write lock while it copies the whole table. Other
  writers wait, as described under
  [Concurrency guarantees and their limits](#concurrency-guarantees-and-their-limits).

### The `obele-orm` command

`obele-orm migrate` (or `python -m obele.orm migrate`) calls `Model.migrate()`
for a set of models; the [CLI reference](cli.md) describes its options. The
order of its steps explains its behavior:

1. Reject an empty `--database` value, then call `Database.configure()` with
   `--database` and the `--pragma` values. This happens before any module is
   imported, so database work that a module does at import time, such as
   creating a module-level `KVStore`, goes to the target database.
2. Import each `--module` and collect the models defined in it (not the ones
   it imports), add each `--model`, and order the models so that foreign-key
   targets come first.
3. Check every `--rename MODEL.FIELD=OLD_COLUMN` against the collected
   models, before any table is touched.
4. Configure the database again, in case a module configured one of its own,
   and migrate the models one by one inside one
   `Database.transaction(foreign_keys=False)`; each rebuild is a savepoint in
   it. A rebuild that would drop columns needs `--allow-drop`.
5. Print one line per model (`created`, `rebuilt`, `up to date`) after the
   transaction has committed, and close all connections, also after a
   failure.

The command is atomic across models: when a model fails, the whole
transaction rolls back and no table is changed. Models that already match are
left as they are when you run the command again.

The exit status is 0 on success, 2 for a problem with the arguments (an empty
`--database`, no `--module` or `--model`, a module that cannot be imported, a
bad `--rename`) and 1 for an obele error such as `MigrationError`.

`obele-orm list-models` only imports, orders and prints the models. It takes
no `--database`, so a module that uses the database at import time uses the
default one.

## Error translation and the exception hierarchy

```text
ORMError
    FieldValidationError
    RecordNotFoundError
    MultipleResultsError
    DatabaseError
        IntegrityError
    MigrationError
    ConfigurationError    (also a subclass of ValueError)
```

The statements obele executes, including `BEGIN`, `COMMIT` and the savepoint
statements, run inside one translator:

| Raised by `sqlite3` | Raised by obele |
|---|---|
| `sqlite3.IntegrityError` | `IntegrityError` |
| Any other `sqlite3.Error` (`OperationalError`, `ProgrammingError`, ...) | `DatabaseError` |
| Anything else | Passed through unchanged |

The message is SQLite's message and the original exception is available as
`__cause__`. Two exceptions raised by parameter binding are not `sqlite3`
errors and reach you unchanged: `OverflowError` for an integer beyond 64 bits
and `UnicodeEncodeError` for a string with a lone surrogate.

| Exception | Raised when |
|---|---|
| `FieldValidationError` | A value cannot be converted on assignment, or fails validation on save; `bulk_create()` reports all failures at once. Also for a stored value that cannot be decoded and for a string foreign-key target that is not registered. |
| `RecordNotFoundError` | `get()` or `get_by_pk()` matches no row; `refresh()`, `delete()` or a reverse relation is used on an unsaved instance; `save()` has changes to write and the row no longer exists |
| `MultipleResultsError` | `get()` matches more than one row |
| `IntegrityError` | A `UNIQUE`, `NOT NULL`, `CHECK` or `FOREIGN KEY` constraint fails, at the statement or at `COMMIT` |
| `DatabaseError` | Any other SQLite failure: a syntax error, a missing table, `database is locked`, a file that cannot be opened, an invalid FTS5 query. Also obele's own transaction rules, such as `vacuum()`, `backup()` or `using()` inside a transaction, a statement sent to a transaction that has already ended, or savepoints released out of order. |
| `MigrationError` | `migrate()` cannot proceed or fails; see [Migrations](#migrations) |
| `ConfigurationError` | `configure()` or `using()` receives an unacceptable PRAGMA |

Mistakes in how the API is called raise built-in exceptions when the call is
made, before any SQL is sent: `ValueError` for an unknown field or lookup, an
invalid identifier or an out-of-range argument, and `TypeError` for an
argument of the wrong type. `KVStore` follows the mapping protocol and raises
`KeyError` for a missing key.

What a failed statement leaves behind depends on where it ran. In autocommit
it has no effect. Inside a transaction, see
[Commit and rollback rules](#commit-and-rollback-rules).
