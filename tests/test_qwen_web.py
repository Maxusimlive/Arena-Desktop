"""Regressions for the native chat.qwen.ai client: token rotation, the SSE
phase stream and the exact request body the web UI itself sends."""
import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from arena import qwen_web


def _jwt(exp_offset: int) -> str:
    head = base64.urlsafe_b64encode(b'{"alg":"HS256"}').rstrip(b"=")
    payload = base64.urlsafe_b64encode(
        json.dumps({"exp": time.time() + exp_offset,
                    "type": "access_token"}).encode()).rstrip(b"=")
    return f"{head.decode()}.{payload.decode()}.sig"


class FakeQwen(BaseHTTPRequestHandler):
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
            if "refresh_token=" not in cookie:
                return self._json({"success": False}, 401)
            self.server.seen_refresh_cookie = cookie
            return self._json({"success": True,
                               "data": {"access_token": _jwt(600),
                                        "refresh_token": "rotated-refresh"}})
        if self.path.startswith("/api/v2/models/agent_mode"):
            return self._json({"success": True, "data": {"data": [
                {"id": "qwen4-max", "name": "Qwen4-Max",
                 "info": {"meta": {"short_description": "flagship",
                                   "reasoning_efforts": ["low", "high"]}}}]}})
        if self.path.startswith("/api/v2/models/"):
            return self._json({"success": True, "data": {"data": [
                {"id": "qwen3.7-plus", "name": "Qwen3.7-Plus",
                 "info": {"meta": {"short_description": "default"}}}]}})
        if "/workspace-files" in self.path:
            return self._json({"success": True, "data": ["cloudflared"]})
        if self.path.startswith("/api/v2/chats/chat-1"):
            return self._json({"success": True, "data": {"title": "t", "chat": {
                "history": {"messages": {
                    "m1": {"id": "m1", "role": "user", "timestamp": 1,
                           "childrenIds": ["m2"]},
                    "m2": {"id": "m2", "role": "assistant", "timestamp": 2,
                           "childrenIds": []}}}}}})
        return self._json({"success": False}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or "0")
        body = json.loads(self.rfile.read(length).decode())
        if self.path.startswith("/api/v2/chats"):
            self.server.seen_chat_body = body
            return self._json({"success": True, "data": {"id": "chat-1"}})
        if self.path.startswith("/api/v2/chat/completions"):
            self.server.seen_completion = body
            self.server.seen_auth = self.headers.get("Authorization") or ""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            events = [
                {"response.created": {"response_id": "r-1",
                                      "chat_id": "chat-1"}},
                {"choices": [{"delta": {"role": "assistant", "phase": "think",
                                        "content": "thinking…",
                                        "status": "typing"}}]},
                {"choices": [{"delta": {"role": "assistant",
                                        "phase": "answer",
                                        "content": "BRIDGE READY",
                                        "status": "typing"}}]},
                {"choices": [{"delta": {"role": "assistant",
                                        "phase": "answer", "content": "",
                                        "status": "finished"}}]},
            ]
            for event in events:
                self.wfile.write(b"data: " + json.dumps(event).encode()
                                 + b"\n\n")
                self.wfile.flush()
            return
        return self._json({"success": False}, 404)


def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeQwen)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def client_for(httpd, access="", refresh="fresh"):
    client = qwen_web.QwenWebClient(access=access, refresh=refresh)
    qwen_web.BASE = f"http://127.0.0.1:{httpd.server_address[1]}"
    qwen_web.AUTH_BASE = qwen_web.BASE
    return client


def test_parse_paste_accepts_cookie_header_and_bearer_line():
    got = qwen_web.parse_paste(
        "acw_tc=x; refresh_token=RRRR; sca=1\n")
    assert got["refresh"] == "RRRR" and got["access"] == ""
    got = qwen_web.parse_paste("Authorization: Bearer eyJhbGci.tok.sig")
    assert got["access"] == "eyJhbGci.tok.sig"


def test_refresh_rotates_the_pair_and_needs_no_access_token():
    httpd = server()
    try:
        client = client_for(httpd, access="", refresh="fresh")
        assert client.needs_refresh()
        client.ensure_access()
        assert client.access and client.refresh_token == "rotated-refresh"
        assert "refresh_token=fresh" in httpd.seen_refresh_cookie
    finally:
        httpd.shutdown()


def test_stream_yields_phases_and_the_body_matches_the_web_ui():
    httpd = server()
    try:
        client = client_for(httpd, access=_jwt(600))
        events = list(client.stream("chat-1", "m2", "открой мне пустой блакнот",
                                    "qwen4-max", style="Thinking",
                                    intensity="High", agent=True))
        kinds = [e["kind"] for e in events]
        assert kinds[0] == "created" and kinds[-1] == "done"
        thinks = [e["text"] for e in events
                  if e["kind"] == "delta" and e["phase"] == "think"]
        answers = [e["text"] for e in events
                   if e["kind"] == "delta" and e["phase"] == "answer"]
        assert thinks == ["thinking…"] and "BRIDGE READY" in answers
        body = httpd.seen_completion
        message = body["messages"][0]
        assert body["stream"] is True and body["version"] == "2.1"
        assert body["model"] == "qwen4-max" and body["parent_id"] == "m2"
        assert body["reasoning_effort"] == "high"
        assert message["chat_type"] == "agent_mode"
        assert message["sub_chat_type"] == "lite"
        assert message["feature_config"]["thinking_mode"] == "High"
        assert message["feature_config"]["output_schema"] == "phase"
        assert httpd.seen_auth.startswith("Bearer eyJ")
    finally:
        httpd.shutdown()


def test_send_collects_think_and_answer_and_leaf_lookup_works():
    httpd = server()
    try:
        client = client_for(httpd, access=_jwt(600))
        result = client.send("chat-1", "m2", "привет", "qwen4-max")
        assert result["think"] == "thinking…"
        assert result["answer"] == "BRIDGE READY"
        assert result["response_id"] == "r-1"
        leaf, title = client.chat_leaf("chat-1")
        assert leaf == "m2" and title == "t"
        assert client.new_chat("Arena bridge", "qwen4-max") == "chat-1"
        assert client.workspace_files("chat-1") == ["cloudflared"]
        models = client.models(agent=True)
        assert models[0]["id"] == "qwen4-max"
        assert models[0]["reasoning_efforts"] == ["low", "high"]
    finally:
        httpd.shutdown()
