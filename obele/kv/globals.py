"""Global singleton key-value store.

The `KV` class provides a convenient, process-wide singleton wrapper
around `KVStore`.  The first instantiation creates
the underlying store; subsequent instantiations return the **same** instance
(any constructor arguments are silently ignored).  Call `KV.reset` to
discard the current instance so that the next `KV(...)` call creates a fresh
one.

Usage:

    from obele.kv import KV

    # First call - creates the store
    kv = KV("app_settings", key_type=str)
    kv["theme"] = "dark"

    # Subsequent calls - same instance, args ignored
    kv2 = KV("ignored_table_name")
    assert kv2["theme"] == "dark"
    assert kv is kv2

    # Reset to allow re-creation
    KV.reset()
    kv3 = KV("new_table")   # fresh store
"""

from __future__ import annotations

import threading
from typing import Any

from .store import KVStore, SerializerMode, _Dumps, _Loads


class KV(KVStore):
	"""Singleton `KVStore` subclass.

	The first `KV(...)` call creates the global instance using the
	supplied arguments.  Every subsequent call returns that same instance,
	ignoring any new arguments, until `reset` is called.

	Inherits the full `KVStore` API - dict access, slicing,
	multi-key queries, range queries, async methods, etc.
	"""

	_instance: KV | None = None
	_lock: threading.Lock = threading.Lock()

	def __new__(
		cls,
		table_name: str = "kv_default",
		*,
		key_type: type[Any] | None = None,
		enforce_key_type: bool = True,
		serializer: SerializerMode | tuple[_Dumps, _Loads] = "auto",
		namespace: str | None = None,
	) -> KV:
		"""Return the process-wide singleton, creating and initializing it on the first call.

		The instance is fully initialized before it is published, so no caller can observe
		or re-initialize a half-built store.  Initialization (which creates the table under
		the database write lock) runs outside the class lock: holding both could deadlock
		with a thread that is inside `Database.transaction()` and calls `KV(...)`.  When
		first calls race, the first to finish is published and the others' stores are
		discarded; later arguments are ignored.
		"""
		instance = cls._instance
		if instance is not None:  # fast path, no lock
			return instance
		created = super().__new__(cls)
		KVStore.__init__(
			created, table_name, key_type=key_type, enforce_key_type=enforce_key_type, serializer=serializer, namespace=namespace
		)
		with cls._lock:
			if cls._instance is None:
				cls._instance = created
			return cls._instance

	def __init__(self, *args: Any, **kwargs: Any) -> None:
		"""Do nothing: the singleton is initialized exactly once, inside `__new__`."""

	@classmethod
	def reset(cls) -> None:
		"""Discard the current singleton instance.

		The next `KV(...)` call will create a brand-new `KVStore`
		with whatever arguments are provided.
		"""
		with cls._lock:
			cls._instance = None

	def __repr__(self) -> str:
		"""Return a debug representation including the current size."""
		return (
			f"<KV table={self._table!r} namespace={self._namespace!r} size={len(self)} "
			f"key_type={self._resolved_key_type.__name__ if self._resolved_key_type else 'unset'} "
			f"enforce={self._enforce}>"
		)
