"""
Trace events -> what the browser needs to see.

The live stream and the recorded examples both go through here, so a replayed
trace looks exactly like the run did.
"""
import json
import re
from pathlib import Path

from ..grounding import check
from ..tools import normalize_sql


def to_step(event: dict) -> dict | None:
    kind = event["type"]
    if kind == "llm_request":
        return {"type": "step", "kind": "thinking", "turn": event["turn"]}
    if kind == "llm_response":
        u = event["usage"]
        return {"type": "step", "kind": "model", "turn": event["turn"], "ms": event["latency_ms"],
                "tokens": u["input_tokens"] + u["output_tokens"], "cached": u["cached_tokens"],
                "retries": len(event["retries"])}
    if kind == "tool_call":
        args = event["arguments"]
        if isinstance(args, str):
            try:
                args = json.loads(args or "{}")
            except json.JSONDecodeError:
                args = {}
        if not isinstance(args, dict):
            args = {}
        return {"type": "step", "kind": "tool", "tool": event["tool"], "id": event.get("call_id"),
                "sql": args.get("sql"), "table": args.get("table_name")}
    if kind == "tool_result":
        r = event["result"]
        step = {"type": "step", "kind": "result", "tool": event["tool"], "id": event["call_id"],
                "ok": event["ok"], "ms": event["latency_ms"]}
        if event["ok"]:
            return step | {"rows": r.get("row_count")}
        return step | {"error_type": r.get("error_type"), "error": r.get("message")}
    if kind == "limit_reached":
        return {"type": "step", "kind": "limit", "reason": event["reason"]}
    if kind == "compaction":
        return {"type": "step", "kind": "compaction", "count": event["results_compacted"]}
    return None


def to_done(output: dict, stats: dict, evidence: dict, **extra) -> dict:
    """`queries` are the ones the answer cites, in the order it cites them."""
    cited = [evidence[k] for k in map(normalize_sql, output["sql_used"]) if k in evidence]
    return {"type": "done", "output": output, "stats": stats, "queries": cited, **extra}


def replay(path: Path) -> list[dict]:
    """A recorded trace file as the list of events its run would have streamed."""
    out, evidence, sql, known, question = [], {}, {}, set(), ""
    for line in path.read_text(encoding="utf-8").splitlines():
        e = json.loads(line)
        step = to_step(e)
        if step:
            out.append(step)
        if e["type"] == "run_start":
            question = e["question"]
            out.insert(0, {"type": "start", "question": question, "db": Path(e["db"]).name, "model": e["model"]})
        elif e["type"] == "schema_preload":
            known |= {int(n) for n in re.findall(r"\((\d+) rows\)", e.get("schema") or "")}
        elif e["type"] == "tool_call" and e["tool"] == "run_sql":
            sql[e["call_id"]] = step["sql"]
        elif e["type"] == "tool_result" and e["tool"] == "run_sql" and e["ok"]:
            r, q = e["result"], sql.get(e["call_id"]) or ""
            evidence[normalize_sql(q)] = {"sql": q.strip(), **{k: r[k] for k in (
                "columns", "rows", "row_count", "truncated", "elapsed_ms")}}
        elif e["type"] == "run_end":
            output = e["output"]
            # Older traces predate the number check, so run it now.
            output.setdefault("number_check", check(output["answer"], list(evidence.values()),
                                                    question, tuple(known)))
            out.append(to_done(output, {"price_known": True} | e["stats"], evidence, run_id=None))
    return out
