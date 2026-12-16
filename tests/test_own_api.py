"""Own-model mode (API keys): config hygiene, provider errors, SSE parsing.

No network is touched: ``load_config``/``save_config`` are replaced with an
in-memory dict and the HTTP session is a fake that replays canned answers. The
point of these tests is the two things that would hurt a user silently - a key
escaping into a log or a response, and a provider error arriving as an opaque
crash instead of a line they can act on.
"""

import json

import pytest

from arena import own_api
from arena.own_api import OwnAPIError


# --------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------

class FakeResponse:
    """The slice of ``requests.Response`` the client uses."""

    def __init__(self, status_code=200, body="", lines=None, json_data=None, headers=None):
        self.status_code = status_code
        self.text = body if body else (json.dumps(json_data) if json_data is not None else "")
        self._lines = lines or []
        self._json = json_data
        self.headers = headers or {}
        self.closed = False

    def iter_lines(self, decode_unicode=False):
        for line in self._lines:
            yield line

    def json(self):
        if self._json is not None:
            return self._json
        return json.loads(self.text)

    def close(self):
        self.closed = True


class FakeSession:
    """Replays queued responses and records what was asked for."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def _next(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if not self.responses:
            raise AssertionError(f"no fake response left for {method} {url}")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def post(self, url, **kwargs):
        return self._next("POST", url, **kwargs)

    def get(self, url, **kwargs):
        return self._next("GET", url, **kwargs)


def sse(payload: dict) -> str:
    return f"data: {json.dumps(payload)}"


def delta(text: str = "", reasoning: str = "", finish: str = "", key: str = "content") -> str:
    choice = {"index": 0, "delta": {}}
    if text:
        choice["delta"][key] = text
    if reasoning:
        choice["delta"]["reasoning"] = reasoning
    if finish:
        choice["finish_reason"] = finish
    return sse({"choices": [choice]})


CONFIG = {
    "provider": "openrouter",
    "base_url": "https://openrouter.ai/api/v1",
    "api_key": "sk-or-v1-secretkey1234",
    "model": "anthropic/claude-3.5-sonnet",
}


@pytest.fixture()
def stored(monkeypatch):
    """An in-memory config file, pre-filled with a working own-model setup."""
    data = {"own_api": dict(CONFIG)}
    monkeypatch.setattr(own_api, "load_config", lambda: json.loads(json.dumps(data)))
    monkeypatch.setattr(own_api, "save_config", lambda payload: data.update(payload))
    return data


def client(responses, cfg=None):
    return own_api.OwnAPIClient(cfg=cfg or dict(CONFIG), session=FakeSession(responses))


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def test_load_fills_defaults_and_keeps_the_stored_key(stored):
    cfg = own_api.load()
    assert cfg["model"] == CONFIG["model"]
    assert cfg["stream"] is True
    assert cfg["models"] == []


def test_public_never_returns_the_key(stored):
    view = own_api.public()
    assert CONFIG["api_key"] not in json.dumps(view)
    assert view["key_set"] is True and view["key_tail"] == "1234"
    assert view["provider_label"] == "OpenRouter"
    assert any(item["id"] == "custom" for item in view["providers"])


def test_key_tail_is_all_dots_for_a_short_key():
    assert own_api.key_tail("abc") == "•••"
    assert own_api.key_tail("") == ""


def test_save_is_partial_and_keeps_the_key_when_absent(stored):
    view = own_api.save({"model": "google/gemini-2.5-pro"})
    assert view["model"] == "google/gemini-2.5-pro"
    assert view["key_set"] is True
    assert stored["own_api"]["api_key"] == CONFIG["api_key"]


def test_save_with_an_empty_key_forgets_it(stored):
    view = own_api.save({"api_key": ""})
    assert view["key_set"] is False and view["key_tail"] == ""


def test_switching_provider_fills_in_its_base_url(stored):
    view = own_api.save({"provider": "groq"})
    assert view["base_url"] == "https://api.groq.com/openai/v1"


def test_a_typed_base_url_wins_over_the_preset(stored):
    view = own_api.save({"provider": "custom", "base_url": "http://127.0.0.1:8000/v1/"})
    assert view["base_url"] == "http://127.0.0.1:8000/v1"


def test_local_provider_is_the_on_device_engine(stored):
    # The local provider is the engine from the official desktop: it switches
    # like any provider, needs no endpoint and no key, and is not a stub.
    view = own_api.save({"provider": "local", "model": "local-model-id"})
    assert view["provider"] == "local"
    assert view["base_url"] == ""
    assert not own_api.PROVIDERS["local"].get("coming_soon")
    assert not any(item["id"] == "local" and item["coming_soon"]
                   for item in own_api.public()["providers"])
    # effective() needs only the model the engine has on disk
    cfg = own_api.effective(own_api.load())
    assert cfg["model"] == "local-model-id"
    with pytest.raises(OwnAPIError) as info:
        own_api.effective(own_api.apply_patch(own_api.load(), {"model": ""}))
    assert info.value.code == "no_model"


def test_unknown_provider_is_refused(stored):
    with pytest.raises(OwnAPIError) as info:
        own_api.save({"provider": "skynet"})
    assert info.value.code == "bad_provider"


def test_numbers_are_range_checked(stored):
    with pytest.raises(OwnAPIError) as info:
        own_api.save({"temperature": 9})
    assert info.value.code == "bad_number"
    assert own_api.save({"temperature": 0.4, "max_tokens": 1200})["temperature"] == 0.4


def test_base_url_must_be_an_url(stored):
    with pytest.raises(OwnAPIError) as info:
        own_api.save({"base_url": "openrouter.ai/api/v1"})
    assert info.value.code == "bad_url"


def test_effective_says_what_is_missing(stored):
    assert own_api.effective()["model"] == CONFIG["model"]
    stored["own_api"]["api_key"] = ""
    with pytest.raises(OwnAPIError) as info:
        own_api.effective()
    assert info.value.code == "no_key"
    stored["own_api"]["model"] = ""
    stored["own_api"]["api_key"] = CONFIG["api_key"]
    with pytest.raises(OwnAPIError) as info:
        own_api.effective()
    assert info.value.code == "no_model"
    stored["own_api"]["base_url"] = ""
    stored["own_api"]["model"] = "x"
    with pytest.raises(OwnAPIError) as info:
        own_api.effective()
    assert info.value.code == "no_base_url"


def test_a_local_server_needs_no_key():
    assert own_api.looks_local("http://127.0.0.1:11434/v1")
    assert own_api.looks_local("http://localhost:1234/v1")
    assert not own_api.looks_local("https://openrouter.ai/api/v1")
    assert not own_api.looks_local("")
    cfg = dict(CONFIG, api_key="", base_url="http://127.0.0.1:11434/v1")
    assert own_api.effective(cfg)["base_url"].endswith("/v1")


def test_redact_hides_the_key_and_key_shaped_strings():
    line = f"POST failed with Authorization: Bearer {CONFIG['api_key']} (1234 failed)"
    clean = own_api.redact(line, CONFIG["api_key"])
    assert CONFIG["api_key"] not in clean and "…1234" in clean
    assert own_api.redact("key sk-or-v1-abcdefgh12345678 rejected") == "key …5678 rejected"
    assert own_api.redact("Bearer ABCDEFGHIJKLMNOP") == "Bearer …"


def test_error_event_shape_matches_the_sse_contract():
    event = OwnAPIError("rate", "Slow down", status=429, retry=True).as_event()
    assert event == {"type": "error", "code": "rate", "message": "Slow down",
                     "status": 429, "retry": True}


# --------------------------------------------------------------------------
# URLs, headers, payload
# --------------------------------------------------------------------------

def test_urls_are_joined_once():
    assert own_api.chat_url("https://x.test/v1/") == "https://x.test/v1/chat/completions"
    assert own_api.chat_url("https://x.test/v1/chat/completions") == "https://x.test/v1/chat/completions"
    assert own_api.models_url("https://x.test/v1") == "https://x.test/v1/models"


def test_openrouter_gets_attribution_headers_and_a_local_server_no_auth():
    headers = own_api.headers_for(dict(CONFIG))
    assert headers["Authorization"] == f"Bearer {CONFIG['api_key']}"
    assert headers["X-Title"] == "Arena Desktop"
    local = own_api.headers_for(dict(CONFIG, provider="custom", api_key="",
                                       base_url="http://127.0.0.1:8000/v1"))
    assert "Authorization" not in local
    assert "X-Title" not in local


def test_payload_carries_only_meaningful_fields():
    payload = own_api.build_payload(dict(CONFIG, max_tokens=None, temperature=None),
                                    [{"role": "user", "content": "hi"}])
    assert payload["model"] == CONFIG["model"] and payload["stream"] is True
    assert "max_tokens" not in payload and "temperature" not in payload
    rich = own_api.build_payload(dict(CONFIG, max_tokens=900, temperature=0.2),
                                 [{"role": "user", "content": "hi"}], stream=False,
                                 tools=[{"type": "function", "function": {"name": "x"}}])
    assert rich["max_tokens"] == 900 and rich["temperature"] == 0.2
    assert rich["tool_choice"] == "auto" and "stream" not in rich


# --------------------------------------------------------------------------
# SSE parsing
# --------------------------------------------------------------------------

def test_parse_sse_line_handles_comments_done_and_bare_json():
    assert own_api.parse_sse_line(": keepalive") is None
    assert own_api.parse_sse_line("") is None
    assert own_api.parse_sse_line("data: [DONE]") is None
    assert own_api.parse_sse_line("event: message") is None
    assert own_api.parse_sse_line(b'data: {"choices": []}') == {"choices": []}
    assert own_api.parse_sse_line('{"choices": []}') == {"choices": []}
    assert own_api.parse_sse_line("data: not json") is None


def test_chunk_delta_reads_reasoning_from_every_provider_spelling():
    assert own_api.chunk_delta(json.loads(delta("привет").removeprefix("data: ")))[0] == "привет"
    for key in ("reasoning", "reasoning_content", "thinking"):
        chunk = {"choices": [{"delta": {key: "думаю"}}]}
        assert own_api.chunk_delta(chunk)[1] == "думаю", key
    parts = {"choices": [{"delta": {"content": [{"text": "a"}, {"text": "b"}]}}]}
    assert own_api.chunk_delta(parts)[0] == "ab"


def test_chunk_delta_reports_the_finish_reason():
    text, reasoning, tools, finish = own_api.chunk_delta(
        json.loads(delta("x", finish="stop").removeprefix("data: ")))
    assert (text, finish) == ("x", "stop")


def test_chunk_usage_normalises_numbers_and_ignores_zeros():
    usage = own_api.chunk_usage({"usage": {"prompt_tokens": 11, "completion_tokens": 7,
                                           "total_tokens": 18, "cost": 0}})
    assert usage == {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
    assert own_api.chunk_usage({"usage": {"cost": {"total": 0.0021}}})["cost"] == 0.0021
    assert own_api.chunk_usage({}) == {}


def test_chunk_error_sees_an_error_inside_a_200_stream():
    assert own_api.chunk_error({"error": {"message": "quota exceeded"}}) == "quota exceeded"
    assert own_api.chunk_error({"error": "bad key"}) == "bad key"
    assert own_api.chunk_error({"choices": []}) == ""


def test_accumulate_tool_calls_joins_fragments():
    acc: dict = {}
    own_api.accumulate_tool_calls([{"index": 0, "id": "call_1",
                                    "function": {"name": "read_file", "arguments": '{"pa'}}], acc)
    own_api.accumulate_tool_calls([{"index": 0, "function": {"arguments": 'th": "x"}'}}], acc)
    assert acc[0] == {"id": "call_1", "name": "read_file", "arguments": '{"path": "x"}'}


# --------------------------------------------------------------------------
# Provider errors
# --------------------------------------------------------------------------

@pytest.mark.parametrize("status,code", [
    (401, "auth"), (403, "auth"), (402, "payment"), (404, "model_not_found"),
    (429, "rate"), (400, "bad_request"), (503, "server"), (418, "http"),
])
def test_status_maps_to_a_code_a_person_can_act_on(status, code):
    error = own_api.classify_status(status, '{"error":{"message":"nope"}}', dict(CONFIG))
    assert error.code == code
    assert str(status) in error.message
    assert CONFIG["api_key"] not in error.message and CONFIG["api_key"] not in error.detail
    assert error.detail == "nope"
    assert error.retry is (status in (402, 429) or status >= 500)


def test_rate_error_quotes_the_retry_after_and_the_quota_truth():
    error = own_api.classify_status(429, "{}", dict(CONFIG), retry_after="37")
    assert "Retry after 37 s" in error.message
    assert "every request" in error.message


def test_model_not_found_names_the_model():
    error = own_api.classify_status(404, "{}", dict(CONFIG))
    assert CONFIG["model"] in error.message


def test_a_body_that_is_not_json_still_yields_a_usable_message():
    error = own_api.classify_status(500, "<html>boom</html>", dict(CONFIG))
    assert error.code == "server" and error.detail.startswith("<html>")


# --------------------------------------------------------------------------
# Model list
# --------------------------------------------------------------------------

def test_normalize_models_marks_free_ones_and_puts_them_first():
    payload = {"data": [
        {"id": "anthropic/claude-3.5-sonnet", "name": "Claude 3.5 Sonnet",
         "context_length": 200000, "pricing": {"prompt": "0.000003"}},
        {"id": "meta-llama/llama-3.3-70b:free", "name": "Llama 3.3 70B (free)",
         "context_length": 131072, "pricing": {"prompt": "0"}},
        {"id": "deepseek/deepseek-chat", "pricing": {"prompt": "0"}},
        {"id": "deepseek/deepseek-chat"},                     # duplicate is dropped
        {"id": "google/gemini-2.5-flash", "context_length": "nope"},
    ]}
    models = own_api.normalize_models(payload)
    assert [item["id"] for item in models][:2] == ["deepseek/deepseek-chat",
                                                   "meta-llama/llama-3.3-70b:free"]
    assert len(models) == 4
    assert models[0]["free"] is True
    assert models[-1]["context"] is None
    by_id = {item["id"]: item for item in models}
    assert by_id["anthropic/claude-3.5-sonnet"]["context"] == 200000
    assert by_id["anthropic/claude-3.5-sonnet"]["free"] is False


def test_normalize_models_accepts_plain_id_lists():
    assert [item["id"] for item in own_api.normalize_models({"data": ["a", "b:free"]})] == ["b:free", "a"]
    assert own_api.normalize_models({"data": {}}) == []
    assert own_api.normalize_models(None) == []


def test_list_models_calls_the_provider_and_normalises(stored):
    session = FakeSession([FakeResponse(json_data={"data": [{"id": "m1"}, {"id": "m2:free"}]})])
    cfg = own_api.effective(dict(CONFIG))
    models = own_api.OwnAPIClient(cfg=cfg, session=session).list_models()
    assert [item["id"] for item in models] == ["m2:free", "m1"]
    assert session.calls[0]["url"].endswith("/v1/models")


def test_a_local_server_without_a_model_list_is_not_an_error(stored):
    session = FakeSession([FakeResponse(status_code=404, body="not found")])
    cfg = own_api.effective(dict(CONFIG, base_url="http://127.0.0.1:11434/v1", api_key=""))
    assert own_api.OwnAPIClient(cfg=cfg, session=session).list_models() == []


# --------------------------------------------------------------------------
# Transcript → messages
# --------------------------------------------------------------------------

def test_build_messages_keeps_only_text_turns():
    history = [
        {"role": "user", "text": "первый"},
        {"role": "assistant", "text": "ответ", "text_b": "другой", "names": {"a": "x"}},
        {"role": "tool", "text": "ignored"},
        {"role": "user", "text": "  "},
        {"role": "user", "content": "из content"},
        "not a dict",
        {"role": "user", "attachments": [{"name": "photo.jpg"}]},
    ]
    messages = own_api.build_messages(history)
    assert messages == [{"role": "user", "content": "первый"},
                        {"role": "assistant", "content": "ответ"},
                        {"role": "user", "content": "из content"}]


def test_build_messages_puts_the_system_prompt_first_and_once():
    messages = own_api.build_messages([{"role": "user", "text": "hi"}], "Ты краток.")
    assert messages[0] == {"role": "system", "content": "Ты краток."}
    assert len([item for item in messages if item["role"] == "system"]) == 1


def test_build_messages_never_starts_with_an_assistant_turn():
    history = [{"role": "assistant", "text": "обрывок"}, {"role": "user", "text": "вопрос"}]
    assert own_api.build_messages(history)[0]["role"] == "user"


def test_long_history_is_trimmed_from_the_front_and_keeps_the_prompt():
    history = [{"role": "user", "text": f"turn {index}"} for index in range(400)]
    messages = own_api.build_messages(history, "SYSTEM")
    assert messages[0]["content"] == "SYSTEM"
    assert len(messages) == own_api.MAX_HISTORY_MESSAGES
    assert messages[-1]["content"] == "turn 399"


# --------------------------------------------------------------------------
# Streaming a turn
# --------------------------------------------------------------------------

def test_stream_yields_text_deltas_in_order_and_a_done_event():
    response = FakeResponse(lines=[delta("Привет"), delta(", "), delta("мир"),
                                   delta(finish="stop")])
    stream = client([response])
    events = list(stream.stream_chat([{"role": "user", "content": "hi"}]))
    kinds = [event["kind"] for event in events]
    assert kinds == ["delta", "delta", "delta", "done"]
    assert "".join(e["text"] for e in events if e["kind"] == "delta") == "Привет, мир"
    assert events[-1]["finish_reason"] == "stop" and events[-1]["chars"] == 11
    assert response.closed is True


def test_a_chunk_split_across_reads_is_joined():
    whole = delta("собрано")
    half = len(whole) // 2
    lines = [whole[:half], whole[half:], delta(finish="stop")]
    events = list(client([FakeResponse(lines=lines)]).stream_chat([{"role": "user", "content": "hi"}]))
    assert "".join(e["text"] for e in events if e["kind"] == "delta") == "собрано"
    assert events[-1]["kind"] == "done"


def test_a_malformed_line_does_not_end_the_turn():
    lines = ["data: {broken", delta("после"), delta(finish="stop")]
    events = list(client([FakeResponse(lines=lines)]).stream_chat([{"role": "user", "content": "hi"}]))
    assert "".join(e["text"] for e in events if e["kind"] == "delta") == "после"


def test_stream_separates_reasoning_from_the_answer():
    response = FakeResponse(lines=[delta("думаю", key="x").replace('"x"', '"reasoning"'),
                                   delta("Ответ")])
    events = list(client([response]).stream_chat([{"role": "user", "content": "hi"}]))
    assert [event["kind"] for event in events] == ["reasoning", "delta", "done"]
    assert events[0]["text"] == "думаю"
    assert events[-1]["reasoning_chars"] == 5


def test_stream_reports_usage_before_done():
    lines = [delta("ok"), 'data: {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 1}}',
             "data: [DONE]"]
    events = list(client([FakeResponse(lines=lines)]).stream_chat([{"role": "user", "content": "hi"}]))
    assert events[-2] == {"kind": "usage", "usage": {"prompt_tokens": 3, "completion_tokens": 1}}
    assert events[-1]["kind"] == "done"


def test_stream_turns_an_http_error_into_an_own_api_error():
    with pytest.raises(OwnAPIError) as info:
        list(client([FakeResponse(status_code=401, body='{"error":{"message":"bad key"}}')]
                    ).stream_chat([{"role": "user", "content": "hi"}]))
    assert info.value.code == "auth" and "bad key" in info.value.detail


def test_an_error_inside_a_200_stream_stops_the_turn():
    lines = [delta("часть"), sse({"error": {"message": "context length exceeded"}, "status": 400})]
    with pytest.raises(OwnAPIError) as info:
        list(client([FakeResponse(lines=lines)]).stream_chat([{"role": "user", "content": "hi"}]))
    assert info.value.code == "bad_request" and "context length" in info.value.message


def test_an_empty_answer_is_an_error_not_a_silent_success():
    with pytest.raises(OwnAPIError) as info:
        list(client([FakeResponse(lines=["data: [DONE]"])]).stream_chat([{"role": "user", "content": "hi"}]))
    assert info.value.code == "empty"


def test_a_network_failure_is_retryable():
    import requests as real_requests
    with pytest.raises(OwnAPIError) as info:
        list(client([real_requests.ConnectionError("connection refused")]
                    ).stream_chat([{"role": "user", "content": "hi"}]))
    assert info.value.code == "network" and info.value.retry is True


def test_a_timeout_says_the_address_may_be_wrong():
    import requests as real_requests
    with pytest.raises(OwnAPIError) as info:
        list(client([real_requests.Timeout("timed out")]).stream_chat([{"role": "user", "content": "hi"}]))
    assert info.value.code == "timeout" and "server running" in info.value.message


def test_tool_call_fragments_are_collected_and_reported():
    OPEN_PART = '{"path"'
    CLOSE_PART = ': "notes.md"}'
    first = {"choices": [{"index": 0, "delta": {"tool_calls": [
        {"index": 0, "id": "call_9", "function": {"name": "read_file", "arguments": OPEN_PART}}]}}]}
    second = {"choices": [{"index": 0, "delta": {"tool_calls": [
        {"index": 0, "function": {"arguments": CLOSE_PART}}]}, "finish_reason": "tool_calls"}]}
    lines = [sse(first), sse(second)]
    events = list(client([FakeResponse(lines=lines)]).stream_chat([{"role": "user", "content": "hi"}]))
    calls = [event for event in events if event["kind"] == "tool_calls"][0]["tool_calls"]
    assert calls == [{"id": "call_9", "name": "read_file", "arguments": '{"path": "notes.md"}'}]
    assert events[-1]["finish_reason"] == "tool_calls"


def test_a_non_streaming_answer_is_delivered_as_one_delta():
    response = FakeResponse(json_data={"choices": [{"message": {"content": "Целый ответ"}}],
                                       "usage": {"prompt_tokens": 5, "completion_tokens": 2}})
    cfg = dict(CONFIG, stream=False)
    events = list(own_api.OwnAPIClient(cfg=cfg, session=FakeSession([response]))
                  .stream_chat([{"role": "user", "content": "hi"}]))
    assert [event["kind"] for event in events] == ["delta", "usage", "done"]
    assert events[0]["text"] == "Целый ответ"


def test_stream_options_is_dropped_when_a_server_rejects_it():
    first = FakeResponse(status_code=400, body='{"error":{"message":"stream_options is not supported"}}')
    second = FakeResponse(lines=[delta("работает"), delta(finish="stop")])
    session = FakeSession([first, second])
    events = list(own_api.OwnAPIClient(cfg=dict(CONFIG), session=session)
                  .stream_chat([{"role": "user", "content": "hi"}]))
    assert "stream_options" in session.calls[0]["json"]
    assert "stream_options" not in session.calls[1]["json"]
    assert events[-1]["text"] == "работает"


# --------------------------------------------------------------------------
# Test connection + the convenience wrapper
# --------------------------------------------------------------------------

def test_test_connection_reports_latency_and_leaves_the_store_alone(stored):
    response = FakeResponse(json_data={"choices": [{"message": {"content": "ok"}}]})
    result = client([response]).test_connection()
    assert result["ok"] is True and result["reply"] == "ok"
    assert result["model"] == CONFIG["model"] and isinstance(result["ms"], int)
    # The route decides whether the outcome is remembered: a client that writes
    # to the config by itself would also write for a dry run from the panel.
    assert stored["own_api"].get("last_test") is None


def test_test_connection_surfaces_a_bad_key(stored):
    with pytest.raises(OwnAPIError) as info:
        client([FakeResponse(status_code=402, body='{"error":{"message":"insufficient quota"}}')]
               ).test_connection()
    assert info.value.code == "payment" and "credits" in info.value.message


def test_stream_turn_appends_the_new_message_to_the_history(stored):
    session = FakeSession([FakeResponse(lines=[delta("Ответ"), delta(finish="stop")])])
    history = [{"role": "user", "text": "раньше"}, {"role": "assistant", "text": "раньше ответ"}]
    events = list(own_api.stream_turn(history, "новый вопрос", cfg=dict(CONFIG),
                                      client=own_api.OwnAPIClient(cfg=dict(CONFIG), session=session)))
    body = session.calls[0]["json"]
    assert [item["role"] for item in body["messages"]] == ["user", "assistant", "user"]
    assert body["messages"][-1]["content"] == "новый вопрос"
    assert events[-1]["text"] == "Ответ"


def test_stream_turn_without_a_config_says_what_to_fill_in(stored):
    stored["own_api"]["api_key"] = ""
    with pytest.raises(OwnAPIError) as info:
        list(own_api.stream_turn([], "привет"))
    assert info.value.code == "no_key" and "Config" in info.value.message


def test_apply_patch_works_on_an_empty_store():
    cfg = own_api.apply_patch({}, {"provider": "custom", "base_url": "http://127.0.0.1:11434/v1"})
    assert cfg["provider"] == "custom" and cfg["base_url"] == "http://127.0.0.1:11434/v1"
    assert cfg["api_key"] == ""
    assert cfg["models"] == []
    assert cfg["last_test"] is None
    # the provider's own base_url is applied when the patch omits one
    assert (own_api.apply_patch({}, {"provider": "groq"})["base_url"]
            == own_api.PROVIDERS["groq"]["base_url"])
