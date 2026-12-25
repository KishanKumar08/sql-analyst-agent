"""Which databases the web app offers: files in the data folder, $DATABASE_URL, uploads."""
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

from ..db import Limits, open_database
from ..demo_db import build as build_demo
from ..ingest import csv_to_sqlite

_UPLOAD_ID = re.compile(r"up_[A-Za-z0-9_-]{16,40}")
_UPLOAD_TTL_S = 24 * 3600

_KNOWN = {
    "Chinook_Sqlite": ("Chinook music store", [
        "What are the top 5 countries by total revenue?",
        "Which year had the highest revenue, and how did it compare to the year before?",
        "Who is our best customer?",
        "What is our profit margin by genre?"]),
    "saas_demo": ("SaaS subscriptions", [
        "How many companies signed up each quarter?",
        "Which plan brings in the most monthly revenue?",
        "Which industry opens the most support tickets per company?",
        "How long do urgent tickets take to close, compared with low priority?"]),
}
_GENERIC = ["What is in this data?", "What are the most interesting patterns here?",
            "Are there missing or duplicate values I should know about?"]


class Databases:
    def __init__(self, data_dir: Path, postgres_url: str | None):
        self.dir = data_dir
        self.uploads = data_dir / "uploads"
        self.postgres_url = postgres_url
        self.dir.mkdir(parents=True, exist_ok=True)
        if not postgres_url and not self._files():
            build_demo(self.dir / "saas_demo.sqlite")

    def _files(self) -> dict[str, Path]:
        return {p.stem: p for p in sorted(self.dir.iterdir()) if p.suffix in (".sqlite", ".db", ".sqlite3")}

    def listing(self) -> list[dict]:
        out = []
        if self.postgres_url:
            name = urlsplit(self.postgres_url).path.strip("/") or "postgres"
            out.append({"id": "postgres", "name": name, "engine": "PostgreSQL", "questions": _GENERIC})
        for stem in self._files():
            name, questions = _KNOWN.get(stem, (stem, _GENERIC))
            out.append({"id": f"file_{stem}", "name": name, "engine": "SQLite", "questions": questions})
        return out

    def target(self, db_id: str) -> str:
        """The path or URL behind an id. Ids are only ever looked up, never
        turned into paths, except upload ids, which must match a strict pattern."""
        if db_id == "postgres" and self.postgres_url:
            return self.postgres_url
        if db_id.startswith("file_") and db_id[5:] in (files := self._files()):
            return str(files[db_id[5:]])
        if _UPLOAD_ID.fullmatch(db_id) and (path := self.uploads / f"{db_id}.sqlite").is_file():
            return str(path)
        raise KeyError(db_id)

    def schema(self, db_id: str) -> list[dict]:
        db = open_database(self.target(db_id), Limits(timeout_s=3))
        try:
            out = []
            for t in db.list_tables():
                fks = {f["column"]: f["references"] for f in db._foreign_keys(t["name"])}
                out.append(t | {"columns": [c | {"references": fks.get(c["name"])} for c in db._columns(t["name"])]})
            return out
        finally:
            db.close()

    def add_upload(self, raw: bytes, filename: str) -> dict:
        """Uploads are private to whoever holds the id, and deleted after a day."""
        self.uploads.mkdir(exist_ok=True)
        self._drop_old_uploads()
        db_id = f"up_{secrets.token_urlsafe(18)}"
        path = self.uploads / f"{db_id}.sqlite"
        try:
            if raw.startswith(b"SQLite format 3\x00"):
                path.write_bytes(raw)
            elif Path(filename).suffix.lower() in (".csv", ".tsv", ".txt"):
                csv_to_sqlite(raw, filename, path)
            else:
                raise ValueError("upload a .csv file or a SQLite database")
            if not self.schema(db_id):
                raise ValueError("this file has no tables")
        except Exception:
            path.unlink(missing_ok=True)
            raise
        return {"id": db_id, "name": Path(filename).name[:80], "engine": "SQLite", "questions": _GENERIC}

    def _drop_old_uploads(self) -> None:
        for p in self.uploads.glob("up_*.sqlite"):
            if time.time() - p.stat().st_mtime > _UPLOAD_TTL_S:
                p.unlink(missing_ok=True)
