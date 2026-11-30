"""The startup screen: dependency rows, account rows, and the demo dependency.

The screen itself is boot.html + boot.js served at /boot; what is asserted here
is the backend that decides what a person can *do* about something that is not
there: a row per dependency and per account, an install only where one is
possible, progress while it runs, a fake dependency that exists purely so the
screen can be verified end to end, and an account probe that may never hammer
the network once per poll.
"""
import time
from pathlib import Path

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
    # No test may reach the network through the accounts probe, and none may
    # leave a cached "signed in" for the next one to pick up.
    bootstrap.reset_probes()
    monkeypatch.setattr(bootstrap, "_probe_accounts_default",
                        lambda: {"arena_signed_in": True, "google_signed_in": True,
                                 "detail": "Arena account signed in", "optional": False})
    yield
    with bootstrap._selftest_lock:
        bootstrap._selftest_job.update({"state": "idle", "progress": 0})
    bootstrap.reset_probes()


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


# --------------------------------------------------------------------------
# the accounts probe: cached, backgrounded, never fatal
# --------------------------------------------------------------------------
def test_accounts_probe_runs_the_check_once_per_poll_window(monkeypatch):
    calls = []

    def fake_check():
        calls.append(1)
        return {"arena_signed_in": True, "google_signed_in": False,
                "detail": "Arena account signed in", "optional": False}

    monkeypatch.setattr(bootstrap, "_probe_accounts_default", fake_check)
    first = bootstrap.accounts_probe()
    second = bootstrap.accounts_probe()
    assert first["state"] == "done" and second["state"] == "done"
    assert len(calls) == 1, "the screen polls every second; the probe must be cached"
    bootstrap.accounts_probe(refresh=True)
    assert len(calls) == 2, "a finished sign-in has to be noticed at once"
    # ...and an expired cache refreshes on its own, so a later one is seen too.
    with bootstrap._probe_lock:
        bootstrap._probes["accounts"]["at"] = time.time() - bootstrap._PROBE_TTL - 1
    bootstrap.accounts_probe()
    assert len(calls) == 3


def test_accounts_probe_never_lets_a_failure_look_like_a_dead_account(monkeypatch):
    def boom():
        raise RuntimeError("could not reach the site")

    monkeypatch.setattr(bootstrap, "_probe_accounts_default", boom)
    result = bootstrap.accounts_probe()
    assert result["state"] == "error"
    assert "could not reach the site" in result["error"]
    # Unknown is not dead: nothing is claimed either way.
    assert result["arena"] is None and result["google"] is None


def test_the_probe_default_uses_the_app_account_check():
    """One source of truth for "is anybody signed in" — the same one Settings uses.

    The fixture replaces the probe, so the file itself is read.
    """
    src = Path(bootstrap.__file__).read_text(encoding="utf-8")
    assert "def _probe_accounts_default" in src
    assert "_check_accounts()" in src


def test_account_rows_offer_sign_in_only_where_a_session_is_proven_dead():
    rows = rows_by_id(bootstrap.account_checks(
        {"state": "done", "arena": True, "google": True, "detail": "", "error": None}))
    assert rows["arena"]["state"] == "ok" and rows["arena"]["signin"] is None
    assert rows["google"]["state"] == "ok" and rows["google"]["signin"] is None

    rows = rows_by_id(bootstrap.account_checks(
        {"state": "done", "arena": True, "google": False, "detail": "", "error": None}))
    assert rows["google"]["state"] == "warn" and rows["google"]["signin"] == "google"
    assert rows["google"]["detail"], "the row has to say what a missing session costs"

    # Nothing works at all: an error, and both rows offer their own window.
    rows = rows_by_id(bootstrap.account_checks(
        {"state": "done", "arena": False, "google": False, "detail": "", "error": None}))
    assert rows["arena"]["state"] == "error" and rows["arena"]["signin"] == "arena"
    assert "separate window" in rows["arena"]["detail"]


def test_account_rows_say_what_is_still_being_checked():
    rows = rows_by_id(bootstrap.account_checks({"state": "checking"}))
    assert rows["arena"]["state"] == "warn"
    assert rows["arena"]["signin"] is None, "a sign-in button while probing is a guess"
    assert "Checking" in rows["arena"]["detail"]

    rows = rows_by_id(bootstrap.account_checks(
        {"state": "error", "error": "TypeError: boom"}))
    assert rows["arena"]["state"] == "warn" and rows["arena"]["signin"] is None
    assert "boom" in rows["arena"]["detail"]


def test_collect_is_the_whole_screen_and_nothing_more():
    payload = bootstrap.collect(detected=DETECTED,
                                jobs={"cloudflared": {"state": "installing", "progress": 30.0}},
                                accounts={"state": "done", "arena": False, "google": False,
                                          "detail": "", "error": None},
                                selftest={"on": False})
    assert set(payload) == {"checks", "dependencies", "accounts", "selftest", "all_ok",
                            "blocked", "checking", "attention", "version"}
    kinds = {row["kind"] for row in payload["checks"]}
    assert kinds == {"dependency", "account"}, "only dependencies and accounts belong here"
    assert len(payload["dependencies"]) == len(DETECTED)
    # One component installs and no account works: nothing may be claimed to be
    # finished, and only the account failure is allowed to wall the app off.
    assert payload["all_ok"] is False and payload["blocked"] is True
    assert payload["checking"] is False
    assert "cloudflared" in payload["attention"]
    installing = rows_by_id(payload["checks"])["cloudflared"]
    assert installing["state"] == "installing" and installing["progress"] == 30.0
    assert installing["install"] is None, "no second install while one is running"


def test_collect_never_blocks_on_a_component_alone():
    """A missing dependency warns; only "no account at all" stops the person."""
    payload = bootstrap.collect(detected=DETECTED, jobs={},
                                accounts={"state": "done", "arena": True, "google": True,
                                          "detail": "", "error": None},
                                selftest={"on": False})
    assert payload["blocked"] is False
    # cloudflared is optional, so it is a warning, not a reason to hold the app.
    assert rows_by_id(payload["dependencies"])["cloudflared"]["state"] == bootstrap.STATE_WARN
    assert payload["attention"] == []
    assert payload["all_ok"] is True


def test_collect_is_still_checking_until_the_probe_answers():
    payload = bootstrap.collect(detected=DETECTED, jobs={},
                                accounts={"state": "checking"}, selftest={"on": False})
    assert payload["checking"] is True
    assert payload["all_ok"] is False and payload["blocked"] is False
