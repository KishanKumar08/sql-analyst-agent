"""
Trace every number in an answer back to the query results.

The provenance check in tools.py proves the cited SQL ran. It does not prove
the answer says what the SQL returned. This does, without a model call.
Each number in the answer ends up in one of three groups:

  matched     equals a value a query returned, at the precision it is written
              in ("$2.3K" matches 2,328.60), a row count, a constant in the
              SQL, or a number the user typed in the question
  calculated  not returned directly, but one simple step away: a column
              total or average, a difference, a share or % change, a unit
              conversion (cents, milliseconds, fraction to percent)
  unmatched   neither. Possibly invented, possibly real arithmetic we don't
              recognise. Either way a reader should not trust it blindly.

"calculated" is the loose group: with enough values, some pair will land near
any number. So values are only combined within one column, when it is short.

Small whole numbers (say, under 20) are weak evidence: some ID or count nearly
always equals them. Money, percentages and larger counts are where this works.

What this can't see at all: a right number attached to the wrong thing ("Canada
earned $523" when that was the USA), or SQL that asks the wrong question.
"""
import itertools
import math
import re

_NUMBER = re.compile(
    r"(?<![\w.])[-−+]?[$€£₹]?\s?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:\s?(%|k\b|m\b|bn\b|thousand\b|million\b|billion\b))?", re.I)
_SCALE = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6, "bn": 1e9, "billion": 1e9}
_LIST_MARKER = re.compile(r"(?:(?<=^)|(?<=[\n;:,.(]\s)|(?<=[\n(]))\s*#?\d{1,2}[.)](?=\s)")
_UNITS = (100, 1000, 60, 3600, 60_000, 3_600_000)
_MAX_VALUES_FOR_PAIRS = 12


def _numbers_in(text: str) -> list[tuple[str, float, float]]:
    """(as written, value, tolerance implied by how it was written)"""
    out = []
    for m in _NUMBER.finditer(text):
        digits, suffix = m[1], (m[2] or "").lower()
        scale = _SCALE.get(suffix, 1)
        decimals = len(digits.split(".")[1]) if "." in digits else 0
        # Accept rounding or truncation in the last written digit.
        tol = 10 ** -decimals * scale * (1.0 if decimals or scale > 1 else 0.5)
        out.append((m[0].strip(), float(digits.replace(",", "")) * scale, tol))
    return out


def _as_number(v) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(v) else None
    return None


def check(answer: str, results: list[dict], question: str = "", known: tuple = ()) -> dict:
    """`results` are query results ({"columns", "rows", "row_count"}); `known`
    are other numbers the model was given, such as table row counts."""
    cells: list[float] = []
    columns: list[list[float]] = []
    texts: set[str] = set()
    from_text: list[float] = []
    for r in results:
        for col in zip(*r["rows"]):
            nums = [n for n in map(_as_number, col) if n is not None]
            cells += nums
            columns.append(nums)
            texts |= {v for v in col if isinstance(v, str)}
        cells.append(float(r["row_count"]))
    for t in texts:   # years and dates inside text cells: "2010-01-08"
        from_text += [abs(float(n)) for n in re.findall(r"\d+(?:\.\d+)?", t)]

    # Digits that belong to a returned name ("Company 042") are not claims.
    text = answer
    for t in sorted((t for t in texts if len(t) > 2 and re.search(r"\d", t)), key=len, reverse=True):
        text = text.replace(t, " ")
    text = _LIST_MARKER.sub(" ", text)

    direct = [abs(v) for v in cells] + from_text + [abs(float(k)) for k in known if k is not None]
    direct += [abs(v) for _, v, _ in _numbers_in(question)]
    plain, percent = _derived(columns)

    # Constants in the SQL are the model's own method ("divided by 60000").
    direct += [abs(float(n)) for r in results
               for n in re.findall(r"(?<![\w.])\d+(?:\.\d+)?", r.get("sql", ""))]

    # "up 7% on 2009" is fair when a query compared 2010 with the year before.
    plain += [v + step for v in direct if 1900 <= v <= 2100 and v == int(v) for step in (-1, 1)]

    out = {"matched": [], "calculated": [], "unmatched": []}
    for written, value, tol in _numbers_in(text):
        slack = tol + 1e-9 * max(1.0, value)
        if any(abs(value - v) <= slack for v in direct):
            group = "matched"
        elif any(abs(value - v) <= slack for v in (percent if written.endswith("%") else plain)):
            group = "calculated"
        else:
            group = "unmatched"
        if written not in out[group]:
            out[group].append(written)
    return out


def _derived(columns: list[list[float]]) -> tuple[list[float], list[float]]:
    """(plain numbers, percentages) one step away from the results. Values are
    only combined within a column: subtracting an ID from a price is noise."""
    plain, percent = [], []
    for col in columns:
        values = list(dict.fromkeys(col))
        totals = [sum(col), sum(col) / len(col)] if len(col) > 1 else []
        plain += [abs(t) for t in totals]
        plain += [abs(v) / u for v in values + totals for u in _UNITS]
        percent += [abs(v) * 100 for v in values + totals]
        if len(values) <= _MAX_VALUES_FOR_PAIRS:
            for a, b in itertools.permutations(values + totals[:1], 2):
                plain.append(abs(a - b))
                if b:
                    percent += [abs(a / b) * 100, abs((a - b) / b) * 100]
    return plain, percent
