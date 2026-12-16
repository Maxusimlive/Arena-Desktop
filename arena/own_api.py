"""Own-model mode: any OpenAI-compatible API, driven by a key the user pastes.

Arena Desktop talks to arena.ai, Google AI mode talks to Google. This is the
third door: a model behind an OpenAI-compatible HTTP endpoint that the person
chose and pays for themselves. Nothing here goes through arena.ai, and the key
never leaves this computer except inside the request to that endpoint - the
config endpoint answers with a tail (``…4f2a``), never with the key.

Why a module of its own and not more code inside ``app.py``: the wire format is
the provider's (SSE chunks with ``choices[].delta``), the errors are the
provider's (401 key, 402 credits, 429 quota, 404 model), and both deserve tests
that need neither a Flask app nor a network. ``app.py`` keeps the part it is
good at - the chat store and the SSE stream the UI already speaks - and calls
:func:`OwnAPIClient.stream_chat` from here.

Providers are presets, not a closed list. "custom" covers vLLM, LM Studio,
Ollama, llama.cpp server, a company gateway - anything that answers
``POST {base}/chat/completions``. A server on this machine needs no key, so an
empty key is accepted when the address points at localhost.

Local models (a "local" entry in the picker) are deliberately a stub: the UI
shows *coming soon* and :func:`save` refuses the provider. Self-hosted servers
still work today through "custom".
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Callable, Iterable, Iterator, Optional

import requests

from .config import load_config, save_config
# The local-model engine client. It only needs the standard library, and the
# engine's own module is imported here once so the helpers below can report
# its errors uniformly.
from . import local_engine

LOG = logging.getLogger(__name__)

CONFIG_KEY = "own_api"

# How long a request may take. Connect is short (a dead address should say so
# fast); read is long because a thinking model can pause between chunks.
CONNECT_TIMEOUT = 12.0
READ_TIMEOUT = 180.0

# A model list can be huge (OpenRouter sends hundreds). This keeps the picker
# usable and the config file small.
MAX_CACHED_MODELS = 400

# History sent to the API. Arena's transcript can hold tool results, images and
# long attachments; an OpenAI-compatible call takes plain turns, and sending
# everything would blow the context window and the bill.
MAX_HISTORY_MESSAGES = 60

PROVIDERS: dict[str, dict[str, Any]] = {
    "openrouter": {
        "label": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "key_hint": "sk-or-v1-…",
        "requires_key": True,
        "note": ("One key for hundreds of models. Models ending in ':free' are capped at "
                 "20 requests/min and 50 requests/day; a one-time $10 top-up raises the "
                 "daily cap to 1000."),
    },
    "openai": {
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "key_hint": "sk-…",
        "requires_key": True,
        "note": "Paid per token. There is no free API quota.",
    },
    "gemini": {
        "label": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "key_hint": "AIza…",
        "requires_key": True,
        "note": ("Gemini through its OpenAI-compatible layer. The free tier is generous, "
                 "but one agent step is one request, so it runs out."),
    },
    "groq": {
        "label": "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "key_hint": "gsk_…",
        "requires_key": True,
        "note": "Fast hosted inference, measured in requests per minute and per day.",
    },
    "custom": {
        "label": "Custom (vLLM, LM Studio, Ollama…)",
        "base_url": "",
        "key_hint": "optional",
        "requires_key": False,
        "note": ("Anything that speaks the OpenAI Chat Completions API. A server on this "
                 "computer needs no key: leave the field empty."),
    },
    "local": {
        "label": "Local model",
        "base_url": "",
        "key_hint": "",
        "requires_key": False,
        "note": ("Runs a small model on this computer with the engine from the official "
                 "Arena desktop. No key, no internet once the model files are on disk; "
                 "the first run downloads them into the app data folder."),
    },
}

DEFAULT_CONFIG: dict[str, Any] = {
    "provider": "openrouter",
    "base_url": PROVIDERS["openrouter"]["base_url"],
    "api_key": "",
    "model": "",
    "max_tokens": None,
    "temperature": None,
    "stream": True,
    "system_prompt": "",
    "models": [],
    "last_test": None,
}

LOCAL_HOSTS = ("localhost", "127.0.0.1", "0.0.0.0", "[::1]", "::1")


class OwnAPIError(Exception):
    """Anything that stops an own-model turn, with a message fit to show.

    ``code`` is a stable string the UI can branch on; ``message`` is the human
    line; ``status`` is the HTTP status when there was one; ``retry`` says
    whether pressing the button again could plausibly help.
    """

    def __init__(self, code: str, message: str, status: int = 0, retry: bool = False,
                 detail: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = int(status or 0)
        self.retry = bool(retry)
        self.detail = detail

    def as_event(self) -> dict[str, Any]:
        """The SSE ``error`` event the front-end already understands."""
        return {"type": "error", "code": self.code, "message": self.message,
                "status": self.status, "retry": self.retry,
                **({"detail": self.detail} if self.detail else {})}


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _merged(raw: Any) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if isinstance(raw, dict):
        for key in DEFAULT_CONFIG:
            if key in raw:
                cfg[key] = raw[key]
    cfg["provider"] = str(cfg.get("provider") or "openrouter")
    if cfg["provider"] not in PROVIDERS:
        cfg["provider"] = "custom"
    cfg["base_url"] = str(cfg.get("base_url") or "").strip().rstrip("/")
    cfg["api_key"] = str(cfg.get("api_key") or "").strip()
    cfg["model"] = str(cfg.get("model") or "").strip()
    cfg["system_prompt"] = str(cfg.get("system_prompt") or "").strip()
    cfg["stream"] = bool(cfg.get("stream", True))
    models = cfg.get("models")
    cfg["models"] = [str(item) for item in models][:MAX_CACHED_MODELS] if isinstance(models, list) else []
    for number_key, cast in (("max_tokens", int), ("temperature", float)):
        value = cfg.get(number_key)
        try:
            cfg[number_key] = cast(value) if value is not None else None
        except (TypeError, ValueError):
            cfg[number_key] = None
    return cfg


def load() -> dict[str, Any]:
    """The stored own-model config, with defaults filled in. Never raises."""
    try:
        raw = (load_config() or {}).get(CONFIG_KEY)
    except Exception:
        LOG.exception("own_api: config read failed, using defaults")
        raw = None
    return _merged(raw)


def _persist(cfg: dict[str, Any]) -> None:
    data = load_config() or {}
    data[CONFIG_KEY] = cfg
    save_config(data)


def key_tail(api_key: str) -> str:
    """The last four characters, for "is this the key I meant?" checks."""
    key = str(api_key or "").strip()
    return key[-4:] if len(key) >= 4 else ("•" * len(key) if key else "")


def public(cfg: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """The config as the UI may see it: everything except the key itself."""
    cfg = cfg if cfg is not None else load()
    provider = PROVIDERS.get(cfg["provider"], PROVIDERS["custom"])
    return {
        "provider": cfg["provider"],
        "provider_label": provider["label"],
        "base_url": cfg["base_url"],
        "model": cfg["model"],
        "max_tokens": cfg["max_tokens"],
        "temperature": cfg["temperature"],
        "stream": cfg["stream"],
        "system_prompt": cfg["system_prompt"],
        "models": list(cfg["models"]),
        "key_set": bool(cfg["api_key"]),
        "key_tail": key_tail(cfg["api_key"]),
        # The local provider is the engine: a key never applies to it, even
        # though it has no endpoint (looks_local would say False for "").
        "requires_key": (False if cfg["provider"] == "local"
                         else bool(provider.get("requires_key")) or not looks_local(cfg["base_url"])),
        "note": provider.get("note", ""),
        # The local provider is the engine service, not an HTTP endpoint: its
        # status is what the UI shows instead of connection fields.
        "engine_status": local_engine_status() if cfg["provider"] == "local" else None,
        "last_test": cfg.get("last_test"),
        "providers": [{"id": key, "label": item["label"], "base_url": item["base_url"],
                       "key_hint": item.get("key_hint", ""), "requires_key": bool(item.get("requires_key")),
                       "coming_soon": bool(item.get("coming_soon")), "note": item.get("note", "")}
                      for key, item in PROVIDERS.items()],
    }


def looks_local(base_url: str) -> bool:
    """True when the endpoint is on this machine, where a key is optional."""
    url = str(base_url or "").lower()
    if not url:
        return False
    host = re.sub(r"^[a-z]+://", "", url).split("/")[0].split(":")[0]
    return host in LOCAL_HOSTS


def apply_patch(cfg: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Validate a partial update against a config, without touching the disk.

    An absent ``api_key`` keeps the stored one; an empty string removes it, so
    "forget my key" is expressible. Switching provider fills in its base URL
    unless the person typed one, because that is nearly always what they meant.
    This is what a dry run (Test connection, Load model list) uses: the values
    sitting in the panel, checked exactly like a save would check them.
    """
    if not isinstance(patch, dict):
        raise OwnAPIError("bad_config", "Settings must be an object.")
    # A dry run can hand us an empty store, and every key read below must
    # exist, so fill in the defaults first. effective() would validate here,
    # which is not this function's job: a half-filled panel has to produce a
    # precise complaint ("no model chosen"), not a crash.
    cfg = dict(DEFAULT_CONFIG, **(cfg or {}))
    cfg["base_url"] = str(cfg.get("base_url") or "").strip().rstrip("/")

    provider = str(patch.get("provider") or "").strip().lower()
    if provider:
        if provider not in PROVIDERS:
            raise OwnAPIError("bad_provider", f"Unknown provider '{provider}'.")
        if PROVIDERS[provider].get("coming_soon"):
            raise OwnAPIError("coming_soon",
                              "Local models are coming soon. A self-hosted server works "
                              "today through the 'Custom' provider.")
        previous_base = cfg["base_url"]
        cfg["provider"] = provider
        preset_base = PROVIDERS[provider]["base_url"]
        typed_base = str(patch.get("base_url") or "").strip().rstrip("/")
        if typed_base:
            cfg["base_url"] = typed_base
        elif preset_base and (not previous_base or previous_base in
                              {item["base_url"].rstrip("/") for item in PROVIDERS.values()}):
            cfg["base_url"] = preset_base.rstrip("/")
        elif not preset_base and provider == "local":
            # The local provider is the on-device engine: no endpoint belongs
            # to it, so a base URL left over from another provider is cleared.
            cfg["base_url"] = ""

    if "base_url" in patch and not provider:
        cfg["base_url"] = str(patch.get("base_url") or "").strip().rstrip("/")
    if "api_key" in patch:
        cfg["api_key"] = str(patch.get("api_key") or "").strip()
    if "model" in patch:
        cfg["model"] = str(patch.get("model") or "").strip()
    if "system_prompt" in patch:
        cfg["system_prompt"] = str(patch.get("system_prompt") or "").strip()
    if "stream" in patch:
        cfg["stream"] = bool(patch.get("stream"))
    for number_key, cast, low, high in (("max_tokens", int, 1, 1_000_000),
                                        ("temperature", float, 0.0, 2.0)):
        if number_key in patch:
            value = patch.get(number_key)
            if value in (None, ""):
                cfg[number_key] = None
            else:
                try:
                    number = cast(value)
                except (TypeError, ValueError):
                    raise OwnAPIError("bad_number", f"{number_key} must be a number.") from None
                if not low <= number <= high:
                    raise OwnAPIError("bad_number", f"{number_key} must be between {low} and {high}.")
                cfg[number_key] = number
    if "models" in patch:
        models = patch.get("models")
        cfg["models"] = [str(item) for item in models][:MAX_CACHED_MODELS] if isinstance(models, list) else []
    if "last_test" in patch:
        cfg["last_test"] = patch.get("last_test")

    cfg["base_url"] = cfg["base_url"].rstrip("/")
    if cfg["base_url"] and not re.match(r"^[a-z][a-z0-9+.-]*://", cfg["base_url"], re.I):
        raise OwnAPIError("bad_url", "The API address must start with http:// or https://.")
    return cfg


def save(patch: dict[str, Any]) -> dict[str, Any]:
    """Apply a partial update, write it, and return the public view of it."""
    cfg = apply_patch(load(), patch)
    _persist(cfg)
    LOG.info("own_api: saved provider=%s base=%s model=%s key=%s", cfg["provider"],
             cfg["base_url"] or "-", cfg["model"] or "-",
             f"…{key_tail(cfg['api_key'])}" if cfg["api_key"] else "none")
    return public(cfg)


def effective(cfg: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """The config a request needs, or an error saying exactly what is missing.

    The local provider is the on-device engine: no endpoint and no key are
    part of its contract, only the model the engine has on disk.
    """
    cfg = cfg if cfg is not None else load()
    if cfg["provider"] == "local":
        if not cfg["model"]:
            raise OwnAPIError("no_model",
                              "No local model is chosen yet. Open Config and pick the "
                              "model the engine has on disk.")
        return cfg
    if not cfg["base_url"]:
        raise OwnAPIError("no_base_url",
                          "Set the API address first: Config in the top right, then the "
                          "provider's base URL.")
    if not cfg["api_key"] and not looks_local(cfg["base_url"]):
        raise OwnAPIError("no_key",
                          "No API key is stored for this mode. Open Config and paste one.")
    if not cfg["model"]:
        raise OwnAPIError("no_model",
                          "No model is chosen yet. Open Config, load the model list and pick one.")
    return cfg


def redact(text: Any, api_key: str = "") -> str:
    """Strip secrets from anything that may reach a log or the screen."""
    out = str(text if text is not None else "")
    if api_key and len(api_key) >= 6:
        out = out.replace(api_key, f"…{api_key[-4:]}")
    out = re.sub(r"(Bearer\s+)[A-Za-z0-9_\-\.]{8,}", r"\1…", out, flags=re.I)
    out = re.sub(r"\b(sk-[A-Za-z0-9_\-]{8,}|gsk_[A-Za-z0-9_\-]{8,}|AIza[A-Za-z0-9_\-]{8,})\b",
                 lambda match: f"…{match.group(1)[-4:]}", out)
    return out


# ---------------------------------------------------------------------------
# Wire format: pure helpers, all testable without a network
# ---------------------------------------------------------------------------

def chat_url(base_url: str) -> str:
    """``{base}/chat/completions`` - the one endpoint this mode needs."""
    base = str(base_url or "").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def models_url(base_url: str) -> str:
    base = str(base_url or "").strip().rstrip("/")
    if base.endswith("/models"):
        return base
    return f"{base}/models"


def headers_for(cfg: dict[str, Any]) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
    if cfg.get("api_key"):
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    if cfg.get("provider") == "openrouter":
        # OpenRouter's optional attribution headers; they cost nothing and make
        # the traffic identifiable in their dashboard.
        headers["HTTP-Referer"] = "https://github.com/Maxusimlive/Arena-Desktop"
        headers["X-Title"] = "Arena Desktop"
    return headers


def build_payload(cfg: dict[str, Any], messages: list[dict[str, Any]],
                  stream: bool = True, tools: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    """The request body. Only fields that mean something are sent."""
    payload: dict[str, Any] = {"model": cfg["model"], "messages": messages}
    if stream:
        payload["stream"] = True
        # OpenAI and OpenRouter answer with a final usage-only chunk when asked;
        # servers that do not know the field simply ignore it.
        payload["stream_options"] = {"include_usage": True}
    if cfg.get("max_tokens"):
        payload["max_tokens"] = int(cfg["max_tokens"])
    if cfg.get("temperature") is not None:
        payload["temperature"] = float(cfg["temperature"])
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    return payload


def parse_sse_line(raw: Any) -> Optional[dict[str, Any]]:
    """One SSE line → the JSON it carries, or None.

    Providers differ: some send ``data: {...}``, some add ``: keepalive``
    comments, some close with ``data: [DONE]``, and a few split a JSON object
    over lines. Comments and the terminator are dropped here so the caller only
    ever sees real chunks.
    """
    if raw is None:
        return None
    line = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    line = line.strip().lstrip("\ufeff")
    if not line or line.startswith(":"):
        return None
    if line.startswith("data:"):
        line = line[len("data:"):].strip()
    elif line.startswith("{"):
        pass                                  # a bare JSON line, no SSE framing
    else:
        return None                           # event:/id:/retry: lines carry nothing for us
    if not line or line == "[DONE]":
        return None
    try:
        parsed = json.loads(line)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def chunk_delta(chunk: dict[str, Any]) -> tuple[str, str, list[dict[str, Any]], str]:
    """Pull the interesting parts out of one streamed chunk.

    Returns ``(text, reasoning, tool_call_fragments, finish_reason)``. Reasoning
    arrives under different names depending on the provider: OpenRouter uses
    ``reasoning``/``reasoning_details``, DeepSeek ``reasoning_content``, some
    servers ``thinking`` - all of them are the same idea, so all are read.
    """
    choices = chunk.get("choices")
    if not isinstance(choices, list) or not choices:
        return "", "", [], ""
    first = choices[0] if isinstance(choices[0], dict) else {}
    delta = first.get("delta") if isinstance(first.get("delta"), dict) else {}
    finish = str(first.get("finish_reason") or "")

    text = ""
    content = delta.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):            # some servers stream content parts
        text = "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))

    reasoning = ""
    for key in ("reasoning", "reasoning_content", "reasoning_details", "thinking"):
        value = delta.get(key)
        if isinstance(value, str) and value:
            reasoning += value
        elif isinstance(value, list):
            reasoning += "".join(str(part.get("text") or part.get("content") or "")
                                 for part in value if isinstance(part, dict))

    tools = delta.get("tool_calls")
    fragments = [item for item in tools if isinstance(item, dict)] if isinstance(tools, list) else []
    return text, reasoning, fragments, finish


def chunk_usage(chunk: dict[str, Any]) -> dict[str, Any]:
    """Token counts from a usage chunk, normalised to the names the UI shows."""
    usage = chunk.get("usage")
    if not isinstance(usage, dict):
        return {}
    out: dict[str, Any] = {}
    for source, target in (("prompt_tokens", "prompt_tokens"),
                           ("completion_tokens", "completion_tokens"),
                           ("total_tokens", "total_tokens"),
                           ("cost", "cost"), ("prompt_cost", "cost")):
        value = usage.get(source)
        if isinstance(value, (int, float)) and value:
            out[target] = value
    details = usage.get("cost")
    if isinstance(details, dict) and details.get("total"):
        out["cost"] = details["total"]
    return out


def chunk_error(chunk: dict[str, Any]) -> str:
    """A provider can send an error *inside* a 200 stream. Surface it."""
    error = chunk.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error.get("code") or "")
    if isinstance(error, str):
        return error
    if isinstance(chunk.get("message"), str) and chunk.get("status") in ("error", "failed"):
        return str(chunk["message"])
    return ""


def classify_status(status: int, body_text: str, cfg: Optional[dict[str, Any]] = None,
                    retry_after: str = "") -> OwnAPIError:
    """HTTP status + body → the error a person can act on."""
    cfg = cfg or {}
    body = str(body_text or "")
    detail = redact(body[:400], cfg.get("api_key", ""))
    provider = PROVIDERS.get(str(cfg.get("provider") or ""), {}).get("label", "provider")
    model = str(cfg.get("model") or "")

    def inner_message() -> str:
        """The provider's own wording, if the body carries it."""
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                error = parsed.get("error")
                if isinstance(error, dict) and error.get("message"):
                    return str(error["message"])
                if isinstance(error, str) and error:
                    return error
                if parsed.get("message"):
                    return str(parsed["message"])
        except Exception:
            pass
        return ""

    inner = inner_message()
    # A provider's own sentence beats a generic one: "context length exceeded"
    # tells the person what to do, "the request was refused" does not.
    suffix = f" The provider says: {inner}" if inner and status != 400 else ""

    if status in (401, 403):
        return OwnAPIError(
            "auth",
            f"{provider} rejected the key ({status}). Check it is current, has this model "
            f"enabled, and belongs to this address.",
            status=status, detail=inner or detail)
    if status == 402:
        return OwnAPIError(
            "payment",
            f"{provider} wants payment before this request ({status}). Add credits, or pick "
            f"a free model - a negative balance blocks even free ones.",
            status=status, retry=True, detail=inner or detail)
    if status == 404:
        return OwnAPIError(
            "model_not_found",
            f"{provider} does not know '{model or 'that model'}' at this address ({status}). "
            f"Load the model list and pick an exact id.",
            status=status, detail=inner or detail)
    if status == 429:
        wait = f" Retry after {retry_after} s." if retry_after else ""
        return OwnAPIError(
            "rate",
            f"{provider} rate limit reached ({status}).{wait}"
            + (f" The provider says: {inner}" if inner else
               " Free tiers count every request, including one agent step, so a few tasks "
               "can use a day's quota."),
            status=status, retry=True, detail=inner or detail)
    if status == 400:
        return OwnAPIError(
            "bad_request",
            f"{provider} refused the request ({status})."
            + (f" The provider says: {inner}" if inner else
               " Usually a model that does not accept one of the parameters: try clearing "
               "max tokens or temperature."),
            status=status, detail=inner or detail)
    if 500 <= status < 600:
        return OwnAPIError("server", f"{provider} is having trouble ({status}).{suffix} Try again.",
                           status=status, retry=True, detail=inner or detail)
    if status >= 400:
        return OwnAPIError("http", f"{provider} answered {status}.{suffix}", status=status,
                           retry=status >= 500, detail=inner or detail)
    return OwnAPIError("http", f"Unexpected status {status}.", status=status, detail=detail)


def normalize_models(payload: Any) -> list[dict[str, Any]]:
    """``GET /models`` from any provider → ``[{id, name, free, context}]``.

    OpenRouter adds pricing and context length; OpenAI-compatible servers give
    only ids. A ":free" suffix or a zero prompt price means free.
    """
    items: list[Any] = []
    if isinstance(payload, dict):
        raw = payload.get("data") or payload.get("models") or []
        items = list(raw) if isinstance(raw, list) else []
    elif isinstance(payload, list):
        items = payload

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, str):
            model_id, name, context, free = item, item, None, ":free" in item
        elif isinstance(item, dict):
            model_id = str(item.get("id") or item.get("name") or "").strip()
            name = str(item.get("name") or model_id)
            context = item.get("context_length") or item.get("context_window") or None
            pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
            prompt_price = str(pricing.get("prompt", ""))
            free = bool(model_id.endswith(":free")) or prompt_price in ("0", "0.0")
        else:
            continue
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        entry: dict[str, Any] = {"id": model_id, "name": name or model_id, "free": free}
        try:
            entry["context"] = int(context) if context else None
        except (TypeError, ValueError):
            entry["context"] = None
        out.append(entry)
        if len(out) >= MAX_CACHED_MODELS:
            break

    # Free models first (they are what a person trying this out wants), then by
    # id so the list is stable between reloads.
    out.sort(key=lambda entry: (not entry["free"], entry["id"].lower()))
    return out


def build_messages(history: Iterable[dict[str, Any]], system_prompt: str = "") -> list[dict[str, Any]]:
    """The app's transcript → OpenAI messages.

    Only user/assistant text travels: a tool result, an attachment or an image
    from an Arena-mode chat has no meaning for this endpoint, and dropping them
    keeps the context small and the bill predictable. The newest turns are the
    ones worth keeping, so a long chat is trimmed from the front.
    """
    messages: list[dict[str, Any]] = []
    prompt = str(system_prompt or "").strip()
    if prompt:
        messages.append({"role": "system", "content": prompt})

    for entry in history:
        if not isinstance(entry, dict):
            continue
        role = str(entry.get("role") or "").lower()
        if role not in ("user", "assistant"):
            continue
        text = entry.get("text")
        if not isinstance(text, str):
            text = entry.get("content") if isinstance(entry.get("content"), str) else ""
        text = str(text or "").strip()
        if not text:
            continue
        messages.append({"role": role, "content": text})

    if len(messages) > MAX_HISTORY_MESSAGES:
        head = 1 if prompt else 0
        messages = messages[:head] + messages[-(MAX_HISTORY_MESSAGES - head):]
    # A conversation must not start with an assistant turn: some providers
    # refuse it, and it never carries information the model needs.
    while len(messages) > 1 and messages[0 if not prompt else 1].get("role") == "assistant":
        messages.pop(0 if not prompt else 1)
    return messages


def accumulate_tool_calls(fragments: Iterable[dict[str, Any]],
                          acc: dict[int, dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """Tool calls arrive in fragments (id, then name, then argument pieces).

    Nothing in this build offers tools to the model, so this only exists to make
    the streamed shape complete and testable: an agent loop can be added on top
    of it without touching the transport.
    """
    for fragment in fragments:
        try:
            index = int(fragment.get("index", 0) or 0)
        except (TypeError, ValueError):
            index = 0
        slot = acc.setdefault(index, {"id": "", "name": "", "arguments": ""})
        if fragment.get("id"):
            slot["id"] = str(fragment["id"])
        function = fragment.get("function") if isinstance(fragment.get("function"), dict) else {}
        if function.get("name"):
            slot["name"] = str(function["name"])
        if function.get("arguments"):
            slot["arguments"] += str(function["arguments"])
    return acc


# ---------------------------------------------------------------------------
# The client
# ---------------------------------------------------------------------------

class OwnAPIClient:
    """Thin HTTP client over one OpenAI-compatible endpoint.

    ``session`` is a plain ``requests.Session`` so tests can hand in a fake one;
    no network is touched unless a real session is used.
    """

    def __init__(self, cfg: Optional[dict[str, Any]] = None, session: Any = None):
        self.cfg = effective(cfg if cfg is not None else load())
        self.session = session if session is not None else requests.Session()

    # -- requests ---------------------------------------------------------

    def _post_stream(self, payload: dict[str, Any]) -> Any:
        url = chat_url(self.cfg["base_url"])
        headers = headers_for(self.cfg)
        timeout = (CONNECT_TIMEOUT, READ_TIMEOUT)
        try:
            response = self.session.post(url, headers=headers, json=payload, stream=True,
                                         timeout=timeout)
        except requests.Timeout as exc:
            raise OwnAPIError("timeout",
                              f"{url} did not answer in {int(CONNECT_TIMEOUT)}s. Is the address "
                              f"right, and is the server running?", detail=redact(str(exc))) from None
        except requests.RequestException as exc:
            raise OwnAPIError("network",
                              f"Could not reach {url}: {redact(str(exc), self.cfg.get('api_key', ''))}",
                              retry=True) from None

        if response.status_code == 400 and "stream_options" in json.dumps(payload):
            # A few OpenAI-compatible servers reject the usage chunk request
            # outright. Losing token counts is better than losing the answer.
            body = _safe_text(response)
            if "stream_options" in body:
                _close(response)
                payload = {key: value for key, value in payload.items() if key != "stream_options"}
                try:
                    response = self.session.post(url, headers=headers, json=payload, stream=True,
                                                 timeout=timeout)
                except requests.RequestException as exc:
                    raise OwnAPIError("network", f"Could not reach {url}.", retry=True,
                                      detail=redact(str(exc))) from None

        if response.status_code >= 400:
            body = _safe_text(response)
            _close(response)
            raise classify_status(response.status_code, body, self.cfg,
                                  str(response.headers.get("Retry-After") or ""))
        return response

    def _get_json(self, url: str) -> Any:
        try:
            response = self.session.get(url, headers=headers_for(self.cfg),
                                        timeout=(CONNECT_TIMEOUT, 60.0))
        except requests.Timeout as exc:
            raise OwnAPIError("timeout", f"{url} did not answer in time.",
                              detail=redact(str(exc))) from None
        except requests.RequestException as exc:
            raise OwnAPIError("network",
                              f"Could not reach {url}: {redact(str(exc), self.cfg.get('api_key', ''))}",
                              retry=True) from None
        if response.status_code >= 400:
            raise classify_status(response.status_code, _safe_text(response), self.cfg)
        try:
            return response.json()
        except Exception:
            raise OwnAPIError("bad_response",
                              f"{url} answered something that is not JSON.",
                              status=response.status_code,
                              detail=redact(_safe_text(response)[:300],
                                            self.cfg.get("api_key", ""))) from None

    # -- public API -------------------------------------------------------

    def list_models(self) -> list[dict[str, Any]]:
        """The provider's model list, normalised and free-first."""
        url = models_url(self.cfg["base_url"])
        if looks_local(url):
            # Ollama serves /api/tags rather than /v1/models in some builds;
            # try the OpenAI path first and fall back to an empty list, because
            # a model can always be typed by hand.
            try:
                return normalize_models(self._get_json(url))
            except OwnAPIError as exc:
                if exc.code in ("model_not_found", "bad_response", "http"):
                    LOG.info("own_api: %s has no model list (%s)", url, exc.code)
                    return []
                raise
        return normalize_models(self._get_json(url))

    def test_connection(self) -> dict[str, Any]:
        """One tiny completion: proves address + key + model in a single call.

        Costs one request against the provider's quota, which is why it is a
        button and not something that runs on every keystroke.
        """
        started = time.time()
        messages = [{"role": "user", "content": "Reply with the single word: ok"}]
        probe_cfg = dict(self.cfg)
        probe_cfg["max_tokens"] = 8
        payload = build_payload(probe_cfg, messages, stream=False)
        url = chat_url(self.cfg["base_url"])
        try:
            response = self.session.post(url, headers=headers_for(self.cfg), json=payload,
                                         timeout=(CONNECT_TIMEOUT, 60.0))
        except requests.Timeout as exc:
            raise OwnAPIError("timeout", f"{url} did not answer in time.",
                              detail=redact(str(exc))) from None
        except requests.RequestException as exc:
            raise OwnAPIError("network", f"Could not reach {url}.", retry=True,
                              detail=redact(str(exc), self.cfg.get("api_key", ""))) from None
        if response.status_code >= 400:
            raise classify_status(response.status_code, _safe_text(response), self.cfg)
        ms = int((time.time() - started) * 1000)
        reply = ""
        try:
            data = response.json()
            choices = data.get("choices") or []
            if choices and isinstance(choices[0], dict):
                message = choices[0].get("message") or {}
                reply = str(message.get("content") or "")[:80]
        except Exception:
            pass
        # Recording the outcome is the route's job: a dry run from the Config
        # panel proves a key without pretending the stored config changed.
        return {"ok": True, "model": self.cfg["model"], "ms": ms, "reply": reply.strip(),
                "base_url": self.cfg["base_url"], "at": int(time.time())}

    def stream_chat(self, messages: list[dict[str, Any]],
                    tools: Optional[list[dict[str, Any]]] = None) -> Iterator[dict[str, Any]]:
        """Stream one turn as small dicts the app turns into SSE events.

        Yields ``{"kind": "delta", "text": …}``, ``{"kind": "reasoning", …}``,
        ``{"kind": "tool_calls", "tool_calls": […]}``, ``{"kind": "usage", …}``
        and finally ``{"kind": "done", "text": …, "finish_reason": …}``.
        Raises :class:`OwnAPIError` for anything that should stop the turn.
        """
        payload = build_payload(self.cfg, messages, stream=bool(self.cfg.get("stream", True)),
                                tools=tools)
        if not payload.get("stream"):
            # A provider can be configured not to stream; answer in one piece so
            # the caller's loop stays the same.
            url = chat_url(self.cfg["base_url"])
            try:
                response = self.session.post(url, headers=headers_for(self.cfg), json=payload,
                                             timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
            except requests.RequestException as exc:
                raise OwnAPIError("network", f"Could not reach {url}.", retry=True,
                                  detail=redact(str(exc), self.cfg.get("api_key", ""))) from None
            if response.status_code >= 400:
                raise classify_status(response.status_code, _safe_text(response), self.cfg)
            try:
                data = response.json()
            except Exception:
                raise OwnAPIError("bad_response", "The answer was not JSON.",
                                  status=response.status_code) from None
            text = ""
            choices = data.get("choices") or []
            if choices and isinstance(choices[0], dict):
                message = choices[0].get("message") or {}
                content = message.get("content")
                text = content if isinstance(content, str) else json.dumps(content or "")
            if text:
                yield {"kind": "delta", "text": text}
            usage = chunk_usage(data)
            if usage:
                yield {"kind": "usage", "usage": usage}
            yield {"kind": "done", "text": text, "finish_reason": "stop", "chars": len(text)}
            return

        response = self._post_stream(payload)
        answer = ""
        reasoning_chars = 0
        finish = ""
        tool_acc: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        pending = ""          # a chunk split across TCP reads: keep the tail
        try:
            for raw in response.iter_lines(decode_unicode=True):
                line = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
                if not line.strip():
                    pending = ""    # SSE separates events by a blank line
                    continue
                candidate = (pending + line) if pending else line
                if not candidate.lstrip().startswith(("data:", "{")):
                    continue
                chunk = parse_sse_line(candidate)
                if chunk is None:
                    if pending:
                        # The held tail was junk, not a half-line: try this line
                        # on its own so one bad chunk cannot eat the next good one.
                        chunk = parse_sse_line(line)
                        pending = ""
                        if chunk is None:
                            continue
                    else:
                        # Possibly a chunk split across reads; hold it once.
                        pending = candidate
                        continue
                pending = ""
                inline_error = chunk_error(chunk)
                if inline_error:
                    raw_status = chunk.get("status") or chunk.get("code") or 400
                    try:
                        status = int(raw_status)
                    except (TypeError, ValueError):
                        status = 400
                    raise classify_status(status if status >= 400 else 400,
                                          json.dumps({"error": {"message": inline_error}}),
                                          self.cfg)
                text, thinking, fragments, chunk_finish = chunk_delta(chunk)
                if fragments:
                    accumulate_tool_calls(fragments, tool_acc)
                if thinking:
                    reasoning_chars += len(thinking)
                    yield {"kind": "reasoning", "text": thinking}
                if text:
                    answer += text
                    yield {"kind": "delta", "text": text}
                chunk_usage_now = chunk_usage(chunk)
                if chunk_usage_now:
                    usage.update(chunk_usage_now)
                if chunk_finish:
                    finish = chunk_finish
        except OwnAPIError:
            raise
        except requests.RequestException as exc:
            raise OwnAPIError("stream_broken",
                              f"The answer stopped mid-stream: {redact(str(exc), self.cfg.get('api_key', ''))}",
                              retry=True) from None
        except Exception as exc:                       # a malformed chunk must not eat the turn
            LOG.warning("own_api: stream parse failed: %s", redact(str(exc)))
        finally:
            _close(response)

        if tool_acc:
            yield {"kind": "tool_calls",
                   "tool_calls": [dict(slot) for _, slot in sorted(tool_acc.items())]}
        if usage:
            yield {"kind": "usage", "usage": usage}
        if not answer and not tool_acc:
            raise OwnAPIError("empty",
                              f"{self.cfg['model']} answered with nothing. That usually means the "
                              f"model refused, ran out of tokens, or does not support streaming.",
                              retry=True)
        yield {"kind": "done", "text": answer, "finish_reason": finish or "stop",
               "chars": len(answer), "reasoning_chars": reasoning_chars}


# ---------------------------------------------------------------------------
# Local model engine
# ---------------------------------------------------------------------------
# The local provider is not an HTTP API: it is the engine extracted from the
# official Arena desktop, running as its own Node service (local-engine/).
# This thin layer speaks that service's JSON-lines protocol and keeps the
# transcript, the SSE vocabulary and the error codes the rest of this module
# already produces, so the UI treats it as one more own-model provider.

_ENGINE_SHARED: dict[str, Any] = {}


def _local_engine(app_version: str = "0.0.0") -> "local_engine.LocalEngineClient":
    """One engine service for the app, created on first use."""
    from . import config as _config
    from . import local_engine

    if "client" not in _ENGINE_SHARED:
        _ENGINE_SHARED["client"] = local_engine.LocalEngineClient(
            user_data_dir=local_engine.engine_data_dir(),
            app_version=app_version or "0.0.0",
            web_url=_config.BASE_URL,
        )
    return _ENGINE_SHARED["client"]


def local_engine_status() -> dict[str, Any]:
    """What the local engine reports right now, or a failure the UI can show.

    Never raises: the status panel must render whether Node is missing, the
    service is starting or the engine is ready.
    """
    try:
        client = _local_engine()
        client.start()
        result = client.ping()
        return {"ok": True, "engine": result, "version": app_version()}
    except Exception as exc:
        from . import local_engine
        if isinstance(exc, local_engine.LocalEngineError):
            return {"ok": False, "engine": None, "code": exc.code, "message": exc.message}
        LOG.warning("own_api: local engine status failed: %s", exc)
        return {"ok": False, "engine": None, "code": "failed",
                "message": "The local model engine could not be started."}


def app_version() -> str:
    try:
        from .web.app import APP_VERSION

        return str(APP_VERSION or "0.0.0")
    except Exception:
        return "0.0.0"


def _local_models_from_snapshot(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """The engine's catalog as the picker's list shape.

    The engine's snapshot gives each model its local state (downloaded or
    missing, bytes, runtime); the picker only needs a stable id and label.
    """
    models: list[dict[str, Any]] = []
    records = (snapshot or {}).get("models") or {}
    if isinstance(records, dict):
        for model_id, record in records.items():
            if not isinstance(record, dict):
                continue
            label = record.get("title") or record.get("label") or model_id
            models.append({"id": str(model_id), "name": str(label),
                           "state": str(record.get("state") or "missing")})
    return models


def local_engine_models() -> list[dict[str, Any]]:
    """The installed/known models the local engine reports."""
    try:
        client = _local_engine(app_version())
        client.start()
        return _local_models_from_snapshot(client.snapshot())
    except local_engine.LocalEngineError as exc:
        raise OwnAPIError(exc.code or "failed", exc.message) from None


def local_engine_install(model_id: str) -> str:
    """Ask the engine to download and install a model; streams progress."""
    try:
        client = _local_engine(app_version())
        client.start()
        return client.install(str(model_id))
    except local_engine.LocalEngineError as exc:
        raise OwnAPIError(exc.code or "failed", exc.message) from None


def local_engine_remove(model_id: str) -> None:
    try:
        client = _local_engine(app_version())
        client.start()
        client.remove(str(model_id))
    except local_engine.LocalEngineError as exc:
        raise OwnAPIError(exc.code or "failed", exc.message) from None


def local_engine_set_signed_in_user(user_id: str) -> None:
    """Record the signed-in user for the engine's per-user records."""
    client = _local_engine(app_version())
    client.signed_in_user_id = user_id
    try:
        client.start()
    except local_engine.LocalEngineError:
        pass


class LocalOwnChatClient:
    """The local engine behind the own-model API's surface.

    Same call signatures as :class:`OwnAPIClient`: ``list_models``,
    ``test_connection`` and ``stream_chat``. The engine answers chat turns
    offline, so a key, a base URL and a model id mean nothing here: the
    model the UI picked is the model the engine loads.
    """

    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg

    def list_models(self) -> list[dict[str, Any]]:
        try:
            return local_engine_models()
        except local_engine.LocalEngineError as exc:
            raise OwnAPIError(exc.code or "failed", exc.message) from None

    def test_connection(self) -> dict[str, Any]:
        """The engine's own readiness, in the shape the UI expects."""
        started = time.time()
        try:
            client = _local_engine(app_version())
            client.start()
            result = client.ping()
        except local_engine.LocalEngineError as exc:
            raise OwnAPIError(exc.code or "failed", exc.message) from None
        return {"ok": True, "model": self.cfg.get("model") or "local",
                "ms": int((time.time() - started) * 1000),
                "reply": "engine ready" if result.get("ok") else "engine unavailable",
                "base_url": "", "at": int(time.time()), "local": True}

    def stream_chat(self, messages: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
        """One chat turn from the local engine, as own-model SSE events.

        The engine streams the reply through the service, so the deltas are
        forwarded as-is; reasoning and tool calls do not exist offline, which
        the engine's own system prompt already tells the model.
        """
        import queue
        import threading

        model_id = str(self.cfg.get("model") or "").strip()
        if not model_id:
            raise OwnAPIError("no_model",
                              "Choose a local model first: none is loaded.")
        # The engine's chat schema takes {role, text}; build_messages() speaks
        # the OpenAI shape, so the transcript is converted on the way in.
        engine_messages = [{"role": str(m.get("role") or "user"),
                            "text": str(m.get("text") if "text" in m
                                        else m.get("content") or "")}
                           for m in messages if m.get("role") in ("user", "assistant")]
        if not engine_messages or engine_messages[-1]["role"] != "user":
            raise OwnAPIError("bad_request",
                              "The local engine needs the newest message to be yours.")
        try:
            client = _local_engine(app_version())
            client.start()
        except local_engine.LocalEngineError as exc:
            raise OwnAPIError(exc.code or "failed", exc.message) from None
        request_id = f"own-{int(time.time() * 1000)}-{id(messages) % 100000}"
        events: "queue.Queue[dict[str, Any]]" = queue.Queue()
        result: dict[str, Any] = {}

        def run_turn() -> None:
            try:
                result.update(client.chat(
                    {"requestId": request_id, "modelId": model_id, "messages": engine_messages},
                    on_text=lambda text: events.put({"kind": "delta", "text": text}),
                ))
            except local_engine.LocalEngineError as exc:
                result.update({"error": {"code": exc.code, "message": exc.message}})
            except Exception as exc:
                result.update({"error": {"code": "failed", "message": redact(str(exc))}})
            events.put({"kind": "finish"})

        threading.Thread(target=run_turn, name="local-engine-turn", daemon=True).start()
        answer = ""
        finished = False
        # The engine's own deadline for a turn is ~2 minutes; keep a little
        # more than that so the UI outlives the engine, not the reverse.
        deadline = time.monotonic() + max(READ_TIMEOUT, 180.0)
        while not finished:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OwnAPIError("timeout",
                                  "The local model did not finish the turn.", retry=True)
            try:
                event = events.get(timeout=min(1.0, remaining))
            except queue.Empty:
                if result.get("status") == "error":
                    break
                continue
            if event.get("kind") == "finish":
                finished = True
                break
            if event.get("kind") == "delta":
                answer += str(event.get("text") or "")
                yield {"kind": "delta", "text": event.get("text")}
        # The engine reports a failed turn inside its result (status: error),
        # not as a transport error: check it before the empty-answer guard.
        if result.get("status") == "error":
            code = str(result.get("code") or "failed")
            message = str(result.get("message") or "") or {
                "engine-unavailable":
                    "The local engine is not ready: the model helper is not on this "
                    "computer yet. Install a model in Config to download it.",
                "not-installed": "The local model is not installed. Install it in Config.",
                "busy": "The local model is busy with another turn. Wait a moment.",
                "crashed": "The local model stopped unexpectedly. Try the turn again.",
                "too-long": "The local model answered with nothing: the request was too long.",
            }.get(code, "The local engine failed.")
            raise OwnAPIError(code, message,
                              retry=code in ("busy", "engine-unavailable", "crashed",
                                             "failed", "not-installed"))
        if "error" in result:
            code = str(result["error"].get("code") or "failed")
            raise OwnAPIError(code, result["error"].get("message")
                              or "The local engine failed.",
                              retry=code in ("busy", "engine-unavailable", "crashed",
                                             "failed", "not-installed"))
        if not answer:
            raise OwnAPIError("empty",
                              "The local model answered with nothing. That usually means "
                              "the model refused or ran out of tokens.")
        yield {"kind": "done", "text": answer, "finish_reason": "stop", "chars": len(answer)}


def _safe_text(response: Any) -> str:
    try:
        return response.text or ""
    except Exception:
        return ""


def _close(response: Any) -> None:
    try:
        response.close()
    except Exception:
        pass


def stream_turn(history: list[dict[str, Any]], message: str,
                cfg: Optional[dict[str, Any]] = None,
                client: Optional[OwnAPIClient] = None) -> Iterator[dict[str, Any]]:
    """Convenience wrapper: transcript + new message → streamed events."""
    cfg = effective(cfg if cfg is not None else load())
    messages = build_messages(history, cfg.get("system_prompt") or "")
    messages.append({"role": "user", "content": str(message or "")})
    active = client if client is not None else OwnAPIClient(cfg)
    yield from active.stream_chat(messages)
