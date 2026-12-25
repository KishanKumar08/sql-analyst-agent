# SQL Analyst Agent

Ask a database a question in plain English. Get the answer, the SQL behind it, and a check that every number in the answer came from a query.

![The app answering a question, with a chart and the SQL it ran](assets/screenshot.jpg)

Text-to-SQL is the easy part. The hard part is knowing when to trust the answer. This project is an agent loop written from scratch, with no agent framework, built around that problem:

- **It checks its own numbers.** Each number in an answer is traced to a query result. If one has no source, the answer goes back to the model once, then is shown flagged and marked low confidence.
- **It can't change your data.** Reads only, enforced by the database engine rather than the prompt, and tested against 39 write and escape attempts.
- **It says no.** When the data can't answer the question, it says what is missing instead of guessing.
- **It stops.** Every run has a limit on turns, tokens, cost and time, and still returns an answer when it hits one.
- **It shows its work.** Every model call, query and cost is recorded in a trace you can open.

## Set it up

It takes four steps and runs on macOS, Linux and Windows. You don't need to install Python yourself.

**1. Install [uv](https://docs.astral.sh/uv/)**, which handles Python and the packages.

macOS or Linux:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Windows (PowerShell):

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Then open a new terminal so it finds `uv`.

**2. Get the code**

```bash
git clone https://github.com/KishanKumar08/sql-analyst-agent.git
cd sql-analyst-agent
uv sync
```

**3. Add the two sample databases**, a music store and a software company (optional)

```bash
uv run python scripts/fetch_db.py
uv run python scripts/make_demo_db.py
```

**4. Start it**

```bash
uv run agent serve
```

Open http://localhost:8000, click **Add API key**, paste your OpenAI or Anthropic key, and ask a question. No key yet? Open one of the **Recorded runs** on the left to see how it works.

Press `Ctrl+C` in the terminal to stop it.

### Save your key

A key typed into the page is forgotten when you close the tab. To keep it, copy the example settings file, open `.env` in an editor, and fill in one provider:

```bash
cp .env.example .env
```

Restart the app afterwards. Git ignores `.env`, so your key won't be committed.

### Run it with Docker instead

```bash
docker compose up --build
```

Then open http://localhost:8000.

### If something goes wrong

| Problem | Fix |
|---|---|
| `uv: command not found` | Open a new terminal after installing uv |
| `address already in use` | Pick another port: `uv run agent serve --port 8001` |
| `missing environment variables` | Add a key in the page or in `.env`, then restart |
| A sample database is missing | Run step 3, then restart |

### Use your own data

| Data | How |
|---|---|
| CSV or SQLite file | Upload it in the page, or put `.sqlite` files in `data/` |
| PostgreSQL | Set `DATABASE_URL` in `.env`. Use a role that only has `SELECT` |

### Choose a model

| Provider | Set in `.env` | Default model |
|---|---|---|
| OpenAI | `OPENAI_API_KEY` | `gpt-5-mini` |
| Anthropic | `ANTHROPIC_API_KEY` | `claude-opus-5-6` |
| Azure OpenAI | `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY` | `gpt-5-mini` |
| Ollama, vLLM, any compatible server | `AGENT_BASE_URL`, `AGENT_MODEL` | none |

`AGENT_MODEL` changes the model. Every other setting is in [agent/config.py](agent/config.py) and can be set as `AGENT_<NAME>`.

### From the command line

```bash
uv run agent ask "Which genre has the most tracks?" --db data/Chinook_Sqlite.sqlite
uv run agent chat --db data/Chinook_Sqlite.sqlite     # follow-up questions
uv run agent trace traces/samples/01-q8-tie-handled.jsonl
```

`ask` prints JSON to stdout, so it works in scripts.

## How it works

```mermaid
flowchart LR
  Q[Question] --> L{Budget left?}
  L -- yes --> M[Model picks a step]
  M --> T[Read-only query]
  T --> L
  M --> C{Answer checks}
  C -- "a check fails" --> L
  C -- pass --> A[Answer and evidence]
  L -- no --> F[Forced final answer] --> A
```

[ARCHITECTURE.md](ARCHITECTURE.md) covers the design and its trade-offs. [ENGINEERING_NOTES.md](ENGINEERING_NOTES.md) is the log of what broke while building it.

## Does it work?

**The number check**, measured by replaying 189 recorded correct answers and planting wrong numbers in them (`uv run python -m eval.replay_numbers`, no API key needed):

| | Result |
|---|---|
| False alarms on correct answers | 1.1% |
| Planted errors caught: money, decimals, numbers from 20 up | 94% |
| Planted errors caught: whole numbers under 20 | 28% |

The rules were tuned on these same recordings, so expect somewhat worse on new data. Small whole numbers are hard because some ID or count nearly always equals them.

**The answers.** The first version passed 30 of 30 runs on 10 questions about the Chinook database, at $0.0022 and 10 seconds per question (gpt-5-mini). Those are questions I studied closely, so read it as a regression test, not as accuracy. The prompt and checks have changed since, and that score has not been re-measured yet.

A second suite asks 10 held-out questions about a different database, with traps such as prices in cents. It has no recorded results yet.

```bash
uv run python -m eval.run_eval                 # Chinook, 10 questions x 3
uv run python -m eval.run_eval --suite saas    # held-out questions
```

## What it can't do

- The number check can't tell that a query asked the wrong thing. The recorded run "A failure: confident and wrong" shows one.
- The database schema, two sample rows per table and query results are sent to the model provider. Email addresses and phone numbers in `+` format are masked in the sample rows, but not in query results. For sensitive data, use a local model.
- Schemas over about 12,000 characters are explored table by table, which is slower.
- One server process. Conversations and the daily spending count live in memory.

## Put it online

`agent serve` listens on your own machine only. Before opening it to others:

| Setting | Why |
|---|---|
| `AGENT_PASSWORD` | Without it, anyone with the address can query your databases |
| `AGENT_DAILY_CAP_USD` | For a public demo: limits what visitors spend on your key |
| `AGENT_ALLOW_UPLOADS=false` | For a public demo: no strangers' files on your server |
| `AGENT_ALLOWED_HOSTS` | Your domain name |

Serve it over HTTPS, since the page can send API keys. Also set a spending limit with your model provider.

## Development

```bash
uv run pytest            # no API calls; Postgres tests need TEST_DATABASE_URL
uv run ruff check .
```

MIT licensed.
