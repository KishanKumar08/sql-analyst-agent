"""
Read-only, time-limited, size-capped access to a SQLite database.

Safety is layered so that no single mistake lets the agent write:
  1. The file is opened with mode=ro (SQLite refuses writes at the file level).
  2. PRAGMA query_only=ON (SQLite refuses writes at the connection level).
  3. An authorizer callback allows only reads and a small allowlist of
     introspection PRAGMAs. Everything else (INSERT, DROP, ATTACH, writable
     PRAGMAs, temp tables, ...) is denied before it runs.
Plus resource limits:
  - a progress handler aborts any statement that runs past the timeout
  - results are fetched with fetchmany(max_rows + 1), so we never pull more
    than we need into memory, and long cell values are clipped
  - SQLITE_LIMIT_LENGTH caps any single string or blob. The progress handler
    only runs between VM steps, so without this one call such as
    randomblob(1e9) could run past the timeout and allocate gigabytes.

Every failure is raised as QueryError with a short `kind` and a `hint`, so
the tool layer can hand it back to the model instead of crashing.
"""
import sqlite3
import time
from pathlib import Path

from .base import Database, Limits, QueryError

# Largest single value SQLite may build or read, in bytes.
_MAX_VALUE_BYTES = 20_000_000

_ALLOWED_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
}
# PRAGMAs that only read schema information.
_ALLOWED_PRAGMAS = {
    "table_info", "table_xinfo", "foreign_key_list", "index_list", "index_info",
}


def _authorizer(action, arg1, arg2, db_name, trigger):
    if action in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA and arg1 and arg1.lower() in _ALLOWED_PRAGMAS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class SafeDB(Database):
    dialect = "SQLite"

    def __init__(self, path: str | Path, limits: Limits | None = None):
        self.path = Path(path)
        self.limits = limits or Limits()
        if not self.path.is_file():
            raise FileNotFoundError(f"database not found: {self.path}")
        with open(self.path, "rb") as f:
            if f.read(16) != b"SQLite format 3\x00":
                raise ValueError(f"not a SQLite database: {self.path}")

        self.conn = sqlite3.connect(f"file:{self.path.resolve()}?mode=ro", uri=True,
                                    check_same_thread=False)
        self.conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_VALUE_BYTES)
        self.conn.execute("PRAGMA trusted_schema = OFF")   # uploaded files may define odd views
        self.conn.execute("PRAGMA query_only = ON")
        self.conn.set_authorizer(_authorizer)
        self._deadline = 0.0
        self.conn.set_progress_handler(self._check_deadline, 1000)

    def _check_deadline(self) -> int:
        # Non-zero return makes SQLite abort with "interrupted".
        return 1 if time.monotonic() > self._deadline else 0

    def close(self):
        self.conn.close()

    def fingerprint(self) -> tuple:
        st = self.path.stat()
        return (str(self.path.resolve()), st.st_size, st.st_mtime_ns)

    # ---- introspection -------------------------------------------------

    def table_names(self) -> list[str]:
        rows = self._execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view') "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name", max_rows=10_000)["rows"]
        return [r[0] for r in rows]

    def list_tables(self) -> list[dict]:
        rows = self._execute(
            "SELECT name, type FROM sqlite_master WHERE type IN ('table','view') "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name", max_rows=10_000)["rows"]
        return [{"name": n, "type": t, "rows": self._count(n)} for n, t in rows]

    def _columns(self, table: str) -> list[dict]:
        rows = self._execute(f"PRAGMA table_info({_quote_ident(table)})", max_rows=10_000)["rows"]
        return [{"name": c[1], "type": c[2], "not_null": bool(c[3]), "primary_key": bool(c[5])} for c in rows]

    def _foreign_keys(self, table: str) -> list[dict]:
        # rows: (id, seq, table, from, to, ...)
        rows = self._execute(f"PRAGMA foreign_key_list({_quote_ident(table)})", max_rows=10_000)["rows"]
        return [{"column": f[3], "references": f"{f[2]}.{f[4]}"} for f in rows]

    def _count(self, table: str) -> int | None:
        try:
            return self._execute(f"SELECT COUNT(*) FROM {_quote_ident(table)}")["rows"][0][0]
        except QueryError:
            return None  # e.g. a huge table that hits the timeout; not worth failing for

    def _sample(self, table: str, n: int) -> list[tuple]:
        return self._execute(f"SELECT * FROM {_quote_ident(table)} LIMIT {int(n)}")["rows"]

    # ---- query execution -----------------------------------------------

    def _execute(self, sql: str, max_rows: int | None = None) -> dict:
        max_rows = max_rows or self.limits.max_rows
        self._deadline = time.monotonic() + self.limits.timeout_s
        started = time.monotonic()
        try:
            cur = self.conn.execute(sql)
            columns = [d[0] for d in cur.description] if cur.description else []
            rows = cur.fetchmany(max_rows + 1)
        except sqlite3.ProgrammingError as e:
            if "one statement at a time" in str(e):
                raise QueryError("multiple_statements", "Only one SQL statement per call is allowed.",
                                 "Remove extra statements; run them as separate calls.") from None
            raise QueryError("sql_error", str(e)) from None
        except sqlite3.DatabaseError as e:
            raise self._classify(e) from None

        truncated = len(rows) > max_rows
        rows = [tuple(self._clip(v) for v in r) for r in rows[:max_rows]]
        return {
            "ok": True,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "truncated": truncated,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
        }

    def _classify(self, e: sqlite3.DatabaseError) -> QueryError:
        msg = str(e)
        low = msg.lower()
        if "interrupted" in low:
            return QueryError("timeout", f"Query exceeded the {self.limits.timeout_s}s time limit.",
                              "Add filters or LIMIT, avoid cross joins, or aggregate earlier.")
        if "not authorized" in low or "readonly" in low or "read-only" in low:
            return QueryError("forbidden", "The database is read-only; only SELECT queries are allowed.")
        if low.startswith("no such table"):
            return self.unknown_table(msg, msg.split(":", 1)[-1].strip())
        if low.startswith("no such column"):
            return QueryError("unknown_column", msg,
                              "Call describe_table on the tables involved to check column names.")
        if "too big" in low:
            return QueryError("value_too_large", "A single value in this query is too large.",
                              "Select fewer or shorter columns.")
        if "syntax error" in low or "incomplete input" in low:
            return QueryError("syntax_error", msg)
        return QueryError("sql_error", msg)
