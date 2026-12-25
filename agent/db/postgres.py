"""
Read-only, time-limited, size-capped access to a PostgreSQL database.

Same promise as the SQLite engine, built from what Postgres offers:
  1. The query is wrapped as `SELECT * FROM (<query>) LIMIT n`. Postgres'
     own parser then only accepts something that is a query; INSERT, DROP,
     COPY, SET and data-modifying CTEs are syntax errors in that position.
  2. It runs in a READ ONLY transaction that is always rolled back.
  3. It is sent as a prepared statement, which the server refuses if it
     holds more than one command.
  4. Functions that reach outside the data (files, other servers, session
     settings, other sessions) are refused by name.
Plus statement_timeout, lock_timeout, a row cap and cell clipping.

Layer 4 is a denylist, so it is the weakest one. In production also connect
as a role that only has SELECT on the tables it should see.
"""
import re
import time
from urllib.parse import urlsplit

from .base import Database, Limits, QueryError

_SYSTEM_SCHEMAS = "('pg_catalog', 'information_schema')"
_BLOCKED_FUNCTIONS = re.compile(
    r"\b(pg_read_\w+|pg_ls_\w+|pg_stat_file|pg_sleep\w*|pg_terminate_backend|pg_cancel_backend|"
    r"pg_reload_conf|pg_rotate_logfile|pg_advisory\w*|pg_try_advisory\w*|pg_notify|pg_logical\w*|"
    r"lo_\w+|loread|lowrite|dblink\w*|set_config|current_setting|query_to_xml\w*|cursor_to_xml\w*|"
    r"table_to_xml\w*|schema_to_xml\w*|database_to_xml\w*|xpath_table|pg_authid|pg_shadow|"
    r"pg_user_mappings?|pg_file_settings|pg_hba_file_rules|pg_stat_activity)\b", re.I)
# String literals and comments, removed before looking for a second statement.
# (Blocked names are searched for in the raw text: a false alarm on a string
# that mentions one is better than a quoting trick that hides one.)
_LITERALS = re.compile(r"'(?:[^']|'')*'|--[^\n]*|/\*.*?\*/", re.S)
_COUNT_EXACTLY_BELOW = 100_000


def is_postgres_url(target: str) -> bool:
    return str(target).startswith(("postgres://", "postgresql://"))


def _quote(table: str) -> str:
    return ".".join('"' + part.replace('"', '""') + '"' for part in table.split(".", 1))


class PostgresDB(Database):
    dialect = "PostgreSQL"

    def __init__(self, url: str, limits: Limits | None = None):
        import psycopg

        self._pg = psycopg
        self.url = url
        self.limits = limits or Limits()
        try:
            self.conn = psycopg.connect(url, connect_timeout=5, autocommit=True,
                                        application_name="sql-analyst-agent")
        except psycopg.Error as e:
            raise ValueError(f"could not connect to PostgreSQL: {str(e).splitlines()[0]}") from None

    def close(self):
        self.conn.close()

    def fingerprint(self) -> tuple:
        # No cheap "schema changed" signal, so re-read it every five minutes.
        return (self.url, int(time.time() // 300))

    # ---- introspection -------------------------------------------------
    def _catalog(self, sql: str, params=()) -> list[tuple]:
        """Our own fixed catalog queries; never text from the model."""
        try:
            return self._read_only(lambda cur: cur.execute(sql, params).fetchall())
        except self._pg.Error as e:
            raise self._classify(e) from None

    def _relations(self) -> list[tuple]:
        return self._catalog(f"""
            SELECT CASE WHEN n.nspname = 'public' THEN c.relname ELSE n.nspname || '.' || c.relname END,
                   CASE WHEN c.relkind IN ('v', 'm') THEN 'view' ELSE 'table' END,
                   c.reltuples::bigint, c.oid
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'v', 'm', 'p', 'f') AND NOT c.relispartition
              AND n.nspname NOT IN {_SYSTEM_SCHEMAS} AND n.nspname NOT LIKE 'pg\\_%%'
              AND has_schema_privilege(n.oid, 'USAGE') AND has_table_privilege(c.oid, 'SELECT')
            ORDER BY 1""", ())

    def table_names(self) -> list[str]:
        return [r[0] for r in self._relations()]

    def list_tables(self) -> list[dict]:
        # Big tables use the planner's estimate: COUNT(*) would scan them.
        return [{"name": name, "type": kind,
                 "rows": est if est >= _COUNT_EXACTLY_BELOW else self._count(name)}
                for name, kind, est, _ in self._relations()]

    def _oid(self, table: str) -> int:
        return next(r[3] for r in self._relations() if r[0] == table)

    def _columns(self, table: str) -> list[dict]:
        rows = self._catalog("""
            SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
                   EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = a.attrelid
                           AND i.indisprimary AND a.attnum = ANY(i.indkey))
            FROM pg_attribute a WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
            ORDER BY a.attnum""", (self._oid(table),))
        return [{"name": r[0], "type": r[1], "not_null": r[2], "primary_key": r[3]} for r in rows]

    def _foreign_keys(self, table: str) -> list[dict]:
        rows = self._catalog("""
            SELECT a.attname, CASE WHEN n.nspname = 'public' THEN f.relname
                                   ELSE n.nspname || '.' || f.relname END, fa.attname
            FROM pg_constraint c
            CROSS JOIN LATERAL unnest(c.conkey, c.confkey) AS k(col, fcol)
            JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.col
            JOIN pg_attribute fa ON fa.attrelid = c.confrelid AND fa.attnum = k.fcol
            JOIN pg_class f ON f.oid = c.confrelid JOIN pg_namespace n ON n.oid = f.relnamespace
            WHERE c.contype = 'f' AND c.conrelid = %s""", (self._oid(table),))
        return [{"column": r[0], "references": f"{r[1]}.{r[2]}"} for r in rows]

    def _count(self, table: str) -> int | None:
        try:
            return self._execute(f"SELECT COUNT(*) FROM {_quote(table)}")["rows"][0][0]
        except QueryError:
            return None

    def _sample(self, table: str, n: int) -> list[tuple]:
        return self._execute(f"SELECT * FROM {_quote(table)} LIMIT {int(n)}")["rows"]

    # ---- query execution -----------------------------------------------
    def _read_only(self, work):
        ms = int(self.limits.timeout_s * 1000)
        with self.conn.transaction(force_rollback=True), self.conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {ms}")
            cur.execute(f"SET LOCAL lock_timeout = {ms}")
            return work(cur)

    def _execute(self, sql: str, max_rows: int | None = None) -> dict:
        max_rows = max_rows or self.limits.max_rows
        body = sql.strip().rstrip(";").strip()
        bare = _LITERALS.sub(" ", body)
        if ";" in bare:
            raise QueryError("multiple_statements", "Only one SQL statement per call is allowed.",
                             "Remove extra statements; run them as separate calls.")
        blocked = _BLOCKED_FUNCTIONS.search(body)
        if blocked or re.search(r'U&"', body, re.I):
            raise QueryError("forbidden", f"'{blocked[0] if blocked else 'U&'}' is not allowed here.",
                             "Query the tables directly with plain SELECT statements.")
        if not re.match(r"[\s(]*(select|with|values|table)\b", bare, re.I):
            raise QueryError("forbidden", "The database is read-only; only SELECT queries are allowed.")

        def work(cur):
            cur.execute(f"SELECT * FROM (\n{body}\n) AS agent_query LIMIT {max_rows + 1}", prepare=True)
            return [d.name for d in cur.description], cur.fetchall()

        started = time.monotonic()
        try:
            columns, rows = self._read_only(work)
        except self._pg.Error as e:
            raise self._classify(e) from None
        truncated = len(rows) > max_rows
        rows = [tuple(self._clip(v) for v in r) for r in rows[:max_rows]]
        return {"ok": True, "columns": columns, "rows": rows, "row_count": len(rows), "truncated": truncated,
                "elapsed_ms": round((time.monotonic() - started) * 1000, 1)}

    def _classify(self, e) -> QueryError:
        err = self._pg.errors
        msg = (e.diag.message_primary or str(e)).strip()
        hint = e.diag.message_hint or ""
        if isinstance(e, (err.QueryCanceled, err.LockNotAvailable)):
            return QueryError("timeout", f"Query exceeded the {self.limits.timeout_s}s time limit.",
                              "Add filters or LIMIT, avoid cross joins, or aggregate earlier.")
        if isinstance(e, (err.ReadOnlySqlTransaction, err.InsufficientPrivilege)):
            return QueryError("forbidden", msg)
        if isinstance(e, err.UndefinedTable):
            m = re.search(r'"([^"]+)"', msg)
            return self.unknown_table(msg, m[1] if m else msg)
        if isinstance(e, err.UndefinedColumn):
            return QueryError("unknown_column", msg, hint or
                              "Call describe_table on the tables involved to check column names. "
                              "Mixed-case names need double quotes.")
        if isinstance(e, err.SyntaxError):
            return QueryError("syntax_error", msg, hint)
        return QueryError("sql_error", msg, hint)


def redact_url(target: str) -> str:
    """A database target that is safe to print or write to a trace."""
    if not is_postgres_url(target):
        return str(target)
    u = urlsplit(target)
    return f"{u.scheme}://{u.hostname or ''}{f':{u.port}' if u.port else ''}{u.path}"
