"""Tests for the read-only API (/api/v1). Synthetic data, in the page's real schema taken from index.html."""
import base64
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import api  # noqa: E402
from test_server import free_port  # noqa: E402

SCHEMA = re.search(r"const SCHEMA_SQL = `(.*?)`;", (ROOT / "index.html").read_text(encoding="utf-8"), re.S).group(1)


def sample_db(path: Path, schema_version: int = 5) -> None:
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.execute("INSERT INTO settings VALUES ('schema_version', ?)", (str(schema_version),))
    con.executescript("""
        INSERT INTO clients (id, uuid, name, archived, start_ym) VALUES
          (1, 'c-main', 'Sample Bakery', 0, '2025-02'), (2, 'c-old', 'Old Client', 1, NULL);
        INSERT INTO accounts (id, uuid, client_id, name, type, has_gl, closing_day, close_next, closed, sort_order) VALUES
          (1, 'a-card', 1, 'Card', 'credit_card', 0, 15, 1, NULL, 0),
          (2, 'a-chk',  1, 'Checking', 'checking', 1, NULL, 0, '2026-10', 1);
        INSERT INTO client_years VALUES (1, 2025, 1);
        INSERT INTO periods (account_id, year, month, stmt_status, gl_status, reconciled, begin_bal, end_bal, gl_bal, rec_basis, skipped) VALUES
          (2, 2025, 11, 'entered', 'not_received', 1, NULL, 10000, 777, NULL, 0),
          (2, 2026, 0, 'entered', 'entered', 1, NULL, 12550, 12500, NULL, 0),
          (2, 2026, 1, 'entered', 'not_received', 1, 12000, NULL, NULL, 'bank', 0),
          (2, 2026, 2, 'not_received', 'not_received', 0, NULL, NULL, NULL, NULL, 1);
    """)
    con.commit()
    con.close()


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.data = Path(cls.tmp.name) / "data dir"      # a space, as Windows paths often have
        cls.data.mkdir()
        sample_db(cls.data / "tracker.db")
        cls.env = dict(os.environ, TRACKER_DATA_DIR=str(cls.data), TRACKER_PASSWORD="test-password")
        cls.token = cls.cli("--new-token", "test app").stdout.split("\n\n")[1].strip()
        port = free_port()
        cls.base = f"http://127.0.0.1:{port}"
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "app.py"), "--port", str(port)],
                                    env=cls.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.base + "/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(10)
        cls.tmp.cleanup()

    @classmethod
    def cli(cls, *args):
        return subprocess.run([sys.executable, str(ROOT / "app.py"), *args], env=cls.env, capture_output=True, text=True, timeout=30)

    def get(self, path, token=None, method="GET"):
        auth = f"Bearer {token or self.token}"
        r = urllib.request.Request(self.base + path, method=method, headers={"Authorization": auth})
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            body = e.read()
            return e.code, json.loads(body) if e.headers["Content-Type"] == "application/json" else body

    def test_needs_its_own_token(self):
        self.assertEqual(self.get("/api/v1/clients", token="rt_wrong")[0], 401)
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(self.base + "/api/v1/clients", timeout=10)
        self.assertEqual(e.exception.code, 401)
        e.exception.close()
        # The token opens only the API, not the page or the whole database.
        self.assertEqual(self.get("/api/db")[0], 401)
        self.assertNotIn(self.token, (self.data / api.TOKEN_FILE).read_text())

    def test_tokens_can_be_revoked_while_running(self):
        extra = self.cli("--new-token", "short-lived").stdout.split("\n\n")[1].strip()
        self.assertNotEqual(self.cli("--new-token", "short-lived").returncode, 0)   # names are unique
        self.assertIn("short-lived", self.cli("--list-tokens").stdout)
        self.assertEqual(self.get("/api/v1", token=extra)[0], 200)
        self.assertEqual(self.cli("--revoke-token", "short-lived").returncode, 0)
        self.assertEqual(self.get("/api/v1", token=extra)[0], 401)
        self.assertEqual(self.get("/api/v1")[0], 200)

    def page(self, path, body=None, **headers):
        """A request the way the tracker page sends it: browser sign-in plus the X-Tracker header."""
        headers = {"Authorization": "Basic " + base64.b64encode(b"tracker:test-password").decode(), "X-Tracker": "1",
                   "Content-Type": "application/json", **{k.replace("_", "-"): v for k, v in headers.items()}}
        r = urllib.request.Request(self.base + path, method="GET" if body is None else "POST",
                                   data=None if body is None else json.dumps(body).encode(),
                                   headers={k: v for k, v in headers.items() if v})
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            data = e.read()
            return e.code, json.loads(data) if e.headers["Content-Type"] == "application/json" else data

    def test_page_manages_tokens(self):
        status, made = self.page("/api/tokens", {"name": " Page app "})
        self.assertEqual((status, made["name"]), (201, "Page app"))

        def listed():
            return {t["name"]: t for t in self.page("/api/tokens")[1]["tokens"]}
        self.assertIsNone(listed()["Page app"]["last_used"])
        self.assertEqual(self.get("/api/v1", token=made["token"])[0], 200)
        self.assertTrue(listed()["Page app"]["last_used"])
        everything = json.dumps(self.page("/api/tokens")[1])
        self.assertNotIn(made["token"], everything)
        self.assertNotIn("sha256", everything)
        self.assertEqual(self.page("/api/tokens", {"name": "Page app"})[0], 422)        # names are unique
        self.assertEqual(self.page("/api/tokens", {"name": "  "})[0], 422)
        self.assertEqual(self.page("/api/tokens", {"name": "x" * 61})[0], 422)
        self.assertEqual(self.page("/api/tokens", {"name": ["x"]})[0], 400)
        self.assertEqual(self.page("/api/tokens/revoke", {"name": "Page app"})[0], 200)
        self.assertEqual(self.page("/api/tokens/revoke", {"name": "Page app"})[0], 404)
        self.assertEqual(self.get("/api/v1", token=made["token"])[0], 401)
        self.assertIn("# Reconciliation Tracker API v1", self.page("/api/docs")[1]["markdown"])

    def test_only_the_signed_in_page_manages_tokens(self):
        before = (self.data / api.TOKEN_FILE).read_text()
        for path, body in [("/api/tokens", None), ("/api/tokens", {"name": "sneaky"}), ("/api/tokens/revoke", {"name": "test app"}),
                           ("/api/docs", None)]:
            self.assertEqual(self.page(path, body, Authorization=None)[0], 401, path)
            self.assertEqual(self.page(path, body, Authorization=f"Bearer {self.token}")[0], 401, path)   # an API token
            self.assertEqual(self.page(path, body, X_Tracker=None)[0], 403, path)                         # another site's form
            self.assertEqual(self.page(path, body, Sec_Fetch_Site="cross-site")[0], 403, path)
        # A browser asks before letting another site send X-Tracker; the answer must not allow it.
        r = urllib.request.Request(self.base + "/api/tokens", method="OPTIONS", headers={"Origin": "https://evil.example"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(r, timeout=10)
        self.assertIsNone(e.exception.headers["Access-Control-Allow-Origin"])
        e.exception.close()
        self.assertEqual((self.data / api.TOKEN_FILE).read_text(), before)

    def test_read_only(self):
        before = (self.data / "tracker.db").read_bytes()
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            self.assertEqual(self.get("/api/v1/clients", method=method)[0], 405)
        self.assertEqual((self.data / "tracker.db").read_bytes(), before)

    def test_clients_and_accounts(self):
        self.assertEqual([c["id"] for c in self.get("/api/v1/clients")[1]["clients"]], ["c-main"])
        self.assertEqual([c["id"] for c in self.get("/api/v1/clients?include_archived=true")[1]["clients"]], ["c-main", "c-old"])
        body = self.get("/api/v1/clients/c-main/accounts")[1]
        self.assertEqual(body["client"]["tracking_starts"], "2025-02")
        self.assertEqual([(a["id"], a["group"]) for a in body["accounts"]], [("a-chk", "bank"), ("a-card", "liability")])

    def test_periods(self):
        status, body = self.get("/api/v1/accounts/a-chk/periods?year=2026")
        self.assertEqual((status, len(body["periods"]), body["gl_tracked"]), (200, 12, True))
        jan, feb, mar = body["periods"][:3]
        self.assertEqual((jan["month"], jan["closing_date"], jan["reconciliation_state"]), ("2026-01", "2026-01-31", "done"))
        self.assertEqual((jan["beginning_balance_cents"], jan["beginning_balance_source"]), (10000, "carried"))   # from December
        self.assertEqual((jan["ending_balance_cents"], jan["difference_cents"]), (12550, 50))
        self.assertEqual((feb["beginning_balance_cents"], feb["beginning_balance_source"]), (12000, "entered"))
        self.assertEqual((feb["reconciliation_state"], feb["difference_cents"]), ("provisional", None))
        self.assertEqual((mar["no_activity"], mar["reconciliation_state"], mar["beginning_balance_source"]), (True, "open", None))
        self.assertEqual([p["active"] for p in body["periods"]], [True] * 10 + [False] * 2)     # closed after October

    def test_no_gl_year_and_client_start(self):
        body = self.get("/api/v1/accounts/a-chk/periods?year=2025")[1]
        dec = body["periods"][11]
        self.assertFalse(body["gl_tracked"])
        self.assertEqual((dec["gl_status"], dec["gl_balance_cents"], dec["reconciliation_state"]), (None, None, "done"))
        self.assertEqual([p["active"] for p in body["periods"][:2]], [False, True])

    def test_closes_following_month(self):
        periods = self.get("/api/v1/accounts/a-card/periods?year=2026")[1]["periods"]
        self.assertEqual((periods[0]["closing_date"], periods[11]["closing_date"]), ("2026-02-15", "2027-01-15"))

    def test_bad_requests(self):
        for path, want in [("/api/v1/accounts/a-chk/periods", 400), ("/api/v1/accounts/a-chk/periods?year=abc", 400),
                           ("/api/v1/clients?include_archived=maybe", 400), ("/api/v1/accounts/nope/periods?year=2026", 404),
                           ("/api/v1/clients/nope/accounts", 404), ("/api/v1/nope", 404)]:
            status, body = self.get(path)
            self.assertEqual(status, want, path)
            self.assertTrue(body["error"])


class ApiUnitTest(unittest.TestCase):
    def test_recon_states(self):
        def state(stmt, gl, basis=None, has_gl=True, reconciled=1):
            return api.recon_state({"stmt_status": stmt, "gl_status": gl, "rec_basis": basis, "reconciled": reconciled}, has_gl)
        self.assertEqual(state("entered", "entered", reconciled=0), "open")
        self.assertEqual(state("entered", "entered"), "done")
        self.assertEqual(state("entered", "entered_no_scan"), "needs_scan")
        self.assertEqual(state("received", "entered"), "statement_missing")
        self.assertEqual(state("entered", "received", "bank"), "provisional")
        self.assertEqual(state("entered", "received", "bank_ok"), "done")
        self.assertEqual(state("entered_no_scan", "received", "bank_ok"), "needs_scan")
        self.assertEqual(state("entered", "entered", "bank"), "needs_review")
        self.assertEqual(state("entered", "not_received", has_gl=False), "done")

    def test_without_a_password_only_local_addresses_manage_tokens(self):
        with tempfile.TemporaryDirectory() as d:
            def status(host):
                env = {"PATH_INFO": "/api/tokens", "HTTP_X_TRACKER": "1", "HTTP_HOST": host}
                return api.manage(env, data_dir=Path(d), local_only=True)[0][:3]
            self.assertEqual([status(h) for h in ("localhost:8000", "127.0.0.1:8000", "[::1]:8000")], ["200"] * 3)
            self.assertEqual([status(h) for h in ("evil.example:8000", "localhost.evil.example", "", "[bad")], ["403"] * 4)

    def test_missing_or_old_database(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(api, "_authorized", return_value=True):
            path = Path(d) / "tracker.db"

            def call():
                return api.handle({"PATH_INFO": "/api/v1/clients"}, db_path=path, data_dir=Path(d),
                                  lock=threading.Lock(), version=lambda: '"x"')
            self.assertEqual(call()[0][:3], "503")
            sample_db(path, schema_version=4)
            status, body, _ = call()
            self.assertEqual(status[:3], "503")
            self.assertIn("Open the tracker", body["error"])


if __name__ == "__main__":
    unittest.main()
