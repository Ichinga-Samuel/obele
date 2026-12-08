# Signals, relationships, and errors

## Reverse relationship objects

A `ForeignKeyField` installs a descriptor on the model it references. The
descriptor is named by the field's `related_name`, or `<model>_set` (the
lower-cased name of the referencing class) when none is given. Reading it on
an instance returns a manager that is already filtered to the rows pointing
at that instance, for example `author.posts`. Applications normally meet
these two classes only through that attribute.

Two foreign keys from one model to the same target need distinct
`related_name` values; declaring them with the same accessor name raises
`ValueError` when the class is defined. A subclass of the referenced model
that has its own table does not inherit the accessor: reading it there raises
`AttributeError`. A subclass that keeps the parent's `table_name` still has
it.

::: obele.ReverseRelationDescriptor

::: obele.ReverseRelationManager

## Signals

A signal calls its connected receivers synchronously, in the thread that
triggered it. A receiver is called as `receiver(sender, **kwargs)`, where
`sender` is the model class. A coroutine function (`async def`) receiver is
run to completion before the next receiver: on the event loop that awaited
the model's async method, or with `asyncio.run()` under the sync methods (see
the user guide's [signals](../user_guide.md#async-def-receivers) section).

| Signal | Sent by | Keyword arguments |
| --- | --- | --- |
| `pre_save` | `save()`, before the row is written | `instance`, `created` |
| `pre_create` | `save()` of a new row, after `pre_save` | `instance` |
| `post_save` | `save()`, after the row is written | `instance`, `created` |
| `post_create` | `save()` of a new row, after `post_save` | `instance` |
| `pre_delete` | `delete()`, before the row is removed | `instance` |
| `post_delete` | `delete()`, after the row is removed | `instance` |

`Model.create()` and the other methods that save an instance send the save
signals. `bulk_create()`, `QuerySet.update()`, and `QuerySet.delete()` write
directly in SQL and send no signals. On a model with `SoftDeleteMixin`,
`delete()` updates the row, so it sends the save signals; `hard_delete()` sends
the delete signals.

::: obele.Signal

::: obele.receiver

### Built-in signals

::: obele.pre_save

::: obele.post_save

::: obele.pre_create

::: obele.post_create

::: obele.pre_delete

::: obele.post_delete

## Exceptions

Every exception obele defines derives from `ORMError`. `IntegrityError` is a
`DatabaseError`, so you can catch constraint violations on their own or
together with other SQLite failures. `ConfigurationError` is also a
`ValueError`.

::: obele.ORMError

::: obele.FieldValidationError

::: obele.RecordNotFoundError

::: obele.MultipleResultsError

::: obele.DatabaseError

::: obele.IntegrityError

::: obele.MigrationError

::: obele.ConfigurationError
