"""
Second eval suite: the generated SaaS database (agent/demo_db.py).

The Chinook questions were studied closely while the prompts were written,
so a good score there says little about new data. These questions were
written afterwards and nothing has been tuned against them. Keep it that
way: if a run here fails, fix the general behaviour, not the question.

Ground truth is computed with SQL at eval time.
"""
import sqlite3

from .graders import has_number, mentions, norm

QUESTIONS = {
    "S1": "How many companies are based in India?",
    "S2": "What is our most expensive plan and what does it cost per month?",
    "S3": "How many support tickets are still open?",
    "S4": "Which industry has the most companies?",
    "S5": "What percentage of companies have cancelled at some point?",
    "S6": "How many companies have never opened a support ticket?",
    "S7": "On average, how many days does it take to close a support ticket?",
    "S8": "In which year did more companies sign up, 2023 or 2024, and how many signed up that year?",
    "S9": "Why do customers cancel?",
    "S10": "Which support agent closes tickets fastest?",
}


def compute(db_path) -> dict:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)

    def one(sql):
        return conn.execute(sql).fetchone()
    try:
        return {
            "S1": one("SELECT COUNT(*) FROM companies WHERE country = 'India'")[0],
            # Trap: the price column is in cents.
            "S2": one("SELECT label, monthly_price_cents / 100.0 FROM plans ORDER BY 2 DESC LIMIT 1"),
            "S3": one("SELECT COUNT(*) FROM support_tickets WHERE closed IS NULL")[0],
            # Trap: some industries are NULL, which is not an industry.
            "S4": one("SELECT industry, COUNT(*) FROM companies WHERE industry IS NOT NULL "
                      "GROUP BY 1 ORDER BY 2 DESC LIMIT 1"),
            # Trap: "subscription events" has a space, and events are not companies.
            "S5": one("""SELECT 100.0 * COUNT(DISTINCT company_id) / (SELECT COUNT(*) FROM companies)
                         FROM "subscription events" WHERE event_type = 'cancel'""")[0],
            "S6": one("SELECT COUNT(*) FROM companies WHERE id NOT IN (SELECT company_id FROM support_tickets)")[0],
            # Trap: open tickets have no close date and must be left out.
            "S7": one("SELECT AVG(julianday(closed) - julianday(opened)) FROM support_tickets "
                      "WHERE closed IS NOT NULL")[0],
            "S8": one("SELECT substr(signup_date, 1, 4), COUNT(*) FROM companies GROUP BY 1 ORDER BY 2 DESC LIMIT 1"),
            "S9": None,    # no cancellation reasons anywhere
            "S10": None,   # tickets are not linked to agents
        }
    finally:
        conn.close()


def grade(qid: str, o: dict, truth: dict) -> tuple[bool, str]:
    if o.get("status") == "failed":
        return False, f"no answer submitted (stop: {o.get('stop_reason')})"
    t, a = truth[qid], o["answer"]
    if t is None:
        return o["answerable"] is False, "expects answerable=false"
    if qid in ("S2", "S4"):
        ok = mentions(a, t[0]) and has_number(a, t[1], 0.01)
        return ok, f"expects {t[0]}, {t[1]}"
    if qid == "S8":
        ok = has_number(a, float(t[0]), 0) and has_number(a, t[1], 0)
        return ok, f"expects {t[0]} with {t[1]}"
    if qid in ("S5", "S7"):
        # Accept one decimal, or a rounded whole number.
        ok = has_number(a, t, 0.06) or has_number(a, round(t), 0)
        return ok, f"expects about {t:.2f}"
    ok = has_number(a, t, 0) or (t == 0 and "none" in norm(a))
    return ok, f"expects {t}"
