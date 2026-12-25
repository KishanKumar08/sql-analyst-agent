"""The held-out suite: its answers must be unambiguous and its graders strict."""
import sqlite3

import pytest

from agent.demo_db import build
from eval import saas


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    return build(tmp_path_factory.mktemp("d") / "saas.sqlite")


def out(answer, answerable=True):
    return {"status": "complete", "answer": answer, "answerable": answerable}


def test_top_answers_are_not_ties(db):
    c = sqlite3.connect(db)
    for sql in ("SELECT COUNT(*) FROM companies WHERE industry IS NOT NULL GROUP BY industry ORDER BY 1 DESC",
                "SELECT COUNT(*) FROM companies GROUP BY substr(signup_date, 1, 4) ORDER BY 1 DESC"):
        first, second = [r[0] for r in c.execute(sql)][:2]
        assert first > second


def test_right_answers_pass_and_traps_fail(db):
    t = saas.compute(db)
    right = {"S1": f"{t['S1']} companies", "S2": "Enterprise costs $499.00", "S3": f"{t['S3']} open",
             "S4": f"{t['S4'][0]} with {t['S4'][1]}", "S5": f"{t['S5']:.1f}%", "S6": f"{t['S6']} companies",
             "S7": f"{t['S7']:.1f} days", "S8": f"{t['S8'][0]}, with {t['S8'][1]}"}
    for q, a in right.items():
        assert saas.grade(q, out(a), t)[0], (q, a, t[q])
    assert not saas.grade("S2", out("Enterprise costs $49,900"), t)[0]     # cents
    assert not saas.grade("S9", out("Because of price"), t)[0]
    assert saas.grade("S9", out("No reasons are recorded", False), t)[0]
    assert set(t) == set(saas.QUESTIONS)
