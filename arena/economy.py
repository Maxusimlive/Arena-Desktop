"""Fewer requests for the same work: the rules and the counting for a tool loop.

One round of a tool loop is one request to the model, and a request is the
scarce thing in both modes this app has: an Arena round spends the user's daily
balance, an API-mode round spends a provider quota that on a free tier is
20 requests/min and 50/day. The counter itself cannot be cheated - it lives on
the provider's side, keyed to the account, and failed attempts count too - so
the loop does the only thing that actually helps: it makes each request carry
more work.

Four rules, all protocol-independent:

*batch*   every independent call goes in ONE reply, not one call per round;
*script*  a series of commands is one ``run_cmd`` whose script runs them all,
          not ten calls that cost ten requests;
*plan*    a multi-step task starts with the whole plan plus its first batch,
          so the shape of the work is paid for once;
*budget*  the model is told how many rounds it has and how many are left, so it
          finishes instead of wandering into the limit and getting cut off.

And one measurement, because a saving nobody can see is a rumour:
:class:`TurnBudget` counts rounds (= requests), calls, blocked repeats and
cache hits, and reports how many calls rode along in batches. Both tracks use
this module - Arena's Direct/Battle tool loop and API mode - so the wording the
model sees and the numbers the user sees are the same in either.
"""

from __future__ import annotations

from typing import Any, Optional

# One round = one request. Eight is enough for a real task and short enough
# that a model looping on a broken call cannot burn a whole daily quota.
DEFAULT_MAX_ROUNDS = 8

# At this many rounds left the note stops suggesting and starts wrapping up.
WRAP_UP_ROUNDS = 2

RULES = """Work in as few rounds as you can: every round is one more request against the user's balance or API quota, and a quota is the one thing this app cannot get back for you.
Script instead of stepping: when the next steps are commands, send ONE run_cmd whose script does all of them (for example `set -e; cmd1; cmd2; cmd3`, or a short `python -c "..."`) and read its output, instead of one call per command. Ten commands in one script cost one request; ten calls cost ten.
Plan first, then batch: for a multi-step task, write the plan in the SAME reply as the first batch of independent calls - all the listings and reads you need at once - and only then start changing things.
Budget: you have {max_rounds} tool rounds for this reply. Each results message says how many are left. When {wrap_up} or fewer remain, finish the step you are on and answer with your summary - do not start new tool work, or the turn will be cut off mid-task."""


def rules(max_rounds: int = DEFAULT_MAX_ROUNDS) -> str:
    """The economy paragraph for a tool guide, with the real budget in it."""
    return RULES.format(max_rounds=int(max_rounds), wrap_up=WRAP_UP_ROUNDS)


# What a cache hit says in the tool result. Both loops answer a repeated
# listing or an unchanged file with one of these instead of the whole output,
# which is a request saved without the model doing anything differently.
CACHED_MARKERS = ("Same result as earlier in this turn", "unchanged since your last read")


def count_outcomes(outcomes) -> dict[str, int]:
    """Count one round's results: ``(call, status, output)`` triples.

    Counting here rather than at each execution branch keeps the numbers
    honest - a branch added later is counted by its status like any other -
    and makes the accounting testable without running a single tool.
    """
    calls = blocked = denied = cached = 0
    for item in outcomes or ():
        try:
            _call, status, output = item
        except (TypeError, ValueError):
            continue
        calls += 1
        text = str(status or "")
        if text.startswith("blocked"):
            blocked += 1
        elif text.startswith("denied"):
            denied += 1
        body = str(output or "")
        if any(marker in body for marker in CACHED_MARKERS):
            cached += 1
    return {"calls": calls, "blocked": blocked, "denied": denied, "cached": cached}


class TurnBudget:
    """What one turn may spend, and what it actually spent.

    ``rounds`` are requests: the model was asked once per round, no matter how
    many calls it packed into that round. ``calls`` are the tool executions.
    The difference is the saving - calls that did not need a request of their
    own because they travelled in a batch.
    """

    def __init__(self, max_rounds: int = DEFAULT_MAX_ROUNDS, label: str = "tool rounds"):
        self.max_rounds = max(1, int(max_rounds))
        self.label = str(label or "tool rounds")
        self.rounds = 0
        self.calls = 0
        self.blocked = 0
        self.cached = 0
        self.denied = 0
        self.biggest_batch = 0

    # -- state ------------------------------------------------------------

    @property
    def left(self) -> int:
        return max(0, self.max_rounds - self.rounds)

    @property
    def exhausted(self) -> bool:
        return self.left <= 0

    @property
    def wrapping_up(self) -> bool:
        """True when the model should be finishing rather than starting."""
        return 0 < self.left <= WRAP_UP_ROUNDS

    @property
    def batched(self) -> int:
        """Calls that cost no request of their own because they were batched."""
        return max(0, self.calls - self.rounds)

    def used_outcomes(self, outcomes) -> None:
        """Record a round from its raw results (one request, whatever it carried)."""
        self.used_round(**count_outcomes(outcomes))

    def used_round(self, calls: int = 0, blocked: int = 0, cached: int = 0,
                   denied: int = 0) -> None:
        """Record one finished round: it cost exactly one request."""
        self.rounds += 1
        self.calls += max(0, int(calls))
        self.blocked += max(0, int(blocked))
        self.cached += max(0, int(cached))
        self.denied += max(0, int(denied))
        self.biggest_batch = max(self.biggest_batch, max(0, int(calls)))

    # -- what the model sees ----------------------------------------------

    def note(self) -> str:
        """The budget line that travels back with the tool results.

        It exists because a model that cannot see its budget spends it: the
        round limit used to be announced only on the second-to-last round, by
        which point the work was already cut into one-call-per-round pieces.
        """
        if self.exhausted:
            return (f"[Arena Desktop] Tool budget spent: {self.rounds} of {self.max_rounds} "
                    f"{self.label} used. Answer with your summary now - no further tool "
                    f"calls will run in this turn.")
        if self.wrapping_up:
            return (f"[Arena Desktop] Budget: {self.rounds} of {self.max_rounds} {self.label} used, "
                    f"{self.left} left. Finish the step you are on and answer with your summary; "
                    f"do not start new tool work.")
        spent = f"{self.calls} tool call{'' if self.calls == 1 else 's'} so far"
        if self.batched:
            spent += f", {self.batched} of them riding along in batches"
        return (f"[Arena Desktop] Budget: {self.rounds} of {self.max_rounds} {self.label} used, "
                f"{self.left} left ({spent}). Put every independent call in ONE reply, and run "
                f"a series of commands as a single run_cmd script instead of one call per "
                f"command.")

    # -- what the user sees -----------------------------------------------

    def stats(self) -> dict[str, Any]:
        """The turn's cost as numbers, for the SSE stream and the log."""
        return {
            "requests": self.rounds,
            "max_rounds": self.max_rounds,
            "calls": self.calls,
            "batched": self.batched,
            "biggest_batch": self.biggest_batch,
            "blocked": self.blocked,
            "cached": self.cached,
            "denied": self.denied,
            "left": self.left,
        }

    def summary(self) -> Optional[str]:
        """One sentence about what the turn cost, or None when there were no tools."""
        if not self.rounds:
            return None
        if not self.calls:
            return f"{self.rounds} request(s), no tool calls."
        parts = [f"{self.calls} tool call{'' if self.calls == 1 else 's'} "
                 f"in {self.rounds} request{'' if self.rounds == 1 else 's'}"]
        if self.batched:
            parts.append(f"{self.batched} of them batched, so they cost no request of their own")
        if self.biggest_batch > 1:
            parts.append(f"biggest batch {self.biggest_batch}")
        if self.cached:
            parts.append(f"{self.cached} answered from cache")
        if self.blocked:
            parts.append(f"{self.blocked} repeated call{'' if self.blocked == 1 else 's'} blocked")
        if self.denied:
            parts.append(f"{self.denied} denied")
        if self.exhausted:
            parts.append(f"budget of {self.max_rounds} {self.label} spent")
        return "; ".join(parts) + "."
