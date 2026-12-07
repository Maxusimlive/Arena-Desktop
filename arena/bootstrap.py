"""The startup screen: dependency and account checks (v6.6.0).

``/boot`` is the page the desktop window opens on. It asks exactly two
questions and shows one row per answer:

1. **Dependencies** — is every component the app can use installed? A missing
   one can be installed from this screen (``components.start_install``), so
   nobody has to open a terminal or dig through Settings first. Detection only
   reads the disk and the registry, and every helper process it does run is
   started windowless — a version check has no business flashing a console.
2. **Accounts** — is at least one saved session actually *working*? The probe
   is the app's own ``_check_accounts`` (arena.ai ``/api/me`` for every saved
   account, then the Google session over HTTPS). It needs the network, so it
   runs once in a background thread and is cached; the screen paints at once
   and fills in as the answers arrive. When nothing works, sign-in is required
   and it happens in a dedicated window — arena.ai's own or Google's — never
   as a jump into Settings.

A *demo dependency* can be switched on from the same screen: a deliberately
fake component that stays missing until it is installed there, so the whole
screen can be verified without uninstalling anything real.

Nothing here blocks or downloads on its own, and an optional component that is
missing never walls the app off — only "no working account" does.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from arena import config

LOG = logging.getLogger("arena.bootstrap")

KIND_DEPENDENCY = "dependency"
KIND_ACCOUNT = "account"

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

_PROBE_TTL = 10.0  # seconds: the screen polls, the network probe must not
_probe_lock = threading.Lock()
_probes: Dict[str, Dict[str, Any]] = {
    "accounts": {"state": "idle", "at": 0.0, "result": None, "error": None},
}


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


# --------------------------------------------------------------------------
# accounts
# --------------------------------------------------------------------------

def _probe_accounts_default() -> Dict[str, Any]:
    """The app's own account probe (arena.ai /api/me + the Google session)."""
    from arena.web import app as web_app
    result = web_app._check_accounts()
    return result if isinstance(result, dict) else {}


def accounts_probe(refresh: bool = False,
                   runner: Optional[Callable[[], Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Cached, background account probe: {"state", "arena", "google", "detail"}.

    ``state`` is ``checking`` while the worker runs, so the screen can say that
    instead of claiming nobody is signed in.
    """
    runner = runner or _probe_accounts_default
    with _probe_lock:
        probe = _probes["accounts"]
        if probe["state"] == "checking":
            return _accounts_view(probe)
        if (probe["state"] == "done" and not refresh
                and (time.time() - probe["at"]) < _PROBE_TTL):
            return _accounts_view(probe)
        probe.update({"state": "checking", "error": None})

    def _work():
        try:
            result = runner() or {}
            with _probe_lock:
                _probes["accounts"].update({"state": "done", "at": time.time(),
                                            "result": result, "error": None})
        except Exception as exc:
            LOG.info("account probe failed: %s: %s", type(exc).__name__, exc)
            with _probe_lock:
                _probes["accounts"].update({"state": "error", "at": time.time(),
                                            "result": None,
                                            "error": f"{type(exc).__name__}: {exc}"})

    threading.Thread(target=_work, daemon=True, name="boot-accounts").start()
    with _probe_lock:
        return _accounts_view(_probes["accounts"])


def reset_probes() -> None:
    """Forget the cached probe (a sign-in window just closed, a test starts)."""
    with _probe_lock:
        _probes["accounts"] = {"state": "idle", "at": 0.0, "result": None, "error": None}


def _accounts_view(probe: Dict[str, Any]) -> Dict[str, Any]:
    result = probe.get("result") or {}
    state = probe.get("state") or "idle"
    if state != "done":
        return {"state": state, "arena": None, "google": None, "qwen": None,
                "error": probe.get("error"), "detail": ""}
    return {"state": "done",
            "arena": bool(result.get("arena_signed_in")),
            "google": bool(result.get("google_signed_in")),
            "qwen": bool(result.get("qwen_signed_in")),
            "error": None,
            "detail": str(result.get("detail") or "")}


def _account_row(which: str, label: str, signed: Optional[bool], state: str,
                 detail: str, blocked: bool) -> Dict[str, Any]:
    if signed is None:
        row_state = STATE_WARN
        if state == "checking":
            row_detail = "Checking the session…"
        elif state == "error":
            # Say what went wrong: "could not check" alone reads like "dead".
            row_detail = f"Could not check this session: {detail}" if detail else (
                "Could not check this session.")
        else:
            row_detail = detail or "Not checked yet."
    elif signed:
        row_state = STATE_OK
        row_detail = detail or "Signed in and answering."
    else:
        # One dead session is a warning while the other works; with nothing
        # working at all it is an error and sign-in becomes required.
        row_state = STATE_ERROR if blocked else STATE_WARN
        row_detail = ("No working session. Sign in — it happens in a separate "
                      "window, your settings stay as they are."
                      if blocked else
                      "Not signed in (the other account still works).")
    return {"kind": KIND_ACCOUNT, "id": which, "label": label, "detail": row_detail,
            "state": row_state,
            # Sign-in is offered only where a session was actually proven dead:
            # while the probe still runs, or when it failed, nobody knows yet and
            # an "Sign in" button would be a guess.
            "signin": which if signed is False else None}


def account_checks(accounts: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    accounts = accounts if accounts is not None else accounts_probe()
    blocked = accounts.get("state") == "done" and not (
        accounts.get("arena") or accounts.get("google"))
    detail = str(accounts.get("detail") or accounts.get("error") or "")
    qwen_detail = detail
    if accounts.get("qwen") is True:
        qwen_detail = "Qwen web session present."
    return [
        _account_row("arena", "arena.ai account", accounts.get("arena"),
                     str(accounts.get("state") or "idle"), detail, blocked),
        _account_row("google", "Google account (Google AI mode)", accounts.get("google"),
                     str(accounts.get("state") or "idle"), detail, blocked),
        # Qwen is optional and never gates startup: pass blocked=False so an
        # absent session reads as a warning with a sign-in button, not an error.
        _account_row("qwen", "Qwen account (chat.qwen.ai — free web brain)",
                     accounts.get("qwen"), str(accounts.get("state") or "idle"),
                     qwen_detail, False),
    ]


# --------------------------------------------------------------------------
# the whole screen
# --------------------------------------------------------------------------

def collect(detected: Optional[List[Dict[str, Any]]] = None,
            jobs: Optional[Dict[str, Any]] = None,
            accounts: Optional[Dict[str, Any]] = None,
            selftest: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Everything the screen renders, plus what it is allowed to do."""
    selftest = selftest if selftest is not None else selftest_state()
    accounts = accounts if accounts is not None else accounts_probe()
    deps = component_rows(detected, jobs, selftest)
    rows = ([dict(row, kind=KIND_DEPENDENCY) for row in deps]
            + account_checks(accounts))

    unresolved = [row for row in deps
                  if row["state"] in (STATE_MISSING, STATE_ERROR, STATE_INSTALLING)]
    no_account = bool(accounts.get("state") == "done"
                      and not (accounts.get("arena") or accounts.get("google")))
    checking = accounts.get("state") in (None, "idle", "checking")

    # Green means: nothing missing or still installing, and at least one
    # account proven to work.
    all_ok = not unresolved and not no_account and not checking
    # Blocked means: sign-in is required before the app may open.
    return {"checks": rows, "dependencies": deps, "accounts": accounts,
            "selftest": bool(selftest.get("on")),
            "all_ok": all_ok, "blocked": bool(no_account), "checking": checking,
            "attention": [row["id"] for row in unresolved],
            "version": None}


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
