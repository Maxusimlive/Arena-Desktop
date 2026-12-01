"""Connector coverage and network-health regressions (no network needed)."""
import json
import urllib.error
import urllib.request

from arena import desktop_connectors as dc


def make(tmp_path):
    return dc.DesktopConnectorManager(
        mcp_manager=None, workspace_provider=lambda: tmp_path,
        state_path=tmp_path / "state.json", vault_path=tmp_path / "vault.json")


def test_every_connector_exposes_its_service_full_public_api():
    names = {slug: [t["name"] for t in spec.get("tools") or []]
             for slug, spec in dc.BUILTIN_SPECS.items()}
    # Kaggle can now RUN notebooks, not only browse them.
    for tool in ("push_kernel", "kernel_status", "kernel_output", "create_dataset_version"):
        assert tool in names["kaggle"], tool
    for tool in ("write_file", "merge_pull", "create_pull", "trigger_workflow", "create_release"):
        assert tool in names["github"], tool
    for tool in ("upload_text_file", "update_file_text", "move_file", "share_file", "add_comment"):
        assert tool in names["google_drive"], tool
    for tool in ("create_draft", "send_draft", "modify_message_labels", "get_attachment"):
        assert tool in names["gmail"], tool
    for tool in ("edit_message", "delete_message", "forward_message", "download_file"):
        assert tool in names["telegram"], tool
    for tool in ("read_thread", "post_reply", "add_reaction", "upload_file"):
        assert tool in names["slack"], tool
    for tool in ("edit_message", "delete_message", "add_reaction", "list_guilds"):
        assert tool in names["discord"], tool
    for tool in ("query_database", "update_page", "delete_block", "create_comment"):
        assert tool in names["notion"], tool
    total = sum(len(v) for v in names.values())
    assert total >= 100, total
    # every advertised tool has a schema the agent can fill in
    for slug, tools in names.items():
        spec = {t["name"]: t for t in dc.BUILTIN_SPECS[slug].get("tools") or []}
        for name in tools:
            assert "input_schema" in spec[name], f"{slug}.{name}"


def test_unknown_tools_still_fail_and_legacy_tools_still_win(tmp_path, monkeypatch):
    mgr = make(tmp_path)
    mgr.set_enabled("kaggle", True)
    monkeypatch.setattr(dc, "resolve_kaggle_auth", lambda cfg: {"Authorization": "Basic x"})

    def refused(req, timeout=0):
        import io
        raise urllib.error.HTTPError(req.full_url, 404, "nope", {}, io.BytesIO(b'{"error": "nope"}'))

    monkeypatch.setattr(urllib.request, "urlopen", refused)
    out = json.loads(mgr.call_connector_tool("kaggle", "definitely_not_a_tool", {}))
    assert out["status"] == "error" and "Unknown kaggle tool" in out["error"]
    # a legacy tool name still resolves through the legacy branch (it reached
    # the network instead of answering "unknown tool")
    out = json.loads(mgr.call_connector_tool("kaggle", "search_datasets", {"query": "x"}))
    assert out["status"] == "error" and "HTTP 404" in out["error"]


def test_three_region_refusals_turn_the_connector_off_by_itself(tmp_path):
    mgr = make(tmp_path)
    mgr.set_enabled("google_drive", True)
    refused = RuntimeError("HTTP 403: unavailable in your country")
    assert mgr._health_fail("google_drive", refused) is None
    assert mgr._health_fail("google_drive", refused) is None
    note = mgr._health_fail("google_drive", refused)
    assert note and "turned itself OFF" in note
    assert mgr.is_builtin_enabled("google_drive") is False
    assert "Unreachable from this network" in mgr.prompt_status_note()
    # an ordinary server error is not a regional refusal
    assert mgr._health_fail("github", RuntimeError("HTTP 500: boom")) is None
    # and a success resets the counter
    mgr._health["github"] = {"fails": 2, "last": 0.0, "off": False}
    mgr._health_ok("github")
    assert mgr._health["github"]["fails"] == 0


def test_multipart_body_carries_fields_and_files():
    seen = {}

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, *_): return b'{"ok": true}'

    def fake_urlopen(req, timeout=0):
        seen["data"] = req.data
        seen["ctype"] = req.get_header("Content-type")
        return Resp()

    orig = urllib.request.urlopen
    urllib.request.urlopen = fake_urlopen
    try:
        out = dc._http_multipart("https://example.invalid/up",
                                 fields={"kernelMetadata": '{"id": "u/k"}'},
                                 files=[("file1", "nb.ipynb", b"{}")])
    finally:
        urllib.request.urlopen = orig
    assert out == {"ok": True}
    assert seen["ctype"].startswith("multipart/form-data; boundary=")
    boundary = seen["ctype"].split("boundary=")[1].encode()
    assert b"--" + boundary in seen["data"] and seen["data"].endswith(b"--" + boundary + b"--\r\n")
    assert b'name="kernelMetadata"' in seen["data"] and b'name="file1"; filename="nb.ipynb"' in seen["data"]
