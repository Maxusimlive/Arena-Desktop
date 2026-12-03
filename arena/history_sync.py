"""
Convert arena.ai account history into Arena Desktop's local chat format.

The live Arena frontend exposes a unified account history and a full
evaluation-session resource through its own /api client.  Only the JSON shapes
are mirrored here; all network access stays in the authenticated app engine.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any, Callable, Dict, List, Optional, Tuple

from arena.native_agent import (ask_user_questions, media_choice_from_output,
                              normalize_tool_name, tool_command_and_path,
                              tool_display_name)

_WIRE_TO_UI_MODE = {
    "battle": "battle",
    "side-by-side": "side-by-side",
    "direct": "direct",
    "direct-battle": "direct",
}
_WIRE_TO_UI_MODALITY = {
    "auto": "text",
    "chat": "text",
    "webdev": "code",
    "search": "search",
    "image": "image",
    "video": "video",
    "audio": "text",
    "p2l": "text",
}


# --- injected-protocol preamble -------------------------------------------------
# The desktop prepends its own protocol blocks (memory, compaction digest,
# gateway credentials, sub-agent guide) to the text it sends to arena.ai.  The
# local transcript keeps the CLEAN user text, while Arena's own session snapshot
# returns the text it received - preamble included.  Two consequences used to
# break every refresh of an Agent chat:
#   * the same turn looked different on the two sides (546 chars vs 5397), so
#     merge_messages could not recognise it and appended the remote copy as a
#     NEW turn - the transcript doubled and grew on every refresh, and the
#     user's own bubbles filled with walls of "[Arena Desktop ...]" text;
#   * the duplicated copies carried the OLD gateway blocks, so ancient tunnel
#     URLs and revoked pairing codes stayed visible in the conversation.
# Stripping the preamble on import makes both sides comparable and keeps the
# protocol text out of the transcript (it was never meant to be shown).
_PREAMBLE_HEAD = re.compile(r"^\s*\[(?:Arena Desktop|Supervisor)", re.IGNORECASE)
_PREAMBLE_HEAD_ALT = re.compile(r"^\s*The user is chatting in Arena Desktop", re.IGNORECASE)
_PREAMBLE_ENDS = (
    re.compile(r"Private handle:\s*\S+[ \t]*\n?", re.IGNORECASE),
    re.compile(r"\[End of memory\][ \t]*\n?", re.IGNORECASE),
    re.compile(r"batch related (?:calls|steps) into one job\.[ \t]*\n?", re.IGNORECASE),
    re.compile(r"follow it for this whole session\.[ \t]*\n?", re.IGNORECASE),
    re.compile(r"User message:\s*\n?", re.IGNORECASE),
    re.compile(r"---[ \t]*\n+", re.IGNORECASE),
)


def strip_injected_preamble(text: Any) -> str:
    """Return ``text`` without the protocol blocks the desktop prepended.

    The blocks are contiguous at the start of the message and each ends with a
    known marker, so they are removed one header at a time: as soon as what is
    left does not start with a protocol header, the rest is the user's own
    message and is returned untouched.  Text without a header is returned
    unchanged, which makes this safe to call on every imported turn.
    """
    txt = str(text or "")
    if not txt:
        return ""
    cut = 0
    window = txt[:12000]
    while cut < len(window):
        rest = window[cut:]
        if not (_PREAMBLE_HEAD.match(rest) or _PREAMBLE_HEAD_ALT.match(rest)):
            break
        end = -1
        for pattern in _PREAMBLE_ENDS:
            match = pattern.search(rest)
            if match and match.end() > end:
                end = match.end()
        if end <= 0:
            break
        cut += end
    if not cut:
        return txt
    body = txt[cut:].lstrip("\r\n")
    # A preamble that swallowed the whole message is not a cleaning success:
    # keep the original rather than show an empty bubble.
    return body or txt


def ui_selection(mode: Any, modality: Any) -> Tuple[str, str]:
    ui_mode = _WIRE_TO_UI_MODE.get(str(mode or ""), "battle")
    ui_modality = _WIRE_TO_UI_MODALITY.get(str(modality or ""), "text")
    if ui_modality == "video" and ui_mode != "battle":
        ui_mode = "battle"
    return ui_mode, ui_modality


def entry_summary(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(entry, dict) or not entry.get("id"):
        return None
    kind = str(entry.get("type") or "evaluation")
    if kind == "agentic":
        mode, modality = "agent", "text"
        model_a = model_b = None
    else:
        mode, modality = ui_selection(entry.get("mode"), entry.get("modality"))
        model_a, model_b = entry.get("modelAId"), entry.get("modelBId")
    return {
        "id": str(entry["id"]),
        "eval_id": str(entry["id"]),
        "type": kind,
        "title": str(entry.get("title") or "Arena chat"),
        "updated_at": entry.get("updatedAt") or entry.get("createdAt") or "",
        "created_at": entry.get("createdAt") or "",
        "mode": mode,
        "modality": modality,
        "model_a": model_a,
        "model_b": model_b,
        "source": "arena",
    }


def _part_text(part: Any) -> str:
    if isinstance(part, str):
        return part
    if not isinstance(part, dict):
        return ""
    kind = str(part.get("type") or "")
    if kind in ("text", "search", "compaction"):
        return str(part.get("text") or "")
    if kind == "video":
        url = part.get("url")
        return f"[Video]({url})" if url else ""
    if kind in ("file", "image"):
        url = part.get("url") or part.get("data") or part.get("image")
        name = part.get("filename") or part.get("name") or ("Image" if kind == "image" else "File")
        return f"[{name}]({url})" if isinstance(url, str) and url.startswith(("http://", "https://")) else ""
    return ""


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(_part_text(part) for part in content)
    if isinstance(content, dict):
        return _part_text(content) or str(content.get("text") or content.get("content") or "")
    return ""


def _content_reasoning(content: Any, fallback: Any = "") -> str:
    pieces: List[str] = []
    if isinstance(fallback, str) and fallback:
        pieces.append(fallback)
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "reasoning":
                pieces.append(str(part.get("text") or ""))
            elif part.get("type") == "thinking":
                pieces.append(str(part.get("thinking") or part.get("text") or ""))
    # Arena streams reasoning as raw deltas.  Preserve their spacing exactly;
    # inserting a newline between pieces is what produced one-word lines.
    return "".join(pieces)


def _attachment_links(message: Dict[str, Any]) -> List[str]:
    links: List[str] = []
    attachments = message.get("experimental_attachments") or message.get("attachments") or []
    if not isinstance(attachments, list):
        return links
    for item in attachments:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            continue
        name = str(item.get("name") or item.get("filename") or "Attachment")
        content_type = str(item.get("contentType") or item.get("content_type") or "")
        links.append(f"![{name}]({url})" if content_type.startswith("image/") else f"[{name}]({url})")
    return links


def _agentic_container(session: Any) -> Dict[str, Any]:
    """The agentic session payload may nest title/messages one level down."""
    if not isinstance(session, dict):
        return {}
    if isinstance(session.get("messages"), list) or session.get("title"):
        return session
    for key in ("session", "state", "data", "chat"):
        sub = session.get(key)
        if isinstance(sub, dict) and (isinstance(sub.get("messages"), list) or sub.get("title")):
            return sub
    return session


def agentic_title(session: Any) -> str:
    container = _agentic_container(session)
    title = container.get("title")
    if isinstance(session, dict) and not title:
        title = session.get("title")
    return str(title or "").strip()


def agentic_last_event_id(session: Any) -> Optional[str]:
    """The .out stream cursor from the session snapshot, when present.

    Arena's own resume reads ``lastEventId`` from ``GET /api/chat/{id}``
    (its reload returns {messages, pagination, lastEventId, ...}), so a
    continued session can subscribe exactly at the head instead of
    replaying or draining the whole backlog.
    """
    container = _agentic_container(session)
    for source in (container, session if isinstance(session, dict) else {}):
        for key in ("lastEventId", "last_event_id"):
            value = source.get(key)
            if value not in (None, ""):
                return str(value)
    return None


_MAX_IMPORTED_OUTPUT = 4000


def _tool_output_text(output: Any) -> str:
    """The tool's output as one string (the STDOUT box of the card)."""
    if output is None:
        return ""
    if isinstance(output, str):
        return output[:_MAX_IMPORTED_OUTPUT]
    try:
        return json.dumps(output, ensure_ascii=False)[:_MAX_IMPORTED_OUTPUT]
    except (TypeError, ValueError):
        return str(output)[:_MAX_IMPORTED_OUTPUT]


def _tool_question_and_answer(tool_input: Any, output: Any) -> Tuple[str, str]:
    """ask_user as the card shows it: the questions, then the user's answers."""
    questions = ask_user_questions(tool_input)
    question = "\n".join(str(item.get("question") or "") for item in questions if isinstance(item, dict))
    answer = ""
    if isinstance(output, dict):
        raw_answer = output.get("answer") or output.get("answers") or output.get("response")
        if isinstance(raw_answer, str):
            answer = raw_answer
        elif isinstance(raw_answer, list):
            pieces = []
            for item in raw_answer:
                if isinstance(item, dict):
                    pieces.append(str(item.get("answer") or item.get("label") or item.get("text") or ""))
                else:
                    pieces.append(str(item or ""))
            answer = "\n".join(piece for piece in pieces if piece)
        elif isinstance(raw_answer, dict):
            answer = "\n".join(f"{key}: {value}" for key, value in raw_answer.items())
    return question[:4000], answer[:4000]


def _tools_from_parts(parts: Any, known_inputs: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Rebuild every tool call of an AI SDK message, not just media picks.

    Arena's stored agentic messages expose a tool either as a
    ``tool-*``/``tool-invocation`` assistant part or as the following user's
    ``data-tool-results`` part.  The desktop used to import only settled
    image/voice choices, so after a refresh or an import every bash/edit card
    collapsed into an empty shell and tool-only turns disappeared entirely.
    """
    if not isinstance(parts, list):
        return []
    invocations: List[Dict[str, Any]] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "data-tool-results" and isinstance(part.get("data"), list):
            invocations.extend(item for item in part["data"] if isinstance(item, dict))
            continue
        part_type = str(part.get("type") or "")
        if part_type == "tool-invocation":
            invocation = part.get("toolInvocation") if isinstance(part.get("toolInvocation"), dict) else part
            invocations.append(invocation)
        elif part_type.startswith("tool-") or "toolName" in part or "toolCallId" in part:
            invocations.append(part)

    inputs_by_id: Dict[str, Any] = dict(known_inputs or {})
    tools: List[Dict[str, Any]] = []
    for invocation in invocations:
        part_type = str(invocation.get("type") or "")
        raw_tool = invocation.get("toolName") or invocation.get("tool") or invocation.get("name")
        if not raw_tool and part_type.startswith("tool-") and part_type != "tool-invocation":
            raw_tool = part_type[5:]
        tool = normalize_tool_name(raw_tool)
        if not tool or tool in ("invocation", "result", "results"):
            continue
        call_id = invocation.get("toolCallId") or invocation.get("tool_call_id") or invocation.get("id")
        call_id = str(call_id) if call_id else None
        tool_input = invocation.get("input") or invocation.get("args") or invocation.get("arguments")
        if not isinstance(tool_input, dict) and call_id:
            tool_input = inputs_by_id.get(call_id)
        if call_id and isinstance(tool_input, dict):
            inputs_by_id[call_id] = tool_input
            if known_inputs is not None:
                known_inputs[call_id] = tool_input
        output = invocation.get("output")
        if output is None:
            output = invocation.get("result")
        state = part_type[len("tool-"):] if part_type.startswith("tool-") and part_type != "tool-invocation" else ""
        state = state or str(invocation.get("state") or "")

        if tool in ("generate_image", "add_voice"):
            choice = media_choice_from_output(output, tool_input, tool=tool)
            if not choice:
                # An image/voice pick without a usable payload is not a card
                # the desktop could render; keep the call visible anyway.
                if state in ("call", "partial-call"):
                    continue
                choice = None
            if choice:
                status = str(choice.get("status") or "").lower()
                if status == "aborted":
                    choice["status"] = "cancelled"
                    status = "cancelled"
                if call_id:
                    choice["tool_call_id"] = call_id
                detail = choice.get("text") if tool == "add_voice" else choice.get("prompt")
                summary = tool_display_name(tool) + (f": {str(detail)[:160]}" if detail else "")
                if status in ("awaiting_user_response", "pending", "in-progress", ""):
                    # The choice is still open on arena.ai: importing it used
                    # to drop the whole turn, which left the desktop chat
                    # empty while Arena waited for the pick.
                    choice["pending_remote"] = True
                    tools.append({
                        "tool": tool, "name": tool_display_name(tool), "summary": summary,
                        "tool_call_id": call_id, "lane": "a", "status": "running", "ok": True,
                        "media_choice": choice,
                    })
                    continue
                tools.append({
                    "tool": tool, "name": tool_display_name(tool), "summary": summary,
                    "tool_call_id": call_id, "lane": "a",
                    "status": "error" if status == "error" else "ok",
                    "ok": status != "error",
                    "media_choice": choice,
                })
                continue

        command, path = tool_command_and_path(tool_input)
        question, answer = ("", "")
        plan = ""
        if tool == "ask_user":
            question, answer = _tool_question_and_answer(tool_input, output)
        elif tool == "propose_plan" and isinstance(tool_input, dict):
            raw_plan = tool_input.get("plan") or tool_input.get("steps") or tool_input.get("todos")
            if isinstance(raw_plan, list):
                plan = "\n".join(str(item.get("text") or item.get("title") or item) if isinstance(item, dict)
                                  else str(item) for item in raw_plan)
            elif raw_plan:
                plan = str(raw_plan)
        detail = question or plan or command or path or summary_detail(tool, tool_input)
        if answer:
            detail = f"{detail}\n\u2192 {answer}" if detail else answer
        if invocation.get("errorText") or invocation.get("error") or state == "error":
            status, ok = "error", False
        elif output is None:
            # No result stored: the call was still on its way (or the
            # snapshot predates it), so the card stays "running".
            status, ok = "running", True
        else:
            status, ok = "ok", True
        entry = {
            "tool": tool,
            "name": tool_display_name(tool),
            "title": tool_display_name(tool),
            "summary": detail[:300] or tool_display_name(tool),
            "tool_call_id": call_id,
            "lane": "a",
            "status": status,
            "ok": ok,
            "command": command,
            "file_path": path,
            "input": tool_input if isinstance(tool_input, dict) else None,
        }
        output_text = _tool_output_text(output if output is not None else
                                        (invocation.get("errorText") or invocation.get("error")))
        if output_text:
            entry["output"] = output_text
        if question:
            entry["question"] = question
        if answer:
            entry["answer"] = answer
        if plan:
            entry["plan"] = plan
        tools.append(entry)
    return tools


def summary_detail(tool: str, tool_input: Any) -> str:
    """One line describing a tool call when there is no command or question."""
    if not isinstance(tool_input, dict):
        return ""
    for key in ("query", "q", "pattern", "url", "prompt", "text", "description", "title"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:300]
    return ""


def _media_tools_from_parts(parts: Any, known_inputs: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Settled image/voice choices only (the reveal backfill uses these)."""
    return [tool for tool in _tools_from_parts(parts, known_inputs)
            if tool.get("media_choice") and tool.get("tool") in ("generate_image", "add_voice")]


def agentic_media_tools(session: Any) -> List[Dict[str, Any]]:
    """Settled image/voice choices (with attribution) from a session snapshot.

    The live .out stream does not always carry the ``data-image-battle-reveal``
    chunk after a human-in-the-loop pick; the stored snapshot is the other
    place Arena keeps the revealed model names, so the desktop backfills
    missing reveals from here.
    """
    container = _agentic_container(session)
    raw_messages = container.get("messages")
    if not isinstance(raw_messages, list):
        return []
    tools: List[Dict[str, Any]] = []
    known_inputs: Dict[str, Any] = {}
    for raw in raw_messages:
        if not isinstance(raw, dict):
            continue
        parts = raw.get("parts")
        if isinstance(parts, list):
            tools.extend(_media_tools_from_parts(parts, known_inputs))
    return tools


def _raw_message_id(raw: Any) -> str:
    """Arena's own id for one snapshot record ('' when the payload has none)."""
    if not isinstance(raw, dict):
        return ""
    for key in ("id", "messageId", "message_id"):
        value = raw.get(key)
        if value not in (None, ""):
            return str(value)
    return ""


def agentic_message_ids(session: Any) -> List[str]:
    """Every message id the snapshot carries, in transcript order.

    The replay guard needs the whole set, not a 40-id tail: a turn that opens
    with the cursor behind the session head replays hundreds of records
    (desktop-28.log:1486 - ``records=899``), and every one of them belongs to a
    message the snapshot already lists.
    """
    container = _agentic_container(session)
    raw_messages = container.get("messages")
    if not isinstance(raw_messages, list):
        return []
    ids = []
    for raw in raw_messages:
        message_id = _raw_message_id(raw)
        if message_id and message_id not in ids:
            ids.append(message_id)
    return ids


def agentic_messages(session: Any) -> List[Dict[str, Any]]:
    """Best-effort local messages for one cloud Arena Agent (agentic) session.

    The session endpoint returns AI SDK style messages: items carry either
    ``parts`` (typed part dicts) or ``content``. Anything unrecognised is
    skipped — importing the session coordinates matters more than a perfect
    transcript: continuation must work even if the payload shape drifts.

    Every imported turn keeps Arena's own identity (``remote_id``, plus
    ``remote_ids`` for an assistant turn that absorbed tool-result records, and
    ``created_at``).  Refresh used to throw these away and compare turns by
    text instead, which is how one chat grew 15 → 57 turns across four
    releases: the same turn looked different on the two sides and was appended
    again as new.
    """
    container = _agentic_container(session)
    raw_messages = container.get("messages")
    if not isinstance(raw_messages, list):
        return []
    indexed = list(enumerate(raw_messages))
    indexed.sort(key=lambda pair: (str((pair[1] or {}).get("createdAt") or "") if isinstance(pair[1], dict) else "", pair[0]))
    messages: List[Dict[str, Any]] = []
    known_inputs: Dict[str, Any] = {}

    def merge_tools(into: List[Dict[str, Any]], incoming: List[Dict[str, Any]]) -> None:
        """Fold one record's tools into the assistant turn they belong to.

        Arena stores a tool call on the assistant record (with its input) and
        its result on the following user record; the desktop shows one card,
        so the result replaces the call but keeps the input and the command.
        """
        for tool in incoming:
            call_id = tool.get("tool_call_id")
            for position, old in enumerate(into):
                if call_id and old.get("tool_call_id") == call_id:
                    merged = dict(tool)
                    if not merged.get("input") and old.get("input"):
                        merged["input"] = old["input"]
                    if not merged.get("command") and old.get("command"):
                        merged["command"] = old["command"]
                    if not merged.get("file_path") and old.get("file_path"):
                        merged["file_path"] = old["file_path"]
                    if merged.get("status") == "running" and old.get("status") not in (None, "running"):
                        merged["status"] = old["status"]
                    into[position] = merged
                    break
            else:
                into.append(dict(tool))

    for _index, raw in indexed:
        if not isinstance(raw, dict):
            continue
        role = str(raw.get("role") or "").lower()
        if role not in ("user", "assistant"):
            continue
        parts = raw.get("parts")
        if isinstance(parts, list):
            text = "".join(_part_text(part) for part in parts)
        else:
            text = _content_text(raw.get("content"))
        text = (text or "").strip()
        tools = _tools_from_parts(parts, known_inputs)
        raw_id = _raw_message_id(raw)
        created_at = str(raw.get("createdAt") or raw.get("created_at") or "")
        if role == "user":
            if tools:
                # Tool results belong to the assistant turn that called them,
                # even when that turn carried no visible text.
                if not messages or messages[-1].get("role") != "assistant":
                    messages.append({"role": "assistant", "text": "", "text_b": "",
                                     "names": {"a": "Agent", "b": None}, "tools": []})
                merge_tools(messages[-1].setdefault("tools", []), tools)
                if raw_id:
                    # The absorbed record's id belongs to the same visible turn.
                    folded = messages[-1].setdefault("remote_ids", [])
                    if raw_id not in folded:
                        folded.append(raw_id)
                    messages[-1].setdefault("remote_id", raw_id)
            if text:
                # Arena stored what we sent: the protocol preamble plus the
                # user's own words. Only the words belong in the transcript.
                entry: Dict[str, Any] = {"role": "user", "text": strip_injected_preamble(text)}
                if raw_id:
                    entry["remote_id"] = raw_id
                    entry["remote_ids"] = [raw_id]
                if created_at:
                    entry["created_at"] = created_at
                messages.append(entry)
            continue
        if not text and not tools:
            continue
        assistant = {"role": "assistant", "text": text, "text_b": "",
                     "names": {"a": "Agent", "b": None}}
        if tools:
            assistant["tools"] = [dict(tool) for tool in tools]
        if raw_id:
            assistant["remote_id"] = raw_id
            assistant["remote_ids"] = [raw_id]
        if created_at:
            assistant["created_at"] = created_at
        messages.append(assistant)
    return messages


def session_to_local(session: Dict[str, Any],
                     model_name: Optional[Callable[[Optional[str]], Optional[str]]] = None) -> Dict[str, Any]:
    """Return title/mode/modality/models/messages for one evaluation session."""
    if not isinstance(session, dict):
        raise ValueError("Arena returned an invalid evaluation session")
    raw_messages = session.get("messages") or []
    if not isinstance(raw_messages, list):
        raw_messages = []
    indexed = list(enumerate(raw_messages))
    indexed.sort(key=lambda pair: (str((pair[1] or {}).get("createdAt") or ""), pair[0]))

    messages: List[Dict[str, Any]] = []
    current_assistant: Optional[Dict[str, Any]] = None
    current_parent: Optional[Tuple[str, ...]] = None
    model_ids: Dict[str, Optional[str]] = {"a": None, "b": None}
    inferred_modality = None

    def flush_assistant():
        nonlocal current_assistant, current_parent
        if current_assistant is not None:
            messages.append(current_assistant)
        current_assistant, current_parent = None, None

    for _index, raw in indexed:
        if not isinstance(raw, dict):
            continue
        role = str(raw.get("role") or "").lower()
        text = _content_text(raw.get("content"))
        links = _attachment_links(raw)
        if links:
            text = (text + "\n\n" if text else "") + "\n\n".join(links)
        if role == "user":
            flush_assistant()
            messages.append({"role": "user", "text": text})
            continue
        if role != "assistant":
            continue
        lane = "b" if str(raw.get("participantPosition") or "a").lower() == "b" else "a"
        parents = raw.get("parentMessageIds") if isinstance(raw.get("parentMessageIds"), list) else []
        parent_key = tuple(str(item) for item in parents)
        if current_assistant is None or (parent_key and current_parent and parent_key != current_parent):
            flush_assistant()
            current_assistant = {"role": "assistant", "text": "", "text_b": "", "names": {"a": None, "b": None}}
            current_parent = parent_key or None
        assert current_assistant is not None
        field = "text_b" if lane == "b" else "text"
        if text:
            current_assistant[field] = (current_assistant[field] + "\n\n" + text) if current_assistant[field] else text
        reasoning = _content_reasoning(raw.get("content"), raw.get("reasoning"))
        if reasoning:
            r_field = "reasoning_b" if lane == "b" else "reasoning"
            current_assistant[r_field] = str(current_assistant.get(r_field) or "") + reasoning
        model_id = raw.get("modelId")
        if model_id and not model_ids[lane]:
            model_ids[lane] = str(model_id)
        if model_id and not current_assistant["names"].get(lane):
            current_assistant["names"][lane] = model_name(str(model_id)) if model_name else None
        if raw.get("failureReason"):
            current_assistant.setdefault("error", str(raw["failureReason"]))
    flush_assistant()

    for evaluation in session.get("maskedEvaluations") or []:
        if isinstance(evaluation, dict) and evaluation.get("modality"):
            inferred_modality = evaluation["modality"]
            break
    mode, modality = ui_selection(session.get("mode"), inferred_modality or session.get("modality"))
    return {
        "id": str(session.get("id") or ""),
        "eval_id": str(session.get("id") or ""),
        "title": str(session.get("title") or "Arena chat"),
        "mode": mode,
        "modality": modality,
        "model_a": model_ids["a"],
        "model_b": model_ids["b"],
        "messages": messages,
        "updated_at": session.get("updatedAt") or "",
        "created_at": session.get("createdAt") or "",
        "source": "arena",
    }


def _tools_fingerprint(message: Dict[str, Any]) -> str:
    """What kind of tool cards a turn holds, for turns with no visible text.

    A blank assistant record is not a useful identity anchor, but a blank
    record with a settled image pick and one with three shell commands are
    clearly different turns.
    """
    tools = message.get("tools")
    if not isinstance(tools, list) or not tools:
        return ""
    media = 0
    settled = 0
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        choice = tool.get("media_choice") or tool.get("mediaChoice")
        if isinstance(choice, dict):
            media += 1
            if choice.get("selected_index") is not None or str(choice.get("status") or "").lower() in (
                    "completed", "error", "cancelled"):
                settled += 1
    return f"media:{media}/{settled}:tools:{len(tools)}"


def _message_signature(message: Dict[str, Any]) -> Tuple[str, str, str, str]:
    """Stable-enough identity for a local turn during a cloud refresh.

    Imported local messages do not retain Arena's remote IDs, so refresh
    compares role plus whitespace-normalised text.  Reasoning is excluded:
    Arena and the local stream may preserve it with slightly different
    framing while the visible turn is identical.  A user turn is compared
    WITHOUT the injected protocol preamble: Arena's copy of the turn carries
    it, the desktop copy does not, and that one difference used to make every
    shared turn look new (transcript doubled on each refresh).
    """

    def clean(value: Any) -> str:
        return " ".join(str(value or "").strip().split())

    role = str(message.get("role") or "")
    text = message.get("text")
    if role == "user":
        text = strip_injected_preamble(text)
    return (
        role,
        clean(text),
        clean(message.get("text_b")),
        _tools_fingerprint(message),
    )


def _merge_pair(local_message: Dict[str, Any], remote_message: Dict[str, Any]) -> Dict[str, Any]:
    """One shared turn: keep the local desktop details, add missing remote ones.

    Tool calls, votes, saved media choices and diffs live only in the local
    record, so the remote copy may never overwrite them — it fills gaps.
    """
    item = dict(local_message)
    for key, value in remote_message.items():
        if key == "names" and isinstance(value, dict) and isinstance(item.get("names"), dict):
            names = dict(item["names"])
            for lane, name in value.items():
                if name and not names.get(lane):
                    names[lane] = name
            item["names"] = names
        elif key == "tools":
            local_tools = item.get("tools")
            if isinstance(value, list) and value and not (isinstance(local_tools, list) and local_tools):
                item["tools"] = value
        elif key == "text" and isinstance(value, str) and isinstance(item.get("text"), str):
            # The desktop saves a reply when the stream ends for it, which can
            # be mid-answer; Arena's copy is the complete one.  Take the longer
            # text only when it is a continuation of the local one, so a
            # genuinely different local text is never overwritten.
            local_text = item["text"]
            if len(value) > len(local_text) and value.startswith(local_text[:60]):
                item["text"] = value
        elif item.get(key) in (None, "", [], {}):
            item[key] = value
    return item


def _turns_compatible(local_sig: Tuple[str, ...], remote_sig: Tuple[str, ...]) -> bool:
    """Could these two turns be the same turn of one conversation?

    Exactly equal signatures always are.  Beyond that, a shared turn often
    differs in the small print: the local copy was saved mid-reply (shorter
    text, fewer tool cards) or the imported copy carries the tool cards the
    desktop never stored.  Those still must not be appended as duplicates —
    which is what used to happen after every refresh.
    """
    if local_sig == remote_sig:
        return True
    if local_sig[0] != remote_sig[0]:
        return False
    local_text, remote_text = local_sig[1], remote_sig[1]
    local_b, remote_b = local_sig[2], remote_sig[2]
    local_fp = local_sig[3] if len(local_sig) > 3 else ""
    remote_fp = remote_sig[3] if len(remote_sig) > 3 else ""
    if local_text and remote_text:
        # Same visible reply, one of them truncated or continued.
        head = min(len(local_text), len(remote_text), 60)
        if local_text[:head] == remote_text[:head]:
            return local_b[:head] == remote_b[:head] if (local_b and remote_b) else True
        return False
    if local_text != remote_text or local_b != remote_b:
        # One side has a reply the other does not: different turns.
        return False
    # Both blank: compare what the turn holds instead of its text.
    return _fingerprint_compatible(local_fp, remote_fp)


def _fingerprint_parts(value: str) -> Tuple[int, int, int]:
    """(media picks, settled picks, tool cards) from a turn fingerprint."""
    text = str(value or "")
    media_text, _, tools_text = text.partition(":tools:")
    media = settled = tools = 0
    counts = media_text[len("media:"):].split("/") if media_text.startswith("media:") else []
    try:
        media = int(counts[0]) if counts else 0
        settled = int(counts[1]) if len(counts) > 1 else 0
    except ValueError:
        media = settled = 0
    try:
        tools = int(tools_text or 0)
    except ValueError:
        tools = 0
    return media, settled, tools


def _fingerprint_compatible(local_fp: str, remote_fp: str) -> bool:
    """Two blank turns: same conversation only if they hold the same kind of cards.

    A turn the desktop recorded with its tool cards and the same turn
    imported without them are one turn — appending the second copy is what
    duplicated the tail of every refreshed chat.  A different image or voice
    pick, however, is genuinely another turn.
    """
    local_media, local_settled, local_tools = _fingerprint_parts(local_fp)
    remote_media, remote_settled, remote_tools = _fingerprint_parts(remote_fp)
    if local_media != remote_media or local_settled != remote_settled:
        return False
    if local_tools == remote_tools:
        return True
    # One side kept the cards, the other lost them: still the same blank turn.
    return not (local_settled or remote_settled)


def _remote_ids(message: Dict[str, Any]) -> List[str]:
    """Arena's own ids for one message (a turn may have absorbed several)."""
    ids: List[str] = []
    direct = str(message.get("remote_id") or "")
    if direct:
        ids.append(direct)
    extra = message.get("remote_ids")
    if isinstance(extra, list):
        for value in extra:
            if value and str(value) not in ids:
                ids.append(str(value))
    return ids


def _segment_turns(messages: List[Dict[str, Any]]) -> List[Tuple[int, int]]:
    """Split a transcript into ``(start, end)`` turns: a user message plus the
    assistant records that answer it.

    The snapshot and the local store do not agree on how many records one
    visible turn takes (Arena folds a tool result into a separate ``user``
    record, the desktop folds it into the assistant card), so comparing single
    messages positionally is what produced the doubled transcripts.  A turn is
    the unit both sides do agree on.
    """
    turns: List[Tuple[int, int]] = []
    start = 0
    for index in range(1, len(messages)):
        if str(messages[index].get("role") or "") == "user":
            if index > start:
                turns.append((start, index))
            start = index
    if len(messages) > start:
        turns.append((start, len(messages)))
    return turns


def _first_of_role(turn: List[Dict[str, Any]], role: str) -> Optional[Dict[str, Any]]:
    for message in turn:
        if str(message.get("role") or "") == role:
            return message
    return None


def _turn_compatible_legacy(local_turn: List[Dict[str, Any]],
                            remote_turn: List[Dict[str, Any]]) -> bool:
    """Could these two turns be the same turn, judging by content alone?

    Used for chats saved before turns carried Arena's ids.  The question and
    the first answer must both look like the same pair: requiring the answer
    too is what keeps a genuine repeat ("continue" sent three times, answered
    three different ways) from being mistaken for a duplicate.
    """
    local_user = _first_of_role(local_turn, "user")
    remote_user = _first_of_role(remote_turn, "user")
    if (local_user is None) != (remote_user is None):
        return False
    if local_user is not None and not _turns_compatible(
            _message_signature(local_user), _message_signature(remote_user)):
        return False
    local_answer = _first_of_role(local_turn, "assistant")
    remote_answer = _first_of_role(remote_turn, "assistant")
    if local_answer is None or remote_answer is None:
        return True
    return _turns_compatible(_message_signature(local_answer),
                             _message_signature(remote_answer))


def _fragment_compatible(local_turn: List[Dict[str, Any]],
                         remote_turn: List[Dict[str, Any]]) -> bool:
    """Could a page that starts mid-turn be the tail of this local turn?

    ``GET /api/chat/{id}`` returns the LAST page of the session, so its first
    records can be the end of a turn whose question sits on the previous page:
    an assistant record with no user in front of it.  The local transcript holds
    the whole turn, so the fragment belongs to it when one of its answers looks
    like the fragment's first answer.
    """
    remote_answer = _first_of_role(remote_turn, "assistant")
    if remote_answer is None:
        return False
    remote_signature = _message_signature(remote_answer)
    return any(_turns_compatible(_message_signature(message), remote_signature)
               for message in local_turn
               if str(message.get("role") or "") == "assistant")


def _merge_fragment(local_turn: List[Dict[str, Any]],
                    fragment: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Graft a mid-turn page fragment onto the local turn that owns it.

    The local turn keeps its order - the fragment is only a part of it - while
    the records the fragment carries stay authoritative for their own text and
    ids, and any record the local turn does not have yet is appended to it.
    """
    out: List[Dict[str, Any]] = []
    used: set = set()
    for message in local_turn:
        partner = None
        for index, item in enumerate(fragment):
            if index in used:
                continue
            ids = set(_remote_ids(item))
            if (ids and ids.intersection(_remote_ids(message))) or \
                    _turns_compatible(_message_signature(message), _message_signature(item)):
                partner = index
                break
        if partner is None:
            out.append(dict(message))
            continue
        used.add(partner)
        out.append(_merge_pair(message, fragment[partner]))
    for index, item in enumerate(fragment):
        if index not in used:
            out.append(dict(item))
    return out


def _turn_detail(turn: List[Dict[str, Any]]) -> int:
    """How much desktop-only detail one copy of a turn carries."""
    detail = 0
    for message in turn:
        tools = message.get("tools")
        detail += len(tools) if isinstance(tools, list) else 0
        detail += sum(1 for key in ("media_choice", "vote", "names", "reasoning", "text_b")
                      if message.get(key))
    return detail


def _match_turns(local: List[Dict[str, Any]], remote: List[Dict[str, Any]],
                 local_turns: List[Tuple[int, int]],
                 remote_turns: List[Tuple[int, int]]) -> List[Optional[int]]:
    """For every remote turn, the local turn that is the same turn (or None).

    Identity first: Arena's own message ids, searched over the WHOLE local
    transcript instead of a contiguous run - the local store of a long chat is
    a pile that earlier refreshes scrambled, so a positional alignment breaks
    at the first mismatch and the whole page used to be appended as new.
    Content only as a fallback for turns saved without ids, and then it is
    anchored to the previous match so the pairing stays order-preserving.
    """
    id_owner: Dict[str, int] = {}
    for local_index, (start, end) in enumerate(local_turns):
        for position in range(start, end):
            for remote_id in _remote_ids(local[position]):
                id_owner.setdefault(remote_id, local_index)

    pairs: List[Optional[int]] = [None] * len(remote_turns)
    claimed: set = set()
    for remote_index, (start, end) in enumerate(remote_turns):
        for position in range(start, end):
            matched = None
            for remote_id in _remote_ids(remote[position]):
                candidate = id_owner.get(remote_id)
                if candidate is not None and candidate not in claimed:
                    matched = candidate
                    break
            if matched is not None:
                pairs[remote_index] = matched
                claimed.add(matched)
                break

    last = -1
    for remote_index, (start, end) in enumerate(remote_turns):
        if pairs[remote_index] is not None:
            last = pairs[remote_index]
            continue
        best, best_key = None, None
        for local_index, (local_start, local_end) in enumerate(local_turns):
            if local_index in claimed:
                continue
            candidate = local[local_start:local_end]
            if not _turn_compatible_legacy(candidate, remote[start:end]):
                continue
            cost = abs(local_index - (last + 1)) if last >= 0 else local_index
            # Several local copies of one turn is what a doubled chat leaves
            # behind: the copy the desktop recorded live carries the tool
            # cards, media picks and votes, the copy an old refresh appended
            # from the page carries none. The rich one wins, position breaks
            # the tie.
            key = (-_turn_detail(candidate), cost)
            if best_key is None or key < best_key:
                best, best_key = local_index, key
        if best is not None:
            pairs[remote_index] = best
            claimed.add(best)
            last = best

    if pairs and pairs[0] is None:
        first_start, first_end = remote_turns[0]
        fragment = remote[first_start:first_end]
        if _first_of_role(fragment, "user") is None:
            # The page starts mid-turn. An answer with no text is a weak
            # signature, so this turn is matched last and anchored to the local
            # turn right before the one the next page turn matched.
            anchor = pairs[1] - 1 if len(pairs) > 1 and pairs[1] is not None else None
            candidates = [index for index, (start, end) in enumerate(local_turns)
                          if index not in claimed
                          and _fragment_compatible(local[start:end], fragment)]
            best = None
            if anchor is not None and anchor in candidates:
                best = anchor
            elif candidates:
                best = min(candidates,
                           key=lambda index: abs(index - anchor) if anchor is not None else index)
            if best is not None:
                pairs[0] = best
                claimed.add(best)
    return pairs


def _merge_turn(local_turn: List[Dict[str, Any]],
                remote_turn: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One matched turn: Arena's order and text, the desktop's own details.

    Tool cards, media picks, votes, model names and reasoning live only in the
    local record, so the remote copy may never overwrite them - it fills gaps
    and completes an answer the desktop saved mid-stream.
    """
    used: set = set()
    out: List[Dict[str, Any]] = []
    for remote_message in remote_turn:
        remote_ids = set(_remote_ids(remote_message))
        remote_sig = _message_signature(remote_message)
        partner = None
        for position, local_message in enumerate(local_turn):
            if position in used:
                continue
            if remote_ids and remote_ids.intersection(_remote_ids(local_message)):
                partner = position
                break
        if partner is None:
            for position, local_message in enumerate(local_turn):
                if position in used:
                    continue
                if _turns_compatible(_message_signature(local_message), remote_sig):
                    partner = position
                    break
        if partner is None:
            out.append(dict(remote_message))
            continue
        used.add(partner)
        out.append(_merge_pair(local_turn[partner], remote_message))
    for position, local_message in enumerate(local_turn):
        if position in used:
            continue
        signature = _message_signature(local_message)
        twin = next((item for item in out
                     if _turns_compatible(signature, _message_signature(item))), None)
        if twin is not None:
            # A second local copy of the same record: fold its details in
            # instead of showing the user the same answer twice.
            out[out.index(twin)] = _merge_pair(twin, local_message)
            continue
        out.append(dict(local_message))
    return out


def _normalize_transcript(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Stored user turns never keep the injected protocol preamble."""
    for item in messages:
        if str(item.get("role") or "") == "user" and item.get("text"):
            cleaned = strip_injected_preamble(item["text"])
            if cleaned != item["text"]:
                item["text"] = cleaned
    return messages


def _collapse_duplicate_turns(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drop turns an earlier turn already represents, folding their details in.

    A chat refreshed by older builds holds several copies of the same turn:
    every refresh appended the page it failed to recognise.  Two turns are the
    same turn when the question AND the first answer match - which is what
    keeps a genuine repeat ("continue" three times, answered three different
    ways) alive.  The earlier copy is canonical: it is the one the desktop
    recorded live, with its tool cards, media picks and votes.
    """
    kept: List[List[Dict[str, Any]]] = []
    for start, end in _segment_turns(messages):
        turn = messages[start:end]
        twin = next((index for index, candidate in enumerate(kept)
                     if _turn_compatible_legacy(candidate, turn)), None)
        if twin is None:
            kept.append(turn)
            continue
        kept[twin] = _merge_turn(kept[twin], turn)
    return [message for turn in kept for message in turn]


def _note(notes: Optional[List[str]], text: str) -> None:
    """Collect one merge diagnostic for the caller to log (structure only)."""
    if notes is not None:
        notes.append(text)


def merge_messages(local_messages: Any, remote_messages: Any,
                   notes: Optional[List[str]] = None) -> Tuple[List[Dict[str, Any]], int]:
    """Rebuild the local transcript around Arena's authoritative page.

    ``GET /api/chat/{id}`` returns the last page of the session, in the real
    order.  The local transcript is the whole history plus, in a chat that was
    refreshed by older builds, one appended copy of every earlier page - a pile
    whose order no longer matches anything.  Refresh therefore no longer
    appends what it failed to recognise: the turns the page covers are
    REBUILT in Arena's order (matched by Arena's own message ids, or by
    question+answer for chats saved without them), the desktop-only details of
    the matched local copies are grafted onto them, duplicates of those turns
    are dropped wherever they sit, and everything the page does not cover stays
    in front of it untouched.

    The operation is idempotent: after one pass the covered turns carry Arena's
    ids, so refreshing the same page again matches every turn by id, adds
    nothing and returns a byte-identical transcript.
    The return value is ``(merged, added)`` where ``added`` counts the messages
    of the page turns the local transcript really did not have.  Pass ``notes``
    (a list) to collect one line per decision the merge took - ids matched,
    content matched, stale copies dropped - so a field log shows WHY a refresh
    changed the transcript.  The notes carry counts and kinds only, never text.
    """
    local = [dict(item) for item in local_messages if isinstance(item, dict)] if isinstance(local_messages, list) else []
    remote = [dict(item) for item in remote_messages if isinstance(item, dict)] if isinstance(remote_messages, list) else []
    if not remote:
        _note(notes, "no readable page: local transcript kept")
        return _normalize_transcript(local), 0

    local_turns = _segment_turns(local)
    remote_turns = _segment_turns(remote)

    if not local:
        # Nothing stored locally - an Arena-side chat opened for the first
        # time. The page is the whole transcript, not something to reconcile.
        _note(notes, f"empty local transcript: page taken as-is ({len(remote)} messages)")
        return _normalize_transcript(remote), len(remote)

    pairs = _match_turns(local, remote, local_turns, remote_turns)
    claimed = sorted(index for index in pairs if index is not None)
    def turn_ids(messages: List[Dict[str, Any]], span: Tuple[int, int]) -> set:
        start, end = span
        return {value for position in range(start, end) for value in _remote_ids(messages[position])}

    by_id = sum(1 for remote_index, local_index in enumerate(pairs)
                if local_index is not None
                and turn_ids(remote, remote_turns[remote_index]) & turn_ids(local, local_turns[local_index]))
    _note(notes, f"page {len(remote_turns)} turns matched {len(claimed)} local turns "
                 f"({by_id} of them by Arena id)")

    if not claimed:
        # Nothing in common: an unrelated or unreadable page. Keep the local
        # transcript as it is rather than guessing - appending a page that
        # shares no turn with the transcript is how a chat doubles.
        _note(notes, "page matched nothing: local transcript kept")
        return _normalize_transcript(local), 0

    def is_window_turn_duplicate(turn: List[Dict[str, Any]]) -> bool:
        """An older copy of a turn the page carries.

        Older refreshes appended every page they failed to recognise, so the
        local transcript holds several copies of the same turn.  The page copy
        is the authoritative one - an older copy must not survive in front of
        it, or the final collapse would fold the page turn INTO the stale copy
        and the transcript would keep Arena's order broken.
        """
        return any(_turn_compatible_legacy(turn, remote[start:end])
                   or _fragment_compatible(turn, remote[start:end])
                   for start, end in remote_turns)

    prefix: List[Dict[str, Any]] = []
    stale = 0
    for local_index, (start, end) in enumerate(local_turns):
        if local_index in claimed:
            continue                      # consumed by the rebuilt window
        turn = local[start:end]
        if is_window_turn_duplicate(turn):
            stale += 1
            continue                      # a stale copy of a page turn
        # The page is the tail of the session, so a turn the page does not
        # carry is either older than it or local-only (a send whose reply never
        # arrived).  Both belong in front of the page: the tail of the merged
        # transcript must be Arena's page, in Arena's order.
        prefix.extend(turn)

    merged: List[Dict[str, Any]] = [dict(item) for item in prefix]
    added = 0
    for remote_index, (start, end) in enumerate(remote_turns):
        local_index = pairs[remote_index]
        if local_index is None:
            merged.extend(dict(item) for item in remote[start:end])
            added += end - start
            continue
        local_start, local_end = local_turns[local_index]
        local_turn = local[local_start:local_end]
        remote_turn = remote[start:end]
        if _first_of_role(remote_turn, "user") is None and _first_of_role(local_turn, "user") is not None:
            merged.extend(_merge_fragment(local_turn, remote_turn))
        else:
            merged.extend(_merge_turn(local_turn, remote_turn))

    collapsed = _collapse_duplicate_turns(merged)
    _note(notes, f"dropped {stale} stale page copies from the prefix, "
                 f"folded {len(merged) - len(collapsed)} duplicate messages, "
                 f"appended {added} new ones")
    return _normalize_transcript(collapsed), added
