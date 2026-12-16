"""Local model engine client.

This module is the Python side of the local model engine extracted from the
official Arena desktop (asar sources, Arena 2026.1208.2). The engine itself
lives in ``local-engine/`` as JavaScript and runs as a Node service; this
client spawns it and speaks its JSON-lines protocol, exposing the same
operations the official shell exposes over Electron IPC: the model catalog
(manifest, snapshot, device facts), downloads (install, pause, remove,
remove-all), the offline agreement records, the chat engine (prepare, chat
with streaming chunks, stop, status), the raw inference surface (generate,
cancel) and the saved local chats.

Nothing here reaches the network by itself: the manifest and the model files
are fetched by the engine service, which applies the official download-host
rule. The service is a child process; when Node or the service cannot run,
every call raises :class:`LocalEngineError` with a code the UI can show.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

LOG = logging.getLogger(__name__)

# The engine service lives beside the package: <repo>/local-engine/service.mjs.
SERVICE_PATH = Path(__file__).resolve().parent.parent / "local-engine" / "service.mjs"

# How long a single request may take. Chat and generate stream for as long as
# the model answers; everything else is a short local operation.
REQUEST_TIMEOUT = 30.0
STREAM_TIMEOUT = 600.0


class LocalEngineError(Exception):
    """Anything that stops a local-engine call, with the engine's own code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def as_event(self) -> dict[str, Any]:
        return {"type": "error", "code": self.code, "message": self.message}


def engine_data_dir() -> Path:
    """Where the engine keeps its models, records and saved chats."""
    from .config import CONFIG_DIR

    return CONFIG_DIR / "local-engine"


def _bundled_node_candidates() -> list[str]:
    """Node binaries shipped inside a packaged executable.

    A PyInstaller onefile bundles the engine under local-engine/ and (for the
    build script) a Node binary next to it; those take precedence over PATH so
    the local model engine works on a machine with no Node installed.
    """
    candidates: list[str] = []
    base = getattr(sys, "_MEIPASS", None)
    if base:
        # PyInstaller may place the binary at <bundle>/node or, when the
        # destination name matches the file name, at <bundle>/node/node.
        candidates.append(str(Path(base) / "node"))
        candidates.append(str(Path(base) / "node" / "node"))
    if getattr(sys, "frozen", False):
        candidates.append(str(Path(sys.executable).resolve().parent / "node"))
        candidates.append(str(Path(sys.executable).resolve().parent / "node" / "node"))
    return candidates


def find_node() -> str:
    """The Node.js executable, or a clear failure."""
    for candidate in _bundled_node_candidates():
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    node = shutil.which("node")
    if not node:
        raise LocalEngineError("no_node",
                               "Node.js is not on PATH. The local model engine runs on Node; "
                               "install it (the app's startup screen checks it too).")
    return node


class LocalEngineClient:
    """A JSON-lines client for the local model engine service.

    The service is spawned on first use and stays alive for the lifetime of
    the client. Events the engine pushes (engine status, chat chunks, tokens,
    download questions, failures) are dispatched to handlers registered with
    :meth:`on_event`; a request only returns when its own response arrives.
    """

    def __init__(self, user_data_dir: Optional[os.PathLike | str] = None,
                 node: Optional[str] = None,
                 web_url: str = "https://arena.ai",
                 app_version: str = "0.0.0",
                 signed_in_user_id: Optional[str] = None,
                 platform: Optional[str] = None,
                 allow_test_keys: bool = False,
                 env: Optional[dict[str, str]] = None):
        self.user_data_dir = str(user_data_dir or engine_data_dir())
        self.node = node or find_node()
        self.web_url = web_url
        self.app_version = app_version
        self.signed_in_user_id = signed_in_user_id
        self.platform = platform
        self.allow_test_keys = allow_test_keys
        self.env = env
        self._proc: Optional[subprocess.Popen] = None
        self._lines: "queue.Queue[dict[str, Any]]" = queue.Queue()
        self._next_id = 1
        self._lock = threading.Lock()
        self._handlers: dict[str, list[Callable[[dict[str, Any]], None]]] = {}
        self._any_handlers: list[Callable[[str, dict[str, Any]], None]] = []
        self._stderr_tail: list[str] = []

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        env = dict(os.environ)
        if self.env:
            env.update(self.env)
        env["ARENA_ENGINE_USER_DATA_DIR"] = self.user_data_dir
        env["ARENA_ENGINE_APP_VERSION"] = self.app_version
        env["ARENA_ENGINE_WEB_URL"] = self.web_url
        if self.signed_in_user_id:
            env["ARENA_ENGINE_SIGNED_IN_USER_ID"] = self.signed_in_user_id
        if self.platform:
            env["ARENA_ENGINE_PLATFORM"] = self.platform
        if self.allow_test_keys:
            env["ARENA_ENGINE_ALLOW_TEST_KEYS"] = "1"
        Path(self.user_data_dir).mkdir(parents=True, exist_ok=True)
        LOG.info("local_engine: starting service node=%s data=%s", self.node, self.user_data_dir)
        self._proc = subprocess.Popen(
            [self.node, str(SERVICE_PATH)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, cwd=str(SERVICE_PATH.parent), text=True, bufsize=1,
        )
        threading.Thread(target=self._read_stdout, name="local-engine-stdout", daemon=True).start()
        threading.Thread(target=self._read_stderr, name="local-engine-stderr", daemon=True).start()

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            self._request("shutdown", {}, timeout=10.0)
        except Exception:
            pass
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

    def __enter__(self) -> "LocalEngineClient":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    # -- transport ----------------------------------------------------------

    def _read_stdout(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                LOG.warning("local_engine: unreadable line from service: %.200s", line)
                continue
            if "event" in message:
                self._dispatch_event(message)
            else:
                self._lines.put(message)

    def _read_stderr(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stderr is not None
        for line in proc.stderr:
            line = line.rstrip("\n")
            self._stderr_tail.append(line)
            del self._stderr_tail[:-40]
            LOG.debug("local_engine: %s", line)

    def _dispatch_event(self, message: dict[str, Any]) -> None:
        event = message.get("event")
        for handler in list(self._handlers.get(event, ())):
            try:
                handler(message)
            except Exception:
                LOG.exception("local_engine: event handler for %s failed", event)
        for handler in list(self._any_handlers):
            try:
                handler(event, message)
            except Exception:
                LOG.exception("local_engine: any-event handler failed")

    def on_event(self, event: str, handler: Callable[[dict[str, Any]], None]) -> None:
        self._handlers.setdefault(event, []).append(handler)

    def on_any_event(self, handler: Callable[[str, dict[str, Any]], None]) -> None:
        self._any_handlers.append(handler)

    def _request(self, method: str, params: dict[str, Any],
                 timeout: float = REQUEST_TIMEOUT) -> Any:
        if self._proc is None or self._proc.poll() is not None:
            self.start()
        with self._lock:
            request_id = str(self._next_id)
            self._next_id += 1
        payload = json.dumps({"id": request_id, "method": method, "params": params})
        proc = self._proc
        assert proc is not None and proc.stdin is not None
        try:
            proc.stdin.write(payload + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, ValueError) as exc:
            raise LocalEngineError("service_down",
                                   "The local model engine service is not running.") from exc
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LocalEngineError("timeout",
                                       f"The local engine did not answer '{method}' in "
                                       f"{timeout:.0f}s.")
            try:
                message = self._lines.get(timeout=remaining)
            except queue.Empty:
                raise LocalEngineError("timeout",
                                       f"The local engine did not answer '{method}' in "
                                       f"{timeout:.0f}s.") from None
            if message.get("id") != request_id:
                # A late response for an earlier request: skip it.
                continue
            if message.get("ok"):
                return message.get("result")
            error = message.get("error") or {}
            raise LocalEngineError(str(error.get("code") or "failed"),
                                   str(error.get("message") or "The local engine failed."))

    # -- model catalog ------------------------------------------------------

    def ping(self) -> dict[str, Any]:
        return self._request("ping", {})

    def info(self) -> dict[str, Any]:
        return self._request("info", {})

    def snapshot(self) -> dict[str, Any]:
        return self._request("snapshot", {})

    def device_facts(self) -> dict[str, Any]:
        return self._request("deviceFacts", {})

    def manifest(self) -> dict[str, Any]:
        return self._request("manifest", {}, timeout=60.0)

    # -- downloads ----------------------------------------------------------

    def install(self, model_id: str) -> str:
        return self._request("install", {"modelId": model_id}, timeout=STREAM_TIMEOUT)

    def pause(self, model_id: str) -> None:
        self._request("pause", {"modelId": model_id})

    def remove(self, model_id: str) -> None:
        self._request("remove", {"modelId": model_id}, timeout=60.0)

    def remove_all(self) -> dict[str, Any]:
        return self._request("removeAll", {}, timeout=STREAM_TIMEOUT)

    def answer_download(self, question_id: str, answer: bool) -> None:
        self._request("downloadAnswer", {"questionId": question_id, "answer": answer})

    # -- agreements ----------------------------------------------------------

    def read_agreement(self, user_id: str) -> Any:
        return self._request("readAgreement", {"userId": user_id})

    def write_agreement(self, user_id: str, record: dict[str, Any]) -> None:
        self._request("writeAgreement", {"userId": user_id, "record": record})

    # -- engine ---------------------------------------------------------------

    def prepare(self, model_id: str) -> dict[str, Any]:
        return self._request("prepare", {"modelId": model_id}, timeout=STREAM_TIMEOUT)

    def engine_status(self) -> dict[str, Any]:
        return self._request("engineStatus", {})

    def chat(self, request: dict[str, Any],
             on_text: Optional[Callable[[str], None]] = None) -> dict[str, Any]:
        """One chat turn. ``on_text`` receives every streamed piece."""
        if on_text is not None:
            request_id = str(request.get("requestId") or "")

            def handler(message: dict[str, Any]) -> None:
                if message.get("requestId") == request_id:
                    on_text(str(message.get("text") or ""))

            self.on_event("chat-chunk", handler)
            try:
                return self._request("chat", request, timeout=STREAM_TIMEOUT)
            finally:
                handlers = self._handlers.get("chat-chunk")
                if handlers and handler in handlers:
                    handlers.remove(handler)
        return self._request("chat", request, timeout=STREAM_TIMEOUT)

    def chat_stop(self, request_id: str) -> dict[str, Any]:
        return self._request("chatStop", {"requestId": request_id})

    def generate(self, request: dict[str, Any],
                 on_token: Optional[Callable[[str], None]] = None) -> Any:
        """The raw inference surface: one generate request, streamed tokens."""
        if on_token is not None:
            request_id = str(request.get("requestId") or "")

            def handler(message: dict[str, Any]) -> None:
                if message.get("requestId") == request_id:
                    on_token(str(message.get("text") or ""))

            self.on_event("token", handler)
            try:
                return self._request("generate", request, timeout=STREAM_TIMEOUT)
            finally:
                handlers = self._handlers.get("token")
                if handlers and handler in handlers:
                    handlers.remove(handler)
        return self._request("generate", request, timeout=STREAM_TIMEOUT)

    def cancel(self, request_id: str) -> dict[str, Any]:
        return self._request("cancel", {"requestId": request_id})

    def set_telemetry(self, eligible: bool) -> dict[str, Any]:
        return self._request("setTelemetry", {"eligible": bool(eligible)})

    # -- saved local chats ---------------------------------------------------

    def list_chats(self, user_id: str) -> list[dict[str, Any]]:
        return self._request("listChats", {"userId": user_id})

    def read_chat(self, user_id: str, chat_id: str) -> Optional[dict[str, Any]]:
        return self._request("readChat", {"userId": user_id, "chatId": chat_id})

    def save_chat(self, user_id: str, chat: dict[str, Any]) -> dict[str, Any]:
        return self._request("saveChat", {"userId": user_id, "chat": chat})

    def restore_chat(self, user_id: str, chat: dict[str, Any]) -> dict[str, Any]:
        return self._request("restoreChat", {"userId": user_id, "chat": chat})

    def delete_chat(self, user_id: str, chat_id: str) -> None:
        self._request("deleteChat", {"userId": user_id, "chatId": chat_id})
