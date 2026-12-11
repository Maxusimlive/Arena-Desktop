"""Unit, edge-case and route tests for the desktop core: contracts, permissions,
agent tools, workspace mirroring, engine stream ordering and the Flask API."""

import json
import queue
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from arena import agent, contracts, permissions, workspace  # noqa: E402
from arena.api import generate_uuidv7  # noqa: E402
from arena.engine import BrowserEngine, EngineResponse  # noqa: E402

KEY = "6LeTGMcsAAAAALuIlkVwIxaAuZA8VledA6d3Nnb0"


def counter():
    it = iter(range(1000))
    return lambda: f"id-{next(it)}"


# ---------- contracts.build_chat ----------

def test_battle_new_omits_model_a_and_has_b_message():
    path, body = contracts.build_chat(eval_id="E", new=True, mode="battle", modality="chat", content="hi", ids=counter())
    assert path == contracts.PATHS["create"]
    assert body["mode"] == "battle" and body["id"] == "E"
    assert "modelAId" not in body and "modelBMessageId" in body
    assert body["recaptchaV3Token"] is None and "recaptchaV2Token" not in body
    assert body["userMessage"]["content"] == "hi"


def test_direct_new_uses_direct_battle_with_one_model():
    _, body = contracts.build_chat(eval_id="E", new=True, mode="direct-battle", modality="webdev", content="x",
                                   ids=counter(), model_a="M")
    assert body["modelAId"] == "M" and body["mode"] == "direct-battle" and body["modality"] == "webdev"
    assert "modelBMessageId" not in body and "modelBId" not in body


def test_side_by_side_needs_both_models():
    with pytest.raises(ValueError):
        contracts.build_chat(eval_id="E", new=True, mode="side-by-side", modality="chat", content="x", ids=counter(), model_a="A")
    _, body = contracts.build_chat(eval_id="E", new=True, mode="side-by-side", modality="chat", content="x",
                                   ids=counter(), model_a="A", model_b="B")
    assert body["modelAId"] == "A" and body["modelBId"] == "B" and "modelBMessageId" in body


def test_direct_without_model_is_rejected():
    with pytest.raises(ValueError):
        contracts.build_chat(eval_id="E", new=True, mode="direct-battle", modality="chat", content="x", ids=counter())


def test_follow_up_posts_to_eval_without_mode():
    path, body = contracts.build_chat(eval_id="E1", new=False, mode="battle", modality="chat", content="x", ids=counter())
    assert path == contracts.PATHS["post"].format(eval_id="E1")
    assert "mode" not in body


def test_v2_token_replaces_v3():
    _, body = contracts.build_chat(eval_id="E", new=True, mode="battle", modality="chat", content="x", ids=counter(), v2_token="T")
    assert body["recaptchaV2Token"] == "T" and "recaptchaV3Token" not in body


def test_message_ids_sort_after_eval_id():
    eval_id = generate_uuidv7()
    _, body = contracts.build_chat(eval_id=eval_id, new=True, mode="battle", modality="chat", content="x", ids=generate_uuidv7)
    assert eval_id < body["userMessageId"] < body["modelAMessageId"] < body["modelBMessageId"]


def test_ui_maps():
    assert contracts.api_mode("agent") == "direct-battle" and contracts.api_mode("direct") == "direct-battle"
    assert contracts.api_mode("battle") == "battle"
    assert contracts.api_modality("code") == "webdev" and contracts.api_modality("auto") == "auto"
    assert contracts.api_modality("video") == "video"
    with pytest.raises(ValueError):
        contracts.api_mode("nope")
    with pytest.raises(ValueError):
        contracts.api_modality("nope")


def test_ui_selection_matrix_and_legacy_normalization():
    assert contracts.validate_ui_selection("battle", "video") == ("battle", "video")
    assert contracts.validate_ui_selection("agent", "text") == ("direct-battle", "chat")
    for mode, modality in [("direct", "video"), ("side-by-side", "video"), ("agent", "image")]:
        with pytest.raises(ValueError):
            contracts.validate_ui_selection(mode, modality)
    assert contracts.normalize_ui_selection("direct", "video") == ("battle", "video")
    assert contracts.normalize_ui_selection("agent", "code") == ("agent", "text")


def test_auto_is_battle_only_and_picker_matches_arena_reference():
    assert contracts.validate_ui_selection("battle", "auto") == ("battle", "auto")
    for mode in ("direct", "side-by-side", "agent"):
        with pytest.raises(ValueError, match="Auto is available only in Battle"):
            contracts.validate_ui_selection(mode, "auto")

    # Agent wins over every stale work type; no Text-first ordering is needed.
    for modality in ("auto", "video", "image", "code"):
        assert contracts.normalize_ui_selection("agent", modality) == ("agent", "text")
    assert contracts.normalize_ui_selection("direct", "auto") == ("direct", "text")

    pick = contracts.pick_auto_modality
    assert pick(None) == "chat"
    assert pick({"text": 0.7, "image": 0.2}) == "chat"
    assert pick({"text": 0.2, "code": 0.2, "image": 0.1}) == "chat"  # Text wins ties.
    assert pick({"text": 0.1, "code": 0.25, "image": 0.65}) == "webdev"
    assert pick({"text": 0.1, "search": 0.7, "image": 0.2}) == "search"
    # With an image, Arena disables Search and renormalizes before the Code
    # threshold: 0.20 / (0.10 + 0.20) crosses the 0.25 Code threshold.
    assert pick({"text": 0.10, "code": 0.20, "search": 0.70}, has_image=True) == "webdev"
    assert pick({"text": 0.30, "search": 0.90, "image": 0.50}, has_image=True) == "image"
    assert pick({"text": "bad", "video": "0.9"}) == "video"


def test_build_chat_rejects_server_selected_or_duplicate_models():
    with pytest.raises(ValueError):
        contracts.build_chat(eval_id="E", new=True, mode="battle", modality="chat", content="x", ids=counter(), model_a="A")
    with pytest.raises(ValueError):
        contracts.build_chat(eval_id="E", new=True, mode="side-by-side", modality="chat", content="x", ids=counter(),
                             model_a="A", model_b="A")
    with pytest.raises(ValueError):
        contracts.build_chat(eval_id="E", new=True, mode="direct-battle", modality="chat", content="x", ids=counter(),
                             model_a="A", model_b="B")


# ---------- stream parsing and errors ----------

def test_parse_line_lanes_and_fallbacks():
    assert contracts.parse_line('a0:"hi"') == ("a", "text", "hi")
    assert contracts.parse_line('b0:"yo"') == ("b", "text", "yo")
    assert contracts.parse_line('0:"x"') == ("a", "text", "x")
    lane, kind, val = contracts.parse_line('b2:[{"type":"webdev"}]')
    assert (lane, kind) == ("b", "data") and val[0]["type"] == "webdev"
    assert contracts.parse_line("ag:not json") == ("a", "reasoning", "not json")
    for junk in ("", "garbage", "zz:1", "a"):
        assert contracts.parse_line(junk) is None


def test_line_splitter_handles_split_chunks():
    s = contracts.LineSplitter()
    assert s.feed('a0:"h') == []
    assert s.feed('i"\nb0') == ['a0:"hi"']
    assert s.flush() == ["b0"]
    assert s.flush() == []


@pytest.mark.parametrize("status,text,code", [
    (0, "boom", "network"),
    (403, '{"error":"recaptcha validation failed"}', "challenge"),
    (403, "<title>Just a moment...</title>", "cloudflare"),
    (401, "", "auth"),
    (429, "", "rate_limit"),
    (400, '{"error":"Cannot pass model for battle mode"}', "bad_request"),
    (404, "", "eval_gone"),
    (500, "", "server"),
    (403, "nope", "forbidden"),
])
def test_classify_error(status, text, code):
    err = contracts.classify_error(status, text)
    assert err["code"] == code and err["message"]


def test_rate_limit_suggests_wait():
    assert contracts.classify_error(429, "")["wait"] >= 30


def test_rate_limit_kinds_from_arena_body_and_headers():
    import time as _time

    daily = contracts.classify_error(
        429, json.dumps({"error": "daily spend limit reached"}),
        {"retry-after": "7200"})
    assert daily["code"] == "rate_limit" and "daily usage limit" in daily["message"]
    assert 7000 < daily["wait"] <= 7200

    video = contracts.classify_error(
        429, json.dumps({"error": "rate limit reached"}),
        {"ratelimit-modality": "video",
         "ratelimit-reset": str(int(_time.time()) + 3600)})
    assert "Video rate limit" in video["message"] and 3500 < video["wait"] <= 3600

    model = contracts.classify_error(
        429, json.dumps({"error": "rate limit reached", "modelId": "m-1"}), {})
    assert "model is rate-limited" in model["message"]


def test_account_too_new_for_video():
    err = contracts.classify_error(403, json.dumps({
        "error": "account_too_new_for_video",
        "minAccountAgeHours": 24, "accountAgeHours": 2}))
    assert err["code"] == "forbidden" and err["retry"] is False
    assert "24 hours" in err["message"] and "2 hour" in err["message"]


def test_build_chat_attachments_passthrough():
    atts = [{"name": "a.png", "contentType": "image/png",
             "url": "https://storage.example/a.png"}]
    _, body = contracts.build_chat(
        eval_id="eval-1", new=True, mode="battle", modality="chat",
        content="hi", ids=lambda: "id-x", attachments=atts)
    assert body["userMessage"]["experimental_attachments"] == atts
    _, clean = contracts.build_chat(
        eval_id="eval-1", new=True, mode="battle", modality="chat",
        content="hi", ids=lambda: "id-x")
    assert clean["userMessage"]["experimental_attachments"] == []


def test_discover_site_keys():
    html = f'<script src="https://www.google.com/recaptcha/enterprise.js?render={KEY}"></script>'
    assert contracts.discover_site_keys(html) == {"v3": KEY}
    assert contracts.discover_site_keys("<html></html>") == {}
    assert contracts.discover_site_keys(None) == {}


def test_load_overrides_validates(tmp_path, monkeypatch):
    monkeypatch.setattr(contracts, "PATHS", dict(contracts.PATHS))
    monkeypatch.setattr(contracts, "KEYS", dict(contracts.KEYS))
    f = tmp_path / "contracts.json"
    f.write_text(json.dumps({"paths": {"me": "/api/me2", "bad": "http://evil"}, "v3_key": "short", "v2_key": KEY}))
    changed = contracts.load_overrides(f)
    assert sorted(changed) == ["paths.me", "v2_key"]
    assert contracts.PATHS["me"] == "/api/me2" and "bad" not in contracts.PATHS
    assert contracts.load_overrides(tmp_path / "missing.json") == []
    (tmp_path / "list.json").write_text("[1,2]")
    assert contracts.load_overrides(tmp_path / "list.json") == []


def test_media_and_preview_discovery():
    media = contracts.find_media({"a": ["https://x.test/a.PNG?x=1", {"mimeType": "video/mp4", "url": "https://x.test/v"}]})
    assert {"url": "https://x.test/a.PNG?x=1", "kind": "image"} in media
    assert {"url": "https://x.test/v", "kind": "video"} in media
    assert contracts.find_media("https://x.test/song.mp3") == [{"url": "https://x.test/song.mp3", "kind": "audio"}]
    assert contracts.find_media({"url": "javascript:alert(1)"}) == []
    assert contracts.find_preview_url({"x": [{"previewUrl": "https://p.test"}]}) == "https://p.test"
    assert contracts.find_preview_url({"previewUrl": "ftp://no"}) is None
    assert contracts.webdev_items({"type": "webdev"}) == [{"type": "webdev"}]
    assert contracts.webdev_items([{"type": "x"}, 3, {"type": "webdev", "event": "init"}]) == [{"type": "webdev", "event": "init"}]


# ---------- permissions ----------

@pytest.mark.parametrize("mode,tool,inside,cmd,want", [
    ("default", "read_file", True, "", "allow"),
    ("default", "read_file", False, "", "ask"),
    ("bypassPermissions", "read_file", False, "", "allow"),
    ("plan", "read_file", True, "", "allow"),
    ("plan", "write_file", True, "", "deny"),
    ("plan", "run_cmd", True, "dir", "deny"),
    ("default", "write_file", True, "", "ask"),
    ("default", "delete", True, "", "ask"),
    ("acceptEdits", "write_file", True, "", "allow"),
    ("acceptEdits", "edit_file", True, "", "allow"),
    ("acceptEdits", "delete", True, "", "ask"),
    ("acceptEdits", "run_cmd", True, "dir", "ask"),
    ("auto", "delete", True, "", "allow"),
    ("auto", "write_file", False, "", "ask"),
    ("auto", "run_cmd", True, "git status", "allow"),
    ("auto", "run_cmd", True, "python -m pytest -q", "allow"),
    ("auto", "run_cmd", True, "git status && del x", "ask"),
    ("auto", "run_cmd", True, "pip install evil", "ask"),
    ("bypassPermissions", "delete", False, "", "allow"),
    ("bypassPermissions", "run_cmd", True, "rm -rf /", "deny"),
    ("bypassPermissions", "run_cmd", True, "format C:", "deny"),
    ("bypassPermissions", "run_cmd", True, "npm run build", "allow"),
    ("weird", "write_file", True, "", "ask"),
    ("auto", "made_up_tool", True, "", "ask"),
])
def test_decide_matrix(mode, tool, inside, cmd, want):
    assert permissions.decide(mode, tool, inside, cmd) == want


def test_broker_allow_deny_and_expiry():
    b = permissions.PermissionBroker()
    pid = b.ask({"tool": "write_file", "summary": "x"})
    assert [p["id"] for p in b.pending()] == [pid]
    assert b.wait(pid, 0) is None
    assert b.resolve(pid, "allow") is True
    assert b.resolve(pid, "deny") is False  # already answered
    assert b.wait(pid, 0) == "allow"
    assert b.wait(pid, 0) == "deny"  # gone
    assert b.resolve("nope", "allow") is False
    pid2 = b.ask({"tool": "delete"})
    assert b.resolve(pid2, "maybe") is False
    assert b.cancel_all() == 1 and b.wait(pid2, 0) == "deny"


def test_broker_always_is_per_kind_and_inside_only():
    b = permissions.PermissionBroker()
    pid = b.ask({"tool": "edit_file"})
    b.resolve(pid, "always")
    assert b.wait(pid, 0) == "allow"
    assert b.check("default", "write_file", True) == "allow"
    assert b.check("default", "write_file", False) == "ask"
    assert b.check("default", "delete", True) == "ask"
    assert b.check("plan", "write_file", True) == "deny"
    b.reset_always()
    assert b.check("default", "write_file", True) == "ask"


def test_broker_wait_unblocks_from_other_thread():
    b = permissions.PermissionBroker()
    pid = b.ask({"tool": "run_cmd"})
    threading.Timer(0.05, lambda: b.resolve(pid, "deny")).start()
    assert b.wait(pid, 2) == "deny"


# ---------- agent tools ----------

def test_parse_and_strip_tool_calls():
    text = ('Plan.\n<tool name="write_file"><path>a.txt</path><content>\nhello\n</content></tool>\n'
            "<TOOL name='run_cmd'><cmd>dir</cmd></TOOL> end")
    calls = agent.parse_tool_calls(text)
    assert [c["name"] for c in calls] == ["write_file", "run_cmd"]
    assert calls[0]["params"]["path"] == "a.txt" and calls[1]["params"]["cmd"] == "dir"
    assert "<tool" not in agent.strip_tool_calls(text).lower()
    assert agent.parse_tool_calls("") == [] and agent.parse_tool_calls(None) == []


def test_local_tools_file_lifecycle(tmp_path):
    t = agent.LocalTools(tmp_path)
    ok, out = t.run({"name": "write_file", "params": {"path": "src/app.py", "content": "\nprint('a')\nprint('b')\n"}})
    assert ok and (tmp_path / "src/app.py").read_text() == "print('a')\nprint('b')\n"
    assert t.run({"name": "read_file", "params": {"path": "src/app.py"}}) == (True, "print('a')\nprint('b')\n")
    ok, out = t.run({"name": "edit_file", "params": {"path": "src/app.py", "old_text": "print('b')", "new_text": "print('c')"}})
    assert ok and "print('c')" in (tmp_path / "src/app.py").read_text()
    ok, out = t.run({"name": "edit_file", "params": {"path": "src/app.py", "old_text": "print", "new_text": "x"}})
    assert not ok and "2 places" in out
    ok, out = t.run({"name": "edit_file", "params": {"path": "src/app.py", "old_text": "absent", "new_text": "x"}})
    assert not ok and "not found" in out
    assert t.run({"name": "ls", "params": {"path": "."}})[1].startswith("src/")
    assert "src/app.py:1:" in t.run({"name": "search", "params": {"pattern": "print\\('a", "path": "."}})[1]
    assert t.run({"name": "search", "params": {"pattern": "(", "path": "."}})[0]  # bad regex falls back to literal
    assert t.run({"name": "mkdir", "params": {"path": "a/b"}})[0] and (tmp_path / "a/b").is_dir()
    assert t.run({"name": "delete", "params": {"path": "src"}})[0] and not (tmp_path / "src").exists()
    ok, out = t.run({"name": "delete", "params": {"path": "."}})
    assert not ok and "refusing" in out
    assert not t.run({"name": "delete", "params": {"path": "missing.txt"}})[0]
    assert not t.run({"name": "teleport", "params": {}})[0]


def test_edit_file_keeps_crlf(tmp_path):
    f = tmp_path / "w.txt"
    f.write_bytes(b"one\r\ntwo\r\nthree\r\n")
    ok, _ = agent.LocalTools(tmp_path).run({"name": "edit_file", "params": {"path": "w.txt", "old_text": "one\ntwo", "new_text": "1\n2"}})
    assert ok and f.read_bytes() == b"1\r\n2\r\nthree\r\n"


def test_resolve_flags_paths_outside(tmp_path):
    t = agent.LocalTools(tmp_path / "proj")
    assert t.resolve("../x")[1] is False
    assert t.resolve(str(tmp_path / "elsewhere"))[1] is False
    assert t.resolve("ok/../fine.txt")[1] is True
    assert t.describe({"name": "write_file", "params": {"path": "../x", "content": "a"}})["inside"] is False


def test_describe_shows_diff_and_command(tmp_path):
    t = agent.LocalTools(tmp_path)
    (tmp_path / "a.txt").write_text("old\n")
    d = t.describe({"name": "write_file", "params": {"path": "a.txt", "content": "new\n"}})
    assert d["summary"].startswith("Overwrite") and "-old" in d["diff"] and "+new" in d["diff"]
    assert t.describe({"name": "write_file", "params": {"path": "b.txt", "content": "x"}})["summary"].startswith("Create")
    assert t.describe({"name": "run_cmd", "params": {"cmd": "echo hi"}})["command"] == "echo hi"


def test_run_cmd_and_format_results(tmp_path):
    ok, out = agent.LocalTools(tmp_path).run({"name": "run_cmd", "params": {"cmd": "echo hello"}})
    assert ok and out.startswith("exit code 0") and "hello" in out
    text = agent.format_results([({"name": "ls", "params": {"path": "."}}, "ok", "a/"),
                                 ({"name": "run_cmd", "params": {"cmd": "x"}}, "denied by the user", "")])
    assert "[1] ls .: ok" in text and "[2] run_cmd x: denied by the user" in text


# ---------- workspace mirroring ----------

def test_plan_apply_mirror_and_manifest(tmp_path):
    root = tmp_path / "proj"
    files = [{"path": "index.html", "content": "<h1>a</h1>"}, {"path": "src/app.js", "content": "x"},
             {"path": "../evil.txt", "content": "no"}, {"path": "/abs.txt", "content": "no"}, {"path": "bin.png", "content": None}]
    plan = workspace.plan_project(root, files)
    assert sorted(plan["writes"]) == ["abs.txt", "index.html", "src/app.js"] and plan["skipped"] == 2
    assert workspace.apply_project(plan) == (3, 0)
    assert not (tmp_path / "evil.txt").exists()
    (root / "mine.txt").write_text("user file")
    plan2 = workspace.plan_project(root, [{"path": "index.html", "content": "<h1>a</h1>"}])
    assert plan2["unchanged"] == 1 and not plan2["writes"]
    assert plan2["deletes"] == ["abs.txt", "src/app.js"]
    assert workspace.apply_project(plan2, write=True, delete=False) == (0, 0)
    assert (root / "src/app.js").exists()
    plan3 = workspace.plan_project(root, [{"path": "index.html", "content": "<h1>a</h1>"}])
    assert plan3["deletes"] == ["abs.txt", "src/app.js"]  # still tracked after a declined delete
    workspace.apply_project(plan3)
    assert not (root / "src/app.js").exists() and (root / "mine.txt").exists()


def test_zip_and_listing(tmp_path, monkeypatch):
    root = workspace.project_dir("0123456789abcdef", "My App!", "a", base=tmp_path)
    assert root == (tmp_path / "my-app-01234567" / "model-a").resolve()
    workspace.apply_project(workspace.plan_project(root, [{"path": "index.html", "content": "hi"}]))
    import io
    import zipfile
    names = zipfile.ZipFile(io.BytesIO(workspace.zip_dir(root))).namelist()
    assert names == ["index.html"]
    listed = workspace.list_projects(tmp_path)
    assert listed[0]["name"] == "my-app-01234567" and listed[0]["models"] == ["model-a"]
    assert workspace.slug("***") == "project" and workspace.webdev_files({"data": {"files": [{"path": "a"}, 3]}}) == [{"path": "a"}]


# ---------- engine ----------

def test_engine_reorders_out_of_order_pushes():
    eng = BrowserEngine()
    q = queue.Queue()
    eng._streams["r"] = {"q": q, "next": 0, "held": {}}
    eng._deliver("r", 2, "end", None)
    eng._deliver("r", 1, "chunk", "b")
    assert q.empty()
    eng._deliver("r", 0, "status", 200)
    assert [q.get_nowait() for _ in range(3)] == [("status", 200), ("chunk", "b"), ("end", None)]
    eng._deliver("unknown", 0, "status", 200)  # ignored


def test_engine_response_reads_stream():
    eng = BrowserEngine()
    q = queue.Queue()
    eng._streams["r"] = {"q": q, "next": 0, "held": {}}
    for i, item in enumerate([("status", 200), ("chunk", "ab"), ("chunk", "c"), ("end", None)]):
        eng._deliver("r", i, *item)
    r = EngineResponse(eng, "r", q, 5)
    assert r.status_code == 200 and r.ok and r.text == "abc" and "r" not in eng._streams


def test_engine_response_error_before_status():
    eng = BrowserEngine()
    q = queue.Queue()
    eng._streams["r"] = {"q": q, "next": 0, "held": {}}
    eng._deliver("r", 0, "error", "TypeError: Failed to fetch")
    r = EngineResponse(eng, "r", q, 5)
    assert r.status_code == 0 and "Failed to fetch" in r.error and r.text == ""


class _Fake:
    def __init__(self, status, text):
        self.status_code, self.text, self.error = status, text, "boom"


@pytest.mark.parametrize("status,text,user,err", [
    (200, '{"user": {"email": "a@b.c", "id": "1"}}', {"email": "a@b.c", "id": "1"}, None),
    (200, '{"user": null}', None, "Not signed in"),
    (401, "", None, "Not signed in"),
    (0, "", None, "Network error: boom"),
    (502, "", None, "HTTP 502"),
    (200, "<html>", None, "arena.ai sent an unexpected /api/me reply"),
])
def test_engine_get_me_parsing(status, text, user, err, monkeypatch):
    eng = BrowserEngine()
    eng.window, eng.loaded = object(), True
    monkeypatch.setattr(eng, "request", lambda *a, **k: _Fake(status, text))
    assert eng.get_me(timeout=1) == (user, err)


def test_engine_get_me_waits_for_challenge():
    eng = BrowserEngine()
    eng.window, eng.challenge = object(), "cloudflare"
    assert eng.get_me(timeout=0.3) == (None, "arena.ai is waiting for a cloudflare check")


# ---------- Flask API ----------

class FakeClient:
    def __init__(self):
        self.cookie_str = "arena-auth-prod-v1.0=base64-x"
        self.eval_id = None
        self.sources = []
        self.active_mode = "battle"
        self.active_modality = "chat"

    def get_me(self):
        return {"email": "t@e.st"}, None

    def sync_cookies(self):
        pass


class FakeResp:
    def __init__(self, lines=(), status=200, text=""):
        self.status_code, self._lines, self._text, self.error = status, list(lines), text, None

    def iter_text(self):
        for line in self._lines:
            yield line + "\n"

    @property
    def text(self):
        return self._text


@pytest.fixture
def web(tmp_path, monkeypatch):
    from arena.web import app as appmod
    # pacing off by default in tests (it sleeps real seconds); pacing
    # tests opt in with tiny intervals.
    cfg = {"pacing": False}
    monkeypatch.setattr(appmod, "load_config", lambda: dict(cfg))
    monkeypatch.setattr(appmod, "save_config", lambda c: cfg.update(c))
    catalog = [
        {"id": "max-router", "name": "Arena Max", "arena": "text", "org": "boss-bandit",
         "provider": "boss-bandit", "is_router": True, "user_selectable": True,
         "capabilities": {"inputCapabilities": {"text": True}, "outputCapabilities": {"text": True}}},
        {"id": "m1", "name": "Model One", "arena": "text", "org": "test", "user_selectable": True,
         "capabilities": {"inputCapabilities": {"text": True},
                          "outputCapabilities": {"text": True, "web": True, "search": True, "image": True}}},
        {"id": "m2", "name": "Model Two", "arena": "text", "org": "test", "user_selectable": True,
         "capabilities": {"inputCapabilities": {"text": True},
                          "outputCapabilities": {"text": True, "web": True, "search": True, "image": True}}},
    ]
    monkeypatch.setattr(appmod, "sync_models", lambda force=False: [dict(m) for m in catalog])
    monkeypatch.setattr(workspace, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(appmod, "COOKIE_FILE", tmp_path / "cookies.txt")
    monkeypatch.setattr(appmod, "CHATS_DIR", tmp_path / "chats")
    monkeypatch.setattr(appmod, "USAGE_FILE", tmp_path / "usage.json")
    monkeypatch.setattr(appmod, "_USAGE", None)
    monkeypatch.setattr(appmod.ENGINE, "window", None)
    monkeypatch.setattr(appmod, "_client", FakeClient())
    monkeypatch.setattr(appmod, "_ui_mode", "battle")
    monkeypatch.setattr(appmod, "_ui_modality", "auto")
    monkeypatch.setattr(appmod, "_current_chat_id", None)
    monkeypatch.setattr(appmod, "BROKER", permissions.PermissionBroker())
    monkeypatch.setattr(
        appmod,
        "CONNECTORS",
        appmod.connectors.ConnectorManager(
            lambda: tmp_path / "projects", config_path=tmp_path / "mcp.json"
        ),
    )
    monkeypatch.setattr(appmod, "_active_generations", 0)
    appmod._me_cache.update(t=0.0, user=None, err=None)
    sent = []

    def use(*responses):
        it = iter(responses)

        def fake_send(client, path, body):
            sent.append((path, body))
            return next(it)
        monkeypatch.setattr(appmod, "_send", fake_send)
    appmod.app.config["TESTING"] = True
    return appmod, appmod.app.test_client(), cfg, use, sent


def events(resp):
    return [json.loads(chunk[6:]) for chunk in resp.get_data(as_text=True).split("\n\n") if chunk.startswith("data: ")]


def test_login_rejects_garbage_and_empty_clipboard(web, monkeypatch):
    appmod, c, *_ = web
    r = c.post("/api/login", json={"method": "manual", "cookie": "hello=world"})
    assert r.status_code == 400 and "arena-auth-prod-v1" in r.get_json()["error"]
    assert c.post("/api/login", json={"method": "manual"}).status_code == 400
    monkeypatch.setattr(appmod, "get_clipboard_text", lambda: "")
    r = c.post("/api/login", json={"method": "clipboard"})
    assert r.status_code == 400 and "clipboard is empty" in r.get_json()["error"]
    r = c.post("/api/login", json={"method": "window"})
    assert r.status_code == 400 and "Arena Desktop" in r.get_json()["error"]
    assert c.get("/api/login/poll").get_json()["done"] is True


def test_guard_blocks_cross_origin_bad_host_and_non_json(web):
    _, c, *_ = web
    assert c.post("/api/new", headers={"Origin": "http://evil.test"}).status_code == 403
    assert c.post("/api/new", headers={"Origin": "http://localhost"}).status_code == 200
    assert c.get("/api/engine", headers={"Host": "evil.test"}).status_code == 403
    assert c.post("/api/settings", data="a=b", content_type="text/plain").status_code == 415


def test_status_without_engine(web):
    _, c, *_ = web
    s = c.get("/api/status").get_json()
    assert s["authenticated"] is True and s["email"] == "t@e.st" and s["desktop"] is False
    assert s["permission_mode"] == "default" and s["workspace"].endswith("workspace")


def test_permission_mode_and_answers(web):
    _, c, cfg, *_ = web
    assert c.post("/api/permission-mode", json={"mode": "bogus"}).status_code == 400
    r = c.post("/api/permission-mode", json={"mode": "auto"}).get_json()
    assert r["mode"] == "auto" and cfg["permission_mode"] == "auto"
    assert c.get("/api/permission-mode").get_json()["mode"] == "auto"
    assert c.post("/api/permissions/nope", json={"decision": "allow"}).status_code == 404
    assert c.post("/api/permissions/nope", json={"decision": "sure"}).status_code == 400


def test_chat_validation(web):
    appmod, c, *_ = web
    assert c.post("/api/chat", json={"message": "  "}).status_code == 400
    appmod._ui_mode = "direct"
    r = c.post("/api/chat", json={"message": "hi"})
    assert r.status_code == 400 and "Pick a model" in r.get_json()["error"]
    appmod._client.cookie_str = None
    assert c.post("/api/chat", json={"message": "hi", "model_id": "m"}).status_code == 401


def test_selection_endpoints_reject_unsupported_arena_pairs(web):
    appmod, c, *_ = web
    assert c.get("/api/models?mode=battle&modality=video").get_json() == []
    assert c.get("/api/models?mode=direct&modality=video").status_code == 400
    assert c.get("/api/models?mode=battle&modality=auto").get_json() == []
    assert c.get("/api/models?mode=direct&modality=auto").status_code == 400
    assert c.get("/api/models?mode=agent&modality=auto").status_code == 400
    assert c.get("/api/models?mode=agent&modality=text").get_json() == []
    assert [m["id"] for m in c.get("/api/models?mode=direct&modality=text").get_json()] == ["max-router", "m1", "m2"]
    assert [m["id"] for m in c.get("/api/models?mode=side-by-side&modality=text").get_json()] == ["m1", "m2"]

    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    assert c.post("/api/modality", json={"modality": "video"}).status_code == 400
    assert appmod._ui_modality == "text"
    assert c.post("/api/modality", json={"modality": "code"}).status_code == 200
    r = c.post("/api/mode", json={"mode": "agent"})
    assert r.status_code == 200 and r.get_json()["modality"] == "text"
    assert appmod._ui_mode == "agent" and appmod._ui_modality == "text"
    assert c.post("/api/modality", json={"modality": "text"}).status_code == 200


def test_chat_rejects_manual_models_where_arena_disables_them(web):
    appmod, c, *_ = web
    appmod._ui_mode, appmod._ui_modality = "battle", "video"
    assert c.post("/api/chat", json={"message": "hi", "model_id": "m1"}).status_code == 400
    appmod._ui_mode, appmod._ui_modality = "agent", "text"
    assert c.post("/api/chat", json={"message": "hi", "model_id": "m1"}).status_code == 400
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    assert c.post("/api/chat", json={"message": "hi", "model_id": "not-in-catalog"}).status_code == 400


def test_battle_chat_streams_both_lanes_and_saves(web):
    appmod, c, _, use, sent = web
    use(FakeResp(['a0:"Hello "', 'b0:"Hi"', 'a0:"there"', 'ad:{"finishReason":"stop"}']))
    ev = events(c.post("/api/chat", json={"message": "yo"}))
    assert ev[0]["type"] == "meta" and ev[0]["dual"] is True
    done = ev[-1]
    assert done["type"] == "done" and done["text_a"] == "Hello there" and done["text_b"] == "Hi"
    path, body = sent[0]
    assert path == contracts.PATHS["create"] and body["mode"] == "battle" and "modelAId" not in body
    # The Arena session id now lives on the chat itself (parallel chats),
    # not on the shared client.
    saved = appmod._load_chat(ev[0]["chat_id"])
    assert saved and saved["eval_id"] == body["id"]
    use(FakeResp(['a0:"again"']))
    events(c.post("/api/chat", json={"message": "more", "chat_id": ev[0]["chat_id"]}))
    assert sent[1][0] == contracts.PATHS["post"].format(eval_id=body["id"]) and "mode" not in sent[1][1]


def test_battle_lane_error_does_not_stop_or_pollute_other_lane(web):
    appmod, c, _, use, _sent = web
    appmod._ui_mode, appmod._ui_modality = "battle", "text"
    use(FakeResp([
        'a3:"account rate limit"',
        'b0:"Surviving answer"',
        'bd:{"finishReason":"stop"}',
    ]))
    ev = events(c.post("/api/chat", json={"message": "compare"}))
    errors = [e for e in ev if e["type"] == "error"]
    assert len(errors) == 1 and errors[0]["model"] == "a"
    assert ev[-1]["type"] == "done" and ev[-1]["text_a"] == "" and ev[-1]["text_b"] == "Surviving answer"

    saved = appmod._load_chat(ev[0]["chat_id"])["messages"][-1]
    assert saved["text"] == "" and saved["text_b"] == "Surviving answer"
    assert saved["lane_errors"] == {"a": ["Model A stopped with an error: account rate limit"]}
    assert "error" not in saved  # not a whole-turn/global error


def test_challenge_without_engine_explains(web):
    _, c, _, use, _ = web
    use(FakeResp(status=403, text='{"error":"recaptcha validation failed"}'))
    ev = events(c.post("/api/chat", json={"message": "hi"}))
    err = [e for e in ev if e["type"] == "error"][0]
    assert err["code"] == "challenge" and "Arena-Desktop.exe" in err["message"]
    assert ev[-1]["type"] == "done"


def test_expired_eval_starts_new_conversation(web):
    appmod, c, _, use, sent = web
    import uuid
    cid = str(uuid.uuid4())
    appmod._save_chat(cid, title="old", messages=[], mode=appmod._ui_mode, eval_id="old-eval")
    use(FakeResp(status=404, text="not found"), FakeResp(['a0:"fresh"']))
    ev = events(c.post("/api/chat", json={"message": "hi", "chat_id": cid}))
    assert any(e["type"] == "notice" for e in ev) and ev[-1]["text_a"] == "fresh"
    assert "mode" not in sent[0][1] and sent[1][1]["mode"] == "battle"


def _tool_line(text):
    return "a0:" + json.dumps(text)


def test_agent_writes_file_in_accept_edits(web):
    appmod, c, cfg, use, sent = web
    cfg["permission_mode"] = "acceptEdits"
    appmod._ui_mode = "agent"
    use(FakeResp([_tool_line('Writing.<tool name="write_file"><path>hello.txt</path><content>\nhi\n</content></tool>')]),
        FakeResp(['a0:"Done."']))
    ev = events(c.post("/api/chat", json={"message": "make hello"}))
    root = workspace.PROJECTS_DIR / "workspace"
    assert (root / "hello.txt").read_text() == "hi\n"
    result = [e for e in ev if e["type"] == "tool_result"][0]
    assert result["ok"] and result["status"] == "ok"
    assert "User message:\nmake hello" in sent[0][1]["userMessage"]["content"] and sent[0][1]["modelAId"] == "m1"
    assert sent[1][1]["userMessage"]["content"].startswith("Tool results:") and "mode" not in sent[1][1]


def test_agent_loop_shows_its_request_budget_and_reports_what_it_spent(web):
    """One reply with two calls must cost ONE request - and both sides must see it."""
    appmod, c, cfg, use, sent = web
    cfg["permission_mode"] = "acceptEdits"
    appmod._ui_mode = "agent"
    use(FakeResp([_tool_line('Reading both.<tool name="read_file"><path>a.txt</path></tool>'
                             '<tool name="read_file"><path>b.txt</path></tool>')]),
        FakeResp(['a0:"Both read."']))
    ev = events(c.post("/api/chat", json={"message": "read a and b"}))

    # The guide the model got at the start carries the economy rules.
    first = _sent_content(sent, 0)
    assert "Script instead of stepping" in first and "8 tool rounds" in first

    # The results message carries the budget line the model can act on.
    back = _sent_content(sent, 1)
    assert back.startswith("Tool results:")
    assert "Budget: 1 of 8 tool rounds used, 7 left" in back
    assert "2 tool calls so far, 1 of them riding along in batches" in back
    assert "ONE reply" in back and "run_cmd script" in back

    # And the user sees what the turn cost: 2 calls, 1 request, 1 batched.
    eco = [e for e in ev if e.get("type") == "agent"
           and str(e.get("stage", "")).startswith("Requests spent")][0]
    assert eco["stage"] == f"Requests spent: 1 of {agent.MAX_ROUNDS}"
    assert (eco["requests"], eco["calls"], eco["batched"], eco["biggest_batch"]) == (1, 2, 1, 2)
    assert "2 tool calls in 1 request" in eco["message"]


def test_own_dry_run_buttons_try_the_form_and_store_nothing(web, monkeypatch):
    """Test connection / Load model list must try what is IN the panel, and install nothing."""
    from arena import own_api as own
    appmod, c, *_ = web
    store = {"own_api": {}}
    monkeypatch.setattr(own, "load_config", lambda: json.loads(json.dumps(store)))
    monkeypatch.setattr(own, "save_config", lambda payload: store.update(payload))
    seen = {}

    class FakeClient:
        def __init__(self, cfg=None, session=None):
            self.cfg = seen.setdefault("cfg", own.effective(cfg))

        def test_connection(self):
            # the real signature, not a convenient one: a fake that accepts
            # arguments the real client dropped is how a 500 hides behind green tests
            return {"ok": True, "model": self.cfg["model"], "ms": 3, "reply": "ok",
                    "base_url": self.cfg["base_url"], "at": 0}

        def list_models(self):
            # through the real normaliser, so free-first ordering is exercised too
            return own.normalize_models({"data": [
                {"id": "paid/m1", "name": "m1"}, {"id": "free/m0:free", "name": "m0"}]})

    monkeypatch.setattr(own, "OwnAPIClient", FakeClient)

    form = {"provider": "custom", "base_url": "http://127.0.0.1:9/v1",
            "api_key": "k-123456", "model": "free/m0:free"}
    import inspect
    assert list(inspect.signature(own.OwnAPIClient.test_connection).parameters) == ["self"]
    result = c.post("/api/own/test", json=form).get_json()
    assert result["ok"] is True and result["dry"] is True
    assert seen["cfg"]["api_key"] == "k-123456"
    assert seen["cfg"]["base_url"] == "http://127.0.0.1:9/v1"
    assert own.public()["key_set"] is False, "testing a key must not install it"
    assert store["own_api"].get("last_test") is None

    listed = c.post("/api/own/models", json=form).get_json()
    assert [m["id"] for m in listed["models"]][0] == "free/m0:free"
    assert own.public()["models"] == [], "a dry run must not cache the model list"

    # A wrong key in the form is reported and still leaves the store untouched.
    class Refusing(FakeClient):
        def test_connection(self, record=True):
            raise own.OwnAPIError("auth", "provider rejected the key (401).", status=401)
    monkeypatch.setattr(own, "OwnAPIClient", Refusing)
    r = c.post("/api/own/test", json=form)
    assert r.status_code == 400 and r.get_json()["code"] == "auth"
    assert own.public()["key_set"] is False


def test_own_test_without_a_body_uses_the_stored_config_and_records_it(web, monkeypatch):
    from arena import own_api as own
    appmod, c, *_ = web
    store = {"own_api": {}}
    monkeypatch.setattr(own, "load_config", lambda: json.loads(json.dumps(store)))
    monkeypatch.setattr(own, "save_config", lambda payload: store.update(payload))

    class FakeClient:
        def __init__(self, cfg=None, session=None):
            self.cfg = own.effective(cfg)

        def test_connection(self, record=True):
            assert record is True
            return {"ok": True, "model": self.cfg["model"], "ms": 5, "reply": "ok",
                    "base_url": self.cfg["base_url"], "at": 0}

        def list_models(self):
            return [{"id": "m1", "name": "m1", "free": False}]

    monkeypatch.setattr(own, "OwnAPIClient", FakeClient)
    saved = c.post("/api/own/config", json={
        "provider": "custom", "base_url": "http://127.0.0.1:9/v1",
        "api_key": "k-123456", "model": "m1"}).get_json()
    assert saved["key_set"] is True and saved["key_tail"] == "3456"

    result = c.post("/api/own/test", json={}).get_json()
    assert result["ok"] is True and "dry" not in result
    assert store["own_api"]["last_test"]["model"] == "m1"

    listed = c.get("/api/own/models").get_json()
    assert [m["id"] for m in listed["models"]] == ["m1"]
    assert own.public()["models"] == ["m1"], "a stored-config refresh feeds the offline picker"

    # Saving with the key field absent keeps the stored key; empty removes it.
    assert c.post("/api/own/config", json={"model": "m2"}).get_json()["key_set"] is True
    assert c.post("/api/own/config", json={"api_key": ""}).get_json()["key_set"] is False


def test_agent_budget_note_turns_into_a_wrap_up_before_the_limit(web):
    """The model learns the budget is running out while it can still finish."""
    appmod, c, cfg, use, sent = web
    cfg["permission_mode"] = "acceptEdits"
    appmod._ui_mode = "agent"
    rounds = agent.MAX_ROUNDS - 1
    use(*[FakeResp([_tool_line(f'<tool name="ls"><path>dir{index}</path></tool>')])
          for index in range(rounds)],
        FakeResp(['a0:"Finished."']))
    ev = events(c.post("/api/chat", json={"message": "walk the tree"}))

    early = _sent_content(sent, 1)
    assert "7 left" in early and "Finish the step you are on" not in early
    late = _sent_content(sent, agent.MAX_ROUNDS - 2)
    assert "2 left" in late and "Finish the step you are on" in late
    assert "do not start new tool work" in late

    eco = [e for e in ev if e.get("type") == "agent"
           and str(e.get("stage", "")).startswith("Requests spent")][0]
    assert eco["requests"] == rounds and eco["left"] == 1


def test_agent_plan_mode_blocks_writes(web):
    appmod, c, cfg, use, _ = web
    cfg["permission_mode"] = "plan"
    appmod._ui_mode = "agent"
    use(FakeResp([_tool_line('<tool name="write_file"><path>x.txt</path><content>a</content></tool>')]), FakeResp(['a0:"Plan: 1. write x"']))
    ev = events(c.post("/api/chat", json={"message": "plan"}))
    assert not (workspace.PROJECTS_DIR / "workspace" / "x.txt").exists()
    assert [e for e in ev if e["type"] == "tool_result"][0]["status"].startswith("blocked: plan mode")


def test_agent_asks_and_user_denies(web):
    appmod, c, cfg, use, _ = web
    appmod._ui_mode = "agent"
    use(FakeResp([_tool_line('<tool name="delete"><path>keep.txt</path></tool>')]), FakeResp(['a0:"ok"']))
    root = workspace.PROJECTS_DIR / "workspace"
    root.mkdir(parents=True)
    (root / "keep.txt").write_text("x")

    def answer():
        for _ in range(100):
            pending = appmod.BROKER.pending()
            if pending:
                appmod.BROKER.resolve(pending[0]["id"], "deny")
                return
            time.sleep(0.05)
    threading.Thread(target=answer, daemon=True).start()
    ev = events(c.post("/api/chat", json={"message": "clean"}))
    assert (root / "keep.txt").exists()
    assert any(e["type"] == "permission" for e in ev)
    assert [e for e in ev if e["type"] == "tool_result"][0]["status"] == "denied by the user"


def _webdev_line(lane, content):
    item = {"type": "webdev", "event": "init", "templateKind": "vanilla",
            "files": [{"path": "index.html", "content": content}]}
    return f"{lane}2:" + json.dumps([item])


def test_code_mode_saves_files_locally(web):
    appmod, c, cfg, use, _ = web
    cfg["permission_mode"] = "acceptEdits"
    appmod._ui_modality = "code"
    use(FakeResp([_webdev_line("a", "<h1>A</h1>"), _webdev_line("b", "<h1>B</h1>")]))
    ev = events(c.post("/api/chat", json={"message": "landing page"}))
    written = {e["model"]: e for e in ev if e["type"] == "files_written"}
    assert written["a"]["saved"] and written["a"]["written"] == 1
    assert Path(written["b"]["root"], "index.html").read_text() == "<h1>B</h1>"
    assert written["a"]["preview"].startswith("http://127.0.0.1:")
    assert c.post("/api/workspace/open", json={"path": "C:/Windows"}).status_code == 403
    assert c.get("/api/workspace/zip?path=" + written["a"]["root"]).status_code == 200


def test_plan_mode_defers_code_save_until_user_clicks(web):
    appmod, c, cfg, use, _ = web
    cfg["permission_mode"] = "plan"
    appmod._ui_modality = "code"
    use(FakeResp([_webdev_line("a", "<p>x</p>")]))
    ev = events(c.post("/api/chat", json={"message": "page"}))
    fw = [e for e in ev if e["type"] == "files_written"][0]
    assert fw["saved"] is False and not Path(fw["root"], "index.html").exists()
    r = c.post("/api/workspace/save", json={"chat_id": ev[0]["chat_id"], "lane": "a"}).get_json()
    assert r["ok"] and r["written"] == 1 and Path(fw["root"], "index.html").exists()
    assert c.post("/api/workspace/save", json={"chat_id": "nope", "lane": "a"}).status_code == 404


def test_workspace_set_rules(web, tmp_path):
    _, c, cfg, *_ = web
    assert c.post("/api/workspace/set", json={"path": "relative/dir"}).status_code == 400
    assert c.post("/api/workspace/set", json={"path": str(Path.home())}).status_code == 400
    r = c.post("/api/workspace/set", json={"path": str(tmp_path / "proj")}).get_json()
    assert r["ok"] and cfg["workspace_dir"] == str((tmp_path / "proj").resolve())


def test_media_save_rules(web):
    _, c, *_ = web
    assert c.post("/api/media/save", json={"url": "http://x.test/a.png"}).status_code == 400
    assert c.post("/api/media/save", json={"url": "https://127.0.0.1/a.png"}).status_code == 400
    r = c.post("/api/media/save", json={"url": "data:image/png;base64,iVBORw0KGgo="}).get_json()
    assert r["ok"] and Path(r["path"]).read_bytes().startswith(b"\x89PNG")


def test_safe_resolve_blocks_outside_home(web):
    appmod, *_ = web
    assert appmod._safe_resolve(".") == Path.home().resolve()
    with pytest.raises(PermissionError):
        appmod._safe_resolve(str(Path.home().parent))
    with pytest.raises(PermissionError):
        appmod._safe_resolve("../")


def test_check_panel_stays_below_recaptcha_popup():
    import re
    from arena import engine
    z = int(re.search(r"z-index:(\d+)", engine._CHECK_JS).group(1))
    assert z < 2000000000  # Google's picture popup must render above the panel
    assert "arena-desktop-hide" not in engine._CHECK_JS  # nothing may delete the checkbox mid-check


def test_engine_shows_and_hides_through_dock():
    from arena.engine import BrowserEngine

    class FakeDock:
        visible = False

        def __init__(self):
            self.calls = []

        def show(self):
            self.calls.append("show")
            self.visible = True
            return True

        def hide(self):
            self.calls.append("hide")
            self.visible = False

    class NoWindow:
        def show(self):
            raise AssertionError("a docked engine must not open a second window")

        hide = show

    e = BrowserEngine()
    e.window, e.dock = NoWindow(), FakeDock()
    e._present()
    e.hide()
    assert e.dock.calls == ["show", "hide"]
    e.challenge, e.login_open, e.dock.visible = "recaptcha", True, True
    e.close_pane()
    assert e.challenge is None and e.login_open is False


def test_chats_keep_their_own_history(web):
    appmod, c, _, use, sent = web
    use(FakeResp(['a0:"one"']))
    a = events(c.post("/api/chat", json={"message": "first"}))[0]["chat_id"]
    b = c.post("/api/new").get_json()["chat_id"]
    use(FakeResp(['a0:"two"']))
    events(c.post("/api/chat", json={"message": "second", "chat_id": b}))
    assert [m["text"] for m in appmod._load_chat(b)["messages"]] == ["second", "two"]
    assert [m["text"] for m in appmod._load_chat(a)["messages"]] == ["first", "one"]


def test_failed_reply_is_saved_with_its_error(web, monkeypatch):
    appmod, c, _, use, sent = web
    monkeypatch.setattr(appmod, "_wait_for", lambda check, seconds: ())
    # Auto-continue burns its 2 retries, then the error is saved as before.
    use(FakeResp(status=500, text="boom"), FakeResp(status=500, text="boom"),
        FakeResp(status=500, text="boom"))
    ev = events(c.post("/api/chat", json={"message": "x"}))
    assert len([e for e in ev if e["type"] == "auto_retry"]) == 2
    assert len(sent) == 3
    last = appmod._load_chat(ev[0]["chat_id"])["messages"][-1]
    assert last["role"] == "assistant" and last["text"] == "" and last.get("error")


def test_two_model_tools_keep_each_copy_apart(tmp_path):
    (tmp_path / "keep.txt").write_bytes(b"one\ntwo\n")
    (tmp_path / "option-b").mkdir()
    (tmp_path / "option-b" / "x.txt").write_text("start")
    a = agent.LocalTools(tmp_path, tmp_path / agent.LANE_DIRS["a"])
    ok, _ = a.run({"name": "write_file", "params": {"path": "help.py", "content": "start"}})
    assert ok and (tmp_path / "option-a" / "help.py").read_text() == "start" and not (tmp_path / "help.py").exists()
    info = a.describe({"name": "edit_file", "params": {"path": "keep.txt", "old_text": "two", "new_text": "2"}})
    assert info["rel"] == "option-a/keep.txt" and "+2" in info["diff"]
    ok, _ = a.run({"name": "edit_file", "params": {"path": "keep.txt", "old_text": "two", "new_text": "2"}})
    assert ok and (tmp_path / "keep.txt").read_text() == "one\ntwo\n"
    assert a.run({"name": "read_file", "params": {"path": "keep.txt"}})[1] == "one\n2\n"
    listing = a.run({"name": "ls", "params": {"path": "."}})[1]
    assert "help.py" in listing and "keep.txt" in listing and "option-" not in listing
    found = a.run({"name": "search", "params": {"pattern": "start"}})[1]
    assert "option-a/help.py" in found and "option-b" not in found


def test_tool_tags_parse_without_quotes_and_strip_cleanly():
    calls = agent.parse_tool_calls("<tool name=ls><path>.</path></tool>")
    assert calls == [{"name": "ls", "params": {"path": "."}}]
    assert agent.strip_tool_calls('ok ```xml\n<tool name="ls"><path>.</path></tool>\n``` done') == "ok  done"


def test_battle_models_get_tools_once_a_folder_is_picked(web, tmp_path):
    appmod, c, cfg, use, sent = web
    cfg.update(permission_mode="acceptEdits", workspace_dir=str(tmp_path / "ws"))
    call = '<tool name="write_file"><path>help.py</path><content>start this right now</content></tool>'
    use(FakeResp([_tool_line(call), "b0:" + json.dumps(call.replace("start", "begin"))]),
        FakeResp(['a0:"done"', 'b0:"done"']))
    ev = events(c.post("/api/chat", json={"message": "Create help.py"}))
    ws = tmp_path / "ws"
    assert (ws / "option-a" / "help.py").read_text() == "start this right now"
    assert (ws / "option-b" / "help.py").read_text() == "begin this right now"
    assert "User message:\nCreate help.py" in sent[0][1]["userMessage"]["content"]
    second = sent[1][1]["userMessage"]["content"]
    assert second.startswith("Tool results for both replies") and "Reply A:" in second and "Reply B:" in second
    assert sorted(e["model"] for e in ev if e["type"] == "tool_result") == ["a", "b"]
    saved = appmod._load_chat(ev[0]["chat_id"])["messages"][-1]
    assert "<tool" not in saved["text"] + saved["text_b"] and {t["lane"] for t in saved["tools"]} == {"a", "b"}


def test_plain_chat_without_a_picked_folder_gets_no_tool_guide(web):
    appmod, c, cfg, use, sent = web
    use(FakeResp(['a0:"hi"', 'b0:"hello"']))
    events(c.post("/api/chat", json={"message": "hi"}))
    assert sent[0][1]["userMessage"]["content"] == "hi"


def test_generated_media_is_saved_to_the_picked_folder(web, tmp_path, monkeypatch):
    appmod, c, cfg, use, sent = web
    cfg["workspace_dir"] = str(tmp_path / "ws")

    class Got:
        content, headers = b"PNG", {"content-type": "image/png"}

        def raise_for_status(self):
            pass

    monkeypatch.setattr(appmod.requests, "get", lambda url, timeout: Got())
    out = list(appmod._save_media({"url": "https://cdn.example/img/cat.png", "kind": "image"}, "a", {"title": "A cat"}))
    saved = list((tmp_path / "ws").glob("*-a-*.png"))
    assert len(saved) == 1 and saved[0].read_bytes() == b"PNG" and "Saved to" in out[0]


def test_sandbox_ops_from_arena_tool_calls():
    from arena import contracts
    op = contracts.sandbox_op({"toolCallId": "1", "toolName": "create_file", "args": {"path": "src/a.ts", "content": "x"}})
    assert op["kind"] == "write" and op["path"] == "src/a.ts" and op["content"] == "x"
    op = contracts.sandbox_op({"toolCallId": "2", "toolName": "str_replace_based_edit_tool",
                               "args": json.dumps({"command": "str_replace", "path": "a.ts", "old_str": "x", "new_str": "y"})})
    assert op["kind"] == "edit" and (op["old"], op["new"]) == ("x", "y")
    assert contracts.sandbox_op({"toolName": "bash", "args": {"command": "npm install"}})["kind"] == "run"
    assert contracts.sandbox_op({"toolName": "read_file", "args": {"path": "package.json"}})["kind"] == "read"
    assert contracts.parse_line('aa:{"toolCallId":"1","result":"ok"}') == ("a", "tool_result", {"toolCallId": "1", "result": "ok"})
    assert contracts.parse_line('b9:{"toolCallId":"1"}')[:2] == ("b", "tool_call")


def test_code_answer_is_copied_into_the_picked_folder_and_local_edits_go_back(web, tmp_path):
    appmod, c, cfg, use, sent = web
    cfg.update(permission_mode="acceptEdits", workspace_dir=str(tmp_path / "ws"))
    appmod._ui_mode, appmod._ui_modality = "direct", "code"
    create = {"toolCallId": "t1", "toolName": "create_file", "args": {"path": "src/App.tsx", "content": "hello\nworld\n"}}
    edit = {"toolCallId": "t2", "toolName": "edit_file", "args": {"path": "src/App.tsx", "old_str": "world", "new_str": "arena"}}
    use(FakeResp(['a0:"I will create src/App.tsx."', "a9:" + json.dumps(create), 'aa:{"toolCallId":"t1","result":"ok"}',
                  "a9:" + json.dumps(edit), 'aa:{"toolCallId":"t2","result":{"url":"https://x1.arena.site/"}}', 'a0:"Done."']))
    ev = events(c.post("/api/chat", json={"message": "build", "model_id": "m1"}))
    app_tsx = tmp_path / "ws" / "src" / "App.tsx"
    assert app_tsx.read_bytes() == b"hello\narena\n"
    rows = [e for e in ev if e["type"] == "sandbox"]
    assert [r["verb"] for r in rows] == ["Created", "Edited"] and (rows[1]["add"], rows[1]["del"]) == (1, 1)
    assert any(e["type"] == "preview" and e["url"] == "https://x1.arena.site/" for e in ev)
    cid = ev[0]["chat_id"]
    assert [r["verb"] for r in appmod._load_chat(cid)["messages"][-1]["sandbox"]] == ["Created", "Edited"]
    app_tsx.write_bytes(b"hello\nmine\n")
    use(FakeResp(['a0:"ok"']))
    events(c.post("/api/chat", json={"message": "next", "model_id": "m1", "chat_id": cid}))
    content = sent[-1][1]["userMessage"]["content"]
    assert "--- src/App.tsx ---\nhello\nmine\n" in content and content.endswith("My message:\nnext")


# ---------- v4: automatic Agent, generation state, cloud history, panel API ----------

def test_status_reports_only_real_generation_as_generating(web):
    appmod, c, *_ = web
    status = c.get("/api/status").get_json()
    assert status["loading"] is False and status["engine_loading"] is False
    assert status["generating"] is False
    appmod._generation_started()
    try:
        assert c.get("/api/status").get_json()["generating"] is True
    finally:
        appmod._generation_finished()
    assert c.get("/api/status").get_json()["generating"] is False


def test_agent_runs_when_catalog_is_empty_and_never_names_a_model(web, monkeypatch):
    appmod, c, _, use, sent = web
    monkeypatch.setattr(appmod, "sync_models", lambda force=False: [])
    appmod._ui_mode, appmod._ui_modality = "agent", "text"
    use(FakeResp(['a0:"Automatic answer"']))
    ev = events(c.post("/api/chat", json={"message": "hello"}))
    assert ev[0]["names"] == {"a": "Agent", "b": None}
    assert ev[-1]["text_a"] == "Automatic answer"
    assert sent[0][1]["mode"] == "direct-battle" and "modelAId" not in sent[0][1]
    saved = appmod._load_chat(ev[0]["chat_id"])
    assert saved["model_a"] is None and saved["messages"][-1]["names"] == {"a": "Agent", "b": None}


def test_agent_history_sanitizes_internal_model_and_lists_source(web):
    appmod, c, *_ = web
    chat_id = "11111111-1111-4111-8111-111111111111"
    eval_id = "22222222-2222-4222-8222-222222222222"
    appmod._save_chat(
        chat_id, title="Agent work", mode="agent", modality="text", model_a="max-router",
        eval_id=eval_id, source="arena",
        messages=[
            {"role": "user", "text": "hi"},
            {"role": "assistant", "text": "done", "text_b": "", "names": {"a": "Arena Max", "b": None}},
        ],
    )
    loaded = c.get(f"/api/chats/{chat_id}").get_json()
    assert loaded["model_a"] is None and loaded["model_b"] is None
    assert loaded["messages"][-1]["names"] == {"a": "Agent", "b": None}
    listed = {item["id"]: item for item in c.get("/api/chats").get_json()}[chat_id]
    assert listed["eval_id"] == eval_id and listed["source"] == "arena"


def test_reasoning_deltas_are_saved_verbatim_for_both_lanes(web):
    appmod, c, _, use, _ = web
    use(FakeResp([
        'ag:"First "', 'ag:"thought continues"',
        'bg:"Bee "', 'bg:"thought continues"',
        'a0:"A"', 'b0:"B"',
    ]))
    ev = events(c.post("/api/chat", json={"message": "think"}))
    reasoning = [(e["model"], e["text"]) for e in ev if e["type"] == "reasoning"]
    assert reasoning == [("a", "First "), ("a", "thought continues"), ("b", "Bee "), ("b", "thought continues")]
    reply = appmod._load_chat(ev[0]["chat_id"])["messages"][-1]
    assert reply["reasoning"] == "First thought continues"
    assert reply["reasoning_b"] == "Bee thought continues"
    assert "\n" not in reply["reasoning"] + reply["reasoning_b"]


def test_arena_cloud_history_lists_dedupes_and_imports(web, monkeypatch):
    appmod, c, *_ = web
    local_id = "11111111-1111-4111-8111-111111111111"
    known_eval = "22222222-2222-4222-8222-222222222222"
    import_eval = "33333333-3333-4333-8333-333333333333"
    agent_eval = "44444444-4444-4444-8444-444444444444"
    appmod._save_chat(local_id, title="Already local", messages=[], eval_id=known_eval)
    calls = []

    def fake_arena_get(path, timeout=30):
        calls.append(path)
        if path.startswith(appmod.contracts.PATHS["history_unified"]):
            return {
                "entries": [
                    {"id": known_eval, "type": "evaluation", "title": "Known", "mode": "direct-battle",
                     "modality": "chat", "updatedAt": "2026-01-03T00:00:00Z", "createdAt": "2026-01-03T00:00:00Z"},
                    {"id": import_eval, "type": "evaluation", "title": "Cloud import", "mode": "side-by-side",
                     "modality": "chat", "updatedAt": "2026-01-02T00:00:00Z", "createdAt": "2026-01-02T00:00:00Z"},
                    {"id": agent_eval, "type": "agentic", "title": "Native agent",
                     "updatedAt": "2026-01-01T00:00:00Z", "createdAt": "2026-01-01T00:00:00Z"},
                ],
                "pagination": {"limit": 50},
            }, None, 200
        if import_eval in path:
            return {
                "id": import_eval, "title": "Cloud import", "mode": "side-by-side",
                "maskedEvaluations": [{"modality": "chat"}],
                "messages": [
                    {"role": "user", "content": "Question", "createdAt": "2026-01-02T00:00:00Z"},
                    {"role": "assistant", "participantPosition": "a", "modelId": "m1",
                     "parentMessageIds": ["u1"], "createdAt": "2026-01-02T00:00:01Z",
                     "content": [{"type": "reasoning", "text": "A "}, {"type": "reasoning", "text": "thought"},
                                 {"type": "text", "text": "Answer A"}]},
                    {"role": "assistant", "participantPosition": "b", "modelId": "m2",
                     "parentMessageIds": ["u1"], "createdAt": "2026-01-02T00:00:02Z",
                     "reasoning": "B thought", "content": "Answer B"},
                ],
            }, None, 200
        if agent_eval in path:
            return {
                "id": agent_eval, "title": "Native agent", "lastEventId": "88",
                "messages": [
                    {"role": "user", "parts": [{"type": "text", "text": "Agent question"}],
                     "createdAt": "2026-01-01T00:00:00Z"},
                    {"role": "assistant", "parts": [
                        {"type": "step-start"},
                        {"type": "text", "text": "Agent answer"},
                    ], "createdAt": "2026-01-01T00:00:01Z"},
                ],
            }, None, 200
        raise AssertionError(f"unexpected Arena path: {path}")

    monkeypatch.setattr(appmod, "_arena_get_json", fake_arena_get)
    payload = c.get("/api/arena-chats").get_json()
    entries = {item["eval_id"]: item for item in payload["entries"]}
    assert entries[known_eval]["local_chat_id"] == local_id
    assert entries[known_eval]["mode"] == "direct" and entries[known_eval]["modality"] == "text"
    assert entries[import_eval]["local_chat_id"] is None
    assert entries[agent_eval]["mode"] == "agent"
    assert entries[agent_eval]["local_chat_id"] is None

    imported = c.post(f"/api/arena-chats/{import_eval}/open", json={"type": "evaluation"}).get_json()
    assert imported == {"ok": True, "chat_id": import_eval, "imported": True}
    saved = appmod._load_chat(import_eval)
    assert saved["source"] == "arena" and saved["mode"] == "side-by-side"
    assert saved["messages"][-1]["text"] == "Answer A"
    assert saved["messages"][-1]["text_b"] == "Answer B"
    assert saved["messages"][-1]["reasoning"] == "A thought"
    assert saved["messages"][-1]["reasoning_b"] == "B thought"

    before = len(calls)
    known = c.post(f"/api/arena-chats/{known_eval}/open", json={"type": "evaluation"}).get_json()
    assert known == {"ok": True, "chat_id": local_id, "imported": False}
    assert len(calls) == before  # already-local chats are not downloaded again

    # A cloud Arena Agent session imports as a local, continuable chat: the
    # native coordinates are the session id, the unknown stream cursor is
    # marked for draining on the first continuation.
    agent_response = c.post(f"/api/arena-chats/{agent_eval}/open", json={"type": "agentic"})
    assert agent_response.status_code == 200
    assert agent_response.get_json() == {"ok": True, "chat_id": agent_eval, "imported": True}
    agent_saved = appmod._load_chat(agent_eval)
    assert agent_saved["source"] == "arena"
    assert agent_saved["mode"] == "agent" and agent_saved["agent_backend"] == "arena"
    assert agent_saved["title"] == "Native agent"
    assert [(m["role"], m["text"]) for m in agent_saved["messages"]] == [
        ("user", "Agent question"), ("assistant", "Agent answer")]
    # The snapshot's lastEventId becomes the resume cursor: no draining.
    assert agent_saved["native"] == {"backend": "arena", "session_id": agent_eval,
                                     "trigger_address": agent_eval, "last_event_id": "88",
                                     "needs_drain": False}
    # Re-opening is a local hit (no download), and the cloud list now links
    # the agentic entry to the imported chat.
    before = len(calls)
    again = c.post(f"/api/arena-chats/{agent_eval}/open", json={"type": "agentic"}).get_json()
    assert again == {"ok": True, "chat_id": agent_eval, "imported": False}
    assert len(calls) == before
    relisted = {item["eval_id"]: item for item in c.get("/api/arena-chats").get_json()["entries"]}
    assert relisted[agent_eval]["local_chat_id"] == agent_eval
    assert relisted[agent_eval]["local_mode"] == "agent"


def test_workspace_panel_tree_and_file_are_scoped_to_panel_root(web):
    appmod, c, *_ = web
    root = workspace.PROJECTS_DIR
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_bytes(b"print('ok')\n")
    (root / "README.md").write_text("# Demo\n", encoding="utf-8")
    (root / "blob.bin").write_bytes(b"a\x00b")

    tree = c.get("/api/workspace/tree").get_json()
    assert tree["root"] == str(root.resolve())
    assert [entry["name"] for entry in tree["entries"]] == ["src", "blob.bin", "README.md"]
    child = c.get("/api/workspace/tree?path=src").get_json()
    assert child["entries"][0]["path"] == "src/app.py"
    assert c.get("/api/workspace/tree?path=..%2F").status_code == 403
    assert c.get("/api/workspace/file?path=%2Fetc%2Fpasswd").status_code == 403
    assert c.get("/api/workspace/file?path=src%2Fapp.py").get_json()["content"] == "print('ok')\n"
    assert c.get("/api/workspace/file?path=blob.bin").status_code == 415
    assert appmod._panel_workspace_root() == root.resolve()


def test_connector_routes_use_isolated_config_and_mask_secrets(web, tmp_path, monkeypatch):
    appmod, c, *_ = web
    payload = c.get("/api/connectors").get_json()
    assert payload["config_path"] == str(tmp_path / "mcp.json")
    assert {preset["id"] for preset in payload["presets"]} >= {"filesystem", "git", "github", "playwright"}

    assert c.post("/api/connectors/cli", json={"name": "bad name", "command": "demo", "connect": False}).status_code == 400
    created = c.post("/api/connectors/cli", json={
        "name": "demo-server", "command": "python -m demo_mcp", "connect": False,
        "env": {"API_TOKEN": "secret-value", "PLAIN": "visible"},
    })
    assert created.status_code == 200
    assert "secret-value" not in created.get_data(as_text=True)
    server = {item["name"]: item for item in created.get_json()["servers"]}["demo-server"]
    assert server["env"]["API_TOKEN"] == "••••••" and server["env"]["PLAIN"] == "visible"

    preset = c.post("/api/connectors/preset", json={"preset_id": "time", "values": {}, "connect": False}).get_json()
    # The built-in Orchestrator server is always listed next to configured ones.
    assert {item["name"] for item in preset["servers"]} == {"demo-server", "time", "orchestrator"}
    disabled = c.post("/api/connectors/time/enabled", json={"enabled": False}).get_json()
    assert {item["name"]: item for item in disabled["servers"]}["time"]["enabled"] is False

    monkeypatch.setattr(appmod.connectors, "open_config_file", lambda path: Path(path))
    opened = c.post("/api/connectors/config/open", json={}).get_json()
    assert opened == {"ok": True, "path": str(tmp_path / "mcp.json")}
    removed = c.post("/api/connectors/demo-server/delete", json={}).get_json()
    assert {item["name"] for item in removed["servers"]} == {"time", "orchestrator"}


class _FakeConnectorManager:
    def __init__(self, appmod, annotations):
        self.appmod = appmod
        self.calls = []
        self.tools = {
            "mcp__demo__echo": {
                "alias": "mcp__demo__echo", "server": "demo", "tool": "echo",
                "description": "Echo text", "annotations": annotations,
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"}, "count": {"type": "integer"},
                        "enabled": {"type": "boolean"},
                    },
                    "required": ["text"],
                },
            }
        }

    def ensure_started(self, timeout=30):
        return dict(self.tools)

    def guide(self, tool_map):
        return self.appmod.connectors.ConnectorManager.guide(tool_map)

    def call(self, alias, arguments):
        self.calls.append((alias, arguments))
        return f"echo {arguments['text']} x{arguments['count']}"


def test_agent_calls_mcp_tool_with_schema_coerced_json(web, monkeypatch):
    appmod, c, cfg, use, sent = web
    cfg["permission_mode"] = "bypassPermissions"
    fake = _FakeConnectorManager(appmod, {"readOnlyHint": True})
    monkeypatch.setattr(appmod, "CONNECTORS", fake)
    appmod._ui_mode, appmod._ui_modality = "agent", "text"
    tool = '<tool name="mcp__demo__echo"><arguments>{"text":"hello","count":"2","enabled":"true"}</arguments></tool>'
    use(FakeResp([_tool_line(tool)]), FakeResp(['a0:"Done"']))
    ev = events(c.post("/api/chat", json={"message": "echo it"}))
    assert "mcp__demo__echo" in sent[0][1]["userMessage"]["content"]
    assert fake.calls == [("mcp__demo__echo", {"text": "hello", "count": 2, "enabled": True})]
    result = [e for e in ev if e["type"] == "tool_result"][0]
    assert result["ok"] and result["output"] == "echo hello x2"
    assert "echo hello x2" in sent[1][1]["userMessage"]["content"]


def test_agent_plan_mode_blocks_non_readonly_mcp_tool(web, monkeypatch):
    appmod, c, cfg, use, _ = web
    cfg["permission_mode"] = "plan"
    fake = _FakeConnectorManager(appmod, {})
    monkeypatch.setattr(appmod, "CONNECTORS", fake)
    appmod._ui_mode, appmod._ui_modality = "agent", "text"
    tool = '<tool name="mcp__demo__echo"><arguments>{"text":"hello","count":1}</arguments></tool>'
    use(FakeResp([_tool_line(tool)]), FakeResp(['a0:"Plan only"']))
    ev = events(c.post("/api/chat", json={"message": "echo it"}))
    assert fake.calls == []
    assert [e for e in ev if e["type"] == "tool_result"][0]["status"].startswith("blocked: plan mode")




# ---------- v4.1: explicit chat selection + Arena account connectors ----------

def test_chat_body_mode_agent_overrides_direct_global(web):
    appmod, c, _, use, sent = web
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    use(FakeResp(['a0:"Agent answer"']))
    ev = events(c.post("/api/chat", json={"message": "hi", "mode": "agent", "modality": "text"}))
    assert ev[0]["mode"] == "agent" and ev[0]["names"] == {"a": "Agent", "b": None}
    assert sent[0][1]["mode"] == "direct-battle" and sent[0][1]["modelAId"] == "m1"
    saved = appmod._load_chat(ev[0]["chat_id"])
    assert saved["mode"] == "agent" and saved["modality"] == "text"
    assert appmod._ui_mode == "agent"


def test_chat_body_mode_direct_overrides_agent_global(web):
    appmod, c, _, use, sent = web
    appmod._ui_mode, appmod._ui_modality = "agent", "text"
    use(FakeResp(['a0:"Direct answer"']))
    ev = events(c.post("/api/chat", json={
        "message": "hi", "mode": "direct", "modality": "text", "model_id": "m2"}))
    assert ev[0]["names"] == {"a": "Model Two", "b": None}
    assert sent[0][1]["modelAId"] == "m2"
    saved = appmod._load_chat(ev[0]["chat_id"])
    assert saved["mode"] == "direct" and saved["model_a"] == "m2"


def test_chat_body_invalid_selection_is_rejected(web):
    appmod, c, *_ = web
    r = c.post("/api/chat", json={"message": "hi", "mode": "direct", "modality": "video"})
    assert r.status_code == 400 and r.get_json()["code"] == "unsupported_selection"
    r = c.post("/api/chat", json={"message": "hi", "mode": "nope", "modality": "text"})
    assert r.status_code == 400 and r.get_json()["code"] == "unsupported_selection"
    # The global selection is not clobbered by a rejected request.
    assert appmod._ui_mode == "battle"


def _arena_connectors_fake(appmod, monkeypatch, state):
    def fake(path, timeout=30, method="GET"):
        state.setdefault("calls", []).append((method, path))
        if path == appmod.contracts.PATHS["connectors"]:
            return {"connectors": [
                {"slug": "github", "displayName": "GitHub", "description": "Repos",
                 "logoUrl": "https://cdn.test/github.png", "authStatus": "disconnected"},
                {"slug": "notion", "displayName": "Notion", "description": "Docs",
                 "authStatus": "connected"},
                {"slug": "bad slug!", "displayName": "Bad", "authStatus": "connected"},
                {"slug": "drive", "authStatus": "weird", "logoUrl": "javascript:alert(1)"},
            ]}, None, 200
        if path == appmod.contracts.PATHS["connectors_status"]:
            return {"connectors": [
                {"slug": "github", "authStatus": "connected" if state.get("github_on") else "disconnected"},
            ]}, None, 200
        if path == appmod.contracts.PATHS["connectors_sync"] and method == "POST":
            state["github_on"] = True
            return {"connectors": [{"slug": "github", "authStatus": "connected"}]}, None, 200
        if path.endswith("/link-token") and method == "POST":
            return {"linkToken": "tok-123"}, None, 200
        if method == "DELETE":
            return {"success": True}, None, 200
        raise AssertionError(f"unexpected Arena call: {method} {path}")
    monkeypatch.setattr(appmod, "_arena_get_json", fake)


def test_arena_connectors_list_normalizes_and_merges_status(web, monkeypatch):
    appmod, c, *_ = web
    state = {"github_on": True}
    _arena_connectors_fake(appmod, monkeypatch, state)
    payload = c.get("/api/arena-connectors").get_json()
    assert payload["ok"] is True
    items = {item["slug"]: item for item in payload["connectors"]}
    assert set(items) == {"github", "notion", "drive"}  # invalid slug dropped
    assert items["github"]["connected"] is True  # status endpoint wins over catalog
    assert items["github"]["logo_url"] == "https://cdn.test/github.png"
    assert items["notion"]["connected"] is True
    assert items["drive"]["name"] == "drive"  # displayName fallback
    assert items["drive"]["auth_status"] == "disconnected"  # unknown status coerced
    assert items["drive"]["logo_url"] is None  # non-http logo dropped


def test_arena_connector_disconnect_uses_delete(web, monkeypatch):
    appmod, c, *_ = web
    state = {}
    _arena_connectors_fake(appmod, monkeypatch, state)
    r = c.post("/api/arena-connectors/notion/disconnect", json={})
    assert r.status_code == 200 and r.get_json()["ok"] is True
    assert ("DELETE", "/api/connectors/notion") in state["calls"]
    assert c.post("/api/arena-connectors/bad%20slug/disconnect", json={}).status_code in (400, 404)


def test_arena_connector_connect_requires_engine(web, monkeypatch):
    appmod, c, *_ = web
    _arena_connectors_fake(appmod, monkeypatch, {})
    r = c.post("/api/arena-connectors/github/connect", json={})
    assert r.status_code == 400
    payload = r.get_json()
    assert payload["code"] == "engine_required" and payload["fallback_url"].endswith("/agent")


class _FakeLinkEngine:
    def __init__(self):
        self.window = object()
        self.challenge = None
        self.shown = False
        self.hidden = False
        self.scripts = []
        self.link_state = '{"state": "open", "error": null}'

    def ready(self):
        return True

    def wait_ready(self, timeout=30):
        return True

    def show(self):
        self.shown = True

    def hide(self):
        self.hidden = True

    def run_script(self, script):
        self.scripts.append(script)
        if "JSON.stringify(window.__apLink)" in script:
            return self.link_state
        return "started"


def test_arena_connector_connect_opens_widget_and_polls_to_connected(web, monkeypatch):
    appmod, c, *_ = web
    state = {}
    _arena_connectors_fake(appmod, monkeypatch, state)
    engine = _FakeLinkEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    appmod._connector_link_pending = None

    r = c.post("/api/arena-connectors/github/connect", json={})
    assert r.status_code == 200 and r.get_json() == {"ok": True, "pending": True, "slug": "github"}
    assert engine.shown is True
    widget = next(s for s in engine.scripts if "AgentHandlerLink" in s)
    assert "tok-123" in widget and "ah-cdn.merge.dev/initialize.js" in widget

    poll = c.get("/api/arena-connectors/github/connect/poll").get_json()
    assert poll["done"] is False and poll["connected"] is False

    engine.link_state = '{"state": "success", "error": null}'
    poll = c.get("/api/arena-connectors/github/connect/poll").get_json()
    assert poll["done"] is True and poll["connected"] is True
    assert ("POST", "/api/connectors/sync") in state["calls"]
    assert engine.hidden is True
    assert appmod._connector_link_pending is None


# ---------- v4.2: Direct tools toggle, native Arena Agent, cloud labels ----------

def _sent_content(sent, index=-1):
    return sent[index][1]["userMessage"]["content"]


def test_direct_tools_toggle_controls_agent_loop(web, monkeypatch, tmp_path):
    appmod, c, _, use, sent = web
    monkeypatch.setattr(appmod, "_chosen_ws", lambda: tmp_path)

    # Tools off: plain turn, no agent stage event, no tool guide.
    use(FakeResp(['a0:"plain"']))
    ev = events(c.post("/api/chat", json={
        "message": "hi", "mode": "direct", "modality": "text", "model_id": "m2", "tools": False}))
    chat_id = ev[0]["chat_id"]
    assert not any(e.get("type") == "agent" for e in ev)
    assert "run_cmd" not in _sent_content(sent)

    # Enabling tools mid-conversation sends the guide exactly once.
    use(FakeResp(['a0:"with tools"']))
    ev = events(c.post("/api/chat", json={
        "message": "again", "chat_id": chat_id, "mode": "direct", "modality": "text",
        "model_id": "m2", "tools": True}))
    assert any(e.get("type") == "agent" for e in ev)
    assert "run_cmd" in _sent_content(sent)

    use(FakeResp(['a0:"third"']))
    ev = events(c.post("/api/chat", json={
        "message": "third", "chat_id": chat_id, "mode": "direct", "modality": "text",
        "model_id": "m2", "tools": True}))
    assert any(e.get("type") == "agent" for e in ev)
    assert "run_cmd" not in _sent_content(sent)

    saved = appmod._load_chat(chat_id)
    assert saved["mode"] == "direct" and saved["tools_guide"] is True


def test_direct_tools_without_folder_stay_off(web, monkeypatch):
    appmod, c, _, use, sent = web
    monkeypatch.setattr(appmod, "_chosen_ws", lambda: None)
    use(FakeResp(['a0:"plain"']))
    ev = events(c.post("/api/chat", json={
        "message": "hi", "mode": "direct", "modality": "text", "model_id": "m2"}))
    assert not any(e.get("type") == "agent" for e in ev)
    # An explicit composer opt-in still gets the tool loop, sandboxed to the
    # per-chat workspace when no folder is chosen.
    use(FakeResp(['a0:"plain"']))
    ev = events(c.post("/api/chat", json={
        "message": "hi", "mode": "direct", "modality": "text", "model_id": "m2", "tools": True}))
    assert any(e.get("type") == "agent" for e in ev)


class _FakeNativeEngine:
    def __init__(self):
        self.window = object()
        self.challenge = None
        self.paths = []
        self.scripts = []
        self.shown = False

    def ready(self):
        return True

    def wait_ready(self, timeout=30):
        return True

    def show(self):
        self.shown = True

    def open_path(self, path):
        self.paths.append(path)
        return True

    def run_script(self, script):
        self.scripts.append(script)
        return "scheduled"


def test_arena_chats_annotates_local_agent_mode(web, monkeypatch):
    appmod, c, *_ = web
    eval_id = "12345678-1234-1234-1234-123456789abc"
    chat_id = "87654321-4321-4321-4321-cba987654321"
    appmod._save_chat(chat_id, title="Local agent chat",
                      messages=[{"role": "user", "text": "hi"}],
                      mode="agent", modality="text", eval_id=eval_id)

    def fake(path, timeout=30, method="GET"):
        assert path.startswith(appmod.contracts.PATHS["history_unified"])
        return {"entries": [
            {"id": eval_id, "type": "evaluation", "title": "Local agent chat",
             "mode": "direct-battle", "modality": "chat", "modelAId": "m1",
             "createdAt": "2026-11-01T10:00:00Z", "updatedAt": "2026-11-01T10:05:00Z"},
            {"id": "99999999-8888-7777-6666-555555555555", "type": "evaluation",
             "title": "Plain direct", "mode": "direct-battle", "modality": "chat",
             "modelAId": "m2", "createdAt": "2026-11-01T09:00:00Z",
             "updatedAt": "2026-11-01T09:05:00Z"},
        ]}, None, 200

    monkeypatch.setattr(appmod, "_arena_get_json", fake)
    payload = c.get("/api/arena-chats").get_json()
    first, second = payload["entries"]
    assert first["local_chat_id"] == chat_id and first["local_mode"] == "agent"
    assert first["mode"] == "direct"  # Arena-side truth stays visible in the payload
    assert second["local_chat_id"] is None and second["local_mode"] is None


def test_status_reports_app_version_and_no_store_ui(web):
    appmod, c, *_ = web
    payload = c.get("/api/status").get_json()
    assert payload["app_version"] == appmod.APP_VERSION
    assert c.get("/").headers.get("Cache-Control") == "no-store"
    assert c.get("/static/app.js").headers.get("Cache-Control") == "no-store"


# ---------- v4.3: native Arena Agent (in-app) ----------

_NATIVE_SESSION_ID = "11111111-1111-1111-1111-111111111111"
_NATIVE_TRIGGER = "22222222-2222-2222-2222-222222222222"


class _FakeEngineResp:
    def __init__(self, status, text):
        self.status_code = status
        self.text = text
        self.error = None


class _FakeNativeChatEngine:
    preflight_cx = "fake-genuine-cx"

    def __init__(self):
        self.window = object()
        self.challenge = None
        self.calls = []
        self.headers_log = []
        self.preflights = []

    def ready(self):
        return True

    def wait_ready(self, timeout=30):
        return True

    def sync_to(self, client):
        pass

    def native_preflight(self, action, timeout=45):
        self.preflights.append(action)
        return {"cx": self.preflight_cx, "token_len": 111, "trace": ["fake"]}

    def request(self, path, body=None, method=None, timeout=180, v3_action=None, headers=None):
        import json as _json
        self.calls.append((path, body, v3_action))
        self.last_headers = headers
        self.headers_log.append((path, dict(headers or {})))
        if path == "/nextjs-api/stream/create-chat":
            return _FakeEngineResp(200, _json.dumps({
                "id": _NATIVE_SESSION_ID,
                "bootstrap": {
                    "version": 1, "sessionId": _NATIVE_SESSION_ID, "userId": "u1",
                    "inputId": "i1", "taskId": "chat-agent",
                    "triggerAddress": _NATIVE_TRIGGER,
                    "publicAccessToken": "pat-1", "ttlMs": 60000,
                    "feedbackType": "check_in", "customFeedbackArm": None}}))
        if path == "/api/chat/trigger-session":
            return _FakeEngineResp(200, _json.dumps({"publicAccessToken": "pat-2"}))
        if path == "/api/chat/trigger-token":
            return _FakeEngineResp(200, _json.dumps({"token": "pat-3"}))
        if path.startswith("/api/connectors"):
            return _FakeEngineResp(200, _json.dumps({"connectors": [
                {"slug": "github", "displayName": "GitHub", "description": "d",
                 "authStatus": "connected"}]}))
        return _FakeEngineResp(404, "{}")


class _FakeStreamResp:
    def __init__(self, lines, status=200, headers=None):
        self.status_code = status
        self.headers = dict(headers or {})
        self._lines = lines

    def iter_lines(self, decode_unicode=False):
        yield from self._lines

    def close(self):
        pass


def _native_lines(text):
    return [
        "id: 41",
        f'data: {{"type": "text-delta", "delta": "{text}"}}',
        "",
        "id: 42",
        'data: {"type": "tool-input-available", "toolCallId": "c1", '
        '"toolName": "web_search", "input": {"q": "x"}}',
        "",
        'data: {"type": "tool-output-available", "toolCallId": "c1", "output": {"hits": 2}}',
        "",
        'data: {"type": "trigger:turn-complete"}',
        "",
    ]


def _native_create_and_stream(web, monkeypatch):
    appmod, c, *_ = web
    engine = _FakeNativeChatEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    appends = []
    monkeypatch.setattr(appmod.requests, "get",
                        lambda url, headers=None, stream=False, timeout=None:
                        _FakeStreamResp(_native_lines("Привет")))
    monkeypatch.setattr(appmod.requests, "post",
                        lambda url, headers=None, json=None, timeout=None:
                        (appends.append((url, json)), _FakeStreamResp([], 200))[1])

    class _AppendResp:
        status_code = 200
        def json(self):
            return {"seq": 7}
    monkeypatch.setattr(appmod.requests, "post",
                        lambda url, headers=None, json=None, timeout=None:
                        (appends.append((url, json)), _AppendResp())[1])

    ev = events(c.post("/api/chat", json={
        "message": "Сделай обзор", "mode": "agent", "modality": "text",
        "agent_backend": "arena", "timezone": "Europe/Moscow"}))
    chat_id = ev[0]["chat_id"]
    assert ev[0]["names"] == {"a": "Agent", "b": None}
    assert any(e.get("type") == "text" and e.get("text") == "Привет" for e in ev)
    assert any(e.get("type") == "tool_call" and e.get("tool") == "web_search" for e in ev)
    assert any(e.get("type") == "tool_result" and e.get("ok") is True for e in ev)
    assert ev[-1]["type"] == "done" and ev[-1]["text_a"] == "Привет"

    # Direct API creation (like Direct sends); cx is the page-minted blob.
    create = next(call for call in engine.calls if call[0] == "/nextjs-api/stream/create-chat")
    assert create[2] == "agentic_chat_submit"
    assert create[1]["message"]["parts"][0]["text"] == "Сделай обзор"
    assert create[1]["message"]["id"][14] == "7"  # UUIDv7, like the website
    assert create[1]["cx"] == "fake-genuine-cx"
    assert create[1]["enabledConnectors"] == ["github"]
    create_headers = next(h for (p, h) in engine.headers_log
                          if p == "/nextjs-api/stream/create-chat")
    assert create_headers.get("X-Agent-Browser-Attempt-Id")
    assert engine.preflights and engine.preflights[0] == "agentic_chat_submit"
    assert appends == []  # first message rides inside create-chat

    saved = appmod._load_chat(chat_id)
    assert saved["mode"] == "agent" and saved["agent_backend"] == "arena"
    assert saved["native"]["session_id"] == _NATIVE_SESSION_ID
    assert saved["native"]["trigger_address"] == _NATIVE_TRIGGER
    assert saved["native"]["last_event_id"] == "42"
    assert saved["eval_id"] == _NATIVE_SESSION_ID
    assert saved["messages"][-1]["tools"][0]["status"] == "ok"
    return chat_id, engine, appends


def test_native_agent_create_and_stream(web, monkeypatch):
    _native_create_and_stream(web, monkeypatch)


def test_native_agent_followup_appends_without_recreate(web, monkeypatch):
    chat_id, engine, appends = _native_create_and_stream(web, monkeypatch)
    appmod, c, *_ = web
    creates_before = len([1 for call in engine.calls if call[0].endswith("create-chat")])
    monkeypatch.setattr(appmod.requests, "get",
                        lambda url, headers=None, stream=False, timeout=None:
                        _FakeStreamResp(_native_lines("Продолжаю")))

    ev = events(c.post("/api/chat", json={
        "message": "Дальше", "chat_id": chat_id, "mode": "agent", "modality": "text",
        "agent_backend": "arena", "timezone": "Europe/Moscow"}))
    assert ev[-1]["text_a"] == "Продолжаю"
    assert len([1 for call in engine.calls if call[0].endswith("create-chat")]) == creates_before
    assert any(call[0].endswith("/session") for call in engine.calls)
    assert len(appends) == 1
    url, payload = appends[0]
    assert url.endswith(f"/api/chat/{_NATIVE_TRIGGER}/input")
    assert payload["kind"] == "message"
    assert payload["payload"]["chatId"] == _NATIVE_TRIGGER
    assert payload["payload"]["message"]["parts"][0]["text"] == "Дальше"
    assert payload["payload"]["metadata"]["cx"] == "fake-genuine-cx"


def test_native_agent_requires_engine_for_create(web):
    appmod, c, *_ = web
    ev = events(c.post("/api/chat", json={
        "message": "hi", "mode": "agent", "modality": "text", "agent_backend": "arena"}))
    errors = [e for e in ev if e.get("type") == "error"]
    assert errors and errors[0]["code"] == "engine_required"
    saved = appmod._load_chat(ev[0]["chat_id"])
    assert saved["agent_backend"] == "arena"


class _FakeLadderEngine(_FakeNativeChatEngine):
    """Rejects create bodies that still carry enabledConnectors (HTTP 400)."""

    def request(self, path, body=None, method=None, timeout=180, v3_action=None, headers=None):
        if path == "/nextjs-api/stream/create-chat" and body and "enabledConnectors" in body:
            self.calls.append((path, body, v3_action))
            return _FakeEngineResp(400, '{"error": "Message validation failed. Please refresh and try again."}')
        return super().request(path, body=body, method=method, timeout=timeout,
                               v3_action=v3_action, headers=headers)


def test_native_agent_create_ladder_keeps_cx_drops_connectors(web, monkeypatch):
    appmod, c, *_ = web
    engine = _FakeLadderEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    monkeypatch.setattr(appmod.requests, "get",
                        lambda url, headers=None, stream=False, timeout=None:
                        _FakeStreamResp(_native_lines("Ок")))
    ev = events(c.post("/api/chat", json={
        "message": "hi", "mode": "agent", "modality": "text",
        "agent_backend": "arena", "timezone": "Europe/Moscow"}))
    assert ev[-1]["type"] == "done" and ev[-1]["text_a"] == "Ок"
    creates = [call for call in engine.calls if call[0] == "/nextjs-api/stream/create-chat"]
    assert len(creates) == 2
    assert creates[0][1]["cx"] == "fake-genuine-cx" and "enabledConnectors" in creates[0][1]
    assert creates[1][1]["cx"] == "fake-genuine-cx" and "enabledConnectors" not in creates[1][1]


class _FakeNoCxEngine(_FakeNativeChatEngine):
    preflight_cx = None


def test_native_agent_create_without_cx_when_page_cannot_mint(web, monkeypatch):
    appmod, c, *_ = web
    engine = _FakeNoCxEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    monkeypatch.setattr(appmod.requests, "get",
                        lambda url, headers=None, stream=False, timeout=None:
                        _FakeStreamResp(_native_lines("Ок")))
    ev = events(c.post("/api/chat", json={
        "message": "hi", "mode": "agent", "modality": "text",
        "agent_backend": "arena", "timezone": "Europe/Moscow"}))
    assert ev[-1]["type"] == "done" and ev[-1]["text_a"] == "Ок"
    creates = [call for call in engine.calls if call[0] == "/nextjs-api/stream/create-chat"]
    assert len(creates) == 1 and "cx" not in creates[0][1]


def _native_batch_lines(text):
    import json as _json
    body = _json.dumps({"id": "51", "data": {"type": "text-delta", "delta": text}})
    payload = {"records": [
        {"seq_num": 51, "headers": [["x-trigger-msgtype", "chunk"]], "body": body},
        {"seq_num": 52, "headers": [["trigger-control", "turn-complete"],
                                    ["session-in-event-id", "9"]], "body": ""},
    ]}
    return ["event: batch", f"data: {_json.dumps(payload)}", ""]


def test_native_agent_batch_control_record_ends_turn(web, monkeypatch):
    # The website ends a batch (v2) turn with a record whose HEADERS carry
    # trigger-control: turn-complete and whose body is empty — there is no
    # trigger:turn-complete chunk. v4.5.0 only checked the chunk type, so
    # the turn never ended by itself and the user had to press Stop.
    appmod, c, *_ = web
    engine = _FakeNativeChatEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    monkeypatch.setattr(appmod.requests, "get",
                        lambda url, headers=None, stream=False, timeout=None:
                        _FakeStreamResp(_native_batch_lines("Готово")))
    ev = events(c.post("/api/chat", json={
        "message": "hi", "mode": "agent", "modality": "text",
        "agent_backend": "arena", "timezone": "Europe/Moscow"}))
    assert ev[-1]["type"] == "done" and ev[-1]["text_a"] == "Готово"
    saved = appmod._load_chat(ev[0]["chat_id"])
    assert saved["native"]["last_event_id"] == "52"


def test_native_agent_settled_stream_ends_turn_without_signal(web, monkeypatch):
    # Fallback: the explicit signal was missed, but the session reports
    # itself settled and a whole cycle brings nothing new after activity.
    appmod, c, *_ = web
    engine = _FakeNativeChatEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    responses = [
        _FakeStreamResp(["id: 61", 'data: {"type": "text-delta", "delta": "Финал"}', ""]),
        _FakeStreamResp([], headers={"X-Session-Settled": "true"}),
    ]
    monkeypatch.setattr(appmod.requests, "get",
                        lambda url, headers=None, stream=False, timeout=None: responses.pop(0))
    ev = events(c.post("/api/chat", json={
        "message": "hi", "mode": "agent", "modality": "text",
        "agent_backend": "arena", "timezone": "Europe/Moscow"}))
    assert ev[-1]["type"] == "done" and ev[-1]["text_a"] == "Финал"
    assert not [e for e in ev if e.get("type") == "error"]


def test_native_agent_result_is_published_before_stream_ends(web, monkeypatch):
    # The SSE generator can be closed at any moment (Stop, client
    # disconnect); the caller persists the chat from a finally-block, so
    # the shared result must already carry the session coordinates, the
    # cursor and the partial text mid-stream. Losing them made every next
    # message open a brand-new chat.
    appmod, c, *_ = web
    engine = _FakeNativeChatEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    monkeypatch.setattr(appmod.requests, "get",
                        lambda url, headers=None, stream=False, timeout=None:
                        _FakeStreamResp(_native_lines("Часть")))
    result = {"text": "", "reasoning": "", "tools": [], "native": None, "error": None}
    gen = appmod._native_agent_run(appmod.get_client(), "Вопрос", {},
                                   "Europe/Moscow", result=result)
    for raw in gen:
        if "Часть" in raw:
            break
    gen.close()
    assert result["text"] == "Часть"
    assert result["native"]["session_id"] == _NATIVE_SESSION_ID
    assert result["native"]["last_event_id"] == "41"


def test_native_agent_imported_chat_drains_backlog_then_continues(web, monkeypatch):
    appmod, c, *_ = web
    engine = _FakeNativeChatEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    appmod._save_chat(_NATIVE_SESSION_ID, title="Импорт",
                      messages=[{"role": "user", "text": "Раньше"}],
                      mode="agent", modality="text", eval_id=_NATIVE_SESSION_ID,
                      source="arena", agent_backend="arena",
                      native={"backend": "arena", "session_id": _NATIVE_SESSION_ID,
                              "trigger_address": _NATIVE_SESSION_ID,
                              "last_event_id": None, "needs_drain": True})
    responses = [
        _FakeStreamResp(["id: 10", 'data: {"type": "text-delta", "delta": "Старый ответ"}', ""]),
        _FakeStreamResp([]),
        _FakeStreamResp(_native_lines("Новый ответ")),
    ]
    monkeypatch.setattr(appmod.requests, "get",
                        lambda url, headers=None, stream=False, timeout=None: responses.pop(0))
    appends = []

    class _AppendResp:
        status_code = 200

        def json(self):
            return {"seq": 3}
    monkeypatch.setattr(appmod.requests, "post",
                        lambda url, headers=None, json=None, timeout=None:
                        (appends.append((url, json)), _AppendResp())[1])

    ev = events(c.post("/api/chat", json={
        "message": "Продолжи", "chat_id": _NATIVE_SESSION_ID, "mode": "agent",
        "modality": "text", "agent_backend": "arena", "timezone": "Europe/Moscow"}))
    assert ev[-1]["type"] == "done" and ev[-1]["text_a"] == "Новый ответ"
    assert not any("Старый" in (e.get("text") or "") for e in ev)
    assert len(appends) == 1
    assert not any(call[0].endswith("create-chat") for call in engine.calls)
    saved = appmod._load_chat(_NATIVE_SESSION_ID)
    assert saved["native"]["needs_drain"] is False
    assert saved["native"]["last_event_id"] == "42"
    assert [m["text"] for m in saved["messages"]] == ["Раньше", "Продолжи", "Новый ответ"]


# ---------- v4.6: chat lock, battle vote, snapshot cursor ----------

def test_started_chat_keeps_mode_modality_and_model(web):
    # After the first message a chat is locked to its stored selection:
    # a follow-up asking for another mode/model continues the very same
    # Arena conversation with the original parameters instead.
    appmod, c, _, use, sent = web
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    use(FakeResp(['a0:"First"']))
    ev = events(c.post("/api/chat", json={
        "message": "hi", "mode": "direct", "modality": "text", "model_id": "m1"}))
    chat_id = ev[0]["chat_id"]
    eval_id = appmod._load_chat(chat_id)["eval_id"]
    use(FakeResp(['a0:"Second"']))
    ev = events(c.post("/api/chat", json={
        "message": "again", "chat_id": chat_id, "mode": "battle",
        "modality": "image", "model_id": "m2"}))
    assert ev[0]["mode"] == "direct" and ev[-1]["text_a"] == "Second"
    assert sent[-1][0].endswith(f"/post-to-evaluation/{eval_id}")
    assert sent[-1][1]["modelAId"] == "m1"
    saved = appmod._load_chat(chat_id)
    assert saved["mode"] == "direct" and saved["modality"] == "text"
    assert saved["model_a"] == "m1" and saved["eval_id"] == eval_id
    assert [m["text"] for m in saved["messages"] if m["role"] == "user"] == ["hi", "again"]


class _FakeVoteEngine(_FakeNativeChatEngine):
    def __init__(self):
        super().__init__()
        self.votes = []

    def pairwise_vote(self, args, timeout=45):
        self.votes.append(args)
        return {"ok": True, "error": None, "trace": [],
                "result": {"success": True, "error": None,
                           "modelAId": "mid-a", "modelBId": "mid-b", "arenaId": "arena-1",
                           "revealed": [{"id": "mid-a", "name": "Alpha Model"},
                                        {"id": "mid-b", "name": "Beta Model"}]}}


_BATTLE_CHAT_ID = "55555555-5555-4555-8555-555555555555"
_BATTLE_EVAL_ID = "66666666-6666-4666-8666-666666666666"


def _save_battle_chat(appmod, with_ids=True):
    message = {"role": "assistant", "text": "Ответ A", "text_b": "Ответ B",
               "names": {"a": None, "b": None}}
    if with_ids:
        message["arena_message_ids"] = {"a": "msg-a", "b": "msg-b"}
    appmod._save_chat(_BATTLE_CHAT_ID, title="Бой", mode="battle", modality="text",
                      eval_id=_BATTLE_EVAL_ID,
                      messages=[{"role": "user", "text": "Вопрос"}, message])


def test_battle_vote_reveals_models_and_persists(web, monkeypatch):
    appmod, c, *_ = web
    engine = _FakeVoteEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    _save_battle_chat(appmod)
    # The action's argument list carries the arena model id of each lane next
    # to the message ids (as the website's own vote request does); a Battle
    # chat does not store them locally before the reveal, so they are read
    # from the evaluation session.
    monkeypatch.setattr(appmod, "_arena_get_json", lambda path, timeout=30: (
        {"messages": [
            {"id": "msg-a", "role": "assistant", "participantPosition": "a",
             "parentMessageIds": ["u1"], "createdAt": "2026-01-01T00:00:01Z",
             "content": "A", "modelId": "lane-model-a"},
            {"id": "msg-b", "role": "assistant", "participantPosition": "b",
             "parentMessageIds": ["u1"], "createdAt": "2026-01-01T00:00:02Z",
             "content": "B", "modelId": "lane-model-b"},
        ]}, None, 200))
    r = c.post(f"/api/chats/{_BATTLE_CHAT_ID}/vote", json={
        "value": "model_a", "pair_index": 0, "message_a_id": "msg-a", "message_b_id": "msg-b"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] and body["vote"] == "model_a"
    assert body["names"] == {"a": "Alpha Model", "b": "Beta Model"}
    assert body["model_a"] == "mid-a" and body["model_b"] == "mid-b"
    assert engine.votes == [{"evaluationSessionId": _BATTLE_EVAL_ID,
                             "messageAId": "msg-a", "messageBId": "msg-b",
                             "modelAId": "lane-model-a", "modelBId": "lane-model-b",
                             "value": "model_a"}]
    saved = appmod._load_chat(_BATTLE_CHAT_ID)
    assert saved["messages"][1]["vote"] == "model_a"
    assert saved["messages"][1]["names"] == {"a": "Alpha Model", "b": "Beta Model"}
    assert saved["messages"][1]["arena_model_ids"] == {"a": "mid-a", "b": "mid-b"}
    assert saved["model_a"] == "mid-a" and saved["model_b"] == "mid-b"
    again = c.post(f"/api/chats/{_BATTLE_CHAT_ID}/vote", json={"value": "tie", "pair_index": 0})
    assert again.status_code == 409
    assert len(engine.votes) == 1


def test_battle_vote_still_submits_without_lane_model_ids(web, monkeypatch):
    """An unreachable session must not stop the vote: ids simply stay out."""
    appmod, c, *_ = web
    engine = _FakeVoteEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    _save_battle_chat(appmod)
    monkeypatch.setattr(appmod, "_arena_get_json",
                        lambda path, timeout=30: (None, "arena.ai is offline", 0))
    r = c.post(f"/api/chats/{_BATTLE_CHAT_ID}/vote", json={
        "value": "model_b", "pair_index": 0, "message_a_id": "msg-a", "message_b_id": "msg-b"})
    assert r.status_code == 200
    assert engine.votes == [{"evaluationSessionId": _BATTLE_EVAL_ID,
                             "messageAId": "msg-a", "messageBId": "msg-b",
                             "value": "model_b"}]


def test_battle_vote_resolves_message_ids_from_session(web, monkeypatch):
    appmod, c, *_ = web
    engine = _FakeVoteEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    _save_battle_chat(appmod, with_ids=False)

    def fake_get(path, timeout=30):
        assert _BATTLE_EVAL_ID in path
        return {"messages": [
            {"id": "u1", "role": "user", "content": "Q", "createdAt": "2026-01-01T00:00:00Z"},
            {"id": "srv-b", "role": "assistant", "participantPosition": "b",
             "parentMessageIds": ["u1"], "createdAt": "2026-01-01T00:00:02Z", "content": "B"},
            {"id": "srv-a", "role": "assistant", "participantPosition": "a",
             "parentMessageIds": ["u1"], "createdAt": "2026-01-01T00:00:01Z", "content": "A"},
        ]}, None, 200

    monkeypatch.setattr(appmod, "_arena_get_json", fake_get)
    r = c.post(f"/api/chats/{_BATTLE_CHAT_ID}/vote", json={"value": "tie", "pair_index": 0})
    assert r.status_code == 200
    assert engine.votes[0]["messageAId"] == "srv-a"
    assert engine.votes[0]["messageBId"] == "srv-b"
    saved = appmod._load_chat(_BATTLE_CHAT_ID)
    assert saved["messages"][1]["arena_message_ids"] == {"a": "srv-a", "b": "srv-b"}
    assert saved["messages"][1]["vote"] == "tie"


def test_battle_vote_rejects_bad_requests(web):
    appmod, c, *_ = web
    _save_battle_chat(appmod)
    bad_value = c.post(f"/api/chats/{_BATTLE_CHAT_ID}/vote", json={"value": "c"})
    assert bad_value.status_code == 400
    # Without the desktop engine the vote cannot be cast honestly.
    no_engine = c.post(f"/api/chats/{_BATTLE_CHAT_ID}/vote", json={"value": "model_a", "pair_index": 0})
    assert no_engine.status_code == 503
    direct_id = "77777777-7777-4777-8777-777777777777"
    appmod._save_chat(direct_id, title="D", mode="direct", modality="text", eval_id=_BATTLE_EVAL_ID,
                      messages=[{"role": "user", "text": "Q"},
                                {"role": "assistant", "text": "A", "text_b": "", "names": {"a": "M", "b": None}}])
    wrong_mode = c.post(f"/api/chats/{direct_id}/vote", json={"value": "model_a"})
    assert wrong_mode.status_code == 400


def test_native_agent_resume_uses_session_snapshot_cursor(web, monkeypatch):
    # Old/imported session with no stored cursor: the snapshot's
    # lastEventId lets the turn subscribe at the head directly — no
    # backlog draining cycles at all.
    appmod, c, *_ = web
    engine = _FakeNativeChatEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    monkeypatch.setattr(appmod, "_arena_get_json",
                        lambda path, timeout=30: ({"messages": [], "lastEventId": "500"}, None, 200))
    appmod._save_chat(_NATIVE_SESSION_ID, title="Старый",
                      messages=[{"role": "user", "text": "Раньше"}],
                      mode="agent", modality="text", eval_id=_NATIVE_SESSION_ID,
                      agent_backend="arena",
                      native={"backend": "arena", "session_id": _NATIVE_SESSION_ID,
                              "trigger_address": _NATIVE_SESSION_ID,
                              "last_event_id": None, "needs_drain": True})
    seen_headers = []

    def fake_get(url, headers=None, stream=False, timeout=None):
        seen_headers.append(headers or {})
        return _FakeStreamResp(_native_lines("Продолжили"))
    monkeypatch.setattr(appmod.requests, "get", fake_get)

    class _AppendResp:
        status_code = 200

        def json(self):
            return {"seq": 9}
    monkeypatch.setattr(appmod.requests, "post",
                        lambda url, headers=None, json=None, timeout=None: _AppendResp())

    ev = events(c.post("/api/chat", json={
        "message": "Дальше", "chat_id": _NATIVE_SESSION_ID, "mode": "agent",
        "modality": "text", "agent_backend": "arena", "timezone": "Europe/Moscow"}))
    assert ev[-1]["type"] == "done" and ev[-1]["text_a"] == "Продолжили"
    assert len(seen_headers) == 1
    assert seen_headers[0].get("Last-Event-ID") == "500"
    saved = appmod._load_chat(_NATIVE_SESSION_ID)
    assert saved["native"]["needs_drain"] is False
    assert saved["native"]["last_event_id"] == "42"


def test_iter_records_idle_bounds_a_silent_stream(web):
    appmod, *_ = web

    class _SlowResp:
        status_code = 200
        headers = {}

        def iter_lines(self, decode_unicode=False):
            yield 'data: {"type": "text-delta", "delta": "x"}'
            yield ""
            time.sleep(3)
            yield 'data: {"type": "trigger:turn-complete"}'
            yield ""

        def close(self):
            pass

    started = time.monotonic()
    records = list(appmod._iter_records_idle(_SlowResp(), 0.3))
    assert len(records) == 1
    assert time.monotonic() - started < 2.0


class HangingResp:
    """Stream that delivers its lines, then never closes (half-open)."""

    status_code = 200
    headers = {}
    error = None

    def __init__(self, lines, gate):
        self._lines = list(lines)
        self._gate = gate
        self._text = ""

    def iter_text(self):
        for line in self._lines:
            yield line + "\n"
        self._gate.wait(timeout=30)
        yield 'a0:"too late"\n'

    @property
    def text(self):
        return self._text


def test_stream_ends_on_finish_record_without_waiting_for_close(web):
    import threading as _threading
    appmod, c, _, use, _sent = web
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    gate = _threading.Event()
    use(HangingResp(['a0:"Hello"', 'ad:{"finishReason":"stop"}'], gate))
    result = {}

    def run():
        with appmod.app.test_client() as client:
            result["ev"] = events(client.post(
                "/api/chat", json={"message": "hi", "mode": "direct", "modality": "text",
                                   "model_id": "m1", "tools": False}))

    thread = _threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout=10)
    try:
        assert not thread.is_alive(), "generation hung on a half-open stream"
        assert result["ev"][-1]["type"] == "done"
        assert result["ev"][-1]["text_a"] == "Hello"
    finally:
        gate.set()
        thread.join(timeout=5)


def test_agent_empty_final_round_leaves_explaining_text(web, monkeypatch):
    appmod, c, cfg, use, _sent = web
    cfg["permission_mode"] = "bypassPermissions"
    appmod._ui_mode = "agent"
    monkeypatch.setattr(appmod, "_wait_for", lambda check, seconds: ())
    # The empty round is auto-retried twice, then the explaining text remains.
    use(FakeResp([_tool_line('<tool name="ls"><path>.</path></tool>')]),
        FakeResp(['ad:{"finishReason":"stop"}']),
        FakeResp(['ad:{"finishReason":"stop"}']),
        FakeResp(['ad:{"finishReason":"stop"}']))
    ev = events(c.post("/api/chat", json={"message": "look around"}))
    done = ev[-1]
    assert done["type"] == "done"
    assert "finished without a final message" in done["text_a"]
    saved = appmod._load_chat(ev[0]["chat_id"])
    assert "finished without a final message" in saved["messages"][-1]["text"]


def test_invoke_style_tool_calls_are_parsed_and_stripped():
    text = ('Working.\n<function_calls><invoke name="write_file">'
            '<parameter name="path">a.txt</parameter>'
            '<parameter name="content">hi</parameter></invoke></function_calls>\nDone.')
    calls = agent.parse_tool_calls(text)
    assert calls == [{"name": "write_file", "params": {"path": "a.txt", "content": "hi"}}]
    assert agent.strip_tool_calls(text) == "Working.\n\nDone."


class _FakeDownload:
    def __init__(self, content=b""):
        self.content = content

    def raise_for_status(self):
        pass


def _bridge_events(gen):
    events, value = [], None
    while True:
        try:
            chunk = next(gen)
        except StopIteration as stop:
            value = stop.value
            break
        if chunk.startswith("data: "):
            events.append(json.loads(chunk[6:]))
    return events, value


def test_native_file_bridge_downloads_and_dedupes(web, monkeypatch, tmp_path):
    appmod, _c, cfg, _use, _sent = web
    cfg["permission_mode"] = "bypassPermissions"
    cfg["workspace_dir"] = str(tmp_path / "picked")
    monkeypatch.setattr(appmod.requests, "get", lambda url, timeout=None: _FakeDownload(b"print('hi')\n"))
    state = {}
    files = [{"url": "https://example.test/snake.py", "title": "snake.py", "kind": "file"}]
    ev, written = _bridge_events(appmod._native_file_bridge(files, state))
    assert written == ["snake.py"]
    assert (tmp_path / "picked" / "snake.py").read_bytes() == b"print('hi')\n"
    assert [e for e in ev if e["type"] == "files_written"][0]["written"] == ["snake.py"]
    assert state["synced_files"]["snake.py"]
    # Same content next turn: nothing is written again.
    _ev2, written2 = _bridge_events(appmod._native_file_bridge(files, state))
    assert written2 == []


def test_native_file_bridge_respects_plan_and_sanitizes_names(web, monkeypatch, tmp_path):
    appmod, _c, cfg, _use, _sent = web
    cfg["workspace_dir"] = str(tmp_path / "picked")
    monkeypatch.setattr(appmod.requests, "get", lambda url, timeout=None: _FakeDownload(b"x"))
    files = [{"url": "https://example.test/evil", "title": "../../evil.txt", "kind": "file"}]
    cfg["permission_mode"] = "plan"
    plan_state = {}
    _ev, written = _bridge_events(appmod._native_file_bridge(files, plan_state))
    assert written == [] and not (tmp_path / "picked").exists()
    cfg["permission_mode"] = "bypassPermissions"
    ok_state = {}
    _ev2, written2 = _bridge_events(appmod._native_file_bridge(files, ok_state))
    assert written2 == ["evil.txt"]
    assert (tmp_path / "picked" / "evil.txt").read_bytes() == b"x"
    assert not (tmp_path.parent / "evil.txt").exists()


def test_native_file_bridge_without_folder_only_notifies(web, monkeypatch):
    appmod, _c, cfg, _use, _sent = web
    cfg.pop("workspace_dir", None)
    monkeypatch.setattr(appmod.requests, "get",
                        lambda url, timeout=None: (_ for _ in ()).throw(AssertionError("must not download")))
    ev, written = _bridge_events(appmod._native_file_bridge(
        [{"url": "https://example.test/a.txt", "title": "a.txt", "kind": "file"}], {}))
    assert written == []
    assert any("Choose a folder" in (e.get("text") or "") for e in ev)


def test_tool_loop_warns_instead_of_stopping_on_repeats(web):
    appmod, c, cfg, use, sent = web
    cfg["permission_mode"] = "bypassPermissions"
    appmod._ui_mode = "agent"
    ls = _tool_line('<tool name="ls"><path>.</path></tool>')
    # 4 identical calls (the 4th is blocked, not run), then the model wraps up:
    # the task must NOT end on the repeat (v5.1 soft anti-loop).
    use(FakeResp([ls]), FakeResp([ls]), FakeResp([ls]), FakeResp([ls]),
        FakeResp([_tool_line("Understood, wrapping up.")]))
    ev = events(c.post("/api/chat", json={"message": "keep listing"}))
    results = [e for e in ev if e["type"] == "tool_result"]
    assert len(results) == 4
    assert results[-1]["status"] == "blocked: repeated call"
    assert "was NOT run" in results[-1]["output"]
    assert not any("kept repeating" in (e.get("text") or "") for e in ev if e["type"] == "notice")
    # the warning was fed back to the model as the tool result
    assert "was NOT run" in sent[-1][1]["userMessage"]["content"]
    assert ev[-1]["type"] == "done" and "wrapping up" in ev[-1]["text_a"]


def test_empty_reply_explains_context_limit(web, monkeypatch):
    appmod, c, _cfg, use, _sent = web
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    monkeypatch.setattr(appmod, "_wait_for", lambda check, seconds: ())
    # Empty replies are auto-retried twice (v5.1) before giving up.
    use(FakeResp(['ad:{"finishReason":"stop"}']),
        FakeResp(['ad:{"finishReason":"stop"}']),
        FakeResp(['ad:{"finishReason":"stop"}']))
    ev = events(c.post("/api/chat", json={"message": "continue", "mode": "direct",
                                          "modality": "text", "model_id": "m1", "tools": False}))
    assert len([e for e in ev if e["type"] == "auto_retry"]) == 2
    assert ev[-1]["type"] == "done" and ev[-1]["text_a"] == ""
    assert any("empty reply" in (e.get("text") or "") for e in ev if e["type"] == "notice")


def test_long_outputs_offload_to_artifacts(tmp_path):
    root = tmp_path / "ws"
    artifacts = root / agent.ARTIFACTS_DIR
    big = "x" * 5000
    msg = agent.format_results([({"name": "run_cmd", "params": {"cmd": "big"}}, "ok", big)],
                                artifact_dir=artifacts)
    assert len(msg) < 1200
    assert "x" * 1000 not in msg
    assert ".arena-artifacts/run_cmd-" in msg
    saved = list(artifacts.iterdir())
    assert len(saved) == 1 and saved[0].read_text() == big
    # Short outputs still travel inline, untouched.
    small = agent.format_results([({"name": "ls", "params": {"path": "."}}, "ok", "a/")],
                                 artifact_dir=artifacts)
    assert "a/" in small and len(list(artifacts.iterdir())) == 1


def test_trim_output_collapses_repeats_and_ansi():
    noisy = "\x1b[31merr\x1b[0m\n" + "same\n" * 50 + "tail"
    out = agent.trim_output(noisy)
    assert "\x1b" not in out and "err" in out and "tail" in out
    assert out.count("same") <= 3 and "same line x" in out


def test_read_file_ranges_and_large_file_hint(tmp_path):
    tools = agent.LocalTools(tmp_path)
    f = tmp_path / "a.txt"
    f.write_text("\n".join(f"line{i}" for i in range(1, 101)))
    ok, out = tools.run({"name": "read_file",
                         "params": {"path": "a.txt", "start_line": "10", "end_line": "12"}})
    assert ok and out.startswith("[lines 10-12 of 100]") and "line11" in out and "line13" not in out
    big = tmp_path / "big.txt"
    big.write_text("y" * 9000)
    ok2, out2 = tools.run({"name": "read_file", "params": {"path": "big.txt"}})
    assert ok2 and len(out2) < 6500 and "start_line" in out2


class _StubConnectors:
    def ensure_started(self, timeout=30):
        return {"srv_tool": {"server": "srv", "input_schema": {}}}

    def guide(self, tools):
        return "MCPGUIDE-TEXT"


def test_mcp_guide_not_resent_when_unchanged(web, monkeypatch):
    import hashlib as _hashlib
    appmod, c, cfg, use, sent = web
    cfg["permission_mode"] = "bypassPermissions"
    monkeypatch.setattr(appmod, "CONNECTORS", _StubConnectors())
    appmod._ui_mode = "agent"
    cid = "33333333-3333-7333-8333-333333333333"
    # The turn guide is the connector guide plus the Desktop-connectors
    # status note; the stored hash covers both halves.
    note = "\n" + appmod.DESKTOP_CONNECTORS.prompt_status_note(xml_syntax=True)
    digest = _hashlib.sha1(("MCPGUIDE-TEXT" + note).encode("utf-8")).hexdigest()[:12]
    appmod._save_chat(cid, title="t", messages=[{"role": "user", "text": "hi"},
                                                {"role": "assistant", "text": "hi"}],
                      mode="agent", modality="text", model_a="m1",
                      eval_id="11111111-1111-7111-8111-111111111111",
                      tools_guide=True, agent_backend="local", mcp_guide_hash=digest)
    use(FakeResp(['a0:"done"']))
    events(c.post("/api/chat", json={"message": "next", "chat_id": cid}))
    assert "MCPGUIDE-TEXT" not in sent[0][1]["userMessage"]["content"]
    # A changed guide (hash mismatch) is sent again.
    appmod._save_chat(cid, title="t", messages=[{"role": "user", "text": "hi"},
                                                {"role": "assistant", "text": "hi"}],
                      mode="agent", modality="text", model_a="m1",
                      eval_id="11111111-1111-7111-8111-111111111111",
                      tools_guide=True, agent_backend="local", mcp_guide_hash="stale")
    use(FakeResp(['a0:"done"']))
    events(c.post("/api/chat", json={"message": "next", "chat_id": cid}))
    assert "MCPGUIDE-TEXT" in sent[-1][1]["userMessage"]["content"]


def test_long_chat_warns_once_when_crossing_limit(web):
    appmod, c, _cfg, use, _sent = web
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    cid = "44444444-4444-7444-8444-444444444444"
    appmod._save_chat(cid, title="t",
                      messages=[{"role": "user", "text": "q"},
                                {"role": "assistant", "text": "z" * 79_500}],
                      mode="direct", modality="text", model_a="m1",
                      eval_id="22222222-2222-7222-8222-222222222222")
    use(FakeResp(["a0:" + json.dumps("w" * 1000)]))
    ev = events(c.post("/api/chat", json={"message": "next", "chat_id": cid,
                                          "mode": "direct", "modality": "text",
                                          "model_id": "m1", "tools": False}))
    assert any("getting long" in (e.get("text") or "") for e in ev if e["type"] == "notice")


def test_memory_sent_once_per_session_and_on_change(web, monkeypatch, tmp_path):
    appmod, c, cfg, use, sent = web
    ws = tmp_path / "proj"; ws.mkdir()
    (ws / "MEMORY.md").write_text("- PROJECT-FACT-42: DB is Postgres\n", encoding="utf-8")
    gmem = tmp_path / "gmem.md"
    gmem.write_text("- GLOBAL-FACT-7: short answers\n", encoding="utf-8")
    monkeypatch.setattr(appmod, "GLOBAL_MEMORY_FILE", gmem)
    cfg["workspace_dir"] = str(ws)
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    use(FakeResp(['a0:"ok"']))
    ev = events(c.post("/api/chat", json={"message": "hello", "mode": "direct",
                                          "modality": "text", "model_id": "m1", "tools": False}))
    first = sent[-1][1]["userMessage"]["content"]
    assert "PROJECT-FACT-42" in first and "GLOBAL-FACT-7" in first
    cid = next(e["chat_id"] for e in ev if e.get("chat_id"))
    # Same Arena session: memory is not resent.
    use(FakeResp(['a0:"ok2"']))
    events(c.post("/api/chat", json={"message": "again", "chat_id": cid, "mode": "direct",
                                     "modality": "text", "model_id": "m1", "tools": False}))
    assert "PROJECT-FACT-42" not in sent[-1][1]["userMessage"]["content"]
    # Edited memory: sent again with the new text.
    (ws / "MEMORY.md").write_text("- PROJECT-FACT-43: now SQLite\n", encoding="utf-8")
    use(FakeResp(['a0:"ok3"']))
    events(c.post("/api/chat", json={"message": "third", "chat_id": cid, "mode": "direct",
                                     "modality": "text", "model_id": "m1", "tools": False}))
    assert "PROJECT-FACT-43" in sent[-1][1]["userMessage"]["content"]


def test_compact_arms_digest_and_next_send_uses_it(web, monkeypatch, tmp_path):
    appmod, c, cfg, use, sent = web
    monkeypatch.setattr(appmod, "GLOBAL_MEMORY_FILE", tmp_path / "none.md")
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    cid = "55555555-5555-7555-8555-555555555555"
    msgs = [{"role": "user", "text": "Build a landing page for a bakery"},
            {"role": "assistant", "text": "Created index.html with hero section",
             "tools": [{"tool": "write_file", "summary": "Write file index.html"}]},
            {"role": "user", "text": "Add a dark theme toggle"},
            {"role": "assistant", "text": "Dark theme added via CSS variables"}]
    appmod._save_chat(cid, title="Bakery landing", messages=msgs, mode="direct",
                      modality="text", model_a="m1",
                      eval_id="66666666-6666-7666-8666-666666666666")
    r = c.post(f"/api/chats/{cid}/compact", json={})
    assert r.status_code == 200
    saved = appmod._load_chat(cid)
    assert saved["eval_id"] is None
    digest = saved["pending_digest"] or ""
    assert 0 < len(digest) <= 6000
    assert "landing page for a bakery" in digest and "index.html" in digest
    assert saved["messages"][-1].get("compact") is True
    # Next send: fresh session seeded with the digest; digest then consumed.
    use(FakeResp(['a0:"continued"']))
    events(c.post("/api/chat", json={"message": "Now add a footer", "chat_id": cid,
                                     "mode": "direct", "modality": "text",
                                     "model_id": "m1", "tools": False}))
    content = sent[-1][1]["userMessage"]["content"]
    assert "continued conversation" in content and "dark theme" in content.lower()
    assert content.rstrip().endswith("Now add a footer")
    assert not (appmod._load_chat(cid).get("pending_digest") or "")


def test_compact_appends_digest_to_workspace_memory(web, monkeypatch, tmp_path):
    appmod, c, cfg, use, sent = web
    ws = tmp_path / "proj2"; ws.mkdir()
    cfg["workspace_dir"] = str(ws)
    monkeypatch.setattr(appmod, "GLOBAL_MEMORY_FILE", tmp_path / "none.md")
    cid = "77777777-7777-7777-8777-777777777777"
    appmod._save_chat(cid, title="Big refactor",
                      messages=[{"role": "user", "text": "Refactor the parser module"},
                                {"role": "assistant", "text": "x" * 9000}],
                      mode="direct", modality="text", model_a="m1",
                      eval_id="88888888-8888-7888-8888-888888888888")
    r = c.post(f"/api/chats/{cid}/compact", json={})
    assert r.status_code == 200 and r.get_json()["memory_saved"] is True
    mem = (ws / "MEMORY.md").read_text(encoding="utf-8")
    assert "Session digest" in mem and "Big refactor" in mem and "parser module" in mem
    # The context meter restarts at the digest, not the 9k of old history.
    saved = appmod._load_chat(cid)
    assert appmod._history_chars(saved["messages"]) < 7000


def test_compact_guards_and_memory_endpoints(web, monkeypatch, tmp_path):
    appmod, c, cfg, use, sent = web
    monkeypatch.setattr(appmod, "GLOBAL_MEMORY_FILE", tmp_path / "mem" / "memory.md")
    cid = "99999999-9999-7999-8999-999999999999"
    appmod._save_chat(cid, title="t", messages=[{"role": "user", "text": "hi"}],
                      mode="direct", modality="text", model_a="m1")
    assert c.post(f"/api/chats/{cid}/compact", json={}).status_code == 400
    r = c.post("/api/memory", json={"global": "- be brief", "enabled": True})
    assert r.status_code == 200
    got = c.get("/api/memory").get_json()
    assert got["global"] == "- be brief" and got["enabled"] is True
    # Disabled memory is never injected.
    c.post("/api/memory", json={"enabled": False})
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    use(FakeResp(['a0:"ok"']))
    events(c.post("/api/chat", json={"message": "hello", "mode": "direct",
                                     "modality": "text", "model_id": "m1", "tools": False}))
    assert "be brief" not in sent[-1][1]["userMessage"]["content"]


def _delegate_parent(web, tmp_path, monkeypatch):
    """A local-agent parent chat ready to receive a delegated turn."""
    appmod, c, cfg, use, sent = web
    ws = tmp_path / "ws"; ws.mkdir(exist_ok=True)
    cfg["workspace_dir"] = str(ws)
    cfg["permission_mode"] = "bypassPermissions"
    monkeypatch.setattr(appmod, "GLOBAL_MEMORY_FILE", tmp_path / "none.md")
    appmod._ui_mode, appmod._ui_modality = "agent", "text"
    cid = "aaaaaaaa-aaaa-7aaa-8aaa-aaaaaaaaaaaa"
    appmod._save_chat(cid, title="Parent",
                      messages=[{"role": "user", "text": "hi"}, {"role": "assistant", "text": "hi"}],
                      mode="agent", modality="text", model_a="m1",
                      eval_id="bbbbbbbb-bbbb-7bbb-8bbb-bbbbbbbbbbbb",
                      tools_guide=True, agent_backend="local", delegate_guide=True)
    return appmod, c, cfg, use, sent, cid, ws


def test_subagent_delegation_flow(web, monkeypatch, tmp_path):
    appmod, c, cfg, use, sent, cid, ws = _delegate_parent(web, tmp_path, monkeypatch)
    delegate = ('<tool name="delegate_task"><task>Inspect the project layout</task>'
                '<mode>research</mode><model>m2</model></tool>')
    use(FakeResp(["a0:" + json.dumps(delegate)]),
        FakeResp(['a0:"Summary: two files, entry at main.py:1"']),
        FakeResp(['a0:"Parent final answer"']))
    ev = events(c.post("/api/chat", json={"message": "delegate please", "chat_id": cid}))
    assert len(sent) == 3
    child_body = sent[1][1]
    assert child_body.get("modelAId") == "m2"  # the parent picked the model
    assert "sub-agent" in child_body["userMessage"]["content"]
    assert "Inspect the project layout" in child_body["userMessage"]["content"]
    # Only the child's summary travels back into the parent conversation.
    assert "Summary: two files" in sent[2][1]["userMessage"]["content"]
    # The child is a real chat nested under the parent.
    parent = appmod._load_chat(cid)
    step = next(t for m in parent["messages"] for t in (m.get("tools") or [])
                if t.get("tool") == "delegate_task")
    child = appmod._load_chat(step["child_id"])
    assert child["parent_id"] == cid and child["mode"] == "direct"
    listed = {c0["id"]: c0 for c0 in c.get("/api/chats").get_json()}
    assert step["child_id"] not in listed
    assert listed[cid]["children"][0]["id"] == step["child_id"]
    assert any(e.get("type") == "subagent" and e.get("status") == "done" for e in ev)


def test_subagent_research_is_read_only_and_cannot_delegate(web, monkeypatch, tmp_path):
    appmod, c, cfg, use, sent, cid, ws = _delegate_parent(web, tmp_path, monkeypatch)
    delegate = '<tool name="delegate_task"><task>Try to write and delegate</task></tool>'
    child_try = ('<tool name="write_file"><path>pwned.txt</path><content>x</content></tool>'
                 '<tool name="delegate_task"><task>nested</task></tool>')
    use(FakeResp(["a0:" + json.dumps(delegate)]),
        FakeResp(["a0:" + json.dumps(child_try)]),
        FakeResp(['a0:"Child summary"']),
        FakeResp(['a0:"Parent done"']))
    events(c.post("/api/chat", json={"message": "go", "chat_id": cid}))
    assert not (ws / "pwned.txt").exists()
    child_followup = sent[2][1]["userMessage"]["content"]
    assert "read-only" in child_followup
    assert "not available inside a sub-agent" in child_followup


def test_update_check_compares_versions(web, monkeypatch):
    appmod, c, cfg, use, sent = web
    class _R:
        status_code = 200
        def __init__(self, tag):
            self._tag = tag
        def json(self):
            return {"tag_name": self._tag, "html_url": "https://example.invalid/rel"}
    appmod._update_cache.update(t=0.0, data=None)
    monkeypatch.setattr(appmod.requests, "get", lambda *a, **k: _R("v9.9.9"))
    got = c.get("/api/update-check?force=1").get_json()
    assert got["update"] is True and got["latest"] == "9.9.9"
    monkeypatch.setattr(appmod.requests, "get", lambda *a, **k: _R("v0.0.1"))
    got = c.get("/api/update-check?force=1").get_json()
    assert got["update"] is False


def test_settings_export_import_roundtrip(web, monkeypatch, tmp_path):
    appmod, c, cfg, use, sent = web
    monkeypatch.setattr(appmod, "GLOBAL_MEMORY_FILE", tmp_path / "mem" / "memory.md")
    c.post("/api/memory", json={"global": "- fact A", "enabled": True})
    bundle = c.get("/api/settings/export").get_json()
    assert bundle["app"] == "Arena Desktop" and bundle["memory_global"] == "- fact A"
    assert "cookie" not in json.dumps(bundle).lower()
    c.post("/api/memory", json={"global": "- fact B"})
    r = c.post("/api/settings/import", json=bundle)
    assert r.status_code == 200
    assert c.get("/api/memory").get_json()["global"] == "- fact A"
    backups = list((tmp_path / "backups").glob("settings-*.json"))
    assert len(backups) == 1
    assert c.post("/api/settings/import", json={"app": "Other"}).status_code == 400


def test_diagnostics_redacts_url_queries(web, tmp_path):
    appmod, c, cfg, use, sent = web
    (tmp_path / "desktop.log").write_text(
        "2026 INFO fetch https://arena.ai/api/chat?token=SECRET1 ok\n", encoding="utf-8")
    text = c.get("/api/diagnostics").get_json()["text"]
    assert "SECRET1" not in text and "arena.ai/api/chat" in text
    assert appmod.APP_VERSION in text


def test_portable_config_dir(tmp_path, monkeypatch):
    import sys as _sys
    from arena import config as cfgmod
    exe_dir = tmp_path / "app"; exe_dir.mkdir()
    (exe_dir / "portable.txt").write_text("", encoding="utf-8")
    monkeypatch.setattr(_sys, "frozen", True, raising=False)
    monkeypatch.setattr(_sys, "executable", str(exe_dir / "Arena-Desktop.exe"))
    assert cfgmod._config_dir() == exe_dir / "data"
    monkeypatch.setattr(_sys, "frozen", False, raising=False)
    assert cfgmod._config_dir().name == ".arena-personal"


def test_ask_user_pauses_and_returns_answer(web, monkeypatch, tmp_path):
    import threading as _threading
    import time as _time
    appmod, c, cfg, use, sent, cid, ws = _delegate_parent(web, tmp_path, monkeypatch)
    ask = ('<tool name="ask_user"><question>Which database?</question>'
           '<option1>SQLite</option1><option2>PostgreSQL</option2></tool>')
    use(FakeResp(["a0:" + json.dumps(ask)]), FakeResp(['a0:"Final answer"']))
    result = {}

    def run():
        client2 = appmod.app.test_client()
        result["events"] = events(client2.post("/api/chat", json={
            "message": "ask me", "chat_id": cid}))

    thread = _threading.Thread(target=run, daemon=True)
    thread.start()
    pending = []
    for _ in range(100):
        pending = c.get("/api/questions").get_json()
        if pending:
            break
        _time.sleep(0.1)
    assert pending and pending[0]["question"] == "Which database?"
    assert pending[0]["options"] == ["SQLite", "PostgreSQL"]
    qid = pending[0]["id"]
    assert c.post(f"/api/questions/{qid}", json={"answer": "  "}).status_code == 400
    assert c.post(f"/api/questions/{qid}", json={"answer": "PostgreSQL"}).get_json()["ok"]
    thread.join(timeout=20)
    assert not thread.is_alive()
    assert 'The user answered: "PostgreSQL"' in sent[-1][1]["userMessage"]["content"]
    assert any(e.get("type") == "question" for e in result["events"])
    saved = appmod._load_chat(cid)
    step = next(t for m in saved["messages"] for t in (m.get("tools") or [])
                if t.get("tool") == "ask_user")
    assert step["answer"] == "PostgreSQL" and step["question"] == "Which database?"


def test_ask_user_timeout_proceeds_with_assumption(web, monkeypatch, tmp_path):
    appmod, c, cfg, use, sent, cid, ws = _delegate_parent(web, tmp_path, monkeypatch)
    monkeypatch.setattr(appmod, "QUESTION_TIMEOUT", 2)
    ask = '<tool name="ask_user"><question>Redis or Memcached?</question></tool>'
    use(FakeResp(["a0:" + json.dumps(ask)]), FakeResp(['a0:"Moved on"']))
    ev = events(c.post("/api/chat", json={"message": "ask", "chat_id": cid}))
    assert "did not answer in time" in sent[-1][1]["userMessage"]["content"]
    assert c.get("/api/questions").get_json() == []
    gone = c.post("/api/questions/11111111-1111-7111-8111-111111111111",
                  json={"answer": "Redis"})
    assert gone.status_code == 404


def _answer_question_when(c, predicate, answer, timeout=15):
    import time as _time
    deadline = _time.time() + timeout
    while _time.time() < deadline:
        for q in c.get("/api/questions").get_json():
            if predicate(q):
                res = c.post(f"/api/questions/{q['id']}", json={"answer": answer})
                assert res.status_code == 200, res.get_data(as_text=True)
                return q
        _time.sleep(0.1)
    raise AssertionError("question never appeared")


def test_propose_plan_revise_then_approve(web, monkeypatch, tmp_path):
    import threading as _threading
    appmod, c, cfg, use, sent, cid, ws = _delegate_parent(web, tmp_path, monkeypatch)
    plan1 = ('<tool name="propose_plan"><plan>1. Rewrite everything\n'
             '2. Delete the old code</plan></tool>')
    plan2 = ('<tool name="propose_plan"><plan>1. Small refactor of parser.py\n'
             '2. Run tests</plan></tool>')
    use(FakeResp(["a0:" + json.dumps(plan1)]),
        FakeResp(["a0:" + json.dumps(plan2)]),
        FakeResp(['a0:"Executed"']))
    result = {}

    def run():
        client2 = appmod.app.test_client()
        result["events"] = events(client2.post("/api/chat", json={
            "message": "plan it", "chat_id": cid}))

    thread = _threading.Thread(target=run, daemon=True)
    thread.start()
    q1 = _answer_question_when(
        c, lambda q: q.get("kind") == "plan", "too risky, keep the old code")
    assert "Rewrite everything" in q1["plan"]
    assert q1["options"] == ["Approve plan", "Cancel"]
    _answer_question_when(
        c, lambda q: q.get("kind") == "plan" and "Small refactor" in (q.get("plan") or ""),
        "Approve plan")
    thread.join(timeout=20)
    assert not thread.is_alive()
    contents = " ".join(s_[1]["userMessage"]["content"] for s_ in sent)
    assert "wants changes to the plan" in contents
    assert "approved your plan" in contents
    saved = appmod._load_chat(cid)
    steps = [t for m in saved["messages"] for t in (m.get("tools") or [])
             if t.get("tool") == "propose_plan"]
    assert [t["status"] for t in steps] == ["revise", "approved"]


def test_propose_plan_timeout_blocks_execution(web, monkeypatch, tmp_path):
    appmod, c, cfg, use, sent, cid, ws = _delegate_parent(web, tmp_path, monkeypatch)
    monkeypatch.setattr(appmod, "QUESTION_TIMEOUT", 2)
    plan = '<tool name="propose_plan"><plan>1. Something big</plan></tool>'
    use(FakeResp(["a0:" + json.dumps(plan)]), FakeResp(['a0:"Plan only"']))
    events(c.post("/api/chat", json={"message": "plan", "chat_id": cid}))
    assert "did not review the plan in time" in sent[-1][1]["userMessage"]["content"]


def test_set_todos_emits_event_and_persists(web, monkeypatch, tmp_path):
    appmod, c, cfg, use, sent, cid, ws = _delegate_parent(web, tmp_path, monkeypatch)
    todos = ('<tool name="set_todos"><todos>[x] Read the code\n'
             '[~] Fix the bug\n[ ] Run tests</todos></tool>')
    use(FakeResp(["a0:" + json.dumps(todos)]), FakeResp(['a0:"Done"']))
    ev = events(c.post("/api/chat", json={"message": "fix", "chat_id": cid}))
    todo_events = [e for e in ev if e.get("type") == "todos"]
    assert todo_events and len(todo_events[0]["items"]) == 3
    assert todo_events[0]["items"][0]["status"] == "done"
    assert todo_events[0]["items"][1]["status"] == "doing"
    assert todo_events[0]["chat_id"] == cid
    saved = appmod._load_chat(cid)
    step = next(t for m in saved["messages"] for t in (m.get("tools") or [])
                if t.get("tool") == "set_todos")
    assert step["summary"] == "Checklist: 1/3 done"
    assert step["todos"][2] == {"text": "Run tests", "status": "pending"}


def test_parse_todos_markers_and_agents_md(web, tmp_path):
    appmod = web[0]
    items = appmod._parse_todos("- [x] A\n[>] B\nC plain\n\n[ ] D\n* [~] E")
    assert [i["status"] for i in items] == ["done", "doing", "pending", "pending", "doing"]
    assert [i["text"] for i in items] == ["A", "B", "C plain", "D", "E"]
    (tmp_path / "AGENTS.md").write_text("Always run pytest before finishing.",
                                        encoding="utf-8")
    block, h1 = appmod._memory_block(str(tmp_path))
    assert "Project instructions (AGENTS.md" in block
    assert "pytest" in block
    (tmp_path / "AGENTS.md").write_text("Changed instructions.", encoding="utf-8")
    block, h2 = appmod._memory_block(str(tmp_path))
    assert "Changed instructions" in block and h2 != h1


def test_read_files_batch_and_dedupe(web, monkeypatch, tmp_path):
    appmod, c, cfg, use, sent, cid, ws = _delegate_parent(web, tmp_path, monkeypatch)
    (ws / "a.txt").write_text("hello-a", encoding="utf-8")
    (ws / "b.txt").write_text("hello-b", encoding="utf-8")
    call = '<tool name="read_files"><paths>a.txt\nb.txt</paths></tool>'
    use(FakeResp(["a0:" + json.dumps(call)]),
        FakeResp(["a0:" + json.dumps(call)]),
        FakeResp(['a0:"Read them"']))
    events(c.post("/api/chat", json={"message": "read both twice", "chat_id": cid}))
    bodies = [s_[1]["userMessage"]["content"] for s_ in sent]
    assert "hello-a" in bodies[1] and "hello-b" in bodies[1]
    assert bodies[2].count("unchanged since your last read") == 2


def test_checkpoint_capture_and_undo(web, monkeypatch, tmp_path):
    appmod, c, cfg, use, sent, cid, ws = _delegate_parent(web, tmp_path, monkeypatch)
    cfg["permission_mode"] = "bypassPermissions"
    (ws / "cfg.txt").write_text("original", encoding="utf-8")
    write = ('<tool name="write_file"><path>cfg.txt</path>'
             '<content>changed-by-agent</content></tool>')
    use(FakeResp(["a0:" + json.dumps(write)]), FakeResp(['a0:"Updated"']))
    events(c.post("/api/chat", json={"message": "change cfg", "chat_id": cid}))
    assert (ws / "cfg.txt").read_text(encoding="utf-8") == "changed-by-agent"
    saved = appmod._load_chat(cid)
    reply = [m for m in saved["messages"] if m.get("role") == "assistant"][-1]
    ckid = (reply.get("checkpoints") or {}).get("a")
    assert ckid
    res = c.post(f"/api/checkpoints/{ckid}/restore")
    assert res.get_json()["restored"] == 1
    assert (ws / "cfg.txt").read_text(encoding="utf-8") == "original"


def test_parallel_research_children(web, monkeypatch, tmp_path):
    appmod, c, cfg, use, sent, cid, ws = _delegate_parent(web, tmp_path, monkeypatch)
    two = ('<tool name="delegate_task"><task>Find X</task><mode>research</mode></tool>'
           '<tool name="delegate_task"><task>Find Y</task><mode>research</mode></tool>')
    use(FakeResp(["a0:" + json.dumps(two)]),
        FakeResp(['a0:"Finding one"']),
        FakeResp(['a0:"Finding two"']),
        FakeResp(['a0:"Combined"']))
    ev = events(c.post("/api/chat", json={"message": "research both", "chat_id": cid}))
    started = [e for e in ev if e.get("type") == "subagent" and e.get("status") == "started"]
    assert len(started) == 2
    final_send = sent[-1][1]["userMessage"]["content"]
    assert "Finding one" in final_send and "Finding two" in final_send


def test_fanout_three_models_and_summary(web, monkeypatch, tmp_path):
    appmod, c, cfg, use, sent, cid, ws = _delegate_parent(web, tmp_path, monkeypatch)
    catalog = appmod.sync_models()
    m3 = dict(catalog[-1], id="m3", name="Model Three")
    monkeypatch.setattr(appmod, "sync_models",
                        lambda force=False: [dict(m) for m in [*catalog, m3]])
    fresh = "22222222-2222-7222-8222-222222222222"
    use(FakeResp(['a0:"Answer from M1"']), FakeResp(['a0:"Answer from M2"']),
        FakeResp(['a0:"Answer from M3"']), FakeResp(['a0:"They mostly agree"']))
    ev = events(c.post("/api/chat", json={
        "message": "Explain entropy", "chat_id": fresh, "mode": "direct",
        "modality": "text", "model_id": "m1", "fanout_models": ["m1", "m2", "m3"]}))
    done = [e for e in ev if e.get("type") == "done"][-1]
    for fragment in ("Answer from M1", "Answer from M3", "They mostly agree"):
        assert fragment in done["text_a"]
    saved = appmod._load_chat(fresh)
    steps = [t for m in saved["messages"] for t in (m.get("tools") or [])]
    assert len(steps) == 4  # 3 models + summary child
    child = appmod._load_chat(steps[0]["child_id"])
    assert child["parent_id"] == fresh


def test_search_export_fork(web):
    appmod, c = web[0], web[1]
    cid = "33333333-3333-7333-8333-333333333333"
    appmod._save_chat(cid, title="Needle chat", mode="direct", modality="text",
                      model_a="m1", eval_id="e" * 8,
                      messages=[{"role": "user", "text": "where is the needle"},
                                {"role": "assistant", "text": "In the haystack", "text_b": "",
                                 "names": {"a": "Model One", "b": None}}])
    hits = c.get("/api/search?q=needle").get_json()
    assert hits and hits[0]["chat_id"] == cid and hits[0]["msg_index"] == 0
    md = c.get(f"/api/chats/{cid}/export.md").get_data(as_text=True)
    assert "# Needle chat" in md and "## User" in md and "In the haystack" in md
    fork = c.post(f"/api/chats/{cid}/fork", json={"message_index": 0}).get_json()
    fdata = appmod._load_chat(fork["chat_id"])
    assert len(fdata["messages"]) == 1 and fdata["eval_id"] is None
    assert fdata["title"].endswith("(fork)")
    assert fdata.get("pending_digest")


def test_workspace_snapshot(web, monkeypatch, tmp_path):
    appmod, c, cfg, use, sent, cid, ws = _delegate_parent(web, tmp_path, monkeypatch)
    (ws / "one.py").write_text("print('one')", encoding="utf-8")
    (ws / "pkg").mkdir()
    (ws / "pkg" / "two.py").write_text("print('two')", encoding="utf-8")
    res = c.post("/api/workspace/snapshot",
                 json={"paths": ["one.py", "pkg", "../escape.txt"]}).get_json()
    assert res["files"] == 2
    assert "print('one')" in res["text"] and "pkg/two.py" in res["text"]


def test_automations_crud_due_and_run(web, monkeypatch):
    import time as _time
    appmod, c, cfg, use, sent = web
    bad = c.post("/api/automations", json={
        "name": "X", "prompt": "Y", "schedule": "whenever"})
    assert bad.status_code == 400
    ok = c.post("/api/automations", json={
        "name": "Morning report", "prompt": "Summarize the project",
        "schedule": "daily 09:30", "permission": "plan"}).get_json()
    aid = ok["item"]["id"]
    assert c.get("/api/automations").get_json()["items"]
    assert appmod._automation_due({"enabled": True, "schedule": "daily 00:01", "last_run": 0})
    assert not appmod._automation_due({"enabled": True, "schedule": "every 60m",
                                       "last_run": int(_time.time())})
    assert not appmod._automation_due({"enabled": False, "schedule": "hourly", "last_run": 0})
    use(FakeResp(['a0:"Report: all good"']))
    assert c.post(f"/api/automations/{aid}/run").status_code == 200
    chat = None
    for _ in range(100):
        for item in appmod._list_chats():
            if str(item.get("title") or "").startswith("Auto: Morning"):
                data = appmod._load_chat(item["id"])
                if any(m.get("role") == "assistant" for m in data["messages"]):
                    chat = data
                    break
        if chat:
            break
        _time.sleep(0.1)
    assert chat and "Report: all good" in chat["messages"][-1]["text"]
    assert c.delete(f"/api/automations/{aid}").get_json()["ok"]


def test_beta_update_channel_and_elo(web, monkeypatch):
    appmod, c, cfg, use, sent = web
    cfg["beta_updates"] = True

    class R:
        status_code = 200

        def json(self):
            return [{"tag_name": "v9.9.9-beta", "html_url": "u", "draft": False,
                     "prerelease": True}]

    monkeypatch.setattr(appmod.requests, "get", lambda *a, **k: R())
    data = c.get("/api/update-check?force=1").get_json()
    assert data["channel"] == "beta" and data["latest"] == "9.9.9-beta" and data["prerelease"]

    appmod._elo_cache.update(t=0.0, models={})
    monkeypatch.setattr(appmod, "_elo_fetch",
                        lambda: {"model-x": {"rank": 3, "score": 1490, "board": "text"}})
    elo = c.get("/api/elo").get_json()
    assert elo["models"]["model-x"]["rank"] == 3
    cfg["elo_enabled"] = False
    assert c.get("/api/elo").get_json()["enabled"] is False


def test_shell_refusal_total_limit_and_silence(monkeypatch, tmp_path):
    """Silence is not a hang: the thirty-second no-output watchdog used to kill
    `npm ci`-shaped commands half-finished (field report via the Gateway).
    One generous total cap remains, and interactive programs stay refused."""
    from arena import agent as agent_mod
    assert "not run" in agent_mod.run_shell_command("vim file.txt", tmp_path)
    (tmp_path / "sleep_test.py").write_text("import time; time.sleep(2)", encoding="utf-8")
    import shlex
    import subprocess
    executable = subprocess.list2cmdline([sys.executable]) if sys.platform == "win32" else shlex.quote(sys.executable)
    out = agent_mod.run_shell_command(f"{executable} sleep_test.py", tmp_path)
    assert "exit code 0" in out and "killed" not in out
    monkeypatch.setattr(agent_mod, "SHELL_TOTAL_LIMIT", 1)
    (tmp_path / "long_test.py").write_text("import time; time.sleep(30)", encoding="utf-8")
    out = agent_mod.run_shell_command(f"{executable} long_test.py", tmp_path)
    assert "killed after the 1s limit" in out
    assert agent_mod.run_shell_command("echo hi", tmp_path).endswith("hi")


def test_windows_commands_skip_the_shell_layer():
    """A download URL died at its first `&` because cmd.exe parsed the command.
    A command with no shell feature now goes straight to CreateProcess, quotes
    intact; a real compound command still goes through cmd.exe."""
    from arena.agent import _win_direct, _win_needs_shell
    assert _win_needs_shell("npm ci && npm run build")
    assert _win_needs_shell("dir > out.txt")
    assert _win_needs_shell("echo %PATH%")
    assert not _win_needs_shell('curl "https://x/uc?id=1&export=download" -o m.zip')
    assert not _win_needs_shell("npm ci")
    argv, line = _win_direct('curl "https://x/uc?id=1&export=download" -o m.zip')
    assert argv == ["curl", "https://x/uc?id=1&export=download", "-o", "m.zip"]
    assert line == 'curl "https://x/uc?id=1&export=download" -o m.zip'
    # A PowerShell body stays one argument, quotes and all.
    argv, line = _win_direct('powershell -Command "Invoke-WebRequest -Uri https://x/y?a=1&b=2 -OutFile f.zip"')
    assert argv == ["powershell", "-Command Invoke-WebRequest -Uri https://x/y?a=1&b=2 -OutFile f.zip"]
    assert '"Invoke-WebRequest' in line
    # Inline -command: keeps its own shape.
    argv, _ = _win_direct('powershell -command:"Get-Date"')
    assert argv == ["powershell", "-command:Get-Date"]


def test_notify_inbox_coalesces_and_drains(web):
    """v6.12: equal events inside a minute collapse into a counter and the
    whole inbox drains as ONE consolidated agent message - prompt delivery
    without flooding."""
    appmod, c = web[0], web[1]
    chat = "01a2167b-0000-711b-9dbb-6d55e1bdc80e"
    appmod.notify_push(chat, "process", "Background command finished (exit 0, 12s): render")
    appmod.notify_push(chat, "process", "Background command finished (exit 0, 12s): render")
    appmod.notify_push(chat, "user", "stop after this scene")
    items = appmod.notify_items(chat)
    assert len(items) == 2 and items[0]["count"] == 2
    res = c.get(f"/api/chats/{chat}/notify").get_json()
    assert res["ok"] is True and len(res["items"]) == 2
    posted = c.post(f"/api/chats/{chat}/notify", json={"text": "and normalize audio"}).get_json()
    assert posted["count"] == 3
    msg = appmod.notify_drain(chat)
    assert "(x2)" in msg and "note from the user: stop after this scene" in msg
    assert msg.startswith("[Arena Desktop notify]")
    assert appmod.notify_drain(chat) == ""
    assert c.get(f"/api/chats/{chat}/notify").get_json()["items"] == []


def test_notify_inbox_cap_drops_events_before_user_notes(web):
    appmod = web[0]
    chat = "01a2167b-0001-711b-9dbb-6d55e1bdc80e"
    for i in range(12):
        appmod.notify_push(chat, "process", f"event {i}")
    appmod.notify_push(chat, "user", "my note")
    box = appmod.notify_items(chat)
    assert len(box) <= appmod._NOTIFY_CAP
    assert any(item["kind"] == "user" for item in box)


def test_retry_dedup_replaces_failed_attempt(web):
    """Resending after an error-only reply must not stack a second copy of
    the same user message into the transcript."""
    appmod = web[0]
    failed = [{"role": "user", "text": "do it"},
              {"role": "assistant", "text": "", "error": "Something went wrong. Please try again."}]
    assert appmod._native_retry_dedup(failed, "do it") == []
    dangling = [{"role": "user", "text": "do it"}]
    assert appmod._native_retry_dedup(dangling, "do it") == []
    other = [{"role": "user", "text": "something else"}]
    assert appmod._native_retry_dedup(other, "do it") == other
    good = [{"role": "user", "text": "do it"}, {"role": "assistant", "text": "done"}]
    assert appmod._native_retry_dedup(good, "do it") == good


def test_native_prefix_rides_inline_not_as_guide_file(web, tmp_path, monkeypatch):
    """Protocol blocks (gateway pairing with its key, memory, digest) travel
    as message text again; no workspace guide file / one-line pointer is
    produced, even when a workspace root is configured (v6.12.9)."""
    appmod, c, *_ = web
    engine = _FakeNativeChatEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    block = "[Arena Desktop] Agent Gateway up. Private handle: gw-xyz"
    monkeypatch.setattr(appmod, "_gateway_injection", lambda data, cfg=None, compact=False: block)
    monkeypatch.setattr(appmod, "_gateway_session_key", lambda: "key-9")
    monkeypatch.setattr(appmod, "_chosen_ws", lambda: str(tmp_path))
    monkeypatch.setattr(appmod.requests, "get",
                        lambda url, headers=None, stream=False, timeout=None:
                        _FakeStreamResp(_native_lines("OK")))
    ev = events(c.post("/api/chat", json={
        "message": "Start", "mode": "agent", "modality": "text",
        "agent_backend": "arena", "timezone": "Europe/Moscow"}))
    assert ev[0]["type"] == "meta"
    create = next(call for call in engine.calls
                  if call[0] == "/nextjs-api/stream/create-chat")
    text = create[1]["message"]["parts"][0]["text"]
    assert text.startswith(block)
    assert "Session guide file" not in text
    assert not (tmp_path / ".arena-desktop").exists()


def test_background_process_notifies_chat_on_exit(web, tmp_path):
    appmod = web[0]
    chat = "01a2167b-0002-711b-9dbb-6d55e1bdc80e"
    out = appmod._bg_run(chat, "echo finished-ok", tmp_path)
    assert "background" in out.lower()
    import time as _t
    for _ in range(50):
        if appmod.notify_items(chat):
            break
        _t.sleep(0.1)
    box = appmod.notify_items(chat)
    assert box and box[0]["kind"] == "process" and "finished-ok" in box[0]["text"]


def test_legacy_composer_paste_route_is_gone(web):
    """v6.12.1: nothing pastes messages into the arena.ai window any more."""
    c = web[1]
    assert c.post("/api/agent/native", json={"message": "hi"}).status_code == 404


def test_retry_dedup_replaces_empty_reply(web):
    appmod = web[0]
    hist = [{"role": "user", "text": "do it"}, {"role": "assistant", "text": ""}]
    assert appmod._native_retry_dedup(hist, "do it") == []


def test_orchestrator_senior_google_is_https_only(web, monkeypatch):
    """The senior-Google path must fail loudly instead of typing into a
    WebView when HTTPS is throttled."""
    appmod = web[0]
    from arena import orchestrator_mcp, google_http

    class _Boom(google_http.GoogleHTTP):
        def __init__(self, *a, **k):
            raise google_http.GoogleHTTPError("throttled", "slow down")

    monkeypatch.setattr(google_http, "GoogleHTTP", _Boom)
    monkeypatch.setattr(appmod, "_google_current_cookie", lambda: "x=1")
    out = orchestrator_mcp._ask_senior_google("question")
    assert out.startswith("[Orchestrator error: Google AI Mode is not available over HTTPS")


def test_url_ampersands_survive_cmd_exe():
    """A Drive-style download link died at its first `&`: cmd.exe read the
    query separator as a command splitter. URL-style ampersands are escaped
    now; chaining forms the model writes on purpose stay untouched."""
    from arena.agent import escape_cmd_ampersands as esc
    assert esc("curl https://x/d?id=1&export=download") == "curl https://x/d?id=1^&export=download"
    assert esc("a && b") == "a && b"
    assert esc("a & b") == "a & b"
    assert esc("npm ci") == "npm ci"
    assert esc("^&already") == "^&already"


def test_api_models_force_uses_authed_catalog_fetch(web, monkeypatch):
    appmod, c = web[0], web[1]
    seen = {}

    def fake_sync(cookie=None, force=False, fetch_json=None):
        seen.update(force=force, fetch_json=fetch_json)
        return []

    monkeypatch.setattr(appmod, "sync_models", fake_sync)
    res = c.get("/api/models?mode=direct&modality=text&force=1")
    assert res.status_code == 200
    assert seen["force"] is True
    assert seen["fetch_json"] is appmod._catalog_fetch_json


def _no_backoff(appmod, monkeypatch):
    monkeypatch.setattr(appmod, "_wait_for", lambda check, seconds: ())


def test_auto_retry_recovers_after_server_error(web, monkeypatch):
    appmod, c, _cfg, use, sent = web
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    _no_backoff(appmod, monkeypatch)
    use(FakeResp(status=500, text="boom"),
        FakeResp([_tool_line("Recovered answer")]))
    ev = events(c.post("/api/chat", json={"message": "hi", "mode": "direct",
                                          "modality": "text", "model_id": "m1", "tools": False}))
    retries = [e for e in ev if e["type"] == "auto_retry"]
    assert len(retries) == 1 and retries[0]["attempt"] == 1 and retries[0]["max"] == 2
    assert not [e for e in ev if e["type"] == "error"]
    assert ev[-1]["type"] == "done" and ev[-1]["text_a"] == "Recovered answer"
    assert len(sent) == 2


def test_auto_retry_continues_interrupted_prose(web, monkeypatch):
    appmod, c, _cfg, use, sent = web
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    _no_backoff(appmod, monkeypatch)

    class StallResp(FakeResp):
        def iter_text(self):
            yield _tool_line("Partial ans") + "\n"
            raise appmod.requests.RequestException("Read timed out")

    use(StallResp(), FakeResp([_tool_line("wer completed.")]))
    ev = events(c.post("/api/chat", json={"message": "hi", "mode": "direct",
                                          "modality": "text", "model_id": "m1", "tools": False}))
    retries = [e for e in ev if e["type"] == "auto_retry"]
    assert len(retries) == 1 and retries[0]["dropped"]["a"] == 0
    assert ev[-1]["type"] == "done" and ev[-1]["text_a"] == "Partial answer completed."
    assert "Continue exactly from where it stopped" in sent[1][1]["userMessage"]["content"]


def test_auto_retry_skips_long_rate_limit(web, monkeypatch):
    appmod, c, _cfg, use, sent = web
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    _no_backoff(appmod, monkeypatch)
    use(FakeResp(status=429, text="rate limited"))
    ev = events(c.post("/api/chat", json={"message": "hi", "mode": "direct",
                                          "modality": "text", "model_id": "m1", "tools": False}))
    assert not [e for e in ev if e["type"] == "auto_retry"]
    errs = [e for e in ev if e["type"] == "error"]
    assert errs and errs[0]["code"] == "rate_limit"
    assert len(sent) == 1


def _acquire_permit(appmod, conv):
    got = []
    started = time.monotonic()
    gen = appmod._pacer_acquire(conv)
    try:
        while True:
            got.append(next(gen))
    except StopIteration as stop:
        return stop.value, got, time.monotonic() - started


def _pacing_cfg(appmod, cfg, **overrides):
    appmod._PACER_LANES.clear()
    cfg.update(pacing=True, pacing_text_interval=0.05, pacing_media_interval=0.05,
               pacing_burst=3, pacing_max_wait=10.0)
    cfg.update(overrides)


def test_pacer_note_429_backs_off(web):
    appmod, _c, cfg, _use, _sent = web
    _pacing_cfg(appmod, cfg)
    appmod._pacer_note_429({"modality": "chat"}, 30)
    lane = appmod._PACER_LANES["text"]
    assert lane["interval"] == 0.1  # doubled from the 0.05 base
    assert lane["tokens"] == 0.0
    assert lane["cooldown_until"] > time.monotonic() + 25


def test_pacer_bucket_spaces_sends(web):
    appmod, _c, cfg, _use, _sent = web
    _pacing_cfg(appmod, cfg, pacing_text_interval=0.3, pacing_burst=1)
    conv = {"modality": "chat"}
    first, _ev, fast = _acquire_permit(appmod, conv)
    assert fast < 0.2 and first.counted
    first.release()
    second, _ev, slow = _acquire_permit(appmod, conv)
    assert slow >= 0.2  # had to wait for the single token to refill
    second.release()
    second.release()  # idempotent
    assert appmod._PACER_LANES["text"]["in_flight"] == 0


def test_pacer_concurrency_cap(web):
    appmod, _c, cfg, _use, _sent = web
    _pacing_cfg(appmod, cfg, pacing_burst=10)
    conv = {"modality": "chat"}
    one, _e, _t = _acquire_permit(appmod, conv)
    two, _e, _t = _acquire_permit(appmod, conv)
    done = threading.Event()
    holder = {}

    def third():
        holder["permit"], _ev, _el = _acquire_permit(appmod, conv)
        done.set()

    worker = threading.Thread(target=third, daemon=True)
    worker.start()
    assert not done.wait(0.35)  # text lane caps at 2 in flight
    one.release()
    assert done.wait(2.0)
    holder["permit"].release()
    two.release()
    worker.join(timeout=2)


def test_pacer_notice_after_long_queue(web):
    appmod, _c, cfg, _use, _sent = web
    _pacing_cfg(appmod, cfg)
    lane = appmod._pacer_lane("text")
    lane["cooldown_until"] = time.monotonic() + 3.2
    permit, got, elapsed = _acquire_permit(appmod, {"modality": "chat"})
    assert elapsed >= 3.0
    notices = [g for g in got if '"notice"' in str(g)]
    assert notices and "Pacing requests" in str(notices[0])
    permit.release()


def test_pacing_disabled_is_noop(web):
    appmod, _c, cfg, _use, _sent = web
    appmod._PACER_LANES.clear()  # fixture default: pacing off
    lane = appmod._pacer_lane("text")
    lane["cooldown_until"] = time.monotonic() + 60
    permit, _got, elapsed = _acquire_permit(appmod, {"modality": "chat"})
    assert elapsed < 0.2 and not permit.counted


def test_pacing_queues_resend_until_reset(web, monkeypatch):
    appmod, c, cfg, use, sent = web
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    _no_backoff(appmod, monkeypatch)
    _pacing_cfg(appmod, cfg)
    limited = FakeResp(status=429, text="rate limited")
    limited.headers = {"Retry-After": "1"}
    use(limited, FakeResp([_tool_line("After the reset")]))
    started = time.monotonic()
    ev = events(c.post("/api/chat", json={"message": "hi", "mode": "direct",
                                          "modality": "text", "model_id": "m1", "tools": False}))
    assert time.monotonic() - started >= 0.8  # resend waited out the cooldown
    assert [e for e in ev if e["type"] == "auto_retry"]
    assert not [e for e in ev if e["type"] == "error"]
    assert ev[-1]["type"] == "done" and ev[-1]["text_a"] == "After the reset"
    assert len(sent) == 2


def test_usage_telemetry_counts_sends_and_429(web, monkeypatch):
    appmod, c, _cfg, use, _sent = web
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    _no_backoff(appmod, monkeypatch)
    use(FakeResp([_tool_line("one")]))
    ev = events(c.post("/api/chat", json={"message": "hi", "mode": "direct",
                                          "modality": "text", "model_id": "m1", "tools": False}))
    assert ev[-1]["type"] == "done"
    limited = FakeResp(status=429, text="rate limited")
    limited.headers = {"Retry-After": "30"}
    use(limited)
    ev = events(c.post("/api/chat", json={"message": "hi", "mode": "direct",
                                          "modality": "text", "model_id": "m1", "tools": False}))
    assert [e for e in ev if e["type"] == "error"]
    usage = c.get("/api/usage").get_json()
    today = usage["days"][usage["today"]]
    acct = next(iter(today.values()))
    assert acct["sends"] == 2 and acct["rate_limits"] == 1
    assert usage["events"] and 25 <= usage["events"][0]["wait"] <= 30


def test_ls_output_cached_within_turn(web):
    appmod, c, cfg, use, _sent = web
    cfg["permission_mode"] = "bypassPermissions"
    appmod._ui_mode = "agent"
    ls = _tool_line('<tool name="ls"><path>.</path></tool>')
    use(FakeResp([ls]), FakeResp([ls]),
        FakeResp([_tool_line('<tool name="write_file"><path>note.txt</path><content>hi</content></tool>')]),
        FakeResp([ls]),
        FakeResp([_tool_line("All done.")]))
    ev = events(c.post("/api/chat", json={"message": "look, write, look again"}))
    results = [e for e in ev if e["type"] == "tool_result"]
    assert len(results) == 4
    assert "not repeated to save context" not in results[0]["output"]
    assert "not repeated to save context" in results[1]["output"]  # identical repeat: cached
    assert "not repeated to save context" not in results[3]["output"]  # write invalidated it
    assert "note.txt" in results[3]["output"]
    assert ev[-1]["type"] == "done"


def test_resolve_delegate_model_cheap_research(web, monkeypatch):
    appmod, _c, cfg, _use, _sent = web
    monkeypatch.setattr(appmod, "_delegate_models",
                        lambda: [("gpt-x-mini", "GPT X Mini"), ("opus-max", "Opus Max")])
    mid, _name, auto = appmod._resolve_delegate_model("", "research")
    assert mid == "gpt-x-mini" and auto is True
    assert appmod._resolve_delegate_model("Opus Max", "research")[0] == "opus-max"
    assert appmod._resolve_delegate_model("", "work")[0] != "gpt-x-mini"
    cfg["cheap_subagents"] = False
    assert appmod._resolve_delegate_model("", "research")[0] != "gpt-x-mini"


def _failover_setup(appmod, monkeypatch, store):
    monkeypatch.setattr(appmod, "_accounts_load", lambda: json.loads(json.dumps(store)))
    switched = []

    def fake_activate(cookie, method):
        switched.append(cookie)
        store["current"] = "b2"
        return None, True

    monkeypatch.setattr(appmod, "_activate_cookie", fake_activate)
    monkeypatch.setattr(appmod, "_sync_current_account_cookie", lambda ck: None)
    return switched


def test_account_failover_continues_on_daily_limit(web, monkeypatch):
    appmod, c, cfg, use, sent = web
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    _no_backoff(appmod, monkeypatch)
    cfg["account_failover"] = True
    store = {"current": "a1", "accounts": [
        {"id": "a1", "email": "first@local.invalid", "cookie": "c1"},
        {"id": "b2", "email": "second@local.invalid", "cookie": "c2"}]}
    switched = _failover_setup(appmod, monkeypatch, store)
    daily = FakeResp(status=429, text='{"error":"daily spend limit reached"}')
    daily.headers = {"Retry-After": "7200"}
    use(daily, FakeResp([_tool_line("Continued answer")]))
    ev = events(c.post("/api/chat", json={"message": "hi", "mode": "direct",
                                          "modality": "text", "model_id": "m1", "tools": False}))
    assert switched == ["c2"]
    assert [e for e in ev if e["type"] == "account_switched"]
    assert not [e for e in ev if e["type"] == "error"]
    assert ev[-1]["type"] == "done" and ev[-1]["text_a"] == "Continued answer"
    assert len(sent) == 2
    assert "continued conversation" in sent[1][1]["userMessage"]["content"]


def test_account_failover_requires_optin(web, monkeypatch):
    appmod, c, _cfg, use, sent = web
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    _no_backoff(appmod, monkeypatch)
    store = {"current": "a1", "accounts": [
        {"id": "a1", "email": "first@local.invalid", "cookie": "c1"},
        {"id": "b2", "email": "second@local.invalid", "cookie": "c2"}]}
    switched = _failover_setup(appmod, monkeypatch, store)
    daily = FakeResp(status=429, text='{"error":"daily spend limit reached"}')
    daily.headers = {"Retry-After": "7200"}
    use(daily)
    ev = events(c.post("/api/chat", json={"message": "hi", "mode": "direct",
                                          "modality": "text", "model_id": "m1", "tools": False}))
    assert switched == []  # default OFF: no silent account rotation
    assert [e for e in ev if e["type"] == "error"]
    assert len(sent) == 1


def test_account_failover_skips_when_other_chats_generate(web, monkeypatch):
    appmod, c, cfg, use, sent = web
    appmod._ui_mode, appmod._ui_modality = "direct", "text"
    _no_backoff(appmod, monkeypatch)
    cfg["account_failover"] = True
    store = {"current": "a1", "accounts": [
        {"id": "a1", "email": "first@local.invalid", "cookie": "c1"},
        {"id": "b2", "email": "second@local.invalid", "cookie": "c2"}]}
    switched = _failover_setup(appmod, monkeypatch, store)
    monkeypatch.setattr(appmod, "_active_generations", 3)
    daily = FakeResp(status=429, text='{"error":"daily spend limit reached"}')
    daily.headers = {"Retry-After": "7200"}
    use(daily)
    ev = events(c.post("/api/chat", json={"message": "hi", "mode": "direct",
                                          "modality": "text", "model_id": "m1", "tools": False}))
    assert switched == []  # switching re-points the whole app: never mid-flight for others
    assert [e for e in ev if e["type"] == "error"]
    assert len(sent) == 1


def test_gateway_loopback_jobs_and_pairing():
    import urllib.error
    import urllib.request
    from arena.gateway import GatewayManager

    calls = []

    def index():
        return {"blender": {"tools": {
            "get_scene": {"alias": "mcp__blender__get_scene", "description": "scene",
                          "input_schema": {}, "read_only": True},
            "wipe": {"alias": "mcp__blender__wipe", "description": "wipe",
                     "input_schema": {}, "read_only": False}}}}

    allowed = {"v": True}
    mgr = GatewayManager(tool_index=index,
                         call_tool=lambda alias, args: calls.append(alias) or "scene ok",
                         approve=lambda s, t, ro, a: allowed["v"],
                         cloudflared_path=lambda: None)
    status = mgr.start(["blender"], tunnel=False)
    try:
        assert status["state"] == "on"
        url, token = status["url"], status["pairing"]

        def req(method, path, body=None, auth=True):
            r = urllib.request.Request(
                url + path, method=method,
                data=json.dumps(body).encode() if body is not None else None,
                headers={"Content-Type": "application/json",
                         **({"Authorization": f"Bearer {token}"} if auth else {})})
            try:
                with urllib.request.urlopen(r, timeout=10) as resp:
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        assert req("GET", "/v1/health", auth=False)[0] == 200
        assert req("GET", "/v1/servers", auth=False)[0] == 401
        assert req("GET", "/v1/servers")[1]["servers"][0]["name"] == "blender"
        code, job = req("POST", "/v1/jobs",
                        {"server": "blender", "steps": [{"tool": "get_scene", "arguments": {}}]})
        assert code == 202
        result = {}
        for _ in range(100):
            result = req("GET", f"/v1/jobs/{job['job_id']}")[1]
            if result["status"] in ("done", "error"):
                break
            time.sleep(0.05)
        assert result["status"] == "done" and result["results"][0]["output"] == "scene ok"

        allowed["v"] = False
        _code, job2 = req("POST", "/v1/jobs",
                          {"server": "blender", "steps": [{"tool": "wipe", "arguments": {}}]})
        for _ in range(100):
            result2 = req("GET", f"/v1/jobs/{job2['job_id']}")[1]
            if result2["status"] in ("done", "error"):
                break
            time.sleep(0.05)
        assert result2["status"] == "error" and "denied" in result2["results"][0]["error"]
        assert calls == ["mcp__blender__get_scene"]  # denied call never executed
        assert req("POST", "/v1/jobs", {"server": "nope", "steps": [{"tool": "x"}]})[0] == 400
        block = mgr.injection_block()
        assert url in block and token in block and "never repeat it" in block
    finally:
        mgr.stop()
    assert mgr.status()["state"] == "off"


def test_gateway_slow_tunnel_probe_does_not_kill_session(tmp_path):
    """A live tunnel may continue starting but is not on before health succeeds."""
    import os
    import stat
    import sys

    if sys.platform.startswith("win"):
        pytest.skip("fake cloudflared is a POSIX shell script")
    from arena.gateway import GatewayManager

    fake = tmp_path / "cloudflared"
    fake.write_text(
        "#!/bin/sh\n"
        "echo 'INF |  https://fake-gateway-test.trycloudflare.com  |'\n"
        "sleep 30\n", encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    mgr = GatewayManager(tool_index=lambda: {},
                         call_tool=lambda alias, args: "",
                         approve=lambda s, t, ro, a: True,
                         cloudflared_path=lambda: fake)
    try:
        status = mgr.start(["blender"], wait_seconds=2)
        assert status["state"] == "starting"
        assert "pairing" not in status
        assert not mgr.injection_block()  # unverified tunnel is never advertised
    finally:
        mgr.stop()

    dead = tmp_path / "cloudflared-dead"
    dead.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    dead.chmod(dead.stat().st_mode | stat.S_IEXEC)
    mgr2 = GatewayManager(tool_index=lambda: {},
                          call_tool=lambda alias, args: "",
                          approve=lambda s, t, ro, a: True,
                          cloudflared_path=lambda: dead)
    try:
        status2 = mgr2.start(["blender"], wait_seconds=2)
        assert status2["state"] == "off"  # a dead tunnel still fails cleanly
    finally:
        mgr2.stop()
    assert os.path.exists(fake)  # tmp fixture sanity


def test_gateway_injection_gating(web, monkeypatch):
    appmod, _c, cfg, _use, _sent = web

    class FakeMgr:
        def summary(self):
            return {"state": "on"}

        def status(self, include_pairing=False):
            return {"state": "on", "url": "https://gw.test"}

        def local_alive(self):
            return True  # healthy gateway: no silent-death recreation

        def public_suspect(self):
            return False

        def probe_public(self, timeout=6.0):
            return True

        def mark_public_suspect(self, reason=""):
            pass

        def clear_public_suspect(self):
            pass

        def injection_block(self, extra_note="", compact=False):
            return "[gateway block compact]" if compact else "[gateway block]"

    monkeypatch.setattr(appmod, "_gateway", lambda: FakeMgr())
    monkeypatch.setattr(appmod, "_gateway_servers", lambda cfg=None: ["blender"])
    cfg.update({"gateway_enabled": True, "gateway_auto": True})
    assert appmod._gateway_injection({}) == "[gateway block]"
    assert appmod._gateway_injection({"tools": False}) == ""  # Workspace Sync off
    cfg["gateway_auto"] = False
    assert appmod._gateway_injection({}) == ""
    cfg.update({"gateway_enabled": False, "gateway_auto": True})
    assert appmod._gateway_injection({}) == ""


def test_gateway_endpoints_require_optin(web):
    _appmod, c, _cfg, _use, _sent = web
    _cfg["gateway_enabled"] = False
    # An earlier chat turn may have auto-started (or tried to start) the
    # process-wide gateway manager; the opt-in contract is about the switch.
    mgr = _appmod._gateway()
    if mgr.summary()["state"] != "off":
        mgr.stop()
    body = c.get("/api/gateway").get_json()
    assert body["enabled"] is False and body["session"]["state"] == "off"
    assert c.post("/api/gateway/start", json={}).status_code == 403
    comps = c.get("/api/components").get_json()
    assert {x["id"] for x in comps["components"]} == {"cloudflared", "node", "python", "webview2"}


def test_components_cloudflared_install_verifies_hash(tmp_path, monkeypatch):
    import hashlib
    from arena import components

    payload = b"fake-cloudflared-bytes"
    monkeypatch.setattr(components, "BIN_DIR", tmp_path / "bin")
    monkeypatch.setattr(components, "CLOUDFLARED_SHA256", hashlib.sha256(payload).hexdigest())
    monkeypatch.setattr(components, "_download",
                        lambda url, dest, cid: dest.write_bytes(payload))
    components._install_cloudflared()
    assert (tmp_path / "bin" / "cloudflared.exe").read_bytes() == payload
    assert components.install_status()["jobs"]["cloudflared"]["state"] == "done"

    monkeypatch.setattr(components, "CLOUDFLARED_SHA256", "0" * 64)
    (tmp_path / "bin" / "cloudflared.exe").unlink()
    components._install_cloudflared()
    assert not (tmp_path / "bin" / "cloudflared.exe").exists()
    assert components.install_status()["jobs"]["cloudflared"]["state"] == "error"


def test_workspace_preview_serves_inline_with_sandbox(web):
    appmod, c, _cfg, _use, _sent = web
    root = appmod._workspace_panel_path(".")[1]
    root.mkdir(parents=True, exist_ok=True)
    (root / "page.html").write_text("<h1>hi</h1>", encoding="utf-8")
    (root / "pic.png").write_bytes(b"\x89PNG\r\n")
    resp = c.get("/api/workspace/preview/page.html")
    assert resp.status_code == 200 and b"<h1>hi</h1>" in resp.data
    assert "sandbox" in resp.headers.get("Content-Security-Policy", "")
    assert "text/html" in resp.headers.get("Content-Type", "")
    img = c.get("/api/workspace/preview/pic.png")
    assert img.status_code == 200 and img.headers.get("Content-Type", "").startswith("image/")
    assert c.get("/api/workspace/preview/../outside.html").status_code in (403, 404)
    assert c.get("/api/workspace/preview/missing.html").status_code == 404


def test_workspace_download_serves_bytes_inside_root_only(web):
    appmod, c, _cfg, _use, _sent = web
    root = appmod._workspace_panel_path(".")[1]
    root.mkdir(parents=True, exist_ok=True)
    (root / "note.txt").write_bytes(b"hello workspace")
    resp = c.get("/api/workspace/download?path=note.txt")
    assert resp.status_code == 200 and resp.data == b"hello workspace"
    assert c.get("/api/workspace/download?path=../outside.txt").status_code == 403
    assert c.get("/api/workspace/download?path=missing.txt").status_code == 404


def test_engine_present_raises_window_during_challenge():
    from arena.engine import BrowserEngine

    class FakeWin:
        def __init__(self):
            self.on_top = False
            self.shown = False

        def show(self):
            self.shown = True

        def hide(self):
            self.shown = False

        def restore(self):
            pass

        def resize(self, *a):
            pass

        def move(self, *a):
            pass

    eng = BrowserEngine.__new__(BrowserEngine)
    eng.window, eng.main = FakeWin(), None
    eng.challenge, eng.visible = "recaptcha", False
    eng._present()
    assert eng.window.shown and eng.window.on_top is True  # checkbox in your face
    eng.hide()
    assert eng.window.on_top is False  # ... and released afterwards
    eng.challenge = None
    eng._present()
    assert eng.window.on_top is False  # ordinary show() does not pin


def test_delete_subagent_only_own_children(web, monkeypatch):
    appmod, c, cfg, use, _sent = web
    cfg["permission_mode"] = "bypassPermissions"
    appmod._ui_mode = "agent"
    _no_backoff(appmod, monkeypatch)
    parent_id = generate_uuidv7()
    child_id = generate_uuidv7()
    stranger_id = generate_uuidv7()
    appmod._save_chat(parent_id, title="Parent", mode="agent", modality="text",
                      model_a="m1", model_b=None, tools_guide=True, agent_backend="local",
                      messages=[{"role": "user", "text": "hi"},
                                {"role": "assistant", "text": "hello", "text_b": ""}])
    appmod._save_chat(child_id, title="Child", mode="direct", modality="text",
                      model_a="m1", model_b=None, tools_guide=True, parent_id=parent_id,
                      messages=[{"role": "user", "text": "task"},
                                {"role": "assistant", "text": "summary", "text_b": ""}])
    appmod._save_chat(stranger_id, title="Stranger", mode="direct", modality="text",
                      model_a="m1", model_b=None, tools_guide=True,
                      parent_id=generate_uuidv7(),
                      messages=[{"role": "user", "text": "task"},
                                {"role": "assistant", "text": "summary", "text_b": ""}])
    use(FakeResp([_tool_line(f'<tool name="delete_subagent"><child_id>{child_id}</child_id></tool>')]),
        FakeResp([_tool_line(f'<tool name="delete_subagent"><child_id>{stranger_id}</child_id></tool>')]),
        FakeResp([_tool_line("Cleanup done.")]))
    ev = events(c.post("/api/chat", json={"chat_id": parent_id, "message": "clean up"}))
    results = [e for e in ev if e["type"] == "tool_result"]
    assert len(results) == 2
    assert results[0]["ok"] and results[0]["status"] == "ok"
    assert not results[1]["ok"] and "not one of your sub-agents" in results[1]["output"]
    assert not (appmod.CHATS_DIR / child_id).exists()
    assert (appmod.CHATS_DIR / stranger_id).exists()
    assert len([e for e in ev if e["type"] == "chats_changed"]) == 1
    assert ev[-1]["type"] == "done"


def test_cookie_import_syncs_current_account_first(web, monkeypatch):
    appmod, c, *_ = web
    synced = []
    monkeypatch.setattr(appmod, "_sync_current_account_cookie", lambda ck: synced.append(ck))
    monkeypatch.setattr(appmod, "_activate_cookie",
                        lambda cookies, method: (appmod.jsonify({"ok": True}), True))
    r = c.post("/api/login", json={"method": "manual", "cookie": "arena-auth-prod-v1.0=AAA"})
    assert r.status_code == 200
    assert synced  # the account being left kept its freshest cookie


# ---------- v5.6: cloud refresh, native HITL and image choice ----------

def _sse_events_from_raw(raw_lines):
    parsed = []
    for raw in raw_lines:
        if raw.startswith("data: "):
            parsed.append(json.loads(raw[6:]))
    return parsed


def test_linked_chat_refresh_merges_evaluation_and_agentic_turns(web, monkeypatch):
    appmod, c, *_ = web
    eval_id = "88888888-8888-4888-8888-888888888888"
    local_id = "99999999-9999-4999-8999-999999999999"
    agent_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    unlinked_id = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

    appmod._save_chat(
        local_id, title="Imported evaluation", mode="direct", modality="text",
        model_a="m1", eval_id=eval_id, source="arena",
        messages=[
            {"role": "user", "text": "First question"},
            {"role": "assistant", "text": "First answer", "text_b": "",
             "tools": [{"tool": "local-note", "summary": "Keep me"}],
             "names": {"a": None, "b": None}},
        ])
    appmod._save_chat(
        agent_id, title="Imported agent", mode="agent", modality="text",
        eval_id=agent_id, source="arena", agent_backend="arena",
        native={"backend": "arena", "session_id": agent_id,
                "trigger_address": agent_id, "last_event_id": "7",
                "needs_drain": True, "file_sync_ok": True,
                "synced_files": {"a.txt": "hash"}},
        messages=[{"role": "user", "text": "Agent first"},
                  {"role": "assistant", "text": "Agent answer", "text_b": "",
                   "names": {"a": "Agent", "b": None}}])
    appmod._save_chat(unlinked_id, title="Local only", messages=[])

    def fake_arena_get(path, timeout=30):
        if eval_id in path:
            return {
                "id": eval_id, "title": "Imported evaluation", "mode": "direct-battle",
                "maskedEvaluations": [{"modality": "chat"}],
                "messages": [
                    {"role": "user", "content": "First question",
                     "createdAt": "2026-01-01T00:00:00Z"},
                    {"role": "assistant", "participantPosition": "a", "modelId": "m1",
                     "parentMessageIds": ["u1"], "content": "First answer",
                     "createdAt": "2026-01-01T00:00:01Z"},
                    {"role": "user", "content": "Continued in the browser",
                     "createdAt": "2026-01-01T00:00:02Z"},
                    {"role": "assistant", "participantPosition": "a", "modelId": "m1",
                     "parentMessageIds": ["u2"], "content": "Browser answer",
                     "createdAt": "2026-01-01T00:00:03Z"},
                ],
            }, None, 200
        if agent_id in path:
            return {
                "id": agent_id, "title": "Imported agent", "lastEventId": "99",
                "messages": [
                    {"role": "user", "parts": [{"type": "text", "text": "Agent first"}],
                     "createdAt": "2026-01-01T00:00:00Z"},
                    {"role": "assistant", "parts": [{"type": "text", "text": "Agent answer"}],
                     "createdAt": "2026-01-01T00:00:01Z"},
                    {"role": "user", "parts": [{"type": "text", "text": "Agent continued"}],
                     "createdAt": "2026-01-01T00:00:02Z"},
                    {"role": "assistant", "parts": [{"type": "text", "text": "Agent new answer"}],
                     "createdAt": "2026-01-01T00:00:03Z"},
                ],
            }, None, 200
        raise AssertionError(path)

    monkeypatch.setattr(appmod, "_arena_get_json", fake_arena_get)

    refreshed = c.post(f"/api/chats/{local_id}/refresh", json={})
    assert refreshed.status_code == 200
    assert refreshed.get_json()["added"] == 2
    saved = appmod._load_chat(local_id)
    assert [m["text"] for m in saved["messages"]] == [
        "First question", "First answer", "Continued in the browser", "Browser answer"]
    assert saved["messages"][1]["tools"] == [{"tool": "local-note", "summary": "Keep me"}]
    assert saved["mode"] == "direct" and saved["model_a"] == "m1"

    refreshed_agent = c.post(f"/api/chats/{agent_id}/refresh", json={})
    assert refreshed_agent.status_code == 200
    assert refreshed_agent.get_json()["kind"] == "agentic"
    assert refreshed_agent.get_json()["added"] == 2
    saved_agent = appmod._load_chat(agent_id)
    assert [m["text"] for m in saved_agent["messages"]][-2:] == [
        "Agent continued", "Agent new answer"]
    assert saved_agent["native"]["last_event_id"] == "99"
    assert saved_agent["native"]["needs_drain"] is False
    assert saved_agent["native"]["file_sync_ok"] is True
    assert saved_agent["native"]["synced_files"] == {"a.txt": "hash"}

    assert c.post(f"/api/chats/{unlinked_id}/refresh", json={}).status_code == 422
    monkeypatch.setattr(appmod, "_chat_generating", lambda chat_id: True)
    assert c.post(f"/api/chats/{local_id}/refresh", json={}).status_code == 409


def test_media_choice_broker_and_native_cas_proxy(web, monkeypatch):
    from types import SimpleNamespace

    appmod, c, *_ = web
    hash_a, hash_b = "a" * 43, "b" * 43
    choice_id = "choice-test-1"
    choice = appmod._public_media_choice({
        "kind": "image", "status": "awaiting_user_response",
        "prompt": "Poster", "file_path": "poster.png",
        "candidates": [{"index": 0, "hash": hash_a}, {"index": 1, "hash": hash_b}],
        "selected_index": None, "selection_method": "", "attribution": [],
    }, choice_id=choice_id, tool_call_id="img1", chat_id="chat-1")
    monkeypatch.setattr(appmod, "_MEDIA_CHOICES", {
        choice_id: {"id": choice_id, "chat_id": "chat-1", "tool_call_id": "img1",
                    "media_choice": choice, "answer": None}
    })

    pending = c.get("/api/media-choices").get_json()
    assert pending[0]["candidates"][0]["url"] == f"/api/native-cas/{hash_a}"
    assert c.post(f"/api/media-choices/{choice_id}", json={"selected_index": 9}).status_code == 400
    answered = c.post(f"/api/media-choices/{choice_id}", json={"selected_index": 1})
    assert answered.status_code == 200
    assert answered.get_json()["selection_method"] == "user"
    assert appmod._media_choice_answer(choice_id) == {
        "selected_index": 1, "selection_method": "user"}
    assert c.get("/api/media-choices").get_json() == []
    assert c.post(f"/api/media-choices/{choice_id}", json={"selected_index": 0}).status_code == 404

    class _CasResponse:
        status_code = 200
        content = b"fake-png"
        headers = {"Content-Type": "image/png"}

    seen = []
    appmod._client.session = SimpleNamespace(
        get=lambda url, timeout=None: (seen.append(url), _CasResponse())[1])
    proxied = c.get(f"/api/native-cas/{hash_b}")
    assert proxied.status_code == 200
    assert proxied.data == b"fake-png"
    assert proxied.headers["Content-Type"].startswith("image/png")
    assert seen == [f"{appmod.contracts.ORIGIN}/api/chat/workspace/cas/user/{hash_b}"]
    assert c.get("/api/native-cas/not-a-hash").status_code == 400


def _native_hitl_setup(web, monkeypatch, streams):
    appmod, c, *_ = web
    engine = _FakeNativeChatEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    monkeypatch.setattr(appmod, "_QUESTIONS", {})
    monkeypatch.setattr(appmod, "_MEDIA_CHOICES", {})
    responses = list(streams)
    monkeypatch.setattr(
        appmod.requests, "get",
        lambda url, headers=None, stream=False, timeout=None: responses.pop(0))
    appends = []

    class _AppendResp:
        status_code = 200

        def json(self):
            return {"seq": len(appends)}

    monkeypatch.setattr(
        appmod.requests, "post",
        lambda url, headers=None, json=None, timeout=None:
        (appends.append((url, json)), _AppendResp())[1])
    result = {"text": "", "reasoning": "", "tools": [], "files": [],
              "native": None, "error": None}
    gen = appmod._native_agent_run(
        appmod.get_client(), "Please continue", {}, "Europe/Moscow", result=result)
    return appmod, c, gen, result, appends


def _lines(*chunks, start_id=70):
    lines = []
    for offset, chunk in enumerate(chunks):
        lines.extend([f"id: {start_id + offset}", f"data: {json.dumps(chunk)}", ""])
    return lines


def test_native_arena_ask_user_is_shown_answered_and_continued(web, monkeypatch):
    first = _FakeStreamResp(_lines(
        {"type": "start", "messageId": "assistant-1",
         "messageMetadata": {"nodeId": "node-1"}},
        {"type": "tool-input-available", "toolCallId": "q1",
         "toolName": "arena__ask_user",
         "input": {"questions": [{
             "id": "color", "question": "Which color should I use?",
             "options": [
                 {"id": "red", "label": "Red", "description": "Warm"},
                 {"id": "blue", "label": "Blue"}],
             "allowCustomResponse": True,
         }]}},
        {"type": "tool-output-available", "toolCallId": "q1",
         "output": {"status": "awaiting_user_response"}},
        {"type": "finish-step"},
    ))
    second = _FakeStreamResp(_lines(
        {"type": "text-delta", "delta": "Blue it is."},
        {"type": "trigger:turn-complete"},
        start_id=90,
    ))
    appmod, c, gen, result, appends = _native_hitl_setup(
        web, monkeypatch, [first, second])

    collected = []
    question = None
    for raw in gen:
        event = _sse_events_from_raw([raw])[0]
        collected.append(event)
        if event["type"] == "question":
            question = event
            break
    assert question and question["question"] == "Which color should I use?"
    assert question["options"] == ["Red — Warm", "Blue"]
    assert c.post(f"/api/questions/{question['id']}", json={"answer": "Blue"}).status_code == 200
    collected.extend(_sse_events_from_raw(list(gen)))

    assert result["text"] == "Blue it is."
    assert result["error"] is None
    assert len(appends) == 1
    hitl_part = appends[0][1]["payload"]["message"]["parts"][0]
    assert hitl_part["type"] == "data-tool-results"
    assert hitl_part["data"] == [{
        "requestNodeId": "node-1", "tool": "ask_user", "toolCallId": "q1",
        "output": {"skipped": False, "answers": [{
            "questionId": "color", "selectedOptionId": "blue",
            "customResponse": None}]},
    }]
    tool_entry = result["tools"][0]
    assert tool_entry["tool"] == "ask_user" and tool_entry["status"] == "ok"
    assert tool_entry["question"] == "Which color should I use?"
    assert tool_entry["answer"] == "Blue"
    assert any(e["type"] == "tool_result" and e.get("id") == "q1" for e in collected)


def test_native_generate_image_choice_reveals_both_models(web, monkeypatch):
    hash_a, hash_b = "a" * 43, "b" * 43
    first = _FakeStreamResp(_lines(
        {"type": "start", "messageId": "assistant-1",
         "messageMetadata": {"nodeId": "node-1"}},
        {"type": "tool-input-available", "toolCallId": "img1",
         "toolName": "arena__generate_image",
         "input": {"file_path": "poster.png", "prompt": "A calm poster",
                   "offer_options": True}},
        {"type": "tool-output-available", "toolCallId": "img1",
         "output": {"status": "awaiting_user_response",
                    "candidates": [{"index": 0, "hash": hash_a},
                                   {"index": 1, "hash": hash_b}]}},
        {"type": "finish-step"},
    ))
    second = _FakeStreamResp(_lines(
        {"type": "data-image-battle-reveal",
         "data": {"requestNodeId": "node-1", "toolCallId": "img1",
                  "attribution": [
                      {"index": 0, "model_name": "Model One", "organization": "Org A"},
                      {"index": 1, "model_name": "Model Two", "organization": "Org B"},
                  ]}},
        {"type": "text-delta", "delta": "The second poster is ready."},
        {"type": "trigger:turn-complete"},
        start_id=100,
    ))
    appmod, c, gen, result, appends = _native_hitl_setup(
        web, monkeypatch, [first, second])

    collected = []
    choice_event = None
    for raw in gen:
        event = _sse_events_from_raw([raw])[0]
        collected.append(event)
        if event["type"] == "media_choice":
            choice_event = event
            break
    assert choice_event
    candidates = choice_event["media_choice"]["candidates"]
    assert [item["url"] for item in candidates] == [
        f"/api/native-cas/{hash_a}", f"/api/native-cas/{hash_b}"]
    assert all(not item.get("model_name") for item in candidates)
    assert c.post(f"/api/media-choices/{choice_event['id']}",
                  json={"selected_index": 1}).status_code == 200
    collected.extend(_sse_events_from_raw(list(gen)))

    assert result["text"] == "The second poster is ready."
    assert len(appends) == 1
    output = appends[0][1]["payload"]["message"]["parts"][0]["data"][0]["output"]
    assert output == {
        "status": "completed",
        "candidates": [{"index": 0, "hash": hash_a}, {"index": 1, "hash": hash_b}],
        "selected_index": 1, "file_path": "poster.png", "selection_method": "user",
    }
    saved_choice = result["tools"][0]["media_choice"]
    assert saved_choice["selected_index"] == 1
    assert [item["model_name"] for item in saved_choice["candidates"]] == [
        "Model One", "Model Two"]
    assert [item["organization"] for item in saved_choice["candidates"]] == [
        "Org A", "Org B"]
    assert any(e["type"] == "media_choice_done" for e in collected)
    assert any(e["type"] == "media_reveal" for e in collected)


# ----------------------------------------------------------------------
# v5.6.1: continued native chats finishing instantly empty (stale tail),
# gateway re-injection on continuation, workspace folder via gateway.

def test_native_cursor_max_never_rewinds(web):
    appmod, *_ = web
    f = appmod._native_cursor_max
    assert f(None, "50") == "50"
    assert f("50", None) == "50"
    assert f("50", "50") == "50"
    assert f("42", "41") == "42"          # numeric: local ahead wins
    assert f("41", "42") == "42"          # numeric: snapshot ahead wins
    assert f("42", "100") == "100"        # numeric compare, not lexicographic
    assert f("01KAAAA", "01KAAAB") == "01KAAAB"  # same-shape tokens
    assert f("01KAAAB", "01KAAAA") == "01KAAAB"
    assert f("localid", "other-shape") == "localid"  # incomparable: local truth


def _native_existing_session():
    return {"native": {"backend": "arena", "session_id": _NATIVE_SESSION_ID,
                       "trigger_address": _NATIVE_TRIGGER,
                       "last_event_id": "40", "needs_drain": False}}


def _native_continue_setup(web, monkeypatch, streams):
    appmod, c, *_ = web
    monkeypatch.setattr(appmod, "ENGINE", _FakeNativeChatEngine())
    responses = list(streams)
    monkeypatch.setattr(
        appmod.requests, "get",
        lambda url, headers=None, stream=False, timeout=None: responses.pop(0))
    appends = []

    class _AppendResp:
        status_code = 200

        def json(self):
            return {"seq": len(appends)}

    monkeypatch.setattr(
        appmod.requests, "post",
        lambda url, headers=None, json=None, timeout=None:
        (appends.append((url, json)), _AppendResp())[1])
    result = {"text": "", "reasoning": "", "tools": [], "files": [],
              "native": None, "error": None}
    gen = appmod._native_agent_run(
        appmod.get_client(), "Continue please", _native_existing_session(),
        "Europe/Moscow", result=result)
    return appmod, gen, result, appends


def test_native_continuation_ignores_stale_turn_complete(web, monkeypatch):
    """A rewound cursor replays the previous turn's finish + turn-complete
    before the new reply. That stale completion must not end the new turn
    empty (the v5.6.0 'site generates, app shows nothing' bug)."""
    stream = _FakeStreamResp(_lines(
        {"type": "finish-step"},
        {"type": "finish"},
        {"type": "trigger:turn-complete"},          # stale: previous turn
        {"type": "start", "messageId": "a2", "messageMetadata": {"nodeId": "n2"}},
        {"type": "tool-input-available", "toolCallId": "t1",
         "toolName": "web_search", "input": {"q": "x"}},
        {"type": "tool-output-available", "toolCallId": "t1", "output": {"hits": 1}},
        {"type": "text-delta", "delta": "New answer"},
        {"type": "finish"},
        {"type": "trigger:turn-complete"},
        start_id=41,
    ))
    appmod, gen, result, appends = _native_continue_setup(web, monkeypatch, [stream])
    collected = _sse_events_from_raw(list(gen))
    assert result["text"] == "New answer"
    assert result["error"] is None
    assert [t["tool"] for t in result["tools"]] == ["web_search"]
    assert result["tools"][0]["status"] == "ok"
    assert any(e["type"] == "tool_call" for e in collected)
    assert any(e["type"] == "text" and e["text"] == "New answer" for e in collected)
    assert len(appends) == 1  # the continuation message itself


def test_native_continuation_settled_before_content_keeps_waiting(web, monkeypatch):
    """Settled + silent subscribe cycle BEFORE any new-turn content (run
    still booting, only stale records seen) must not end the turn."""
    stale = _FakeStreamResp(_lines({"type": "finish"}, start_id=41))
    settled_empty = _FakeStreamResp([], headers={"X-Session-Settled": "true"})
    content = _FakeStreamResp(_lines(
        {"type": "start", "messageId": "a2"},
        {"type": "text-delta", "delta": "Late answer"},
        {"type": "trigger:turn-complete"},
        start_id=45,
    ))
    appmod, gen, result, _ = _native_continue_setup(
        web, monkeypatch, [stale, settled_empty, content])
    monkeypatch.setattr(appmod.time, "sleep", lambda *_a, **_k: None)
    _sse_events_from_raw(list(gen))
    assert result["text"] == "Late answer"
    assert result["error"] is None


def test_gateway_block_reinjected_when_session_changes(web, monkeypatch):
    """The gateway block rides every turn of a continued chat (v6.12.10),
    and a changed tunnel key re-hands the fresh block + saved fingerprint."""
    appmod, c, *_ = web
    engine = _FakeNativeChatEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    block = "[gateway block v1]"
    key = {"value": "key-1"}
    monkeypatch.setattr(appmod, "_gateway_injection", lambda data, cfg=None, compact=False: block)
    monkeypatch.setattr(appmod, "_gateway_session_key", lambda: key["value"])
    appends = []
    monkeypatch.setattr(appmod.requests, "get",
                        lambda url, headers=None, stream=False, timeout=None:
                        _FakeStreamResp(_native_lines("OK")))

    class _AppendResp:
        status_code = 200

        def json(self):
            return {"seq": 1}

    monkeypatch.setattr(appmod.requests, "post",
                        lambda url, headers=None, json=None, timeout=None:
                        (appends.append((url, json)), _AppendResp())[1])

    ev = events(c.post("/api/chat", json={
        "message": "Start", "mode": "agent", "modality": "text",
        "agent_backend": "arena", "timezone": "Europe/Moscow"}))
    chat_id = ev[0]["chat_id"]
    create = next(call for call in engine.calls if call[0] == "/nextjs-api/stream/create-chat")
    assert create[1]["message"]["parts"][0]["text"].startswith(block)
    assert appmod._load_chat(chat_id)["gateway_session"] == "key-1"

    # Same tunnel, continued session: v6.12.10 hands the block EVERY turn,
    # because long Arena sessions compact context and "forget" it.
    ev = events(c.post("/api/chat", json={
        "message": "Next", "chat_id": chat_id, "mode": "agent", "modality": "text",
        "agent_backend": "arena", "timezone": "Europe/Moscow"}))
    follow = appends[-1][1]["payload"]["message"]["parts"][0]["text"]
    assert follow.startswith(block) and "Next" in follow

    # Gateway was stopped and restarted: the fresh key rides too.
    key["value"] = "key-2"
    ev = events(c.post("/api/chat", json={
        "message": "Again", "chat_id": chat_id, "mode": "agent", "modality": "text",
        "agent_backend": "arena", "timezone": "Europe/Moscow"}))
    assert appends[-1][1]["payload"]["message"]["parts"][0]["text"].startswith(block)
    assert appmod._load_chat(chat_id)["gateway_session"] == "key-2"


def test_gateway_full_manual_only_when_credentials_change(web, monkeypatch):
    """v6.12.19: the full gateway manual used to ride EVERY turn (~5 KB), so a
    long session piled up dozens of copies, each with its own revoked tunnel
    URL and pairing code - and the agent kept calling an ancient one.  The
    manual now travels on a fresh session, when the credentials change and
    every _GATEWAY_MANUAL_EVERY-th turn; the other turns carry the compact
    card, which still holds the live URL + code."""
    appmod, c, *_ = web
    engine = _FakeNativeChatEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    forms = []
    key = {"value": "key-1"}

    class _Mgr:
        def summary(self):
            return {"state": "on"}

        def status(self, include_pairing=False):
            return {"state": "on", "url": "https://gw.test"}

    monkeypatch.setattr(appmod, "_gateway", lambda: _Mgr())
    monkeypatch.setattr(appmod, "_gateway_session_key", lambda: key["value"])
    monkeypatch.setattr(appmod, "_gateway_injection",
                        lambda data, cfg=None, compact=False:
                        (forms.append("compact" if compact else "full"),
                         "[card]" if compact else "[manual]")[1])
    monkeypatch.setattr(appmod.requests, "get",
                        lambda url, headers=None, stream=False, timeout=None:
                        _FakeStreamResp(_native_lines("OK")))
    appends = []

    class _AppendResp:
        status_code = 200

        def json(self):
            return {"seq": 1}

    monkeypatch.setattr(appmod.requests, "post",
                        lambda url, headers=None, json=None, timeout=None:
                        (appends.append((url, json)), _AppendResp())[1])

    def send(text, chat_id=None):
        body = {"message": text, "mode": "agent", "modality": "text",
                "agent_backend": "arena", "timezone": "Europe/Moscow"}
        if chat_id:
            body["chat_id"] = chat_id
        return events(c.post("/api/chat", json=body))[0]["chat_id"]

    chat_id = send("Start")
    assert forms == ["full"]                      # a fresh session gets the manual
    sent = appends[-1][1]["payload"]["message"]["parts"][0]["text"] if appends else ""

    send("Next", chat_id)
    assert forms[-1] == "compact"                 # same credentials: the card
    follow = appends[-1][1]["payload"]["message"]["parts"][0]["text"]
    assert follow.startswith("[card]") and "Next" in follow

    key["value"] = "key-2"
    send("Again", chat_id)
    assert forms[-1] == "full"                    # new credentials: the manual again

    key["value"] = "key-3"
    monkeypatch.setattr(appmod, "_GATEWAY_MANUAL_EVERY", 2)
    send("Fourth", chat_id)
    assert forms[-1] == "full"                    # periodic refresh of the manual
    send("Fifth", chat_id)
    assert forms[-1] == "compact"


def test_gateway_silent_death_recreated_before_injection(web, monkeypatch):
    """state='on' but the published url is unreachable: the session is stopped
    and started again before the block is handed out (v6.12.10)."""
    appmod = web[0]
    calls = []

    class _FakeMgr:
        def __init__(self, alive, suspect=False):
            self.alive = alive
            self.suspect = suspect

        def summary(self):
            return {"state": "on"}

        def status(self, include_pairing=False):
            return {"state": "on", "url": "https://gw.test"}

        def local_alive(self):
            calls.append("probe")
            return self.alive

        def public_suspect(self):
            return self.suspect

        def probe_public(self, timeout=6.0):
            calls.append("publicprobe")
            return False  # the suspect edge is confirmed dead

        def mark_public_suspect(self, reason=""):
            self.suspect = True

        def clear_public_suspect(self):
            self.suspect = False

        def stop(self, reason="stopped"):
            calls.append(f"stop:{reason}")
            return {"state": "off"}

        def start(self, servers, wait_seconds=0, preferred_protocol=None):
            calls.append("start")
            return {"state": "on"}

        def injection_block(self, extra_note="", compact=False):
            return "[gw block compact]" if compact else "[gw block]"

    cfg = {"gateway_enabled": True, "gateway_auto": True, "gateway_servers": ["ws"]}
    monkeypatch.setattr(appmod, "_gateway_servers", lambda cfg=None: ["ws"])
    dead = _FakeMgr(alive=False)
    monkeypatch.setattr(appmod, "_gateway", lambda: dead)
    assert appmod._gateway_injection({}, cfg) == "[gw block]"
    assert "probe" in calls and any(c.startswith("stop:") for c in calls) and "start" in calls

    calls.clear()
    alive = _FakeMgr(alive=True)
    monkeypatch.setattr(appmod, "_gateway", lambda: alive)
    assert appmod._gateway_injection({}, cfg) == "[gw block]"
    assert calls == ["probe"]  # healthy tunnel: no needless restart

    # v6.12.17: a locally-alive but SUSPECTED edge gets one on-demand public
    # probe; a confirmed-dead edge is recreated BEFORE the handoff, so the
    # agent never receives credentials for a tunnel that 502s.
    calls.clear()
    suspect = _FakeMgr(alive=True, suspect=True)
    monkeypatch.setattr(appmod, "_gateway", lambda: suspect)
    assert appmod._gateway_injection({}, cfg) == "[gw block]"
    assert "publicprobe" in calls and any(c.startswith("stop:") for c in calls) \
        and "start" in calls


def test_shell_proc_registry_kills_by_tag():
    """v6.12.11: shell processes registered under a stop scope die on kill."""
    import subprocess as _sp
    import sys as _sys
    import time as _t
    from arena import agent as agent_mod
    proc = _sp.Popen([_sys.executable, "-c", "import time; time.sleep(30)"],
                     start_new_session=True)
    agent_mod.register_shell_proc(proc, "chat-x")
    try:
        assert agent_mod.kill_shell_procs("chat-x") == 1
        for _ in range(50):
            if proc.poll() is not None:
                break
            _t.sleep(0.1)
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()
    assert agent_mod.kill_shell_procs("chat-x") == 0


def test_native_hard_stop_sends_marker_and_kills_shell(web, monkeypatch):
    """Stop hands the stop marker over with fresh coordinates, kills the
    chat's running shell processes and repeats the marker (v6.12.11)."""
    appmod = web[0]
    chat = "01a2167b-0077-711b-9dbb-6d55e1bdc80e"
    monkeypatch.setattr(appmod, "_load_chat", lambda cid: {
        "native": {"session_id": "s-stop",
                   "trigger_address": "https://arena.ai/agent?c=s-stop"}})
    monkeypatch.setattr(appmod, "_native_coords",
                        lambda sid: ("https://arena.ai/agent?c=s-stop", None, None))
    appends = []
    monkeypatch.setattr(appmod, "_native_append",
                        lambda client, addr, pat, payload, part_id=None:
                        (appends.append(payload), (None, 200))[1])
    killed = []
    monkeypatch.setattr(appmod.agent, "kill_shell_procs",
                        lambda tag: (killed.append(tag), 1)[1])
    monkeypatch.setattr(appmod, "_GATEWAY_CHAT", {"k": chat})
    thread = appmod._native_hard_stop(chat, repeat_delay=0.05)
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert len(appends) == 2 and all(a == {"kind": "stop"} for a in appends)
    assert killed == ["gateway", chat]


def test_gateway_token_grace_window():
    """After a recreation the previous pairing keeps working for the grace
    window, so a mid-turn agent is not locked out (v6.12.12)."""
    import time as _t
    from arena.gateway import GatewayManager
    mgr = GatewayManager(tool_index=lambda: {}, call_tool=lambda a, b: "",
                         approve=lambda *a: True, cloudflared_path=lambda: None)
    mgr._token = "tok-current"
    mgr._prev_token = "tok-old"
    mgr._prev_expires = _t.time() + 180
    assert mgr.token_ok("tok-current") == "current"
    assert mgr.token_ok("tok-old") == "grace"
    mgr._prev_expires = _t.time() - 1
    assert mgr.token_ok("tok-old") == ""
    assert mgr.token_ok("") == ""


def test_midturn_gateway_failure_recreates_gateway(web, monkeypatch, caplog):
    """A tool call aimed at the gateway tunnel that comes back failed
    recreates the gateway once, mid-turn (v6.12.10), and every attempt of the
    agent at the gateway is logged (v6.12.12)."""
    caplog.set_level("INFO", logger="arena.desktop")
    appmod, c, *_ = web
    engine = _FakeNativeChatEngine()
    monkeypatch.setattr(appmod, "ENGINE", engine)
    recreated = []
    monkeypatch.setattr(appmod, "_gateway_recreate_async",
                        lambda reason: recreated.append(reason))
    monkeypatch.setattr(appmod, "_gateway_injection", lambda data, cfg=None, compact=False: "")
    monkeypatch.setattr(appmod, "_gateway_session_key", lambda: "")

    class _FakeMgr:
        def status(self, include_pairing=False):
            return {"state": "on", "url": "https://gw-dead.example"}

        def mark_public_suspect(self, reason=""):
            self.suspected = reason

    monkeypatch.setattr(appmod, "_gateway", lambda: _FakeMgr())
    lines = [
        "id: 51",
        'data: {"type": "tool-input-available", "toolCallId": "g1", '
        '"toolName": "fetch", "input": {"url": "https://gw-dead.example/mcp"}}',
        "",
        'data: {"type": "tool-output-error", "toolCallId": "g1", '
        '"errorText": "connect ECONNREFUSED 127.0.0.1:443"}',
        "",
        'data: {"type": "trigger:turn-complete"}',
        "",
    ]
    monkeypatch.setattr(appmod.requests, "get",
                        lambda url, headers=None, stream=False, timeout=None:
                        _FakeStreamResp(lines))
    ev = events(c.post("/api/chat", json={
        "message": "Use the local tools", "mode": "agent", "modality": "text",
        "agent_backend": "arena", "timezone": "Europe/Moscow"}))
    assert ev[0]["type"] == "meta"
    assert recreated == ["agent hit a dead gateway mid-turn"]
    joined = "\n".join(caplog.messages)
    assert "gateway watch: agent call g1 -> gw-dead.example" in joined
    assert "gateway watch: agent call g1 finished ok=False" in joined


def test_gateway_workspace_server_index_and_servers(web, monkeypatch, tmp_path):
    appmod, *_ = web
    monkeypatch.setattr(appmod, "_chosen_ws", lambda: tmp_path)
    monkeypatch.setattr(appmod.CONNECTORS, "ensure_started", lambda timeout=10: {})
    index = appmod._gateway_tool_index()
    tools = index["workspace"]["tools"]
    assert set(tools) == {"ls", "read_file", "search", "write_file",
                          "edit_file", "mkdir", "delete", "run_cmd"}
    assert tools["read_file"]["read_only"] is True
    assert tools["write_file"]["read_only"] is False
    assert tools["ls"]["alias"] == "__workspace__ls"
    # Explicit MCP picks keep the folder unless its own toggle is off.
    assert appmod._gateway_servers({"gateway_servers": ["blender"]}) == ["blender", "workspace", "subagents"]
    assert appmod._gateway_servers(
        {"gateway_servers": ["blender"], "gateway_workspace": False}) == ["blender"]
    monkeypatch.setattr(appmod, "_chosen_ws", lambda: None)
    assert "workspace" not in appmod._gateway_tool_index()
    assert appmod._gateway_servers({"gateway_servers": ["blender"]}) == ["blender"]


def test_gateway_workspace_call_confined_to_folder(web, monkeypatch, tmp_path):
    appmod, *_ = web
    monkeypatch.setattr(appmod, "_chosen_ws", lambda: tmp_path)
    out = appmod._gateway_call_tool("__workspace__write_file",
                                    {"path": "a/b.txt", "content": "hello"})
    assert "Wrote" in out
    assert appmod._gateway_call_tool("__workspace__read_file", {"path": "a/b.txt"}) == "hello"
    assert "b.txt" in appmod._gateway_call_tool("__workspace__ls", {"path": "a"})
    assert "hello" in appmod._gateway_call_tool(
        "__workspace__search", {"pattern": "hello", "path": "."})
    appmod._gateway_call_tool("__workspace__edit_file",
                              {"path": "a/b.txt", "old_text": "hello", "new_text": "bye"})
    assert (tmp_path / "a/b.txt").read_text(encoding="utf-8") == "bye"
    import pytest
    with pytest.raises(PermissionError):
        appmod._gateway_call_tool("__workspace__read_file", {"path": "../outside.txt"})
    with pytest.raises(PermissionError):
        appmod._gateway_call_tool("__workspace__write_file",
                                  {"path": "../evil.txt", "content": "x"})


def test_gateway_workspace_approval_uses_real_tool_names(web, monkeypatch):
    appmod, *_ = web
    seen = {}

    class _Broker:
        def check(self, mode, tool, inside=True, command=""):
            seen["tool"] = tool
            seen["command"] = command
            return "ask"

        def ask(self, info):
            seen["info"] = info
            return "p1"

        def wait(self, pid, timeout):
            return "allow"

    monkeypatch.setattr(appmod, "BROKER", _Broker())
    monkeypatch.setattr(appmod, "_perm_mode", lambda: "default")
    assert appmod._gateway_approve("workspace", "delete", False, {"path": "old.txt"}) is True
    assert seen["tool"] == "delete"
    assert seen["info"]["summary"].startswith("Agent Gateway workspace: delete")
    assert appmod._gateway_approve("workspace", "run_cmd", False, {"cmd": "git status"}) is True
    assert seen["tool"] == "run_cmd" and seen["command"] == "git status"
    # MCP calls keep the coarse grading.
    assert appmod._gateway_approve("blender", "render", False, {}) is True
    assert seen["tool"] == "run_cmd"


def test_gateway_session_key_tracks_tunnel(web, monkeypatch):
    appmod, *_ = web

    class _Mgr:
        def __init__(self, status):
            self._status = status

        def status(self, include_pairing=False):
            return dict(self._status)

    monkeypatch.setattr(appmod, "_gateway", lambda: _Mgr({"state": "off", "url": None}))
    assert appmod._gateway_session_key() == ""
    monkeypatch.setattr(appmod, "_gateway", lambda: _Mgr(
        {"state": "on", "url": "https://a.trycloudflare.com", "pairing": "tok1"}))
    k1 = appmod._gateway_session_key()
    assert k1 and appmod._gateway_session_key() == k1
    monkeypatch.setattr(appmod, "_gateway", lambda: _Mgr(
        {"state": "on", "url": "https://b.trycloudflare.com", "pairing": "tok2"}))
    assert appmod._gateway_session_key() != k1


def test_native_add_voice_choice_sends_stats_without_image_reveal(web, monkeypatch):
    hash_a, hash_b = "c" * 43, "d" * 43
    first = _FakeStreamResp(_lines(
        {"type": "start", "messageId": "assistant-1",
         "messageMetadata": {"nodeId": "node-voice"}},
        {"type": "tool-input-available", "toolCallId": "voice1",
         "toolName": "arena__add_voice",
         "input": {"text": "Choose the voice for this line.", "language": "en-GB",
                   "voice_identity": {"gender": "feminine", "use_case": "narration"}}},
        {"type": "tool-output-available", "toolCallId": "voice1",
         "output": {"status": "awaiting_user_response", "voice_id": "voice-99",
                    "candidates": [{"index": 0, "hash": hash_a},
                                   {"index": 1, "hash": hash_b}]}},
        {"type": "finish-step"},
    ))
    second = _FakeStreamResp(_lines(
        {"type": "data-image-battle-reveal",
         "data": {"requestNodeId": "node-voice", "toolCallId": "voice1",
                  "attribution": [{"index": 0, "model_name": "Not A Voice"}]}},
        {"type": "text-delta", "delta": "Voice selected."},
        {"type": "trigger:turn-complete"},
        start_id=110,
    ))
    appmod, c, gen, result, appends = _native_hitl_setup(
        web, monkeypatch, [first, second])

    choice_event = None
    for raw in gen:
        event = _sse_events_from_raw([raw])[0]
        if event["type"] == "media_choice":
            choice_event = event
            break
    assert choice_event and choice_event["tool"] == "add_voice"
    public = choice_event["media_choice"]
    assert public["kind"] == "voice"
    assert public["text"] == "Choose the voice for this line."
    assert public["language"] == "en-GB"
    assert public["voice_identity"] == {"gender": "feminine", "use_case": "narration"}
    assert [item["url"] for item in public["candidates"]] == [
        f"/api/native-cas/{hash_a}", f"/api/native-cas/{hash_b}"]

    answered = c.post(f"/api/media-choices/{choice_event['id']}", json={
        "selected_index": 1,
        "play_counts": [2, 1],
        "listen_seconds": [3.25, 1.5],
    })
    assert answered.status_code == 200, answered.get_json()
    assert answered.get_json()["voice_id"] == "voice-99"
    collected = _sse_events_from_raw(list(gen))

    assert result["text"] == "Voice selected."
    assert len(appends) == 1
    output = appends[0][1]["payload"]["message"]["parts"][0]["data"][0]["output"]
    assert output == {
        "status": "completed",
        "candidates": [{"index": 0, "hash": hash_a}, {"index": 1, "hash": hash_b}],
        "selected_index": 1,
        "selection_method": "user",
        "voice_id": "voice-99",
        "play_counts": [2, 1],
        "listen_seconds": [3.25, 1.5],
    }
    saved_choice = result["tools"][0]["media_choice"]
    assert saved_choice["voice_id"] == "voice-99"
    assert saved_choice["play_counts"] == [2, 1]
    assert saved_choice["listen_seconds"] == [3.25, 1.5]
    assert all("model_name" not in item for item in saved_choice["candidates"])
    assert any(event["type"] == "media_choice_done" for event in collected)


def test_native_ask_user_input_only_is_shown_answered_and_continued(web, monkeypatch):
    first = _FakeStreamResp(_lines(
        {"type": "start", "messageId": "assistant-1",
         "messageMetadata": {"nodeId": "node-1"}},
        {"type": "tool-input-available", "toolCallId": "q1",
         "toolName": "arena__ask_user",
         "input": {"questions": [{
             "id": "color", "question": "Which color should I use?",
             "options": [
                 {"id": "red", "label": "Red", "description": "Warm"},
                 {"id": "blue", "label": "Blue"}],
             "allowCustomResponse": True,
         }]}},
        {"type": "finish-step"},
    ))
    second = _FakeStreamResp(_lines(
        {"type": "text-delta", "delta": "Blue it is."},
        {"type": "trigger:turn-complete"},
        start_id=90,
    ))
    appmod, c, gen, result, appends = _native_hitl_setup(
        web, monkeypatch, [first, second])

    collected = []
    question = None
    for raw in gen:
        event = _sse_events_from_raw([raw])[0]
        collected.append(event)
        if event["type"] == "question":
            question = event
            break
    assert question and question["question"] == "Which color should I use?"
    assert question["options"] == ["Red — Warm", "Blue"]
    assert c.post(f"/api/questions/{question['id']}", json={"answer": "Blue"}).status_code == 200
    collected.extend(_sse_events_from_raw(list(gen)))

    assert result["text"] == "Blue it is."
    assert result["error"] is None
    assert len(appends) == 1
    hitl_part = appends[0][1]["payload"]["message"]["parts"][0]
    assert hitl_part["type"] == "data-tool-results"
    assert hitl_part["data"] == [{
        "requestNodeId": "node-1", "tool": "ask_user", "toolCallId": "q1",
        "output": {"skipped": False, "answers": [{
            "questionId": "color", "selectedOptionId": "blue",
            "customResponse": None}]},
    }]
    tool_entry = result["tools"][0]
    assert tool_entry["tool"] == "ask_user" and tool_entry["status"] == "ok"
    assert tool_entry["question"] == "Which color should I use?"
    assert tool_entry["answer"] == "Blue"
    assert any(e["type"] == "tool_result" and e.get("id") == "q1" for e in collected)


def test_native_ask_user_with_existing_result_does_not_prompt(web, monkeypatch):
    first = _FakeStreamResp(_lines(
        {"type": "start", "messageId": "assistant-1", "messageMetadata": {"nodeId": "node-1"}},
        {"type": "tool-input-available", "toolCallId": "q1", "toolName": "arena__ask_user",
         "input": {"questions": [{"id": "q", "question": "Already answered?", "options": []}]}},
        {"type": "tool-output-available", "toolCallId": "q1", "output": {"skipped": True, "answers": []}},
        {"type": "finish-step"}, {"type": "trigger:turn-complete"},
    ))
    appmod, c, gen, result, appends = _native_hitl_setup(web, monkeypatch, [first])
    events = _sse_events_from_raw(list(gen))
    assert not any(event["type"] == "question" for event in events)
    assert not appends
    assert result["tools"][0]["status"] == "ok"


def test_gateway_preferences_use_settings_allowlist_and_export_is_filtered(web, monkeypatch):
    appmod, c, cfg, *_ = web
    cfg['session_secret'] = 'do-not-export'
    response = c.post('/api/settings', json={
        'gateway_enabled': True, 'gateway_auto': True,
        'gateway_workspace': True, 'gateway_servers': ['workspace'],
        'session_secret': 'must-not-overwrite',
    })
    assert response.status_code == 200
    assert cfg['gateway_enabled'] is True and cfg['gateway_auto'] is True
    assert cfg['session_secret'] == 'do-not-export'
    exported = c.get('/api/settings/export').get_json()
    assert exported['config']['gateway_enabled'] is True
    assert 'session_secret' not in exported['config']
    exported['config']['session_secret'] = 'malicious'
    response = c.post('/api/settings/import', json=exported)
    assert response.status_code == 200
    assert cfg['session_secret'] == 'do-not-export'


def test_gateway_never_prompts_to_override_a_denied_action(web, monkeypatch):
    appmod, *_ = web
    monkeypatch.setattr(appmod, '_perm_mode', lambda: 'plan')
    monkeypatch.setattr(appmod.BROKER, 'ask', lambda *a, **k: (_ for _ in ()).throw(AssertionError('must not ask')))
    assert appmod._gateway_approve('workspace', 'write_file', False, {'path': 'a.txt'}) is False
    monkeypatch.setattr(appmod, '_perm_mode', lambda: 'auto')
    assert appmod._gateway_approve('workspace', 'run_cmd', False, {'cmd': 'shutdown now'}) is False


def test_native_subagents_use_distinct_gateways_and_file_bridge(web, monkeypatch, tmp_path):
    appmod, *_ = web
    monkeypatch.setattr(appmod, '_chosen_ws', lambda: tmp_path)
    monkeypatch.setattr(appmod, '_perm_mode', lambda: 'auto')
    monkeypatch.setattr(appmod, '_gateway_approve', lambda *a, **k: True)
    monkeypatch.setattr(appmod, '_gateway_tool_index', lambda: {'workspace': appmod._gateway_workspace_index()['workspace']})
    monkeypatch.setattr(appmod, '_gateway_servers', lambda *a: ['workspace', 'subagents'])
    monkeypatch.setattr(appmod, '_save_chat', lambda *a, **k: None)
    seen, stop_event = [], threading.Event()
    class FakeGateway:
        def __init__(self, **kw):
            self.number = len(seen) + 1
            seen.append(self)
        def start(self, servers, wait_seconds=0, **kwargs):
            assert servers == ['workspace']
            return {'state': 'on', 'pairing': f'child-secret-{self.number}'}
        def injection_block(self, extra_note="", compact=False):
            return f'gateway-{self.number} child-secret-{self.number}'
        def stop(self):
            pass
    monkeypatch.setattr(appmod, 'GatewayManager', FakeGateway)
    def native(client, prompt, existing, timezone, result):
        result['text'] = 'report ' + prompt.split(' child-secret-')[1].split('\n')[0]
        if False:
            yield None
        return result
    monkeypatch.setattr(appmod, '_native_agent_run', native)
    (tmp_path / 'task.txt').write_text('inspect tests', encoding='utf8')
    context = {'parent': 'parent', 'root': tmp_path, 'client': object(), 'timezone': None,
               'mode': 'auto', 'parent_stop': stop_event}
    a = appmod._run_native_child('child-a', 'task.txt', context, threading.Event())
    b = appmod._run_native_child('child-b', 'task.txt', context, threading.Event())
    assert len(seen) == 2 and seen[0] is not seen[1]
    assert a != b and (tmp_path / a).is_file() and (tmp_path / b).is_file()
    assert 'inspect tests' not in str(appmod._NATIVE_SUBAGENTS.status('parent'))


def test_native_input_only_question_does_not_wait_for_end_of_open_stream(web, monkeypatch):
    import threading
    first = _FakeStreamResp(_lines(
        {"type": "start", "messageId": "a", "messageMetadata": {"nodeId": "n"}},
        {"type": "tool-input-available", "toolCallId": "q", "toolName": "arena__ask_user",
         "input": {"questions": [{"id": "q", "question": "Choose?", "options": [{"id": "yes", "label": "Yes"}]}]}},
    ))
    closed = threading.Event()
    # Keep the server subscription open after the input event, as with a
    # caught-up stream; never send finish-step or an output.
    original = first.iter_lines
    def open_iter(*args, **kwargs):
        yield from original(*args, **kwargs)
        closed.wait(10)
    first.iter_lines = open_iter
    second = _FakeStreamResp(_lines({"type": "text-delta", "delta": "Done."}, {"type": "trigger:turn-complete"}, start_id=90))
    appmod, c, gen, result, appends = _native_hitl_setup(web, monkeypatch, [first, second])
    try:
        for raw in gen:
            event = _sse_events_from_raw([raw])[0]
            if event['type'] == 'question':
                assert c.post(f"/api/questions/{event['id']}", json={'answer': 'Yes'}).status_code == 200
                break
        else:
            assert False, 'question was not surfaced'
        list(gen)
        assert result['text'] == 'Done.'
        assert appends
    finally:
        closed.set()


def test_engine_close_does_not_block_the_gui_thread_and_rebuilds():
    """Closing the arena.ai window must never freeze the app.

    The old handler cancelled the close and hid the window from a timer:
    both operations are blocking calls onto the GUI thread, which was the
    one thread waiting for the handler to return. The window is now allowed
    to die and the engine rebuilds one on the next call.
    """
    class FakeEvent:
        def __init__(self):
            self.handlers = []

        def __iadd__(self, handler):
            self.handlers.append(handler)
            return self

    class Events:
        def __init__(self):
            self.loaded = FakeEvent()
            self.closing = FakeEvent()
            self.closed = FakeEvent()

    class FakeWin:
        def __init__(self):
            self.events = Events()
            self.hidden = False
            self.on_top = False

        def hide(self):
            self.hidden = True

        def show(self):
            self.hidden = False

        def restore(self):
            pass

        def resize(self, *a):
            pass

        def move(self, *a):
            pass

    eng = BrowserEngine()
    first = FakeWin()
    built = []

    def factory():
        win = FakeWin()
        built.append(win)
        return win

    eng.set_window_factory(factory)
    eng.attach(first, None)
    assert eng.window_alive()

    # The close is allowed to proceed: returning False is what cancelled it
    # and deadlocked the GUI thread.
    assert eng._on_closing() is None
    assert eng._after_close_pane is not None  # hiding happens off-thread

    eng._on_closed()
    assert not eng.window_alive() and not eng.loaded

    # The next call rebuilds a window instead of talking to a dead one.
    assert eng.ensure_window() and eng.window is built[0]
    assert eng.window_alive()


def test_save_chat_survives_a_locked_chat_file(web, monkeypatch):
    """Windows lets antivirus/indexers hold chat.json: the save must retry.

    The field log showed `PermissionError: [WinError 5] chat.json.tmp ->
    chat.json`, which lost the whole turn.
    """
    import os

    appmod, c, *_ = web
    chat_id = "55555555-5555-4555-8555-555555555556"
    calls = {"n": 0}
    real_replace = os.replace

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError(13, "Access is denied")
        return real_replace(src, dst)

    monkeypatch.setattr(appmod.os, "replace", flaky_replace)
    appmod._save_chat(chat_id, title="Locked", messages=[{"role": "user", "text": "Привет"}])
    saved = appmod._load_chat(chat_id)
    assert saved and saved["messages"][0]["text"] == "Привет"
    assert calls["n"] >= 2
    assert not (appmod.CHATS_DIR / chat_id / "chat.json.tmp").exists()


def test_photo_without_text_is_refused_before_it_reaches_arena(web):
    """arena.ai rejects a file with an empty text: ZodError on userMessage.

    Field log of 2026-11-30 (desktop-11.log): the app posted
    ``userMessage.content == ""`` with one image attachment and Arena
    answered HTTP 400 "User message is invalid". The composer must say so
    instead of sending a request that cannot succeed.
    """
    appmod, c, *_ = web
    attachment = [{"name": "image.png", "contentType": "image/png",
                   "url": "https://messages-prod.r2.cloudflarestorage.com/x/image.png"}]
    r = c.post("/api/chat", json={"message": "   ", "attachments": attachment})
    assert r.status_code == 400
    body = r.get_json()
    assert body["code"] == "text_required"
    assert "at least one word" in body["error"]
    # Nothing was sent anywhere: no chat appeared.
    assert not (appmod.CHATS_DIR / (body.get("chat_id") or "-")).exists()
    # The Google track has no such rule (its API accepts an image part alone).
    g = c.post("/api/chat", json={"message": "", "track": "google",
                                  "chat_id": "g-1", "attachments": attachment})
    assert g.get_json().get("code") != "text_required"


def test_google_track_attaches_text_documents_and_reports_unreadable_ones(web, monkeypatch):
    """v6.2.9 (user patch): UTF-8 text files ride into the question as
    instruction blocks; a file that cannot be read or decoded stops the turn
    with a loud google_no_files error instead of a silent drop."""
    appmod, c, *_ = web
    chat_id = "77777777-7777-4777-8777-777777777777"

    class FakeGoogle:
        hl = "ru"

        def __init__(self):
            self.queries = []

        def upload_image(self, blob, mime=""):
            return {"vsrid": "VS", "gsessionid": "GS", "mime": mime or "image/png",
                    "bytes": len(blob)}

        def ask(self, query, image=None, mtid=None, resume=None):
            self.queries.append(query)
            return {"text": "ok", "sources": [], "chars": 2, "elapsed": 0.1,
                    "query": query, "image": bool(image)}

    fake = FakeGoogle()
    monkeypatch.setattr(appmod, "_google_http_client", lambda hl="", cookie="": fake)
    monkeypatch.setattr(appmod.google_http, "GoogleHTTP", lambda *a, **k: fake)

    # 1. unreadable document: loud error, nothing asked
    monkeypatch.setattr(appmod, "_google_download_image",
                        lambda item, limit=None: b"")
    attachment = [{"name": "report.pdf", "contentType": "application/pdf",
                   "url": "https://messages-prod.r2.cloudflarestorage.com/x/report.pdf"}]
    r = c.post("/api/chat", json={"message": "что в файле?", "track": "google",
                                  "chat_id": chat_id, "attachments": attachment})
    body = r.get_data(as_text=True)
    assert "google_no_files" in body and "report.pdf" in body
    assert fake.queries == []
    saved = appmod._load_chat(chat_id)
    assert saved and saved["source"] == "google"
    stored = saved["messages"][0]["attachments"][0]
    assert stored == {"name": "report.pdf", "contentType": "application/pdf",
                      "url": "https://messages-prod.r2.cloudflarestorage.com/x/report.pdf"}

    # 2. UTF-8 text document: rides into the question as an instruction block
    monkeypatch.setattr(appmod, "_google_download_image",
                        lambda item, limit=None: b"step 1: do x")
    chat2 = "77777778-7777-4777-8777-777777777777"
    attachment = [{"name": "instruction.txt", "contentType": "text/plain",
                   "url": "https://messages-prod.r2.cloudflarestorage.com/x/i.txt"}]
    r = c.post("/api/chat", json={"message": "выполни", "track": "google",
                                  "chat_id": chat2, "attachments": attachment})
    assert r.status_code == 200
    assert "google_no_files" not in r.get_data(as_text=True)
    assert len(fake.queries) == 1
    assert "[Attached instruction file: instruction.txt]" in fake.queries[0]
    assert "step 1: do x" in fake.queries[0]


def test_google_track_sends_the_picture_to_google(web, monkeypatch):
    """An attached picture is uploaded to Google and quoted in the question.

    The capture of a real AI mode turn with an image (www.google.com HAR of
    2026-11-30 11:24) shows the channel: ``GET lensfrontend…/v1/gsessionid`` →
    ``POST lensfrontend…/v1/crupload`` → ``GET /async/folif?…&vsrid=…&vit=img``,
    and Google then described the picture. The turn must therefore upload the
    bytes and ask with the reference — never ask a text-only question while the
    UI shows a picture attached.
    """
    appmod, c, *_ = web
    chat_id = "88888888-8888-4888-8888-888888888888"
    calls = {}

    class FakeGoogle:
        hl = "ru"

        def upload_image(self, blob, mime=""):
            calls["upload"] = (len(blob), mime)
            return {"vsrid": "VS", "gsessionid": "GS", "mime": "image/png", "bytes": len(blob)}

        def ask(self, query, image=None, mtid=None, resume=None):
            calls["ask"] = {"query": query, "image": image}
            return {"text": "Да, я вижу изображение.", "sources": [], "chars": 24,
                    "elapsed": 0.4, "query": query, "image": bool(image)}

    monkeypatch.setattr(appmod, "_google_http_client", lambda hl="", cookie="": FakeGoogle())
    monkeypatch.setattr(appmod.google_http, "GoogleHTTP", lambda *a, **k: FakeGoogle())
    monkeypatch.setattr(appmod, "_google_download_image",
                        lambda item, limit=None: b"\x89PNG fake bytes")
    attachment = [{"name": "photo.png", "contentType": "image/png",
                   "url": "https://messages-prod.r2.cloudflarestorage.com/x/photo.png"}]
    r = c.post("/api/chat", json={"message": "что на фото?", "track": "google",
                                  "chat_id": chat_id, "attachments": attachment})
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert "google_no_files" not in body
    assert "Sending the picture to Google" in body
    assert "вижу изображение" in body
    # The picture was uploaded, and the question quoted it.
    assert calls["upload"] == (len(b"\x89PNG fake bytes"), "image/png")
    assert calls["ask"]["image"] == {"vsrid": "VS", "gsessionid": "GS",
                                     "mime": "image/png", "bytes": len(b"\x89PNG fake bytes")}
    assert calls["ask"]["query"].startswith("что на фото?")
    # The transcript keeps the chip the person saw while typing.
    saved = appmod._load_chat(chat_id)
    assert saved["messages"][0]["attachments"][0]["name"] == "photo.png"


def test_google_track_answers_as_text_when_the_upload_fails(web, monkeypatch):
    """A refused upload is a notice next to the answer, not a dead turn."""
    appmod, c, *_ = web
    from arena import google_http

    class FakeGoogle:
        hl = "ru"

        def upload_image(self, blob, mime=""):
            raise google_http.GoogleHTTPError("lens_session_http_403",
                                              "Google's upload service answered HTTP 403.")

        def ask(self, query, image=None, mtid=None, resume=None):
            assert image is None, "a failed upload must not be quoted as sent"
            return {"text": "Ответ без картинки.", "sources": [], "chars": 18,
                    "elapsed": 0.3, "query": query, "image": False}

    monkeypatch.setattr(appmod, "_google_http_client", lambda hl="", cookie="": FakeGoogle())
    monkeypatch.setattr(appmod.google_http, "GoogleHTTP", lambda *a, **k: FakeGoogle())
    monkeypatch.setattr(appmod, "_google_download_image",
                        lambda item, limit=None: (b"\x89PNG bytes", "image/png"))
    r = c.post("/api/chat", json={
        "message": "что на фото?", "track": "google",
        "chat_id": "99999999-9999-4999-8999-999999999999",
        "attachments": [{"name": "photo.png", "contentType": "image/png",
                         "url": "https://messages-prod.r2.cloudflarestorage.com/x/photo.png"}]})
    body = r.get_data(as_text=True)
    assert "did not reach Google" in body
    assert "Ответ без картинки." in body


# --------------------------------------------------------------------------
# Google AI mode with a picture when the *window* answers the turn
# --------------------------------------------------------------------------
GOOGLE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24 + b"field-picture"

GOOGLE_ROUTING = {
    "cell": "lu",
    "task": 39,
    "multimodalUnderstandingLroToken": {
        "id": "lfe-dummy:11111111-2222-3333-4444-555555555555",
        "backend": {"bnsAddress": "/bns/lu/borg/lu/bns/lens-frontend-api/prod.lens-frontend-api/123"},
    },
    "cacheOptions": {"cacheServerCell": "lu"},
}

EXPIRED_CARD = "The uploaded file expired or you don't have access to it."


class FakeGoogleWindow:
    """The Google window, able to run both Lens calls from inside the page."""

    hl = "ru"

    def __init__(self, answers):
        self.window = object()          # a live window: the fallback may use it
        self.answers = list(answers)
        self.loaded = []
        self.shown = 0
        self.sessions = 0
        self.posts = []

    def search_url(self, query, hl=""):
        return "https://www.google.com/search?udm=50&q=" + str(query)

    def load(self, url):
        self.loaded.append(url)

    def show(self):
        self.shown += 1

    def lens_session(self):
        self.sessions += 1
        return {"ok": True, "id": "WIN-UPLOAD-%d" % self.sessions, "gws": "GWS-1",
                "routing": GOOGLE_ROUTING}

    def lens_post(self, body, session_id=""):
        from arena import google_http
        import base64
        self.posts.append((bytes(body), session_id))
        reply = google_http._pb_field_bytes(2, google_http._pb_field_bytes(7, (
            google_http._pb_field_str(1, "blob-%d" % len(self.posts))
            + google_http._pb_field_str(2, "WIN-QUERY-%d" % len(self.posts)))))
        return {"ok": True, "status": 200, "body": base64.b64encode(reply).decode()}

    def _answer_text(self):
        # The first read is the first answer; later reads see the last one.
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def clean_answer(self, raw, query):
        return str(raw or "").strip()


class ThrottledGoogle:
    """Plain HTTPS: the upload works, the question hits Google's JS interstitial."""

    hl = "ru"

    def upload_image(self, blob, mime=""):
        return {"vsrid": "JAR-VSRID", "gsessionid": "JAR-SESSION", "mime": mime,
                "bytes": len(blob), "via": "http"}

    def ask(self, query, image=None, mtid=None, resume=None):
        from arena import google_http
        raise google_http.GoogleHTTPError("throttled", "Google is showing its JS check.")


def _google_window_turn(web, monkeypatch, answers):
    """Run one Google AI mode turn with a picture that the window must answer."""
    from arena import google_http
    appmod, c, *_ = web
    real_sleep = time.sleep
    monkeypatch.setattr(appmod.time, "sleep", lambda seconds: real_sleep(0.05))
    engine = FakeGoogleWindow(answers)
    monkeypatch.setattr(appmod, "GOOGLE_ENGINE", engine)
    monkeypatch.setattr(appmod, "_google_http_client",
                        lambda hl="", cookie="": ThrottledGoogle())
    monkeypatch.setattr(appmod.google_http, "GoogleHTTP", lambda *a, **k: ThrottledGoogle())
    monkeypatch.setattr(appmod, "_google_download_image",
                        lambda item, limit=None: (GOOGLE_PNG, "image/png"))
    chat_id = "aaaaaaaa-bbbb-4ccc-8ddd-%012d" % len(answers)
    response = c.post("/api/chat", json={
        "message": "что на фото?", "track": "google", "chat_id": chat_id,
        "attachments": [{"name": "photo.png", "contentType": "image/png",
                         "url": "https://messages-prod.r2.cloudflarestorage.com/x/photo.png"}]})
    return appmod, engine, response.get_data(as_text=True), google_http


def test_vote_probe_targets_the_chat_route_with_the_router_tree():
    """The action is dispatched against /c/<session>, like the website does.

    Posting it to whatever page the hidden window sits on answers "{}" and
    React then raises "An unexpected response was received from the server".
    """
    eng = BrowserEngine()
    eng.loaded = True
    seen = {}

    def fake_run_script(js):
        seen["js"] = js
        eng._drive_queue.put(("vote", {"ok": True, "result": {"success": True},
                                       "error": None, "trace": ["vote_via=flight_fetch"]}))
        return True

    eng.run_script = fake_run_script
    eng.wait_ready = lambda timeout=0: True
    out = eng._run_vote_probe({"evaluationSessionId": "S1"}, 5, vote_path="/c/S1")
    assert out and out["ok"]
    js = seen["js"]
    assert '"votePath": "/c/S1"' in js
    assert "Next-Router-State-Tree" in js
    assert "%22(evaluation)%22" in js  # the captured router state tree
    assert "x-nextjs-deployment-id" in js  # deployment headers on the retry


def test_pairwise_vote_retries_from_the_chat_page():
    eng = BrowserEngine()
    eng.login_open = False
    eng.ensure_window = lambda: True
    calls = []
    navigated = []

    def probe(args, timeout, vote_path=None):
        calls.append((vote_path, args.get("value")))
        if len(calls) == 1:
            return {"ok": False, "result": None, "trace": ["flight_pass1_err=Route answered {}"],
                    "error": "Route answered {} instead of a flight stream: the action did not run on /c/S9"}
        return {"ok": True, "result": {"success": True, "modelAId": "a", "modelBId": "b"},
                "error": None, "trace": ["vote_via=page_ref"]}

    eng._run_vote_probe = probe
    eng._navigate_for_vote = lambda path, timeout: navigated.append(path) or True
    res = eng.pairwise_vote({"evaluationSessionId": "S9", "value": "tie"})
    assert res["ok"] and res["result"]["success"]
    assert navigated == ["/c/S9"]
    assert calls == [("/c/S9", "tie"), ("/c/S9", "tie")]
    assert res["trace"][0] == "retry_after_navigating_to_chat_page"


def test_pairwise_vote_does_not_navigate_when_the_first_try_works():
    eng = BrowserEngine()
    eng.login_open = False
    eng.ensure_window = lambda: True
    calls = []
    eng._run_vote_probe = lambda args, timeout, vote_path=None: (
        calls.append(vote_path) or
        {"ok": True, "result": {"success": True}, "error": None, "trace": ["vote_via=flight_fetch"]})
    eng._navigate_for_vote = lambda path, timeout: pytest.fail("must not navigate")
    res = eng.pairwise_vote({"evaluationSessionId": "S2", "value": "model_a"})
    assert res["ok"] and calls == ["/c/S2"]


@pytest.mark.parametrize("data,worth", [
    ({"ok": False, "error": "Route answered {} instead of a flight stream"}, True),
    ({"ok": False, "error": "page_ref:An unexpected response was received|flight:{}"}, True),
    ({"ok": False, "error": "UnrecognizedActionError: …"}, False),
    ({"ok": False, "error": "vote_timeout"}, False),
    ({"ok": False, "error": None}, False),
    ({"ok": True, "result": {"success": False, "error": "already voted"}}, False),
])
def test_vote_worth_navigating(data, worth):
    assert BrowserEngine._vote_worth_navigating(data) is worth

# --------------------------------------------------------------------------
# the startup screen: dependencies and accounts, and nothing else
# --------------------------------------------------------------------------
def _checks(client, want_done=True, timeout=8.0):
    deadline = time.time() + timeout
    payload = client.get("/api/bootstrap/checks").get_json()
    while want_done and payload["accounts"]["state"] != "done" and time.time() < deadline:
        time.sleep(0.05)
        payload = client.get("/api/bootstrap/checks").get_json()
    return payload


def _boot_probe(appmod, monkeypatch, arena=True, google=False):
    """Keep the account probe local: no test may spend seconds on the network."""
    appmod.bootstrap.reset_probes()
    monkeypatch.setattr(appmod.bootstrap, "_probe_accounts_default",
                        lambda: {"arena_signed_in": arena, "google_signed_in": google,
                                 "detail": "Arena account signed in"})


def test_boot_screen_is_its_own_page(web):
    """The screen must not depend on the app's own bundle to appear."""
    appmod, c, *_ = web
    r = c.get("/boot")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert "Starting Arena Desktop" in body
    for marker in ('id="deps"', 'id="accounts"', 'id="continue"', 'id="selftest"',
                   "Add a test dependency", 'name="api-token"'):
        assert marker in body, marker
    # The WebView2 profile has served a previous build's file from cache more
    # than once, so the asset is stamped with the running version.
    assert f'boot.js?v={appmod.APP_VERSION}' in body
    assert r.headers["Cache-Control"] == "no-store"


def test_the_old_startup_gate_is_gone(web):
    """The previous screen was removed completely: no markup, no route, no walker."""
    appmod, c, *_ = web
    page = c.get("/").get_data(as_text=True)
    assert "bootGate" not in page and "bootSteps" not in page and "boot-gate" not in page
    assert c.get("/api/readiness").status_code == 404
    js = (Path(__file__).resolve().parent.parent / "arena" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    for dead in ("runBootGate", "BOOT_STEPS", "bootSignInGoogle", "reloadSingleBootStep",
                 "dismissBootGate", "/api/readiness"):
        assert dead not in js, dead
    css = (Path(__file__).resolve().parent.parent / "arena" / "web" / "static" / "style.css").read_text(encoding="utf-8")
    assert ".boot-gate" not in css and ".boot-step" not in css


def test_startup_screen_checks_dependencies_and_accounts(web, monkeypatch, tmp_path):
    appmod, c, *_ = web
    monkeypatch.setattr(appmod.bootstrap.config, "CONFIG_DIR", tmp_path)
    from arena import components
    monkeypatch.setattr(components, "detect", lambda refresh=False: [
        {"id": "webview2", "name": "Microsoft Edge WebView2 Runtime", "installed": True,
         "version": "126.0.2592.68", "purpose": "Renders the app window.",
         "install_kind": "bootstrapper", "source": "Microsoft"},
        {"id": "cloudflared", "name": "cloudflared (Cloudflare Tunnel)", "installed": False,
         "version": None, "purpose": "Agent Gateway tunnel.",
         "install_kind": "download", "source": "github.com/cloudflare/cloudflared"},
    ])
    monkeypatch.setattr(components, "install_status", lambda: {"jobs": {}})
    _boot_probe(appmod, monkeypatch, arena=True, google=False)

    payload = _checks(c)
    assert payload["version"] == appmod.APP_VERSION
    rows = {row["id"]: row for row in payload["checks"]}
    assert rows["webview2"]["kind"] == "dependency" and rows["webview2"]["state"] == "ok"
    assert rows["cloudflared"]["state"] == "warn"
    assert rows["cloudflared"]["install"]["id"] == "cloudflared"
    assert rows["arena"]["kind"] == "account" and rows["arena"]["state"] == "ok"
    assert rows["google"]["signin"] == "google"
    # An optional component and one working account: the screen does not block.
    assert payload["blocked"] is False
    # …and only the two groups the screen promises are reported.
    assert {row["kind"] for row in payload["checks"]} == {"dependency", "account"}


def test_startup_screen_requires_sign_in_when_no_account_works(web, monkeypatch, tmp_path):
    appmod, c, *_ = web
    monkeypatch.setattr(appmod.bootstrap.config, "CONFIG_DIR", tmp_path)
    from arena import components
    monkeypatch.setattr(components, "detect", lambda refresh=False: [])
    monkeypatch.setattr(components, "install_status", lambda: {"jobs": {}})
    _boot_probe(appmod, monkeypatch, arena=False, google=False)
    payload = _checks(c)
    assert payload["blocked"] is True and payload["all_ok"] is False
    accounts = {row["id"]: row for row in payload["checks"] if row["kind"] == "account"}
    assert accounts["arena"]["state"] == "error" and accounts["arena"]["signin"] == "arena"
    assert accounts["google"]["state"] == "error" and accounts["google"]["signin"] == "google"
    assert "separate window" in accounts["arena"]["detail"]


def test_startup_screen_does_not_claim_nobody_is_signed_in_while_probing(web, monkeypatch, tmp_path):
    appmod, c, *_ = web
    monkeypatch.setattr(appmod.bootstrap.config, "CONFIG_DIR", tmp_path)
    from arena import components
    monkeypatch.setattr(components, "detect", lambda refresh=False: [])
    monkeypatch.setattr(components, "install_status", lambda: {"jobs": {}})
    appmod.bootstrap.reset_probes()
    monkeypatch.setattr(appmod.bootstrap, "_probe_accounts_default",
                        lambda: time.sleep(0.4) or {"arena_signed_in": True,
                                                    "google_signed_in": True, "detail": ""})
    payload = c.get("/api/bootstrap/checks").get_json()
    assert payload["accounts"]["state"] == "checking"
    assert payload["blocked"] is False and payload["all_ok"] is False
    accounts = {row["id"]: row for row in payload["checks"] if row["kind"] == "account"}
    assert accounts["arena"]["state"] == "warn" and "Checking" in accounts["arena"]["detail"]


def test_bootstrap_install_refuses_an_unknown_component(web, monkeypatch, tmp_path):
    appmod, c, *_ = web
    monkeypatch.setattr(appmod.bootstrap.config, "CONFIG_DIR", tmp_path)
    from arena import components
    monkeypatch.setattr(components, "detect", lambda refresh=False: [])
    r = c.post("/api/bootstrap/install", json={"id": "not-a-component"})
    assert r.status_code == 404
    assert r.get_json()["ok"] is False


def test_bootstrap_test_dependency_can_be_added_and_installed(web, monkeypatch, tmp_path):
    """The demo dependency proves the whole screen works, and downloads nothing."""
    appmod, c, *_ = web
    monkeypatch.setattr(appmod.bootstrap.config, "CONFIG_DIR", tmp_path)
    from arena import components
    monkeypatch.setattr(components, "detect", lambda refresh=False: [])
    monkeypatch.setattr(components, "install_status", lambda: {"jobs": {}})
    _boot_probe(appmod, monkeypatch)

    assert appmod.bootstrap.SELFTEST_ID not in {row["id"] for row in _checks(c)["checks"]}
    r = c.post("/api/bootstrap/selftest", json={"on": True})
    assert r.status_code == 200 and r.get_json()["selftest"]["on"] is True
    row = next(row for row in _checks(c)["checks"] if row["id"] == appmod.bootstrap.SELFTEST_ID)
    assert row["state"] == "missing"
    assert row["install"]["id"] == appmod.bootstrap.SELFTEST_ID

    r = c.post("/api/bootstrap/install", json={"id": appmod.bootstrap.SELFTEST_ID})
    assert r.status_code == 200 and r.get_json()["ok"] is True
    deadline = time.time() + 8.0
    while time.time() < deadline:
        payload = c.get("/api/bootstrap/components").get_json()
        row = next(x for x in payload["components"] if x["id"] == appmod.bootstrap.SELFTEST_ID)
        if row["state"] == "ok":
            break
        time.sleep(0.05)
    assert row["state"] == "ok" and row["install"] is None
    assert row["label"] == appmod.bootstrap.SELFTEST_LABEL
    # The whole install is one small local file — nothing was downloaded.
    assert list(tmp_path.iterdir()) == [tmp_path / "boot-selftest.json"]

    r = c.post("/api/bootstrap/selftest", json={"on": False})
    assert r.get_json()["selftest"]["on"] is False


def test_bootstrap_signin_opens_the_dedicated_google_window(web, monkeypatch, tmp_path):
    """Sign-in from the screen is its own window, never a jump into Settings."""
    appmod, c, *_ = web
    monkeypatch.setattr(appmod.bootstrap.config, "CONFIG_DIR", tmp_path)
    calls = {}

    class FakeGoogleSignIn:
        window = object()

        def open_sign_in(self, fresh=True):
            calls["fresh"] = fresh

        def watch_sign_in(self, on_signed_in=None, **kwargs):
            calls["watched"] = on_signed_in

    monkeypatch.setattr(appmod, "GOOGLE_ENGINE", FakeGoogleSignIn())
    monkeypatch.setattr(appmod, "_google_accounts_load", lambda: {"current": None, "accounts": []})
    r = c.post("/api/bootstrap/signin", json={"which": "google"})
    assert r.status_code == 200
    payload = r.get_json()
    assert payload["ok"] is True and payload["pending"] is True and payload["window"] == "google"
    # Nothing saved: the jar is wiped so Google cannot sign the person straight
    # back into the session that just failed the check.
    assert calls["fresh"] is True
    assert calls["watched"] is appmod._google_on_signed_in

    # A saved (but unverified) session is kept: wiping it would sign out an
    # account that may well work.
    monkeypatch.setattr(appmod, "_google_accounts_load",
                        lambda: {"current": "g1", "accounts": [{"id": "g1", "cookie": "SID=x"}]})
    c.post("/api/bootstrap/signin", json={"which": "google"})
    assert calls["fresh"] is False


def test_bootstrap_signin_opens_the_arena_window_not_settings(web, monkeypatch):
    appmod, c, *_ = web
    opened = []
    monkeypatch.setattr(appmod, "_engine_on", lambda: True)
    monkeypatch.setattr(appmod.ENGINE, "clear_session_cookies",
                        lambda *a, **k: opened.append("cleared"))
    monkeypatch.setattr(appmod.ENGINE, "open_login", lambda *a, **k: opened.append("login"))
    r = c.post("/api/bootstrap/signin", json={"which": "arena"})
    assert r.status_code == 200
    payload = r.get_json()
    assert payload["ok"] is True and payload["window"] == "arena"
    assert opened == ["cleared", "login"]


def test_bootstrap_signin_says_when_the_windows_are_not_part_of_this_build(web, monkeypatch):
    appmod, c, *_ = web
    monkeypatch.setattr(appmod, "GOOGLE_ENGINE", None)
    monkeypatch.setattr(appmod, "_engine_on", lambda: False)
    google = c.post("/api/bootstrap/signin", json={"which": "google"})
    assert google.status_code == 400
    assert "Arena-Desktop.exe" in google.get_json()["error"]
    arena = c.post("/api/bootstrap/signin", json={"which": "arena"})
    assert arena.status_code == 400
    assert "Arena Desktop" in arena.get_json()["error"]
    unknown = c.post("/api/bootstrap/signin", json={"which": "telegram"})
    assert unknown.status_code == 400


def test_the_screen_leaves_through_the_window_bridge():
    """boot_done() navigates this same window; the sign-in windows stay separate."""
    js = (Path(__file__).resolve().parent.parent / "arena" / "web" / "static" / "boot.js").read_text(encoding="utf-8")
    assert "pywebview.api" in js and "boot_done" in js
    assert "window.location.href = '/'" in js          # a plain browser falls back
    for path in ("'/api/bootstrap/checks'", "'/api/bootstrap/install'",
                 "'/api/bootstrap/signin'", "'/api/bootstrap/selftest'"):
        assert path in js, path
    # The sign-in windows are separate top-level windows; leaving the screen
    # must not take them with it.
    assert "state.blocked" in js and "AUTO_OPEN_MS" in js
    assert "continueBtn.disabled = Boolean(state.blocked);" in js


# --------------------------------------------------------------------------
# dependency checks must not put a console window on screen
# --------------------------------------------------------------------------
def test_version_checks_run_without_a_console_window(monkeypatch):
    """The flash of cmd.exe before the UI existed came from these calls.

    Detecting a component asks console programs for their version (node,
    python, cloudflared). A GUI process that spawns one on Windows gets a
    visible console for the whole call, so the app looked like it was opening
    three terminals before its first pixel.
    """
    import subprocess as _subprocess
    from arena import components

    monkeypatch.setattr(components, "_is_windows", lambda: True)
    kwargs = components._hidden_popen_kwargs()
    assert kwargs["stdin"] is _subprocess.DEVNULL
    # CREATE_NO_WINDOW (0x08000000), or the same bit from the real constant.
    assert kwargs["creationflags"] & 0x08000000
    if hasattr(_subprocess, "STARTUPINFO"):
        info = kwargs["startupinfo"]
        assert info.wShowWindow == 0                    # SW_HIDE
        assert info.dwFlags & _subprocess.STARTF_USESHOWWINDOW

    # Off Windows there is nothing to hide and no flag to pass.
    monkeypatch.setattr(components, "_is_windows", lambda: False)
    assert components._hidden_popen_kwargs() == {"stdin": _subprocess.DEVNULL}


def test_run_version_passes_the_hidden_flags_and_reads_one_line(monkeypatch):
    from arena import components
    seen = {}

    class FakeProc:
        stdout = "v22.1.0\nextra noise"
        stderr = ""

    def fake_run(args, **kwargs):
        seen["args"] = args
        seen["kwargs"] = kwargs
        return FakeProc()

    monkeypatch.setattr(components.subprocess, "run", fake_run)
    monkeypatch.setattr(components, "_is_windows", lambda: True)
    components._version_cache.clear()
    assert components._run_version(["node", "--version"], "node") == "v22.1.0"
    assert seen["args"] == ["node", "--version"]
    assert seen["kwargs"]["creationflags"] & 0x08000000
    assert seen["kwargs"]["timeout"] == 8
    components._version_cache.clear()


def test_the_preflight_reads_the_registry_instead_of_spawning_checks(monkeypatch):
    """Before any window exists, the pre-flight must not run helper processes."""
    from arena import components, desktop
    spawned = []
    monkeypatch.setattr(components, "detect",
                        lambda refresh=False: spawned.append("detect") or [])
    monkeypatch.setattr(components, "webview2_installed", lambda: True)
    monkeypatch.setattr(desktop.sys, "platform", "win32")
    desktop._ensure_webview2()
    assert spawned == []


def test_the_window_starts_on_the_startup_screen(monkeypatch):
    from arena import desktop
    monkeypatch.setattr(desktop.sys, "argv", ["Arena-Desktop.exe"])
    monkeypatch.setitem(desktop.os.environ, "ARENA_BOOT_SCREEN", "1")
    assert desktop._boot_screen_enabled() is True
    monkeypatch.setattr(desktop.sys, "argv", ["Arena-Desktop.exe", "--no-boot"])
    assert desktop._boot_screen_enabled() is False
    monkeypatch.setattr(desktop.sys, "argv", ["Arena-Desktop.exe"])
    monkeypatch.setitem(desktop.os.environ, "ARENA_BOOT_SCREEN", "0")
    assert desktop._boot_screen_enabled() is False
    src = (Path(__file__).resolve().parent.parent / "arena" / "desktop.py").read_text(encoding="utf-8")
    assert 'start_url = f"http://127.0.0.1:{port}/boot"' in src
    assert "def boot_done(self):" in src and "components.webview2_installed()" in src


# --------------------------------------------------------------------------
# v6.7.0: expired accounts, the saved Google session, built-in functions,
#         and MCP servers the agent proposes
# --------------------------------------------------------------------------
def _seed_account_stores(appmod, monkeypatch, tmp_path):
    """One dead and one live saved session per provider, on disk."""
    arena_file = tmp_path / "accounts.json"
    arena_file.write_text(json.dumps({
        "current": "dead1",
        "accounts": [
            {"id": "dead1", "email": "gone@example.com", "name": "Gone",
             "cookie": "sid=dead", "expired": True},
            {"id": "live1", "email": "kept@example.com", "name": "Kept",
             "cookie": "sid=live", "expired": False},
        ],
    }), encoding="utf-8")
    monkeypatch.setattr(appmod, "ACCOUNTS_FILE", arena_file)
    google_file = tmp_path / "google_accounts.json"
    google_file.write_text(json.dumps({
        "current": "gdead",
        "accounts": [
            {"id": "gdead", "email": "gdead@example.com", "cookie": "SID=dead",
             "expired": True, "expired_reason": "Google no longer accepts this session."},
            {"id": "glive", "email": "glive@example.com", "cookie": "SID=live",
             "expired": False},
        ],
    }), encoding="utf-8")
    monkeypatch.setattr(appmod, "GOOGLE_ACCOUNTS_FILE", lambda: google_file)
    return arena_file, google_file


def test_expired_accounts_are_listed_and_purged(web, monkeypatch, tmp_path):
    """Dead sessions get one warning window after load, then one click removes them."""
    appmod, c, *_ = web
    _seed_account_stores(appmod, monkeypatch, tmp_path)

    payload = c.get("/api/accounts/expired").get_json()
    assert [a["id"] for a in payload["arena"]] == ["dead1"]
    assert [a["id"] for a in payload["google"]] == ["gdead"]
    assert payload["google"][0]["expired_reason"]

    result = c.post("/api/accounts/expired/purge", json={}).get_json()
    assert result["removed"] == {"arena": ["dead1"], "google": ["gdead"]}
    assert {a["id"] for a in result["accounts"]} == {"live1"}
    assert {a["id"] for a in result["google_accounts"]} == {"glive"}

    again = c.get("/api/accounts/expired").get_json()
    assert again["arena"] == [] and again["google"] == []
    # The survivor became the current Google session; nothing else was touched.
    assert appmod._google_accounts_load()["current"] == "glive"
    assert appmod._accounts_load()["current"] is None


def test_a_saved_google_session_shows_until_google_disproves_it(web, monkeypatch, tmp_path):
    """'Not signed in' while the person IS signed in was the bug: a rate-limited
    probe is not an answer, and the stored session is the evidence."""
    appmod, c, *_ = web
    _seed_account_stores(appmod, monkeypatch, tmp_path)
    # Only the live account is ours now: drop the expired one from the store.
    store = appmod._google_accounts_load()
    store["accounts"] = [a for a in store["accounts"] if not a.get("expired")]
    store["current"] = "glive"
    appmod._google_accounts_save(store)

    monkeypatch.setattr(appmod, "_google_live_account",
                        lambda: {"signed_in": False, "email": "", "name": "",
                                 "source": "http", "inconclusive": True})
    payload = c.get("/api/google/status").get_json()
    assert payload["signed_in"] is True
    assert payload["account"]["source"] == "stored"
    assert payload["account"]["email"] == "glive@example.com"

    # A clean "signed out" page from Google still wins over the stored session.
    monkeypatch.setattr(appmod, "_google_live_account",
                        lambda: {"signed_in": False, "email": "", "name": "",
                                 "source": "http"})
    payload = c.get("/api/google/status").get_json()
    assert payload["signed_in"] is False


def test_the_startup_account_check_accepts_a_saved_google_session(web, monkeypatch, tmp_path):
    appmod, c, *_ = web
    _seed_account_stores(appmod, monkeypatch, tmp_path)

    class RefusingGoogle:
        def __init__(self, cookie, timeout=None):
            self.cookie = cookie

        def account(self):
            raise RuntimeError("rate limited")

    monkeypatch.setattr(appmod.google_http, "GoogleHTTP", RefusingGoogle)
    monkeypatch.setattr(appmod, "_google_engine", lambda: None)
    result = appmod._check_accounts()
    assert result["google_signed_in"] is True
    assert "saved on this device" in result["detail"]


def test_web_fetch_and_memory_are_built_in_functions_not_connectors(web, monkeypatch):
    """No card, no switch: their tools are plain functions, always callable."""
    appmod, c, *_ = web
    dc = appmod.DESKTOP_CONNECTORS
    slugs = [item["slug"] for item in dc.list_all()["connectors"]]
    assert "web_fetch" not in slugs and "memory" not in slugs
    assert "github" in slugs, "real connectors keep their cards"

    info = dc.get_connector_info("web_fetch")
    assert info["enabled"] is True and info["kind"] == "builtin_function"
    assert dc.is_builtin_enabled("memory") is True
    dc.set_enabled("web_fetch", False)
    assert dc.is_builtin_enabled("web_fetch") is True, "a function has no off switch"

    tools = dc.gateway_index()["desktop_connectors"]["tools"]
    for name in ("fetch_page", "extract_links", "save_note", "list_notes",
                 "search_notes", "delete_note"):
        assert name in tools, name
    assert tools["fetch_page"]["read_only"] is True
    assert tools["save_note"]["read_only"] is False
    assert "built-in function" in tools["fetch_page"]["description"]

    # A direct call reaches the implementation without connector wrapping.
    seen = {}

    def fake_exec(slug, tool, args):
        seen.update(slug=slug, tool=tool, args=args)
        return {"ok": True}

    monkeypatch.setattr(dc, "_exec_builtin", fake_exec)
    out = json.loads(appmod._gateway_desktop_connector_call(
        "save_note", {"key": "k", "content": "v"}))
    assert out["status"] == "success" and out["connector"] == "memory"
    assert seen == {"slug": "memory", "tool": "save_note",
                    "args": {"key": "k", "content": "v"}}


def test_the_agent_can_propose_an_mcp_server_and_the_user_decides(web, monkeypatch):
    appmod, c, *_ = web
    asked = []
    decisions = ["allow"]

    class FakeBroker:
        def ask(self, info):
            asked.append(info)
            return "pid-1"

        def wait(self, pid, timeout):
            return decisions.pop(0)

        def check(self, *a, **k):
            return "ask"

    monkeypatch.setattr(appmod, "BROKER", FakeBroker())
    added = []
    monkeypatch.setattr(appmod.CONNECTORS, "add_cli",
                        lambda name, cmd, env=None, cwd=None, description="":
                        added.append((name, cmd, env)) or {"ok": True})
    monkeypatch.setattr(appmod.CONNECTORS, "connect", lambda name, timeout=30: {"ok": True})

    out = json.loads(appmod._gateway_desktop_connector_call("request_mcp_server", {
        "name": "filesystem", "command": "npx -y @mcp/server-filesystem D:\\work",
        "env": {"TOKEN": "x"}, "reason": "The task needs folder access."}))
    assert out["status"] == "added" and out["server"] == "filesystem"
    assert added and added[0][0] == "filesystem"
    card = asked[0]
    assert card["permission_type"] == "add_mcp_server"
    assert card["mcp_command"].startswith("npx -y")
    assert card["mcp_env"] == {"TOKEN": "x"}

    # Declined means declined: nothing is written, and the agent is told so.
    decisions.append("deny")
    out = json.loads(appmod._gateway_desktop_connector_call("request_mcp_server", {
        "name": "other", "url": "https://localhost:9000/mcp"}))
    assert out["status"] == "declined_by_user"
    assert [a[0] for a in added] == ["filesystem"]

    # A server that already exists is not proposed twice.
    monkeypatch.setattr(appmod.connectors, "configured_servers",
                        lambda: {"filesystem": {"command": "x"}})
    out = json.loads(appmod._gateway_desktop_connector_call("request_mcp_server", {
        "name": "filesystem", "command": "npx -y again"}))
    assert out["status"] == "already_configured"

    # Exactly one of command/url is required.
    out = json.loads(appmod._gateway_desktop_connector_call("request_mcp_server", {
        "name": "both", "command": "x", "url": "https://y/mcp"}))
    assert out["status"] == "error"


def test_request_cards_reach_the_person_during_the_turn():
    """An MCP proposal or a permission the agent raises mid-turn used to sit
    invisible until the turn ended (the broker then timed out). While anything
    is generating the pending decisions are polled, and the render signature
    counts them, so the streaming lane rebuilds and the card shows at once."""
    static = Path(__file__).resolve().parent.parent / "arena" / "web" / "static"
    js = (static / "app.js").read_text(encoding="utf-8")
    poll = js.index("if (!anyGenerationRunning() && !state.remoteBusy) return;")
    window = js[poll:poll + 400]
    assert "loadPermissions({ quiet: true })" in window
    assert "loadQuestions()" in window
    # The signature that decides "full rebuild or token patch" counts the
    # pending cards, otherwise the poll would fetch them and never show them.
    sig = js[js.index("function laneStructureSignature()"):js.index("function laneStructureSignature()") + 2600]
    assert "state.pendingPermissions" in sig and "state.pendingQuestions" in sig


def test_the_three_request_cards_share_one_visual_language():
    """ask_user, the action permission and the MCP proposal are one kind of
    object — the app pausing for a decision — and wear the chat's surfaces."""
    static = Path(__file__).resolve().parent.parent / "arena" / "web" / "static"
    css = (static / "style.css").read_text(encoding="utf-8")
    block = css[css.index("one visual language for everything that asks"):]
    for selector in (".permission-card {", ".question-options .button",
                     ".question-custom .input", ".permission-actions .button-allow",
                     ".permission-actions .button-deny",
                     ".mcp-proposal-card .permission-icon",
                     ".connector-enable-card .permission-icon"):
        assert selector in block, selector
    # The card surface is the chat's own, not the old amber plate.
    card = block[block.index(".permission-card {"):block.index(".permission-card {") + 220]
    assert "#16181a" in card and "#333938" in card
    # Choices are rows inside the card, not pills: full width, left aligned.
    opts = block[block.index(".question-options .button {"):block.index(".question-options .button {") + 420]
    assert "width: 100%" in opts and "justify-content: flex-start" in opts


# --------------------------------------------------------------------------
# v6.9.0: no console box for MCP servers, no per-token rebuild, and a silent
#         Google window no longer reads as "not signed in"
# --------------------------------------------------------------------------
def test_mcp_stdio_servers_spawn_without_a_console_window(monkeypatch):
    """An enabled MCP server is a console program (node, npx, python): spawned
    from a GUI process on Windows it opened an empty cmd box that stayed for
    the whole session. The pipes stay; the box is gone."""
    from arena.tools import mcp as mcp_mod
    import subprocess as _sp

    monkeypatch.setattr(mcp_mod, "_is_windows", lambda: True)
    kwargs = mcp_mod._no_window_kwargs()
    assert kwargs["creationflags"] & 0x08000000          # CREATE_NO_WINDOW
    if hasattr(_sp, "STARTUPINFO"):                      # absent off-Windows
        assert kwargs["startupinfo"].wShowWindow == 0    # SW_HIDE

    monkeypatch.setattr(mcp_mod, "_is_windows", lambda: False)
    assert mcp_mod._no_window_kwargs() == {}

    src = Path(mcp_mod.__file__).read_text(encoding="utf-8")
    assert "**_no_window_kwargs()" in src, "the spawn itself must carry the flags"


def test_the_token_fast_path_actually_engages():
    """`state.streaming` was never assigned, so every token rebuilt the whole
    message list in every mode. The flag is now derived from the lanes."""
    js = (Path(__file__).resolve().parent.parent / "arena" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    assert "function anyLaneStreaming()" in js
    assert "const streamingNow = Boolean(state.streaming) || anyLaneStreaming();" in js
    assert "if (!immediate && streamingNow) {" in js
    assert "if (streamingNow && _laneNodes.size && performance.now() - _lastFullRenderAt < valveMs) {" in js
    assert "if (state.streaming && _laneNodes.size" not in js


def test_a_silent_google_window_falls_back_to_its_last_proven_session(web, monkeypatch):
    """The window is the session the person sees; while it is hidden or
    navigating it cannot answer JS, and the jar probe speaks for another
    session. Its last proven verdict wins over that silence."""
    appmod, c, *_ = web

    class SilentWindow:
        window = object()

        def ready(self):
            return False

        def cached_account(self, max_age=43200.0):
            return {"signed_in": True, "email": "window@example.com",
                    "name": "Window", "source": "window-cached", "window": True}

    monkeypatch.setattr(appmod, "_google_engine", lambda: SilentWindow())
    monkeypatch.setattr(appmod, "_google_http_account", lambda: {"signed_in": False,
                                                                 "inconclusive": True})
    live = appmod._google_live_account()
    assert live["signed_in"] is True and live["source"] == "window-cached"

    # A window that CAN answer still outvotes its own cache.
    class AnsweringWindow(SilentWindow):
        def ready(self):
            return True

        def account(self):
            return {"signed_in": False, "email": "", "name": ""}

    monkeypatch.setattr(appmod, "_google_engine", lambda: AnsweringWindow())
    live = appmod._google_live_account()
    assert live["signed_in"] is False and live["source"] == "window"


def test_a_rate_limited_picture_turn_retries_the_session_that_uploaded_it():
    """desktop-14.log 14:28: the jar upload succeeded, the HTTPS question hit
    the interstitial, and the window — another session — quoted "the uploaded
    file expired" twice. The HTTPS question is now retried before the handover."""
    src = (Path(__file__).resolve().parent.parent / "arena" / "web" / "app.py").read_text(encoding="utf-8")
    start = src.index("            retry = 0\n")
    block = src[start:start + 1900]
    assert "retrying over HTTPS" in block
    assert 'http_error.code == "throttled" and retry < 2' in block
    assert "_google_ask_with_deadline(client, effective, image=image_ref" in block
    assert "http_error = None" in block


class _ComposerEngine:
    """The window, reduced to what the composer route touches."""

    def __init__(self, attach="attached", submit=True, host="www.google.com"):
        self.host = host
        self.calls = []
        self._attach = attach
        self._submit = submit

    def ai_home_url(self, hl="en"):
        self.calls.append(("home", hl))
        return "https://www.google.com/search?udm=50&hl=%s" % hl

    def load(self, url):
        self.calls.append(("load", url))

    def wait_ready(self, timeout=30.0):
        self.calls.append(("wait", timeout))
        return True

    def attach_picture(self, b64, mime, name="picture.png", *, timeout=8.0):
        self.calls.append(("attach", mime, name, len(b64)))
        return self._attach

    def _submit_in_page(self, prompt):
        self.calls.append(("submit", prompt))
        return self._submit

    def lens_session(self, timeout=15.0):
        self.calls.append(("lens_session",))
        raise AssertionError("the composer route must not touch the Lens wire")

    def lens_post(self, body, session_id, *, timeout=40.0):
        self.calls.append(("lens_post",))
        raise AssertionError("the composer route must not touch the Lens wire")


def test_the_picture_button_never_opens_a_native_file_dialog():
    """Clicking Google's picture button clicks a hidden file input, which on
    Windows opens a modal picker this app cannot fill — so the click is
    captured and the file is set on the captured input instead."""
    from arena import google_ai
    src = Path(google_ai.__file__).read_text(encoding="utf-8")
    assert "def attach_picture(" in src
    guard = src[src.index("HTMLInputElement.prototype.click = function ()"):][:400]
    assert "window.__arenaPicker = this" in guard
    assert "DataTransfer" in src and "dt.items.add(file)" in src
    assert "no-window" in src and "picker-timeout" in src
    assert "AI_HOME_URL" in src


def test_a_stopped_turn_stays_stopped_after_the_next_send(web):
    """Field report: stop "continue", wait, type anything — and the old
    continuation kept writing next to the new turn. The send used to CLEAR the
    shared stop event, reviving the thread that was half-way through stopping.
    Sends now ROTATE the events: the old thread keeps its set object."""
    appmod, c, *_ = web
    old = appmod._chat_stop_event("chat-rotate")
    old.set()
    fresh = appmod._chat_stop_rotate("chat-rotate")
    assert fresh is not old and not fresh.is_set() and old.is_set()
    assert appmod._chat_stop_event("chat-rotate") is fresh

    # the winding-down thread captured the old objects: still stopped
    appmod._tl.stop_event, appmod._tl.global_stop = old, appmod._stop
    try:
        assert appmod._stopped() is True
        # a brand-new generation captures the rotated ones: not stopped
        appmod._tl.stop_event, appmod._tl.global_stop = fresh, appmod._stop
        assert appmod._stopped() is False
        # the legacy global stop rotates the same way
        appmod._global_stop_rotate()
        assert appmod._stopped() is False
        appmod._tl.global_stop.set()
        assert appmod._stopped() is True
    finally:
        appmod._tl.stop_event = None
        appmod._tl.global_stop = None


def test_a_stopped_arena_answer_is_quarantined_out_of_the_next_turn(web):
    """Arena can finish or replay the tail of an answer the person stopped
    into the next turn of the same durable session; those records belong to
    the dead turn and are skipped by message id."""
    appmod, c, *_ = web
    appmod._quarantine_message_id("chat-q", "msg-dead")
    appmod._tl.chat_id = "chat-q"
    try:
        assert appmod._msg_quarantined("msg-dead") is True
        assert appmod._msg_quarantined("msg-new") is False
    finally:
        appmod._tl.chat_id = None
    appmod._tl.chat_id = "chat-other"
    try:
        assert appmod._msg_quarantined("msg-dead") is False
    finally:
        appmod._tl.chat_id = None
    src = Path(appmod.__file__).read_text(encoding="utf-8")
    assert "if message_id and _msg_quarantined(message_id):" in src


def test_a_closed_arena_window_is_rebuilt_instead_of_refusing_the_turn(web, monkeypatch):
    """Old code, old bug: a window that was closed or half-open looked exactly
    like "this build has no windows", so native Agent sends and Battle votes
    died with engine_required while the person was literally opening the
    window. Rebuilding is cheap, so the app now waits for it."""
    appmod, c, *_ = web

    class StubEngine:
        def __init__(self, rebuilds):
            self._window_factory = (lambda: object()) if rebuilds else None
            self.waits = 0

        def window_alive(self):
            return False

        def wait_ready(self, timeout=30.0):
            self.waits += 1
            return bool(self._window_factory)

    monkeypatch.setattr(appmod, "_engine_on", lambda: False)
    alive = StubEngine(True)
    monkeypatch.setattr(appmod, "ENGINE", alive)
    assert appmod._engine_ready_for_work(5) is True and alive.waits == 1

    windowless = StubEngine(False)
    monkeypatch.setattr(appmod, "ENGINE", windowless)
    assert appmod._engine_ready_for_work(5) is False
    assert windowless.waits == 0, "a windowless build must fail fast, not wait"

    src = Path(appmod.__file__).read_text(encoding="utf-8")
    for needle in ("sending needs the arena.ai window.",
                   "creating a session needs the arena.ai window.",
                   "the vote is submitted by the arena.ai page itself."):
        block = src[max(0, src.index(needle) - 400):src.index(needle)]
        assert "_engine_ready_for_work" in block, needle


def test_notify_delivers_live_into_running_native_turn(web, monkeypatch):
    """v6.12.8: a note sent while the agent works is appended into the live
    session instead of waiting in the inbox queue."""
    appmod, c = web[0], web[1]
    chat = "01a2167b-0002-711b-9dbb-6d55e1bdc80e"
    sent = {}

    def fake_append(client, addr, pat, payload, part_id=None):
        sent["addr"] = addr
        sent["payload"] = payload
        return {}, 200

    monkeypatch.setattr(appmod, "_native_append", fake_append)
    monkeypatch.setattr(appmod, "_engine_on", lambda: False)
    appmod._native_live_register(chat, {"session_id": "s1",
                                        "trigger_address": "https://arena.ai/agent?c=s1"})
    res = c.post(f"/api/chats/{chat}/notify", json={"text": "use the red frame"}).get_json()
    assert res["delivered"] == "live" and res["count"] == 0
    assert sent["addr"] == "https://arena.ai/agent?c=s1"
    body = sent["payload"]["payload"]["message"]
    assert body["parts"][-1]["text"] == "use the red frame"
    # nothing of MINE queued (other tests may share this chat's inbox)
    assert [i for i in appmod.notify_items(chat)
            if i.get("kind") == "user" and i.get("text") == "use the red frame"] == []
    appmod._native_live_unregister(chat)


def test_notify_falls_back_to_inbox_without_live_turn(web, monkeypatch):
    appmod, c = web[0], web[1]
    chat = "01a2167b-0003-711b-9dbb-6d55e1bdc80e"
    called = []
    monkeypatch.setattr(appmod, "_native_append",
                        lambda *a, **k: called.append(1) or ({}, 200))
    res = c.post(f"/api/chats/{chat}/notify", json={"text": "wait for me"}).get_json()
    assert res.get("delivered") != "live" and res["count"] == 1
    assert called == []  # no live turn: straight to the inbox
    assert appmod.notify_items(chat)[0]["text"] == "wait for me"


def test_notify_falls_back_when_live_append_fails(web, monkeypatch):
    appmod, c = web[0], web[1]
    chat = "01a2167b-0004-711b-9dbb-6d55e1bdc80e"
    monkeypatch.setattr(appmod, "_native_append", lambda *a, **k: ({}, 500))
    monkeypatch.setattr(appmod, "_engine_on", lambda: False)
    appmod._native_live_register(chat, {"session_id": "s2",
                                        "trigger_address": "https://arena.ai/agent?c=s2"})
    res = c.post(f"/api/chats/{chat}/notify", json={"text": "plan b"}).get_json()
    assert res.get("delivered") != "live" and res["count"] == 1
    appmod._native_live_unregister(chat)


class _FakeWinEngine:
    """Stand-in for the GoogleEngine when the window delivers a turn."""

    def __init__(self, answer="window answer",
                 url="https://www.google.com/search?q=t&udm=50&mtid=MT9"):
        self.window = object()
        self.loaded_urls = []
        self.ask_calls = []
        self.shown = 0
        self._answer = answer
        self._url = url

    def load(self, url):
        self.loaded_urls.append(url)

    def wait_ready(self, timeout=30.0):
        return True

    def show(self):
        self.shown += 1

    def page_url(self):
        return self._url

    def ask(self, prompt, *, first=False, hl="en", loaded=False):
        self.ask_calls.append({"prompt": prompt, "first": first, "loaded": loaded})

        def gen():
            yield {"type": "stage", "text": "Google AI mode is writing…"}
            yield {"type": "text", "text": self._answer}
            yield {"type": "done", "text": self._answer, "elapsed": 0.1}
        return gen()


def test_google_window_turn_submits_into_bound_thread():
    """v6.2.4: a throttled follow-up is typed into the loaded thread page."""
    from arena.web import app as appmod
    eng = _FakeWinEngine()
    answer, err = appmod._google_window_turn(
        eng, "follow-up question", "ru",
        load_url="https://www.google.com/search?q=t&udm=50&mtid=MT9", submit=True)
    assert (answer, err) == ("window answer", None)
    assert eng.loaded_urls == ["https://www.google.com/search?q=t&udm=50&mtid=MT9"]
    assert eng.ask_calls[0]["first"] is False and eng.ask_calls[0]["loaded"] is False


def test_google_window_turn_reads_a_page_that_asks_itself():
    """v6.2.4: a loaded URL that carries the question is only read, never re-asked."""
    from arena.web import app as appmod
    eng = _FakeWinEngine()
    answer, err = appmod._google_window_turn(eng, "q", "ru", load_url="https://x/y", submit=False)
    assert answer == "window answer" and err is None
    assert eng.ask_calls[0]["loaded"] is True


def test_google_window_turn_never_raises():
    """v6.2.4: a fallback channel reports, it does not crash the turn."""
    from arena.web import app as appmod

    class Boom:
        window = object()

        def load(self, url):
            raise RuntimeError("no window")
    answer, err = appmod._google_window_turn(Boom(), "q", "ru", load_url="u", submit=True)
    assert answer == "" and "RuntimeError" in err


def test_google_bind_after_window_stores_resume_pairs():
    """v6.2.4: the thread the window wrote into becomes the chat's HTTPS binding."""
    from arena.web import app as appmod
    eng = _FakeWinEngine()

    class Client:
        def threads(self, limit=40):
            return [{"mtid": "MT9", "mstk": "AUtExf9", "csuir": "1", "title": "t",
                     "url": "https://www.google.com/search?q=t&udm=50&mtid=MT9"}]

    appmod._GOOGLE_CHAT_MTID.pop("chatX", None)
    appmod._GOOGLE_CHAT_RESUME.pop("chatX", None)
    try:
        assert appmod._google_bind_after_window("chatX", eng, Client()) == "MT9"
        store = appmod._GOOGLE_CHAT_RESUME["chatX"]
        assert store["mstk"] == "AUtExf9" and store["turn"] == 1
        assert store["url"].endswith("mtid=MT9")
        assert appmod._GOOGLE_CHAT_MTID["chatX"] == "MT9"
    finally:
        appmod._GOOGLE_CHAT_MTID.pop("chatX", None)
        appmod._GOOGLE_CHAT_RESUME.pop("chatX", None)


class _CountingThreadsClient:
    def __init__(self, items):
        self.items = items
        self.calls = 0

    def threads(self, limit=40):
        self.calls += 1
        return list(self.items)[:limit]


def test_google_threads_share_a_one_minute_cache():
    """v6.2.5: discovery+verify+rebind cost one ListThreads call per minute."""
    from arena.web import app as appmod
    appmod._GOOGLE_THREADS_CACHE.clear()
    client = _CountingThreadsClient([{"mtid": "M1", "mstk": "S1"}, {"mtid": "M2"}])
    assert appmod._google_threads(client, 1)[0]["mtid"] == "M1"
    assert appmod._google_threads(client, 5)[1]["mtid"] == "M2"
    assert client.calls == 1
    assert appmod._google_threads(client, 5, fresh=True)[0]["mtid"] == "M1"
    assert client.calls == 2
    appmod._GOOGLE_THREADS_CACHE.clear()


def test_google_discover_and_verify_thread_lifecycle():
    """v6.2.5: first answer binds, a continued answer bumps, a fork rebinds."""
    from arena.web import app as appmod
    appmod._GOOGLE_THREADS_CACHE.clear()
    appmod._GOOGLE_CHAT_MTID.pop("chatY", None)
    appmod._GOOGLE_CHAT_RESUME.pop("chatY", None)
    appmod._GOOGLE_CHAT_FORKED.discard("chatY")
    try:
        client = _CountingThreadsClient([{"mtid": "M1", "mstk": "S1", "csuir": "1",
                                          "url": "u1"}])
        assert appmod._google_discover_thread("chatY", client) == "M1"
        resume = appmod._GOOGLE_CHAT_RESUME["chatY"]
        assert resume["mstk"] == "S1" and resume["turn"] == 1
        appmod._GOOGLE_THREADS_CACHE.clear()
        resume, notice = appmod._google_verify_thread("chatY", client, resume)
        assert notice is None and resume["turn"] == 2
        appmod._GOOGLE_THREADS_CACHE.clear()
        client.items = [{"mtid": "M2", "mstk": "S2", "csuir": "1", "url": "u2"}]
        resume, notice = appmod._google_verify_thread("chatY", client, resume)
        assert notice and "fresh thread" in notice
        assert resume["mtid"] == "M2" and resume["turn"] == 1
        assert appmod._GOOGLE_CHAT_MTID["chatY"] == "M2"
        # the fork is announced once per chat
        appmod._GOOGLE_THREADS_CACHE.clear()
        client.items = [{"mtid": "M3", "mstk": "S3", "csuir": "1", "url": "u3"}]
        resume, notice = appmod._google_verify_thread("chatY", client, resume)
        assert notice is None and resume["mtid"] == "M3"
    finally:
        appmod._GOOGLE_THREADS_CACHE.clear()
        appmod._GOOGLE_CHAT_MTID.pop("chatY", None)
        appmod._GOOGLE_CHAT_RESUME.pop("chatY", None)
        appmod._GOOGLE_CHAT_FORKED.discard("chatY")


def test_google_refresh_cookie_writes_the_fresh_jar_back(tmp_path, monkeypatch):
    """v6.2.5: a stale exported cookie set is replaced from the window jar."""
    import json as _json
    from arena.web import app as appmod
    monkeypatch.setattr(appmod, "GOOGLE_ACCOUNTS_FILE",
                        lambda: tmp_path / "accounts.json")
    (tmp_path / "accounts.json").write_text(_json.dumps(
        {"current": "a1", "accounts": [{"id": "a1", "cookie": "OLD=1"}]}),
        encoding="utf-8")
    appmod._GOOGLE_FRESH_COOKIE.clear()

    class Eng:
        window = object()

        def quiet_now(self):
            return False

        def cookies(self, tries=3):
            return "NEW=2; NID=3"

    try:
        raw = appmod._google_refresh_cookie(Eng())
        assert raw == "NEW=2; NID=3"
        store = _json.loads((tmp_path / "accounts.json").read_text(encoding="utf-8"))
        assert store["accounts"][0]["cookie"] == "NEW=2; NID=3"
        # within the TTL the jar is not read again
        class NoRead(Eng):
            def cookies(self, tries=3):
                raise AssertionError("jar read inside TTL")
        assert appmod._google_refresh_cookie(NoRead()) == "NEW=2; NID=3"
    finally:
        appmod._GOOGLE_FRESH_COOKIE.clear()


def test_google_track_has_no_supervisor_and_no_context_wrapper():
    """v6.2.6: verbatim questions, Direct-style loop, supervisor machinery gone."""
    from pathlib import Path as _Path
    from arena.web import app as appmod
    assert not hasattr(appmod, "_google_compose_query")
    assert not hasattr(appmod, "_supervisor_run")
    assert not hasattr(appmod, "_supervisor_brief")
    assert "supervisor" not in appmod._google_prefs()
    src = _Path(appmod.__file__).read_text(encoding="utf-8")
    block = src[src.index("def _google_track_stream"):]
    assert "effective = message" in block
    # v6.2.9: the user's direct tool cycle through Google AI Mode replaced the
    # Arena _agent_run loop: <tool> XML in, workspace execution, results back
    # into the same thread; attached text files ride as instruction blocks
    assert "agent.parse_tool_calls(current_answer)" in block
    assert "agent.run_tool(call, conv=conv, permission_mode=permission_mode)" in block
    assert "google_client.ask(followup_prompt, resume=True)" in block
    assert "[Attached instruction file:" in block
    assert "Continuing a conversation" not in src
    # v6.2.7: the loop runs silent - no integration announcements in the chat
    assert "Agent integration: the Direct-style" not in src
    # v6.2.8: no supervisor residue anywhere
    assert '"supervisor": bool' not in src
    js = (_Path(__file__).resolve().parents[1]
          / "arena/web/static/app.js").read_text(encoding="utf-8")
    assert "renderGoogleSuperviserPanel" not in js


def test_google_integration_panel_is_direct_style_without_gateway():
    """v6.2.6: the google popover is Direct's minus the gateway block."""
    from pathlib import Path as _Path
    js = (_Path(__file__).resolve().parents[1]
          / "arena/web/static/app.js").read_text(encoding="utf-8")
    assert "googlePrefs.supervisor" not in js
    assert "saveGooglePrefs({ supervisor: next })" not in js
    assert "const needsGateway = !supervisorTrack && activeMode === 'agent';" in js
    assert "Google AI Mode · Direct-style Loop" in js


def test_google_js_interstitial_solver_and_tools_guide():
    """v6.2.10: js_mode/cookie_refresher on the client, local JS solver, guide."""
    from arena import agent as agent_mod
    from arena import google_http as gh
    cookie = ("NID=abc; SID=xyz; HSID=h; SSID=s; APISID=a; SAPISID=p; "
              "__Secure-1PSID=one; __Secure-3PSID=two")
    client = gh.GoogleHTTP(cookie, session=object(), js_mode="token_refresh")
    assert client.js_mode == "token_refresh"
    assert client.cookie_refresher is None
    # no interstitial scripts in the page -> solver says False, no node spawn
    plain = gh.GoogleHTTP(cookie, session=object())
    assert plain.js_mode == "local_js"
    assert plain._solve_js_interstitial("<html><body>hi</body></html>", "https://x") is False
    guide = agent_mod.build_google_tools_guide("/tmp/ws")
    assert "/tmp/ws" in guide and '<tool name="read_file">' in guide
