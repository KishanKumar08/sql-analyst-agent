"""Database engines. `open_database` picks one from the target string."""
from .base import Database, Limits, QueryError
from .postgres import PostgresDB, is_postgres_url, redact_url
from .sqlite import SafeDB

__all__ = ["Database", "Limits", "QueryError", "SafeDB", "PostgresDB",
           "is_postgres_url", "open_database", "redact_url"]


def open_database(target, limits: Limits | None = None) -> Database:
    """`target` is a SQLite file path or a postgres:// URL. Raises
    FileNotFoundError or ValueError if it cannot be opened."""
    if is_postgres_url(target):
        return PostgresDB(str(target), limits)
    return SafeDB(target, limits)
