"""Pure next-line decisions of ptest optimize (design 2.1 table, spec O4-O11).

Oracle: the frozen table of design.md section 2.1 (action, command, reason, exit)
and the closed command patterns of contracts.py.
"""
from __future__ import annotations

import pytest

from ptest import contracts as C
from ptest import next_action
from ptest import optimize as O

K = C.NextActionKind
FULL = "ptest --full --cov"


def row(out, action, command, reason, exit_code):
    assert out.next.action is action
    assert out.next.command == command
    assert out.next.reason == reason
    assert out.exit_code == exit_code
    assert all(line.startswith("ptest: optimize: ") for line in out.lines)
    assert 1 <= len(out.next.reason) <= 79 and out.next.reason.isprintable()
    assert next_action.render_line(out.next).startswith("ptest: next: ")


def target_rows(*states):
    return [O.TargetRow(f"t/test_{i}.py::t", 5.0, None, s) for i, s in enumerate(states)]


def summary(**kw):
    base = dict(archived=2, restored=0, faster=3, left_slow=1, not_attempted=0,
                serial_before_s=3600.0, serial_after_s=1800.0, lost=(), restore=())
    base.update(kw)
    return O.Summary(**base)


@pytest.mark.parametrize("child, c", [(None, ""), ("api", " api"), ("a/b-c.d", " a/b-c.d")])
def test_table(child, c):
    row(O.no_session(full_run_s=3600.0, child=child), K.TELL_USER, None,
        f"optimize can take all night (~6 h): ask, then ptest optimize{c} --start", 0)
    row(O.before(child=child, dirty=True, red_runs=0, problem=None), K.FIX_SETUP,
        f"ptest optimize{c}", "optimize: commit or stash tracked changes first", 0)
    row(O.before(child=child, dirty=False, red_runs=0, problem=None), K.RUN,
        f"{FULL} --again", "optimize: measure the suite before any change", 0)
    row(O.before(child=child, dirty=False, red_runs=2, problem=None), K.TELL_USER, None,
        "optimize: suite still red after one fix: stop and decide", 0)
    row(O.before(child=child, dirty=False, red_runs=0, problem="no-line-data"), K.REPORT,
        None, "optimize: no coverage line data from this run", 0)
    row(O.prune(child=child, seconds_left=2280, worklist_path="/w", groups=1, targets=1),
        K.CONTINUE, None, "prune: archive clear duplicates by cluster, 38 min left", 0)
    row(O.prune(child=child, seconds_left=-1, worklist_path="/w", groups=1, targets=1),
        K.RUN, f"ptest optimize{c} --done prune",
        "prune budget used: commit and move on", 0)
    row(O.check_failed(child=child, phase="prune", violations=["row without file"]),
        K.FIX_SETUP, f"ptest optimize{c} --done prune", "row without file", 2)
    row(O.check_failed(child=child, phase="speed", violations=[]),
        K.FIX_SETUP, f"ptest optimize{c} --done speed",
        "optimize: commit or stash tracked changes first", 2)
    rows = target_rows("open", "open", "faster")
    row(O.speed(child=child, seconds_left=6000, rows=rows, worklist_path="/w"),
        K.CONTINUE, None, "speed: 2 of 3 targets left, 1 h 40 min left", 0)
    row(O.speed(child=child, seconds_left=-5, rows=rows, worklist_path="/w"),
        K.RUN, f"ptest optimize{c} --done speed",
        "speed budget used: commit and move on", 0)
    row(O.speed(child=child, seconds_left=60, rows=target_rows("faster"), worklist_path="/w"),
        K.RUN, f"ptest optimize{c} --done speed",
        "speed: no target left: commit and move on", 0)
    row(O.after(child=child, dirty=False, runs=0, reused=False, problem=None),
        K.RUN, FULL, "optimize: measure the suite after the changes", 0)
    row(O.after(child=child, dirty=False, runs=1, reused=True, problem=None),
        K.RUN, f"{FULL} --again", "optimize: measure the suite after the changes", 0)
    row(O.after(child=child, dirty=True, runs=0, reused=False, problem=None),
        K.FIX_SETUP, f"ptest optimize{c}", "optimize: commit or stash tracked changes first", 0)
    row(O.after(child=child, dirty=False, runs=1, reused=False, problem="no-line-data"),
        K.REPORT, None, "optimize: no coverage line data from this run", 0)
    row(O.after(child=child, dirty=False, runs=1, reused=False, problem=None,
                restore=["t/test_a.py"], unexplained=["a.py:3"], commits=["abc\tspeed"]),
        K.RUN, FULL, "optimize: restore the listed tests first", 0)
    row(O.after(child=child, dirty=False, runs=1, reused=False, problem=None,
                unexplained=["a.py:3"], commits=["abc\tspeed"]),
        K.RUN, FULL + " --again", "optimize: measure again; lost lines may be race paths", 0)
    row(O.not_comparable(child=child, changed=["coverage_args"]), K.TELL_USER, None,
        "optimize: before and after are not comparable", 0)


def test_n1_unknown_time_and_fallback_when_child_makes_it_long():
    row(O.no_session(full_run_s=None), K.TELL_USER, None,
        "optimize can take all night (time unknown): ask, then ptest optimize --start", 0)
    long_child = "a" * 40
    out = O.no_session(full_run_s=3600.0, child=long_child)
    assert out.next.reason == "optimize can take all night (~6 h): ask, then start it (see status)"
    assert len(out.next.reason) <= 79
    assert any(f"ptest optimize {long_child} --start" in line for line in out.lines)
    assert not any("--start" in line for line in O.no_session(full_run_s=3600.0).lines)


def test_n1_hours_formula():
    # n = max(1, round((2F + budget)/3600)): 2*1800 + 4h -> 4.5 -> round 4 (banker's) ; use clear values
    assert "~1 h" in O.no_session(full_run_s=0.0, budget_h=0.5).next.reason
    assert "~6 h" in O.no_session(full_run_s=3600.0, budget_h=4.0).next.reason
    assert "~28 h" in O.no_session(full_run_s=2 * 3600.0, budget_h=24.0).next.reason


def test_n1_status_names_the_estimate():
    text = "\n".join(O.no_session(full_run_s=3600.0).lines)
    assert "ptest --full --cov" in text and "worst case" in text and "slot" in text
    assert "full-run time unknown" in "\n".join(O.no_session(full_run_s=None).lines)


def test_abort_without_session():
    row(O.no_session_abort(), K.CONTINUE, None, "no session", 0)
    assert O.no_session_abort().lines == ("ptest: optimize: no session",)


@pytest.mark.parametrize("code, kw, action, reason", [
    ("not-pytest", {"detail": "command"}, K.FIX_COMMAND,
     "optimize supports pytest, vitest and jest (this project runs command)"),
    ("needs-child", {"detail": "api web"}, K.FIX_COMMAND, "optimize needs one child: api web"),
    ("unknown-child", {}, K.FIX_COMMAND, "optimize: unknown child"),
    ("child-not-allowed", {}, K.FIX_COMMAND, "optimize takes no child here"),
    ("child-name", {}, K.FIX_COMMAND, "optimize: this child name cannot be used in a command"),
    ("session-active", {"detail": "prune"}, K.FIX_COMMAND,
     "optimize: a session is already active (phase prune)"),
    ("wrong-phase", {"detail": "prune speed"}, K.FIX_COMMAND,
     "optimize: --done prune is for phase prune (now: speed)"),
    ("no-session", {}, K.FIX_COMMAND, "optimize: no session"),
    ("unknown-option", {}, K.FIX_COMMAND, "optimize: unknown option"),
    ("two-actions", {}, K.FIX_COMMAND, "optimize: one action at a time"),
    ("bad-budget", {}, K.FIX_COMMAND, "optimize: --budget takes 0.5 to 24 (hours)"),
    ("budget-without-start", {}, K.FIX_COMMAND, "optimize: --budget needs --start"),
    ("bad-done", {}, K.FIX_COMMAND, "optimize: --done takes prune or speed"),
    ("archive-exists", {}, K.TELL_USER,
     "optimize: review tests_archive/ first (an earlier session left it)"),
    ("addopts-json", {}, K.TELL_USER, "move --cov-report=json to coverage_args"),
    ("no-coverage", {}, K.TELL_USER,
     "optimize needs coverage_args with --cov and --cov-report in .ptest.toml"),
    ("dot-root", {}, K.TELL_USER,
     'optimize needs ptest --full: a "." test root does not support it'),
    ("path-collision", {}, K.FIX_COMMAND, "optimize is both a command and a path here"),
])
def test_refusals(code, kw, action, reason):
    row(O.refuse(code, **kw), action, None, reason, 2)


def test_refuse_unknown_code_is_inert():
    out = O.refuse("nope")
    assert out.next == next_action.UNAVAILABLE


def test_finished_rows():
    row(O.finished(outcome="clean", summary=summary()), K.TELL_USER, None,
        "optimize finished: review tests_archive/ARCHIVE.md", 0)
    row(O.finished(outcome="clean", summary=summary(archived=0)), K.TELL_USER, None,
        "optimize finished: nothing archived, review the commits", 0)
    row(O.finished(outcome="nothing-changed", summary=summary()), K.TELL_USER, None,
        "optimize finished: nothing changed", 0)
    row(O.finished(outcome="lost-lines", summary=summary(lost=("a.py:1-2",),
                                                         restore=("t/test_a.py::t",))),
        K.TELL_USER, None, "optimize finished: lines still lost, restore the listed tests", 0)
    # Smoke finding: with nothing to restore, the lines are ones no archived
    # test explains (race branches on ptest's own suite); never "restore".
    row(O.finished(outcome="lost-lines", summary=summary(lost=("a.py:1-2",))), K.TELL_USER,
        None, "optimize finished: lost lines no archived test explains (often race branches)",
        0)
    row(O.finished(outcome="after-runs-exhausted", summary=summary()), K.TELL_USER, None,
        "optimize finished: 3 after runs without a clean comparison", 0)
    assert "coverage: no covered line lost" in "\n".join(
        O.finished(outcome="clean", summary=summary()).lines)
    assert "a.py:1-2" in "\n".join(
        O.finished(outcome="lost-lines", summary=summary(lost=("a.py:1-2",))).lines)


def test_aborted_names_commit_and_both_undo_ways():
    out = O.aborted(before_commit="abc1234", archived=["t/test_a.py"], commits=["def\tspeed"])
    row(out, K.TELL_USER, None, "optimize aborted: archive and commits were kept", 0)
    text = "\n".join(out.lines)
    assert "abc1234" in text and "git mv" in text and "git revert" in text


def test_aborted_with_nothing_to_undo_names_no_undo_steps():
    # 0.11 smoke nit: with no commits --abort said "undo all: git revert the
    # session commits below" and then listed nothing.
    out = O.aborted(before_commit="abc1234", archived=[], commits=[])
    row(out, K.TELL_USER, None, "optimize aborted: archive and commits were kept", 0)
    text = "\n".join(out.lines)
    assert "nothing was archived or committed, nothing to undo" in text
    assert "undo one" not in text and "undo all" not in text and "git revert" not in text and "git mv" not in text


def test_aborted_names_only_the_undo_step_that_applies():
    commits_only = "\n".join(O.aborted(before_commit="abc", archived=[],
                                        commits=["def\tspeed"]).lines)
    assert "git revert" in commits_only and "git mv" not in commits_only
    archived_only = "\n".join(O.aborted(before_commit="abc", archived=["t/test_a.py"],
                                         commits=[]).lines)
    assert "git mv" in archived_only and "git revert" not in archived_only


@pytest.mark.parametrize("out", [
    O.damaged(file="session.json", action=False),
    O.runner_mismatch(stored="pytest", current="vitest", action=False),
    O.busy(action=False),
    O.before(child=None, dirty=False, red_runs=2, problem=None),
], ids=["damaged", "runner-mismatch", "busy", "before-red"])
def test_no_line_repeats_the_optimize_prefix(out):
    # 0.11 smoke nit: "ptest: optimize: optimize: ..." (the reason already
    # starts with "optimize: " and the line prefix adds it again).
    assert not any("optimize: optimize:" in line for line in out.lines), out.lines


def test_damaged_and_busy():
    row(O.damaged(file="session.json", action=False), K.REPORT, None,
        "optimize: session state is damaged (session.json)", 0)
    row(O.damaged(file="session.json", action=True), K.REPORT, None,
        "optimize: session state is damaged (session.json)", 2)
    row(O.busy(action=False), K.RERUN_ONCE, None, "optimize: session state is busy", 0)
    row(O.busy(action=True), K.RERUN_ONCE, None, "optimize: session state is busy", 2)


@pytest.mark.parametrize("seconds, text", [
    (59, "1 min left"), (60, "1 min left"), (61, "2 min left"), (-5, "1 min left"),
    (38 * 60, "38 min left"), (60 * 60, "1 h left"), (100 * 60, "1 h 40 min left"),
    (59 * 60 + 1, "1 h left")])
def test_format_left(seconds, text):
    assert O.format_left(seconds) == text


@pytest.mark.parametrize("kw, state", [
    (dict(baseline_s=10, now_s=1, left_slow=False, archived=True, present=True), "archived"),
    (dict(baseline_s=10, now_s=1, left_slow=True, archived=False, present=True), "left-slow"),
    (dict(baseline_s=10, now_s=1, left_slow=False, archived=False, present=False), "gone"),
    (dict(baseline_s=10, now_s=7.9, left_slow=False, archived=False, present=True), "faster"),
    (dict(baseline_s=10, now_s=8.0, left_slow=False, archived=False, present=True), "open"),
    (dict(baseline_s=10, now_s=None, left_slow=False, archived=False, present=True), "open"),
    (dict(baseline_s=10, now_s=1, left_slow=True, archived=True, present=False), "archived"),
])
def test_target_state(kw, state):
    assert O.target_state(**kw) == state


def test_left_slow_is_closed_in_the_speed_count():
    rows = target_rows("left-slow", "archived", "gone", "faster", "open")
    assert O.speed(child=None, seconds_left=60, rows=rows, worklist_path="/w").next.reason \
        == "speed: 1 of 5 targets left, 1 min left"


def test_needs_reference_stays_open_in_the_speed_count():
    """R11.3: a target with no reference shows needs reference and stays
    open, so with time left the phase continues instead of ending speed."""
    rows = [O.TargetRow("t/test_a.py::t", 5.0, None, "needs reference")]
    out = O.speed(child=None, seconds_left=60, rows=rows, worklist_path="/w",
                  scoped_reference=True)
    assert out.next.action is K.CONTINUE
    assert out.next.reason == "speed: 1 of 1 targets left, 1 min left"
    assert "1 of 1 targets open" in "\n".join(out.lines)


def test_commands_and_hostile_children():
    assert O.optimize_command(None) == "ptest optimize"
    assert O.optimize_command("api", "done-speed") == "ptest optimize api --done speed"
    assert O.optimize_command("a", "start") == "ptest optimize a --start"
    for child in ("a;b", "a b", "-x", "../x", "/".join("a" * 9)):
        assert C.NEXT_OPTIMIZE_CHILD_PATTERN.fullmatch(child) is None or child == "/".join("a" * 9)
    for child in ("a;b", "a b", "-x", "../x", "/".join(["a"] * 9)):
        assert C.NEXT_OPTIMIZE_CHILD_PATTERN.fullmatch(child) is None
        with pytest.raises(ValueError):
            O.optimize_command(child)
    assert O.before(child="a;b", dirty=False, red_runs=0, problem=None).next \
        == next_action.UNAVAILABLE
    # accepted by the contract
    C.NextAction(action=K.RUN, command="ptest optimize api --done prune", reason="r")
    C.NextAction(action=K.FIX_SETUP, command="ptest optimize", reason="r")


def test_hostile_violation_text_is_inert():
    out = O.check_failed(child=None, phase="prune",
                         violations=["\x1b[31mred\nline", "x" * 500])
    assert "\x1b" not in out.next.reason and "\n" not in out.next.reason
    assert len(out.next.reason) <= 79
    for line in out.lines:
        assert line.isprintable() and "\x1b" not in line


def test_module_imports_nothing_from_the_other_optimize_tasks():
    import ast, inspect
    tree = ast.parse(inspect.getsource(O))
    names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    flat = " ".join(str(x) for x in names)
    for banned in ("archive", "optimize_coverage", "optimize_worklist", "optimize_session"):
        assert banned not in flat


def test_red_before_status_line_has_one_prefix():
    """R20.18 smoke nit: the stop line printed 'optimize: optimize: …'."""
    outcome = O.before(child=None, dirty=False, red_runs=2, problem=None)
    assert not any("optimize: optimize:" in line for line in outcome.lines)
    assert any(line.endswith("suite still red after one fix: stop and decide")
               for line in outcome.lines)
