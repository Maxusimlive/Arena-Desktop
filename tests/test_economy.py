"""Request economy: the rules the model reads and the counting the user sees.

One round of a tool loop is one request, and a request is the scarce resource
in both modes - an Arena round spends the daily balance, an API round spends a
provider quota that on a free tier is 50/day and counts failed attempts too.
These tests hold the two halves of the answer: the wording that makes one
request carry more work, and the numbers that say whether it did.
"""

from arena import agent, economy
from arena.economy import TurnBudget


# --------------------------------------------------------------------------
# The rules the model reads
# --------------------------------------------------------------------------

def test_rules_state_the_budget_and_the_three_ways_to_spend_less():
    text = economy.rules(8)
    assert "8 tool rounds" in text
    assert "Script instead of stepping" in text          # code as the loop
    assert "ONE run_cmd" in text and "ten calls cost ten" in text
    assert "Plan first, then batch" in text
    assert "first batch of independent calls" in text      # batching
    assert f"{economy.WRAP_UP_ROUNDS} or fewer remain" in text
    # the per-round line is the one that insists on a single reply
    assert "ONE reply" in TurnBudget(8).note()


def test_rules_follow_the_budget_they_are_given():
    assert "3 tool rounds" in economy.rules(3)
    assert "12 tool rounds" in economy.rules(12)


def test_the_tool_guide_carries_the_rules_with_the_real_limit():
    guide = agent.guide("/tmp/ws", "Auto", agent.MODE_NOTES["auto"])
    assert "Script instead of stepping" in guide
    assert f"{agent.MAX_ROUNDS} tool rounds" in guide
    # one source of truth for the limit, or the guide and the loop disagree
    assert agent.MAX_ROUNDS == economy.DEFAULT_MAX_ROUNDS


# --------------------------------------------------------------------------
# Counting a round
# --------------------------------------------------------------------------

def test_count_outcomes_reads_status_and_cache_markers():
    outcomes = [
        ({"name": "ls"}, "ok", "file1\nfile2"),
        ({"name": "ls"}, "ok", "[Arena Desktop] Same result as earlier in this turn - not repeated."),
        ({"name": "read_file"}, "ok", "== a.py ==\n[unchanged since your last read - content not repeated]"),
        ({"name": "write_file"}, "denied by the user", ""),
        ({"name": "run_cmd"}, "blocked: repeated call", "not run"),
        ({"name": "run_cmd"}, "blocked: plan mode is read-only", ""),
        ({"name": "edit_file"}, "error", "no such file"),
        "not a triple",
    ]
    assert economy.count_outcomes(outcomes) == {"calls": 7, "blocked": 2, "denied": 1, "cached": 2}


def test_count_outcomes_of_nothing_is_nothing():
    assert economy.count_outcomes([]) == {"calls": 0, "blocked": 0, "denied": 0, "cached": 0}
    assert economy.count_outcomes(None)["calls"] == 0


def test_a_round_costs_one_request_however_many_calls_it_carried():
    budget = TurnBudget(8)
    budget.used_outcomes([("a", "ok", "x"), ("b", "ok", "y"), ("c", "ok", "z")])
    assert budget.rounds == 1 and budget.calls == 3
    assert budget.batched == 2, "two calls rode along and cost no request of their own"
    assert budget.biggest_batch == 3


def test_batched_is_never_negative_when_a_round_makes_no_calls():
    budget = TurnBudget(4)
    budget.used_outcomes([])
    assert budget.rounds == 1 and budget.calls == 0 and budget.batched == 0


def test_blocked_denied_and_cached_accumulate_across_rounds():
    budget = TurnBudget(8)
    budget.used_outcomes([("a", "ok", "x"), ("b", "denied by the user", "")])
    budget.used_outcomes([("c", "blocked: repeated call", "n"),
                          ("d", "ok", "[Arena Desktop] Same result as earlier in this turn")])
    stats = budget.stats()
    assert (stats["requests"], stats["calls"], stats["denied"], stats["blocked"], stats["cached"]) == (2, 4, 1, 1, 1)
    assert stats["batched"] == 2 and stats["left"] == 6


# --------------------------------------------------------------------------
# What the model is told, round by round
# --------------------------------------------------------------------------

def test_the_note_counts_down_and_keeps_the_batching_rules():
    budget = TurnBudget(8)
    first = budget.note()
    assert "0 of 8 tool rounds used, 8 left" in first
    assert "ONE reply" in first and "run_cmd script" in first

    budget.used_outcomes([("a", "ok", "x"), ("b", "ok", "y")])
    second = budget.note()
    assert "1 of 8 tool rounds used, 7 left" in second
    assert "2 tool calls so far, 1 of them riding along in batches" in second


def test_the_note_turns_into_a_wrap_up_on_the_last_rounds():
    budget = TurnBudget(4)
    for _ in range(4 - economy.WRAP_UP_ROUNDS):
        budget.used_outcomes([("a", "ok", "x")])
    assert budget.wrapping_up and not budget.exhausted
    note = budget.note()
    assert "2 left" in note and "Finish the step you are on" in note
    assert "do not start new tool work" in note
    # a wrap-up note stops advertising new work
    assert "run_cmd script" not in note


def test_a_spent_budget_tells_the_model_to_answer_now():
    budget = TurnBudget(2)
    budget.used_outcomes([("a", "ok", "x")])
    budget.used_outcomes([("b", "ok", "y")])
    assert budget.exhausted and budget.left == 0
    note = budget.note()
    assert "Tool budget spent: 2 of 2" in note
    assert "no further tool calls will run" in note


def test_plural_forms_read_like_sentences():
    one = TurnBudget(8)
    one.used_outcomes([("a", "ok", "x")])
    assert "1 tool call so far" in one.note() and "1 tool calls" not in one.note()
    assert one.summary() == "1 tool call in 1 request."

    blocked = TurnBudget(8)
    blocked.used_outcomes([("a", "blocked: repeated call", "n")])
    assert "1 repeated call blocked" in blocked.summary()
    blocked.used_outcomes([("b", "blocked: repeated call", "n"), ("c", "blocked: safety", "")])
    assert "3 repeated calls blocked" in blocked.summary()


def test_summary_is_none_when_no_tools_ran_and_mentions_a_spent_budget():
    assert TurnBudget(8).summary() is None
    spent = TurnBudget(2)
    spent.used_outcomes([("a", "ok", "x")])
    spent.used_outcomes([("b", "ok", "y")])
    text = spent.summary()
    assert "2 tool calls in 2 requests" in text and "budget of 2 tool rounds spent" in text


def test_stats_carry_the_numbers_the_ui_shows():
    budget = TurnBudget(8)
    budget.used_outcomes([("a", "ok", "x"), ("b", "ok", "y")])
    stats = budget.stats()
    assert set(stats) == {"requests", "max_rounds", "calls", "batched", "biggest_batch",
                          "blocked", "cached", "denied", "left"}
    assert stats["requests"] == 1 and stats["max_rounds"] == 8 and stats["left"] == 7


def test_a_zero_or_negative_budget_still_leaves_one_round():
    assert TurnBudget(0).max_rounds == 1
    assert TurnBudget(-3).max_rounds == 1
