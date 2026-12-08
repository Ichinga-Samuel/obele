# Key-value store

`KVStore` is a persistent `MutableMapping` stored in one table of the active
database (see [`Database`](orm.md#database)). Besides the dictionary
interface it has per-key TTL, namespaces, typed keys, selectable serializers,
atomic operations, batch operations, and prefix, range, and scan queries.
Methods that touch the database have async twins with an `a` prefix.

::: obele.KVStore

`KV` is a singleton subclass of `KVStore`: the first `KV(...)` call creates the
shared instance, and later calls return it. The instance stays bound to the
database it was created on; call `KV.reset()` after `Database.configure()`
switches to another database.

::: obele.KV
