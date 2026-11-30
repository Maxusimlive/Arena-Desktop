"""The startup screen's component rows, and the demo dependency.

The gate itself is the UI (index.html + runBootGate + /api/readiness); what is
asserted here is the part that decides what the person can *do* about a
component that is not there: a row per component, an install only where one is
possible, progress while it runs, and a fake dependency that exists purely so
the screen can be verified.
"""
import time

import pytest

from arena import bootstrap


DETECTED = [
    {"id": "webview2", "name": "Microsoft Edge WebView2 Runtime", "installed": True,
     "version": "126.0.2592.68", "purpose": "Renders the app window.",
     "install_kind": "bootstrapper", "source": "Microsoft"},
    {"id": "cloudflared", "name": "cloudflared (Cloudflare Tunnel)", "installed": False,
     "version": None, "purpose": "Agent Gateway tunnel.",
     "install_kind": "download", "source": "github.com/cloudflare/cloudflared"},
    {"id": "node", "name": "Node.js", "installed": True, "version": "v22.1.0",
     "purpose": "npx MCP servers.", "install_kind": "winget", "source": "winget"},
]

OFF = {"on": False, "state": "off", "progress": 0, "installed": False, "installed_at": None}


@pytest.fixture(autouse=True)
def clean_state(tmp_path, monkeypatch):
    """The demo flag lives on disk and its job in the module: reset both."""
    monkeypatch.setattr(bootstrap.config, "CONFIG_DIR", tmp_path)
    with bootstrap._selftest_lock:
        bootstrap._selftest_job.update({"state": "idle", "progress": 0})
    yield
    with bootstrap._selftest_lock:
        bootstrap._selftest_job.update({"state": "idle", "progress": 0})


def rows_by_id(rows):
    return {row["id"]: row for row in rows}


def test_rows_report_what_is_installed():
    by_id = rows_by_id(bootstrap.component_rows(DETECTED, {}, OFF))
    assert by_id["webview2"]["state"] == bootstrap.STATE_OK
    assert "126.0.2592.68" in by_id["webview2"]["detail"]
    assert by_id["webview2"]["install"] is None
    assert by_id["node"]["state"] == bootstrap.STATE_OK
    # Optional and missing: a warning that still offers the install.
    assert by_id["cloudflared"]["state"] == bootstrap.STATE_WARN
    assert by_id["cloudflared"]["install"]["id"] == "cloudflared"
    assert by_id["cloudflared"]["required"] is False
    # The demo dependency is off, so it is not listed at all.
    assert bootstrap.SELFTEST_ID not in by_id


def test_a_missing_required_component_is_reported_as_missing():
    detected = [dict(DETECTED[0], installed=False, version=None), DETECTED[1], DETECTED[2]]
    row = rows_by_id(bootstrap.component_rows(detected, {}, OFF))["webview2"]
    assert row["state"] == bootstrap.STATE_MISSING
    assert row["required"] is True
    assert row["install"]["id"] == "webview2"
    payload = bootstrap.components_payload(detected, {}, OFF)
    assert payload["ok"] is False
    assert payload["blocking"] == ["webview2"]


def test_an_optional_gap_never_blocks_the_gate():
    payload = bootstrap.components_payload(DETECTED, {}, OFF)
    assert payload["ok"] is True
    assert payload["blocking"] == []
    assert payload["attention"] == ["cloudflared"]


def test_a_component_that_cannot_be_installed_here_never_walls_the_app_off():
    """No install possible here: say so, but let the person in.

    On Windows a missing WebView2 is caught before any window exists
    (arena.desktop._ensure_webview2); anywhere else the component does not
    apply. Blocking on something the screen cannot fix would be a dead end.
    """
    detected = [dict(DETECTED[0], installed=False, version=None, install_kind="unsupported")]
    row = rows_by_id(bootstrap.component_rows(detected, {}, OFF))["webview2"]
    assert row["state"] == bootstrap.STATE_WARN
    assert row["install"] is None
    assert "no automatic install" in row["detail"]
    payload = bootstrap.components_payload(detected, {}, OFF)
    assert payload["ok"] is True and payload["blocking"] == []
    assert payload["attention"] == ["webview2"]


def test_an_installing_component_shows_its_progress():
    jobs = {"cloudflared": {"state": "running", "progress": 42}}
    row = rows_by_id(bootstrap.component_rows(DETECTED, jobs, OFF))["cloudflared"]
    assert row["state"] == bootstrap.STATE_INSTALLING
    assert row["progress"] == 42
    assert row["install"] is None
    assert "42%" in row["detail"]
    payload = bootstrap.components_payload(DETECTED, jobs, OFF)
    assert payload["ok"] is False and payload["installing"] == ["cloudflared"]


def test_a_failed_install_is_reported_as_an_error():
    jobs = {"cloudflared": {"state": "failed", "error": "checksum mismatch"}}
    row = rows_by_id(bootstrap.component_rows(DETECTED, jobs, OFF))["cloudflared"]
    assert row["state"] == bootstrap.STATE_ERROR
    assert "checksum mismatch" in row["detail"]
    assert row["install"]["id"] == "cloudflared"


def test_the_demo_dependency_is_missing_until_it_is_installed_here():
    """The test dependency: the screen can be verified without touching anything real."""
    assert bootstrap.selftest_state()["on"] is False

    bootstrap.set_selftest(True)
    row = rows_by_id(bootstrap.component_rows(DETECTED, {}))[bootstrap.SELFTEST_ID]
    assert row["state"] == bootstrap.STATE_MISSING
    assert row["install"]["id"] == bootstrap.SELFTEST_ID
    assert row["label"] == bootstrap.SELFTEST_LABEL

    bootstrap.start_selftest_install()
    assert bootstrap.selftest_state()["state"] == bootstrap.STATE_INSTALLING

    deadline = time.time() + 6.0
    state = bootstrap.selftest_state()
    while time.time() < deadline:
        state = bootstrap.selftest_state()
        if state["state"] == bootstrap.STATE_OK:
            break
        time.sleep(0.05)
    assert state["state"] == bootstrap.STATE_OK and state["installed_at"]
    row = rows_by_id(bootstrap.component_rows(DETECTED, {}))[bootstrap.SELFTEST_ID]
    assert row["state"] == bootstrap.STATE_OK and row["install"] is None
    assert "works end to end" in row["detail"]

    # Switching it off removes the demo row again.
    bootstrap.set_selftest(False)
    assert bootstrap.SELFTEST_ID not in rows_by_id(bootstrap.component_rows(DETECTED, {}))


def test_install_routes_the_demo_dependency_and_refuses_strangers(monkeypatch):
    started = []
    from arena import components
    monkeypatch.setattr(components, "detect", lambda refresh=False: DETECTED)
    monkeypatch.setattr(components, "start_install",
                        lambda cid: started.append(cid) or {"ok": True, "id": cid})

    assert bootstrap.install("cloudflared")["ok"] is True
    assert started == ["cloudflared"]

    stranger = bootstrap.install("not-a-component")
    assert stranger["ok"] is False and "not known" in stranger["error"]

    demo = bootstrap.install(bootstrap.SELFTEST_ID)
    assert demo["ok"] is True and demo["selftest"]["state"] == bootstrap.STATE_INSTALLING


def test_detection_problems_never_break_the_screen(monkeypatch):
    """A registry that cannot be read must not stop the app from starting."""
    from arena import components

    def boom(*args, **kwargs):
        raise OSError("registry unavailable")

    monkeypatch.setattr(components, "detect", boom)
    monkeypatch.setattr(components, "install_status", boom)
    assert bootstrap.component_rows() == []
    payload = bootstrap.components_payload()
    assert payload["ok"] is True and payload["components"] == []
