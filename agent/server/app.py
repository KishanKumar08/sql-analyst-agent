"""
HTTP layer. Runs happen in worker threads; the browser follows along over a
server-sent-event stream fed by the tracer.

Server settings (all optional environment variables):
  AGENT_DATA_DIR          folder with .sqlite files to offer (default: data)
  DATABASE_URL            a postgres:// URL to offer as well
  AGENT_PASSWORD          ask for this password (any username) on every request
  AGENT_ALLOW_UPLOADS     true/false (default: true)
  AGENT_DAILY_CAP_USD     daily spend limit for the server's own key (default: 0, off)
  AGENT_MAX_CONCURRENT    runs at the same time (default: 4)
  AGENT_ALLOWED_HOSTS     comma-separated Host names to accept
"""
import asyncio
import base64
import logging
import os
import re
import secrets
import threading
import uuid
from contextlib import suppress
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ..config import DEFAULT_MODELS, Config
from ..db import QueryError
from ..llm import make_llm, to_json
from ..loop import Agent
from ..tracer import Tracer
from . import events
from .databases import Databases
from .state import Conversation, Conversations, DailyBudget

log = logging.getLogger("agent.server")
STATIC = Path(__file__).parent / "static"
SAMPLES = Path(__file__).resolve().parents[2] / "traces" / "samples"
MAX_UPLOAD_BYTES = 50_000_000

# id -> (trace file, title, what to notice)
EXAMPLES = {
    "tie": ("01-q8-tie-handled", "A 41-way tie, reported as a tie",
            "A careless answer would name one track as the winner. 41 tracks share first place."),
    "unanswerable": ("02-q10-unanswerable", "Says no when the data can't answer",
                     "The database has sale prices but no costs, so a profit margin can't be worked out."),
    "other-db": ("06-other-database-saas", "A database it was never tuned for",
                 "No declared foreign keys, a table name with a space, and money stored in cents."),
    "limit": ("05-LIMIT-q6-reverification-loop-v2", "Hits a limit and still answers",
              "The agent kept re-checking itself until it ran out of turns, then had to submit what it had."),
    "failure": ("03-FAILED-q10-proxy-cost-low-effort", "A failure: confident and wrong",
                "This answer is wrong. It used the sale price as the cost. Every number does match a query "
                "result, which shows what the number check can't catch: a query that asks the wrong thing."),
}


_replay = lru_cache(maxsize=len(EXAMPLES))(events.replay)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    database: str = Field(max_length=100)
    conversation: str | None = Field(None, max_length=100)
    provider: str | None = None
    model: str | None = Field(None, max_length=100)
    api_key: str | None = Field(None, max_length=500)


class Guard:
    """Security headers and the optional password, as plain ASGI so that
    streaming and client disconnects are left alone."""

    HEADERS = [
        (b"content-security-policy", b"default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
                                     b"base-uri 'none'; form-action 'self'"),
        (b"x-content-type-options", b"nosniff"),
        (b"referrer-policy", b"no-referrer"),
    ]

    def __init__(self, app, password: str | None):
        self.app, self.password = app, password

    def _allowed(self, scope) -> bool:
        if not self.password or scope["path"] == "/api/health":
            return True
        header = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        with suppress(ValueError):
            given = base64.b64decode(header.removeprefix("Basic ")).split(b":", 1)[-1]
            return secrets.compare_digest(given, self.password.encode())
        return False

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message["headers"], *self.HEADERS]
            await send(message)

        if self._allowed(scope):
            return await self.app(scope, receive, send_with_headers)
        await send_with_headers({"type": "http.response.start", "status": 401,
                                 "headers": [(b"www-authenticate", b'Basic realm="SQL Analyst"')]})
        await send({"type": "http.response.body", "body": b"password required"})


def _flag(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def create_app(llm_factory=make_llm, allowed_hosts: list[str] | None = None) -> FastAPI:
    app = FastAPI(title="SQL Analyst Agent", docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json")
    dbs = Databases(Path(os.getenv("AGENT_DATA_DIR", "data")), os.getenv("DATABASE_URL"))
    chats = Conversations()
    budget = DailyBudget(float(os.getenv("AGENT_DAILY_CAP_USD") or 0))
    slots = threading.BoundedSemaphore(int(os.getenv("AGENT_MAX_CONCURRENT") or 4))
    uploads_on = _flag("AGENT_ALLOW_UPLOADS", True)
    env_hosts = [h.strip() for h in os.getenv("AGENT_ALLOWED_HOSTS", "").split(",") if h.strip()]

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=env_hosts or allowed_hosts or ["*"])
    app.add_middleware(Guard, password=os.getenv("AGENT_PASSWORD"))

    @app.get("/api/health")
    def health():
        return {"ok": True}

    @app.get("/api/config")
    def config():
        cfg = Config.from_env()
        return {
            "provider": cfg.provider, "model": cfg.model,
            "ready": getattr(make_llm(cfg), "setup_error", None) is None,
            # The other two need an endpoint, which only the server's owner may set.
            "own_key_providers": {p: DEFAULT_MODELS[p] for p in ("openai", "anthropic")},
            "uploads": uploads_on, "max_upload_mb": MAX_UPLOAD_BYTES // 1_000_000,
            "limits": {"turns": cfg.max_turns, "cost_usd": cfg.max_cost_usd, "seconds": cfg.max_wall_s},
        }

    @app.get("/api/databases")
    def databases():
        return dbs.listing()

    @app.get("/api/databases/{db_id}/schema")
    def schema(db_id: str):
        try:
            return dbs.schema(db_id)
        except KeyError:
            raise HTTPException(404, "This database is no longer available.") from None
        except (ValueError, FileNotFoundError, QueryError):
            log.exception("schema failed")
            raise HTTPException(502, "Could not read this database.") from None

    @app.post("/api/uploads")
    async def upload(request: Request, filename: str):
        if not uploads_on:
            raise HTTPException(403, "Uploads are turned off on this server.")
        if request.headers.get("content-type") != "application/octet-stream":
            raise HTTPException(415, "Send the file as application/octet-stream.")
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_UPLOAD_BYTES:
                raise HTTPException(413, f"The file is larger than {MAX_UPLOAD_BYTES // 1_000_000} MB.")
        try:
            return await run_in_threadpool(dbs.add_upload, bytes(raw), filename)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        except QueryError:
            raise HTTPException(400, "This file could not be read as a database.") from None

    @app.get("/api/examples")
    def examples():
        return [{"id": k, "title": title} for k, (f, title, _) in EXAMPLES.items()
                if (SAMPLES / f"{f}.jsonl").is_file()]

    @app.get("/api/examples/{example_id}")
    def example(example_id: str):
        path = SAMPLES / f"{EXAMPLES[example_id][0]}.jsonl" if example_id in EXAMPLES else None
        if not path or not path.is_file():
            raise HTTPException(404, "No such example.")
        return {"note": EXAMPLES[example_id][2], "events": _replay(path)}

    @app.get("/api/runs/{run_id}/trace")
    def trace(run_id: str):
        path = Path(Config.from_env().trace_dir) / f"run-{run_id}.jsonl"
        if not re.fullmatch(r"[0-9a-f]{32}", run_id) or not path.is_file():
            raise HTTPException(404, "No such run.")
        return FileResponse(path, media_type="application/x-ndjson", filename=path.name)

    @app.post("/api/ask")
    async def ask(req: AskRequest):
        try:
            target = dbs.target(req.database)
        except KeyError:
            raise HTTPException(404, "This database is no longer available.") from None
        own_key = bool(req.api_key)
        if own_key:
            if req.provider not in ("openai", "anthropic"):
                raise HTTPException(400, "Choose OpenAI or Anthropic to use your own key.")
            cfg = Config.from_env(provider=req.provider, model=req.model or None)
        else:
            cfg = Config.from_env()   # the server's key: its owner chooses the model
        reserved = 0.0
        if not own_key and budget.cap:
            if cfg.price is None:
                raise HTTPException(503, "A daily cap is set but this model's price is unknown. "
                                         "Set AGENT_PRICE_INPUT and AGENT_PRICE_OUTPUT.")
            reserved = cfg.max_cost_usd
        if not slots.acquire(blocking=False):
            raise HTTPException(429, "Too many questions are running right now. Try again in a moment.")
        if reserved and not budget.reserve(reserved):
            slots.release()
            raise HTTPException(429, "Today's shared budget is used up. Add your own API key to continue.")

        loop, queue, cancel = asyncio.get_running_loop(), asyncio.Queue(), threading.Event()

        def emit(item):
            with suppress(RuntimeError):   # the event loop is gone: server shutting down
                loop.call_soon_threadsafe(queue.put_nowait, item)

        def on_trace(e):
            step = events.to_step(e)
            if step:
                emit(step)

        def work():
            cost = reserved   # if the run dies before reporting a cost, assume the worst
            try:
                run_id = uuid.uuid4().hex
                history, evidence = chats.load(req.conversation, req.database, (cfg.provider, cfg.model))
                agent = Agent(cfg, llm_factory(cfg, req.api_key), Tracer(cfg.trace_dir, run_id, on_trace),
                              cancelled=cancel.is_set)
                res = agent.run(req.question.strip(), target, history, evidence)
                cost = res.stats.cost_usd
                cid = req.conversation
                if res.output["status"] != "failed":
                    cid = chats.save(cid, Conversation(req.database, (cfg.provider, cfg.model),
                                                       res.messages, res.evidence))
                emit(events.to_done(res.output, asdict(res.stats), res.evidence, run_id=run_id, conversation=cid,
                                    model=cfg.model))
            except Exception:
                log.exception("run failed")
                emit({"type": "error", "message": "Something went wrong on the server. Check its log."})
            finally:
                if reserved:
                    budget.settle(reserved, cost)
                slots.release()
                emit(None)

        threading.Thread(target=work, daemon=True).start()

        async def stream():
            try:
                while True:
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=15)
                    except TimeoutError:
                        yield ": still working\n\n"   # keeps proxies from closing the connection
                        continue
                    if item is None:
                        return
                    yield f"data: {to_json(item)}\n\n"
            finally:
                cancel.set()   # browser closed or pressed Stop: no more model calls

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
    return app


def serve(host: str, port: int) -> int:
    import uvicorn

    local = host in ("127.0.0.1", "localhost", "::1")
    if not local and not os.getenv("AGENT_PASSWORD"):
        print("warning: anyone who can reach this address can query your databases and spend your API key. "
              "Set AGENT_PASSWORD, or AGENT_DAILY_CAP_USD for a public demo.")
    # Accepting only local Host names stops other websites from reaching this
    # server through the user's browser (DNS rebinding).
    app = create_app(allowed_hosts=["localhost", "127.0.0.1", "[::1]"] if local else None)
    print(f"SQL Analyst: http://{'localhost' if local else host}:{port}", flush=True)
    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0
