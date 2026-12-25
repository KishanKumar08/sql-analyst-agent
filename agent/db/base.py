"""
What the agent needs from a database, whichever engine is behind it.

An engine implements the primitives (`_execute`, `table_names`,
`list_tables`, `_columns`, `_foreign_keys`, `_count`, `_sample`). Everything
the tools and prompts use is built on those here, so both engines behave
the same way from the model's point of view.

Every failure is raised as QueryError with a short `kind` and a `hint`, so
the tool layer can hand it back to the model instead of crashing.
"""
import datetime as dt
import decimal
import difflib
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass


class QueryError(Exception):
    def __init__(self, kind: str, message: str, hint: str = ""):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.hint = hint

    def to_dict(self) -> dict:
        d = {"ok": False, "error_type": self.kind, "message": self.message}
        if self.hint:
            d["hint"] = self.hint
        return d


@dataclass
class Limits:
    timeout_s: float = 5.0
    max_rows: int = 200
    max_cell_chars: int = 200


class Database(ABC):
    dialect: str
    limits: Limits

    # ---- engine primitives ---------------------------------------------
    @abstractmethod
    def _execute(self, sql: str, max_rows: int | None = None) -> dict: ...

    @abstractmethod
    def table_names(self) -> list[str]: ...

    @abstractmethod
    def list_tables(self) -> list[dict]: ...

    @abstractmethod
    def _columns(self, table: str) -> list[dict]: ...

    @abstractmethod
    def _foreign_keys(self, table: str) -> list[dict]: ...

    @abstractmethod
    def _count(self, table: str) -> int | None: ...

    @abstractmethod
    def _sample(self, table: str, n: int) -> list[tuple]: ...

    @abstractmethod
    def fingerprint(self) -> tuple:
        """Cache key for the schema: changes when the schema may have changed."""

    @abstractmethod
    def close(self) -> None: ...

    # ---- shared behaviour ----------------------------------------------
    def run(self, sql: str) -> dict:
        sql = (sql or "").strip()
        if not sql:
            raise QueryError("invalid_input", "Query is empty.")
        return self._execute(sql)

    def schema_summary(self, sample_rows: int = 0, clean=lambda v: v) -> str:
        """Compact schema for the system prompt: one line per table with
        columns, types, keys and row count, plus `sample_rows` example rows
        so the model still sees what the data looks like. `clean` is applied
        to every sample value (used to mask contact details)."""
        lines = []
        for t in self.list_tables():
            fks = {f["column"]: f["references"] for f in self._foreign_keys(t["name"])}
            cols = []
            for c in self._columns(t["name"]):
                col = f"{c['name']} {c['type']}".strip()
                if c["primary_key"]:
                    col += " PK"
                if c["name"] in fks:
                    col += f" -> {fks[c['name']]}"
                cols.append(col)
            kind = " view" if t["type"] == "view" else ""
            rows = f"{t['rows']} rows" if t["rows"] is not None else "row count unknown"
            lines.append(f"- {t['name']}{kind} ({rows}): {', '.join(cols)}")
            if sample_rows:
                try:
                    sample = self._sample(t["name"], sample_rows)
                except QueryError:
                    sample = []
                lines += ["    e.g. " + repr(tuple(clean(v) for v in r)) for r in sample]
        return "\n".join(lines)

    def resolve_table(self, name: str) -> str:
        """Match a table name case-insensitively, or raise unknown_table."""
        for n in self.table_names():
            if n.lower() == name.lower():
                return n
        raise self.unknown_table(f"No table or view named '{name}'.", name)

    def unknown_table(self, message: str, name: str) -> QueryError:
        close = difflib.get_close_matches(name, self.table_names(), n=3, cutoff=0.5)
        hint = f"Did you mean: {', '.join(close)}?" if close else "Call list_tables to see valid names."
        return QueryError("unknown_table", message, hint)

    def describe_table(self, name: str, sample_rows: int = 3) -> dict:
        table = self.resolve_table(name)
        return {
            "table": table,
            "row_count": self._count(table),
            "columns": self._columns(table),
            "foreign_keys": self._foreign_keys(table),
            "sample_rows": self._sample(table, sample_rows),
        }

    def _clip(self, v):
        """Make a cell small and JSON-safe."""
        if isinstance(v, (bytes, memoryview)):
            return f"<blob {len(v)} bytes>"
        if isinstance(v, decimal.Decimal):
            return int(v) if v == v.to_integral_value() and v.as_tuple().exponent >= 0 else float(v)
        if isinstance(v, (dt.date, dt.time, dt.datetime)):
            return v.isoformat()
        if isinstance(v, (dt.timedelta, uuid.UUID, list, dict)):
            v = str(v)
        if isinstance(v, str) and len(v) > self.limits.max_cell_chars:
            return v[: self.limits.max_cell_chars] + "…"
        return v
