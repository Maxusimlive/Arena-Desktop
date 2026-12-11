"""Google AI mode over plain HTTP — no browser window, no DOM scraping.

Google's AI mode page is not a chat widget: the document that comes back for
``/search?...&udm=50`` is only a shell, and the answer itself is fetched by the
page from ``/async/folwr``. This module does the same two requests itself:

1. ``GET /search?q=<query>&udm=50&hl=<hl>`` — the shell. It carries the
   per-page tokens the page would use (``data-srtst``, ``data-garc``,
   ``data-lro-token``, ``data-lro-signature``, ``data-ei``,
   ``data-xsrf-folwr-token``).
2. ``GET /async/folwr?<those tokens>&q=<query>`` — the rendered answer.

The answer arrives as HTML fragments, so it is converted back to markdown
(headings, paragraphs, lists, tables) and the sources are pulled out of the
same payload. Nothing is invented: if Google returns no answer, the caller
gets an error and says so.

Cookies are the person's own Google session (``SID``, ``SSID``,
``__Secure-1PSID``, …). Google answers only when the session is valid; without
it the module reports ``signed_out`` instead of pretending.
"""
from __future__ import annotations

import base64
import hashlib
import html as _html
import json
import logging
import os
import re
import time
import urllib.parse
from html.parser import HTMLParser
from typing import Dict, List, Optional, Tuple

LOG = logging.getLogger("arena.google.http")

SEARCH_URL = "https://www.google.com/search"
FOLWR_URL = "https://www.google.com/async/folwr"
FOLIF_URL = "https://www.google.com/async/folif"

# A picture goes to AI mode through Google's Lens front end, not through the
# search URL. Captured from a real AI mode turn with an image attached
# (www.google.com HAR, 2026-11-30 11:24:09-11:24:17):
#   GET  lensfrontend-pa.clients6.google.com/v1/gsessionid   → sessionId + routing
#   POST lensfrontend-pa.clients6.google.com/v1/crupload     → vsrid + gwsSessionId
#   GET  www.google.com/async/folif?...&q=<text>&vsrid=...&gsessionid=...&vit=img
# and Google then answered about the picture itself, so this is the channel.
LENS_ORIGIN = "https://lensfrontend-pa.clients6.google.com"
LENS_SESSION_URL = LENS_ORIGIN + "/v1/gsessionid"
LENS_UPLOAD_URL = LENS_ORIGIN + "/v1/crupload"
LENS_API_KEY = "AIzaSyBwQcjgmXUAsw5r4FZXO5t8_EZ_aUm_TGE"
GOOGLE_ORIGIN = "https://www.google.com"
IMAGE_VED = "1t:244952"          # the ved AI mode sends with an image query
MAX_IMAGE_BYTES = 20 * 1024 * 1024
THREADS_URL = "https://www.google.com/httpservice/web/AimThreadsService/ListThreads"
HOME_URL = "https://www.google.com/"

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
BASE_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}
DOC_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,image/apng,*/*;q=0.8",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}
ASYNC_HEADERS = {
    "Accept": "*/*",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}

# Cookie names that mean "this is a real signed-in Google session".
AUTH_COOKIES = ("SID", "SSID", "__Secure-1PSID", "__Secure-3PSID",
                "HSID", "APISID", "SAPISID")
DEFAULT_TIMEOUT = 45.0
MAX_QUERY = 24000          # Google answers long questions, but the URL is a URL.


class GoogleHTTPError(RuntimeError):
    """A turn that could not be completed, with a code the UI can explain."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------
# cookies
# --------------------------------------------------------------------------
def cookie_pairs(raw: str) -> List[Tuple[str, str]]:
    """``name=value; name2=value2`` → pairs, ignoring anything malformed."""
    out: List[Tuple[str, str]] = []
    for chunk in str(raw or "").split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        name, value = chunk.split("=", 1)
        name = name.strip()
        if not name or " " in name:
            continue
        out.append((name, value.strip()))
    return out


def has_auth_cookie(raw: str) -> bool:
    return any(name in AUTH_COOKIES for name, _ in cookie_pairs(raw))


def _clean_cookie_header(raw: str) -> str:
    """Keep only the pairs, so a pasted header never carries stray text."""
    return "; ".join(f"{k}={v}" for k, v in cookie_pairs(raw))


# --------------------------------------------------------------------------
# the Lens upload: a hand-rolled protobuf (no dependency in the frozen build)
# --------------------------------------------------------------------------
def _read_varint(blob: bytes, index: int) -> Tuple[int, int]:
    result = 0
    shift = 0
    while True:
        byte = blob[index]
        index += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, index
        shift += 7


def _pb_varint(value: int) -> bytes:
    value = int(value)
    if value < 0:
        value += 1 << 64
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | 0x80 if value else byte)
        if not value:
            return bytes(out)


def _pb_field_varint(field: int, value: int) -> bytes:
    return _pb_varint((field << 3) | 0) + _pb_varint(value)


def _pb_field_bytes(field: int, payload: bytes) -> bytes:
    return _pb_varint((field << 3) | 2) + _pb_varint(len(payload)) + bytes(payload)


def _pb_field_str(field: int, text: str) -> bytes:
    return _pb_field_bytes(field, str(text if text is not None else "").encode("utf-8"))


def _pb_fields(payload: bytes):
    """Yield ``(field, wire_type, value)`` for one level of a protobuf message."""
    index = 0
    total = len(payload)
    while index < total:
        try:
            tag, index = _read_varint(payload, index)
        except IndexError:
            return
        field, wire = tag >> 3, tag & 7
        if field == 0:
            return
        try:
            if wire == 0:
                value, index = _read_varint(payload, index)
            elif wire == 2:
                length, index = _read_varint(payload, index)
                value = payload[index:index + length]
                index += length
            elif wire == 5:
                value = payload[index:index + 4]
                index += 4
            elif wire == 1:
                value = payload[index:index + 8]
                index += 8
            else:
                return
        except IndexError:
            return
        yield field, wire, value


def _pb_read(payload: bytes, *path: int):
    """First value at a nested field path (``2, 7, 1`` → field 2 → 7 → 1).

    A varint comes back as ``int``, a length-delimited field as ``bytes``.
    """
    current = bytes(payload or b"")
    for field in path:
        found = None
        for candidate, _wire, value in _pb_fields(current):
            if candidate == field:
                found = value
                break
        if found is None or not isinstance(found, bytes):
            return found
        current = found
    return current


def _pb_text(payload: bytes, *path: int) -> str:
    value = _pb_read(payload, *path)
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return ""
    return ""


def sapisid_authorization(cookie: str, origin: str = GOOGLE_ORIGIN,
                          ts: Optional[int] = None) -> str:
    """The ``Authorization`` header Google's own front end sends to Lens.

    Three labels, one digest: all of ``SAPISIDHASH``, ``SAPISID1PHASH`` and
    ``SAPISID3PHASH`` carry ``<unix seconds>_<sha1(seconds SP SAPISID SP
    origin)>`` over the same ``SAPISID`` cookie — checked token for token
    against the capture of 2026-11-30.
    """
    secret = dict(cookie_pairs(cookie)).get("SAPISID") or ""
    if not secret:
        raise GoogleHTTPError(
            "no_sapisid",
            "The saved Google cookies have no SAPISID value, so a picture cannot be "
            "signed for upload. Copy the whole Cookie request header again "
            "(DevTools → Network → any google.com request → Request Headers → Cookie).")
    stamp = int(ts if ts is not None else time.time())
    digest = hashlib.sha1(f"{stamp} {secret} {origin}".encode("utf-8")).hexdigest()
    token = f"{stamp}_{digest}"
    return f"SAPISIDHASH {token} SAPISID1PHASH {token} SAPISID3PHASH {token}"


def image_mime(data: bytes, declared: str = "") -> str:
    """The mime Google should be told about, read from the bytes themselves."""
    blob = bytes(data or b"")[:12]
    if blob[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if blob[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if blob[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return "image/webp"
    if blob[:2] == b"BM":
        return "image/bmp"
    if blob[:4] == b"\x00\x00\x01\x00":
        return "image/x-icon"
    if blob[:4] == b"\x00\x00\x00" and blob[4:8] not in (b"",):
        return "image/avif" if b"ftypavif" in bytes(data or b"")[:16] else ""
    media = str(declared or "").split(";", 1)[0].strip().lower()
    return media if media.startswith("image/") else ""


# Whole-hour offsets get a real city zone (that is what a browser reports);
# anything else falls back to the IANA Etc/GMT names, whose signs are inverted.
_OFFSET_ZONES = {
    -8: "America/Los_Angeles", -7: "America/Denver", -6: "America/Chicago",
    -5: "America/New_York", -4: "America/Halifax", -3: "America/Sao_Paulo",
    0: "Europe/London", 1: "Europe/Paris", 2: "Europe/Berlin",
    3: "Europe/Moscow", 4: "Asia/Baku", 5: "Asia/Tashkent",
    6: "Asia/Almaty", 7: "Asia/Bangkok", 8: "Asia/Shanghai",
    9: "Asia/Tokyo", 10: "Australia/Sydney", 12: "Pacific/Auckland",
}


def _iana_timezone() -> str:
    """An IANA zone name for the local offset (UTC+3 → ``Europe/Moscow``)."""
    try:
        seconds = -(time.altzone if time.daylight else time.timezone)
    except Exception:  # pragma: no cover - platform oddity
        seconds = 0
    hours = int(round(seconds / 3600.0))
    if hours in _OFFSET_ZONES:
        return _OFFSET_ZONES[hours]
    if hours == 0:
        return "Etc/UTC"
    return f"Etc/GMT{-hours:+d}"


_LOCALES = {"ru": ("ru-RU", "RU"), "en": ("en-US", "US"), "uk": ("uk-UA", "UA"),
            "de": ("de-DE", "DE"), "fr": ("fr-FR", "FR"), "es": ("es-ES", "ES"),
            "pt": ("pt-BR", "BR"), "pl": ("pl-PL", "PL"), "tr": ("tr-TR", "TR"),
            "kk": ("kk-KZ", "KZ"), "be": ("be-BY", "BY")}


def locale_pair(hl: str) -> Tuple[str, str]:
    language = str(hl or "ru").split("-", 1)[0].split("_", 1)[0].strip().lower()
    if language in _LOCALES:
        return _LOCALES[language]
    if len(language) == 2:
        return f"{language}-{language.upper()}", language.upper()
    return "ru-RU", "RU"


def build_upload_meta(routing: Optional[dict], mime: str, *, hl: str = "ru",
                      timezone: Optional[str] = None,
                      request_id: Optional[int] = None,
                      nonce: Optional[bytes] = None,
                      ts_micros: Optional[int] = None) -> bytes:
    """The upload descriptor: routing echo, random ids, timestamp, mime.

    This exact message is what AI mode then quotes back as the ``vsrid`` of the
    query (``base64url(meta)`` — verified byte for byte against the capture),
    so it is built once and used for both the upload and the question.
    """
    routing = routing or {}
    lro = routing.get("multimodalUnderstandingLroToken") or {}
    backend = lro.get("backend") or {}
    cache = routing.get("cacheOptions") or {}
    route = (_pb_field_str(4, routing.get("cell"))
             + _pb_field_varint(5, int(routing.get("task") or 0))
             + _pb_field_bytes(8, _pb_field_str(1, lro.get("id"))
                               + _pb_field_bytes(2, _pb_field_str(1, backend.get("bnsAddress"))))
             + _pb_field_bytes(11, _pb_field_str(1, cache.get("cacheServerCell"))))
    return (_pb_field_varint(1, request_id if request_id is not None
                             else int.from_bytes(os.urandom(8), "big"))
            + _pb_field_varint(2, 1)
            + _pb_field_varint(3, 1)
            + _pb_field_bytes(4, nonce if nonce is not None else os.urandom(16))
            + _pb_field_bytes(6, route)
            + _pb_field_varint(7, ts_micros if ts_micros is not None
                               else int(time.time() * 1000000))
            + _pb_field_varint(10, 0)
            + _pb_field_str(13, mime))


def vsrid_from_meta(meta: bytes) -> str:
    """``vsrid`` as AI mode spells it: unpadded base64url of the descriptor."""
    return base64.urlsafe_b64encode(bytes(meta or b"")).decode("ascii").rstrip("=")


def build_crupload_request(routing: Optional[dict], image: bytes, mime: str, *,
                           hl: str = "ru", meta: Optional[bytes] = None,
                           timezone: Optional[str] = None,
                           request_id: Optional[int] = None,
                           nonce: Optional[bytes] = None,
                           ts_micros: Optional[int] = None) -> bytes:
    """The ``application/x-protobuf`` body of ``POST /v1/crupload``.

    Field for field the request the browser sent in the capture: the upload
    descriptor, the locale triple, then the picture itself.
    """
    if meta is None:
        meta = build_upload_meta(routing, mime, hl=hl, timezone=timezone,
                                 request_id=request_id, nonce=nonce,
                                 ts_micros=ts_micros)
    locale, country = locale_pair(hl)
    client = (_pb_field_varint(1, 3) + _pb_field_varint(2, 38)
              + _pb_field_bytes(4, _pb_field_str(1, locale) + _pb_field_str(2, country)
                                + _pb_field_str(3, timezone or _iana_timezone())))
    media = (_pb_field_bytes(1, _pb_field_bytes(1, image))
             + _pb_field_bytes(3, _pb_field_bytes(6, _pb_field_varint(1, 1))))
    inner = (_pb_field_bytes(1, _pb_field_bytes(3, meta) + _pb_field_bytes(4, client))
             + _pb_field_bytes(3, media)
             + _pb_field_str(4, ""))
    return _pb_field_bytes(1, inner)


def parse_crupload_response(body) -> Dict[str, str]:
    """``vsrid`` and the session id AI mode quotes back, out of the reply.

    The reply is base64 because the request asks for
    ``X-Goog-Encode-Response-If-Executable: base64``; a raw protobuf answer is
    accepted too, so either transport keeps working.
    """
    text = body if isinstance(body, str) else bytes(body or b"").decode("ascii", "replace")
    candidates = []
    stripped = text.strip()
    if stripped:
        try:
            candidates.append(base64.b64decode(stripped, validate=False))
        except Exception:
            pass
    if isinstance(body, bytes):
        candidates.append(body)
    for blob in candidates:
        session = _pb_text(blob, 2, 7, 2)
        if session:
            # Field 2.7.2 is the session id AI mode quotes back on /async/folif
            # (it is *not* the gwsSessionId of the first reply); 2.7.1 is the
            # storage reference Google keeps for itself.
            return {"gsessionid": session,
                    "blobref": _pb_text(blob, 2, 7, 1),
                    "cell": _pb_text(blob, 2, 7, 6, 4)}
    return {}


# --------------------------------------------------------------------------
# a small, tolerant HTML tree (stdlib only: the frozen build has no lxml)
# --------------------------------------------------------------------------
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
         "meta", "param", "source", "track", "wbr"}


class _Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: Optional[Dict[str, str]] = None, parent=None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children: List[object] = []
        self.parent = parent

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<_Node {self.tag} {len(self.children)}>"

    @property
    def classes(self) -> set:
        return set((self.attrs.get("class") or "").split())


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("#document")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, {k: (v or "") for k, v in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in _VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        node = _Node(tag, {k: (v or "") for k, v in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if data:
            self.stack[-1].children.append(data)


def parse_html(text: str) -> _Node:
    builder = _TreeBuilder()
    try:
        builder.feed(text or "")
        builder.close()
    except Exception:  # pragma: no cover - HTMLParser is very forgiving
        LOG.debug("html parse stopped early", exc_info=True)
    return builder.root


def _walk(node: _Node):
    for child in node.children:
        if isinstance(child, _Node):
            yield child
            yield from _walk(child)


def _squash(text: str) -> str:
    return " ".join(str(text or "").replace("\xa0", " ").split())


# --------------------------------------------------------------------------
# HTML fragments → markdown
# --------------------------------------------------------------------------
_INLINE_TAGS = {
    "strong": "**", "b": "**", "mark": "**",
    "em": "_", "i": "_",
    "code": "`", "kbd": "`",
}


def _render_inline(node, bold: bool = False) -> str:
    """Text of a node with Google's inline markup turned into markdown."""
    if isinstance(node, str):
        return node.replace("\xa0", " ")
    if not isinstance(node, _Node):
        return ""
    if node.tag in ("script", "style", "svg", "img", "noscript"):
        return ""
    classes = node.classes
    # A citation chip: <span class="dNwgB"><span>euromed.ru</span><span>+3</span></span>
    if "dNwgB" in classes:
        label = ""
        for sub in node.children:
            if isinstance(sub, _Node) and "QNca8b" in sub.classes:
                label = _squash(_render_inline(sub))
                break
        return f" [{label}]" if label else ""
    if node.tag == "br":
        return "\n"
    marker = _INLINE_TAGS.get(node.tag)
    inner = "".join(_render_inline(child, bold or marker == "**")
                    for child in node.children)
    if marker:
        if not inner.strip():
            return inner
        # Google nests <mark><strong><span>, which would become ****text****.
        if marker == "**":
            return inner if bold else f"**{inner.strip()}**"
        return f"{marker}{inner.strip()}{marker}"
    if node.tag == "a":
        href = str(node.attrs.get("href") or "")
        label = _squash(inner)
        if href.startswith("http") and label:
            return f"[{label}]({href})"
        return inner
    return inner


def _block_text(node: _Node) -> str:
    text = _render_inline(node)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    out: List[str] = []
    for line in lines:
        if line:
            out.append(line)
        elif out and out[-1] != "":
            out.append("")
    return "\n".join(out).strip()


def _list_markdown(node: _Node, ordered: bool = False) -> str:
    lines: List[str] = []
    index = 1
    for child in node.children:
        if not isinstance(child, _Node) or child.tag != "li":
            continue
        text = _block_text(child).replace("\n", " ")
        if not text:
            continue
        bullet = f"{index}." if ordered else "-"
        lines.append(f"{bullet} {text}")
        index += 1
    return "\n".join(lines)


def _table_markdown(node: _Node) -> str:
    rows: List[List[str]] = []
    for tr in _walk(node):
        if tr.tag != "tr":
            continue
        cells = [c for c in tr.children
                 if isinstance(c, _Node) and c.tag in ("td", "th")]
        if not cells:
            continue
        values = [_block_text(c).replace("\n", " ").replace("|", "\\|") for c in cells]
        if any(values):
            rows.append(values)
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(rows[0]) + " |",
           "| " + " | ".join(["---"] * width) + " |"]
    for row in rows[1:]:
        out.append("| " + " | ".join(row) + " |")
    return "\n".join(out)


_ANSWER_HINT = re.compile(r"n6owBd")


def _answer_root(root: _Node) -> Optional[_Node]:
    """The deepest node that still contains every answer block."""
    nodes = [n for n in _walk(root) if _ANSWER_HINT.search(n.attrs.get("class") or "")]
    if not nodes:
        return None
    common = nodes[0]
    for node in nodes[1:]:
        while common is not None and not _contains(common, node):
            common = common.parent
    return common


def _contains(parent: _Node, node: _Node) -> bool:
    cur = node
    while cur is not None:
        if cur is parent:
            return True
        cur = cur.parent
    return False


def answer_markdown(body: str) -> str:
    """Turn the ``/async/folwr`` payload into readable markdown."""
    root = parse_html(body)
    scope = _answer_root(root) or root
    blocks: List[str] = []
    heading_ids = set()

    def add(text: str):
        text = (text or "").strip()
        if text:
            blocks.append(text)

    def visit(node: _Node):
        for child in node.children:
            if isinstance(child, str):
                continue
            classes = child.classes
            if child.tag in ("script", "style"):
                continue
            if "IQTBxd" in classes:      # sources card: everything after it is chrome
                return
            role = child.attrs.get("role")
            if child.tag == "div" and role == "heading":
                level = child.attrs.get("aria-level") or "3"
                try:
                    # Google numbers the answer's own title as level 2, so the
                    # section headings it gives us are one step deeper than
                    # they read in a chat message.
                    level_n = max(2, min(6, int(level) - 1))
                except ValueError:
                    level_n = 2
                text = _block_text(child)
                if text:
                    heading_ids.add(id(child))
                    blocks.append("#" * level_n + " " + text.replace("\n", " "))
                continue
            if "n6owBd" in classes:
                add(_block_text(child))
                continue
            if child.tag in ("ul", "ol"):
                text = _list_markdown(child, ordered=child.tag == "ol")
                add(text)
                continue
            if child.tag == "table":
                add(_table_markdown(child))
                continue
            if "AHmQrc" in classes:
                text = _block_text(child)
                if text:
                    add("*" + text.replace("\n", " ") + "*")
                continue
            visit(child)

    visit(scope)
    text = "\n\n".join(blocks)
    text = re.sub(r"\n{3,}", "\n\n", text)
    # Google bolds the trailing period as its own <strong>, which would leave
    # "**term**" + "**.**" glued together as ****.
    while "****" in text:
        text = text.replace("****", "")
    return text.strip()


_SOURCE_RE = re.compile(
    r'\["((?:[^"\\]|\\.){2,300})",null,"[^"]*",'
    r'"(https?://[^"]+)",\["([^"]*)"\],'
    r'"((?:[^"\\]|\\.){2,600})"')


def _json_unescape(text: str) -> str:
    try:
        return json.loads('"' + text + '"')
    except Exception:
        return text.replace('\\"', '"').replace("\\\\", "\\")


def answer_sources(body: str, limit: int = 24) -> List[dict]:
    """Titles + URLs of the pages Google used, in the order Google lists them."""
    plain = _html.unescape(body or "")
    out: List[dict] = []
    seen = set()
    for match in _SOURCE_RE.finditer(plain):
        title, domain, label, url = match.groups()
        url = _json_unescape(url)
        if not url.startswith("http"):
            continue
        if "gstatic.com" in domain or "googleusercontent.com" in domain:
            continue
        key = url.split("#")[0]
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "title": _squash(_json_unescape(title))[:200],
            "domain": _squash(label or domain)[:80],
            "url": url[:600],
        })
        if len(out) >= limit:
            break
    return out


def html_unescape_text(body: str) -> str:
    return _html.unescape(body or "")


# --------------------------------------------------------------------------
# tokens
# --------------------------------------------------------------------------
_SORRY_MARKERS = (
    "/sorry/",
    "unusual traffic",
    "подозрительный трафик",
    "необычный трафик",
    "g-recaptcha",
    "recaptcha/api2",
)


# Google's own refusal when the "query" is an instruction rather than a
# question: it prints this instead of an answer.
_DECLINE_MARKERS = (
    "не удается дать ответ",
    "не удаётся дать ответ",
    "попробуйте спросить что-нибудь другое",
    "wasn't able to answer",
    "was not able to answer",
    "try asking something else",
    "isn't able to answer",
)


def _declined_page(body: str) -> bool:
    """Did Google answer with "I cannot answer that query" instead of content?"""
    low = (body or "").lower()
    return any(marker in low for marker in _DECLINE_MARKERS)


def _sorry_page(html: str) -> bool:
    """Google's 'I think you are a robot' page, in any language we have seen."""
    low = (html or "").lower()
    return any(marker in low for marker in _SORRY_MARKERS)


def _attr(html: str, name: str) -> Optional[str]:
    match = re.search(r'%s="([^"]+)"' % re.escape(name), html)
    return match.group(1) if match else None


def _first_group(pattern: str, text: str) -> Optional[str]:
    match = re.search(pattern, text or "")
    return match.group(1) if match else None


def page_tokens(html: str) -> Dict[str, Optional[str]]:
    """Everything ``/async/folwr`` needs, taken from the search page itself."""
    plain = _html.unescape(html or "")
    return {
        "ei": _attr(plain, "data-ei"),
        "garc": _attr(plain, "data-garc"),
        "mlro": _attr(plain, "data-lro-token"),
        "mlros": _attr(plain, "data-lro-signature"),
        "srtst": _attr(plain, "data-srtst"),
        "xsrf": _attr(plain, "data-xsrf-folwr-token"),
        # The image query (/async/folif) quotes three more page tokens. They
        # are optional: folif_params drops whatever the page did not carry.
        "mstk": _attr(plain, "data-mstk") or _first_group(r"mstk=(AUtExf[A-Za-z0-9_\-]{40,})", plain),
        "sca_esv": _first_group(r"sca_esv=([0-9a-f]{8,32})", plain),
        "elrc": _attr(plain, "data-elrc") or _first_group(r"elrc=([A-Za-z0-9_\-]{20,})", plain),
    }


def folwr_params(query: str, tokens: Dict[str, Optional[str]], hl: str) -> Dict[str, str]:
    params = {
        "srtst": tokens.get("srtst") or "",
        "garc": tokens.get("garc") or "",
        "mlro": tokens.get("mlro") or "",
        "mlros": tokens.get("mlros") or "",
        "ei": tokens.get("ei") or "",
        "q": query,
        "yv": "3",
        "hl": hl,
        "udm": "50",
        "stkp": "0",
        "cs": "0",
        "async": "_fmt:adl,_xsrf:" + (tokens.get("xsrf") or ""),
    }
    return {k: v for k, v in params.items() if v}


def folif_params(query: str, tokens: Dict[str, Optional[str]], hl: str,
                 image: Dict[str, str]) -> Dict[str, str]:
    """``/async/folif`` — the AI mode query that carries a picture.

    Parameter set from the capture: the page tokens, the question, and the
    three image fields (``vsrid``, ``gsessionid``, ``vit=img``).
    """
    image = image or {}
    params = {
        "srtst": tokens.get("srtst") or "",
        "ei": tokens.get("ei") or "",
        "q": query,
        "yv": "3",
        "hl": hl,
        "udm": "50",
        "aep": "1",
        "cs": "1",
        "lns_mode": "cvst",
        "sca_esv": tokens.get("sca_esv") or "",
        "stkp": "0",
        "csuir": "0",
        "elrc": tokens.get("elrc") or "",
        "mstk": tokens.get("mstk") or "",
        "ved": IMAGE_VED,
        "vsrid": image.get("vsrid") or "",
        "gsessionid": image.get("gsessionid") or "",
        "vit": "img",
        "async": "_fmt:adl,_xsrf:" + (tokens.get("xsrf") or ""),
    }
    return {k: v for k, v in params.items() if v}


# The answer Google prints when the quoted blob is gone or belongs to another
# session (field log of 2026-11-30 11:52, both languages it was seen in).
IMAGE_REF_MARKERS = (
    "uploaded file expired",
    "don't have access to it",
    "dont have access to it",
    "do not have access to it",
    "истёк срок действия загруженного файла",
    "срок действия загруженного файла истёк",
    "нет доступа к загруженному файлу",
)


def image_ref_expired(text: str) -> bool:
    low = str(text or "").lower()
    return any(marker in low for marker in IMAGE_REF_MARKERS)


def image_query_url(query: str, hl: str, image: Dict[str, str]) -> str:
    """A search URL that opens the same image turn in a real browser window.

    Used when HTTPS is rate-limited: the window renders AI mode itself, and
    these three parameters are what makes it an image question.
    """
    image = image or {}
    params = {"q": query, "udm": "50", "hl": hl or "ru"}
    if image.get("vsrid"):
        params["vsrid"] = image["vsrid"]
    if image.get("gsessionid"):
        params["gsessionid"] = image["gsessionid"]
        params["vit"] = "img"
    return SEARCH_URL + "?" + urllib.parse.urlencode(params)


# --------------------------------------------------------------------------
# client
# --------------------------------------------------------------------------
_ACCOUNT_PREFIX = re.compile(
    r"^\s*(?:Google Account|Аккаунт Google|Google-аккаунт|Cuenta de Google)\s*:?", re.I)


def _account_label(body: str) -> dict:
    """Email and name out of the account button Google prints in the header."""
    label = ""
    for pattern in (r'aria-label="([^"]{2,160})"[^>]{0,400}?SignOutOptions',
                    r'SignOutOptions[^>]{0,400}?aria-label="([^"]{2,160})"'):
        match = re.search(pattern, body)
        if match:
            label = _html.unescape(match.group(1))
            break
    if not label:
        return {}
    label = _squash(label)
    email = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", label)
    out = {"email": email.group(0) if email else ""}
    name = label.replace(email.group(0), "") if email else label
    name = _ACCOUNT_PREFIX.sub("", name)
    name = re.sub(r"[()]", " ", name)
    out["name"] = _squash(name)[:80]
    return out


class GoogleHTTP:
    """One Google AI mode turn per :meth:`ask`, straight over HTTPS."""

    def __init__(self, cookie: str, *, hl: str = "ru", timeout: float = DEFAULT_TIMEOUT,
                 session=None, js_mode: Optional[str] = None, cookie_refresher=None):
        self.cookie = _clean_cookie_header(cookie)
        if not self.cookie:
            raise GoogleHTTPError("no_cookie", "No Google cookies are saved.")
        if not has_auth_cookie(self.cookie):
            raise GoogleHTTPError(
                "no_auth_cookie",
                "These cookies carry no Google session (SID, SSID, __Secure-1PSID). "
                "Copy the whole Cookie request header from DevTools -> Network.")
        self.hl = (hl or "ru").strip() or "ru"
        self.timeout = float(timeout or DEFAULT_TIMEOUT)
        self.session = session or self._new_session()
        self.js_mode = (js_mode or os.environ.get("ARENA_GOOGLE_JS_MODE") or "local_js").strip().lower()
        self.cookie_refresher = cookie_refresher

    # -- plumbing --------------------------------------------------------
    def _new_session(self):
        import requests  # imported lazily so tests can inject their own session
        session = requests.Session()
        session.headers.update(BASE_HEADERS)
        return session

    def _get(self, url: str, *, params=None, headers=None, allow_redirects=True):
        merged = dict(BASE_HEADERS)
        merged["Cookie"] = self.cookie
        merged.update(headers or {})
        try:
            response = self.session.get(url, params=params, headers=merged,
                                        timeout=self.timeout,
                                        allow_redirects=allow_redirects)
        except Exception as exc:  # network problems are reported, never hidden
            raise GoogleHTTPError("network", f"Google did not answer: {type(exc).__name__}: {exc}")
        return response

    def _post(self, url: str, *, params=None, headers=None, data=None):
        merged = dict(BASE_HEADERS)
        merged["Cookie"] = self.cookie
        merged.update(headers or {})
        try:
            response = self.session.post(url, params=params, headers=merged, data=data,
                                         timeout=self.timeout)
        except Exception as exc:
            raise GoogleHTTPError("network", f"Google did not answer: {type(exc).__name__}: {exc}")
        return response

    def _lens_headers(self, content_type: str = "") -> Dict[str, str]:
        """Headers of a browser call to the Lens front end (same-origin: google.com)."""
        headers = dict(ASYNC_HEADERS)
        headers.update({
            "Accept": "*/*",
            "Origin": GOOGLE_ORIGIN,
            "Referer": GOOGLE_ORIGIN + "/",
            "Sec-Fetch-Site": "same-site",
            "X-Goog-Api-Key": LENS_API_KEY,
            "X-Goog-AuthUser": "0",
            "X-Goog-Encode-Response-If-Executable": "base64",
            "Authorization": sapisid_authorization(self.cookie),
        })
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def upload_image(self, image: bytes, mime: str = "") -> dict:
        """Put a picture where AI mode can see it.

        ``GET /v1/gsessionid`` → routing, ``POST /v1/crupload`` → the session
        id the query quotes back, and the ``vsrid`` is the base64url of the
        descriptor we built for the upload (all three verified against the
        capture). Returns ``{"vsrid", "gsessionid", "mime", "bytes"}``.
        """
        blob = bytes(image or b"")
        if not blob:
            raise GoogleHTTPError("empty_image", "The picture is empty.")
        if len(blob) > MAX_IMAGE_BYTES:
            raise GoogleHTTPError(
                "image_too_big",
                f"The picture is {len(blob) // (1024 * 1024)} MB; Google AI mode takes "
                f"up to {MAX_IMAGE_BYTES // (1024 * 1024)} MB per image.")
        media = image_mime(blob, mime)
        if not media:
            raise GoogleHTTPError(
                "not_an_image",
                "That file is not a picture Google AI mode can read (jpeg, png, gif, "
                "webp, bmp). Send it to an Arena mode instead.")
        started = time.time()
        reply = self._get(LENS_SESSION_URL, headers=self._lens_headers())
        if reply.status_code != 200:
            raise GoogleHTTPError(
                "lens_session_http_%d" % reply.status_code,
                f"Google's upload service answered HTTP {reply.status_code} when asked "
                "for an upload session.")
        try:
            info = reply.json()
        except ValueError:
            raise GoogleHTTPError(
                "lens_session",
                "Google's upload service did not return a session (the cookies may be "
                "signed out for lensfrontend-pa.clients6.google.com).")
        session_id = str(info.get("sessionId") or "")
        routing = info.get("routingInfo") or {}
        if not session_id:
            raise GoogleHTTPError("lens_session", "Google's upload service returned no session id.")
        meta = build_upload_meta(routing, media, hl=self.hl)
        body = build_crupload_request(routing, blob, media, hl=self.hl, meta=meta)
        upload = self._post(LENS_UPLOAD_URL, params={"gsessionid": session_id},
                            headers=self._lens_headers("application/x-protobuf"), data=body)
        if upload.status_code != 200:
            raise GoogleHTTPError(
                "upload_http_%d" % upload.status_code,
                f"Google refused the picture upload with HTTP {upload.status_code}"
                + (f": {(upload.text or '')[:160]}" if upload.status_code >= 400 else "."))
        parsed = parse_crupload_response(upload.text if upload.text else upload.content)
        query_session = parsed.get("gsessionid") or str(info.get("gwsSessionId") or "")
        if not query_session:
            raise GoogleHTTPError(
                "upload_no_session",
                "Google accepted the upload but returned no session for the question, "
                "so the picture cannot be attached to it.")
        result = {"vsrid": vsrid_from_meta(meta), "gsessionid": query_session,
                  "mime": media, "bytes": len(blob),
                  "elapsed": round(time.time() - started, 1)}
        LOG.info("google image uploaded: %s bytes as %s in %ss",
                 result["bytes"], result["mime"], result["elapsed"])
        return result

    # -- public ----------------------------------------------------------
    def account(self) -> dict:
        """Who is signed in, according to Google itself (no window needed)."""
        response = self._get(HOME_URL, headers=DOC_HEADERS)
        body = response.text or ""
        signed_in = "SignOutOptions" in body
        # Only Google itself may say "signed out": its signed-out home carries
        # the ServiceLogin link, and a refused session answers 401/403. Every
        # other page without SignOutOptions — a rate-limit interstitial, a
        # consent wall, a redirect — is *no answer*, not a verdict: marking it
        # inconclusive lets the caller fall back to the session it holds.
        disproved = (response.status_code in (401, 403)
                     or "ServiceLogin" in body)
        info = {"signed_in": signed_in, "email": "", "name": "", "source": "http",
                "status": response.status_code,
                "inconclusive": bool(not signed_in and not disproved)}
        if signed_in:
            info.update(_account_label(body))
        return info

    def _solve_js_interstitial(self, html: str, url: str) -> bool:
        import shutil
        import subprocess
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html or "", flags=re.S | re.I)
        js_code = "\n".join(s for s in scripts if any(k in s for k in ("cookie", "sg_", "location", "btoa", "atob")))
        if not js_code.strip():
            return False
        harness = (
            "const cookies = [];\n"
            "const doc = { get cookie() { return cookies.join('; '); }, "
            "set cookie(v) { const pair = String(v).split(';')[0].trim(); if (pair) cookies.push(pair); } };\n"
            f"const win = {{ location: {{ href: {json.dumps(url)}, reload() {{}}, replace(u) {{ this.href = u; }}, assign(u) {{ this.href = u; }} }}, "
            f"document: doc, navigator: {{ userAgent: {json.dumps(USER_AGENT)}, language: 'ru-RU', languages: ['ru-RU', 'ru', 'en'] }}, "
            "setTimeout: (fn) => { try { if (typeof fn === 'function') fn(); } catch (e) {} return 1; }, clearTimeout: () => {} };\n"
            "globalThis.window = win; globalThis.document = doc; globalThis.location = win.location; globalThis.navigator = win.navigator; globalThis.self = win;\n"
            f"try {{\n{js_code}\n}} catch (e) {{}}\n"
            "console.log('COOKIES_OUT:' + JSON.stringify(cookies));\n"
        )
        node = shutil.which("node")
        if node:
            try:
                from arena.tools.mcp import _no_window_kwargs
                kw = _no_window_kwargs()
            except Exception:
                kw = {}
            try:
                res = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=8, **kw)
                for line in (res.stdout or "").splitlines():
                    if line.startswith("COOKIES_OUT:"):
                        new_pairs = json.loads(line.split(":", 1)[1])
                        if new_pairs:
                            self.cookie = _clean_cookie_header(self.cookie + "; " + "; ".join(new_pairs))
                            return True
            except Exception as exc:
                LOG.debug("local_js node solver failed: %s", exc)
        try:
            import quickjs
            ctx = quickjs.Context()
            ctx.eval(harness.replace("console.log('COOKIES_OUT:' + JSON.stringify(cookies));", "var _out = JSON.stringify(cookies);"))
            new_pairs = json.loads(ctx.eval("_out"))
            if new_pairs:
                self.cookie = _clean_cookie_header(self.cookie + "; " + "; ".join(new_pairs))
                return True
        except Exception:
            pass
        return False

    def ask(self, query: str, image: Optional[dict] = None,
            mtid: Optional[str] = None, resume: Optional[dict] = None) -> dict:
        """One AI mode answer: ``{"text", "sources", "chars", "elapsed"}``.

        With ``image`` (as returned by :meth:`upload_image`) the question goes
        to ``/async/folif`` and carries the picture; without it, to
        ``/async/folwr`` exactly as before.
        """
        query = _squash(query)
        if not query:
            raise GoogleHTTPError("empty", "The message is empty.")
        if len(query) > MAX_QUERY:
            query = query[:MAX_QUERY].rsplit(" ", 1)[0]
        started = time.time()
        page_params = {"q": query, "udm": "50", "hl": self.hl}
        if mtid:
            # Follow-up inside an existing AI-mode thread: the mtid pins the
            # tokens below to that thread, so Google continues it instead of
            # opening a fresh one per question (v6.2.1).
            page_params["mtid"] = mtid
        page = self._get(SEARCH_URL, params=page_params, headers=DOC_HEADERS)
        if page.status_code != 200:
            raise GoogleHTTPError("http_" + str(page.status_code),
                                  f"Google answered with HTTP {page.status_code}.")
        html = page.text or ""
        if "SignOutOptions" not in html and "accounts.google.com/ServiceLogin" in html:
            raise GoogleHTTPError(
                "signed_out",
                "Google does not see a signed-in session: the saved cookies are "
                "expired. Paste a fresh Cookie header.")
        tokens = page_tokens(html)
        if not tokens.get("srtst") or not tokens.get("garc"):
            if "enablejs" in html or "если переадресация не будет выполнена" in html:
                solved = False
                if self.js_mode == "local_js":
                    solved = self._solve_js_interstitial(html, getattr(page, "url", SEARCH_URL))
                elif self.js_mode == "token_refresh" and callable(self.cookie_refresher):
                    fresh = self.cookie_refresher()
                    if fresh and _clean_cookie_header(fresh) != self.cookie:
                        self.cookie = _clean_cookie_header(fresh)
                        solved = True
                if solved:
                    page = self._get(SEARCH_URL, params=page_params, headers=DOC_HEADERS)
                    if page.status_code == 200:
                        html = page.text or ""
                        tokens = page_tokens(html)
            if not tokens.get("srtst") or not tokens.get("garc"):
                if "enablejs" in html or "если переадресация не будет выполнена" in html:
                    raise GoogleHTTPError(
                        "throttled",
                        "Google answered with its JavaScript interstitial instead of the "
                        "results page: this session is being rate-limited. Wait a minute "
                        "and send again.")
                if _sorry_page(html):
                    raise GoogleHTTPError(
                        "human_check",
                        "Google wants a human check for this network ('unusual traffic'). "
                        "Open the Google window, pass the check there, then send again.")
                raise GoogleHTTPError(
                    "no_tokens",
                    "Google returned a page without AI mode tokens it may be showing "
                    "a consent or 'unusual traffic' check for this session.")
        if image and image.get("vsrid"):
            url, params = FOLIF_URL, folif_params(query, tokens, self.hl, image)
        else:
            url, params = FOLWR_URL, folwr_params(query, tokens, self.hl)
        if resume and resume.get("mstk"):
            # Thread continuation over pure HTTPS (v6.2.3). The follow-up
            # submit captured in HAR 26-12-10 carries, on top of the page
            # tokens, the thread's own binding: mstk (handed out per thread by
            # AimThreadsService/ListThreads) plus the cs/csuir/category resume
            # pair. Without them Google opens a fresh thread per question -
            # that was the "two chats for two messages" behaviour. elrc, the
            # stream token the page JS mints in memory, is deliberately left
            # out: submits without it are what the verify step in the app
            # confirms or rejects, thread by thread.
            params["mstk"] = str(resume["mstk"])
            params["cs"] = "1"
            params["csuir"] = str(resume.get("csuir") or "1")
            params["category"] = "search-20%d" % (int(resume.get("turn") or 1))
        LOG.info("google ask: %s (%s params, image=%s)",
                 url.rsplit("/", 1)[-1], len(params), bool(image and image.get("vsrid")))
        stream = self._get(url, params=params, headers=ASYNC_HEADERS)
        body = stream.text or ""
        canvas = canvas_document(body)
        text = answer_markdown(body)
        if image and image.get("vsrid") and image_ref_expired(text):
            # Not an answer: the quoted blob is gone or lives in another
            # session. Say which, so the turn can re-upload in the session
            # that will actually read it instead of showing this as a reply.
            raise GoogleHTTPError(
                "image_ref_expired",
                "Google no longer sees the uploaded picture (its reference expired "
                "or belongs to another session). The picture will be uploaded again "
                "in the session that answers the question.")
        if not text:
            if _declined_page(body):
                raise GoogleHTTPError(
                    "declined",
                    "Google AI mode declined this query: it only answers questions, and "
                    "it refuses prompts that try to give it a tool protocol. Send it a "
                    "normal question instead.")
            raise GoogleHTTPError(
                "no_answer",
                "Google returned the page but no AI mode answer: the session may "
                "have been asked for a check, or AI mode is off for this account.")
        sources = answer_sources(body)
        return {
            "text": text,
            "sources": sources,
            "chars": len(text),
            "elapsed": round(time.time() - started, 1),
            "query": query,
            "image": bool(image and image.get("vsrid")),
            "canvas": canvas,
        }

    def threads(self, limit: int = 40) -> List[dict]:
        """The person's own AI mode threads (title + a URL that reopens one)."""
        response = self._get(THREADS_URL, params={
            "hl": self.hl, "udm": "50", "reqpld": "[null,null,0]",
            "msc": "gwsclient", "opi": "89978449"})
        body = response.text or ""
        start = body.find("[")
        if start < 0:
            raise GoogleHTTPError("no_threads", "Google returned no thread list.")
        try:
            data = json.loads(body[start:])
        except ValueError as exc:
            raise GoogleHTTPError("no_threads", f"The thread list was not JSON: {exc}")
        items: List[dict] = []
        seen = set()

        def walk(node):
            if isinstance(node, list):
                if (len(node) >= 3 and isinstance(node[0], list) and len(node[0]) == 2
                        and isinstance(node[0][0], str) and isinstance(node[0][1], str)
                        and node[0][0].startswith("AUtExf")
                        and isinstance(node[1], str) and node[1].strip()):
                    mtid = node[0][1]
                    mstk = node[0][0]
                    title = _squash(node[1])[:120]
                    if mtid not in seen:
                        seen.add(mtid)
                        url = SEARCH_URL + "?" + urllib.parse.urlencode(
                            {"q": title, "udm": "50", "hl": self.hl, "mtid": mtid})
                        items.append({"title": title, "url": url, "mtid": mtid,
                                      "mstk": mstk,
                                      "csuir": _pair_value(node, "csuir")})
                for child in node:
                    walk(child)

        walk(data)
        return items[:limit]


def _pair_value(node, name: str) -> Optional[str]:
    """Value of a ``[name, value]`` pair inside a ListThreads entry.

    Every thread entry ends with its resume pairs - ``[["mtid", ...],
    ["csuir", ...], ["mstk", ...]]`` (HAR 26-12-10) - the exact params the
    site replays to continue that thread.
    """
    if isinstance(node, list):
        if (len(node) == 2 and node[0] == name and isinstance(node[1], str)
                and node[1].strip()):
            return node[1]
        for child in node:
            found = _pair_value(child, name)
            if found:
                return found
    return None


_CANVAS_CARRIER_RE = re.compile(
    r'data-target-iframe-uuid="(?P<uuid>[^"]*)"\s*'
    r'(?:data-command="(?P<cmd>[^"]*)"\s*)?'
    r'data-content="(?P<html>[^"]*)"')


def canvas_document(body: str) -> Optional[dict]:
    """The newest Canvas artifact inside an AI-mode response body.

    A Canvas update streams as a hidden carrier div whose ``data-content``
    attribute holds a whole HTML document, entity-escaped (HAR 26-12-10:
    ``genwidget``/``widgetlibs`` runtime, ``lns_mode=cvst`` threads). The
    biggest carrier wins because chunks re-send the document as it grows.
    This is the output half of the file-as-prompt loop: a long prompt rides
    in as an attachment (v6.15.6), a long artifact rides out as Canvas html.
    """
    if not body or "data-target-iframe-uuid" not in body:
        return None
    best: Optional[dict] = None
    for match in _CANVAS_CARRIER_RE.finditer(body):
        doc = _html.unescape(match.group("html") or "")
        if len(doc) < 40 or not doc.lstrip()[:1].startswith("<"):
            continue
        if best is None or len(doc) > best["chars"]:
            best = {"uuid": match.group("uuid") or "",
                    "command": match.group("cmd") or "",
                    "html": doc, "chars": len(doc)}
    return best


def thread_answer(cookie: str, mtid: str, query: str, *, hl: str = "ru",
                  session=None) -> dict:
    """Read one saved thread back out of Google (used by the history import)."""
    client = GoogleHTTP(cookie, hl=hl, session=session)
    page = client._get(SEARCH_URL, params={"q": query, "udm": "50", "hl": hl,
                                           "mtid": mtid}, headers=DOC_HEADERS)
    tokens = page_tokens(page.text or "")
    if not tokens.get("srtst"):
        raise GoogleHTTPError("no_tokens", "That thread did not open.")
    stream = client._get(FOLWR_URL, params=folwr_params(query, tokens, hl),
                         headers=ASYNC_HEADERS)
    body = stream.text or ""
    return {"text": answer_markdown(body), "sources": answer_sources(body),
            "canvas": canvas_document(body)}
