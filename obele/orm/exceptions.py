"""Custom exception hierarchy for the ORM."""


class ORMError(Exception):
	"""Base exception for all ORM errors."""


class FieldValidationError(ORMError):
	"""Raised when a field value fails validation (type mismatch, constraint violation).

	Also raised when a string foreign-key target cannot be resolved to a registered model.
	"""


class RecordNotFoundError(ORMError):
	"""Raised when a query expected exactly one result but found none."""


class MultipleResultsError(ORMError):
	"""Raised when a query expected exactly one result but found multiple."""


class DatabaseError(ORMError):
	"""Wraps sqlite3.Error for ORM-level handling."""


class IntegrityError(DatabaseError):
	"""Wraps sqlite3.IntegrityError for constraint violations."""


class MigrationError(ORMError):
	"""Raised when a schema migration fails."""


class ConfigurationError(ORMError, ValueError):
	"""Raised when `Database.configure()` or `Database.using()` receives invalid settings (e.g. an unsafe PRAGMA).

	Subclasses `ValueError` so callers that catch `ValueError` keep working.
	"""
