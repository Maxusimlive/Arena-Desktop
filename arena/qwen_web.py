"""Native client for chat.qwen.ai's own web API (v2).

Reconstructed from two HARs the user's browser recorded on 07.12.2026: the
gateway-probe session and the all-modes session. The web UI talks to
``/api/v2/...`` with a short-lived JWT in ``Authorization: Bearer`` and a
``refresh_token`` cookie that ``auth.qwen.ai/api/v2/auths/refresh`` rotates
into a fresh pair. Completions are Server-Sent Events whose deltas carry a
``phase`` ("think" / "answer") - except video generation, which answers with
a JSON envelope plus an async ``wanx`` task polled through
``/api/v2/task/status/<id>``.

Modality schemas below are copied verbatim from the HAR bodies: artifacts /
web_dev, t2i (qwen-image-3.0, 16:9), t2v (biz_data with rootModel
happyhorse11, 720P, 5 s, audio), search, agent_mode lite, and plain t2t.
Chats are created through ``POST /api/v2/chats/new``.

What this buys the app: the free web brain becomes a REAL backend - live
model list, every work type, streaming chat and one-click bridge sessions
from the Qwen panel, with zero copy-paste into the browser. Tool execution
still happens only on this machine, through the gateway PermissionBroker.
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
STREAM_TIMEOUT = 180.0
TASK_POLL_SECONDS = 5.0

_REASONING_EFFORT = {"High": "high", "Medium": "high", "Low": "low"}

_VIDEO_BIZ_DATA = json.dumps({
    "bizScene": "genVideo",
    "req": {"rootModel": "happyhorse11", "genMode": "vid_gen",
            "params": {"resolution": "720P", "size": "origin",
                       "duration": 5, "audio": True}}},
    ensure_ascii=False, separators=(",", ":"))

# chat_type / sub_chat_type / extra.meta / feature_config exactly as the
# web UI sends them (HAR 17:45). "stream" False = JSON envelope answer.
MODALITIES: Dict[str, Dict[str, Any]] = {
    "chat": {"chat_type": "t2t", "sub": None, "stream": True,
             "label": "Chat", "meta": {}, "fc": {}},
    "agent": {"chat_type": "agent_mode", "sub": "lite", "stream": True,
              "label": "Agent mode",
              "meta": {"subChatType": "lite"}, "fc": {}},
    "webdev": {"chat_type": "artifacts", "sub": "web_dev", "stream": True,
               "label": "Web dev / artifacts",
               "meta": {"subChatType": "web_dev"},
               "fc": {"auto_search": True}},
    "image": {"chat_type": "t2i", "sub": "t2i", "stream": True,
              "label": "Image",
              "meta": {"model": "qwen-image-3.0", "size": "16:9",
                       "subChatType": "t2i"},
              "fc": {"auto_search": True}},
    "video": {"chat_type": "t2v", "sub": "zaodian_generate_video",
              "stream": False, "label": "Video",
              "meta": {"biz_data": _VIDEO_BIZ_DATA, "size": "origin",
                       "subChatType": "zaodian_generate_video",
                       "videoGenerationMode": "standard"},
              "fc": {"auto_search": True}},
    "search": {"chat_type": "search", "sub": "search", "stream": True,
               "label": "Web search",
               "meta": {"subChatType": "search"},
               "fc": {"auto_search": True}},
    "research": {"chat_type": "t2t", "sub": None, "stream": True,
                 "label": "Deep research (schema probed, verify)",
                 "meta": {}, "fc": {"research_mode": "deep"}},
}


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


class QwenWebClient:
    def __init__(self, access: str = "", refresh: str = ""):
        self.access = (access or "").strip()
        self.refresh_token = (refresh or "").strip()

    # ---------- transport ----------
    def _request(self, url: str, *, method: str = "GET", body: Any = None,
                 auth: bool = True, cookie: bool = False) -> Any:
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if auth:
            if not self.access:
                raise QwenWebError("No Qwen session: sign in first.",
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
                                cookie=cookie)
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
            raise QwenWebError("No refresh token: sign in through the app's "
                               "Qwen window first.", code="no_refresh")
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
        """(leaf message id, title): the tree lives in
        data.chat.history.messages, the leaf has no childrenIds."""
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

    def new_chat(self, title_or_model: str, model: str = "",
                 modality: str = "chat") -> str:
        """POST /api/v2/chats/new exactly as the web UI opens a chat."""
        self.ensure_access()
        spec = MODALITIES.get(modality) or MODALITIES["chat"]
        use_model = model or title_or_model
        body = {"chatId": "", "models": [use_model], "project_id": "",
                "timestamp": int(time.time() * 1000),
                "chat_type": spec["chat_type"], "chat_mode": "normal"}
        last = "no answer"
        for candidate in (body, {**body, "chat_type": "t2t"},
                          {"title": str(title_or_model)[:60],
                           "chat_mode": "normal", "model": use_model}):
            try:
                data = self._call(BASE + "/api/v2/chats/new", method="POST",
                                  body=candidate)
                chat_id = (data or {}).get("id")
                if chat_id:
                    return str(chat_id)
                last = "answer without an id"
            except QwenWebError as exc:
                last = exc.message
        raise QwenWebError(f"Could not create a chat ({last}).",
                           code="no_new_chat")

    def workspace_files(self, chat_id: str) -> List[str]:
        self.ensure_access()
        return self._call(f"{BASE}/api/v2/chat/{chat_id}/workspace-files") or []

    def history(self, chat_id: str) -> Tuple[str, List[Dict[str, Any]]]:
        """(title, ordered messages) for reopening a saved Qwen chat: walk the
        tree from the root, last child of each node = the live branch."""
        self.ensure_access()
        data = self._call(f"{BASE}/api/v2/chats/{chat_id}"
                          "?direction=up&limit=400") or {}
        messages = (((data.get("chat") or {}).get("history") or {})
                    .get("messages") or {})
        children: Dict[Any, List[str]] = {}
        root = None
        for mid, msg in messages.items():
            pid = msg.get("parentId")
            if pid in messages:
                children.setdefault(pid, []).append(mid)
            elif msg.get("role") == "user":
                root = mid
        if root is None and messages:
            root = next(iter(messages))
        out: List[Dict[str, Any]] = []
        seen = set()
        cur = root
        while cur and cur in messages and cur not in seen:
            seen.add(cur)
            msg = messages[cur]
            role = msg.get("role") or "user"
            content = msg.get("content")
            think = ""
            if isinstance(content, list):
                think = "".join(i.get("content") or "" for i in content
                                if (i.get("phase") or "") == "think")
                content = "".join(i.get("content") or "" for i in content
                                  if (i.get("phase") or "answer") != "think")
            if not isinstance(content, str):
                content = str(content or "")
            if role == "user":
                out.append({"role": "user", "text": content})
            else:
                out.append({"role": "assistant", "answer": content,
                            "think": str(msg.get("reasoning_content") or think),
                            "media": []})
            kids = children.get(cur) or []
            cur = kids[-1] if kids else None
        return str(data.get("title") or ""), out

    def credits_verify(self, chat_type: str, credits: int) -> Dict[str, Any]:
        self.ensure_access()
        return self._call(BASE + "/api/v2/entitlement/credits/verify",
                          method="POST",
                          body={"chat_type": chat_type,
                                "task_info": {"create_credits": credits}}) or {}

    def task_status(self, task_id: str) -> Dict[str, Any]:
        self.ensure_access()
        return self._call(f"{BASE}/api/v2/task/status/{task_id}") or {}

    def wait_task(self, task_id: str, timeout: float = 600.0,
                  poll: float = TASK_POLL_SECONDS) -> Dict[str, Any]:
        """Poll an async generation (video) until it leaves 'running'."""
        deadline = time.time() + timeout
        last: Dict[str, Any] = {}
        while time.time() < deadline:
            last = self.task_status(task_id)
            status = str(last.get("task_status") or "")
            if status and status not in ("running", "pending", "queued",
                                         "processing"):
                return last
            time.sleep(poll)
        return last

    # ---------- the stream ----------
    def _feature_config(self, style: str, intensity: str,
                        extra: Dict[str, Any]) -> Dict[str, Any]:
        if style == "Auto":
            thinking_enabled, auto, mode = False, True, "Auto"
        elif style == "Thinking":
            thinking_enabled, auto, mode = True, False, (intensity or "High")
        else:
            thinking_enabled, auto, mode = False, False, "Fast"
        config = {"thinking_enabled": thinking_enabled,
                  "output_schema": "phase",
                  "research_mode": "normal",
                  "auto_thinking": auto,
                  "thinking_mode": mode}
        config.update(extra or {})
        return config

    def _message(self, parent_id: Optional[str], text: str, model: str,
                 style: str, intensity: str,
                 modality: str) -> Dict[str, Any]:
        spec = MODALITIES.get(modality) or MODALITIES["chat"]
        message: Dict[str, Any] = {
            "id": None, "fid": str(uuid.uuid4()),
            "parentId": parent_id, "childrenIds": [],
            "role": "user", "content": text, "user_action": "chat",
            "files": [], "timestamp": int(time.time()),
            "models": [model], "model": "",
            "chat_type": spec["chat_type"],
            "feature_config": self._feature_config(style, intensity,
                                                   spec.get("fc") or {}),
            "parent_id": parent_id,
        }
        meta = dict(spec.get("meta") or {})
        if spec["sub"]:
            message["sub_chat_type"] = spec["sub"]
        if modality == "agent":
            message["extra"] = {"meta": {"subChatType": "lite"}}
        elif meta:
            message["extra"] = {"meta": meta}
        return message

    def stream(self, chat_id: str, parent_id: Optional[str], text: str,
               model: str, style: str = "Thinking", intensity: str = "High",
               modality: str = "agent") -> Iterator[Dict[str, Any]]:
        """Yield {'kind': 'created'|'delta'|'media'|'task'|'done'|'error'}.
        Deltas carry phase ('think' = reasoning trace, else visible text)."""
        self.ensure_access()
        spec = MODALITIES.get(modality) or MODALITIES["chat"]
        now = int(time.time())
        body = {
            "stream": bool(spec["stream"]), "version": "2.1",
            "incremental_output": True,
            "chatId": chat_id, "chat_id": chat_id,
            "parentId": parent_id, "parent_id": parent_id,
            "chat_mode": "normal", "model": model,
            "messages": [self._message(parent_id, text, model, style,
                                       intensity, modality)],
            "timestamp": now,
        }
        if style != "Fast":
            body["reasoning_effort"] = _REASONING_EFFORT.get(intensity, "high")
        request = self._request(
            f"{BASE}/api/v2/chat/completions?chat_id={chat_id}",
            method="POST", body=body)
        request.add_header("Accept", "text/event-stream, application/json")
        try:
            resp = urllib.request.urlopen(request, timeout=STREAM_TIMEOUT)
        except urllib.error.HTTPError as exc:
            yield {"kind": "error",
                   "text": f"chat.qwen.ai answered {exc.code}: "
                           f"{exc.read(300).decode('utf-8', 'replace')[:200]}"}
            return
        except Exception as exc:
            yield {"kind": "error", "text": f"chat.qwen.ai unreachable: {exc}"}
            return
        ctype = resp.headers.get("Content-Type") or ""
        with resp:
            if "event-stream" not in ctype:
                # JSON envelope (video): one assistant message, content_list
                # plus an async wanx task to poll.
                try:
                    payload = json.loads(resp.read().decode("utf-8"))
                except Exception as exc:
                    yield {"kind": "error", "text": f"bad envelope: {exc}"}
                    return
                data = payload.get("data") or payload
                for message in data.get("messages") or []:
                    for item in message.get("content_list") or []:
                        yield {"kind": "delta",
                               "phase": item.get("phase") or "answer",
                               "text": item.get("content") or "",
                               "status": item.get("status") or ""}
                    wanx = (message.get("extra") or {}).get("wanx") or {}
                    if wanx.get("task_id"):
                        yield {"kind": "task",
                               "task_id": wanx["task_id"],
                               "status": wanx.get("status") or "processing",
                               "chat_type": wanx.get("chat_type") or ""}
                yield {"kind": "done", "response_id": ""}
                return
            response_id = ""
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
                    for item in delta.get("content_list") or []:
                        media = self._media_of(item)
                        if media:
                            yield media
                        elif item.get("content"):
                            yield {"kind": "delta",
                                   "phase": item.get("phase") or "answer",
                                   "text": item["content"],
                                   "status": item.get("status") or ""}
                    status = delta.get("status") or ""
                    if not delta.get("content_list"):
                        yield {"kind": "delta",
                               "phase": delta.get("phase") or "answer",
                               "text": delta.get("content") or "",
                               "status": status}
                    wanx = (delta.get("extra") or {}).get("wanx") or {}
                    if wanx.get("task_id"):
                        yield {"kind": "task",
                               "task_id": wanx["task_id"],
                               "status": wanx.get("status") or "processing",
                               "chat_type": wanx.get("chat_type") or ""}
                    if status == "finished":
                        yield {"kind": "done", "response_id": response_id}
                        return
        yield {"kind": "done", "response_id": response_id}

    @staticmethod
    def _media_of(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        extra = item.get("extra") or {}
        wanx = extra.get("wanx") or {}
        for key in ("image_url", "video_url", "url"):
            if item.get(key):
                return {"kind": "media",
                        "media_type": "video" if "video" in key
                        else "image",
                        "url": str(item[key]), "text": ""}
        if wanx.get("task_id"):
            return {"kind": "task", "task_id": wanx["task_id"],
                    "status": wanx.get("status") or "processing",
                    "chat_type": wanx.get("chat_type") or ""}
        return None

    def send(self, chat_id: str, parent_id: Optional[str], text: str,
             model: str, style: str = "Thinking", intensity: str = "High",
             modality: str = "agent",
             wait_tasks: bool = True) -> Dict[str, Any]:
        """Collect a whole turn: {think, answer, media, tasks, response_id}."""
        think, answer, media, tasks = [], [], [], []
        response_id = ""
        for event in self.stream(chat_id, parent_id, text, model, style,
                                 intensity, modality):
            kind = event["kind"]
            if kind == "created":
                response_id = event.get("response_id") or response_id
            elif kind == "delta":
                (think if event.get("phase") == "think" else answer
                 ).append(event.get("text") or "")
            elif kind == "media":
                media.append(event)
            elif kind == "task":
                task = {"task_id": event["task_id"],
                        "status": event.get("status")}
                if wait_tasks:
                    final = self.wait_task(event["task_id"])
                    task["status"] = final.get("task_status") or task["status"]
                    task["content"] = (final.get("content") or "")[:2000]
                tasks.append(task)
            elif kind == "done":
                response_id = event.get("response_id") or response_id
            elif kind == "error":
                raise QwenWebError(event.get("text") or "stream error")
        return {"think": "".join(think), "answer": "".join(answer),
                "media": media, "tasks": tasks,
                "response_id": response_id}
