"""Startup screen: the component rows and the demo dependency (v6.5.0).

The startup gate itself (the ``.boot-gate`` card, its steps and the sign-in
buttons) lives in the UI and is fed by ``/api/readiness``. This module supplies
the part that was missing: **what to do about a component that is not there**.

``component_rows()`` turns ``arena.components.detect()`` plus the running
install jobs into one row per component — state, a human sentence, and an
``install`` descriptor the gate can act on without leaving the screen. Rows
never guess: a component that cannot be installed automatically on this
platform says so instead of offering a button that does nothing.

The *demo dependency* (``arena-selftest``) is deliberately fake. It is missing
until it is installed from the startup screen, so the whole screen can be
verified — detection, Install button, progress bar, green tick — without
uninstalling anything real. It writes one small JSON file and downloads nothing.

Accounts are not checked here: ``app._check_accounts`` already probes arena.ai
and Google and the gate renders its own sign-in buttons from that.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Dict, List, Optional

from arena import config

LOG = logging.getLogger("arena.bootstrap")

STATE_OK = "ok"
STATE_MISSING = "missing"
STATE_WARN = "warn"
STATE_ERROR = "error"
STATE_INSTALLING = "installing"

# Components the startup screen reports on, in the order they are shown.
# ``required`` only decides whether a missing component fails the step (the app
# cannot really work) or is a warning (one feature is unavailable).
BOOT_COMPONENTS: Dict[str, Dict[str, Any]] = {
    "webview2": {"required": True,
                 "why": "renders this window and the arena.ai session"},
    "cloudflared": {"required": False,
                    "why": "Agent Gateway: the tunnel to MCP servers on this PC"},
    "node": {"required": False,
             "why": "local MCP servers started with npx"},
    "python": {"required": False,
               "why": "local MCP servers run as Python scripts"},
}

# The fake dependency used to exercise the screen.
SELFTEST_ID = "arena-selftest"
SELFTEST_LABEL = "Startup self-test (demo dependency)"
SELFTEST_WHY = ("A pretend component that exists only so this screen can be tested: "
                "it stays missing until you install it right here.")
SELFTEST_STEPS = 8
SELFTEST_STEP_SECONDS = 0.18

_selftest_lock = threading.Lock()
_selftest_job: Dict[str, Any] = {"state": "idle", "progress": 0}


# --------------------------------------------------------------------------
# demo dependency
# --------------------------------------------------------------------------

def _selftest_path():
    return config.CONFIG_DIR / "boot-selftest.json"


def selftest_state() -> Dict[str, Any]:
    """Whether the demo dependency is switched on, and whether it is installed."""
    data: Dict[str, Any] = {}
    try:
        raw = json.loads(_selftest_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            data = raw
    except (OSError, ValueError):
        data = {}
    on = bool(data.get("on"))
    installed = bool(data.get("installed_at"))
    with _selftest_lock:
        job = dict(_selftest_job)
    if job.get("state") == "running":
        state, progress = STATE_INSTALLING, int(job.get("progress") or 0)
    elif installed:
        state, progress = STATE_OK, 100
    elif on:
        state, progress = STATE_MISSING, 0
    else:
        state, progress = "off", 0
    return {"on": on, "installed": installed, "state": state, "progress": progress,
            "installed_at": data.get("installed_at")}


def set_selftest(on: bool) -> Dict[str, Any]:
    """Switch the demo dependency on or off (off also removes its install)."""
    path = _selftest_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"on": bool(on), "installed_at": None},
                                   ensure_ascii=False), encoding="utf-8")
    except OSError:
        LOG.exception("could not write the self-test flag")
    with _selftest_lock:
        _selftest_job.update({"state": "idle", "progress": 0})
    return selftest_state()


def _run_selftest_install() -> None:
    # The path is fixed when the install starts, not when it finishes: this
    # runs on its own thread, and by then the caller may have moved on (a test
    # restoring its config directory did exactly that, and the marker file
    # landed in the real one).
    path = _selftest_path()
    for step in range(1, SELFTEST_STEPS + 1):
        time.sleep(SELFTEST_STEP_SECONDS)
        with _selftest_lock:
            _selftest_job.update({"state": "running",
                                  "progress": int(step * 100 / SELFTEST_STEPS)})
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"on": True, "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S")},
                                   ensure_ascii=False), encoding="utf-8")
    except OSError:
        LOG.exception("could not record the self-test install")
        with _selftest_lock:
            _selftest_job.update({"state": "idle", "progress": 0})
        return
    with _selftest_lock:
        _selftest_job.update({"state": "done", "progress": 100})


def start_selftest_install() -> Dict[str, Any]:
    """Install the demo dependency: a short visible progress run, no download."""
    with _selftest_lock:
        if _selftest_job.get("state") == "running":
            return selftest_state()
        _selftest_job.update({"state": "running", "progress": 1})
    threading.Thread(target=_run_selftest_install, daemon=True,
                     name="boot-selftest").start()
    return selftest_state()


def selftest_row(state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    state = state if state is not None else selftest_state()
    row_state = state.get("state")
    if row_state == "off":
        row_state = STATE_MISSING
    detail = (f"Installed at {state.get('installed_at')} — this screen works end to end."
              if row_state == STATE_OK else SELFTEST_WHY)
    return {"id": SELFTEST_ID, "label": SELFTEST_LABEL, "detail": detail,
            "state": row_state, "required": False,
            "progress": int(state.get("progress") or 0),
            "install": {"id": SELFTEST_ID} if row_state != STATE_OK else None}


# --------------------------------------------------------------------------
# real components
# --------------------------------------------------------------------------

def _detect_components() -> List[Dict[str, Any]]:
    try:
        from arena import components
        found = components.detect()
        return found if isinstance(found, list) else []
    except Exception as exc:  # detection must never break the startup screen
        LOG.info("component detection failed: %s: %s", type(exc).__name__, exc)
        return []


def _install_jobs() -> Dict[str, Any]:
    try:
        from arena import components
        return (components.install_status() or {}).get("jobs") or {}
    except Exception as exc:
        LOG.info("component install status failed: %s: %s", type(exc).__name__, exc)
        return {}


def _component_state(info: Dict[str, Any], job: Dict[str, Any], required: bool):
    """(state, detail, progress) for one detected component."""
    job_state = str((job or {}).get("state") or "")
    if job_state in ("running", "installing", "downloading"):
        progress = int((job or {}).get("progress") or 0)
        return STATE_INSTALLING, f"Installing… {progress}%", progress
    if job_state in ("failed", "error"):
        return (STATE_ERROR,
                f"The install failed: {(job or {}).get('error') or 'unknown error'}", 0)
    version = str(info.get("version") or "").strip()
    if info.get("installed"):
        return STATE_OK, (f"{version} — ready" if version else "Installed — ready"), 100
    detail = str(info.get("purpose") or "").strip() or "Not installed."
    if str(info.get("install_kind") or "") == "unsupported":
        # Nothing this screen can do about it, so it must not wall the app off:
        # on Windows a missing WebView2 is already caught before any window
        # exists (arena.desktop._ensure_webview2), and anywhere else the
        # component simply does not apply.
        return (STATE_WARN,
                detail + " There is no automatic install for this platform.", 0)
    return ((STATE_MISSING if required else STATE_WARN),
            f"Not installed. {detail}", 0)


def component_rows(detected: Optional[List[Dict[str, Any]]] = None,
                   jobs: Optional[Dict[str, Any]] = None,
                   selftest: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """One row per component the app uses, plus the demo row when switched on."""
    detected = detected if detected is not None else _detect_components()
    jobs = jobs if jobs is not None else _install_jobs()
    by_id = {str(c.get("id")): c for c in detected if isinstance(c, dict)}
    rows: List[Dict[str, Any]] = []
    for cid, meta in BOOT_COMPONENTS.items():
        info = by_id.get(cid)
        if not isinstance(info, dict):
            continue  # unknown on this platform: nothing to offer
        required = bool(meta.get("required"))
        state, detail, progress = _component_state(info, jobs.get(cid) or {}, required)
        installable = str(info.get("install_kind") or "") not in ("", "unsupported")
        rows.append({
            "id": cid,
            "label": str(info.get("name") or cid),
            "detail": detail,
            "state": state,
            "required": required,
            "progress": progress,
            "source": info.get("source"),
            "install": ({"id": cid, "kind": info.get("install_kind"),
                         "source": info.get("source")}
                        if installable
                        and state in (STATE_MISSING, STATE_ERROR, STATE_WARN) else None),
        })
    state = selftest if selftest is not None else selftest_state()
    if state.get("on") or state.get("state") not in (None, "off"):
        rows.append(selftest_row(state))
    return rows


def components_payload(detected: Optional[List[Dict[str, Any]]] = None,
                       jobs: Optional[Dict[str, Any]] = None,
                       selftest: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """What the gate needs: the rows, and whether any of them is a real problem."""
    selftest = selftest if selftest is not None else selftest_state()
    rows = component_rows(detected, jobs, selftest)
    blocking = [row for row in rows if row.get("required")
                and row["state"] in (STATE_MISSING, STATE_ERROR)]
    pending = [row for row in rows if row["state"] == STATE_INSTALLING]
    attention = [row for row in rows if row["state"] in (STATE_MISSING, STATE_ERROR, STATE_WARN)]
    return {"components": rows,
            "ok": not blocking and not pending,
            "blocking": [row["id"] for row in blocking],
            "attention": [row["id"] for row in attention],
            "installing": [row["id"] for row in pending],
            "selftest": bool(selftest.get("on"))}


def install(cid: str) -> Dict[str, Any]:
    """Start one install: a real component, or the demo dependency."""
    cid = str(cid or "")
    if cid == SELFTEST_ID:
        return {"ok": True, "selftest": start_selftest_install()}
    try:
        from arena import components
        known = {str(c.get("id")) for c in components.detect() if isinstance(c, dict)}
        if cid not in known:
            return {"ok": False, "error": "That component is not known to this app."}
        return {"ok": True, "job": components.start_install(cid)}
    except Exception as exc:
        LOG.exception("could not start the install of %s", cid)
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
