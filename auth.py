"""
Browser sign-in for the tracker: the login page, and the sessions behind it.

The username and password are the ones from TRACKER_USER / TRACKER_PASSWORD. A correct sign-in gets a random
session token in an HttpOnly cookie. data/sessions.json keeps only a keyed hash of each token, so sessions
survive a restart (updater.py restarts the server for every update) but the file can't be used to sign in.
The hash is keyed with the username and password, so changing either one signs every browser out.

The cookie has no expiry date, so closing the browser ends the sign-in unless the browser is set to restore
its tabs. An unused session stops working after IDLE_SECONDS.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import threading
import time
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, quote

LOGIN_HTML = Path(__file__).resolve().parent / "login.html"
COOKIE = "tracker_session"             # cookies are shared by every port on localhost, so keep the name specific
SIGNED_OUT = "signed-out"              # cookie value after signing out; see Auth.check
IDLE_SECONDS = 7 * 24 * 3600
TOUCH_SECONDS = 3600                   # how often "last used" is written to disk
MAX_FORM_BYTES = 4096
MAX_SESSIONS = 200


class Auth:
    def __init__(self, username: str, password: str, data_dir: Path):
        self.username, self.password = username, password
        self.path = data_dir / "sessions.json"
        self._key = hashlib.sha256(json.dumps([username, password]).encode()).digest()
        self._lock = threading.Lock()

    # ----- password
    def password_ok(self, user: str, pw: str) -> bool:
        return (hmac.compare_digest(user.encode(), self.username.encode())
                & hmac.compare_digest(pw.encode(), self.password.encode()))

    def _basic_ok(self, header: str) -> bool | None:
        """None if the request has no Basic credentials."""
        if not header.lower().startswith("basic "):
            return None
        try:
            user, _, pw = base64.b64decode(header[6:]).decode("utf-8").partition(":")
        except ValueError:
            return False
        return self.password_ok(user, pw)

    # ----- sessions
    def _id(self, token: str) -> str:
        return hmac.new(self._key, token.encode(), hashlib.sha256).hexdigest()

    def _load(self) -> dict:
        try:
            seen = json.loads(self.path.read_text(encoding="utf-8"))
            return {k: float(v) for k, v in seen.items()}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}                  # missing or damaged: everyone signs in again

    def _store(self, sessions: dict) -> None:
        now = time.time()
        live = sorted(((k, v) for k, v in sessions.items() if now - v < IDLE_SECONDS), key=lambda kv: kv[1])
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(dict(live[-MAX_SESSIONS:])), encoding="utf-8")
        os.replace(tmp, self.path)

    def _session_ok(self, token: str) -> bool:
        with self._lock:
            sessions = self._load()
            sid = self._id(token)
            seen, now = sessions.get(sid), time.time()
            if seen is None or now - seen >= IDLE_SECONDS:
                return False
            if now - seen >= TOUCH_SECONDS:
                sessions[sid] = now
                try:
                    self._store(sessions)
                except OSError:
                    pass               # still signed in; the time is written on a later request
            return True

    def _create(self) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            sessions = self._load()
            sessions[self._id(token)] = time.time()
            self._store(sessions)
        return token

    def _end(self, token: str) -> None:
        with self._lock:
            sessions = self._load()
            if sessions.pop(self._id(token), None) is not None:
                self._store(sessions)

    # ----- requests
    def check(self, environ) -> bool:
        """Is this request signed in?"""
        token = _cookie(environ)
        if token and token != SIGNED_OUT and self._session_ok(token):
            return True
        # HTTP Basic (the browser popup used before the login page) still works for /api/ and /vendor/, so tabs that were open
        # during that update and scripts keep saving. Not for pages: those show the login page. And not after
        # signing out, because a browser keeps sending a popup sign-in until it's closed.
        if token == SIGNED_OUT or not environ.get("PATH_INFO", "").startswith(("/api/", "/vendor/")):
            return False
        ok = self._basic_ok(environ.get("HTTP_AUTHORIZATION", ""))
        if ok is False:
            time.sleep(1)              # slow down password guessing
        return bool(ok)

    def denied(self, environ):
        """(status, content type, body) for a request that isn't signed in."""
        path = environ.get("PATH_INFO", "/")
        page = environ.get("REQUEST_METHOD", "GET").upper() in ("GET", "HEAD") and not path.startswith(("/api/", "/vendor/"))
        if not page:
            return _json("401 Unauthorized", {"error": "Sign in to the tracker first.", "sign_in": True})
        query = environ.get("QUERY_STRING", "")
        return self._page("401 Unauthorized", environ, next_=path + ("?" + query if query else ""))

    def handle(self, environ):
        """Answer /login and /logout: (status, content type, body, headers)."""
        path, method = environ["PATH_INFO"], environ.get("REQUEST_METHOD", "GET").upper()
        if method in ("GET", "HEAD"):
            if path == "/login" and not self.check(environ):
                return *self._page("200 OK", environ), []
            return *_redirect(), [("Location", "./")]
        if method != "POST":
            return *_json("405 Method Not Allowed", {"error": "Use POST."}), [("Allow", "GET, POST")]
        if environ.get("HTTP_SEC_FETCH_SITE", "same-origin") in ("cross-site", "same-site"):
            return *_json("403 Forbidden", {"error": "This request came from another website."}), []

        if path == "/logout":
            token = _cookie(environ)
            if token:
                self._end(token)
            return *_json("200 OK", {"ok": True}), [_set_cookie(environ, SIGNED_OUT)]

        form = _form(environ)
        if form is None:
            return *_json("400 Bad Request", {"error": "The sign-in form was missing or too large."}), []
        user, next_ = form.get("username", ""), form.get("next", "")
        wants_json = "application/json" in environ.get("HTTP_ACCEPT", "")      # the page's own "sign in again" window
        if not self.password_ok(user, form.get("password", "")):
            time.sleep(1)              # slow down password guessing
            if wants_json:
                return *_json("401 Unauthorized", {"error": "Wrong username or password."}), []
            return *self._page("401 Unauthorized", environ, user, next_, "Wrong username or password."), []
        cookie = _set_cookie(environ, self._create())
        if wants_json:
            return *_json("200 OK", {"ok": True}), [cookie]
        # "./" in front keeps this on the tracker, whatever `next` says
        return *_redirect(), [("Location", "./" + quote(next_.lstrip("/"), safe="/?=&%")), cookie]

    def _page(self, status: str, environ, user: str = "", next_: str = "", error: str = ""):
        up = "../" * (environ.get("PATH_INFO", "/").count("/") - 1)
        page = LOGIN_HTML.read_text(encoding="utf-8")
        for key, value in (("action", up + "login"), ("user", user), ("next", next_), ("error", error)):
            page = page.replace("{{" + key + "}}", html.escape(value.replace("{{", ""), quote=True))
        return status, "text/html; charset=utf-8", page.encode()


def _json(status: str, obj):
    return status, "application/json", json.dumps(obj).encode()


def _redirect():
    return "303 See Other", "text/plain; charset=utf-8", b""


def _cookie(environ) -> str:
    try:
        morsel = SimpleCookie(environ.get("HTTP_COOKIE", "")).get(COOKIE)
    except CookieError:
        return ""
    return morsel.value if morsel else ""


def _set_cookie(environ, value: str):
    https = environ.get("wsgi.url_scheme") == "https" or environ.get("HTTP_X_FORWARDED_PROTO", "").lower() == "https"
    return "Set-Cookie", f"{COOKIE}={value}; Path=/; HttpOnly; SameSite=Lax" + ("; Secure" if https else "")


def _form(environ) -> dict | None:
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        return None
    if not 0 < length <= MAX_FORM_BYTES:
        return None
    try:
        fields = parse_qs(environ["wsgi.input"].read(length).decode("utf-8"), keep_blank_values=True)
    except ValueError:
        return None
    return {k: v[0] for k, v in fields.items()}
