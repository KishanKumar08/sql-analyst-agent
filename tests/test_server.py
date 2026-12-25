import json
import time

import pytest
from fastapi.testclient import TestClient

from agent.demo_db import build
from agent.server import app as server
from agent.server.state import DailyBudget
from tests.fake_llm import FakeLLM, call

SQL = "SELECT COUNT(*) FROM companies"


def answers(text="There are 120 companies."):
    return [[call("run_sql", sql=SQL)],
            [call("submit_answer", answer=text, sql_used=[SQL], assumptions=[], confidence="high", answerable=True)]]


@pytest.fixture
def make(tmp_path, monkeypatch):
    build(tmp_path / "data" / "saas_demo.sqlite")
    monkeypatch.setenv("AGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_TRACE_DIR", str(tmp_path / "traces"))
    seen = []

    def _make(llm=None, **env):
        for k, v in env.items():
            monkeypatch.setenv(k, v)

        def factory(cfg, key):
            seen.append((cfg.provider, cfg.model, key))
            return llm or FakeLLM(answers())
        client = TestClient(server.create_app(factory))
        client.seen = seen
        return client
    return _make


def ask(client, question="How many companies?", **kw):
    r = client.post("/api/ask", json={"question": question, "database": "file_saas_demo"} | kw)
    if r.status_code != 200:
        return r, []
    return r, [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]


def test_ask_streams_steps_then_the_answer(make):
    client = make()
    _, events = ask(client)
    kinds = [e.get("kind", e["type"]) for e in events]
    assert kinds == ["thinking", "model", "tool", "result", "thinking", "model", "tool", "result", "done"]
    done = events[-1]
    assert done["output"]["answer"] == "There are 120 companies."
    assert done["queries"][0]["rows"] == [[120]]
    assert done["output"]["number_check"]["matched"] == ["120"]
    trace = client.get(f"/api/runs/{done['run_id']}/trace")
    assert trace.status_code == 200 and '"run_end"' in trace.text


def test_follow_up_sees_the_conversation_but_only_on_the_same_database(make, tmp_path):
    llm = FakeLLM(answers() * 3)
    client = make(llm)
    cid = ask(client)[1][-1]["conversation"]
    assert ask(client, "And now?", conversation=cid)[1][-1]["conversation"] == cid
    users = [m["content"] for m in llm.requests[2]["messages"] if m["role"] == "user"]
    assert users == ["How many companies?", "And now?"]
    build(tmp_path / "data" / "other.sqlite")
    assert ask(client, "Other", conversation=cid, database="file_other")[1][-1]["conversation"] != cid


def test_own_key_is_used_and_never_written_down(make, tmp_path):
    client = make()
    r, events = ask(client, provider="anthropic", api_key="sk-secret-123")
    assert client.seen[-1] == ("anthropic", "claude-opus-5-6", "sk-secret-123")
    written = "".join(p.read_text() for p in (tmp_path / "traces").iterdir())
    assert "sk-secret" not in r.text + written


def test_visitors_cannot_redirect_the_servers_key(make):
    client = make()
    ask(client, model="something-expensive", provider="anthropic")   # no key of their own
    assert client.seen[-1] == ("azure", "gpt-5-mini", None)
    assert ask(client, provider="compatible", api_key="k")[0].status_code == 400


def test_unknown_database_and_paths_are_404(make):
    client = make()
    for bad in ("file_nope", "../../etc/passwd", "up_../../../x", "postgres"):
        assert ask(client, database=bad)[0].status_code == 404
    assert client.get("/api/runs/..%2f..%2fsecret/trace").status_code == 404


def upload(client, name, data):
    return client.post("/api/uploads", params={"filename": name}, content=data,
                       headers={"Content-Type": "application/octet-stream"})


def test_csv_upload(make):
    client = make()
    r = upload(client, "my sales.csv", "Region,Zip,Sales,Sales\nNorth,01234,1.5,3\nSouth,,2,\n".encode())
    db = r.json()
    table = client.get(f"/api/databases/{db['id']}/schema").json()[0]
    assert table["name"] == "my_sales" and table["rows"] == 2
    assert [(c["name"], c["type"]) for c in table["columns"]] == [
        ("Region", "TEXT"), ("Zip", "TEXT"), ("Sales", "REAL"), ("Sales_2", "INTEGER")]
    assert db["id"] not in client.get("/api/databases").text      # private to the uploader


@pytest.mark.parametrize("name,data", [
    ("x.csv", b""), ("x.csv", b"only,a,header\n"), ("x.exe", b"MZ"), ("x.sqlite", b"SQLite format 3\x00garbage"),
])
def test_bad_uploads_are_refused_and_removed(make, tmp_path, name, data):
    client = make()
    r = upload(client, name, data)
    assert r.status_code == 400 and r.json()["detail"]
    assert list((tmp_path / "data" / "uploads").iterdir()) == []


def test_uploads_can_be_turned_off(make):
    assert upload(make(AGENT_ALLOW_UPLOADS="false"), "x.csv", b"a\n1").status_code == 403


def test_password(make):
    client = make(AGENT_PASSWORD="open sesame")
    assert client.get("/api/databases").status_code == 401
    assert client.get("/").status_code == 401
    assert client.get("/api/databases", auth=("any", "wrong")).status_code == 401
    assert client.get("/api/databases", auth=("any", "open sesame")).status_code == 200
    assert client.get("/api/health").status_code == 200


def test_daily_cap_blocks_the_servers_key_but_not_your_own(make):
    client = make(AGENT_DAILY_CAP_USD="0.05")       # less than one run's maximum
    assert ask(client)[0].status_code == 429
    assert ask(client, provider="openai", api_key="k")[0].status_code == 200


def test_budget_returns_what_a_run_did_not_spend():
    b = DailyBudget(1.0)
    assert b.reserve(0.6) and not b.reserve(0.6)
    b.settle(0.6, 0.1)
    assert b.reserve(0.6)


def test_run_slots_are_given_back(make):
    client = make(AGENT_MAX_CONCURRENT="1")
    for _ in range(3):
        assert ask(client)[0].status_code == 200
        time.sleep(0.05)


def test_foreign_host_names_are_refused():
    client = TestClient(server.create_app(allowed_hosts=["localhost"]), base_url="http://evil.example")
    assert client.get("/api/health").status_code == 400


def test_every_recorded_example_replays(make):
    client = make()
    listed = client.get("/api/examples").json()
    assert len(listed) == len(server.EXAMPLES)
    for x in listed:
        body = client.get(f"/api/examples/{x['id']}").json()
        assert body["note"] and body["events"][0]["type"] == "start" and body["events"][-1]["type"] == "done"


def test_page_is_served_with_a_content_policy(make):
    r = make().get("/")
    assert "Ask your data a question" in r.text
    assert "default-src 'self'" in r.headers["content-security-policy"]


def test_cancelled_run_makes_no_more_model_calls(tmp_path):
    from agent.config import Config
    from agent.loop import Agent
    from agent.tracer import NullTracer
    llm = FakeLLM(answers())
    res = Agent(Config(), llm, NullTracer(), cancelled=lambda: bool(llm.requests)).run(
        "q", str(build(tmp_path / "d.sqlite")))
    assert res.output["stop_reason"] == "cancelled"
    assert len(llm.requests) == 1
