"""obele model base class and metaclass with sync and async APIs.

`Model` maps Python classes to SQLite tables with full CRUD support,
schema management, and query-builder integration.  Async methods are
prefixed with `a` and run the sync implementation on a worker thread,
so transactions and scoped bindings behave identically in both worlds:

    users = User.filter(age__gt=18).order_by("-name").limit(10).all()
    users = await User.filter(age__gt=18).order_by("-name").limit(10).aall()
"""

from __future__ import annotations

import contextlib
import functools
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, ClassVar

from .database import Database, athread, awrite, logger
from .exceptions import DatabaseError, FieldValidationError, MigrationError, RecordNotFoundError
from .fields import Field, ForeignKeyField, IntegerField
from .query import QuerySet, _column_index
from .signals import post_create, post_delete, post_save, pre_create, pre_delete, pre_save
from .sql import validate_identifier

# Global registry so ForeignKeyField can resolve string references lazily.
# Keyed by "module:ClassName" so same-named models in different modules coexist
# instead of silently overwriting one another.
_model_registry: dict[str, type[Model]] = {}

# Foreign keys whose reverse accessor has not been installed yet (target unresolved).
_pending_relations: list[tuple[type[Model], str, ForeignKeyField]] = []

_INIT_RESERVED = frozenset({"_persisted", "_annotations"})
_NO_PASSTHROUGH = type(None)  # hydration compares `type(raw)` only for non-NULL values, so this never matches
_LOADER_CACHE_SIZE = 64

RowLoader = Callable[[Sequence[Any]], "Model"]

# The signals `save()` sends.
_SAVE_SIGNALS = (pre_save, pre_create, post_save, post_create)


async def _awrite_saving(sender: type[Model], fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
	"""`awrite(fn, ...)` for a sync method that opens a root `Database.transaction()` and saves `sender` instances.

	When an `async def` receiver of `sender`'s save signals is connected and no transaction is open,
	`fn` runs inside an async transaction instead, where its own block becomes a savepoint: the worker
	then does not hold the process write lock, so those receivers run on this event loop (see
	`Signal.send`) rather than on a private one in the worker.  Without such a receiver nothing changes.
	"""
	if Database._txn.get() is None and any(signal._has_async_receivers(sender) for signal in _SAVE_SIGNALS):
		async with Database.transaction():
			return await awrite(fn, *args, **kwargs)
	return await awrite(fn, *args, **kwargs)


def _model_key(model_cls: type[Model]) -> str:
	"""Return the registry key for `model_cls` as `module:ClassName`."""
	return f"{model_cls.__module__}:{model_cls.__name__}"


def _lookup_model(ref: str) -> type[Model]:
	"""Resolve a string model reference against the registry.

	Accepts a bare class name (`"User"`) or a module-qualified name in
	either `"package.module:User"` or `"package.module.User"` form.

	Raises:
	    FieldValidationError: If `ref` matches no registered model, or if a
	        bare name is registered in more than one module.
	"""
	if ":" in ref:
		module_name, _, class_name = ref.partition(":")
	else:
		module_name, _, class_name = ref.rpartition(".")

	if module_name:
		model = _model_registry.get(f"{module_name}:{class_name}")
		if model is None:
			raise FieldValidationError(f"Model '{ref}' not found in registry")
		return model

	matches = [model for model in _model_registry.values() if model.__name__ == class_name]
	if not matches:
		raise FieldValidationError(f"Model '{ref}' not found in registry")
	if len(matches) > 1:
		candidates = ", ".join(sorted(_model_key(model) for model in matches))
		raise FieldValidationError(
			f"Model reference '{ref}' is ambiguous; it matches {candidates}. Use the module-qualified form, e.g. 'package.module:{class_name}'."
		)
	return matches[0]


def _table_body(create_sql: str) -> str:
	"""Return the column/constraint list of a CREATE TABLE statement (name and prefix stripped)."""
	return create_sql[create_sql.index("(") :].strip()


# QuerySet methods reachable directly on the model class (`User.filter(...)`).
_QUERYSET_PROXY = frozenset(
	"""
	filter exclude order_by limit offset distinct values values_list only defer join
	select_related prefetch_related annotate group_by having iterator aiterator
	all aall first afirst last alast get aget count acount exists aexists
	aggregate aaggregate in_bulk ain_bulk latest earliest alatest aearliest
	paginate apaginate cursor_paginate acursor_paginate as_sql explain
	""".split()
)


class ReverseRelationManager:
	"""Query helper for reverse foreign-key access.

	Supports the full QuerySet API plus `create()`.  When the owning
	instance was loaded with `prefetch_related`, `all()` and iteration
	serve the cached rows without extra queries:

	    user.posts.all()
	    user.posts.filter(published=True).count()
	    user.posts.create(title="New Post")
	"""

	__slots__ = ("instance", "related_model", "field_name", "accessor_name")

	def __init__(self, instance: Model, related_model: type[Model], field_name: str, accessor_name: str) -> None:
		"""Bind the manager to `instance` and the related model's FK field."""

		# an instant of the model that is referenced e.g. a user instance of User model
		self.instance = instance

		# the model that defined the foreign key relationship e.g. Posts defines a reference to a User model via "user"
		self.related_model = related_model

		# the field name on the related model e.g "user" in this case
		self.field_name = field_name  # FK attribute on the related model

		# name by which the instance can access child instants, e.g. posts
		self.accessor_name = accessor_name

	def __repr__(self) -> str:
		"""Return a debug representation naming the owner, related model, and pk."""
		return (
			f"<ReverseRelationManager owner={type(self.instance).__name__} "
			f"related={self.related_model.__name__} field={self.field_name!r} pk={self.instance.pk}>"
		)

	@property
	def _prefetched(self) -> list[Model] | None:
		"""The prefetched rows cached on the owning instance, or `None`."""
		return vars(self.instance).get(f"_prefetch_{self.accessor_name}")

	def _queryset(self) -> QuerySet:
		"""Build a QuerySet of related rows filtered by the owner's primary key.

		Raises:
		    RecordNotFoundError: If the owning instance has not been saved.
		"""
		pk = self.instance.pk
		if pk is None:
			raise RecordNotFoundError("Cannot use a reverse relation on an unsaved instance")
		return self.related_model.filter(**{self.field_name: pk})

	def __getattr__(self, name: str) -> Any:
		"""Delegate unknown attributes to the underlying QuerySet."""
		return getattr(self._queryset(), name)

	def all(self) -> list[Model]:
		"""Return the related rows, serving prefetched data when available."""
		cached = self._prefetched
		return list(cached) if cached is not None else self._queryset().all()

	async def aall(self) -> list[Model]:
		"""Async version of `all`."""
		cached = self._prefetched
		return list(cached) if cached is not None else await self._queryset().aall()

	def count(self) -> int:
		"""Return the number of related rows, counting prefetched data if cached."""
		cached = self._prefetched
		return len(cached) if cached is not None else self._queryset().count()

	async def acount(self) -> int:
		"""Async version of `count`."""
		cached = self._prefetched
		return len(cached) if cached is not None else await self._queryset().acount()

	def create(self, **kwargs: Any) -> Model:
		"""Create a related object with the FK pre-set to this instance."""
		kwargs[self.field_name] = self.instance
		created = self.related_model.create(**kwargs)
		vars(self.instance).pop(f"_prefetch_{self.accessor_name}", None)  # the prefetched list no longer matches the table
		return created

	async def acreate(self, **kwargs: Any) -> Model:
		"""Async version of `create`."""
		kwargs[self.field_name] = self.instance
		created = await self.related_model.acreate(**kwargs)
		vars(self.instance).pop(f"_prefetch_{self.accessor_name}", None)
		return created

	def __iter__(self):
		"""Iterate the related rows, using prefetched data when available."""
		cached = self._prefetched
		return iter(cached) if cached is not None else iter(self._queryset())

	async def __aiter__(self):
		"""Async version of `__iter__`."""
		cached = self._prefetched
		if cached is not None:
			for item in cached:
				yield item
			return
		async for item in self._queryset():
			yield item


class ReverseRelationDescriptor:
	"""Installed on the target Model; returns a bound `ReverseRelationManager`."""

	__slots__ = ("related_model", "field_name", "accessor_name")

	def __init__(self, related_model: type[Model], field_name: str, accessor_name: str) -> None:
		"""Store the related model and FK field the reverse accessor resolves to."""
		self.related_model = related_model
		self.field_name = field_name
		self.accessor_name = accessor_name

	def __get__(self, instance: Model | None, owner: type[Model]) -> Any:
		"""Return the descriptor on class access, else a bound `ReverseRelationManager`."""
		if instance is None:
			return self
		if owner.__dict__.get("_reverse_relations", {}).get(self.accessor_name) is not self:
			# `owner` is a subclass of the target. With its own table the key does not reference its rows;
			# a subclass that keeps the target's table (proxy style) holds the very rows the key references.
			target = next((k for k in owner.__mro__ if k.__dict__.get("_reverse_relations", {}).get(self.accessor_name) is self), None)
			if target is None or target.table_name.lower() != owner.table_name.lower():
				raise AttributeError(
					f"{owner.__name__!r} object has no attribute {self.accessor_name!r} "
					f"({self.related_model.__name__}.{self.field_name} references a parent model's table)"
				)
		return ReverseRelationManager(instance, self.related_model, self.field_name, self.accessor_name)


_UNSET = object()  # "attribute absent" in the install journal


def _install_reverse_relation(
	source_model: type[Model], field_name: str, field: ForeignKeyField, *, journal: list[tuple[Any, ...]] | None = None
) -> bool:
	"""Install the reverse accessor for one FK; return `False` while its target is unresolved.

	With `journal`, the target's previous accessor attribute and relation map are recorded
	before they are replaced, so the install can be undone.
	"""
	try:
		# continuing with User, Post analogy, Source model is Post, field_name is "user"
		related_model = field.related_model  # this will return User,
	except FieldValidationError:
		return False  # string reference not registered yet
	accessor_name = field.related_name or f"{source_model.__name__.lower()}_set"  # can be posts or posts_set
	reverse_relations = related_model.__dict__.get("_reverse_relations", {})
	recorded = reverse_relations.get(accessor_name)
	if recorded is not None:
		owner = recorded.related_model
		if owner is source_model or issubclass(source_model, owner):
			if recorded.field_name != field_name:
				# A second key of the same model to this target: one accessor cannot serve both.
				raise ValueError(
					f"Cannot register reverse relation '{accessor_name}' on {related_model.__name__}: "
					f"already used by {owner.__name__}.{recorded.field_name}; "
					f"give {source_model.__name__}.{field_name} a distinct related_name"
				)
			return True  # already installed, or the FK is inherited by a concrete subclass
		if _model_key(owner) != _model_key(source_model):
			raise ValueError(
				f"Cannot register reverse relation '{accessor_name}' on {related_model.__name__}: "
				f"already used by {owner.__name__}.{recorded.field_name}"
			)
		# otherwise the source model was redefined (e.g. a module reload): rebind to the current class
	else:
		existing = getattr(related_model, accessor_name, None)
		if existing is not None and not isinstance(existing, ReverseRelationDescriptor):
			raise ValueError(f"Cannot register reverse relation '{accessor_name}' on {related_model.__name__}: attribute already exists")
	if journal is not None:
		journal.append(
			(
				related_model,
				accessor_name,
				related_model.__dict__.get(accessor_name, _UNSET),
				related_model.__dict__.get("_reverse_relations", _UNSET),
			)
		)
	descriptor = ReverseRelationDescriptor(source_model, field_name, accessor_name)
	setattr(related_model, accessor_name, descriptor)
	related_model._reverse_relations = {**reverse_relations, accessor_name: descriptor}
	return True


def _register_reverse_relations(new_model: type[Model]) -> None:
	"""Queue `new_model`'s foreign keys, then install every reverse accessor that can now resolve.

	Entries whose source class has since been redefined (a newer class now owns
	its registry key, e.g. after a module reload) are discarded, and accessors
	already installed for an older version are rebound, so accessors always
	bind to the current class.  An entry that fails (an accessor conflict) is
	dropped before its error is raised, so it cannot fail later definitions.
	"""
	_pending_relations.extend((new_model, name, f) for name, f in new_model._fields.items() if isinstance(f, ForeignKeyField))
	remaining: list[tuple[type[Model], str, ForeignKeyField]] = []
	error: ValueError | None = None
	journal: list[tuple[Any, ...]] = []
	installed: list[tuple[type[Model], str, ForeignKeyField]] = []
	for entry in _pending_relations:
		if _model_registry.get(_model_key(entry[0])) is not entry[0]:
			continue
		try:
			if _install_reverse_relation(*entry, journal=journal if entry[0] is new_model else None):
				installed.append(entry)
			else:
				remaining.append(entry)
		except ValueError as exc:
			error = error or exc
			if entry[0] is not new_model and entry[2]._related_model is new_model:
				# Another model's key failed against the failing class: retry it with a corrected definition.
				entry[2]._related_model = None
				remaining.append(entry)
	if error is not None:
		# The definition fails: undo the accessors it installed on other models (restoring any
		# accessor it rebound), and re-queue other models' keys that resolved to it, so a
		# corrected definition gets their accessors and no cached target refers to this class.
		for related, accessor, previous, previous_map in reversed(journal):
			if previous is _UNSET:
				delattr(related, accessor)
			else:
				setattr(related, accessor, previous)
			if previous_map is _UNSET:
				del related._reverse_relations
			else:
				related._reverse_relations = previous_map
		for entry in installed:
			if entry[0] is not new_model and entry[2]._related_model is new_model:
				entry[2]._related_model = None
				remaining.append(entry)
	_pending_relations[:] = remaining
	if error is not None:
		raise error


class MetaModel(type):
	"""Collect `Field` descriptors and precompute per-model SQL plans."""

	def __new__(mcs, cls_name: str, bases: tuple[type, ...], namespace: dict[str, Any]) -> type:
		"""Build a model class: gather fields, resolve the PK, and precompute SQL plans."""
		fields: dict[str, Field] = {}
		is_concrete = False  # derives from a model class; only the root `Model` does not
		for base in bases:
			if hasattr(base, "_fields"):
				is_concrete = True
				for attr_name, attr_val in base._fields.items():
					fields.setdefault(attr_name, attr_val)  # fixes the field order; the MRO pass below picks the winner
			else:  # mixin bases contributing Field attributes
				for attr_name in dir(base):
					if isinstance(attr_val := getattr(base, attr_name, None), Field):
						fields.setdefault(attr_name, attr_val)
		fields.update({attr_name: attr_val for attr_name, attr_val in namespace.items() if isinstance(attr_val, Field)})

		namespace["_fields"] = fields
		namespace.setdefault("_reverse_relations", {})
		if not namespace.get("table_name"):
			namespace["table_name"] = cls_name.lower()
		validate_identifier(namespace["table_name"], kind="table name")

		cls: Any = super().__new__(mcs, cls_name, bases, namespace)

		# A name several bases declare resolves along the MRO, exactly as attribute lookup does (in a
		# diamond that is not always the first base), so `_fields` and the class's descriptors agree.
		for attr_name in fields:
			if attr_name not in namespace:
				for klass in cls.__mro__[1:]:
					if attr_name in vars(klass):
						if isinstance(attr_val := vars(klass)[attr_name], Field):
							fields[attr_name] = attr_val
						break

		primary_keys = [f for f in fields.values() if f.primary_key]
		if len(primary_keys) > 1:
			raise TypeError(f"{cls_name} declares multiple primary keys; composite primary keys are not supported")
		pk_field = primary_keys[0] if primary_keys else None
		if pk_field is None and is_concrete:
			# The class already exists, and Python calls `__set_name__` only while building a class,
			# so a plain `cls.id = IntegerField(...)` would leave the field unnamed (no attr/column name)
			# and outside `fields`. Name it and register it by hand.
			pk_field = IntegerField(primary_key=True)
			pk_field.__set_name__(cls, "id")
			fields["id"] = pk_field
			cls.id = pk_field
		columns = [field.column_name for field in fields.values()]
		if len(columns) != len(set(columns)):
			raise TypeError(f"{cls_name} maps multiple fields to the same database column")
		cls._pk_field = pk_field
		cls._pk_name = pk_field.attr_name if pk_field else "id"
		# _pk_field is a live descriptor; instance code must use these
		# plain-string ClassVars (or `type(self)._pk_field`) instead.
		cls._pk_col = pk_field.column_name if pk_field else "id"
		cls._pk_is_auto = isinstance(pk_field, IntegerField)

		if is_concrete:
			mcs._build_plans(cls)
			cls._unique_together = getattr(cls, "unique_together", [])
			cls._index_together = getattr(cls, "index_together", [])
			cls._check_constraints = getattr(cls, "check_constraints", [])
			for option_name, groups in (("unique_together", cls._unique_together), ("index_together", cls._index_together)):
				# Sorted because a set's iteration order changes between runs (string hash randomization).
				unknown = sorted({name for group in groups for name in group if name not in fields})
				if unknown:
					raise TypeError(f"{cls_name}.{option_name} references unknown field(s): {unknown!r}")

		if is_concrete:  # every class but the root `Model` (a user model may itself be named "Model")
			key = _model_key(cls)
			previous = _model_registry.get(key)
			_model_registry[key] = cls
			try:
				_register_reverse_relations(cls)
			except ValueError:
				# The definition fails: forget the class so later lookups and definitions are unaffected.
				if previous is None:
					del _model_registry[key]
				else:
					_model_registry[key] = previous
				raise
		return cls

	def __getattr__(cls, name: str) -> Any:
		"""Proxy QuerySet API names (`filter`, `all`, ...) to a fresh queryset."""
		if name in _QUERYSET_PROXY:
			return getattr(cls._queryset(), name)
		raise AttributeError(f"type object {cls.__name__!r} has no attribute {name!r}")

	@staticmethod
	def _build_plans(model_cls: type) -> None:
		"""Precompute hydration, dirty-tracking, and INSERT plans for this model."""
		fields: dict[str, Field] = model_cls._fields
		non_pk = tuple(n for n, f in fields.items() if not f.primary_key)
		model_cls._hydration = tuple((name, f.column_name, f, f.from_db, f.mutable) for name, f in fields.items())
		model_cls._dirty_plan = tuple((n, (fields[n].to_db, fields[n].from_db) if fields[n].mutable else None) for n in non_pk)
		model_cls._fk_cache_names = tuple(f.cache_attr_name for f in fields.values() if isinstance(f, ForeignKeyField))
		model_cls._non_pk_field_names = non_pk
		model_cls._all_field_names = tuple(fields)
		model_cls._returning_cols = ", ".join(f.column_name for f in fields.values())
		model_cls._loaders = {}

		def insert_sql(names: Sequence[str]) -> str:
			"""Build an `INSERT` statement for the given field `names`."""
			if not names:
				return f"INSERT INTO {model_cls.table_name} DEFAULT VALUES"
			cols = ", ".join(fields[n].column_name for n in names)
			return f"INSERT INTO {model_cls.table_name} ({cols}) VALUES ({', '.join('?' * len(names))})"

		model_cls._insert_sql = insert_sql(non_pk)
		model_cls._insert_sql_with_pk = insert_sql(model_cls._all_field_names)
		# Fields whose column DEFAULT applies when an instance never received a value (see `Model._insert`).
		model_cls._db_default_names = tuple(n for n in non_pk if fields[n].db_default is not None)
		model_cls._default_insert_plans = {}


class Model(metaclass=MetaModel):
	"""Base class for all ORM models.

	Subclass and declare `Field` class attributes to define the schema:

	    class User(Model):
	        table_name = "users"
	        name = TextField()
	        age  = IntegerField(nullable=True)

	    User.create_table()
	    alice = User.create(name="Alice", age=30)
	    alice.name = "Alicia"
	    alice.save()

	The full QuerySet API is available on the class itself
	(`User.filter(...)`, `User.order_by(...)`, `await User.aall()`).
	"""

	table_name: ClassVar[str] = ""
	unique_together: ClassVar[list[tuple[str, ...]]] = []
	index_together: ClassVar[list[tuple[str, ...]]] = []
	check_constraints: ClassVar[list[str]] = []
	_fields: ClassVar[dict[str, Field]]
	_pk_field: ClassVar[Field | None]
	_pk_name: ClassVar[str]
	_pk_col: ClassVar[str]
	_pk_is_auto: ClassVar[bool]
	_reverse_relations: ClassVar[dict[str, ReverseRelationDescriptor]]
	_hydration: ClassVar[tuple[tuple[str, str, Field, Callable[[Any], Any], bool], ...]]
	_dirty_plan: ClassVar[tuple[tuple[str, tuple[Callable[[Any], Any], Callable[[Any], Any]] | None], ...]]
	_fk_cache_names: ClassVar[tuple[str, ...]]
	_non_pk_field_names: ClassVar[tuple[str, ...]]
	_all_field_names: ClassVar[tuple[str, ...]]
	_returning_cols: ClassVar[str]
	_insert_sql: ClassVar[str]
	_insert_sql_with_pk: ClassVar[str]
	_db_default_names: ClassVar[tuple[str, ...]]
	# (auto key, absent fields) -> (INSERT ... RETURNING sql, (name, to_db) per bound value, (name, from_db) per returned column)
	_default_insert_plans: ClassVar[
		dict[
			tuple[bool, tuple[str, ...]],
			tuple[str, tuple[tuple[str, Callable[[Any], Any]], ...], tuple[tuple[str, Callable[[Any], Any]], ...]],
		]
	]
	_loaders: ClassVar[dict[tuple[Any, ...], RowLoader]]
	_unique_together: ClassVar[list[tuple[str, ...]]]
	_index_together: ClassVar[list[tuple[str, ...]]]
	_check_constraints: ClassVar[list[str]]

	def __init__(self, **kwargs: Any) -> None:
		"""Initialize field values from `kwargs`, applying defaults and snapshotting.

		Field descriptors validate and coerce assigned values.  The reserved
		keys `_persisted` and `_annotations` seed persistence state.
		"""
		fields = self._fields
		# Fast path: every key names a field.  Only otherwise are the sets built, to let the
		# reserved keys through and to report the unknown ones.
		if not kwargs.keys() <= fields.keys():
			unknown = kwargs.keys() - fields.keys() - _INIT_RESERVED
			if unknown:
				raise TypeError(f"Unexpected field(s) for {type(self).__name__}: {sorted(unknown)!r}")
		for name, field in fields.items():
			if name in kwargs:
				setattr(self, name, kwargs[name])  # descriptor validates/coerces
			elif field.has_default:
				setattr(self, name, field.get_default())
			elif field.primary_key:
				vars(self)[name] = None
		self._persisted = kwargs.get("_persisted", False)
		self._annotations: dict[str, Any] = kwargs.get("_annotations", {})
		self._snapshot: dict[str, Any] = {}
		if self._persisted:
			self._take_snapshot()

	@property
	def pk(self) -> Any:
		"""The primary-key value, whatever the PK field is named."""
		return vars(self).get(self._pk_name)

	@pk.setter
	def pk(self, value: Any) -> None:
		"""Set the primary-key value."""
		setattr(self, self._pk_name, value)

	def _pk_param(self) -> Any:
		"""The primary key serialized for use as a SQL parameter."""
		pk_field = type(self)._pk_field
		return pk_field.to_db(self.pk) if pk_field is not None else self.pk

	def _take_snapshot(self, names: Iterable[str] | None = None) -> None:
		"""Record field values (all non-PK fields, or just `names`) as the dirty-tracking baseline.

		Mutable fields (JSON, pickle) are recorded in serialized form so
		in-place changes to the Python value are detected.
		"""
		d = vars(self)
		fields = self._fields
		snapshot = {} if names is None else self._snapshot
		for name in self._non_pk_field_names if names is None else names:
			value = d.get(name)
			snapshot[name] = fields[name].to_db(value) if fields[name].mutable and value is not None else value
		self._snapshot = snapshot

	@property
	def dirty_fields(self) -> dict[str, Any]:
		"""Fields changed since the instance was loaded or last saved.

		Mutable fields compare serialized forms first; when those differ only
		because the stored encoding is not canonical (JSON spacing, pickle
		byte layout), the decoded baseline is compared with the current value.
		"""
		d = vars(self)
		if not self._persisted:
			return {name: d.get(name) for name in self._non_pk_field_names}
		snapshot = self._snapshot
		dirty: dict[str, Any] = {}
		for name, codec in self._dirty_plan:
			value = d.get(name)
			baseline = snapshot.get(name)
			if codec is None or value is None or baseline is None:
				changed = value != baseline
			else:
				dump, load = codec
				try:
					changed = dump(value) != baseline and load(baseline) != value
				except FieldValidationError:
					# The value cannot be written as is (e.g. NaN loaded from JSON an older release stored).
					# `repr` compares NaN equal to itself, so an untouched value is not dirty.
					changed = repr(load(baseline)) != repr(value)
			if changed:
				dirty[name] = value
		return dirty

	@property
	def is_dirty(self) -> bool:
		"""Whether any field has changed since the last load or save."""
		return bool(self.dirty_fields)

	def __repr__(self) -> str:
		"""Return a debug representation with the class name and primary key."""
		return f"<{type(self).__name__} pk={self.pk}>"

	def __eq__(self, other: object) -> bool:
		"""Compare by concrete model class and primary key; unsaved instances are equal only by identity."""
		if type(other) is not type(self):
			return NotImplemented
		if self.pk is None or other.pk is None:
			return self is other
		return self.pk == other.pk

	def __hash__(self) -> int:
		"""Hash by concrete model class and primary key (consistent with `__eq__`)."""
		return hash((type(self), self.pk))

	# ------------------------------------------------------------------ schema

	@classmethod
	def _create_table_sql(cls, if_not_exists: bool = True, *, name: str | None = None) -> str:
		"""Build the `CREATE TABLE` statement including unique and check constraints."""
		parts = [field.column_ddl() for field in cls._fields.values()]
		for group in cls._unique_together:
			parts.append(f"UNIQUE ({', '.join(cls._fields[f].column_name for f in group)})")
		parts.extend(f"CHECK ({expr})" for expr in cls._check_constraints)
		check = "IF NOT EXISTS " if if_not_exists else ""
		return f"CREATE TABLE {check}{name or cls.table_name} ({', '.join(parts)})"

	@classmethod
	def _index_definitions(cls) -> dict[str, str]:
		"""Return `{index_name: CREATE INDEX statement}` for indexed fields and index groups."""
		table = cls.table_name
		groups = [(f.column_name,) for f in cls._fields.values() if f.index and not f.primary_key]
		groups += [tuple(cls._fields[f].column_name for f in group) for group in cls._index_together]
		indexes: dict[str, str] = {}
		for cols in groups:
			name = f"idx_{table}_{'_'.join(cols)}"
			indexes.setdefault(name, f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({', '.join(cols)})")
		return indexes

	@classmethod
	def create_table(cls, if_not_exists: bool = True) -> None:
		"""Create the SQLite table (and declared indexes) for this model."""
		Database.execute(cls._create_table_sql(if_not_exists))
		cls._create_indexes()

	@classmethod
	def _create_indexes(cls) -> None:
		"""Create the model's indexes, refusing a name already used by another table's index.

		Raises:
		    DatabaseError: If a generated index name collides with an index on another table
		        (for example `ord.item_sku` and `ord_item.sku` both map to `idx_ord_item_sku`),
		        which `CREATE INDEX IF NOT EXISTS` would otherwise skip silently.
		"""
		for name, sql in cls._index_definitions().items():
			# SQLite names are case-insensitive, so `idx_ORD_x` and `idx_ord_x` collide.
			owner = Database.fetch_value("SELECT tbl_name FROM sqlite_master WHERE type = 'index' AND name = ? COLLATE NOCASE", [name])
			if owner is not None and owner.lower() != cls.table_name.lower():
				raise DatabaseError(f"Index name '{name}' for table '{cls.table_name}' is already used by table '{owner}'")
			Database.execute(sql)

	@classmethod
	async def acreate_table(cls, if_not_exists: bool = True) -> None:
		"""Async version of `create_table`."""
		await awrite(cls.create_table, if_not_exists)

	@classmethod
	def drop_table(cls, if_exists: bool = True) -> None:
		"""Drop the SQLite table for this model."""
		check = "IF EXISTS " if if_exists else ""
		Database.execute(f"DROP TABLE {check}{cls.table_name}")

	@classmethod
	async def adrop_table(cls, if_exists: bool = True) -> None:
		"""Async version of `drop_table`."""
		await awrite(cls.drop_table, if_exists)

	@classmethod
	def _table_exists(cls) -> bool:
		"""Return whether this model's table exists in the database."""
		# SQLite names are case-insensitive.
		return (
			Database.fetchone("SELECT name FROM sqlite_master WHERE type='table' AND name=? COLLATE NOCASE", [cls.table_name]) is not None
		)

	@classmethod
	def _migration_default_value(cls, field: Field) -> Any:
		"""Resolve the value used to backfill a newly added column during migration.

		Returns `_NOT_BACKFILLED` when the database can supply the value itself.

		Raises:
		    MigrationError: For a new non-nullable column that has no default.
		"""
		if field.db_default is not None or field.primary_key:
			return _NOT_BACKFILLED
		if field.has_default:
			return field.to_db(field.clean(field.get_default()))
		if field.nullable:
			return _NOT_BACKFILLED
		raise MigrationError(f"Cannot migrate {cls.__name__}: new non-nullable column '{field.column_name}' has no default")

	@classmethod
	def _checked_renames(cls, rename_fields: Mapping[str, str]) -> dict[str, str]:
		"""Validate a `{new_field_or_column: old_column}` rename map."""
		valid_targets = set(cls._fields) | {field.column_name for field in cls._fields.values()}
		unknown_targets = sorted(set(rename_fields).difference(valid_targets))
		if unknown_targets:
			raise MigrationError(f"Unknown migration field(s) for {cls.__name__}: {unknown_targets!r}")
		for old_column in rename_fields.values():
			try:
				validate_identifier(old_column, kind="old column name")
			except ValueError as exc:
				raise MigrationError(str(exc)) from exc
		return dict(rename_fields)

	@classmethod
	def migrate(cls, *, rename_fields: dict[str, str] | None = None, create_if_missing: bool = True, allow_drop: bool = False) -> None:
		"""Schema-sync the table with the model definition.

		When the stored table definition already matches the model, only the
		model's indexes are synchronized.  Otherwise the table is rebuilt in
		one transaction, following SQLite's documented procedure: foreign-key
		enforcement is suspended so dependent rows are neither cascaded nor
		re-pointed, data is copied into a new table, custom indexes and
		triggers (e.g. `SearchIndex` sync triggers) are recreated, and the
		result is checked with `PRAGMA foreign_key_check`.

		A rebuild never drops data silently: when stored columns would not be
		copied into the new table (no model field maps to them, directly or
		through `rename_fields`), it is refused unless `allow_drop` is true.
		The check uses the schema read under the write lock, before any change.

		Args:
		    rename_fields: Map of `{new_field_name: old_column_name}`.
		    create_if_missing: Create the table when it doesn't exist yet.
		    allow_drop: Let a rebuild drop stored columns that no field maps to.

		Raises:
		    MigrationError: If the table is missing (and `create_if_missing`
		        is false), the rename map is invalid, the rebuild would drop
		        columns (and `allow_drop` is false), existing data violates the
		        new schema, or the rebuild would be unsafe inside the caller's
		        transaction.
		"""
		cls._migrate(rename_fields=rename_fields, create_if_missing=create_if_missing, allow_drop=allow_drop)

	@classmethod
	def _migrate(
		cls, *, rename_fields: Mapping[str, str] | None = None, create_if_missing: bool = True, allow_drop: bool = False
	) -> tuple[str, list[str]]:
		"""Run `migrate()` and report `(outcome, dropped_columns)`; outcome is "created", "rebuilt" or "up to date"."""
		existing_sql = Database.fetch_value(_STORED_TABLE_SQL, [cls.table_name])
		if existing_sql is None:
			if create_if_missing:
				cls.create_table()
				return "created", []
			raise MigrationError(f"Table '{cls.table_name}' does not exist")
		renames = cls._checked_renames(rename_fields or {})
		try:
			if _table_body(existing_sql) == _table_body(cls._create_table_sql(if_not_exists=False)):
				with Database.transaction():
					cls._sync_indexes(dropped_with_table=None)
				return "up to date", []
			return cls._rebuild_table(renames, allow_drop=allow_drop)
		except DatabaseError as exc:
			raise MigrationError(f"Migration of '{cls.table_name}' failed: {exc}") from exc

	@classmethod
	async def amigrate(cls, **kwargs: Any) -> None:
		"""Async version of `migrate`."""
		await awrite(cls.migrate, **kwargs)

	@classmethod
	def _sync_indexes(cls, dropped_with_table: Sequence[sqlite3.Row] | None) -> None:
		"""Create the model's indexes, drop stale model-managed ones, and restore custom schema objects.

		Model-managed indexes are those named `idx_{table}_...`.  When the table
		was just rebuilt, `dropped_with_table` holds the index/trigger rows that
		existed before and everything that is not model-managed is recreated;
		`None` means the table was kept, so only stale managed indexes are dropped.
		"""
		table = cls.table_name
		wanted = cls._index_definitions()
		managed_prefix = f"idx_{table}_"
		if dropped_with_table is None:
			stale_sql = "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=? COLLATE NOCASE AND sql IS NOT NULL"
			for row in Database.fetchall(stale_sql, [table]):
				if row["name"].startswith(managed_prefix) and row["name"] not in wanted:
					Database.execute(f"DROP INDEX {validate_identifier(row['name'], kind='index name')}")
		cls._create_indexes()
		for row in dropped_with_table or ():
			if row["type"] == "index" and row["name"].startswith(managed_prefix):
				continue
			try:
				with Database.transaction():  # a savepoint, so a failed restore leaves no trace
					Database.execute(row["sql"])
					if row["type"] == "trigger":
						cls._compile_triggers()
			except DatabaseError as exc:
				logger.warning(
					"migrate(): %s %r on %r was not restored because it no longer matches the rebuilt table (%s); recreate it if still needed",
					row["type"],
					row["name"],
					table,
					exc,
				)

	@classmethod
	def _compile_triggers(cls) -> None:
		"""Prepare no-op INSERT/UPDATE/DELETE statements so SQLite compiles, and thereby validates, every trigger."""
		table = cls.table_name
		columns = [field.column_name for field in cls._fields.values()]
		column_list = ", ".join(columns)
		Database.execute(f"INSERT INTO {table} ({column_list}) SELECT {column_list} FROM {table} WHERE 0")
		Database.execute(f"UPDATE {table} SET {', '.join(f'{c} = {c}' for c in columns)} WHERE 0")
		Database.execute(f"DELETE FROM {table} WHERE 0")

	@classmethod
	def _copy_plan(cls, renames: dict[str, str]) -> tuple[list[str], list[str], list[Any], dict[str, Callable[[], Any]], list[str]]:
		"""Plan the row copy of a rebuild.

		Returns the target columns, their source expressions, parameters, per-row
		defaults, and the stored columns the copy leaves behind (dropped).
		"""
		table = cls.table_name
		stored_columns = [row["name"] for row in Database.fetchall(f"PRAGMA table_info({table})")]
		# Lower-cased: SQLite column names are case-insensitive, so `Name` is the model's `name` column.
		existing_columns = {name.lower() for name in stored_columns}
		by_column = {f.column_name: f for f in cls._fields.values()}
		for target, old_column in renames.items():
			field = cls._fields.get(target) or by_column[target]
			if old_column.lower() not in existing_columns and field.column_name.lower() not in existing_columns:
				raise MigrationError(f"Cannot rename column '{old_column}' of '{table}' to '{field.column_name}': no such column")
		insert_columns: list[str] = []
		select_expressions: list[str] = []
		params: list[Any] = []
		per_row_defaults: dict[str, Callable[[], Any]] = {}
		copied: set[str] = set()
		for name, field in cls._fields.items():
			old_column = renames.get(name, renames.get(field.column_name, field.column_name))
			if old_column.lower() not in existing_columns and field.column_name.lower() in existing_columns:
				old_column = field.column_name  # the rename was applied by an earlier migration
			if old_column.lower() in existing_columns:
				insert_columns.append(field.column_name)
				select_expressions.append(old_column)
				copied.add(old_column.lower())
				continue
			default_value = cls._migration_default_value(field)
			if default_value is _NOT_BACKFILLED:
				continue
			insert_columns.append(field.column_name)
			if callable(field.default):
				# Evaluate a callable default once per copied row (e.g. uuid4 into a UNIQUE column).
				function_name = f"obele_backfill_{len(per_row_defaults)}"
				per_row_defaults[function_name] = functools.partial(_fresh_default, field)
				select_expressions.append(f"{function_name}()")
			else:
				select_expressions.append("?")
				params.append(default_value)
		# Dropped: stored columns the copy does not read. A stored column named like a field whose values come
		# from a renamed source instead is dropped too (its data would be lost), so it also needs allow_drop.
		dropped = [name for name in stored_columns if name.lower() not in copied]
		return insert_columns, select_expressions, params, per_row_defaults, dropped

	@classmethod
	def _rebuild_table(cls, renames: dict[str, str], *, allow_drop: bool = False) -> tuple[str, list[str]]:
		"""Rebuild the table from the model definition, copying surviving columns.

		Returns `("rebuilt", dropped_columns)`, or `("up to date", [])` when the
		schema re-read under the write lock already matches the model.

		Raises:
		    MigrationError: If the rebuild would drop stored columns and `allow_drop` is false.
		"""
		table = cls.table_name
		temp = validate_identifier(f"{table}__new", kind="table name")
		nested = Database.in_transaction()
		if nested and Database.pragma("foreign_keys") and cls._is_referenced():
			raise MigrationError(
				f"Cannot rebuild '{table}' inside a transaction while foreign keys reference it; "
				"call migrate() outside the transaction so enforcement can be suspended"
			)
		with Database.transaction() if nested else Database.transaction(foreign_keys=False) as conn:
			# The schema is read again now that the write lock is held: the caller's read may be stale
			# (another process migrating the same table at start-up), and a copy planned from it would
			# drop or regenerate columns that process has just committed.
			stored_sql = Database.fetch_value(_STORED_TABLE_SQL, [table])
			if stored_sql is None:
				raise MigrationError(f"Table '{table}' does not exist")
			if _table_body(stored_sql) == _table_body(cls._create_table_sql(if_not_exists=False)):
				cls._sync_indexes(dropped_with_table=None)
				return "up to date", []
			insert_columns, select_expressions, params, per_row_defaults, dropped = cls._copy_plan(renames)
			if dropped and not allow_drop:
				raise MigrationError(
					f"Migration of '{table}' would drop column(s) {', '.join(dropped)} and their data; map them to fields "
					"with rename_fields, or pass allow_drop=True (CLI: --allow-drop) to drop them"
				)
			if Database.fetchone("SELECT 1 FROM sqlite_master WHERE name = ? COLLATE NOCASE", [temp]) is not None:
				raise MigrationError(f"Cannot rebuild '{table}': a table named '{temp}' already exists (rename or drop it first)")
			preserved = Database.fetchall(
				"SELECT type, name, sql FROM sqlite_master WHERE tbl_name=? COLLATE NOCASE AND type IN ('index', 'trigger') AND sql IS NOT NULL",
				[table],
			)
			Database.execute(cls._create_table_sql(if_not_exists=False, name=temp))
			for function_name, produce in per_row_defaults.items():
				conn.create_function(function_name, 0, produce)
			try:
				if insert_columns:
					Database.execute(
						f"INSERT INTO {temp} ({', '.join(insert_columns)}) SELECT {', '.join(select_expressions)} FROM {table}", params
					)
			finally:
				for function_name in per_row_defaults:
					conn.create_function(function_name, 0, None)
			Database.execute(f"DROP TABLE {table}")
			# Legacy mode keeps SQLite from re-validating views that reference the (momentarily absent) table.
			legacy = Database.pragma("legacy_alter_table")
			Database.execute("PRAGMA legacy_alter_table=ON")
			try:
				Database.execute(f"ALTER TABLE {temp} RENAME TO {table}")
			finally:
				Database.execute(f"PRAGMA legacy_alter_table={int(legacy or 0)}")
			cls._sync_indexes(dropped_with_table=preserved)
			cls._warn_broken_views()
			# Check the rebuilt table's own references and every table that references it (a parent
			# rebuild can break its children, e.g. by renaming the referenced key).
			for checked in dict.fromkeys([table, *cls._referencing_tables()]):
				if Database.fetchone("SELECT 1 FROM pragma_foreign_key_check(?) LIMIT 1", [checked]) is not None:
					raise MigrationError(f"Migration of '{table}' would leave rows of '{checked}' violating foreign-key constraints")
		return "rebuilt", dropped

	@classmethod
	def _referencing_tables(cls) -> list[str]:
		"""Return the tables (possibly including this one) that declare a foreign key to this table."""
		sql = (
			"SELECT DISTINCT m.name FROM sqlite_master AS m JOIN pragma_foreign_key_list(m.name) AS f "
			"WHERE m.type = 'table' AND f.\"table\" = ? COLLATE NOCASE ORDER BY m.name"
		)
		return [row["name"] for row in Database.fetchall(sql, [cls.table_name])]

	@classmethod
	def _is_referenced(cls) -> bool:
		"""Return whether any table (including this one) declares a foreign key to this table."""
		return bool(cls._referencing_tables())

	@classmethod
	def _warn_broken_views(cls) -> None:
		"""Log every view that mentions this table but no longer compiles after a rebuild."""
		for row in Database.fetchall("SELECT name, sql FROM sqlite_master WHERE type = 'view'"):
			if cls.table_name.lower() not in (row["sql"] or "").lower():
				continue
			quoted = '"' + row["name"].replace('"', '""') + '"'
			try:
				Database.fetchall(f"SELECT * FROM {quoted} LIMIT 0")
			except DatabaseError as exc:
				logger.warning("migrate(): view %r no longer works after rebuilding %r (%s); recreate it", row["name"], cls.table_name, exc)

	# ----------------------------------------------------------- persistence

	def _validate_all(self) -> None:
		"""Validate every field's current value, raising on the first failure.

		A non-primary-key field with a `db_default` that was never given a value
		(absent from the instance) is skipped: the INSERT leaves it to SQLite.
		"""
		d = vars(self)
		for name, field in self._fields.items():
			value = d.get(name)
			if value is None:
				if field.primary_key:
					if not self._pk_is_auto:
						raise FieldValidationError(f"Primary key field '{field.column_name}' requires a value")
					continue
				if field.db_default is not None and name not in d:
					continue
			field.validate(value)

	def save(self) -> None:
		"""Insert or update this instance.

		Uses dirty tracking - only changed fields are sent on UPDATE.
		Emits `pre_save` / `post_save` (and `*_create`) signals.

		On INSERT, a field with a `db_default` that was never given a value
		(not passed, no Python `default`, never assigned) is left out of the
		statement so SQLite applies its `DEFAULT`; the stored value is read
		back and set on the instance.  A field explicitly set to `None` is
		written as NULL.

		Raises:
		    RecordNotFoundError: If the instance has changes to write but its row
		        no longer exists (it was deleted elsewhere).
		"""
		self._validate_all()
		cls = type(self)
		created = not self._persisted or self.pk is None
		pre_save.send(cls, instance=self, created=created)
		if created:
			pre_create.send(cls, instance=self)
		if self._persisted and self.pk is not None:
			self._update()
		else:
			self._insert()
			self._take_snapshot()
		post_save.send(cls, instance=self, created=created)
		if created:
			post_create.send(cls, instance=self)

	async def asave(self) -> None:
		"""Async version of `save`."""
		await awrite(self.save)

	def _insert(self) -> None:
		"""Run the `INSERT` for a new row and capture the generated primary key."""
		d = vars(self)
		fields = self._fields
		# A db_default field never given a value is left to SQLite (slow path); a plain loop keeps the common case cheap.
		for name in self._db_default_names:
			if name not in d:
				self._insert_with_db_defaults(tuple(n for n in self._db_default_names if n not in d))
				return
		auto_pk = self._pk_is_auto and d.get(self._pk_name) is None
		names = self._non_pk_field_names if auto_pk else self._all_field_names
		sql = self._insert_sql if auto_pk else self._insert_sql_with_pk
		cursor = Database.execute(sql, [fields[n].to_db(d.get(n)) for n in names])
		if d.get(self._pk_name) is None:
			d[self._pk_name] = cursor.lastrowid
		self._persisted = True

	def _insert_with_db_defaults(self, absent: tuple[str, ...]) -> None:
		"""Run the `INSERT` without the `absent` db_default fields, then set their stored values (and a generated key)."""
		cls = type(self)
		d = vars(self)
		auto_pk = self._pk_is_auto and d.get(self._pk_name) is None
		key = (auto_pk, absent)
		plan = cls._default_insert_plans.get(key)
		if plan is None:
			fields = self._fields
			returned = (self._pk_name, *absent) if auto_pk else absent
			names = [n for n in self._all_field_names if n not in returned]
			if names:
				head = f"INSERT INTO {self.table_name} ({', '.join(fields[n].column_name for n in names)}) VALUES ({', '.join('?' * len(names))})"
			else:
				head = f"INSERT INTO {self.table_name} DEFAULT VALUES"
			sql = f"{head} RETURNING {', '.join(fields[n].column_name for n in returned)}"
			if len(cls._default_insert_plans) >= _LOADER_CACHE_SIZE:
				cls._default_insert_plans.clear()
			plan = cls._default_insert_plans[key] = (
				sql,
				tuple((n, fields[n].to_db) for n in names),
				tuple((n, fields[n].from_db) for n in returned),
			)
		sql, writers, readers = plan
		# Drained under the write (or transaction) lock and inside the error wrapper: a RETURNING statement keeps
		# SQLite's write lock until its rows are read, so fetching after the lock is released would let another
		# thread write meanwhile ("database table is locked" on a shared-cache :memory: database).
		row = Database._run(sql, [to_db(d.get(n)) for n, to_db in writers], drain=True)[1][0]
		for (name, from_db), raw in zip(readers, row, strict=True):
			d[name] = None if raw is None else from_db(raw)
		self._persisted = True

	def _update(self) -> None:
		"""Run the `UPDATE` for changed fields only (a no-op when nothing is dirty) and advance the snapshot."""
		dirty = self.dirty_fields
		if not dirty:
			return
		fields = self._fields
		stored = {name: fields[name].to_db(value) for name, value in dirty.items()}
		set_parts = ", ".join(f"{fields[name].column_name} = ?" for name in stored)
		cursor = Database.execute(
			f"UPDATE {self.table_name} SET {set_parts} WHERE {self._pk_col} = ?", [*stored.values(), self._pk_param()]
		)
		probe = f"SELECT 1 FROM {self.table_name} WHERE {self._pk_col} = ?"
		if cursor.rowcount == 0 and Database.fetchone(probe, [self._pk_param()]) is None:
			# The row is gone (deleted elsewhere): nothing was written, so do not report success. The count is
			# also 0 when a trigger took over the write (`INSTEAD OF` on a view, `RAISE(IGNORE)`), hence the lookup.
			raise RecordNotFoundError(f"{type(self).__name__} with pk={self.pk} no longer exists; its changes were not saved")
		snapshot = self._snapshot
		for name, value in dirty.items():
			snapshot[name] = stored[name] if fields[name].mutable and value is not None else value

	def delete(self) -> None:
		"""Delete this instance.  Emits `pre_delete` / `post_delete`."""
		if self.pk is None:
			raise RecordNotFoundError("Cannot delete an unsaved instance")
		cls = type(self)
		pre_delete.send(cls, instance=self)
		Database.execute(f"DELETE FROM {self.table_name} WHERE {self._pk_col} = ?", [self._pk_param()])
		vars(self)[self._pk_name] = None
		self._persisted = False
		post_delete.send(cls, instance=self)

	async def adelete(self) -> None:
		"""Async version of `delete`."""
		await awrite(self.delete)

	def refresh(self) -> None:
		"""Re-read this instance's data from the database, discarding cached relations."""
		if self.pk is None:
			raise RecordNotFoundError("Cannot refresh an unsaved instance")
		row = Database.fetchone(f"SELECT * FROM {self.table_name} WHERE {self._pk_col} = ?", [self._pk_param()])
		if row is None:
			raise RecordNotFoundError(f"{type(self).__name__} with pk={self.pk} not found")
		fresh = vars(self._load_rows([row])[0])
		d = vars(self)
		for name in self._all_field_names:
			d[name] = fresh[name]
		for key in [k for k in d if k.startswith("_prefetch_")] + list(self._fk_cache_names):
			d.pop(key, None)
		self._snapshot = fresh["_snapshot"]
		self._persisted = True

	async def arefresh(self) -> None:
		"""Async version of `refresh`."""
		await athread(self.refresh)

	def to_dict(self, *, mode: str = "python", include_annotations: bool = True) -> dict[str, Any]:
		"""Serialize all fields to a dict (`mode="python"` or `"db"`)."""
		d = vars(self)
		if mode == "python":
			data = {name: d.get(name) for name in self._fields}
		elif mode == "db":
			data = {name: field.to_db(d.get(name)) for name, field in self._fields.items()}
		else:
			raise ValueError("mode must be 'python' or 'db'")
		if include_annotations:
			data.update(self._annotations)
		return data

	def to_db_dict(self, *, include_annotations: bool = True) -> dict[str, Any]:
		"""Shorthand for `to_dict(mode="db")`."""
		return self.to_dict(mode="db", include_annotations=include_annotations)

	# ---------------------------------------------------------------- loading

	@classmethod
	def _loader(cls, columns: tuple[str, ...], prefix: str = "", annotations: tuple[str, ...] = ()) -> RowLoader:
		"""Return a cached function turning a result row into a persisted instance.

		Args:
		    columns: The result's column names, in order.
		    prefix: Prefix of this model's columns in the row (used by
		        `select_related`, whose columns are aliased `fk__column`).
		    annotations: Result columns to attach as annotations.
		"""
		key = (columns, prefix, annotations)
		loader = cls._loaders.get(key)
		if loader is None:
			if len(cls._loaders) >= _LOADER_CACHE_SIZE:
				cls._loaders.clear()
			loader = cls._loaders[key] = cls._build_loader(columns, prefix, annotations)
		return loader

	@classmethod
	def _build_loader(cls, columns: tuple[str, ...], prefix: str, annotations: tuple[str, ...]) -> RowLoader:
		"""Compile a positional row loader for one result layout (see `_loader`)."""
		index = _column_index(columns)
		present: list[tuple[str, int, type, Callable[[Any], Any]]] = []
		absent: list[str] = []
		raw_snapshot: list[tuple[str, int]] = []
		for attr, column, field, convert, mutable in cls._hydration:
			i = index.get(prefix + column)
			if i is None:
				absent.append(attr)
				continue
			present.append((attr, i, field.hydration_passthrough() or _NO_PASSTHROUGH, convert))
			if mutable:
				raw_snapshot.append((attr, i))  # the stored serialized form is the dirty-tracking baseline
		extras = tuple((alias, index[alias]) for alias in annotations if alias in index)
		new = cls.__new__

		def load(row: Sequence[Any]) -> Model:
			"""Build a persisted instance from one positional result row."""
			instance: Model = new(cls)
			d = vars(instance)
			for attr, i, passthrough, convert in present:
				raw = row[i]
				d[attr] = raw if raw is None or type(raw) is passthrough else convert(raw)
			for attr in absent:
				d[attr] = None
			snapshot = d.copy()
			for attr, i in raw_snapshot:
				snapshot[attr] = row[i]
			d["_persisted"] = True
			d["_snapshot"] = snapshot
			annotation_values = {alias: row[i] for alias, i in extras} if extras else {}
			d["_annotations"] = annotation_values
			d.update(annotation_values)
			return instance

		return load

	@classmethod
	def _load_rows(cls, rows: Sequence[sqlite3.Row]) -> list[Model]:
		"""Hydrate a list of `sqlite3.Row` results that share one column layout."""
		if not rows:
			return []
		return list(map(cls._loader(tuple(rows[0].keys())), rows))

	# ----------------------------------------------------------- class-level API

	@classmethod
	def create(cls, **kwargs: Any) -> Model:
		"""Create, save, and return a new instance.

		Fields with a `db_default` that are not passed (and have no Python
		`default`) receive the column's `DEFAULT`, read back onto the instance.
		"""
		instance = cls(**kwargs)
		instance.save()
		return instance

	@classmethod
	async def acreate(cls, **kwargs: Any) -> Model:
		"""Async version of `create`."""
		return await awrite(cls.create, **kwargs)

	@classmethod
	def get_or_create(cls, defaults: dict[str, Any] | None = None, **kwargs: Any) -> tuple[Model, bool]:
		"""Return `(instance, created)` - fetch if it exists, else create (as `create()` does, `db_default`s included)."""
		with Database.transaction():
			try:
				return cls.get(**kwargs), False
			except RecordNotFoundError:
				return cls.create(**{**kwargs, **(defaults or {})}), True

	@classmethod
	async def aget_or_create(cls, defaults: dict[str, Any] | None = None, **kwargs: Any) -> tuple[Model, bool]:
		"""Async version of `get_or_create`.

		When an `async def` receiver of this model's `pre_save`, `pre_create`, `post_save` or
		`post_create` signal is connected (for this model or for every sender) and no transaction
		is open, the call runs inside `async with Database.transaction()`, so those receivers run
		on the awaiting event loop.  Like any async transaction, it then holds the loop's async
		write gate rather than the process write lock: until it ends, a sync write from another
		thread waits for SQLite's busy timeout (file databases) or fails with "database table is
		locked" (shared-cache in-memory databases), and so does a sync write made on the loop's
		own thread while a receiver is pending (the loop cannot run the receiver meanwhile).
		"""
		return await _awrite_saving(cls, cls.get_or_create, defaults, **kwargs)

	@classmethod
	def update_or_create(cls, defaults: dict[str, Any] | None = None, **kwargs: Any) -> tuple[Model, bool]:
		"""Fetch and update if it exists, otherwise create (as `create()` does).  Returns `(instance, created)`."""
		defaults = defaults or {}
		with Database.transaction():
			try:
				instance = cls.get(**kwargs)
			except RecordNotFoundError:
				return cls.create(**{**kwargs, **defaults}), True
			for key, val in defaults.items():
				setattr(instance, key, val)
			instance.save()
			return instance, False

	@classmethod
	async def aupdate_or_create(cls, defaults: dict[str, Any] | None = None, **kwargs: Any) -> tuple[Model, bool]:
		"""Async version of `update_or_create`.

		With an `async def` save receiver connected and no transaction open, it runs in an async
		transaction so that receivers run on the awaiting event loop, as `aget_or_create` describes.
		"""
		return await _awrite_saving(cls, cls.update_or_create, defaults, **kwargs)

	@classmethod
	def get_or_none(cls, **kwargs: Any) -> Model | None:
		"""Return one matching instance, or `None` when no row matches."""
		try:
			return cls.get(**kwargs)
		except RecordNotFoundError:
			return None

	@classmethod
	async def aget_or_none(cls, **kwargs: Any) -> Model | None:
		"""Async version of `get_or_none`."""
		return await athread(cls.get_or_none, **kwargs)

	@classmethod
	def get_by_pk(cls, pk: Any) -> Model:
		"""Fetch one instance by primary key."""
		if cls._queryset.__func__ is Model._queryset.__func__ and cls._pk_field is not None:
			# Fast path: no scoped default queryset (e.g. soft-delete) to honor.
			row = Database.fetchone(f"SELECT * FROM {cls.table_name} WHERE {cls._pk_col} = ?", [cls._pk_field.to_db(pk)])
			if row is None:
				raise RecordNotFoundError(f"No {cls.__name__} matches the given query")
			return cls._load_rows([row])[0]
		return cls.get(**{cls._pk_name: pk})

	@classmethod
	async def aget_by_pk(cls, pk: Any) -> Model:
		"""Async version of `get_by_pk`."""
		return await athread(cls.get_by_pk, pk)

	@classmethod
	def _build_upsert(
		cls, kwargs: dict[str, Any], conflict_fields: str | Sequence[str] | None, update_fields: Sequence[str] | None
	) -> tuple[str, list[Any], list[str], Model]:
		"""Build the `INSERT ... ON CONFLICT` SQL, values, conflict names, and instance."""
		instance = cls(**kwargs)
		instance._validate_all()

		if conflict_fields is None:
			if instance.pk is not None:
				conflict_names = [cls._pk_name]
			else:
				conflict_names = [n for n, f in cls._fields.items() if f.unique and n in kwargs][:1]
		elif isinstance(conflict_fields, str):
			conflict_names = [conflict_fields]
		else:
			conflict_names = list(conflict_fields)
		if not conflict_names:
			raise ValueError("upsert() needs conflict_fields or a supplied primary/unique field")

		unknown = [n for n in (*conflict_names, *(update_fields or ())) if n not in cls._fields]
		if unknown:
			raise ValueError(f"Unknown field(s) {unknown!r}")

		d = vars(instance)
		fields = cls._fields
		# Left to SQLite: an auto key without a value, and db_default fields that never received one, except a
		# conflict target: it is written as given (NULL, validated like any value) so the conflict lookup and the
		# DO NOTHING fallback below use the same value.
		insert_names = [n for n, f in fields.items() if not (f.primary_key and d.get(n) is None and cls._pk_is_auto)]
		for absent_name in cls._db_default_names:  # a plain loop keeps the common case (nothing absent) cheap
			if absent_name not in d:
				absent = [n for n in cls._db_default_names if n not in d]
				for name in absent:
					if name in conflict_names:
						fields[name].validate(None)
				insert_names = [n for n in insert_names if n not in absent or n in conflict_names]
				break
		if not insert_names:
			insert_names = [cls._pk_name]  # NULL into the auto key: an upsert cannot use DEFAULT VALUES
		columns = [fields[n].column_name for n in insert_names]
		values = [fields[n].to_db(d.get(n)) for n in insert_names]
		conflict_cols = ", ".join(fields[n].column_name for n in conflict_names)

		if update_fields is None:
			# Only fields the caller supplied: a field left out must keep its stored value, not be reset to its default.
			update_names = [n for n in insert_names if n in kwargs and n not in conflict_names and not fields[n].primary_key]
		else:
			update_names = list(update_fields)
		if update_names:
			set_sql = ", ".join(f"{fields[n].column_name} = excluded.{fields[n].column_name}" for n in update_names)
			conflict_sql = f"DO UPDATE SET {set_sql}"
		else:
			conflict_sql = "DO NOTHING"

		sql = (
			f"INSERT INTO {cls.table_name} ({', '.join(columns)}) "
			f"VALUES ({', '.join('?' * len(columns))}) ON CONFLICT ({conflict_cols}) "
			f"{conflict_sql} RETURNING {cls._returning_cols}"
		)
		return sql, values, conflict_names, instance

	@classmethod
	def upsert(
		cls, *, conflict_fields: str | Sequence[str] | None = None, update_fields: Sequence[str] | None = None, **kwargs: Any
	) -> Model:
		"""Insert a row or update it on a SQLite conflict target.

		`conflict_fields` defaults to the primary key when supplied, or the
		first unique field present in `kwargs`.  On a conflict the existing row
		is updated with the supplied fields only (or exactly `update_fields`
		when given); fields that were not passed keep their stored values.
		When a row is inserted, fields with a `db_default` that were not
		passed (and have no Python `default`) get the column's `DEFAULT`; such
		a field named in `update_fields` is therefore reset to its `DEFAULT` on
		a conflict.  A conflict field that was not passed is written as NULL.
		"""
		sql, values, conflict_names, instance = cls._build_upsert(kwargs, conflict_fields, update_fields)
		with Database.transaction():
			row = Database.execute(sql, values).fetchone()
			if row is not None:
				return cls._load_rows([row])[0]
			# ON CONFLICT DO NOTHING returns no row; fetch the surviving one.
			# Unscoped: the surviving row may be hidden by the default queryset (e.g. soft-deleted).
			return QuerySet(cls).get(**{name: vars(instance).get(name) for name in conflict_names})

	@classmethod
	async def aupsert(cls, **kwargs: Any) -> Model:
		"""Async version of `upsert`."""
		return await awrite(cls.upsert, **kwargs)

	@classmethod
	def _bulk_rows(cls, items: list[dict[str, Any]], validate: bool) -> dict[tuple[str, ...], list[tuple[int, list[Any]]]]:
		"""Group items by their column signature for multi-row inserts.

		With `validate=True` every value is coerced and validated exactly as
		attribute assignment plus `save()` would do it.
		"""
		fields = cls._fields
		field_names = fields.keys()
		known = frozenset(field_names)  # `issuperset` takes any iterable, so a mapping whose keys() is a list works too
		# Looked up once per call instead of once per item and field.
		plan = [(name, field, field.column_name, field.clean, field.to_db) for name, field in fields.items()]
		pk_required = not cls._pk_is_auto
		groups: dict[tuple[str, ...], list[tuple[int, list[Any]]]] = {}
		errors: list[str] = []
		for idx, item in enumerate(items):
			if not known.issuperset(item.keys()):  # the difference is only built to report it
				errors.append(f"Item {idx}: unknown field(s) {sorted(item.keys() - field_names)!r}")
				continue
			if pk_required and item.get(cls._pk_name) is None and not fields[cls._pk_name].has_default:
				errors.append(f"Item {idx}: primary key '{cls._pk_name}' requires a value")
				continue
			names: list[str] = []
			values: list[Any] = []
			for name, field, column, clean, to_db in plan:
				if name in item:
					val = item[name]
				elif field.has_default:
					val = field.get_default()
				else:
					continue
				if validate:
					try:
						val = clean(val)
					except FieldValidationError as exc:
						errors.append(f"Item {idx}, field '{name}': {exc}")
						break
				names.append(column)
				values.append(to_db(val))
			else:
				groups.setdefault(tuple(names), []).append((idx, values))
		if errors:
			raise FieldValidationError(f"Validation failed for {len(errors)} item(s) in bulk_create:\n" + "\n".join(errors))
		return groups

	@classmethod
	def bulk_create(cls, items: list[dict[str, Any]], *, validate: bool = True) -> list[Model]:
		"""Insert many rows efficiently and return the created instances.

		Uses chunked multi-row `INSERT ... RETURNING` statements; the
		returned list matches the input order.  Signals are not sent.
		"""
		if not items:
			return []
		groups = cls._bulk_rows(items, validate)
		indexed: list[tuple[int, Model]] = []
		returning = f"RETURNING {cls._returning_cols}"
		with Database.transaction():
			for names, rows in groups.items():
				if not names:
					for idx, _ in rows:
						row = Database.execute(f"INSERT INTO {cls.table_name} DEFAULT VALUES {returning}").fetchone()
						indexed.append((idx, cls._load_rows([row])[0]))
					continue
				row_marks = f"({', '.join('?' * len(names))})"
				chunk_size = max(1, 900 // len(names))
				for start in range(0, len(rows), chunk_size):
					chunk = rows[start : start + chunk_size]
					sql = f"INSERT INTO {cls.table_name} ({', '.join(names)}) VALUES {', '.join([row_marks] * len(chunk))} {returning}"
					returned = cls._load_rows(Database.execute(sql, [v for _, row in chunk for v in row]).fetchall())
					indexed.extend(cls._pair_returned(names, chunk, returned))
		indexed.sort(key=lambda pair: pair[0])
		return [instance for _, instance in indexed]

	@classmethod
	def _pair_returned(cls, names: tuple[str, ...], chunk: list[tuple[int, list[Any]]], returned: list[Model]) -> list[tuple[int, Model]]:
		"""Match `RETURNING` rows to input positions by primary key.

		SQLite documents `RETURNING` row order as arbitrary.  When the input supplies the
		key, rows are matched on it (also in the form SQLite's column affinity stores it);
		otherwise the key is an auto-assigned rowid, which a single multi-row INSERT
		allocates in `VALUES` order, so rows are sorted by it.  Rows whose supplied key
		SQLite converted in another way keep their `RETURNING` order, which has been the
		`VALUES` order in every SQLite release.
		"""
		pk_field = cls._pk_field
		if pk_field is None or cls._pk_col not in names:
			ordered = sorted(returned, key=lambda instance: instance.pk)
			return list(zip((idx for idx, _ in chunk), ordered, strict=True))
		position = names.index(cls._pk_col)
		by_key = {pk_field.to_db(instance.pk): instance for instance in returned}
		column_type = pk_field._column_type()
		pairs: list[tuple[int, Model]] = []
		unmatched: list[tuple[int, Any]] = []
		for idx, values in chunk:
			key = values[position]
			instance = None if key is None else by_key.pop(key, None) or by_key.pop(_affinity(column_type, key), None)
			if instance is None:
				unmatched.append((idx, key))
			else:
				pairs.append((idx, instance))
		leftover = [instance for instance in returned if pk_field.to_db(instance.pk) in by_key]
		if all(key is None for _, key in unmatched):
			leftover.sort(key=lambda instance: instance.pk)  # NULL keys became rowids, allocated in VALUES order
		pairs.extend(zip((idx for idx, _ in unmatched), leftover, strict=True))
		return pairs

	@classmethod
	async def abulk_create(cls, items: list[dict[str, Any]], *, validate: bool = True) -> list[Model]:
		"""Async version of `bulk_create`."""
		return await awrite(cls.bulk_create, items, validate=validate)

	@classmethod
	def bulk_update(cls, instances: list[Model], fields: list[str] | None = None) -> int:
		"""UPDATE many instances in one transaction.  Returns affected row count."""
		if not instances:
			return 0
		update_fields = list(dict.fromkeys(cls._non_pk_field_names if fields is None else fields))
		if not update_fields:
			return 0
		unknown = [name for name in update_fields if name not in cls._fields]
		if unknown:
			raise ValueError(f"Unknown field(s) in bulk_update(): {unknown!r}")
		if any(cls._fields[name].primary_key for name in update_fields):
			raise ValueError("bulk_update() cannot update primary-key fields")
		for instance in instances:
			if not isinstance(instance, cls):
				raise TypeError(f"bulk_update() expected {cls.__name__} instances, got {type(instance).__name__}")
			if instance.pk is not None:
				for name in update_fields:
					cls._fields[name].validate(vars(instance).get(name))
		set_parts = ", ".join(f"{cls._fields[n].column_name} = ?" for n in update_fields)
		sql = f"UPDATE {cls.table_name} SET {set_parts} WHERE {cls._pk_col} = ?"
		total = 0
		updated: list[Model] = []
		with Database.transaction():
			for instance in instances:
				if instance.pk is None:
					continue
				values = [cls._fields[n].to_db(vars(instance).get(n)) for n in update_fields]
				values.append(instance._pk_param())
				rowcount = Database.execute(sql, values).rowcount
				total += rowcount
				if rowcount:
					updated.append(instance)
		for instance in updated:
			instance._take_snapshot(update_fields)
		return total

	@classmethod
	async def abulk_update(cls, instances: list[Model], fields: list[str] | None = None) -> int:
		"""Async version of `bulk_update`."""
		return await awrite(cls.bulk_update, instances, fields)

	@classmethod
	def raw(cls, sql: str, params: Any = None) -> list[Model]:
		"""Execute raw SQL returning model instances (columns must match the schema)."""
		return cls._load_rows(Database.fetchall(sql, params))

	@classmethod
	async def araw(cls, sql: str, params: Any = None) -> list[Model]:
		"""Async version of `raw`."""
		return await athread(cls.raw, sql, params)

	@classmethod
	def _queryset(cls) -> QuerySet:
		"""Return a fresh QuerySet for this model (override to scope defaults)."""
		return QuerySet(cls)


_NOT_BACKFILLED = object()

# The stored `CREATE TABLE` statement of a table; SQLite table names are case-insensitive.
_STORED_TABLE_SQL = "SELECT sql FROM sqlite_master WHERE type='table' AND name=? COLLATE NOCASE"


def _affinity(column_type: str, value: Any) -> Any:
	"""Return `value` as SQLite stores it in a column of `column_type` (`7` in TEXT is `'7'`, `'7'` in INTEGER is `7`)."""
	if column_type == "TEXT" and isinstance(value, (int, float)) and not isinstance(value, bool):
		return str(value)
	if column_type == "INTEGER" and isinstance(value, str):
		with contextlib.suppress(ValueError):
			return int(value)
	return value


def _fresh_default(field: Field) -> Any:
	"""Produce one validated, serialized default value (a per-row backfill SQL function)."""
	return field.to_db(field.clean(field.get_default()))


def _toposort_models(models: Sequence[type[Model]]) -> list[type[Model]]:
	"""Order models so FK targets come before the models referencing them."""
	ordered = list(models)
	index = {m: i for i, m in enumerate(ordered)}
	selected = set(ordered)
	dependencies: dict[type[Model], set[type[Model]]] = {}
	for model_cls in ordered:
		deps = set()
		for f in model_cls._fields.values():
			if isinstance(f, ForeignKeyField):
				related = f.related_model
				if related is not model_cls and related in selected:
					deps.add(related)
		dependencies[model_cls] = deps

	result: list[type[Model]] = []
	ready = sorted((m for m, deps in dependencies.items() if not deps), key=index.__getitem__)
	while ready:
		model_cls = ready.pop(0)
		result.append(model_cls)
		for candidate, deps in dependencies.items():
			if model_cls in deps:
				deps.remove(model_cls)
				if not deps and candidate not in result and candidate not in ready:
					ready.append(candidate)
					ready.sort(key=index.__getitem__)
	for model_cls in ordered:  # FK cycles fall back to declaration order
		if model_cls not in result:
			result.append(model_cls)
	return result


def registered_models() -> list[type[Model]]:
	"""All registered model classes in FK-dependency order."""
	return _toposort_models(list(_model_registry.values()))


def create_all(models: Iterable[type[Model]] | None = None, *, if_not_exists: bool = True) -> None:
	"""Create tables for `models` (default: every registered model) in FK order."""
	targets = _toposort_models(list(models)) if models is not None else registered_models()
	for model_cls in targets:
		model_cls.create_table(if_not_exists)


async def acreate_all(models: Iterable[type[Model]] | None = None, *, if_not_exists: bool = True) -> None:
	"""Async version of `create_all`."""
	await awrite(create_all, models, if_not_exists=if_not_exists)


def drop_all(models: Iterable[type[Model]] | None = None) -> None:
	"""Drop tables for `models` (default: every registered model), children first."""
	targets = _toposort_models(list(models)) if models is not None else registered_models()
	for model_cls in reversed(targets):
		model_cls.drop_table()


async def adrop_all(models: Iterable[type[Model]] | None = None) -> None:
	"""Async version of `drop_all`."""
	await awrite(drop_all, models)
