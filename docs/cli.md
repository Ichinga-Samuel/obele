# Migration CLI

obele installs a console script, `obele-orm`, that brings the tables of a
SQLite database in line with your model classes. The module form
`python -m obele.orm` is identical; use it when the script is not on `PATH`.

The CLI does **schema synchronization**. It compares each model with the table
stored in the database and creates or rebuilds the table so that it matches.
It is not a versioned migration framework: it writes no migration files, keeps
no history table, cannot run data migrations, and cannot roll a schema back.
The same operation is available from Python as `Model.migrate()` (see the
[ORM API](api/orm.md)).

## Commands

```text
$ obele-orm --help
usage: obele-orm [-h] {migrate,list-models} ...

SQLite schema-sync tooling for obele.orm models.

positional arguments:
  {migrate,list-models}
    migrate             Schema-sync all discovered models into the target
                        SQLite database
    list-models         List models discovered from the provided module and
                        model selectors

options:
  -h, --help            show this help message and exit
```

The examples on this page use this `shop/models.py`, run from the directory
that contains the `shop` package:

```python
from obele import ForeignKeyField, IntegerField, Model, TextField


class Customer(Model):
    table_name = "customers"
    name = TextField()
    email = TextField(unique=True)


class Order(Model):
    table_name = "orders"
    customer = ForeignKeyField(to=Customer, related_name="orders")
    total_cents = IntegerField(default=0)
```

## How models are discovered

Both commands take the same two selectors. Each may be repeated, and the two
may be combined. At least one is required.

- `--module MODULE` imports the module and selects every `Model` subclass
  **declared in that module**. Models that the module merely imports from
  elsewhere are not selected. The name must be absolute (`shop.models`, not
  `.models`).
- `--model MODEL` selects one class. Both `package.module:ClassName` and
  `package.module.ClassName` are accepted.

The current working directory is added to the import path, so
`--module shop.models` works from the project root with both `obele-orm` and
`python -m obele.orm`.

Importing a module runs its top-level code, including any database work it
does, such as creating a module-level `KVStore`. `migrate` imports the
modules with the `--database` target bound, so that work happens in the
target database. `list-models` has no `--database` option; see the warning
under [`list-models`](#list-models).

A class selected more than once is used once. The selected models are then
ordered so that a foreign-key target comes before the models that reference
it, whatever order you named them in.

### `list-models`

```text
$ obele-orm list-models --help
usage: obele-orm list-models [-h] [--module MODULE] [--model MODEL]

options:
  -h, --help       show this help message and exit
  --module MODULE  Import a module and discover Model subclasses declared in
                   it
  --model MODEL    Explicit model path in package.module:ClassName format
```

`list-models` prints one line per selected model, as
`module:ClassName [table_name]`, in the order `migrate` would process them.
The command itself runs no SQL. Use it to check a selection before migrating.

```text
$ obele-orm list-models --module shop.models
shop.models:Customer [customers]
shop.models:Order [orders]

$ obele-orm list-models --model shop.models:Order --model shop.models.Customer
shop.models:Customer [customers]
shop.models:Order [orders]
```

!!! warning
    `list-models` imports your modules with the default database active: the
    path in `OBELE_DATABASE`, or `obele.db` in the current directory. A module
    that uses the database while it is imported (a module-level `KVStore`, for
    example) therefore creates or writes that file, even though the command
    only lists models.

## `migrate`

```text
$ obele-orm migrate --help
usage: obele-orm migrate [-h] --database DATABASE [--pragma KEY=VALUE]
                         [--module MODULE] [--model MODEL]
                         [--rename MODEL.FIELD=OLD_COLUMN]
                         [--no-create-if-missing] [--allow-drop] [--quiet]

options:
  -h, --help            show this help message and exit
  --database DATABASE   SQLite database path
  --pragma KEY=VALUE    Additional SQLite pragmas to apply before running the
                        command
  --module MODULE       Import a module and discover Model subclasses declared
                        in it
  --model MODEL         Explicit model path in package.module:ClassName format
  --rename MODEL.FIELD=OLD_COLUMN
                        Map a new field name to an old column name during
                        migration
  --no-create-if-missing
                        Fail instead of creating a missing table
  --allow-drop          Let a rebuild drop stored columns that no field maps
                        to (by default such a migration fails and changes
                        nothing)
  --quiet               Suppress per-model progress output
```

`migrate` configures the database, migrates every selected model in
dependency order inside one transaction, prints one line per model once that
transaction has committed (`created`, `rebuilt` or `up to date`), and closes
the database. If any model fails, every table is left as it was.

```text
$ obele-orm migrate --database shop.db --module shop.models
created shop.models:Customer [customers]
created shop.models:Order [orders]
```

The first run creates both tables:

```sql
CREATE TABLE customers (name TEXT NOT NULL, email TEXT NOT NULL UNIQUE, id INTEGER PRIMARY KEY)
CREATE TABLE orders (customer INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE, total_cents INTEGER NOT NULL DEFAULT 0, id INTEGER PRIMARY KEY)
```

Running the same command again is safe. A table whose stored definition
already matches the model is not rebuilt; only the model's indexes are
synchronized, and its line says `up to date`.

### Choosing the database

`--database` is required. The CLI does not fall back to anything else, and an
empty or blank value is rejected with exit status 2 (`--database must not be
empty`), so an unset shell variable in `--database "$DB_PATH"` cannot send the
migration to a temporary database.

!!! note
    In Python code, `Database` uses the path in the `OBELE_DATABASE`
    environment variable when it is set and non-empty, and `obele.db` in the
    current directory otherwise. `obele-orm migrate` does **not** read that
    variable and has no default: omitting `--database` exits with status 2. To
    migrate the database your application uses, pass its path explicitly, for
    example `--database "$OBELE_DATABASE"` or `--database obele.db`.

The value is passed to `Database.configure()` unchanged, so anything
`Database.configure()` accepts as a path works here. If the file does not
exist, SQLite creates it when the first statement runs, even when the command
then fails with exit status 1. A command rejected with exit status 2 runs no
statement of its own and creates no file, unless a module it imported used
the database while it was imported.

`--pragma KEY=VALUE` sets additional PRAGMAs on the connection and may be
repeated. The value is read as a boolean (`true`/`false`, any case), `null`,
an integer, a float, or otherwise a string. The PRAGMAs are applied after
obele's own connection settings (WAL journal mode, `foreign_keys=ON`,
`busy_timeout=5000`, and others), so they can override them.

```text
$ obele-orm migrate --database shop.db --model shop.models:Customer --pragma cache_size=-16000 --pragma synchronous=FULL
up to date shop.models:Customer [customers]
```

### What happens to each table

For each model, in order:

1. **The table does not exist.** It is created, with its indexes. With
   `--no-create-if-missing` this is an error instead.
2. **The table exists and its definition matches the model.** The table is
   left alone. Indexes the model declares are created, and indexes named
   `idx_<table>_...` that the model no longer declares are dropped.
3. **The table exists and differs.** The table is rebuilt in one transaction,
   following SQLite's documented procedure: a new table is created from the
   model, rows are copied into it, the old table is dropped, and the new one
   takes its name. Foreign-key enforcement is suspended for the duration, so
   rows in tables that reference this one are neither deleted by `ON DELETE
   CASCADE` nor re-pointed.

During a rebuild, columns are carried over **by name**. Table and column
names are compared without regard to letter case, as SQLite compares them:

- A column whose name matches a field's column is copied.
- A column that no field declares any more (directly or through `--rename`)
  is dropped, along with its data, only with `--allow-drop`. Without it the
  run fails with exit status 1, names the columns, and changes no table. With
  it, the model's line lists them: `rebuilt shop.models:Customer [customers]
  (dropped column(s): phone)`.
- A new column is filled from the field's Python `default` (a callable
  default is called once per existing row), or left to the database when the
  field has a `db_default`, is nullable, or is the primary key.
- A new column that is required and has no default is refused.
- Changed column types and constraints take effect because the table is
  recreated; existing values are copied as they are, and the rebuild fails if
  they violate a new constraint.

Indexes and triggers that you created yourself on the table (including the
triggers of a `SearchIndex`) are recreated after the rebuild.

Several processes may run the same `migrate` at once, for example when every
worker migrates at start-up. Each rebuild is planned after the write lock has
been taken, so a process that had to wait finds the table already in sync and
leaves it alone.

### Renaming a column

Because columns are matched by name, a renamed field looks like one dropped
column plus one new column. Tell `migrate` where the data comes from with
`--rename`:

```text
--rename MODEL.FIELD=OLD_COLUMN
```

- `MODEL` is the class name (`Customer`), or a qualified reference
  (`shop.models:Customer` or `shop.models.Customer`) when two selected models
  share a class name. It must be one of the selected models.
- `FIELD` is the field's **new** attribute name on the model.
- `OLD_COLUMN` is the column's **current** name in the database.

The option may be repeated. All rename options are checked before any table is
touched.

Suppose `Customer.name` becomes `full_name`, `Customer` gains a nullable
`phone`, and `Order` gains `currency = TextField(default="USD")`:

```python
class Customer(Model):
    table_name = "customers"
    full_name = TextField()  # was: name
    email = TextField(unique=True)
    phone = TextField(nullable=True)  # new


class Order(Model):
    table_name = "orders"
    customer = ForeignKeyField(to=Customer, related_name="orders")
    total_cents = IntegerField(default=0)
    currency = TextField(default="USD")  # new
```

Without `--rename`, `full_name` is a new required column with no default, and
the command refuses to guess:

```text
$ obele-orm migrate --database shop.db --module shop.models
obele-orm: error: shop.models:Customer: Cannot migrate Customer: new non-nullable column 'full_name' has no default (all tables were left unchanged)
```

With it, the existing data moves to the new column:

```text
$ obele-orm migrate --database shop.db --module shop.models --rename Customer.full_name=name
rebuilt shop.models:Customer [customers]
rebuilt shop.models:Order [orders]
```

The database before, with one customer and one order:

```text
customers ['name', 'email', 'id'] [('Ada Lovelace', 'ada@example.com', 1)]
orders ['customer', 'total_cents', 'id'] [(1, 1250, 1)]
```

and after:

```text
customers ['full_name', 'email', 'phone', 'id'] [('Ada Lovelace', 'ada@example.com', None, 1)]
orders ['customer', 'total_cents', 'currency', 'id'] [(1, 1250, 'USD', 1)]
```

Repeating the command with the same `--rename` after the rename has been
applied succeeds and changes nothing, so a deployment script can keep the
option until every database has been migrated.

A forgotten `--rename` cannot lose data: the old column would be dropped, so
`migrate` refuses (exit status 1, no table changed) unless you pass
`--allow-drop`. After `Customer` loses its `phone` field:

```text
$ obele-orm migrate --database shop.db --module shop.models
obele-orm: error: shop.models:Customer: Migration of 'customers' would drop column(s) phone and their data; map them to fields with rename_fields, or pass allow_drop=True (CLI: --allow-drop) to drop them (all tables were left unchanged)
```

### Other options

With `--no-create-if-missing`, a selected model without a table is an error
instead of being created:

```text
$ obele-orm migrate --database other.db --module shop.models --no-create-if-missing
obele-orm: error: shop.models:Customer: Table 'customers' does not exist (all tables were left unchanged)
```

`--allow-drop` lets a rebuild drop stored columns that no field maps to, with
their data; the model's line lists them.

`--quiet` suppresses the per-model lines. Errors and warnings are still
printed.

## Safety rules

`migrate` refuses to proceed, with exit status 1 and every table unchanged, when:

- a rebuild would drop a stored column that no field maps to, and
  `--allow-drop` was not given;
- a new column is required (`NOT NULL`) and has neither a default nor a
  `--rename` source;
- a `--rename` source column does not exist in a table that has to be rebuilt;
- existing rows violate the new schema (for example `NULL` values in a column
  that is now required, or duplicates under a new `UNIQUE` constraint);
- the rebuild would leave rows that violate a foreign key, in the rebuilt
  table or in any table that references it;
- a table named `<table>__new` already exists (the rebuild needs that name);
- the table does not exist and `--no-create-if-missing` was given.

All selected models are migrated in one transaction, so the run is atomic: if
any model fails, the tables migrated before it in the same run are rolled back
too. Here `Customer` lost a field (allowed with `--allow-drop`) and `Order`
gained a required one:

```text
$ obele-orm migrate --database shop.db --module shop.models --allow-drop
obele-orm: error: shop.models:Order: Cannot migrate Order: new non-nullable column 'reference' has no default (all tables were left unchanged)
```

Fix the model (or add a default) and run the command again.

Things `migrate` does without asking:

- **It can break views.** A view that names a column that was dropped or
  renamed stops working. `migrate` reports each such view on standard error
  and continues:

    ```text
    $ obele-orm migrate --database shop.db --module shop.models --rename Customer.display_name=full_name
    migrate(): view 'customer_names' no longer works after rebuilding 'customers' (no such column: full_name); recreate it
    rebuilt shop.models:Customer [customers]
    up to date shop.models:Order [orders]
    ```

    A custom index or trigger that no longer fits the rebuilt table is
    reported the same way and is not recreated.

- **It only looks at selected models.** Tables without a selected model are
  never touched, and never dropped. Removing a model class does not remove
  its table.

!!! warning
    Back up the database before migrating data you cannot afford to lose, and
    run the migration against a copy first. Stop application processes that
    write to the database: a rebuild holds the write lock for as long as the
    copy takes.

## Exit status

| Status | Meaning |
| --- | --- |
| `0` | Every selected model was listed or migrated. |
| `1` | A migration or database error (`ORMError`). The message is printed to standard error as `obele-orm: error: ...`. |
| `2` | The command line was wrong: a missing or malformed option, an empty `--database`, a module that cannot be imported, a selector that is not a `Model` subclass, an unknown model or field in `--rename`, or an invalid `--pragma`. A usage line and the message are printed to standard error. No table has been migrated, and the global database of the calling process has not been reconfigured. |

Examples of status 2:

```text
$ obele-orm migrate --module shop.models
usage: obele-orm migrate [-h] --database DATABASE [--pragma KEY=VALUE]
                         [--module MODULE] [--model MODEL]
                         [--rename MODEL.FIELD=OLD_COLUMN]
                         [--no-create-if-missing] [--quiet]
obele-orm migrate: error: the following arguments are required: --database

$ obele-orm list-models
usage: obele-orm [-h] {migrate,list-models} ...
obele-orm: error: At least one --module or --model argument is required

$ obele-orm list-models --module shop.missing
usage: obele-orm [-h] {migrate,list-models} ...
obele-orm: error: Could not import module 'shop.missing': No module named 'shop.missing'

$ obele-orm migrate --database shop.db --module shop.models --rename Customer.nickname=name
usage: obele-orm [-h] {migrate,list-models} ...
obele-orm: error: Unknown field 'nickname' for model shop.models:Customer

$ obele-orm migrate --database "" --module shop.models
usage: obele-orm [-h] {migrate,list-models} ...
obele-orm: error: --database must not be empty
```

A module that raises `ImportError` or `ValueError` while it is imported is
reported with its name and exits with status 2. An invalid model definition
raises `ValueError`; here `app/bad.py` declares two foreign keys to the same
model without distinct `related_name` values:

```text
$ obele-orm list-models --module app.bad
usage: obele-orm [-h] {migrate,list-models} ...
obele-orm: error: Could not import module 'app.bad': ValueError: Cannot register reverse relation 'book_set' on Author: already used by Book.author; give Book.editor a distinct related_name
```

Any other exception raised by a module's top-level code is not caught: Python
prints the traceback and the command exits with status 1.

## The same operation from Python

The CLI is a thin wrapper around `Model.migrate()`, which applies the rules on
this page to one model on the active database. `--rename` corresponds to the
`rename_fields` argument and `--no-create-if-missing` to
`create_if_missing=False`. A refused migration raises `MigrationError`.
`Model.amigrate()` is the async twin.

You can also run the command line itself in-process with
`obele.orm.cli.main([...])`. A `migrate` run imports the model modules inside
a `Database.using()` scope on the target, then reconfigures the global
database to the target (`Database.configure()`) and closes it when done. A
run rejected with exit status 2 (raised as `SystemExit`) leaves the caller's
database configuration and open connections untouched.

```python
from obele import Database, MigrationError, Model, TextField

Database.configure(":memory:")
Database.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
Database.execute("INSERT INTO customers (name) VALUES ('Ada Lovelace')")


class Customer(Model):
    table_name = "customers"
    full_name = TextField()  # was: name


try:
    Customer.migrate()
except MigrationError as exc:
    print("refused:", exc)

Customer.migrate(rename_fields={"full_name": "name"})
print(Customer.get(id=1).full_name)

Database.close_all()
```

Output:

```text
refused: Cannot migrate Customer: new non-nullable column 'full_name' has no default
Ada Lovelace
```

To migrate several models, call `migrate()` on each one, foreign-key targets
first.
