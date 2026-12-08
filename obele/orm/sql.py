"""Small SQL helpers shared by the ORM and key-value store."""

from __future__ import annotations

import re

_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# Collation the ORM applies when it orders or order-compares an `IPAddressField` column (`Field.order_collation`);
# `Database` registers it on every connection.
IP_COLLATION = "obele_ip"


def validate_identifier(name: str, *, kind: str = "identifier") -> str:
	"""Validate a SQLite identifier used in generated SQL (the whole string must match)."""
	if not isinstance(name, str) or not _IDENTIFIER_RE.fullmatch(name):
		raise ValueError(
			f"{kind} must be a valid SQLite identifier (letters, digits, underscores, starting with a letter or underscore), got {name!r}"
		)
	return name


def quote_sql_string(value: str) -> str:
	"""Render `value` as a safely escaped SQLite string literal."""
	return "'" + value.replace("'", "''") + "'"
