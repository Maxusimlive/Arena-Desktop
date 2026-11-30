"""Google AI mode with a picture: the Lens upload channel, byte for byte.

Every shape asserted here comes from a browser capture of a real AI mode turn
that carried an image (``www.google.com`` HAR of 2026-11-30 11:24), where
Google answered about the picture itself:

    GET  lensfrontend-pa.clients6.google.com/v1/gsessionid   → sessionId + routing
    POST lensfrontend-pa.clients6.google.com/v1/crupload     → the session AI mode quotes
    GET  www.google.com/async/folif?...&q=...&vsrid=...&gsessionid=...&vit=img

The captured request body was reproduced byte for byte by
``build_crupload_request`` during development; the assertions below pin the
same structure with synthetic values, so no session data lives in the repo.
"""
import base64
import hashlib
import json

import pytest

from arena import google_http as gh

COOKIE = ("NID=abc; SID=xyz; HSID=h; SSID=s; APISID=a; SAPISID=super-secret; "
          "__Secure-1PSID=one; __Secure-3PSID=two")

ROUTING = {
    "cell": "lu",
    "task": 39,
    "multimodalUnderstandingLroToken": {
        "id": "lfe-dummy:11111111-2222-3333-4444-555555555555",
        "backend": {"bnsAddress": "/bns/lu/borg/lu/bns/lens-frontend-api/prod.lens-frontend-api/123"},
    },
    "cacheOptions": {"cacheServerCell": "lu"},
}

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40 + b"picture-bytes"


class FakeResponse:
    def __init__(self, text="", status_code=200, content=b"", json_body=None):
        self.text = text
        self.status_code = status_code
        self.content = content or text.encode("utf-8", "replace")
        self._json = json_body

    def json(self):
        if self._json is None:
            raise ValueError("not json")
        return self._json


class FakeSession:
    """GET/POST recorder that replays canned replies in order."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []
        self.headers = {}

    def _take(self, method, url, params, headers, data=None):
        self.calls.append({"method": method, "url": url, "params": dict(params or {}),
                           "headers": dict(headers or {}), "data": data})
        if not self.replies:
            return FakeResponse("", 500)
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url, params=None, headers=None, timeout=None, allow_redirects=True):
        return self._take("GET", url, params, headers)

    def post(self, url, params=None, headers=None, data=None, timeout=None):
        return self._take("POST", url, params, headers, data)


# --------------------------------------------------------------------------
# the authorization header
# --------------------------------------------------------------------------
def test_sapisid_header_is_three_labels_over_one_sha1():
    header = gh.sapisid_authorization(COOKIE, ts=1796027049)
    parts = header.split(" ")
    assert parts[0] == "SAPISIDHASH" and parts[2] == "SAPISID1PHASH" and parts[4] == "SAPISID3PHASH"
    # All three carry the same token, as in the capture.
    assert parts[1] == parts[3] == parts[5]
    stamp, digest = parts[1].split("_")
    assert stamp == "1796027049" and len(digest) == 40
    expected = hashlib.sha1("1796027049 super-secret https://www.google.com".encode()).hexdigest()
    assert digest == expected


def test_sapisid_header_needs_the_sapisid_cookie():
    with pytest.raises(gh.GoogleHTTPError) as info:
        gh.sapisid_authorization("SID=xyz; HSID=h")
    assert info.value.code == "no_sapisid"
    assert "SAPISID" in info.value.message


# --------------------------------------------------------------------------
# the protobuf upload body
# --------------------------------------------------------------------------
def test_crupload_body_carries_the_picture_and_the_routing_echo():
    meta = gh.build_upload_meta(ROUTING, "image/png", hl="ru", timezone="Europe/Moscow",
                                request_id=10683620125783157025,
                                nonce=bytes(range(16)), ts_micros=1796027049287000)
    body = gh.build_crupload_request(ROUTING, PNG, "image/png", hl="ru", meta=meta,
                                     timezone="Europe/Moscow")
    # The layout the browser sent: root.1 -> {1: {3: meta, 4: locale}, 3: media, 4: ""}
    assert gh._pb_read(body, 1, 1, 3) == meta
    assert gh._pb_read(body, 1, 3, 1, 1) == PNG
    assert gh._pb_text(body, 1, 1, 3, 13) == "image/png"
    assert gh._pb_read(body, 1, 1, 3, 1) == 10683620125783157025
    assert gh._pb_read(body, 1, 1, 3, 4) == bytes(range(16))
    assert gh._pb_read(body, 1, 1, 3, 7) == 1796027049287000
    assert gh._pb_read(body, 1, 1, 3, 10) == 0
    # routing echoed back from /v1/gsessionid
    assert gh._pb_text(body, 1, 1, 3, 6, 4) == "lu"
    assert gh._pb_read(body, 1, 1, 3, 6, 5) == 39
    assert gh._pb_text(body, 1, 1, 3, 6, 8, 1) == ROUTING["multimodalUnderstandingLroToken"]["id"]
    assert gh._pb_text(body, 1, 1, 3, 6, 8, 2, 1).endswith("lens-frontend-api/123")
    assert gh._pb_text(body, 1, 1, 3, 6, 11, 1) == "lu"
    # locale triple
    assert gh._pb_text(body, 1, 1, 4, 4, 1) == "ru-RU"
    assert gh._pb_text(body, 1, 1, 4, 4, 2) == "RU"
    assert gh._pb_text(body, 1, 1, 4, 4, 3) == "Europe/Moscow"
    assert gh._pb_read(body, 1, 1, 4, 1) == 3 and gh._pb_read(body, 1, 1, 4, 2) == 38
    # media flags and the trailing empty string
    assert gh._pb_read(body, 1, 3, 3, 6, 1) == 1
    assert gh._pb_text(body, 1, 4) == ""


def test_vsrid_is_the_base64url_of_the_descriptor():
    """AI mode quotes the upload descriptor back as ``vsrid`` (capture-proven)."""
    meta = gh.build_upload_meta(ROUTING, "image/jpeg", hl="ru", nonce=bytes(range(16)),
                                request_id=7, ts_micros=1796027049287000)
    vsrid = gh.vsrid_from_meta(meta)
    assert "=" not in vsrid and "+" not in vsrid and "/" not in vsrid
    padded = vsrid + "=" * (-len(vsrid) % 4)
    assert base64.urlsafe_b64decode(padded) == meta
    assert gh._pb_text(base64.urlsafe_b64decode(padded), 13) == "image/jpeg"


def test_upload_reply_yields_the_session_ai_mode_quotes():
    reply = gh._pb_field_bytes(2, gh._pb_field_bytes(7, (
        gh._pb_field_str(1, "blob-reference-token")
        + gh._pb_field_str(2, "session-for-the-question")
        + gh._pb_field_bytes(6, gh._pb_field_str(4, "lu")))))
    encoded = base64.b64encode(reply).decode("ascii")
    parsed = gh.parse_crupload_response(encoded)
    assert parsed["gsessionid"] == "session-for-the-question"
    assert parsed["blobref"] == "blob-reference-token"
    assert parsed["cell"] == "lu"
    # A raw (non-base64) protobuf reply is accepted too.
    assert gh.parse_crupload_response(reply)["gsessionid"] == "session-for-the-question"
    assert gh.parse_crupload_response("not a protobuf at all") == {}


def test_image_mime_is_read_from_the_bytes():
    assert gh.image_mime(b"\xff\xd8\xff\xe0\x00\x10JFIF", "image/png") == "image/jpeg"
    assert gh.image_mime(PNG) == "image/png"
    assert gh.image_mime(b"GIF89a....") == "image/gif"
    assert gh.image_mime(b"RIFF\x00\x00\x00\x00WEBP") == "image/webp"
    assert gh.image_mime(b"BM\x00\x00") == "image/bmp"
    assert gh.image_mime(b"%PDF-1.7 ...", "application/pdf") == ""
    assert gh.image_mime(b"\x00\x01\x02\x03", "image/avif") == "image/avif"


def test_timezone_and_locale_are_local_but_iana():
    assert gh.locale_pair("ru") == ("ru-RU", "RU")
    assert gh.locale_pair("en-GB") == ("en-US", "US")
    assert gh.locale_pair("zz") == ("zz-ZZ", "ZZ")
    zone = gh._iana_timezone()
    assert "/" in zone and zone.split("/", 1)[1]


# --------------------------------------------------------------------------
# the two Lens calls
# --------------------------------------------------------------------------
def test_upload_image_walks_gsessionid_then_crupload():
    session = FakeSession([
        FakeResponse(json_body={"sessionId": "SESSION-1", "gwsSessionId": "GWS-1",
                                "routingInfo": ROUTING}),
        FakeResponse(text=base64.b64encode(gh._pb_field_bytes(2, gh._pb_field_bytes(7, (
            gh._pb_field_str(1, "blob") + gh._pb_field_str(2, "SESSION-2"))))).decode()),
    ])
    client = gh.GoogleHTTP(COOKIE, hl="ru", session=session)
    ref = client.upload_image(PNG, "image/png")

    first, second = session.calls
    assert first["method"] == "GET" and first["url"] == gh.LENS_SESSION_URL
    assert first["headers"]["X-Goog-Api-Key"] == gh.LENS_API_KEY
    assert first["headers"]["X-Goog-AuthUser"] == "0"
    assert first["headers"]["X-Goog-Encode-Response-If-Executable"] == "base64"
    assert first["headers"]["Origin"] == "https://www.google.com"
    assert first["headers"]["Authorization"].startswith("SAPISIDHASH ")
    assert first["headers"]["Cookie"] == client.cookie

    assert second["method"] == "POST" and second["url"] == gh.LENS_UPLOAD_URL
    assert second["params"] == {"gsessionid": "SESSION-1"}
    assert second["headers"]["Content-Type"] == "application/x-protobuf"
    assert gh._pb_read(second["data"], 1, 3, 1, 1) == PNG

    # The question quotes the *upload* session, not the first one (capture).
    assert ref["gsessionid"] == "SESSION-2"
    assert ref["vsrid"] == gh.vsrid_from_meta(gh._pb_read(second["data"], 1, 1, 3))
    assert ref["mime"] == "image/png" and ref["bytes"] == len(PNG)


def test_upload_image_refuses_a_document_and_an_oversized_file():
    client = gh.GoogleHTTP(COOKIE, session=FakeSession([]))
    with pytest.raises(gh.GoogleHTTPError) as doc:
        client.upload_image(b"%PDF-1.7 not a picture", "application/pdf")
    assert doc.value.code == "not_an_image"
    with pytest.raises(gh.GoogleHTTPError) as big:
        client.upload_image(b"\xff\xd8\xff" + b"\x00" * (gh.MAX_IMAGE_BYTES + 1), "image/jpeg")
    assert big.value.code == "image_too_big"
    with pytest.raises(gh.GoogleHTTPError) as empty:
        client.upload_image(b"", "image/png")
    assert empty.value.code == "empty_image"


def test_upload_image_reports_a_refusing_lens_service():
    client = gh.GoogleHTTP(COOKIE, session=FakeSession([FakeResponse("", 403)]))
    with pytest.raises(gh.GoogleHTTPError) as info:
        client.upload_image(PNG, "image/png")
    assert info.value.code == "lens_session_http_403"

    client = gh.GoogleHTTP(COOKIE, session=FakeSession([FakeResponse(text="oops", status_code=200)]))
    with pytest.raises(gh.GoogleHTTPError) as info:
        client.upload_image(PNG, "image/png")
    assert info.value.code == "lens_session"


SEARCH_PAGE = """
<html><body>
<div data-ei="EI123" data-garc="GARC" data-lro-token="TOK" data-lro-signature="SIG"
     data-srtst="SRT:1" data-xsrf-folwr-token="XSRF:1" data-mstk="AUtExfMOCKTOKEN"></div>
<a href="/search?sca_esv=86d1d7364d4c4a4a&amp;elrc=ElrcTokenValue123456">x</a>
</body></html>
"""


def test_page_tokens_also_reads_the_image_query_tokens():
    tokens = gh.page_tokens(SEARCH_PAGE)
    assert tokens["ei"] == "EI123" and tokens["srtst"] == "SRT:1"
    assert tokens["mstk"] == "AUtExfMOCKTOKEN"
    assert tokens["sca_esv"] == "86d1d7364d4c4a4a"
    assert tokens["elrc"] == "ElrcTokenValue123456"


def test_folif_params_carry_the_picture():
    tokens = gh.page_tokens(SEARCH_PAGE)
    params = gh.folif_params("что на фото?", tokens, "ru",
                             {"vsrid": "VS", "gsessionid": "GS"})
    assert params["q"] == "что на фото?"
    assert params["vsrid"] == "VS" and params["gsessionid"] == "GS" and params["vit"] == "img"
    assert params["udm"] == "50" and params["yv"] == "3" and params["ved"] == gh.IMAGE_VED
    assert params["srtst"] == "SRT:1" and params["ei"] == "EI123"
    assert params["mstk"] == "AUtExfMOCKTOKEN" and params["sca_esv"] == "86d1d7364d4c4a4a"
    assert params["async"].startswith("_fmt:adl,_xsrf:XSRF:1")
    # Nothing empty is sent, and a text-only turn still builds folwr params.
    bare = gh.folif_params("hi", {"srtst": "S"}, "ru", {})
    assert "vsrid" not in bare and "gsessionid" not in bare and bare["vit"] == "img"
    assert gh.folwr_params("hi", {"srtst": "S"}, "ru")["q"] == "hi"


def test_image_query_url_opens_the_same_turn_in_a_window():
    url = gh.image_query_url("что на фото?", "ru", {"vsrid": "VS", "gsessionid": "GS"})
    assert url.startswith(gh.SEARCH_URL + "?")
    assert "udm=50" in url and "hl=ru" in url
    assert "vsrid=VS" in url and "gsessionid=GS" in url and "vit=img" in url
    assert "vsrid" not in gh.image_query_url("hi", "ru", {})


# The answer fixture of the text-only suite parses for real, so reuse it.
from tests.test_google_http import ANSWER_BODY  # noqa: E402


def test_ask_with_a_picture_goes_to_folif():
    session = FakeSession([FakeResponse(SEARCH_PAGE), FakeResponse(ANSWER_BODY)])
    client = gh.GoogleHTTP(COOKIE, hl="ru", session=session)
    result = client.ask("что на фото?", image={"vsrid": "VS", "gsessionid": "GS"})
    assert result["image"] is True
    assert result["text"].strip()
    stream = session.calls[1]
    assert stream["url"] == gh.FOLIF_URL
    assert stream["params"]["vsrid"] == "VS" and stream["params"]["vit"] == "img"


def test_ask_without_a_picture_still_goes_to_folwr():
    session = FakeSession([FakeResponse(SEARCH_PAGE), FakeResponse(ANSWER_BODY)])
    client = gh.GoogleHTTP(COOKIE, hl="ru", session=session)
    result = client.ask("привет")
    assert result["image"] is False
    assert session.calls[1]["url"] == gh.FOLWR_URL


# --------------------------------------------------------------------------
# a picture the answering session cannot read (desktop-13.log, 2026-11-30 11:52)
# --------------------------------------------------------------------------
EXPIRED_EN = """
<div data-sn-op="2"><div class="n6owBd awi2gc">The uploaded file expired or you don't have access to it.</div></div>
<div class="n6owBd awi2gc">Try sending the picture again.</div>
"""

EXPIRED_RU = """
<div data-sn-op="2"><div class="n6owBd awi2gc">Срок действия загруженного файла истёк, или у вас нет доступа к нему.</div></div>
<div class="n6owBd awi2gc">Попробуйте отправить изображение ещё раз.</div>
"""


def test_expired_picture_card_is_recognised_in_both_languages():
    """The card Google shows for a dead blob, in the two languages seen in the field."""
    assert gh.image_ref_expired(gh.answer_markdown(EXPIRED_EN))
    assert gh.image_ref_expired(gh.answer_markdown(EXPIRED_RU))
    # An answer that merely talks about a file is not that card.
    assert not gh.image_ref_expired("Файл загружен, я вижу изображение.")
    assert not gh.image_ref_expired("")


def test_ask_refuses_to_hand_back_the_expired_picture_card():
    """Quoting a picture Google cannot read is an error, not an answer.

    The turn has to be able to tell "Google described nothing" from "Google
    answered with its expired-file card", because only the second one is fixed
    by uploading again inside the session that answers.
    """
    session = FakeSession([FakeResponse(SEARCH_PAGE), FakeResponse(EXPIRED_EN)])
    client = gh.GoogleHTTP(COOKIE, hl="ru", session=session)
    with pytest.raises(gh.GoogleHTTPError) as err:
        client.ask("что на фото?", image={"vsrid": "VS", "gsessionid": "GS"})
    assert err.value.code == "image_ref_expired"
    assert "another session" in err.value.message
    assert session.calls[1]["url"] == gh.FOLIF_URL


def test_ask_keeps_the_same_words_when_no_picture_was_quoted():
    """A text-only turn may legitimately talk about an expired upload."""
    session = FakeSession([FakeResponse(SEARCH_PAGE), FakeResponse(EXPIRED_EN)])
    client = gh.GoogleHTTP(COOKIE, hl="ru", session=session)
    result = client.ask("что случилось с файлом?")
    assert "expired" in result["text"]
    assert session.calls[1]["url"] == gh.FOLWR_URL
