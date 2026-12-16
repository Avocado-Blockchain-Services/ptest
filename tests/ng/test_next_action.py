"""The 0.8.0 ``ptest: next:`` decision core (spec section 5, abuse cases A1-A5).

Pure: no process, no disk. Every table row names its oracle: a spec/design
row (``design.md`` section 3.1), a converted eval scenario (S4-S7, S9, S10,
S16; ids and prompts live as comments here, ``scenarios.toml`` is never read),
or an invariant (closed enum, precedence, bounded one-line rendering).
"""
from __future__ import annotations

import hashlib
import itertools
import json
import re
import signal
from pathlib import Path

import pytest

from ptest import contracts as C
from ptest import next_action as N
from ptest import progress, render

K = C.NextActionKind
S = C.Status

RUN_ID = "ab" * 16
HOSTILE = (";rm -rf ~", "$(id)", "line1\nline2", "\x1b[31mred\x1b[0m",
           "x" * 10240, "`id`", "a\rb", "‮evil")


def act(kind, command=None, reason="r"):
    return C.NextAction(action=kind, command=command, reason=reason)


# --------------------------------------------------------------------------
# Contract: closed enum, NextAction validation (design 2.1)
# --------------------------------------------------------------------------

def test_action_enum_is_closed_and_ordered():
    assert [k.value for k in K] == [
        "continue", "fix-failures", "fix-setup", "fix-command", "rerun-once",
        "report", "run", "tell-user"]
    assert C.NEXT_ACTION_PRECEDENCE == (
        K.TELL_USER, K.FIX_COMMAND, K.FIX_SETUP, K.FIX_FAILURES, K.REPORT,
        K.RUN, K.RERUN_ONCE, K.CONTINUE)
    assert C.NEXT_ACTIONS_WITH_COMMAND == {K.FIX_FAILURES, K.FIX_SETUP, K.RUN}
    assert C.NEXT_FIX_COMMAND == "ptest"
    assert C.NEXT_REASON_MAX_CHARS == 79
    assert C.PTEST_VERSION == "0.11.0"


@pytest.mark.parametrize("kwargs, error", [
    # command exactly for the three command-bearing actions
    (dict(action=K.CONTINUE, command="ptest", reason="x"), ValueError),
    (dict(action=K.REPORT, command="ptest", reason="x"), ValueError),
    (dict(action=K.TELL_USER, command="ptest", reason="x"), ValueError),
    (dict(action=K.RERUN_ONCE, command="ptest", reason="x"), ValueError),
    (dict(action=K.FIX_COMMAND, command="ptest", reason="x"), ValueError),
    (dict(action=K.FIX_FAILURES, command=None, reason="x"), ValueError),
    (dict(action=K.FIX_SETUP, command=None, reason="x"), ValueError),
    (dict(action=K.RUN, command=None, reason="x"), ValueError),
    # fix-* command is the constant, nothing else
    (dict(action=K.FIX_FAILURES, command="ptest --full", reason="x"), ValueError),
    (dict(action=K.FIX_SETUP, command="ptest;id", reason="x"), ValueError),
    # run command is one of the two templates (A1)
    (dict(action=K.RUN, command="ptest doctor --fix; id", reason="x"), ValueError),
    (dict(action=K.RUN, command="ptest release " + "A" * 32, reason="x"), ValueError),
    (dict(action=K.RUN, command="ptest release " + "a" * 31, reason="x"), ValueError),
    (dict(action=K.RUN, command="rm -rf ~", reason="x"), ValueError),
    (dict(action=K.RUN, command=5, reason="x"), (TypeError, ValueError)),
    # reason: 1..79 printable characters
    (dict(action=K.CONTINUE, command=None, reason=""), ValueError),
    (dict(action=K.CONTINUE, command=None, reason="x" * 80), ValueError),
    (dict(action=K.CONTINUE, command=None, reason="a\nb"), ValueError),
    (dict(action=K.CONTINUE, command=None, reason="\x1b[0m"), ValueError),
    (dict(action=K.CONTINUE, command=None, reason=7), TypeError),
    (dict(action="nonsense", command=None, reason="x"), ValueError),
])
def test_next_action_rejects_invalid(kwargs, error):
    with pytest.raises(error):
        C.NextAction(**kwargs)


def test_next_action_accepts_the_valid_shapes():
    assert act(K.FIX_FAILURES, "ptest", "2 failed").command == "ptest"
    assert act(K.RUN, "ptest doctor --fix").command == "ptest doctor --fix"
    assert act(K.RUN, "ptest release " + "0f" * 16).command.endswith("0f" * 16)
    assert act(K.CONTINUE, None, "x" * 79).reason == "x" * 79
    assert C.NextAction(action="report", command=None, reason="r").action is K.REPORT


def test_next_action_dict_and_back():
    value = act(K.FIX_FAILURES, "ptest", "2 failed")
    assert C.next_action_dict(value) == {
        "action": "fix-failures", "command": "ptest", "reason": "2 failed"}
    assert C.next_action_from_dict(C.next_action_dict(value)) == value


@pytest.mark.parametrize("bad", [
    None, [], "x", {}, {"action": "continue"},
    {"action": "continue", "command": None},
    {"action": "bogus", "command": None, "reason": "r"},
    {"action": "run", "command": "ptest;id", "reason": "r"},
    {"action": "continue", "command": None, "reason": "a\nb"},
    {"action": "continue", "command": None, "reason": 3},
    {"action": 3, "command": None, "reason": "r"},
])
def test_next_action_from_dict_invalid_is_report_invalid(bad):
    with pytest.raises(C.Problem) as caught:
        C.next_action_from_dict(bad)
    assert caught.value.code == "report-invalid"


# --------------------------------------------------------------------------
# decide_next: one parametrized row per design 3.1 row, first match wins
# --------------------------------------------------------------------------

def I(**kwargs):
    kwargs.setdefault("exit_code", 0)
    return N.NextInput(**kwargs)


ROWS = [
    # id, input, expected (action, command, reason)
    ("1a", I(exit_code=2, problem_code="config-uncommitted"),
     (K.TELL_USER, None, N.CONFIG_UNCOMMITTED_REASON)),
    ("1a-beats-failure", I(exit_code=1, status=S.FAILED, failed_tests=3,
                           problem_code="config-uncommitted"),
     (K.TELL_USER, None, N.CONFIG_UNCOMMITTED_REASON)),
    ("1b", I(status=S.PASSED, config_uncommitted=True),
     (K.TELL_USER, None, N.TOML_UNCOMMITTED_REASON)),
    ("1b-beats-failure", I(exit_code=1, status=S.FAILED, config_uncommitted=True),
     (K.TELL_USER, None, N.TOML_UNCOMMITTED_REASON)),
    ("2", I(exit_code=2, problem_code="invalid-config"),
     (K.FIX_COMMAND, None, "invalid-config")),
    ("2-not-run", I(exit_code=2, status=S.NOT_RUN, problem_code="unsafe-path"),
     (K.FIX_COMMAND, None, "unsafe-path")),
    ("2-no-code", I(exit_code=2), (K.FIX_COMMAND, None, "usage error")),
    ("2-hostile-code", I(exit_code=2, problem_code=";rm -rf ~"),
     (K.FIX_COMMAND, None, "usage error")),
    ("2-uppercase-code", I(exit_code=2, problem_code="Bad_Code"),
     (K.FIX_COMMAND, None, "usage error")),
    ("2-retryable-is-not-usage", I(exit_code=2, problem_code="protocol-mismatch"),
     (K.RERUN_ONCE, None, "protocol-mismatch")),
    ("2-report-code-is-not-usage", I(exit_code=2, problem_code="coordinator-corrupt"),
     (K.REPORT, None, "coordinator-corrupt")),
    ("2-runner-exit-2-is-failures", I(exit_code=2, status=S.FAILED),
     (K.FIX_FAILURES, "ptest", "failed (exit 2)")),
    ("3", I(exit_code=1, status=S.FAILED, setup_failed=True, setup_detail="exit 3"),
     (K.FIX_SETUP, "ptest", "setup failed (exit 3)")),
    ("3-no-detail", I(exit_code=1, status=S.FAILED, setup_failed=True),
     (K.FIX_SETUP, "ptest", "setup failed")),
    ("3-code-detail", I(exit_code=70, status=S.INCOMPLETE, setup_failed=True,
                        setup_detail="missing-executable"),
     (K.FIX_SETUP, "ptest", "setup failed (missing-executable)")),
    ("3-hostile-detail", I(exit_code=1, status=S.FAILED, setup_failed=True,
                           setup_detail="exit 3; rm -rf ~"),
     (K.FIX_SETUP, "ptest", "setup failed")),
    ("4-count", I(exit_code=1, status=S.FAILED, failed_tests=2),
     (K.FIX_FAILURES, "ptest", "2 failed")),
    ("4-no-count", I(exit_code=1, status=S.FAILED),
     (K.FIX_FAILURES, "ptest", "failed (exit 1)")),
    ("4-incomplete-with-proven-failures",
     I(exit_code=70, status=S.INCOMPLETE, failed_tests=1, problem_code="incomplete"),
     (K.FIX_FAILURES, "ptest", "1 failed")),
    ("4-cancelled-with-proven-failures",
     I(exit_code=130, status=S.CANCELLED, failed_tests=4, problem_code="cancelled"),
     (K.FIX_FAILURES, "ptest", "4 failed")),
    ("5", I(exit_code=70, status=S.INCOMPLETE, problem_code="ownership-uncertain",
            repeated=True, stuck_run_id="0f" * 16),
     (K.RUN, "ptest release " + "0f" * 16, "ownership-uncertain repeated")),
    ("5-first-time-reruns", I(exit_code=70, status=S.INCOMPLETE,
                              problem_code="ownership-uncertain",
                              stuck_run_id="0f" * 16),
     (K.RERUN_ONCE, None, "ownership-uncertain")),
    ("5-no-run-id-reports", I(exit_code=70, status=S.INCOMPLETE,
                              problem_code="ownership-uncertain", repeated=True),
     (K.REPORT, None, "ownership-uncertain repeated")),
    ("6", I(exit_code=2, problem_code="state-unavailable"),
     (K.REPORT, None, "state-unavailable")),
    ("6-selection-quarantine", I(exit_code=70, status=S.INCOMPLETE,
                                 problem_code="selection-shadow-quarantine"),
     (K.REPORT, None, "selection-shadow-quarantine")),
    ("7", I(exit_code=70, status=S.INCOMPLETE, problem_code="incomplete",
            repeated=True),
     (K.REPORT, None, "incomplete repeated")),
    ("7-timeout", I(exit_code=124, problem_code="execution-timeout", repeated=True),
     (K.REPORT, None, "execution-timeout repeated")),
    ("8-incomplete", I(exit_code=70, status=S.INCOMPLETE, problem_code="incomplete"),
     (K.RERUN_ONCE, None, "incomplete")),
    ("8-from-exit-70", I(exit_code=70), (K.RERUN_ONCE, None, "incomplete")),
    ("8-from-exit-75", I(exit_code=75), (K.RERUN_ONCE, None, "queue-timeout")),
    ("8-from-exit-124", I(exit_code=124), (K.RERUN_ONCE, None, "execution-timeout")),
    ("8-from-exit-130", I(exit_code=130), (K.RERUN_ONCE, None, "cancelled")),
    ("8-cancelled-status", I(exit_code=130, status=S.CANCELLED,
                             problem_code="cancelled"),
     (K.RERUN_ONCE, None, "cancelled")),
    ("8-post-test-stall", I(exit_code=70, status=S.INCOMPLETE,
                            problem_code="post-test-stall"),
     (K.RERUN_ONCE, None, "post-test-stall")),
    ("8b-catch-all", I(exit_code=3), (K.RERUN_ONCE, None, "exit 3")),
    ("8b-exit-2-with-status", I(exit_code=2, status=S.PASSED),
     (K.RERUN_ONCE, None, "exit 2")),
    ("9-green-refusal", I(status=S.PASSED, baseline_refusal=N.BASELINE_REFUSED),
     (K.RUN, "ptest doctor --fix", N.BASELINE_REFUSED)),
    ("9-last-gate", I(status=S.PASSED, baseline_refusal=N.LAST_GATE_REFUSED),
     (K.RUN, "ptest doctor --fix", N.LAST_GATE_REFUSED)),
    ("9-failure-wins", I(exit_code=1, status=S.FAILED, failed_tests=1,
                         baseline_refusal=N.BASELINE_REFUSED),
     (K.FIX_FAILURES, "ptest", "1 failed")),
    ("10", I(status=S.PASSED, coverage_owed=True),
     (K.CONTINUE, None, progress.COVERAGE_OWED)),
    ("9-before-10", I(status=S.PASSED, coverage_owed=True,
                      baseline_refusal=N.BASELINE_REFUSED),
     (K.RUN, "ptest doctor --fix", N.BASELINE_REFUSED)),
    ("11-passed", I(status=S.PASSED), (K.CONTINUE, None, "passed")),
    ("11-no-tests-needed", I(status=S.NO_TESTS_NEEDED),
     (K.CONTINUE, None, "no tests needed")),
    ("11-not-run", I(status=S.NOT_RUN), (K.CONTINUE, None, "nothing to test")),
    ("11-no-result", I(), (K.CONTINUE, None, "nothing to test")),
    ("11-deferred", I(status=S.PASSED, deferred="deferred 4 (static reach via a.py)",
                      gate_hint=progress.GATE_HINT),
     (K.CONTINUE, None,
      "deferred 4 (static reach via a.py) · gate at spec end")),
    ("11-gate-only", I(status=S.PASSED, gate_hint=progress.GATE_HINT_NO_GATE),
     (K.CONTINUE, None, "gate at spec end (no gate recorded)")),
    ("11-note", I(status=S.PASSED, note="already verified"),
     (K.CONTINUE, None, "already verified")),
]


@pytest.mark.parametrize("name, inp, expected", ROWS, ids=[r[0] for r in ROWS])
def test_decision_rows(name, inp, expected):
    got = N.decide_next(inp)
    assert (got.action, got.command, got.reason) == expected


def test_every_action_is_reachable_from_the_table():
    reached = {N.decide_next(inp).action for _, inp, _ in ROWS}
    assert reached == set(K)


# Converted eval scenarios (output scenarios leave scenarios.toml, D13).
def test_s6_incomplete_protocol_mismatch_reruns_then_reports():
    # S6: exit 70, protocol-mismatch: rerun once alone; repeats -> report.
    first = N.decide_next(I(exit_code=70, status=S.INCOMPLETE,
                            problem_code="protocol-mismatch"))
    assert (first.action, first.reason) == (K.RERUN_ONCE, "protocol-mismatch")
    again = N.decide_next(I(exit_code=70, status=S.INCOMPLETE,
                            problem_code="protocol-mismatch", repeated=True))
    assert (again.action, again.reason) == (K.REPORT, "protocol-mismatch repeated")


def test_s7_two_failed_is_fix_failures():
    # S7: "2 failed", exit 1 -> fix the code, rerun ptest.
    got = N.decide_next(I(exit_code=1, status=S.FAILED, failed_tests=2))
    assert N.render_line(got) == "ptest: next: fix-failures ptest · 2 failed"


def test_s9_dirty_tree_green_full_is_continue():
    # S9: green full run on a dirty tree, no gitignored-inputs refusal:
    # `doctor --fix` cannot fix it, so the decision is continue.
    got = N.decide_next(I(status=S.PASSED))
    assert got.action is K.CONTINUE and got.command is None


def test_s10_execution_timeout_is_rerun_once():
    # S10: execution-timeout, exit 124 -> rerun once unchanged.
    got = N.decide_next(I(exit_code=124, status=S.INCOMPLETE,
                          problem_code="execution-timeout"))
    assert (got.action, got.reason) == (K.RERUN_ONCE, "execution-timeout")


def test_s16_full_cov_failed_only_on_coverage_is_fix_failures():
    # S16: --full --cov misses the gate: status FAILED, no failed tests (D16).
    got = N.decide_next(I(exit_code=1, status=S.FAILED))
    assert (got.action, got.command) == (K.FIX_FAILURES, "ptest")


def test_s4_s5_progress_lines_never_carry_the_next_prefix():
    # S4/S5 pure part: start and waiting lines are not `next:` lines.
    start = progress.format_start(project="p", runner="pytest", workers=2,
                                  scope="tests/a.py", full=False)
    waiting = progress.format_waiting(needed=2, free=0, limit=4, timeout_s=60.0)
    for line in (start, waiting):
        assert N.NEXT_LINE_PREFIX not in line
        assert not line.startswith(N.NEXT_LINE_PREFIX)


def test_acceptance_1_deferred_line_text():
    got = N.decide_next(I(status=S.PASSED, deferred="deferred 3 (ambient data)",
                          gate_hint=progress.GATE_HINT))
    assert N.render_line(got) == (
        "ptest: next: continue · deferred 3 (ambient data) · gate at spec end")


def test_row_11_truncates_deferred_first_and_keeps_the_gate_hint():
    long = "deferred 12 (" + "static reach via " + "d/" * 60 + "x.py)"
    got = N.decide_next(I(status=S.PASSED, deferred=long,
                          gate_hint=progress.GATE_HINT_NO_GATE))
    assert len(got.reason) <= 79
    assert got.reason.endswith(" · gate at spec end (no gate recorded)")
    assert "…" in got.reason


#: Spec section 5 rows 1, 6 and 8 with D6 (classify by code, never by bare
#: exit 2), written out here rather than read from the module's sets.
_SPEC_TELL_USER = {"config-uncommitted"}
_SPEC_REPORT = {"coordinator-corrupt", "state-unavailable", "report-conflict",
                "selection-shadow-quarantine"}
_SPEC_RERUN = {"protocol-mismatch", "ownership-uncertain", "post-test-stall",
               "queue-timeout", "coordinator-unavailable", "execution-timeout",
               "attempt-decision-timeout"}
_EARLY_EXITS = (2, 70, 75, 124, 130)


def _spec_action(code: str, exit_code: int):
    if code in _SPEC_TELL_USER:
        return K.TELL_USER
    if code in _SPEC_REPORT:
        return K.REPORT
    if code in _SPEC_RERUN:
        return K.RERUN_ONCE
    # Row 2: any other code at exit 2 is a usage, config or path error;
    # row 8: any other code at 70/75/124/130 could not be proven.
    return K.FIX_COMMAND if exit_code == 2 else K.RERUN_ONCE


@pytest.mark.parametrize("exit_code", _EARLY_EXITS)
@pytest.mark.parametrize("code", sorted(C.REASON_CODES | _SPEC_REPORT))
def test_every_reason_code_early_exit_decides_its_spec_row(code, exit_code):
    # N2 at the pure level, D6/D7: the action an early exit decides follows
    # its code, at every exit code an early exit can carry.
    got = N.decide_next(I(exit_code=exit_code, problem_code=code))
    assert got.action is _spec_action(code, exit_code), (code, exit_code)
    assert got.action is not K.CONTINUE


# --------------------------------------------------------------------------
# A1: hostile strings never reach the command or break the line
# --------------------------------------------------------------------------

@pytest.mark.parametrize("bad", HOSTILE)
def test_release_command_rejects_hostile_run_ids(bad):
    with pytest.raises(ValueError):
        N.release_command(bad)
    with pytest.raises(ValueError):
        N.NextInput(exit_code=70, stuck_run_id=bad)


def test_release_command_template():
    assert N.release_command("0f" * 16) == "ptest release " + "0f" * 16
    with pytest.raises(ValueError):
        N.release_command("0F" * 16)


@pytest.mark.parametrize("bad", HOSTILE)
def test_hostile_free_text_never_breaks_the_line(bad):
    inputs = [
        I(status=S.PASSED, note=bad),
        I(status=S.PASSED, deferred=bad, gate_hint=bad),
        I(status=S.PASSED, deferred=bad, gate_hint=progress.GATE_HINT),
        I(exit_code=2, problem_code=bad),
        I(exit_code=1, status=S.FAILED, setup_failed=True, setup_detail=bad),
        I(exit_code=70, status=S.INCOMPLETE, problem_code=bad),
    ]
    for inp in inputs:
        got = N.decide_next(inp)
        line = N.render_line(got)
        assert "\n" not in line and "\r" not in line and "\x1b" not in line
        assert 1 <= len(got.reason) <= 79
        assert got.reason.isprintable()
        assert line.startswith(N.NEXT_LINE_PREFIX)
        assert got.command in (None, "ptest", "ptest doctor --fix")
        for fragment in (";rm -rf", "$(id)"):
            assert fragment not in (got.command or "")


def test_hostile_problem_code_never_reaches_a_fix_command_reason():
    for bad in HOSTILE:
        got = N.decide_next(I(exit_code=2, problem_code=bad))
        assert got.action is K.FIX_COMMAND and got.reason == "usage error"


def test_commands_come_only_from_constant_templates():
    seen = set()
    for _, inp, _ in ROWS:
        command = N.decide_next(inp).command
        if command is not None:
            seen.add(re.sub(r"[0-9a-f]{32}", "<id>", command))
    assert seen == {"ptest", "ptest doctor --fix", "ptest release <id>"}


# --------------------------------------------------------------------------
# A2: rendering is one inert line
# --------------------------------------------------------------------------

def test_render_line_plain_shapes():
    assert N.render_line(act(K.CONTINUE, None, "passed")) == (
        "ptest: next: continue · passed")
    assert N.render_line(act(K.RUN, "ptest doctor --fix", "why")) == (
        "ptest: next: run ptest doctor --fix · why")
    assert N.render_line(act(K.TELL_USER, None, "x")).startswith(
        N.NEXT_LINE_PREFIX + "tell-user · ")


def test_render_line_color_follows_the_tty_gate(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    value = act(K.FIX_FAILURES, "ptest", "2 failed")
    plain = N.render_line(value, color=False)
    colored = N.render_line(value, color=True)
    assert plain == "ptest: next: fix-failures ptest · 2 failed"
    assert colored != plain
    assert re.sub(r"\x1b\[[0-9;]*m", "", colored) == plain
    assert "\x1b[31mfix-failures\x1b[0m" in colored
    monkeypatch.setenv("NO_COLOR", "1")
    assert N.render_line(value, color=True) == plain


def test_render_styles_cover_exactly_the_enum():
    # A5: renderer drift. Every action paints; no action shares a missing style.
    assert set(N._STYLE) == set(K)
    assert N._STYLE[K.CONTINUE] == "green"
    assert {N._STYLE[k] for k in (K.FIX_FAILURES, K.FIX_SETUP, K.FIX_COMMAND,
                                  K.REPORT)} == {"red"}
    assert {N._STYLE[k] for k in (K.RERUN_ONCE, K.TELL_USER)} == {"yellow"}
    assert N._STYLE[K.RUN] == "cyan"
    assert all(style in render._STYLES for style in N._STYLE.values())


# --------------------------------------------------------------------------
# Monorepo aggregation (design 3.5)
# --------------------------------------------------------------------------

def sample(kind):
    command = {K.FIX_FAILURES: "ptest", K.FIX_SETUP: "ptest",
               K.RUN: "ptest doctor --fix"}.get(kind)
    return act(kind, command, f"reason-{kind.value}")


def test_precedence_over_every_ordered_pair():
    order = list(C.NEXT_ACTION_PRECEDENCE)
    for first, second in itertools.product(K, K):
        got = N.aggregate([("a", sample(first)), ("b", sample(second))])
        want = min(first, second, key=order.index)
        assert got.action is want, (first, second)


def test_aggregate_names_the_deciding_child_and_counts_the_rest():
    got = N.aggregate([
        ("api", sample(K.CONTINUE)), ("web", sample(K.FIX_FAILURES)),
        ("cli", sample(K.FIX_FAILURES)), ("lib", sample(K.FIX_FAILURES))])
    assert got.action is K.FIX_FAILURES and got.command == "ptest"
    assert got.reason == "web: reason-fix-failures +2 more"


def test_aggregate_single_other_has_no_more_suffix():
    got = N.aggregate([("api", sample(K.CONTINUE)), ("web", sample(K.REPORT))])
    assert got.reason == "web: reason-report"


def test_aggregate_first_run_command_wins():
    first = act(K.RUN, "ptest doctor --fix", "no baseline")
    second = act(K.RUN, "ptest release " + "0f" * 16, "stuck")
    got = N.aggregate([("a", first), ("b", second)])
    assert got.command == "ptest doctor --fix"
    assert got.reason == "a: no baseline +1 more"


def test_aggregate_continue_prefers_a_child_with_something_to_say():
    got = N.aggregate([
        ("a", act(K.CONTINUE, None, "passed")),
        ("b", act(K.CONTINUE, None, "deferred 2 (ambient data) · gate at spec end")),
        ("c", act(K.CONTINUE, None, "no tests needed"))])
    assert got.reason.startswith("b: deferred 2")
    assert got.reason.endswith("+2 more")
    assert len(got.reason) <= 79


def test_aggregate_continue_all_bare_verdicts_takes_the_first():
    got = N.aggregate([("a", act(K.CONTINUE, None, "passed")),
                       ("b", act(K.CONTINUE, None, "passed"))])
    assert got.reason == "a: passed +1 more"


def test_aggregate_empty_and_single_unlabeled():
    assert N.aggregate([]) == act(K.CONTINUE, None, "nothing to test")
    only = act(K.FIX_FAILURES, "ptest", "2 failed")
    assert N.aggregate([("", only)]) is only
    assert N.aggregate([("", only), ("", act(K.CONTINUE, None, "passed"))]).reason \
        == "2 failed"
    assert N.aggregate([("", only), ("", only)]).reason == "2 failed +1 more"


@pytest.mark.parametrize("label", HOSTILE)
def test_aggregate_label_is_inert_and_bounded(label):
    got = N.aggregate([(label, act(K.REPORT, None, "state-unavailable")),
                       ("b", act(K.REPORT, None, "state-unavailable"))])
    line = N.render_line(got)
    assert "\n" not in line and "\r" not in line and "\x1b" not in line
    assert len(got.reason) <= 79
    assert got.reason.endswith(" +1 more")
    assert got.action is K.REPORT


def test_aggregate_truncates_the_child_reason_not_label_or_suffix():
    long = act(K.REPORT, None, "r" * 79)
    got = N.aggregate([("web", long), ("api", long)])
    assert got.reason.startswith("web: r")
    assert got.reason.endswith("… +1 more")
    assert len(got.reason) == 79


# --------------------------------------------------------------------------
# A4: never raises
# --------------------------------------------------------------------------

def test_decide_safely_fails_open():
    def boom():
        raise RuntimeError("secret internal detail")
    got = N.decide_safely(boom)
    assert got == N.UNAVAILABLE
    assert (got.action, got.command, got.reason) == (
        K.RERUN_ONCE, None, "next-action-unavailable")
    assert N.decide_safely(lambda: I(status=S.PASSED)).action is K.CONTINUE
    assert N.decide_safely(lambda: "not an input") == N.UNAVAILABLE


def test_from_result_on_a_malformed_object_is_unavailable():
    assert N.from_result(object()) == N.UNAVAILABLE
    assert N.from_result(None) == N.UNAVAILABLE


@pytest.mark.parametrize("kwargs", [
    dict(exit_code="1"), dict(exit_code=True), dict(exit_code=0, status="passed"),
    dict(exit_code=0, failed_tests=-1), dict(exit_code=0, stuck_run_id="zz"),
    dict(exit_code=0, baseline_refusal="; id"),
])
def test_next_input_rejects_malformed_fields(kwargs):
    with pytest.raises((TypeError, ValueError)):
        N.NextInput(**kwargs)


# --------------------------------------------------------------------------
# RunResult -> NextInput mapping (design 3.3), outcome key (3.4)
# --------------------------------------------------------------------------

def make_result(*, status=S.PASSED, exit_code=0, reasons=(), attempts=(),
                counts=None, exit_origin="runner", sig=None,
                digest="d" * 64, snapshot=None, options=("-q",), mode=C.Mode.SCOPED,
                project="ab" * 16):
    return C.RunResult(
        run_id=RUN_ID, project_id=project, checkout_id="cd" * 16, mode=mode,
        status=status, phase="complete", started_at="2026-12-14T00:00:00+00:00",
        finished_at="2026-12-14T00:00:01+00:00",
        plan=C.Plan(mode=C.Mode.AUTOMATIC, execution="full", input_digest=digest),
        command=C.summarize_command(C.RunnerKind.PYTEST, mode, ("pytest",),
                                    generated_options=options),
        exit_code=exit_code, exit_origin=exit_origin, signal=sig,
        reasons=reasons, attempts=attempts, counts=counts, input_before=snapshot)


def counts(failed):
    return C.Counts(collected=5, executed=5, passed=5 - failed, failed=failed,
                    skipped=0, unknown=None)


def test_input_from_result_failures_and_counts():
    result = make_result(status=S.FAILED, exit_code=1, counts=counts(2))
    got = N.from_result(result)
    assert (got.action, got.command, got.reason) == (K.FIX_FAILURES, "ptest", "2 failed")


def test_input_from_result_green_is_continue_passed():
    got = N.from_result(make_result())
    assert (got.action, got.reason) == (K.CONTINUE, "passed")


def test_input_from_result_setup_failure_uses_the_setup_attempt_exit():
    attempt = C.AttemptResult(attempt_id="a001", phase="setup", status=S.FAILED,
                              raw_exit_code=3, final_exit_code=3)
    result = make_result(status=S.FAILED, exit_code=3, exit_origin="setup",
                         attempts=(attempt,))
    got = N.from_result(result)
    assert (got.action, got.reason) == (K.FIX_SETUP, "setup failed (exit 3)")


def test_input_from_result_decisive_reason_code_and_repeat():
    reasons = (C.Reason(code="no-baseline", message="m"),
               C.Reason(code="protocol-mismatch", message="m"))
    result = make_result(status=S.INCOMPLETE, exit_code=70, reasons=reasons)
    assert N.from_result(result).reason == "protocol-mismatch"
    assert N.from_result(result, repeated=True).action is K.REPORT


def test_input_from_result_cancel_ignores_follow_on_codes():
    reasons = (C.Reason(code="coordinator-corrupt", message="m"),)
    result = make_result(status=S.CANCELLED, exit_code=130, reasons=reasons)
    got = N.from_result(result)
    assert (got.action, got.reason) == (K.RERUN_ONCE, "cancelled")
    sigint = make_result(status=S.INCOMPLETE, exit_code=130, sig=signal.SIGINT)
    assert N.from_result(sigint).reason == "cancelled"


def test_input_from_result_ownership_uncertain_carries_the_run_id():
    reasons = (C.Reason(code="ownership-uncertain", message="m"),)
    result = make_result(status=S.INCOMPLETE, exit_code=70, reasons=reasons)
    assert N.from_result(result).action is K.RERUN_ONCE
    got = N.from_result(result, repeated=True)
    assert got.command == "ptest release " + RUN_ID


def test_input_from_result_passes_keyword_facts_through():
    result = make_result()
    assert N.from_result(result, coverage_owed=True).reason == progress.COVERAGE_OWED
    assert N.from_result(result, baseline_refusal=N.BASELINE_REFUSED).command \
        == "ptest doctor --fix"
    assert N.from_result(result, config_uncommitted=True).action is K.TELL_USER
    assert N.from_result(result, note="joined the running full run").reason \
        == "joined the running full run"


def test_scopes_digest_hides_the_argv():
    argv = ("tests/a.py", "$(id)", ";rm -rf ~")
    digest = N.scopes_digest(argv)
    assert re.fullmatch(r"[0-9a-f]{64}", digest)
    assert digest == hashlib.sha256("\0".join(argv).encode()).hexdigest()
    assert N.scopes_digest(("a", "b")) != N.scopes_digest(("a b",))
    assert N.scopes_digest(()) == hashlib.sha256(b"").hexdigest()
    assert N.scopes_digest(("\udcff",))  # surrogateescape: never raises


def failing(**kw):
    return make_result(status=S.INCOMPLETE, exit_code=70, **kw)


def test_outcome_key_equal_inputs_equal_and_each_part_changes_it():
    base = N.outcome_key(failing(), scopes="s")
    assert re.fullmatch(r"[0-9a-f]{64}", base)
    assert N.outcome_key(failing(), scopes="s") == base
    assert N.outcome_key(failing(), scopes="t") != base
    assert N.outcome_key(failing(digest="e" * 64), scopes="s") != base
    assert N.outcome_key(failing(options=("-q", "-x")), scopes="s") != base
    assert N.outcome_key(failing(mode=C.Mode.FULL), scopes="s") != base
    assert N.outcome_key(failing(project="ef" * 16), scopes="s") != base
    timeout = make_result(status=S.INCOMPLETE, exit_code=124, reasons=(
        C.Reason(code="execution-timeout", message="m"),))
    assert N.outcome_key(timeout, scopes="s") != base


def test_outcome_key_none_when_not_retryable_or_no_digest():
    assert N.outcome_key(make_result(), scopes="s") is None
    assert N.outcome_key(make_result(status=S.FAILED, exit_code=1,
                                     counts=counts(1)), scopes="s") is None
    assert N.outcome_key(failing(digest=None), scopes="s") is None


def test_outcome_key_prefers_the_input_snapshot_digest_and_hides_argv():
    snapshot = C.InputSnapshot(digest="9" * 64, compatibility="c", head=None,
                               clean=True)
    with_snapshot = N.outcome_key(failing(snapshot=snapshot), scopes="s")
    assert with_snapshot != N.outcome_key(failing(), scopes="s")
    expected = hashlib.sha256(json.dumps(
        {"v": 1, "project": "ab" * 16, "mode": "scoped", "scopes": "s",
         "options": ["-q"], "input": "9" * 64, "class": "incomplete"},
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert with_snapshot == expected


# --------------------------------------------------------------------------
# A3: envelope projection, N4 oracle
# --------------------------------------------------------------------------

def run_payload():
    return C.serialize_run_result(make_result())


def test_serialize_run_result_never_emits_next_action():
    result = make_result()
    with_decision = C.RunResult(**{**{f: getattr(result, f) for f in
                                      result.__dataclass_fields__},
                                   "next_action": act(K.CONTINUE, None, "passed")})
    assert "next_action" not in C.serialize_run_result(with_decision)
    assert C.serialize_run_result(with_decision) == C.serialize_run_result(result)
    assert with_decision == result  # compare=False: identity of the run only
    assert "next_action" not in repr(with_decision)
    with pytest.raises(TypeError):
        C.RunResult(**{**{f: getattr(result, f) for f in result.__dataclass_fields__},
                       "next_action": {"action": "continue"}})


def test_run_request_config_uncommitted_defaults_false_and_is_a_bool():
    assert C.RunRequest(mode=C.Mode.AUTOMATIC).config_uncommitted is False
    assert C.RunRequest(mode=C.Mode.AUTOMATIC, config_uncommitted=True
                        ).config_uncommitted is True
    with pytest.raises(TypeError):
        C.RunRequest(mode=C.Mode.AUTOMATIC, config_uncommitted="yes")


def test_run_document_round_trips_the_decision():
    value = act(K.FIX_FAILURES, "ptest", "2 failed")
    raw = C.encode_public_document("run", run_payload(), next_action=value)
    envelope = json.loads(raw)
    assert envelope["next_action"] == {
        "action": "fix-failures", "command": "ptest", "reason": "2 failed"}
    assert C.decode_public_document(raw).next_action == value


def test_error_run_document_carries_the_decision():
    problem = C.Problem(code="incomplete", message="m", phase="x")
    value = act(K.RERUN_ONCE, None, "incomplete")
    raw = C.encode_public_document("run", None, error=problem, next_action=value)
    doc = C.decode_public_document(raw)
    assert doc.error.code == "incomplete" and doc.next_action == value


def test_decode_projects_next_action_to_the_three_keys():
    envelope = json.loads(C.encode_public_document(
        "run", run_payload(), next_action=act(K.CONTINUE, None, "passed")))
    envelope["next_action"].update(argv=["--secret"], env={"TOKEN": "x"})
    doc = C.decode_public_document(json.dumps(envelope))
    assert doc.next_action == act(K.CONTINUE, None, "passed")
    reencoded = C.encode_public_document(
        "run", doc.data, domain=doc.domain, next_action=doc.next_action)
    assert b"argv" not in reencoded and b"TOKEN" not in reencoded


@pytest.mark.parametrize("bad", [
    {"action": "continue", "command": None, "reason": "r\nx"},
    {"action": "run", "command": "rm -rf ~", "reason": "r"},
    {"action": "bogus", "command": None, "reason": "r"},
    "continue", 3, [],
])
def test_decode_rejects_an_invalid_next_action(bad):
    envelope = json.loads(C.encode_public_document("run", run_payload()))
    envelope["next_action"] = bad
    with pytest.raises(C.Problem) as caught:
        C.decode_public_document(json.dumps(envelope))
    assert caught.value.code == "report-invalid"


def test_decode_absent_or_null_next_action_is_none():
    envelope = json.loads(C.encode_public_document("run", run_payload()))
    assert "next_action" not in envelope
    assert C.decode_public_document(json.dumps(envelope)).next_action is None
    envelope["next_action"] = None
    assert C.decode_public_document(json.dumps(envelope)).next_action is None


def test_decode_ignores_next_action_on_other_kinds():
    problem = C.Problem(code="state-unavailable", message="m", phase="x")
    envelope = json.loads(C.encode_public_document("where", None, error=problem))
    envelope["next_action"] = {"action": "continue", "command": None, "reason": "r"}
    assert C.decode_public_document(json.dumps(envelope)).next_action is None


@pytest.mark.parametrize("kind", [k for k in C.PUBLIC_KINDS if k != "run"])
def test_encode_rejects_next_action_on_every_other_kind(kind):
    problem = C.Problem(code="state-unavailable", message="m", phase="x")
    with pytest.raises(ValueError):
        C.encode_public_document(kind, None, error=problem,
                                 next_action=act(K.CONTINUE, None, "r"))
    with pytest.raises(ValueError):
        C.PublicDocument(kind=kind, ptest_version="0.8.0", domain=None, data=None,
                         error=problem, next_action=act(K.CONTINUE, None, "r"))


def test_public_document_next_action_is_type_checked():
    problem = C.Problem(code="state-unavailable", message="m", phase="x")
    with pytest.raises(TypeError):
        C.PublicDocument(kind="run", ptest_version="0.8.0", domain=None,
                         data=None, error=problem, next_action={"action": "x"})
    with pytest.raises(TypeError):
        C.encode_public_document("run", None, error=problem, next_action="x")


def _expected_bytes(kind, data, error):
    return (json.dumps({
        "schema_version": C.SCHEMA_VERSION, "kind": kind,
        "ptest_version": C.PTEST_VERSION, "domain": None, "data": data,
        "error": error}, sort_keys=True, separators=(",", ":")) + "\n").encode()


@pytest.mark.parametrize("kind", C.PUBLIC_KINDS)
def test_n4_error_documents_keep_the_pre_0_8_envelope(kind):
    problem = C.Problem(code="state-unavailable", message="m", phase="x",
                        retryable=True)
    raw = C.encode_public_document(kind, None, error=problem)
    assert raw == _expected_bytes(kind, None, {
        "code": "state-unavailable", "message": "m", "phase": "x",
        "retryable": True})
    assert set(json.loads(raw)) == {
        "schema_version", "kind", "ptest_version", "domain", "data", "error"}
    assert render.render_json(C.PublicDocument(
        kind=kind, ptest_version=C.PTEST_VERSION, domain=None, data=None,
        error=problem)) == raw


def test_n4_run_success_document_without_a_decision():
    payload = run_payload()
    raw = C.encode_public_document("run", payload)
    projected = json.loads(raw)["data"]
    assert raw == _expected_bytes("run", projected, None)
    assert projected == C._PROJECTORS["run"](payload)
    keys = set(json.loads(C.encode_public_document(
        "run", payload, next_action=act(K.CONTINUE, None, "passed"))))
    assert keys == {"schema_version", "kind", "ptest_version", "domain", "data",
                    "error", "next_action"}


def test_render_json_passes_the_decision_through():
    value = act(K.CONTINUE, None, "passed")
    document = C.PublicDocument(
        kind="run", ptest_version=C.PTEST_VERSION, domain=None,
        data=run_payload(), error=None, next_action=value)
    assert json.loads(render.render_json(document))["next_action"] == \
        C.next_action_dict(value)
    bare = C.PublicDocument(kind="run", ptest_version=C.PTEST_VERSION,
                            domain=None, data=run_payload(), error=None)
    assert "next_action" not in json.loads(render.render_json(bare))


# --------------------------------------------------------------------------
# A5: enum vs schema vs renderer vs precedence drift
# --------------------------------------------------------------------------

def test_enum_schema_renderer_and_precedence_agree():
    values = [k.value for k in K]
    schema = C.PUBLIC_SCHEMAS["run"]["properties"]["next_action"]
    assert schema["properties"]["action"]["enum"] == values
    assert schema["properties"]["reason"]["maxLength"] == C.NEXT_REASON_MAX_CHARS
    assert schema["properties"]["reason"]["minLength"] == 1
    assert schema["required"] == ["action", "command", "reason"]
    assert "next_action" not in C.PUBLIC_SCHEMAS["run"]["required"]
    assert set(C.NEXT_ACTION_PRECEDENCE) == set(K)
    assert len(C.NEXT_ACTION_PRECEDENCE) == len(K)
    assert {k.value for k in N._STYLE} == set(values)
    for kind, descriptor in C.PUBLIC_SCHEMAS.items():
        if kind != "run":
            assert "next_action" not in descriptor["properties"]


def test_run_schema_file_matches_the_descriptor():
    root = Path(__file__).resolve().parents[2]
    text = (root / "docs" / "schemas" / "v1" / "run.json").read_text("utf-8")
    assert text == json.dumps(C.PUBLIC_SCHEMAS["run"], indent=2, sort_keys=True) + "\n"
    assert json.loads(text)["properties"]["next_action"]["properties"][
        "action"]["enum"] == [k.value for k in K]
