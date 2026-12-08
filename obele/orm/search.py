"""Full-text search via SQLite FTS5.

`SearchIndex` manages an FTS5 virtual table tied to an ORM model:

    from obele import Database, Model, TextField, SearchIndex

    class Article(Model):
        title = TextField()
        body  = TextField()

    Article.create_table()
    idx = SearchIndex(Article, fields=["title", "body"])
    idx.create()      # virtual table + sync triggers

    Article.create(title="Python Async", body="asyncio is great")
    results = idx.search("async")   # ranked Article instances
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .database import Database, athread, awrite
from .fields import TextField
from .query import QuerySet, RawSQL, Subquery
from .sql import quote_sql_string, validate_identifier

if TYPE_CHECKING:
	from .model import Model


class SearchIndex:
	"""FTS5 full-text search index tied to a `Model`.

	Args:
	    model_cls: The model class to index.
	    fields: `TextField` attribute names to include in the index.
	    fts_table: Custom FTS table name (default `{table}_fts`).
	    tokenizer: FTS5 tokenizer spec (e.g. `"porter unicode61"`).
	    content_sync: When `True` (default), the FTS table mirrors the
	        source table and triggers keep it in sync automatically.
	"""

	__slots__ = ("model_cls", "fields", "fts_table", "tokenizer", "content_sync", "_field_columns")

	def __init__(
		self,
		model_cls: type[Model],
		fields: list[str],
		*,
		fts_table: str | None = None,
		tokenizer: str = "unicode61",
		content_sync: bool = True,
	) -> None:
		"""Validate the indexed fields, resolve their columns, and pick the FTS table name."""
		if not fields:
			raise ValueError("At least one field is required for a search index")
		# FTS5 row ids are integers: the key column must be an INTEGER PRIMARY KEY (a rowid alias).
		if model_cls._fields[model_cls._pk_name]._column_type() != "INTEGER":
			raise TypeError(
				f"{model_cls.__name__} needs an integer primary key for a search index: FTS5 row ids are integers, "
				"so a text or UUID key would make every insert into the model table fail"
			)
		self.model_cls = model_cls
		self.fields = fields
		self.fts_table = fts_table or f"{model_cls.table_name}_fts"
		validate_identifier(self.fts_table, kind="FTS table name")
		self.tokenizer = tokenizer
		self.content_sync = content_sync

		self._field_columns: list[str] = []
		for name in fields:
			field_obj = model_cls._fields.get(name)
			if field_obj is None:
				raise ValueError(f"Unknown field {name!r} on {model_cls.__name__}")
			if not isinstance(field_obj, TextField):
				raise TypeError(f"Search field {name!r} must be a TextField")
			self._field_columns.append(field_obj.column_name)

	def _create_sqls(self) -> list[str]:
		"""Build the DDL for the FTS5 table and, when synced, its sync triggers."""
		columns = ", ".join(self._field_columns)
		source = self.model_cls.table_name
		pk_col = self.model_cls._pk_col
		fts = self.fts_table
		tokenizer = quote_sql_string(self.tokenizer)
		if not self.content_sync:
			return [f"CREATE VIRTUAL TABLE IF NOT EXISTS {fts} USING fts5({columns}, tokenize={tokenizer})"]

		new_cols = ", ".join(f"new.{c}" for c in self._field_columns)
		old_cols = ", ".join(f"old.{c}" for c in self._field_columns)
		return [
			f"CREATE VIRTUAL TABLE IF NOT EXISTS {fts} "
			f"USING fts5({columns}, content={quote_sql_string(source)}, "
			f"content_rowid={quote_sql_string(pk_col)}, tokenize={tokenizer})",
			f"""CREATE TRIGGER IF NOT EXISTS {fts}_ai AFTER INSERT ON {source} BEGIN
                INSERT INTO {fts}(rowid, {columns}) VALUES (new.{pk_col}, {new_cols});
            END""",
			f"""CREATE TRIGGER IF NOT EXISTS {fts}_ad AFTER DELETE ON {source} BEGIN
                INSERT INTO {fts}({fts}, rowid, {columns}) VALUES ('delete', old.{pk_col}, {old_cols});
            END""",
			f"""CREATE TRIGGER IF NOT EXISTS {fts}_au AFTER UPDATE ON {source} BEGIN
                INSERT INTO {fts}({fts}, rowid, {columns}) VALUES ('delete', old.{pk_col}, {old_cols});
                INSERT INTO {fts}(rowid, {columns}) VALUES (new.{pk_col}, {new_cols});
            END""",
		]

	def create(self) -> None:
		"""Create the FTS5 virtual table (and sync triggers) if missing.

		When the index is created by this call and `content_sync` is on, rows that already
		exist in the model table are indexed immediately (an FTS5 `rebuild`).  An index that
		already existed is left as is, unless a sync trigger is missing: the triggers belong
		to the model table and are dropped with it (`drop_table()`, `drop_all()`), so an index
		that outlived its table is stale and is rebuilt from the current rows.  With
		`content_sync=False` the table is standalone: the caller inserts rows into it and
		`rebuild()` does not read the model table.
		"""
		fts = self.fts_table
		triggers = [f"{fts}_{suffix}" for suffix in ("ai", "ad", "au")]
		with Database.transaction():
			names = [fts, *triggers]
			marks = ", ".join("?" for _ in names)
			existing = {row["name"] for row in Database.fetchall(f"SELECT name FROM sqlite_master WHERE name IN ({marks})", names)}
			# A missing table is a new index; missing triggers mean the model table was dropped and
			# recreated underneath a surviving index, whose rows no longer describe the table.
			stale = fts not in existing or any(name not in existing for name in triggers)
			for sql in self._create_sqls():
				Database.execute(sql)
			if stale and self.content_sync:
				self.rebuild()

	async def acreate(self) -> None:
		"""Async version of `create`."""
		await awrite(self.create)

	def drop(self) -> None:
		"""Drop the FTS5 virtual table and its triggers."""
		with Database.transaction():
			for suffix in ("ai", "ad", "au"):
				Database.execute(f"DROP TRIGGER IF EXISTS {self.fts_table}_{suffix}")
			Database.execute(f"DROP TABLE IF EXISTS {self.fts_table}")

	async def adrop(self) -> None:
		"""Async version of `drop`."""
		await awrite(self.drop)

	def rebuild(self) -> None:
		"""Rebuild the FTS index: from the model table when `content_sync` is on, else from its own stored content."""
		Database.execute(f"INSERT INTO {self.fts_table}({self.fts_table}) VALUES ('rebuild')")

	async def arebuild(self) -> None:
		"""Async version of `rebuild`."""
		await awrite(self.rebuild)

	def optimize(self) -> None:
		"""Run FTS5 merge optimization."""
		Database.execute(f"INSERT INTO {self.fts_table}({self.fts_table}) VALUES ('optimize')")

	async def aoptimize(self) -> None:
		"""Async version of `optimize`."""
		await awrite(self.optimize)

	def _scope(self) -> tuple[str, list[Any]]:
		"""Return an `AND ...` clause (and its parameters) limiting matches to the model's default queryset.

		Empty for a plain model.  A model that scopes its default queries, such as
		`SoftDeleteMixin`, must not have the hidden rows surface through search.
		"""
		from .model import Model

		model_cls = self.model_cls
		if getattr(model_cls._queryset, "__func__", None) is Model._queryset.__func__:
			return "", []
		queryset = model_cls._queryset()
		if not isinstance(queryset, QuerySet):
			return "", []
		pk_name = model_cls._pk_name
		rowid = f"{self.fts_table}.rowid"
		sliced = queryset._limit_val is not None or queryset._offset_val is not None
		if queryset._raw_sql is None and not sliced and not queryset._group_by_fields:
			# Checked per match, by primary key.  A list of every visible key would be handed to FTS5 as
			# row id lookups: one full-text query for each row of the table.
			correlated = queryset.filter(**{pk_name: RawSQL(rowid)}).order_by()
			scope_sql, scope_params = Subquery(correlated, pk_name).as_sql(correlated)
			return f" AND EXISTS {scope_sql}", scope_params
		# A sliced, grouped, or combined queryset means something else with one more condition, so its
		# keys are listed; the unary plus keeps that list from being used for FTS5 row id lookups.
		scope_sql, scope_params = Subquery(queryset, pk_name).as_sql(queryset)
		return f" AND +{rowid} IN {scope_sql}", scope_params

	def search(self, query: str, *, limit: int | None = None, offset: int | None = None) -> list[Model]:
		"""Search the index; returns model instances ordered by relevance.

		Rows hidden by the model's default queryset (soft-deleted rows of a
		`SoftDeleteMixin` model) are not returned.

		Args:
		    query: FTS5 match expression (e.g. `"python async"`).
		    limit: Maximum results to return.
		    offset: Number of results to skip.
		"""
		if not query or not query.strip():
			return []
		if limit is not None and limit < 0:
			raise ValueError("limit must be >= 0")
		if offset is not None and offset < 0:
			raise ValueError("offset must be >= 0")
		source = self.model_cls.table_name
		fts = self.fts_table
		scope_sql, scope_params = self._scope()
		sql = (
			f"SELECT {source}.* FROM {source} "
			f"INNER JOIN {fts} ON {source}.{self.model_cls._pk_col} = {fts}.rowid "
			f"WHERE {fts} MATCH ?{scope_sql} ORDER BY {fts}.rank"
		)
		params: list[Any] = [query, *scope_params]
		if limit is not None:
			sql += " LIMIT ?"
			params.append(limit)
		if offset is not None:
			if limit is None:
				sql += " LIMIT -1"
			sql += " OFFSET ?"
			params.append(offset)
		return self.model_cls._load_rows(Database.fetchall(sql, params))

	async def asearch(self, query: str, **kwargs: Any) -> list[Model]:
		"""Async version of `search`."""
		return await athread(self.search, query, **kwargs)

	def search_count(self, query: str) -> int:
		"""Return the number of rows matching the FTS query (rows hidden by the model's default queryset excluded)."""
		if not query or not query.strip():
			return 0
		fts = self.fts_table
		scope_sql, scope_params = self._scope()
		count = Database.fetch_value(f"SELECT COUNT(*) FROM {fts} WHERE {fts} MATCH ?{scope_sql}", [query, *scope_params])
		return int(count or 0)

	async def asearch_count(self, query: str) -> int:
		"""Async version of `search_count`."""
		return await athread(self.search_count, query)

	def __repr__(self) -> str:
		"""Return a debug representation naming the model, table, and fields."""
		return f"<SearchIndex model={self.model_cls.__name__!r} table={self.fts_table!r} fields={self.fields!r}>"


__all__ = ["SearchIndex"]
