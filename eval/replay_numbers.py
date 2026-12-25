"""
Measure the number check (agent/grounding.py) on recorded runs, offline.

    uv run python -m eval.replay_numbers

Reads every eval trace in traces/, rebuilds the query results each answer was
based on, and asks two questions:

  false alarms   on runs the graders passed, how often does the check flag a
                 number that is actually fine?
  catch rate     change one number in the answer to a wrong one: how often
                 is the change flagged?

No model calls, so it is free and gives the same result every time.
"""
import json
import random
import re
import sys
from pathlib import Path

from agent.grounding import check

ROOT = Path(__file__).resolve().parent.parent
_NUM = re.compile(r"(?<![\w.,-])\d[\d,]*(?:\.\d+)?(?![\w%])")


def load_runs():
    passed = {}
    for f in (ROOT / "eval" / "results").glob("*.json"):
        for r in json.loads(f.read_text())["runs"]:
            passed[r["trace"]] = r["passed"]
    for path in sorted((ROOT / "traces").glob("eval-*/run-*.jsonl")):
        events = [json.loads(line) for line in path.read_text().splitlines()]
        end = next((e for e in events if e["type"] == "run_end"), None)
        if not end or not passed.get(str(path.relative_to(ROOT))) or not end["output"]["answerable"]:
            continue
        results, known, sql = [], set(), {}
        for e in events:
            if e["type"] == "schema_preload" and e.get("schema"):
                known |= {int(n) for n in re.findall(r"\((\d+) rows\)", e["schema"])}
            if e["type"] == "tool_call" and e["tool"] == "run_sql" and "call_id" in e:
                sql[e["call_id"]] = json.loads(e["arguments"]).get("sql", "")
            if e["type"] != "tool_result" or not e["ok"]:
                continue
            if e["tool"] == "run_sql":
                results.append(e["result"] | {"sql": sql.get(e["call_id"], "")})
            elif e["tool"] == "list_tables":
                known |= {t["rows"] for t in e["result"]["tables"]}
            elif e["tool"] == "describe_table":
                known.add(e["result"]["row_count"])
        yield path, events[0]["question"], end["output"]["answer"], results, tuple(known)


def corrupt(answer: str, rnd: random.Random) -> tuple[str, bool] | None:
    """Change one number by 3-60%, keeping its format. Also says whether it
    was a small whole number (under 20), which are much harder to check."""
    spots = [m for m in _NUM.finditer(answer) if float(m[0].replace(",", "")) >= 5]
    if not spots:
        return None
    m = rnd.choice(spots)
    raw = m[0].replace(",", "")
    decimals = len(raw.split(".")[1]) if "." in raw else 0
    value = float(raw) * (1 + rnd.choice([-1, 1]) * rnd.uniform(0.03, 0.6))
    if not decimals and round(value) == round(float(raw)):
        value += 2
    return (answer[:m.start()] + f"{value:,.{decimals}f}" + answer[m.end():],
            not decimals and float(raw) < 20)


def main() -> int:
    rnd = random.Random(7)
    runs = flagged = 0
    tried, caught = {True: 0, False: 0}, {True: 0, False: 0}
    verbose = "-v" in sys.argv
    for path, question, answer, results, known in load_runs():
        runs += 1
        bad = check(answer, results, question, known)["unmatched"]
        if bad:
            flagged += 1
            if verbose:
                print(f"  flagged {path.parent.name}/{path.name}: {bad}\n    {answer[:300]}")
            continue
        for _ in range(5):
            planted = corrupt(answer, rnd)
            if planted:
                wrong, small = planted
                tried[small] += 1
                caught[small] += bool(check(wrong, results, question, known)["unmatched"])
    total, hits = sum(tried.values()), sum(caught.values())
    print(f"correct answers checked:      {runs}")
    print(f"false alarms:                 {flagged} ({flagged / runs:.1%})")
    print(f"wrong numbers caught:         {hits}/{total} ({hits / total:.1%})")
    for small, label in ((False, "money, decimals, 20 and up"), (True, "whole numbers under 20")):
        if tried[small]:
            print(f"  {label + ':':<28}{caught[small]}/{tried[small]} ({caught[small] / tried[small]:.1%})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
