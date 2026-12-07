"""Qwen web session: silent attach plus a WebView sign-in window. No paste.

The person signs in where they always sign in; the app lifts the session
itself:

- ``attach()`` reads the chat.qwen.ai ``refresh_token`` cookie straight out
  of the cookie stores this machine already has - Chromium-family browsers
  (Chrome/Edge/Brave) through Local State DPAPI key + AES-GCM cookie values,
  Firefox through its plaintext ``cookies.sqlite`` - then rotates a fresh
  access token at auth.qwen.ai and stores the pair in this app's protected
  config (same DPAPI envelope as the arena cookie).
- ``signin_window()`` is the in-app route: when the desktop shell
  (pywebview + Edge WebView2) is running, chat.qwen.ai opens in its own app
  window and the cookie is lifted from that window's jar the moment the
  sign-in lands, exactly like the arena.ai engine does it.

Nothing is ever typed or pasted by hand; the tokens never leave this box.
"""
from __future__ import annotations

import base64
import glob
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from typing import Any, Dict, Optional

from arena import qwen_web
from arena.config import CONFIG_DIR, ensure_config_dir

STORE_OVERRIDE: Optional[str] = None          # tests
_ATTACH_LOCK = threading.Lock()


def _store_path() -> str:
    return STORE_OVERRIDE or str(CONFIG_DIR / "qwen_web.json")


def load_store() -> Dict[str, Any]:
    try:
        path = _store_path()
        if not os.path.exists(path):
            return {}
        from arena import crypto
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read()
        try:
            raw = crypto.unprotect_text(raw)
        except Exception:
            pass
        return json.loads(raw or "{}")
    except Exception:
        return {}


def save_store(store: Dict[str, Any]) -> None:
    ensure_config_dir()
    from arena import crypto
    with open(_store_path(), "w", encoding="utf-8") as fh:
        fh.write(crypto.protect_text(json.dumps(store)))


def client() -> qwen_web.QwenWebClient:
    store = load_store()
    cli = qwen_web.QwenWebClient(store.get("access") or "",
                                 store.get("refresh") or "")
    if not cli.access and not cli.refresh_token:
        raise qwen_web.QwenWebError("No Qwen session yet: sign in through "
                                    "the app's Qwen window.", code="no_session")
    return cli


def status() -> Dict[str, Any]:
    store = load_store()
    return {"connected": bool(store.get("access") or store.get("refresh")),
            "email": store.get("email") or "",
            "source": store.get("source") or "",
            "bridge_chat": store.get("bridge_chat") or ""}


# --------------------------------------------------------------------------
# silent attach: read the refresh_token the browsers already hold
# --------------------------------------------------------------------------
def _dpapi_unprotect(data: bytes) -> Optional[bytes]:
    try:
        import ctypes
        import ctypes.wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", ctypes.wintypes.DWORD),
                        ("pbData", ctypes.POINTER(ctypes.c_char))]

        buf = ctypes.create_string_buffer(data, len(data))
        src = DATA_BLOB(len(data), buf)
        dst = DATA_BLOB()
        if ctypes.windll.crypt32.CryptUnprotectData(
                ctypes.byref(src), None, None, None, None, 0,
                ctypes.byref(dst)):
            out = ctypes.string_at(dst.pbData, dst.cbData)
            ctypes.windll.kernel32.LocalFree(dst.pbData)
            return out
    except Exception:
        return None
    return None


def _decrypt_value(enc: bytes, key: bytes) -> Optional[str]:
    if len(enc) < 16:
        return None
    if enc[:3] in (b"v10", b"v11", b"v20"):
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            return AESGCM(key).decrypt(enc[3:15], enc[15:], None).decode(
                "utf-8", "ignore")
        except Exception:
            return None
    plain = _dpapi_unprotect(enc)
    return plain.decode("utf-8", "ignore") if plain else None


def _chromium_refresh(ud: str) -> Optional[str]:
    ls_file = os.path.join(ud, "Local State")
    if not os.path.isfile(ls_file):
        return None
    try:
        with open(ls_file, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        key = _dpapi_unprotect(
            base64.b64decode(state["os_crypt"]["encrypted_key"])[5:])
        if not key:
            return None
    except Exception:
        return None
    for profile in ["Default"] + [f"Profile {i}" for i in range(1, 6)]:
        cdb = os.path.join(ud, profile, "Cookies")
        if not os.path.isfile(cdb):
            cdb = os.path.join(ud, profile, "Network", "Cookies")
        if not os.path.isfile(cdb):
            continue
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
        try:
            shutil.copy2(cdb, tmp)
            conn = sqlite3.connect(tmp)
            rows = conn.execute(
                "SELECT encrypted_value, value FROM cookies "
                "WHERE name = 'refresh_token' AND host_key LIKE '%qwen.ai%'")
            found = None
            for enc, plain in rows.fetchall():
                if enc and len(enc) > 3:
                    found = _decrypt_value(enc, key)
                elif plain:
                    found = plain
                if found:
                    break
            conn.close()
        except Exception:
            found = None
        finally:
            try:
                os.unlink(tmp)
            except Exception:
                pass
        if found:
            return found
    return None


def _firefox_refresh(profiles_glob: Optional[str] = None) -> Optional[str]:
    patterns = [profiles_glob] if profiles_glob else [
        os.path.expandvars(r"%APPDATA%\Mozilla\Firefox\Profiles\*"),
        os.path.expanduser("~/.mozilla/firefox/*"),
    ]
    for pattern in patterns:
        for profile in glob.glob(pattern):
            cdb = os.path.join(profile, "cookies.sqlite")
            if not os.path.isfile(cdb):
                continue
            tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
            try:
                shutil.copy2(cdb, tmp)
                conn = sqlite3.connect(tmp)
                # Firefox's real table is moz_cookies; older/newer builds have
                # used plain "cookies" too, so try both without assuming.
                row = None
                for table in ("moz_cookies", "cookies"):
                    try:
                        row = conn.execute(
                            f"SELECT value FROM {table} "
                            "WHERE name = 'refresh_token' AND "
                            "(host LIKE '%qwen.ai%' OR baseDomain LIKE '%qwen.ai%')"
                        ).fetchone()
                    except sqlite3.Error:
                        row = None
                    if row:
                        break
                conn.close()
            except Exception:
                row = None
            finally:
                try:
                    os.unlink(tmp)
                except Exception:
                    pass
            if row and row[0]:
                return str(row[0])
    return None


def _chromium_dirs() -> Dict[str, str]:
    return {
        "chrome": os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data"),
        "edge": os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\User Data"),
        "brave": os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\User Data"),
    }


def attach(firefox_glob: Optional[str] = None) -> Dict[str, Any]:
    """Find the refresh_token on this machine, rotate it, store the pair."""
    with _ATTACH_LOCK:
        refresh, source = None, ""
        for name, ud in _chromium_dirs().items():
            if os.path.isdir(ud):
                refresh = _chromium_refresh(ud)
                if refresh:
                    source = name
                    break
        if not refresh:
            refresh = _firefox_refresh(firefox_glob)
            if refresh:
                source = "firefox"
        if not refresh:
            raise qwen_web.QwenWebError(
                "No chat.qwen.ai session found on this machine: sign in "
                "through the app's Qwen window first.", code="no_session")
        cli = qwen_web.QwenWebClient("", refresh)
        cli.refresh()
        me = cli.me()
        store = load_store()
        store.update({"access": cli.access, "refresh": cli.refresh_token,
                      "email": str(me.get("email") or ""),
                      "source": source, "at": time.time()})
        save_store(store)
        return {"ok": True, "email": me.get("email"), "source": source}


# --------------------------------------------------------------------------
# in-app WebView sign-in window
# --------------------------------------------------------------------------
def signin_window() -> Dict[str, Any]:
    try:
        import webview  # pywebview, present in the desktop build only
    except Exception:
        raise qwen_web.QwenWebError(
            "The sign-in window is part of Arena Desktop (Arena-Desktop.exe); "
            "in a plain browser build use the account check on the startup "
            "screen after signing in in any browser.", code="no_webview")

    def _watch(window) -> None:
        deadline = time.time() + 600
        while time.time() < deadline:
            time.sleep(2)
            try:
                jars = window.get_cookies() or []
            except Exception:
                continue
            refresh = ""
            for jar in jars:
                morsel = jar if isinstance(jar, dict) else {}
                for name, value in morsel.items():
                    if name == "refresh_token":
                        refresh = str(value)
                if not refresh and hasattr(jar, "value"):
                    if getattr(jar, "key", "") == "refresh_token":
                        refresh = str(jar.value)
            if not refresh:
                continue
            try:
                cli = qwen_web.QwenWebClient("", refresh)
                cli.refresh()
                me = cli.me()
                store = load_store()
                store.update({"access": cli.access,
                              "refresh": cli.refresh_token,
                              "email": str(me.get("email") or ""),
                              "source": "webview", "at": time.time()})
                save_store(store)
            except Exception:
                continue
            try:
                window.destroy()
            except Exception:
                pass
            return

    window = webview.create_window(
        "Qwen sign-in — Arena Desktop", "https://chat.qwen.ai/",
        width=1100, height=760)
    threading.Thread(target=_watch, args=(window,), daemon=True).start()
    return {"ok": True, "pending": True, "window": "qwen"}
