"""obele - a lightweight, async-ready ORM and key-value store for SQLite.

Usage:

    from obele import Database, Model, TextField, IntegerField

    Database.configure("my_app.sqlite3")

    class User(Model):
        table_name = "users"
        name = TextField()
        age  = IntegerField(nullable=True)

    User.create_table()
    alice = User.create(name="Alice", age=30)
    users = User.filter(age__gte=18).order_by("name").all()

    # The same API is async-ready:
    users = await User.filter(age__gte=18).order_by("name").aall()
"""

from . import orm
from ._identity import PACKAGE_NAME, __version__
from .kv import KV, KVStore
from .orm import *  # noqa: F403 - the ORM's public API is re-exported verbatim

__title__ = PACKAGE_NAME

__all__ = ["__version__", "KVStore", "KV"]
__all__ += orm.__all__
