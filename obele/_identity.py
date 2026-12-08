"""Shared package identity and runtime constants."""

from __future__ import annotations

import os

PACKAGE_NAME = "obele"
# Release version. Keep in sync with `project.version` in pyproject.toml; a test checks they match.
__version__ = "2.0.0"
CLI_PROGRAM = f"{PACKAGE_NAME}-orm"
DATABASE_ENV_VAR = "OBELE_DATABASE"
DEFAULT_DATABASE_PATH = f"{PACKAGE_NAME}.db"
SAVEPOINT_PREFIX = f"{PACKAGE_NAME}_sp_"


def default_database_path() -> str:
	"""Return the `OBELE_DATABASE` environment variable when set and non-empty, else `obele.db`."""
	return os.environ.get(DATABASE_ENV_VAR) or DEFAULT_DATABASE_PATH
