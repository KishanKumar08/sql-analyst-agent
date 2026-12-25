"""Turn an uploaded CSV file into a one-table SQLite database."""
import csv
import io
import re
import sqlite3
from pathlib import Path

_INT = re.compile(r"-?(0|[1-9]\d{0,17})")
_REAL = re.compile(r"-?(0|[1-9]\d*)\.\d+([eE][-+]?\d+)?")
MAX_COLUMNS = 500


def _decode(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


def _column_names(header: list[str]) -> list[str]:
    names, seen = [], set()
    for i, h in enumerate(header, 1):
        base = name = re.sub(r"\s+", " ", h).strip() or f"column_{i}"
        n = 2
        while name.lower() in seen:
            name, n = f"{base}_{n}", n + 1
        seen.add(name.lower())
        names.append(name)
    return names


def _type_of(values) -> str:
    """INTEGER or REAL only if every non-empty value is one. Codes with
    leading zeros (postcodes, phone numbers) stay TEXT."""
    kind = None
    for v in values:
        if v is None:
            continue
        if _INT.fullmatch(v):
            kind = kind or "INTEGER"
        elif _REAL.fullmatch(v):
            kind = "REAL"
        else:
            return "TEXT"
    return kind or "TEXT"


def csv_to_sqlite(raw: bytes, name: str, dest: Path) -> None:
    """Raises ValueError with a message fit to show the user."""
    text = _decode(raw)
    try:
        dialect = csv.Sniffer().sniff(text[:20_000], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    try:
        rows = [r for r in csv.reader(io.StringIO(text, newline=""), dialect) if any(c.strip() for c in r)]
    except csv.Error as e:
        raise ValueError(f"could not read this CSV: {e}") from None
    if len(rows) < 2:
        raise ValueError("the CSV needs a header row and at least one row of data")
    names = _column_names(rows[0])
    width = len(names)
    if width > MAX_COLUMNS:
        raise ValueError(f"the CSV has more than {MAX_COLUMNS} columns")
    data = [[(c.strip() or None) for c in r[:width]] + [None] * (width - len(r)) for r in rows[1:]]
    types = [_type_of(r[i] for r in data) for i in range(width)]

    table = re.sub(r"\W+", "_", Path(name).stem).strip("_").lower() or "data"
    if table[0].isdigit() or table.startswith("sqlite_"):
        table = f"t_{table}"

    def q(s):
        return '"' + s.replace('"', '""') + '"'
    conn = sqlite3.connect(dest)
    try:
        conn.execute(f"CREATE TABLE {q(table)} ({', '.join(f'{q(n)} {t}' for n, t in zip(names, types))})")
        conn.executemany(f"INSERT INTO {q(table)} VALUES ({','.join('?' * width)})", data)
        conn.commit()
    finally:
        conn.close()
