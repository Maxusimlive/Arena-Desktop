"""Regressions for the no-paste Qwen session: the protected store round-trip
and the silent attach that lifts a refresh_token out of a browser cookie jar
(Firefox here) and rotates a fresh pair — nothing typed by hand."""
import base64
import json
import os
import sqlite3
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from arena import qwen_session, qwen_web


def _jwt(exp_offset: int) -> str:
    head = base64.urlsafe_b64encode(b'{"alg":"HS256"}').rstrip(b"=")
    payload = base64.urlsafe_b64encode(
        json.dumps({"exp": time.time() + exp_offset}).encode()).rstrip(b"=")
    return f"{head.decode()}.{payload.decode()}.sig"


class FakeAuth(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, payload, code=200):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/v2/auths/refresh"):
            cookie = self.headers.get("Cookie") or ""
            if "refresh_token=ff-refresh" not in cookie:
                return self._json({"success": False}, 401)
            return self._json({"success": True, "data": {
                "access_token": _jwt(600), "refresh_token": "rotated-ff"}})
        if self.path.startswith("/api/v2/auths/"):
            auth = self.headers.get("Authorization") or ""
            if not auth.startswith("Bearer "):
                return self._json({"success": False}, 401)
            return self._json({"success": True, "data": {
                "email": "22mitroshka22@gmail.com", "id": "8886f74b"}})
        return self._json({"success": False}, 404)


def _fake_auth_server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeAuth)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    qwen_web.BASE = f"http://127.0.0.1:{httpd.server_address[1]}"
    qwen_web.AUTH_BASE = qwen_web.BASE
    return httpd


def _firefox_profile_with(refresh_value: str) -> str:
    """A Firefox profile dir whose cookies.sqlite holds the qwen.ai token."""
    profile = tempfile.mkdtemp(prefix="ff-profile-")
    db = os.path.join(profile, "cookies.sqlite")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE moz_cookies (id INTEGER PRIMARY KEY, "
                 "name TEXT, value TEXT, host TEXT, baseDomain TEXT)")
    conn.execute("INSERT INTO moz_cookies (name, value, host, baseDomain) "
                 "VALUES ('refresh_token', ?, '.qwen.ai', 'qwen.ai')",
                 (refresh_value,))
    conn.commit()
    conn.close()
    return profile


def test_store_round_trip_is_protected_and_readable():
    path = os.path.join(tempfile.mkdtemp(), "qwen_web.json")
    qwen_session.STORE_OVERRIDE = path
    try:
        qwen_session.save_store({"access": "a", "refresh": "r",
                                 "email": "e@x", "source": "firefox"})
        # On non-Windows protect_text is plaintext; on Windows it is DPAPI.
        # Either way load_store must hand back exactly what was saved.
        back = qwen_session.load_store()
        assert back["access"] == "a" and back["refresh"] == "r"
        assert back["email"] == "e@x" and back["source"] == "firefox"
        assert qwen_session.status()["connected"] is True
    finally:
        qwen_session.STORE_OVERRIDE = None
        try:
            os.unlink(path)
        except OSError:
            pass


def test_attach_lifts_the_firefox_cookie_and_rotates_a_pair():
    httpd = _fake_auth_server()
    path = os.path.join(tempfile.mkdtemp(), "qwen_web.json")
    qwen_session.STORE_OVERRIDE = path
    profile = _firefox_profile_with("ff-refresh")
    try:
        result = qwen_session.attach(firefox_glob=profile)
        assert result["ok"] is True
        assert result["source"] == "firefox"
        assert result["email"] == "22mitroshka22@gmail.com"
        store = qwen_session.load_store()
        # The rotated pair, not the raw cookie, is what got stored.
        assert store["refresh"] == "rotated-ff"
        assert store["access"] and store["email"] == "22mitroshka22@gmail.com"
        assert store["source"] == "firefox"
        # client() rebuilds from the store and needs no manual token.
        cli = qwen_session.client()
        assert cli.refresh_token == "rotated-ff"
    finally:
        httpd.shutdown()
        qwen_session.STORE_OVERRIDE = None


def test_attach_without_any_cookie_is_a_clean_error():
    httpd = _fake_auth_server()
    empty = tempfile.mkdtemp(prefix="ff-empty-")
    qwen_session.STORE_OVERRIDE = os.path.join(tempfile.mkdtemp(), "q.json")
    try:
        try:
            qwen_session.attach(firefox_glob=os.path.join(empty, "*"))
            assert False, "attach should have raised with no cookie anywhere"
        except qwen_web.QwenWebError as exc:
            assert exc.code == "no_session"
    finally:
        httpd.shutdown()
        qwen_session.STORE_OVERRIDE = None
