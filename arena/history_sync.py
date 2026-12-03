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


def agentic_messages(session: Any) -> List[Dict[str, Any]]:
    """Best-effort local messages for one cloud Arena Agent (agentic) session.

    The session endpoint returns AI SDK style messages: items carry either
    ``parts`` (typed part dicts) or ``content``. Anything unrecognised is
    skipped — importing the session coordinates matters more than a perfect
    transcript: continuation must work even if the payload shape drifts.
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
        if role == "user":
            if tools:
                # Tool results belong to the assistant turn that called them,
                # even when that turn carried no visible text.
                if not messages or messages[-1].get("role") != "assistant":
                    messages.append({"role": "assistant", "text": "", "text_b": "",
                                     "names": {"a": "Agent", "b": None}, "tools": []})
                merge_tools(messages[-1].setdefault("tools", []), tools)
            if text:
                # Arena stored what we sent: the protocol preamble plus the
                # user's own words. Only the words belong in the transcript.
                messages.append({"role": "user", "text": strip_injected_preamble(text)})
            continue
        if not text and not tools:
            continue
        assistant = {"role": "assistant", "text": text, "text_b": "",
                     "names": {"a": "Agent", "b": None}}
        if tools:
            assistant["tools"] = [dict(tool) for tool in tools]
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


def _aligned_prefix(local_sigs: List[Tuple[str, ...]], remote_sigs: List[Tuple[str, ...]]) -> int:
    """How many leading turns are certainly the same conversation."""
    matched = 0
    for local_sig, remote_sig in zip(local_sigs, remote_sigs):
        if not _turns_compatible(local_sig, remote_sig):
            break
        matched += 1
    return matched


def _aligned_window(local_sigs: List[Tuple[str, ...]],
                    remote_sigs: List[Tuple[str, ...]]) -> Tuple[int, int]:
    """Where the remote transcript sits inside the local one: ``(offset, run)``.

    Arena's session snapshot is a sliding window over the LAST turns of a
    conversation, so for any chat longer than that window the remote turn 0 is
    not the local turn 0.  Aligning only at offset 0 (what refresh used to do)
    therefore failed on every long chat, and the whole window was appended as
    "new" turns - the transcript doubled and kept growing on each refresh.
    The longest run of compatible turns wins; a full-window match is final.
    """
    if not remote_sigs:
        return 0, 0
    best_offset, best_run = 0, 0
    for offset in range(len(local_sigs)):
        run = 0
        while (offset + run < len(local_sigs) and run < len(remote_sigs)
               and _turns_compatible(local_sigs[offset + run], remote_sigs[run])):
            run += 1
        if run > best_run:
            best_offset, best_run = offset, run
            if run == len(remote_sigs):
                break
    return best_offset, best_run


def _collapse_preamble_duplicates(messages: List[Dict[str, Any]],
                                 sigs: List[Tuple[str, ...]]) -> Tuple[List[Dict[str, Any]], int]:
    """Undo the doubling older refreshes baked into a transcript.

    A corrupted chat holds the same turn twice: the desktop copy with the
    clean user text, and the appended Arena copy whose user text still carries
    the injected preamble.  Both now normalise to one signature, so a later
    turn whose signature equals an earlier one - but whose RAW user text
    differs, i.e. exactly the preamble variant - is the duplicate.  Requiring
    the raw texts to differ is what keeps genuine repeats safe: a user who
    sends "continue" three times has three identical raw turns and they are
    never collapsed.  The answer that follows must match too, and the surviving
    pair absorbs the duplicate's desktop-only details.
    """
    drop: set = set()
    for index in range(1, len(messages)):
        if index in drop:
            continue
        item = messages[index]
        if str(item.get("role") or "") != "user":
            continue
        for earlier in range(index):
            if earlier in drop or sigs[earlier] != sigs[index]:
                continue
            if str(messages[earlier].get("text") or "") == str(item.get("text") or ""):
                continue  # identical raw text: a real repeated message
            follow_local = messages[index + 1] if index + 1 < len(messages) else None
            follow_earlier = messages[earlier + 1] if earlier + 1 < len(messages) else None
            if follow_local is not None and follow_earlier is not None:
                if not _turns_compatible(_message_signature(follow_earlier),
                                        _message_signature(follow_local)):
                    continue
            drop.add(index)
            messages[earlier] = _merge_pair(messages[earlier], item)
            if follow_local is not None and follow_earlier is not None and earlier + 1 < len(messages):
                messages[earlier + 1] = _merge_pair(follow_earlier, follow_local)
                drop.add(index + 1)
            break
    if not drop:
        return messages, 0
    return [item for position, item in enumerate(messages) if position not in drop], len(drop)


def merge_messages(local_messages: Any, remote_messages: Any) -> Tuple[List[Dict[str, Any]], int]:
    """Merge a fresh Arena transcript into an existing local one.

    The remote transcript is a window over the tail of the conversation, so it
    is placed at its real offset inside the local one: shared turns keep their
    local desktop-only details (tool calls, votes, saved media choices) and
    gain missing remote metadata, and only the turns past the local end are
    appended.  When nothing aligns at all, every local entry is kept and only
    remote turns with an unseen signature are added.  Either way the result is
    then cleaned: turns an earlier turn already represents (the doubling older
    refreshes produced) are collapsed and user turns lose any injected
    protocol preamble, which was never meant to be part of the transcript.
    The return value is ``(merged, added)``.
    """
    local = [dict(item) for item in local_messages if isinstance(item, dict)] if isinstance(local_messages, list) else []
    remote = [dict(item) for item in remote_messages if isinstance(item, dict)] if isinstance(remote_messages, list) else []
    added = 0
    if not remote:
        merged = local
    else:
        local_sigs = [_message_signature(item) for item in local]
        remote_sigs = [_message_signature(item) for item in remote]
        offset, run = _aligned_window(local_sigs, remote_sigs)
        if run:
            shared = [_merge_pair(local_item, remote_item)
                      for local_item, remote_item in zip(local[offset:offset + run], remote[:run])]
            merged = local[:offset] + shared + local[offset + run:]
            for message in remote[run:]:
                merged.append(message)
                added += 1
        else:
            seen = Counter(local_sigs)
            merged = local
            for message, signature in zip(remote, remote_sigs):
                if seen[signature] > 0:
                    seen[signature] -= 1
                    continue
                merged.append(message)
                seen[signature] += 1
                added += 1
    merged, _dropped = _collapse_preamble_duplicates(
        merged, [_message_signature(item) for item in merged])
    # Last line of defence for chats corrupted before this fix: no protocol
    # preamble survives in a stored user turn, so the UI can never show it.
    for item in merged:
        if str(item.get("role") or "") == "user" and item.get("text"):
            cleaned = strip_injected_preamble(item["text"])
            if cleaned != item["text"]:
                item["text"] = cleaned
    return merged, added
