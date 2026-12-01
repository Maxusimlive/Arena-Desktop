"""Umbrella regression suite for the upstream port (PlayzAe/arena.ai-desktop).

Each test pins one headline behaviour of the 6.9.0 -> 6.12.8 rework and fails
without the corresponding change:

1. ``message.metadata.uploads`` binds agent uploads to the CAS mint key;
2. file parts stay bare (type/url/mediaType/filename only);
3. unreadable or unsupported attachments are refused before the wire;
4. a note typed during a live native turn is appended into that very turn.
"""

import io

import pytest
from PIL import Image

from arena import native_agent
from arena.web import app as web


def _png_bytes():
    buf = io.BytesIO()
    Image.new("RGB", (1, 1), (10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


def test_port_upload_binding_in_append_body():
    body = native_agent.build_append_body(
        "what is on the photo?", "https://arena.ai/agent?c=1", files=[{
            "url": "/api/chat/workspace/cas/user/abc",
            "mediaType": "image/png", "filename": "i.png",
            "key": "cas/users/u1/abc", "size": 42, "hash": "abc"}])
    meta = body["payload"]["message"]["metadata"]
    assert meta["manifestNodeId"] is None
    assert meta["uploads"] == [{"key": "cas/users/u1/abc",
                                "filename": "i.png",
                                "mediaType": "image/png"}]


def test_port_file_part_is_bare():
    msg = native_agent.user_message("look", files=[{
        "url": "/api/chat/workspace/cas/user/abc",
        "mediaType": "image/png", "filename": "i.png",
        "key": "cas/users/u1/abc", "size": 42, "hash": "abc",
        "validated": True, "metadata": {"x": 1}}])
    part = msg["parts"][0]
    assert set(part) == {"type", "url", "mediaType", "filename"}


def test_port_unreadable_attachment_refused_before_wire():
    ok, err = web._request_attachments({"attachments": [
        {"name": "clip.mp4", "mediaType": "video/mp4",
         "url": "/api/chat/workspace/cas/user/abc"}]}, True)
    assert ok is None and "video" in err.lower()
    ok, err = web._request_attachments({"attachments": [
        {"name": "i.png", "mediaType": "image/png",
         "url": "http://127.0.0.1:9/preview.png"}]}, True)
    assert ok is None and "stale" in err.lower()


def test_port_live_steer_delivers_into_running_turn(monkeypatch):
    sent = {}

    def fake_append(client, addr, pat, payload, part_id=None):
        sent["payload"] = payload
        return {}, 200

    monkeypatch.setattr(web, "_native_append", fake_append)
    monkeypatch.setattr(web, "_engine_on", lambda: False)
    chat = "01a2167b-0099-711b-9dbb-6d55e1bdc80e"
    web._native_live_register(chat, {"session_id": "s9",
                                     "trigger_address": "https://arena.ai/agent?c=s9"})
    try:
        res = web.app.test_client().post(
            f"/api/chats/{chat}/notify",
            json={"text": "use the red frame instead"}).get_json()
        assert res["delivered"] == "live"
        parts = sent["payload"]["payload"]["message"]["parts"]
        assert parts[-1]["text"] == "use the red frame instead"
    finally:
        web._native_live_unregister(chat)
