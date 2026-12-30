"""Tests for the login page and sessions (auth.py)."""
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from base64 import b64encode
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import auth  # noqa: E402
from test_server import free_port  # noqa: E402

FORM = {"Content-Type": "application/x-www-form-urlencoded"}


class SignInTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        self.proc = None
        self.start()

    def tearDown(self):
        self.stop()
        self.tmp.cleanup()

    def start(self, password="pässword"):
        self.port = free_port()
        env = dict(os.environ, TRACKER_DATA_DIR=str(self.data), TRACKER_PASSWORD=password)
        env.pop("TRACKER_USER", None)
        self.proc = subprocess.Popen([sys.executable, str(ROOT / "app.py"), "--port", str(self.port)],
                                     env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                self.req("GET", "/healthz")
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    def stop(self):
        self.proc.terminate()
        self.proc.wait(10)

    def req(self, method, path, body=None, headers=None, cookie=None):
        h = dict(headers or {})
        if cookie:
            h["Cookie"] = cookie
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)   # doesn't follow redirects
        try:
            con.request(method, path, body, h)
            r = con.getresponse()
            return r.status, r.headers, r.read()
        finally:
            con.close()

    def sign_in(self, password="pässword", user="tracker", headers=None, **extra):
        return self.req("POST", "/login", urlencode({"username": user, "password": password, **extra}), {**FORM, **(headers or {})})

    def cookie(self, **kw):
        status, headers, _ = self.sign_in(**kw)
        self.assertEqual(status, 303)
        return headers["Set-Cookie"].split(";")[0]

    def test_login_page_and_cookie(self):
        status, headers, body = self.req("GET", "/")
        self.assertEqual(status, 401)
        self.assertNotIn("WWW-Authenticate", headers)          # that would bring back the browser's popup
        self.assertIn(b'action="login"', body)
        self.assertNotIn(b"{{", body)

        status, headers, _ = self.sign_in()
        self.assertEqual((status, headers["Location"]), (303, "./"))
        self.assertIn("HttpOnly; SameSite=Lax", headers["Set-Cookie"])
        self.assertNotIn("Secure", headers["Set-Cookie"])
        cookie = headers["Set-Cookie"].split(";")[0]
        self.assertIn(b"initSqlJs", self.req("GET", "/", cookie=cookie)[2])
        self.assertEqual(self.req("GET", "/api/info", cookie=cookie)[0], 200)
        self.assertEqual(self.req("GET", "/login", cookie=cookie)[0], 303)
        self.assertIn("Secure", self.sign_in(headers={"X-Forwarded-Proto": "https"})[1]["Set-Cookie"])
        # the file on disk can't be used to sign in
        self.assertNotIn(cookie.split("=")[1], (self.data / "sessions.json").read_text())

    def test_refused(self):
        status, headers, body = self.sign_in(password="wrong", user='"><script>x</script>')
        self.assertEqual(status, 401)
        self.assertNotIn("Set-Cookie", headers)
        self.assertIn(b"Wrong username or password.", body)
        self.assertNotIn(b"<script>x", body)
        self.assertEqual(self.sign_in(user="someone")[0], 401)
        self.assertEqual(self.sign_in(headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.req("POST", "/login", "x" * 5000, FORM)[0], 400)
        for cookie in ("tracker_session=made-up", "tracker_session=", "junk;;=\x01"):
            self.assertEqual(self.req("GET", "/api/db", cookie=cookie)[0], 401)
        self.assertTrue(json.loads(self.req("PUT", "/api/db", b"x")[2])["sign_in"])

    def test_returns_to_the_page_asked_for_and_nowhere_else(self):
        body = self.req("GET", "/?3dfun")[2].decode()
        self.assertEqual(re.search(r'name="next" value="([^"]*)"', body)[1], "/?3dfun")
        self.assertEqual(self.sign_in(next="/?3dfun")[1]["Location"], "./?3dfun")
        self.assertIn(b'action="../login"', self.req("GET", "/some/page")[2])
        for bad in ("//evil.example", "https://evil.example", "/\r\nX-Bad: 1"):
            _, headers, _ = self.sign_in(next=bad)
            self.assertTrue(headers["Location"].startswith("./"))
            self.assertNotIn("X-Bad", headers)

    def test_sessions_survive_a_restart_but_not_a_new_password(self):
        cookie = self.cookie()
        self.stop()
        self.start()
        self.assertEqual(self.req("GET", "/api/info", cookie=cookie)[0], 200)
        self.stop()
        self.start("another")
        self.assertEqual(self.req("GET", "/api/info", cookie=cookie)[0], 401)

    def test_sign_out(self):
        cookie, other = self.cookie(), self.cookie()
        basic = {"Authorization": "Basic " + b64encode("tracker:pässword".encode()).decode()}
        self.assertEqual(self.req("POST", "/logout", headers={"Sec-Fetch-Site": "cross-site"}, cookie=cookie)[0], 403)
        status, headers, _ = self.req("POST", "/logout", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(self.req("GET", "/api/info", cookie=cookie)[0], 401)
        self.assertEqual(self.req("GET", "/api/info", cookie=other)[0], 200)      # other devices stay signed in
        # Basic works for /api/ only, and not in a browser that signed out
        self.assertEqual(self.req("GET", "/api/info", headers=basic)[0], 200)
        self.assertEqual(self.req("GET", "/", headers=basic)[0], 401)
        self.assertEqual(self.req("GET", "/api/info", headers=basic, cookie=headers["Set-Cookie"].split(";")[0])[0], 401)

    def test_unused_sessions_end(self):
        a = auth.Auth("u", "p", self.data)
        token = a._create()
        self.assertTrue(a._session_ok(token))
        a._store({a._id(token): time.time() - 2 * auth.TOUCH_SECONDS})
        self.assertTrue(a._session_ok(token))
        self.assertGreater(a._load()[a._id(token)], time.time() - 60)              # using it renews it
        a.path.write_text(json.dumps({a._id(token): time.time() - auth.IDLE_SECONDS - 1}))
        self.assertFalse(a._session_ok(token))
        a.path.write_text("damaged")
        self.assertFalse(a._session_ok(token))


if __name__ == "__main__":
    unittest.main()
