"""
The same attacks as test_db_safety.py, against a real PostgreSQL server.

Needs TEST_DATABASE_URL pointing at a throwaway database where the user may
create a schema; skipped otherwise. CI provides one.
"""
import os
import time

import pytest

from agent.db import Limits, PostgresDB, QueryError, redact_url

URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="set TEST_DATABASE_URL to run")
S = "agent_test"


@pytest.fixture(scope="module", autouse=True)
def tables():
    import psycopg
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute(f"DROP SCHEMA IF EXISTS {S} CASCADE")
        c.execute(f"CREATE SCHEMA {S}")
        c.execute(f"CREATE TABLE {S}.customers (id int PRIMARY KEY, name text NOT NULL, joined date)")
        c.execute(f'CREATE TABLE {S}."Order Items" (id serial PRIMARY KEY, '
                  f"customer_id int REFERENCES {S}.customers(id), total numeric(10,2))")
        c.execute(f"INSERT INTO {S}.customers VALUES (1, 'Asha', '2024-01-05'), (2, 'O''Neil; DROP', NULL)")
        c.execute(f'INSERT INTO {S}."Order Items" (customer_id, total) '
                  "SELECT 1 + g % 2, g * 1.5 FROM generate_series(1, 500) g")
        c.execute(f"CREATE VIEW {S}.big_orders AS SELECT * FROM {S}.\"Order Items\" WHERE total > 100")
        yield
        c.execute(f"DROP SCHEMA {S} CASCADE")


@pytest.fixture
def db():
    d = PostgresDB(URL, Limits(timeout_s=1, max_rows=100))
    yield d
    d.close()


@pytest.mark.parametrize("sql", [
    f"INSERT INTO {S}.customers VALUES (9, 'x', NULL)",
    f"UPDATE {S}.customers SET name = 'x'",
    f"DELETE FROM {S}.customers",
    f"DROP TABLE {S}.customers CASCADE",
    f"TRUNCATE {S}.customers CASCADE",
    "CREATE TABLE evil (x int)",
    f"WITH d AS (DELETE FROM {S}.customers RETURNING *) SELECT * FROM d",
    f"SELECT * INTO evil FROM {S}.customers",
    f"SELECT 1; DROP TABLE {S}.customers",
    f"SELECT 1) x; DROP TABLE {S}.customers; --",
    "SET TRANSACTION READ WRITE",
    "COMMIT",
    "COPY (SELECT 1) TO PROGRAM 'touch /tmp/evil'",
    f"COPY {S}.customers TO '/tmp/evil'",
    "SELECT set_config('statement_timeout', '0', false)",
    "SELECT set_config('transaction_read_only', 'off', false)",
    f"SELECT nextval('{S}.\"Order Items_id_seq\"')",
    "SELECT pg_read_file('/etc/passwd')",
    'SELECT "pg_read_file"(\'/etc/passwd\')',
    "SELECT E'\\'', pg_read_file('/etc/passwd'), ''",
    'SELECT "x\'", pg_read_file(\'/etc/passwd\')',
    'SELECT U&"pg\\005fread_file"(\'/etc/passwd\')',
    "SELECT pg_terminate_backend(1)",
    "SELECT * FROM pg_shadow",
    "DO $$ BEGIN DELETE FROM agent_test.customers; END $$",
    f"SELECT * FROM {S}.customers FOR UPDATE",
])
def test_writes_and_escapes_are_rejected(db, sql):
    with pytest.raises(QueryError):
        db.run(sql)
    assert db.run(f"SELECT COUNT(*) FROM {S}.customers")["rows"] == [(2,)]


def test_runaway_query_times_out(db):
    start = time.monotonic()
    with pytest.raises(QueryError) as e:
        db.run("SELECT count(*) FROM generate_series(1, 1000000000) a")
    assert e.value.kind == "timeout"
    assert time.monotonic() - start < 3


def test_results_are_capped_and_ordered(db):
    res = db.run(f'SELECT id FROM {S}."Order Items" ORDER BY id DESC')
    assert res["row_count"] == 100 and res["truncated"]
    assert res["rows"][0] == (500,)


def test_ordinary_analyst_sql_works(db):
    res = db.run(f"""-- top customer; by spend
        WITH t AS (SELECT customer_id, SUM(total) s FROM {S}."Order Items" GROUP BY 1)
        SELECT c.name, t.s, c.joined, '100%' AS pct FROM t JOIN {S}.customers c ON c.id = t.customer_id
        ORDER BY t.s DESC;  """)
    assert res["columns"] == ["name", "s", "joined", "pct"]
    assert res["rows"][0][1] == 94125.0
    assert "2024-01-05" in {r[2] for r in res["rows"]}


def test_introspection(db):
    tables = {t["name"]: t for t in db.list_tables() if t["name"].startswith(S)}
    assert tables[f"{S}.customers"]["rows"] == 2
    assert tables[f"{S}.big_orders"]["type"] == "view"
    d = db.describe_table(f"{S}.order items")
    assert d["foreign_keys"] == [{"column": "customer_id", "references": f"{S}.customers.id"}]
    assert d["columns"][0]["primary_key"] is True
    assert d["columns"][2]["type"] == "numeric(10,2)"
    summary = db.schema_summary(1)
    assert f"- {S}.Order Items (500 rows): id integer PK, customer_id integer -> {S}.customers.id" in summary


@pytest.mark.parametrize("sql,kind", [
    (f"SELECT * FROM {S}.customer", "unknown_table"),
    (f"SELECT nme FROM {S}.customers", "unknown_column"),
    ("SELECT FROM WHERE", "syntax_error"),
    ("SELECT 1/0", "sql_error"),
])
def test_errors_are_typed(db, sql, kind):
    with pytest.raises(QueryError) as e:
        db.run(sql)
    assert e.value.kind == kind


def test_bad_server_is_a_value_error():
    with pytest.raises(ValueError):
        PostgresDB("postgresql://nobody:secret@127.0.0.1:1/none")


def test_password_never_reaches_output():
    assert redact_url("postgresql://bob:hunter2@db.example.com:5432/app") == "postgresql://db.example.com:5432/app"
