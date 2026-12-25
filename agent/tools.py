import json
import re

from . import grounding
from .db import Database, QueryError
from .privacy import ASKS_FOR_CONTACT, find_contacts, mask_contacts

CONFIDENCE = ["high", "medium", "low"]
_TYPES = {"string": str, "boolean": bool, "array": list, "object": dict}

SCHEMAS = {
    "list_tables": {
        "description": "List every table and view in the database with its row count. Start here.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    "describe_table": {
        "description": "Show a table's columns, types, primary key, foreign keys, row count and a few sample rows.",
        "parameters": {
            "type": "object",
            "properties": {"table_name": {"type": "string", "maxLength": 200}},
            "required": ["table_name"],
        },
    },
    "run_sql": {
        "description": (
            "Run ONE read-only SELECT statement and get the rows back. "
            "Results are capped, so aggregate in SQL rather than pulling raw rows."
        ),
        "parameters": {
            "type": "object",
            "properties": {"sql": {"type": "string", "maxLength": 20000}},
            "required": ["sql"],
        },
    },
    "submit_answer": {
        "description": "Submit the final answer. This ends the run.",
        "parameters": {
            "type": "object",
            "properties": {
                "answer": {"type": "string", "maxLength": 4000,
                           "description": "Direct plain-language answer for a business stakeholder, with the "
                                          "key numbers. No SQL here; queries go in sql_used."},
                "sql_used": {"type": "array", "items": {"type": "string"},
                             "description": "Exact text of the run_sql queries whose results support the answer. "
                                            "Only queries you ran with run_sql; list_tables and describe_table "
                                            "calls are not SQL and must not be listed."},
                "assumptions": {"type": "array", "items": {"type": "string"},
                                "description": "Interpretations you had to make. Empty if none."},
                "confidence": {"type": "string", "enum": CONFIDENCE},
                "answerable": {"type": "boolean",
                               "description": "false if the database does not contain the data needed to answer. "
                                              "Using a different column as a stand-in for the missing data does "
                                              "not make it answerable."},
            },
            "required": ["answer", "sql_used", "assumptions", "confidence", "answerable"],
        },
    },
}


def _strict(schema: dict) -> dict:
    """
    Schema as sent to the model in strict mode: the API then guarantees
    every required field is present. Strict mode needs additionalProperties
    false and rejects some keywords (maxLength), which we still enforce
    ourselves in validate().
    """
    if not isinstance(schema, dict):
        return schema
    out = {k: _strict(v) for k, v in schema.items() if k != "maxLength"}
    if schema.get("type") == "object":
        out["additionalProperties"] = False
    if "properties" in schema:
        out["properties"] = {k: _strict(v) for k, v in schema["properties"].items()}
    return out


def openai_tools() -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": n,
                "description": s["description"],
                "parameters": _strict(s["parameters"]), "strict": True
            }
        }
        for n, s in SCHEMAS.items()
    ]


def validate(name: str, args) -> str | None:
    """
    Return an error message, or None if args match the tool's schema.
    """
    schema = SCHEMAS[name]["parameters"]
    if not isinstance(args, dict):
        return "arguments must be a JSON object"
    props = schema["properties"]
    missing = [k for k in schema["required"] if k not in args]
    if missing:
        return f"missing required field(s): {', '.join(missing)}"
    unknown = [k for k in args if k not in props]
    if unknown:
        return f"unknown field(s): {', '.join(unknown)}; allowed: {', '.join(props) or 'none'}"
    for key, spec in props.items():
        if key not in args:
            continue
        v = args[key]
        if not isinstance(v, _TYPES[spec["type"]]):
            return f"'{key}' must be of type {spec['type']}"
        if spec["type"] == "string":
            if not v.strip():
                return f"'{key}' must not be empty"
            if "maxLength" in spec and len(v) > spec["maxLength"]:
                return f"'{key}' is too long (max {spec['maxLength']} characters)"
        if "enum" in spec and v not in spec["enum"]:
            return f"'{key}' must be one of {spec['enum']}"
        if spec["type"] == "array" and not all(isinstance(i, str) for i in v):
            return f"'{key}' must be a list of strings"
    return None


_SQL_TOKENS = re.compile(r"""('(?:[^']|'')*'|"(?:[^"]|"")*")|(?:--[^\n]*|/\*.*?\*/|\s)+""", re.S)


def normalize_sql(sql: str) -> str:
    """
    Same query, written differently -> same key. Whitespace, comments, case
    and a trailing ';' don't matter; anything inside quotes does, because
    'India' and 'INDIA' are different questions.
    """
    out, pos = [], 0
    for m in _SQL_TOKENS.finditer(sql):
        out.append(sql[pos:m.start()].lower())
        out.append(m[1] or " ")
        pos = m.end()
    out.append(sql[pos:].lower())
    return "".join(out).strip().rstrip(";").strip()


# ---- dispatch ---------------------------------------------------------------
class ToolBox:
    """
    Runs tool calls for one question. `evidence` holds every query that has
    succeeded, with its rows; answers are checked against it. In a
    conversation it is carried over, so a follow-up can cite earlier queries.
    """

    def __init__(self, db: Database, question: str = "", evidence: dict | None = None,
                 mask: bool = True, check_numbers: bool = True):
        self.db = db
        self.question = question
        self.successful_sql: dict[str, dict] = dict(evidence or {})
        self.mask = mask
        self.check_numbers = check_numbers
        self.known_numbers: set[int] = set()   # table row counts the model was shown
        self.grounding: dict | None = None     # filled in when an answer is submitted
        self._number_warning_given = False

    def call(self, name: str, raw_args: str) -> dict:
        if name not in SCHEMAS:
            return {"ok": False, "error_type": "unknown_tool",
                    "message": f"No tool named '{name}'. Available: {', '.join(SCHEMAS)}."}
        try:
            args = json.loads(raw_args or "{}")
        except json.JSONDecodeError as e:
            return {"ok": False, "error_type": "invalid_arguments",
                    "message": f"Arguments are not valid JSON: {e}"}
        err = validate(name, args)
        if err:
            return {"ok": False, "error_type": "invalid_arguments", "message": err}
        try:
            return getattr(self, f"_{name}")(**args)
        except QueryError as e:
            return e.to_dict()
        except Exception as e:  # last line of defence: a tool bug must not kill the run
            return {"ok": False, "error_type": "internal_error", "message": f"{type(e).__name__}: {e}"}

    def _list_tables(self) -> dict:
        tables = self.db.list_tables()
        self.known_numbers |= {t["rows"] for t in tables}
        return {"ok": True, "tables": tables}

    def _describe_table(self, table_name: str) -> dict:
        info = self.db.describe_table(table_name)
        self.known_numbers.add(info["row_count"])
        if self.mask:
            info["sample_rows"] = [tuple(mask_contacts(v) for v in r) for r in info["sample_rows"]]
        return {"ok": True, **info}

    def _run_sql(self, sql: str) -> dict:
        res = self.db.run(sql)
        self.successful_sql[normalize_sql(sql)] = {
            "sql": sql.strip(), "columns": res["columns"], "rows": res["rows"],
            "row_count": res["row_count"], "truncated": res["truncated"],
            "elapsed_ms": res["elapsed_ms"],
        }
        return res

    def _submit_answer(self, **answer) -> dict:
        not_run = [q for q in answer["sql_used"] if normalize_sql(q) not in self.successful_sql]
        if not_run:
            return {"ok": False, "error_type": "unverified_sql",
                    "message": "These sql_used entries were never run successfully in this session: "
                               + json.dumps(not_run, ensure_ascii=False),
                    "hint": "Run them with run_sql first, or copy the exact text of queries you did run."}
        if answer["answerable"] and not answer["sql_used"]:
            return {"ok": False, "error_type": "invalid_arguments",
                    "message": "An answerable result must cite the queries it is based on in sql_used."}
        if not ASKS_FOR_CONTACT.search(self.question):
            found = find_contacts(answer["answer"])
            if found:
                return {
                    "ok": False,
                    "error_type": "personal_data",
                    "message": f"The answer includes contact details the question did not ask for: {found}.",
                    "hint": "Remove them; identify people by name (and ID if useful)."
                }

        unmatched = self.ground(answer["answer"])
        # Rejected once, so the model can fix the number or run the query that
        # proves it. The second time it goes through, but flagged (see
        # Agent._shape): the check can be wrong, and must not trap a run.
        if unmatched and answer["answerable"] and not self._number_warning_given:
            self._number_warning_given = True
            return {"ok": False, "error_type": "untraced_number",
                    "message": f"These numbers in the answer do not match any query result: {', '.join(unmatched)}.",
                    "hint": "Correct them, or run a query that returns them directly, then submit again."}
        return {"ok": True, "accepted": True}

    def ground(self, text: str) -> list[str]:
        """Check the numbers in `text`; returns the ones with no source."""
        if not self.check_numbers:
            return []
        self.grounding = grounding.check(text, list(self.successful_sql.values()),
                                         self.question, tuple(self.known_numbers))
        return self.grounding["unmatched"]
