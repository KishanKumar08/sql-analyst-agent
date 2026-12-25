# Architecture

## The pieces

```
agent/
  loop.py          the agent loop: budgets, stop conditions, forced final answer, fallback
  tools.py         the four tools, argument validation, checks on the submitted answer
  grounding.py     traces each number in an answer to a query result
  context.py       trims results for the model, compacts old turns
  prompts.py       system prompt (nothing database-specific in it)
  privacy.py       finds and masks contact details
  tracer.py        one JSONL file per run
  config.py        every limit and setting
  db/              Database interface; SQLite and PostgreSQL engines
  llm/             provider adapters: OpenAI-style and Anthropic; prices
  server/          JSON API, event stream, static web page
  cli.py           serve / ask / chat / trace
eval/              question suites, graders, runner, offline check of grounding.py
```

Dependencies point one way: `server` and `cli` use `loop`; `loop` uses `tools`, `db` and `llm`; those know nothing about each other's insides. Adding a database engine or a provider means one new file and one line in its package's `__init__.py`.

## One question, start to finish

1. The browser posts to `/api/ask`. The server resolves the database id, reserves the run's maximum cost if a daily cap is set, and starts a worker thread.
2. The loop reads the schema (cached) into the system prompt and calls the model.
3. The model calls tools. Failures come back to it as data with a hint, never as an exception.
4. Before every model call the loop projects the cost of the next step. At 85% of any budget it stops exploring and forces a final answer from the reserve.
5. `submit_answer` goes through the checks below. A rejected answer is just another tool error, so the model can fix it.
6. Each trace event is also sent to the browser as a server-sent event. Closing the tab or pressing Stop prevents further model calls.

## Decisions

**Checks live in code, not in the prompt.** Early on the model was told not to include customer emails, and did it anyway. A rule that matters is enforced when the answer is submitted:

| Check | On failure |
|---|---|
| Every cited query really ran in this conversation | Rejected until fixed |
| No contact details unless the question asks for them | Rejected until fixed |
| Every number matches a result, or is one simple step from one | Rejected once, then shown flagged with low confidence |

The number check gives in after one try because it can be wrong: unusual but valid arithmetic has no match. A check with false alarms must not be able to trap a run.

**No second model as a judge.** Asking another model whether an answer looks right adds cost, delay and a second thing to distrust. Comparing numbers is free, repeatable and explainable. The price is that it only sees numbers, not meaning.

**Read-only is enforced by the engine.** Neither engine trusts a "starts with SELECT" test.

| | SQLite | PostgreSQL |
|---|---|---|
| Main barrier | authorizer callback allows reads only | query wrapped in `SELECT * FROM (...)`, so the server's parser accepts only a query |
| Second barrier | file opened `mode=ro`, `query_only` | `READ ONLY` transaction, always rolled back |
| One statement | driver refuses more | prepared statement refuses more |
| Time | progress handler | `statement_timeout`, `lock_timeout` |
| Size | row cap, 20 MB per value | row cap in SQL |
| Weakest point | | functions that read files are blocked by name, so also use a `SELECT`-only role |

**One internal message format.** The loop speaks the Chat Completions format and the Anthropic adapter translates. The one leak is Claude's signed thinking blocks: they must be replayed unchanged and become invalid when history is edited. They ride along under a private key, and compaction removes them.

**Unknown prices stay unknown.** A model missing from the price table shows "cost unknown" and turns the cost budget off, rather than showing a made-up figure. Turn, token and time limits still apply.

**The page has no build step.** Plain HTML, CSS and JavaScript modules, so cloning and running needs only Python. Everything from the server is inserted as text, and the content security policy allows no inline or third-party code.

**Visitors' keys pass through and are not kept.** A key typed into the page lives in that browser tab, is sent with each question, and is never logged or traced. Only OpenAI and Anthropic are offered there: a visitor-supplied endpoint would let anyone make the server call any address.

**Text in the database is untrusted.** A cell can contain "ignore your instructions". The prompt says to treat it as data, but the real protection is that the only thing the agent can do is read.

## Limits of this design

State is in memory in one process. To run several, conversations and the daily budget would move to something shared such as Redis or Postgres, and runs to a queue. That isn't worth its weight until there is traffic to justify it.
