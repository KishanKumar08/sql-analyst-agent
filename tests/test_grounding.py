import json

import pytest

from agent.config import Config
from agent.db import SafeDB
from agent.demo_db import build
from agent.grounding import check
from agent.loop import Agent
from agent.tools import ToolBox, normalize_sql
from agent.tracer import NullTracer
from tests.fake_llm import FakeLLM, call


def result(columns, rows, sql=""):
    return {"columns": columns, "rows": rows, "row_count": len(rows), "sql": sql}


SALES = result(["country", "revenue"], [("USA", 523.06), ("Canada", 303.96), ("France", 195.10)])


@pytest.mark.parametrize("answer,group", [
    ("USA leads with $523.06", "matched"),
    ("about $523", "matched"),
    ("three rows, 3 countries", "matched"),
    ("a total of $1,022.12", "calculated"),
    ("USA is $219.10 ahead of Canada", "calculated"),
    ("USA made 51.2% of the total", "calculated"),
    ("72.1% more than Canada", "calculated"),
    ("USA leads with $532.06", "unmatched"),
    ("USA made 45% of the total", "unmatched"),
    ("987,654 companies", "unmatched"),
])
def test_where_a_number_came_from(answer, group):
    out = check(answer, [SALES])
    assert out[group], out
    assert group == "unmatched" or not out["unmatched"]


def test_shortened_numbers_match():
    r = [result(["n"], [(2328600,)])]
    assert not check("about 2.3M, or $2.33 million", r)["unmatched"]
    assert check("about 2.9M", r)["unmatched"]


def test_things_that_are_not_claims_are_ignored():
    r = [result(["name", "n"], [("Company 042", 7)], sql="SELECT ... LIMIT 10")]
    out = check("1. Company 042 has 7\n2) first 10 shown, top 5 asked", r, question="Top 5 companies?")
    assert out["unmatched"] == []


@pytest.fixture
def db(tmp_path):
    d = SafeDB(build(tmp_path / "saas.sqlite"))
    yield d
    d.close()


SQL = "SELECT COUNT(*) FROM companies WHERE country = 'India'"


def submit(answer, sql=SQL):
    return {"answer": answer, "sql_used": [sql], "assumptions": [], "confidence": "high", "answerable": True}


def test_invented_number_is_sent_back_once_then_flagged(db):
    count = db.run(SQL)["rows"][0][0]
    llm = FakeLLM([[call("run_sql", sql=SQL)], [call("submit_answer", **submit("987,654 companies"))],
                   [call("submit_answer", **submit("987,654 companies"))]])
    res = Agent(Config(), llm, NullTracer()).run("How many in India?", str(db.path))
    assert "untraced_number" in llm.requests[2]["messages"][-1]["content"]
    assert res.output["number_check"]["unmatched"] == ["987,654"]
    assert res.output["confidence"] == "low"          # was "high"

    llm = FakeLLM([[call("run_sql", sql=SQL)], [call("submit_answer", **submit(f"{count} companies"))]])
    res = Agent(Config(), llm, NullTracer()).run("How many in India?", str(db.path))
    assert res.output["number_check"]["matched"] == [str(count)]
    assert res.output["confidence"] == "high"


def test_quoted_text_is_part_of_the_query(db):
    tools = ToolBox(db)
    tools.call("run_sql", json.dumps({"sql": SQL}))
    r = tools.call("submit_answer", json.dumps(submit("x", SQL.replace("India", "INDIA"))))
    assert r["error_type"] == "unverified_sql"
    assert normalize_sql("select  X -- note\nfrom t;") == normalize_sql("SELECT x FROM T")
    assert normalize_sql("SELECT 'a  b'") != normalize_sql("SELECT 'a b'")


def test_follow_up_can_cite_an_earlier_query(db):
    first = Agent(Config(), FakeLLM([[call("run_sql", sql=SQL)], [call("submit_answer", **submit("ok"))]]),
                  NullTracer()).run("q1", str(db.path))
    second = Agent(Config(), FakeLLM([[call("submit_answer", **submit("still ok"))]]), NullTracer()).run(
        "q2", str(db.path), first.messages, first.evidence)
    assert second.output["sql_used"] == [SQL]
    assert second.stats.turns == 1


def test_one_huge_value_is_refused_quickly(db):
    r = ToolBox(db).call("run_sql", json.dumps({"sql": "SELECT length(randomblob(900000000))"}))
    assert r["error_type"] == "value_too_large"


def test_contact_details_in_sample_rows_are_masked(tmp_path):
    import sqlite3
    p = tmp_path / "c.sqlite"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE people (email TEXT, phone TEXT)")
    c.execute("INSERT INTO people VALUES ('asha@example.com', '+91 98765 43210')")
    c.commit()
    c.close()
    llm = FakeLLM([[call("describe_table", table_name="people")], [call("submit_answer", **submit("?", "x"))]],
                  repeat_last=True)
    Agent(Config(max_turns=3), llm, NullTracer()).run("q", str(p))
    sent = json.dumps(llm.requests[1]["messages"])
    assert "asha@" not in sent and "98765" not in sent
    assert "<email>" in sent and "<phone>" in sent
