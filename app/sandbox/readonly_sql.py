"""Read-only SQL against the sandbox database, enforced in three layers.

1. Lexical check (our parser): strip comments and string literals, require exactly one statement that
   starts with SELECT or WITH, and reject any write/DDL/session keyword anywhere.
2. SQLite's own parser/compiler via an authorizer callback: only SELECT, READ, FUNCTION and RECURSIVE
   operations are permitted; anything else (INSERT, UPDATE, DELETE, ATTACH, PRAGMA, ...) is denied at
   compile time, even if it slipped past layer 1.
3. The connection itself is read-only: opened with mode=ro and PRAGMA query_only=ON.
A progress handler aborts long queries; results are capped.
"""

import re
import sqlite3
import time
from pathlib import Path

MAX_ROWS = 200
MAX_SECONDS = 5.0
FORBIDDEN = frozenset("""
insert update delete replace upsert merge drop alter create truncate attach detach pragma vacuum reindex analyze
begin commit rollback savepoint release transaction grant revoke load_extension
""".split())

_COMMENT_LINE = re.compile(r"--[^\n]*")
_COMMENT_BLOCK = re.compile(r"/\*.*?\*/", re.S)
_STRING = re.compile(r"'(?:[^']|'')*'")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class ReadOnlyViolation(Exception):
    pass


def check_sql(sql: str) -> None:
    text = _COMMENT_BLOCK.sub(" ", _COMMENT_LINE.sub(" ", sql))
    text = _STRING.sub("''", text)
    body = text.strip().rstrip(";").strip()
    if not body:
        raise ReadOnlyViolation("empty query")
    if ";" in body:
        raise ReadOnlyViolation("only one statement is allowed")
    words = [w.lower() for w in _WORD.findall(body)]
    if not words or words[0] not in ("select", "with"):
        raise ReadOnlyViolation("query must start with SELECT or WITH")
    bad = sorted(set(words) & FORBIDDEN)
    if bad:
        raise ReadOnlyViolation(f"forbidden keyword(s): {', '.join(bad)}")


_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
                    getattr(sqlite3, "SQLITE_RECURSIVE", 33)}


def _authorizer(action, arg1, arg2, dbname, source):
    if action in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def run_readonly(db_file: Path, sql: str, max_rows: int = MAX_ROWS, max_seconds: float = MAX_SECONDS) -> dict:
    check_sql(sql)
    if not db_file.exists():
        raise FileNotFoundError(f"sandbox database not found at {db_file.name}; seed the sandbox first")
    conn = sqlite3.connect(db_file.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.set_authorizer(_authorizer)
        deadline = time.monotonic() + max_seconds
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
        try:
            cur = conn.execute(sql)
        except sqlite3.DatabaseError as exc:
            if "not authorized" in str(exc):
                raise ReadOnlyViolation(f"rejected by SQLite authorizer: {exc}") from exc
            raise
        columns = [d[0] for d in cur.description or []]
        rows = cur.fetchmany(max_rows + 1)
        truncated = len(rows) > max_rows
        return {"columns": columns, "rows": [list(r) for r in rows[:max_rows]], "row_count": min(len(rows), max_rows),
                "truncated": truncated}
    finally:
        conn.close()
