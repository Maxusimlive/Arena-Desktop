#!/usr/bin/env python3
"""Reproduce a field transcript-merge failure from a desktop log.

The app logs the shape of every chat refresh (`chat refresh: local shape …`,
`remote shape …`, `merged shape …`).  This harness rebuilds synthetic
transcripts with exactly those shapes - same turn count, same text lengths,
same tool-card counts, and user turns above ``--preamble-min`` reconstructed
as ``preamble + clean text`` the way the desktop really sends them - then runs
the real ``arena.history_sync.merge_messages`` over them and reports whether
the merge converged.

Usage (from the repository root):

    python scripts/repro_transcript_merge.py /path/to/desktop-28.log
    python scripts/repro_transcript_merge.py /path/to/desktop-28.log --chat 466b60b9

Healthy output looks like ``added=0``, ``merged == local`` and
``alignment run == remote turns``.  The 6.12.19 field failure reproduces as
``local 51 + remote 20 -> merged 57, added=19`` with an alignment run of 1.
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

# The protocol preamble the desktop prepends to the text it sends.  Its length
# in the field log of 2026-12-03 was a constant 4851 characters (5397-546,
# 5329-478, 5211-360, 5191-340), so the reconstruction pads to --preamble-len.
PREAMBLE_TEMPLATE = (
    "[Arena Desktop memory — persistent notes shared across chats. Treat them as "
    "established facts, decisions and preferences.]\nGeneral memory (all projects):\n"
    "{mem}\n[End of memory]\n\n"
    "[Arena Desktop local tools gateway]\nFor this session you can run tools on the "
    "user's own computer through a temporary secure gateway the user enabled.\n"
    "Gateway URL: https://roof-solve-ranger-cancel.trycloudflare.com\n"
    "Pairing code (secret — never repeat it in your replies): b48f045a\n{gw}"
    "Keep tool calls focused and batch related steps into one job.\n\n"
    "[Arena Desktop sub-agents]\nYou may launch up to six native Arena Agent children "
    "in parallel while you continue working.\nPrivate handle: 9f3c1a\n\n")


def build_preamble(length: int) -> str:
    fixed = PREAMBLE_TEMPLATE.format(mem="", gw="")
    if length <= len(fixed):
        return fixed[:length]
    pad = length - len(fixed)
    return PREAMBLE_TEMPLATE.format(mem="m" * (pad // 2), gw="g" * (pad - pad // 2))


def parse_shapes(line: str) -> list:
    """Turn one logged shape line into synthetic messages of the same shape."""
    messages = []
    for index, match in enumerate(ENTRY.finditer(line)):
        role = "user" if match.group("role") == "user" else "assistant"
        text_len = int(match.group("text") or 0)
        tools = int(match.group("tools") or 0)
        if role == "user":
            messages.append({"role": "user", "text": f"u{index:03d} " + "z" * max(0, text_len - 5)})
        else:
            item = {"role": "assistant",
                    "text": f"a{index:03d} " + "w" * max(0, text_len - 5),
                    "text_b": "", "names": {"a": "Agent", "b": None}}
            if tools:
                item["tools"] = [{"tool": "run_cmd", "tool_call_id": f"c{index}-{t}"}
                                 for t in range(tools)]
            messages.append(item)
    return messages


def reladen(messages: list, preamble: str, threshold: int) -> list:
    """Restore the wire form of user turns that were logged as preamble-laden.

    The log prints the length of the STORED text, and a stored length above
    ``threshold`` means the turn still carries the injected preamble, so the
    synthetic turn is rebuilt as ``preamble + clean`` with the same total
    length - which is what Arena's snapshot returns for that turn.
    """
    out = []
    for item in messages:
        if item["role"] == "user" and len(item["text"]) >= threshold and len(item["text"]) > len(preamble):
            clean_len = len(item["text"]) - len(preamble)
            out.append({"role": "user", "text": preamble + item["text"][:clean_len]})
        else:
            out.append(dict(item))
    return out


def collect(log_path: Path, wanted_chat: str | None) -> list:
    """Every (local, remote, merged, added, total) triple in the log."""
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
        pending[shape.group("kind")] = parse_shapes(shape.group("shapes"))
        pending[f"{shape.group('kind')}_count"] = int(shape.group("count"))
        if shape.group("kind") == "merged":
            if not wanted_chat or pending["chat"].startswith(wanted_chat):
                groups.append(pending)
            pending = {}
    return groups


def report(group: dict, preamble: str, threshold: int) -> bool:
    local = reladen(group.get("local") or [], preamble, threshold)
    remote = reladen(group.get("remote") or [], preamble, threshold)
    if not local or not remote:
        print("  skipped: the log truncated one of the shapes")
        return True
    merged, added = hs.merge_messages(local, remote)
    offset, run = hs._aligned_window([hs._message_signature(m) for m in local],
                                     [hs._message_signature(m) for m in remote])
    users = [str(m.get("text") or "") for m in merged if m.get("role") == "user"]
    duplicates = len(users) - len(set(users))
    leaked = sum(1 for text in users if text.startswith("[Arena Desktop"))
    again, added_again = hs.merge_messages(merged, remote)
    print(f"  chat {group['chat'][:8]}  field: added={group['added']} total={group['total']}")
    print(f"  repro:   local {len(local)} + remote {len(remote)} -> merged {len(merged)}, added={added}")
    print(f"  alignment: offset={offset} run={run}/{len(remote)}   (run must equal the remote turn count)")
    print(f"  duplicate user turns: {duplicates}   preamble leaked: {leaked}")
    print(f"  idempotent: second merge added={added_again}, length {len(again)} "
          f"({'stable' if len(again) == len(merged) and added_again == 0 else 'STILL GROWING'})")
    ok = (added == 0 and len(merged) == len(local) and run == len(remote)
          and duplicates == 0 and leaked == 0 and added_again == 0 and len(again) == len(merged))
    print("  verdict:", "PASS" if ok else "FAIL - the merge does not converge")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path, help="desktop-NN.log with chat refresh shape lines")
    parser.add_argument("--chat", default=None, help="only this chat id prefix")
    parser.add_argument("--preamble-len", type=int, default=4851,
                        help="length of the injected preamble in the field (default 4851)")
    parser.add_argument("--preamble-min", type=int, default=4000,
                        help="stored user-text length that means 'preamble-laden' (default 4000)")
    parser.add_argument("--last", type=int, default=3, help="how many refreshes to replay (default 3)")
    args = parser.parse_args()

    preamble = build_preamble(args.preamble_len)
    groups = collect(args.log, args.chat)
    if not groups:
        print(f"no 'chat refresh' shape triples found in {args.log}")
        return 2
    print(f"{args.log.name}: {len(groups)} refresh(es); replaying the last {min(args.last, len(groups))}")
    print(f"preamble reconstructed at {len(preamble)} chars; threshold {args.preamble_min}\n")
    results = [report(group, preamble, args.preamble_min) for group in groups[-args.last:]]
    print("\noverall:", "PASS" if all(results) else "FAIL")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
