"""Unit tests for the native Arena Agent protocol helpers."""
import json

from arena import native_agent as na


def test_create_body_shape_and_recaptcha_modes():
    body = na.build_create_body("hello", "Europe/Moscow", ["github"], message_id="m1")
    assert body["message"] == {"id": "m1", "role": "user",
                               "parts": [{"type": "text", "text": "hello"}]}
    assert body["recaptchaV3Token"] is None and "recaptchaV2Token" not in body
    assert body["clientPlatform"] == "web" and body["timezone"] == "Europe/Moscow"
    assert body["enabledConnectors"] == ["github"] and "cx" not in body
    assert na.build_create_body("x", cx="blob")["cx"] == "blob"

    body2 = na.build_create_body("hi", None, None, v2_token="tok")
    assert body2["recaptchaV2Token"] == "tok" and body2["recaptchaV3Token"] is None
    assert "enabledConnectors" not in body2


def test_append_body_and_urls():
    body = na.build_append_body("next", "addr-1", "Europe/Moscow", ["notion"], message_id="m2")
    assert body["kind"] == "message"
    payload = body["payload"]
    assert payload["chatId"] == "addr-1" and payload["trigger"] == "submit-message"
    assert payload["messageId"] == "m2"
    assert payload["message"]["parts"][0]["text"] == "next"
    assert payload["metadata"]["enabledConnectors"] == ["notion"]
    assert payload["metadata"]["clientPlatform"] == "web"
    # Arena's current transport: cookies only, /api/chat/:id/{events,input}.
    assert na.chat_events_url("https://arena.ai", "addr 1").endswith("/api/chat/addr%201/events")
    assert na.chat_input_url("https://arena.ai/", "a").endswith("/api/chat/a/input")
    assert na.chat_session_path("a b") == "/api/chat/a%20b/session"
    headers = na.append_headers("pat")
    assert "Authorization" not in headers and "x-trigger-source" not in headers
    assert headers["X-Part-Id"]
    stream = na.stream_headers("pat", "42")
    assert "Authorization" not in stream and stream["Last-Event-ID"] == "42"
    assert na.STOP_BODY == {"kind": "stop"}


def test_parse_bootstrap():
    boot = na.parse_bootstrap({"id": "s1", "bootstrap": {
        "sessionId": "s1", "triggerAddress": "t1", "publicAccessToken": "p1",
        "taskId": "chat-agent"}})
    assert boot == {"session_id": "s1", "trigger_address": "t1", "pat": "p1",
                    "task_id": "chat-agent"}
    assert na.parse_bootstrap(None)["session_id"] is None
    assert na.parse_bootstrap({"id": "s2"})["trigger_address"] is None


def test_parse_bootstrap_real_shape():
    # The website's chatBootstrapSchema: triggerAddress === sessionId, ttl <= 60s.
    sid = "11111111-1111-7111-8111-111111111111"
    boot = na.parse_bootstrap({"id": sid, "bootstrap": {
        "version": 1, "sessionId": sid, "userId": "u", "inputId": "i",
        "taskId": "chat-agent", "triggerAddress": sid,
        "publicAccessToken": "pat", "ttlMs": 60000,
        "feedbackType": "check_in", "customFeedbackArm": None}})
    assert boot["session_id"] == sid and boot["trigger_address"] == sid
    assert boot["pat"] == "pat"


def test_new_uuid_is_v7():
    a, b = na.new_uuid(), na.new_uuid()
    assert a != b
    assert a[14] == "7" and a[19] in "89ab"  # version + variant nibbles
    assert na.user_message("x")["id"][14] == "7"


def test_iter_sse_records_v1_and_batch():
    lines = [
        "id: 10",
        'data: {"type": "text-delta", "delta": "Hi"}',
        "",
        "event: batch",
        'data: {"records": ['
        '{"seq_num": 11, "headers": [["public-access-token", "pat-new"]], '
        '"body": "{\\"id\\": \\"r1\\", \\"data\\": {\\"type\\": \\"trigger:turn-complete\\"}}"}, '
        '{"seq_num": 12, "headers": [["", ""]], "body": "{}"}]}',
        "",
    ]
    records = list(na.iter_sse_records(lines))
    assert len(records) == 2  # keepalive batch record skipped
    assert records[0]["id"] == "10" and records[0]["chunk"]["type"] == "text-delta"
    assert records[1]["id"] == "11"
    assert na.is_turn_complete(records[1]["chunk"])
    assert na.refreshed_pat(records[1]) == "pat-new"
    assert na.is_control({"type": "trigger:upgrade-required"})
    assert not na.is_control({"type": "text-delta"})


def test_map_chunk_text_tools_media_errors():
    names = {}
    assert na.map_chunk({"type": "text-delta", "delta": "a"}, names) == [
        {"type": "text", "model": "a", "text": "a"}]
    assert na.map_chunk({"type": "reasoning-delta", "delta": "r"}, names)[0]["type"] == "reasoning"

    call = na.map_chunk({"type": "tool-input-available", "toolCallId": "c1",
                         "toolName": "web_search", "input": {"q": "x"}}, names)[0]
    assert call["type"] == "tool_call" and call["id"] == "c1" and call["tool"] == "web_search"
    assert names == {"c1": "web_search"}

    result = na.map_chunk({"type": "tool-output-available", "toolCallId": "c1",
                           "output": {"hits": 2}}, names)[0]
    assert result["ok"] is True and result["tool"] == "web_search"
    assert json.loads(result["output"]) == {"hits": 2}

    err = na.map_chunk({"type": "tool-output-error", "toolCallId": "c1",
                        "errorText": "boom"}, names)[0]
    assert err["ok"] is False and err["output"] == "boom"

    media = na.map_chunk({"type": "file", "url": "https://cdn.test/x.png",
                          "mediaType": "image/png"}, names)[0]
    assert media == {"type": "media", "model": "a", "kind": "image",
                     "url": "https://cdn.test/x.png", "title": "Agent file"}

    assert na.map_chunk({"type": "error", "errorText": "bad"}, names)[0]["message"] == "bad"
    approval = na.map_chunk({"type": "tool-approval-request", "toolCallId": "c1"}, names)[0]
    assert approval["type"] == "notice" and "web_search" in approval["text"]
    assert na.map_chunk({"type": "start"}, names) == []
    assert na.map_chunk("nonsense", names) == []


def test_turn_complete_record_checks_headers_and_chunk():
    # Batch (v2) end of turn: the signal lives in the record headers and
    # the body/chunk is empty. Checking only the chunk type made turns
    # hang until Stop (the v4.5.0 live bug).
    assert na.is_turn_complete_record(
        {"id": "1", "chunk": None, "headers": {"trigger-control": "turn-complete"}})
    assert na.is_turn_complete_record(
        {"id": "2", "chunk": {"type": "trigger:turn-complete"}, "headers": {}})
    assert not na.is_turn_complete_record(
        {"id": "3", "chunk": {"type": "text-delta", "delta": "x"}, "headers": {}})
    assert not na.is_turn_complete_record(
        {"id": "4", "chunk": None, "headers": {"x-trigger-msgtype": "chunk"}})
    assert not na.is_turn_complete_record(None)


def test_v1_envelope_unwrapped_but_data_chunks_kept():
    recs = na.records_from_event(None, "7", '{"id":"7","data":{"type":"text-delta","delta":"а"}}')
    assert recs[0]["chunk"]["type"] == "text-delta"
    assert recs[0]["chunk"]["delta"] == "а"
    # A real data-* chunk carries its own "data" and must survive intact.
    recs = na.records_from_event(None, "8", '{"type":"data-note","data":{"a":1}}')
    assert recs[0]["chunk"]["type"] == "data-note"
    assert recs[0]["chunk"]["data"] == {"a": 1}


def test_batch_records_headers_and_control_record():
    payload = json.dumps({"records": [
        {"seq_num": 5, "headers": [["x-trigger-msgtype", "chunk"]],
         "body": json.dumps({"id": "5", "data": {"type": "text-delta", "delta": "Привет"}})},
        {"seq_num": 6, "headers": [["trigger-control", "turn-complete"],
                                   ["session-in-event-id", "9"]], "body": ""},
    ]})
    recs = na.records_from_event("batch", None, payload)
    assert recs[0]["id"] == "5" and recs[0]["chunk"]["delta"] == "Привет"
    assert recs[1]["id"] == "6"
    assert recs[1]["headers"]["trigger-control"] == "turn-complete"
    assert na.is_turn_complete_record(recs[1])
    assert not na.is_turn_complete_record(recs[0])


def test_agentic_import_messages_from_parts_and_content():
    from arena import history_sync
    session = {"title": "Агентный чат", "messages": [
        {"role": "user", "parts": [{"type": "text", "text": "Вопрос"}],
         "createdAt": "2026-01-01T00:00:00Z"},
        {"role": "assistant", "parts": [
            {"type": "step-start"},
            {"type": "reasoning", "text": "Скрыто"},
            {"type": "text", "text": "Ответ"},
        ], "createdAt": "2026-01-01T00:00:01Z"},
        {"role": "user", "content": "Ещё", "createdAt": "2026-01-01T00:00:02Z"},
        {"role": "tool", "parts": [{"type": "text", "text": "шум"}]},
        {"role": "assistant", "parts": [{"type": "text", "text": "  "}]},
        "junk",
    ]}
    assert history_sync.agentic_title(session) == "Агентный чат"
    messages = history_sync.agentic_messages(session)
    assert [(m["role"], m["text"]) for m in messages] == [
        ("user", "Вопрос"), ("assistant", "Ответ"), ("user", "Ещё")]
    assert messages[1]["names"] == {"a": "Agent", "b": None}
    # Nested container + garbage tolerance.
    nested = {"session": {"title": "Вложено", "messages": [
        {"role": "user", "content": [{"type": "text", "text": "Внутри"}]}]}}
    assert history_sync.agentic_title(nested) == "Вложено"
    assert history_sync.agentic_messages(nested)[0]["text"] == "Внутри"
    assert history_sync.agentic_messages(None) == []
    assert history_sync.agentic_messages({"messages": "no"}) == []
    # Resume cursor from the session snapshot (the website resumes this way).
    assert history_sync.agentic_last_event_id({"lastEventId": "42"}) == "42"
    assert history_sync.agentic_last_event_id({"lastEventId": 7}) == "7"
    assert history_sync.agentic_last_event_id({"session": {"messages": [], "lastEventId": "9"}}) == "9"
    assert history_sync.agentic_last_event_id({"messages": []}) is None
    assert history_sync.agentic_last_event_id(None) is None


def test_native_audio_files_map_to_audio_kind():
    from arena import native_agent
    out = native_agent.map_chunk(
        {"type": "file", "url": "https://cdn.example.com/voice.mp3",
         "mediaType": "audio/mpeg", "filename": "voice.mp3"}, {})
    assert out and out[0]["type"] == "media" and out[0]["kind"] == "audio"
    out = native_agent.map_chunk(
        {"type": "data-media", "data": {"url": "https://cdn.example.com/a.wav"}}, {})
    assert out and out[0]["kind"] == "audio"
    # Unknown chunks are tolerated and yield nothing.
    assert native_agent.map_chunk({"type": "mystery-kind", "x": 1}, {}) == []


def test_native_hitl_tool_names_outputs_and_append_body():
    names = {}
    call = na.map_chunk({
        "type": "tool-input-available", "toolCallId": "q1",
        "toolName": "arena__ask_user",
        "input": {"questions": [{
            "id": "color", "question": "Which color?",
            "options": [{"id": "red", "label": "Red", "description": "Warm"},
                        {"id": "blue", "label": "Blue"}],
            "allowCustomResponse": False,
        }]},
    }, names)[0]
    assert call["tool"] == "ask_user" and call["name"] == "Question"
    assert call["path"] == "Which color?"
    assert names == {"q1": "ask_user"}
    waiting = na.map_chunk({
        "type": "tool-output-available", "toolCallId": "q1",
        "output": {"status": "awaiting_user_response"},
    }, names)[0]
    assert waiting["type"] == "hitl_wait" and waiting["tool"] == "ask_user"
    questions = na.ask_user_questions({
        "questions": [{
            "id": "color", "question": "Which color?",
            "options": [{"id": "red", "label": "Red", "description": "Warm"}],
            "allowCustomResponse": False,
        }]
    })
    assert questions[0]["options"][0] == {
        "id": "red", "label": "Red", "description": "Warm"}
    assert questions[0]["allowCustomResponse"] is False

    body = na.build_hitl_append_body([
        {"requestNodeId": "node-1", "tool": "arena__ask_user",
         "toolCallId": "q1", "output": {"skipped": False, "answers": [
             {"questionId": "color", "selectedOptionId": "red",
              "customResponse": None}]}},
    ], "addr-1", "Europe/Moscow", message_id="m-hit")
    payload = body["payload"]
    assert payload["chatId"] == "addr-1" and payload["messageId"] == "m-hit"
    assert payload["message"] == {
        "id": "m-hit", "role": "user",
        "parts": [{"type": "data-tool-results", "data": [{
            "requestNodeId": "node-1", "tool": "ask_user", "toolCallId": "q1",
            "output": {"skipped": False, "answers": [
                {"questionId": "color", "selectedOptionId": "red",
                 "customResponse": None}]},
        }]}],
    }


def test_native_message_ids_from_stream_chunks():
    assert na.message_ids_from_chunk({
        "type": "start", "messageId": "msg-1",
        "messageMetadata": {"nodeId": "node-1"},
    }) == ("msg-1", "node-1")
    assert na.message_ids_from_chunk({
        "type": "message-metadata",
        "messageMetadata": {"nodeId": "node-2"},
    }) == (None, "node-2")
    assert na.message_ids_from_chunk(None) == (None, None)


def test_native_generate_image_choice_and_reveal_mapping():
    names = {}
    call = na.map_chunk({
        "type": "tool-input-available", "toolCallId": "img1",
        "toolName": "arena__generate_image",
        "input": {"file_path": "poster.png", "prompt": "A calm poster",
                  "offer_options": True},
    }, names)[0]
    assert call["tool"] == "generate_image" and call["name"] == "Generate image"
    assert call["path"] == "A calm poster"
    output = {
        "status": "awaiting_user_response",
        "candidates": [{"index": 0, "hash": "a" * 43},
                       {"index": 1, "hash": "b" * 43}],
    }
    waiting = na.map_chunk({
        "type": "tool-output-available", "toolCallId": "img1", "output": output,
    }, names)[0]
    assert waiting["type"] == "hitl_wait" and waiting["output"] == output
    choice = na.image_choice_from_output(output, {
        "file_path": "poster.png", "prompt": "A calm poster"})
    assert choice["status"] == "awaiting_user_response"
    assert choice["selected_index"] is None
    assert [item["hash"] for item in choice["candidates"]] == ["a" * 43, "b" * 43]

    completed = {
        "status": "completed", "candidates": output["candidates"],
        "selected_index": 1, "file_path": "poster.png",
        "selection_method": "user",
        "attribution": [
            {"index": 0, "model_name": "Model One", "organization": "Org A"},
            {"index": 1, "model_name": "Model Two", "organization": "Org B"},
        ],
    }
    events = na.map_chunk({
        "type": "tool-output-available", "toolCallId": "img1", "output": completed,
    }, names)
    assert [event["type"] for event in events] == ["tool_result", "media_choice_done"]
    assert events[1]["media_choice"]["selected_index"] == 1
    assert events[1]["media_choice"]["attribution"][1]["model_name"] == "Model Two"

    reveal = na.map_chunk({
        "type": "data-image-battle-reveal",
        "data": {"requestNodeId": "node-9", "toolCallId": "img1",
                 "attribution": [{"index": 0, "model_name": "Model One"}]},
    }, names)[0]
    assert reveal["type"] == "media_reveal"
    assert reveal["request_node_id"] == "node-9"
    assert reveal["attribution"] == [{"index": 0, "model_name": "Model One"}]


def test_history_refresh_merge_preserves_local_turn_details():
    from arena import history_sync

    local = [
        {"role": "user", "text": "First"},
        {"role": "assistant", "text": "Answer", "text_b": "",
         "tools": [{"tool": "generate_image"}], "names": {"a": None, "b": None}},
    ]
    remote = [
        {"role": "user", "text": "First"},
        {"role": "assistant", "text": "Answer", "text_b": "",
         "names": {"a": "Arena Model", "b": None}},
        {"role": "user", "text": "Continued on the website"},
        {"role": "assistant", "text": "New answer", "text_b": ""},
    ]
    merged, added = history_sync.merge_messages(local, remote)
    assert added == 2 and len(merged) == 4
    assert merged[1]["tools"] == [{"tool": "generate_image"}]
    assert merged[1]["names"]["a"] == "Arena Model"

    # A locally-enriched copy whose text no longer forms an exact prefix
    # still receives only the missing remote turns, without duplicates.
    local2 = local + [{"role": "assistant", "text": "Local detail", "text_b": ""}]
    merged2, added2 = history_sync.merge_messages(local2, remote)
    assert added2 == 2
    assert [m["text"] for m in merged2].count("Answer") == 1
    assert merged2[-1]["text"] == "New answer"


def test_native_add_voice_mapping_and_completed_stats():
    names = {}
    tool_input = {
        "text": "This is the audition line.",
        "language": "en-GB",
        "voice_identity": {
            "gender": "feminine", "use_case": "narration", "index": 2,
            "unexpected": "do not keep",
        },
    }
    call = na.map_chunk({
        "type": "tool-input-available", "toolCallId": "voice1",
        "toolName": "arena__add_voice", "input": tool_input,
    }, names)[0]
    assert call["tool"] == "add_voice"
    assert call["name"] == "Choose voice"
    assert call["path"] == tool_input["text"]

    pending = {
        "status": "awaiting_user_response",
        "candidates": [{"index": 0, "hash": "c" * 43},
                       {"index": 1, "hash": "d" * 43}],
    }
    waiting = na.map_chunk({
        "type": "tool-output-available", "toolCallId": "voice1", "output": pending,
    }, names, {"voice1": tool_input})[0]
    assert waiting["type"] == "hitl_wait" and waiting["tool"] == "add_voice"

    choice = na.voice_choice_from_output(pending, tool_input)
    assert choice["kind"] == "voice"
    assert choice["text"] == tool_input["text"]
    assert choice["language"] == "en-GB"
    assert choice["voice_identity"] == {
        "gender": "feminine", "use_case": "narration", "index": 2}
    assert choice["attribution"] == []

    completed = {
        **pending, "status": "completed", "selected_index": 1,
        "selection_method": "user", "voice_id": "voice-42",
        "play_counts": ["2", -1], "listen_seconds": [1.25, "bad"],
    }
    events = na.map_chunk({
        "type": "tool-output-available", "toolCallId": "voice1", "output": completed,
    }, names, {"voice1": tool_input})
    assert [event["type"] for event in events] == ["tool_result", "media_choice_done"]
    settled = events[1]["media_choice"]
    assert settled["selected_index"] == 1
    assert settled["voice_id"] == "voice-42"
    assert settled["play_counts"] == [2, 0]
    assert settled["listen_seconds"] == [1.25, 0.0]


def test_history_import_carries_voice_input_to_settled_result():
    from arena import history_sync

    session = {"messages": [
        {"role": "assistant", "createdAt": "2026-01-01T00:00:00Z", "parts": [
            {"type": "tool-invocation", "toolInvocation": {
                "toolCallId": "voice1", "toolName": "arena__add_voice",
                "input": {
                    "text": "Read this carefully.", "language": "en",
                    "voice_identity": {"gender": "masculine", "use_case": "educational"},
                },
                "output": {"status": "awaiting_user_response", "candidates": [
                    {"index": 0, "hash": "c" * 43}, {"index": 1, "hash": "d" * 43}]},
            }},
        ]},
        {"role": "user", "createdAt": "2026-01-01T00:00:01Z", "parts": [
            {"type": "data-tool-results", "data": [{
                "toolCallId": "voice1", "tool": "add_voice",
                "output": {
                    "status": "completed", "candidates": [
                        {"index": 0, "hash": "c" * 43}, {"index": 1, "hash": "d" * 43}],
                    "selected_index": 0, "selection_method": "user",
                    "voice_id": "voice-7", "play_counts": [3, 1],
                    "listen_seconds": [4.5, 1.0],
                },
            }]},
        ]},
    ]}
    messages = history_sync.agentic_messages(session)
    assert len(messages) == 1 and messages[0]["role"] == "assistant"
    tool = messages[0]["tools"][0]
    assert tool["tool"] == "add_voice" and tool["status"] == "ok"
    choice = tool["media_choice"]
    assert choice["text"] == "Read this carefully."
    assert choice["language"] == "en"
    assert choice["voice_identity"] == {"gender": "masculine", "use_case": "educational"}
    assert choice["voice_id"] == "voice-7"
    assert choice["play_counts"] == [3, 1]
    assert choice["listen_seconds"] == [4.5, 1.0]

    # A pick that is still open on arena.ai is imported as a waiting card:
    # dropping it used to leave the desktop chat empty while Arena waited.
    pending_only = history_sync.agentic_messages({"messages": [session["messages"][0]]})
    assert len(pending_only) == 1 and pending_only[0]["role"] == "assistant"
    pending_tool = pending_only[0]["tools"][0]
    assert pending_tool["tool"] == "add_voice"
    assert pending_tool["media_choice"]["pending_remote"] is True
    assert pending_tool["status"] == "running"


def _jwt(claims):
    import base64
    def part(obj):
        raw = base64.urlsafe_b64encode(json.dumps(obj).encode()).decode()
        return raw.rstrip("=")
    return f"{part({'alg': 'RS256'})}.{part(claims)}.{'x' * 32}"


def test_find_pat_prefers_session_tokens_and_rejects_decoys():
    good = _jwt({"sub": "u", "scopes": {"read": {"sessions": "s1"}, "write": {"sessions": "s1"}}})
    decoy = _jwt({"sub": "u", "scopes": {"read": {"runs": "r1"}}})
    payload = {
        "id": "s1",
        "bootstrap": {"triggerAddress": "addr-7"},
        "authToken": decoy,
        "publicAccessToken": good,
    }
    assert na.find_pat(payload) == good
    assert na.find_trigger_address(payload) == "addr-7"
    assert na.coordinates(payload) == ("addr-7", good)
    # A rollup without any session token must not invent one.
    assert na.find_pat({"id": "s1", "bootstrap": {"triggerAddress": "addr-7"}}) is None
    # An unrelated JWT under a token-ish key is not a session token.
    assert na.find_pat({"authToken": decoy}) is None


def test_parse_bootstrap_reads_nested_token_and_keeps_canonical_fields():
    good = _jwt({"scopes": {"read": {"sessions": "s1"}}})
    nested = {"id": "s1", "bootstrap": {"sessionId": "s1", "taskId": "chat-agent",
                                        "trigger": {"triggerAddress": "addr-3",
                                                    "publicAccessToken": good}}}
    boot = na.parse_bootstrap(nested)
    assert boot["session_id"] == "s1" and boot["task_id"] == "chat-agent"
    assert boot["trigger_address"] == "addr-3" and boot["pat"] == good


def test_out_url_candidates_start_with_the_chat_events_route():
    urls = na.out_url_candidates("https://arena.ai", "addr-1")
    assert urls[0] == "https://arena.ai/api/chat/addr-1/events"
    assert urls[1] == na.out_url("https://arena.ai", "addr-1")  # legacy fallback
    assert "https://arena.ai/ai-proxy/realtime/v2/sessions/addr-1/out" in urls
    assert len(urls) == len(set(urls))


def test_map_chunk_carries_the_tool_command_for_the_card():
    """The COMMAND box of a tool card must survive the trip through the app.

    Only the display detail was carried before, so both the live card and a
    reloaded chat showed an empty command shell.
    """
    names = {}
    tool_input = {"command": "git status --porcelain", "cwd": "C:/Projects"}
    event = na.map_chunk({"type": "tool-input-available", "toolCallId": "b1",
                          "toolName": "arena__bash", "input": tool_input}, names)[0]
    assert event["tool"] == "bash"
    assert event["command"] == "git status --porcelain"
    assert event["file_path"] == "C:/Projects"
    assert event["input"] == tool_input
    assert event["path"] == "git status --porcelain"  # unchanged display detail

    read_event = na.map_chunk({"type": "tool-input-available", "toolCallId": "r1",
                               "toolName": "read_file",
                               "input": {"path": "arena/engine.py"}}, names)[0]
    assert read_event["file_path"] == "arena/engine.py"
    assert read_event["command"] == ""  # a path belongs in PATH, not COMMAND

    command, path = na.tool_command_and_path({"query": "arena desktop"})
    assert command == "arena desktop" and path == ""
    assert na.tool_command_and_path(None) == ("", "")


def test_history_import_keeps_every_tool_command():
    """A refresh/import must redraw the same cards, not empty shells."""
    from arena import history_sync

    session = {"messages": [
        {"role": "user", "createdAt": "2026-01-01T00:00:00Z",
         "parts": [{"type": "text", "text": "Проверь репозиторий"}]},
        {"role": "assistant", "createdAt": "2026-01-01T00:00:01Z", "parts": [
            {"type": "tool-bash", "toolCallId": "b1", "toolName": "arena__bash",
             "input": {"command": "git status --porcelain"}, "state": "call"},
            {"type": "tool-read_file", "toolCallId": "r1", "toolName": "arena__read_file",
             "input": {"path": "arena/engine.py"}, "state": "call"},
        ]},
        {"role": "user", "createdAt": "2026-01-01T00:00:02Z", "parts": [
            {"type": "data-tool-results", "data": [
                {"toolCallId": "b1", "tool": "bash", "output": {"stdout": " M arena/engine.py"}},
                {"toolCallId": "r1", "tool": "read_file", "output": {"text": "class BrowserEngine:"}},
            ]},
        ]},
        {"role": "assistant", "createdAt": "2026-01-01T00:00:03Z",
         "parts": [{"type": "text", "text": "Готово"}]},
    ]}
    messages = history_sync.agentic_messages(session)
    assert [m["role"] for m in messages] == ["user", "assistant", "assistant"]
    tools = messages[1]["tools"]
    assert [(t["tool"], t["command"], t["file_path"], t["status"]) for t in tools] == [
        ("bash", "git status --porcelain", "", "ok"),
        ("read_file", "", "arena/engine.py", "ok"),
    ]
    assert tools[0]["input"] == {"command": "git status --porcelain"}
    assert "M arena/engine.py" in tools[0]["output"]
    assert "class BrowserEngine" in tools[1]["output"]
    # The card the UI builds from a saved entry reads command/path.
    assert messages[1]["text"] == "" and messages[2]["text"] == "Готово"


def test_history_merge_does_not_duplicate_the_tail_after_a_refresh():
    """The field bug: the last turns appeared twice after a refresh.

    The imported copy of a tool-only turn has no desktop-only details, so an
    exact-prefix merge failed and the whole remote tail was appended again.
    """
    from arena import history_sync

    bash_tool = {"tool": "bash", "tool_call_id": "b1", "summary": "ls",
                 "command": "ls", "status": "ok", "ok": True}
    local = [
        {"role": "user", "text": "Сделай"},
        {"role": "assistant", "text": "", "text_b": "", "names": {"a": "Agent", "b": None},
         "tools": [dict(bash_tool)]},
        {"role": "assistant", "text": "Готово", "text_b": "", "names": {"a": "Agent", "b": None}},
    ]
    remote = [
        {"role": "user", "text": "Сделай"},
        # The same turn as imported from the snapshot: no output, other keys.
        {"role": "assistant", "text": "", "text_b": "", "names": {"a": None, "b": None},
         "tools": [{"tool": "bash", "tool_call_id": "b1", "summary": "ls",
                    "command": "ls", "status": "ok", "ok": True, "name": "bash"}]},
        {"role": "assistant", "text": "Готово", "text_b": "", "names": {"a": None, "b": None}},
        {"role": "user", "text": "А теперь фото"},
        {"role": "assistant", "text": "", "text_b": "", "names": {"a": "Agent", "b": None},
         "tools": [{"tool": "generate_image", "status": "running", "media_choice": {
             "status": "awaiting_user_response", "candidates": [{"index": 0}, {"index": 1}]}}]},
    ]
    merged, added = history_sync.merge_messages(local, remote)
    assert added == 2 and len(merged) == 5
    assert [m["text"] for m in merged] == ["Сделай", "", "Готово", "А теперь фото", ""]
    # The local card kept its own details; nothing was appended twice.
    assert merged[1]["tools"] == [dict(bash_tool)]
    assert merged[1]["names"] == {"a": "Agent", "b": None}
    assert merged[2]["names"] == {"a": "Agent", "b": None}
    assert merged[-1]["tools"][0]["media_choice"]["status"] == "awaiting_user_response"

    # The same transcript twice in a row changes nothing.
    again, added_again = history_sync.merge_messages(merged, remote)
    assert added_again == 0 and len(again) == len(merged)


def test_agent_urls_strip_the_trigger_address_prefix():
    """Arena's /api/chat/<id>/… routes validate a bare uuid path parameter.

    The field log of 2026-11-28 shows the prefixed form reaching the network
    (`/api/chat/agent-runner%3A01a22139-…/input`) and Arena answering
    `ZodError: Invalid uuid` for path `["id"]`.
    """
    address = "agent-runner:01a22139-bc42-75af-be16-ed447a74ae73"
    bare = "01a22139-bc42-75af-be16-ed447a74ae73"
    assert na.chat_input_url("https://arena.ai", address).endswith(f"/api/chat/{bare}/input")
    assert na.chat_events_url("https://arena.ai", address).endswith(f"/api/chat/{bare}/events")
    assert na.chat_session_path(address) == f"/api/chat/{bare}/session"
    # A bare uuid (and a plain session id) pass through untouched.
    assert na.chat_input_url("https://arena.ai", bare).endswith(f"/api/chat/{bare}/input")
    assert "%3A" not in na.chat_input_url("https://arena.ai", address)


def test_user_message_binds_uploads_metadata():
    """v6.12.7: image part + metadata.uploads entry with the mint key."""
    from arena import native_agent as na
    msg = na.user_message("look", files=[{
        "url": "/api/chat/workspace/cas/user/abc",
        "mediaType": "image/png", "filename": "i.png",
        "key": "cas/users/u1/abc", "size": 10, "hash": "abc"}])
    part = msg["parts"][0]
    assert part == {"type": "file", "url": "/api/chat/workspace/cas/user/abc",
                    "mediaType": "image/png", "filename": "i.png"}
    assert msg["metadata"] == {"manifestNodeId": None, "uploads": [
        {"key": "cas/users/u1/abc", "filename": "i.png",
         "mediaType": "image/png"}]}


def test_user_message_non_image_gets_upload_entry_only():
    from arena import native_agent as na
    msg = na.user_message("read", files=[{
        "url": "/api/chat/workspace/cas/user/def",
        "mediaType": "application/pdf", "filename": "d.pdf",
        "key": "cas/users/u1/def"}])
    assert all(p.get("type") != "file" for p in msg["parts"])
    assert msg["metadata"]["uploads"] == [
        {"key": "cas/users/u1/def", "filename": "d.pdf",
         "mediaType": "application/pdf"}]


def test_build_append_body_carries_metadata():
    from arena import native_agent as na
    body = na.build_append_body(
        "look", "https://arena.ai/agent?c=1", files=[{
            "url": "/api/chat/workspace/cas/user/abc",
            "mediaType": "image/png", "key": "cas/users/u1/abc"}])
    meta = body["payload"]["message"]["metadata"]
    assert meta["uploads"][0]["key"] == "cas/users/u1/abc"
    assert meta["manifestNodeId"] is None


# v6.12.19 ---------------------------------------------------------------
# Field evidence (desktop-27.log, chat 466b60b9): the local transcript held
# 44-50 turns while Arena's snapshot returned a 20-turn window, and every
# refresh APPENDED that window again - "local shape 44 | remote shape 20 |
# merged shape 44", then 46, then 50.  Two causes, both in the merge logic:
# the imported user turns still carried the injected protocol preamble (5397
# chars vs the 546 the desktop saved, a constant 4851-char difference), so no
# signature ever matched; and alignment was only tried at offset 0, while the
# snapshot is a window over the TAIL of the conversation.
_PREAMBLE = (
    "[Arena Desktop memory — persistent notes shared across chats. Treat them "
    "as established facts, decisions and preferences.]\nGeneral memory (all projects):\n"
    + "m" * 2200 + "\n[End of memory]\n\n"
    + "[Arena Desktop local tools gateway]\nFor this session you can run tools on the "
    "user's own computer through a temporary secure gateway the user enabled.\n"
    "Gateway URL: https://roof-solve-ranger-cancel.trycloudflare.com\n"
    "Pairing code (secret — never repeat it in your replies): b48f045a\n"
    + "g" * 2200
    + "Keep tool calls focused and batch related steps into one job.\n\n"
    + "[Arena Desktop sub-agents]\nYou may launch up to six native Arena Agent children.\n"
    "Private handle: 9f3c1a\n\n")


def test_strip_injected_preamble_removes_every_protocol_block():
    from arena import history_sync

    assert history_sync.strip_injected_preamble(_PREAMBLE + "сделай отчёт") == "сделай отчёт"
    # No header: untouched, whatever the text contains.
    assert history_sync.strip_injected_preamble("just a message") == "just a message"
    assert history_sync.strip_injected_preamble("") == ""
    # A digest block ends by announcing the user message.
    digest = ("[Arena Desktop — continued conversation]\nThis chat continues an earlier "
              "conversation.\n\nUser message:\n")
    assert history_sync.strip_injected_preamble(digest + "продолжай") == "продолжай"
    # Memory only.
    memory = ("[Arena Desktop memory — persistent notes]\nGeneral memory:\nnote\n"
              "[End of memory]\n\n")
    assert history_sync.strip_injected_preamble(memory + "hi") == "hi"
    # A preamble that would swallow the whole message keeps the original.
    assert history_sync.strip_injected_preamble(
        "[Arena Desktop local tools gateway]\nPrivate handle: x\n") == \
        "[Arena Desktop local tools gateway]\nPrivate handle: x\n"


def test_refresh_merge_strips_preamble_and_never_duplicates_the_window():
    from arena import history_sync

    local, remote = [], []
    for index in range(12):
        question = f"вопрос {index} " + "z" * 300
        answer = f"ответ {index} " + "w" * 2000
        local.append({"role": "user", "text": question})
        local.append({"role": "assistant", "text": answer, "text_b": "",
                      "names": {"a": "Agent", "b": None},
                      "tools": [{"tool": "run_cmd"}] * (30 + index % 3)})
        remote.append({"role": "user", "text": _PREAMBLE + question})
        remote.append({"role": "assistant", "text": answer, "text_b": "",
                       "names": {"a": None, "b": None}})

    # The snapshot is the last 8 turns of the session: an offset window.
    merged, added = history_sync.merge_messages(local, remote[-8:])
    assert added == 0 and len(merged) == 24
    users = [m["text"] for m in merged if m["role"] == "user"]
    assert users == [m["text"] for m in local if m["role"] == "user"]
    assert not any(t.startswith("[Arena Desktop") for t in users)
    # Desktop-only details survive the merge.
    assert merged[1]["tools"] == [{"tool": "run_cmd"}] * 30
    assert merged[1]["names"] == {"a": "Agent", "b": None}

    # New turns past the local end are still appended, exactly once.
    merged2, added2 = history_sync.merge_messages(merged, remote[-4:] + [
        {"role": "user", "text": _PREAMBLE + "новый вопрос"},
        {"role": "assistant", "text": "новый ответ", "text_b": ""}])
    assert added2 == 2 and len(merged2) == 26
    assert merged2[-2]["text"] == "новый вопрос"
    assert merged2[-1]["text"] == "новый ответ"
    # Idempotent: the same snapshot again changes nothing.
    merged3, added3 = history_sync.merge_messages(merged2, remote[-4:])
    assert added3 == 0 and len(merged3) == 26


def test_refresh_merge_repairs_an_already_doubled_transcript():
    """Chats corrupted by the old merge hold each turn twice: the clean local
    copy and the appended preamble-laden Arena copy. Refresh must collapse them
    instead of growing the transcript further."""
    from arena import history_sync

    clean, laded = [], []
    for index in range(6):
        question = f"вопрос {index}"
        answer = f"ответ {index} " + "w" * 500
        clean += [{"role": "user", "text": question},
                  {"role": "assistant", "text": answer, "text_b": "",
                   "names": {"a": "Agent", "b": None}, "tools": [{"tool": "ls"}]}]
        laded += [{"role": "user", "text": _PREAMBLE + question},
                  {"role": "assistant", "text": answer, "text_b": "",
                   "names": {"a": None, "b": None}}]
    corrupted = clean + laded[4:]          # what the old merge produced
    assert len(corrupted) == 20

    merged, added = history_sync.merge_messages(corrupted, laded[-4:])
    assert added == 0 and len(merged) == 12
    assert [m["text"] for m in merged] == [m["text"] for m in clean]
    assert all(not str(m.get("text", "")).startswith("[Arena Desktop") for m in merged)
    assert merged[3]["tools"] == [{"tool": "ls"}]      # local details kept
    assert merged[3]["names"] == {"a": "Agent", "b": None}


def test_refresh_merge_keeps_genuine_repeated_messages():
    """The same short message sent several times is normal; only the
    preamble variant of a turn counts as a duplicate."""
    from arena import history_sync

    local = [{"role": "user", "text": "продолжай"},
             {"role": "assistant", "text": "делаю A", "text_b": ""},
             {"role": "user", "text": "продолжай"},
             {"role": "assistant", "text": "делаю B", "text_b": ""},
             {"role": "user", "text": "продолжай"},
             {"role": "assistant", "text": "делаю C", "text_b": ""}]
    remote = [{"role": "user", "text": _PREAMBLE + "продолжай"},
              {"role": "assistant", "text": "делаю C", "text_b": ""},
              {"role": "user", "text": _PREAMBLE + "готово?"},
              {"role": "assistant", "text": "да", "text_b": ""}]
    merged, added = history_sync.merge_messages(local, remote)
    assert [m["text"] for m in merged if m["role"] == "user"] == \
        ["продолжай", "продолжай", "продолжай", "готово?"]
    assert added == 2 and len(merged) == 8


def test_refresh_merge_takes_the_page_when_nothing_is_stored_locally():
    """An Arena-side chat opened for the first time has no local transcript:
    the page IS the transcript, it must not be dropped by the merge."""
    from arena import history_sync

    page = [{"role": "user", "text": _PREAMBLE + "привет", "remote_id": "u-1"},
            {"role": "assistant", "text": "здравствуй", "text_b": "", "remote_id": "a-1"}]
    merged, added = history_sync.merge_messages([], page)
    assert [m["text"] for m in merged] == ["привет", "здравствуй"]
    assert added == len(page)
    assert merged[0]["remote_id"] == "u-1" and merged[1]["remote_id"] == "a-1"


def test_refresh_merge_drops_a_stale_copy_that_sits_before_the_window():
    """The pile a doubled chat leaves behind can hold an older copy of a page
    turn IN FRONT of the matched one. Keeping it would fold the page turn into
    the stale copy and break Arena's order, so the stale copy goes."""
    from arena import history_sync

    stale = [{"role": "user", "text": _PREAMBLE + "старый вопрос"},
             {"role": "assistant", "text": "старый ответ", "text_b": ""}]
    live = [{"role": "user", "text": "старый вопрос", "tools": [{"tool": "ls"}]},
            {"role": "assistant", "text": "старый ответ", "text_b": ""}]
    newer = [{"role": "user", "text": "новый вопрос"},
             {"role": "assistant", "text": "новый ответ", "text_b": ""}]
    page = [{"role": "user", "text": "старый вопрос", "remote_id": "u-1"},
            {"role": "assistant", "text": "старый ответ", "text_b": "", "remote_id": "a-1"},
            {"role": "user", "text": "новый вопрос", "remote_id": "u-2"},
            {"role": "assistant", "text": "новый ответ", "text_b": "", "remote_id": "a-2"}]

    merged, added = history_sync.merge_messages(stale + live + newer, page)
    assert added == 0
    assert [m["text"] for m in merged] == ["старый вопрос", "старый ответ",
                                           "новый вопрос", "новый ответ"]
    assert merged[0]["tools"] == [{"tool": "ls"}]          # local detail survived
    assert all(not str(m.get("text", "")).startswith("[Arena Desktop") for m in merged)

    again, added_again = history_sync.merge_messages(merged, page)
    assert added_again == 0 and again == merged             # a fixed point


def test_refresh_merge_absorbs_a_page_that_starts_mid_turn():
    """Arena's page is the LAST N messages, so it can begin with the tail of a
    turn whose question sits on the previous page: an assistant record with no
    user in front of it. That fragment belongs to a local turn that has the
    question, and re-appending it on every refresh is how a chat grows by one
    message per refresh (field log desktop-28, chat 147b0782)."""
    from arena import history_sync

    local = [{"role": "user", "text": "старый вопрос"},
             {"role": "assistant", "text": "начало ответа", "text_b": ""},
             {"role": "user", "text": "собери отчёт"},
             {"role": "assistant", "text": "делаю", "text_b": "",
              "tools": [{"tool": "run_cmd", "tool_call_id": "c1"}]}]
    page = [{"role": "assistant", "text": "", "text_b": "",
             "tools": [{"tool": "write_file", "tool_call_id": "c2"}]},
            {"role": "user", "text": "собери отчёт"},
            {"role": "assistant", "text": "делаю", "text_b": "",
             "tools": [{"tool": "run_cmd", "tool_call_id": "c1"}]}]

    merged, added = history_sync.merge_messages(local, page)
    assert added == 1                                  # only the new tool record
    # The fragment is grafted onto the turn that precedes the one the next page
    # turn matched, and that turn keeps its own order.
    assert [m["role"] for m in merged] == ["user", "assistant", "assistant", "user", "assistant"]
    assert [m["text"] for m in merged] == ["старый вопрос", "начало ответа", "",
                                           "собери отчёт", "делаю"]
    assert merged[2]["tools"] == [{"tool": "write_file", "tool_call_id": "c2"}]
    assert merged[4]["tools"] == [{"tool": "run_cmd", "tool_call_id": "c1"}]

    again, added_again = history_sync.merge_messages(merged, page)
    assert added_again == 0                            # the fragment is recognised now
    assert [m["text"] for m in again] == [m["text"] for m in merged]
    assert len(again) == len(merged)

    third, added_third = history_sync.merge_messages(again, page)
    assert added_third == 0 and len(third) == len(merged)


def test_refresh_merge_notes_report_counts_not_message_text():
    """The merge notes go into the log, so they carry the shape of the decision
    (how many turns matched, by id or by content, how many copies were dropped)
    and never a message's text."""
    from arena import history_sync

    local = [{"role": "user", "text": "секретный вопрос", "remote_id": "u-1"},
             {"role": "assistant", "text": "секретный ответ", "text_b": "", "remote_id": "a-1"}]
    page = [{"role": "user", "text": "секретный вопрос", "remote_id": "u-1"},
            {"role": "assistant", "text": "секретный ответ", "text_b": "", "remote_id": "a-1"},
            {"role": "user", "text": "новый вопрос", "remote_id": "u-2"},
            {"role": "assistant", "text": "новый ответ", "text_b": "", "remote_id": "a-2"}]
    notes: list = []
    merged, added = history_sync.merge_messages(local, page, notes=notes)
    assert added == 2 and len(merged) == 4
    text = "; ".join(notes)
    assert "matched" in text and "by Arena id" in text
    for secret in ("секретный вопрос", "секретный ответ", "новый вопрос"):
        assert secret not in text
