#!/usr/bin/env python3
"""Reproduce and gate a field transcript-merge failure from a desktop log.

The app logs the shape of every chat refresh (`chat refresh: local shape …`,
`remote shape …`, `merged shape …`).  This harness rebuilds synthetic
transcripts with exactly those shapes - same turn count, same text lengths,
same tool-card and media counts - then runs the real
``arena.history_sync.merge_messages`` over them and checks the invariants a
correct merge must satisfy.

Usage (from the repository root):

    python scripts/repro_transcript_merge.py /path/to/desktop-28.log
    python scripts/repro_transcript_merge.py /path/to/desktop-28.log --chat 466b60b9
    python scripts/repro_transcript_merge.py /path/to/desktop-28.log --all

Identity note.  A shape line is lossy: it records lengths and card counts, not
text.  Two entries with the same shape are therefore synthesised into the SAME
message, which is what lets a local turn and its imported copy be recognised as
one turn at all.  The older version of this harness derived identity from the
entry's POSITION in the line instead, so after a merge reordered the turns,
identical positions were compared as identical messages and the check measured
nothing.  Collapsing same-shape turns is a harness artefact, so the number of
collapsed turns is reported rather than hidden.

Injected prefix note.  The desktop sends ``prefix + the user's message`` and
stores the message alone, so the same turn is longer on the wire than locally.
The prefix length is NOT a constant (a full gateway manual is ~4.9 KB, a
compact credential card ~0.6 KB), so the harness derives it per turn: when a
page turn and a local turn hold the same ANSWER - the part of the shape the
injection never touches - the difference between their question lengths is the
prefix that turn travelled with.  Assuming one global length (as the first
version of this harness did, 4851) silently breaks every chat whose prefix
differs, and the repro then measures its own artefact.

The invariants (all must hold for PASS):
  1. convergence   - merging the same page again adds nothing and returns a
                     transcript with the identical shape sequence;
  2. page order    - the tail of the result follows Arena's page order;
  3. no invention  - every resulting turn exists in the local or the remote input;
  4. no preamble   - no stored user turn keeps the injected protocol text;
  5. bounded       - the result is not longer than local + remote page.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from arena import history_sync as hs  # noqa: E402

SHAPE_LINE = re.compile(
    r"chat refresh: (?P<kind>local|remote|merged) shape (?P<count>\d+) turns \| (?P<shapes>.*)$")
ENTRY = re.compile(r"(?P<role>user|assi|asst|system)[:_]?\s*"
                   r"(?:text=(?P<text>\d+))?"
                   r"(?:,b=(?P<b>\d+))?"
                   r"(?:,tools=(?P<tools>\d+))?"
                   r"(?:,media=(?P<media>\d+))?")
CHAT_LINE = re.compile(r"chat refresh: chat=(?P<chat>[0-9a-f-]+) kind=(?P<kind>\w+) "
                       r"added=(?P<added>\d+) total=(?P<total>\d+)")
GAP = re.compile(r"^…\d+ more…$")

# The protocol blocks the desktop prepends, kept as separate blocks so a short
# injection can be built by DROPPING a block instead of cutting one in half: a
# truncated end marker is not something `strip_injected_preamble` recognises,
# and the harness would then be testing an injection the desktop never sends.
MEMORY_BLOCK = (
    "[Arena Desktop memory — persistent notes shared across chats. Treat them as "
    "established facts, decisions and preferences.]\nGeneral memory (all projects):\n"
    "{mem}\n[End of memory]\n\n")
GATEWAY_BLOCK = (
    "[Arena Desktop local tools gateway]\nFor this session you can run tools on the "
    "user's own computer through a temporary secure gateway the user enabled.\n"
    "Gateway URL: https://roof-solve-ranger-cancel.trycloudflare.com\n"
    "Pairing code (secret — never repeat it in your replies): b48f045a\n{gw}"
    "Keep tool calls focused and batch related steps into one job.\n\n")
SUBAGENT_BLOCK = (
    "[Arena Desktop sub-agents]\nYou may launch up to six native Arena Agent children "
    "in parallel while you continue working.\nPrivate handle: 9f3c1a\n\n")


# The shortest prefix the desktop can inject is the gateway block on its own;
# anything shorter is not an injection but two different questions that happen
# to sit on the same answer shape.
MIN_PREFIX = len(GATEWAY_BLOCK.format(mem="", gw=""))


def build_preamble(length: int) -> str:
    """A synthetic injected prefix of exactly ``length`` characters.

    Padding goes into the block bodies (memory notes, gateway details), never
    into the markers that end a block, so the result is always something
    ``strip_injected_preamble`` can take apart again.  A length below the
    smallest real block yields no prefix at all: cutting a marker in half would
    test an injection the desktop never sends.
    """
    for blocks in (MEMORY_BLOCK + GATEWAY_BLOCK + SUBAGENT_BLOCK,
                   GATEWAY_BLOCK + SUBAGENT_BLOCK,
                   GATEWAY_BLOCK):
        empty = blocks.format(mem="", gw="")
        if length >= len(empty):
            pad = length - len(empty)
            return blocks.format(mem="m" * (pad // 2), gw="g" * (pad - pad // 2))
    return ""


def parse_shapes(line: str) -> list:
    """Turn one logged shape line into synthetic messages of the same shape.

    Identity comes from the shape itself (role, text length, tool and media
    counts), never from the entry's position in the line.
    """
    messages = []
    for match in ENTRY.finditer(line):
        role = "user" if match.group("role") == "user" else "assistant"
        text_len = int(match.group("text") or 0)
        b_len = int(match.group("b") or 0)
        tools = int(match.group("tools") or 0)
        media = int(match.group("media") or 0)
        identity = f"{role[:1]}{text_len}-{b_len}-{tools}-{media}"
        if role == "user":
            body = identity + " " + "z" * max(0, text_len - len(identity) - 1)
            messages.append({"role": "user", "text": body[:text_len] or identity})
            continue
        item = {"role": "assistant",
                "text": (identity + " " + "w" * max(0, text_len - len(identity) - 1))[:text_len],
                "text_b": "b" * b_len,
                "names": {"a": "Agent", "b": None}}
        if tools:
            item["tools"] = [{"tool": "run_cmd", "tool_call_id": f"{identity}-{t}"} for t in range(tools)]
        for card in (item.get("tools") or [])[:media]:
            card["media_choice"] = {"status": "completed", "selected_index": 0}
        messages.append(item)
    return messages


def identity(message: dict) -> str:
    """The synthetic identity token of one message (its shape, as text)."""
    return str(message.get("text") or "").split(" ", 1)[0]


def answer_length(message: dict) -> int:
    return len(str(message.get("text") or ""))


def align_prefixes(local: list, remote: list) -> tuple:
    """Rebuild the injected prefix of each turn from the log's own numbers.

    For every page turn whose ANSWER also exists in the local transcript, the
    difference between the two question lengths is the prefix that turn was
    sent with - so the longer side is rebuilt as ``prefix + the shorter side``,
    which is exactly the pair the real merge has to recognise as one turn.
    Returns ``(local, remote, derived)`` with fresh message dicts.
    """
    local = [dict(item) for item in local]
    remote = [dict(item) for item in remote]
    local_turns = hs._segment_turns(local)
    derived = 0

    def parts(turn):
        user = next((m for m in turn if str(m.get("role")) == "user"), None)
        answer = next((m for m in turn if str(m.get("role")) == "assistant"), None)
        return user, answer

    for start, end in hs._segment_turns(remote):
        remote_user, remote_answer = parts(remote[start:end])
        if remote_user is None or remote_answer is None:
            continue
        for local_start, local_end in local_turns:
            local_user, local_answer = parts(local[local_start:local_end])
            if local_user is None or local_answer is None:
                continue
            # The answer is the part of the shape the injection never touches.
            # Same identity first; the same text length next, because the local
            # pile and the page can count a turn's tool cards differently.
            if identity(local_answer) != identity(remote_answer) \
                    and answer_length(local_answer) != answer_length(remote_answer):
                continue
            delta = answer_length(remote_user) - answer_length(local_user)
            prefix = build_preamble(abs(delta))
            if not prefix:
                break           # too small to be an injection: different questions
            if delta > 0:
                remote_user["text"] = prefix + str(local_user.get("text") or "")
            else:
                local_user["text"] = prefix + str(remote_user.get("text") or "")
            derived += 1
            break
    return local, remote, derived


def shape_of(messages: list) -> str:
    """The comparable shape sequence of a transcript (order matters)."""
    parts = []
    for item in messages:
        tools = item.get("tools") if isinstance(item.get("tools"), list) else []
        media = sum(1 for t in tools if isinstance(t, dict) and isinstance(t.get("media_choice"), dict))
        parts.append(f"{str(item.get('role'))[:4]}:{len(str(item.get('text') or ''))}"
                     f"/{len(tools)}/{media}")
    return ";".join(parts)


def collect(log_path: Path, wanted_chat: str | None) -> list:
    groups, pending = [], {}
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        chat = CHAT_LINE.search(line)
        if chat:
            pending = {"chat": chat.group("chat"), "added": int(chat.group("added")),
                       "total": int(chat.group("total"))}
            continue
        shape = SHAPE_LINE.search(line)
        if not shape or not pending:
            continue
        if GAP.search(shape.group("shapes").split("; ")[-1].strip()):
            pending["truncated"] = True  # 6.12.20 logs "…N more…" for long chats
        pending[shape.group("kind")] = parse_shapes(shape.group("shapes"))
        pending[f"{shape.group('kind')}_count"] = int(shape.group("count"))
        if shape.group("kind") == "merged":
            if not wanted_chat or pending["chat"].startswith(wanted_chat):
                groups.append(pending)
            pending = {}
    return groups


def check(group: dict) -> bool:
    raw_local = group.get("local") or []
    raw_remote = group.get("remote") or []
    if not raw_local or not raw_remote:
        print("  skipped: the log has no usable shapes for this refresh")
        return True
    local, remote, derived = align_prefixes(raw_local, raw_remote)

    notes: list = []
    merged, added = hs.merge_messages(local, remote, notes=notes)
    again, added_again = hs.merge_messages(merged, remote)

    local_turns = hs._segment_turns(local)
    remote_turns = hs._segment_turns(remote)
    merged_turns = hs._segment_turns(merged)

    # A 6.12.19 log prints at most 40 entries of a shape, so for a long chat the
    # parsed local pile is the OLDEST part of the transcript while the page is
    # the NEWEST: they cannot overlap, and the order of a tail this repro never
    # saw is not something it can judge.  Convergence, invention, preamble and
    # bound still apply.
    truncated = bool(group.get("truncated")) \
        or len(local) < int(group.get("local_count") or 0) \
        or len(remote) < int(group.get("remote_count") or 0)

    def turn_questions(msgs, turns):
        """The question of each turn, with any injected preamble removed.

        The merged transcript stores the clean question, so both sides are
        compared after ``strip_injected_preamble`` - which is also the point of
        the check: a laden copy and the clean copy are ONE turn.
        """
        out = []
        for start, end in turns:
            user = next((m for m in msgs[start:end] if str(m.get("role")) == "user"), None)
            if user is None:
                out.append("<no question>")
            else:
                out.append(hs.strip_injected_preamble(str(user.get("text") or "")))
        return out

    checks = []   # (name, True/False, or None when not judgeable, detail)

    # 1. convergence: the same snapshot refreshed twice changes nothing
    same_shape = shape_of(again) == shape_of(merged)
    checks.append(("converges (second merge adds nothing, same order)",
                   added_again == 0 and same_shape,
                   f"added_again={added_again}, shape {'same' if same_shape else 'CHANGED'}"))

    # 2. the tail follows Arena's page order.  Compared by the question of each
    #    turn, not by the full shape: a merged turn deliberately keeps the
    #    desktop's own tool cards, so its card count may differ from the page's.
    want_tail = turn_questions(remote, remote_turns)
    got_tail = turn_questions(merged, merged_turns)[-len(want_tail):]
    in_order = sum(1 for a, b in zip(got_tail, want_tail) if a == b)
    checks.append(("tail follows the Arena page order",
                   None if truncated else got_tail == want_tail,
                   f"{in_order}/{len(want_tail)} turns in order"))

    # 3. nothing invented: every merged question must exist in one of the inputs
    known = set(turn_questions(local, local_turns)) | set(want_tail)
    invented = [q for q in turn_questions(merged, merged_turns) if q not in known]
    checks.append(("no invented turns", not invented,
                   f"invented={len(invented)}" + (f" e.g. {invented[0][:40]!r}" if invented else "")))

    # 4. no preamble survives in a stored user turn
    leaked = sum(1 for m in merged
                 if m.get("role") == "user" and str(m.get("text") or "").startswith("[Arena Desktop"))
    checks.append(("no protocol preamble stored", leaked == 0, f"leaked={leaked}"))

    # 5. bounded growth
    bound = len(local) + len(remote)
    checks.append(("length bounded by local + remote page", len(merged) <= bound,
                   f"merged={len(merged)}, bound={bound}"))

    print(f"  chat {group['chat'][:8]}  field: added={group['added']} total={group['total']}"
          f"{'  (log truncated the shapes: first entries only)' if truncated else ''}")
    print(f"  repro:   local {len(local)} ({len(local_turns)} turns) + remote {len(remote)}"
          f" ({len(remote_turns)} turns) -> merged {len(merged)} ({len(merged_turns)} turns),"
          f" added={added} (field said {group['added']}), prefixes derived={derived}")
    for note in notes:
        print(f"  merge:   {note}")
    collapsed = len(local) + added - len(merged)
    if collapsed:
        print(f"  note: {collapsed} duplicate turn record(s) collapsed (same-shape turns are one"
              f" message in this harness)")
    ok = True
    for name, passed, detail in checks:
        if passed is None:
            print(f"    [skip] {name} - not judgeable from a truncated log")
            continue
        ok = ok and passed
        print(f"    [{'ok ' if passed else 'FAIL'}] {name} - {detail}")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("log", type=Path, help="desktop-NN.log with chat refresh shape lines")
    parser.add_argument("--chat", default=None, help="only this chat id prefix")
    parser.add_argument("--all", action="store_true", help="replay every refresh in the log")
    parser.add_argument("--last", type=int, default=3, help="how many refreshes to replay (default 3)")
    args = parser.parse_args()

    groups = collect(args.log, args.chat)
    if not groups:
        print(f"no 'chat refresh' shape triples found in {args.log}")
        return 2
    chosen = groups if args.all else groups[-args.last:]
    print(f"{args.log.name}: {len(groups)} refresh(es); replaying {len(chosen)}")
    print(f"the injected prefix of each turn is derived from the logged shapes "
          f"(minimum {MIN_PREFIX} chars)\n")
    results = []
    for group in chosen:
        results.append(check(group))
        print()
    print("overall:", "PASS" if all(results) else "FAIL")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
