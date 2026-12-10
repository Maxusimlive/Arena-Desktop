"""
Flask web backend for Arena.ai desktop client.
Serves the web UI and proxies chat requests to arena.ai.
"""

import copy
import difflib
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import queue
import secrets
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

from flask import Flask, Response, jsonify, request, send_file, send_from_directory, stream_with_context

# Add parent to path for arena imports
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from arena.config import (
    BASE_URL,
    CHATS_DIR,
    COOKIE_FILE,
    CONFIG_DIR,
    ensure_config_dir,
    load_config,
    save_config,
)
from arena.api import ArenaClient, extract_bearer_token, fetch_cookies_via_cdp
from arena.models import (sync_models, get_models_for_modality, get_router_model,
                          get_auto_agent_model, model_input_support,
                          model_can_receive_attachment, ORG_COLOR_MAP)
from arena.auth import detect_installed_browsers, parse_cookie_input
from arena import bootstrap, google_http
from arena.deep_links import parse_deep_link

import base64
import ctypes
import ctypes.wintypes
import re
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
import codecs
import functools
import html
import http.server
import io
import mimetypes
import urllib.parse

import requests
from datetime import datetime, timezone


def _dpapi_decrypt(data: bytes):
    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.wintypes.DWORD),
                     ("pbData", ctypes.POINTER(ctypes.c_char))]
    p = ctypes.create_string_buffer(data, len(data))
    bi = DATA_BLOB(len(data), p)
    bo = DATA_BLOB()
    if ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(bi), None, None, None, None, 0, ctypes.byref(bo)
    ):
        result = ctypes.string_at(bo.pbData, bo.cbData)
        ctypes.windll.kernel32.LocalFree(bo.pbData)
        return result
    return None


def _decrypt_cookie_val(enc: bytes, key: bytes):
    if len(enc) < 16:
        return None
    if enc[:3] in (b'v10', b'v11', b'v20'):
        nonce = enc[3:15]
        ct = enc[15:]
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            return AESGCM(key).decrypt(nonce, ct, None).decode('utf-8', errors='ignore')
        except Exception:
            return None
    d = _dpapi_decrypt(enc)
    return d.decode('utf-8', errors='ignore') if d else None


def _extract_browser_cookies():
    dirs = {
        'chrome': os.path.expandvars(r'%LOCALAPPDATA%\Google\Chrome\User Data'),
        'edge': os.path.expandvars(r'%LOCALAPPDATA%\Microsoft\Edge\User Data'),
        'brave': os.path.expandvars(r'%LOCALAPPDATA%\BraveSoftware\Brave-Browser\User Data'),
    }
    for name, ud in dirs.items():
        if not os.path.isdir(ud):
            continue
        r = _try_chromium_cookies(ud)
        if r:
            return r
    return None


def _try_chromium_cookies(ud):
    ls_file = os.path.join(ud, 'Local State')
    if not os.path.isfile(ls_file):
        return None
    try:
        with open(ls_file, 'r', encoding='utf-8') as f:
            ls = json.load(f)
        ek = base64.b64decode(ls['os_crypt']['encrypted_key'])[5:]
        key = _dpapi_decrypt(ek)
        if not key:
            return None
    except Exception:
        return None

    for profile in ['Default'] + [f'Profile {i}' for i in range(1, 6)]:
        cdb = os.path.join(ud, profile, 'Cookies')
        if not os.path.isfile(cdb):
            continue
        tmp = tempfile.NamedTemporaryFile(suffix='.db', delete=False).name
        try:
            shutil.copy2(cdb, tmp)
            conn = sqlite3.connect(tmp)
            rows = conn.execute(
                "SELECT name, encrypted_value FROM cookies WHERE host_key LIKE '%arena.ai%'"
            ).fetchall()
            conn.close()
        except Exception:
            continue
        finally:
            try:
                os.unlink(tmp)
            except Exception:
                pass

        cookies = {}
        for cname, cval in rows:
            if cval and len(cval) > 3:
                v = _decrypt_cookie_val(cval, key)
                if v:
                    cookies[cname] = v
        if 'arena-auth-prod-v1.0' in cookies:
            return '; '.join(f'{k}={v}' for k, v in cookies.items())
    return None

def _find_preview_url(val):
    if isinstance(val, dict):
        for k in ("sandboxUrl", "previewUrl", "deploymentUrl", "deployUrl", "webUrl"):
            if k in val and isinstance(val[k], str) and val[k].startswith("http"):
                return val[k]
        for v in val.values():
            r = _find_preview_url(v)
            if r:
                return r
    elif isinstance(val, list):
        for item in val:
            r = _find_preview_url(item)
            if r:
                return r
    return None


from arena import agent, components, connectors, contracts, crypto, desktop_connectors, economy, history_sync, native_agent, own_api, permissions, qwen_session, qwen_web, workspace
from arena.gateway import GatewayManager
from arena.native_subagents import NativeSubagentPool
from arena.api import generate_uuidv7
from arena.auth import get_clipboard_text
from arena.engine import ENGINE

_overrides = contracts.load_overrides()
MODE_API_MAP = dict(contracts.UI_MODES)
MODALITY_API_MAP = dict(contracts.UI_MODALITIES)
VALID_API_MODES = contracts.API_MODES
VALID_API_MODALITIES = ("chat", "webdev", "search", "image", "video")
BROKER = permissions.PermissionBroker()
CONNECTORS = connectors.ConnectorManager(lambda: _panel_workspace_root())
DESKTOP_CONNECTORS = desktop_connectors.DesktopConnectorManager(CONNECTORS, lambda: _panel_workspace_root())
_stop = threading.Event()
_generation_lock = threading.Lock()
_active_generations = 0
_active_chat_ids: set = set()
_chat_stops: dict = {}
_chat_setup_lock = threading.Lock()
_chat_file_lock = threading.RLock()
_last_webdev: dict = {}


def _generation_started(chat_id: str = None) -> None:
    global _active_generations
    with _generation_lock:
        _active_generations += 1
        if chat_id:
            _active_chat_ids.add(str(chat_id))


def _generation_finished(chat_id: str = None) -> None:
    global _active_generations
    with _generation_lock:
        _active_generations = max(0, _active_generations - 1)
        if chat_id:
            _active_chat_ids.discard(str(chat_id))
    if chat_id:
        _notify("Arena Desktop", "A chat finished generating.", "done")


# Desktop shell (tray) installs a toast callback here: fn(title, text, kind)
# with kind "done" (a generation finished) or "question" (the model waits
# for an answer).  The web headless server leaves it None.
NOTIFY_HOOK = None

# The desktop shell installs both values before its window opens.  A second
# process launched by an arenadesktop:// link proves it is the same local
# user by reading the random token from the per-user instance file; the
# hook then shows the existing window and hands it the validated link.
INSTANCE_TOKEN = None
DEEP_LINK_HOOK = None


def _notify(title: str, text: str, kind: str = "done") -> None:
    hook = NOTIFY_HOOK
    if hook is None:
        return
    try:
        hook(title, text, kind)
    except Exception:
        LOG.exception("notify hook failed")


def _generation_active() -> bool:
    with _generation_lock:
        return _active_generations > 0


def _chat_generating(chat_id: str) -> bool:
    with _generation_lock:
        return str(chat_id) in _active_chat_ids


def _generating_chat_ids() -> list:
    with _generation_lock:
        return sorted(_active_chat_ids)


def _chat_stop_event(chat_id: str) -> threading.Event:
    with _generation_lock:
        event = _chat_stops.get(str(chat_id))
        if event is None:
            event = threading.Event()
            _chat_stops[str(chat_id)] = event
        return event


def _chat_stop_rotate(chat_id: str) -> threading.Event:
    """Replace the chat's stop event with a fresh, unset one.

    The OLD event object stays with the generation thread that captured it
    when it started. Clearing the shared event on a new send — what this used
    to do — revived a thread that was half-way through stopping: it woke up,
    kept writing the previous turn ("continue") next to the new one, and no
    matter what the person typed next, the old continuation kept arriving.
    """
    with _generation_lock:
        event = threading.Event()
        _chat_stops[str(chat_id)] = event
        return event


def _global_stop_rotate() -> threading.Event:
    """Same rotation for the legacy stop-everything event."""
    global _stop
    with _generation_lock:
        _stop = threading.Event()
        return _stop


# A stopped Arena answer can still be replayed into the next turn of the same
# durable session (the service finishes or re-sends its tail). Message ids
# quarantined at stop time are skipped until the session moves on.
_MSG_QUARANTINE: dict = {}  # chat id -> set of stopped Arena message ids


def _quarantine_message_id(chat_id, message_id) -> None:
    chat_id, message_id = str(chat_id or ""), str(message_id or "")
    if not chat_id or not message_id:
        return
    with _generation_lock:
        bucket = _MSG_QUARANTINE.setdefault(chat_id, set())
        bucket.add(message_id)
        while len(bucket) > 64:
            bucket.pop()


def _msg_quarantined(message_id) -> bool:
    message_id = str(message_id or "")
    chat_id = str(getattr(_tl, "chat_id", None) or "")
    if not message_id or not chat_id:
        return False
    with _generation_lock:
        return message_id in _MSG_QUARANTINE.get(chat_id, ())


def _stopped() -> bool:
    """Stop check for the chat being generated on this request thread.

    Both events live in thread-local storage, captured when the generation
    started, so parallel chats stop independently AND a thread that was told
    to stop stays stopped: a newer send rotates the shared events instead of
    clearing them, and never revives the old thread."""
    globe = getattr(_tl, "global_stop", None)
    if globe is not None and globe.is_set():
        return True
    event = getattr(_tl, "stop_event", None)
    return bool(event is not None and event.is_set())

if getattr(sys, 'frozen', False):
    _base = Path(sys._MEIPASS)
else:
    _base = Path(__file__).parent
STATIC_DIR = _base / "arena" / "web" / "static" if getattr(sys, 'frozen', False) else Path(__file__).parent / "static"

app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")


def _diag_trace(fn):
    return fn

_API_TOKEN = secrets.token_urlsafe(32)

APP_VERSION = "6.15.6"

# How many Arena message ids a chat remembers for the stream replay guard.
# It used to be 40, which a single backlog cycle (899 records in the field)
# overran completely; the cap now only bounds the size of chat.json.
_SEEN_MSG_IDS_CAP = 600

# How often a continued session gets the FULL gateway manual instead of the
# compact credential card (see the send path in /api/chats/<id>/messages).
_GATEWAY_MANUAL_EVERY = 8

# The WebView2 profile survives updates, so index.html's asset URLs are
# stamped with the running version at serve time (see `index()`).
_ASSET_VERSION_RE = re.compile(r"""(app\.js|boot\.js|style\.css)\?v=[0-9][^"']*""")

# One tick of every polling loop that waits on something outside the request
# (a question the person has to answer, a permission, a preview URL). It is a
# named constant, not a literal `1`, so a test can shorten *the wait* without
# touching `time.sleep` itself: `test_iter_records_idle_bounds_a_silent_stream`
# asserts on three seconds of silence in a stream, and a blanket patch would
# answer a different question than the one it asks.
POLL_TICK = 1.0


@app.after_request
def _no_store_ui(resp):
    # The desktop WebView2 profile persists across EXE updates; never let it
    # serve a stale index/app.js from a previous build on the same localhost URL.
    if request.path == "/" or request.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp

# Global client instance
_client: Optional[ArenaClient] = None
_conversation_history: list = []
_ui_mode = 'battle'
_ui_modality = 'auto'
_current_chat_id: Optional[str] = None

_UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')


def _validate_chat_id(chat_id: str) -> bool:
    return bool(_UUID_RE.match(chat_id))


def _transcript_shape(messages) -> str:
    """Compact shape of a transcript for the log: roles, text and tools.

    "The chat is empty after a refresh" cannot be diagnosed from a message
    count alone — this says which turns exist, whether they carry text and
    how many tool/media cards each one holds.
    """
    if not isinstance(messages, list):
        return "none"

    def describe(item) -> str:
        if not isinstance(item, dict):
            return "?"
        tools = item.get("tools") if isinstance(item.get("tools"), list) else []
        media = sum(1 for tool in tools if isinstance(tool, dict)
                    and isinstance(tool.get("media_choice") or tool.get("mediaChoice"), dict))
        text = " ".join(str(item.get("text") or "").split())
        return (f"{str(item.get('role') or '?')[:4]}:text={len(text)}"
                + (f",b={len(str(item.get('text_b') or ''))}" if "text_b" in item else "")
                + (f",tools={len(tools)}" if tools else "")
                + (f",media={media}" if media else "")
                + (",id" if item.get("remote_id") else ""))

    # v6.12.20: head AND tail. Printing only the first 40 entries hid exactly
    # the part that mattered - a refreshed chat appends its duplicates at the
    # end, so the field log showed the start of the pile and never its growth.
    head, tail = 12, 12
    if len(messages) <= head + tail:
        parts = [describe(item) for item in messages]
    else:
        parts = [describe(item) for item in messages[:head]]
        parts.append(f"…{len(messages) - head - tail} more…")
        parts.extend(describe(item) for item in messages[-tail:])
    return f"{len(messages)} turns | " + "; ".join(parts)


def _wire_files_summary(files) -> list:
    """Describe the attachment parts about to go on the wire — metadata only.

    Photo/file sends are rejected by arena.ai with a bare ``ZodError: User
    message is invalid`` that names nothing, so the log has to say exactly
    which shape we sent: the part keys, the media type, the size and the URL
    (host + path, never a data: payload).
    """
    out = []
    for item in files or []:
        if not isinstance(item, dict):
            out.append({"invalid": type(item).__name__})
            continue
        url = item.get("url")
        url_desc = ""
        if isinstance(url, str):
            if url.startswith("data:"):
                url_desc = f"data:{len(url)}b"
            else:
                parsed = urlparse(url)
                url_desc = (parsed.netloc or "relative") + parsed.path[:120]
        out.append({
            "keys": sorted(item.keys()),
            "mediaType": item.get("mediaType") or item.get("contentType"),
            "filename": str(item.get("filename") or item.get("name") or "")[:80],
            "size": item.get("size"),
            "url": url_desc[:200],
            "url_type": type(url).__name__,
        })
    return out


def _save_chat(chat_id: str, title: str, messages: list,
               mode: str = 'battle', modality: str = 'auto',
               model_a: str = None, model_b: str = None, eval_id: str = None,
               source: str = None, tools_guide: bool = None,
               agent_backend: str = None, native: dict = None,
               mcp_guide_hash: str = None, memory_hash: str = None,
               pending_digest: str = None, parent_id: str = None,
               delegate_guide: bool = None, gateway_session: str = None,
               account_id: str = None, supervisor_of: str = None):
    with _chat_file_lock:
        if not _validate_chat_id(chat_id):
            return
        chat_dir = CHATS_DIR / chat_id
        chat_dir.mkdir(parents=True, exist_ok=True)
        chat_file = chat_dir / "chat.json"
        now = datetime.now(timezone.utc).isoformat()
        existing = {}
        if chat_file.exists():
            try:
                existing = json.loads(chat_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        data = {
            "id": chat_id,
            "title": title,
            "account_id": existing.get("account_id") or account_id or _current_account_id(),
            "created_at": existing.get("created_at", now),
            "updated_at": now,
            "mode": mode,
            "modality": modality,
            "model_a": model_a,
            "model_b": model_b,
            "eval_id": eval_id,
            "source": source or existing.get("source") or "local",
            "tools_guide": bool(tools_guide) if tools_guide is not None else bool(existing.get("tools_guide")),
            "mcp_guide_hash": mcp_guide_hash if mcp_guide_hash is not None else existing.get("mcp_guide_hash"),
            "memory_hash": memory_hash if memory_hash is not None else existing.get("memory_hash"),
            "pending_digest": pending_digest if pending_digest is not None else existing.get("pending_digest"),
            "parent_id": (parent_id or None) if parent_id is not None else existing.get("parent_id"),
            "supervisor_of": (supervisor_of or None) if supervisor_of is not None else existing.get("supervisor_of"),
            "delegate_guide": bool(delegate_guide) if delegate_guide is not None else bool(existing.get("delegate_guide")),
            "agent_backend": agent_backend or existing.get("agent_backend"),
            "gateway_session": gateway_session if gateway_session is not None else existing.get("gateway_session"),
            "native": native if native is not None else existing.get("native"),
            "messages": messages,
        }
        # Atomic replace: readers (chat list, parallel chats) never see a
        # half-written file. Windows lets another process (antivirus, a
        # search indexer, the WebView reading the file) hold chat.json for a
        # moment, and os.replace then dies with PermissionError [WinError 5]
        # — the chat is lost even though the bytes were already written.
        # Retry briefly, then fall back to a uniquely named temp file, then
        # to a direct write: losing the message history is the last resort.
        payload = json.dumps(data, ensure_ascii=False, indent=1)
        tmp_file = chat_dir / "chat.json.tmp"
        tmp_file.write_text(payload, encoding="utf-8")
        for attempt in range(6):
            try:
                os.replace(tmp_file, chat_file)
                return
            except PermissionError:
                if attempt == 0:
                    LOG.warning("chat %s: save blocked by another process; retrying", chat_id[:8])
                time.sleep(0.1 * (attempt + 1))
            except OSError:
                LOG.exception("chat %s: could not replace chat.json", chat_id[:8])
                break
        try:
            fallback = chat_dir / f"chat.json.{int(time.time() * 1000)}.tmp"
            os.replace(tmp_file, fallback)
            os.replace(fallback, chat_file)
            LOG.info("chat %s: saved via a second temp file", chat_id[:8])
            return
        except OSError:
            LOG.exception("chat %s: fallback replace failed too", chat_id[:8])
        try:
            chat_file.write_text(payload, encoding="utf-8")
            LOG.warning("chat %s: saved with a direct (non-atomic) write", chat_id[:8])
        except OSError:
            LOG.exception("chat %s: SAVE FAILED — the last turn may be missing", chat_id[:8])
        finally:
            try:
                if tmp_file.exists():
                    tmp_file.unlink()
            except OSError:
                pass


def _load_chat(chat_id: str) -> Optional[dict]:
    if not _validate_chat_id(chat_id):
        return None
    chat_file = CHATS_DIR / chat_id / "chat.json"
    if not chat_file.exists():
        return None
    try:
        return json.loads(chat_file.read_text(encoding="utf-8"))
    except Exception:
        return None


def _chat_visible(data: dict, current_id, first_id) -> bool:
    """A local chat belongs to the account that created it.  Chats saved
    before multi-account support (no account_id) belong to the first
    account ever signed in, matching how they were created."""
    owner = data.get("account_id") or first_id
    if owner is None:
        return True
    return current_id is not None and owner == current_id


def _list_chats() -> list:
    if not CHATS_DIR.exists():
        return []
    store = _accounts_load()
    current_id, first_id = store.get("current"), _first_account_id(store)
    chats = []
    for d in CHATS_DIR.iterdir():
        if not d.is_dir():
            continue
        f = d / "chat.json"
        if not f.exists():
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if not _chat_visible(data, current_id, first_id):
                continue
            chats.append({
                "id": data.get("id", d.name),
                "title": data.get("title", "Untitled"),
                "updated_at": data.get("updated_at", ""),
                "mode": data.get("mode"),
                "modality": data.get("modality"),
                "eval_id": data.get("eval_id"),
                "parent_id": data.get("parent_id"),
                "source": data.get("source") or "local",
                "message_count": len(data.get("messages", [])),
                "external_url": data.get("external_url") or "",
                "imported": bool(data.get("imported")),
            })
        except Exception:
            pass
    chats.sort(key=lambda c: c.get("updated_at", ""), reverse=True)
    # Sub-agent child chats nest under their parent instead of flooding the
    # list; a child whose parent is gone (or on another account) stands alone.
    by_id = {c["id"]: c for c in chats}
    for c in chats:
        c["children"] = []
    top = []
    for c in chats:
        pid = c.get("parent_id")
        if pid and pid != c["id"] and pid in by_id:
            by_id[pid]["children"].append(
                {"id": c["id"], "title": c["title"], "updated_at": c["updated_at"],
                 "mode": c.get("mode")})
        else:
            top.append(c)
    return top


def _orphan_children(parent_id: str) -> None:
    """Sub-agent chats outlive a deleted parent as ordinary chats."""
    if not CHATS_DIR.exists():
        return
    for d in CHATS_DIR.iterdir():
        f = d / "chat.json"
        if not f.exists():
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if data.get("parent_id") == parent_id:
            _save_chat(data.get("id", d.name), title=data.get("title") or "Conversation",
                       messages=data.get("messages") or [], mode=data.get("mode") or "direct",
                       modality=data.get("modality") or "text", model_a=data.get("model_a"),
                       model_b=data.get("model_b"), eval_id=data.get("eval_id"),
                       tools_guide=bool(data.get("tools_guide")),
                       agent_backend=data.get("agent_backend"), parent_id="")


def _find_chat_by_eval(eval_id: str) -> Optional[dict]:
    if not eval_id:
        return None
    direct = _load_chat(eval_id)
    if direct and direct.get("eval_id") == eval_id:
        return direct
    if not CHATS_DIR.exists():
        return None
    for directory in CHATS_DIR.iterdir():
        if not directory.is_dir():
            continue
        data = _load_chat(directory.name)
        if data and data.get("eval_id") == eval_id:
            return data
    return None


def _delete_chat(chat_id: str) -> bool:
    if not _validate_chat_id(chat_id):
        return False
    chat_dir = CHATS_DIR / chat_id
    if chat_dir.exists() and chat_dir.is_dir():
        shutil.rmtree(chat_dir)
        return True
    return False


def _read_cookie_file() -> Optional[str]:
    try:
        if not COOKIE_FILE.exists():
            return None
        stored = COOKIE_FILE.read_text(encoding="utf-8").strip()
        cookie = crypto.decode_cookie(stored)
        if cookie and crypto.DPAPI_AVAILABLE and not crypto.is_protected(stored):
            try:
                COOKIE_FILE.write_text(crypto.protect_text(cookie), encoding="utf-8")
            except Exception:
                pass
        return cookie or None
    except Exception:
        return None


def _write_cookie_file(cookie: str) -> None:
    ensure_config_dir()
    COOKIE_FILE.write_text(crypto.protect_text(str(cookie or "")), encoding="utf-8")


def get_client() -> ArenaClient:
    """The app's Arena session.

    ``allow_cdp`` is off: the desktop build drives arena.ai in its own WebView
    window, so probing for a debugging Chrome on 9222 is pure latency — and a
    port that accepts a connection and then stalls delayed the first chat by
    seconds, which reads as the app freezing.
    """
    global _client
    if _client is None:
        _client = ArenaClient(cookie_str=_read_cookie_file())
    return _client


def _catalog_fetch_json():
    """Fetch the model catalog through the signed-in session.

    The anonymous endpoint answers 403, and sync used to swallow that and
    serve the disk cache forever - new models (e.g. Kimi K3.1 Pro) never
    reached the picker.  _arena_get_json uses the browser engine when
    present and the account session otherwise, exactly like the website.
    """
    data, error, status = _arena_get_json(contracts.PATHS["catalog"], timeout=20)
    if error or data is None or (status and status >= 400):
        raise RuntimeError(f"model catalog fetch failed: {error or status}")
    return data


def _catalog_models(force: bool = False) -> list:
    try:
        try:
            models = sync_models(force=force, fetch_json=_catalog_fetch_json)
        except TypeError:
            models = sync_models(force=force)
    except Exception:
        return []
    return models if isinstance(models, list) else []


def _selection_error(ui_mode: str, ui_modality: str) -> Optional[str]:
    if ui_mode not in MODE_API_MAP:
        return f"Invalid mode: {ui_mode}"
    if ui_modality not in MODALITY_API_MAP:
        return f"Invalid modality: {ui_modality}"
    try:
        contracts.validate_ui_selection(ui_mode, ui_modality)
    except ValueError as e:
        return str(e)
    return None


def _allowed_model_ids(ui_mode: str, ui_modality: str) -> set:
    api_modality = contracts.api_modality(ui_modality)
    return {str(m.get("model_id", m.get("id", "")))
            for m in get_models_for_modality(_catalog_models(), api_modality, mode=ui_mode)
            if m.get("model_id", m.get("id"))}


def _auto_agent_model(preferred_id: str = None, required_inputs: tuple = ()) -> Optional[dict]:
    return get_auto_agent_model(_catalog_models(), preferred_id=preferred_id,
                                required_inputs=tuple(required_inputs or ()))


def _catalog_model_by_id(model_id) -> Optional[dict]:
    if model_id in (None, ""):
        return None
    target = str(model_id)
    for model in _catalog_models() or []:
        if str(model.get("model_id", model.get("id", ""))) == target:
            return model
    return None


def _attachment_kinds(attachments) -> tuple:
    kinds = []
    for item in attachments or []:
        if not isinstance(item, dict):
            continue
        media = str(item.get("contentType") or item.get("mediaType") or item.get("media_type") or "")
        kind = "image" if media.lower().startswith("image/") else "file"
        if kind not in kinds:
            kinds.append(kind)
    return tuple(kinds)


def _model_attachment_error(model_id, attachments, label="The selected model") -> Optional[str]:
    if not attachments or not model_id:
        return None
    model = _catalog_model_by_id(model_id)
    if not model:
        return None
    for item in attachments:
        if not isinstance(item, dict):
            continue
        media = str(item.get("contentType") or item.get("mediaType") or item.get("media_type") or "")
        if model_can_receive_attachment(model, media) is False:
            kinds = _attachment_kinds(attachments)
            noun = ("image and file attachments" if set(kinds) == {"image", "file"}
                    else "image attachments" if kinds == ("image",) else "file attachments")
            name = model.get("name") or model.get("displayName") or model_id
            return (f"{label} ({name}) does not accept {noun}. "
                    "Choose a compatible model or remove the attachment.")
    return None


# ---------- Static serving ----------

@app.route("/favicon.ico")
def favicon():
    """Quiet the 404 browsers log for a tab icon this app does not ship."""
    return "", 204


@app.route("/")
def index():
    page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    page = page.replace("</head>", f'<meta name="api-token" content="{_API_TOKEN}">\n</head>', 1)
    # The WebView2 profile survives updates and has served a previous build's
    # app.js from cache more than once, so the cache-bust query is stamped
    # with the running version here instead of being a string somebody has to
    # remember to edit inside index.html.
    page = _ASSET_VERSION_RE.sub(lambda m: f"{m.group(1)}?v={APP_VERSION}", page)
    return page, 200, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}


@app.route("/boot")
def boot_screen():
    """The startup screen: dependencies and accounts, before the app itself.

    The desktop window loads this first (``arena.desktop.main``) and navigates
    to "/" once everything is ready — or once the person accepts what is
    missing. It is its own page on purpose: it must not depend on the 16k-line
    app.js parsing, and it must be visible even when the app behind it cannot
    start. The API token is injected the same way as on "/" so the screen can
    install a component or open a sign-in window.
    """
    page = (STATIC_DIR / "boot.html").read_text(encoding="utf-8")
    page = page.replace("</head>",
                        f'<meta name="api-token" content="{_API_TOKEN}">\n</head>', 1)
    page = _ASSET_VERSION_RE.sub(lambda m: f"{m.group(1)}?v={APP_VERSION}", page)
    return page, 200, {"Content-Type": "text/html; charset=utf-8",
                       "Cache-Control": "no-store"}


@app.route("/api/bootstrap/checks")
def api_bootstrap_checks():
    """The whole startup screen: one row per dependency and per account."""
    payload = bootstrap.collect()
    payload["version"] = APP_VERSION
    return jsonify(payload)


@app.route("/api/bootstrap/signin", methods=["POST"])
def api_bootstrap_signin():
    """Sign in from the startup screen — always in its own dedicated window.

    The point of the screen is that nobody is thrown into Settings: the
    arena.ai window or the Google window opens on the provider's own sign-in
    page, and this screen notices the session on its next poll.
    """
    which = str((request.get_json(silent=True) or {}).get("which") or "").strip().lower()
    if which == "google":
        engine = _google_engine()
        if engine is None:
            return jsonify({"ok": False,
                            "error": "The Google window is part of Arena-Desktop.exe."}), 400
        store = _google_accounts_load()
        has_cookie = any(isinstance(a, dict) and a.get("cookie")
                         for a in (store.get("accounts") or []))
        # A stored but unverified session is kept: wiping the jar would sign
        # the person out of an account that may well work.
        engine.open_sign_in(fresh=not has_cookie)
        try:
            engine.watch_sign_in(_google_on_signed_in)
        except Exception:
            LOG.exception("could not watch the Google sign-in window")
        bootstrap.accounts_probe(refresh=True)
        return jsonify({"ok": True, "pending": True, "window": which})
    if which == "arena":
        if not _engine_on():
            return jsonify({"ok": False,
                            "error": "The sign-in window is part of Arena Desktop "
                                     "(Arena-Desktop.exe)."}), 400
        try:
            _sync_current_account_cookie(get_client().cookie_str)
        except Exception:
            pass
        _me_cache.update(t=0.0, user=None, err=None)
        ENGINE.clear_session_cookies()
        ENGINE.open_login()
        bootstrap.accounts_probe(refresh=True)
        return jsonify({"ok": True, "pending": True, "window": which})
    if which == "qwen":
        # Preferred: the in-app WebView window. If the desktop shell isn't
        # running (plain browser build), fall back to lifting the cookie from
        # the browsers already on this machine — still no paste.
        try:
            result = qwen_session.signin_window()
            bootstrap.accounts_probe(refresh=True)
            return jsonify({"ok": True, "pending": True, "window": which})
        except qwen_web.QwenWebError:
            pass
        try:
            result = qwen_session.attach()
            bootstrap.accounts_probe(refresh=True)
            return jsonify({"ok": True, "pending": False,
                            "email": result.get("email"),
                            "source": result.get("source"), "window": which})
        except qwen_web.QwenWebError as exc:
            return jsonify({"ok": False, "error": exc.message}), 400
    return jsonify({"ok": False, "error": "Unknown sign-in target."}), 400


@app.route("/api/bootstrap/components")
def api_bootstrap_components():
    """Component rows for the startup screen, with the install progress.

    The gate polls this while an install runs, so the row can show a bar
    instead of a button that appears to do nothing.
    """
    payload = bootstrap.components_payload()
    payload["version"] = APP_VERSION
    return jsonify(payload)


@app.route("/api/bootstrap/install", methods=["POST"])
def api_bootstrap_install():
    """Install a component the startup screen reported as missing."""
    cid = str((request.get_json(silent=True) or {}).get("id") or "")
    result = bootstrap.install(cid)
    return jsonify(result), (200 if result.get("ok") else 404)


@app.route("/api/bootstrap/selftest", methods=["POST"])
def api_bootstrap_selftest():
    """Switch the demo dependency on/off, or install it ({"install": true}).

    The demo dependency exists so the startup screen itself can be verified:
    it is missing until it is installed from that screen, and it downloads
    nothing.
    """
    data = request.get_json(silent=True) or {}
    if data.get("install"):
        return jsonify({"ok": True, "selftest": bootstrap.start_selftest_install()})
    return jsonify({"ok": True, "selftest": bootstrap.set_selftest(bool(data.get("on")))})


# ---------- API routes ----------

_me_cache = {"t": 0.0, "user": None, "err": None}


def _engine_on() -> bool:
    # A closed arena.ai window is rebuilt on demand, so "attached" is the
    # honest answer here; `window is not None` went stale after the user
    # closed the verification window and disabled votes, sends and cookie
    # reads until the app was restarted.
    alive = getattr(ENGINE, "window_alive", None)
    return bool(alive()) if callable(alive) else ENGINE.window is not None


def _engine_ready_for_work(timeout: float = 30.0) -> bool:
    """The arena.ai window exists, or could be rebuilt in time.

    A window that is closed or half-way through being (re)opened used to look
    exactly like "this build has no windows at all": native Agent sends,
    session creation and Battle votes answered ``engine_required`` and died,
    although rebuilding the window is cheap and ``wait_ready`` does it by
    itself. Only a windowless build (browser/preview) has nothing to rebuild.
    """
    if _engine_on():
        return True
    if getattr(ENGINE, "_window_factory", None) is None:
        return False  # a windowless build has nothing to rebuild: fail fast
    try:
        return bool(ENGINE.wait_ready(timeout))
    except Exception:
        LOG.exception("engine: wait_ready crashed while rebuilding the window")
        return False


def _perm_mode() -> str:
    # Automations run unattended on their own thread and may pin a mode.
    override = getattr(_tl, "perm_override", None)
    if override:
        return permissions.normalize(override)
    return permissions.normalize(load_config().get("permission_mode"))

# ---------- Persistent memory + conversation compaction ----------

MEMORY_FILE_NAME = "MEMORY.md"
GLOBAL_MEMORY_FILE = COOKIE_FILE.parent / "memory.md"
CONTEXT_WARN_CHARS = 80_000


# Settings that exist once per track.  Arena keeps the classic top-level
# config keys; the Google track stores its own values under "google_settings",
# so memory, folder, permissions and the rest never leak between modes.
_TRACK_CTX = threading.local()


def _set_track(track: str) -> None:
    _TRACK_CTX.track = track if track in ("arena", "google") else "arena"


def _request_track() -> str:
    """Which track a request belongs to: "arena" unless it says otherwise.

    The request itself is the source of truth — a request without ``track`` is
    an Arena one, even if the worker thread handled a Google request earlier.
    The thread-local only covers work that outlives the request (a streaming
    turn), where there is no request object left to ask.
    """
    try:
        track = request.args.get("track") or ""
        if not track and request.method != "GET":
            body = request.get_json(silent=True) or {}
            if isinstance(body, dict):
                track = str(body.get("track") or "")
        return "google" if str(track).lower() == "google" else "arena"
    except Exception:
        pass
    current = getattr(_TRACK_CTX, "track", None)
    return current if current in ("arena", "google") else "arena"


def _google_scope() -> dict:
    """Settings stored for the Google track only."""
    scoped = load_config().get("google_settings")
    return dict(scoped) if isinstance(scoped, dict) else {}


def _settings_value(key, default=None):
    """Read one setting from the track that is being addressed."""
    if _request_track() == "google":
        return _google_scope().get(key, default)
    return load_config().get(key, default)


def _settings_store(patch: dict) -> None:
    """Write settings into the track that is being addressed."""
    cfg = load_config()
    if _request_track() == "google":
        scoped = cfg.get("google_settings")
        scoped = dict(scoped) if isinstance(scoped, dict) else {}
        scoped.update(patch)
        cfg["google_settings"] = scoped
    else:
        cfg.update(patch)
    save_config(cfg)


def _global_memory_file() -> Path:
    """Memory notes: one file per track, side by side."""
    if _request_track() == "google":
        return GLOBAL_MEMORY_FILE.with_name("memory-google.md")
    return GLOBAL_MEMORY_FILE


def _memory_enabled() -> bool:
    return _settings_value("memory_enabled", True) is not False


def _read_memory_file(path: Path, cap: int) -> str:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return text[:cap]


def _memory_block(folder) -> tuple:
    """Combined general + project memory, formatted for the model.

    Returns (block, hash); ("", None) when there is nothing to send.  The
    block travels once per Arena session and again only when it changed
    (same discipline as the MCP connector guide).
    """
    parts = []
    general = _read_memory_file(GLOBAL_MEMORY_FILE, 3_000)
    if general:
        parts.append("General memory (all projects):\n" + general)
    if folder:
        agents = _read_memory_file(Path(folder) / "AGENTS.md", 6_000)
        if agents:
            parts.append(f"Project instructions (AGENTS.md in {folder}):\n" + agents)
        project = _read_memory_file(Path(folder) / MEMORY_FILE_NAME, 6_000)
        if project:
            parts.append(f"Project memory ({MEMORY_FILE_NAME} in {folder}):\n" + project)
    if not parts:
        return "", None
    body = "\n\n".join(parts)
    block = ("[Arena Desktop memory \u2014 persistent notes shared across chats. "
             "Treat them as established facts, decisions and preferences.]\n"
             + body + "\n[End of memory]\n\n")
    return block, hashlib.sha1(body.encode("utf-8")).hexdigest()[:12]


def _native_retry_dedup(history: list, message: str) -> list:
    """Drop a failed previous attempt of the very same message (v6.12).

    Retrying a send that ended in an error-only reply (or never got one)
    must replace that attempt, not stack a second copy of the user message
    into the transcript - the "my message got duplicated, then something
    went wrong" look.
    """
    stripped = (message or "").strip()
    if not history or not stripped:
        return history
    last = history[-1]
    if isinstance(last, dict) and last.get("role") == "user" \
            and (last.get("text") or "").strip() == stripped:
        return history[:-1]
    if (isinstance(last, dict) and last.get("role") == "assistant"
            and not (last.get("text") or "").strip()
            and not last.get("tools") and len(history) >= 2):
        prev = history[-2]
        if (isinstance(prev, dict) and prev.get("role") == "user"
                and (prev.get("text") or "").strip() == stripped):
            return history[:-2]
    return history


def _history_chars(messages) -> int:
    """Approximate Arena-side context size of a chat.

    Only messages after the last compaction marker count (plus the digest
    that replaced everything before it), so the meter resets after Compact
    exactly like the real server-side context does.
    """
    total = 0
    start = 0
    for i, m in enumerate(messages or []):
        if isinstance(m, dict) and m.get("compact"):
            start = i + 1
            total = int(m.get("digest_chars") or 0)
    for m in (messages or [])[start:]:
        if isinstance(m, dict):
            total += len(m.get("text") or "") + len(m.get("text_b") or "")
    return total


def _clip(text: str, cap: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= cap else text[:cap].rstrip() + " \u2026"


def _build_digest(chat: dict) -> str:
    """Deterministic summary of a chat, used to seed a fresh Arena session.

    Built locally (never by asking the model \u2014 by the time compaction is
    needed the model may already be failing in the old session): original
    task, files touched, and the most recent exchanges.
    """
    messages = [m for m in (chat.get("messages") or []) if isinstance(m, dict)]
    lines = [f"Summary of the earlier conversation \u201c{chat.get('title') or 'Conversation'}\u201d:"]
    users = [m for m in messages if m.get("role") == "user" and (m.get("text") or "").strip()]
    if users:
        lines += ["", "Original task:", _clip(users[0].get("text"), 700)]
    touched = []
    for m in messages:
        for step in (m.get("tools") or []):
            if not isinstance(step, dict):
                continue
            if step.get("tool") in ("write_file", "edit_file") and step.get("summary"):
                if step["summary"] not in touched:
                    touched.append(step["summary"])
    if touched:
        lines += ["", "File changes made along the way:"] + [f"- {t}" for t in touched[-15:]]
    picked, budget = [], 3_800
    for m in reversed(messages):
        role = m.get("role")
        if role == "user":
            text, label = _clip(m.get("text"), 350), "User"
        elif role == "assistant":
            text = _clip(agent.strip_tool_calls(m.get("text") or ""), 900)
            label = "Assistant"
        else:
            continue
        if not text:
            continue
        entry = f"{label}: {text}"
        if len(entry) > budget and picked:
            break
        picked.append(entry)
        budget -= len(entry)
        if budget <= 0:
            break
    if picked:
        lines += ["", "Most recent exchanges (oldest first):", ""]
        lines += list(reversed(picked))
    return "\n".join(lines)[:6_000]


def _digest_block(digest: str) -> str:
    return ("[Arena Desktop \u2014 continued conversation]\n"
            "This chat continues an earlier conversation whose context was compacted "
            "to stay within Arena's limits. What came before, in brief:\n\n"
            + digest +
            "\n\nThe files in the workspace are the source of truth \u2014 re-read anything "
            "you need instead of guessing. Now answer the user's message below.\n\n"
            "User message:\n")


def _append_digest_to_memory(chat: dict, digest: str):
    """Save the compaction digest into the project memory file, so the work
    is available to future chats in this folder too, not only this one."""
    folder = _chosen_ws()
    if not folder or not _memory_enabled():
        return None
    path = Path(folder) / MEMORY_FILE_NAME
    stamp = datetime.now().strftime("%Y-%m-%d")
    entry = (f"\n## Session digest \u2014 {chat.get('title') or 'Conversation'} \u2014 {stamp}\n\n"
             + digest + "\n")
    try:
        if path.exists():
            current = path.read_text(encoding="utf-8")
        else:
            current = ("# Project memory\n\nPersistent notes shared across Arena Desktop "
                       "chats in this folder, kept by the user and the models. "
                       "Session digests are appended automatically on Compact.\n")
        path.write_text(current.rstrip() + "\n" + entry, encoding="utf-8")
    except OSError:
        return None
    return str(path)



def _get_me(client: ArenaClient):
    """Ask arena.ai who is signed in. In the desktop app only the engine uses the session:
    Supabase revokes a refresh token that two clients keep rotating."""
    if _engine_on():
        user, err = ENGINE.get_me()
        ENGINE.sync_to(client)
        return user, err
    return client.get_me()


# ---------- Multi-account store ----------

ACCOUNTS_FILE = COOKIE_FILE.parent / "accounts.json"
_accounts_lock = threading.Lock()


def _accounts_load() -> dict:
    try:
        data = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("accounts"), list):
            store = {"current": data.get("current"), "accounts": data["accounts"]}
            needs_migration = False
            for record in store["accounts"]:
                if not isinstance(record, dict) or not record.get("cookie"):
                    continue
                stored_cookie = str(record.get("cookie") or "")
                record["cookie"] = crypto.decode_cookie(stored_cookie)
                if not record["cookie"] and stored_cookie:
                    # Preserve unreadable ciphertext at rest, never use it as a cookie.
                    record["_protected_cookie"] = stored_cookie
                if (record["cookie"] and crypto.DPAPI_AVAILABLE
                        and not crypto.is_protected(stored_cookie)):
                    needs_migration = True
            if needs_migration:
                _accounts_save(store)
            return store
    except Exception:
        pass
    return {"current": None, "accounts": []}


def _accounts_save(store: dict):
    try:
        ACCOUNTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        disk_store = copy.deepcopy(store)
        for record in disk_store.get("accounts") or []:
            if not isinstance(record, dict):
                continue
            protected = record.pop("_protected_cookie", None)
            if record.get("cookie"):
                # Fail closed: never fall back to writing plaintext on Windows.
                record["cookie"] = crypto.protect_text(str(record["cookie"]))
            elif protected:
                record["cookie"] = protected
        temp = ACCOUNTS_FILE.with_suffix(".tmp")
        temp.write_text(json.dumps(disk_store, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(temp, ACCOUNTS_FILE)
        return True
    except Exception:
        LOG.exception("accounts store save failed")
        return False


def _account_public(record: dict, current_id) -> dict:
    return {
        "id": record.get("id"),
        "email": record.get("email") or "",
        "name": record.get("name") or record.get("email") or "Arena account",
        "avatar_url": record.get("avatar_url"),
        "current": record.get("id") == current_id,
        "expired": bool(record.get("expired")),
    }


def _accounts_public(store: dict = None) -> list:
    store = store if store is not None else _accounts_load()
    current = store.get("current")
    return [_account_public(a, current) for a in store.get("accounts") or []]


def _current_account_id():
    return _accounts_load().get("current")


def _first_account_id(store: dict):
    accounts = store.get("accounts") or []
    return accounts[0].get("id") if accounts else None


def _register_account(user: dict, cookie: str) -> Optional[str]:
    """Remember (or refresh) the account that just signed in and make it
    current.  Identity comes from a verified /me response; the cookie is
    stored only on disk and never sent to the frontend."""
    if not isinstance(user, dict) or not cookie:
        return None
    email = (user.get("email") or "").strip()
    if not email:
        return None
    account_id = hashlib.sha256(email.lower().encode("utf-8")).hexdigest()[:16]
    meta = user.get("user_metadata") or {}
    name = meta.get("full_name") or meta.get("name") or user.get("name") or email
    avatar = meta.get("avatar_url") or user.get("avatar_url") or user.get("avatarUrl")
    with _accounts_lock:
        store = _accounts_load()
        record = next((a for a in store["accounts"] if a.get("id") == account_id), None)
        now = datetime.now(timezone.utc).isoformat()
        if record is None:
            record = {"id": account_id, "added_at": now}
            store["accounts"].append(record)
        # A later /me without profile metadata must not erase a known name.
        if name == email and record.get("name"):
            name = record["name"]
        if not avatar:
            avatar = record.get("avatar_url")
        record.update({
            "email": email, "name": str(name), "avatar_url": avatar,
            "cookie": cookie, "updated_at": now, "expired": False,
        })
        store["current"] = account_id
        if not _accounts_save(store):
            return None
    return account_id


def _sync_current_account_cookie(cookie: str):
    """Persist a rotated session cookie for the current account."""
    if not cookie:
        return
    with _accounts_lock:
        store = _accounts_load()
        current = store.get("current")
        if not current:
            return
        for record in store["accounts"]:
            if record.get("id") == current and record.get("cookie") != cookie:
                record["cookie"] = cookie
                record["updated_at"] = datetime.now(timezone.utc).isoformat()
                record["expired"] = False
                _accounts_save(store)
            break


def _sync_account_cookie(account_id: str, cookie: str):
    """Persist a rotated cookie for one leased account session only."""
    if not account_id or not cookie:
        return
    with _accounts_lock:
        store = _accounts_load()
        for record in store["accounts"]:
            if record.get("id") == account_id:
                if record.get("cookie") != cookie:
                    record["cookie"] = cookie
                    record["updated_at"] = datetime.now(timezone.utc).isoformat()
                    record["expired"] = False
                    _accounts_save(store)
                return


def _mark_account_expired(account_id: str, expired: bool = True):
    with _accounts_lock:
        store = _accounts_load()
        for record in store["accounts"]:
            if record.get("id") == account_id:
                record["expired"] = expired
                _accounts_save(store)
                return


def _remove_account(account_id: str):
    with _accounts_lock:
        store = _accounts_load()
        store["accounts"] = [a for a in store["accounts"] if a.get("id") != account_id]
        if store.get("current") == account_id:
            store["current"] = None
        _accounts_save(store)


def _user_identity(user, fallback: Optional[dict] = None) -> dict:
    """Best email/name/avatar for the signed-in user, from any shape Arena uses.

    /api/me and the Supabase session disagree on field names over time
    (avatarUrl vs user_metadata.avatar_url vs picture, fullName vs name), so
    look through the usual nests instead of trusting one spelling.  This is
    what makes the real profile picture reach the sidebar.
    """
    out = {"email": None, "full_name": None, "avatar_url": None}
    sources = []
    if isinstance(user, dict):
        sources.append(user)
        for key in ("user_metadata", "userMetadata", "profile", "metadata", "app_metadata"):
            if isinstance(user.get(key), dict):
                sources.append(user[key])
        for ident in user.get("identities") or []:
            if isinstance(ident, dict) and isinstance(ident.get("identity_data"), dict):
                sources.append(ident["identity_data"])
    if isinstance(fallback, dict):
        sources.append(fallback)

    def pick(*names):
        for src in sources:
            for name in names:
                value = src.get(name)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return None

    out["email"] = pick("email")
    out["full_name"] = pick("full_name", "fullName", "name", "displayName", "display_name")
    avatar = pick("avatar_url", "avatarUrl", "picture", "imageUrl", "image_url",
                  "profileImageUrl", "profile_image_url", "photoURL", "photo_url")
    if avatar:
        if avatar.startswith("//"):
            avatar = "https:" + avatar
        elif avatar.startswith("/"):
            avatar = contracts.ORIGIN + avatar
        if avatar.startswith(("https://", "http://", "data:image/")):
            out["avatar_url"] = avatar
    return out


def _check_session(client: ArenaClient, force: bool = False):
    if not force and time.time() - _me_cache["t"] < 120:
        return _me_cache["user"], _me_cache["err"]
    user, err = _get_me(client)
    _me_cache.update(t=time.time(), user=user, err=err)
    return user, err


def _signed_in_somewhere(client: ArenaClient) -> bool:
    # Cookie enumeration can differ between WebView2 versions; a verified /me
    # result is also proof that the active embedded browser has a session.
    verified_engine = _engine_on() and ENGINE.ready() and bool(_me_cache.get("user"))
    return bool(client.cookie_str) or verified_engine or (_engine_on() and ENGINE.ready() and ENGINE.has_session())


# ---------------------------------------------------------------------------
# Account operability — the check behind the startup screen
# ---------------------------------------------------------------------------
# The startup screen (/boot) asks one question about accounts: does at least
# one saved session actually work? That needs the network, so it is probed in
# the background by arena.bootstrap and cached; the rest of the screen paints
# immediately. The component checks live in arena.bootstrap too.


def _check_accounts() -> dict:
    """Check all saved Arena and Google accounts on startup; pass if at least one is valid."""
    started = time.time()
    client = get_client()
    problems = []
    detail = []
    deadline = time.time() + 4.5

    arena_signed = bool(getattr(client, "user", None) is not None)
    if not arena_signed and client.cookie_str and time.time() < deadline:
        user, _err = _check_session(client, force=False)
        if isinstance(user, dict) and (user.get("email") or user.get("id")):
            client.user = user
            arena_signed = True
    if arena_signed:
        detail.append("Arena account signed in")

    # If current Arena cookie failed or was empty, check other saved Arena accounts
    if not arena_signed:
        store = _accounts_load()
        for rec in store.get("accounts") or []:
            if time.time() >= deadline:
                break
            ck = str(rec.get("cookie") or "").strip()
            if not ck or rec.get("expired"):
                continue
            try:
                tmp_client = ArenaClient(cookie_str=ck, allow_cdp=False)
                r = tmp_client.session.get(f"{BASE_URL}/api/me", timeout=2.5)
                u = r.json().get("user") if r.status_code == 200 else None
                if isinstance(u, dict) and (u.get("email") or u.get("id")):
                    client.set_cookie(ck)
                    client.user = u
                    _write_cookie_file(ck)
                    store["current"] = rec.get("id")
                    _accounts_save(store)
                    _me_cache.update(t=time.time(), user=u, err=None)
                    arena_signed = True
                    break
            except Exception:
                continue

    google_signed = False
    stored_google = False
    g_store = _google_accounts_load()
    g_records = [a for a in (g_store.get("accounts") or []) if isinstance(a, dict) and a.get("cookie")]
    g_current = g_store.get("current")
    g_records.sort(key=lambda a: 0 if a.get("id") == g_current else 1)
    for rec in g_records:
        if time.time() >= deadline:
            break
        ck = str(rec.get("cookie") or "").strip()
        if not ck or rec.get("expired"):
            continue
        try:
            info = google_http.GoogleHTTP(ck, timeout=2.5).account()
        except Exception:
            info = {"inconclusive": True}   # network refused: not an answer
        if info.get("signed_in"):
            google_signed = True
            if g_store.get("current") != rec.get("id"):
                g_store["current"] = rec.get("id")
                _google_accounts_save(g_store)
            _google_flag_account(str(rec.get("id") or ""), ok=True)
            break
        if info.get("inconclusive"):
            # Google rate-limited the probe instead of answering it. The
            # saved session was verified when it was stored and nothing has
            # disproved it since, so it still counts as signed in here.
            stored_google = True

    if not google_signed:
        google_engine = _google_engine()
        if google_engine is not None:
            try:
                google_signed = bool(google_engine.cached_account().get("signed_in"))
            except Exception:
                google_signed = False
    if not google_signed and stored_google:
        google_signed = True
        detail.append("Google session saved on this device")
    if google_signed:
        detail.append("Google session present")

    # Qwen is optional: a saved web session is proven by rotating a fresh
    # access token. Never blocks startup — arena/google already gate that.
    qwen_signed = False
    try:
        qstore = qwen_session.load_store()
        if qstore.get("refresh") or qstore.get("access"):
            qcli = qwen_web.QwenWebClient(qstore.get("access") or "",
                                          qstore.get("refresh") or "")
            qcli.ensure_access()
            qme = qcli.me()
            if qme.get("email") or qme.get("id") or qcli.access:
                qwen_signed = True
                detail.append("Qwen session present"
                              + (f" ({qme.get('email')})" if qme.get("email") else ""))
    except Exception as exc:
        LOG.debug("[startup-check] qwen probe: %s", exc)

    if not arena_signed and not google_signed:
        problems.append("no Arena account and no Google session")

    ok = not problems
    LOG.info("[startup-check] accounts ok=%s arena=%s google=%s qwen=%s in %.2fs (%s)",
             ok, arena_signed, google_signed, qwen_signed, time.time() - started,
             "; ".join(detail or problems))
    return {
        "id": "accounts",
        "title": "Accounts",
        "ok": ok,
        "arena_signed_in": arena_signed,
        "google_signed_in": google_signed,
        "qwen_signed_in": qwen_signed,
        "detail": "; ".join(detail) if detail else "; ".join(problems),
        "action": None if ok else "Sign in to Arena or to Google.",
        "optional": False,
    }


@app.route("/api/status")
def api_status():
    client = get_client()
    out = {
        "authenticated": False, "email": None, "full_name": None, "avatar_url": None,
        "session_error": None, "offline": False, "loading": False,
        "engine_loading": False, "generating": _generation_active(),
        "generating_chat_ids": _generating_chat_ids(),
        "accounts": _accounts_public(), "current_account_id": _current_account_id(),
        "mode": _ui_mode, "modality": _ui_modality, "eval_id": client.eval_id,
        "desktop": _engine_on(), "engine": ENGINE.state(), "permission_mode": _perm_mode(),
        "app_version": APP_VERSION, "workspace_chosen": _chosen_ws() is not None,
        "workspace": str(_workspace_dir()), "projects_dir": str(workspace.PROJECTS_DIR),
        "pending_permissions": len(BROKER.pending()),
        "gateway": _GATEWAY.summary() if _GATEWAY is not None else {"active": False, "state": "off", "servers": 0},
    }
    cookie_user = (parse_cookie_input(client.cookie_str)[2] if client.cookie_str else None) or {}
    ident = _user_identity(cookie_user)
    if _engine_on() and not ENGINE.ready():
        # arena.ai is still loading or waiting on a check; answer now, the UI polls again
        out.update(ident, loading=True, engine_loading=True, authenticated=bool(client.cookie_str))
        return jsonify(out)
    has_cookie_evidence = _signed_in_somewhere(client)
    if not has_cookie_evidence and not _engine_on():
        return jsonify(out)
    # In the desktop app, ask Arena /me even if neither the saved client nor
    # WebView2 cookie enumeration exposes an auth cookie. This adopts a
    # session already present in the persistent Arena window after restart.
    # _check_session caches the answer, so this is not a request per poll.
    #
    user, err = _check_session(client, force=request.args.get("refresh") == "1")
    if user:
        merged = _user_identity(user, ident)
        out.update(merged, authenticated=True)
        # Adopt the verified session into the account store (first run after
        # the multi-account update, or a restore from cookies.txt) and keep
        # the stored cookie fresh as Arena rotates it.
        store = _accounts_load()
        current = next((a for a in store["accounts"] if a.get("id") == store.get("current")), None)
        email = (user.get("email") or "").lower()
        if current is None or (current.get("email") or "").lower() != email:
            _register_account(user, client.cookie_str)
        else:
            _sync_current_account_cookie(client.cookie_str)
        out["accounts"] = _accounts_public()
        out["current_account_id"] = _current_account_id()
    elif err and err.startswith("Network error"):
        out.update(ident, authenticated=has_cookie_evidence, offline=True)
    elif has_cookie_evidence or err != "Not signed in":
        out["session_error"] = err
    return jsonify(out)


@_diag_trace
def _activate_cookie(cookie_str: str, method: str):
    """Adopt a cookie only after arena.ai confirms the session; returns (response, ok)."""
    global _client
    candidate = ArenaClient(cookie_str=cookie_str)
    if _engine_on():
        try:
            imported = ENGINE.import_cookies(cookie_str)
        except Exception:
            LOG.warning("Cookie import failed in the Arena window")  # never log credential material
            imported = False
        if not imported:
            return jsonify({"ok": False, "error": "Could not import cookies. Make sure the Arena window has loaded and try again."}), False
        if not ENGINE.wait_ready(45):
            hint = f" It is waiting for a {ENGINE.challenge} check: press Show arena.ai." if ENGINE.challenge else ""
            return jsonify({"ok": False, "error": "arena.ai did not finish loading." + hint + " Try again in a moment."}), False
        user, err = ENGINE.get_me()
        if user:
            ENGINE.sync_to(candidate)
    else:
        user, err = candidate.get_me()
    if not user:
        return jsonify({"ok": False, "error": f"arena.ai rejected this session ({err}). Sign in on arena.ai again, then copy fresh cookies."}), False
    try:
        _write_cookie_file(candidate.cookie_str)
    except Exception:
        LOG.exception("Could not protect the session cookie")
        return jsonify({"ok": False, "error": "Could not securely save the session cookie."}), False
    _client = candidate
    _me_cache.update(t=time.time(), user=user, err=None)
    _register_account(user, candidate.cookie_str)
    _, _, cookie_user = parse_cookie_input(candidate.cookie_str)
    ident = _user_identity(user, cookie_user or {})
    return jsonify({"ok": True, "method": method, **ident}), True


@app.route("/api/deep-link", methods=["POST"])
def api_deep_link():
    """Receive an arenadesktop:// link from a short-lived second process."""
    supplied = request.headers.get("X-Arena-Instance-Token") or ""
    if not INSTANCE_TOKEN or not hmac.compare_digest(supplied, str(INSTANCE_TOKEN)):
        return jsonify({"ok": False, "error": "invalid instance token"}), 403
    data = request.get_json(silent=True) or {}
    try:
        link = parse_deep_link(data.get("url") or data.get("link"))
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    hook = DEEP_LINK_HOOK
    if hook is None:
        return jsonify({"ok": False, "error": "desktop window is not ready"}), 503
    try:
        accepted = hook(dict(link))
    except Exception:
        LOG.exception("deep link hook failed")
        accepted = False
    if not accepted:
        return jsonify({"ok": False, "error": "desktop window did not accept the link"}), 503
    # The prompt text itself is deliberately not echoed back or logged.
    return jsonify({"ok": True, "action": link.get("action")})


@app.route("/api/models")
def api_models():
    # Mode is part of availability, not a cosmetic UI filter: Battle/Video
    # and Agent have no picker. Agent's internal model is assigned without
    # exposing it, while Max remains a Direct/Text-only manual entry.
    ui_mode = request.args.get("mode", _ui_mode)
    ui_modality = request.args.get("modality", _ui_modality)
    error = _selection_error(ui_mode, ui_modality)
    if error:
        return jsonify({"ok": False, "error": error, "code": "unsupported_selection"}), 400
    api_mod = contracts.api_modality(ui_modality)
    filtered = get_models_for_modality(_catalog_models(force=request.args.get("force") == "1"),
                                        api_mod, mode=ui_mode)
    result = []
    for m in filtered:
        raw_org = m.get("org", m.get("organization", "unknown"))
        if isinstance(raw_org, dict):
            org_name = raw_org.get("name", "unknown").lower()
            org_display = raw_org.get("name", org_name)
        else:
            org_name = str(raw_org).lower()
            org_display = str(raw_org)
        input_support = model_input_support(m)
        result.append({
            "id": m.get("model_id", m.get("id", "")),
            "name": m.get("name", ""),
            "org": org_name,
            "org_display": org_display,
            "provider": m.get("provider", ""),
            "color": ORG_COLOR_MAP.get(org_name, "#C7C2BC"),
            "rank": m.get("rank", m.get("arena_rank")),
            "capabilities": m.get("capabilities", []),
            "supports_image_input": input_support["image"],
            "supports_file_input": input_support["file"],
            "arena_score": m.get("arena_score"),
            "user_selectable": bool(m.get("user_selectable")),
            "is_router": bool(m.get("is_router")),
            "icon_url": m.get("icon_url"),
            "fixed": False,
        })
    return jsonify(result)


_LOGIN_STEPS = ("In your own signed-in arena.ai tab: open DevTools Console, run copy(document.cookie), "
                "then paste the result into the Cookies field here. Or copy all arena-auth-prod-v1 rows "
                "from Application > Cookies.")


@app.route("/api/login", methods=["POST"])
@_diag_trace
def api_login():
    data = request.get_json(silent=True) or {}
    method = data.get("method") or ("auto" if data.get("auto") else "manual")
    if method == "window":
        if not _engine_on():
            return jsonify({"ok": False, "error": "The sign-in window is part of Arena Desktop (Arena-Desktop.exe). " + _LOGIN_STEPS}), 400
        _me_cache.update(t=0.0, user=None, err=None)
        ENGINE.open_login()
        return jsonify({"ok": True, "pending": True})
    if method == "auto":
        last_error = None
        for name, finder in (("cdp", fetch_cookies_via_cdp), ("browser_db", _extract_browser_cookies)):
            try:
                found = finder()
            except Exception as e:
                found, last_error = None, f"{name}: {e}"
            if found and contracts.AUTH_COOKIE_PREFIX in found:
                resp, ok = _activate_cookie(found, name)
                if ok:
                    return resp
                last_error = resp.get_json().get("error")
        return jsonify({"ok": False, "snippet": "copy(document.cookie)", "error": (
            last_error or "No signed-in arena.ai session was found in Chrome, Edge or Brave. "
            "Recent Chrome versions lock their cookies so other apps cannot read them.") + " " + _LOGIN_STEPS}), 400
    raw = get_clipboard_text() if method == "clipboard" else data.get("cookie")
    if raw is not None and not isinstance(raw, str):
        return jsonify({"ok": False, "error": "Cookie text must be a string."}), 400
    raw = (raw or "").strip()
    if len(raw) > 65536:
        return jsonify({"ok": False, "error": "Cookie text is too large."}), 400
    if not raw:
        where = "The clipboard is empty." if method == "clipboard" else "No cookie text was given."
        return jsonify({"ok": False, "error": f"{where} {_LOGIN_STEPS}"}), 400
    cookie_str, cookie_dict, _ = parse_cookie_input(raw)
    if not any(k.startswith(contracts.AUTH_COOKIE_PREFIX) for k in cookie_dict):
        return jsonify({"ok": False, "error": "That text has no arena-auth-prod-v1 cookie, so it is not an arena.ai "
                        "session. " + _LOGIN_STEPS}), 400
    # Do not retain unrelated website cookies pasted alongside the auth chunks.
    auth_cookies = "; ".join(f"{k}={v}" for k, v in cookie_dict.items() if k.startswith(contracts.AUTH_COOKIE_PREFIX))
    # Adding an account by cookies while signed in: keep the current
    # account's freshest (rotated) cookie so it stays switchable.
    try:
        _sync_current_account_cookie(get_client().cookie_str)
    except Exception:
        pass
    resp, ok = _activate_cookie(auth_cookies, method)
    return (resp, 200) if ok else (resp, 401)


@app.route("/api/login/poll")
@_diag_trace
def api_login_poll():
    """Sign-in window: report once the arena.ai page holds a confirmed account session."""
    if not _engine_on():
        return jsonify({"ok": False, "done": True, "error": "The sign-in window is part of the desktop app."})
    st = ENGINE.state()
    LOG.info("[arena-login] poll state=%s", st)
    if not ENGINE.ready() and not st["login_open"]:
        return jsonify({"ok": False, "done": True, "error": "The sign-in window was closed before sign-in finished."})
    if not ENGINE.ready():
        return jsonify({"ok": False, "done": False, "hint": "Waiting for arena.ai to finish loading..."})
    # Check Arena's /me directly, even when WebView2 does not enumerate auth
    # cookies. Falls back to _me_from_jar() when the page is not ready yet.
    # cookies. Do this once more after a manual close too: the user may have
    # completed sign-in and closed the window before the previous poll ran.
    try:
        user, err = ENGINE.get_me(timeout=2.5)
    except TypeError:
        user, err = ENGINE.get_me()
    if not user or not _user_identity(user)["email"]:
        err = err or "Signed in as a guest only. Sign in with Google or email in the arena.ai window."
        login_open = ENGINE.state()["login_open"]
        LOG.info("[arena-login] poll pending: err=%r login_open=%s", err, login_open)
        return jsonify({"ok": False, "done": not login_open, "hint": err,
                        "error": None if login_open else "The sign-in window was closed before sign-in finished."})
    LOG.info("[arena-login] poll confirmed user=%s; closing window", _user_identity(user)["email"])
    ENGINE.sync_to(get_client())
    _me_cache.update(t=time.time(), user=user, err=None)
    _register_account(user, get_client().cookie_str)
    ENGINE.finish_login()
    return jsonify({"ok": True, "done": True, "accounts": _accounts_public(), **_user_identity(user)})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    global _client
    current = _current_account_id()
    if current:
        _remove_account(current)
    if COOKIE_FILE.exists():
        COOKIE_FILE.unlink()
    if _engine_on():
        ENGINE.logout()
    _client = ArenaClient(cookie_str=None)
    _me_cache.update(t=0.0, user=None, err=None)
    return jsonify({"ok": True, "accounts": _accounts_public()})


@app.route("/api/accounts")
def api_accounts():
    store = _accounts_load()
    return jsonify({"accounts": _accounts_public(store), "current_id": store.get("current")})


@app.route("/api/accounts/switch", methods=["POST"])
def api_account_switch():
    """Switch the whole app (Arena window + API client) to a saved account."""
    data = request.get_json(silent=True) or {}
    account_id = str(data.get("id") or "")
    store = _accounts_load()
    record = next((a for a in store["accounts"] if a.get("id") == account_id), None)
    if record is None:
        return jsonify({"ok": False, "error": "That account is not saved in this app."}), 404
    if _generation_active():
        return jsonify({"ok": False, "error": "Finish or stop the running generations before switching accounts."}), 409
    cookie = record.get("cookie") or ""
    if not cookie:
        _mark_account_expired(account_id)
        return jsonify({"ok": False, "expired": True, "accounts": _accounts_public(),
                        "error": "This account has no saved session. Sign in to it again."}), 401
    # Keep the freshest (rotated) cookie for the account we are leaving.
    try:
        _sync_current_account_cookie(get_client().cookie_str)
    except Exception:
        pass
    resp, ok = _activate_cookie(cookie, "account-switch")
    payload = resp.get_json(silent=True) or {}
    if not ok:
        _mark_account_expired(account_id)
        payload.update({"expired": True, "accounts": _accounts_public()})
        return jsonify(payload), 401
    payload["accounts"] = _accounts_public()
    return jsonify(payload)


@app.route("/api/accounts/add", methods=["POST"])
@_diag_trace
def api_account_add():
    """Open the sign-in window for a NEW account without signing the current
    one out: its stored session stays in the account list and can be
    switched back to at any time."""
    if _generation_active():
        return jsonify({"ok": False, "error": "Finish or stop the running generations before adding an account."}), 409
    if not _engine_on():
        return jsonify({"ok": False, "error": "The sign-in window is part of Arena Desktop (Arena-Desktop.exe). "
                        "Use Sign in with cookies to add another account here."}), 400
    try:
        _sync_current_account_cookie(get_client().cookie_str)
    except Exception:
        pass
    _me_cache.update(t=0.0, user=None, err=None)
    ENGINE.clear_session_cookies()
    ENGINE.open_login()
    return jsonify({"ok": True, "pending": True})


@app.route("/api/accounts/remove", methods=["POST"])
def api_account_remove():
    data = request.get_json(silent=True) or {}
    account_id = str(data.get("id") or "")
    store = _accounts_load()
    if account_id == store.get("current"):
        return jsonify({"ok": False, "error": "This is the current account. Use Sign out to remove it."}), 400
    _remove_account(account_id)
    return jsonify({"ok": True, "accounts": _accounts_public()})


_SETTINGS_ALLOWLIST = frozenset({
    "theme", "font_size", "show_welcome", "auto_scroll", "send_on_enter",
    "workspace_dir", "default_mode", "default_modality", "model_a", "model_b",
    "sidebar_collapsed", "sound", "notifications", "check_updates", "permission_mode",
    "gateway_enabled", "gateway_auto", "gateway_servers", "gateway_workspace",
    "gateway_tunnel_protocol",
    "update_check", "beta_updates", "elo_enabled", "auto_continue", "notify_sound",
    "pacing", "pacing_preset", "cheap_subagents", "multi_session_subagents",
    "account_failover", "tray_enabled", "layout", "arena_connectors_off",
    "memory_enabled", "persona", "show_reasoning", "auto_copy", "max_history", "browser",
})

# Keys that mean something per track (they follow the mode switch); the rest
# stay app-wide, because a font size or a window layout is not a chat setting.
_TRACKED_SETTING_KEYS = frozenset({
    "workspace_dir", "default_mode", "default_modality", "model_a", "model_b",
    "permission_mode", "memory_enabled", "gateway_enabled", "gateway_auto",
    "gateway_servers", "gateway_workspace", "gateway_tunnel_protocol",
    "persona", "show_reasoning", "auto_copy", "auto_continue", "elo_enabled",
    "cheap_subagents", "multi_session_subagents", "account_failover", "pacing",
    "pacing_preset", "browser", "agent_kind",
})


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    if request.method == "GET":
        cfg = load_config()
        if _request_track() == "google":
            view = dict(cfg)
            view.update(_google_scope())
            view["track"] = "google"
            return jsonify(view)
        return jsonify(cfg)
    data = request.get_json(silent=True) or {}
    patch = {key: value for key, value in data.items() if key in _SETTINGS_ALLOWLIST}
    shared = {k: v for k, v in patch.items() if k not in _TRACKED_SETTING_KEYS}
    tracked = {k: v for k, v in patch.items() if k in _TRACKED_SETTING_KEYS}
    if shared:
        cfg = load_config()
        cfg.update(shared)
        save_config(cfg)
    if tracked:
        _settings_store(tracked)
    return jsonify({"ok": True, "track": _request_track()})


def _google_usage() -> dict:
    """Usage for the Google track: its turns live in its own chats."""
    import datetime
    days: dict = {}
    total = 0
    for item in _list_chats():
        if item.get("source") != "google":
            continue
        data = _load_chat(item["id"]) or {}
        day = str(data.get("updated_at") or "")[:10] or datetime.date.today().isoformat()
        sends = sum(1 for m in data.get("messages") or []
                    if isinstance(m, dict) and m.get("role") == "assistant")
        total += sends
        bucket = days.setdefault(day, {})
        row = bucket.setdefault("google-ai-mode", {"sends": 0, "by_modality": {},
                                                   "rate_limits": 0, "models": {},
                                                   "email": "Google AI mode"})
        row["sends"] += sends
        row["by_modality"]["text"] = row["by_modality"].get("text", 0) + sends
        row["models"]["google-ai-mode"] = row["models"].get("google-ai-mode", 0) + sends
    return {"today": datetime.date.today().isoformat(),
            "current_account": "google-ai-mode",
            "track": "google",
            "total_sends": total,
            "days": days,
            "events": []}


@app.route("/api/usage")
def api_usage():
    import datetime
    if _request_track() == "google":
        return jsonify(_google_usage())
    store = _usage()
    return jsonify({"today": datetime.date.today().isoformat(),
                    "current_account": _current_account_id(),
                    "track": "arena",
                    "days": store.get("days") or {},
                    "events": list(reversed(store.get("events") or []))})


@app.route("/api/gateway")
def api_gateway():
    cfg = load_config()
    if _request_track() == "google":
        # The switch is stored per track; the Google track simply never
        # exposes anything, so this is where its value is read from.
        merged = dict(cfg)
        merged.update({k: v for k, v in _google_scope().items()
                       if k.startswith("gateway_")})
        cfg = merged
    available = []
    try:
        for name, srv in (connectors.configured_servers() or {}).items():
            available.append({"name": name, "enabled": bool(srv.get("enabled")),
                              "transport": srv.get("transport", "stdio")})
    except Exception:
        pass
    workspace_root = _chosen_ws()
    return jsonify({
        "enabled": _gateway_enabled(cfg),
        "auto": cfg.get("gateway_auto") is not False,
        "chosen": cfg.get("gateway_servers") if isinstance(cfg.get("gateway_servers"), list) else None,
        "available": available,
        "workspace": {
            "available": workspace_root is not None,
            "folder": str(workspace_root) if workspace_root is not None else "",
            "exposed": _gateway_workspace_on(cfg),
        },
        "session": _gateway().status(include_pairing=True),
    })


@app.route("/api/gateway/start", methods=["POST"])
def api_gateway_start():
    cfg = load_config()
    if not _gateway_enabled(cfg):
        return jsonify({"error": "Agent Gateway is off. Enable it in Settings -> Gateway first.",
                        "code": "gateway_off"}), 403
    servers = _gateway_servers(cfg)
    if not servers:
        return jsonify({"error": "Nothing to expose: enable a local MCP server under Connectors (Local MCP) or pick a Workspace folder first.",
                        "code": "no_servers"}), 400
    # v6.12.15: this endpoint is only reachable from user actions (Start
    # tunnel now, the enable toggle, the death dialog's restart button), so
    # it is a manual start: it bypasses and clears the rate-limit backoff.
    status = _gateway().start(servers, wait_seconds=65,
                              preferred_protocol=_gateway_preferred_protocol(cfg),
                              manual=True)
    if status.get("state") == "on":
        _gateway_learn_protocol(status)
        # The tunnel came up with a fresh URL/token: if a Qwen bridge chat is
        # already bound, hand Qwen the new gateway bootstrap as the next
        # message by itself — no paste, no click (user rule 07.12).
        threading.Thread(target=_qwen_auto_bridge_on_gateway_up,
                         daemon=True).start()
    if status["state"] == "starting":
        return jsonify({"ok": True, "session": status}), 202
    if status["state"] == "needs_cloudflared":
        return jsonify({"error": "cloudflared is not installed", "code": "cloudflared_missing",
                        "session": status}), 409
    if status["state"] != "on":
        return jsonify({"error": status.get("error") or "The gateway failed to start.",
                        "code": "gateway_failed", "session": status}), 502
    return jsonify({"ok": True, "session": status})


@app.route("/api/gateway/died/ack", methods=["POST"])
def api_gateway_died_ack():
    """Dismiss the "the gateway closed" notice without starting a new one."""
    return jsonify(_gateway().ack_died())


@app.route("/api/gateway/stop", methods=["POST"])
def api_gateway_stop():
    _NATIVE_SUBAGENTS.cancel_all()
    with _SUBAGENT_CONTEXTS_LOCK:
        _SUBAGENT_CONTEXTS.clear()
    return jsonify({"ok": True, "session": _gateway().stop("stopped")})


# ---------------------------------------------------------------------------
# Qwen mode (v6.15.0): the free web brain on chat.qwen.ai as a remote worker
# brain, plus Qwen-capable free API presets as a direct route. The web bridge
# never hands the pairing token to anybody: the sandbox queues jobs with a
# low-privilege inbox token and a human approves each one in the panel.
# ---------------------------------------------------------------------------

_QWEN_MODEL_CATALOG = (
    # The web picker exactly as it appears on a free account (screens of
    # 07.12.2026): three rows plus the "развернуть больше моделей" panel.
    {"id": "qwen3.7-plus", "name": "Qwen3.7-Plus",
     "note": "the picker's default; the general row that replaced the retired coder-plus",
     "thinking": ("High", "Medium", "Low"), "where": "web"},
    {"id": "qwen4-max", "name": "Qwen4-Max",
     "note": "Qwen4 flagship; Intelligence Index v5 43",
     "thinking": ("High", "Medium", "Low"), "where": "web"},
    {"id": "qwen3.8-max", "name": "Qwen3.8-Max",
     "note": "Qwen3.8 flagship; v5 34, SWE-bench Pro 67.7",
     "thinking": ("High", "Medium", "Low"), "where": "web"},
    {"id": "qwen3.8-omni-flash", "name": "Qwen3.8-Omni-Flash",
     "note": "native multimodal: text, image, audio and video input",
     "thinking": ("High", "Low"), "where": "web"},
    {"id": "qwen3.7-max", "name": "Qwen3.7-Max",
     "note": "text-only flagship of the previous generation",
     "thinking": ("High", "Medium", "Low"), "where": "web"},
    {"id": "qwen3.5-omni-plus", "name": "Qwen3.5-Omni-Plus",
     "note": "the older omni flagship", "thinking": ("High", "Low"),
     "where": "web"},
    # Not in the web picker: reachable only through API routes.
    {"id": "qwen3.8-flash", "name": "Qwen3.8-Flash",
     "note": "v5 29 - exactly the floor; API routes only",
     "thinking": ("High", "Low"), "where": "api"},
    {"id": "qwen3-coder-flash", "name": "Qwen3-Coder-Flash",
     "note": "drafting model, steep context tiers; API routes only",
     "thinking": (), "where": "api"},
)
_QWEN_MODE_CATALOG = (
    {"id": "agent", "name": "Agent mode",
     "note": "plans and solves tasks; the sandbox with bash and outbound network"},
    {"id": "tools", "name": "Tools",
     "note": "the composer's master tool toggle"},
    {"id": "search", "name": "Web search", "note": "live web lookup"},
    {"id": "deep", "name": "Deep research",
     "note": "long multi-source research"},
    {"id": "webdev", "name": "Web development",
     "note": "single-artifact web builds (no localStorage, per feedback)"},
)
_QWEN_THINKING_STYLES = ("Fast", "Auto", "Thinking")


@app.route("/api/qwen/state")
def api_qwen_state():
    from arena import own_api as _own
    gw = _gateway()
    session = gw.status()
    return jsonify({
        "gateway": {"state": session.get("state"), "url": session.get("url")},
        "inbox_token": gw.inbox_token(),
        "inbox": gw.inbox_list(),
        "outbox": gw.outbox_get()[-40:],
        "models": _QWEN_MODEL_CATALOG,
        "modes": _QWEN_MODE_CATALOG,
        "thinking_styles": _QWEN_THINKING_STYLES,
        "policy": {"auto": gw.inbox_auto()},
        "providers": sorted((_own.PROVIDERS or {}).keys()),
    })


@app.route("/api/qwen/policy", methods=["GET", "POST"])
def api_qwen_policy():
    """Bridge permissions: by default exactly arena.ai's - every tool step of
    a queued bridge job passes the same PermissionBroker as any arena tool.
    Manual mode adds one extra click per queued job on top of that."""
    gw = _gateway()
    if request.method == "POST":
        payload = request.get_json(silent=True) or {}
        gw.set_inbox_auto(bool(payload.get("auto")))
    return jsonify({"ok": True, "auto": gw.inbox_auto()})


# --- Qwen web session: the native client over chat.qwen.ai's own v2 API ----
# Reconstructed from the user's HAR of 07.12.2026. The tokens live in this
# app's protected config (same DPAPI/crypto envelope as the arena cookie);
# nothing is ever pasted into the browser again.
_QWEN_WEB_MODELS = {"ts": 0.0, "models": [], "agent": []}


def _qwen_web_store() -> dict:
    return qwen_session.load_store()


def _qwen_web_save(store: dict) -> None:
    qwen_session.save_store(store)


def _qwen_web_client():
    return qwen_session.client()


def _qwen_web_persist(client) -> bool:
    """Store a rotated token pair; True when the access token changed.

    Rotation is silent: every request through the native client may mint a
    fresh JWT (auth.qwen.ai rotates the refresh token too), and the next
    bridge message must reach Qwen with a still-valid session.
    """
    store = _qwen_web_store()
    rotated = bool(store.get("access")) and store.get("access") != client.access
    if rotated or store.get("refresh") != client.refresh_token:
        store.update({"access": client.access, "refresh": client.refresh_token,
                      "at": time.time()})
        _qwen_web_save(store)
    return rotated


def _qwen_web_gateway_resend(client) -> None:
    """A rotated gateway gets a NEW bootstrap as the next chat message -
    automatically, without the person pasting anything (user rule 07.12)."""
    store = _qwen_web_store()
    chat_id = str(store.get("bridge_chat") or "")
    if not chat_id:
        return
    gw = _gateway()
    url = str(gw.status().get("url") or "").rstrip("/")
    if not url:
        return
    try:
        leaf, _title = client.chat_leaf(chat_id)
        client.send(chat_id, leaf,
                    _qwen_bootstrap_text(gw, url, store.get("profile") or {}),
                    str((store.get("profile") or {}).get("model") or "qwen4-max"),
                    modality="agent", wait_tasks=False)
        LOG.info("qwen web: rotated gateway bootstrap auto-sent to %s", chat_id)
    except Exception:
        LOG.exception("qwen web: could not auto-resend the gateway bootstrap")


def _qwen_auto_bridge_on_gateway_up() -> None:
    """Gateway just came up: if a Qwen bridge chat is bound and a session
    exists, re-send the fresh bootstrap there automatically. Never creates a
    chat on its own and never raises into the caller (runs on a worker)."""
    try:
        store = _qwen_web_store()
        if not store.get("bridge_chat"):
            return
        client = qwen_session.client()
        _qwen_web_gateway_resend(client)
        _qwen_web_persist(client)
    except qwen_web.QwenWebError:
        pass  # no session yet: nothing to auto-send
    except Exception:
        LOG.exception("qwen web: gateway-up auto-bridge failed")


@app.route("/api/qwen/web/state")
def api_qwen_web_state():
    return jsonify(qwen_session.status())


@app.route("/api/qwen/web/attach", methods=["POST"])
def api_qwen_web_attach():
    """Silent attach: lift the refresh_token cookie from the browser stores
    on this machine (Chrome/Edge/Brave/Firefox) and rotate a fresh pair.
    Nothing is pasted - cookie-paste auth is gone (user rule 07.12)."""
    try:
        result = qwen_session.attach()
    except qwen_web.QwenWebError as exc:
        return jsonify({"ok": False, "error": exc.message}), 400
    LOG.info("qwen web: attached as %s from %s",
             result.get("email"), result.get("source"))
    return jsonify({"ok": True, **result})


@app.route("/api/qwen/web/forget", methods=["POST"])
def api_qwen_web_forget():
    """Sign out of Qwen inside this app: drop the stored pair (the browsers
    keep their own cookies)."""
    _qwen_web_save({})
    _QWEN_WEB_MODELS.update({"ts": 0.0, "models": [], "agent": []})
    return jsonify({"ok": True})


@app.route("/api/qwen/web/window", methods=["POST"])
def api_qwen_web_window():
    """Open chat.qwen.ai in its own in-app WebView window (Arena Desktop);
    the session is lifted from that window the moment sign-in lands."""
    try:
        return jsonify(qwen_session.signin_window())
    except qwen_web.QwenWebError as exc:
        return jsonify({"ok": False, "error": exc.message}), 400


@app.route("/api/qwen/web/models")
def api_qwen_web_models():
    if time.time() - _QWEN_WEB_MODELS["ts"] < 300 and _QWEN_WEB_MODELS["models"]:
        return jsonify(_QWEN_WEB_MODELS)
    try:
        client = _qwen_web_client()
        models = client.models(agent=False)
        agent = [m["id"] for m in client.models(agent=True)]
    except qwen_web.QwenWebError as exc:
        return jsonify({"ok": False, "error": exc.message}), 400
    _QWEN_WEB_MODELS.update({"ts": time.time(), "models": models,
                             "agent": agent})
    return jsonify(_QWEN_WEB_MODELS)


@app.route("/api/qwen/web/chats")
def api_qwen_web_chats():
    try:
        return jsonify({"ok": True, "chats": _qwen_web_client().chats()})
    except qwen_web.QwenWebError as exc:
        return jsonify({"ok": False, "error": exc.message}), 400


@app.route("/api/qwen/web/history")
def api_qwen_web_history():
    """Ordered messages of a saved Qwen chat: the rail pill reopens a thread
    in the main composer exactly where it ended."""
    chat_id = str(request.args.get("chat_id") or "")
    if not chat_id:
        return jsonify({"ok": False, "error": "No chat id."}), 400
    try:
        title, messages = _qwen_web_client().history(chat_id)
        return jsonify({"ok": True, "title": title, "messages": messages})
    except qwen_web.QwenWebError as exc:
        return jsonify({"ok": False, "error": exc.message}), 400


@app.route("/api/qwen/web/workspace")
def api_qwen_web_workspace():
    chat_id = str(request.args.get("chat_id") or "")
    try:
        return jsonify({"ok": True,
                        "files": _qwen_web_client().workspace_files(chat_id)})
    except qwen_web.QwenWebError as exc:
        return jsonify({"ok": False, "error": exc.message}), 400


@app.route("/api/qwen/web/send", methods=["POST"])
def api_qwen_web_send():
    """Proxy the stream straight into the panel: the free web brain as a
    live streaming backend across every modality the HAR shows (chat,
    agent, webdev/artifacts, image, video, search)."""
    payload = request.get_json(silent=True) or {}
    text = str(payload.get("text") or "").strip()
    if not text:
        return jsonify({"ok": False, "error": "Empty message."}), 400
    modality = str(payload.get("modality") or "agent")
    if modality not in qwen_web.MODALITIES:
        modality = "agent"
    try:
        client = _qwen_web_client()
        chat_id = str(payload.get("chat_id") or "")
        if not chat_id:
            chat_id = client.new_chat(text[:40] or "Arena Desktop",
                                      str(payload.get("model") or "qwen4-max"),
                                      modality=modality)
        leaf, _title = client.chat_leaf(chat_id)
    except qwen_web.QwenWebError as exc:
        return jsonify({"ok": False, "error": exc.message}), 400

    def gen():
        yield "data: " + json.dumps({"kind": "meta",
                                     "chat_id": chat_id,
                                     "modality": modality}) + "\n\n"
        task_ids = []
        for event in client.stream(
                chat_id, leaf, text,
                str(payload.get("model") or "qwen4-max"),
                str(payload.get("style") or "Thinking"),
                str(payload.get("intensity") or "High"),
                modality=modality):
            if event.get("kind") == "task" and event.get("task_id"):
                task_ids.append(event["task_id"])
            yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
        # Async generations (video) answer with a wanx task id; poll each to
        # the end so the panel gets the final URL instead of a dead "running".
        for task_id in dict.fromkeys(task_ids):
            try:
                final = client.wait_task(task_id)
            except Exception:
                continue
            yield "data: " + json.dumps(
                {"kind": "task", "task_id": task_id,
                 "status": final.get("task_status") or "done",
                 "content": (final.get("content") or "")[:1000],
                 "final": True}, ensure_ascii=False) + "\n\n"
        yield "data: " + json.dumps({"kind": "done", "response_id": ""}) + "\n\n"
        # Persist a rotated pair and, when the gateway is bound to a bridge
        # chat, hand Qwen the fresh bootstrap as the very next message.
        if _qwen_web_persist(client):
            _qwen_web_gateway_resend(client)

    return Response(stream_with_context(gen()),
                    mimetype="text/event-stream",
                    headers={"Cache-Control": "no-store",
                             "X-Accel-Buffering": "no"})


@app.route("/api/qwen/web/bridge", methods=["POST"])
def api_qwen_web_bridge():
    """One click: open an agent-mode chat through the native client and send
    the bootstrap message itself - the browser paste step disappears."""
    payload = request.get_json(silent=True) or {}
    gw = _gateway()
    url = str(gw.status().get("url") or "").rstrip("/")
    if not url:
        return jsonify({"ok": False,
                        "error": "The gateway tunnel is not up: start it in "
                                 "Settings first."}), 409
    try:
        client = _qwen_web_client()
        model = str(payload.get("model") or "qwen4-max")
        chat_id = client.new_chat("Arena bridge", model, modality="agent")
        result = client.send(chat_id, None,
                             _qwen_bootstrap_text(gw, url, payload),
                             model,
                             str(payload.get("style") or "Thinking"),
                             str(payload.get("intensity") or "High"),
                             modality="agent")
    except qwen_web.QwenWebError as exc:
        return jsonify({"ok": False, "error": exc.message}), 400
    # Remember this bridge chat: a later token rotation auto-sends the fresh
    # gateway bootstrap here as the next message (no paste, ever).
    store = _qwen_web_store()
    store.update({"bridge_chat": chat_id,
                  "profile": {"model": model,
                              "style": str(payload.get("style") or "Thinking"),
                              "intensity": str(payload.get("intensity") or "High"),
                              "modes": payload.get("modes") or ["agent", "tools"]}})
    _qwen_web_save(store)
    if _qwen_web_persist(client):
        _qwen_web_gateway_resend(client)
    LOG.info("qwen web: bridge session %s opened", chat_id)
    return jsonify({"ok": True, "chat_id": chat_id,
                    "reply": result["answer"][:400]})


@app.route("/api/qwen/token/rotate", methods=["POST"])
def api_qwen_token_rotate():
    return jsonify({"ok": True, "inbox_token": _gateway().rotate_inbox_token()})


@app.route("/api/qwen/inbox/<inbox_id>/decide", methods=["POST"])
def api_qwen_inbox_decide(inbox_id: str):
    payload = request.get_json(silent=True) or {}
    ok, message = _gateway().inbox_decide(inbox_id, bool(payload.get("approve")))
    return jsonify({"ok": ok, "state": message}), (200 if ok else 409)


def _qwen_bootstrap_text(gw, url: str, payload: dict) -> str:
    """The one message that opens a bridge session: protocol + profile.
    Shared by the manual paste flow and the native one-click flow."""
    token = gw.inbox_token()
    model = str(payload.get("model") or "qwen3.7-plus")
    style = str(payload.get("style") or "Thinking")
    intensity = str(payload.get("intensity") or "")
    modes = [str(m) for m in (payload.get("modes") or ["agent", "tools"])]
    profile = f"model {model}, reply style {style}"
    if style == "Thinking" and intensity:
        profile += f" ({intensity})"
    profile += "; chips: " + ", ".join(modes)
    text = (
        "You are the remote brain of my Arena Desktop machine. Bridge protocol, "
        "follow it exactly:\n"
        f"1. Base URL: {url} - Inbox token: {token}\n"
        f"2. To run anything on the machine, queue a job: curl -s -X POST "
        f"\"{url}/v1/inbox/jobs\" -H \"Content-Type: application/json\" "
        f"-H \"X-Inbox-Token: {token}\" -d '{{\"server\":\"workspace\","
        "\"steps\":[{\"tool\":\"read_file\",\"arguments\":{\"path\":\"README.md\"}}],"
        "\"note\":\"why this step is needed\"}' - the answer carries inbox_id.\n"
        f"3. Every job waits for MY approval on the desktop. Poll curl -s "
        f"\"{url}/v1/outbox?inbox_token={token}&inbox_id=<inbox_id>\" every 5 "
        "seconds until a result appears (status done, error or rejected). "
        "Rejected means I said no: never retry the same job, ask me instead.\n"
        "4. Send the token to no other host, never print it after this message, "
        "and run nothing in your own sandbox except the curl calls of this "
        "protocol.\n"
        f"Session profile: {profile}.\n"
        "Acknowledge with one line, BRIDGE READY, then wait for my first task."
    )
    return text


@app.route("/api/qwen/bootstrap", methods=["POST"])
def api_qwen_bootstrap():
    """The one message the person pastes into chat.qwen.ai to open a bridge
    session: the bridge protocol plus the session profile from the panel."""
    payload = request.get_json(silent=True) or {}
    gw = _gateway()
    url = str(payload.get("url") or gw.status().get("url") or "").rstrip("/")
    if not url:
        return jsonify({"ok": False,
                        "error": "The gateway tunnel is not up: start it in "
                                 "Settings first, the bridge rides on it."}), 409
    return jsonify({"ok": True,
                    "text": _qwen_bootstrap_text(gw, url, payload),
                    "url": url})


@app.route("/api/components")
def api_components():
    refresh = request.args.get("refresh") in ("1", "true")
    payload = {"components": components.detect(refresh=refresh)}
    payload.update(components.install_status())
    return jsonify(payload)


@app.route("/api/components/install", methods=["POST"])
def api_components_install():
    data = request.get_json(silent=True) or {}
    result = components.start_install(str(data.get("id") or ""))
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/mode", methods=["POST"])
def api_mode():
    global _ui_mode, _ui_modality
    data = request.get_json(silent=True) or {}
    mode = data.get("mode", "battle")
    if mode not in contracts.UI_MODES:
        return jsonify({"ok": False, "error": f"Invalid mode: {mode}",
                        "code": "unsupported_selection"}), 400
    # Switching mode never fails on the previously selected work type:
    # Agent simply runs as Text (its work-type selector is hidden), and an
    # Auto/Video selection only survives in Battle. An explicit modality in
    # the same request is honored after the same normalization.
    requested = data.get("modality") if isinstance(data.get("modality"), str) and data.get("modality") else _ui_modality
    mode, modality = contracts.normalize_ui_selection(mode, requested)
    api_mode_val = contracts.api_mode(mode)
    client = get_client()
    client.active_mode = api_mode_val
    client.active_modality = contracts.api_modality(modality)
    client.eval_id = None
    _ui_mode, _ui_modality = mode, modality
    return jsonify({"ok": True, "mode": mode, "api_mode": api_mode_val,
                    "modality": modality, "api_modality": client.active_modality})


@app.route("/api/modality", methods=["POST"])
def api_modality():
    global _ui_modality
    data = request.get_json(silent=True) or {}
    modality = data.get("modality", "chat")
    if _ui_mode == "agent":
        # Agent has no work-type selector; a stale modality call is a no-op
        # that lands on Text instead of an error the user cannot fix in UI.
        modality = "text"
    error = _selection_error(_ui_mode, modality)
    if error:
        return jsonify({"ok": False, "error": error, "code": "unsupported_selection"}), 400
    api_mod = contracts.api_modality(modality)
    client = get_client()
    client.active_modality = api_mod
    client.eval_id = None
    _ui_modality = modality
    return jsonify({"ok": True, "modality": modality, "api_modality": api_mod})


@app.route("/api/new", methods=["POST"])
def api_new_chat():
    global _conversation_history, _current_chat_id
    client = get_client()
    client.eval_id = None
    client.sources.clear()
    _conversation_history = []
    _current_chat_id = str(uuid.uuid4())
    return jsonify({"ok": True, "chat_id": _current_chat_id})


@app.route("/api/history")
def api_history():
    return jsonify(_conversation_history)


@app.route("/api/chats")
def api_chats_list():
    return jsonify(_list_chats())


@app.route("/api/chats/<chat_id>")
def api_chat_load(chat_id):
    global _conversation_history, _current_chat_id, _ui_mode, _ui_modality
    data = _load_chat(chat_id)
    if not data:
        return jsonify({"error": "Chat not found"}), 404
    # Reopening a chat must restore the server-side mode as well as the UI.
    # Otherwise a follow-up could silently be sent as a different type of chat.
    saved_mode, saved_modality = data.get("mode"), data.get("modality")
    if saved_mode in MODE_API_MAP and saved_modality in MODALITY_API_MAP:
        # Legacy chats may contain combinations Arena never supported (for
        # example Direct+Video or Agent+Code).  Normalize the live state and
        # the returned copy; do not silently restore an impossible request.
        _ui_mode, _ui_modality = contracts.normalize_ui_selection(saved_mode, saved_modality)
        if _ui_modality == "auto" and data.get("messages"):
            # Auto only exists before the first message; a started chat was
            # resolved to a concrete modality (legacy saves meant Text).
            _ui_modality = "text"
        data = dict(data, mode=_ui_mode, modality=_ui_modality)
    if data.get("mode") == "agent":
        # The internally assigned Agent model is an implementation detail and
        # is never a user-facing choice or label.  Keep the on-disk copy for
        # server-side continuation, but sanitize the copy sent to the UI.
        clean_messages = []
        for message in data.get("messages") or []:
            if isinstance(message, dict) and message.get("role") == "assistant":
                message = dict(message, names={"a": "Agent", "b": None})
            clean_messages.append(message)
        data = dict(data, model_a=None, model_b=None, messages=clean_messages)
    _current_chat_id = chat_id
    _conversation_history = data.get("messages", [])
    client = get_client()
    client.active_mode = contracts.api_mode(_ui_mode)
    client.active_modality = contracts.api_modality(_ui_modality)
    client.eval_id = data.get("eval_id")
    data = dict(data, history_chars=_history_chars(data.get("messages") or []))
    return jsonify(data)


@app.route("/api/chats/<chat_id>/webdev-recheck", methods=["POST"])
def api_chat_webdev_recheck(chat_id):
    data = _load_chat(chat_id)
    if not data:
        return jsonify({"error": "Chat not found"}), 404
    store = _accounts_load()
    if not _chat_visible(data, store.get("current"), _first_account_id(store)):
        return jsonify({"error": "Chat not found"}), 404
    if _chat_generating(chat_id):
        return jsonify({"ok": False, "code": "busy"}), 409
    if data.get("modality") != "code":
        return jsonify({"ok": True, "previews": []})
    messages = data.get("messages") or []
    client = get_client()
    found = []
    # Recheck only the latest assistant turn; older turns are already stored.
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        ids = message.get("arena_message_ids") or {}
        artifacts = message.setdefault("artifacts", [])
        for lane, mid in ids.items():
            if lane not in ("a", "b") or any(x.get("lane", "a") == lane and x.get("url") for x in artifacts if isinstance(x, dict)):
                continue
            try:
                url = _webdev_metadata(client, mid)
                conv = {"preview_artifacts": artifacts}
                if url and _record_preview(conv, lane, url):
                    found.append({"msg_index": index, "lane": lane, "url": url})
            except Exception:
                LOG.debug("webdev preview recheck failed", exc_info=True)
        break
    # The network lookup can overlap a new send or another local save. Re-read
    # under the same lock as chat writes and match by Arena message ID, never
    # write the stale pre-request snapshot back over newer user messages.
    saved = []
    if found:
        with _chat_setup_lock, _chat_file_lock:
            current_store = _accounts_load()
            latest = _load_chat(chat_id)
            if (latest and not _chat_generating(chat_id)
                    and _chat_visible(latest, current_store.get("current"), _first_account_id(current_store))):
                latest_messages = latest.get("messages") or []
                for preview in found:
                    original = messages[preview["msg_index"]]
                    mid = (original.get("arena_message_ids") or {}).get(preview["lane"])
                    for index, message in enumerate(latest_messages):
                        if (isinstance(message, dict) and message.get("role") == "assistant"
                                and (message.get("arena_message_ids") or {}).get(preview["lane"]) == mid):
                            artifacts = message.setdefault("artifacts", [])
                            if _record_preview({"preview_artifacts": artifacts}, preview["lane"], preview["url"]):
                                saved.append(dict(preview, msg_index=index))
                            break
                if saved:
                    _save_chat(chat_id, latest.get("title") or "Chat", latest_messages,
                               mode=latest.get("mode") or "direct", modality=latest.get("modality") or "code",
                               model_a=latest.get("model_a"), model_b=latest.get("model_b"), eval_id=latest.get("eval_id"))
    return jsonify({"ok": True, "previews": saved})


@app.route("/api/chats/<chat_id>/refresh", methods=["POST"])
def api_chat_refresh(chat_id):
    """Pull later arena.ai turns into an already-linked local chat.

    Importing used to be a one-time snapshot: if the same conversation was
    continued in a browser, the desktop copy silently stayed behind.  This
    endpoint downloads the authoritative Arena transcript again and merges it
    without duplicating the turns already present locally.  It deliberately
    refuses to pretend a refresh happened when Arena does not return a
    readable transcript for a non-empty local chat.
    """
    global _conversation_history
    if not _validate_chat_id(chat_id):
        return jsonify({"error": "Invalid chat id", "code": "bad_request"}), 400
    data = _load_chat(chat_id)
    if not data:
        return jsonify({"error": "Chat not found", "code": "not_found"}), 404
    if _chat_generating(chat_id):
        return jsonify({"error": "This chat is generating right now. Refresh it when the answer finishes.",
                        "code": "busy"}), 409

    native = data.get("native") if isinstance(data.get("native"), dict) else {}
    session_id = native.get("session_id")
    is_agentic = data.get("agent_backend") == "arena" or bool(session_id)
    remote_id = session_id or data.get("eval_id")
    if not remote_id:
        return jsonify({"error": "This chat is not linked to an arena.ai conversation, so there is nothing to refresh.",
                        "code": "unlinked"}), 422

    local_messages = data.get("messages") if isinstance(data.get("messages"), list) else []
    if is_agentic:
        session, error, status = _arena_get_json(
            contracts.PATHS["chat_session"].format(
                session_id=urllib.parse.quote(str(remote_id))), timeout=45)
        if error:
            code = 503 if status == 0 else status
            return jsonify({"ok": False, "error": error, "code": "arena_refresh"}), code
        if not isinstance(session, dict):
            return jsonify({"ok": False, "error": "Arena did not return a readable Agent transcript.",
                            "code": "arena_refresh"}), 422
        remote_messages = history_sync.agentic_messages(session)
        snapshot_ids = history_sync.agentic_message_ids(session)
        # v6.12.20: the snapshot contract is reverse-engineered, so it is
        # logged - structure only, never message text or credentials.  This is
        # what confirms whether the page carries stable ids and whether older
        # pages are reachable through `pagination`.
        container = history_sync._agentic_container(session)
        raw_messages = container.get("messages") if isinstance(container.get("messages"), list) else []
        first_keys = sorted(raw_messages[0].keys())[:14] if raw_messages and isinstance(raw_messages[0], dict) else None
        pagination = container.get("pagination")
        LOG.info("snapshot diag: chat=%s raw=%s out=%s ids=%s keys=%s pagination_keys=%s first_msg_keys=%s",
                 chat_id[:8], len(raw_messages), len(remote_messages), len(snapshot_ids),
                 sorted(container.keys())[:14],
                 sorted(pagination.keys())[:8] if isinstance(pagination, dict) else pagination,
                 first_keys)
        if local_messages and not remote_messages:
            return jsonify({"ok": False, "error": "Arena did not return a readable Agent transcript.",
                            "code": "arena_refresh"}), 422
        merge_notes: list = []
        merged, added = history_sync.merge_messages(local_messages, remote_messages,
                                                    notes=merge_notes)
        title = history_sync.agentic_title(session) or data.get("title") or "Arena Agent"
        cursor = history_sync.agentic_last_event_id(session)
        # The snapshot cursor may lag the locally consumed one by a few
        # control records; rewinding to it replays the previous turn's
        # turn-complete into the next continuation (instant empty reply).
        cursor = _native_cursor_max(native.get("last_event_id"), cursor)
        native_out = dict(native)
        native_out.update({
            "backend": "arena",
            "session_id": str(remote_id),
            "trigger_address": native.get("trigger_address") or str(remote_id),
            "last_event_id": cursor,
            "needs_drain": False if cursor else bool(native.get("needs_drain")),
        })
        if snapshot_ids:
            # v6.12.20: the replay guard used to keep only the last 40 message
            # ids, while a turn that opens behind the session head replays
            # hundreds of records (desktop-28.log:1486 - records=899).  Every
            # id the snapshot lists is known content: seed the whole set.
            known = [str(i) for i in (native.get("seen_msg_ids") or []) if i]
            for message_id in snapshot_ids:
                if message_id not in known:
                    known.append(message_id)
            native_out["seen_msg_ids"] = known[-_SEEN_MSG_IDS_CAP:]
        _save_chat(chat_id, title=title, messages=merged, mode="agent", modality="text",
                   model_a=None, model_b=None, eval_id=str(remote_id),
                   source=data.get("source") or "arena", agent_backend="arena",
                   native=native_out)
        kind = "agentic"
    else:
        session, error, status = _arena_get_json(
            contracts.PATHS["evaluation"].format(
                eval_id=urllib.parse.quote(str(remote_id))), timeout=45)
        if error:
            code = 503 if status == 0 else status
            return jsonify({"ok": False, "error": error, "code": "arena_refresh"}), code
        try:
            converted = history_sync.session_to_local(session, model_name=_model_name)
        except Exception as exc:
            return jsonify({"ok": False, "error": f"Could not read this Arena chat: {exc}",
                            "code": "arena_refresh"}), 422
        remote_messages = converted.get("messages") or []
        if local_messages and not remote_messages:
            return jsonify({"ok": False, "error": "Arena did not return a readable transcript.",
                            "code": "arena_refresh"}), 422
        merge_notes: list = []
        merged, added = history_sync.merge_messages(local_messages, remote_messages,
                                                    notes=merge_notes)
        title = converted.get("title") or data.get("title") or "Arena chat"
        _save_chat(chat_id, title=title, messages=merged,
                   mode=data.get("mode") or converted.get("mode") or "battle",
                   modality=data.get("modality") or converted.get("modality") or "text",
                   model_a=data.get("model_a") or converted.get("model_a"),
                   model_b=data.get("model_b") or converted.get("model_b"),
                   eval_id=str(remote_id), source=data.get("source") or "arena")
        kind = "evaluation"

    if _current_chat_id == chat_id:
        _conversation_history = merged
        get_client().eval_id = str(remote_id)
    LOG.info("chat refresh: chat=%s kind=%s added=%s total=%s", chat_id[:8], kind, added, len(merged))
    LOG.info("chat refresh: merge %s", "; ".join(merge_notes) or "-")
    LOG.info("chat refresh: local shape %s", _transcript_shape(local_messages))
    LOG.info("chat refresh: remote shape %s", _transcript_shape(remote_messages))
    LOG.info("chat refresh: merged shape %s", _transcript_shape(merged))
    return jsonify({"ok": True, "chat_id": chat_id, "kind": kind,
                    "added": added, "total": len(merged), "title": title})


@app.route("/api/chats/<chat_id>/compact", methods=["POST"])
def api_chat_compact(chat_id):
    """Arm a context reset: the next message starts a fresh Arena session
    seeded with a digest of everything so far.  The local transcript is
    untouched; only the server-side context restarts."""
    if not _validate_chat_id(chat_id):
        return jsonify({"error": "Invalid chat id", "code": "bad_request"}), 400
    data = _load_chat(chat_id)
    if not data:
        return jsonify({"error": "Chat not found", "code": "not_found"}), 404
    if _chat_generating(chat_id):
        return jsonify({"error": "Wait for the current answer to finish, then compact.",
                        "code": "busy"}), 409
    if (data.get("modality") or "") in ("image", "video"):
        return jsonify({"error": "Compact is for text conversations.",
                        "code": "unsupported"}), 400
    messages = list(data.get("messages") or [])
    real = [m for m in messages if isinstance(m, dict) and m.get("role") in ("user", "assistant")]
    if len(real) < 2:
        return jsonify({"error": "There is nothing to compact yet.",
                        "code": "empty"}), 400
    digest = _build_digest(data)
    memory_path = _append_digest_to_memory(data, digest)
    marker = {"role": "notice", "compact": True, "digest_chars": len(digest),
              "text": "Context compacted \u2014 this conversation continues in a fresh "
                      "Arena session with a summary of everything above."}
    messages.append(marker)
    try:
        _save_chat(chat_id, title=data.get("title") or "Conversation", messages=messages,
                   mode=data.get("mode") or "battle", modality=data.get("modality") or "text",
                   model_a=data.get("model_a"), model_b=data.get("model_b"),
                   eval_id=None, tools_guide=False, mcp_guide_hash="",
                   agent_backend=data.get("agent_backend"), native={},
                   memory_hash="", pending_digest=digest)
    except Exception:
        LOG.exception("compact save failed")
        return jsonify({"error": "Could not save the compacted chat.", "code": "save_failed"}), 500
    return jsonify({"ok": True, "digest_chars": len(digest),
                    "history_chars": len(digest),
                    "memory_saved": bool(memory_path), "notice": marker["text"]})


@app.route("/api/memory")
def api_memory_get():
    folder = _chosen_ws()
    memory_file = _global_memory_file()
    return jsonify({
        "enabled": _memory_enabled(),
        "track": _request_track(),
        "folder": str(folder) if folder else None,
        "global": _read_memory_file(memory_file, 100_000),
        "workspace": (_read_memory_file(Path(folder) / MEMORY_FILE_NAME, 100_000)
                      if folder else None),
    })


@app.route("/api/memory", methods=["POST"])
def api_memory_save():
    data = request.get_json(silent=True) or {}
    folder = _chosen_ws()
    memory_file = _global_memory_file()
    try:
        if isinstance(data.get("global"), str):
            memory_file.parent.mkdir(parents=True, exist_ok=True)
            memory_file.write_text(data["global"], encoding="utf-8")
        if isinstance(data.get("workspace"), str) and folder:
            Path(folder).mkdir(parents=True, exist_ok=True)
            (Path(folder) / MEMORY_FILE_NAME).write_text(data["workspace"], encoding="utf-8")
    except OSError as e:
        return jsonify({"error": f"Could not save memory: {e}", "code": "save_failed"}), 500
    if "enabled" in data:
        _settings_store({"memory_enabled": bool(data.get("enabled"))})
    return jsonify({"ok": True, "enabled": _memory_enabled(),
                    "track": _request_track(),
                    "folder": str(folder) if folder else None})


_update_cache = {"t": 0.0, "data": None}


def _version_tuple(v) -> tuple:
    parts = []
    for bit in str(v or "").lstrip("v").split("."):
        try:
            parts.append(int(bit))
        except ValueError:
            parts.append(0)
    return tuple(parts) or (0,)


@app.route("/api/update-check")
def api_update_check():
    """Compare APP_VERSION with the latest GitHub release (cached 6h).

    With the beta channel on, the newest pre-release counts too; each
    channel keeps its own cache slot."""
    cfg = load_config()
    enabled = cfg.get("update_check") is not False
    beta = cfg.get("beta_updates") is True
    channel = "beta" if beta else "stable"
    force = request.args.get("force") == "1"
    now = time.time()
    slot = _update_cache.setdefault(channel, {"t": 0.0, "data": None})
    if not force and slot["data"] and now - slot["t"] < 6 * 3600:
        return jsonify(dict(slot["data"], enabled=enabled, cached=True))
    data = {"current": APP_VERSION, "latest": None, "update": False, "url": None,
            "error": None, "channel": channel, "prerelease": False}
    repo = "https://api.github.com/repos/Maxusimlive/Arena-Desktop"
    url = f"{repo}/releases?per_page=10" if beta else f"{repo}/releases/latest"
    try:
        r = requests.get(url,
                         headers={"Accept": "application/vnd.github+json",
                                  "User-Agent": f"Arena-Desktop/{APP_VERSION}"}, timeout=6)
        if r.status_code == 200:
            payload = r.json()
            if beta:
                payload = next((x for x in payload if isinstance(x, dict) and not x.get("draft")), {})
            latest = str(payload.get("tag_name") or "").lstrip("v")
            data["latest"] = latest or None
            data["url"] = payload.get("html_url")
            data["prerelease"] = bool(payload.get("prerelease"))
            data["update"] = bool(latest) and _version_tuple(latest) > _version_tuple(APP_VERSION)
        else:
            data["error"] = f"GitHub returned {r.status_code}"
    except Exception as e:
        data["error"] = f"{type(e).__name__}: {e}"
    slot.update(t=now, data=data)
    return jsonify(dict(data, enabled=enabled))


def _settings_bundle() -> dict:
    """Everything Settings export carries: config, memory files, MCP config.
    Account cookies are never part of it."""
    cfg = load_config()
    bundle = {"app": "Arena Desktop", "version": 1,
              "config": {key: value for key, value in cfg.items() if key in _SETTINGS_ALLOWLIST},
              "memory_global": _read_memory_file(GLOBAL_MEMORY_FILE, 100_000)}
    folder = _chosen_ws()
    bundle["memory_workspace"] = (
        _read_memory_file(Path(folder) / MEMORY_FILE_NAME, 100_000) if folder else None)
    try:
        mcp_file = connectors._config_path()
        bundle["mcp"] = json.loads(mcp_file.read_text(encoding="utf-8")) if mcp_file.exists() else None
    except Exception:
        bundle["mcp"] = None
    return bundle


@app.route("/api/settings/export")
def api_settings_export():
    return jsonify(_settings_bundle())


@app.route("/api/settings/import", methods=["POST"])
def api_settings_import():
    data = request.get_json(silent=True) or {}
    if data.get("app") != "Arena Desktop" or not isinstance(data.get("config"), dict):
        return jsonify({"error": "That file is not an Arena Desktop settings export.",
                        "code": "bad_file"}), 400
    backup_dir = COOKIE_FILE.parent / "backups"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / f"settings-{stamp}.json").write_text(
            json.dumps(_settings_bundle(), ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError as e:
        return jsonify({"error": f"Could not back up the current settings first: {e}",
                        "code": "backup_failed"}), 500
    cfg = load_config()
    cfg.update({key: value for key, value in data["config"].items() if key in _SETTINGS_ALLOWLIST})
    save_config(cfg)
    try:
        if isinstance(data.get("memory_global"), str):
            GLOBAL_MEMORY_FILE.parent.mkdir(parents=True, exist_ok=True)
            GLOBAL_MEMORY_FILE.write_text(data["memory_global"], encoding="utf-8")
        folder = _chosen_ws()
        if folder and isinstance(data.get("memory_workspace"), str):
            (Path(folder) / MEMORY_FILE_NAME).write_text(data["memory_workspace"], encoding="utf-8")
        if isinstance(data.get("mcp"), (dict, list)):
            mcp_file = connectors._config_path()
            mcp_file.parent.mkdir(parents=True, exist_ok=True)
            mcp_file.write_text(json.dumps(data["mcp"], ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError as e:
        return jsonify({"error": f"Import partially failed: {e}", "code": "save_failed"}), 500
    return jsonify({"ok": True, "backup": stamp})


_URL_RE = re.compile(r"(https?://[A-Za-z0-9.\-]+)(/[^\s'\"]*)?")


def _redact_urls(line: str) -> str:
    """Reduce URLs in a log line to scheme+host+path (never the query)."""
    return _URL_RE.sub(lambda m: m.group(1) + (m.group(2) or "").split("?")[0], line)


_UPLOAD_DIAGNOSTICS_LOCK = threading.Lock()
_UPLOAD_DIAGNOSTICS: list = []
_UPLOAD_DIAGNOSTICS_MAX = 20
_UPLOAD_SOURCE_VALUES = {"picker", "paste", "drop", "workspace", "retry", "unknown"}
_UPLOAD_STAGE_VALUES = {
    "auth", "received", "sniff", "prepare", "validate", "mint_upload",
    "storage_put", "signed_url", "complete",
}
_UPLOAD_KIND_VALUES = {"evaluation", "agent"}


def _safe_upload_token(value, fallback="unknown", limit=64) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"[^a-z0-9._/+:-]+", "-", text).strip("-")
    return text[:limit] or fallback


def _safe_upload_image_meta(meta) -> Optional[dict]:
    if not isinstance(meta, dict):
        return None
    safe = {}
    for key in ("format", "mode", "output_mode", "inspection"):
        if meta.get(key) is not None:
            safe[key] = _safe_upload_token(meta.get(key), "unknown", 32).upper()
    for key in ("width", "height", "output_width", "output_height"):
        try:
            number = int(meta.get(key) or 0)
        except (TypeError, ValueError):
            number = 0
        if number > 0:
            safe[key] = number
    for key in ("animated", "normalized", "filename_corrected"):
        if isinstance(meta.get(key), bool):
            safe[key] = meta[key]
    reasons = meta.get("reasons")
    if isinstance(reasons, list):
        safe["reasons"] = [_safe_upload_token(reason, "other", 32) for reason in reasons[:6]]
    return safe


def _record_upload_diagnostic(context: dict, *, stage: str, outcome: str,
                              http_status: int, code: str = "ok",
                              arena_status=None, storage_status=None) -> dict:
    """Remember one upload attempt as metadata only.

    Deliberately excluded: filename, file bytes/content hash, Arena storage
    key, presigned/signed URL, cookies and free-form Arena error text.
    """
    source = _safe_upload_token(context.get("source"), "unknown", 24)
    if source not in _UPLOAD_SOURCE_VALUES:
        source = "unknown"
    kind = _safe_upload_token(context.get("kind"), "evaluation", 24)
    if kind not in _UPLOAD_KIND_VALUES:
        kind = "evaluation"
    stage = _safe_upload_token(stage, "received", 24)
    if stage not in _UPLOAD_STAGE_VALUES:
        stage = "received"

    def safe_int(value):
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    def safe_status(value):
        try:
            number = int(value)
        except (TypeError, ValueError):
            return None
        return number if 0 <= number <= 999 else None

    extension = Path(str(context.get("extension") or "")).suffix.lower()
    extension = re.sub(r"[^a-z0-9.]+", "", extension)[:12]
    entry = {
        "id": _safe_upload_token(context.get("id"), uuid.uuid4().hex[:10], 16),
        "time": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "stage": stage,
        "outcome": "ok" if outcome == "ok" else "error",
        "http_status": safe_status(http_status) or 0,
        "arena_status": safe_status(arena_status),
        "storage_status": safe_status(storage_status),
        "code": _safe_upload_token(code, "ok" if outcome == "ok" else "error", 48),
        "kind": kind,
        "app_mode": _safe_upload_token(context.get("app_mode"), "unknown", 32),
        "modality": _safe_upload_token(context.get("modality"), "unknown", 32),
        "source": source,
        "attempt": min(99, max(1, safe_int(context.get("attempt") or 1))),
        "declared_type": _safe_upload_token(context.get("declared_type"), "unknown", 64),
        "detected_type": _safe_upload_token(context.get("detected_type"), "unknown", 64),
        "resolved_type": _safe_upload_token(context.get("resolved_type"), "unknown", 64),
        "extension": extension or "-",
        "bytes_in": safe_int(context.get("bytes_in")),
        "bytes_out": safe_int(context.get("bytes_out")),
        "image": _safe_upload_image_meta(context.get("image")),
    }
    with _UPLOAD_DIAGNOSTICS_LOCK:
        _UPLOAD_DIAGNOSTICS.append(entry)
        del _UPLOAD_DIAGNOSTICS[:-_UPLOAD_DIAGNOSTICS_MAX]
    return entry


def _upload_diagnostics_snapshot() -> list:
    with _UPLOAD_DIAGNOSTICS_LOCK:
        return [dict(entry) for entry in _UPLOAD_DIAGNOSTICS]


def _upload_diagnostic_lines() -> list:
    lines = []
    for entry in _upload_diagnostics_snapshot():
        parts = [
            entry["time"],
            f"id={entry['id']}",
            f"outcome={entry['outcome']}",
            f"stage={entry['stage']}",
            f"http={entry['http_status']}",
            f"code={entry['code']}",
            f"kind={entry['kind']}",
            f"mode={entry['app_mode']}",
            f"modality={entry['modality']}",
            f"source={entry['source']}",
            f"attempt={entry['attempt']}",
            f"declared={entry['declared_type']}",
            f"detected={entry['detected_type']}",
            f"resolved={entry['resolved_type']}",
            f"ext={entry['extension']}",
            f"bytes={entry['bytes_in']}->{entry['bytes_out']}",
        ]
        if entry.get("arena_status") is not None:
            parts.append(f"arena_http={entry['arena_status']}")
        if entry.get("storage_status") is not None:
            parts.append(f"storage_http={entry['storage_status']}")
        image = entry.get("image") or {}
        if image:
            descriptor = image.get("format") or "image"
            if image.get("width") and image.get("height"):
                descriptor += f":{image['width']}x{image['height']}"
            if image.get("output_width") and image.get("output_height"):
                descriptor += f"->{image['output_width']}x{image['output_height']}"
            if image.get("mode"):
                descriptor += f":{image['mode']}"
            parts.append(f"image={descriptor}")
            parts.append(f"normalized={str(bool(image.get('normalized'))).lower()}")
            if image.get("reasons"):
                parts.append("reasons=" + ",".join(image["reasons"]))
        lines.append(" ".join(parts))
    return lines


@app.route("/api/diagnostics")
def api_diagnostics():
    """A copyable support report: versions and state, no prompts or cookies."""
    import platform as _platform
    try:
        signed_in = COOKIE_FILE.exists() and COOKIE_FILE.stat().st_size > 0
    except OSError:
        signed_in = False
    lines = [
        f"Arena Desktop {APP_VERSION}",
        f"Platform: {_platform.platform()}",
        f"Python: {_platform.python_version()}",
        f"Packaged EXE: {bool(getattr(sys, 'frozen', False))}",
        f"Engine window: {_engine_on()}",
        f"Signed in (cookie present): {bool(signed_in)}",
        f"Permission mode: {_perm_mode()}",
        f"Workspace folder chosen: {_chosen_ws() is not None}",
        f"Memory enabled: {_memory_enabled()}",
        f"Local chats: {len(_list_chats())}",
    ]
    upload_lines = _upload_diagnostic_lines()
    lines += ["", "--- Upload attempts, last 20 (metadata only; no names, content, hashes or URLs) ---"]
    lines += upload_lines or ["none recorded in this app session"]
    # Gateway/cloudflared: when a tunnel will not stay up, cloudflared's own
    # last lines are the diagnosis — include them (never the pairing code).
    try:
        cf_path = components.cloudflared_path()
        gw = _gateway().status() if _GATEWAY is not None else {}
        lines += ["", "--- Agent Gateway ---",
                  f"cloudflared: {cf_path or 'not found'}",
                  f"Gateway state: {gw.get('state') or 'never started'}",
                  f"Gateway error: {gw.get('error') or 'none'}",
                  f"Tunnel protocol: {gw.get('tunnel_protocol') or 'default (quic)'}",
                  f"Tunnel registered: {gw.get('tunnel_registered')}",
                  f"Public reachability check (informational): {gw.get('public_check') or 'not run'}"]
        tunnel_tail = [str(x) for x in (gw.get("tunnel_log") or [])][-25:]
        lines += ["cloudflared output, last lines:"]
        lines += [_redact_urls(x) for x in tunnel_tail] or ["(no output captured)"]
        recent_calls = gw.get("calls") or []
        if recent_calls:
            lines += ["", "Recent gateway tool calls (server:tool, result, ms):"]
            lines += [f"{c.get('server')}:{c.get('tool')} · {'ok' if c.get('ok') else 'failed'} · {c.get('ms')} ms"
                      for c in recent_calls[:20]]
    except Exception as e:  # diagnostics must never fail because of this
        lines += ["", f"--- Agent Gateway ---\n(unavailable: {type(e).__name__})"]
    try:
        tail = (COOKIE_FILE.parent / "desktop.log").read_text(
            encoding="utf-8", errors="replace").splitlines()[-60:]
    except OSError:
        tail = []
    if tail:
        lines += ["", "--- desktop.log, last lines (URLs reduced to host+path) ---"]
        lines += [_redact_urls(line) for line in tail]
    return jsonify({"text": "\n".join(lines)})


_QUESTIONS: dict = {}
_questions_lock = threading.Lock()
_MEDIA_CHOICES: dict = {}
_media_choices_lock = threading.Lock()
QUESTION_TIMEOUT = 600
_NATIVE_CAS_HASH_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
STREAM_IDLE_TIMEOUT = 90   # seconds of silence before a stalled model stream is closed
CHILD_TIME_BUDGET = 360    # max seconds one sub-agent (or fan-out child) may run


def _question_answer(qid):
    with _questions_lock:
        q = _QUESTIONS.get(qid)
        return (q or {}).get("answer")


def _media_choice_answer(choice_id):
    with _media_choices_lock:
        item = _MEDIA_CHOICES.get(choice_id)
        return copy.deepcopy((item or {}).get("answer"))


def _native_cas_url(media_hash) -> Optional[str]:
    value = str(media_hash or "")
    return f"/api/native-cas/{value}" if _NATIVE_CAS_HASH_RE.match(value) else None


def _apply_media_attribution(choice: dict, attribution) -> dict:
    """Attach model reveal data to a media choice and each candidate."""
    if not isinstance(choice, dict):
        return choice
    if not isinstance(attribution, list):
        attribution = []
    by_index = {}
    current = choice.get("attribution") if isinstance(choice.get("attribution"), list) else []
    for item in [*current, *attribution]:
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        merged = dict(by_index.get(index) or {"index": index})
        for key in ("model_name", "organization", "is_private"):
            if item.get(key) not in (None, ""):
                merged[key] = item[key]
        by_index[index] = merged
    choice["attribution"] = [by_index[key] for key in sorted(by_index)]
    for candidate in choice.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        reveal = by_index.get(candidate.get("index")) or {}
        for key in ("model_name", "organization", "is_private"):
            if reveal.get(key) not in (None, ""):
                candidate[key] = reveal[key]
    return choice


def _public_media_choice(choice: dict, choice_id=None, tool_call_id=None, chat_id=None) -> dict:
    """Desktop-safe form of one native image choice.

    Arena identifies generated candidates by content hash, not a public URL.
    The UI therefore receives this app's authenticated same-origin CAS proxy
    URL.  The hash remains in the saved choice so a later reopen can fetch the
    same candidate again and so the exact server output can be rebuilt.
    """
    public = copy.deepcopy(choice or {})
    public.setdefault("kind", "image")
    public.setdefault("status", "awaiting_user_response")
    if choice_id:
        public["id"] = str(choice_id)
    if tool_call_id:
        public["tool_call_id"] = str(tool_call_id)
    if chat_id:
        public["chat_id"] = str(chat_id)
    candidates = []
    for candidate in public.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        item = dict(candidate)
        url = item.get("url")
        if not (isinstance(url, str) and url.startswith(("http://", "https://", "/api/native-cas/"))):
            item["url"] = _native_cas_url(item.get("hash"))
        candidates.append(item)
    public["candidates"] = candidates
    return _apply_media_attribution(public, public.get("attribution") or [])


def _parse_todos(raw: str) -> list:
    """Parse a model checklist: one step per line, [x]/[~]/[ ] markers."""
    items = []
    for line in str(raw or "").splitlines():
        line = line.strip().lstrip("-*").strip()
        if not line:
            continue
        status = "pending"
        marker = line[:3].lower()
        if marker in ("[x]", "[\u2713]"):
            status, line = "done", line[3:].strip()
        elif marker in ("[~]", "[>]", "[*]", "[-]"):
            status, line = "doing", line[3:].strip()
        elif marker == "[ ]":
            line = line[3:].strip()
        if line:
            items.append({"text": line[:200], "status": status})
        if len(items) >= 30:
            break
    return items


@app.route("/api/questions")
def api_questions():
    """Questions from models that are still waiting for the user."""
    with _questions_lock:
        items = [{k: q.get(k) for k in ("id", "chat_id", "kind", "question", "plan", "options", "custom", "lane", "subagent")}
                 for q in _QUESTIONS.values() if q.get("answer") is None]
    return jsonify(items)


@app.route("/api/questions/<qid>", methods=["POST"])
def api_question_answer(qid):
    data = request.get_json(silent=True) or {}
    answer = str(data.get("answer") or "").strip()
    if not answer:
        return jsonify({"error": "Write or pick an answer first.", "code": "empty"}), 400
    with _questions_lock:
        q = _QUESTIONS.get(qid)
        if not q or q.get("answer") is not None:
            return jsonify({"error": "That question is no longer waiting.", "code": "gone"}), 404
        q["answer"] = answer[:2000]
    return jsonify({"ok": True})


def _aligned_voice_stats(value, count, integer=False):
    if not isinstance(value, list):
        return None
    result = []
    for position in range(max(0, count)):
        raw = value[position] if position < len(value) else 0
        try:
            number = int(raw) if integer else float(raw)
        except (TypeError, ValueError, OverflowError):
            number = 0
        limit = 1000 if integer else 86400.0
        number = min(limit, max(0, number))
        result.append(number if integer else round(number, 3))
    return result


@app.route("/api/media-choices")
def api_media_choices():
    """Native Agent image/voice choices still waiting for the user."""
    with _media_choices_lock:
        items = []
        for item in _MEDIA_CHOICES.values():
            if item.get("answer") is not None:
                continue
            public = copy.deepcopy(item.get("media_choice") or {})
            public.update({
                "id": item.get("id"),
                "chat_id": item.get("chat_id"),
                "tool_call_id": item.get("tool_call_id"),
            })
            items.append(public)
    return jsonify(items)


@app.route("/api/media-choices/<choice_id>", methods=["POST"])
def api_media_choice_answer(choice_id):
    data = request.get_json(silent=True) or {}
    skip = data.get("skip") is True or data.get("selection_method") == "skip"
    with _media_choices_lock:
        item = _MEDIA_CHOICES.get(choice_id)
        if not item or item.get("answer") is not None:
            return jsonify({"error": "That media choice is no longer waiting.", "code": "gone"}), 404
        choice = item.get("media_choice") or {}
        kind = "voice" if choice.get("kind") == "voice" or item.get("tool") == "add_voice" else "image"
        noun = "voice" if kind == "voice" else "image"
        candidates = (choice.get("candidates") or [])
        indexes = []
        for candidate in candidates:
            try:
                indexes.append(int(candidate.get("index")))
            except (AttributeError, TypeError, ValueError):
                pass
        if not indexes:
            return jsonify({"error": f"This {noun} choice has no candidates.", "code": "empty"}), 422
        if skip:
            selected = indexes[0]
        else:
            try:
                selected = int(data.get("selected_index"))
            except (TypeError, ValueError):
                return jsonify({"error": f"Pick one of the {noun}s first.", "code": "empty"}), 400
            if selected not in indexes:
                return jsonify({"error": f"That {noun} is not one of the choices.", "code": "bad_index"}), 400
        answer = {
            "selected_index": selected,
            "selection_method": "skip" if skip else "user",
        }
        if kind == "voice":
            play_counts = _aligned_voice_stats(data.get("play_counts"), len(indexes), integer=True)
            listen_seconds = _aligned_voice_stats(data.get("listen_seconds"), len(indexes))
            if play_counts is not None:
                answer["play_counts"] = play_counts
            if listen_seconds is not None:
                answer["listen_seconds"] = listen_seconds
            voice_id = choice.get("voice_id")
            if isinstance(voice_id, str) and voice_id:
                answer["voice_id"] = voice_id
        item["answer"] = answer
    return jsonify({"ok": True, "selected_index": selected,
                    "selection_method": "skip" if skip else "user",
                    **({key: answer[key] for key in ("play_counts", "listen_seconds", "voice_id") if key in answer})})


@app.route("/api/chat/workspace/cas/<path:tail>")
def api_cas_proxy(tail):
    """Same-origin proxy for Arena CAS objects (v6.12.5).

    Transcript thumbnails and the composer preview reference the file part
    url as-is; without this route every one of them 404'd on the local
    server ("Resource failed IMG" in every log since November).
    """
    client = get_client()
    if _engine_on():
        if ENGINE.ready():
            try:
                ENGINE.sync_to(client)
            except Exception:
                LOG.exception("cas proxy: engine cookie sync failed")
        elif not client.cookie_str:
            return jsonify({"error": "arena.ai session is still loading"}), 503
    if not _signed_in_somewhere(client):
        return jsonify({"error": "Not signed in"}), 401
    try:
        upstream = client.session.get(
            f"{contracts.ORIGIN}/api/chat/workspace/cas/{tail}",
            timeout=60, stream=True)
    except requests.RequestException as exc:
        return jsonify({"error": f"Could not load this file: {exc}"}), 503
    if upstream.status_code != 200:
        upstream.close()
        return jsonify({"error": f"Arena returned HTTP {upstream.status_code} for this file"}), (
            upstream.status_code if 400 <= upstream.status_code < 600 else 502)
    content = upstream.content or b""
    upstream.close()
    if len(content) > 35 * 1024 * 1024:
        return jsonify({"error": "This file is too large to preview"}), 413
    response = Response(content,
                        content_type=upstream.headers.get("Content-Type")
                        or "application/octet-stream")
    response.headers["Cache-Control"] = "private, max-age=3600"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/api/native-cas/<media_hash>")
def api_native_cas(media_hash):
    """Authenticated same-origin proxy for Arena Agent CAS candidates.

    The candidate identifiers in the native stream are content hashes.  The
    website serves them from /api/chat/workspace/cas/user/<hash> with the
    signed-in session; proxying keeps the image same-origin for the desktop
    UI and means no cookie or signed URL is ever persisted in chat.json.
    """
    if not _NATIVE_CAS_HASH_RE.match(str(media_hash or "")):
        return jsonify({"error": "Invalid media identifier"}), 400
    client = get_client()
    if _engine_on():
        if ENGINE.ready():
            try:
                ENGINE.sync_to(client)
            except Exception:
                LOG.exception("native CAS: engine cookie sync failed")
        elif not client.cookie_str:
            return jsonify({"error": "arena.ai session is still loading"}), 503
    if not _signed_in_somewhere(client):
        return jsonify({"error": "Not signed in"}), 401
    try:
        upstream = client.session.get(
            f"{contracts.ORIGIN}/api/chat/workspace/cas/user/{media_hash}",
            timeout=60)
    except requests.RequestException as exc:
        return jsonify({"error": f"Could not load this image: {exc}"}), 503
    if upstream.status_code != 200:
        return jsonify({"error": f"Arena returned HTTP {upstream.status_code} for this image"}), (
            upstream.status_code if 400 <= upstream.status_code < 600 else 502)
    content = upstream.content or b""
    if len(content) > 35 * 1024 * 1024:
        return jsonify({"error": "This image is too large to preview"}), 413
    content_type = upstream.headers.get("Content-Type") or "application/octet-stream"
    response = Response(content, content_type=content_type)
    response.headers["Cache-Control"] = "private, max-age=3600"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Disposition"] = "inline"
    return response


# ---------- v5: chat search / export / fork, workspace snapshot, Elo, automations ----------

@app.route("/api/search")
def api_search():
    """Full-text search across locally saved chats (title search stays client-side)."""
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify([])
    ql = q.lower()
    results = []
    for summary in _list_chats():
        if not isinstance(summary, dict):
            continue
        cid = summary.get("id") or summary.get("chat_id")
        if not cid:
            continue
        data = _load_chat(str(cid))
        if not data:
            continue
        for idx, m in enumerate(data.get("messages") or []):
            matched = False
            for Field_name in ("text", "text_b"):
                text = str(m.get(Field_name) or "")
                pos = text.lower().find(ql)
                if pos >= 0:
                    start = max(0, pos - 60)
                    results.append({
                        "chat_id": str(cid),
                        "title": data.get("title") or summary.get("title") or "Chat",
                        "msg_index": idx,
                        "role": m.get("role") or "assistant",
                        "snippet": (("..." if start else "")
                                    + text[start:pos + len(q) + 60].replace("\n", " ") + "...")})
                    matched = True
                    break
            if matched and len(results) >= 40:
                break
        if len(results) >= 40:
            break
    return jsonify(results[:40])


def _export_filename(data: dict) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(data.get("title") or "chat")).strip("-")[:60] or "chat"


def _export_safe_url(raw, image=False):
    value = str(raw or "").strip()
    if image and re.match(r"data:image/(?:png|jpe?g|webp|gif);base64,[A-Za-z0-9+/=\s]+$", value, re.I):
        return value
    parsed = urlparse(value)
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return value
    if not image and parsed.scheme.lower() == "mailto":
        return value
    return None


_EXPORT_INLINE_RE = re.compile(
    r"(?P<code>`[^`\n]+`)|"
    r"(?P<image>!\[(?P<image_alt>[^\]]*)\]\((?P<image_url>[^\s)]+)(?:\s+\"[^\"]*\")?\))|"
    r"(?P<link>\[(?P<link_text>[^\]]+)\]\((?P<link_url>[^\s)]+)(?:\s+\"[^\"]*\")?\))|"
    r"(?P<bold>\*\*(?P<bold_text>.+?)\*\*)|"
    r"(?P<strike>~~(?P<strike_text>.+?)~~)|"
    r"(?P<italic>(?<![\w*])\*(?P<italic_text>[^*\n]+?)\*(?![\w*])|(?<![\w_])_(?P<italic_text2>[^_\n]+?)_(?![\w_]))|"
    r"(?P<autolink>https?://[^\s<>\"]+)",
    re.S,
)


def _export_inline(text: str) -> str:
    """Render a small, safe Markdown inline subset; every text node is escaped."""
    parts = []
    position = 0
    for match in _EXPORT_INLINE_RE.finditer(str(text or "")):
        parts.append(html.escape(str(text[position:match.start()])))
        if match.group("code"):
            parts.append(f"<code>{html.escape(match.group('code')[1:-1])}</code>")
        elif match.group("image"):
            alt = match.group("image_alt") or "Image"
            safe_data = _export_safe_url(match.group("image_url"), image=True)
            safe_link = _export_safe_url(match.group("image_url"))
            if safe_data and safe_data.startswith("data:image/"):
                parts.append(f'<img alt="{html.escape(alt, quote=True)}" src="{html.escape(safe_data, quote=True)}">')
            elif safe_link:
                parts.append(f'<a href="{html.escape(safe_link, quote=True)}" rel="noopener noreferrer">Image: {html.escape(alt)}</a>')
            else:
                parts.append(html.escape(f"[Image: {alt}]"))
        elif match.group("link"):
            safe = _export_safe_url(match.group("link_url"))
            label = _export_inline(match.group("link_text"))
            if safe:
                parts.append(f'<a href="{html.escape(safe, quote=True)}" rel="noopener noreferrer">{label}</a>')
            else:
                parts.append(label)
        elif match.group("bold"):
            parts.append(f"<strong>{_export_inline(match.group('bold_text'))}</strong>")
        elif match.group("strike"):
            parts.append(f"<del>{_export_inline(match.group('strike_text'))}</del>")
        elif match.group("italic"):
            parts.append(f"<em>{_export_inline(match.group('italic_text') or match.group('italic_text2'))}</em>")
        elif match.group("autolink"):
            url = match.group("autolink").rstrip('.,;:!?)')
            suffix = match.group("autolink")[len(url):]
            safe = _export_safe_url(url)
            if safe:
                parts.append(f'<a href="{html.escape(safe, quote=True)}" rel="noopener noreferrer">{html.escape(url)}</a>{html.escape(suffix)}')
            else:
                parts.append(html.escape(match.group("autolink")))
        position = match.end()
    parts.append(html.escape(str(text[position:])))
    return "".join(parts)


def _export_table_cells(line: str):
    value = line.strip()
    if value.startswith("|"):
        value = value[1:]
    if value.endswith("|"):
        value = value[:-1]
    return [cell.strip() for cell in value.split("|")]


def _export_is_block_start(lines, index):
    line = lines[index]
    stripped = line.strip()
    if not stripped:
        return True
    if stripped.startswith("```") or re.match(r"#{1,6}\s+", stripped):
        return True
    if re.match(r"([-*_])\1{2,}\s*$", stripped):
        return True
    if stripped.startswith(">") or re.match(r"\s*(?:[-*+]|\d+[.)])\s+", line):
        return True
    return bool("|" in line and index + 1 < len(lines)
                and re.match(r"\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$", lines[index + 1]))


def _markdown_export_html(text: str) -> str:
    """Small block-level Markdown renderer for a standalone exported chat."""
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        if stripped.startswith("```"):
            language = re.sub(r"[^A-Za-z0-9_-]", "", stripped[3:].strip())[:40]
            i += 1
            code = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            class_attr = f' class="language-{html.escape(language, quote=True)}"' if language else ""
            blocks.append(f"<pre><code{class_attr}>{html.escape(chr(10).join(code))}</code></pre>")
            continue
        heading = re.match(r"(#{1,6})\s+(.+)", stripped)
        if heading:
            level = min(6, max(2, len(heading.group(1)) + 1))
            blocks.append(f"<h{level}>{_export_inline(heading.group(2).strip())}</h{level}>")
            i += 1
            continue
        if re.match(r"([-*_])\1{2,}\s*$", stripped):
            blocks.append("<hr>")
            i += 1
            continue
        if stripped.startswith(">"):
            quote = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quote.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            blocks.append(f"<blockquote>{_markdown_export_html(chr(10).join(quote))}</blockquote>")
            continue
        if "|" in line and i + 1 < len(lines) and re.match(
                r"\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$", lines[i + 1]):
            headers = _export_table_cells(line)
            i += 2
            rows = []
            while i < len(lines) and lines[i].strip() and "|" in lines[i]:
                rows.append(_export_table_cells(lines[i]))
                i += 1
            head_html = "".join(f"<th>{_export_inline(cell)}</th>" for cell in headers)
            body_html = "".join(
                "<tr>" + "".join(f"<td>{_export_inline(cell)}</td>" for cell in row) + "</tr>"
                for row in rows)
            blocks.append(f"<table><thead><tr>{head_html}</tr></thead><tbody>{body_html}</tbody></table>")
            continue
        unordered = re.match(r"\s*[-*+]\s+(.+)", line)
        ordered = re.match(r"\s*\d+[.)]\s+(.+)", line)
        if unordered or ordered:
            ordered_list = bool(ordered)
            items = []
            while i < len(lines):
                item_unordered = re.match(r"\s*[-*+]\s+(.+)", lines[i])
                item_ordered = re.match(r"\s*\d+[.)]\s+(.+)", lines[i])
                item = item_ordered if ordered_list else item_unordered
                if not item:
                    break
                value = item.group(1)
                task = re.match(r"\[([ xX])\]\s+(.+)", value)
                if task:
                    checked = " checked" if task.group(1).lower() == "x" else ""
                    items.append(f'<li class="task"><input type="checkbox" disabled{checked}> {_export_inline(task.group(2))}</li>')
                else:
                    items.append(f"<li>{_export_inline(value)}</li>")
                i += 1
            tag = "ol" if ordered_list else "ul"
            blocks.append(f"<{tag}>{''.join(items)}</{tag}>")
            continue
        paragraph = [line.strip()]
        i += 1
        while i < len(lines) and not _export_is_block_start(lines, i):
            paragraph.append(lines[i].strip())
            i += 1
        blocks.append(f"<p>{_export_inline(' '.join(paragraph))}</p>")
    return "\n".join(blocks)


def _chat_export_html(data: dict) -> str:
    title = str(data.get("title") or "Chat")
    exported = datetime.now().strftime("%Y-%m-%d %H:%M")
    mode = html.escape(str(data.get("mode") or ""))
    modality = html.escape(str(data.get("modality") or ""))
    selection = " · ".join(value for value in (mode, modality) if value)
    sections = []
    for message in data.get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "notice":
            sections.append('<div class="divider">Context compacted here</div>')
            continue
        if role == "user":
            body = [_markdown_export_html(str(message.get("text") or ""))]
            attachments = message.get("attachments") or message.get("experimental_attachments") or []
            names = []
            for item in attachments if isinstance(attachments, list) else []:
                if isinstance(item, dict) and (item.get("name") or item.get("filename")):
                    kind = item.get("contentType") or item.get("mediaType") or item.get("media_type") or ""
                    label = str(item.get("name") or item.get("filename"))
                    names.append(f"<li>{html.escape(label)}{f' <span>({html.escape(str(kind))})</span>' if kind else ''}</li>")
            if names:
                body.append(f'<div class="attachments"><strong>Attachments</strong><ul>{"".join(names)}</ul></div>')
            sections.append(f'<section class="message user"><h2>User</h2>{"".join(body)}</section>')
            continue
        if role != "assistant":
            continue
        names = message.get("names") or {}
        lane_sections = []
        for key, text_field, reasoning_field in (("a", "text", "reasoning"), ("b", "text_b", "reasoning_b")):
            text = str(message.get(text_field) or "")
            reasoning = str(message.get(reasoning_field) or "")
            lane_tools = [tool for tool in (message.get("tools") or [])
                          if isinstance(tool, dict) and str(tool.get("lane") or "a") == key]
            if not text and not reasoning and not lane_tools:
                continue
            who = str(names.get(key) or ("Assistant" if key == "a" else "Model B"))
            pieces = [f"<h2>{html.escape(who)}</h2>"]
            if reasoning:
                pieces.append(
                    '<details class="reasoning"><summary>Reflections</summary>'
                    f'<div>{_markdown_export_html(reasoning)}</div></details>')
            if text:
                pieces.append(_markdown_export_html(text))
            if lane_tools:
                items = []
                for tool in lane_tools:
                    label = html.escape(str(tool.get("tool") or "tool"))
                    summary = html.escape(str(tool.get("summary") or ""))
                    status = html.escape(str(tool.get("status") or ""))
                    items.append(f'<li><code>{label}</code> {summary} <span>({status})</span></li>')
                pieces.append(
                    f'<details class="tools"><summary>Tool steps ({len(lane_tools)})</summary>'
                    f'<ul>{"".join(items)}</ul></details>')
            lane_sections.append(f'<section class="message assistant">{"".join(pieces)}</section>')
        sections.extend(lane_sections)
        error = str(message.get("error") or "")
        if error:
            sections.append(f'<div class="error">{html.escape(error)}</div>')
    css = """
:root{color-scheme:light dark;--bg:#f4f4f1;--paper:#fff;--text:#242522;--muted:#6f716a;--line:#deded8;--soft:#f0f0eb;--code:#f4f4f0;--accent:#356b45}
@media(prefers-color-scheme:dark){:root{--bg:#201f1e;--paper:#292827;--text:#f2f1ec;--muted:#aaa79f;--line:#41413d;--soft:#30302e;--code:#211f1e;--accent:#9fd3aa}}
*{box-sizing:border-box}body{margin:0;padding:40px 20px;background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif;line-height:1.65}
main{max-width:860px;margin:auto;padding:42px;background:var(--paper);border:1px solid var(--line);border-radius:16px;box-shadow:0 12px 36px rgba(0,0,0,.09)}
header{padding-bottom:22px;margin-bottom:10px;border-bottom:1px solid var(--line)}.eyebrow{margin:0 0 6px;color:var(--accent);font-size:12px;font-weight:700;letter-spacing:.08em;text-transform:uppercase}
h1{margin:0;font-size:32px;line-height:1.2}h2{font-size:19px;margin:0 0 10px}h3{font-size:17px}h4,h5,h6{font-size:15px}.meta{color:var(--muted);font-size:13px}
.message{padding:24px 0;border-bottom:1px solid var(--line)}.message.user{padding:18px 20px;margin:22px 0 8px;background:var(--soft);border:1px solid var(--line);border-radius:12px}
.message p{margin:.65em 0}.message img{max-width:100%;height:auto;border-radius:10px}a{color:var(--accent)}
pre{overflow:auto;padding:16px;background:var(--code);border:1px solid var(--line);border-radius:10px}code{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:.9em}pre code{font-size:13px}
table{width:100%;border-collapse:collapse;margin:16px 0}th,td{padding:8px 10px;border:1px solid var(--line);text-align:left}th{background:var(--soft)}
blockquote{margin:16px 0;padding:4px 16px;color:var(--muted);border-left:4px solid var(--line)}details{margin:14px 0;padding:10px 14px;background:var(--soft);border:1px solid var(--line);border-radius:10px}
summary{cursor:pointer;font-weight:650}.attachments{color:var(--muted);font-size:13px}.divider{margin:24px 0;padding:8px;text-align:center;color:var(--muted);border-top:1px dashed var(--line);border-bottom:1px dashed var(--line)}
.error{margin:14px 0;padding:12px 14px;color:#8d2118;background:#fff0ed;border:1px solid #e0aaa3;border-radius:10px}footer{padding-top:22px;color:var(--muted);font-size:12px;text-align:center}
@media(max-width:640px){body{padding:0}main{padding:24px 18px;border:0;border-radius:0}h1{font-size:26px}}@media print{body{padding:0;background:#fff}main{max-width:none;border:0;box-shadow:none}.message{break-inside:avoid}}
""".strip()
    selection_html = f' · {selection}' if selection else ''
    return (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
        'style-src \'unsafe-inline\'; img-src data:; font-src data:">\n'
        f'<title>{html.escape(title)} · Arena Desktop export</title>\n<style>{css}</style>\n</head>\n<body>\n<main>\n'
        '<header><p class="eyebrow">Arena Desktop export</p>'
        f'<h1>{html.escape(title)}</h1><p class="meta">Exported on {html.escape(exported)}{selection_html}</p></header>\n'
        + "\n".join(sections)
        + '\n<footer>Generated locally by Arena Desktop. External links are not loaded automatically.</footer>\n</main>\n</body>\n</html>\n'
    )


@app.route("/api/chats/<chat_id>/export.html")
def api_chat_export_html(chat_id):
    """The whole chat as one standalone, styled HTML file."""
    data = _load_chat(chat_id)
    if not data:
        return jsonify({"error": "Chat not found"}), 404
    return Response(_chat_export_html(data), mimetype="text/html; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="{_export_filename(data)}.html"',
        "X-Content-Type-Options": "nosniff",
    })


@app.route("/api/chats/<chat_id>/export.md")
def api_chat_export(chat_id):
    """The whole chat as one Markdown file (tool steps as a compact list)."""
    data = _load_chat(chat_id)
    if not data:
        return jsonify({"error": "Chat not found"}), 404
    lines = [f"# {data.get('title') or 'Chat'}", "",
             f"_Exported from Arena Desktop on {datetime.now().strftime('%Y-%m-%d %H:%M')}_", ""]
    for m in data.get("messages") or []:
        role = m.get("role")
        if role == "notice":
            lines += ["", "---", "_Context compacted here_", ""]
            continue
        if role == "user":
            lines += ["## User", "", str(m.get("text") or ""), ""]
        elif role == "assistant":
            names = m.get("names") or {}
            for key, Field_name in (("a", "text"), ("b", "text_b")):
                text = str(m.get(Field_name) or "")
                if not text:
                    continue
                who = names.get(key) or ("Assistant" if key == "a" else "Model B")
                lines += [f"## {who}", "", text, ""]
            for t in m.get("tools") or []:
                lines.append(f"- `{t.get('tool')}` - {t.get('summary') or ''} ({t.get('status') or ''})")
            if m.get("tools"):
                lines.append("")
    fname = re.sub(r"[^A-Za-z0-9._-]+", "-", str(data.get("title") or "chat")).strip("-")[:60] or "chat"
    return Response("\n".join(lines), mimetype="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{fname}.md"'})


@app.route("/api/chats/<chat_id>/fork", methods=["POST"])
def api_chat_fork(chat_id):
    """Copy the chat up to a message into a new chat with a fresh Arena session.

    The copied conversation rides into the new session as a pending digest
    (the Compact mechanism), so the model keeps the context that matters."""
    data = _load_chat(chat_id)
    if not data:
        return jsonify({"error": "Chat not found"}), 404
    body = request.get_json(silent=True) or {}
    msgs = list(data.get("messages") or [])
    try:
        idx = int(body.get("message_index"))
    except (TypeError, ValueError):
        idx = len(msgs) - 1
    idx = max(0, min(idx, len(msgs) - 1)) if msgs else -1
    copied = copy.deepcopy(msgs[:idx + 1]) if idx >= 0 else []
    new_id = generate_uuidv7()
    try:
        digest = _build_digest(dict(data, messages=copied)) if copied else ""
    except Exception:
        LOG.exception("fork digest failed")
        digest = ""
    _save_chat(new_id, title=(str(data.get("title") or "Chat") + " (fork)")[:80],
               messages=copied, mode=data.get("mode") or "direct",
               modality=data.get("modality") or "text",
               model_a=data.get("model_a"), model_b=data.get("model_b"),
               eval_id=None, native=None, memory_hash="", pending_digest=digest,
               parent_id=data.get("parent_id"))
    return jsonify({"ok": True, "chat_id": new_id})


@app.route("/api/workspace/snapshot", methods=["POST"])
def api_workspace_snapshot():
    """Concatenate workspace text files into one attachable context block."""
    ws = _chosen_ws()
    if not ws:
        return jsonify({"error": "Choose a workspace folder first.", "code": "no_workspace"}), 400
    root = Path(ws).resolve()
    body = request.get_json(silent=True) or {}
    wanted = [str(x) for x in (body.get("paths") or []) if str(x).strip()][:40]
    files: list = []
    for rel in wanted:
        try:
            target = (root / rel).resolve()
        except OSError:
            continue
        if root != target and root not in target.parents:
            continue
        if target.is_file():
            files.append(target)
        elif target.is_dir():
            for fp in sorted(target.rglob("*")):
                if len(files) >= 40:
                    break
                if fp.is_file() and ".git" not in fp.parts and ".arena-artifacts" not in fp.parts:
                    files.append(fp)
    parts = ["[Attached workspace files]"]
    total = included = 0
    for fp in files[:40]:
        try:
            raw = fp.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:2048]:
            continue
        text = raw.decode("utf-8", errors="replace")[:12000]
        parts.append(f"\n--- {fp.relative_to(root).as_posix()} ---\n{text}")
        total += len(text)
        included += 1
        if total >= 40000:
            break
    parts.append("\n[/Attached workspace files]")
    text = "\n".join(parts)
    return jsonify({"ok": True, "text": text[:44000], "chars": len(text), "files": included})


_elo_cache = {"t": 0.0, "models": {}}
ELO_TTL = 24 * 3600


def _elo_fetch():
    base = "https://raw.githubusercontent.com/oolong-tea-2026/arena-ai-leaderboards/main/data"
    headers = {"User-Agent": f"Arena-Desktop/{APP_VERSION}"}
    r = requests.get(f"{base}/latest.json", headers=headers, timeout=8)
    r.raise_for_status()
    day = str((r.json() or {}).get("path") or "")
    models: dict = {}
    for board in ("agent", "text", "code"):
        try:
            rr = requests.get(f"{base}/{day}/{board}.json", headers=headers, timeout=8)
            if rr.status_code != 200:
                continue
            for m in (rr.json() or {}).get("models") or []:
                slug = str(m.get("model") or "").strip().lower()
                if slug and slug not in models:
                    models[slug] = {"rank": m.get("rank"), "score": m.get("score"), "board": board}
        except Exception:
            continue
    return models


@app.route("/api/elo")
def api_elo():
    """Daily Arena leaderboard snapshot (oolong-tea), cached 24h. Optional."""
    if load_config().get("elo_enabled") is False:
        return jsonify({"enabled": False, "models": {}})
    now = time.time()
    cache_file = COOKIE_FILE.parent / "elo_cache.json"
    if not _elo_cache["models"] and cache_file.exists():
        try:
            saved = json.loads(cache_file.read_text(encoding="utf-8"))
            _elo_cache.update(t=float(saved.get("t") or 0), models=saved.get("models") or {})
        except Exception:
            pass
    if _elo_cache["models"] and now - _elo_cache["t"] < ELO_TTL:
        return jsonify({"enabled": True, "models": _elo_cache["models"], "cached": True})
    try:
        models = _elo_fetch()
        if models:
            _elo_cache.update(t=now, models=models)
            try:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(json.dumps({"t": now, "models": models}), encoding="utf-8")
            except OSError:
                pass
    except Exception as e:
        LOG.info("elo fetch failed: %s", e)
    return jsonify({"enabled": True, "models": _elo_cache["models"]})


# ---------------- automations (scheduled agent runs) ----------------

_automation_running: set = set()
_automation_lock = threading.Lock()
_scheduler_started = False
_SCHEDULE_RE = re.compile(r"^(daily\s+([01]?\d|2[0-3]):[0-5]\d|hourly|every\s+\d{1,5}m)$")


def _automation_due(item, now=None) -> bool:
    if not isinstance(item, dict) or item.get("enabled", True) is False:
        return False
    now = now or datetime.now()
    sched = str(item.get("schedule") or "").strip().lower()
    try:
        last_ts = float(item.get("last_run") or 0)
    except (TypeError, ValueError):
        last_ts = 0.0
    m = re.fullmatch(r"every\s+(\d{1,5})m", sched)
    if m:
        return time.time() - last_ts >= int(m.group(1)) * 60
    if sched == "hourly":
        return time.time() - last_ts >= 3600
    m = re.fullmatch(r"daily\s+([01]?\d|2[0-3]):([0-5]\d)", sched)
    if m:
        due = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        return now >= due and last_ts < due.timestamp()
    return False


def _run_automation(item):
    """Run one automation now (on the caller's thread); returns the chat id."""
    chat_id = generate_uuidv7()
    prompt = str(item.get("prompt") or "").strip()
    title = ("Auto: " + str(item.get("name") or "Automation"))[:60]
    _tl.chat_id = chat_id
    _tl.stop_event = threading.Event()
    _tl.global_stop = _stop
    _tl.error = None
    # Old saved schedules may request bypass; unattended work is always read-only.
    _tl.perm_override = "plan"
    model_id = str(item.get("model") or "") or None
    conv = {"eval_id": None, "new": True, "mode": contracts.api_mode("direct"),
            "modality": contracts.api_modality("text"), "model_a": model_id,
            "model_b": None, "chat_id": chat_id, "auto_model": not model_id,
            "reasoning": {"a": "", "b": ""}, "lane_errors": {"a": [], "b": []},
            "attachments": None, "guide_sent": False, "mcp_guide_hash": None,
            "memory_hash": None, "title": title, "tools": [],
            "allow_delegate": True, "delegate_sent": False}
    prefix = ""
    if _memory_enabled():
        block, _h = _memory_block(_chosen_ws())
        prefix = block or ""
    history = [{"role": "user", "text": prompt}]
    out = {"a": "", "b": ""}
    final_error = None
    _generation_started(chat_id)
    try:
        _save_chat(chat_id, title=title, messages=list(history), mode="direct",
                   modality="text", model_a=model_id, model_b=None, eval_id=None)
        gen = _agent_run(get_client(), prefix + prompt, conv)
        while True:
            try:
                next(gen)
            except StopIteration as stop:
                out = stop.value or out
                break
    except Exception as e:
        final_error = f"{type(e).__name__}: {e}"
        LOG.exception("automation run failed")
    finally:
        _generation_finished(chat_id)
        text = agent.strip_tool_calls(out.get("a") or "").strip()
        reply = {"role": "assistant", "text": text, "text_b": "",
                 "names": {"a": _model_name(model_id) or "Automation", "b": None}}
        if conv.get("tools"):
            reply["tools"] = conv["tools"]
        ckpts = {l: (conv.get(f"_checkpoint_{l}") or {}).get("id")
                 for l in ("a", "b") if (conv.get(f"_checkpoint_{l}") or {}).get("id")}
        if ckpts:
            reply["checkpoints"] = ckpts
        if final_error and not text:
            reply["error"] = final_error
        history.append(reply)
        try:
            _save_chat(chat_id, title=title, messages=history, mode="direct",
                       modality="text", model_a=model_id, model_b=None,
                       eval_id=conv.get("eval_id") if not conv.get("new") else None,
                       tools_guide=True,
                       delegate_guide=bool(conv.get("delegate_sent")))
        except Exception:
            LOG.exception("automation save failed")
        _notify("Arena Desktop", f"Automation '{str(item.get('name') or 'run')[:40]}' finished.", "done")
    return chat_id


def _automation_worker(item):
    try:
        _run_automation(item)
    except Exception:
        LOG.exception("automation worker failed")
    finally:
        with _automation_lock:
            _automation_running.discard(str(item.get("id") or ""))
        try:
            cfg = load_config()
            for it in cfg.get("automations") or []:
                if str(it.get("id")) == str(item.get("id")):
                    it["last_run"] = int(time.time())
            save_config(cfg)
        except Exception:
            LOG.exception("automation last_run save failed")


def _spawn_automation(item) -> bool:
    aid = str(item.get("id") or "")
    with _automation_lock:
        if aid in _automation_running:
            return False
        _automation_running.add(aid)
    threading.Thread(target=_automation_worker, args=(item,), daemon=True).start()
    return True


def _automation_tick():
    for item in load_config().get("automations") or []:
        if _automation_due(item):
            _spawn_automation(item)


def _start_automation_scheduler():
    global _scheduler_started
    if _scheduler_started:
        return
    _scheduler_started = True

    def loop():
        while True:
            time.sleep(30)
            try:
                _automation_tick()
            except Exception:
                LOG.exception("automation tick failed")

    threading.Thread(target=loop, daemon=True).start()


def _automation_track(item: dict) -> str:
    return str(item.get("track") or "arena")


@app.route("/api/automations")
def api_automations_list():
    track = _request_track()
    items = load_config().get("automations") or []
    return jsonify({"track": track,
                    "items": [dict(item, permission="plan") for item in items
                              if isinstance(item, dict) and _automation_track(item) == track]})


@app.route("/api/automations", methods=["POST"])
def api_automations_save():
    body = request.get_json(silent=True) or {}
    name = str(body.get("name") or "").strip()
    prompt = str(body.get("prompt") or "").strip()
    schedule = str(body.get("schedule") or "").strip().lower()
    if not name or not prompt:
        return jsonify({"error": "Name and prompt are required.", "code": "bad_request"}), 400
    if not _SCHEDULE_RE.match(schedule):
        return jsonify({"error": "Schedule must be 'daily HH:MM', 'hourly' or 'every Nm'.",
                        "code": "bad_request"}), 400
    permission = "plan"  # no unattended write or shell permissions
    track = _request_track()
    cfg = load_config()
    items = list(cfg.get("automations") or [])
    aid = str(body.get("id") or "") or generate_uuidv7()
    entry = {"id": aid, "name": name[:80], "prompt": prompt[:4000], "schedule": schedule,
             "enabled": body.get("enabled") is not False, "permission": permission,
             "track": track,
             "model": str(body.get("model") or "") or None,
             "last_run": 0}
    for i, it in enumerate(items):
        if str(it.get("id")) == aid:
            entry["last_run"] = it.get("last_run") or 0
            items[i] = entry
            break
    else:
        items.append(entry)
    cfg["automations"] = items[:25]
    save_config(cfg)
    return jsonify({"ok": True, "item": entry})


@app.route("/api/automations/<aid>", methods=["DELETE"])
def api_automations_delete(aid):
    cfg = load_config()
    track = _request_track()
    items = [it for it in (cfg.get("automations") or [])
             if str(it.get("id")) != str(aid) or _automation_track(it) != track]
    cfg["automations"] = items
    save_config(cfg)
    return jsonify({"ok": True})


@app.route("/api/automations/<aid>/run", methods=["POST"])
def api_automations_run(aid):
    if _request_track() == "google":
        return jsonify({"error": "Scheduled runs start Arena Agent chats. Google AI mode "
                                 "automations are kept here for their own track and run "
                                 "from the Arena track.",
                        "code": "wrong_track"}), 400
    item = next((it for it in (load_config().get("automations") or [])
                 if str(it.get("id")) == str(aid)), None)
    if not item:
        return jsonify({"error": "Automation not found", "code": "gone"}), 404
    if not _spawn_automation(item):
        return jsonify({"error": "That automation is already running.", "code": "busy"}), 409
    return jsonify({"ok": True})


_start_automation_scheduler()


def _archive_agentic_on_arena(session_id: str) -> Optional[str]:
    """POST /api/chat/{id}/archive (Arena Agent sessions). Error or None."""
    path = contracts.PATHS["chat_archive"].format(
        session_id=urllib.parse.quote(str(session_id)))
    client = get_client()
    try:
        if _engine_on():
            if not ENGINE.ready():
                return ("arena.ai is waiting for a check" if ENGINE.challenge
                        else "arena.ai session is still loading")
            response = ENGINE.request(path, body={}, method="POST", timeout=35)
            status, detail = response.status_code, response.error
            if status in (200, 201, 204):
                ENGINE.sync_to(client)
                return None
        else:
            raw = client.session.post(contracts.ORIGIN + path, json={}, timeout=35)
            status, detail = raw.status_code, None
            if status in (200, 201, 204):
                client.sync_cookies()
                return None
    except requests.RequestException as e:
        return str(e)
    if status == 0:
        return f"Can't reach arena.ai: {detail}" if detail else "Can't reach arena.ai"
    if status in (401, 403):
        return "Arena session is not signed in or has expired"
    return f"arena.ai returned HTTP {status}"


def _archive_session_on_arena(session_id: str, agentic: bool):
    """Archive one Arena session. Returns (state, error).

    state is "archived", "failed" or "skipped" (no engine window for the
    evaluation Server Action). Mirrors arena.ai's own sidebar: evaluation
    sessions go through the archiveEvaluationSession Server Action,
    agentic sessions through POST /api/chat/{id}/archive.
    """
    session_id = str(session_id or "").strip()
    if not session_id:
        return "none", None
    if agentic:
        error = _archive_agentic_on_arena(session_id)
        return ("failed", error) if error else ("archived", None)
    if not _engine_on():
        return "skipped", "The arena.ai window is unavailable, so the chat could not be archived on Arena."
    try:
        result = ENGINE.archive_evaluation(session_id)
    except Exception as e:  # engine hiccup must not block the local delete
        return "failed", str(e)
    if result.get("ok"):
        return "archived", None
    detail = str(result.get("error") or "archive failed")
    if detail in ("no_window", "login_open", "probe_no_answer"):
        friendly = "The arena.ai window is not ready yet, so the chat could not be archived on Arena."
    elif "UnrecognizedAction" in detail or "not found on the server" in detail:
        friendly = "Arena changed its internals and refused the archive. The chat may still show on arena.ai."
    else:
        friendly = detail
    return "failed", friendly


def _chat_arena_session(chat: dict):
    """(session_id, agentic) for a stored chat, or (None, False)."""
    if not isinstance(chat, dict):
        return None, False
    native = chat.get("native") if isinstance(chat.get("native"), dict) else {}
    if chat.get("agent_backend") == "arena" or native.get("session_id"):
        session_id = native.get("session_id") or chat.get("eval_id")
        return (str(session_id), True) if session_id else (None, False)
    if chat.get("eval_id"):
        return str(chat["eval_id"]), False
    return None, False


def _delete_chat_everywhere(client, chat_id: str, chat: dict = None):
    """Delete a chat locally and archive it on Arena; returns (ok, message).

    Shared by the delete route's semantics and the delete_subagent tool.
    """
    chat = chat if isinstance(chat, dict) else (_load_chat(chat_id) or {})
    note = ""
    session_id, agentic = _chat_arena_session(chat)
    if session_id:
        if _signed_in_somewhere(client):
            _state, arena_error = _archive_session_on_arena(session_id, agentic)
            if arena_error:
                note = f" It could not be archived on Arena ({arena_error})."
        else:
            note = " It was not archived on Arena (not signed in)."
    if not _delete_chat(chat_id):
        return False, "That sub-agent chat no longer exists."
    _orphan_children(chat_id)
    return True, f"Sub-agent chat deleted.{note}"


@app.route("/api/chats/<chat_id>/delete", methods=["POST"])
def api_chat_delete(chat_id):
    """Delete locally and archive the same conversation on arena.ai."""
    if not _validate_chat_id(chat_id) or not (CHATS_DIR / chat_id).is_dir():
        return jsonify({"error": "Chat not found"}), 404
    chat = _load_chat(chat_id) or {}
    # Deleting a still-running sub-agent's chat stops that child first, so
    # it cannot recreate or keep writing into a chat that is going away.
    try:
        _NATIVE_SUBAGENTS.cancel_child(chat_id)
    except Exception:
        pass
    arena_state, arena_error = "none", None
    session_id, agentic = _chat_arena_session(chat)
    if session_id:
        if _signed_in_somewhere(get_client()):
            arena_state, arena_error = _archive_session_on_arena(session_id, agentic)
        else:
            arena_state, arena_error = ("skipped",
                                        "Not signed in, so the chat could not be archived on Arena.")
    if not _delete_chat(chat_id):
        return jsonify({"error": "Chat not found"}), 404
    _orphan_children(chat_id)
    return jsonify({"ok": True, "arena": arena_state, "arena_error": arena_error})


@app.route("/api/arena-chats/<session_id>/archive", methods=["POST"])
def api_arena_chat_archive(session_id):
    """Archive a cloud (not yet imported) chat directly on arena.ai."""
    if not _validate_chat_id(session_id):
        return jsonify({"ok": False, "error": "Invalid chat ID"}), 400
    if not _signed_in_somewhere(get_client()):
        return jsonify({"ok": False, "error": "Not signed in", "code": "auth"}), 401
    data = request.get_json(silent=True) or {}
    agentic = str(data.get("type") or "").lower() == "agentic"
    state_name, error = _archive_session_on_arena(session_id, agentic)
    if state_name == "archived":
        return jsonify({"ok": True, "arena": "archived"})
    return jsonify({"ok": False, "arena": state_name,
                    "error": error or "Arena refused the archive."}), 502


def _evaluation_pair_message_ids(eval_id, pair_pos):
    """(messageAId, messageBId, modelAId, modelBId) of one dual turn.

    Used for chats saved before message ids were stored locally: the
    session groups assistant messages by their parent user message.  The
    two model ids come from the same records — Battle hides the names, but
    the session already carries the arena model id of each lane, and the
    vote's Server Action expects both of them next to the message ids.
    """
    session, error, _ = _arena_get_json(
        contracts.PATHS["evaluation"].format(
            eval_id=urllib.parse.quote(str(eval_id))), timeout=35)
    if error or not isinstance(session, dict):
        return None, None, None, None
    raw = [m for m in (session.get("messages") or [])
           if isinstance(m, dict) and str(m.get("role") or "").lower() == "assistant"]
    indexed = list(enumerate(raw))
    indexed.sort(key=lambda pair: (str(pair[1].get("createdAt") or ""), pair[0]))
    pairs: dict = {}
    order: list = []
    for _index, msg in indexed:
        parents = msg.get("parentMessageIds") if isinstance(msg.get("parentMessageIds"), list) else []
        key = str(parents[0]) if parents else f"single:{msg.get('id')}"
        if key not in pairs:
            pairs[key] = {}
            order.append(key)
        lane = "b" if str(msg.get("participantPosition") or "a").lower() == "b" else "a"
        if msg.get("id"):
            pairs[key][lane] = str(msg["id"])
        model_id = msg.get("modelId") or msg.get("model_id")
        if model_id and not pairs[key].get(f"model_{lane}"):
            pairs[key][f"model_{lane}"] = str(model_id)
    complete = [pairs[key] for key in order if pairs[key].get("a") and pairs[key].get("b")]
    chosen = None
    if isinstance(pair_pos, int) and 0 <= pair_pos < len(complete):
        chosen = complete[pair_pos]
    elif complete:
        chosen = complete[-1]
    if not chosen:
        return None, None, None, None
    return chosen["a"], chosen["b"], chosen.get("model_a"), chosen.get("model_b")


_VOTE_VALUES = ("model_a", "model_b", "tie", "both_bad")


def _revealed_name(value) -> Optional[str]:
    """A stored model name worth keeping; placeholders count as unrevealed."""
    text = str(value or "").strip()
    if not text or text in {"Arena model", "Model A", "Model B", "null", "None"}:
        return None
    return text


@app.route("/api/chats/<chat_id>/vote", methods=["POST"])
def api_chat_vote(chat_id):
    """Cast the Battle pairwise vote on Arena and reveal the two models.

    The vote itself is submitted by the arena.ai page (its own Server
    Action with a genuine reCAPTCHA token, like the website's vote bar);
    the app stores the choice and the revealed model names on the chat.
    """
    if not _validate_chat_id(chat_id):
        return jsonify({"error": "Invalid chat ID"}), 400
    data = request.get_json(silent=True) or {}
    value = data.get("value")
    if value not in _VOTE_VALUES:
        return jsonify({"error": "Unknown vote value", "code": "bad_request"}), 400
    chat = _load_chat(chat_id)
    if not chat:
        return jsonify({"error": "Chat not found"}), 404
    if chat.get("mode") not in ("battle", "side-by-side"):
        return jsonify({"error": "Voting is available only in Battle and Side by Side.",
                        "code": "unsupported_selection"}), 400
    eval_id = chat.get("eval_id")
    if not eval_id:
        return jsonify({"error": "This chat has no Arena session to vote on.",
                        "code": "arena_history"}), 422
    messages = [dict(m) if isinstance(m, dict) else m for m in (chat.get("messages") or [])]
    dual_indexes = [i for i, m in enumerate(messages)
                    if isinstance(m, dict) and m.get("role") == "assistant" and "text_b" in m]
    if not dual_indexes:
        return jsonify({"error": "This chat has no paired answers to vote on.",
                        "code": "bad_request"}), 422
    req_a, req_b = data.get("message_a_id"), data.get("message_b_id")
    target = None
    if req_a and req_b:
        for i in dual_indexes:
            ids = messages[i].get("arena_message_ids") or {}
            if ids.get("a") == req_a and ids.get("b") == req_b:
                target = i
                break
    pair_pos = data.get("pair_index")
    if target is None and isinstance(pair_pos, int) and 0 <= pair_pos < len(dual_indexes):
        target = dual_indexes[pair_pos]
    if target is None:
        target = dual_indexes[-1]
    msg = messages[target]
    if msg.get("vote"):
        return jsonify({"ok": False, "error": "This answer has already been voted on.",
                        "vote": msg.get("vote"), "names": msg.get("names")}), 409
    ids = msg.get("arena_message_ids") or {}
    a_id, b_id = ids.get("a") or req_a, ids.get("b") or req_b
    # The action's own argument list carries the arena model id of each lane
    # (a Battle chat does not store them locally before the reveal).
    lane_models = msg.get("arena_model_ids") or {}
    model_a_lane = lane_models.get("a") or chat.get("model_a")
    model_b_lane = lane_models.get("b") or chat.get("model_b")
    if not (a_id and b_id):
        s_a, s_b, s_ma, s_mb = _evaluation_pair_message_ids(eval_id, dual_indexes.index(target))
        a_id, b_id = a_id or s_a, b_id or s_b
        model_a_lane = model_a_lane or s_ma
        model_b_lane = model_b_lane or s_mb
    if not (a_id and b_id):
        return jsonify({"error": "Could not identify the Arena messages for the vote.",
                        "code": "arena_history"}), 422
    if not _engine_ready_for_work(20):
        return jsonify({"error": "Voting works in the desktop app: "
                        "the vote is submitted by the arena.ai page itself.",
                        "code": "engine_required"}), 503
    engine_state = getattr(ENGINE, "state", None)
    try:
        engine_state = engine_state() if callable(engine_state) else None
    except Exception:
        engine_state = None
    LOG.info("vote: chat %s value=%s eval=%s pair=%s/%s a=%s b=%s engine=%s",
             chat_id[:8], value, str(eval_id)[:12], target, len(dual_indexes),
             str(a_id)[:12], str(b_id)[:12], engine_state)
    if not (model_a_lane and model_b_lane):
        # Only now (the vote is going out anyway): one session read to learn
        # which arena model sits in each lane. Missing ids are not fatal —
        # the submission goes out without them and the trace says so.
        _s_a, _s_b, s_ma, s_mb = _evaluation_pair_message_ids(eval_id, dual_indexes.index(target))
        model_a_lane = model_a_lane or s_ma
        model_b_lane = model_b_lane or s_mb
    vote_args = {"evaluationSessionId": eval_id,
                 "messageAId": a_id, "messageBId": b_id, "value": value}
    if model_a_lane:
        vote_args["modelAId"] = model_a_lane
    if model_b_lane:
        vote_args["modelBId"] = model_b_lane
    LOG.info("vote args: eval=%s a=%s b=%s modelA=%s modelB=%s value=%s",
             str(eval_id)[:12], str(a_id)[:12], str(b_id)[:12],
             str(model_a_lane)[:12], str(model_b_lane)[:12], value)
    res = ENGINE.pairwise_vote(vote_args)
    result = (res or {}).get("result") or {}
    if not res or not res.get("ok") or not result.get("success"):
        detail = str(result.get("error") or (res or {}).get("error") or "unknown error")
        # Full trace, one entry per line: this is the evidence that says why
        # arena.ai refused the vote (action id, module, raw flight reply…).
        LOG.info("vote failed: %s", detail[:400])
        for step in ((res or {}).get("trace") or []):
            LOG.info("vote trace | %s", str(step)[:600])
        if "UnrecognizedAction" in detail or "not found on the server" in detail:
            friendly = ("Arena has just updated its website, so voting needs a fresh connection. "
                        "Wait a few seconds and press the vote again.")
        elif detail in ("no_window", "login_open", "probe_no_answer") or detail.startswith("vote_fn_missing"):
            friendly = "The arena.ai window is not ready yet. Wait until it loads, then vote again."
        elif "captcha" in detail.lower() or "recaptcha" in detail.lower():
            friendly = "Arena asked for a human check before accepting the vote. Try again in a moment."
        else:
            short = " ".join(detail.split())[:160]
            friendly = f"Arena did not accept the vote: {short}"
        return jsonify({"error": friendly, "code": "arena_vote"}), 502
    model_a_id, model_b_id = result.get("modelAId"), result.get("modelBId")
    revealed = {str(item.get("id")): item.get("name")
                for item in (result.get("revealed") or [])
                if isinstance(item, dict) and item.get("id") and item.get("name")}
    names = {"a": revealed.get(str(model_a_id)) or _model_name(model_a_id),
             "b": revealed.get(str(model_b_id)) or _model_name(model_b_id)}
    msg["vote"] = value
    msg.setdefault("arena_message_ids", {"a": a_id, "b": b_id})
    if model_a_id or model_b_id:
        # Remember the lane → arena model ids: the next vote in this chat then
        # needs no session round-trip to build its argument list.
        for i in dual_indexes:
            messages[i]["arena_model_ids"] = {"a": model_a_id, "b": model_b_id}
    if names["a"] or names["b"]:
        # One pair of models serves the whole session: reveal everywhere.
        # A fresh reveal wins over anything stored before it (older builds
        # persisted the "Arena model" placeholder, which must not stick).
        for i in dual_indexes:
            current = messages[i].get("names") or {}
            messages[i]["names"] = {"a": names["a"] or _revealed_name(current.get("a")),
                                    "b": names["b"] or _revealed_name(current.get("b"))}
    _save_chat(chat_id, title=chat.get("title") or "Chat", messages=messages,
               mode=chat.get("mode"), modality=chat.get("modality"),
               model_a=chat.get("model_a") or model_a_id,
               model_b=chat.get("model_b") or model_b_id,
               eval_id=eval_id, source=chat.get("source"),
               tools_guide=chat.get("tools_guide"),
               agent_backend=chat.get("agent_backend"), native=chat.get("native"))
    LOG.info("vote: chat %s value=%s models=%s/%s", chat_id[:8], value, model_a_id, model_b_id)
    return jsonify({"ok": True, "vote": value, "names": messages[target].get("names"),
                    "model_a": model_a_id, "model_b": model_b_id})


# ---------- arena.ai account history (cloud chats) ----------

def _arena_get_json(path: str, timeout: float = 30, method: str = "GET"):
    return _arena_get_json_with_client(get_client(), path, timeout=timeout, method=method)


def _arena_get_json_with_client(client, path: str, timeout: float = 30, method: str = "GET"):
    """Use this turn's account, never another account's browser session."""
    method = str(method or "GET").upper()
    detail = None
    if _client_uses_engine(client):
        if not ENGINE.ready():
            return None, ("arena.ai is waiting for a check" if ENGINE.challenge
                          else "arena.ai session is still loading"), 0
        response = ENGINE.request(path, method=method, timeout=timeout)
        text = response.text
        status = response.status_code
        detail = response.error
        if status == 200:
            ENGINE.sync_to(client)
    else:
        try:
            raw = client.session.request(method, contracts.ORIGIN + path, timeout=timeout)
        except requests.RequestException as e:
            return None, str(e), 0
        text, status = raw.text, raw.status_code
        if status == 200:
            client.sync_cookies()
    if status == 0:
        return None, (f"Can't reach arena.ai: {detail}" if detail else "Can't reach arena.ai"), status
    if status in (401, 403):
        return None, "Arena session is not signed in or has expired", status
    if status != 200:
        return None, f"arena.ai returned HTTP {status}", status
    try:
        return json.loads(text), None, status
    except ValueError:
        return None, "arena.ai returned an unexpected non-JSON reply", status


def _arena_post_json(path: str, payload: dict, timeout: float = 30):
    """POST JSON to an Arena API resource; returns (data, error, http_status)."""
    client = get_client()
    detail = None
    if _engine_on():
        if not ENGINE.ready():
            return None, ("arena.ai is waiting for a check" if ENGINE.challenge
                          else "arena.ai session is still loading"), 0
        response = ENGINE.request(path, body=payload, method="POST", timeout=timeout)
        text, status = response.text, response.status_code
        detail = response.error
        if status == 200:
            ENGINE.sync_to(client)
    else:
        try:
            raw = client.session.post(contracts.ORIGIN + path, json=payload, timeout=timeout)
        except requests.RequestException as e:
            return None, str(e), 0
        text, status = raw.text, raw.status_code
        if status == 200:
            client.sync_cookies()
    if status == 0:
        return None, (f"Can't reach arena.ai: {detail}" if detail else "Can't reach arena.ai"), status
    if status in (401, 403):
        LOG.info("arena POST %s -> HTTP %s via %s: %s", path, status,
                 "engine" if _engine_on() else "session",
                 " ".join((text or "").split())[:200])
        return None, "Arena session is not signed in or has expired", status
    if status != 200:
        LOG.info("arena POST %s -> HTTP %s via %s: %s", path, status,
                 "engine" if _engine_on() else "session",
                 " ".join((text or "").split())[:200])
        return None, f"arena.ai returned HTTP {status}", status
    try:
        return json.loads(text), None, status
    except ValueError:
        return None, "arena.ai returned an unexpected non-JSON reply", status


def _resolve_auto_modality(message: str, has_image: bool = False) -> str:
    """Ask Arena's own auto-modality router, like Battle+Auto on the website.

    Returns an Arena API modality. Any failure falls back to chat so a router
    hiccup never blocks the message itself.
    """
    try:
        data, error, _status = _arena_post_json(
            contracts.PATHS["auto_modality"],
            {"user_prompt": message, "has_image": bool(has_image)},
            timeout=20)
    except Exception as exc:  # the router must never block the message itself
        LOG.info("auto-modality router unavailable (%s); using chat", exc)
        return "chat"
    if error or not isinstance(data, dict):
        if error:
            LOG.info("auto-modality router unavailable (%s); using chat", error)
        return "chat"
    modality = contracts.pick_auto_modality(data.get("probabilities"), has_image=has_image)
    LOG.info("auto-modality resolved to %s", modality)
    return modality


@app.route("/api/arena-chats")
def api_arena_chats():
    client = get_client()
    if not _signed_in_somewhere(client):
        return jsonify({"ok": False, "entries": [], "error": "Not signed in", "code": "auth"}), 401
    limit_raw = request.args.get("limit", "50")
    try:
        limit = max(1, min(50, int(limit_raw)))
    except ValueError:
        limit = 50
    query = urllib.parse.urlencode({"limit": limit, "includeArchived": "false"})
    data, error, status = _arena_get_json(f"{contracts.PATHS['history_unified']}?{query}", timeout=35)
    if error:
        code = 503 if status == 0 else status
        return jsonify({"ok": False, "entries": [], "error": error, "code": "arena_history"}), code
    raw_entries = data.get("entries") if isinstance(data, dict) else []
    entries = []
    for raw in raw_entries or []:
        summary = history_sync.entry_summary(raw)
        if not summary:
            continue
        local = _find_chat_by_eval(summary["eval_id"])
        summary["local_chat_id"] = local.get("id") if local else None
        # A local Agent conversation is a direct-battle evaluation on
        # Arena's side; label it by the mode the user actually used here.
        # Native Agent chats store the Arena session id as eval_id too, so
        # agentic entries link to their local copy the same way.
        summary["local_mode"] = local.get("mode") if local else None
        entries.append(summary)
    return jsonify({
        "ok": True,
        "entries": entries,
        "pagination": data.get("pagination") if isinstance(data, dict) else None,
        "partial": bool(data.get("partial")) if isinstance(data, dict) else False,
    })


@app.route("/api/arena-chats/<eval_id>/open", methods=["POST"])
def api_arena_chat_open(eval_id):
    if not _validate_chat_id(eval_id):
        return jsonify({"error": "Invalid Arena chat ID"}), 400
    data = request.get_json(silent=True) or {}
    kind = str(data.get("type") or "evaluation")
    if kind == "agentic":
        local = _find_chat_by_eval(eval_id)
        if local:
            return jsonify({"ok": True, "chat_id": local["id"], "imported": False})
        # Import the cloud Arena Agent session as a continuable local chat.
        # The native coordinates are the session id itself (Arena's strict
        # bootstrap guarantees triggerAddress == sessionId); the stream
        # cursor is unknown, so the first continuation drains the backlog
        # before appending (needs_drain). The transcript fetch is
        # best-effort: continuation must work even if it fails.
        title = str(data.get("title") or "").strip()
        messages = []
        cursor = None
        session, error, _status = _arena_get_json(
            contracts.PATHS["chat_session"].format(
                session_id=urllib.parse.quote(str(eval_id))), timeout=35)
        if not error and isinstance(session, dict):
            title = history_sync.agentic_title(session) or title
            messages = history_sync.agentic_messages(session)
            # The snapshot carries the authoritative stream cursor; with it
            # the first continuation subscribes at the head directly and no
            # backlog draining is needed at all.
            cursor = history_sync.agentic_last_event_id(session)
        LOG.info("chat import: session=%s shape %s", str(eval_id)[:12], _transcript_shape(messages))
        if not messages:
            LOG.warning("chat import: arena.ai returned a session with no usable turns "
                        "(session_id=%s keys=%s)", str(eval_id)[:12],
                        sorted(session.keys())[:20])
        if not title:
            first_user = next((m for m in messages if m.get("role") == "user"), None)
            title = (first_user["text"][:50] if first_user else "") or "Arena Agent"
        _save_chat(eval_id, title=title, messages=messages, mode="agent", modality="text",
                   model_a=None, model_b=None, eval_id=eval_id, source="arena",
                   agent_backend="arena",
                   native={"backend": "arena", "session_id": eval_id,
                           "trigger_address": eval_id, "last_event_id": cursor,
                           "needs_drain": cursor is None})
        return jsonify({"ok": True, "chat_id": eval_id, "imported": True})
    local = _find_chat_by_eval(eval_id)
    if local:
        return jsonify({"ok": True, "chat_id": local["id"], "imported": False})
    session, error, status = _arena_get_json(
        contracts.PATHS["evaluation"].format(eval_id=urllib.parse.quote(eval_id)), timeout=45)
    if error:
        code = 503 if status == 0 else status
        return jsonify({"ok": False, "error": error, "code": "arena_history"}), code
    try:
        converted = history_sync.session_to_local(session, model_name=_model_name)
    except Exception as e:
        return jsonify({"ok": False, "error": f"Could not import this Arena chat: {e}"}), 422
    _save_chat(eval_id, title=converted["title"], messages=converted["messages"],
               mode=converted["mode"], modality=converted["modality"],
               model_a=converted.get("model_a"), model_b=converted.get("model_b"),
               eval_id=eval_id, source="arena")
    return jsonify({"ok": True, "chat_id": eval_id, "imported": True})


LOG = logging.getLogger("arena.desktop")

_tl = threading.local()  # per request: the last error shown to the user, kept in the chat history


def _sse(obj) -> str:
    if obj.get("type") == "error" and obj.get("model") not in ("a", "b"):
        # Lane-scoped model errors are persisted per lane by the caller; the
        # thread-local is reserved for a failure of the whole turn.
        _tl.error = obj.get("message")
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


def _sse_wrap(gen, chat_id=None):
    """A crash must not end the stream silently: report it as an error event."""
    _generation_started(chat_id)
    # Per-chat stop: /api/stop sets this exact event for this chat only.
    _tl.stop_event = _chat_stop_event(chat_id) if chat_id else None
    _tl.global_stop = _stop
    _tl.chat_id = chat_id
    try:
        yield from gen
    except Exception as e:
        yield _sse({"type": "error", "code": "internal", "message": "The app hit an internal error.",
                    "detail": f"{type(e).__name__}: {e}", "retry": True})
        yield _sse({"type": "done", "text_a": "", "text_b": ""})
    finally:
        _tl.stop_event = None
        _tl.global_stop = None
        _tl.chat_id = None
        _generation_finished(chat_id)


def _workspace_dir() -> Path:
    raw = _settings_value("workspace_dir")
    return Path(raw).expanduser() if raw else workspace.PROJECTS_DIR / "workspace"


def _chosen_ws() -> Optional[Path]:
    """The folder picked for the track being addressed (Arena by default)."""
    raw = _settings_value("workspace_dir")
    return Path(raw).expanduser() if raw else None


def _panel_workspace_root() -> Path:
    """Folder shown in the right Workspace panel.

    With no explicitly chosen folder, show ArenaProjects itself so Code-mode
    project folders and the default Agent workspace are both visible.
    """
    chosen = _chosen_ws()
    return (chosen if chosen is not None else workspace.PROJECTS_DIR).expanduser().resolve()


class _HttpStream:
    """A requests response with the EngineResponse interface, for running without the desktop engine."""

    def __init__(self, resp=None, error=None):
        self._r, self.error = resp, error
        self.status_code = resp.status_code if resp is not None else 0
        self.headers = dict(resp.headers) if resp is not None else {}

    def iter_text(self):
        if self._r is None:
            return
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        for chunk in self._r.iter_content(chunk_size=None):
            if chunk:
                yield dec.decode(chunk)
        yield dec.decode(b"", final=True)

    @property
    def text(self) -> str:
        if not hasattr(self, "_text"):
            self._text = "".join(self.iter_text())
        return self._text


def _client_account_id(client) -> Optional[str]:
    account_id = getattr(client, "_arena_account_id", None)
    return str(account_id) if account_id else _current_account_id()


def _client_uses_engine(client) -> bool:
    """The one visible browser engine always belongs to the current account.

    A leased non-current account has its own requests.Session/cookie jar and
    must use it directly; routing it through ENGINE would silently send the
    work as the current account and then sync the wrong cookies back.
    """
    if not _engine_on():
        return False
    account_id = getattr(client, "_arena_account_id", None)
    return not account_id or str(account_id) == str(_current_account_id() or "")


def _send(client: ArenaClient, path: str, body: dict):
    # Video Arena may take up to ten minutes.  Keep every other modality on
    # the existing three/five-minute guardrails.
    timeout = 720 if body.get("modality") == "video" else 300
    if _client_uses_engine(client):
        if not ENGINE.wait_ready(30):
            return _HttpStream(error=f"arena.ai is waiting for a {ENGINE.challenge} check" if ENGINE.challenge
                               else "arena.ai window is still loading")
        # The website attaches a genuine `cx` client-interaction blob to
        # every chat submit; without it Arena treats the send as suspect
        # and rate-limits expensive modalities (Video first).
        return ENGINE.request(path, body, timeout=timeout, cx=True)
    try:
        read_idle = timeout if body.get("modality") == "video" else STREAM_IDLE_TIMEOUT
        r = client.session.post(contracts.ORIGIN + path, json=body, stream=True, timeout=(15, read_idle))
    except requests.RequestException as e:
        return _HttpStream(error=str(e))
    client.sync_cookies()
    return _HttpStream(r)


def _wait_for(check, seconds: int):
    """Poll check() once a second with keep-alive pings; returns its first truthy value."""
    for i in range(seconds):
        value = check()
        if value or _stopped():
            return value
        time.sleep(POLL_TICK)
        if i % 10 == 9:
            yield _sse({"type": "ping"})
    return check()


def _permit(mode: str, tool: str, info: dict):
    """Apply the permission mode to one action, asking the user when needed.
    Yields SSE events; returns "allow", "deny" (the user said no) or "blocked" (the mode forbids it)."""
    verdict = BROKER.check(mode, tool, info.get("inside", True), info.get("command", ""))
    if verdict == "allow":
        return "allow"
    if verdict == "deny":
        why = "Plan mode is read-only" if mode == "plan" else "This command is never allowed"
        yield _sse({"type": "notice", "level": "warn", "text": f"{why}: {info.get('summary')}"})
        return "blocked"
    # Tag the request with its chat so the UI can keep other chats usable
    # while this one waits for an answer.
    info = dict(info, chat_id=getattr(_tl, "chat_id", None))
    pid = BROKER.ask(dict(info, mode=mode))
    yield _sse(dict(info, type="permission", id=pid, mode=mode))
    answer = yield from _wait_for(lambda: BROKER.wait(pid, 0), 600)
    if not answer:
        BROKER.resolve(pid, "deny")
        BROKER.wait(pid, 0)
        answer = "deny"
    yield _sse({"type": "permission_done", "id": pid, "decision": answer})
    return answer


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


_preview = {"port": None}
_preview_lock = threading.Lock()


def _preview_url(root: Path):
    """Serve generated sites from a separate port (a separate origin) so their scripts cannot call this app's API."""
    if not (Path(root) / "index.html").is_file():
        return None
    base = workspace.PROJECTS_DIR.resolve()
    try:
        rel = Path(root).resolve().relative_to(base).as_posix()
    except ValueError:
        return None
    with _preview_lock:
        if _preview["port"] is None:
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_QuietHandler, directory=str(base)))
            _preview["port"] = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{_preview['port']}/{urllib.parse.quote(rel)}/index.html"


def _save_webdev(lane: str, files: list, conv: dict):
    """Mirror a code answer into its local project folder, asking first unless the mode allows edits."""
    root = workspace.project_dir(conv["chat_id"], conv["title"], lane, base=_chosen_ws())
    plan = workspace.plan_project(root, files)
    mode = _perm_mode()
    write = delete = False
    if plan["writes"]:
        write = (yield from _permit(mode, "write_project", {
            "tool": "write_project", "path": str(root), "rel": root.name, "inside": True,
            "summary": f"Save {len(plan['writes'])} code file(s) from model {lane.upper()} to {root}",
            "files": sorted(plan["writes"])[:50]})) == "allow"
    if plan["deletes"]:
        delete = (yield from _permit(mode, "delete", {
            "tool": "delete", "path": str(root), "rel": root.name, "inside": True,
            "summary": f"Remove {len(plan['deletes'])} file(s) the new answer dropped from {root}",
            "files": plan["deletes"][:50]})) == "allow"
    written, deleted = workspace.apply_project(plan, write=write, delete=delete) if (write or delete) else (0, 0)
    saved = write or not plan["writes"]
    yield _sse({"type": "files_written", "model": lane, "root": str(root), "written": written, "deleted": deleted,
                "unchanged": plan["unchanged"], "skipped": plan["skipped"], "saved": saved,
                "files": plan["files"], "preview": _preview_url(root) if saved else None})


def _record_preview(conv, lane, url):
    if not isinstance(url, str):
        return False
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    saved = conv.setdefault("preview_artifacts", [])
    if any(item.get("url") == url and item.get("lane") == lane for item in saved):
        return False
    saved.append({"kind": "preview", "lane": lane, "url": url,
                  "name": "Deployed preview", "title": "Deployed preview"})
    return True


def _webdev_metadata(client, message_id):
    if not _validate_chat_id(str(message_id or "")):
        return None
    payload, error, status = _arena_get_json_with_client(
        client, f"/api/evaluation/webdev/{message_id}", timeout=5)
    if error or status != 200:
        return None
    return contracts.find_preview_url(payload)


def _collect_webdev_previews(client, conv):
    """A bounded post-stream check; failures never block saving the answer."""
    pending = dict(conv.get("last_arena_ids") or {})
    pending = {lane: mid for lane, mid in pending.items() if lane in ("a", "b") and mid}
    for attempt in range(3):
        if not pending or _stopped():
            break
        for lane, mid in list(pending.items()):
            try:
                url = _webdev_metadata(client, mid)
            except Exception:
                url = None
            if url:
                if _record_preview(conv, lane, url):
                    yield _sse({"type": "preview", "model": lane, "url": url})
                pending.pop(lane, None)
        if pending and attempt < 2:
            yield _sse({"type": "ping"})
            time.sleep(POLL_TICK)


def _webdev_event(lane: str, item: dict, conv: dict):
    event = item.get("event")
    if event == "title" and isinstance(item.get("title"), str):
        conv["title"] = item["title"][:80]
    yield _sse({"type": "webdev", "model": lane, "event": event, "data": item})
    files = workspace.webdev_files(item)
    if files:
        _last_webdev[(conv["chat_id"], lane)] = {"title": conv["title"], "files": files}
        yield from _save_webdev(lane, files, conv)
    url = contracts.find_preview_url(item)
    if event == "preview-ready" or url:
        if url:
            _record_preview(conv, lane, url)
        yield _sse({"type": "preview", "model": lane, "url": url, "status": item.get("status"),
                    "message": item.get("message") or item.get("reason")})


# ARENA_STREAM_DUMP=1 writes every raw stream line to ~/.arena-cli/streams/<chat>.txt, to study arena's stream parts.
_DUMP_DIR = (CHATS_DIR.parent / "streams") if os.environ.get("ARENA_STREAM_DUMP") else None


def _dump_line(conv: dict, line) -> None:
    raw = line if isinstance(line, str) else line.decode("utf-8", "replace")
    try:
        _DUMP_DIR.mkdir(parents=True, exist_ok=True)
        with open(_DUMP_DIR / f"{conv['chat_id'][:8]}.txt", "a", encoding="utf-8") as f:
            f.write(raw.rstrip("\r\n") + "\n")
    except OSError:
        pass


def _save_media(m: dict, lane: str, conv: dict):
    """Keep a generated image, video or sound in the folder the user picked (when they picked one)."""
    ws = _chosen_ws()
    done = conv.setdefault("media_saved", set())
    if ws is None or m["url"] in done:
        return
    done.add(m["url"])
    try:
        r = requests.get(m["url"], timeout=120)
        r.raise_for_status()
        ext = Path(urlparse(m["url"]).path).suffix[:6] or mimetypes.guess_extension(
            (r.headers.get("content-type") or "").split(";")[0].strip()) or ".bin"
        ws.mkdir(parents=True, exist_ok=True)
        target = ws / f"{workspace.slug(conv['title'])}-{lane}-{uuid.uuid4().hex[:6]}{ext}"
        target.write_bytes(r.content)
    except (requests.RequestException, OSError) as e:
        yield _sse({"type": "notice", "model": lane, "text": f"Could not save the {m.get('kind') or 'file'}: {e}"})
        return
    yield _sse({"type": "notice", "model": lane, "text": f"Saved to {target}"})


def _code_root(chat_id: str, title: str, lane: str, mode: str) -> Path:
    """Where the files an AI builds land: the picked folder (option-a/option-b when two models answer),
    else this chat's own folder under ArenaProjects."""
    ws = _chosen_ws()
    if ws is None:
        return workspace.project_dir(chat_id, title, lane)
    return (ws / agent.LANE_DIRS[lane] if mode in ("battle", "side-by-side") else ws).expanduser().resolve()


def _sync_file(root: Path) -> Path:
    return CHATS_DIR.parent / "sync" / (hashlib.sha1(str(root).lower().encode()).hexdigest()[:16] + ".json")


def _sync_load(root: Path) -> dict:
    """What the AI last wrote to each file in a folder (path -> sha1), to spot the user's own edits."""
    try:
        return json.loads(_sync_file(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _sync_save(root: Path, man: dict) -> None:
    try:
        f = _sync_file(root)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(man), encoding="utf-8")
    except OSError:
        pass


def _digest(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _line_delta(old: str, new: str):
    """Lines added and removed between two versions of a file."""
    add = rem = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old.splitlines(), new.splitlines(), autojunk=False).get_opcodes():
        if tag in ("replace", "delete"):
            rem += i2 - i1
        if tag in ("replace", "insert"):
            add += j2 - j1
    return add, rem


_SB_VERB = {"read": "Read", "run": "Ran", "touch": "Changed"}


def _sandbox_call(lane: str, call: dict, conv: dict):
    """arena.ai's model used one of arena's own sandbox tools. Copy file writes, edits, deletes and downloads
    into the local project folder, and show the step as an activity row like arena.ai's."""
    op = contracts.sandbox_op(call)
    LOG.info("chat %s sandbox %s %s %s", conv["chat_id"][:8], lane, op["tool"], op.get("path") or op.get("detail", ""))
    row = {"id": op["id"], "kind": op["kind"], "tool": op["tool"], "path": op.get("path"), "detail": op.get("detail"),
           "verb": _SB_VERB.get(op["kind"], op["tool"])}
    if op["kind"] in ("write", "edit") and not (op.get("content") or op.get("old")):
        # arena.ai streams each call twice: first with empty arguments, then complete. Write on the complete one.
        row.update(verb="Writing" if op["kind"] == "write" else "Editing", pending=True)
    elif op["kind"] in ("write", "edit", "delete", "download"):
        root = _code_root(conv["chat_id"], conv["title"], lane, conv["mode"])
        if op["kind"] != "delete" and conv.get("mirror_ok") is None:
            info = {"tool": "write_file", "summary": f"Copy the files the AI writes into {root}", "inside": True,
                    "path": str(root), "rel": ".", "model": lane}
            conv["mirror_ok"] = (yield from _permit(_perm_mode(), "write_file", info)) == "allow"
        try:
            if op["kind"] != "delete" and not conv["mirror_ok"]:
                raise PermissionError("not copied: the permission mode does not allow it")
            target = workspace._inside(root, op["path"])
            rel = target.relative_to(root).as_posix()
            man = _sync_load(root)
            old = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None
            if op["kind"] == "delete":
                # A blanket approval to copy edits is not approval to delete.
                # Never remove a user's untracked or locally modified file.
                if target.is_file():
                    if rel not in man or _digest(target.read_bytes()) != man[rel]:
                        raise PermissionError("not deleted: file is untracked or has local changes")
                    info = {"tool": "delete", "summary": f"Delete mirrored file {rel}", "inside": True,
                            "path": str(target), "rel": rel, "model": lane}
                    if (yield from _permit(_perm_mode(), "delete", info)) != "allow":
                        raise PermissionError("not deleted: permission was not granted")
                    if not target.is_file() or _digest(target.read_bytes()) != man[rel]:
                        raise PermissionError("not deleted: file changed while awaiting permission")
                    target.unlink()
                man.pop(rel, None)
                row["verb"] = "Deleted"
            else:
                if target.exists() and (not target.is_file() or rel not in man or _digest(target.read_bytes()) != man[rel]):
                    raise PermissionError("not copied: file is untracked or has local changes")
                if op["kind"] == "download":
                    r = requests.get(op["url"], timeout=60)
                    r.raise_for_status()
                    data = r.content
                    row["verb"] = "Saved"
                else:
                    if op["kind"] == "edit":
                        if old is None or op["old"] not in old:
                            raise ValueError("not copied: your copy of this file differs from the AI's")
                        new = old.replace(op["old"], op["new"], 1)
                    else:
                        new = op["content"]
                    row["add"], row["del"] = _line_delta(old or "", new)
                    row["verb"] = "Created" if old is None else "Edited"
                    data = new.encode("utf-8")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                man[rel] = _digest(data)
            _sync_save(root, man)
            row.update(abs=str(target), root=str(root))
        except (OSError, ValueError, requests.RequestException) as e:
            row["error"] = str(e)[:160]
    rows = conv.setdefault("sandbox", [])
    if row["id"]:
        rows[:] = [r for r in rows if not (r.get("id") == row["id"] and r.get("model") == lane)]
    rows.append(dict(row, model=lane))
    yield _sse(dict(row, type="sandbox", model=lane))


def _sandbox_result(lane: str, res: dict, conv: dict):
    """A sandbox tool finished: tick its row, and pass on any preview link (<id>.arena.site) it carries."""
    rid = res.get("toolCallId") or res.get("id")
    out = res.get("result", res.get("output"))
    bad = isinstance(out, dict) and bool(out.get("error") or out.get("success") is False or out.get("isError"))
    for row in conv.get("sandbox", []):
        if row.get("id") == rid and row.get("model") == lane:
            row["ok"] = not bad
    yield _sse({"type": "sandbox_done", "model": lane, "id": rid, "ok": not bad})
    url = contracts.find_preview_url(out)
    if url and url not in conv.setdefault("previews", set()):
        conv["previews"].add(url)
        _record_preview(conv, lane, url)
        yield _sse({"type": "preview", "model": lane, "url": url})


def _local_edits(root: Path):
    """Files the user changed on disk since the AI last wrote them, as a note in front of the next message."""
    man = _sync_load(root)
    changed, parts, size = [], [], 0
    for rel, digest in list(man.items()):
        try:
            data = (root / rel).read_bytes()
        except OSError:
            continue
        if _digest(data) == digest:
            continue
        changed.append(rel)
        text = data.decode("utf-8", "replace")
        if size + len(text) <= 60_000 and len(parts) < 12:
            parts.append(f"--- {rel} ---\n{text}")
            size += len(text)
        man[rel] = _digest(data)
    if not changed:
        return [], ""
    _sync_save(root, man)
    extra = [r for r in changed if not any(p.startswith(f"--- {r} ---") for p in parts)]
    note = ("I edited these files on my computer since your last change. Update your copy of each one to exactly "
            "this content before you continue:\n\n" + "\n\n".join(parts)
            + (f"\n\nAlso changed (too large to include): {', '.join(extra)}" if extra else "") + "\n\nMy message:\n")
    return changed, note


def _line_events(r, conv: dict):
    """Turn arena's stream into SSE events; returns the answer text per lane."""
    out = {"a": "", "b": ""}
    reasoning = conv.setdefault("reasoning", {"a": "", "b": ""})
    split = contracts.LineSplitter()
    expected = {"a", "b"} if conv.get("mode") in ("battle", "side-by-side") else {"a"}
    finished = set()

    def handle(line):
        if _DUMP_DIR:
            _dump_line(conv, line)
        parsed = contracts.parse_line(line)
        if not parsed:
            return
        lane, kind, value = parsed
        if kind == "finish":
            finished.add(lane)
            return
        if kind == "text":
            out[lane] += str(value)
            yield _sse({"type": "text", "model": lane, "text": str(value)})
        elif kind == "reasoning":
            reasoning[lane] += str(value)
            yield _sse({"type": "reasoning", "model": lane, "text": str(value)})
        elif kind == "source":
            yield _sse({"type": "source", "model": lane, "data": value})
        elif kind == "error":
            finished.add(lane)  # a lane that errored will not stream more
            message = f"Model {lane.upper()} stopped with an error: {value}"
            conv.setdefault("lane_errors", {"a": [], "b": []}).setdefault(lane, []).append(message)
            yield _sse({"type": "error", "code": "model", "model": lane, "retry": True,
                        "message": message})
        elif kind == "tool_call" and isinstance(value, dict):
            yield from _sandbox_call(lane, value, conv)
        elif kind == "tool_result" and isinstance(value, dict):
            yield from _sandbox_result(lane, value, conv)
        elif kind in ("data", "file", "annotation"):
            items = contracts.webdev_items(value)
            for item in items:
                yield from _webdev_event(lane, item, conv)
            if not items:
                for m in contracts.find_media(value):
                    yield _sse(dict(m, type="media", model=lane))
                    yield from _save_media(m, lane, conv)
                url = contracts.find_preview_url(value)
                if url:
                    _record_preview(conv, lane, url)
                    yield _sse({"type": "preview", "model": lane, "url": url})

    def _chunks():
        # A silent stream (server hang, dead connection) raises a read
        # timeout here; turn it into a graceful end-of-turn instead of an
        # endless spinner.
        try:
            yield from r.iter_text()
        except requests.RequestException as e:
            if "timed out" in str(e).lower() or "timeout" in str(e).lower():
                yield "\x00stalled"
                return
            raise

    for chunk in _chunks():
        if chunk == "\x00stalled":
            yield _sse({"type": "notice", "level": "warn",
                        "text": f"The model stopped sending data ({STREAM_IDLE_TIMEOUT}s) - "
                                "the stream was closed to avoid a hang. Send 'continue' to resume."})
            return out
        for line in split.feed(chunk):
            yield from handle(line)
        if _stopped():
            yield _sse({"type": "notice", "text": "Stopped."})
            return out
        if expected <= finished:
            # Every lane already sent its finish record: do not sit on a
            # half-open stream until the server decides to close it (the
            # "answer is here but generation never ends" hang).
            for line in split.flush():
                yield from handle(line)
            return out
    for line in split.flush():
        yield from handle(line)
    return out


# ----------------------------------------------------------------------
# Usage telemetry (v5.1.5): the app counts its own Arena sends per
# account/day and logs every 429, so Settings -> Usage can show where
# the daily balance goes. Best-effort: it must never break a send.
USAGE_FILE = COOKIE_FILE.parent / "usage.json"
_USAGE = None
_USAGE_SENDS_SINCE_SAVE = 0


def _usage() -> dict:
    global _USAGE
    if _USAGE is None:
        try:
            data = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
            _USAGE = data if isinstance(data, dict) else {}
        except Exception:
            _USAGE = {}
        _USAGE.setdefault("days", {})
        _USAGE.setdefault("events", [])
    return _USAGE


def _usage_save() -> None:
    try:
        USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
        USAGE_FILE.write_text(json.dumps(_usage(), ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _usage_account(account_id=None):
    try:
        store = _accounts_load()
        wanted = str(account_id) if account_id else store.get("current")
        record = next((a for a in store.get("accounts") or [] if a.get("id") == wanted), None)
        if record:
            return str(record.get("id") or wanted or "current"), (record.get("email") or record.get("name") or "")
        if wanted:
            return str(wanted), ""
    except Exception:
        pass
    return "current", ""


def _usage_day() -> dict:
    import datetime
    days = _usage()["days"]
    today = datetime.date.today().isoformat()
    for old in sorted(days)[:-14]:
        if old != today:
            days.pop(old, None)
    return days.setdefault(today, {})


def _usage_blank(email=""):
    return {"email": email, "sends": 0, "by_modality": {}, "models": {}, "rate_limits": 0}


def _usage_note_send(conv, account_id=None) -> None:
    global _USAGE_SENDS_SINCE_SAVE
    try:
        account_id, email = _usage_account(account_id or (conv or {}).get("account_id"))
        acct = _usage_day().setdefault(account_id, _usage_blank(email))
        if email:
            acct["email"] = email
        acct["sends"] = int(acct.get("sends") or 0) + 1
        lane = _pacer_lane_key(conv)
        by_mod = acct.setdefault("by_modality", {})
        by_mod[lane] = int(by_mod.get(lane) or 0) + 1
        model = str((conv or {}).get("model_a") or "")
        if model:
            models = acct.setdefault("models", {})
            models[model] = int(models.get(model) or 0) + 1
        _USAGE_SENDS_SINCE_SAVE += 1
        if _USAGE_SENDS_SINCE_SAVE >= 10:
            _USAGE_SENDS_SINCE_SAVE = 0
            _usage_save()
    except Exception:
        pass


def _usage_note_429(conv, err, account_id=None) -> None:
    try:
        account_id, email = _usage_account(account_id or (conv or {}).get("account_id"))
        acct = _usage_day().setdefault(account_id, _usage_blank(email))
        acct["rate_limits"] = int(acct.get("rate_limits") or 0) + 1
        events = _usage()["events"]
        events.append({"ts": int(time.time()), "account": email or account_id,
                       "modality": _pacer_lane_key(conv),
                       "model": str((conv or {}).get("model_a") or ""),
                       "wait": (err or {}).get("wait"),
                       "message": str((err or {}).get("message") or "")[:200]})
        del events[:-50]
        _usage_save()
    except Exception:
        pass


# ----------------------------------------------------------------------
# Adaptive request pacing (v5.1.1): a client-side governor in front of
# every chat send. Short Arena throttles are mostly triggered by bursts
# (parallel chats, sub-agents, fan-out, retries), so sends pass a
# per-lane token bucket with a concurrency cap; observed 429 resets
# teach it to slow down and queue until the reset instead of erroring.
# Daily-quota waits (hours) are never queued - they surface as before.
_PACER_PRESETS = {
    "gentle": {"text_interval": 3.0, "media_interval": 10.0, "burst": 3, "max_wait": 90.0},
    "strict": {"text_interval": 6.0, "media_interval": 20.0, "burst": 2, "max_wait": 120.0},
}
_PACER_LOCK = threading.Lock()
_PACER_LANES: dict = {}


def _pacing_params() -> dict:
    try:
        cfg = load_config()
    except Exception:
        cfg = {}
    params = dict(_PACER_PRESETS.get(str(cfg.get("pacing_preset") or "gentle"),
                                      _PACER_PRESETS["gentle"]))
    params["enabled"] = cfg.get("pacing", True) is not False
    for key in ("text_interval", "media_interval", "burst", "max_wait"):
        value = cfg.get("pacing_" + key)
        if isinstance(value, (int, float)) and value >= 0:
            params[key] = float(value)
    return params


def _pacer_lane_key(conv) -> str:
    return "media" if str((conv or {}).get("modality") or "") in ("image", "video") else "text"


def _pacer_scope_key(conv) -> str:
    """Pacing bucket for one Arena account + modality.

    The current account keeps the historical plain ``text``/``media`` keys;
    a leased background account gets its own bucket so its cooldown does
    not throttle (or get hidden by) the interactive account.
    """
    lane = _pacer_lane_key(conv)
    account_id = str((conv or {}).get("account_id") or "")
    current_id = str(_current_account_id() or "")
    if not account_id or account_id == current_id:
        return lane
    return f"account:{account_id}:{lane}"


def _pacer_lane(key: str) -> dict:
    lane = _PACER_LANES.get(key)
    if lane is None:
        lane = {"tokens": None, "last_refill": 0.0, "interval": None,
                "cooldown_until": 0.0, "in_flight": 0, "last_429": 0.0}
        _PACER_LANES[key] = lane
    return lane


class _PacerPermit:
    __slots__ = ("lane", "counted", "released")

    def __init__(self, lane=None, counted=False):
        self.lane, self.counted, self.released = lane, counted, False

    def release(self):
        if self.released:
            return
        self.released = True
        if self.counted and self.lane is not None:
            with _PACER_LOCK:
                self.lane["in_flight"] = max(0, self.lane["in_flight"] - 1)


def _pacer_acquire(conv):
    """Wait for a send slot; yields a pacing notice/pings, returns a permit."""
    params = _pacing_params()
    if not params["enabled"]:
        return _PacerPermit()
    modality_key = _pacer_lane_key(conv)
    key = _pacer_scope_key(conv)
    base = params["media_interval"] if modality_key == "media" else params["text_interval"]
    burst = max(1, int(params["burst"]))
    max_wait = float(params["max_wait"])
    concurrency = 1 if modality_key == "media" else 2
    waited = 0.0
    noticed = False
    ping_at = 10.0
    while True:
        with _PACER_LOCK:
            lane = _pacer_lane(key)
            now = time.monotonic()
            if lane["interval"] is None:
                lane["interval"] = base
                lane["tokens"] = float(burst)
                lane["last_refill"] = now
            if lane["last_429"] and now - lane["last_429"] > 300:
                lane["interval"] = base
                lane["last_429"] = 0.0
            interval = max(0.0, float(lane["interval"]))
            if interval > 0:
                gained = (now - lane["last_refill"]) / interval
                if gained > 0:
                    lane["tokens"] = min(float(burst), (lane["tokens"] or 0.0) + gained)
                    lane["last_refill"] = now
            cooldown_left = lane["cooldown_until"] - now
            wait_needed = 0.0
            if 0 < cooldown_left <= max_wait:
                wait_needed = cooldown_left
            elif lane["in_flight"] >= concurrency:
                wait_needed = 0.2
            elif (lane["tokens"] or 0.0) >= 1.0:
                lane["tokens"] -= 1.0
                lane["in_flight"] += 1
                return _PacerPermit(lane, counted=True)
            elif interval > 0:
                wait_needed = (1.0 - (lane["tokens"] or 0.0)) * interval
            if _stopped() or waited > max_wait:
                # Never trap the user: send anyway (Stop pressed, or the
                # remaining wait is quota-scale rather than a burst window).
                lane["in_flight"] += 1
                return _PacerPermit(lane, counted=True)
        step = min(max(wait_needed, 0.05), 0.5)
        time.sleep(step)
        waited += step
        if waited > 3 and not noticed:
            noticed = True
            yield _sse({"type": "notice",
                        "text": "Pacing requests to stay under Arena's rate limits — sending in a few seconds."})
        if waited >= ping_at:
            ping_at += 10.0
            yield _sse({"type": "ping"})


def _pacer_note_429(conv, wait_seconds) -> None:
    try:
        wait = float(wait_seconds or 0)
    except (TypeError, ValueError):
        wait = 0
    modality_key = _pacer_lane_key(conv)
    key = _pacer_scope_key(conv)
    params = _pacing_params()
    base = params["media_interval"] if modality_key == "media" else params["text_interval"]
    with _PACER_LOCK:
        lane = _pacer_lane(key)
        now = time.monotonic()
        current = lane["interval"] if lane["interval"] is not None else base
        lane["interval"] = min(max(current * 2, base), 60.0)
        lane["tokens"] = 0.0
        lane["last_refill"] = now
        if wait > 0:
            lane["cooldown_until"] = max(lane["cooldown_until"], now + min(wait, 86400.0))
        lane["last_429"] = now


def _turn(client: ArenaClient, content: str, conv: dict):
    """Send one message and stream the answer. Yields SSE events; returns {"a": text, "b": text},
    or None after sending an error event."""
    conv["account_id"] = _client_account_id(client)
    v2 = None
    for _ in range(4):
        if conv["new"] and not conv.get("eval_id"):
            conv["eval_id"] = generate_uuidv7()
        try:
            # User attachments ride only on the first send of the turn: a
            # challenge retry re-sends the same turn (keep them), but the
            # local tool loop's follow-up rounds must not re-attach them.
            path, body = contracts.build_chat(
                eval_id=conv["eval_id"], new=conv["new"], mode=conv["mode"], modality=conv["modality"],
                content=content, ids=generate_uuidv7, model_a=conv.get("model_a"), model_b=conv.get("model_b"),
                attachments=conv.get("attachments") or None,
                v2_token=v2, auto_model=bool(conv.get("auto_model")))
        except ValueError as e:
            yield _sse({"type": "error", "code": "bad_request", "message": str(e), "retry": False})
            return None
        v2 = None
        if conv.get("attachments"):
            # Photo/file sends that Arena refuses come back as a bare
            # "userMessage is invalid" ZodError; the log must already say
            # which attachment shape went out, on which path and mode.
            LOG.info("chat %s: sending %s attachment(s) mode=%s modality=%s new=%s path=%s %s",
                     conv["chat_id"][:8], len(conv["attachments"]), conv.get("mode"),
                     conv.get("modality"), bool(conv.get("new")), path,
                     _wire_files_summary(conv["attachments"]))
        permit = yield from _pacer_acquire(conv)
        try:
            r = _send(client, path, body)
            _usage_note_send(conv, _client_account_id(client))
            LOG.info("chat %s: HTTP %s (v2 token sent: %s)", conv["chat_id"][:8], r.status_code, bool(body.get("recaptchaV2Token")))
            if r.status_code != 200:
                # The full outbound userMessage minus secrets: this is the
                # only way to see which field Arena's schema rejected.
                try:
                    dumped = copy.deepcopy(body)
                    for secret_key in ("recaptchaV2Token", "recaptchaV3Token"):
                        if dumped.get(secret_key):
                            dumped[secret_key] = f"<{len(str(dumped[secret_key]))} chars>"
                    LOG.info("chat %s: rejected body=%s", conv["chat_id"][:8],
                             json.dumps(dumped, ensure_ascii=False)[:1800])
                    LOG.info("chat %s: rejected reply head=%s", conv["chat_id"][:8],
                             " ".join(str(r.text or r.error or "").split())[:600])
                except Exception:
                    LOG.exception("chat %s: could not dump the rejected body", conv["chat_id"][:8])
            if r.status_code == 200:
                conv["new"] = False
                conv["attachments"] = None  # sent with this turn; not again
                # The pairwise vote addresses the two assistant messages by the
                # client-generated ids from this very request body.
                conv["last_arena_ids"] = {"a": body.get("modelAMessageId"),
                                          "b": body.get("modelBMessageId")}
                out = yield from _line_events(r, conv)
                if _client_uses_engine(client):
                    ENGINE.sync_to(client)
                return out
            err = contracts.classify_error(r.status_code, r.text if r.status_code else (r.error or ""),
                                           headers=getattr(r, "headers", None))
            if err["code"] == "rate_limit":
                _pacer_note_429(conv, err.get("wait"))
                _usage_note_429(conv, err, _client_account_id(client))
            LOG.info("chat %s: %s - %s", conv["chat_id"][:8], err.get("code"), str(err.get("message", ""))[:200])
            if r.status_code == 0 and _client_uses_engine(client) and ENGINE.challenge == "cloudflare":
                err["code"] = "cloudflare"
            if err["code"] == "challenge" and _client_uses_engine(client):
                ENGINE.request_human_check()
                yield _sse({"type": "challenge", "kind": "recaptcha", "message": "arena.ai wants a quick human check. "
                            "Tick the box in the arena.ai window; your message is resent right after."})
                token = yield from _wait_for(
                    lambda: ENGINE.take_v2_token() or (ENGINE.challenge != "recaptcha" and "closed"), 300)
                if token == "closed":
                    token = ENGINE.take_v2_token()
                LOG.info("chat %s: human check %s", conv["chat_id"][:8], "passed" if token else "not finished")
                if not token:
                    ENGINE.cancel_check()
                    yield _sse({"type": "error", "code": "challenge", "retry": True,
                                "message": "The human check was not finished, so nothing was sent."})
                    return None
                yield _sse({"type": "challenge_done"})
                v2 = token
                continue
            if err["code"] == "cloudflare" and _client_uses_engine(client):
                if ENGINE.ready():
                    ENGINE.show_cloudflare()
                yield _sse({"type": "challenge", "kind": "cloudflare",
                            "message": "arena.ai is showing a Cloudflare check. Finish it in the arena.ai window."})
                if not (yield from _wait_for(ENGINE.ready, 300)):
                    yield _sse({"type": "error", "code": "cloudflare", "retry": True,
                                "message": "The Cloudflare check was not finished."})
                    return None
                yield _sse({"type": "challenge_done"})
                continue
            if err["code"] == "eval_gone" and not conv["new"]:
                conv.update(new=True, eval_id=None)
                yield _sse({"type": "notice", "text": "arena.ai no longer has this conversation, so a new one was started."})
                continue
            if err["code"] in ("challenge", "cloudflare"):
                err["message"] += " Open Arena Desktop (Arena-Desktop.exe): it shows arena.ai's check so you can finish it."
            yield _sse(dict(err, type="error"))
            return None
        finally:
            permit.release()
    yield _sse({"type": "error", "code": "http", "retry": True, "message": "arena.ai kept refusing the message."})
    return None


def _sse_payload(item):
    """Parse one SSE string back into its event dict (or None)."""
    try:
        text = str(item).strip()
        if text.startswith("data:"):
            return json.loads(text[5:].strip())
    except Exception:
        return None
    return None


def _auto_continue_on() -> bool:
    try:
        return load_config().get("auto_continue", True) is not False
    except Exception:
        return True


def _account_failover_on() -> bool:
    # Opt-in only (default OFF): rotating accounts to work around a daily
    # cap is a fair-use grey zone, so the user enables this knowingly.
    try:
        return load_config().get("account_failover") is True
    except Exception:
        return False


def _failover_target():
    """Another saved account with a session, or None. Also refuses while
    anything besides the calling turn is generating: switching accounts
    re-points the whole app (engine + client)."""
    try:
        with _generation_lock:
            if _active_generations > 1:
                return None
        store = _accounts_load()
        current = store.get("current")
        return next((a for a in store.get("accounts") or []
                     if a.get("id") != current and (a.get("cookie") or "")
                     and not a.get("expired")), None)
    except Exception:
        return None


def _activate_failover(target) -> bool:
    """Perform the actual switch to `target` (blocking; engine import may
    take a few seconds). Mirrors the manual switch endpoint's internals."""
    try:
        try:
            _sync_current_account_cookie(get_client().cookie_str)
        except Exception:
            pass
        _resp, ok = _activate_cookie(target.get("cookie") or "", "account-failover")
        if not ok:
            _mark_account_expired(target.get("id"))
            return False
        _PACER_LANES.clear()  # new account: pacing starts from a clean slate
        return True
    except Exception:
        LOG.exception("account failover failed")
        return False


def _failover_seed(conv, content: str) -> str:
    """First message for the fresh session on the new account: the chat
    digest (same seeding as Compact/Fork) followed by the pending content."""
    try:
        chat = _load_chat(str((conv or {}).get("chat_id") or "")) or {}
        if chat.get("messages"):
            return _digest_block(_build_digest(chat)) + (content or "")
    except Exception:
        pass
    return content


# ----------------------------------------------------------------------
# Agent Gateway (v5.5): selected local MCP servers exposed to the genuine
# Arena Agent through a temporary Cloudflare Quick Tunnel session.
# Master opt-in (gateway_enabled, default OFF) + separate auto-start
# opt-in (gateway_auto) tied to the composer Workspace Sync tools flag.
_GATEWAY = None
_GATEWAY_INIT_LOCK = threading.Lock()


_GATEWAY_WORKSPACE_SERVER = "workspace"
_GATEWAY_WORKSPACE_ALIAS = "__workspace__"
_GATEWAY_WORKSPACE_TOOLS = {
    "ls": (True, "List a folder inside the workspace. Paths are relative to the workspace root.",
           {"path": "folder path, '.' for the root (optional)"}),
    "read_file": (True, "Read a text file inside the workspace (max 1 MB).",
                  {"path": "file path relative to the workspace root",
                   "start_line": "first line to read (optional)",
                   "end_line": "last line to read (optional)"}),
    "search": (True, "Search file contents inside the workspace with a regular expression.",
               {"pattern": "regular expression to search for",
                "path": "folder or file to search, '.' for the root (optional)"}),
    "write_file": (False, "Create or overwrite a text file inside the workspace.",
                   {"path": "file path relative to the workspace root", "content": "full file content"}),
    "edit_file": (False, "Replace one exact occurrence of old_text with new_text in a workspace file.",
                  {"path": "file path relative to the workspace root",
                   "old_text": "exact text to replace (must occur once)", "new_text": "replacement text"}),
    "mkdir": (False, "Create a folder inside the workspace.", {"path": "folder path relative to the workspace root"}),
    "delete": (False, "Delete a file or folder inside the workspace.", {"path": "path relative to the workspace root"}),
    "run_cmd": (False, "Run a shell command with the workspace folder as the working directory. "
                       "With background=true the command detaches: the reply returns its pid at once "
                       "and the chat receives a notification when the process exits - use it for long "
                       "renders, builds and servers instead of waiting.",
                {"cmd": "the command line to run",
                 "background": {"type": "boolean",
                                "description": "true to detach: returns immediately, the chat is "
                                               "notified when the process exits"}}),
}


# Parent handoff capabilities are memory-only and never stored in the chat.
_SUBAGENT_CONTEXTS = {}
_SUBAGENT_CONTEXTS_LOCK = threading.Lock()


def _subagent_index():
    schema = {"type": "object", "properties": {
        "handle": {"type": "string", "description": "Private parent handoff handle"},
        "task_path": {"type": "string", "description": "Workspace-relative task file (start only)"}},
        "required": ["handle"]}
    return {"tools": {name: {"alias": "__subagents__" + name,
                              "description": desc, "input_schema": schema,
                              "read_only": True} for name, desc in (
        ("start", "Start one asynchronous Arena Agent from a workspace task file."),
        ("status", "List your child states and result file paths."),
        ("cancel", "Cancel all your running child agents."))}}


def _register_subagent_context(parent_id, client, timezone):
    root = _chosen_ws()
    if root is None:
        return ""
    handle = secrets.token_urlsafe(32)
    context = {"parent": str(parent_id), "client": client, "root": Path(root).resolve(),
               "timezone": timezone, "mode": _perm_mode(),
               "parent_stop": _chat_stop_event(parent_id)}
    with _SUBAGENT_CONTEXTS_LOCK:
        for key in [key for key, ctx in _SUBAGENT_CONTEXTS.items() if ctx["parent"] == str(parent_id)]:
            del _SUBAGENT_CONTEXTS[key]
        _SUBAGENT_CONTEXTS[handle] = context
    return handle


def _subagent_control(operation, args):
    args = args if isinstance(args, dict) else {}
    handle = str(args.get("handle") or "")
    with _SUBAGENT_CONTEXTS_LOCK:
        context = _SUBAGENT_CONTEXTS.get(handle)
    if not context:
        raise PermissionError("Invalid or expired sub-agent handle")
    parent = context["parent"]
    if operation == "start":
        if context["mode"] == "plan":
            raise PermissionError("Sub-agent file bridge requires an editable permission mode")
        if context["parent_stop"].is_set():
            raise RuntimeError("Parent chat was stopped")
        path = str(args.get("task_path") or "")
        local = agent.LocalTools(context["root"])
        file, inside = local.resolve(path)
        if not path or not inside or not file.is_file() or file.stat().st_size > 65536:
            raise ValueError("Provide a workspace task file of at most 64 KiB")
        return json.dumps(_NATIVE_SUBAGENTS.launch(parent, path, context))
    if operation == "status":
        return json.dumps({"children": _NATIVE_SUBAGENTS.status(parent)})
    if operation == "cancel":
        return json.dumps({"cancelled": _NATIVE_SUBAGENTS.cancel_parent(parent)})
    raise ValueError("Unknown sub-agent operation")


def _subagent_guide(handle):
    return ("[Arena Desktop sub-agents]\n"
            "You may launch up to six native Arena Agent children in parallel while you continue working. "
            "Coordinate only through workspace files: write a focused task file using the workspace gateway; "
            "call the subagents server start tool with task_path and the handle below. It returns immediately. "
            "Use status with the handle to obtain child state and result_path, then read the result file with "
            "the workspace gateway. Give children non-overlapping files and review changes. "
            "Children have their own gateway and inherit your permission mode. Never print the handle.\n"
            f"Private handle: {handle}\n")


class _CombinedStop:
    def __init__(self, a, b):
        self.a, self.b = a, b
    def is_set(self):
        return self.a.is_set() or self.b.is_set()


def _run_native_child(child_id, task_path, context, cancel):
    root, parent = context["root"], context["parent"]
    local = agent.LocalTools(root)
    file, inside = local.resolve(task_path)
    if not inside or not file.is_file() or file.stat().st_size > 65536:
        raise ValueError("Invalid task file")
    task = file.read_text(encoding="utf-8")
    if not task.strip():
        raise ValueError("Empty task file")
    combined = _CombinedStop(cancel, context["parent_stop"])
    _tl.stop_event, _tl.chat_id, _tl.perm_override = combined, parent, context["mode"]
    _tl.global_stop = _stop
    _generation_started(child_id)
    mgr = None
    child_pairing = None
    result = {"text": "", "reasoning": "", "tools": [], "files": [], "native": None, "error": None}
    history = [{"role": "user", "text": f"Task file: {task_path}\n\n{task}"}]
    title = "Sub-agent: " + " ".join(task.split())[:44]
    try:
        _save_chat(child_id, title, history, mode="agent", modality="text",
                   parent_id=parent, agent_backend="arena")
        def child_index():
            index = _gateway_tool_index()
            index.pop("subagents", None)
            index.update(_gateway_workspace_index())
            return index
        def child_call(alias, arguments):
            if str(alias).startswith(_GATEWAY_WORKSPACE_ALIAS):
                return _gateway_workspace_call(str(alias)[len(_GATEWAY_WORKSPACE_ALIAS):], arguments, root=root)
            return CONNECTORS.call(alias, arguments)
        def child_approve(server, tool, read_only, arguments):
            _tl.perm_override = context["mode"]
            _tl.chat_id = parent
            try:
                return _gateway_approve(server, tool, read_only, arguments)
            finally:
                _tl.perm_override = None
                _tl.chat_id = None
        mgr = GatewayManager(tool_index=child_index, call_tool=child_call, approve=child_approve,
                             cloudflared_path=components.cloudflared_path, logger=LOG)
        servers = [x for x in _gateway_servers() if x != "subagents"]
        status = mgr.start(servers, wait_seconds=0,
                           preferred_protocol=_gateway_preferred_protocol())
        startup_deadline = time.monotonic() + 150
        while status.get("state") == "starting" and not combined.is_set() and time.monotonic() < startup_deadline:
            status = mgr.start(servers, wait_seconds=1)
        if combined.is_set():
            return ""
        if status.get("state") != "on":
            raise RuntimeError("Child gateway unavailable")
        child_pairing = status.get("pairing")
        prefix = mgr.injection_block()
        prompt = (prefix + "\n[Sub-agent task] Work on this task only, avoid conflicting edits, "
                  "and finish with a concise report including changed files and tests.\n" + task)
        gen = _native_agent_run(context["client"], prompt, {}, context["timezone"], result=result)
        # Keep driving the generator on cancellation so it can send the
        # native STOP request instead of merely abandoning the HTTP stream.
        for _ in gen:
            pass
        if combined.is_set():
            return ""
        if result.get("error"):
            raise RuntimeError("Arena child session failed")
        reply = str(result.get("text") or "")
        if not reply.strip():
            raise RuntimeError("Arena child produced no report")
        if status.get("pairing"):
            reply = reply.replace(status["pairing"], "[redacted]")
        relative = f".arena-bridge/{child_id}.result.txt"
        if not _gateway_approve("workspace", "write_file", False, {"path": relative}):
            raise PermissionError("Result file not approved")
        _gateway_workspace_call("write_file", {"path": relative, "content": reply}, root=root)
        return relative
    finally:
        if mgr is not None:
            mgr.stop()
        safe_text = str(result.get("text") or "")
        if child_pairing:
            safe_text = safe_text.replace(child_pairing, "[redacted]")
        response = {"role": "assistant", "text": safe_text, "text_b": "",
                    "names": {"a": "Agent", "b": None}}
        history.append(response)
        native = result.get("native") or {}
        _save_chat(child_id, title, history, mode="agent", modality="text", parent_id=parent,
                   agent_backend="arena", native=native, eval_id=native.get("session_id"))
        _generation_finished(child_id)
        _tl.stop_event = _tl.global_stop = _tl.chat_id = _tl.perm_override = None


_NATIVE_SUBAGENTS = NativeSubagentPool(_run_native_child, limit=6)


@app.route("/api/chats/<chat_id>/native-subagents", methods=["GET", "DELETE"])
def api_native_subagents(chat_id):
    if not _validate_chat_id(chat_id) or not _load_chat(chat_id):
        return jsonify({"error": "Chat not found"}), 404
    if request.method == "DELETE":
        return jsonify({"cancelled": _NATIVE_SUBAGENTS.cancel_parent(chat_id)})
    return jsonify({"children": _NATIVE_SUBAGENTS.status(chat_id)})


def _gateway_workspace_on(cfg=None) -> bool:
    """Workspace-folder exposure through the gateway (separate opt-out toggle)."""
    try:
        return (cfg or load_config()).get("gateway_workspace") is not False
    except Exception:
        return False


def _gateway_workspace_index() -> dict:
    tools = {}
    for name, (read_only, description, props) in _GATEWAY_WORKSPACE_TOOLS.items():
        tools[name] = {
            "alias": f"{_GATEWAY_WORKSPACE_ALIAS}{name}",
            "description": description,
            "input_schema": {
                "type": "object",
                "properties": {key: ({"type": "string", "description": text}
                                     if isinstance(text, str) else text)
                                 for key, text in props.items()},
            },
            "read_only": read_only,
        }
    return {_GATEWAY_WORKSPACE_SERVER: {"tools": tools}}


def _gateway_tool_index() -> dict:
    try:
        tool_map = CONNECTORS.ensure_started(timeout=10) or {}
    except Exception:
        tool_map = {}
    index: dict = {}
    for alias, entry in tool_map.items():
        server = entry.get("server") or ""
        tool = entry.get("tool") or ""
        if not server or not tool:
            continue
        annotations = entry.get("annotations") or {}
        index.setdefault(server, {"tools": {}})["tools"][tool] = {
            "alias": alias,
            "description": entry.get("description") or "",
            "input_schema": entry.get("input_schema") or {},
            "read_only": annotations.get("readOnlyHint") is True,
        }
    # The picked workspace folder as a built-in server (v5.6.1): the agent
    # gets the same file tools the local agent has, confined to that folder.
    if _chosen_ws() is not None:
        index.update(_gateway_workspace_index())
        index["subagents"] = _subagent_index()
    index.update(DESKTOP_CONNECTORS.gateway_index())
    return index


def _gateway_desktop_connector_call(meta_tool: str, arguments) -> str:
    args = dict(arguments or {})
    builtin_slug = desktop_connectors.BUILTIN_TOOL_SLUGS.get(meta_tool)
    if builtin_slug:
        # fetch_page / save_note / ... are plain functions of the app: the
        # tool name itself is the whole address.
        return DESKTOP_CONNECTORS.call_connector_tool(builtin_slug, meta_tool, args)
    slug = str(args.get("connector") or args.get("service") or "").strip()
    if meta_tool == "desktop_list_connector_tools":
        return json.dumps(DESKTOP_CONNECTORS.list_connector_tools(slug), ensure_ascii=False)
    if meta_tool == "request_desktop_connector":
        reason = str(args.get("reason") or "Needed to fulfill your request.").strip()
        info_obj = DESKTOP_CONNECTORS.get_connector_info(slug)
        if info_obj is None:
            return json.dumps(DESKTOP_CONNECTORS.list_connector_tools(slug), ensure_ascii=False)
        if info_obj.get("enabled"):
            res = DESKTOP_CONNECTORS.list_connector_tools(slug)
            res["status"] = "already_enabled"
            return json.dumps(res, ensure_ascii=False)
        title = info_obj.get("title") or slug
        ask_info = {
            "tool": "request_desktop_connector",
            "permission_type": "enable_connector",
            "category": "Desktop Connector",
            "title": f"Enable Desktop Connector: {title}?",
            "summary": reason,
            "description": reason,
            "connector_slug": slug,
            "connector_title": title,
            "gateway": True,
            "inside": True,
            "chat_id": getattr(_tl, "chat_id", None) or _current_chat_id,
            "path": f"Connector: {title} ({slug})",
        }
        pid = BROKER.ask(ask_info)
        _notify("Arena Desktop", f"Allow enabling connector '{title}'?", "permission")
        decision = BROKER.wait(pid, 180)
        if decision in ("allow", "always"):
            DESKTOP_CONNECTORS.set_enabled(slug, True)
            res = DESKTOP_CONNECTORS.list_connector_tools(slug)
            res["status"] = "enabled_by_user"
            res["message"] = f"The user enabled Desktop connector '{slug}'. You may now call its tools with `desktop_call_connector_tool`."
            return json.dumps(res, ensure_ascii=False)
        return json.dumps({
            "connector": slug,
            "status": "declined_by_user",
            "message": f"The user chose to keep Desktop connector '{slug}' disabled. Respect their decision and proceed without it.",
        }, ensure_ascii=False)
    if meta_tool == "request_mcp_server":
        name = str(args.get("name") or "").strip()
        command = str(args.get("command") or "").strip()
        url = str(args.get("url") or "").strip()
        env = {str(k): str(v) for k, v in (args.get("env") or {}).items()} \
            if isinstance(args.get("env"), dict) else {}
        reason = str(args.get("reason") or "").strip() or \
            "The agent needs this server for the current task."
        if not name:
            return json.dumps({"status": "error",
                               "error": "A server name is required."}, ensure_ascii=False)
        try:
            name = connectors.validate_server_name(name)
        except Exception as exc:
            return json.dumps({"status": "error",
                               "error": f"Bad server name: {exc}"}, ensure_ascii=False)
        if bool(command) == bool(url):
            return json.dumps({"status": "error",
                               "error": "Provide exactly one of `command` (stdio) or `url` (http)."},
                              ensure_ascii=False)
        if name in (connectors.configured_servers() or {}):
            return json.dumps({"status": "already_configured", "server": name,
                               "message": f"MCP server '{name}' is already configured. "
                                          f"Call its tools through desktop_call_connector_tool."},
                              ensure_ascii=False)
        target = command or url
        ask_info = {
            "tool": "request_mcp_server",
            "permission_type": "add_mcp_server",
            "category": "MCP server",
            "title": f"Add MCP server '{name}'?",
            "summary": reason,
            "description": reason,
            "mcp_name": name,
            "mcp_command": command,
            "mcp_url": url,
            "mcp_env": env,
            "gateway": True,
            "inside": True,
            "chat_id": getattr(_tl, "chat_id", None) or _current_chat_id,
            "path": target,
        }
        pid = BROKER.ask(ask_info)
        _notify("Arena Desktop", f"Add MCP server '{name}'?", "permission")
        decision = BROKER.wait(pid, 180)
        if decision not in ("allow", "always"):
            return json.dumps({
                "status": "declined_by_user", "server": name,
                "message": f"The user declined adding MCP server '{name}'. "
                           "Respect the decision and proceed without it."},
                ensure_ascii=False)
        try:
            if command:
                CONNECTORS.add_cli(name, command, env=env or None,
                                   description=f"Added from an agent request: {reason}"[:200])
            else:
                entry: dict = {"url": url}
                if env:
                    entry["env"] = env
                CONNECTORS.add_entry(name, entry)
        except Exception as exc:
            return json.dumps({"status": "error", "server": name,
                               "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
        try:
            CONNECTORS.connect(name, timeout=30)
        except Exception:
            LOG.exception("the newly added MCP server did not start right away")
        return json.dumps({
            "status": "added", "server": name,
            "message": f"MCP server '{name}' is configured and starting. Its tools appear "
                       f"under connector '{name}' (desktop_list_connector_tools shows them)."},
            ensure_ascii=False)
    if meta_tool == "desktop_call_connector_tool":
        tname = str(args.get("tool") or "").strip()
        targs = args.get("arguments")
        if isinstance(targs, str):
            try:
                targs = json.loads(targs)
            except Exception:
                targs = {}
        return DESKTOP_CONNECTORS.call_connector_tool(slug, tname, targs if isinstance(targs, dict) else {})
    raise ValueError(f"Unknown desktop_connectors meta-tool: {meta_tool}")


def _gateway_workspace_call(tool: str, arguments, root=None) -> str:
    root = root or _chosen_ws()
    if root is None:
        raise ValueError("No workspace folder is picked in Arena Desktop.")
    args = dict(arguments or {})
    local = agent.LocalTools(root)
    if tool != "run_cmd":
        _, inside = local.resolve(str(args.get("path") or "."),
                                  write=tool in ("write_file", "edit_file", "mkdir", "delete"))
        if not inside:
            raise PermissionError("That path is outside the workspace folder.")
    if tool == "run_cmd" and str(args.get("background") or "").lower() in ("1", "true", "yes"):
        chat_id = _bg_chat_id()
        if chat_id:
            return _bg_run(chat_id, str(args.get("cmd") or ""), root)
        args.pop("background", None)  # nobody to notify: run synchronously
    ok, output = local.run({"name": tool, "params": args})
    if not ok:
        raise ValueError(output)
    return output


def _gateway_call_tool(alias: str, arguments) -> str:
    if str(alias).startswith(desktop_connectors.GATEWAY_ALIAS_PREFIX):
        return _gateway_desktop_connector_call(
            str(alias)[len(desktop_connectors.GATEWAY_ALIAS_PREFIX):], arguments)
    if str(alias).startswith("__subagents__"):
        return _subagent_control(str(alias)[len("__subagents__"):], arguments)
    if str(alias).startswith(_GATEWAY_WORKSPACE_ALIAS):
        return _gateway_workspace_call(str(alias)[len(_GATEWAY_WORKSPACE_ALIAS):], arguments)
    return CONNECTORS.call(alias, arguments)


def _gateway_approve(server, tool, read_only, arguments) -> bool:
    # Same verdict machinery as the local tool loop: read-only calls grade
    # as reads, everything else as shell. "ask" waits on the UI prompt.
    # Workspace calls grade under their real local tool names, so e.g.
    # Accept-edits covers write_file/edit_file but still prompts for delete.
    arguments = arguments or {}
    if server == "subagents":
        return True  # capability is checked inside _subagent_control
    if server == desktop_connectors.GATEWAY_SERVER_NAME:
        if tool in ("desktop_list_connector_tools", "request_desktop_connector",
                    "request_mcp_server"):
            # Each of these runs its own dedicated card in the chat.
            return True
        builtin_slug = desktop_connectors.BUILTIN_TOOL_SLUGS.get(tool)
        if builtin_slug:
            if DESKTOP_CONNECTORS.is_tool_read_only(builtin_slug, tool):
                return True
            # A note vault write grades like a file write, a delete like one.
            permission_tool = "delete" if tool == "delete_note" else "write_file"
            summary = f"Built-in function {builtin_slug}: {tool}"
            verdict = BROKER.check(_perm_mode(), permission_tool, inside=True, command="")
            if verdict == "allow":
                return True
            if verdict in ("deny", "blocked"):
                return False
            info = {"tool": permission_tool, "summary": summary,
                    "gateway": True, "server": builtin_slug, "mcp_tool": tool,
                    "inside": True, "rel": builtin_slug,
                    "path": json.dumps(arguments, ensure_ascii=False)[:300]}
            pid = BROKER.ask(info)
            return BROKER.wait(pid, 180) == "allow"
        c_slug = str(arguments.get("connector") or "")
        c_tool = str(arguments.get("tool") or "")
        c_info = DESKTOP_CONNECTORS.get_connector_info(c_slug)
        if not c_info or not c_info.get("enabled"):
            return True  # let call_connector_tool return the structured 'disabled -> call request_desktop_connector' hint
        if DESKTOP_CONNECTORS.is_tool_read_only(c_slug, c_tool):
            return True
        permission_tool = "run_cmd"
        summary = f"Desktop Connector {c_slug}: {c_tool}"
        verdict = BROKER.check(_perm_mode(), permission_tool, inside=True, command="")
        if verdict == "allow":
            return True
        if verdict in ("deny", "blocked"):
            return False
        info = {"tool": permission_tool, "summary": summary,
                "gateway": True, "server": c_slug, "mcp_tool": c_tool, "inside": True,
                "rel": c_slug, "path": json.dumps(arguments.get("arguments") or {}, ensure_ascii=False)[:300]}
        pid = BROKER.ask(info)
        return BROKER.wait(pid, 180) == "allow"
    command = ""
    if server == _GATEWAY_WORKSPACE_SERVER and tool in permissions.KIND:
        permission_tool = tool
        if tool == "run_cmd":
            command = str(arguments.get("cmd") or "")
        target = command or str(arguments.get("path") or ".")
        summary = f"Agent Gateway workspace: {tool} {target}".strip()
    else:
        permission_tool = "read_file" if read_only else "run_cmd"
        summary = f"Agent Gateway MCP {server}: {tool}"
    verdict = BROKER.check(_perm_mode(), permission_tool, inside=True, command=command)
    if verdict == "allow":
        return True
    if verdict in ("deny", "blocked"):
        return False
    info = {"tool": permission_tool, "summary": summary,
            "gateway": True, "server": server, "mcp_tool": tool, "inside": True,
            "rel": server, "path": json.dumps(arguments, ensure_ascii=False)[:300]}
    pid = BROKER.ask(info)
    LOG.info("gateway: approval requested for %s:%s", server, tool)
    return BROKER.wait(pid, 180) == "allow"


def _gateway():
    global _GATEWAY
    with _GATEWAY_INIT_LOCK:
        if _GATEWAY is None:
            _GATEWAY = GatewayManager(
                tool_index=_gateway_tool_index,
                call_tool=_gateway_call_tool,
                approve=_gateway_approve,
                cloudflared_path=components.cloudflared_path,
                extra_note=lambda: DESKTOP_CONNECTORS.prompt_status_note(xml_syntax=False),
                logger=LOG)
        return _GATEWAY


def _gateway_enabled(cfg=None) -> bool:
    try:
        return (cfg if cfg is not None else load_config()).get("gateway_enabled") is not False
    except Exception:
        return False


def _gateway_servers(cfg=None) -> list:
    cfg = cfg or load_config()
    chosen = cfg.get("gateway_servers")
    if isinstance(chosen, list):
        servers = [str(s) for s in chosen]
    else:
        try:
            servers = [name for name, srv in (connectors.configured_servers() or {}).items()
                       if srv.get("enabled") and srv.get("transport", "stdio") == "stdio"]
        except Exception:
            servers = []
    # The workspace folder rides along as a built-in server unless its own
    # toggle is off; it is not part of the MCP checklist saved in
    # gateway_servers, so it is appended here at read time.
    if (_gateway_workspace_on(cfg) and _chosen_ws() is not None
            and _GATEWAY_WORKSPACE_SERVER not in servers):
        servers.append(_GATEWAY_WORKSPACE_SERVER)
    if _GATEWAY_WORKSPACE_SERVER in servers and "subagents" not in servers:
        servers.append("subagents")
    return servers


def _gateway_session_key() -> str:
    """Stable, non-secret fingerprint of the live gateway session.

    Stored per chat so a continued Arena session is re-handed the gateway
    block exactly when the tunnel it knows is gone (stopped, expired or a
    fresh app start) — and not on every single message."""
    try:
        mgr = _gateway()
        status = mgr.status(include_pairing=True)
    except Exception:
        return ""
    if status.get("state") != "on" or not status.get("url"):
        return ""
    extra = ""
    if isinstance(mgr, GatewayManager):
        try:
            extra = DESKTOP_CONNECTORS.prompt_status_note(xml_syntax=False)
        except Exception:
            extra = ""
    material = f"{status.get('url')}|{status.get('pairing') or ''}|{extra}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _gateway_preferred_protocol(cfg=None) -> str | None:
    return "http2" if (cfg or load_config()).get("gateway_tunnel_protocol") == "http2" else None


def _gateway_learn_protocol(status) -> None:
    """Persist a working HTTP/2 fallback so the next session skips the
    (on this network, predictably dead) QUIC attempt entirely."""
    try:
        if status.get("state") != "on" or status.get("tunnel_protocol") != "http2":
            return
        cfg = load_config()
        if cfg.get("gateway_tunnel_protocol") != "http2":
            cfg["gateway_tunnel_protocol"] = "http2"
            save_config(cfg)
            LOG.info("gateway: remembered http2 as the working tunnel protocol for this network")
    except Exception:
        LOG.exception("gateway: could not persist tunnel protocol preference")


def _gateway_injection(data, cfg=None, compact: bool = False) -> str:
    """Protocol block for a native agent session (auto mode), or ''.

    Ensures the gateway session is running — starting a fresh tunnel when
    the previous one was stopped or expired (v5.6.1: also on continued
    chats, not only new ones).  ``compact`` asks for the per-turn credential
    card instead of the full manual (see GatewayManager.injection_block)."""
    cfg = cfg or load_config()
    if not _gateway_enabled(cfg) or cfg.get("gateway_auto") is False:
        return ""
    if (data or {}).get("tools") is False:
        LOG.info("gateway: auto-start skipped (Workspace Sync is off for this send)")
        return ""  # Workspace Sync is off in the composer
    servers = _gateway_servers(cfg)
    if not servers and not isinstance(cfg.get("gateway_servers"), list):
        servers = [desktop_connectors.GATEWAY_SERVER_NAME]
    if not servers:
        LOG.info("gateway: auto-start skipped (nothing to expose: no enabled MCP "
                 "server selected and no workspace folder picked)")
        return ""
    mgr = _gateway()
    if mgr.summary()["state"] != "on":
        status = mgr.start(servers, wait_seconds=70,
                           preferred_protocol=_gateway_preferred_protocol(cfg))
        if status.get("state") == "on":
            _gateway_learn_protocol(status)
        else:
            LOG.info("gateway: auto-start did not come up (state=%s, error=%s)",
                     status.get("state"), status.get("error"))
    elif not mgr.local_alive():
        # v6.12.16: liveness WITHOUT a single public request - loopback
        # origin, tunnel process, expiry. The old per-turn public probe
        # declared healthy tunnels dead whenever the local resolver
        # hiccuped, and every such verdict bought a tunnel recreation, i.e.
        # a provisioning request into Cloudflare's rate limit. A dead public
        # edge is now left to the failure-driven recreate below (the agent's
        # own failing call), exactly like the original supervisor design.
        LOG.info("gateway: local liveness failed; recreating")
        mgr.stop("silent death: local gateway not alive")
        status = mgr.start(servers, wait_seconds=70,
                           preferred_protocol=_gateway_preferred_protocol(cfg))
        if status.get("state") == "on":
            _gateway_learn_protocol(status)
        else:
            LOG.info("gateway: recreation did not come up (state=%s, error=%s)",
                     status.get("state"), status.get("error"))
    elif mgr.public_suspect():
        # v6.12.17: an OBSERVED failure flagged the published edge (the
        # agent's own dead call, an unconfirmed start). Spend exactly ONE
        # on-demand probe before the handoff - never a timer probe, and
        # never hand the agent credentials for a suspected-dead tunnel
        # again (that was the "stale gateway data" turn).
        if mgr.probe_public(timeout=6):
            mgr.clear_public_suspect()
            LOG.info("gateway: suspect edge probed ok before handoff (url=%s)",
                     mgr.status().get("url"))
        else:
            LOG.info("gateway: suspect edge confirmed dead on demand; recreating")
            mgr.stop("suspected dead public edge confirmed on demand")
            status = mgr.start(servers, wait_seconds=70,
                               preferred_protocol=_gateway_preferred_protocol(cfg))
            if status.get("state") == "on":
                _gateway_learn_protocol(status)
            else:
                LOG.info("gateway: recreation did not come up (state=%s, error=%s)",
                         status.get("state"), status.get("error"))
    else:
        LOG.info("gateway: local liveness ok before handoff (url=%s)",
                 mgr.status().get("url"))
    block = mgr.injection_block(compact=compact)
    if not block:
        # v6.12.17: the agent must never get a turn with NO gateway word at
        # all while the gateway is enabled - silence made it reuse stale
        # URLs from earlier turns. A down-note travels instead.
        st = mgr.status()
        why = st.get("error") or st.get("state") or "unknown"
        block = ("[Arena Desktop] The local tools gateway is DOWN this turn "
                 f"({why}). Do NOT call any gateway URL from earlier turns - "
                 "they are revoked. The user has been asked to restart it; a "
                 "fresh session block arrives with a later turn.")
    return block


_GATEWAY_FAIL_RE = re.compile(
    r"connection (?:refused|reset|aborted)|econnrefused|econnreset|etimedout|"
    r"socket hang up|failed to fetch|fetch failed|network error|"
    # v6.12.16: the agent's own gateway probe prints "gw=502" style codes
    # (image-108 case): the old patterns missed them and the mid-turn
    # recreate never fired, leaving the agent with a dead address.
    r"gw=50[234]|"
    r"(?:502|503|504)\s+(?:bad gateway|service unavailable|gateway time-?out)|"
    r"tunnel (?:is )?(?:down|unavailable|closed|not running|gone)|"
    r"pairing (?:expired|rejected|invalid|unknown)|"
    r"(?:401|403)\s+unauthorized|unauthorized|forbidden|"
    r"gateway (?:session )?(?:expired|gone|not running|unreachable)", re.I)


def _gateway_recreate_async(reason: str) -> None:
    """Stop and restart the gateway in the background (v6.12.10).

    Fired when a live turn shows the agent hitting a dead gateway: the
    current turn keeps streaming while the session is rebuilt, so the NEXT
    turn's prefix carries fresh url + pairing from the recreated session.
    """
    def _work():
        try:
            cfg = load_config()
            mgr = _gateway()
            mgr.stop(f"recreated: {reason}")
            servers = _gateway_servers(cfg)
            if not servers and not isinstance(cfg.get("gateway_servers"), list):
                servers = [desktop_connectors.GATEWAY_SERVER_NAME]
            status = mgr.start(servers, wait_seconds=70,
                               preferred_protocol=_gateway_preferred_protocol(cfg))
            if status.get("state") == "on":
                _gateway_learn_protocol(status)
            LOG.info("gateway: recreated (%s); new state=%s", reason, status.get("state"))
        except Exception:
            LOG.exception("gateway: mid-turn recreation failed")

    threading.Thread(target=_work, daemon=True).start()


_AUTO_RETRY_CODES = {"network", "server", "model", "stalled", "empty"}
_CONTINUE_PROMPT = ("[Arena Desktop] Your previous reply was interrupted mid-stream. "
                    "Continue exactly from where it stopped. Do not repeat anything "
                    "you already wrote and do not restart the answer.")


def _turn_auto(client, content, conv):
    """_turn with automatic continuation (v5.1).

    If the model call dies (network/5xx, stream stall, lane error or an
    empty reply), the task no longer ends: the call is retried up to 2
    more times. A prose partial is kept and the model is asked to
    continue it; a partial containing tool calls is discarded and the
    same content is resent. Errors of failed attempts are held back and
    only surfaced when no attempts remain. Dual (Battle/Side by Side)
    turns only retry when nothing was produced at all, so a surviving
    lane is never re-rolled.
    """
    dual = conv.get("mode") in ("battle", "side-by-side")
    attempts_left = 2 if _auto_continue_on() else 0
    accumulated = {"a": "", "b": ""}
    send_content = content
    attempt_no = 0
    failed_over = False

    def merged(o):
        if o is None:
            return None
        return {"a": accumulated["a"] + (o.get("a") or ""),
                "b": accumulated["b"] + (o.get("b") or "")}

    while True:
        attempt_no += 1
        held = []  # (raw SSE, payload) errors / stall notice of this attempt
        saw_stall = False
        saw_artifact = False
        out = None
        gen = _turn(client, send_content, conv)
        while True:
            try:
                item = next(gen)
            except StopIteration as stop:
                out = stop.value
                break
            payload = _sse_payload(item) or {}
            ptype = payload.get("type")
            if ptype == "error":
                held.append((item, payload))
                continue
            if ptype == "notice" and "stopped sending data" in str(payload.get("text") or ""):
                saw_stall = True
                held.append((item, payload))
                continue
            if ptype in ("media", "preview", "webdev", "files_written", "files"):
                saw_artifact = True
            yield item

        failed = False
        fail_err = None
        if out is None:
            failed = True
            errs = [p for _i, p in held if p.get("type") == "error"]
            fail_err = errs[-1] if errs else {"code": "http", "retry": False}
        else:
            empty = (not (out.get("a") or "").strip() and not (out.get("b") or "").strip()
                     and not saw_artifact and not conv.get("media_saved"))
            lane_errs = [p for _i, p in held if p.get("type") == "error"]
            if dual:
                if empty:
                    failed = True
                    fail_err = lane_errs[-1] if lane_errs else {"code": "empty", "retry": True}
            elif saw_stall:
                failed, fail_err = True, {"code": "stalled", "retry": True}
            elif lane_errs and empty:
                failed, fail_err = True, lane_errs[-1]
            elif empty and conv.get("modality") in ("chat", "search"):
                failed, fail_err = True, {"code": "empty", "retry": True}

        if not failed:
            for raw_item, payload in held:
                if payload.get("type") == "error":
                    yield raw_item
            return merged(out)

        code = str((fail_err or {}).get("code") or "")
        try:
            wait = float((fail_err or {}).get("wait") or 0)
        except (TypeError, ValueError):
            wait = 0
        # With pacing on, the resend queues precisely until Arena's reset,
        # so a longer rate-limit window is worth auto-continuing; without
        # pacing only short windows are (immediate retries would just 429).
        rl_window = 95 if _pacing_params()["enabled"] else 20
        retryable = code in _AUTO_RETRY_CODES or (code == "rate_limit" and 0 < wait <= rl_window)
        if attempts_left <= 0 or not retryable or _stopped():
            # Daily-scale limit + opt-in account failover (v5.1.5): switch
            # to another saved account and continue in a digest-seeded
            # fresh session instead of dying here. Once per turn.
            target = None
            if (code == "rate_limit" and wait >= 600 and not failed_over
                    and not _stopped() and _account_failover_on()):
                target = _failover_target()
            if target is None:
                for raw_item, _p in held:
                    yield raw_item
                return merged(out)
            label = target.get("email") or target.get("name") or "another account"
            yield _sse({"type": "notice",
                        "text": f"Daily limit reached on this account — switching to {label} and continuing in a fresh session…"})
            if not _activate_failover(target):
                for raw_item, _p in held:
                    yield raw_item
                return merged(out)
            failed_over = True
            _tl.error = None
            client = get_client()
            conv.update(new=True, eval_id=None)
            yield _sse({"type": "account_switched", "email": label})
            yield _sse({"type": "auto_retry", "attempt": attempt_no, "max": 2,
                        "code": "account_switch",
                        "dropped": {"a": len((out or {}).get("a") or ""),
                                    "b": len((out or {}).get("b") or "")}})
            accumulated = {"a": "", "b": ""}
            send_content = _failover_seed(conv, content)
            continue

        attempts_left -= 1
        _tl.error = None  # the held whole-turn error is not final
        partial_a = (out or {}).get("a") or ""
        partial_b = (out or {}).get("b") or ""
        partial = partial_a + partial_b
        dropped = {"a": 0, "b": 0}
        if (partial.strip() and not dual and out is not None
                and "<tool" not in partial and "<invoke" not in partial):
            accumulated["a"] += partial_a
            accumulated["b"] += partial_b
            send_content = _CONTINUE_PROMPT
        else:
            dropped = {"a": len(partial_a), "b": len(partial_b)}
            send_content = content
        yield _sse({"type": "auto_retry", "attempt": attempt_no, "max": 2,
                    "code": code, "dropped": dropped})
        backoff = int(wait) if code == "rate_limit" and wait else 2
        yield from _wait_for(lambda: False, max(1, min(backoff, 20)))
        if _stopped():
            return merged(out)


def _native_connected_slugs():
    try:
        items, error, _ = _fetch_arena_connectors()
    except Exception:
        return []
    if error or not items:
        return []
    try:
        off = {str(slug) for slug in (load_config().get("arena_connectors_off") or [])}
    except Exception:
        off = set()
    return [item["slug"] for item in items
            if item.get("connected") and item.get("slug") and item["slug"] not in off]


_NATIVE_OUT_OVERRIDE: dict = {}  # trigger address -> the .out url this build serves


def _native_out_url(address) -> str:
    """The reader URL for a session: probed override first, the event feed second."""
    key = str(address)
    return _NATIVE_OUT_OVERRIDE.get(key) or native_agent.chat_events_url(contracts.ORIGIN, key)


def _native_probe_out(client, address, pat):
    """Find which .out URL this Arena build answers; remember the winner.

    Append keeps working across releases while the session reader URL has
    drifted before, so a 404 on .out is settled by a short probe instead of
    a user-facing error.
    """
    key = str(address)
    for url in native_agent.out_url_candidates(contracts.ORIGIN, key):
        if _NATIVE_OUT_OVERRIDE.get(key) == url:
            continue
        try:
            probe = requests.get(url, headers=_native_headers(
                client, native_agent.stream_headers(pat, None)), stream=True, timeout=(10, 12))
        except requests.RequestException as e:
            LOG.info("native probe: %s -> error %s", url, e)
            continue
        code = probe.status_code
        try:
            head = " ".join((probe.text or "").split())[:120]
        except Exception:
            head = ""
        probe.close()
        LOG.info("native probe: %s -> HTTP %s %s", url, code, head)
        if code == 200:
            _NATIVE_OUT_OVERRIDE[key] = url
            LOG.info("native probe: using %s for this session", url)
            return url
    return None


def _native_coords(session_id, timeout=35):
    """Authoritative session coordinates from the chat snapshot.

    The website resumes an agent chat by loading ``GET /api/chat/:id`` and
    reading the bootstrap it returns (trigger address + public access
    token). That snapshot is therefore the source of truth when the create
    reply was cut short or its token has rotated.
    """
    data, error, status = _arena_get_json(
        contracts.PATHS["chat_session"].format(session_id=urllib.parse.quote(str(session_id))),
        timeout=timeout)
    if error or not isinstance(data, (dict, list)):
        return None, None, error or f"HTTP {status}"
    address, pat = native_agent.coordinates(data)
    LOG.info("native coords: %s -> address=%s pat=%s",
             session_id, "yes" if address else "no", "yes" if pat else "no")
    return address, pat, None


def _native_start_session(session_id, timezone):
    """Start (or reopen) the agent session: POST /api/chat/:id/session.

    Arena replaced the old ``trigger-session``/``trigger-token`` pair with a
    single route. It returns no token: the website's own transport now shows
    a placeholder access token and lets Arena's proxy attach the real one, so
    every request carries the account cookies only.
    """
    data, error, status = _arena_post_json(
        native_agent.chat_session_path(session_id),
        {"timezone": timezone or native_agent.DEFAULT_TIMEZONE},
        timeout=45)
    if error:
        LOG.info("native session: start failed for %s (HTTP %s): %s",
                 session_id, status, error)
        return False, error
    LOG.info("native session: started %s (HTTP %s)", session_id, status)
    return True, None


def _native_headers(client, base):
    headers = dict(base)
    if client.cookie_str:
        headers["Cookie"] = client.cookie_str
    headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
    return headers


def _native_append(client, trigger_address, pat, payload, part_id=None):
    """Append one input record to the agent session. Returns (seq|None, http_status).

    ``X-Part-Id`` is the append's identity: a retry must carry the same one,
    otherwise Arena reads it as a second message.
    """
    headers = native_agent.append_headers(pat)
    if part_id:
        headers["X-Part-Id"] = part_id
    try:
        resp = requests.post(
            native_agent.chat_input_url(contracts.ORIGIN, trigger_address),
            headers=_native_headers(client, headers),
            json=payload, timeout=30)
    except requests.RequestException:
        return None, 0
    if resp.status_code != 200:
        try:
            head = " ".join((resp.text or "").split())[:600]
        except Exception:
            head = ""
        LOG.info("native append: HTTP %s for %s %s", resp.status_code,
                 native_agent.chat_input_url(contracts.ORIGIN, trigger_address), head)
        try:
            # Which parts went out (text/file/tool-results) and what the file
            # parts looked like — Arena answers "User message is invalid"
            # without naming the field, so the log has to.
            message = ((payload.get("payload") or {}).get("message") or {})
            parts = message.get("parts") or []
            LOG.info("native append: sent part types=%s files=%s payload_keys=%s",
                     [p.get("type") for p in parts if isinstance(p, dict)],
                     _wire_files_summary([p for p in parts
                                          if isinstance(p, dict) and p.get("type") == "file"]),
                     sorted((payload.get("payload") or {}).keys()))
        except Exception:
            LOG.exception("native append: could not describe the rejected payload")
        return None, resp.status_code
    try:
        data = resp.json()
    except ValueError:
        return None, 200
    seq = data.get("seq") if isinstance(data, dict) else None
    return (seq if isinstance(seq, int) else None), 200


def _native_create_session(message, timezone, connectors, files=None, message_id=None):
    """Create the Arena agentic session with a direct API call (like Direct sends).

    Generator: may yield challenge events. Returns (bootstrap|None, error|None).

    The website attaches a ``cx`` client-interaction blob to this request.
    We never synthesize it: ``ENGINE.native_preflight`` asks the page's own
    client-interaction module to compute a genuine one for this submission
    (the same ``a(k())`` pair the site's evaluation submit runs, labelled
    "programmatic" by the site itself).  Creation tries the cx-bearing
    variants first when a blob is available, then cx-less ones, advancing
    only on HTTP 400; every attempt is logged with the response head.
    """
    if not ENGINE.wait_ready(30):
        return None, "arena.ai window is still loading"
    pre = ENGINE.native_preflight(native_agent.RECAPTCHA_V3_ACTION)
    cx = pre.get("cx")
    LOG.info("native create preflight: token_len=%s cx=%s",
             pre.get("token_len"), "genuine" if cx else "unavailable")
    if files:
        LOG.info("native create: attachments on the wire %s", _wire_files_summary(files))
    LOG.info("native create: userMessage parts=%s text_len=%s",
             [sorted(p.keys()) if isinstance(p, dict) else type(p).__name__
              for p in (native_agent.user_message(message, files=files).get("parts") or [])],
             len(message or ""))
    variants = []
    if cx:
        variants += [("genuine-cx+connectors", cx, True), ("genuine-cx", cx, False)]
    variants += [("no-cx+connectors", None, True), ("no-cx", None, False)]
    attempt_headers = {"X-Agent-Browser-Attempt-Id": native_agent.new_uuid()}
    last_error = None
    checks_used = 0  # human checks shown across all variants (keep it humane)
    for label, cx_value, with_connectors in variants:
        v2_token = None
        rounds = 0
        while True:
            body = native_agent.build_create_body(
                message, timezone, connectors if with_connectors else None,
                v2_token=v2_token, cx=cx_value, files=files, message_id=message_id)
            v2_token = None
            if not ENGINE.wait_ready(30):
                return None, "arena.ai window is still loading"
            r = ENGINE.request(contracts.PATHS["create_chat"], body=body, method="POST",
                               timeout=120, v3_action=native_agent.RECAPTCHA_V3_ACTION,
                               headers=attempt_headers)
            text = r.text
            LOG.info("native create [%s]: HTTP %s %s", label, r.status_code,
                     " ".join((text or "").split())[:600])
            if r.status_code != 200 and files:
                LOG.info("native create [%s]: rejected parts=%s files=%s",
                         label,
                         [sorted(p.keys()) if isinstance(p, dict) else type(p).__name__
                          for p in (body.get("message") or {}).get("parts") or []],
                         _wire_files_summary(files))
            if r.status_code == 200:
                try:
                    payload = json.loads(text)
                except ValueError:
                    return None, "arena.ai returned an unexpected create-chat reply"
                boot = native_agent.parse_bootstrap(payload)
                if not boot["session_id"]:
                    return None, "arena.ai did not return an agent session id"
                boot_block = payload.get("bootstrap") if isinstance(payload.get("bootstrap"), dict) else {}
                LOG.info("native create [%s]: session %s bootstrap_keys=%s pat=%s",
                         label, boot["session_id"], sorted(boot_block.keys()),
                         "yes" if boot["pat"] else "no")
                if not boot["pat"]:
                    # Older/updated servers may drop publicAccessToken from the
                    # create reply; the chat snapshot carries it instead.
                    address, pat, _err = _native_coords(boot["session_id"])
                    if pat:
                        boot["pat"] = pat
                    if address and not boot["trigger_address"]:
                        boot["trigger_address"] = address
                return boot, None
            err = contracts.classify_error(r.status_code, text if r.status_code else (r.error or ""),
                                           headers=getattr(r, "headers", None))
            if r.status_code == 0 and ENGINE.challenge == "cloudflare":
                err["code"] = "cloudflare"
            last_error = err.get("message") or f"HTTP {r.status_code}"
            rounds += 1
            if rounds > 2:
                break
            if err["code"] in ("challenge", "forbidden") and checks_used < 2:
                checks_used += 1
                ENGINE.request_human_check()
                yield _sse({"type": "challenge", "kind": "recaptcha",
                            "message": "arena.ai wants a quick human check. Tick the box in the "
                                       "arena.ai window; your message is resent right after."})
                token = yield from _wait_for(
                    lambda: ENGINE.take_v2_token() or (ENGINE.challenge != "recaptcha" and "closed"), 300)
                if token == "closed":
                    token = ENGINE.take_v2_token()
                if not token:
                    ENGINE.cancel_check()
                    return None, "The human check was not finished, so nothing was sent."
                yield _sse({"type": "challenge_done"})
                v2_token = token
                continue
            if err["code"] == "cloudflare":
                if ENGINE.ready():
                    ENGINE.show_cloudflare()
                yield _sse({"type": "challenge", "kind": "cloudflare",
                            "message": "arena.ai is showing a Cloudflare check. Finish it in the arena.ai window."})
                if not (yield from _wait_for(ENGINE.ready, 300)):
                    return None, "The Cloudflare check was not finished."
                yield _sse({"type": "challenge_done"})
                continue
            break  # validation/auth/rate-limit: try the next body variant
    return None, last_error or "arena.ai kept refusing the agent session"


def _native_cursor_max(local, remote):
    """The later of two .out stream cursors; never moves consumption back.

    The locally saved cursor points at the last record actually consumed
    (the previous turn's turn-complete record included), while the session
    snapshot's ``lastEventId`` can sit a few records earlier. Blindly
    adopting the snapshot value replays that stale tail into the next turn,
    whose first records then contain the OLD turn-complete — the v5.6.0
    "continued chat finishes instantly empty" bug. Trigger stream ids are
    time-ordered tokens, so same-shape ids compare lexicographically;
    numeric ids compare numerically. Incomparable shapes keep the local
    cursor, which reflects real consumption."""
    if not local:
        return remote
    if not remote or str(remote) == str(local):
        return local
    a, b = str(local), str(remote)
    if a.isdigit() and b.isdigit():
        return a if int(a) >= int(b) else b
    if len(a) == len(b):
        return max(a, b)
    return local


def _native_refresh_cursor(session_id):
    """Authoritative .out cursor from Arena's session snapshot.

    The website resumes a session exactly this way: GET /api/chat/{id}
    returns {messages, lastEventId, ...}.  Using the server cursor avoids
    both replaying the backlog and draining it record by record (draining
    an idle long-poll subscription is what made old chats look frozen).
    Best-effort: returns None on any problem.
    """
    data, error, _ = _arena_get_json(
        contracts.PATHS["chat_session"].format(
            session_id=urllib.parse.quote(str(session_id))), timeout=20)
    if error or not isinstance(data, dict):
        return None
    return history_sync.agentic_last_event_id(data)


def _iter_records_idle(resp, idle_seconds, should_stop=None):
    """Yield stream records, ending the cycle after `idle_seconds` of
    silence (or at once when should_stop() fires).

    The realtime endpoint may hold a caught-up subscription open with
    keepalives; a plain iter_lines loop would block the whole subscribe
    cycle — and the Stop button — on it.  Reading in a daemon thread lets
    the caller enforce an idle bound and react to Stop within a second.
    """
    q: "queue.Queue" = queue.Queue()

    def reader():
        try:
            for record in native_agent.iter_sse_records(resp.iter_lines(decode_unicode=True)):
                q.put(record)
        except Exception:
            pass
        q.put(None)

    threading.Thread(target=reader, daemon=True).start()
    idle = 0.0
    while True:
        if should_stop is not None and should_stop():
            return
        try:
            item = q.get(timeout=1.0)
        except queue.Empty:
            idle += 1.0
            if idle >= idle_seconds:
                return
            continue
        if item is None:
            return
        idle = 0.0
        yield item


def _native_ask_user_hitl(pending: dict):
    """Ask Arena Agent's structured questions in the desktop UI.

    Yields SSE lines and returns ``(output, display)``.  ``output`` is the
    exact object Arena expects in a data-tool-results part; ``None`` means
    the user stopped the turn, so the caller must not append anything.
    """
    chat_id = getattr(_tl, "chat_id", None) or pending.get("chat_id")
    entry = pending.get("entry") if isinstance(pending.get("entry"), dict) else {}
    questions = native_agent.ask_user_questions(pending.get("input"))
    if not questions:
        entry.update({"ok": True, "status": "skipped",
                      "question": "", "answer": "Skipped"})
        yield _sse({"type": "notice", "model": "a",
                    "text": "Arena Agent asked a question in a format Arena Desktop could not read; it was skipped."})
        return {"skipped": True, "answers": []}, {"skipped": True, "questions": []}

    entry.update({
        "tool": "ask_user",
        "summary": "Question: " + (" ".join(questions[0]["question"].split())[:120] or "…"),
        "status": "waiting",
        "questions": questions,
        "answers": [],
    })
    answers = []
    display_answers = []
    for question in questions:
        display_options = []
        by_display = {}
        for option in question["options"]:
            label = option["label"]
            if option.get("description"):
                label = f"{label} — {option['description']}"
            display_options.append(label)
            by_display[label] = option
            by_display[option["label"]] = option
        qid = generate_uuidv7()
        custom = bool(question.get("allowCustomResponse", True))
        with _questions_lock:
            _QUESTIONS[qid] = {
                "id": qid, "chat_id": chat_id, "kind": "question",
                "question": question["question"], "options": display_options,
                "custom": custom, "lane": "a", "subagent": None,
                "answer": None,
            }
        yield _sse({"type": "question", "id": qid, "lane": "a", "model": "a",
                    "kind": "question", "question": question["question"],
                    "options": display_options, "custom": custom,
                    "chat_id": chat_id, "subagent": None})
        _notify("Arena Desktop", "Arena Agent is waiting for your answer.", "question")
        answer_text = yield from _wait_for(
            lambda qid=qid: _question_answer(qid), QUESTION_TIMEOUT)
        with _questions_lock:
            _QUESTIONS.pop(qid, None)
        yield _sse({"type": "question_done", "id": qid, "lane": "a",
                    "answer": answer_text or ""})
        if _stopped():
            entry.update({"ok": False, "status": "cancelled",
                          "question": question["question"],
                          "options": display_options, "answer": ""})
            return None, {"cancelled": True, "questions": questions,
                          "answers": display_answers}
        if not answer_text:
            entry.update({"ok": True, "status": "skipped",
                          "question": "\n\n".join(q["question"] for q in questions),
                          "options": display_options, "answer": "Skipped",
                          "answers": display_answers})
            return {"skipped": True, "answers": []}, {
                "skipped": True, "questions": questions, "answers": display_answers}
        selected = by_display.get(str(answer_text))
        if selected:
            answers.append({
                "questionId": question["id"],
                "selectedOptionId": selected["id"],
                "customResponse": None,
            })
            display_answers.append(selected["label"])
        else:
            clean = str(answer_text).strip()[:2000]
            answers.append({
                "questionId": question["id"],
                "selectedOptionId": None,
                "customResponse": clean,
            })
            display_answers.append(clean)

    entry.update({
        "question": "\n\n".join(q["question"] for q in questions),
        "options": [option["label"] for q in questions for option in q["options"]],
        "answer": "\n".join(display_answers),
        "answers": answers,
        "status": "waiting",
        "ok": True,
    })
    return {"skipped": False, "answers": answers}, {
        "skipped": False, "questions": questions, "answers": display_answers}


def _native_media_choice_hitl(pending: dict):
    """Show native image/voice candidates and wait for one choice.

    Returns ``(server_output, public_choice)``.  A timeout follows Arena's
    own no-choice path: the first candidate is reported with
    ``selection_method: \"skip\"`` rather than leaving the durable session
    waiting forever.  Stop returns ``(None, public_choice)``.
    """
    chat_id = getattr(_tl, "chat_id", None) or pending.get("chat_id")
    entry = pending.get("entry") if isinstance(pending.get("entry"), dict) else {}
    tool = native_agent.normalize_tool_name(
        pending.get("tool") or entry.get("tool") or "generate_image")
    if tool not in ("generate_image", "add_voice"):
        tool = "generate_image"
    noun = "voice" if tool == "add_voice" else "image"
    choice = native_agent.media_choice_from_output(
        pending.get("output"), pending.get("input"), tool=tool)
    if not choice:
        entry.update({"ok": False, "status": "error"})
        yield _sse({"type": "notice", "model": "a",
                    "text": f"Arena Agent generated {noun} candidates in a format Arena Desktop could not read."})
        return None, {}
    choice_id = generate_uuidv7()
    public = _public_media_choice(
        choice, choice_id=choice_id,
        tool_call_id=pending.get("tool_call_id"), chat_id=chat_id)
    public["status"] = "awaiting_user_response"
    public["selected_index"] = None
    public["selection_method"] = ""
    summary_detail = public.get("text") if tool == "add_voice" else public.get("prompt")
    if summary_detail:
        summary_detail = str(summary_detail)[:160]
    entry.update({
        "tool": tool,
        "summary": native_agent.tool_display_name(tool) + (f": {summary_detail}" if summary_detail else ""),
        "status": "waiting",
        "ok": True,
        "media_choice": public,
    })
    with _media_choices_lock:
        _MEDIA_CHOICES[choice_id] = {
            "id": choice_id, "chat_id": chat_id, "tool": tool,
            "tool_call_id": pending.get("tool_call_id"),
            "media_choice": copy.deepcopy(public), "answer": None,
        }
    yield _sse({"type": "media_choice", "id": choice_id, "model": "a",
                "lane": "a", "chat_id": chat_id, "tool": tool,
                "tool_call_id": pending.get("tool_call_id"),
                "media_choice": copy.deepcopy(public)})
    _notify("Arena Desktop", f"Arena Agent is waiting for you to choose a {noun}.", "question")
    answer = yield from _wait_for(
        lambda choice_id=choice_id: _media_choice_answer(choice_id), QUESTION_TIMEOUT)
    with _media_choices_lock:
        _MEDIA_CHOICES.pop(choice_id, None)
    candidate_indexes = [item.get("index") for item in public.get("candidates") or []
                         if isinstance(item, dict)]
    if _stopped():
        public["status"] = "cancelled"
        entry.update({"ok": False, "status": "cancelled", "media_choice": public})
        yield _sse({"type": "media_choice_done", "id": choice_id, "model": "a",
                    "tool_call_id": pending.get("tool_call_id"),
                    "media_choice": copy.deepcopy(public)})
        return None, public
    if not answer:
        selected_index = candidate_indexes[0] if candidate_indexes else 0
        selection_method = "skip"
    else:
        selected_index = answer.get("selected_index")
        if selected_index not in candidate_indexes:
            selected_index = candidate_indexes[0] if candidate_indexes else 0
            selection_method = "skip"
        else:
            selection_method = "skip" if answer.get("selection_method") == "skip" else "user"
    public.update({
        "status": "completed",
        "selected_index": selected_index,
        "selection_method": selection_method,
    })
    if tool == "add_voice" and answer:
        for key in ("play_counts", "listen_seconds", "voice_id"):
            if answer.get(key) not in (None, ""):
                public[key] = copy.deepcopy(answer[key])
    entry.update({"media_choice": public, "status": "waiting", "ok": True})
    server_candidates = []
    for candidate in choice.get("candidates") or []:
        clean = {"index": candidate.get("index", 0)}
        if candidate.get("hash"):
            clean["hash"] = candidate["hash"]
        server_candidates.append(clean)
    server_output = {
        "status": "completed",
        "candidates": server_candidates,
        "selected_index": selected_index,
        "selection_method": selection_method,
    }
    if tool == "generate_image":
        server_output["file_path"] = choice.get("file_path") or ""
        if choice.get("attribution"):
            server_output["attribution"] = choice["attribution"]
    else:
        voice_id = (answer or {}).get("voice_id") or choice.get("voice_id")
        if voice_id:
            server_output["voice_id"] = voice_id
            public["voice_id"] = voice_id
        if answer:
            for key in ("play_counts", "listen_seconds"):
                if isinstance(answer.get(key), list):
                    server_output[key] = copy.deepcopy(answer[key])
    return server_output, public


# Backwards-compatible alias for older imports/tests.
_native_image_choice_hitl = _native_media_choice_hitl


def _native_apply_media_reveal(result: dict, event: dict) -> Optional[dict]:
    """Persist a model reveal onto the matching generate_image tool entry."""
    attribution = event.get("attribution") or []
    if not attribution:
        return None
    tools = result.get("tools") if isinstance(result, dict) else []
    wanted = str(event.get("tool_call_id") or "")
    wanted_node = str(event.get("request_node_id") or "")
    matched = None
    last = None
    unrevealed = None
    for entry in tools or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("media_choice"), dict):
            continue
        if entry["media_choice"].get("kind") == "voice" or entry.get("tool") == "add_voice":
            continue
        choice = entry["media_choice"]
        last = entry
        if unrevealed is None and not (choice.get("attribution") or []):
            unrevealed = entry
        node_ids = {str(choice.get("request_node_id") or ""),
                    str(entry.get("request_node_id") or "")}
        if wanted and str(choice.get("tool_call_id") or "") == wanted:
            matched = entry
            break
        if wanted_node and wanted_node in node_ids:
            matched = entry
            break
    fallback = matched or unrevealed or last
    if fallback is None:
        return None
    return _apply_media_attribution(fallback["media_choice"], attribution)


def _native_drain_cursor(client, session_id, trigger_address, pat, timezone, max_cycles=3):
    """Advance past the backlog of an imported session's .out stream.

    Returns (last_event_id, pat). Subscribes without a cursor and discards
    records until a cycle brings nothing new, so the next turn streams only
    fresh output. Best-effort: any failure simply returns what was
    collected — a partly replayed backlog is annoying, a blocked chat
    would be worse.
    """
    cursor = None
    for _ in range(max_cycles):
        headers = native_agent.stream_headers(pat, cursor)
        headers["Timeout-Seconds"] = "20"  # draining must stay quick
        try:
            resp = requests.get(
                _native_out_url(trigger_address),
                headers=_native_headers(client, headers),
                stream=True, timeout=(15, 60))
        except requests.RequestException:
            break
        if resp.status_code in (401, 403):
            resp.close()
            ok, _err = _native_start_session(session_id, timezone)
            if not ok:
                break
            continue
        if resp.status_code != 200:
            resp.close()
            break
        got = False
        try:
            for record in _iter_records_idle(resp, 15, _stopped):
                got = True
                if record.get("id"):
                    cursor = record["id"]
                new_pat = native_agent.refreshed_pat(record)
                if new_pat:
                    pat = new_pat
        except requests.RequestException:
            pass
        finally:
            resp.close()
        if not got:
            break  # an empty cycle means we are at the stream head
    return cursor, pat


# ---------- Agent notifications (v6.12) ----------
# A per-chat inbox of things the agent should learn about as soon as it is
# free: background processes finishing, notes the person typed while the
# agent was still thinking. The UI drains the inbox into ONE consolidated
# turn, and equal events inside a minute collapse into a counter, so the
# agent is notified promptly but never flooded.

_NOTIFY_INBOX: Dict[str, list] = {}
_NOTIFY_LOCK = threading.Lock()
_NOTIFY_CAP = 8

# v6.12.8: chats whose native Arena turn is live RIGHT NOW, with the session
# coordinates a mid-turn note needs.  A note appended into a running session
# reaches the working agent between its steps - that is the delivery the
# inbox queue was never meant to replace.
_NATIVE_LIVE: Dict[str, dict] = {}
_NATIVE_LIVE_LOCK = threading.Lock()


def _native_live_register(chat_id: str, native: dict) -> None:
    sid = str((native or {}).get("session_id") or "")
    addr = str((native or {}).get("trigger_address") or "")
    if not sid or not addr:
        return
    with _NATIVE_LIVE_LOCK:
        _NATIVE_LIVE[str(chat_id)] = {"session_id": sid, "trigger_address": addr,
                                      "at": time.time()}


def _native_live_unregister(chat_id: str) -> None:
    with _NATIVE_LIVE_LOCK:
        _NATIVE_LIVE.pop(str(chat_id), None)


def notify_push(chat_id: str, kind: str, text: str) -> int:
    """Queue one notification; returns the inbox length. Coalesces repeats."""
    text = (text or "").strip()
    if not chat_id or not text:
        return 0
    now = time.time()
    with _NOTIFY_LOCK:
        box = _NOTIFY_INBOX.setdefault(str(chat_id), [])
        if (box and box[-1].get("kind") == kind and box[-1].get("text") == text
                and now - box[-1].get("ts", 0) < 60):
            box[-1]["count"] = box[-1].get("count", 1) + 1
            box[-1]["ts"] = now
        else:
            box.append({"kind": kind, "text": text, "ts": now, "count": 1})
        while len(box) > _NOTIFY_CAP:
            for i, item in enumerate(box):
                if item.get("kind") != "user":
                    del box[i]
                    break
            else:
                del box[0]
        return len(box)


def notify_items(chat_id: str) -> list:
    with _NOTIFY_LOCK:
        return [dict(item) for item in _NOTIFY_INBOX.get(str(chat_id), [])]


def notify_drain(chat_id: str) -> str:
    """Take the whole inbox as one consolidated agent message (or '')."""
    with _NOTIFY_LOCK:
        box = _NOTIFY_INBOX.pop(str(chat_id), [])
    if not box:
        return ""
    lines = []
    for item in box:
        count = int(item.get("count", 1) or 1)
        suffix = f" (x{count})" if count > 1 else ""
        label = "note from the user" if item.get("kind") == "user" else "event"
        lines.append(f"- {label}: {item.get('text')}{suffix}")
    return ("[Arena Desktop notify] While your previous turn was running:\n"
            + "\n".join(lines)
            + "\nAddress these before continuing the previous task. "
              "If a note changes the task, follow the newest instruction.")


def _native_live_steer(chat_id: str, text: str):
    """Append the user's note straight into the running native turn.

    Returns the append HTTP status, or None when no native turn of this
    chat is live.  The Arena agent runtime re-reads its session between
    steps, so the appended user record steers the working agent at once -
    no queue, no waiting for the round to end.
    """
    with _NATIVE_LIVE_LOCK:
        live = dict(_NATIVE_LIVE.get(str(chat_id)) or {})
    if not live.get("session_id") or not live.get("trigger_address"):
        return None
    client = get_client()
    pre = {}
    if _engine_on():
        try:
            pre = ENGINE.native_preflight(native_agent.RECAPTCHA_V3_ACTION) or {}
        except Exception:
            LOG.exception("live steer preflight failed")
    payload = native_agent.build_append_body(
        text, live["trigger_address"], None, None, cx=pre.get("cx"))
    try:
        _, status = _native_append(client, live["trigger_address"], None,
                                   payload, part_id=native_agent.new_uuid())
    except Exception:
        LOG.exception("live steer append failed")
        return 0
    return status


@app.route("/api/chats/<chat_id>/notify", methods=["GET", "POST"])
def api_chat_notify(chat_id):
    if not _validate_chat_id(chat_id):
        return jsonify({"error": "Bad chat id"}), 400
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        text = str(data.get("text") or "").strip()
        if not text:
            return jsonify({"error": "Empty notification"}), 400
        status = _native_live_steer(chat_id, text)
        if status == 200:
            LOG.info("notify: note delivered LIVE into the running turn of %s",
                     str(chat_id)[:8])
            return jsonify({"ok": True, "delivered": "live", "count": 0,
                            "items": notify_items(chat_id)})
        if status is not None:
            LOG.info("notify: live steer append HTTP %s - inbox fallback", status)
        return jsonify({"ok": True, "count": notify_push(chat_id, "user", text),
                        "items": notify_items(chat_id)})
    return jsonify({"ok": True, "items": notify_items(chat_id)})


@app.route("/api/chats/<chat_id>/notify/drain", methods=["POST"])
def api_chat_notify_drain(chat_id):
    if not _validate_chat_id(chat_id):
        return jsonify({"error": "Bad chat id"}), 400
    return jsonify({"ok": True, "message": notify_drain(chat_id)})


# ---------- Background workspace processes (v6.12) ----------
_BG_PROCS: Dict[int, dict] = {}
_BG_LOCK = threading.Lock()
_GATEWAY_CHAT: Dict[str, str] = {}   # gateway session key -> chat id
_LAST_NATIVE_CHAT: list = []


def _bg_chat_id() -> str:
    key = ""
    try:
        key = _gateway_session_key()
    except Exception:
        key = ""
    chat = _GATEWAY_CHAT.get(key or "", "")
    if not chat:
        chat = getattr(_tl, "chat_id", None) or ""
    if not chat and _LAST_NATIVE_CHAT:
        chat = _LAST_NATIVE_CHAT[-1]
    return str(chat or "")


def _bg_run(chat_id: str, cmd: str, cwd) -> str:
    """Start a detached workspace command; the chat is notified on exit."""
    cwd = Path(cwd)
    cwd.mkdir(parents=True, exist_ok=True)
    log_path = Path(tempfile.gettempdir()) / f"arena-bg-{uuid.uuid4().hex[:8]}.log"
    fh = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(cmd, shell=True, cwd=str(cwd), stdout=fh,
                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    agent.register_shell_proc(proc, str(chat_id))
    started = time.time()
    with _BG_LOCK:
        _BG_PROCS[proc.pid] = {"chat_id": chat_id, "cmd": cmd, "log": str(log_path)}
    LOG.info("bg proc: pid %s started for chat %s: %s", proc.pid, chat_id, cmd[:120])

    def _watch():
        code = proc.wait()
        agent.unregister_shell_proc(proc)
        try:
            fh.close()
        except Exception:
            pass
        tail = ""
        try:
            text = log_path.read_text("utf-8", "replace")[-1200:]
            if text.strip():
                tail = "\nOutput tail:\n" + text
        except Exception:
            pass
        try:
            log_path.unlink(missing_ok=True)
        except Exception:
            pass
        with _BG_LOCK:
            _BG_PROCS.pop(proc.pid, None)
        LOG.info("bg proc: pid %s exited (%s)", proc.pid, code)
        notify_push(chat_id, "process",
                    f"Background command finished (exit {code}, "
                    f"{int(time.time() - started)}s): {cmd[:120]}{tail}")

    threading.Thread(target=_watch, daemon=True).start()
    return (f"Started in background (pid {proc.pid}). This chat receives a "
            f"notification when the process exits - continue with other work "
            f"meanwhile instead of waiting.")


def _native_agent_run(client, message: str, existing: dict, timezone, result=None, files=None,
                      user_message_id=None):
    """Run one native Arena Agent turn. Yields SSE events; returns a result dict.

    The PAT lives only in memory; the persisted state is
    {backend, session_id, trigger_address, last_event_id, needs_drain}.

    ``result`` may be supplied by the caller: it is mutated as the turn
    progresses (native coordinates the moment they are known, the stream
    cursor on every record) so the caller can persist the chat from a
    finally-block even when the generator is closed early — a Stop or a
    disconnected client must never lose the session, or the next message
    would start a brand-new chat instead of continuing this one.
    """
    if result is None:
        result = {"text": "", "reasoning": "", "tools": [], "files": [], "native": None, "error": None}
    nat = (existing or {}).get("native") or {}
    session_id = nat.get("session_id")
    trigger_address = nat.get("trigger_address")
    last_event_id = nat.get("last_event_id")
    needs_drain = bool(nat.get("needs_drain"))
    seen_ids = [str(i) for i in (nat.get("seen_msg_ids") or []) if i]
    seen_set = set(seen_ids)
    # Frozen copy: only EARLIER turns' message ids may trigger the replay
    # skip; the current turn's own ids keep streaming in freely.
    prev_seen = set(seen_ids)
    if user_message_id:
        # v6.12.20: our own user message is known content - the desktop wrote
        # it into the transcript before sending.  Its records must not be
        # rendered into the answer either.
        prev_seen.add(str(user_message_id))
    assistant_message_ids: list = []
    connectors = _native_connected_slugs()
    pat = None

    def publish_native():
        if session_id:
            result["native"] = {
                "backend": "arena",
                "session_id": session_id,
                "trigger_address": trigger_address,
                "last_event_id": last_event_id,
                "needs_drain": needs_drain,
                # Workspace Sync file-bridge state survives across turns.
                "file_sync_ok": nat.get("file_sync_ok"),
                "synced_files": nat.get("synced_files") or {},
                "seen_msg_ids": seen_ids[-_SEEN_MSG_IDS_CAP:],
            }
        # v6.12.20: the ids of the assistant records Arena created for THIS
        # turn, so the caller can store them on the saved reply.  Identity by
        # Arena's own id is what makes the next refresh exact instead of a
        # text comparison between two transcripts that never look alike.
        if assistant_message_ids:
            result["assistant_message_ids"] = list(assistant_message_ids)

    def fail(message_text, code="native_agent", retry=True):
        result["error"] = message_text
        return _sse({"type": "error", "code": code, "retry": retry, "message": message_text})

    if not session_id:
        if not _engine_on():
            yield _sse({"type": "agent", "stage": "Opening the arena.ai window…"})
        if not _engine_ready_for_work():
            yield fail("Native Arena Agent works in the desktop app: "
                       "creating a session needs the arena.ai window.", code="engine_required", retry=False)
            return result
        boot, error = yield from _native_create_session(message, timezone, connectors,
                                                        files=files, message_id=user_message_id)
        if error:
            yield fail(error)
            return result
        session_id = boot["session_id"]
        trigger_address = boot["trigger_address"]
        pat = boot["pat"]
        needs_drain = False
        publish_native()  # coordinates must survive even an immediate Stop
        if not trigger_address:
            data, gerr, _ = _arena_get_json(
                contracts.PATHS["chat_session"].format(
                    session_id=urllib.parse.quote(str(session_id))), timeout=35)
            if not gerr and isinstance(data, dict):
                trigger_address = data.get("triggerAddress")
            trigger_address = trigger_address or session_id
        if not pat:
            _addr, pat, _cerr = _native_coords(session_id)
            if pat:
                LOG.info("native: PAT recovered from the chat snapshot for %s", session_id)
        pat = None  # cookies only: Arena's proxy owns the session token
        ok, perr = _native_start_session(session_id, timezone)
        if not ok:
            LOG.info("native: session start failed for %s (%s); trying the event "
                     "feed anyway", session_id, perr)
        publish_native()  # trigger_address may have been resolved above
    else:
        if not trigger_address:
            trigger_address = session_id
        publish_native()
        if not _engine_on():
            yield _sse({"type": "agent", "stage": "Opening the arena.ai window…"})
        if not _engine_ready_for_work():
            yield fail("Native Arena Agent works in the desktop app: "
                       "sending needs the arena.ai window.", code="engine_required", retry=False)
            return result
        # Direct append, like the website's transport: a fresh genuine cx in
        # the turn metadata when the page can mint one, plain otherwise.
        pre = ENGINE.native_preflight(native_agent.RECAPTCHA_V3_ACTION)
        pat = None  # cookies only: Arena's proxy owns the session token
        ok, perr = _native_start_session(session_id, timezone)
        if not ok:
            LOG.info("native: session start failed for existing %s (%s); "
                     "continuing anyway", session_id, perr)
        if needs_drain or not last_event_id:
            # Old/imported session: resume the way the website does — take
            # the authoritative cursor from the session snapshot. Only if
            # the snapshot has none do we drain the backlog (bounded).
            yield _sse({"type": "agent", "stage": "Continuing the existing Arena session…"})
            fresh = _native_refresh_cursor(session_id)
            if fresh:
                last_event_id = _native_cursor_max(last_event_id, fresh)
                needs_drain = False
                publish_native()
                LOG.info("native resume: cursor from session snapshot (%s)", fresh)
        else:
            # v6.12: align even a saved cursor with the session head before
            # appending. A cursor that lags the feed replays the previous
            # turn's records into the new reply - the transcript then shows
            # the old answer a second time under the new user message.
            fresh = _native_refresh_cursor(session_id)
            if fresh:
                head = _native_cursor_max(last_event_id, fresh)
                if head != last_event_id:
                    LOG.info("native resume: cursor aligned to session head %s", head)
                    last_event_id = head
                    publish_native()
        if needs_drain and not last_event_id:
            # Imported cloud session: its .out stream still holds the whole
            # past transcript. Skip to the current head first, so old
            # records are not replayed into the new reply.
            last_event_id, pat = _native_drain_cursor(
                client, session_id, trigger_address, pat, timezone)
            needs_drain = False
            publish_native()
            LOG.info("native resume: drained imported session to cursor %s", last_event_id)
        payload = native_agent.build_append_body(message, trigger_address, timezone,
                                                 connectors, cx=pre.get("cx"), files=files,
                                                 message_id=user_message_id)
        _log_file_parts(payload, "first")
        part_id = native_agent.new_uuid()
        _, status = _native_append(client, trigger_address, pat, payload, part_id=part_id)
        if status in (401, 403, 404):
            addr, snap_pat, _cerr = _native_coords(session_id)
            if addr and addr != trigger_address:
                trigger_address = addr
            if snap_pat and snap_pat != pat:
                pat = snap_pat
            _native_start_session(session_id, timezone)
            _, status = _native_append(client, trigger_address, pat, payload, part_id=part_id)
        LOG.info("native append: HTTP %s (cx=%s)", status, "genuine" if pre.get("cx") else "none")
        if status != 200:
            yield fail(f"Could not send the message to the agent (HTTP {status}).")
            return result

    yield _sse({"type": "agent", "stage": "Arena Agent · session active"})
    tool_names: dict = {}
    tool_entries: dict = {}
    tool_inputs: dict = {}
    # v6.12.10: gateway-watch. Tool calls aimed at the published gateway url
    # are remembered; when one of them comes back failed, the gateway is
    # recreated once so the next turn hands out fresh credentials.
    gw_calls: set = set()
    gw_recreated = False

    def _gw_host() -> str:
        try:
            url = (_gateway().status() or {}).get("url") or ""
            return urllib.parse.urlparse(url).netloc or ""
        except Exception:
            return ""
    pending_hitl: list = []
    unresolved_questions: dict = {}
    answered_questions: set = set()
    current_message_id = None
    current_node_id = None
    hitl_pause = {"since": None, "now": False}
    turn_done = False
    saw_record = False
    # Stale-tail guard: a rewound cursor replays the previous turn's tail
    # (finish + turn-complete) before the new turn's own records. Only a
    # turn that has actually begun (start / start-step) or produced content
    # chunks may be ended by a turn-complete / settled stream.
    turn_started = False
    turn_content_seen = False
    arena_error_seen = False
    pending_error_event = None
    auto_retried = False
    last_activity = time.monotonic()
    deadline = time.monotonic() + 1800
    cycles = 0
    stream_failures = 0
    coords_refreshed = False
    probed_out = False
    session_restarted = False

    def promote_unresolved_questions():
        # Native ask_user may stop at input-available without emitting the
        # awaiting_user_response tool output. Promote only at a stream/step
        # boundary, so an actual result in the same step wins.
        for call_id, pending in list(unresolved_questions.items()):
            if call_id in answered_questions or any(p.get("tool_call_id") == call_id for p in pending_hitl):
                continue
            pending["entry"]["status"] = "waiting"
            pending_hitl.append(pending)
        unresolved_questions.clear()

    def stream_should_stop():
        if _stopped() or hitl_pause.get("now"):
            return True
        # Some Arena sessions keep the subscription open without a finish
        # event or tool output. Do not leave an input-only question spinning
        # forever; first allow a brief window for a normal result to arrive.
        if any(time.monotonic() - item.get("seen_at", time.monotonic()) >= 3
               for item in unresolved_questions.values()):
            promote_unresolved_questions()
            return True
        since = hitl_pause.get("since")
        # Give records that are already queued for the same model step a
        # brief chance to arrive (a finish-step or another HITL call), then
        # close this subscribe cycle so the user can be asked promptly.
        return bool(since is not None and time.monotonic() - since >= 2)

    def process_pending_hitl():
        """Answer every waiting Arena capability, append the results to the
        same durable session, and reset the subscribe state for its reply."""
        nonlocal pat, turn_done, saw_record, last_activity, deadline, cycles
        nonlocal turn_started, turn_content_seen, stream_failures, coords_refreshed
        nonlocal probed_out, session_restarted
        batch = list(pending_hitl)
        pending_hitl.clear()
        hitl_pause.update({"since": None, "now": False})
        if not batch:
            return True
        results = []
        for pending in batch:
            entry = pending.get("entry") if isinstance(pending.get("entry"), dict) else {}
            if _stopped():
                entry.update({"ok": False, "status": "cancelled"})
                return False
            tool_name = pending.get("tool")
            if tool_name == "ask_user":
                output, display = yield from _native_ask_user_hitl(pending)
                pending["display"] = display
            elif tool_name in ("generate_image", "add_voice"):
                output, public = yield from _native_media_choice_hitl(pending)
                pending["public_choice"] = public
            else:
                entry.update({"ok": False, "status": "error"})
                yield _sse({"type": "notice", "model": "a",
                            "text": (f"Arena Agent is waiting for a {tool_name or 'tool'} response, "
                                     "but Arena Desktop cannot answer that prompt in the app yet. "
                                     "The Arena session is saved so it can be continued on arena.ai.")})
                return False
            if output is None:
                return False
            if not pending.get("request_node_id"):
                entry.update({"ok": False, "status": "error"})
                yield fail("Arena Agent asked for input, but its stream did not identify the request. "
                           "The session is saved; it can be continued on arena.ai.")
                return False
            pending["output"] = output
            results.append({
                "requestNodeId": pending.get("request_node_id"),
                "tool": tool_name,
                "toolCallId": pending.get("tool_call_id"),
                "output": output,
            })
        if _stopped() or not results:
            return False

        cx = None
        if _engine_on():
            try:
                preflight = ENGINE.native_preflight(native_agent.RECAPTCHA_V3_ACTION)
                cx = (preflight or {}).get("cx")
            except Exception:
                LOG.exception("native HITL: preflight failed")
        payload = native_agent.build_hitl_append_body(
            results, trigger_address, timezone, connectors, cx=cx)
        part_id = native_agent.new_uuid()
        _, append_status = _native_append(client, trigger_address, pat, payload, part_id=part_id)
        if append_status in (401, 403, 404):
            _native_start_session(session_id, timezone)
            _, append_status = _native_append(client, trigger_address, pat, payload,
                                              part_id=part_id)
        LOG.info("native HITL append: HTTP %s tools=%s cx=%s", append_status,
                 ",".join(item["tool"] for item in results), "genuine" if cx else "none")
        if append_status != 200:
            for pending in batch:
                entry = pending.get("entry") if isinstance(pending.get("entry"), dict) else {}
                entry.update({"ok": False, "status": "error"})
                public = pending.get("public_choice") or {}
                if public:
                    public["status"] = "error"
                    entry["media_choice"] = public
                    yield _sse({"type": "media_choice_done", "id": public.get("id"),
                                "model": "a", "tool_call_id": pending.get("tool_call_id"),
                                "media_choice": copy.deepcopy(public)})
            yield fail(f"Could not send your answer to Arena Agent (HTTP {append_status}). "
                       "The session is saved.")
            return False

        for pending in batch:
            if pending.get("tool") == "ask_user":
                answered_questions.add(pending.get("tool_call_id"))
            entry = pending.get("entry") if isinstance(pending.get("entry"), dict) else {}
            entry.update({"ok": True, "status": "ok"})
            if pending.get("tool") == "ask_user":
                display = pending.get("display") or {}
                output_text = ("Skipped" if display.get("skipped")
                               else "\n".join(display.get("answers") or []))
            elif pending.get("tool") in ("generate_image", "add_voice"):
                public = pending.get("public_choice") or {}
                noun = "voice" if pending.get("tool") == "add_voice" else "image"
                selected = public.get("selected_index")
                output_text = f"Selected {noun} {(selected or 0) + 1}" if selected is not None else f"Selected {noun}"
            else:
                output_text = ""
            yield _sse({
                "type": "tool_result", "id": pending.get("tool_call_id"),
                "tool": pending.get("tool"),
                "name": native_agent.tool_display_name(pending.get("tool")),
                "model": "a", "rel": native_agent.tool_display_name(pending.get("tool")),
                "ok": True, "status": "ok", "output": output_text,
            })
            public = pending.get("public_choice") or {}
            if public:
                yield _sse({"type": "media_choice_done", "id": public.get("id"),
                            "model": "a", "tool_call_id": pending.get("tool_call_id"),
                            "media_choice": copy.deepcopy(public)})
        turn_done = False
        saw_record = False
        turn_started = False
        turn_content_seen = False
        last_activity = time.monotonic()
        deadline = time.monotonic() + 1800
        cycles = 0
        stream_failures = 0
        coords_refreshed = False
        probed_out = False
        session_restarted = False
        cookies_resynced = False
        publish_native()
        return True
    # v6.12.20: without this line a first cycle of 899 records is ambiguous -
    # a long answer and a cursor that opened behind the session head look the
    # same in the log. Now the cursor the turn subscribed from is on record.
    LOG.info("native stream: opening at before_turn_cursor=%s (session=%s, seen_ids=%s)",
             last_event_id, str(session_id or trigger_address)[:12], len(seen_ids))
    while not turn_done and cycles < 24 and time.monotonic() < deadline:
        cycles += 1
        if _stopped():
            _native_append(client, trigger_address, pat, native_agent.STOP_BODY)
            yield _sse({"type": "notice", "text": "Stopped."})
            break
        try:
            resp = requests.get(
                _native_out_url(session_id or trigger_address),
                headers=_native_headers(client, native_agent.stream_headers(pat, last_event_id)),
                stream=True, timeout=(15, 150))
        except requests.RequestException:
            time.sleep(2)
            continue
        if resp.status_code in (401, 403, 404):
            status = resp.status_code
            try:
                body_head = " ".join((resp.text or "").split())[:200]
            except Exception:
                body_head = ""
            url_head = native_agent.out_url(contracts.ORIGIN, trigger_address)
            resp.close()
            LOG.info("native stream: HTTP %s for %s (pat=%s) %s", status, url_head,
                     "yes" if pat else "no", body_head)
            # v6.12.11: a mid-turn 401 is usually a cookie expiry, and the
            # WebView window still holds a live session. Re-sync the client
            # cookies once before burning the retry budget - otherwise the
            # turn dies locally while the agent keeps working on Arena.
            if status in (401, 403) and not cookies_resynced:
                cookies_resynced = True
                try:
                    client.sync_cookies()
                    LOG.info("native stream: cookies re-synced after HTTP %s", status)
                    stream_failures = 0
                    continue
                except Exception:
                    LOG.exception("native stream: cookie re-sync failed")
            # The chat snapshot is what the website itself resumes from: it
            # carries the current trigger address and public access token.
            refreshed = False
            if not coords_refreshed:
                coords_refreshed = True
                addr, snap_pat, cerr = _native_coords(session_id)
                if snap_pat and snap_pat != pat:
                    pat = snap_pat
                    refreshed = True
                    LOG.info("native stream: PAT refreshed from the chat snapshot")
                if addr and addr != trigger_address:
                    trigger_address = addr
                    refreshed = True
                    LOG.info("native stream: trigger address refreshed -> %s", addr)
                elif cerr:
                    LOG.info("native stream: chat snapshot unavailable (%s)", cerr)
            if refreshed:
                stream_failures = 0
                continue
            if status in (401, 403) and not session_restarted:
                session_restarted = True
                ok, _serr = _native_start_session(session_id, timezone)
                if ok:
                    stream_failures = 0
                    continue
            if status == 404 and not probed_out:
                probed_out = True
                if _native_probe_out(client, trigger_address, pat):
                    stream_failures = 0
                    continue
            stream_failures += 1
            LOG.info("native stream: HTTP %s, retry %s/5", status, stream_failures)
            if stream_failures >= 5:
                if status == 404:
                    yield fail("The agent session was not found on Arena.")
                else:
                    yield fail("The agent session token expired and did not refresh.")
                break
            time.sleep(2 if status != 404 else 3)
            continue
        if resp.status_code != 200:
            status = resp.status_code
            resp.close()
            if cycles >= 3:
                yield fail(f"The agent stream is unavailable (HTTP {status}).")
                break
            time.sleep(2)
            continue
        settled = resp.headers.get("X-Session-Settled") == "true"
        version = resp.headers.get("X-Stream-Version") or "v1"
        got_record = False
        cycle_records = 0
        try:
            for record in _iter_records_idle(resp, 120, stream_should_stop):
                got_record = True
                saw_record = True
                last_activity = time.monotonic()
                cycle_records += 1
                if record.get("id"):
                    last_event_id = record["id"]
                    if result.get("native"):
                        result["native"]["last_event_id"] = last_event_id
                new_pat = native_agent.refreshed_pat(record)
                if new_pat:
                    pat = new_pat
                chunk = record.get("chunk")
                message_id, node_id = native_agent.message_ids_from_chunk(chunk)
                if message_id:
                    if message_id in prev_seen:
                        # A record of an earlier turn (server-side cursor
                        # rewind): its content is already in the transcript.
                        continue
                    if message_id not in seen_set:
                        seen_set.add(message_id)
                        seen_ids.append(message_id)
                        if len(seen_ids) > _SEEN_MSG_IDS_CAP:
                            del seen_ids[:len(seen_ids) - _SEEN_MSG_IDS_CAP]
                if isinstance(chunk, dict) and chunk.get("type") == "start":
                    # A new assistant UIMessage must not inherit the previous
                    # message's request node if this one has not named its own.
                    current_message_id = message_id
                    current_node_id = node_id
                    if message_id and message_id not in prev_seen \
                            and message_id not in assistant_message_ids:
                        assistant_message_ids.append(message_id)
                elif message_id:
                    current_message_id = message_id
                if node_id:
                    current_node_id = node_id
                    for pending in list(pending_hitl) + list(unresolved_questions.values()):
                        if pending.get("message_id") == current_message_id:
                            pending["request_node_id"] = node_id
                if message_id and _msg_quarantined(message_id):
                    # The tail of an answer the person stopped: the service
                    # can still finish or replay it into this session. Those
                    # records belong to the dead turn, not to this one.
                    continue
                if isinstance(chunk, dict) and chunk.get("type") == "tool-input-available":
                    call_id = str(chunk.get("toolCallId") or "")
                    if call_id:
                        tool_inputs[call_id] = chunk.get("input")
                if isinstance(chunk, dict) and not native_agent.is_control(chunk):
                    chunk_type = str(chunk.get("type") or "")
                    if chunk_type in ("start", "start-step"):
                        turn_started = True
                        turn_content_seen = True
                    elif chunk_type in ("finish", "finish-step"):
                        if turn_started:
                            turn_content_seen = True
                    elif chunk_type and chunk_type not in ("message-metadata", "raw"):
                        turn_content_seen = True
                if native_agent.is_turn_complete_record(record):
                    promote_unresolved_questions()
                    if not turn_content_seen and not pending_hitl:
                        # A turn-complete replayed from before this turn's own
                        # records (rewound cursor): the new reply has not
                        # started yet, so this cannot be its end.
                        LOG.info("native stream: ignoring stale turn-complete before new-turn content")
                        continue
                    if (arena_error_seen and not auto_retried and not pending_hitl
                            and not result["text"] and not result["tools"]):
                        # Arena refused the turn at the start with zero content
                        # (its generic "Something went wrong"): transient more
                        # often than not, so retry exactly once inside this same
                        # generation. The transcript stays clean - a retry
                        # replaces the failed attempt, and the held-back error
                        # card is dropped.
                        auto_retried = True
                        pending_error_event = None
                        arena_error_seen = False
                        LOG.info("native stream: arena error with no content - one auto-retry")
                        retry_files = None if (files or []) else files
                        if retry_files is None:
                            LOG.info("native stream: dead turn carried files - "
                                     "the one retry goes out text-only")
                        yield _sse({"type": "agent",
                                    "stage": ("Arena refused the attachments - "
                                              "retrying once with text only…"
                                              if retry_files is None else
                                              "Arena refused the turn - retrying once…")})
                        time.sleep(3)
                        fresh = _native_refresh_cursor(session_id)
                        if fresh:
                            last_event_id = _native_cursor_max(last_event_id, fresh)
                        pre2 = {}
                        if _engine_on():
                            try:
                                pre2 = ENGINE.native_preflight(
                                    native_agent.RECAPTCHA_V3_ACTION) or {}
                            except Exception:
                                LOG.exception("native auto-retry preflight failed")
                        # Same logical turn as the first attempt: keep the id
                        # that was pre-assigned, so the local copy and Arena's
                        # record of this turn stay one message either way.
                        payload2 = native_agent.build_append_body(
                            message, trigger_address, timezone, connectors,
                            cx=pre2.get("cx"), files=retry_files,
                            message_id=user_message_id)
                        _log_file_parts(payload2, "auto-retry")
                        _, st2 = _native_append(client, trigger_address, pat, payload2,
                                                part_id=native_agent.new_uuid())
                        LOG.info("native auto-retry append: HTTP %s", st2)
                        if st2 == 200:
                            turn_started = False
                            turn_content_seen = False
                            saw_record = False
                            cycles = 0
                            stream_failures = 0
                            last_activity = time.monotonic()
                            deadline = time.monotonic() + 1800
                            publish_native()
                            continue
                    LOG.info("native stream: turn-complete record received")
                    if pending_hitl:
                        hitl_pause["now"] = True
                    else:
                        turn_done = True
                    break
                if isinstance(chunk, dict) and chunk.get("type") in ("finish-step", "finish"):
                    promote_unresolved_questions()
                if pending_hitl and isinstance(chunk, dict) and chunk.get("type") in ("finish-step", "finish"):
                    hitl_pause["now"] = True
                    break
                if native_agent.is_control(chunk):
                    continue
                for event in native_agent.map_chunk(chunk, tool_names, tool_inputs):
                    if event["type"] == "error":
                        # Held back until the turn truly ends: Arena's generic
                        # "Something went wrong" usually survives one retry,
                        # and an error card that later turns out wrong is worse
                        # than a three-second pause.
                        arena_error_seen = True
                        pending_error_event = event
                        LOG.info("native stream: arena error chunk: %s",
                                 str(event.get("text") or "")[:300])
                        continue
                    if event["type"] == "text":
                        result["text"] += event["text"]
                    elif event["type"] == "reasoning":
                        result["reasoning"] += event["text"]
                    elif event["type"] == "tool_call":
                        if not gw_recreated:
                            host = _gw_host()
                            blob = json.dumps(event.get("input") or {}, ensure_ascii=False) \
                                if host else ""
                            if host and host in blob:
                                gw_calls.add(str(event.get("id") or ""))
                                LOG.info("gateway watch: agent call %s -> %s (tool %s)",
                                         str(event.get("id") or ""), host,
                                         event.get("tool") or "?")
                        entry = {"tool": event["tool"], "summary": event["summary"],
                                 "tool_call_id": event.get("id") or None,
                                 "lane": "a", "diff": None, "ok": True, "status": "running",
                                 # Keep the exact input (command text, file
                                 # path, …) so a refresh/import redraws the
                                 # same command blocks instead of empty ones.
                                 "input": tool_inputs.get(str(event.get("id") or ""), event.get("input")),
                                 "command": event.get("command") or "",
                                 "file_path": event.get("file_path") or ""}
                        result["tools"].append(entry)
                        if event.get("id"):
                            tool_entries[event["id"]] = entry
                            call_id = str(event["id"])
                            if event.get("tool") == "ask_user" and call_id not in answered_questions:
                                unresolved_questions[call_id] = {
                                    "tool": "ask_user", "tool_call_id": call_id,
                                    "input": copy.deepcopy(tool_inputs.get(call_id)),
                                    "output": {}, "request_node_id": current_node_id or current_message_id,
                                    "message_id": current_message_id, "entry": entry,
                                    "chat_id": getattr(_tl, "chat_id", None),
                                    "seen_at": time.monotonic(),
                                }
                    elif event["type"] == "tool_result":
                        call_id = str(event.get("id") or "")
                        if call_id in gw_calls and not gw_recreated \
                                and (not event.get("ok")
                                     or _GATEWAY_FAIL_RE.search(
                                         json.dumps(event.get("output") or "",
                                                    ensure_ascii=False))):
                            gw_recreated = True
                            LOG.info("gateway: the agent hit a dead gateway mid-turn "
                                     "(call %s); recreating the session", call_id)
                            yield _sse({"type": "notice", "model": "a", "text":
                                        "The agent could not reach the local gateway; "
                                        "it is being recreated. Fresh connection data "
                                        "goes out with your next message."})
                            _gateway().mark_public_suspect(
                                "agent hit a dead gateway mid-turn")
                            _gateway_recreate_async("agent hit a dead gateway mid-turn")
                        if call_id in gw_calls:
                            LOG.info("gateway watch: agent call %s finished ok=%s "
                                     "output=%r", call_id, bool(event.get("ok")),
                                     str(event.get("output") or "")[:200])
                        unresolved_questions.pop(str(event.get("id") or ""), None)
                        entry = tool_entries.get(event.get("id") or "")
                        if entry is not None:
                            entry["ok"] = event["ok"]
                            entry["status"] = event["status"]
                    elif event["type"] == "hitl_wait":
                        call_id = str(event.get("tool_call_id") or event.get("id") or "")
                        unresolved_questions.pop(call_id, None)
                        if call_id in answered_questions or any(p.get("tool_call_id") == call_id for p in pending_hitl):
                            continue
                        entry = tool_entries.get(call_id)
                        if entry is not None:
                            entry["status"] = "waiting"
                            entry["tool"] = event.get("tool") or entry.get("tool")
                        pending_hitl.append({
                            "tool": event.get("tool"),
                            "tool_call_id": call_id,
                            "input": copy.deepcopy(tool_inputs.get(call_id)),
                            "output": copy.deepcopy(event.get("output") or {}),
                            "request_node_id": current_node_id or current_message_id,
                            "message_id": current_message_id,
                            "entry": entry,
                            "chat_id": getattr(_tl, "chat_id", None),
                        })
                        if hitl_pause.get("since") is None:
                            hitl_pause["since"] = time.monotonic()
                        continue  # internal event: the UI gets question/media_choice below
                    elif event["type"] == "media_choice_done":
                        call_id = str(event.get("tool_call_id") or event.get("id") or "")
                        entry = tool_entries.get(call_id)
                        incoming = _public_media_choice(
                            event.get("media_choice") or {}, tool_call_id=call_id,
                            chat_id=getattr(_tl, "chat_id", None))
                        if entry is not None:
                            existing_choice = entry.get("media_choice") if isinstance(entry.get("media_choice"), dict) else {}
                            merged_choice = dict(existing_choice)
                            for key, value in incoming.items():
                                if value not in (None, "", [], {}):
                                    merged_choice[key] = value
                            merged_choice = _apply_media_attribution(
                                merged_choice, incoming.get("attribution") or [])
                            entry["media_choice"] = merged_choice
                            event = dict(event, id=merged_choice.get("id") or event.get("id"),
                                         media_choice=copy.deepcopy(merged_choice))
                        else:
                            event = dict(event, media_choice=incoming)
                    elif event["type"] == "media_reveal":
                        updated_choice = _native_apply_media_reveal(result, event)
                        if updated_choice is not None:
                            event = dict(event, id=updated_choice.get("id") or event.get("id"),
                                         media_choice=copy.deepcopy(updated_choice))
                    elif event["type"] == "media" and event.get("url"):
                        known = {item["url"] for item in result["files"]}
                        if event["url"] not in known:
                            result["files"].append({
                                "url": event["url"],
                                "title": event.get("title") or "Agent file",
                                "kind": event.get("kind") or "file",
                            })
                    yield _sse(event)
                if _stopped():
                    _quarantine_message_id(getattr(_tl, "chat_id", None), current_message_id)
                    _native_append(client, trigger_address, pat, native_agent.STOP_BODY)
                    yield _sse({"type": "notice", "text": "Stopped."})
                    turn_done = True
                    break
        except requests.RequestException:
            pass  # resubscribe from the cursor below
        finally:
            resp.close()
        LOG.info("native stream: cycle %s version=%s settled=%s records=%s done=%s pending=%s",
                 cycles, version, settled, cycle_records, turn_done, len(pending_hitl))
        if settled and unresolved_questions:
            promote_unresolved_questions()
        if pending_hitl:
            answered = yield from process_pending_hitl()
            if not answered:
                if _stopped():
                    _quarantine_message_id(getattr(_tl, "chat_id", None), current_message_id)
                    _native_append(client, trigger_address, pat, native_agent.STOP_BODY)
                    yield _sse({"type": "notice", "text": "Stopped."})
                turn_done = True
            continue
        if not turn_done and settled and not got_record:
            if turn_content_seen:
                # The session reports itself settled (nothing running) and
                # no new records arrived: the turn is over even if the
                # explicit turn-complete record was missed. The records are
                # durable and the cursor is saved, so nothing is lost.
                LOG.info("native stream: settled after activity; ending the turn")
                turn_done = True
            else:
                time.sleep(2)  # the run may still be booting
        if not turn_done and not turn_content_seen and time.monotonic() - last_activity > 360:
            # Six minutes without a single record: do not spin subscribe
            # cycles for half an hour (the "old chat hangs forever" look).
            # The session state is saved by the caller either way.
            yield fail("The agent has not started responding in this session — the previous turn may still be "
                       "running on Arena. The session is saved; try again a little later.")
            break
    if pending_error_event is not None and not result["text"] and not result["tools"]:
        # The held-back Arena error is the turn's only outcome: surface it now
        # and mark the result so the saved reply carries it (a manual retry
        # then replaces this failed attempt instead of stacking).
        result["error"] = str(pending_error_event.get("message")
                              or pending_error_event.get("error") or "Agent error")
        yield _sse(pending_error_event)
        pending_error_event = None
    if not turn_done and not _stopped() and result["error"] is None and cycles >= 24:
        yield fail("The agent did not finish the turn in time. The session is saved — "
                   "the next message will pick it up.")
    yield from _native_backfill_reveals(client, result, session_id)
    publish_native()
    return result


def _native_backfill_reveals(client, result: dict, session_id):
    """Copy model reveals from the session snapshot when the stream had none.

    After a human-in-the-loop image pick Arena is supposed to stream a
    ``data-image-battle-reveal`` chunk; some deployments only write the
    attribution into the stored chat (``GET /api/chat/:id``).  Without this
    backfill the redesigned choice card would stay nameless forever.
    Yields ``media_choice_done`` SSE events so the live UI updates too.
    """
    tools = result.get("tools") if isinstance(result, dict) else []
    missing = []
    for entry in tools or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("media_choice"), dict):
            continue
        choice = entry["media_choice"]
        if choice.get("kind") == "voice":
            continue
        if choice.get("selected_index") is None and str(choice.get("status") or "") != "completed":
            continue
        if choice.get("attribution"):
            continue
        missing.append(entry)
    if not missing or not session_id:
        return
    data, error, _status = _arena_get_json_with_client(
        client,
        contracts.PATHS["chat_session"].format(
            session_id=urllib.parse.quote(str(session_id))),
        timeout=35)
    if error or not isinstance(data, (dict, list)):
        LOG.info("native reveal backfill: snapshot unavailable (%s)", error)
        return
    remote = [item for item in history_sync.agentic_media_tools(data)
              if isinstance(item, dict) and (item.get("media_choice") or {}).get("attribution")]
    if not remote:
        return
    by_call_id = {str(item.get("tool_call_id") or ""): item for item in remote if item.get("tool_call_id")}
    used = set()
    for entry in missing:
        choice = entry["media_choice"]
        wanted_id = str(choice.get("tool_call_id") or "")
        remote_item = by_call_id.get(wanted_id) if wanted_id else None
        if remote_item is None:
            for item in remote:
                if id(item) in used:
                    continue
                rchoice = item.get("media_choice") or {}
                if (rchoice.get("selected_index") == choice.get("selected_index")
                        and _candidate_hashes(rchoice) == _candidate_hashes(choice)):
                    remote_item = item
                    break
        if remote_item is None:
            for item in remote:
                if id(item) not in used:
                    remote_item = item
                    break
        if remote_item is None:
            continue
        used.add(id(remote_item))
        updated = _apply_media_attribution(choice, (remote_item.get("media_choice") or {}).get("attribution") or [])
        entry["media_choice"] = updated
        LOG.info("native reveal backfill: attributed %s candidates", len(updated.get("attribution") or []))
        yield _sse({"type": "media_choice_done", "id": updated.get("id"),
                    "model": "a", "tool_call_id": updated.get("tool_call_id"),
                    "media_choice": copy.deepcopy(updated)})


def _candidate_hashes(choice: dict) -> list:
    return [str(c.get("hash") or "") for c in (choice.get("candidates") or []) if isinstance(c, dict)]


def _native_file_bridge(files, native_state):
    """Workspace Sync for the native Arena Agent: download the files it
    created in Arena's cloud workspace into the folder picked on this
    computer. One-way (never deletes), hash-deduped across turns, one
    permission decision per chat. Yields SSE events; returns names written."""
    written = []
    if not files:
        return written
    root = _chosen_ws()
    if root is None:
        names = ", ".join(str(f.get("title") or "file") for f in files[:3])
        yield _sse({"type": "notice", "model": "a",
                    "text": f"Arena Agent created file(s): {names}. Choose a folder on this "
                            "computer to have them downloaded automatically (Workspace Sync)."})
        return written
    if native_state.get("file_sync_ok") is None:
        info = {"tool": "write_file", "inside": True, "path": str(root),
                "summary": f"Download {len(files)} file(s) from Arena Agent into {root.name}"}
        native_state["file_sync_ok"] = (yield from _permit(_perm_mode(), "write_file", info)) == "allow"
    if not native_state.get("file_sync_ok"):
        return written
    synced = dict(native_state.get("synced_files") or {})
    for item in files:
        name = Path(str(item.get("title") or "")).name
        if not name or name in (".", ".."):
            name = "agent-file"
        try:
            r = requests.get(item["url"], timeout=120)
            r.raise_for_status()
            content = r.content
        except (requests.RequestException, OSError) as e:
            yield _sse({"type": "notice", "model": "a",
                        "text": f"Could not download {name} from Arena Agent: {e}"})
            continue
        if len(content) > 50 * 1024 * 1024:
            yield _sse({"type": "notice", "model": "a",
                        "text": f"{name} is over 50 MB and was not downloaded."})
            continue
        digest = hashlib.sha256(content).hexdigest()
        target = root / name
        if synced.get(name) == digest and target.exists():
            continue
        try:
            root.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        except OSError as e:
            yield _sse({"type": "notice", "model": "a",
                        "text": f"Could not save {name}: {e}"})
            continue
        synced[name] = digest
        written.append(name)
    native_state["synced_files"] = synced
    if written:
        yield _sse({"type": "files_written", "model": "a", "root": str(root),
                    "written": written, "deleted": []})
        yield _sse({"type": "notice", "model": "a",
                    "text": f"Saved {len(written)} file(s) from Arena Agent to {root}"})
    return written


_ckpt_lock = threading.Lock()


def _invalidate_read_cache(conv, info):
    conv.pop("_output_cache", None)  # listings/searches may have changed too
    cache = conv.get("_read_cache")
    if not cache:
        return
    target = str(info.get("path") or "")
    for key in [k for k in cache if k and k[0] == target]:
        cache.pop(key, None)


def _checkpoint_capture(conv, lane, info):
    """Snapshot files before the agent overwrites/deletes them (once per turn).

    Snapshots land in <base>/.arena-artifacts/checkpoints/<id>/ with a
    manifest; the reply carries the id so the UI can offer one-click Undo.
    Best-effort: any failure just means no undo for that file.
    """
    try:
        target = Path(info.get("path") or "")
        rel = str(info.get("rel") or "")
        if not rel or rel == "." or not str(target):
            return
        with _ckpt_lock:
            state = conv.get(f"_checkpoint_{lane}")
            if state is None:
                ck_id = time.strftime("%Y%m%d-%H%M%S") + "-" + generate_uuidv7()[:8]
                parts = [pt for pt in Path(rel).parts if pt not in (".", "/")]
                base = target
                if all(pt != ".." for pt in parts):
                    for _ in parts:
                        base = base.parent
                else:
                    base = target.parent
                ck_dir = base / ".arena-artifacts" / "checkpoints" / ck_id
                (ck_dir / "files").mkdir(parents=True, exist_ok=True)
                state = {"id": ck_id, "dir": str(ck_dir), "entries": [], "seen": []}
                conv[f"_checkpoint_{lane}"] = state
            targets = []
            if target.is_dir():
                for fp in target.rglob("*"):
                    if fp.is_file():
                        targets.append(fp)
                    if len(targets) >= 200:
                        break
            else:
                targets = [target]
            total = sum(int(e.get("size") or 0) for e in state["entries"])
            for fp in targets:
                key = str(fp)
                if key in state["seen"]:
                    continue
                state["seen"].append(key)
                entry = {"abs": key, "existed": fp.is_file(), "store": None}
                if entry["existed"]:
                    try:
                        size = fp.stat().st_size
                    except OSError:
                        size = 0
                    if total + size <= 20 * 1024 * 1024:
                        store = f"f{len(state['entries'])}"
                        try:
                            (Path(state["dir"]) / "files" / store).write_bytes(fp.read_bytes())
                            entry.update(store=store, size=size)
                            total += size
                        except OSError:
                            entry["skipped"] = "unreadable"
                    else:
                        entry["skipped"] = "checkpoint size cap"
                state["entries"].append(entry)
            manifest = {"id": state["id"], "lane": lane, "chat_id": conv.get("chat_id"),
                        "created": int(time.time()), "entries": state["entries"]}
            (Path(state["dir"]) / "manifest.json").write_text(
                json.dumps(manifest, indent=1), encoding="utf-8")
    except Exception:
        LOG.exception("checkpoint capture failed")


@app.route("/api/checkpoints/<cid>/restore", methods=["POST"])
def api_checkpoint_restore(cid):
    """Undo one agent turn's file changes from its checkpoint snapshot."""
    if not re.fullmatch(r"[A-Za-z0-9-]{6,80}", cid or ""):
        return jsonify({"error": "Bad checkpoint id", "code": "bad_request"}), 400
    ws = _chosen_ws()
    manifest = ck_dir = None
    if ws:
        root = Path(ws)
        for base in (root, root / "option-a", root / "option-b"):
            mpath = base / ".arena-artifacts" / "checkpoints" / cid / "manifest.json"
            if mpath.is_file():
                try:
                    manifest = json.loads(mpath.read_text(encoding="utf-8"))
                    ck_dir = mpath.parent
                except (OSError, ValueError):
                    manifest = None
                break
    if not manifest or ck_dir is None:
        return jsonify({"error": "Checkpoint not found", "code": "gone"}), 404
    restored = removed = 0
    for entry in manifest.get("entries") or []:
        dest = Path(str(entry.get("abs") or ""))
        if not dest.is_absolute():
            continue
        try:
            if entry.get("existed") and entry.get("store"):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes((ck_dir / "files" / str(entry["store"])).read_bytes())
                restored += 1
            elif not entry.get("existed") and dest.is_file():
                dest.unlink()
                removed += 1
        except OSError:
            LOG.exception("checkpoint restore failed for %s", dest)
    return jsonify({"ok": True, "restored": restored, "removed": removed})


def _delegate_is_research(call) -> bool:
    params = call.get("params") or {}
    return str(params.get("mode") or "research").strip().lower() != "work" or _perm_mode() == "plan"


def _parallel_partner(lane_calls, call, precomputed):
    """Next un-run research delegate_task in this round (for paired execution)."""
    if not _delegate_is_research(call):
        return None
    seen = False
    for other in lane_calls:
        if other is call:
            seen = True
            continue
        if seen and other.get("name") == "delegate_task" and id(other) not in precomputed \
                and _delegate_is_research(other):
            return other
    return None


def _fresh_client(client):
    """Independent ArenaClient for a worker thread (Sessions are not thread-safe)."""
    try:
        clone = ArenaClient(cookie_str=getattr(client, "cookie_str", None))
        clone.session.cookies.update(client.session.cookies)
        clone.active_mode = client.active_mode
        clone.active_modality = client.active_modality
        return clone
    except Exception:
        LOG.exception("client clone failed; sharing the parent client")
        return client


# ----------------------------------------------------------------------
# Account-session scheduler for background child chats.
#
# Interactive chats and the native Arena Agent remain on the current
# account and its one visible browser engine.  When the user explicitly
# enables this, only newly-created delegate/fan-out child chats are leased
# to a least-busy saved account.  Existing Arena conversations never move
# accounts, and this scheduler never triggers on (or rotates around) a
# daily-limit response: account failover is a separate opt-in below.
_ACCOUNT_SESSION_LOCK = threading.Lock()
_ACCOUNT_SESSION_ACTIVE: dict = {}
_ACCOUNT_SESSION_TOTAL: dict = {}
_ACCOUNT_SESSION_CURSOR = 0


class _AccountClientLease:
    __slots__ = ("client", "account_id", "account_name", "released")

    def __init__(self, client, account_id, account_name=""):
        self.client = client
        self.account_id = str(account_id or "current")
        self.account_name = account_name or ""
        self.released = False

    def release(self):
        if self.released:
            return
        self.released = True
        with _ACCOUNT_SESSION_LOCK:
            remaining = int(_ACCOUNT_SESSION_ACTIVE.get(self.account_id) or 0) - 1
            if remaining > 0:
                _ACCOUNT_SESSION_ACTIVE[self.account_id] = remaining
            else:
                _ACCOUNT_SESSION_ACTIVE.pop(self.account_id, None)


def _multi_session_subagents_on() -> bool:
    try:
        return load_config().get("multi_session_subagents") is True
    except Exception:
        return False


def _account_session_candidates(store=None):
    store = store if store is not None else _accounts_load()
    return [record for record in store.get("accounts") or []
            if record.get("id") and (record.get("cookie") or "")
            and not record.get("expired")]


def _tag_account_client(client, record):
    account_id = str((record or {}).get("id") or _current_account_id() or "current")
    account_name = str((record or {}).get("name") or (record or {}).get("email") or "")
    try:
        client._arena_account_id = account_id
        client._arena_account_name = account_name
    except Exception:
        pass
    return client


def _account_client_for(record, parent_client):
    account_id = str(record.get("id") or "")
    client = ArenaClient(
        cookie_str=record.get("cookie") or "", allow_cdp=False,
        cookie_sink=lambda cookie, aid=account_id: _sync_account_cookie(aid, cookie))
    client.active_mode = getattr(parent_client, "active_mode", client.active_mode)
    client.active_modality = getattr(parent_client, "active_modality", client.active_modality)
    return _tag_account_client(client, record)


def _acquire_account_client(parent_client):
    """Lease an account-bound client for one background child chat."""
    global _ACCOUNT_SESSION_CURSOR
    store = _accounts_load()
    current_id = str(store.get("current") or "current")
    candidates = _account_session_candidates(store)
    enabled = _multi_session_subagents_on()
    record = None
    if enabled and len(candidates) >= 2:
        with _ACCOUNT_SESSION_LOCK:
            indexed = list(enumerate(candidates))

            def rank(item):
                index, candidate = item
                account_id = str(candidate.get("id"))
                return (
                    int(_ACCOUNT_SESSION_ACTIVE.get(account_id) or 0),
                    1 if account_id == current_id else 0,
                    (index - _ACCOUNT_SESSION_CURSOR) % len(indexed),
                )

            selected_index, record = min(indexed, key=rank)
            _ACCOUNT_SESSION_CURSOR = selected_index + 1
            account_id = str(record.get("id"))
            _ACCOUNT_SESSION_ACTIVE[account_id] = int(_ACCOUNT_SESSION_ACTIVE.get(account_id) or 0) + 1
            _ACCOUNT_SESSION_TOTAL[account_id] = int(_ACCOUNT_SESSION_TOTAL.get(account_id) or 0) + 1
    else:
        record = next((item for item in candidates if str(item.get("id")) == current_id), None) \
            or {"id": current_id, "name": "Current account"}
        account_id = str(record.get("id") or current_id)
        with _ACCOUNT_SESSION_LOCK:
            _ACCOUNT_SESSION_ACTIVE[account_id] = int(_ACCOUNT_SESSION_ACTIVE.get(account_id) or 0) + 1
            _ACCOUNT_SESSION_TOTAL[account_id] = int(_ACCOUNT_SESSION_TOTAL.get(account_id) or 0) + 1

    account_id = str(record.get("id") or current_id)
    account_name = str(record.get("name") or record.get("email") or "")
    lease = _AccountClientLease(None, account_id, account_name)
    try:
        if enabled and account_id != current_id:
            lease.client = _account_client_for(record, parent_client)
        else:
            lease.client = _tag_account_client(_fresh_client(parent_client), record)
    except Exception:
        LOG.exception("account session client failed; using the current account")
        lease.release()
        current_record = next((item for item in candidates if str(item.get("id")) == current_id), None) \
            or {"id": current_id, "name": "Current account"}
        with _ACCOUNT_SESSION_LOCK:
            _ACCOUNT_SESSION_ACTIVE[current_id] = int(_ACCOUNT_SESSION_ACTIVE.get(current_id) or 0) + 1
            _ACCOUNT_SESSION_TOTAL[current_id] = int(_ACCOUNT_SESSION_TOTAL.get(current_id) or 0) + 1
        return _AccountClientLease(
            _tag_account_client(_fresh_client(parent_client), current_record),
            current_id,
            str(current_record.get("name") or current_record.get("email") or ""))
    return lease


def _account_sessions_status() -> dict:
    store = _accounts_load()
    current_id = store.get("current")
    valid_ids = {str(record.get("id")) for record in _account_session_candidates(store)}
    with _ACCOUNT_SESSION_LOCK:
        active = dict(_ACCOUNT_SESSION_ACTIVE)
        total = dict(_ACCOUNT_SESSION_TOTAL)
    accounts = []
    for record in store.get("accounts") or []:
        public = _account_public(record, current_id)
        account_id = str(record.get("id") or "")
        public.update({
            "has_session": account_id in valid_ids,
            "active_children": int(active.get(account_id) or 0),
            "leased_children": int(total.get(account_id) or 0),
        })
        accounts.append(public)
    return {
        "enabled": _multi_session_subagents_on(),
        "available": len(valid_ids) >= 2,
        "current_account": current_id,
        "scope": "new_subagent_and_fanout_child_chats",
        "interactive_account": "current",
        "accounts": accounts,
    }


@app.route("/api/account-sessions")
def api_account_sessions():
    return jsonify(_account_sessions_status())


def _run_subagent_scheduled(parent_client, parent_conv: dict, call: dict, lane: str, child_id: str):
    lease = _acquire_account_client(parent_client)
    try:
        result = yield from _run_subagent(lease.client, parent_conv, call, lane, child_id)
        return result
    finally:
        lease.release()


def _run_parallel_research(client, conv, call, partner, lane, child_id, precomputed):
    """Run two read-only sub-agents concurrently; yields SSE events.

    Returns the current call's (ok, status, output, extra); the partner's
    result is stashed in precomputed for the loop to consume when it reaches
    that call.  Work-mode children never come here: writes stay sequential.
    """
    partner_child = generate_uuidv7()
    ptask = str((partner.get("params") or {}).get("task") or "").strip()
    pinfo = {"tool": "delegate_task", "model": lane, "name": "Sub-agent",
             "summary": "Sub-agent: " + (" ".join(ptask.split())[:120] or "task"),
             "child_id": partner_child, "inside": True, "path": ptask[:400]}
    yield _sse(dict(pinfo, type="tool_call"))
    events_q: queue.Queue = queue.Queue()
    results: dict = {}
    parent_tl = {"chat_id": getattr(_tl, "chat_id", None),
                 "stop_event": getattr(_tl, "stop_event", None),
                 "perm_override": getattr(_tl, "perm_override", None)}

    def drive(key, c, cid):
        for k, v in parent_tl.items():
            setattr(_tl, k, v)
        _tl.error = None
        try:
            gen = _run_subagent_scheduled(client, conv, c, lane, cid)
            while True:
                try:
                    events_q.put(next(gen))
                except StopIteration as stop:
                    results[key] = stop.value
                    break
        except Exception as e:
            LOG.exception("parallel sub-agent failed")
            results[key] = (False, "error", f"{type(e).__name__}: {e}", {"child_id": cid})
        finally:
            events_q.put(None)

    threads = [threading.Thread(target=drive, args=("a", call, child_id), daemon=True),
               threading.Thread(target=drive, args=("b", partner, partner_child), daemon=True)]
    for t in threads:
        t.start()
    done = idle = 0
    while done < 2:
        try:
            ev = events_q.get(timeout=1)
        except queue.Empty:
            idle += 1
            if idle % 10 == 0:
                yield _sse({"type": "ping"})
            continue
        if ev is None:
            done += 1
        else:
            yield ev
    for t in threads:
        t.join(timeout=5)
    ok_b, status_b, output_b, extra_b = results.get("b") or (
        False, "error", "sub-agent produced no result", {"child_id": partner_child})
    precomputed[id(partner)] = {
        "ok": ok_b, "status": status_b, "output": output_b,
        "step": {"tool": "delegate_task", "summary": pinfo["summary"], "lane": lane,
                 "diff": None, "ok": ok_b, "status": status_b,
                 "child_id": extra_b.get("child_id"), "model": extra_b.get("model"),
                 "mode": extra_b.get("mode")}}
    return results.get("a") or (False, "error", "sub-agent produced no result", {"child_id": child_id})



def _run_children_pair(client, conv: dict, jobs: list, lane: str):
    """Drive two _run_subagent children concurrently, streaming both.

    jobs: exactly two (call, child_id) pairs.  Returns a 2-list of the
    children's (ok, status, output, extra) results, aligned with jobs.
    Mirrors _run_parallel_research's drive loop (fresh client per child,
    thread-local state copied in, events through a queue).
    """
    events_q: queue.Queue = queue.Queue()
    results: dict = {}
    parent_tl = {"chat_id": getattr(_tl, "chat_id", None),
                 "stop_event": getattr(_tl, "stop_event", None),
                 "perm_override": getattr(_tl, "perm_override", None)}

    def drive(index, c, cid):
        for k, v in parent_tl.items():
            setattr(_tl, k, v)
        _tl.error = None
        try:
            gen = _run_subagent_scheduled(client, conv, c, lane, cid)
            while True:
                try:
                    events_q.put(next(gen))
                except StopIteration as stop:
                    results[index] = stop.value
                    break
        except Exception as e:
            LOG.exception("parallel fan-out child failed")
            results[index] = (False, "error", f"{type(e).__name__}: {e}", {"child_id": cid})
        finally:
            events_q.put(None)

    threads = [threading.Thread(target=drive, args=(i, jobs[i][0], jobs[i][1]), daemon=True)
               for i in range(2)]
    for t in threads:
        t.start()
    finished = 0
    while finished < 2:
        item = events_q.get()
        if item is None:
            finished += 1
            continue
        yield item
    for t in threads:
        t.join(timeout=5)
    return [results.get(i, (False, "error", "", {})) for i in range(2)]


def _fanout_run(client, message: str, conv: dict, fanout_models: list):
    """Ask several models the same prompt, then summarize the answers.

    Each model answers in its own child chat nested under this one; this
    chat's reply composes all answers plus a short comparison written by
    one more child on Arena's automatic model.  Yields SSE; returns out.
    """
    answers = []
    models = fanout_models[:4]
    i = 0
    while i < len(models) and not _stopped():
        pair = models[i:i + 2]
        i += 2
        jobs, infos = [], []
        for mid in pair:
            child_id = generate_uuidv7()
            call = {"name": "delegate_task",
                    "params": {"task": message, "model": mid, "mode": "research", "fanout": True}}
            info = {"tool": "delegate_task", "model": "a", "name": "Sub-agent",
                    "summary": "Asking " + (_model_name(mid) or "a model"),
                    "child_id": child_id, "inside": True, "path": message[:400]}
            jobs.append((call, child_id))
            infos.append((mid, info))
            yield _sse(dict(info, type="tool_call"))
        if len(jobs) == 2:  # two models at a time - same Arena-friendly cap
            results = yield from _run_children_pair(client, conv, jobs, "a")
        else:
            results = [(yield from _run_subagent_scheduled(client, conv, jobs[0][0], "a", jobs[0][1]))]
        for (mid, info), (ok, status, output, extra) in zip(infos, results):
            conv.setdefault("tools", []).append(
                {"tool": "delegate_task", "summary": info["summary"], "lane": "a", "diff": None,
                 "ok": ok, "status": status, "child_id": extra.get("child_id"),
                 "model": extra.get("model"), "mode": extra.get("mode")})
            yield _sse({"type": "tool_result", "model": "a", "tool": "delegate_task",
                        "child_id": extra.get("child_id"), "ok": ok, "status": status,
                        "output": (output or "")[:4000]})
            answers.append((extra.get("model") or _model_name(mid) or "Model", output or ""))
    if not answers:
        return {"a": "", "b": ""}
    parts = [f"**{name}**\n\n{(text or '').strip() or '(no answer)'}" for name, text in answers]
    summary = ""
    if len(answers) > 1 and not _stopped():
        child_id = generate_uuidv7()
        blob = "\n\n".join(f"--- Answer from {n} ---\n{(t or '')[:6000]}" for n, t in answers)
        task = ("Compare the answers below to the same user request. Write a brief synthesis: "
                "where they agree, where they differ, and which points look most reliable. "
                "Do not repeat the answers.\n\nUser request:\n" + message + "\n\n" + blob)
        call = {"name": "delegate_task",
                "params": {"task": task, "mode": "research", "fanout": True}}
        info = {"tool": "delegate_task", "model": "a", "name": "Sub-agent",
                "summary": "Comparing the answers", "child_id": child_id,
                "inside": True, "path": task[:400]}
        yield _sse(dict(info, type="tool_call"))
        ok, status, output, extra = yield from _run_subagent_scheduled(client, conv, call, "a", child_id)
        conv.setdefault("tools", []).append(
            {"tool": "delegate_task", "summary": info["summary"], "lane": "a", "diff": None,
             "ok": ok, "status": status, "child_id": extra.get("child_id"),
             "model": extra.get("model"), "mode": extra.get("mode")})
        yield _sse({"type": "tool_result", "model": "a", "tool": "delegate_task",
                    "child_id": extra.get("child_id"), "ok": ok, "status": status,
                    "output": (output or "")[:4000]})
        summary = (output or "").strip() if ok else ""
    composed = "\n\n---\n\n".join(parts)
    if summary:
        composed += "\n\n---\n\n**Summary**\n\n" + summary
    yield _sse({"type": "text", "model": "a", "text": composed})
    return {"a": composed, "b": ""}

MAX_SUBAGENTS = 3
_subagent_lock = threading.Lock()


def _delegate_models() -> list:
    """[(id, name)] of text models a parent model may pick for a sub-agent."""
    try:
        ids = _allowed_model_ids("direct", "text")
    except Exception:
        ids = set()
    return [(mid, _model_name(mid) or mid) for mid in sorted(ids)[:14]]


_LIGHT_MODEL_TOKENS = ("mini", "flash", "lite", "haiku", "nano")


def _light_model(mid, name) -> bool:
    """Heuristic 'small/fast tier' test - such models usually burn much
    less of Arena's daily balance than frontier flagships."""
    blob = f"{mid} {name}".lower()
    return any(tok in blob for tok in _LIGHT_MODEL_TOKENS)


def _cheap_subagents_on() -> bool:
    try:
        return load_config().get("cheap_subagents", True) is not False
    except Exception:
        return True


def _resolve_delegate_model(raw, mode="research") -> tuple:
    """Resolve a parent's <model> choice to (model_id, display_name, auto)."""
    text = str(raw or "").strip()
    if text:
        low = text.lower()
        models = _delegate_models()
        for mid, name in models:
            if low == str(mid).lower() or low == name.lower():
                return mid, name, False
        for mid, name in models:
            if low in name.lower() or low in str(mid).lower():
                return mid, name, False
    if str(mode or "research").lower() != "work" and _cheap_subagents_on():
        # Research grunt work on a light model by default (v5.1.5): the
        # parent can always name a stronger model explicitly.
        for mid, name in _delegate_models():
            if _light_model(mid, name):
                return mid, name, True
    auto = _auto_agent_model()
    if auto:
        mid = auto.get("model_id", auto.get("id"))
        return mid, (_model_name(mid) or auto.get("name") or "Auto"), True
    return None, "Auto", True


def _run_subagent(client, parent_conv: dict, call: dict, lane: str, child_id: str):
    """Run one delegated sub-agent in its own child chat.

    Yields SSE events for the parent stream (permissions pass through so the
    user can answer them in the parent chat; the child's own text stays in
    the child chat) and returns (ok, status, output, extra) where output is
    the child's final summary \u2014 the only thing the parent model sees.
    Children run sequentially on the parent's thread, so the parent's Stop
    event and permission chat tagging apply to them as well.
    """
    params = call.get("params") or {}
    task = str(params.get("task") or params.get("prompt") or "").strip()
    extra = {"child_id": child_id}
    if not task:
        return False, "error", "delegate_task needs a <task> describing the sub-task.", extra
    smode = str(params.get("mode") or "research").strip().lower()
    if smode not in ("research", "work") or _perm_mode() == "plan":
        smode = "research"
    model_id, model_name, auto = _resolve_delegate_model(
        params.get("model"), "work" if params.get("fanout") else params.get("mode"))
    execution_account_id = _client_account_id(client)
    execution_account_name = str(getattr(client, "_arena_account_name", "") or "")
    extra.update({"model": model_name, "mode": smode, "task": task[:300],
                  "account_id": execution_account_id,
                  "account_name": execution_account_name})
    with _subagent_lock:
        ran = int(parent_conv.get("subagents_run") or 0)
        if ran >= MAX_SUBAGENTS and not (call.get("params") or {}).get("fanout"):
            return False, "error", (f"Sub-agent limit reached ({MAX_SUBAGENTS} per turn). "
                                    "Finish the work yourself or ask the user to continue."), extra
        parent_conv["subagents_run"] = ran + 1
    if params.get("fanout"):
        intro = ("[Arena Desktop] Answer the user's request below directly and completely. "
                 "Your full answer is shown to the user next to other models' answers, so do "
                 "not summarize for a main agent and do not mention being a sub-agent.\n")
    else:
        intro = ("[Arena Desktop] You are a sub-agent handling a delegated task for the main agent "
                 "in a parent chat. Work only on the task below. When you are done, finish with a "
                 "compact structured summary: what you did or found, the files involved (paths and "
                 "line references where useful), and any open questions. Only that summary is "
                 "returned to the main agent.\n")
    if smode == "research":
        intro += "You are read-only: explore and report, do not modify anything.\n"
    child_message = intro + "\nTask:\n" + task
    title = ("Fan-out: " if params.get("fanout") else "Sub-agent: ") + " ".join(task.split())[:44]
    child_history = [{"role": "user", "text": child_message}]
    child_conv = {"eval_id": None, "new": True, "mode": contracts.api_mode("direct"),
                  "modality": contracts.api_modality("text"), "model_a": model_id,
                  "model_b": None, "chat_id": child_id, "account_id": execution_account_id,
                  "auto_model": bool(auto),
                  "reasoning": {"a": "", "b": ""}, "lane_errors": {"a": [], "b": []},
                  "attachments": None, "guide_sent": False, "mcp_guide_hash": None,
                  "memory_hash": None, "title": title, "tools": [],
                  "allow_delegate": False, "delegate_sent": True,
                  "allowed_tools": (set(agent.READ_ONLY_TOOLS) if smode == "research" else None)}
    prefix = ""
    if _memory_enabled():
        block, _hash = _memory_block(_chosen_ws())
        prefix = block or ""
    _generation_started(child_id)
    prev_error = getattr(_tl, "error", None)
    out = {"a": "", "b": ""}
    summary = ""
    child_error = None
    try:
        _save_chat(child_id, title=title, messages=list(child_history), mode="direct",
                   modality="text", model_a=model_id, model_b=None, eval_id=None,
                   parent_id=parent_conv.get("chat_id"), account_id=execution_account_id)
        yield _sse({"type": "subagent", "status": "started", "child_id": child_id,
                    "task": task[:300], "model_name": model_name, "mode": smode, "lane": lane,
                    "account_id": execution_account_id,
                    "account_name": execution_account_name})
        gen = _agent_run(client, prefix + child_message, child_conv)
        deadline = time.time() + CHILD_TIME_BUDGET
        while True:
            if time.time() > deadline:
                child_error = f"time budget exceeded ({CHILD_TIME_BUDGET // 60} min)"
                try:
                    gen.close()
                except Exception:
                    pass
                break
            try:
                ev = next(gen)
            except StopIteration as stop:
                out = stop.value or out
                break
            if not isinstance(ev, str) or not ev.startswith("data: "):
                continue
            try:
                parsed = json.loads(ev[6:])
            except ValueError:
                continue
            etype = parsed.get("type")
            if etype in ("permission", "permission_done", "ping", "question", "question_done", "todos"):
                yield ev
            elif etype == "notice":
                yield _sse(dict(parsed, subagent=child_id))
            elif etype == "tool_call":
                yield _sse({"type": "subagent", "status": "tool", "child_id": child_id, "lane": lane,
                            "summary": parsed.get("summary") or parsed.get("tool") or ""})
            elif etype == "error":
                child_error = parsed.get("message") or child_error
            # text / reasoning / tool_result / round stay inside the child chat
    except Exception as e:
        child_error = f"{type(e).__name__}: {e}"
        LOG.exception("sub-agent run failed")
    finally:
        _tl.error = prev_error
        summary = agent.strip_tool_calls(out.get("a") or "").strip()
        reply = {"role": "assistant", "text": summary, "text_b": "",
                 "names": {"a": model_name, "b": None}}
        reasoning = (child_conv.get("reasoning") or {}).get("a")
        if reasoning:
            reply["reasoning"] = reasoning
        if child_conv.get("tools"):
            reply["tools"] = child_conv["tools"]
        ckpts = {l: (child_conv.get(f"_checkpoint_{l}") or {}).get("id")
                 for l in ("a", "b") if (child_conv.get(f"_checkpoint_{l}") or {}).get("id")}
        if ckpts:
            reply["checkpoints"] = ckpts
        if child_error and not summary:
            reply["error"] = child_error
        child_history.append(reply)
        try:
            _save_chat(child_id, title=title, messages=child_history, mode="direct",
                       modality="text", model_a=model_id, model_b=None,
                       eval_id=(child_conv.get("eval_id") if not child_conv.get("new") else None),
                       tools_guide=True, parent_id=parent_conv.get("chat_id"),
                       mcp_guide_hash=child_conv.get("mcp_guide_hash"),
                       account_id=execution_account_id)
        except Exception:
            LOG.exception("sub-agent chat save failed")
        _generation_finished(child_id)
    if summary:
        ok, status, output = True, "ok", summary
    else:
        ok, status = False, "error"
        output = (f"The sub-agent finished without a summary"
                  f"{f' ({child_error})' if child_error else ''}. "
                  f"Its chat is saved as \u201c{title}\u201d.")
    yield _sse({"type": "subagent", "status": "done", "child_id": child_id,
                "ok": ok, "model_name": model_name, "mode": smode, "lane": lane,
                "account_id": execution_account_id,
                "account_name": execution_account_name})
    if not params.get("fanout"):
        # The parent model needs the id to manage (e.g. delete) this chat.
        output = f"[sub-agent chat: {child_id}]\n{output}"
    return ok, status, output, extra


def _agent_run(client: ArenaClient, message: str, conv: dict):
    """Local tools in a text chat: each model asks for tools and the app runs them under the permission mode.
    In Battle and Side by Side each model writes to its own copy of the folder (option-a, option-b)."""
    root = _workspace_dir()
    root.mkdir(parents=True, exist_ok=True)
    lanes = ("a", "b") if conv["mode"] in ("battle", "side-by-side") else ("a",)
    dual = len(lanes) == 2
    tools = {l: agent.LocalTools(root, root / agent.LANE_DIRS[l] if dual else None) for l in lanes}
    mode = _perm_mode()
    total = {"a": "", "b": ""}
    yield _sse({"type": "agent", "root": str(root), "mode": mode, "dual": dual})
    try:
        mcp_tools = CONNECTORS.ensure_started(timeout=30)
    except Exception as e:
        mcp_tools = {}
        yield _sse({"type": "notice", "text": f"MCP connectors are unavailable for this turn: {e}"})
    dconn_note = "\n" + DESKTOP_CONNECTORS.prompt_status_note(xml_syntax=True)
    mcp_guide = CONNECTORS.guide(mcp_tools) + dconn_note
    if mcp_tools:
        yield _sse({"type": "agent", "stage": f"MCP tools available: {len(mcp_tools)}",
                    "connectors": sorted({item['server'] for item in mcp_tools.values()})})
    mcp_hash = hashlib.sha1(mcp_guide.encode("utf-8")).hexdigest()[:12] if mcp_guide else None
    delegate_section = agent.delegate_guide(_delegate_models()) if conv.get("allow_delegate") else ""
    if conv["new"] or not conv.get("guide_sent"):
        # Also covers enabling tools mid-conversation (e.g. the Direct tools
        # toggle): the model only learns the tool protocol from this guide.
        content = agent.guide(root, permissions.MODES[mode], agent.MODE_NOTES[mode], dual,
                              extra_tools=mcp_guide, delegate=delegate_section) + message
        conv["mcp_guide_hash"] = mcp_hash
        if delegate_section:
            conv["delegate_sent"] = True
    elif mcp_guide and mcp_hash != conv.get("mcp_guide_hash"):
        # The connector tool list is only resent when it changed, not on
        # every turn of the conversation.
        content = ("[Arena Desktop] Connector tools available for this turn:\n" + mcp_guide
                   + "\nUser message:\n" + message)
        conv["mcp_guide_hash"] = mcp_hash
        if delegate_section and not conv.get("delegate_sent"):
            content = delegate_section + content
            conv["delegate_sent"] = True
    else:
        content = message
        if delegate_section and not conv.get("delegate_sent"):
            # Chats started before sub-agents existed learn about them once.
            content = ("[Arena Desktop] Sub-agent delegation is now available in this chat:\n"
                       + delegate_section + "\nUser message:\n" + message)
            conv["delegate_sent"] = True
    sig_counts: dict = {}
    key_counts: dict = {}
    loop_notes: list = []
    # One round is one request, and a request is what the user's daily balance
    # is made of. The model is told the budget every round instead of finding
    # the limit on the last one, and what the turn really cost is measured.
    budget = economy.TurnBudget(agent.MAX_ROUNDS)
    for rnd in range(1, agent.MAX_ROUNDS + 1):
        out = yield from _turn_auto(client, content, conv)
        if out is None:
            break
        calls = {l: agent.parse_tool_calls(out[l]) for l in lanes}
        for l in lanes:
            total[l] += out[l]
        if not any(calls.values()) or _stopped():
            break
        # Soft anti-loop (v5.1): repeated calls are marked blocked and
        # answered with a warning during execution below - the task is
        # NOT stopped, the model just gets told to change approach.
        blocked: dict = {}  # id(call) -> repeat count
        for l in lanes:
            for call in calls[l]:
                try:
                    sig = json.dumps([call.get("name"), call.get("params") or {}],
                                     sort_keys=True, ensure_ascii=False)
                except (TypeError, ValueError):
                    sig = repr(call)
                sig_counts[sig] = sig_counts.get(sig, 0) + 1
                if sig_counts[sig] >= 4:
                    blocked[id(call)] = max(blocked.get(id(call), 0), sig_counts[sig])
                cparams = call.get("params") or {}
                target_key = (call.get("name") or "tool",
                              str(cparams.get("path") or cparams.get("pattern")
                                  or (cparams.get("cmd") or "")[:40]))
                key_counts[target_key] = key_counts.get(target_key, 0) + 1
                if key_counts[target_key] == 3:
                    loop_notes.append(
                        f"[Arena Desktop] Notice: you have called {target_key[0]} on "
                        f"'{target_key[1]}' three times. If it is not working, change "
                        "approach instead of repeating it.")
                elif key_counts[target_key] >= 5:
                    blocked[id(call)] = max(blocked.get(id(call), 0), key_counts[target_key])
        mode = _perm_mode()
        results = {}
        precomputed: dict = {}
        for l in lanes:
            results[l] = outcomes = []
            for call in calls[l]:
                if _stopped():
                    outcomes.append((call, "skipped: the user pressed Stop", ""))
                    continue
                pre = precomputed.pop(id(call), None)
                if pre is not None:
                    outcomes.append((call, pre["status"], pre["output"]))
                    conv.setdefault("tools", []).append(pre["step"])
                    yield _sse({"type": "tool_result", "model": l, "tool": "delegate_task",
                                "child_id": pre["step"].get("child_id"), "ok": pre["ok"],
                                "status": pre["status"], "output": (pre["output"] or "")[:4000]})
                    continue
                if id(call) in blocked:
                    info = {"tool": call["name"], "model": l, "inside": True,
                            "summary": f"{call['name']} (not run: repeated call)"}
                    yield _sse(dict(info, type="tool_call"))
                    n = blocked[id(call)]
                    ok, status = False, "blocked: repeated call"
                    output = (f"[Arena Desktop] This exact {call['name']} call was NOT run: "
                              f"you have already made it {n} times and the result will not "
                              "change. Stop repeating it - try a different approach, or "
                              "finish the task with what you already have.")
                    outcomes.append((call, status, output))
                    conv.setdefault("tools", []).append(
                        {"tool": call["name"], "summary": info["summary"], "lane": l,
                         "diff": None, "ok": ok, "status": status})
                    yield _sse({"type": "tool_result", "model": l, "tool": call["name"],
                                "ok": ok, "status": status, "output": output[:4000]})
                    continue
                if call["name"] in ("ls", "search"):
                    # Diet (v5.1.5): the same listing/search repeated in one
                    # turn re-bills its whole output as context. Answer from
                    # cache until anything in this turn mutates files.
                    info = dict(tools[l].describe(call), model=l)
                    yield _sse(dict(info, type="tool_call"))
                    try:
                        out_key = json.dumps([call["name"], call.get("params") or {}],
                                             sort_keys=True, ensure_ascii=False)
                    except (TypeError, ValueError):
                        out_key = repr(call)
                    cache = conv.setdefault("_output_cache", {})
                    answer = yield from _permit(mode, call["name"], info)
                    if answer != "allow":
                        ok, output = False, ""
                        status = ("blocked: plan mode is read-only" if mode == "plan"
                                  else "blocked by safety rules") if answer == "blocked" else "denied by the user"
                    elif out_key in cache:
                        ok, status = True, "ok"
                        output = ("[Arena Desktop] Same result as earlier in this turn - "
                                  "not repeated to save context. It has not changed since.")
                    else:
                        ok, output = tools[l].run(call)
                        status = "ok" if ok else "error"
                        if ok:
                            cache[out_key] = True
                    outcomes.append((call, status, output))
                    conv.setdefault("tools", []).append(
                        {"tool": call["name"], "summary": info.get("summary"), "lane": l,
                         "diff": info.get("diff"), "ok": ok, "status": status})
                    yield _sse({"type": "tool_result", "model": l, "tool": call["name"],
                                "rel": info.get("rel"), "ok": ok, "status": status,
                                "output": (output or "")[:4000]})
                    continue
                if call["name"] in ("read_file", "read_files"):
                    rparams = call.get("params") or {}
                    if call["name"] == "read_files":
                        raw_paths = []
                        for key in ("paths", "files"):
                            chunk = str(rparams.get(key) or "")
                            raw_paths += [ln.strip() for ln in chunk.replace(",", "\n").splitlines() if ln.strip()]
                        for i in range(1, 7):
                            v = str(rparams.get(f"path{i}") or "").strip()
                            if v:
                                raw_paths.append(v)
                        if rparams.get("path"):
                            raw_paths.insert(0, str(rparams["path"]).strip())
                        paths = list(dict.fromkeys(raw_paths))[:8]
                    else:
                        paths = [str(rparams.get("path") or "").strip()]
                    ranged = {k: rparams[k] for k in ("start_line", "end_line") if rparams.get(k)}
                    info = dict(tools[l].describe(
                        {"name": "read_file", "params": {"path": paths[0] if paths and paths[0] else "."}}), model=l)
                    info["tool"] = call["name"]
                    if len(paths) > 1:
                        info["summary"] = "Read " + ", ".join(paths)[:160]
                    yield _sse(dict(info, type="tool_call"))
                    if not paths or not paths[0]:
                        ok, status, output = False, "error", (
                            "read_files needs at least one path (one per line inside <paths>).")
                    else:
                        answer = yield from _permit(mode, "read_file", info)
                        if answer != "allow":
                            ok, output = False, ""
                            status = ("blocked: plan mode is read-only" if mode == "plan"
                                      else "blocked by safety rules") if answer == "blocked" else "denied by the user"
                        else:
                            cache = conv.setdefault("_read_cache", {})
                            segments = []
                            any_ok = False
                            for rel in paths:
                                try:
                                    target, _inside = tools[l].resolve(rel)
                                except Exception:
                                    target = None
                                sig = None
                                if target is not None:
                                    try:
                                        st = target.stat()
                                        sig = (st.st_mtime_ns, st.st_size)
                                    except OSError:
                                        sig = None
                                ckey = (str(target), str(ranged.get("start_line") or ""),
                                        str(ranged.get("end_line") or ""))
                                if sig is not None and cache.get(ckey) == sig:
                                    segments.append(f"== {rel} ==\n[unchanged since your last read - content not repeated]"
                                                    if len(paths) > 1 else
                                                    "[unchanged since your last read - content not repeated]")
                                    any_ok = True
                                    continue
                                sub = {"name": "read_file",
                                       "params": dict({"path": rel}, **(ranged if len(paths) == 1 else {}))}
                                sub_ok, sub_out = tools[l].run(sub)
                                if sub_ok and sig is not None:
                                    cache[ckey] = sig
                                any_ok = any_ok or sub_ok
                                segments.append(f"== {rel} ==\n{sub_out}" if len(paths) > 1 else sub_out)
                            ok = any_ok
                            status = "ok" if any_ok else "error"
                            output = "\n\n".join(segments)
                    outcomes.append((call, status, output))
                    conv.setdefault("tools", []).append(
                        {"tool": call["name"], "summary": info.get("summary"), "lane": l,
                         "diff": None, "ok": ok, "status": status})
                    yield _sse({"type": "tool_result", "model": l, "tool": call["name"],
                                "rel": info.get("rel"), "ok": ok, "status": status,
                                "output": (output or "")[:4000]})
                    continue
                if call["name"] == "ask_user":
                    qparams = call.get("params") or {}
                    question = str(qparams.get("question") or "").strip()
                    options = [str(qparams.get(f"option{i}") or "").strip() for i in range(1, 5)]
                    options = [o for o in options if o][:4]
                    custom = str(qparams.get("custom") or "true").strip().lower() not in ("false", "no", "0")
                    info = {"tool": "ask_user", "model": l, "name": "Question",
                            "summary": "Question: " + (" ".join(question.split())[:120] or "…"),
                            "inside": True, "path": question[:400]}
                    yield _sse(dict(info, type="tool_call"))
                    answer_text = ""
                    if not question:
                        ok, status, output = False, "error", "ask_user needs a <question>."
                    else:
                        qid = generate_uuidv7()
                        parent_chat = getattr(_tl, "chat_id", None) or conv.get("chat_id")
                        with _questions_lock:
                            _QUESTIONS[qid] = {
                                "id": qid, "chat_id": parent_chat, "question": question,
                                "options": options, "custom": custom, "lane": l,
                                "subagent": (conv.get("chat_id") if conv.get("chat_id") != parent_chat else None),
                                "answer": None}
                        yield _sse({"type": "question", "id": qid, "lane": l, "model": l,
                                    "question": question, "options": options, "custom": custom,
                                    "chat_id": parent_chat,
                                    "subagent": _QUESTIONS[qid]["subagent"]})
                        _notify("Arena Desktop", "The model is waiting for your answer.", "question")
                        answer_text = yield from _wait_for(lambda: _question_answer(qid), QUESTION_TIMEOUT)
                        with _questions_lock:
                            _QUESTIONS.pop(qid, None)
                        yield _sse({"type": "question_done", "id": qid, "lane": l,
                                    "answer": answer_text or ""})
                        if answer_text:
                            ok, status, output = True, "ok", f'The user answered: "{answer_text}"'
                        else:
                            ok, status = False, "timeout"
                            output = ("The user did not answer in time. Proceed with your best "
                                      "judgment and state the assumption you made.")
                            answer_text = ""
                    outcomes.append((call, status, output))
                    conv.setdefault("tools", []).append(
                        {"tool": "ask_user", "summary": info["summary"], "lane": l, "diff": None,
                         "ok": ok, "status": status, "question": question, "options": options,
                         "answer": answer_text})
                    yield _sse({"type": "tool_result", "model": l, "tool": "ask_user",
                                "ok": ok, "status": status, "output": (output or "")[:4000]})
                    continue
                if call["name"] == "propose_plan":
                    pparams = call.get("params") or {}
                    plan_text = str(pparams.get("plan") or pparams.get("content") or pparams.get("text") or "").strip()
                    first_line = " ".join((plan_text.splitlines() or [""])[0].split())[:120]
                    info = {"tool": "propose_plan", "model": l, "name": "Plan",
                            "summary": "Plan: " + (first_line or "\u2026"),
                            "inside": True, "path": plan_text[:400]}
                    yield _sse(dict(info, type="tool_call"))
                    answer_text = ""
                    if not plan_text:
                        ok, status, output = False, "error", "propose_plan needs a <plan> with the steps."
                    else:
                        qid = generate_uuidv7()
                        parent_chat = getattr(_tl, "chat_id", None) or conv.get("chat_id")
                        plan_options = ["Approve plan", "Cancel"]
                        with _questions_lock:
                            _QUESTIONS[qid] = {
                                "id": qid, "chat_id": parent_chat, "kind": "plan",
                                "question": "Proposed plan", "plan": plan_text[:4000],
                                "options": plan_options, "custom": True, "lane": l,
                                "subagent": (conv.get("chat_id") if conv.get("chat_id") != parent_chat else None),
                                "answer": None}
                        yield _sse({"type": "question", "id": qid, "lane": l, "model": l,
                                    "kind": "plan", "question": "Proposed plan", "plan": plan_text[:4000],
                                    "options": plan_options, "custom": True,
                                    "chat_id": parent_chat,
                                    "subagent": _QUESTIONS[qid]["subagent"]})
                        _notify("Arena Desktop", "The model proposed a plan for your review.", "question")
                        answer_text = yield from _wait_for(lambda: _question_answer(qid), QUESTION_TIMEOUT)
                        with _questions_lock:
                            _QUESTIONS.pop(qid, None)
                        yield _sse({"type": "question_done", "id": qid, "lane": l,
                                    "answer": answer_text or ""})
                        low = (answer_text or "").strip().lower()
                        if low == "approve plan":
                            ok, status = True, "approved"
                            output = ("The user approved your plan. Execute it now, step by step, "
                                      "keeping the set_todos checklist updated as you go.")
                        elif low == "cancel":
                            ok, status = False, "cancelled"
                            output = ("The user cancelled the plan. Make no changes; reply briefly "
                                      "and ask how they would like to proceed.")
                        elif answer_text:
                            ok, status = True, "revise"
                            output = (f'The user wants changes to the plan: "{answer_text}". '
                                      "Revise the plan accordingly and present it again with "
                                      "propose_plan - do not start editing yet.")
                        else:
                            ok, status = False, "timeout"
                            output = ("The user did not review the plan in time. Do not make changes; "
                                      "reply with the plan as plain text and finish.")
                            answer_text = ""
                    outcomes.append((call, status, output))
                    conv.setdefault("tools", []).append(
                        {"tool": "propose_plan", "summary": info["summary"], "lane": l, "diff": None,
                         "ok": ok, "status": status, "plan": plan_text[:4000], "answer": answer_text})
                    yield _sse({"type": "tool_result", "model": l, "tool": "propose_plan",
                                "ok": ok, "status": status, "output": (output or "")[:4000]})
                    continue
                if call["name"] == "set_todos":
                    tparams = call.get("params") or {}
                    raw = str(tparams.get("todos") or tparams.get("items") or tparams.get("content") or "")
                    items = _parse_todos(raw)
                    done_n = sum(1 for it in items if it["status"] == "done")
                    info = {"tool": "set_todos", "model": l, "name": "Checklist",
                            "summary": f"Checklist: {done_n}/{len(items)} done",
                            "inside": True, "path": raw[:400]}
                    yield _sse(dict(info, type="tool_call"))
                    if not items:
                        ok, status, output = False, "error", (
                            "set_todos needs a <todos> list, one step per line: "
                            "[x] done, [~] in progress, [ ] pending.")
                    else:
                        ok, status = True, "ok"
                        output = f"Checklist updated: {done_n}/{len(items)} done."
                        conv["todos"] = items
                        yield _sse({"type": "todos", "lane": l, "model": l,
                                    "chat_id": conv.get("chat_id"), "items": items})
                    outcomes.append((call, status, output))
                    conv.setdefault("tools", []).append(
                        {"tool": "set_todos", "summary": info["summary"], "lane": l, "diff": None,
                         "ok": ok, "status": status, "todos": items})
                    yield _sse({"type": "tool_result", "model": l, "tool": "set_todos",
                                "ok": ok, "status": status, "output": output})
                    continue
                if call["name"] == "delegate_task":
                    child_id = generate_uuidv7()
                    task_text = str((call.get("params") or {}).get("task") or "").strip()
                    info = {"tool": "delegate_task", "model": l, "name": "Sub-agent",
                            "summary": "Sub-agent: " + (" ".join(task_text.split())[:120] or "task"),
                            "child_id": child_id, "inside": True, "path": task_text[:400]}
                    yield _sse(dict(info, type="tool_call"))
                    if not conv.get("allow_delegate"):
                        ok, status = False, "error"
                        output = "delegate_task is not available inside a sub-agent; do the work directly."
                        extra = {"child_id": child_id}
                    else:
                        partner = _parallel_partner(calls[l], call, precomputed)
                        if partner is not None:
                            ok, status, output, extra = yield from _run_parallel_research(
                                client, conv, call, partner, l, child_id, precomputed)
                        else:
                            ok, status, output, extra = yield from _run_subagent_scheduled(client, conv, call, l, child_id)
                    outcomes.append((call, status, output))
                    if extra.get("mode") == "work":
                        conv.pop("_output_cache", None)  # child may have edited files
                    conv.setdefault("tools", []).append(
                        {"tool": "delegate_task", "summary": info["summary"], "lane": l,
                         "diff": None, "ok": ok, "status": status,
                         "child_id": extra.get("child_id"), "model": extra.get("model"),
                         "mode": extra.get("mode")})
                    yield _sse({"type": "tool_result", "model": l, "tool": "delegate_task",
                                "child_id": extra.get("child_id"), "ok": ok, "status": status,
                                "output": (output or "")[:4000]})
                    continue
                if call["name"] == "delete_subagent":
                    dparams = call.get("params") or {}
                    target_id = str(dparams.get("child_id") or dparams.get("chat_id")
                                    or dparams.get("id") or "").strip()
                    info = {"tool": "delete_subagent", "model": l, "name": "Sub-agent",
                            "summary": "Delete sub-agent chat", "child_id": target_id,
                            "inside": True, "path": target_id[:64]}
                    yield _sse(dict(info, type="tool_call"))
                    if not conv.get("allow_delegate"):
                        ok, status = False, "error"
                        output = "delete_subagent is not available inside a sub-agent."
                    elif not target_id or not _validate_chat_id(target_id):
                        ok, status = False, "error"
                        output = ("Pass the sub-agent chat id shown at the start of the "
                                  "delegate_task result: <child_id>...</child_id>.")
                    else:
                        child = _load_chat(target_id) or {}
                        if str(child.get("parent_id") or "") != str(conv.get("chat_id") or ""):
                            ok, status = False, "error"
                            output = ("That chat is not one of your sub-agents in this "
                                      "conversation, so it was not deleted.")
                        else:
                            ok, output = _delete_chat_everywhere(client, target_id, child)
                            status = "ok" if ok else "error"
                    outcomes.append((call, status, output))
                    conv.setdefault("tools", []).append(
                        {"tool": "delete_subagent", "summary": info["summary"], "lane": l,
                         "diff": None, "ok": ok, "status": status, "child_id": target_id})
                    yield _sse({"type": "tool_result", "model": l, "tool": "delete_subagent",
                                "child_id": target_id, "ok": ok, "status": status,
                                "output": (output or "")[:4000]})
                    if ok:
                        yield _sse({"type": "chats_changed"})
                    continue
                allowed = conv.get("allowed_tools")
                if allowed is not None and call["name"] not in allowed:
                    entry_ro = mcp_tools.get(call["name"])
                    mcp_read_only = bool(entry_ro and (entry_ro.get("annotations") or {}).get("readOnlyHint") is True)
                    if not mcp_read_only:
                        info = {"tool": call["name"], "model": l, "inside": True,
                                "summary": f"{call['name']} (read-only sub-agent)"}
                        yield _sse(dict(info, type="tool_call"))
                        ok, output = False, ""
                        status = "blocked: this sub-agent is read-only (research mode)"
                        outcomes.append((call, status, output))
                        conv.setdefault("tools", []).append(
                            {"tool": call["name"], "summary": info.get("summary"), "lane": l,
                             "diff": None, "ok": ok, "status": status})
                        yield _sse({"type": "tool_result", "model": l, "tool": call["name"],
                                    "ok": ok, "status": status, "output": ""})
                        continue
                if call["name"] in ("desktop_list_connector_tools", "request_desktop_connector", "desktop_call_connector_tool"):
                    cparams = call.get("params") or {}
                    c_slug = str(cparams.get("connector") or cparams.get("service") or "").strip()
                    t0 = time.time()
                    if call["name"] == "desktop_list_connector_tools":
                        info = {
                            "tool": call["name"], "model": l, "mcp": True,
                            "server": c_slug or "desktop_connectors", "mcp_tool": f"list_tools ({c_slug})",
                            "name": f"list_tools · {c_slug or 'connectors'}",
                            "summary": f"Desktop Connector: inspect {c_slug}",
                            "rel": c_slug, "path": json.dumps({"connector": c_slug}, ensure_ascii=False), "inside": True,
                        }
                        yield _sse(dict(info, type="tool_call"))
                        res_obj = DESKTOP_CONNECTORS.list_connector_tools(c_slug)
                        ok = res_obj.get("status") in ("enabled", "disabled")
                        status = "ok" if ok else "error"
                        output = json.dumps(res_obj, ensure_ascii=False)
                    elif call["name"] == "request_desktop_connector":
                        reason = str(cparams.get("reason") or "Needed to complete your request.").strip()
                        c_info = DESKTOP_CONNECTORS.get_connector_info(c_slug)
                        c_title = (c_info or {}).get("title") or c_slug
                        info = {
                            "tool": call["name"], "model": l, "mcp": True,
                            "server": c_slug or "desktop_connectors", "mcp_tool": f"enable · {c_slug}",
                            "name": f"enable · {c_slug}",
                            "summary": f"Request to enable Desktop Connector: {c_title}",
                            "rel": c_slug, "path": json.dumps({"connector": c_slug, "reason": reason}, ensure_ascii=False), "inside": True,
                        }
                        yield _sse(dict(info, type="tool_call"))
                        if c_info is None:
                            res_obj = DESKTOP_CONNECTORS.list_connector_tools(c_slug)
                            ok, status, output = False, "error", json.dumps(res_obj, ensure_ascii=False)
                        elif c_info.get("enabled"):
                            res_obj = DESKTOP_CONNECTORS.list_connector_tools(c_slug)
                            res_obj["status"] = "already_enabled"
                            ok, status, output = True, "ok", json.dumps(res_obj, ensure_ascii=False)
                        else:
                            ask_info = {
                                "tool": "request_desktop_connector",
                                "permission_type": "enable_connector",
                                "category": "Desktop Connector",
                                "title": f"Enable Desktop Connector: {c_title}?",
                                "summary": reason,
                                "description": reason,
                                "connector_slug": c_slug,
                                "connector_title": c_title,
                                "model": l,
                                "lane": l,
                                "inside": True,
                                "chat_id": getattr(_tl, "chat_id", None) or conv.get("chat_id"),
                                "path": f"Connector: {c_title} ({c_slug})",
                            }
                            pid = BROKER.ask(dict(ask_info, mode=mode))
                            yield _sse(dict(ask_info, type="permission", id=pid, mode=mode))
                            _notify("Arena Desktop", f"Allow enabling connector '{c_title}'?", "permission")
                            decision = yield from _wait_for(lambda: BROKER.wait(pid, 0), 300)
                            if not decision:
                                BROKER.resolve(pid, "deny")
                                decision = "deny"
                            yield _sse({"type": "permission_done", "id": pid, "decision": decision})
                            if decision in ("allow", "always"):
                                DESKTOP_CONNECTORS.set_enabled(c_slug, True)
                                res_obj = DESKTOP_CONNECTORS.list_connector_tools(c_slug)
                                res_obj["status"] = "enabled_by_user"
                                res_obj["message"] = f"User enabled Desktop connector '{c_slug}'. Call its tools now with desktop_call_connector_tool."
                                ok, status, output = True, "ok", json.dumps(res_obj, ensure_ascii=False)
                            else:
                                ok, status = False, "denied by the user"
                                output = json.dumps({
                                    "connector": c_slug,
                                    "status": "declined_by_user",
                                    "message": f"The user kept Desktop connector '{c_slug}' disabled. Continue without it.",
                                }, ensure_ascii=False)
                    else:
                        c_tool = str(cparams.get("tool") or "").strip()
                        raw_targs = cparams.get("arguments") or "{}"
                        if isinstance(raw_targs, str):
                            try:
                                targs = json.loads(raw_targs)
                            except Exception:
                                targs = {}
                        elif isinstance(raw_targs, dict):
                            targs = raw_targs
                        else:
                            targs = {}
                        info = {
                            "tool": call["name"], "model": l, "mcp": True,
                            "server": c_slug, "mcp_tool": c_tool or call["name"],
                            "name": f"{c_slug} · {c_tool}" if c_slug and c_tool else (c_tool or call["name"]),
                            "summary": f"Desktop Connector {c_slug}: {c_tool}",
                            "rel": c_slug, "path": json.dumps(targs, ensure_ascii=False)[:4000], "inside": True,
                        }
                        yield _sse(dict(info, type="tool_call"))
                        c_info = DESKTOP_CONNECTORS.get_connector_info(c_slug)
                        if not c_info or not c_info.get("enabled"):
                            output = DESKTOP_CONNECTORS.call_connector_tool(c_slug, c_tool, targs)
                            ok, status = False, "disabled"
                        else:
                            ro = DESKTOP_CONNECTORS.is_tool_read_only(c_slug, c_tool)
                            # In Battle / Side-by-Side, mutating external connector calls ask for confirmation
                            need_ask = (dual and not ro)
                            answer = "allow"
                            if need_ask:
                                ask_mut = dict(info, title=f"{'Option ' + l.upper()}: run {c_slug}.{c_tool}?",
                                               category="Desktop Connector")
                                pid = BROKER.ask(dict(ask_mut, mode=mode))
                                yield _sse(dict(ask_mut, type="permission", id=pid, mode=mode))
                                answer = yield from _wait_for(lambda: BROKER.wait(pid, 0), 300)
                                if not answer:
                                    BROKER.resolve(pid, "deny")
                                    answer = "deny"
                                yield _sse({"type": "permission_done", "id": pid, "decision": answer})
                            else:
                                ptool = "read_file" if ro else "run_cmd"
                                answer = yield from _permit(mode, ptool, info)
                            if answer in ("allow", "always"):
                                output = DESKTOP_CONNECTORS.call_connector_tool(c_slug, c_tool, targs)
                                ok = '"status": "error"' not in output
                                status = "ok" if ok else "error"
                            else:
                                ok, output, status = False, "", "denied by the user"
                    dur_ms = int((time.time() - t0) * 1000)
                    outcomes.append((call, status, output))
                    conv.setdefault("tools", []).append(
                        {"tool": call["name"], "summary": info.get("summary"), "lane": l,
                         "diff": None, "ok": ok, "status": status, "duration_ms": dur_ms})
                    yield _sse({"type": "tool_result", "model": l, "tool": call["name"],
                                "rel": info.get("rel"), "ok": ok, "status": status,
                                "duration_ms": dur_ms, "output": (output or "")[:4000]})
                    continue
                mcp_entry = mcp_tools.get(call["name"])
                mcp_args = None
                mcp_error = None
                if mcp_entry:
                    try:
                        mcp_args = agent.coerce_mcp_arguments(call, mcp_entry.get("input_schema"))
                        args_display = json.dumps(mcp_args, ensure_ascii=False)[:4000]
                    except ValueError as e:
                        mcp_error = str(e)
                        args_display = str(call.get("params") or {})[:4000]
                    info = {
                        "tool": call["name"], "model": l, "mcp": True,
                        "server": mcp_entry["server"], "mcp_tool": mcp_entry["tool"],
                        "summary": f"MCP {mcp_entry['server']}: {mcp_entry['tool']}",
                        "rel": mcp_entry["server"], "path": args_display, "inside": False,
                    }
                else:
                    info = dict(tools[l].describe(call), model=l)
                yield _sse(dict(info, type="tool_call"))
                if mcp_entry:
                    if mcp_error:
                        ok, output, status = False, mcp_error, "error"
                    else:
                        annotations = mcp_entry.get("annotations") or {}
                        permission_tool = "read_file" if annotations.get("readOnlyHint") is True else "run_cmd"
                        answer = yield from _permit(mode, permission_tool, info)
                        if answer == "allow":
                            try:
                                output = CONNECTORS.call(call["name"], mcp_args or {})
                                ok = not str(output).startswith(("MCP Error:", "Error: MCP tool"))
                            except Exception as e:
                                ok, output = False, f"{type(e).__name__}: {e}"
                            status = "ok" if ok else "error"
                        else:
                            ok, output = False, ""
                            status = ("blocked: plan mode is read-only" if mode == "plan" else "blocked by safety rules") \
                                if answer == "blocked" else "denied by the user"
                elif call["name"] not in permissions.KIND:
                    ok, output = tools[l].run(call)
                    status = "error"
                else:
                    answer = yield from _permit(mode, call["name"], info)
                    if answer == "allow":
                        if call["name"] in ("write_file", "edit_file", "delete"):
                            _checkpoint_capture(conv, l, info)
                        ok, output = tools[l].run(call)
                        status = "ok" if ok else "error"
                        if call["name"] == "run_cmd":
                            conv.pop("_output_cache", None)
                        if ok and call["name"] in ("write_file", "edit_file", "delete"):
                            _invalidate_read_cache(conv, info)
                    else:
                        ok, output = False, ""
                        status = ("blocked: plan mode is read-only" if mode == "plan" else "blocked by safety rules") \
                            if answer == "blocked" else "denied by the user"
                outcomes.append((call, status, output))
                conv.setdefault("tools", []).append({"tool": call["name"], "summary": info.get("summary"), "lane": l,
                                                     "diff": info.get("diff"), "ok": ok, "status": status})
                yield _sse({"type": "tool_result", "model": l, "tool": call["name"], "rel": info.get("rel"), "ok": ok,
                            "status": status, "output": (output or "")[:4000]})
        budget.used_outcomes([item for l in lanes for item in results[l]])
        if _stopped():
            break
        if rnd == agent.MAX_ROUNDS:
            yield _sse({"type": "notice",
                        "text": f"Stopped after {agent.MAX_ROUNDS} tool rounds. "
                                f"{budget.summary()} Send 'continue' to keep going."})
            break
        if dual:
            lane_dirs = {l: (tools[l].out or root) / agent.ARTIFACTS_DIR for l in lanes}
            content = agent.format_lane_results(results, artifact_dirs=lane_dirs)
        else:
            content = agent.format_results(results["a"], artifact_dir=root / agent.ARTIFACTS_DIR)
        if loop_notes:
            content += "\n" + "\n".join(loop_notes)
            loop_notes = []
        # The same line in every round: how much budget is left, and the two
        # rules that make one request do the work of several. It turns into a
        # "finish now" note by itself on the last rounds.
        content += "\n" + budget.note()
        for l in lanes:
            total[l] += "\n\n"
        yield _sse({"type": "round", "n": rnd + 1})
    if budget.rounds:
        # What the turn cost, where the user can see it and where a log can be
        # read later: requests spent, calls carried, how many rode in batches.
        yield _sse({"type": "agent", "stage": f"Requests spent: {budget.rounds} of {budget.max_rounds}",
                    "message": budget.summary() or "", **budget.stats()})
        LOG.info("agent economy: chat=%s %s", str(conv.get("chat_id") or "")[:8], budget.summary())
    # A model that only ever replied with tool tags (or whose final round
    # came back empty) must not leave a blank answer behind: say what was
    # done and how to continue, in the answer text itself.
    for l in lanes:
        used = [t.get("tool") for t in (conv.get("tools") or []) if t.get("lane") == l]
        if used and not agent.strip_tool_calls(total[l]).strip():
            names = ", ".join(dict.fromkeys(used))
            note = (f"The model finished without a final message after using tools ({names}). "
                    "Its changes are in the selected folder. Send 'continue' to ask it to finish or summarize.")
            prefix = "\n\n" if total[l].strip() else ""
            total[l] = total[l] + prefix + note
            yield _sse({"type": "text", "model": l, "text": prefix + note})
    return total


def _model_name(model_id):
    """Display name for a model id from the cached catalog (None when unknown)."""
    if not model_id:
        return None
    stack = [_catalog_models()]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if cur.get("model_id", cur.get("id")) == model_id and cur.get("name"):
                return cur["name"]
            stack.extend(v for v in cur.values() if isinstance(v, (dict, list)))
        elif isinstance(cur, list):
            stack.extend(cur)
    return None


# ---------- file attachments (Arena storage) ----------

_ATTACHMENT_EXT_MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".pdf": "application/pdf",
    ".txt": "text/plain", ".md": "text/markdown", ".csv": "text/csv",
    ".html": "text/html", ".htm": "text/html", ".xml": "text/xml",
    ".css": "text/css", ".js": "text/javascript", ".mjs": "text/javascript",
    ".json": "application/json",
}


def _attachment_media_type(filename: str, declared: str) -> str:
    """Resolve a file's media type the way Arena's uploader does (extension wins for text kinds)."""
    ext = Path(filename or "").suffix.lower()
    by_ext = _ATTACHMENT_EXT_MIME.get(ext)
    declared = (declared or "").split(";", 1)[0].strip().lower()
    if by_ext and (not declared or declared in ("application/octet-stream", "text/plain")
                   or by_ext.startswith("text/") or by_ext == "application/json"):
        return by_ext
    return declared or by_ext or "application/octet-stream"


def _sniff_attachment_media_type(data: bytes) -> Optional[str]:
    """Identify binary attachments from content, not from a spoofable name."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    return None


def _prepare_image_upload(filename: str, media_type: str, data: bytes):
    """Validate and, only when needed, normalise an image before Arena storage.

    Returns ``(filename, media_type, data, metadata, error)``.  Ordinary PNG,
    JPEG and WebP screenshots are returned byte-for-byte.  A transcode is
    reserved for a wrong content-declared type, an EXIF rotation that Arena
    may ignore, colour modes many model gateways reject, an unsupported
    still-image format, or extreme dimensions.  Metadata is diagnostic only:
    format/dimensions/mode and reason codes, never file content or secrets.
    """
    sniffed = _sniff_attachment_media_type(data)
    if sniffed == "application/pdf":
        return filename, sniffed, data, {"format": "PDF", "normalized": False}, None
    if sniffed and sniffed.startswith("image/"):
        media_type = sniffed
    elif media_type.startswith("image/"):
        return filename, media_type, data, None, (
            "That file does not look like a supported PNG, JPEG, WebP or GIF image. "
            "Save the screenshot again in one of those formats and attach it.")
    else:
        return filename, media_type, data, None, None

    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
    except Exception:
        # Pillow is a packaged dependency, but do not make uploads unusable
        # in a source checkout where it has not been installed yet.
        return filename, media_type, data, {"normalized": False, "inspection": "unavailable"}, None

    ext_by_media = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            fmt = (image.format or "").upper()
            width, height = image.size
            mode = image.mode or ""
            animated = bool(getattr(image, "is_animated", False) and getattr(image, "n_frames", 1) > 1)
            orientation = None
            try:
                orientation = image.getexif().get(274)
            except Exception:
                orientation = None
            meta = {
                "format": fmt or media_type.rsplit("/", 1)[-1].upper(),
                "width": width,
                "height": height,
                "mode": mode,
                "animated": animated,
                "normalized": False,
            }
            if animated:
                return filename, media_type, data, meta, None

            reasons = []
            if fmt not in {"PNG", "JPEG", "WEBP", "GIF"}:
                reasons.append("unsupported_format")
            if orientation not in (None, 1):
                reasons.append("exif_orientation")
            if mode in {"CMYK", "YCCK", "P", "PA", "LA", "La", "I", "I;16", "F"}:
                reasons.append("colour_mode")
            extreme = max(width, height) > 8192 or (width * height) > 50_000_000
            if extreme:
                reasons.append("extreme_dimensions")

            expected_ext = ext_by_media.get(media_type)
            current_ext = Path(filename or "").suffix.lower()
            if expected_ext and current_ext not in ({".jpg", ".jpeg"} if expected_ext == ".jpg" else {expected_ext}):
                filename = f"{Path(filename or 'image').stem or 'image'}{expected_ext}"
                meta["filename_corrected"] = True
            if not reasons:
                return filename, media_type, data, meta, None

            prepared = ImageOps.exif_transpose(image)
            if "transparency" in prepared.info and prepared.mode == "P":
                prepared = prepared.convert("RGBA")
            elif prepared.mode in {"CMYK", "YCCK"}:
                prepared = prepared.convert("RGB")
            elif prepared.mode in {"P", "PA", "I", "I;16", "F"}:
                prepared = prepared.convert("RGB")
            elif prepared.mode in {"LA", "La"}:
                prepared = prepared.convert("RGBA")
            if extreme:
                prepared.thumbnail((4096, 4096), Image.Resampling.LANCZOS)

            use_jpeg = fmt == "JPEG" and prepared.mode not in {"RGBA", "LA", "PA"}
            output = io.BytesIO()
            if use_jpeg:
                if prepared.mode != "RGB":
                    prepared = prepared.convert("RGB")
                prepared.save(output, format="JPEG", quality=92, optimize=True)
                media_type = "image/jpeg"
                out_ext = ".jpg"
            else:
                prepared.save(output, format="PNG", optimize=True)
                media_type = "image/png"
                out_ext = ".png"
            filename = f"{Path(filename or 'image').stem or 'image'}{out_ext}"
            meta.update({"normalized": True, "reasons": reasons,
                         "output_width": prepared.width, "output_height": prepared.height,
                         "output_mode": prepared.mode})
            return filename, media_type, output.getvalue(), meta, None
    except UnidentifiedImageError:
        return filename, media_type, data, None, (
            "That image could not be read. Save it again as PNG or JPEG and attach the new file.")
    except Exception:
        return filename, media_type, data, None, (
            "That image appears to be damaged or uses an unsupported encoding. "
            "Save it again as PNG or JPEG and attach the new file.")


def _validate_upload(kind: str, media_type: str, size: int, modality: str) -> Optional[str]:
    """Mirror Arena's attachment rules; returns a friendly refusal or None."""
    if kind == "agent":
        if media_type not in contracts.AGENT_ATTACHMENT_MIME_TYPES:
            return ("Agent Mode accepts PNG, WebP, JPEG, GIF, PDF, TXT, MD, CSV, HTML, XML, CSS, JS and JSON files.")
        if media_type == "application/pdf" and size > contracts.AGENT_PDF_MAX_BYTES:
            return "PDF files can be up to 10 MB in Agent Mode."
        if size > contracts.AGENT_ATTACHMENT_MAX_BYTES:
            return "Files can be up to 25 MB in Agent Mode."
        return None
    if media_type not in contracts.EVAL_ATTACHMENT_MIME_TYPES:
        return ("This mode accepts PNG, JPEG, WebP and PDF files. "
                "Agent Mode accepts more file types.")
    limit = (contracts.VIDEO_ATTACHMENT_MAX_BYTES if modality == "video"
             else contracts.EVAL_ATTACHMENT_MAX_BYTES)
    if size > limit:
        return f"Files can be up to {limit // (1024 * 1024)} MB here."
    return None


def _storage_put(upload_url: str, data: bytes, media_type: str) -> Optional[str]:
    """PUT bytes to Arena's presigned storage URL; returns an error or None.

    When Python's own HTTP stack cannot reach the storage host (system
    proxy, TLS inspection, IPv6 black holes — the classic "photo rejected"
    report while the website uploads fine), the arena.ai WebView2 window
    retries the very same presigned PUT through Chromium, which shares the
    user's network path with the website.
    """
    error = None
    try:
        resp = requests.put(upload_url, data=data,
                            headers={"Content-Type": media_type}, timeout=180)
    except requests.RequestException as e:
        _tl.upload_storage_status = 0
        # Request exception strings can embed the presigned URL.  Surface the
        # failure class only; diagnostics keeps status/stage separately.
        error = f"Upload failed ({type(e).__name__}). Check the connection and try again."
        resp = None
    if resp is not None:
        _tl.upload_storage_status = resp.status_code
        if resp.status_code in (200, 201, 204):
            return None
        error = f"Arena storage refused the upload (HTTP {resp.status_code})."
    engine = globals().get("ENGINE")
    if engine is not None and _engine_on():
        via = engine.put_bytes(upload_url, data, media_type)
        status = via.get("status") if isinstance(via, dict) else 0
        _tl.upload_storage_status = status or _tl.upload_storage_status
        if via.get("ok"):
            LOG.info("storage PUT succeeded through the arena.ai window")
            return None
        LOG.info("storage PUT via window failed: %s", via.get("error"))
    return error


@app.route("/api/uploads", methods=["POST"])
def api_uploads():
    """Upload one attachment to Arena's storage, exactly like arena.ai's composer.

    kind=evaluation: presigned PUT + signed read URL -> {name, contentType, url}.
    kind=agent: content-addressed PUT -> {filename, mediaType, url} where url
    is Arena's /api/chat/workspace/cas/user/<sha256> path the Agent reads.
    """
    kind = (request.form.get("kind") or "evaluation").strip().lower()
    if kind not in ("evaluation", "agent"):
        kind = "evaluation"
    modality = (request.form.get("modality") or "").strip().lower()
    upload = request.files.get("file")
    diag = {
        "id": uuid.uuid4().hex[:10],
        "kind": kind,
        "app_mode": request.form.get("app_mode") or "",
        "modality": modality,
        "source": request.form.get("source") or "",
        "attempt": request.form.get("attempt") or 1,
        "declared_type": (upload.mimetype or "") if upload is not None else "",
        "extension": Path(upload.filename or "").suffix if upload is not None else "",
    }

    def fail(stage, status, code, message, arena_status=None, storage_status=None):
        entry = _record_upload_diagnostic(
            diag, stage=stage, outcome="error", http_status=status, code=code,
            arena_status=arena_status, storage_status=storage_status)
        return jsonify({"error": message, "code": code,
                        "diagnostic_id": entry["id"], "stage": stage}), status

    def succeed(payload, arena_status=None, storage_status=None):
        entry = _record_upload_diagnostic(
            diag, stage="complete", outcome="ok", http_status=200, code="ok",
            arena_status=arena_status, storage_status=storage_status)
        payload = dict(payload)
        payload["diagnostic_id"] = entry["id"]
        payload["stage"] = "complete"
        return jsonify(payload)

    client = get_client()
    if not _signed_in_somewhere(client):
        return fail("auth", 401, "auth", "Not signed in. Press Sign in first.")
    if upload is None:
        return fail("received", 400, "bad_request", "No file was sent.")
    filename = Path(upload.filename or "file").name or "file"
    data = upload.read()
    diag["bytes_in"] = len(data)
    diag["bytes_out"] = len(data)
    diag["detected_type"] = _sniff_attachment_media_type(data) or ""
    if not data:
        return fail("sniff", 400, "bad_request", "That file is empty.")
    media_type = _attachment_media_type(filename, upload.mimetype or "")
    diag["resolved_type"] = media_type
    filename, media_type, data, image_meta, preparation_error = _prepare_image_upload(filename, media_type, data)
    diag["resolved_type"] = media_type
    diag["bytes_out"] = len(data)
    diag["image"] = image_meta
    if preparation_error:
        return fail("prepare", 400, "invalid_image", preparation_error)
    refusal = _validate_upload(kind, media_type, len(data), modality)
    if refusal:
        return fail("validate", 400, "unsupported_attachment", refusal)
    if kind == "agent":
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
        minted, error, arena_status = _arena_post_json(
            contracts.PATHS["storage_agent_upload_url"],
            {"hash": digest, "contentType": media_type, "size": len(data)}, timeout=60)
        if error or not isinstance(minted, dict):
            return fail("mint_upload", 502, "arena_upload",
                        error or "Arena did not accept the file.", arena_status=arena_status)
        LOG.info("agent upload mint response keys=%s key=%s digest=%s",
                 sorted(minted.keys()) if isinstance(minted, dict)
                 else type(minted).__name__,
                 str(minted.get("key") or "")[:80], digest[:24])
        deduped = not minted.get("uploadUrl")
        if deduped:
            # CAS dedupe: the identical blob is already stored for this
            # account, so Arena mints no PUT URL.  That is a success — the
            # Agent reads the file by its content hash either way.
            if not (minted.get("alreadyExists") or minted.get("already_exists")
                    or minted.get("exists") or minted.get("key")):
                return fail("mint_upload", 502, "arena_upload",
                            "Arena did not accept the file.", arena_status=arena_status)
        else:
            _tl.upload_storage_status = None
            put_error = _storage_put(minted["uploadUrl"], data, media_type)
            storage_status = getattr(_tl, "upload_storage_status", None)
            if put_error:
                return fail("storage_put", 502, "arena_upload", put_error,
                            arena_status=arena_status, storage_status=storage_status)
        # v6.12.4: the evaluation flow (and Arena's own composer) finishes an
        # upload by asking for a signed read URL; that call is what registers
        # the blob in Arena's read registry.  Without it the CAS object stays
        # invisible: the transcript thumbnail 404s and the agent runtime kills
        # the turn that carries the file part, with zero content.
        payload = _agent_upload_payload(filename, media_type, digest,
                                        len(data), image_meta, minted)
        if deduped:
            payload["deduped"] = True
        # v6.12.7: no finalize call and no signed-URL riding - the website's
        # agent path does neither.  The mint key travels to the composer and
        # back inside the attachment, and build_append_body binds it into
        # message.metadata.uploads; that binding is what makes the runtime
        # resolve the file part.
        LOG.info("agent upload: PUT complete; key present=%s",
                 bool(minted.get("key")))
        return succeed(payload, arena_status=arena_status,
                       storage_status=storage_status)
    minted, error, arena_status = _arena_post_json(
        contracts.PATHS["storage_upload_url"],
        {"fileName": filename, "contentType": media_type}, timeout=60)
    if error or not isinstance(minted, dict) or not minted.get("uploadUrl") or not minted.get("key"):
        return fail("mint_upload", 502, "arena_upload",
                    error or "Arena did not accept the file.", arena_status=arena_status)
    _tl.upload_storage_status = None
    put_error = _storage_put(minted["uploadUrl"], data, media_type)
    storage_status = getattr(_tl, "upload_storage_status", None)
    if put_error:
        return fail("storage_put", 502, "arena_upload", put_error,
                    arena_status=arena_status, storage_status=storage_status)
    signed, error, signed_status = _arena_post_json(
        contracts.PATHS["storage_signed_url"], {"key": minted["key"]}, timeout=60)
    if error or not isinstance(signed, dict) or not signed.get("url"):
        return fail("signed_url", 502, "arena_upload",
                    error or "Arena did not return a file link.",
                    arena_status=signed_status, storage_status=storage_status)
    return succeed({"ok": True, "kind": "evaluation", "name": filename, "filename": filename,
                    "contentType": media_type, "mediaType": media_type,
                    "url": signed["url"], "size": len(data), "image": image_meta},
                   arena_status=signed_status, storage_status=storage_status)


def _log_file_parts(payload, where: str) -> None:
    """Log the file parts of an append body (v6.12.3 diagnostics)."""
    try:
        parts = ((payload or {}).get("payload") or {}).get("message", {}).get("parts") or []
        fp = [pp for pp in parts if isinstance(pp, dict) and pp.get("type") == "file"]
        mu = (((payload or {}).get("payload") or {}).get("message", {})
              .get("metadata", {}).get("uploads") or [])
        if fp or mu:
            LOG.info("native append file parts (%s): %s | metadata.uploads "
                     "count=%d keys_present=%s", where,
                     json.dumps(fp, ensure_ascii=False)[:600], len(mu),
                     all(isinstance(u, dict) and u.get("key") for u in mu))
    except Exception:
        LOG.exception("file part logging failed")


def _agent_upload_payload(filename, media_type, digest, size, image_meta, minted) -> dict:
    """The client-facing result of an Agent-Mode upload (v6.12.3).

    Every extra field Arena's CAS mint returns travels to the composer and
    back into the file part: the runtime rejects parts that lack the
    validated upload metadata, and the mint response is the only place we
    can observe it.
    """
    payload = {"ok": True, "kind": "agent", "filename": filename,
               "mediaType": media_type, "contentType": media_type,
               "name": filename, "url": f"/api/chat/workspace/cas/user/{digest}",
               "size": size, "hash": digest, "image": image_meta}
    if isinstance(minted, dict):
        # v6.12.5: Arena's mint answer names the object key, and the key IS
        # the read path below /api/chat/workspace/ (observed in the wild:
        # "cas/users/<account>/<digest>").  The historical
        # /api/chat/workspace/cas/user/<digest> shape was a guess that the
        # agent runtime cannot resolve - every file part built from it died
        # inside the turn.
        # v6.12.7: the part url is always the hash path; the mint key rides
        # alongside as its own field and lands in metadata.uploads.
        payload["url"] = f"/api/chat/workspace/cas/user/{digest}"
    if isinstance(minted, dict):
        for key, val in minted.items():
            if key in ("uploadUrl",) or key in payload:
                continue
            if isinstance(val, (str, int, float, bool, dict, list)):
                payload[key] = val
    return payload


def _is_arena_cas_url(url: str) -> bool:
    """True for urls the Arena agent runtime can actually read (v6.12.4).

    That is Arena's own content-addressed storage paths, or any https URL
    (a signed R2 read URL falls back into this set when the CAS probe
    fails).  A local preview link or a stale draft makes Arena's agent
    runtime die inside the turn with its generic "Something went wrong" -
    the append itself looks perfectly valid, so the refusal is only
    visible as a dead turn.
    """
    u = (url or "").strip()
    origin = contracts.ORIGIN.rstrip("/")
    if u.startswith(origin + "/"):
        u = u[len(origin):]
    return u.startswith("/api/chat/workspace/cas/") or u.startswith("https://")


def _request_attachments(data: dict, native_agent_files: bool):
    """Sanitize client-supplied attachments into wire shape for this turn.

    Returns (attachments, error). Evaluation entries are experimental
    attachments {name, contentType, url}; native Agent entries are file
    parts {filename, mediaType, url} handled by native_agent.user_message.
    """
    raw = data.get("attachments") if isinstance(data.get("attachments"), list) else []
    out = []
    total = 0
    for item in raw[:contracts.AGENT_ATTACHMENTS_MAX_PER_TURN]:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        name = str(item.get("name") or item.get("filename") or "file")[:200]
        media = str(item.get("contentType") or item.get("mediaType") or "").split(";", 1)[0].strip().lower()
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if not isinstance(url, str) or not url or not media:
            return None, "One attachment is missing its upload link. Remove it and attach the file again."
        total += max(0, size)
        if native_agent_files:
            if media not in contracts.AGENT_ATTACHMENT_MIME_TYPES:
                return None, ("Agent Mode cannot take this file type (Arena refuses video, "
                              "audio and most binaries inside an agent turn). Remove the "
                              "attachment, or send it in a Battle/Video chat instead.")
            if not _is_arena_cas_url(url):
                return None, ("One attachment's upload link is stale or local - the agent "
                              "could not read it and the turn would die. Remove the file "
                              "and attach it again.")
            entry = {"filename": name, "mediaType": media, "url": url, "size": size}
            if isinstance(item.get("key"), str) and item["key"]:
                entry["key"] = item["key"]  # v6.12.7: metadata.uploads binding
            out.append(entry)
        else:
            out.append({"name": name, "contentType": media, "url": url, "size": size})
    if native_agent_files and total > contracts.AGENT_ATTACHMENTS_MAX_BYTES_PER_TURN:
        return None, "Agent Mode accepts up to 50 MB of files per message."
    return out, None


@app.route("/api/chat", methods=["POST"])
def api_chat():
    # Selection resolution still touches a few module-level Fields, so the
    # short synchronous setup is serialized; the returned SSE generators
    # then run fully in parallel, one thread per chat.
    with _chat_setup_lock:
        return _api_chat_impl()


GOOGLE_ENGINE = None  # set by desktop.py: the google.com WebView driver
GOOGLE_ACCOUNTS_FILE = lambda: CHATS_DIR.parent / "google_accounts.json"  # type: ignore[assignment]


@_diag_trace
def _google_engine():
    """The Google driver, or None in a build without the desktop windows."""
    return GOOGLE_ENGINE

_GOOGLE_HTTP_ACCOUNT = {"key": None, "at": 0.0, "info": None}
_GOOGLE_ACCOUNT_TTL = 45.0  # seconds: a status poll must not hammer Google


@_diag_trace
def _google_current_cookie() -> str:
    """The cookie header of the Google account in use, or "" when none."""
    store = _google_accounts_load()
    record = None
    for acc in store.get("accounts") or []:
        if isinstance(acc, dict) and acc.get("id") == store.get("current"):
            record = acc
            break
    if record is not None and not record.get("cookie"):
        # The account was saved by a path that failed to export the jar. The
        # window may still hold the session, so take it from there once and
        # write it back — otherwise every send and every history refresh says
        # "no Google session" while the person is visibly signed in.
        engine = _google_engine()
        if (engine is not None and getattr(engine, "window", None) is not None
                and not getattr(engine, "quiet_now", lambda: False)()):
            # engine.cookies() читает куки Edge через WebView2 на UI-потоке;
            # застрявшее окно держит GIL в ожидании DCOM и замораживает весь
            # процесс. Читаем на отдельном потоке с жёстким таймаутом.
            import threading as _threading
            _jar_box: dict = {}

            def _read_jar():
                try:
                    _jar_box["jar"] = engine.cookies(tries=1)
                except Exception:
                    _jar_box["jar"] = ""

            _t = _threading.Thread(target=_read_jar, daemon=True, name="google-jar")
            _t.start()
            _t.join(2.5)
            jar = _jar_box.get("jar", "")
            if _t.is_alive():
                LOG.info("google current cookie: jar read stalled; skipping")
                jar = ""
            if jar:
                record["cookie"] = jar
                _google_accounts_save(store)
                LOG.info("google account %s: cookie recovered from the window",
                         record.get("id"))
    accounts = [a for a in (store.get("accounts") or [])
                if isinstance(a, dict) and a.get("cookie")]
    if not accounts:
        return ""
    current = store.get("current")
    for acc in accounts:
        if acc.get("id") == current:
            return str(acc.get("cookie") or "")
    return str(accounts[0].get("cookie") or "")


@_diag_trace
def _google_http_client(hl: str = "", cookie: str = ""):
    """A ready HTTP transport, or None when there is no usable session."""
    raw = cookie or _google_current_cookie()
    if not raw:
        return None
    client_cls = getattr(google_http, "GoogleHTTP", None)
    if client_cls is None:
        return None
    try:
        return client_cls(raw, hl=(hl or str(_google_prefs().get("hl") or "ru")))
    except google_http.GoogleHTTPError:
        return None


@_diag_trace
def _google_http_account(cookie: str = "") -> dict:
    """Who Google says is signed in, over HTTP, cached for a few seconds."""
    raw = cookie or _google_current_cookie()
    if not raw:
        return {}
    key = (hash(raw), )
    now = time.time()
    cache = _GOOGLE_HTTP_ACCOUNT
    if cache.get("key") == key and now - float(cache.get("at") or 0) < _GOOGLE_ACCOUNT_TTL:
        return dict(cache.get("info") or {})
    client = _google_http_client(cookie=raw)
    if client is None:
        return {}
    try:
        info = client.account()
    except google_http.GoogleHTTPError as exc:
        LOG.info("google http account check failed: %s", exc.code)
        return {}
    except Exception:
        LOG.exception("google http account check crashed")
        return {}
    _GOOGLE_HTTP_ACCOUNT.update({"key": key, "at": now, "info": dict(info)})
    return info


# --- Supervisor mode -------------------------------------------------------
# Google AI mode has no tool protocol, and Google refuses prompts that try to
# install one. So the protocol lives on the *executor* side:
# an Arena Agent chat receives Google's answer as a brief and reports back with
# "ASK:" lines when it needs material only the planner can supply.
_ASK_RE = re.compile(r"^[ \t]*ASK(?:-PLANNER)?[ \t]*:[ \t]*(.+?)[ \t]*$", re.M | re.I)


def _supervisor_questions(text: str) -> list:
    """The questions an executor asked its planner, in order."""
    return [m.group(1).strip() for m in _ASK_RE.finditer(text or "") if m.group(1).strip()]


def _supervisor_strip_asks(text: str) -> str:
    cleaned = _ASK_RE.sub("", text or "")
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _supervisor_brief(user_message: str, brief: str, workspace: str, step: int,
                      steps: int, ru: bool = True) -> str:
    """The executor's standing orders: do exactly this, invent nothing."""
    if ru:
        head = (
            "[Arena Desktop · режим руководителя]\n"
            "Ты — исполнитель. Руководитель (Google AI mode) уже составил план, "
            "твоя работа — выполнить его на этом компьютере и вернуть результат. "
            "Не придумывай новых задач и не меняй план по своему желанию.\n\n"
            f"Запрос человека: {user_message}\n\n"
            f"Указание руководителя:\n{brief[:6000]}\n\n"
        )
        rules = (
            f"Рабочая папка: {workspace or 'не выбрана'}.\n"
            "Правила:\n"
            "1. Делай ровно то, что просит руководитель, и ничего сверх этого.\n"
            "2. Если для работы не хватает материала, который может дать только "
            "руководитель (текст, данные, решение), не выдумывай его: последней "
            "строкой ответа напиши «ASK: <вопрос>» и останови работу.\n"
            "3. Если всё сделано, верни короткий отчёт: что сделано, где лежит "
            "результат, что осталось спорным. Без «ASK» в этом случае.\n"
        )
    else:
        head = (
            "[Arena Desktop · supervisor mode]\n"
            "You are the executor. The planner (Google AI mode) has already written "
            "the plan; your job is to carry it out on this computer and report back. "
            "Do not invent extra work and do not change the plan on your own.\n\n"
            f"The person's request: {user_message}\n\n"
            f"The planner's instruction:\n{brief[:6000]}\n\n"
        )
        rules = (
            f"Working folder: {workspace or 'not chosen'}.\n"
            "Rules:\n"
            "1. Do exactly what the planner asks, nothing beyond it.\n"
            "2. If you lack material only the planner can supply (text, data, a "
            "decision), do not make it up: end your reply with a line "
            "«ASK: <question>» and stop.\n"
            "3. When the work is done, return a short report: what was done, where "
            "the result is, what is still uncertain. No «ASK» in that case.\n"
        )
    if step > 0:
        head += (f"(Итерация {step + 1} из {steps}.)\n" if ru else
                 f"(Iteration {step + 1} of {steps}.)\n")
    return head + rules


def _supervisor_followup(questions: list, answers: str, ru: bool = True) -> str:
    q = "; ".join(questions)[:600]
    if ru:
        return ("[Руководитель] Ответ на твой вопрос: " + q + "\n\n" + answers[:4000] +
                "\n\nПродолжай работу. Если снова чего-то не хватает — снова напиши "
                "«ASK: <вопрос>» последней строкой.")
    return ("[Planner] Answer to your question: " + q + "\n\n" + answers[:4000] +
            "\n\nContinue the work. If something is still missing, end with "
            "«ASK: <question>» again.")


def _supervisor_conv(chat_id: str, title: str) -> dict:
    """The agent conversation an executor chat runs in (same shape as Agent mode)."""
    return {
        "eval_id": None, "new": True, "mode": contracts.api_mode("agent"),
        "modality": contracts.api_modality("text"), "model_a": None, "model_b": None,
        "chat_id": chat_id, "title": title, "auto_model": True,
        "reasoning": {"a": "", "b": ""}, "lane_errors": {"a": [], "b": []},
        "attachments": None, "guide_sent": False, "mcp_guide_hash": None,
        "memory_hash": None, "delegate_sent": False, "previews": set(),
        "mirror_ok": True, "tools": [], "permission_mode": _perm_mode(),
    }


def _supervisor_run(client, google_chat_id: str, title: str, user_message: str,
                    brief: str, steps: int, planner, ru: bool = True):
    """Drive one Arena Agent chat as the executor; returns (report, chat_id)."""
    steps = max(1, min(int(steps or 4), 12))
    executor_id = str(uuid.uuid4())
    exec_title = ("Supervisor · " + (title or "Google AI mode task"))[:80]
    _save_chat(executor_id, title=exec_title, messages=[], mode="agent",
               modality="text", source="arena", supervisor_of=google_chat_id)
    conv = _supervisor_conv(executor_id, exec_title)
    workspace = str(_chosen_ws() or "")
    yield _sse({"type": "supervisor", "state": "started", "chat_id": executor_id,
                "title": exec_title, "steps": steps})
    instruction = _supervisor_brief(user_message, brief, workspace, 0, steps, ru)
    history = []
    report = ""
    raw = ""
    for step in range(steps):
        out = yield from _agent_run(client, instruction, conv)
        raw = (out or {}).get("a") or ""
        questions = _supervisor_questions(raw)
        clean = _supervisor_strip_asks(raw)
        history.append({"role": "assistant", "text": clean})
        if questions and step + 1 < steps and planner is not None:
            yield _sse({"type": "supervisor", "state": "asking",
                        "question": "; ".join(questions)[:400], "step": step + 1})
            answer_text = ""
            try:
                answer_text = (planner.ask("; ".join(questions)) or {}).get("text") or ""
            except Exception as exc:  # the planner being down must not lose the work
                LOG.info("supervisor: planner did not answer: %s", exc)
            if not answer_text:
                yield _sse({"type": "notice", "level": "warn",
                            "text": "Google AI mode did not answer the executor's question; "
                                    "finishing with what is already done."})
                report = clean
                break
            yield _sse({"type": "supervisor", "state": "answer",
                        "text": answer_text[:1500]})
            instruction = _supervisor_followup(questions, answer_text, ru)
            history.append({"role": "assistant", "text": "ASK: " + "; ".join(questions)})
            history.append({"role": "user", "text": answer_text})
            conv["guide_sent"] = True  # the executor already knows the tool protocol
            try:
                _save_chat(executor_id, title=exec_title, messages=history, mode="agent",
                           modality="text", source="arena", supervisor_of=google_chat_id)
            except Exception:
                LOG.exception("supervisor: saving the executor chat failed")
            continue
        report = clean or raw
        break
    if not report:
        report = _supervisor_strip_asks(raw)
    history.append({"role": "assistant", "text": report})
    try:
        _save_chat(executor_id, title=exec_title, messages=history, mode="agent",
                   modality="text", source="arena", supervisor_of=google_chat_id)
    except Exception:
        LOG.exception("supervisor: saving the executor chat failed")
    yield _sse({"type": "supervisor", "state": "done", "chat_id": executor_id,
                "title": exec_title, "report": report[:4000]})
    return report, executor_id


_GOOGLE_CONTEXT_CHARS = 1400  # how much of the previous answer rides along


def _google_plain(text: str) -> str:
    """Markdown → one line, so a follow-up can quote the previous answer."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text or "")
    text = re.sub(r"[*_`#>]+", "", text)
    return " ".join(text.split())


def _google_compose_query(message: str, history: list, hl: str = "ru") -> str:
    """Carry the thread Google will not remember itself.

    AI mode keeps conversations on Google's side, but continuing one needs
    one-shot tokens that cannot be replayed. So a follow-up is
    sent as a single query that quotes the previous exchange — otherwise
    "а подробнее?" has nothing to attach to.
    """
    pairs = [m for m in (history or [])
             if isinstance(m, dict) and m.get("role") in ("user", "assistant")
             and str(m.get("text") or "").strip()]
    if not pairs:
        return message
    ru = str(hl or "").lower().startswith("ru")
    head = "Продолжение диалога в режиме ИИ." if ru else "Continuing a conversation."
    ask = "Новый вопрос" if ru else "New question"
    q_label = "Вопрос" if ru else "Question"
    a_label = "Ответ" if ru else "Answer"
    parts = []
    budget = _GOOGLE_CONTEXT_CHARS
    for item in pairs[-2:]:
        text = _google_plain(item.get("text"))
        if len(text) > budget:
            text = text[:budget].rsplit(" ", 1)[0] + "…"
        parts.append(f"{q_label if item.get('role') == 'user' else a_label}: {text}")
        budget -= len(text)
        if budget < 200:
            break
    if not parts:
        return message
    return head + "\n" + "\n".join(parts) + f"\n\n{ask}: " + message


def _google_forget_account_cache():
    _GOOGLE_HTTP_ACCOUNT.update({"key": None, "at": 0.0, "info": None})


def _google_prefs() -> dict:
    """Settings that belong to Google AI mode alone."""
    cfg = load_config()
    prefs = cfg.get("google_prefs")
    base = {"hl": "en", "show_window": False, "keep_citations": True,
            "supervisor": False, "supervisor_steps": 6}
    if isinstance(prefs, dict):
        base.update({k: prefs[k] for k in base if k in prefs})
        for key in ("hl", "show_window", "keep_citations", "supervisor", "supervisor_steps"):
            if key in prefs:
                base[key] = prefs[key]
    return base


def _google_save_prefs(patch: dict) -> dict:
    prefs = _google_prefs()
    for key in ("hl", "show_window", "keep_citations", "supervisor", "supervisor_steps"):
        if key in patch:
            if key == "supervisor_steps":
                try:
                    prefs[key] = max(1, min(int(patch[key]), 12))
                except (TypeError, ValueError):
                    continue
            elif key == "supervisor":
                prefs[key] = bool(patch[key])
            else:
                prefs[key] = patch[key]
    cfg = load_config()
    cfg["google_prefs"] = prefs
    save_config(cfg)
    return prefs


def _google_accounts_load() -> dict:
    path = GOOGLE_ACCOUNTS_FILE()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("accounts"), list):
            return {"current": data.get("current"), "accounts": data["accounts"]}
    except (OSError, ValueError):
        pass
    return {"current": None, "accounts": []}


def _google_accounts_save(store: dict):
    path = GOOGLE_ACCOUNTS_FILE()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(store, ensure_ascii=False, indent=1), encoding="utf-8")
        path.chmod(0o600)
    except OSError:
        LOG.exception("could not save google accounts")


GOOGLE_AUTH_COOKIES = ("SID", "HSID", "SSID", "APISID", "SAPISID",
                        "__Secure-1PSID", "__Secure-3PSID", "__Secure-1PAPISID",
                        "__Secure-3PAPISID", "OSID")


def _google_cookie_pairs(raw: str) -> list:
    pairs = []
    for chunk in str(raw or "").split(";"):
        chunk = chunk.strip()
        if "=" in chunk:
            name, value = chunk.split("=", 1)
            name = name.strip()
            if name and " " not in name:
                pairs.append((name, value.strip()))
    return pairs


def _google_has_auth_cookie(raw: str) -> bool:
    """A real Google session carries at least one httpOnly auth cookie."""
    names = {name for name, _ in _google_cookie_pairs(raw)}
    return bool(names & set(GOOGLE_AUTH_COOKIES))


def _google_store_account(info: dict, added_by: str, cookie: str = "") -> dict:
    """Save a Google identity that was actually verified on the page."""
    email = str((info or {}).get("email") or "").strip()
    name = str((info or {}).get("name") or "").strip() or email
    if not email and cookie:
        # The window proved the session by its cookies but the page did not
        # name the person; ask Google directly so the card is not "email: ''".
        try:
            email = str((google_http.GoogleHTTP(cookie=cookie).account() or {}).get("email") or "")
            name = name or email
        except Exception:
            LOG.info("google account email lookup failed; keeping the session")
    store = _google_accounts_load()
    record = next((a for a in store["accounts"]
                   if email and str(a.get("email") or "").lower() == email.lower()), None)
    if record is None:
        record = {"id": "google-" + uuid.uuid4().hex[:10], "created_at": time.time()}
        store["accounts"].append(record)
    record.update({"email": email, "name": name, "added_by": added_by,
                   "verified": True, "verified_at": time.time()})
    if cookie:
        record["cookie"] = cookie
    else:
        # Never lose a working session to a silent export failure: keep the
        # cookie this account already had instead of overwriting it with "".
        LOG.info("google account %s saved without a cookie (had one: %s)",
                 record.get("id"), bool(record.get("cookie")))
    # An account with no cookie cannot answer anything, so it must not become
    # the one in use while another account still has a session.
    has_any_cookie = bool(record.get("cookie"))
    if has_any_cookie or not any(a.get("cookie") for a in store["accounts"]):
        store["current"] = record["id"]
    _google_accounts_save(store)
    return record


def _google_remember(info: dict) -> None:
    try:
        engine = _google_engine()
        if engine is not None:
            engine.remember_account(info)
    except Exception:
        LOG.debug("google remember_account failed", exc_info=True)


def _google_on_signed_in(info: dict) -> None:
    _google_remember(info)
    """Called by the window watcher the moment Google reports a session.

    The cookie jar is taken out of the window here: everything after sign-in
    runs over plain HTTPS, and an account saved without its cookies is exactly
    the broken state where the app "knows" the email but cannot ask anything.
    """
    engine = _google_engine()
    cookie = ""
    if engine is not None:
        # Read the jar while the page is still live and keep trying: WebView2
        # writes the session cookies a moment after the sign-in page settles,
        # and one early read used to save the account with no session at all
        # ("cookies: no" in the log), after which every request failed.
        for attempt in range(4):
            try:
                cookie = engine.cookies(tries=1)
            except Exception:
                LOG.exception("google window cookie export failed")
            if cookie:
                break
            time.sleep(0.7)
        if cookie and not _google_has_auth_cookie(cookie):
            LOG.info("google window jar has no auth cookie yet; waiting once more")
            time.sleep(1.2)
            try:
                again = engine.cookies(tries=1)
                if again:
                    cookie = again
            except Exception:
                LOG.exception("google window cookie re-export failed")
    try:
        record = _google_store_account(info, "window", cookie=cookie)
        LOG.info("google account verified in the window: %s (cookies: %s)",
                 info.get("email"), "yes" if cookie else "no")
        if cookie:
            LOG.info("google window cookies exported: %d bytes", len(cookie))
        else:
            LOG.info("google window exported no cookies: the HTTPS transport "
                     "will not answer for this session")
    except Exception:
        LOG.exception("google account save failed")
    if engine is not None:
        try:
            # A single-use window is *closed*, not hidden: its profile is
            # deleted, so the next sign-in starts from nothing. A persistent
            # one is only hidden -- the person may still be looking at it.
            closer = getattr(engine, "close_sign_in_window", None)
            if callable(closer):
                closer()
            else:
                engine.hide()  # the window has done its job
        except Exception:
            LOG.exception("google window close failed")


def _google_watching() -> bool:
    watch = getattr(_google_engine(), "_watch_stop", None)
    try:
        return bool(watch is not None and not watch.is_set())
    except Exception:
        return False


def _google_accounts_public() -> list:
    store = _google_accounts_load()
    out = []
    for acc in store.get("accounts") or []:
        if not isinstance(acc, dict):
            continue
        out.append({
            "id": acc.get("id"),
            "email": acc.get("email") or "",
            "name": acc.get("name") or "",
            "provider": "google",
            "added_by": acc.get("added_by") or "cookies",
            "has_cookie": bool(acc.get("cookie")),
            "current": acc.get("id") == store.get("current"),
            "expired": bool(acc.get("expired")),
            # Why it is marked: something a person can act on, not "error".
            "expired_reason": acc.get("expired_reason") or "",
            "expired_at": acc.get("expired_at") or 0,
        })
    return out


def _google_account_state() -> dict:
    """Public accounts plus the verdict on the one in use.

    arena.ai answers the same question with ``status.session_error``; the
    Google track needs the equivalent so the profile button can say the
    session died instead of pretending everything is fine.
    """
    accounts = _google_accounts_public()
    current = next((a for a in accounts if a.get("current")), None)
    return {
        "accounts": accounts,
        "session_expired": bool(current and current.get("expired")),
        "session_reason": (current or {}).get("expired_reason") or "",
        "current_account": (current or {}).get("email") or "",
    }


def _google_flag_account(acc_id: str, reason: str = "", ok: bool = False) -> None:
    """Mark the account in use as expired (or clear the mark) on disk."""
    store = _google_accounts_load()
    changed = False
    target = acc_id or str(store.get("current") or "")
    for acc in store.get("accounts") or []:
        if not isinstance(acc, dict):
            continue
        if target and acc.get("id") != target:
            continue
        if ok:
            if acc.get("expired") or acc.get("expired_reason"):
                acc.pop("expired", None)
                acc.pop("expired_reason", None)
                acc.pop("expired_at", None)
                changed = True
        else:
            acc["expired"] = True
            acc["expired_reason"] = reason or "Google no longer accepts this session."
            acc["expired_at"] = time.time()
            changed = True
    if changed:
        _google_accounts_save(store)
        LOG.info("google account %s marked %s", target or "current",
                 "ok" if ok else "expired")


def _google_live_account() -> dict:
    """Who Google says is signed in: asked over HTTPS, window as the fallback."""
    info = _google_http_account()
    if info.get("signed_in"):
        info["window"] = _google_window_present()
        return info
    engine = _google_engine()
    if engine is None or not getattr(engine, "window", None):
        # No window answer to weigh in: the HTTP verdict (including its
        # "inconclusive" mark) is all there is.
        return info or {"signed_in": False, "email": "", "name": "",
                        "window": False, "source": "http"}
    if engine.ready():
        live = engine.account()
        live["window"] = True
        live["source"] = "window"
        return live
    # The window exists but is silent (hidden, navigating, rate-limited). Its
    # last proven signed-in verdict is closer to what the person sees than the
    # jar probe, which speaks for a different session.
    cached = engine.cached_account()
    if cached:
        return cached
    return info or {"signed_in": False, "email": "", "name": "",
                    "window": False, "source": "http"}


def _google_window_present() -> bool:
    """True when a Google window could be opened, not when one is already open.

    This used to ask "is there a window object", which was the same question
    back when the window was built at startup. Now that it is created on first
    use, that test answered "no" for a perfectly good build -- and the UI, which
    greys the sign-in button out on that answer, made Google unreachable.
    """
    engine = _google_engine()
    if engine is None:
        return False
    # Any attached window counts, including a lazy one that has not been opened
    # yet: the question is whether Google is reachable at all, not whether
    # someone has already pressed the button.
    return getattr(engine, "window", None) is not None


GOOGLE_TURN_BUDGET = 75.0   # seconds; past this the turn is reported, not awaited
# Error codes that mean "the saved Google session is no longer valid" — the
# account badge has to change the moment one of them reaches the chat.
_GOOGLE_SESSION_DEAD = ("signed_out", "no_auth_cookie", "no_cookie", "http_401",
                        "http_403")


class _GoogleDeadline(RuntimeError):
    """The turn spent its whole budget without an answer."""


def _google_ask_with_deadline(client, query: str, budget: float = None, image=None):
    """``client.ask`` with a hard ceiling on wall-clock time.

    ``requests`` timeouts bound a single socket operation, not a whole turn:
    a session Google keeps half-open, or a retry loop inside the transport,
    can keep the generator waiting with no event to send. This runs the ask in
    a worker thread and gives up after ``budget`` seconds, so the chat always
    receives either an answer or an error.
    """
    limit = float(budget if budget is not None else GOOGLE_TURN_BUDGET)
    box: dict = {}

    def work():
        try:
            box["result"] = client.ask(query, image=image) if image else client.ask(query)
        except BaseException as exc:  # handed back to the caller below
            box["error"] = exc

    worker = threading.Thread(target=work, daemon=True, name="google-turn")
    started = time.time()
    worker.start()
    worker.join(limit)
    if worker.is_alive():
        LOG.info("google turn exceeded %.0fs; giving up on it", limit)
        raise _GoogleDeadline()
    if "error" in box:
        raise box["error"]
    if "result" not in box:
        raise _GoogleDeadline()
    result = box["result"]
    if isinstance(result, dict):
        result.setdefault("elapsed", round(time.time() - started, 1))
    return result


def _google_split_files(files):
    """(pictures, everything else) — AI mode takes pictures, not documents."""
    images, docs = [], []
    for item in files or []:
        media = str(item.get("contentType") or item.get("mediaType") or "").split(";", 1)[0].strip().lower()
        (images if media.startswith("image/") else docs).append(item)
    return images, docs


def _google_download_image(item, limit: int = None):
    """Bytes of an attached picture, fetched from its upload link.

    The attachment the composer produced is an arena.ai storage URL; Google
    needs the picture itself, so it is downloaded here (bounded, once) and
    handed to the Lens upload.
    """
    cap = int(limit if limit is not None else google_http.MAX_IMAGE_BYTES)
    url = str(item.get("url") or "")
    if not url.startswith("https://"):
        raise google_http.GoogleHTTPError(
            "image_no_url", "That picture has no https upload link, so it cannot be "
                            "forwarded to Google. Attach it again.")
    try:
        response = requests.get(url, timeout=90, stream=True,
                                headers={"User-Agent": f"Arena-Desktop/{APP_VERSION}"})
        response.raise_for_status()
    except requests.RequestException as exc:
        raise google_http.GoogleHTTPError(
            "image_download", f"The picture could not be read back from storage: {exc}")
    blob = b""
    for chunk in response.iter_content(1 << 16):
        blob += chunk
        if len(blob) > cap:
            raise google_http.GoogleHTTPError(
                "image_too_big",
                f"The picture is larger than {cap // (1024 * 1024)} MB, which Google AI "
                "mode does not take.")
    if not blob:
        raise google_http.GoogleHTTPError("empty_image", "The picture arrived empty.")
    return blob, str(item.get("contentType") or "")


def _google_track_stream(chat_id, message, attachments=None):
    """One Google AI mode turn: drive the window, save what Google rendered."""
    existing = _load_chat(chat_id) or {}
    messages = list(existing.get("messages") or [])
    first = not any(m.get("role") == "assistant" for m in messages)
    user_entry: dict = {"role": "user", "text": message}
    files = [dict(item) for item in (attachments or []) if isinstance(item, dict)]
    if files:
        # The transcript must match the bubble: the chip the person sees is
        # stored with the turn even though Google never receives it (below).
        user_entry["attachments"] = [{k: item.get(k) for k in ("name", "contentType", "url")}
                                      for item in files]
    title = existing.get("title")
    if not title or title == "New chat":
        title = " ".join(str(message).split())[:52] or "Google AI mode chat"
    messages.append(user_entry)
    _save_chat(chat_id, title=title, messages=messages, mode="direct",
               modality="text", source="google")
    LOG.info("google turn: chat %s first=%s (%s chars, %s file(s))",
             chat_id[:8], first, len(message), len(files))

    pictures, documents = _google_split_files(files)
    if documents:
        # A picture travels through Google's Lens upload (see google_http);
        # a document has no such channel in this build, and asking anyway
        # would produce the "I see no file" answer from the field report.
        def _no_files():
            yield _sse({"type": "chat", "chat_id": chat_id})
            names = ", ".join(str(item.get("name") or "file") for item in documents[:3])
            yield _sse({"type": "error", "code": "google_no_files",
                        "message": "Google AI mode takes pictures, not documents: "
                                   f"{names} cannot be sent to it. The file stays in this "
                                   "chat — remove it (×) and send the text alone, or ask "
                                   "in an Arena mode, which does send files.",
                        "retry": False})
        return Response(
            stream_with_context(_sse_wrap(_no_files(), chat_id=chat_id)),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    def generate():
        _set_track("google")
        try:
            yield from _google_events()
        finally:
            _set_track("arena")

    def _google_events():
        yield _sse({"type": "chat", "chat_id": chat_id})
        prefs = _google_prefs()
        hl = str(prefs.get("hl") or "en")
        # ``answer`` is rebound by the window branch (a sibling block, not a
        # closure), so ``done`` always carries the text that was streamed.
        answer = ""
        sources = []
        http_error = None
        image_ref = None

        # Plain HTTPS first: the answer lives in /async/folwr, so no window is
        # needed for a normal turn.
        client = _google_http_client(hl=hl)
        if client is None:
            http_error = google_http.GoogleHTTPError(
                "no_cookie",
                "No Google session is saved yet. Add one with 'Use cookies' or by "
                "signing in to the Google window.")
        else:
            effective = _google_compose_query(message, messages[:-1], hl)
            if pictures:
                # Upload first: /async/folif needs the vsrid and the session id
                # that the upload returns, so the picture has to be in Google's
                # hands before the question is asked.
                yield _sse({"type": "agent", "stage": "Sending the picture to Google…"})
                try:
                    blob, declared = _google_download_image(pictures[0])
                    image_ref = client.upload_image(blob, declared)
                    LOG.info("google image ready: %s bytes %s vsrid=%s…",
                             image_ref.get("bytes"), image_ref.get("mime"),
                             str(image_ref.get("vsrid"))[:16])
                    if len(pictures) > 1:
                        yield _sse({"type": "notice", "model": "a",
                                    "text": f"Google AI mode was sent the first picture only "
                                            f"({len(pictures) - 1} more stayed in the chat)."})
                except google_http.GoogleHTTPError as exc:
                    LOG.info("google image upload failed: %s", exc.code)
                    image_ref = None
                    yield _sse({"type": "notice", "model": "a",
                                "text": f"The picture did not reach Google ({exc.message}) "
                                        "— the question was sent as text only."})
                except Exception as exc:
                    LOG.exception("google image upload crashed")
                    image_ref = None
                    yield _sse({"type": "notice", "model": "a",
                                "text": f"The picture did not reach Google "
                                        f"({type(exc).__name__}) — the question was sent as text only."})
            yield _sse({"type": "agent", "stage": "Google AI mode is writing…"})
            # A turn must never be able to sit here forever: the browser shows
            # a spinning card until *something* arrives, so the wait is bounded
            # and its expiry is reported like any other Google error.
            try:
                result = _google_ask_with_deadline(client, effective, image=image_ref)
            except google_http.GoogleHTTPError as exc:
                LOG.info("google http turn failed: %s", exc.code)
                http_error = exc
            except _GoogleDeadline:
                LOG.info("google http turn: no answer in %ss", GOOGLE_TURN_BUDGET)
                http_error = google_http.GoogleHTTPError(
                    "timeout",
                    f"Google did not finish an answer in {int(GOOGLE_TURN_BUDGET)} s. "
                    "The request was dropped instead of waiting forever — try again, "
                    "or use the Google window for this one.")
            except Exception as exc:
                LOG.exception("google http turn crashed")
                http_error = google_http.GoogleHTTPError(
                    "google_internal", f"{type(exc).__name__}: {exc}")
            else:
                answer = result.get("text") or ""
                sources = result.get("sources") or []
                LOG.info("google http answer: %s chars in %ss, %s sources",
                         result.get("chars"), result.get("elapsed"), len(sources))

            # A picture blob belongs to the session that uploaded it and does
            # not live long. When the only problem is Google's rate limit, the
            # jar session is proven good by the upload itself — so retry the
            # HTTPS question a couple of times before handing the turn to the
            # window, whose session cannot read that blob (field log 14:28:
            # upload ok, "throttled", window quoted "the uploaded file
            # expired" twice and the turn died).
            retry = 0
            while (not answer and image_ref is not None and http_error is not None
                   and http_error.code == "throttled" and retry < 2):
                retry += 1
                yield _sse({"type": "notice", "model": "a",
                            "text": f"Google rate-limited the request — retrying over HTTPS "
                                    f"({retry}/2) in the session that uploaded the picture."})
                time.sleep(3.5)
                try:
                    result = _google_ask_with_deadline(client, effective, image=image_ref)
                except google_http.GoogleHTTPError as exc:
                    LOG.info("google http retry %d failed: %s", retry, exc.code)
                    http_error = exc
                except _GoogleDeadline:
                    LOG.info("google http retry %d: no answer in budget", retry)
                    http_error = google_http.GoogleHTTPError(
                        "timeout", "Google did not finish an answer in time.")
                except Exception as exc:
                    LOG.exception("google http retry crashed")
                    http_error = google_http.GoogleHTTPError(
                        "google_internal", f"{type(exc).__name__}: {exc}")
                else:
                    answer = result.get("text") or ""
                    sources = result.get("sources") or []
                    http_error = None
                    LOG.info("google http answer after retry %d: %s chars in %ss",
                             retry, result.get("chars"), result.get("elapsed"))

        # A refused session is the account's problem, not the chat's: mark it
        # once the answer really failed, so the profile button can say so.
        if not answer and http_error is not None and http_error.code in _GOOGLE_SESSION_DEAD:
            _google_flag_account("", reason=http_error.message)

        # Plain HTTPS is the transport. The window is only a shop window for
        # the two things HTTPS cannot do by itself: a human check, and showing
        # the page while the person signs in. It is never allowed to grind
        # silently for minutes on a question — that is what read as "Google
        # answers forever", with a hidden window chewing on it.
        if not answer:
            engine = _google_engine()
            has_window = engine is not None and getattr(engine, "window", None) is not None
            code = getattr(http_error, "code", "") if http_error else ""
            # The flags below tell the chat which button to offer, so they must
            # not depend on a window that happens to exist already: a person who
            # signed in with cookies has never opened one, and "wait a minute"
            # with no way to act is the dead end the log complained about.
            if code in ("human_check", "throttled") and not has_window:
                yield _sse({"type": "error", "code": code,
                            "message": (http_error.message if http_error else ""),
                            "window": True})
                has_window = False
            elif has_window and code == "throttled":
                # v6.12.1: no window automation for delivery, ever. The WebView
                # only opens so a PERSON can clear Google's interstitial; the
                # answer itself always arrives over plain HTTPS.
                engine.load(google_http.image_query_url(effective, hl, image_ref)
                            if image_ref else engine.search_url(effective, hl))
                engine.show()
                yield _sse({"type": "error", "code": code,
                            "message": (http_error.message if http_error else "")
                                       + " The Google window is open on that page: clear the "
                                         "check there and send again. Answers only come over HTTPS.",
                            "window": True})
                has_window = False
            elif has_window and code == "human_check":
                # Only a person can clear this: put the page in front of them
                # instead of waiting for an answer that will not come.
                engine.load(google_http.image_query_url(effective, hl, image_ref)
                            if image_ref else engine.search_url(effective, hl))
                engine.show()
                yield _sse({"type": "error", "code": code,
                            "message": (http_error.message if http_error else "")
                                       + " The Google window is open on that page.",
                            "window": True})
                has_window = False
            elif code in _GOOGLE_SESSION_DEAD:
                # The cookies are gone: say exactly that, offer the window, and
                # stop. Spinning up a hidden window here used to hide the real
                # problem behind two to four minutes of nothing. The flag is set
                # whether or not a window exists yet — the button creates it.
                yield _sse({"type": "error", "code": code,
                            "message": (http_error.message if http_error else
                                        "Google does not accept this session.")
                                       + " Sign in to Google again: the sign-in button "
                                         "opens the Google window on a clean session.",
                            "sign_in": True})
            else:
                message_text = http_error.message if http_error else "Google AI mode failed."
                yield _sse({"type": "error",
                            "code": http_error.code if http_error else "google",
                            "message": message_text})
        # The plan goes to the chat *now*: with the supervisor switch on the
        # executor can take minutes, and a silent card reads as a hung answer.
        if answer:
            yield _sse({"type": "text", "text": answer, "model": "a"})

        # Supervisor mode: the answer above is the plan, and an Arena Agent chat
        # carries it out. Google stays the planner; the executor only follows
        if answer:
            assistant = {"role": "assistant", "text": answer}
            if sources:
                assistant["sources"] = sources
            messages.append(assistant)
            try:
                _save_chat(chat_id, title=title, messages=messages, mode="direct",
                           modality="text", source="google")
            except Exception:
                LOG.exception("google chat save failed")
        yield _sse({"type": "done", "text_a": answer, "text_b": "", "dual": False,
                    "chat_id": chat_id, "google": True, "sources": sources})

    return Response(
        stream_with_context(_sse_wrap(generate(), chat_id=chat_id)),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# Own-model track: any OpenAI-compatible API, driven by a key the user pastes.
# A weak laptop cannot run a strong model; an API can. The transcript, the SSE
# vocabulary and the chat store stay the ones the UI already speaks, so this is
# a third track next to Arena and Google AI mode, not a second app.
# ---------------------------------------------------------------------------

@app.route("/api/own/config")
def api_own_config():
    return jsonify(own_api.public())


@app.route("/api/own/config", methods=["POST"])
def api_own_config_save():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "No settings given", "code": "bad_request"}), 400
    try:
        saved = own_api.save(payload)
    except own_api.OwnAPIError as exc:
        return jsonify({"ok": False, "error": exc.message, "code": exc.code}), 400
    # The key is never logged: only that one is set, and the provider/model.
    LOG.info("own config: provider=%s base=%s model=%s key=%s", saved.get("provider") or "-",
             saved.get("base_url") or "-", saved.get("model") or "-",
             f"set(…{saved.get('key_tail')})" if saved.get("key_set") else "none")
    return jsonify(saved)


def _own_request_config(payload):
    """The config a dry run should use, and whether it came from the form.

    Test connection and Load model list must try what is sitting in the panel
    RIGHT NOW - a person pastes a key and presses the button, and being told
    "no key is stored, open Config" while looking at Config is a dead end. The
    form values are validated exactly like a save would validate them, but
    nothing is written: a test proves a key, it does not install it.
    """
    cfg = own_api.load()
    if not isinstance(payload, dict) or not payload:
        return cfg, False
    patch: dict = {}
    for key in ("provider", "base_url", "model", "max_tokens", "temperature", "system_prompt"):
        if key in payload:
            patch[key] = payload[key]
    if payload.get("api_key"):
        patch["api_key"] = payload["api_key"]
    if not patch:
        return cfg, False
    return own_api.apply_patch(cfg, patch), True


@app.route("/api/own/models", methods=["GET", "POST"])
def api_own_models():
    """The provider's model list, remembered so the picker works offline next time.

    POST carries the panel's values for a dry run (nothing is stored); GET reads
    the stored config and refreshes the remembered list for the picker.
    """
    payload = request.get_json(silent=True) if request.method == "POST" else None
    try:
        cfg, dry = _own_request_config(payload)
        models = own_api.OwnAPIClient(cfg).list_models()
    except own_api.OwnAPIError as exc:
        LOG.info("own models failed: code=%s status=%s dry=%s", exc.code, exc.status,
                 isinstance(payload, dict) and bool(payload))
        return jsonify({"ok": False, "error": exc.message, "code": exc.code,
                        "models": own_api.public().get("models") or []}), 502 if exc.status >= 500 else 400
    if not dry:
        try:
            own_api.save({"models": [item["id"] for item in models]})
        except own_api.OwnAPIError:
            pass                                        # a stale list is not a failure
    LOG.info("own models: %d from %s dry=%s", len(models), cfg.get("provider") or "-", dry)
    return jsonify({"ok": True, "models": models})


@app.route("/api/own/test", methods=["POST"])
def api_own_test():
    """One tiny completion: proves the address, the key and the model id at once.

    A body with the panel's values makes it a dry run: the key is tried but not
    stored, so testing a key cannot wipe or install anything.
    """
    payload = request.get_json(silent=True)
    try:
        cfg, dry = _own_request_config(payload)
        result = own_api.OwnAPIClient(cfg).test_connection()
    except own_api.OwnAPIError as exc:
        LOG.info("own test failed: code=%s status=%s dry=%s", exc.code, exc.status,
                 isinstance(payload, dict) and bool(payload))
        return jsonify({"ok": False, "error": exc.message, "code": exc.code}), 400
    if dry:
        result["dry"] = True
    else:
        try:
            own_api.save({"last_test": result})
        except own_api.OwnAPIError:
            pass
    LOG.info("own test ok: model=%s in %sms dry=%s", result.get("model"), result.get("ms"), dry)
    return jsonify(result)


def _own_track_stream(chat_id, message, attachments=None):
    """One Own-model turn: stream an OpenAI-compatible answer into the chat."""
    existing = _load_chat(chat_id) or {}
    messages = list(existing.get("messages") or [])
    files = [dict(item) for item in (attachments or []) if isinstance(item, dict)]
    user_entry: dict = {"role": "user", "text": message}
    if files:
        # The chip the person sees belongs to the turn even though this build
        # does not carry the file to the API (said out loud in the stream).
        user_entry["attachments"] = [{k: item.get(k) for k in ("name", "contentType", "url")}
                                     for item in files]
    title = existing.get("title")
    if not title or title == "New chat":
        title = " ".join(str(message).split())[:52] or "Own model chat"
    messages.append(user_entry)
    _save_chat(chat_id, title=title, messages=messages, mode="direct",
               modality="text", source="own")

    def generate():
        yield _sse({"type": "chat", "chat_id": chat_id})
        if files:
            names = ", ".join(str(item.get("name") or "file") for item in files[:3])
            yield _sse({"type": "notice", "model": "a",
                        "text": f"Own-model mode sends text only in this build: {names} "
                                f"stayed in the chat and did not travel to the API."})
        try:
            config = own_api.effective()
        except own_api.OwnAPIError as exc:
            yield _sse(exc.as_event())
            yield _sse({"type": "done", "text_a": "", "text_b": "", "dual": False,
                        "chat_id": chat_id, "own": True, "error": exc.message})
            return

        model_name = str(config.get("model") or "Own model")
        yield _sse({"type": "meta", "dual": False, "mode": "direct", "modality": "text",
                    "names": {"a": model_name, "b": None}, "chat_id": chat_id})
        answer = ""
        failure = None
        started = time.time()
        usage: dict = {}
        try:
            history = own_api.build_messages(messages[:-1], config.get("system_prompt") or "")
            history.append({"role": "user", "content": str(message or "")})
            for event in own_api.OwnAPIClient(config).stream_chat(history):
                if _stopped():
                    failure = "stopped"
                    break
                kind = event.get("kind")
                if kind == "delta":
                    answer += event.get("text") or ""
                    yield _sse({"type": "text", "model": "a", "text": event.get("text") or ""})
                elif kind == "reasoning":
                    yield _sse({"type": "reasoning", "model": "a", "text": event.get("text") or ""})
                elif kind == "usage":
                    usage = dict(event.get("usage") or {})
                elif kind == "tool_calls":
                    # The stream parses tool calls; nothing executes them yet -
                    # no tools are offered to the model, so this is a guard.
                    names = ", ".join(str(call.get("name") or "?")
                                      for call in event.get("tool_calls") or [])[:120]
                    yield _sse({"type": "notice", "model": "a",
                                "text": f"The model asked to call a tool ({names}). Own mode "
                                        f"does not run tools in this build, so the turn ends here."})
        except own_api.OwnAPIError as exc:
            failure = exc
            yield _sse(exc.as_event())
        except Exception as exc:
            LOG.exception("own turn failed")
            failure = exc
            yield _sse({"type": "error", "code": "own", "message": own_api.redact(str(exc)),
                        "retry": True})

        if answer:
            messages.append({"role": "assistant", "text": answer, "text_b": "",
                             "names": {"a": model_name, "b": None}})
            try:
                _save_chat(chat_id, title=title, messages=messages, mode="direct",
                           modality="text", source="own")
            except Exception:
                LOG.exception("own chat save failed")
        LOG.info("own turn: chat=%s model=%s chars=%s ms=%s prompt_tokens=%s "
                 "completion_tokens=%s error=%s",
                 chat_id[:8], model_name, len(answer), int((time.time() - started) * 1000),
                 usage.get("prompt_tokens"), usage.get("completion_tokens"),
                 getattr(failure, "code", None) or (str(failure) if failure else "-"))
        done = {"type": "done", "text_a": answer, "text_b": "", "dual": False,
                "chat_id": chat_id, "own": True, "model_id": model_name}
        if failure is not None and failure != "stopped":
            done["error"] = (failure.message if isinstance(failure, own_api.OwnAPIError)
                             else own_api.redact(str(failure)))
        yield _sse(done)

    return Response(
        stream_with_context(_sse_wrap(generate(), chat_id=chat_id)),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _google_call_bounded(fn, fallback, limit: float = 2.5):
    """Run ``fn`` on a worker thread and give up after ``limit`` seconds.

    The status endpoint is polled while a person clicks around, and every one
    of its inputs can block: a Google request with a 45 s socket timeout, or a
    WebView call that waits on an event that never fires. Both used to hang the
    endpoint, and with it the whole UI ("switching to Google mode froze"). A
    late answer is dropped; the caller gets ``fallback`` and stays responsive.
    """
    box: dict = {}

    def work():
        try:
            box["value"] = fn()
        except BaseException as exc:  # reported, never re-raised into a request
            box["error"] = exc

    worker = threading.Thread(target=work, daemon=True, name="google-status")
    worker.start()
    worker.join(limit)
    if worker.is_alive():
        LOG.info("google status: a lookup is still running after %.1fs; answering without it", limit)
        return fallback
    if "error" in box:
        LOG.info("google status: lookup failed: %s", box["error"])
        return fallback
    return box.get("value", fallback)


def _cache_browser_profiles() -> tuple[str, ...]:
    """Profiles that must survive this run, because a live window uses them."""
    keep = ["google-browser"]
    engine = _google_engine()
    try:
        window = getattr(engine, "window", None)
        inner = getattr(window, "window", None)
        state = inner.state() if inner is not None and hasattr(inner, "state") else {}
    except Exception:
        state = {}
    if isinstance(state, dict) and state.get("running"):
        name = state.get("name")
        if name:
            keep.append(str(name))
    return tuple(keep)


@app.route("/api/cache")
def api_cache():
    """What is cached, where, and how much space it takes."""
    from arena import appcache

    data = appcache.summary(CONFIG_DIR)
    return jsonify({"ok": True, "in_use": _cache_browser_profiles(),
                    "data_dir": str(CONFIG_DIR), **data})


@app.route("/api/cache/clear", methods=["POST"])
def api_cache_clear():
    """Empty the app's cache. Answers with what was removed, never a bare ok.

    A button that reports success without saying what it did is how the person
    ended up distrusting the sign-in tick: the screen said "done" and nothing
    visibly changed. Every removal and every skip is listed here.
    """
    from arena import appcache

    keep = _cache_browser_profiles()
    result = appcache.clear(CONFIG_DIR, keep=keep)
    # The in-process caches outlive the files, so the next request would keep
    # answering from memory and the button would look like it did nothing.
    for cache in (_me_cache, _elo_cache, _update_cache, _GOOGLE_HTTP_ACCOUNT or None):
        if isinstance(cache, dict):
            cache.update(t=0.0)
    LOG.info("cache cleared: %s removed, %s bytes freed, kept %s",
             len(result.get("removed") or []), result.get("freed") or 0,
             ", ".join(keep) or "nothing")
    return jsonify({"ok": True, "in_use": keep, "data_dir": str(CONFIG_DIR), **result})


def _window_action(code: str) -> dict | None:
    """The one button worth offering for this failure, as data.

    The page renders `action.kind`; it never parses the message. When the app
    cannot read the window at all, pasting cookies is the only road left, and
    it is the road people find hardest to discover on their own.
    """
    if code in ("failed", "unreadable", "none"):
        return {"kind": "cookies", "label": "Use cookies"}
    return None


def _google_window_diagnosis(engine) -> dict:
    """Why the sign-in window is what it is, in words a person can act on.

    "Nothing opens" is three different failures wearing one face: no browser
    was found, a browser opened but its debugging port never answered, or the
    window is up and the page inside it is asleep. Each needs a different
    answer, so the screen gets the state instead of guessing.
    """
    state = {}
    try:
        window = getattr(engine, "window", None)
        inner = getattr(window, "window", None)
        state = inner.state() if inner is not None and hasattr(inner, "state") else {}
    except Exception:
        state = {}
    if not isinstance(state, dict):
        state = {}

    if not state:
        # No window object at all: the CLI build serves this page, and the
        # window lives in Arena-Desktop.exe.
        return {
            "state": "none",
            "code": "none",
            "message": ("The Google window is part of Arena-Desktop.exe; "
                        "this page is served by the CLI build."),
            "action": _window_action("none"),
        }

    build_error = str(state.get("build_error") or "")
    build_code = str(state.get("build_code") or "")
    if build_error:
        code = build_code or "failed"
        return {"state": "failed", "code": code, "message": build_error,
                "action": _window_action("failed")}

    if not state.get("running"):
        return {"state": "closed", "code": "closed",
                "message": "The sign-in window is not running.",
                "action": _window_action("closed")}

    if state.get("debuggable") is False:
        return {
            "state": "unreadable",
            "code": "unreadable",
            "message": ("The browser is open but the app cannot read it, so the "
                        "sign-in cannot be confirmed. Clear the cache and try again."),
            "action": _window_action("unreadable"),
        }

    host = str(state.get("host") or getattr(engine, "host", "") or "")
    if not host:
        return {"state": "sleeping", "code": "sleeping",
                "message": "The window is open, the page has not answered yet.",
                "action": None}

    return {"state": "open", "code": "open",
            "message": f"The window is on {host}.",
            "action": None}


@app.route("/api/google/status")
def api_google_status():
    engine = _google_engine()
    state = engine.state() if engine is not None else {"attached": False, "ready": False}
    box = _google_account_state()
    has_stored_cookie = bool(_google_current_cookie())
    fallback = {
        # Не объявляем signed_in=true по одному наличию сохранённых кук:
        # живое подтверждение должно прийти от сервера, иначе галочка
        # зажжётся сразу при открытии окна, ещё до входа.
        "signed_in": False,
        "email": box["current_account"] if has_stored_cookie else "",
        "name": box["current_account"] if has_stored_cookie else "",
        "source": "stored",
        "window": _google_window_present(),
        "pending": True,
    }
    live = _google_call_bounded(
        _google_live_account,
        fallback,
        limit=2.5,
    )
    inconclusive = bool(live.get("pending")) or bool(live.get("inconclusive"))
    # Google itself just answered whether it still knows this session: keep the
    # saved account in step, so the profile button tells the truth without the
    # person having to click anything.
    if live.get("signed_in"):
        # Only a real confirmation clears the mark. A failed live check must
        # not wipe evidence: the badge would blink back to "fine" by itself.
        _google_flag_account("", ok=True)
        box = _google_account_state()
    signed_in = bool(live.get("signed_in")) and not box["session_expired"]
    if not signed_in and not box["session_expired"] and has_stored_cookie and inconclusive:
        # The probe could not answer (rate limit, no window open yet) and
        # Google has not rejected the saved session either: the person IS
        # signed in on this device, and the badge has to say so instead of
        # "not signed in". A clean "signed out" answer from Google still wins.
        signed_in = True
        live = {**live, "signed_in": True, "source": "stored",
                "email": live.get("email") or box["current_account"],
                "name": live.get("name") or box["current_account"]}
    return jsonify({
        "ok": True,
        "desktop": engine is not None,
        "window": state,
        "diagnosis": _google_window_diagnosis(engine),
        "signed_in": signed_in,
        "configured": bool(box["accounts"]),
        "has_cookie": has_stored_cookie,
        "account": live,
        "accounts": box["accounts"],
        "session_expired": box["session_expired"],
        "session_reason": box["session_reason"],
        "prefs": _google_prefs(),
        "supervisor": bool(_google_prefs().get("supervisor")),
        "watching": _google_watching(),
    })


@app.route("/api/google/verify", methods=["POST"])
def api_google_verify():
    """Check the window against Google itself: who is signed in, if anyone."""
    _google_forget_account_cache()
    info = _google_http_account()
    if not info:
        engine = _google_engine()
        if engine is None:
            return jsonify({"ok": False, "signed_in": False,
                            "error": "No Google session is saved and this build has no "
                                     "Google window to check."}), 400
        info = engine.verify()
    if info.get("signed_in"):
        _google_store_account(info, "window" if info.get("source") == "window" else "cookies")
        _google_flag_account("", ok=True)
    elif _google_current_cookie():
        _google_flag_account("", reason="Google does not see a session for the saved cookies.")
    return jsonify({"ok": True, "signed_in": bool(info.get("signed_in")),
                    "email": info.get("email") or "", "name": info.get("name") or "",
                    "error": info.get("error") or "",
                    "accounts": _google_accounts_public()})


@app.route("/api/google/sign-in", methods=["POST"])
def api_google_sign_in():
    engine = _google_engine()
    if engine is None:
        return jsonify({"ok": False,
                        "error": "The Google window is part of Arena-Desktop.exe."}), 400
    data = request.get_json(silent=True) or {}
    # A sign-in window opens on *no* account: keeping the old jar means Google
    # signs the person straight back into the session they wanted to replace.
    engine.open_sign_in(fresh=bool(data.get("fresh", True)))
    # Sign-in ends by itself: the moment Google reports a session the account
    # is stored and the window closes, instead of leaving it open for nothing.
    engine.watch_sign_in(_google_on_signed_in)
    # Hand the caller the window's own view of itself. Someone who reports
    # "nothing opens" and someone whose window is up but whose renderer is
    # asleep produce the same toast otherwise, and the fix is different.
    probe = engine.cookie_probe() if hasattr(engine, "cookie_probe") else {}
    return jsonify({"ok": True, "pending": True, "window": probe,
                    "diagnosis": _google_window_diagnosis(engine)})


@app.route("/api/google/open", methods=["POST"])
def api_google_open():
    engine = _google_engine()
    if engine is None:
        return jsonify({"ok": False, "error": "The Google window is part of Arena-Desktop.exe."}), 400
    data = request.get_json(silent=True) or {}
    if data.get("url"):
        opened = engine.open_url(str(data.get("url")))
        return jsonify({"ok": bool(opened), "state": engine.state()}), (200 if opened else 400)
    if data.get("account"):
        engine.open_account_menu()
    elif data.get("hide"):
        engine.hide()
    else:
        url = (engine.page_url() or "").strip()
        if not url or url == "about:blank":
            engine.open_url("https://www.google.com/search?udm=50")
        else:
            engine.show()
    return jsonify({"ok": True, "state": engine.state()})


@app.route("/api/google/prefs", methods=["POST"])
def api_google_prefs():
    data = request.get_json(silent=True) or {}
    return jsonify({"ok": True, "prefs": _google_save_prefs(data)})


@app.route("/api/google/account")
def api_google_account():
    return jsonify({"ok": True, "account": _google_live_account(),
                    "accounts": _google_accounts_public()})


@app.route("/api/google/accounts/cookies", methods=["POST"])
def api_google_account_cookies():
    """Add a Google session from a pasted Cookie header — but only if it works.

    Nothing is stored before Google itself confirms the session: pasted text
    that does not sign the window in is reported back instead of quietly
    becoming a fake account in the list.
    """
    data = request.get_json(silent=True) or {}
    raw = str(data.get("cookie") or "").strip()
    if not raw:
        return jsonify({"ok": False, "error": "Paste the Google cookie line first."}), 400
    if len(raw) > 65536:
        return jsonify({"ok": False, "error": "Cookie text is too large."}), 400
    if not _google_cookie_pairs(raw):
        return jsonify({"ok": False, "code": "no_pairs",
                        "error": "That does not look like cookies. Use name=value pairs "
                                 "separated by semicolons."}), 400
    if not _google_has_auth_cookie(raw):
        return jsonify({"ok": False, "code": "no_auth_cookie",
                        "error": "These cookies contain no Google session (SID, SSID, "
                                 "__Secure-1PSID, …). A document.cookie dump cannot carry "
                                 "them: they are httpOnly. Copy the whole Cookie request "
                                 "header from DevTools → Network, or export cookies with an "
                                 "extension."}), 400
    # Ask Google itself whether these cookies carry a session. The window is
    # only used when the build has one *and* HTTP could not decide.
    info = {}
    written = 0
    http_error = ""
    try:
        info = google_http.GoogleHTTP(raw, hl=str(_google_prefs().get("hl") or "ru")).account()
    except google_http.GoogleHTTPError as exc:
        http_error = exc.message
        info = {}
    except Exception:
        LOG.exception("google cookie check crashed")
        info = {}
    if not info.get("signed_in"):
        engine = _google_engine()
        if engine is not None:
            written = engine.apply_cookies(raw)
            live = engine.verify()
            if live.get("signed_in"):
                info = {"signed_in": True, "email": live.get("email") or "",
                        "name": live.get("name") or "", "source": "window"}
    if not info.get("signed_in"):
        return jsonify({"ok": False, "code": "not_signed_in", "written": written,
                        "error": "Google still shows no session for these cookies: "
                                 + (http_error or
                                    "the line is probably incomplete or expired. Copy the "
                                    "Cookie request header for a google.com document again "
                                    "(it must include SID and __Secure-1PSID).")}), 400
    record = _google_store_account(
        {"email": info.get("email") or str(data.get("email") or "").strip(),
         "name": info.get("name") or ""}, "cookies", cookie=raw)
    _google_forget_account_cache()
    LOG.info("google account added by cookies and verified: %s (source: %s)",
             record.get("id"), info.get("source") or "http")
    return jsonify({"ok": True, "verified": True, "id": record.get("id"), "written": written,
                    "email": info.get("email") or "",
                    "accounts": _google_accounts_public(),
                    "live": _google_live_account()})


@app.route("/api/google/accounts/use", methods=["POST"])
def api_google_account_use():
    """Switch to a saved Google account: its cookies go into the window."""
    data = request.get_json(silent=True) or {}
    acc_id = str(data.get("id") or "")
    store = _google_accounts_load()
    record = next((a for a in store["accounts"] if a.get("id") == acc_id), None)
    if record is None:
        return jsonify({"ok": False, "error": "That Google account is not saved."}), 404
    cookie = str(record.get("cookie") or "")
    info = {}
    written = 0
    try:
        info = google_http.GoogleHTTP(cookie, hl=str(_google_prefs().get("hl") or "ru")).account()
    except google_http.GoogleHTTPError:
        info = {}
    except Exception:
        LOG.exception("google account switch check crashed")
        info = {}
    engine = _google_engine()
    if not info.get("signed_in") and engine is not None:
        written = engine.apply_cookies(cookie)
        live = engine.verify()
        if live.get("signed_in"):
            info = live
    elif engine is not None:
        engine.apply_cookies(cookie)  # keep the window in step with the choice
    if not info.get("signed_in"):
        _google_flag_account(acc_id, reason="Google did not accept the saved cookies "
                                            "for this account.")
        if engine is None:
            return jsonify({"ok": False, "code": "not_signed_in",
                            "error": "Google did not accept the saved cookies for this "
                                     "account. Paste a fresh Cookie header.",
                            "accounts": _google_accounts_public(),
                            "live": _google_live_account()}), 400
        return jsonify({"ok": False, "code": "not_signed_in", "written": written,
                        "error": "Google did not accept the saved cookies for this account. "
                                 "Sign in again or paste a fresh Cookie header.",
                        "accounts": _google_accounts_public(),
                        "live": _google_live_account()}), 400
    store["current"] = acc_id
    record["verified"] = True
    record["verified_at"] = time.time()
    record.pop("expired", None)
    record.pop("expired_reason", None)
    record.pop("expired_at", None)
    _google_accounts_save(store)
    _google_forget_account_cache()
    return jsonify({"ok": True, "written": written, "accounts": _google_accounts_public(),
                    "live": _google_live_account()})


def _google_remove_account(acc_id: str) -> bool:
    """Forget one saved Google session on this device."""
    store = _google_accounts_load()
    before = len(store["accounts"])
    store["accounts"] = [a for a in store["accounts"] if a.get("id") != acc_id]
    if store.get("current") == acc_id:
        store["current"] = store["accounts"][0]["id"] if store["accounts"] else None
    _google_accounts_save(store)
    return len(store["accounts"]) < before


@app.route("/api/google/accounts/remove", methods=["POST"])
def api_google_account_remove():
    data = request.get_json(silent=True) or {}
    acc_id = str(data.get("id") or "")
    return jsonify({"ok": _google_remove_account(acc_id),
                    "accounts": _google_accounts_public()})


@app.route("/api/accounts/expired")
def api_accounts_expired():
    """Every saved session this device already knows to be dead.

    The app asks once, right after the startup screen, so dead accounts can
    be cleaned out with one warning dialog instead of sitting in the menus
    forever.
    """
    return jsonify({
        "ok": True,
        "arena": [a for a in _accounts_public() if a.get("expired")],
        "google": [a for a in _google_accounts_public() if a.get("expired")],
    })


@app.route("/api/accounts/expired/purge", methods=["POST"])
def api_accounts_expired_purge():
    """Remove every expired Arena and Google session from this device."""
    arena_ids = [str(a.get("id")) for a in _accounts_public()
                 if a.get("expired") and a.get("id")]
    for acc_id in arena_ids:
        _remove_account(acc_id)
    google_ids = [str(a.get("id")) for a in _google_accounts_public()
                  if a.get("expired") and a.get("id")]
    for acc_id in google_ids:
        _google_remove_account(acc_id)
    if arena_ids or google_ids:
        _me_cache.update(t=0.0, user=None, err=None)
        bootstrap.reset_probes()   # the next check must not reuse the dead verdict
        LOG.info("expired accounts purged: arena=%s google=%s", arena_ids, google_ids)
    return jsonify({
        "ok": True,
        "removed": {"arena": arena_ids, "google": google_ids},
        "accounts": _accounts_public(),
        "google_accounts": _google_accounts_public(),
    })


def _google_import_chats(items: list) -> dict:
    """Store Google's own threads as chats; refresh the ones already known."""
    added = updated = 0
    known = {}
    for item in _list_chats():
        if item.get("source") != "google":
            continue
        data = _load_chat(item["id"]) or {}
        url = str(data.get("external_url") or "")
        if url:
            known[url] = (item["id"], data)
    now = datetime.now(timezone.utc).isoformat()
    for raw in items or []:
        url = str((raw or {}).get("url") or "").strip()
        title = " ".join(str((raw or {}).get("title") or "").split())[:120]
        if not url:
            continue
        title = title or "Google AI mode thread"
        if url in known:
            chat_id, data = known[url]
            if title != (data.get("title") or ""):
                data["title"] = title
                data["updated_at"] = now
                (CHATS_DIR / chat_id / "chat.json").write_text(
                    json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
                updated += 1
            continue
        chat_id = str(uuid.uuid4())
        record = {
            "id": chat_id, "title": title, "account_id": _current_account_id(),
            "created_at": now, "updated_at": now, "mode": "direct", "modality": "text",
            "model_a": None, "model_b": None, "eval_id": None, "source": "google",
            "imported": True, "external_url": url,
            "external_id": str((raw or {}).get("mtid") or _google_thread_mtid(url)),
            "messages": [],
        }
        chat_dir = CHATS_DIR / chat_id
        chat_dir.mkdir(parents=True, exist_ok=True)
        (chat_dir / "chat.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
        known[url] = (chat_id, record)
        added += 1
    return {"added": added, "updated": updated}


@app.route("/api/google/threads")
def api_google_threads():
    """The Google account's AI mode threads — listed, not imported.

    Mirrors arena.ai's "Only on arena.ai" group: the sidebar shows the cloud
    list, and a thread becomes a local chat only when the person opens it.
    Rows already imported carry ``local_chat_id`` so nothing is imported twice.
    """
    client = _google_http_client()
    if client is None:
        return jsonify({"ok": False, "entries": [], "code": "no_cookie",
                        "error": "No Google session is saved yet."}), 400
    # A dead network must not freeze the sidebar: this list is fetched right
    # after switching to Google mode, and a 45 s socket wait there read as
    # "the app hung". Google's own thread service answers in a second or two.
    try:
        items = _google_call_bounded(lambda: client.threads(limit=40), None, limit=12.0)
    except google_http.GoogleHTTPError as exc:
        code = 503 if exc.code == "network" else 400
        return jsonify({"ok": False, "entries": [], "code": exc.code,
                        "error": exc.message}), code
    if items is None:
        return jsonify({"ok": False, "entries": [], "code": "timeout",
                        "error": "Google did not return the thread list in time. "
                                 "The list will refresh on the next attempt."}), 504
    by_mtid = {}
    by_url = {}
    for item in _list_chats():
        if item.get("source") != "google":
            continue
        data = _load_chat(item["id"]) or {}
        url = str(data.get("external_url") or "")
        if not url:
            continue
        by_url[url] = item["id"]
        mtid = str(data.get("external_id") or "") or _google_thread_mtid(url)
        if mtid:
            by_mtid[mtid] = item["id"]
    # Google starts a fresh thread (new ``mtid``) every time the same question
    # is typed again, so the account list is full of twins. One row per
    # question is enough, and an already imported thread must not show up as a
    # second cloud row just because its twin was the one imported.
    entries = []
    seen_titles = set()
    for item in items:
        url = str(item.get("url") or "")
        if not url:
            continue
        mtid = str(item.get("mtid") or "")
        title = item.get("title") or "Google AI mode thread"
        key = " ".join(title.split()).strip().casefold()
        if key in seen_titles:
            continue
        seen_titles.add(key)
        entries.append({
            "title": title,
            "url": url,
            "mtid": mtid,
            "local_chat_id": by_mtid.get(mtid) or by_url.get(url) or _google_local_twin(title),
        })
    return jsonify({"ok": True, "entries": entries, "count": len(entries)})


def _google_local_twin(title: str):
    """A Google chat already in the list that asks the same question."""
    key = " ".join(str(title or "").split()).strip().casefold()
    if not key:
        return None
    for item in _list_chats():
        if item.get("source") != "google":
            continue
        if " ".join(str(item.get("title") or "").split()).strip().casefold() == key:
            return item["id"]
    return None


@app.route("/api/google/threads/open", methods=["POST"])
def api_google_thread_open():
    """Turn one Google thread into a local chat (the click on a cloud row)."""
    data = request.get_json(silent=True) or {}
    url = str(data.get("url") or "").strip()
    if not url.startswith("http"):
        return jsonify({"ok": False, "error": "Missing thread URL"}), 400
    mtid = str(data.get("mtid") or "") or _google_thread_mtid(url)
    title = " ".join(str(data.get("title") or "").split())[:120] or "Google AI mode thread"

    # A thread is identified by Google's own ``mtid``: the same thread can come
    # back with a re-capitalised title and therefore a different URL, and a
    # second click must still land on the chat that already exists.
    chat_id = None
    for item in _list_chats():
        if item.get("source") != "google":
            continue
        if _google_thread_same(_load_chat(item["id"]) or {}, url, mtid):
            chat_id = item["id"]
            break
    imported = False
    if chat_id is None:
        counts = _google_import_chats([{"title": title, "url": url, "mtid": mtid}])
        imported = counts["added"] > 0
        for item in _list_chats():
            if item.get("source") != "google":
                continue
            if _google_thread_same(_load_chat(item["id"]) or {}, url, mtid):
                chat_id = item["id"]
                break
    if not chat_id:
        return jsonify({"ok": False, "error": "The thread could not be imported."}), 400

    # An imported row opens with Google's own answer in it, the way an arena.ai
    # chat opens with the history it had on the site.
    record = _load_chat(chat_id) or {}
    if not (record.get("messages") or []):
        query = _google_thread_query(url) or title
        if query and mtid:
            try:
                result = google_http.thread_answer(
                    _google_current_cookie(), mtid, query,
                    hl=str(_google_prefs().get("hl") or "ru"))
            except Exception as exc:
                LOG.info("google thread read failed: %s", exc)
            else:
                text = result.get("text") or ""
                if text:
                    record["messages"] = [{"role": "user", "text": query},
                                          {"role": "assistant", "text": text}]
                    if result.get("sources"):
                        record["sources"] = result["sources"]
                    record["updated_at"] = datetime.now(timezone.utc).isoformat()
                    (CHATS_DIR / chat_id / "chat.json").write_text(
                        json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    return jsonify({"ok": True, "chat_id": chat_id, "imported": imported,
                    "messages": len(record.get("messages") or [])})


def _google_thread_same(record: dict, url: str, mtid: str) -> bool:
    """Does this saved chat stand for the Google thread in question?"""
    saved = str(record.get("external_url") or "")
    if not saved:
        return False
    if mtid:
        return _google_thread_mtid(saved) == mtid
    return saved == url


def _google_thread_query(url: str) -> str:
    """The question a saved thread's URL carries in its ``q`` parameter."""
    try:
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    except Exception:
        return ""
    return " ".join((params.get("q") or [""])[0].split())[:300]


def _google_thread_mtid(url: str) -> str:
    try:
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    except Exception:
        return ""
    return str((params.get("mtid") or [""])[0])


@app.route("/api/google/thread/read", methods=["POST"])
def api_google_thread_read():
    """Read one saved thread's answer back out of Google, for the imported view."""
    data = request.get_json(silent=True) or {}
    url = str(data.get("url") or "")
    mtid = str(data.get("mtid") or "")
    query = " ".join(str(data.get("q") or "").split())
    if not url or not mtid:
        return jsonify({"ok": False, "error": "Needs a thread URL and mtid"}), 400
    raw = _google_current_cookie()
    if not raw:
        return jsonify({"ok": False, "code": "no_cookie",
                        "error": "No Google session is saved yet."}), 400
    try:
        result = google_http.thread_answer(raw, mtid, query or str(data.get("title") or ""),
                                           hl=str(_google_prefs().get("hl") or "ru"))
    except google_http.GoogleHTTPError as exc:
        return jsonify({"ok": False, "code": exc.code, "error": exc.message}), 400
    return jsonify({"ok": True, "text": result.get("text") or "",
                    "sources": result.get("sources") or []})


@app.route("/api/google/import", methods=["POST"])
def api_google_import():
    """Pull the person's Google AI mode threads into the chat list."""
    client = _google_http_client()
    items = []
    reason = ""
    if client is not None:
        try:
            items = client.threads(limit=40)
        except google_http.GoogleHTTPError as exc:
            reason = exc.message
            items = []
    if not items:
        engine = _google_engine()
        if engine is None:
            return jsonify({"ok": False,
                            "error": reason or "No Google session is saved yet."}), 400
        result = engine.history()
        items = list(result.get("items") or [])
        reason = result.get("reason") or reason
    counts = _google_import_chats(items)
    return jsonify({"ok": True, "found": len(items), "added": counts["added"],
                    "updated": counts["updated"],
                    "reason": reason or "",
                    "chats": _list_chats()})


def _api_chat_impl():
    global _current_chat_id, _conversation_history, _ui_mode, _ui_modality
    data = request.get_json(silent=True) or {}
    # Work out the track once per request; helpers below read it.
    _set_track("google" if data.get("track") == "google" else "arena")
    message = (data.get("message") or "").strip()
    has_attachments = bool(isinstance(data.get("attachments"), list) and data.get("attachments"))
    if not message and has_attachments and data.get("track") != "google":
        # Proven by the field log of 2026-11-30 and by arena.ai's own answer
        # to it: a file with an empty text is rejected with
        # ZodError "User message is invalid" (path ["userMessage"]), whatever
        # the mode. The website's composer always carries at least one word,
        # so the app must not offer a send that Arena cannot accept.
        # (The Google track has no such rule: its own API takes an image part
        # with no text.)
        return jsonify({
            "error": "Arena does not accept a file without a text: add at least one word "
                     "(for example “what is this?”) and send again. The file stays attached.",
            "code": "text_required"}), 400
    if not message and not has_attachments:
        return jsonify({"error": "Empty message"}), 400
    client = get_client()
    if data.get("track") == "google":
        google_id = data.get("chat_id") or str(uuid.uuid4())
        if not _validate_chat_id(google_id):
            return jsonify({"error": "Invalid chat ID", "code": "bad_request"}), 400
        # A Google turn must never rewrite an Arena chat: the two tracks keep
        # separate lists, and re-labelling would hide the other chat.
        probe = _load_chat(google_id) or {}
        if probe and probe.get("source") != "google":
            return jsonify({"error": "This chat belongs to Arena. Start a new Google AI mode chat.",
                            "code": "wrong_track"}), 400
        if _chat_generating(google_id):
            return jsonify({"error": "This chat is still working on the previous message.",
                            "code": "busy"}), 409
        google_files, google_file_error = _request_attachments(data, native_agent_files=False)
        if google_file_error:
            return jsonify({"error": google_file_error, "code": "unsupported_attachment"}), 400
        return _google_track_stream(google_id, message, attachments=google_files)
    if data.get("track") == "own":
        # Own-model mode needs no Arena session at all: the key is the credential.
        own_id = data.get("chat_id") or str(uuid.uuid4())
        if not _validate_chat_id(own_id):
            return jsonify({"error": "Invalid chat ID", "code": "bad_request"}), 400
        probe = _load_chat(own_id) or {}
        if probe and probe.get("source") != "own":
            return jsonify({"error": "This chat belongs to another mode. Start a new "
                                     "Own-model chat.", "code": "wrong_track"}), 400
        if _chat_generating(own_id):
            return jsonify({"error": "This chat is still working on the previous message.",
                            "code": "busy"}), 409
        own_files, own_file_error = _request_attachments(data, native_agent_files=False)
        if own_file_error:
            return jsonify({"error": own_file_error, "code": "unsupported_attachment"}), 400
        return _own_track_stream(own_id, message, attachments=own_files)
    if not _signed_in_somewhere(client):
        return jsonify({"error": "Not signed in. Press Sign in first.", "code": "auth"}), 401
    chat_id = data.get("chat_id") or str(uuid.uuid4())
    if not isinstance(chat_id, str) or not _validate_chat_id(chat_id):
        return jsonify({"error": "Invalid chat ID", "code": "bad_request"}), 400
    if _chat_generating(chat_id):
        return jsonify({"error": "This chat is still working on the previous message. "
                        "Other chats can be used meanwhile.", "code": "busy"}), 409
    existing = _load_chat(chat_id) or {}
    # A started chat keeps its mode, modality and models, like on the Arena
    # website: the composer's selection only applies to new chats.  Forcing
    # the stored values here means a follow-up can never silently fork a
    # different Arena conversation or switch models mid-chat; changing any
    # of them requires a new chat.
    locked = any(isinstance(m, dict) and m.get("role") in ("user", "assistant")
                 for m in (existing.get("messages") or []))
    # The composer sends its visible selection with every request.  Honoring it
    # here makes the request self-describing: a slow status answer or a chat
    # load can no longer silently turn an "Agent" send into a Direct chat.
    # Clients that omit the Fields keep the legacy /api/mode state behavior.
    req_mode = data.get("mode") if isinstance(data.get("mode"), str) and data.get("mode") else _ui_mode
    req_modality = (data.get("modality") if isinstance(data.get("modality"), str)
                    and data.get("modality") else _ui_modality)
    if locked:
        req_mode, req_modality = contracts.normalize_ui_selection(
            existing.get("mode"), existing.get("modality"))
        if req_modality == "auto":
            # A started chat no longer has an Auto work type: it was resolved
            # when its first message was created (legacy saves meant Text).
            req_modality = "text"
    else:
        # Mode wins over a stale Auto selection for a new chat. Agent has no
        # work-type selector on Arena, and Auto is Battle-only, so neither
        # state should make the first send fail with an ordering error.
        if req_mode == "agent" or (req_modality == "auto" and req_mode != "battle") \
                or (req_modality == "auto" and existing.get("eval_id")):
            req_modality = "text"
    selection_error = _selection_error(req_mode, req_modality)
    if selection_error:
        return jsonify({"error": selection_error, "code": "unsupported_selection"}), 400
    _ui_mode, _ui_modality = req_mode, req_modality
    client.active_mode = contracts.api_mode(_ui_mode)
    client.active_modality = contracts.api_modality(_ui_modality)
    mode, modality = contracts.validate_ui_selection(_ui_mode, _ui_modality)
    if _ui_mode == "battle" and _ui_modality == "auto" and not locked and not existing.get("eval_id"):
        # Battle+Auto, exactly like the website: Arena's router picks the
        # concrete work type for this new chat, and the chat keeps it.
        raw_attachments = data.get("attachments") if isinstance(data.get("attachments"), list) else []
        has_image = any(
            isinstance(item, dict) and str(item.get("contentType") or item.get("mediaType")
                                           or item.get("type") or item.get("mimeType") or "").startswith("image/")
            for item in raw_attachments)
        modality = _resolve_auto_modality(message, has_image=has_image)
        _ui_modality = {"chat": "text", "webdev": "code"}.get(modality, modality)
        client.active_modality = modality
    model_a, model_b = data.get("model_id") or None, data.get("model_id_b") or None
    fanout_models = [str(m) for m in (data.get("fanout_models") or [])
                     if isinstance(m, (str, int)) and str(m)][0:4]
    if len(fanout_models) < 2:
        fanout_models = []
    if fanout_models and not model_a:
        model_a = fanout_models[0]
    if locked:
        if _ui_mode in ("direct", "side-by-side"):
            model_a, model_b = existing.get("model_a"), existing.get("model_b")
        elif _ui_mode in ("battle", "agent"):
            model_a = model_b = None

    if _ui_mode == "battle":
        if model_a or model_b:
            return jsonify({"error": "Battle mode does not accept chosen models; Arena selects both models.",
                            "code": "unsupported_selection"}), 400
    elif _ui_mode == "agent":
        if model_a or model_b:
            return jsonify({"error": "Agent mode does not accept a chosen model; its model is assigned automatically.",
                            "code": "unsupported_selection"}), 400
        # Never gate Agent on Max.  Prefer an ordinary selectable text model
        # internally; if the catalog is unavailable, build_chat(auto_model)
        # lets Arena assign one.  The chosen ID/name is not shown in Agent UI.
        auto = _auto_agent_model(required_inputs=_attachment_kinds(data.get("attachments")))
        model_a = auto.get("model_id", auto.get("id")) if auto else None
    else:
        if not model_a:
            return jsonify({"error": "Pick a model first: Direct and Side by Side need one.", "code": "bad_request"}), 400
        allowed_ids = _allowed_model_ids(_ui_mode, _ui_modality)
        if allowed_ids and str(model_a) not in allowed_ids:
            return jsonify({"error": "That model is not available for this mode and modality in Arena's catalog.",
                            "code": "unsupported_selection"}), 400
        if fanout_models and allowed_ids and any(str(mid) not in allowed_ids for mid in fanout_models):
            return jsonify({"error": "One fan-out model is not available for this mode and modality in Arena's catalog.",
                            "code": "unsupported_selection"}), 400
        if _ui_mode == "direct" and model_b:
            return jsonify({"error": "Direct mode accepts exactly one model.", "code": "unsupported_selection"}), 400
        if _ui_mode == "side-by-side":
            if not model_b:
                return jsonify({"error": "Pick a second model for Side by Side.", "code": "bad_request"}), 400
            if str(model_a) == str(model_b):
                return jsonify({"error": "Side by Side compares two different models.", "code": "unsupported_selection"}), 400
            if allowed_ids and str(model_b) not in allowed_ids:
                return jsonify({"error": "Model B is not available for this mode and modality in Arena's catalog.",
                                "code": "unsupported_selection"}), 400
    if modality == "video" and len(message) > contracts.VIDEO_MESSAGE_MAX_LENGTH:
        return jsonify({"error": f"Video prompts can be up to {contracts.VIDEO_MESSAGE_MAX_LENGTH} characters. "
                        "Shorten the prompt and send again.", "code": "too_large"}), 400
    _current_chat_id = chat_id
    # Rotate, never clear: a thread that is still winding down from a stop
    # keeps its own (set) event objects and stays stopped.
    _global_stop_rotate()
    _chat_stop_rotate(chat_id)
    agent_backend = None
    if _ui_mode == "agent":
        # A chat keeps the Agent backend it was created with; the composer
        # only chooses for new chats.  Clients that omit the Field keep the
        # historical local loop.
        stored_backend = existing.get("agent_backend") or ((existing.get("native") or {}).get("backend"))
        requested_backend = data.get("agent_backend") if data.get("agent_backend") in ("arena", "local") else None
        agent_backend = stored_backend or requested_backend or "local"
    native_turn = _ui_mode == "agent" and agent_backend == "arena"
    turn_attachments, attachment_error = _request_attachments(data, native_turn)
    if attachment_error:
        return jsonify({"error": attachment_error, "code": "unsupported_attachment"}), 400
    if turn_attachments and _ui_mode in ("direct", "side-by-side"):
        attachment_targets = []
        if _ui_mode == "direct" and fanout_models:
            attachment_targets.extend((mid, "A fan-out model") for mid in fanout_models)
        else:
            attachment_targets.append((model_a, "Model A" if _ui_mode == "side-by-side" else "The selected model"))
        if _ui_mode == "side-by-side":
            attachment_targets.append((model_b, "Model B"))
        for target_id, target_label in attachment_targets:
            model_error = _model_attachment_error(target_id, turn_attachments, target_label)
            if model_error:
                return jsonify({"error": model_error, "code": "unsupported_attachment_model"}), 400
    if _ui_mode == "agent" and agent_backend == "arena":
        tz = data.get("timezone") if isinstance(data.get("timezone"), str) else None
        title = existing.get("title") or message[:50]
        nat_history = _native_retry_dedup(list(existing.get("messages") or []), message)
        # v6.12.20: the outgoing user message gets its Arena id up front and
        # the same id travels on the wire (message.id in the create/append
        # body).  Storing it on the local turn is what lets the next refresh
        # recognise this turn by identity instead of by comparing text - the
        # text never matches, because the wire copy carries the injected
        # protocol preamble and the local copy deliberately does not.
        native_user_message_id = native_agent.new_uuid()
        user_entry = {"role": "user", "text": message,
                      "remote_id": native_user_message_id,
                      "remote_ids": [native_user_message_id]}
        if turn_attachments:
            user_entry["attachments"] = turn_attachments
        nat_history.append(user_entry)
        _conversation_history = nat_history
        # The chat exists (and shows in the sidebar) from the moment the
        # prompt is sent — not only when the agent finishes.
        try:
            _save_chat(chat_id, title=title, messages=list(nat_history), mode="agent",
                       modality="text", model_a=None, model_b=None,
                       eval_id=(existing.get("native") or {}).get("session_id") or existing.get("eval_id"),
                       agent_backend="arena", native=existing.get("native"))
        except Exception:
            LOG.exception("native chat early save failed")
        # Persistent memory + a pending compaction digest ride along with
        # the first message of a fresh Arena session (memory resends only
        # when its text changed).
        native_prefix = ""
        native_mem_hash = existing.get("memory_hash")
        native_digest = existing.get("pending_digest") or ""
        if _memory_enabled():
            block, mem_hash = _memory_block(_chosen_ws())
            fresh_native = not (existing.get("native") or {}).get("session_id")
            if block and (fresh_native or native_digest or mem_hash != native_mem_hash):
                native_prefix += block
                native_mem_hash = mem_hash
        if native_digest:
            native_prefix += _digest_block(native_digest)
        # Agent Gateway: the Arena session learns the temporary tunnel
        # address + pairing through the hidden-prefix channel (same as
        # memory/digest). A continued session is re-handed the block when
        # the gateway session it knows is gone — stopped, idle-expired or
        # from a previous app run — so turning the gateway off and on (or
        # coming back tomorrow) no longer strands the chat with dead
        # credentials. Only with both opt-ins and Workspace Sync on.
        gateway_key = existing.get("gateway_session") or ""
        gateway_block = ""
        try:
            fresh_session = not (existing.get("native") or {}).get("session_id")
            # v6.12.19: the full manual no longer rides every turn. It used to
            # (~5 KB per turn), so a long session piled up dozens of copies,
            # each advertising its own tunnel URL and pairing code - and the
            # agent kept picking an ancient one out of that flood. The full
            # manual now travels when the session is new, when the credentials
            # actually changed, and every _GATEWAY_MANUAL_EVERY-th turn as a
            # refresh; every other turn carries the compact credential card,
            # which still hands over the live URL + code (so no turn is ever
            # without gateway data) and states that it revokes its elders.
            live_key = _gateway_session_key()
            same_credentials = bool(live_key) and live_key == gateway_key \
                and (_gateway().summary().get("state") == "on")
            turns_so_far = sum(1 for entry in nat_history
                               if isinstance(entry, dict) and entry.get("role") == "user")
            full_manual = (fresh_session or not same_credentials
                           or turns_so_far % _GATEWAY_MANUAL_EVERY == 0)
            gateway_block = _gateway_injection(data, compact=not full_manual)
            current_key = _gateway_session_key() if gateway_block else ""
            if current_key:
                _GATEWAY_CHAT[current_key] = chat_id
            if gateway_block and current_key:
                # v6.12.10: the block rides EVERY turn, not only new sessions
                # or key changes. Long Arena sessions compact their context
                # and the model "forgets" the tunnel credentials; a per-turn
                # handoff also delivers fresh data right after a mid-turn
                # recreation or a silent-death restart.
                native_prefix += gateway_block + "\n"
                gateway_key = current_key
                LOG.info("gateway: per-turn session block handed to %s native "
                         "chat %s (key=%s, form=%s, turn=%s)",
                         "new" if fresh_session else "continued",
                         chat_id[:8], current_key[:8],
                         "full" if full_manual else "compact", turns_so_far)
            if gateway_block and data.get("tools") is not False:
                handle = _register_subagent_context(chat_id, client, tz)
                if handle:
                    native_prefix += _subagent_guide(handle) + "\n"
        except Exception:
            LOG.exception("gateway injection failed")
        _LAST_NATIVE_CHAT.append(chat_id)
        del _LAST_NATIVE_CHAT[:-5]
        # v6.12.9: protocol blocks (memory, digest, gateway pairing, sub-agent
        # guide) ride inline in the message text again. The v6.12 file-pointer
        # hop stranded agents in the wild: the gateway credentials themselves
        # lived inside the guide file, yet reading that file required the
        # gateway-backed workspace tools the block was supposed to announce.
        # The chat UI keeps such preambles out of the bubble (splitPreamble /
        # cleanUserDisplayText) and the saved transcript keeps the clean user
        # text, so nothing leaks into the visible history.
        native_message = native_prefix + message

        def native_generate():
            _tl.error = None
            yield _sse({"type": "meta", "dual": False, "mode": "agent", "modality": "text",
                        "chat_id": chat_id, "permission_mode": _perm_mode(),
                        "names": {"a": "Agent", "b": None}})
            cfg = load_config()
            if data.get("tools") is not False and _gateway_enabled(cfg) and cfg.get("gateway_auto") is not False and not gateway_block:
                yield _sse({"type": "notice", "model": "a", "text":
                            "Gateway is not ready. The agent cannot access local tools or start sub-agents on this turn; check Settings → Gateway."})
            # The chat is persisted from the finally-block below, on EVERY
            # exit path (normal end, Stop, client disconnect): the native
            # session coordinates are published into `out` as they become
            # known, so the next message always continues this very chat
            # instead of starting a new Arena session.
            out = {"text": "", "reasoning": "", "tools": [], "files": [],
                   "native": existing.get("native"), "error": None}
            saved = False
            session_persisted = bool((existing.get("native") or {}).get("session_id"))
            if session_persisted:
                _native_live_register(chat_id, existing.get("native"))
            try:
                run = _native_agent_run(client, native_message, existing, tz, result=out,
                                        files=turn_attachments or None,
                                        user_message_id=native_user_message_id)
                returned = None
                while True:
                    try:
                        event = next(run)
                    except StopIteration as stop:
                        returned = stop.value
                        break
                    # Persist the Arena session coordinates the moment the
                    # session exists on Arena, so the chat is continuable
                    # even while the agent is still working.
                    if not session_persisted and (out.get("native") or {}).get("session_id"):
                        session_persisted = True
                        _native_live_register(chat_id, out.get("native"))
                        try:
                            _save_chat(chat_id, title=title, messages=list(nat_history), mode="agent",
                                       modality="text", model_a=None, model_b=None,
                                       eval_id=out["native"]["session_id"],
                                       agent_backend="arena", native=out["native"],
                                       gateway_session=gateway_key or None)
                        except Exception:
                            LOG.exception("native chat session save failed")
                    yield event
                if returned is not None:
                    out = returned
                if out.get("files") and data.get("tools") is not False:
                    bridge_state = out.get("native") or existing.get("native") or {}
                    out["native"] = bridge_state
                    yield from _native_file_bridge(out["files"], bridge_state)
            finally:
                _native_live_unregister(chat_id)
                if not saved:
                    saved = True
                    reply = {"role": "assistant", "text": out.get("text", ""), "text_b": "",
                             "names": {"a": "Agent", "b": None}}
                    if out.get("reasoning"):
                        reply["reasoning"] = out["reasoning"]
                    if out.get("tools"):
                        reply["tools"] = out["tools"]
                    # v6.12.20: Arena's own ids for the records of this reply.
                    # The next refresh matches this turn by id instead of
                    # guessing from its text.
                    turn_ids = out.get("assistant_message_ids") or []
                    if turn_ids:
                        reply["remote_id"] = str(turn_ids[0])
                        reply["remote_ids"] = [str(i) for i in turn_ids]
                    if out.get("error") and not out.get("text"):
                        reply["error"] = out["error"]
                    nat_history.append(reply)
                    native_state = out.get("native") or existing.get("native")
                    try:
                        _save_chat(chat_id, title=title, messages=nat_history, mode="agent",
                                   modality="text", model_a=None, model_b=None,
                                   eval_id=(native_state or {}).get("session_id"),
                                   agent_backend="arena", native=native_state,
                                   memory_hash=native_mem_hash,
                                   gateway_session=gateway_key or None,
                                   pending_digest=("" if native_digest else None))
                    except Exception:
                        LOG.exception("native chat save failed")
            yield _sse({"type": "done", "text_a": out.get("text", ""), "text_b": "",
                        "dual": False, "chat_id": chat_id,
                        "history_chars": _history_chars(nat_history)})

        return Response(
            stream_with_context(_sse_wrap(native_generate(), chat_id=chat_id)),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    # Each chat keeps its own history and Arena conversation.  A started
    # chat is locked to its stored mode/modality/models above, so `same`
    # holds for every follow-up and the same Arena conversation continues.
    existing_pair = contracts.normalize_ui_selection(existing.get("mode"), existing.get("modality")) if existing else (None, None)
    if existing_pair[1] == "auto" and (existing.get("messages") or existing.get("eval_id")):
        existing_pair = (existing_pair[0], "text")
    same = bool(existing) and existing_pair == (_ui_mode, _ui_modality)
    if _ui_mode == "agent" and same:
        preferred = _auto_agent_model(existing.get("model_a"),
                                      required_inputs=_attachment_kinds(turn_attachments))
        if preferred:
            model_a = preferred.get("model_id", preferred.get("id"))
    if _ui_mode == "agent" and agent_backend == "local" and turn_attachments:
        if not model_a:
            return jsonify({"error": "No available Agent model accepts this attachment. "
                            "Remove the attachment or try again after the model catalog refreshes.",
                            "code": "unsupported_attachment_model"}), 400
        model_error = _model_attachment_error(model_a, turn_attachments, "The automatic Agent model")
        if model_error:
            return jsonify({"error": model_error, "code": "unsupported_attachment_model"}), 400
    eval_id = existing.get("eval_id") if same else None
    wire_attachments = [
        {key: item[key] for key in ("name", "contentType", "url") if item.get(key)}
        for item in turn_attachments
    ]
    conv = {"eval_id": eval_id, "new": not eval_id, "mode": mode, "modality": modality,
            "model_a": model_a, "model_b": model_b, "chat_id": chat_id,
            "auto_model": _ui_mode == "agent", "reasoning": {"a": "", "b": ""},
            "lane_errors": {"a": [], "b": []},
            "attachments": wire_attachments or None,
            "guide_sent": bool(existing.get("tools_guide")),
            "mcp_guide_hash": existing.get("mcp_guide_hash"),
            "memory_hash": existing.get("memory_hash"),
            "delegate_sent": bool(existing.get("delegate_guide")),
            "title": existing.get("title") or message[:50], "tools": []}
    history = list(existing.get("messages") or [])
    user_entry = {"role": "user", "text": message}
    if turn_attachments:
        user_entry["attachments"] = turn_attachments
    history.append(user_entry)
    _conversation_history = history
    # The chat (with the user's prompt and its Arena session id) is on disk
    # from the moment the prompt is sent, so it shows in the sidebar and can
    # be reopened while the answer is still generating.
    if conv["new"] and not conv.get("eval_id"):
        conv["eval_id"] = generate_uuidv7()
    try:
        _save_chat(chat_id, title=conv["title"], messages=list(history), mode=_ui_mode,
                   modality=_ui_modality, model_a=model_a, model_b=model_b,
                   eval_id=conv.get("eval_id") if not conv["new"] else None,
                   tools_guide=bool(existing.get("tools_guide")) or None,
                   agent_backend=(agent_backend if _ui_mode == "agent" else None))
    except Exception:
        LOG.exception("chat early save failed")
    # Persistent memory + a pending compaction digest prefix the first
    # message of a fresh Arena session (memory resends only when changed).
    conv["prefix"] = ""
    conv["digest_used"] = False
    if modality not in ("image", "video"):
        digest = existing.get("pending_digest") or ""
        if _memory_enabled():
            block, mem_hash = _memory_block(_chosen_ws())
            if block and (conv["new"] or digest or mem_hash != conv.get("memory_hash")):
                conv["prefix"] += block
                conv["memory_hash"] = mem_hash
        if digest:
            conv["prefix"] += _digest_block(digest)
            conv["digest_used"] = True
    ui_mode, ui_modality = _ui_mode, _ui_modality
    if _ui_mode == "agent":
        names = {"a": "Agent", "b": None}
    elif _ui_mode == "battle":
        # Unrevealed Battle answers must stay nameless: a placeholder here
        # would be persisted on the reply and the UI would read it as an
        # already-revealed pair, hiding the vote bar forever.
        names = {"a": _model_name(model_a), "b": _model_name(model_b)}
    else:
        names = {"a": _model_name(model_a), "b": _model_name(model_b)}
    dual = mode in ("battle", "side-by-side")
    # Tools: Agent always; other text modes when a folder is chosen and the
    # composer toggle is on (clients that omit "tools" keep the old rule).
    tools_req = data.get("tools")
    if data.get("tools") is False:
        conv["mirror_ok"] = False
    tools_on = (ui_mode == "agent" and tools_req is not False) or (
        ui_mode != "agent"
        and modality in ("chat", "search")
        and (tools_req is True or (_chosen_ws() is not None and tools_req is None)))
    # Sub-agent delegation belongs to top-level tool chats; child chats
    # (parent_id set) cannot delegate further.
    conv["allow_delegate"] = bool(tools_on) and not existing.get("parent_id")

    def generate():
        _tl.error = None
        yield _sse({"type": "meta", "dual": dual, "mode": ui_mode, "modality": ui_modality,
                    "chat_id": conv["chat_id"], "permission_mode": _perm_mode(), "names": names})
        send = (conv.get("prefix") or "") + message
        if modality == "webdev" and not dual and not conv["new"]:
            changed, note = _local_edits(_code_root(conv["chat_id"], conv["title"], "a", conv["mode"]))
            if changed:
                send = note + send
                yield _sse({"type": "notice", "text": "Sent your local edits to the AI: " + ", ".join(changed)})
        history_chars = _history_chars(history)
        if fanout_models:
            out = yield from _fanout_run(client, message, conv, fanout_models)
        elif tools_on:
            out = yield from _agent_run(client, send, conv)
        else:
            out = yield from _turn_auto(client, send, conv)
        out = out or {"a": "", "b": ""}
        if modality == "webdev" and not _tl.error:
            yield from _collect_webdev_previews(client, conv)
        # conv carries this chat's own Arena session id; the shared client
        # Field is not used, so parallel chats cannot cross their sessions.
        clean = agent.strip_tool_calls if (tools_on or fanout_models) else str
        reply = {"role": "assistant", "text": clean(out["a"]), "text_b": clean(out["b"]), "names": names}
        reasoning = conv.get("reasoning") or {}
        if reasoning.get("a"):
            reply["reasoning"] = reasoning["a"]
        if reasoning.get("b"):
            reply["reasoning_b"] = reasoning["b"]
        if conv["tools"]:
            reply["tools"] = conv["tools"]
        ckpts = {l: (conv.get(f"_checkpoint_{l}") or {}).get("id")
                 for l in ("a", "b") if (conv.get(f"_checkpoint_{l}") or {}).get("id")}
        if ckpts:
            reply["checkpoints"] = ckpts
        if conv.get("sandbox"):
            reply["sandbox"] = conv["sandbox"]
        if dual or modality == "webdev":
            arena_ids = conv.get("last_arena_ids") or {}
            if arena_ids.get("a") and (not dual or arena_ids.get("b")):
                reply["arena_message_ids"] = arena_ids
        if conv.get("preview_artifacts"):
            reply["artifacts"] = conv["preview_artifacts"]
        lane_errors = {key: list(values) for key, values in (conv.get("lane_errors") or {}).items() if values}
        if lane_errors:
            reply["lane_errors"] = lane_errors
        if not (out["a"] or out["b"]) and _tl.error:
            reply["error"] = _tl.error
        history.append(reply)
        _save_chat(conv["chat_id"], title=conv["title"], messages=history, mode=ui_mode,
                   modality=ui_modality, model_a=model_a, model_b=model_b,
                   eval_id=(conv.get("eval_id") if not conv["new"] else None),
                   tools_guide=bool(tools_on) or bool(existing.get("tools_guide")),
                   agent_backend=("local" if ui_mode == "agent" else None),
                   mcp_guide_hash=conv.get("mcp_guide_hash"),
                   memory_hash=conv.get("memory_hash"),
                   delegate_guide=bool(conv.get("delegate_sent")),
                   pending_digest=("" if conv.get("digest_used") else None))
        if (not reply["text"].strip() and not reply["text_b"].strip()
                and modality in ("chat", "search")
                and not conv.get("media_saved") and not conv["tools"] and not _tl.error):
            yield _sse({"type": "notice", "level": "warn",
                        "text": "The model returned an empty reply. In a long conversation this usually "
                                "means Arena's context limit for this chat was reached — press Compact "
                                "(next to Workspace Sync) to continue here with a fresh context."})
        total_chars = _history_chars(history)
        # Tool chats re-bill the whole history every round, so nudge
        # towards Compact earlier than in plain chats (v5.1.5).
        warn_at = CONTEXT_WARN_CHARS * 5 // 8 if tools_on else CONTEXT_WARN_CHARS
        if history_chars < warn_at <= total_chars:
            yield _sse({"type": "notice", "level": "warn",
                        "text": f"This conversation is getting long (~{total_chars // 1000}k characters) "
                                "and may be close to Arena's context limit. Press Compact (next to "
                                "Workspace Sync) to continue in a fresh session with a summary — "
                                "otherwise replies may start coming back empty."})
        done_event = {"type": "done", "text_a": out["a"], "text_b": out["b"], "dual": dual,
                      "chat_id": conv["chat_id"], "history_chars": total_chars,
                      "msg_index": len(history) - 1}
        if reply.get("arena_message_ids"):
            done_event["arena_message_ids"] = reply["arena_message_ids"]
        if reply.get("checkpoints"):
            done_event["checkpoints"] = reply["checkpoints"]
        yield _sse(done_event)

    return Response(
        stream_with_context(_sse_wrap(generate(), chat_id=chat_id)),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------- File CRUD (IDE) ----------

def _safe_resolve(rel_path: str) -> Path:
    """Resolve a user-supplied path, blocking traversal outside home."""
    home = Path.home().resolve()
    if rel_path in ("", "."):
        return home
    p = Path(rel_path).expanduser()
    p = (p if p.is_absolute() else home / p).resolve()
    if p != home and home not in p.parents:
        raise PermissionError("Access denied: outside home directory")
    return p


@app.route("/api/files")
def api_files_list():
    rel = request.args.get("path", ".")
    try:
        p = _safe_resolve(rel)
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    if not p.is_dir():
        return jsonify({"error": "Not a directory"}), 400
    items = []
    try:
        for child in sorted(p.iterdir()):
            try:
                items.append({
                    "name": child.name,
                    "path": str(child),
                    "is_dir": child.is_dir(),
                    "size": child.stat().st_size if child.is_file() else 0,
                })
            except (PermissionError, OSError):
                pass
    except PermissionError:
        return jsonify({"error": "Permission denied"}), 403
    return jsonify({"files": items, "cwd": str(p)})


@app.route("/api/files/read")
def api_files_read():
    rel = request.args.get("path", "")
    if not rel:
        return jsonify({"error": "No path"}), 400
    try:
        p = _safe_resolve(rel)
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    if not p.is_file():
        return jsonify({"error": "Not a file"}), 404
    if p.stat().st_size > 2 * 1024 * 1024:
        return jsonify({"error": "File too large (>2 MB)"}), 400
    try:
        content = p.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({"content": content, "path": str(p)})


@app.route("/api/files/write", methods=["POST"])
def api_files_write():
    data = request.get_json(silent=True) or {}
    rel = data.get("path", "")
    content = data.get("content", "")
    if not rel:
        return jsonify({"error": "No path"}), 400
    try:
        p = _safe_resolve(rel)
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return jsonify({"ok": True, "path": str(p)})


@app.route("/api/files/delete", methods=["POST"])
def api_files_delete():
    data = request.get_json(silent=True) or {}
    rel = data.get("path", "")
    if not rel:
        return jsonify({"error": "No path"}), 400
    try:
        p = _safe_resolve(rel)
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    if p.is_file():
        p.unlink()
    elif p.is_dir():
        import shutil
        shutil.rmtree(p)
    else:
        return jsonify({"error": "Not found"}), 404
    return jsonify({"ok": True})


@app.route("/api/files/mkdir", methods=["POST"])
def api_files_mkdir():
    data = request.get_json(silent=True) or {}
    rel = data.get("path", "")
    if not rel:
        return jsonify({"error": "No path"}), 400
    try:
        p = _safe_resolve(rel)
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    p.mkdir(parents=True, exist_ok=True)
    return jsonify({"ok": True, "path": str(p)})


# ---------- Terminal ----------

TERMINAL_TIMEOUT = 600  # seconds; a real install or build must not be cut short


@app.route("/api/terminal", methods=["POST"])
def api_terminal():
    import subprocess
    data = request.get_json(silent=True) or {}
    cmd = data.get("command", "").strip()
    if not cmd:
        return jsonify({"error": "No command"}), 400
    if permissions.CATASTROPHIC.search(cmd):
        return jsonify({"error": "This command is never allowed"}), 403
    blocked = ["format", "del /s", "rd /s", "rmdir /s", "rm -rf /"]
    for b in blocked:
        if b in cmd.lower():
            return jsonify({"error": f"Blocked: {b}"}), 403
    try:
        result = subprocess.run(
            (["cmd.exe", "/d", "/s", "/c", agent.escape_cmd_ampersands(cmd)]
             if sys.platform == "win32" else ["/bin/sh", "-lc", cmd]),
            shell=False, capture_output=True, text=True,
            timeout=TERMINAL_TIMEOUT, cwd=str(Path.home()),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return jsonify({
            "output": result.stdout[-4000:] if result.stdout else "",
            "error": result.stderr[-2000:] if result.stderr else "",
            "code": result.returncode,
        })
    except subprocess.TimeoutExpired:
        return jsonify({"error": f"Command timed out ({TERMINAL_TIMEOUT}s)"}), 408
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ---------- Guard, permissions, engine, diagnostics, workspace ----------

@app.route("/api/diag/dump", methods=["POST", "GET"])
def api_diag_dump():
    reason = str(request.values.get("reason") or "manual dump")
    LOG.warning("[diag] dump on demand: %s", reason)
    return jsonify({"ok": True, "reason": reason})


@app.route("/api/diag", methods=["POST"])
def api_diag():
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "")[:400]
    kind = str(data.get("kind") or "info")
    if kind in ("error", "slow"):
        LOG.warning("[ui] %s", message)
    return jsonify({"ok": True})


@app.before_request
def _diag_request_start():
    """Diagnostics: every HTTP request, its thread and its arrival time.

    A freeze that happens while a request is in flight is invisible in a normal
    log. This records the start of every call with the thread that runs it, so
    the last line before silence names the exact request that never returned.
    """
    try:
        from arena import diag
        if diag.enabled():
            diag.note(f"HTTP {request.method} {request.path} "
                      f"(поток {threading.current_thread().name})")
            _diag_mark(request.path)
    except Exception:
        pass
    return None


@app.after_request
def _diag_request_end(response):
    """Diagnostics: how long the request took, so slow ones stand out."""
    try:
        from arena import diag
        if diag.enabled():
            started = getattr(_diag_tl, "started", None)
            if started is not None:
                cost = time.time() - started
                level = diag.LOG.warning if cost >= 1.0 else diag.LOG.info
                level("[diag] HTTP %s %s -> %s за %.2f с",
                      request.method, request.path, response.status_code, cost)
    except Exception:
        pass
    return response


_diag_tl = threading.local()


def _diag_mark(path: str) -> None:
    _diag_tl.started = time.time()
    _diag_tl.path = path


def _allowed_hosts():
    """Hosts this server answers to: loopback, plus an explicit opt-in list.

    The app is a local one, so anything that is not loopback is refused — that
    is what blocks other sites, DNS rebinding and generated previews. Setting
    ARENA_ALLOW_HOSTS to a comma-separated list of host suffixes opts a known
    development proxy back in; nothing is allowed unless it is named there.
    """
    extra = tuple(part.strip().lower().lstrip(".")
                  for part in (os.environ.get("ARENA_ALLOW_HOSTS") or "").split(",")
                  if part.strip())
    return ("127.0.0.1", "localhost"), extra


@app.before_request
def _local_same_origin_only():
    """Only this app's own page may drive the API: blocks other sites, DNS rebinding and generated previews."""
    loopback, extra = _allowed_hosts()
    host = request.host.rsplit(":", 1)[0].lower()
    if host not in loopback and not any(host == suffix or host.endswith("." + suffix)
                                        for suffix in extra):
        return jsonify({"error": "Unknown host"}), 403
    if request.path.startswith("/api/"):
        token = request.headers.get("X-Arena-Token") or ""
        instance = request.headers.get("X-Arena-Instance-Token") or ""
        handoff = (request.path == "/api/deep-link" and request.method == "POST" and INSTANCE_TOKEN
                   and hmac.compare_digest(instance, str(INSTANCE_TOKEN)))
        if not handoff and not hmac.compare_digest(token, _API_TOKEN):
            return jsonify({"error": "Missing or invalid API token"}), 403
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    origin = request.headers.get("Origin")
    if origin:
        # Compare the authority, not the whole URL: behind a development proxy
        # the page is https while this server is http, and the host is still
        # the same one — which is what "its own page" means here.
        if urlparse(origin).netloc.lower() != request.host.lower():
            return jsonify({"error": "Cross-origin request blocked"}), 403
    if (request.path.startswith("/api/") and request.get_data() and not request.is_json
            and request.path != "/api/uploads"):
        return jsonify({"error": "JSON body required"}), 415
    return None


@app.route("/api/permission-mode", methods=["GET", "POST"])
def api_permission_mode():
    if request.method == "POST":
        mode = (request.get_json(silent=True) or {}).get("mode")
        if mode not in permissions.MODES:
            return jsonify({"ok": False, "error": f"Unknown permission mode: {mode}"}), 400
        _settings_store({"permission_mode": mode})
    mode = permissions.normalize(_settings_value("permission_mode"))
    return jsonify({"ok": True, "mode": mode, "label": permissions.MODES[mode],
                    "modes": permissions.MODES, "track": _request_track()})


@app.route("/api/permissions")
def api_permissions():
    return jsonify(BROKER.pending())


@app.route("/api/permissions/<pid>", methods=["POST"])
def api_permission_answer(pid):
    decision = (request.get_json(silent=True) or {}).get("decision")
    if decision not in ("allow", "always", "deny"):
        return jsonify({"ok": False, "error": "decision must be allow, always or deny"}), 400
    if not BROKER.resolve(pid, decision):
        return jsonify({"ok": False, "error": "This request was already answered or has expired."}), 404
    return jsonify({"ok": True})


@app.route("/api/desktop-connectors")
def api_desktop_connectors():
    return jsonify(DESKTOP_CONNECTORS.list_all())


@app.route("/api/desktop-connectors/enable", methods=["POST"])
def api_desktop_connectors_enable():
    payload = request.get_json(silent=True) or {}
    slug = str(payload.get("slug") or payload.get("name") or "").strip()
    enabled = bool(payload.get("enabled"))
    if not slug:
        return jsonify({"ok": False, "error": "Connector slug is required"}), 400
    try:
        return jsonify(DESKTOP_CONNECTORS.set_enabled(slug, enabled))
    except KeyError as e:
        return jsonify({"ok": False, "error": str(e)}), 404


@app.route("/api/desktop-connectors/config", methods=["POST"])
def api_desktop_connectors_config():
    payload = request.get_json(silent=True) or {}
    slug = str(payload.get("slug") or payload.get("name") or "").strip()
    values = payload.get("values") if isinstance(payload.get("values"), dict) else {}
    if not slug:
        return jsonify({"ok": False, "error": "Connector slug is required"}), 400
    try:
        res = DESKTOP_CONNECTORS.set_config(slug, values)
        if payload.get("enable") is True:
            res = DESKTOP_CONNECTORS.set_enabled(slug, True)
        return jsonify(res)
    except KeyError as e:
        return jsonify({"ok": False, "error": str(e)}), 404


@app.route("/api/workspace/apply-lane", methods=["POST"])
def api_workspace_apply_lane():
    """Copy isolated Battle / Side-by-Side lane changes (option-a or option-b) into the workspace root."""
    payload = request.get_json(silent=True) or {}
    lane = str(payload.get("lane") or "").strip().lower()
    if lane not in ("a", "b"):
        return jsonify({"ok": False, "error": "lane must be 'a' or 'b'"}), 400
    root = _workspace_dir()
    lane_dir = root / agent.LANE_DIRS[lane]
    if not lane_dir.is_dir():
        return jsonify({"ok": False, "error": f"No isolated changes found for Option {lane.upper()} ({lane_dir.name})."}), 404
    copied = []
    for src in lane_dir.rglob("*"):
        if not src.is_file():
            continue
        rel = src.relative_to(lane_dir)
        if rel.parts and rel.parts[0] in (".arena-artifacts", "option-a", "option-b"):
            continue
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(str(rel).replace("\\", "/"))
    return jsonify({"ok": True, "lane": lane, "root": str(root), "copied": copied, "count": len(copied)})


@app.route("/api/engine")
def api_engine():
    return jsonify(dict(ENGINE.state(), desktop=_engine_on()))


@app.route("/api/engine/show", methods=["POST"])
def api_engine_show():
    if not _engine_on():
        return jsonify({"ok": False, "error": "The arena.ai window exists only in the desktop app."}), 400
    ENGINE.show()
    return jsonify({"ok": True})


@app.route("/api/engine/hide", methods=["POST"])
def api_engine_hide():
    if _engine_on():
        ENGINE.close_pane()
    return jsonify({"ok": True})


def _native_hard_stop(chat_id: str, repeat_delay: float = 3.0) -> threading.Thread:
    """v6.12.11: make Stop reach a runner that is inside a long tool step.

    The stream loop alone is not enough: it hands the stop marker over at a
    record boundary, and the Arena runner only reads appends BETWEEN steps -
    a nine-minute bash command therefore swallowed the old Stop entirely.
    Here, right at the moment the person presses Stop: the marker goes out
    with fresh session coordinates, every shell process this chat started on
    this computer (gateway run_cmd, background commands) is killed so the
    current step ends at once, and the marker is repeated once more.
    """
    def _work():
        try:
            chat = _load_chat(chat_id) or {}
            nat = chat.get("native") or {}
            session_id = nat.get("session_id")
            if session_id:
                client = get_client()
                addr, pat, _cerr = _native_coords(session_id)
                addr = addr or nat.get("trigger_address") or session_id
                for attempt in (1, 2):
                    _resp, status = _native_append(client, addr, pat,
                                                   native_agent.STOP_BODY)
                    LOG.info("native stop: append HTTP %s for %s (attempt %s)",
                             status, session_id, attempt)
                    if status == 200:
                        break
                    time.sleep(1.5)
            if str(chat_id) in [str(v) for v in _GATEWAY_CHAT.values()]:
                killed = agent.kill_shell_procs("gateway")
                if killed:
                    LOG.info("native stop: killed %s running gateway shell "
                             "process(es) for chat %s", killed, chat_id)
            killed = agent.kill_shell_procs(str(chat_id))
            if killed:
                LOG.info("native stop: killed %s running background shell "
                         "process(es) for chat %s", killed, chat_id)
            if session_id and repeat_delay:
                time.sleep(repeat_delay)
                _resp, status = _native_append(client, addr, pat,
                                               native_agent.STOP_BODY)
                LOG.info("native stop: repeat append HTTP %s for %s",
                         status, session_id)
        except Exception:
            LOG.exception("native stop: hard-stop failed")

    thread = threading.Thread(target=_work, daemon=True)
    thread.start()
    return thread


@app.route("/api/stop", methods=["POST"])
def api_stop():
    data = request.get_json(silent=True) or {}
    chat_id = data.get("chat_id")
    if chat_id:
        # Stop only this chat; other chats keep working.
        _chat_stop_event(str(chat_id)).set()
        cancelled = _NATIVE_SUBAGENTS.cancel_parent(str(chat_id))
        _native_hard_stop(str(chat_id))
    else:
        _stop.set()
        cancelled = BROKER.cancel_all()
    if _engine_on() and ENGINE.challenge == "recaptcha":
        ENGINE.cancel_check()
    return jsonify({"ok": True, "cancelled": cancelled})


@app.route("/api/doctor")
def api_doctor():
    """Check each outside contract the app relies on and explain failures in plain words."""
    checks = []

    def add(name, ok, detail):
        checks.append({"name": name, "ok": ok, "detail": detail})

    client = get_client()
    html = ""
    try:
        r = requests.get(contracts.ORIGIN, timeout=15, headers={"User-Agent": client.session.headers.get("User-Agent", "")})
        html = r.text
        add("arena.ai reachable", r.status_code == 200, f"HTTP {r.status_code}" if r.status_code == 200
            else contracts.classify_error(r.status_code, html[:4000])["message"])
    except requests.RequestException as e:
        add("arena.ai reachable", False, f"Network error: {e}")
    live = (ENGINE.page_site_key() if _engine_on() and ENGINE.ready() else None) or contracts.discover_site_keys(html).get("v3")
    if not live:
        add("reCAPTCHA key", None, "not found in the page; the engine falls back to the built-in key")
    else:
        add("reCAPTCHA key", True, "matches the built-in key" if live == contracts.KEYS["v3"]
            else "arena.ai uses a new key; the engine reads it from the page, so chats keep working")
    try:
        models = _catalog_models()
        add("Model catalog", bool(models), f"{len(models)} models" if models
            else "empty: arena.ai may have changed /nextjs-api/model-catalog")
    except Exception as e:
        add("Model catalog", False, str(e))
    st = ENGINE.state()
    if _engine_on():
        add("arena.ai engine", st["ready"], "ready" if st["ready"] else
            (f"waiting for a {st['challenge']} check: press Show arena.ai" if st["challenge"]
             else f"loading ({st['host'] or 'no page yet'})"))
    else:
        add("arena.ai engine", None, "off: run Arena-Desktop.exe for in-app sign-in and human checks")
    if _signed_in_somewhere(client):
        user, err = _check_session(client, force=True)
        add("Session", bool(user), (user.get("email") or "guest session") if user else (err or "not signed in"))
    else:
        add("Session", False, "not signed in")
    ws = _workspace_dir()
    try:
        ws.mkdir(parents=True, exist_ok=True)
        probe = ws / ".arena-write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        add("Workspace writable", True, str(ws))
    except OSError as e:
        add("Workspace writable", False, f"{ws}: {e}")
    add("Contract overrides", None if _overrides else True,
        ", ".join(_overrides) if _overrides else "none (built-in contracts)")
    return jsonify({"checks": checks, "permission_mode": _perm_mode()})


def _allowed_root(raw) -> Optional[Path]:
    try:
        p = Path(str(raw or "")).expanduser().resolve()
    except (OSError, ValueError):
        return None
    for base in (workspace.PROJECTS_DIR.resolve(), _workspace_dir().resolve()):
        if p == base or base in p.parents:
            return p
    return None


@app.route("/api/workspace")
def api_workspace():
    root = _workspace_dir()
    return jsonify({"workspace": str(root), "exists": root.is_dir(), "projects_dir": str(workspace.PROJECTS_DIR),
                    "panel_root": str(_panel_workspace_root()), "projects": workspace.list_projects(),
                    "track": _request_track()})


def _workspace_panel_path(rel: str = "."):
    root = _panel_workspace_root()
    value = (rel or ".").strip()
    if value in ("", "."):
        return root, root
    candidate = Path(value).expanduser()
    if candidate.is_absolute():
        raise PermissionError("Workspace panel paths must be relative")
    target = (root / candidate).resolve()
    if target != root and root not in target.parents:
        raise PermissionError("Access denied: outside the workspace folder")
    return target, root


@app.route("/api/workspace/tree")
def api_workspace_tree():
    try:
        target, root = _workspace_panel_path(request.args.get("path", "."))
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return jsonify({"error": f"Workspace is unavailable: {e}"}), 500
    if not target.is_dir():
        return jsonify({"error": "Not a directory"}), 400
    try:
        limit = max(1, min(500, int(request.args.get("limit", "300"))))
    except ValueError:
        limit = 300
    entries = []
    truncated = False
    try:
        children = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError as e:
        return jsonify({"error": str(e)}), 500
    for child in children:
        if child.name == ".arena-write-test":
            continue
        if len(entries) >= limit:
            truncated = True
            break
        try:
            stat = child.stat()
            entries.append({
                "name": child.name,
                "path": child.relative_to(root).as_posix(),
                "is_dir": child.is_dir(),
                "size": stat.st_size if child.is_file() else 0,
                "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            })
        except OSError:
            continue
    rel = "." if target == root else target.relative_to(root).as_posix()
    return jsonify({"root": str(root), "path": rel, "entries": entries, "truncated": truncated})


@app.route("/api/workspace/file")
def api_workspace_file():
    try:
        target, root = _workspace_panel_path(request.args.get("path", ""))
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    if not target.is_file():
        return jsonify({"error": "File not found"}), 404
    if target.stat().st_size > 512 * 1024:
        return jsonify({"error": "File is too large for preview (512 KB limit)"}), 400
    try:
        data = target.read_bytes()
    except OSError as e:
        return jsonify({"error": str(e)}), 500
    if b"\x00" in data[:8192]:
        return jsonify({"error": "Binary files cannot be previewed as text"}), 415
    return jsonify({
        "path": target.relative_to(root).as_posix(),
        "name": target.name,
        "size": len(data),
        "content": data.decode("utf-8", errors="replace"),
    })


@app.route("/api/workspace/download")
def api_workspace_download():
    # Raw bytes for drag-from-tree-into-composer: the client wraps them in
    # a File and runs the normal attachment upload (same limits apply).
    try:
        target, _root = _workspace_panel_path(request.args.get("path", ""))
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    if not target.is_file():
        return jsonify({"error": "File not found"}), 404
    if target.stat().st_size > 30 * 1024 * 1024:
        return jsonify({"error": "File is too large to attach (30 MB limit)"}), 400
    return send_file(target, as_attachment=True, download_name=target.name)


@app.route("/api/workspace/preview/<path:subpath>")
def api_workspace_preview(subpath):
    # Inline serving for the workspace preview: relative assets of an HTML
    # page resolve inside the workspace like a tiny static server. Path
    # containment via _workspace_panel_path; the document itself is
    # sandboxed by CSP (opaque origin, scripts cannot reach the app API).
    try:
        target, _root = _workspace_panel_path(subpath)
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    if not target.is_file():
        return jsonify({"error": "File not found"}), 404
    if target.stat().st_size > 30 * 1024 * 1024:
        return jsonify({"error": "File is too large to preview (30 MB limit)"}), 400
    import mimetypes
    mime, _enc = mimetypes.guess_type(target.name)
    resp = send_file(target, mimetype=mime or "application/octet-stream", conditional=True)
    resp.headers["Content-Security-Policy"] = "sandbox allow-scripts allow-modals allow-popups"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@app.route("/api/workspace/set", methods=["POST"])
def api_workspace_set():
    payload = request.get_json(silent=True) or {}
    track = "google" if str(payload.get("track") or "").lower() == "google" else "arena"
    _set_track(track)
    if payload.get("clear"):
        if track == "google":
            cfg = load_config()
            scoped = dict(cfg.get("google_settings") or {})
            scoped.pop("workspace_dir", None)
            cfg["google_settings"] = scoped
            save_config(cfg)
        else:
            cfg = load_config()
            cfg.pop("workspace_dir", None)
            save_config(cfg)
        return jsonify({"ok": True, "workspace": str(_workspace_dir()), "cleared": True,
                        "track": track})
    raw = ((payload.get("path") or "")).strip().strip('"')
    if not raw:
        return jsonify({"ok": False, "error": "No folder given"}), 400
    root = Path(raw).expanduser()
    if not root.is_absolute():
        return jsonify({"ok": False, "error": "Use a full folder path, like C:\\Users\\you\\project"}), 400
    root = root.resolve()
    if root == Path(root.anchor) or root == Path.home().resolve():
        return jsonify({"ok": False, "error": "Pick a project folder, not a whole drive or your home folder."}), 400
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return jsonify({"ok": False, "error": f"Cannot use that folder: {e}"}), 400
    _settings_store({"workspace_dir": str(root)})
    return jsonify({"ok": True, "workspace": str(root), "track": track})


@app.route("/api/workspace/save", methods=["POST"])
def api_workspace_save():
    """The user pressed Save to disk on a code answer: that click is the approval."""
    data = request.get_json(silent=True) or {}
    key = (data.get("chat_id") or _current_chat_id, data.get("lane") or "a")
    item = _last_webdev.get(key)
    if not item:
        return jsonify({"ok": False, "error": "No code files from this chat to save. Send a Code message first."}), 404
    root = workspace.project_dir(key[0], item["title"], key[1], base=_chosen_ws())
    plan = workspace.plan_project(root, item["files"])
    written, deleted = workspace.apply_project(plan)
    return jsonify({"ok": True, "root": str(root), "written": written, "deleted": deleted,
                    "files": plan["files"], "preview": _preview_url(root)})


@app.route("/api/workspace/zip")
def api_workspace_zip():
    root = _allowed_root(request.args.get("path"))
    if not root or not root.is_dir():
        return jsonify({"error": "Only project folders can be zipped."}), 403
    return send_file(io.BytesIO(workspace.zip_dir(root)), mimetype="application/zip", as_attachment=True,
                     download_name=f"{root.parent.name}-{root.name}.zip")


@app.route("/api/workspace/open", methods=["POST"])
def api_workspace_open():
    root = _allowed_root((request.get_json(silent=True) or {}).get("path"))
    if not root or not root.is_dir():  # folders only: opening a file would run it
        return jsonify({"ok": False, "error": "Only project folders can be opened."}), 403
    if not hasattr(os, "startfile"):
        return jsonify({"ok": False, "error": "Opening folders works on Windows only.", "path": str(root)}), 400
    os.startfile(str(root))
    return jsonify({"ok": True})


# ---------- Workspace Git panel ----------
# Deliberately narrow: status/diff/stage/unstage/commit inside the folder
# already selected as Workspace.  No shell, no push/pull, no branch changes,
# and no operation on a parent repository when Workspace is only a subfolder.

_GIT_DIFF_LIMIT = 200_000
_GIT_MAX_PATHS = 250


class _GitError(RuntimeError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _git_run(root: Path, args, check=True, timeout=30):
    executable = shutil.which("git")
    if not executable:
        raise _GitError("Git is not installed or is not available on PATH.", 501)
    env = dict(os.environ)
    env.update({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
    try:
        result = subprocess.run(
            [executable, "-C", str(root), *args],
            cwd=str(root), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise _GitError(f"Git {' '.join(args[:2])} timed out.", 408)
    except OSError as exc:
        raise _GitError(f"Could not run Git: {exc}", 500)
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "Git command failed.").strip()
        raise _GitError(detail[:1200] or "Git command failed.", 400)
    return result


def _git_repo_root() -> Path:
    root = _panel_workspace_root()
    if not root.is_dir():
        raise _GitError("Choose an existing Workspace folder first.", 400)
    result = _git_run(root, ["rev-parse", "--show-toplevel"], check=False)
    if result.returncode != 0:
        raise _GitError("The selected Workspace folder is not a Git repository.", 404)
    top = Path(result.stdout.strip()).expanduser().resolve()
    if top != root:
        raise _GitError(
            "The Git panel works only when the selected Workspace is the repository root. "
            f"Select {top} as the Workspace folder to use it.", 400)
    return root


def _git_validate_paths(values, root: Path):
    if not isinstance(values, list) or not values:
        raise _GitError("Choose at least one file.", 400)
    if len(values) > _GIT_MAX_PATHS:
        raise _GitError(f"Choose no more than {_GIT_MAX_PATHS} files at a time.", 400)
    paths = []
    for value in values:
        if not isinstance(value, str) or not value.strip() or value.strip() == ".":
            raise _GitError("One Git path is empty or invalid.", 400)
        try:
            target, checked_root = _workspace_panel_path(value)
        except PermissionError as exc:
            raise _GitError(str(exc), 403)
        if checked_root != root or target == root:
            raise _GitError("Git paths must name files or folders inside the Workspace.", 400)
        rel = target.relative_to(root).as_posix()
        if rel not in paths:
            paths.append(rel)
    return paths


def _git_status_payload(root: Path):
    branch = _git_run(root, ["branch", "--show-current"]).stdout.strip()
    detached = not branch
    if detached:
        head = _git_run(root, ["rev-parse", "--short", "HEAD"], check=False)
        branch = head.stdout.strip() or "No commits yet"

    raw = _git_run(root, ["status", "--porcelain=v1", "-z", "--untracked-files=normal"]).stdout
    records = [part for part in raw.split("\0") if part]
    files = []
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if len(record) < 4:
            continue
        x_status, y_status = record[0], record[1]
        path = record[3:]
        original = None
        if x_status in "RC" or y_status in "RC":
            if index < len(records):
                original = records[index]
                index += 1
        untracked = x_status == "?" and y_status == "?"
        conflict = (x_status == "U" or y_status == "U" or
                    (x_status + y_status) in {"AA", "DD"})
        files.append({
            "path": path,
            "orig_path": original,
            "index_status": x_status,
            "worktree_status": y_status,
            "staged": bool(not untracked and x_status not in (" ", "?")),
            "unstaged": bool(not untracked and y_status not in (" ", "?")),
            "untracked": untracked,
            "conflict": conflict,
        })

    commits = []
    log = _git_run(root, ["log", "-5", "--pretty=format:%H%x1f%h%x1f%s%x1f%cr%x1e"], check=False)
    if log.returncode == 0:
        for chunk in log.stdout.split("\x1e"):
            Fields = chunk.strip("\n").split("\x1f")
            if len(Fields) == 4 and Fields[0]:
                commits.append({"hash": Fields[0], "short_hash": Fields[1],
                                "subject": Fields[2], "relative_time": Fields[3]})
    staged_count = sum(1 for item in files if item["staged"])
    unstaged_count = sum(1 for item in files if item["unstaged"])
    untracked_count = sum(1 for item in files if item["untracked"])
    return {
        "ok": True, "available": True, "root": str(root), "branch": branch,
        "detached": detached, "files": files, "staged_count": staged_count,
        "unstaged_count": unstaged_count, "untracked_count": untracked_count,
        "clean": not files, "recent_commits": commits,
    }


@app.route("/api/workspace/git/status")
def api_workspace_git_status():
    try:
        return jsonify(_git_status_payload(_git_repo_root()))
    except _GitError as exc:
        return jsonify({"ok": False, "available": False, "error": str(exc)}), exc.status


@app.route("/api/workspace/git/diff")
def api_workspace_git_diff():
    try:
        root = _git_repo_root()
        paths = _git_validate_paths([request.args.get("path", "")], root)
        path = paths[0]
        staged = request.args.get("staged") == "1"
        untracked = _git_run(root, ["ls-files", "--others", "--exclude-standard", "--", path]).stdout.strip()
        if untracked and not staged:
            return jsonify({"ok": True, "path": path, "staged": False, "untracked": True,
                            "diff": "", "truncated": False,
                            "message": "Untracked file. Stage it to include it in Git; its contents are still available in Files."})
        args = ["diff", "--no-ext-diff", "--no-color"]
        if staged:
            args.append("--cached")
        args.extend(["--", path])
        diff = _git_run(root, args).stdout
        return jsonify({"ok": True, "path": path, "staged": staged, "untracked": False,
                        "diff": diff[:_GIT_DIFF_LIMIT], "truncated": len(diff) > _GIT_DIFF_LIMIT})
    except _GitError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status


def _git_mutation(action: str):
    root = _git_repo_root()
    data = request.get_json(silent=True) or {}
    if action == "commit":
        message = str(data.get("message") or "").strip()
        if not message:
            raise _GitError("Write a commit message first.", 400)
        if len(message) > 5000:
            raise _GitError("The commit message is too long (5,000 characters maximum).", 400)
        staged = _git_run(root, ["diff", "--cached", "--quiet"], check=False)
        if staged.returncode == 0:
            raise _GitError("Stage at least one change before committing.", 400)
        if staged.returncode not in (0, 1):
            raise _GitError((staged.stderr or "Could not inspect staged changes.").strip()[:1200], 400)
        _git_run(root, ["commit", "-m", message], timeout=120)
        payload = _git_status_payload(root)
        payload["committed"] = payload["recent_commits"][0] if payload["recent_commits"] else None
        return payload

    if action == "stage" and data.get("all") is True:
        _git_run(root, ["add", "-A", "--", "."])
        return _git_status_payload(root)
    paths = _git_validate_paths(data.get("paths"), root)
    if action == "stage":
        _git_run(root, ["add", "--", *paths])
    elif action == "unstage":
        has_head = _git_run(root, ["rev-parse", "--verify", "HEAD"], check=False).returncode == 0
        if has_head:
            _git_run(root, ["restore", "--staged", "--", *paths])
        else:
            _git_run(root, ["rm", "--cached", "-r", "--", *paths])
    else:  # pragma: no cover - routes constrain the action
        raise _GitError("Unknown Git action.", 400)
    return _git_status_payload(root)


@app.route("/api/workspace/git/stage", methods=["POST"])
def api_workspace_git_stage():
    try:
        return jsonify(_git_mutation("stage"))
    except _GitError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status


@app.route("/api/workspace/git/unstage", methods=["POST"])
def api_workspace_git_unstage():
    try:
        return jsonify(_git_mutation("unstage"))
    except _GitError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status


@app.route("/api/workspace/git/commit", methods=["POST"])
def api_workspace_git_commit():
    try:
        return jsonify(_git_mutation("commit"))
    except _GitError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status


# ---------- Arena account connectors (official, live from arena.ai) ----------
#
# arena.ai exposes its Agent Mode connectors under /api/connectors: a live
# catalog ({slug, displayName, description, logoUrl, authStatus}), a status
# endpoint, POST /:slug/link-token (Merge/AgentHandler link widget token),
# DELETE /:slug and POST /sync.  Fetching the catalog live means connectors
# Arena adds later appear here automatically.  Connecting runs the same
# AgentHandlerLink widget arena.ai's own page uses, inside the separate Arena
# window, so the authorization lands on the signed-in Arena account.  These
# account connectors serve Arena's native Agent on the website; the local
# Agent below uses local MCP servers instead.

_CONNECTOR_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_connector_link_pending: Optional[dict] = None

_LINK_WIDGET_JS = r"""
(function () {
  var TOKEN = __TOKEN__;
  window.__apLink = { state: 'loading', error: null };
  function fail(e) { window.__apLink = { state: 'error', error: String((e && e.message) || e) }; }
  function start() {
    try {
      var config = {
        linkToken: TOKEN,
        onSuccess: function () { window.__apLink = { state: 'success', error: null }; },
        onExit: function () {
          if (window.__apLink.state !== 'success') window.__apLink = { state: 'exit', error: null };
        },
        onValidationError: function (e) {
          window.__apLink = { state: 'error', error: String((e && (e.detail || e.message)) || 'validation error') };
        }
      };
      window.AgentHandlerLink.initialize(Object.assign({}, config, { onReady: function () {
        try {
          window.AgentHandlerLink.openLink(config);
          if (window.__apLink.state === 'loading') window.__apLink = { state: 'open', error: null };
        } catch (e) { fail(e); }
      }}));
    } catch (e) { fail(e); }
  }
  if (window.AgentHandlerLink) { start(); return 'started'; }
  var s = document.createElement('script');
  s.src = 'https://ah-cdn.merge.dev/initialize.js';
  s.onload = start;
  s.onerror = function () { fail('widget script failed to load'); };
  document.body.appendChild(s);
  return 'started';
})()
"""


def _valid_connector_slug(slug) -> bool:
    return isinstance(slug, str) and bool(_CONNECTOR_SLUG_RE.match(slug))


def _normalize_arena_connector(raw, statuses: Optional[dict] = None) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    slug = raw.get("slug")
    if not _valid_connector_slug(slug):
        return None
    status = raw.get("authStatus")
    if statuses and slug in statuses:
        status = statuses[slug]
    if status not in ("connected", "disconnected", "unusable"):
        status = "disconnected"
    name = raw.get("displayName")
    if not (isinstance(name, str) and name.strip()):
        name = slug
    description = raw.get("description") if isinstance(raw.get("description"), str) else ""
    logo = None
    for key in ("logoUrl", "logo_url", "iconUrl", "icon_url", "imageUrl", "image_url", "logo", "icon"):
        value = raw.get(key)
        if isinstance(value, dict):
            value = value.get("url") or value.get("src")
        if isinstance(value, str) and value.strip():
            logo = value.strip()
            break
    if logo:
        if logo.startswith("//"):
            logo = "https:" + logo
        elif logo.startswith("/"):
            logo = contracts.ORIGIN + logo
        if not logo.startswith(("https://", "http://", "data:image/")):
            logo = None
    return {"slug": slug, "name": name, "description": description,
            "logo_url": logo, "auth_status": status, "connected": status == "connected"}


def _fetch_arena_connectors():
    """Live Arena connector catalog merged with per-account statuses.

    Returns (connectors, error, http_status)."""
    data, error, status = _arena_get_json(contracts.PATHS["connectors"], timeout=35)
    if error:
        return None, error, status
    raw_list = data.get("connectors") if isinstance(data, dict) else None
    if not isinstance(raw_list, list):
        return None, "arena.ai returned an unexpected connectors reply", status or 502
    statuses = {}
    sdata, serr, _ = _arena_get_json(contracts.PATHS["connectors_status"], timeout=35)
    if not serr and isinstance(sdata, dict) and isinstance(sdata.get("connectors"), list):
        for item in sdata["connectors"]:
            if isinstance(item, dict) and isinstance(item.get("slug"), str):
                statuses[item["slug"]] = item.get("authStatus")
    out, seen = [], set()
    for raw in raw_list:
        norm = _normalize_arena_connector(raw, statuses)
        if norm and norm["slug"] not in seen:
            seen.add(norm["slug"])
            out.append(norm)
    return out, None, 200


def _connector_link_state() -> dict:
    raw = ENGINE.run_script("window.__apLink ? JSON.stringify(window.__apLink) : null")
    if isinstance(raw, str) and raw:
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        if isinstance(data, dict):
            return data
    return {}


@app.route("/api/arena-connectors")
def api_arena_connectors():
    client = get_client()
    if not _signed_in_somewhere(client):
        return jsonify({"ok": False, "connectors": [], "error": "Not signed in", "code": "auth"}), 401
    connectors, error, status = _fetch_arena_connectors()
    if error:
        code = 503 if status == 0 else (status or 502)
        return jsonify({"ok": False, "connectors": [], "error": error, "code": "arena_connectors"}), code
    return jsonify({"ok": True, "connectors": connectors, "source": "arena"})


@app.route("/api/arena-connectors/<slug>/connect", methods=["POST"])
def api_arena_connector_connect(slug):
    global _connector_link_pending
    if not _valid_connector_slug(slug):
        return jsonify({"ok": False, "error": "Invalid connector slug"}), 400
    client = get_client()
    if not _signed_in_somewhere(client):
        return jsonify({"ok": False, "error": "Not signed in", "code": "auth"}), 401
    if not _engine_on():
        return jsonify({"ok": False, "code": "engine_required",
                        "error": "Connecting an Arena connector needs the desktop app: "
                                 "the authorization widget opens inside the Arena window.",
                        "fallback_url": contracts.ORIGIN + "/agent"}), 400
    if (_connector_link_pending and _connector_link_pending.get("slug") == slug
            and time.time() - _connector_link_pending.get("started", 0) < 600
            and _connector_link_state().get("state") in ("loading", "ready", "open")):
        ENGINE.show()
        return jsonify({"ok": True, "pending": True, "slug": slug})
    if not ENGINE.wait_ready(30):
        ENGINE.show()
        hint = (f"arena.ai is waiting for a {ENGINE.challenge} check" if ENGINE.challenge
                else "arena.ai window is still loading")
        return jsonify({"ok": False, "code": "engine_not_ready",
                        "error": f"{hint}. Finish it in the Arena window, then try again."}), 503
    quoted = urllib.parse.quote(slug, safe="")
    data, error, status = _arena_get_json(
        contracts.PATHS["connector_link_token"].format(slug=quoted), timeout=35, method="POST")
    if error:
        code = 503 if status == 0 else (status or 502)
        return jsonify({"ok": False, "error": error, "code": "arena_connectors"}), code
    token = data.get("linkToken") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        return jsonify({"ok": False, "error": "arena.ai did not return a link token for this connector."}), 502
    ENGINE.show()
    result = ENGINE.run_script(_LINK_WIDGET_JS.replace("__TOKEN__", json.dumps(token)))
    if result not in (None, "started"):
        return jsonify({"ok": False, "code": "engine_script",
                        "error": "Could not open the authorization widget in the Arena window."}), 502
    _connector_link_pending = {"slug": slug, "started": time.time(), "synced": False}
    return jsonify({"ok": True, "pending": True, "slug": slug})


@app.route("/api/arena-connectors/<slug>/connect/poll")
def api_arena_connector_connect_poll(slug):
    global _connector_link_pending
    if not _valid_connector_slug(slug):
        return jsonify({"ok": False, "error": "Invalid connector slug"}), 400
    client = get_client()
    if not _signed_in_somewhere(client):
        return jsonify({"ok": False, "error": "Not signed in", "code": "auth"}), 401
    pending = _connector_link_pending if _connector_link_pending and _connector_link_pending.get("slug") == slug else None
    state = _connector_link_state().get("state") if _engine_on() else None
    started = pending.get("started", 0) if pending else 0
    # arena.ai's own flow syncs accounts once the widget reports success.  A
    # delayed one-off sync also covers the state being unreadable (for example
    # the Arena page navigated while the widget was open).
    if pending and not pending.get("synced") and (state == "success" or (state is None and time.time() - started > 30)):
        _arena_get_json(contracts.PATHS["connectors_sync"], timeout=35, method="POST")
        pending["synced"] = True
    connectors, error, _status = _fetch_arena_connectors()
    entry = next((c for c in connectors or [] if c["slug"] == slug), None)
    connected = bool(entry and entry["connected"])

    def finish(payload):
        global _connector_link_pending
        _connector_link_pending = None
        if _engine_on():
            ENGINE.hide()
        return jsonify(payload)

    if connected:
        return finish({"ok": True, "done": True, "connected": True, "slug": slug,
                       "connectors": connectors or []})
    if state == "error":
        detail = _connector_link_state().get("error") or "authorization widget failed"
        return finish({"ok": False, "done": True, "connected": False, "outcome": "error",
                       "error": f"Arena connector authorization failed: {detail}"})
    if state == "exit" or not pending or time.time() - started > 600:
        outcome = "exit" if state == "exit" else "timeout"
        return finish({"ok": True, "done": True, "connected": False, "outcome": outcome, "slug": slug})
    if error:
        return jsonify({"ok": True, "done": False, "connected": False, "state": state, "warning": error})
    return jsonify({"ok": True, "done": False, "connected": False, "state": state, "slug": slug})


@app.route("/api/arena-connectors/<slug>/disconnect", methods=["POST"])
def api_arena_connector_disconnect(slug):
    if not _valid_connector_slug(slug):
        return jsonify({"ok": False, "error": "Invalid connector slug"}), 400
    client = get_client()
    if not _signed_in_somewhere(client):
        return jsonify({"ok": False, "error": "Not signed in", "code": "auth"}), 401
    quoted = urllib.parse.quote(slug, safe="")
    _data, error, status = _arena_get_json(
        contracts.PATHS["connector"].format(slug=quoted), timeout=35, method="DELETE")
    if error:
        code = 503 if status == 0 else (status or 502)
        return jsonify({"ok": False, "error": error, "code": "arena_connectors"}), code
    connectors, _lerr, _ = _fetch_arena_connectors()
    return jsonify({"ok": True, "slug": slug, "connectors": connectors or []})


# ---------- Native Arena Agent ----------

# ---------- MCP connectors ----------

def _connector_error(e):
    if isinstance(e, KeyError):
        return jsonify({"ok": False, "error": str(e)}), 404
    if isinstance(e, ValueError):
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/connectors")
def api_connectors():
    return jsonify(CONNECTORS.list())


@app.route("/api/connectors/reload", methods=["POST"])
def api_connectors_reload():
    return jsonify(CONNECTORS.list())


@app.route("/api/connectors/config/open", methods=["POST"])
def api_connectors_config_open():
    try:
        path = connectors.open_config_file(CONNECTORS.config_path)
    except Exception as e:
        return _connector_error(e)
    return jsonify({"ok": True, "path": str(path)})


@app.route("/api/connectors/preset", methods=["POST"])
def api_connectors_preset():
    data = request.get_json(silent=True) or {}
    try:
        result = CONNECTORS.install_preset(str(data.get("preset_id") or ""), data.get("values") or {})
        server = None
        if data.get("connect", True):
            server = CONNECTORS.connect(str(data.get("preset_id") or ""), timeout=60)
            result = CONNECTORS.list()
        return jsonify(dict(result, server=server))
    except Exception as e:
        return _connector_error(e)


@app.route("/api/connectors/cli", methods=["POST"])
def api_connectors_cli():
    data = request.get_json(silent=True) or {}
    try:
        name = connectors.validate_server_name(str(data.get("name") or ""))
        result = CONNECTORS.add_cli(
            name,
            str(data.get("command") or ""),
            env=data.get("env") if isinstance(data.get("env"), dict) else {},
            cwd=str(data.get("cwd") or "") or None,
            description=str(data.get("description") or ""),
        )
        server = None
        if data.get("connect", True):
            server = CONNECTORS.connect(name, timeout=60)
            result = CONNECTORS.list()
        return jsonify(dict(result, server=server))
    except Exception as e:
        return _connector_error(e)


@app.route("/api/connectors/<name>/connect", methods=["POST"])
def api_connector_connect(name):
    try:
        server = CONNECTORS.connect(name, timeout=60)
        return jsonify(dict(CONNECTORS.list(), server=server))
    except Exception as e:
        return _connector_error(e)


@app.route("/api/connectors/<name>/test", methods=["POST"])
def api_connector_test(name):
    return api_connector_connect(name)


@app.route("/api/connectors/<name>/disconnect", methods=["POST"])
def api_connector_disconnect(name):
    CONNECTORS.disconnect(name)
    return jsonify(CONNECTORS.list())


@app.route("/api/connectors/<name>/enabled", methods=["POST"])
def api_connector_enabled(name):
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(CONNECTORS.set_enabled(name, bool(data.get("enabled"))))
    except Exception as e:
        return _connector_error(e)


@app.route("/api/connectors/<name>/delete", methods=["POST"])
def api_connector_delete(name):
    try:
        return jsonify(CONNECTORS.remove(name))
    except Exception as e:
        return _connector_error(e)


@app.route("/api/media/save", methods=["POST"])
def api_media_save():
    """Download a generated image, video or audio file into the projects folder."""
    url = str((request.get_json(silent=True) or {}).get("url") or "")
    folder = workspace.PROJECTS_DIR / "media"
    try:
        if url.startswith("data:"):
            head, _, payload = url.partition(",")
            mime = head[5:].split(";")[0]
            blob, stem = base64.b64decode(payload), "media"
        else:
            u = urllib.parse.urlparse(url)
            host = (u.hostname or "").lower()
            if u.scheme != "https" or not host or host == "localhost" or host.startswith(("127.", "10.", "192.168.", "169.254.")):
                return jsonify({"ok": False, "error": "Only https media links can be saved."}), 400
            r = requests.get(url, timeout=60, stream=True)
            r.raise_for_status()
            blob = b""
            for chunk in r.iter_content(1 << 16):
                blob += chunk
                if len(blob) > 300 * 1024 * 1024:
                    return jsonify({"ok": False, "error": "File is larger than 300 MB."}), 413
            mime = r.headers.get("Content-Type", "").split(";")[0]
            stem = Path(u.path).stem or "media"
    except (requests.RequestException, ValueError) as e:
        return jsonify({"ok": False, "error": f"Download failed: {e}"}), 502
    ext = mimetypes.guess_extension(mime) or Path(urllib.parse.urlparse(url).path).suffix or ".bin"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{workspace.slug(stem)}-{uuid.uuid4().hex[:6]}{ext}"
    target.write_bytes(blob)
    return jsonify({"ok": True, "path": str(target), "folder": str(folder)})


def run_server(port: int = 5000, open_browser: bool = True):
    """Start the Flask server and optionally open browser."""
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(f"http://localhost:{port}")).start()
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
