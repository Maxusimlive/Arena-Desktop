"""Regressions for the native chat.qwen.ai client: token rotation, the SSE
phase stream, the modality bodies copied from the user's HARs, the JSON
envelope + wanx task polling of video generation, and chats/new."""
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
        if self.path.startswith("/api/v2/task/status/"):
            self.server.task_polls = getattr(self.server, "task_polls", 0) + 1
            status = "running" if self.server.task_polls < 2 else "success"
            return self._json({"success": True, "data": {
                "chat_type": "t2v", "task_status": status,
                "content": "https://cdn.example/video.mp4"}})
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
        if self.path.startswith("/api/v2/chats/new"):
            self.server.seen_new_chat = body
            return self._json({"success": True,
                               "data": {"id": "chat-1"}})
        if self.path.startswith("/api/v2/entitlement/credits/verify"):
            return self._json({"success": True,
                               "data": {"access": True, "willDeduct": True}})
        if self.path.startswith("/api/v2/chat/completions"):
            self.server.seen_completion = body
            self.server.seen_auth = self.headers.get("Authorization") or ""
            if body.get("stream") is False:
                # video: JSON envelope with an async wanx task
                return self._json({"success": True, "data": {"messages": [{
                    "role": "assistant",
                    "content_list": [{"content": "generating video…",
                                      "phase": "answer",
                                      "status": "finished"}],
                    "extra": {"wanx": {"task_id": "zds_test",
                                       "status": "processing",
                                       "chat_type": "t2v"}}}]}})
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
    qwen_web.BASE = f"http://127.0.0.1:{httpd.server_address[1]}"
    qwen_web.AUTH_BASE = qwen_web.BASE
    return httpd


def client_for(httpd, access="", refresh="fresh"):
    return qwen_web.QwenWebClient(access=access, refresh=refresh)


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


def test_stream_yields_phases_and_the_agent_body_matches_the_har():
    httpd = server()
    try:
        client = client_for(httpd, access=_jwt(600))
        events = list(client.stream("chat-1", "m2", "открой мне пустой блокнот",
                                    "qwen4-max", style="Thinking",
                                    intensity="High", modality="agent"))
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


def test_modality_bodies_match_the_modes_har():
    httpd = server()
    try:
        client = client_for(httpd, access=_jwt(600))
        cases = {
            "webdev": ("artifacts", "web_dev", {"subChatType": "web_dev"}),
            "image": ("t2i", "t2i", {"model": "qwen-image-3.0",
                                     "size": "16:9"}),
            "search": ("search", "search", {"subChatType": "search"}),
        }
        for modality, (chat_type, sub, meta) in cases.items():
            list(client.stream("chat-1", "m2", "x", "qwen4-max",
                               modality=modality))
            message = httpd.seen_completion["messages"][0]
            assert message["chat_type"] == chat_type, modality
            assert message["sub_chat_type"] == sub, modality
            for key, value in meta.items():
                assert message["extra"]["meta"][key] == value, modality
            assert message["feature_config"]["auto_search"] is True
        # video: stream False, biz_data with happyhorse11, envelope + task
        result = client.send("chat-1", "m2", "сделай видео", "qwen4-max",
                             modality="video")
        body = httpd.seen_completion
        assert body["stream"] is False
        message = body["messages"][0]
        assert message["chat_type"] == "t2v"
        assert message["sub_chat_type"] == "zaodian_generate_video"
        biz = json.loads(message["extra"]["meta"]["biz_data"])
        assert biz["req"]["rootModel"] == "happyhorse11"
        assert biz["req"]["params"]["resolution"] == "720P"
        assert "generating video…" in result["answer"]
        assert result["tasks"] and result["tasks"][0]["task_id"] == "zds_test"
        assert result["tasks"][0]["status"] == "success"   # polled to the end
        assert "video.mp4" in result["tasks"][0]["content"]
    finally:
        httpd.shutdown()


def test_new_chat_uses_chats_new_and_leaf_lookup_works():
    httpd = server()
    try:
        client = client_for(httpd, access=_jwt(600))
        assert client.new_chat("Arena bridge", "qwen4-max",
                               modality="webdev") == "chat-1"
        assert httpd.seen_new_chat["chat_type"] == "artifacts"
        assert httpd.seen_new_chat["models"] == ["qwen4-max"]
        leaf, title = client.chat_leaf("chat-1")
        assert leaf == "m2" and title == "t"
        assert client.workspace_files("chat-1") == ["cloudflared"]
        assert client.credits_verify("t2v", 30)["access"] is True
        models = client.models(agent=True)
        assert models[0]["id"] == "qwen4-max"
    finally:
        httpd.shutdown()
