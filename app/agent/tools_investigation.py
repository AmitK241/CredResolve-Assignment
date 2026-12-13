"""Read-only investigation tools over the sandbox (never production).

All of them are confined to settings.sandbox_path:
- query_logs: reads the sandbox application log file,
- call_api: GET only, path allowlisted to the sandbox API, executed in-process (or against SANDBOX_API_URL),
- run_readonly_sql: SELECT only (see app/sandbox/readonly_sql.py),
- read_repo_file / search_repo: files inside sandbox_app/ only, secret paths refused (app/sandbox/guard.py),
- reproduce_issue: runs only allowlisted scripts, on a copy of the sandbox DB, with secrets removed from env,
- record_hypothesis: stores hypotheses and their evidence in the investigations table.
"""

import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.agent.tools import Tool, ToolContext, ToolRefused, register
from app.db.models import Investigation, Patch
from app.sandbox.guard import DENIED_DIRS, PathDenied, is_secret_name, safe_path, scrubbed_env
from app.sandbox.readonly_sql import ReadOnlyViolation, run_readonly

LOG_FILE = "logs/app.log"
DB_FILE = "data/collections.db"
API_ALLOWLIST = ("/api/health", "/api/collections/summary", "/api/logs", "/api/dialer/can-call")
SCRIPT_ALLOWLIST = {
    "reproduce_collection_mismatch": {
        "script": "scripts/reproduce_collection_mismatch.py",
        "args": {"--from": r"^\d{4}-\d{2}-\d{2}$", "--to": r"^\d{4}-\d{2}-\d{2}$"},
    },
}
MAX_FILE_BYTES = 300_000
MAX_OUTPUT_CHARS = 6000


def _root(ctx: ToolContext) -> Path:
    return Path(ctx.settings.sandbox_path)


def _guard(ctx: ToolContext, rel: str) -> Path:
    try:
        return safe_path(_root(ctx), rel)
    except PathDenied as exc:
        raise ToolRefused(str(exc), audit_action="security_denied", audit_payload={"path": rel, "reason": str(exc)})


# ------------------------------------------------------------------ query_logs

class QueryLogsArgs(BaseModel):
    contains: str | None = Field(default=None, max_length=200, description="Substring to match anywhere in the line.")
    event: str | None = Field(default=None, max_length=80)
    level: Literal["DEBUG", "INFO", "WARN", "ERROR"] | None = None
    limit: int = Field(default=50, ge=1, le=200)


def _query_logs(ctx: ToolContext, a: QueryLogsArgs) -> dict:
    path = _guard(ctx, LOG_FILE)
    if not path.exists():
        return {"matched": 0, "lines": [], "note": "no log file yet"}
    matched = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if a.contains and a.contains.lower() not in line.lower():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            rec = {"raw": line}
        if a.event and rec.get("event") != a.event:
            continue
        if a.level and rec.get("level") != a.level:
            continue
        matched.append(rec)
    return {"matched": len(matched), "lines": matched[-a.limit:]}


register(Tool("query_logs", "Search the sandbox application log (JSON lines). Read-only.",
              QueryLogsArgs, _query_logs, timeout_s=10))


# ------------------------------------------------------------------ call_api

class CallApiArgs(BaseModel):
    method: Literal["GET"] = "GET"
    path: str = Field(min_length=1, max_length=500, description="Path and query, e.g. /api/collections/summary?date_from=2026-11-01&date_to=2026-11-07")


_sandbox_client_cache: dict = {}


def _sandbox_client(root: Path):
    """In-process client for the sandbox API (no network, no server needed)."""
    key = str(root.resolve())
    if _sandbox_client_cache.get("root") != key:
        from fastapi.testclient import TestClient

        for name in [m for m in sys.modules if m == "collections_api" or m.startswith("collections_api.")]:
            del sys.modules[name]
        old = _sandbox_client_cache.get("root")
        if old in sys.path:
            sys.path.remove(old)
        sys.path.insert(0, key)
        main = importlib.import_module("collections_api.main")
        app = main.create_app(db_path=root / DB_FILE, log_path=root / LOG_FILE)
        _sandbox_client_cache.update(root=key, client=TestClient(app, base_url="http://sandbox.local"))
    return _sandbox_client_cache["client"]


def _call_api(ctx: ToolContext, a: CallApiArgs) -> dict:
    path = a.path.strip()
    if not path.startswith("/") or path.startswith("//") or "://" in path or "\\" in path or ".." in path:
        raise ToolRefused(f"path must be a sandbox API path like /api/..., got {path!r}",
                          audit_action="security_denied", audit_payload={"path": path})
    route = path.split("?", 1)[0]
    if not any(route == p or route.startswith(p + "/") for p in API_ALLOWLIST):
        raise ToolRefused(f"{route} is not on the sandbox API allowlist {list(API_ALLOWLIST)}",
                          audit_action="security_denied", audit_payload={"path": path})
    base = os.environ.get("SANDBOX_API_URL")
    if base:
        import httpx

        resp = httpx.get(base.rstrip("/") + path, timeout=10)
    else:
        resp = _sandbox_client(_root(ctx)).get(path)
    try:
        body = resp.json()
    except ValueError:
        body = resp.text[:MAX_OUTPUT_CHARS]
    text = json.dumps(body, default=str)
    if len(text) > MAX_OUTPUT_CHARS:
        body = {"truncated_json": text[:MAX_OUTPUT_CHARS]}
    return {"status": resp.status_code, "body": body}


register(Tool("call_api", "Call the SANDBOX API (GET only, allowlisted paths). Never production.",
              CallApiArgs, _call_api, timeout_s=15))


# ------------------------------------------------------------------ run_readonly_sql

class SqlArgs(BaseModel):
    query: str = Field(min_length=6, max_length=4000, description="One SELECT/WITH query against the sandbox SQLite DB.")


def _run_sql(ctx: ToolContext, a: SqlArgs) -> dict:
    try:
        return run_readonly(_guard(ctx, DB_FILE), a.query)
    except ReadOnlyViolation as exc:
        raise ToolRefused(f"query rejected: {exc}", audit_action="security_denied",
                          audit_payload={"query": a.query[:500], "reason": str(exc)})
    except FileNotFoundError as exc:
        raise ToolRefused(str(exc))


register(Tool("run_readonly_sql",
              "Run one read-only SQL query (SELECT/WITH) on the sandbox SQLite database. Max 200 rows. Schema: "
              "agents(id, name, team); customers(id, name, phone, city); "
              "loans(id, customer_id, agent_id, principal, disbursed_at, status); "
              "payments(id, loan_id, amount, status in success|failed|reversed, paid_at TEXT UTC "
              "'YYYY-MM-DDTHH:MM:SSZ'); call_logs(id, agent_id, customer_id, started_at, duration_seconds, outcome). "
              "Payments reach agents through loans.agent_id.",
              SqlArgs, _run_sql, timeout_s=10))


# ------------------------------------------------------------------ read_repo_file / search_repo

class ReadFileArgs(BaseModel):
    path: str = Field(min_length=1, max_length=300, description="Path relative to the sandbox repo root.")
    start_line: int = Field(default=1, ge=1)
    max_lines: int = Field(default=300, ge=1, le=1000)


def _read_repo_file(ctx: ToolContext, a: ReadFileArgs) -> dict:
    path = _guard(ctx, a.path)
    if not path.is_file():
        raise ToolRefused(f"{a.path} is not a file in the sandbox")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ToolRefused(f"{a.path} is too large to read ({path.stat().st_size} bytes)")
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    end = min(len(lines), a.start_line - 1 + a.max_lines)
    numbered = [f"{i + 1:4}| {lines[i]}" for i in range(a.start_line - 1, end)]
    return {"path": a.path, "total_lines": len(lines), "content": "\n".join(numbered)}


def _iter_repo_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in DENIED_DIRS and d not in ("data", "logs")]
        for f in filenames:
            if is_secret_name(f):
                continue
            yield Path(dirpath) / f


class SearchRepoArgs(BaseModel):
    pattern: str = Field(min_length=1, max_length=200, description="Python regular expression.")
    max_results: int = Field(default=50, ge=1, le=200)


def _search_repo(ctx: ToolContext, a: SearchRepoArgs) -> dict:
    try:
        rx = re.compile(a.pattern)
    except re.error as exc:
        raise ToolRefused(f"invalid regex: {exc}")
    root = _root(ctx).resolve()
    results = []
    for path in _iter_repo_files(root):
        if path.stat().st_size > MAX_FILE_BYTES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                results.append(f"{path.relative_to(root).as_posix()}:{n}: {line.strip()[:200]}")
                if len(results) >= a.max_results:
                    return {"matches": results, "truncated": True}
    return {"matches": results, "truncated": False}


register(Tool("read_repo_file", "Read a text file from the sandbox repository (secret files are refused).",
              ReadFileArgs, _read_repo_file, timeout_s=5))
register(Tool("search_repo", "Regex search across the sandbox repository's text files.",
              SearchRepoArgs, _search_repo, timeout_s=15))


# ------------------------------------------------------------------ reproduce_issue

class ReproduceArgs(BaseModel):
    script_name: Literal["reproduce_collection_mismatch"]
    args: list[str] = Field(default_factory=list, max_length=6,
                            description="Optional flags, e.g. ['--from', '2026-11-01', '--to', '2026-11-07'].")


def _reproduce_issue(ctx: ToolContext, a: ReproduceArgs) -> dict:
    spec = SCRIPT_ALLOWLIST[a.script_name]
    argv: list[str] = []
    it = iter(a.args)
    for flag in it:
        value = next(it, None)
        pattern = spec["args"].get(flag)
        if pattern is None or value is None or not re.match(pattern, value):
            raise ToolRefused(f"argument {flag!r} {value!r} not allowed for {a.script_name}; "
                              f"allowed flags: {list(spec['args'])}")
        argv += [flag, value]
    root = _root(ctx)
    script = _guard(ctx, spec["script"])
    with tempfile.TemporaryDirectory() as tmp:
        db_copy = Path(tmp) / "collections.db"
        source_db = root / DB_FILE
        if source_db.exists():
            shutil.copy2(source_db, db_copy)
        try:
            proc = subprocess.run([sys.executable, str(script), *argv, "--db", str(db_copy)], cwd=root,
                                  capture_output=True, text=True, timeout=120, env=scrubbed_env())
        except subprocess.TimeoutExpired:
            raise ToolRefused(f"{a.script_name} timed out after 120 s")
    return {"script": a.script_name, "exit_code": proc.returncode,
            "stdout": proc.stdout[-MAX_OUTPUT_CHARS:], "stderr": proc.stderr[-2000:]}


register(Tool("reproduce_issue", "Run an allowlisted reproduction script in the sandbox (on a copy of its data).",
              ReproduceArgs, _reproduce_issue, timeout_s=120))


# ------------------------------------------------------------------ record_hypothesis

class HypothesisArgs(BaseModel):
    hypothesis: str = Field(min_length=10, max_length=2000)
    status: Literal["open", "supported", "rejected", "confirmed"] = "open"
    evidence: list[str] = Field(default_factory=list, max_length=20,
                                description="Concrete evidence: query results, file:line, log lines, script output.")
    investigation_id: int | None = Field(default=None, description="Update an existing hypothesis instead of adding one.")


def current_attempt(ctx: ToolContext) -> int:
    n = ctx.session.scalar(select(func.count()).select_from(Patch).where(Patch.request_id == ctx.request.id,
                                                                         Patch.tests_passed.is_(False)))
    return int(n or 0) + 1


def _record_hypothesis(ctx: ToolContext, a: HypothesisArgs) -> dict:
    if a.status in ("supported", "rejected", "confirmed") and not a.evidence:
        raise ToolRefused(f"a hypothesis marked {a.status} needs evidence; cite query results, file lines or logs")
    if a.investigation_id is not None:
        inv = ctx.session.get(Investigation, a.investigation_id)
        if inv is None or inv.request_id != ctx.request.id:
            raise ToolRefused(f"investigation #{a.investigation_id} not found for this request")
        evidence = json.loads(inv.evidence_json) + a.evidence
        inv.evidence_json = json.dumps(evidence, ensure_ascii=False)
        inv.status = a.status
        ctx.session.flush()
        return {"investigation_id": inv.id, "status": inv.status, "action": "updated"}
    inv = Investigation(request_id=ctx.request.id, attempt=current_attempt(ctx), hypothesis=a.hypothesis,
                        evidence_json=json.dumps(a.evidence, ensure_ascii=False), status=a.status)
    ctx.session.add(inv)
    ctx.session.flush()
    return {"investigation_id": inv.id, "status": inv.status, "action": "recorded"}


register(Tool("record_hypothesis",
              "Record a hypothesis about the root cause with its evidence, or update one (supported/rejected). "
              "Rule alternatives in or out explicitly.",
              HypothesisArgs, _record_hypothesis, timeout_s=5))
