"""
Read-only HTTP API for other apps: /api/v1/...  The contract is written down in docs/api.md.
Also the page's own "API for other apps" section (/api/tokens, /api/docs), which app.py only calls after the
browser sign-in: see manage().

The shapes returned here are deliberately separate from the database tables, so the tables can change
without breaking callers. Status rules (recon_state, carried balances, "No GL" years) mirror the helpers
of the same purpose in index.html (recKind, balanceInfo, yearAcc, isActiveMonth, closeDate); change both together.

app.py passes everything in; this module must not import app.py.
"""
from __future__ import annotations

import calendar
import contextlib
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

PREFIX = "/api/v1"
MIN_SCHEMA = 5                     # the page upgrades older files when it opens them
TOKEN_FILE = "api-tokens.json"     # in the data folder; holds hashes, never the tokens themselves
USE_FILE = "api-token-use.json"    # when each token was last used; separate, so noting a use can't undo a revoke
MAX_NAME = 60
USE_EVERY = 60                     # seconds between notes for the same token
DOCS = Path(__file__).resolve().parent / "docs" / "api.md"

_token_lock = threading.RLock()    # on Windows a file being read can't be replaced

LIABILITY_TYPES = ("credit_card", "line_of_credit", "loan", "other_liability")
ENTERED = ("entered", "entered_no_scan")


class ApiError(Exception):
    def __init__(self, status: str, message: str, headers=None):
        super().__init__(message)
        self.status, self.message, self.headers = status, message, headers or []


# --------------------------------------------------------------------------- tokens
def _hash(token: str) -> str:
    # Tokens are 256 random bits, so a plain hash is enough (no slow password hash needed).
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def load_tokens(data_dir: Path) -> list[dict]:
    try:
        with _token_lock:
            return json.loads((data_dir / TOKEN_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with _token_lock:
        tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)


def _load_use(data_dir: Path) -> dict:
    """{token hash: last used, UTC}. Only informative, so a missing or damaged file just means "unknown"."""
    try:
        with _token_lock:
            use = json.loads((data_dir / USE_FILE).read_text(encoding="utf-8"))
        return use if isinstance(use, dict) else {}
    except (OSError, ValueError):
        return {}


def _note_use(data_dir: Path, digest: str) -> None:
    now = dt.datetime.now(dt.timezone.utc)
    with _token_lock:
        use = _load_use(data_dir)
        try:
            if 0 <= (now - dt.datetime.fromisoformat(use[digest])).total_seconds() < USE_EVERY:
                return
        except (KeyError, TypeError, ValueError):
            pass
        known = {t["sha256"] for t in load_tokens(data_dir)}
        use = {k: v for k, v in use.items() if k in known}
        use[digest] = now.isoformat(timespec="seconds")
        with contextlib.suppress(OSError):      # never fail a request over this
            _write_json(data_dir / USE_FILE, use)


def create_token(data_dir: Path, name: str) -> str:
    """Create a read-only token for one app and return it. Only its hash is stored."""
    name = name.strip()
    if not name:
        raise ValueError("Give the token a name, e.g. the app that will use it.")
    if len(name) > MAX_NAME or not name.isprintable():
        raise ValueError(f"Use a name of up to {MAX_NAME} ordinary characters.")
    with _token_lock:
        tokens = load_tokens(data_dir)
        if any(t["name"] == name for t in tokens):
            raise ValueError(f'"{name}" already has one. Revoke it first or pick another name.')
        token = "rt_" + secrets.token_urlsafe(32)
        tokens.append({"name": name, "scope": "read", "sha256": _hash(token), "created": dt.date.today().isoformat()})
        _write_json(data_dir / TOKEN_FILE, tokens)
    return token


def revoke_token(data_dir: Path, name: str) -> bool:
    with _token_lock:
        tokens = load_tokens(data_dir)
        keep = [t for t in tokens if t["name"] != name.strip()]
        if len(keep) == len(tokens):
            return False
        _write_json(data_dir / TOKEN_FILE, keep)
    return True


def _authorized(environ, data_dir: Path) -> bool:
    scheme, _, token = environ.get("HTTP_AUTHORIZATION", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return False
    # WSGI headers are latin-1 text, so any header can be hashed safely
    digest = _hash(token.strip())
    if not any(hmac.compare_digest(digest, t["sha256"]) for t in load_tokens(data_dir)):
        return False
    _note_use(data_dir, digest)
    return True


# --------------------------------------------------------------------------- database
@contextlib.contextmanager
def _open_db(db_path: Path, lock):
    """Read-only connection. The lock is held throughout: on Windows an open file can't be replaced,
    so a browser save arriving mid-query has to wait (milliseconds) rather than fail."""
    with lock:
        if not db_path.exists():
            raise ApiError("503 Service Unavailable", "The tracker has no database yet.")
        con = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
        try:
            con.row_factory = sqlite3.Row
            if _schema_version(con) < MIN_SCHEMA:
                raise ApiError("503 Service Unavailable",
                               "The database is from an older version. Open the tracker in a browser once to upgrade it.")
            yield con
        finally:
            con.close()


def _schema_version(con) -> int:
    try:
        row = con.execute("SELECT value FROM settings WHERE key = 'schema_version'").fetchone()
        return int(row[0]) if row else 0
    except (sqlite3.OperationalError, TypeError, ValueError):   # no settings table, or an odd value
        return 0


# --------------------------------------------------------------------------- shapes
def _client(r) -> dict:
    return {"id": r["uuid"], "name": r["name"], "archived": bool(r["archived"]),
            "tracking_starts": r["start_ym"] or None, "notes": r["notes"]}


def _account(r) -> dict:
    return {
        "id": r["uuid"], "client_id": r["client_uuid"], "name": r["name"],
        "type": r["type"], "group": "liability" if r["type"] in LIABILITY_TYPES else "bank",
        "institution": r["institution"], "last4": r["last4"],
        "opened": r["opened"] or None, "closed": r["closed"] or None,
        "has_gl": bool(r["has_gl"]), "has_checks": bool(r["has_checks"]),
        "closing_day": r["closing_day"], "closes_following_month": bool(r["close_next"]),
        "notes": r["notes"],
    }


def _closing_date(acc, year: int, month: int) -> str:
    """Date the statement labelled year-month (1-12) closes."""
    if acc["close_next"]:
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    last = calendar.monthrange(year, month)[1]
    return dt.date(year, month, min(acc["closing_day"] or last, last)).isoformat()


def recon_state(p, has_gl: bool) -> str:
    """What the month's Reconciled cell means. Same rules as recKind() in index.html."""
    if not p["reconciled"]:
        return "open"
    if p["stmt_status"] not in ENTERED:
        return "statement_missing"
    if has_gl and p["gl_status"] not in ENTERED:
        if p["rec_basis"] != "bank_ok":
            return "provisional"
        return "done" if p["stmt_status"] == "entered" else "needs_scan"
    if has_gl and p["rec_basis"] in ("bank", "bank_ok"):
        return "needs_review"
    scanned = p["stmt_status"] == "entered" and (not has_gl or p["gl_status"] == "entered")
    return "done" if scanned else "needs_scan"


NO_PERIOD = {"stmt_status": "not_received", "gl_status": "not_received", "reconciled": 0, "reconciled_on": None,
             "begin_bal": None, "end_bal": None, "gl_bal": None, "note": "", "skipped": 0, "rec_basis": None}


def _period(acc, has_gl: bool, year: int, month: int, p, prev) -> dict:
    ym = f"{year}-{month:02d}"
    active = not ((acc["opened"] and ym < acc["opened"]) or (acc["client_start"] and ym < acc["client_start"])
                  or (acc["closed"] and ym > acc["closed"]))
    carried = prev["end_bal"]
    begin = p["begin_bal"] if p["begin_bal"] is not None else carried
    source = "entered" if p["begin_bal"] is not None else "carried" if carried is not None else None
    diff = p["end_bal"] - p["gl_bal"] if has_gl and p["end_bal"] is not None and p["gl_bal"] is not None else None
    return {
        "month": ym,
        "closing_date": _closing_date(acc, year, month),
        "active": active,
        "no_activity": bool(p["skipped"]),
        "statement_status": p["stmt_status"],
        "gl_status": p["gl_status"] if has_gl else None,
        "reconciled": bool(p["reconciled"]),
        "reconciled_on": p["reconciled_on"],
        "reconciliation_state": recon_state(p, has_gl),
        "beginning_balance_cents": begin,
        "beginning_balance_source": source,
        "ending_balance_cents": p["end_bal"],
        "gl_balance_cents": p["gl_bal"] if has_gl else None,
        "difference_cents": diff,
        "note": p["note"],
    }


# --------------------------------------------------------------------------- endpoints
ACCOUNT_SQL = """SELECT a.*, c.uuid AS client_uuid, c.start_ym AS client_start
                 FROM accounts a JOIN clients c ON c.id = a.client_id"""


def _clients(con, query) -> dict:
    flag = query.get("include_archived", ["0"])[-1].lower()
    if flag not in ("0", "1", "true", "false"):
        raise ApiError("400 Bad Request", "include_archived must be true or false.")
    where = "" if flag in ("1", "true") else "WHERE archived = 0"
    return {"clients": [_client(r) for r in
                        con.execute(f"SELECT * FROM clients {where} ORDER BY archived, name COLLATE NOCASE")]}


def _client_accounts(con, uuid: str) -> dict:
    client = con.execute("SELECT * FROM clients WHERE uuid = ?", (uuid,)).fetchone()
    if not client:
        raise ApiError("404 Not Found", "No client with that id.")
    rows = con.execute(ACCOUNT_SQL + " WHERE a.client_id = ? ORDER BY a.sort_order, a.name COLLATE NOCASE", (client["id"],))
    accounts = sorted((_account(r) for r in rows), key=lambda a: a["group"] != "bank")   # banks first, like the page
    return {"client": _client(client), "accounts": accounts}


def _account_periods(con, uuid: str, query) -> dict:
    raw = query.get("year", [""])[-1]
    if not re.fullmatch(r"[0-9]{4}", raw) or not 1900 <= int(raw) <= 2200:
        raise ApiError("400 Bad Request", "Add the year, e.g. ?year=2026.")
    year = int(raw)
    acc = con.execute(ACCOUNT_SQL + " WHERE a.uuid = ?", (uuid,)).fetchone()
    if not acc:
        raise ApiError("404 Not Found", "No account with that id.")
    no_gl = con.execute("SELECT 1 FROM client_years WHERE client_id = ? AND year = ? AND no_gl = 1",
                        (acc["client_id"], year)).fetchone()
    has_gl = bool(acc["has_gl"]) and not no_gl
    rows = {(r["year"], r["month"]): r for r in con.execute(
        "SELECT * FROM periods WHERE account_id = ? AND (year = ? OR (year = ? AND month = 11))", (acc["id"], year, year - 1))}
    periods = []
    prev = rows.get((year - 1, 11), NO_PERIOD)
    for m in range(12):                                   # the database counts months from 0
        p = rows.get((year, m), NO_PERIOD)
        periods.append(_period(acc, has_gl, year, m + 1, p, prev))
        prev = p
    return {"account": _account(acc), "year": year, "gl_tracked": has_gl, "periods": periods}


def handle(environ, *, db_path: Path, data_dir: Path, lock, version) -> tuple[str, dict, list]:
    """Answer one /api/v1 request: (status, JSON-able body, extra headers). `version` returns the data's current version."""
    try:
        if not _authorized(environ, data_dir):
            time.sleep(1)   # slow down guessing
            raise ApiError("401 Unauthorized", "Send a valid API token: Authorization: Bearer <token>.",
                           [("WWW-Authenticate", 'Bearer realm="Bookkeeping Tracker API"')])
        if environ.get("REQUEST_METHOD", "GET").upper() != "GET":
            raise ApiError("405 Method Not Allowed", "This API is read-only.", [("Allow", "GET")])
        parts = [s for s in environ.get("PATH_INFO", "")[len(PREFIX):].split("/") if s]
        query = parse_qs(environ.get("QUERY_STRING", ""))
        with _open_db(db_path, lock) as con:
            if not parts:
                body = {"api": "v1", "data_version": version().strip('"')}
            elif parts == ["clients"]:
                body = _clients(con, query)
            elif len(parts) == 3 and parts[0] == "clients" and parts[2] == "accounts":
                body = _client_accounts(con, parts[1])
            elif len(parts) == 3 and parts[0] == "accounts" and parts[2] == "periods":
                body = _account_periods(con, parts[1], query)
            else:
                raise ApiError("404 Not Found", "No such endpoint. See docs/api.md.")
        return "200 OK", body, []
    except ApiError as e:
        return e.status, {"error": e.message}, e.headers


# --------------------------------------------------------------------------- the page's API section
def _from_the_page(environ, local_only: bool) -> bool:
    """Whether the tracker page itself sent this request, not another site using the browser's sign-in.
    The X-Tracker header does the work: a browser won't let another site send it without a permission (CORS)
    this server never gives."""
    if environ.get("HTTP_X_TRACKER") != "1" or environ.get("HTTP_SEC_FETCH_SITE", "same-origin") != "same-origin":
        return False
    if local_only:   # no password to rely on, so also refuse a site whose name was pointed at this computer
        try:
            host = urlsplit("//" + environ.get("HTTP_HOST", "")).hostname
        except ValueError:
            return False
        return host in ("localhost", "127.0.0.1", "::1")
    return True


def _json_body(environ) -> dict:
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
        body = json.loads(environ["wsgi.input"].read(length)) if 0 < length <= 4096 else None
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("name"), str):
        raise ApiError("400 Bad Request", "Send the token's name.")
    return body


def manage(environ, *, data_dir: Path, local_only: bool) -> tuple[str, dict, list]:
    """List, create and revoke tokens, and read the guide, for the signed-in page. The caller must have checked the
    browser sign-in; API tokens don't work here. Same return value as handle()."""
    route = (environ.get("REQUEST_METHOD", "GET").upper(), environ.get("PATH_INFO", ""))
    try:
        if not _from_the_page(environ, local_only):
            raise ApiError("403 Forbidden", "Open the tracker page to manage the API.")
        if route == ("GET", "/api/docs"):
            try:
                return "200 OK", {"markdown": DOCS.read_text(encoding="utf-8")}, []
            except FileNotFoundError:
                raise ApiError("404 Not Found", "The guide (docs/api.md) isn't installed with this tracker.") from None
        if route == ("GET", "/api/tokens"):
            use = _load_use(data_dir)
            return "200 OK", {
                "tokens": [{"name": t["name"], "scope": t["scope"], "created": t["created"], "last_used": use.get(t["sha256"])}
                           for t in load_tokens(data_dir)],
                "local_url": f"http://localhost:{environ.get('SERVER_PORT', '8000')}{PREFIX}",
            }, []
        if route == ("POST", "/api/tokens"):
            name = _json_body(environ)["name"]
            try:
                return "201 Created", {"name": name.strip(), "token": create_token(data_dir, name)}, []
            except ValueError as e:
                raise ApiError("422 Unprocessable Entity", str(e)) from None
        if route == ("POST", "/api/tokens/revoke"):
            name = _json_body(environ)["name"]
            if not revoke_token(data_dir, name):
                raise ApiError("404 Not Found", f'"{name}" is already gone.')
            return "200 OK", {"revoked": name}, []
        raise ApiError("404 Not Found", "Not found.")
    except ApiError as e:
        return e.status, {"error": e.message}, e.headers
