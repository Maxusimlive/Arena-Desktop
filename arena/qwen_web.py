"""Native client for chat.qwen.ai's own web API (v2).

Reconstructed from the HAR the user's browser recorded on 07.12.2026 (the
session where the chat.qwen.ai agent itself worked against our gateway):
the web UI talks to ``/api/v2/...`` with a short-lived JWT access token in
``Authorization: Bearer`` and a long-lived ``refresh_token`` cookie that
``auth.qwen.ai/api/v2/auths/refresh`` rotates into a fresh pair. Completions
are Server-Sent Events whose deltas carry a ``phase`` ("think" for the
reasoning trace, "answer" for the visible text), and a dropped stream can be
resumed with ``GET /api/v2/chat/completions?chat_id=…&response_id=…``.

What this buys the app: the free web brain becomes a REAL backend - live
model list, streaming chat and one-click bridge sessions from the Qwen mode
panel, with zero copy-paste into the browser. Tool execution still happens
only on this machine, through the gateway and its PermissionBroker.
"""
from __future__ import annotations

import base64
import json
import time
import uuid
import urllib.error
import urllib.request
from typing import Any, Dict, Iterator, List, Optional, Tuple

BASE = "https://chat.qwen.ai"
AUTH_BASE = "https://auth.qwen.ai"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) Arena-Desktop/6.15")
STREAM_TIMEOUT = 120.0

_REASONING_EFFORT = {"High": "high", "Medium": "high", "Low": "low"}


class QwenWebError(Exception):
    def __init__(self, message: str, code: str = "qwen_web_error", status: int = 0):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def _jwt_expiry(token: str) -> float:
    """exp of a JWT as unix time; 0.0 when the token is not a readable JWT."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        return float(data.get("exp") or 0.0)
    except Exception:
        return 0.0


def parse_paste(paste: str) -> Dict[str, str]:
    """Accept what a person can realistically copy from DevTools: a bare
    access JWT, an ``Authorization: Bearer …`` line, a Cookie header carrying
    ``refresh_token=…``, or both tokens on separate lines."""
    text = (paste or "").strip()
    out: Dict[str, str] = {"access": "", "refresh": ""}
    if "refresh_token=" in text:
        for part in text.split(";"):
            part = part.strip()
            if part.startswith("refresh_token="):
                out["refresh"] = part[len("refresh_token="):].strip()
    if "Bearer " in text:
        out["access"] = text.split("Bearer ", 1)[1].split()[0].strip()
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("eyJ") and not out["access"]:
            out["access"] = line
    if not out["access"] and text.startswith("eyJ") and "=" not in text[:40]:
        out["access"] = text
    return out


class QwenWebClient:
    def __init__(self, access: str = "", refresh: str = ""):
        self.access = (access or "").strip()
        self.refresh_token = (refresh or "").strip()

    # ---------- transport ----------
    def _request(self, url: str, *, method: str = "GET", body: Any = None,
                 auth: bool = True, cookie: bool = False,
                 timeout: float = 30.0) -> urllib.request.Request:
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if auth:
            if not self.access:
                raise QwenWebError("No Qwen session: connect first.",
                                   code="no_session")
            headers["Authorization"] = f"Bearer {self.access}"
        if cookie and self.refresh_token:
            headers["Cookie"] = f"refresh_token={self.refresh_token}"
        data = json.dumps(body).encode() if body is not None else None
        return urllib.request.Request(url, data=data, method=method,
                                      headers=headers)

    def _call(self, url: str, *, method: str = "GET", body: Any = None,
              auth: bool = True, cookie: bool = False,
              timeout: float = 30.0) -> Any:
        request = self._request(url, method=method, body=body, auth=auth,
                                cookie=cookie, timeout=timeout)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read(400).decode("utf-8", "replace")
            raise QwenWebError(f"chat.qwen.ai answered {exc.code}: "
                               f"{detail[:200]}", status=exc.code) from None
        except QwenWebError:
            raise
        except Exception as exc:
            raise QwenWebError(f"chat.qwen.ai unreachable: {exc}") from None
        if not payload.get("success", True):
            raise QwenWebError(str(payload.get("detail") or
                                   payload.get("error") or "refused"))
        return payload.get("data", payload)

    # ---------- auth ----------
    def needs_refresh(self) -> bool:
        return not self.access or _jwt_expiry(self.access) < time.time() + 60

    def refresh(self) -> str:
        if not self.refresh_token:
            raise QwenWebError("No refresh token: paste the Cookie header "
                               "from a signed-in chat.qwen.ai tab.",
                               code="no_refresh")
        data = self._call(f"{AUTH_BASE}/api/v2/auths/refresh", auth=False,
                          cookie=True)
        self.access = str(data.get("access_token") or self.access)
        self.refresh_token = str(data.get("refresh_token") or
                                 self.refresh_token)
        return self.access

    def ensure_access(self) -> str:
        if self.needs_refresh():
            self.refresh()
        return self.access

    def me(self) -> Dict[str, Any]:
        self.ensure_access()
        return self._call(f"{AUTH_BASE}/api/v2/auths/") or {}

    # ---------- catalogue ----------
    def models(self, agent: bool = False) -> List[Dict[str, Any]]:
        self.ensure_access()
        path = "/api/v2/models/agent_mode" if agent else "/api/v2/models/"
        data = self._call(BASE + path) or {}
        out = []
        for item in data.get("data") or []:
            meta = ((item.get("info") or {}).get("meta") or {})
            out.append({
                "id": item.get("id"),
                "name": item.get("name") or item.get("id"),
                "description": meta.get("short_description") or
                               (meta.get("description") or "")[:160],
                "capabilities": meta.get("capabilities") or {},
                "reasoning_efforts": meta.get("reasoning_efforts") or [],
            })
        return out

    def chats(self) -> List[Dict[str, Any]]:
        self.ensure_access()
        return self._call(BASE + "/api/v2/chats/?page=1&exclude_project=true"
                                 ) or []

    def chat_leaf(self, chat_id: str) -> Tuple[Optional[str], str]:
        """(leaf message id, title) of an existing chat: the tree lives in
        data.chat.history.messages, the leaf is the message nobody parents."""
        self.ensure_access()
        data = self._call(f"{BASE}/api/v2/chats/{chat_id}"
                          "?direction=up&limit=200") or {}
        messages = (((data.get("chat") or {}).get("history") or {})
                    .get("messages") or {})
        leaf, latest = None, 0.0
        for msg in messages.values():
            if msg.get("childrenIds"):
                continue
            stamp = float(msg.get("timestamp") or 0.0)
            if stamp >= latest:
                leaf, latest = msg.get("id"), stamp
        return leaf, str(data.get("title") or "")

    def new_chat(self, title: str, model: str) -> str:
        self.ensure_access()
        last = "no answer"
        for body in ({"title": title, "chat_mode": "normal", "model": model},
                     {"title": title, "model": model},
                     {"title": title}):
            try:
                data = self._call(BASE + "/api/v2/chats", method="POST",
                                  body=body)
                chat_id = (data or {}).get("id")
                if chat_id:
                    return str(chat_id)
                last = "answer without an id"
            except QwenWebError as exc:
                last = exc.message
        raise QwenWebError(f"Could not create a chat ({last}). Open any chat "
                           "in the browser and paste its id instead.",
                           code="no_new_chat")

    def workspace_files(self, chat_id: str) -> List[str]:
        self.ensure_access()
        return self._call(f"{BASE}/api/v2/chat/{chat_id}/workspace-files") or []

    # ---------- the stream ----------
    def _feature_config(self, style: str, intensity: str) -> Dict[str, Any]:
        if style == "Auto":
            thinking_enabled, auto, mode = False, True, "Auto"
        elif style == "Thinking":
            thinking_enabled, auto, mode = True, False, (intensity or "High")
        else:
            thinking_enabled, auto, mode = False, False, "Fast"
        return {"thinking_enabled": thinking_enabled,
                "output_schema": "phase",
                "research_mode": "normal",
                "auto_thinking": auto,
                "thinking_mode": mode}

    def stream(self, chat_id: str, parent_id: Optional[str], text: str,
               model: str, style: str = "Thinking", intensity: str = "High",
               agent: bool = True) -> Iterator[Dict[str, Any]]:
        """Yield {'kind': 'created'|'delta'|'done'|'error', ...}. Deltas carry
        phase ('think' = reasoning trace, anything else = visible answer)."""
        self.ensure_access()
        now = int(time.time())
        chat_type = "agent_mode" if agent else "t2t"
        message: Dict[str, Any] = {
            "id": None, "fid": str(uuid.uuid4()),
            "parentId": parent_id, "childrenIds": [],
            "role": "user", "content": text, "user_action": "chat",
            "files": [], "timestamp": now, "models": [model], "model": "",
            "chat_type": chat_type,
            "feature_config": self._feature_config(style, intensity),
            "parent_id": parent_id,
        }
        if agent:
            message["sub_chat_type"] = "lite"
            message["extra"] = {"meta": {"subChatType": "lite"}}
        body = {
            "stream": True, "version": "2.1", "incremental_output": True,
            "chatId": chat_id, "chat_id": chat_id,
            "parentId": parent_id, "parent_id": parent_id,
            "chat_mode": "normal", "model": model,
            "messages": [message], "timestamp": now,
            "reasoning_effort": _REASONING_EFFORT.get(intensity, "high"),
        }
        response_id = ""
        for attempt in (0, 1):
            if attempt:
                if not response_id:
                    break
                url = (f"{BASE}/api/v2/chat/completions?chat_id={chat_id}"
                       f"&response_id={response_id}")
                request = self._request(url)
            else:
                request = self._request(
                    f"{BASE}/api/v2/chat/completions?chat_id={chat_id}",
                    method="POST", body=body)
            request.add_header("Accept", "text/event-stream")
            try:
                resp = urllib.request.urlopen(request, timeout=STREAM_TIMEOUT)
            except urllib.error.HTTPError as exc:
                yield {"kind": "error",
                       "text": f"chat.qwen.ai answered {exc.code}: "
                               f"{exc.read(300).decode('utf-8', 'replace')[:200]}"}
                return
            except Exception as exc:
                if attempt:
                    yield {"kind": "error", "text": f"stream broke: {exc}"}
                    return
                continue
            try:
                for raw in resp:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    payload = line[len("data:"):].strip()
                    if payload in ("[DONE]", ""):
                        continue
                    try:
                        event = json.loads(payload)
                    except Exception:
                        continue
                    if "response.created" in event:
                        response_id = str(
                            event["response.created"].get("response_id") or "")
                        yield {"kind": "created", "response_id": response_id}
                        continue
                    if "response.stopped" in event:
                        yield {"kind": "done", "response_id": response_id}
                        return
                    for choice in event.get("choices") or []:
                        delta = choice.get("delta") or {}
                        status = delta.get("status") or ""
                        yield {"kind": "delta",
                               "phase": delta.get("phase") or "answer",
                               "text": delta.get("content") or "",
                               "status": status}
                        if status == "finished":
                            yield {"kind": "done",
                                   "response_id": response_id}
                            return
            except Exception as exc:
                if attempt:
                    yield {"kind": "error", "text": f"stream broke: {exc}"}
                    return
                continue          # resume once through the GET below
            else:
                yield {"kind": "done", "response_id": response_id}
                return
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
        yield {"kind": "done", "response_id": response_id}

    def send(self, chat_id: str, parent_id: Optional[str], text: str,
             model: str, style: str = "Thinking", intensity: str = "High",
             agent: bool = True) -> Dict[str, Any]:
        """Collect a whole turn: {think, answer, response_id}."""
        think, answer, response_id = [], [], ""
        for event in self.stream(chat_id, parent_id, text, model, style,
                                 intensity, agent):
            if event["kind"] == "created":
                response_id = event.get("response_id") or response_id
            elif event["kind"] == "delta":
                (think if event.get("phase") == "think" else answer
                 ).append(event.get("text") or "")
            elif event["kind"] == "done":
                response_id = event.get("response_id") or response_id
            elif event["kind"] == "error":
                raise QwenWebError(event.get("text") or "stream error")
        return {"think": "".join(think), "answer": "".join(answer),
                "response_id": response_id}
