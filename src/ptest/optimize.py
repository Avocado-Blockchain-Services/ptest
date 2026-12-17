"""Pure status text and next-line decisions of ``ptest optimize`` (0.10.0).

Spec O1-O11, design section 2.1 (the frozen table). Pure: plain values in, an
``Outcome`` out; no I/O, no clock. Imports only contracts, render and
next_action. Every function returns the row of its situation and never raises:
a construction error yields ``next_action.UNAVAILABLE``. Every reason passes
``render.terminal_text`` and is cut to 79 characters.
"""
from __future__ import annotations

import functools
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from . import contracts as C
from . import next_action, render

K = C.NextActionKind
PREFIX = "ptest: optimize: "
FASTER_SHARE = 0.8
_ELLIPSIS = "…"
_DIRTY = "optimize: commit or stash tracked changes first"
_NO_LINES = "optimize: no coverage line data from this run"
_NO_TEST_DATA = "optimize: no per-test data from this run"
_RED_NO_FAILED = "optimize: run failed but no test failed (coverage thresholds?)"
_MAX_ROWS = 50
_PHASES_DONE = ("prune", "speed")


@dataclass(frozen=True, slots=True)
class Outcome:
    lines: tuple[str, ...]
    next: C.NextAction
    exit_code: int


@dataclass(frozen=True, slots=True)
class TargetRow:
    test_id: str
    baseline_s: float
    now_s: float | None
    state: str
    reference_s: float | None = None


@dataclass(frozen=True, slots=True)
class Summary:
    archived: int
    restored: int
    faster: int
    left_slow: int
    not_attempted: int
    serial_before_s: float | None
    serial_after_s: float | None
    lost: tuple[str, ...]
    restore: tuple[str, ...]


# ------------------------------------------------------------------ helpers

def _cut(text: str, limit: int = C.NEXT_REASON_MAX_CHARS) -> str:
    return text if len(text) <= limit else text[:limit - 1] + _ELLIPSIS


def _decision(action: K, command: str | None, reason: str) -> C.NextAction:
    text = _cut(render.terminal_text(reason)) or "unknown"
    return C.NextAction(action=action, command=command, reason=text)


def _line(text: str) -> str:
    # A reason already starting with "optimize: " must not repeat the prefix.
    return PREFIX + render.terminal_text(text.removeprefix("optimize: "))


def _lines(*texts: str) -> tuple[str, ...]:
    return tuple(_line(t) for t in texts)


def _c(child: str | None) -> str:
    if child is None:
        return ""
    if not isinstance(child, str) or not C.NEXT_OPTIMIZE_CHILD_PATTERN.fullmatch(child):
        raise ValueError("child cannot be used in a command")
    return " " + child


def optimize_command(child: str | None, action: str | None = None) -> str:
    """``ptest optimize[ <child>][ --start|--done prune|--done speed]``."""
    tail = {None: "", "start": " --start", "done-prune": " --done prune",
            "done-speed": " --done speed"}
    if action not in tail:
        raise ValueError("unknown optimize action")
    return f"ptest optimize{_c(child)}{tail[action]}"


def _full(again: bool) -> str:
    return "ptest --full --cov --again" if again else "ptest --full --cov"


def _safe(func: Callable[..., Outcome]) -> Callable[..., Outcome]:
    @functools.wraps(func)
    def wrapper(*args, **kwargs) -> Outcome:
        try:
            return func(*args, **kwargs)
        except Exception:
            return Outcome(lines=_lines("status unavailable"),
                           next=next_action.UNAVAILABLE, exit_code=2)
    return wrapper


def _seconds(value: float | None) -> str:
    if value is None or not math.isfinite(value):
        return "unknown"
    return f"{value:.1f} s"


def _hours(value: float) -> str:
    return f"{value / 3600:.1f} h"


def _bounded(items: Sequence[str]) -> list[str]:
    shown = [f"  {item}" for item in items[:_MAX_ROWS]]
    if len(items) > _MAX_ROWS:
        shown.append(f"  … and {len(items) - _MAX_ROWS} more")
    return shown


def format_left(seconds: float) -> str:
    seconds = float(seconds)
    if not math.isfinite(seconds):
        raise ValueError("seconds must be finite")
    minutes = max(1, math.ceil(seconds / 60))
    if minutes < 60:
        return f"{minutes} min left"
    hours, rest = divmod(minutes, 60)
    return f"{hours} h left" if rest == 0 else f"{hours} h {rest} min left"


def target_state(baseline_s: float, now_s: float | None, *, left_slow: bool,
                 archived: bool, present: bool) -> str:
    if archived:
        return "archived"
    if left_slow:
        return "left-slow"
    if not present:
        return "gone"
    if now_s is not None and now_s < FASTER_SHARE * baseline_s:
        return "faster"
    return "open"


# --------------------------------------------------------------- no session

@_safe
def no_session(*, full_run_s: float | None, budget_h: float = 4.0,
               child: str | None = None) -> Outcome:
    c = _c(child)
    budget_s = budget_h * 3600
    if full_run_s is None:
        runs = "two ptest --full --cov runs (full-run time unknown)"
        estimate = f"estimate unknown plus the agent budget of {_hours(budget_s)}"
        hours = "time unknown"
    else:
        runs = f"two ptest --full --cov runs of about {_seconds(full_run_s)} each"
        estimate = (f"estimate about {_hours(2 * full_run_s + budget_s)}, worst case "
                    f"{_hours(3 * full_run_s + budget_s)}")
        hours = f"~{max(1, round((2 * full_run_s + budget_s) / 3600))} h"
    texts = ["no session: a guided cleanup of a slow suite; only the user starts it",
             runs, estimate,
             "full runs hold every test slot, so other ptest runs wait"]
    reason = f"optimize can take all night ({hours}): ask, then ptest optimize{c} --start"
    if len(reason) > C.NEXT_REASON_MAX_CHARS:
        texts.append(f"to start it: {optimize_command(child, 'start')}")
        reason = f"optimize can take all night ({hours}): ask, then start it (see status)"
    return Outcome(_lines(*texts), _decision(K.TELL_USER, None, reason), 0)


@_safe
def no_session_abort() -> Outcome:
    return Outcome(_lines("no session"), _decision(K.CONTINUE, None, "no session"), 0)


# ------------------------------------------------------------------ refusals

_REFUSALS: dict[str, tuple[K, str]] = {
    "not-pytest": (K.FIX_COMMAND,
                   "optimize supports pytest, vitest and jest (this project runs <kind>)"),
    "jest-not-installed": (
        K.TELL_USER,
        "optimize: jest is not installed yet (any ptest run here installs it)"),
    "jest-archive-not-ignored": (
        K.TELL_USER,
        "optimize: add <rootDir>/tests_archive/ to jest testPathIgnorePatterns first"),
    "jest-version": (K.TELL_USER,
                     "optimize: the installed jest version cannot be read"),
    "jest-old": (K.TELL_USER, "optimize: jest 29 or later is needed"),
    "jest-projects": (K.TELL_USER,
                      "optimize: jest projects are not supported"),
    "jest-reporters": (K.TELL_USER,
                       "optimize: this jest config sets reporters, or cannot be read"),
    "jest-runner-flags": (
        K.TELL_USER,
        "optimize: remove reporter/coverage/config/selection flags from runner args"),
    "vitest-not-installed": (
        K.TELL_USER,
        "optimize: vitest is not installed yet (any ptest run here installs it)"),
    "vitest-version": (K.TELL_USER,
                       "optimize: the installed vitest version cannot be read"),
    "vitest-old": (K.TELL_USER, "optimize: vitest 3 or later is needed"),
    "vitest-coverage-package": (
        K.TELL_USER,
        "optimize: install @vitest/coverage-v8 first (same version as vitest)"),
    "vitest-projects": (K.TELL_USER,
                        "optimize: vitest projects, workspace and browser "
                        "are not supported"),
    "vitest-reporters": (K.TELL_USER,
                         "optimize: this vitest config sets reporters or outputFile"),
    "vitest-runner-flags": (
        K.TELL_USER,
        "optimize: remove reporter/coverage/config flags from runner args"),
    "unknown-child": (K.FIX_COMMAND, "optimize: unknown child"),
    "child-not-allowed": (K.FIX_COMMAND, "optimize takes no child here"),
    "child-name": (K.FIX_COMMAND, "optimize: this child name cannot be used in a command"),
    "no-session": (K.FIX_COMMAND, "optimize: no session"),
    "unknown-option": (K.FIX_COMMAND, "optimize: unknown option"),
    "two-actions": (K.FIX_COMMAND, "optimize: one action at a time"),
    "bad-budget": (K.FIX_COMMAND, "optimize: --budget takes 0.5 to 24 (hours)"),
    "budget-without-start": (K.FIX_COMMAND, "optimize: --budget needs --start"),
    "bad-done": (K.FIX_COMMAND, "optimize: --done takes prune or speed"),
    "archive-exists": (K.TELL_USER,
                       "optimize: review tests_archive/ first (an earlier session left it)"),
    "addopts-json": (K.TELL_USER, "move --cov-report=json to coverage_args"),
    "no-coverage": (K.TELL_USER,
                    "optimize needs coverage_args with --cov and --cov-report in .ptest.toml"),
    "dot-root": (K.TELL_USER,
                 'optimize needs ptest --full: a "." test root does not support it'),
    "path-collision": (K.FIX_COMMAND, "optimize is both a command and a path here"),
    "not-initialized": (K.TELL_USER, "optimize: no ptest project here (ptest init sets one up)"),
}


@_safe
def refuse(code: str, *, child: str | None = None, detail: str = "") -> Outcome:
    detail = render.terminal_text(detail)
    if code == "not-pytest":
        action, reason = (K.FIX_COMMAND,
                          "optimize supports pytest, vitest and jest "
                          f"(this project runs {detail})")
        return Outcome(_lines(reason.removeprefix("optimize: ")),
                       _decision(action, None, reason), 2)
    if code == "needs-child":
        action, reason = K.FIX_COMMAND, "optimize needs one child"
        if detail:
            reason += f": {detail}"
    elif code == "session-active":
        action, reason = K.FIX_COMMAND, f"optimize: a session is already active (phase {detail})"
    elif code == "wrong-phase":
        wanted, _, now = detail.partition(" ")
        action = K.FIX_COMMAND
        reason = f"optimize: --done {wanted} is for phase {wanted} (now: {now})"
    else:
        action, reason = _REFUSALS[code]
    extra: tuple[str, ...] = ()
    if code == "path-collision":
        extra = ("a path named optimize exists here: run its tests with ptest ./optimize",)
    return Outcome(_lines(reason.removeprefix("optimize: "), *extra),
                   _decision(action, None, reason), 2)


# -------------------------------------------------------------------- phases

@_safe
def _problem_outcome(head: str, problem: str | None) -> Outcome | None:
    """The status outcome for a recorded session problem, or None."""
    if not problem:
        return None
    if problem == "red-no-failed-test":
        return Outcome(_lines(head, _RED_NO_FAILED.removeprefix("optimize: ")),
                       _decision(K.TELL_USER, None, _RED_NO_FAILED), 0)
    if problem == "no-test-data":
        return Outcome(_lines(head, _NO_TEST_DATA.removeprefix("optimize: ")),
                       _decision(K.REPORT, None, _NO_TEST_DATA), 0)
    return Outcome(_lines(head, _NO_LINES),
                   _decision(K.REPORT, None, _NO_LINES), 0)


@_safe
def before(*, child: str | None, dirty: bool, red_runs: int,
           problem: str | None) -> Outcome:
    c = _c(child)
    rule = ("a red before run follows the normal rule; one fix attempt, then tell the "
            "user and stop")
    if dirty:
        return Outcome(_lines("phase before", _DIRTY),
                       _decision(K.FIX_SETUP, f"ptest optimize{c}", _DIRTY), 0)
    failed = _problem_outcome("phase before", problem)
    if failed is not None:
        return failed
    if red_runs >= 2:
        reason = "optimize: suite still red after one fix: stop and decide"
        return Outcome(_lines("phase before", reason.removeprefix("optimize: ")),
                       _decision(K.TELL_USER, None, reason), 0)
    reason = "optimize: measure the suite before any change"
    return Outcome(_lines("phase before", rule, f"red runs so far: {red_runs}"),
                   _decision(K.RUN, _full(True), reason), 0)


@_safe
def prune(*, child: str | None, seconds_left: float, worklist_path: str,
          groups: int, targets: int,
          scope_files: int | None = None) -> Outcome:
    c = _c(child)
    texts = [
        f"phase prune, {format_left(seconds_left)}",
        f"worklist: {worklist_path} ({groups} candidate groups, {targets} speed targets)",
        "archive only clear redundancy; when unsure, keep the test; one commit per cluster",
        "never archive a failed test, conftest.py, a fixture or a helper module"]
    if scope_files is not None:
        texts.append(
            f"coverage scope: {scope_files} files (the project's own coverage "
            "settings); lines outside it are not checked")
    lines = _lines(*texts)
    if seconds_left <= 0:
        return Outcome(lines, _decision(K.RUN, f"ptest optimize{c} --done prune",
                                        "prune budget used: commit and move on"), 0)
    return Outcome(lines, _decision(
        K.CONTINUE, None,
        f"prune: archive clear duplicates by cluster, {format_left(seconds_left)}"), 0)


@_safe
def check_failed(*, child: str | None, phase: str, violations: Sequence[str]) -> Outcome:
    if phase not in _PHASES_DONE:
        raise ValueError("phase")
    c = _c(child)
    reason = violations[0] if violations else _DIRTY
    body = [_line(f"--done {phase} refused")] + [_line(v) for v in violations[:_MAX_ROWS]]
    return Outcome(tuple(body), _decision(
        K.FIX_SETUP, f"ptest optimize{c} --done {phase}", reason), 2)


@_safe
def archive_damaged(*, child: str | None, problem: str) -> Outcome:
    """Speed status when ARCHIVE.md does not parse: every left-slow mark is
    unreadable, so the target table would wrongly show them all open."""
    c = _c(child)
    return Outcome(_lines(problem), _decision(
        K.FIX_SETUP, f"ptest optimize{c}", "optimize: fix tests_archive/ARCHIVE.md"), 0)


@_safe
def speed(*, child: str | None, seconds_left: float, rows: Sequence[TargetRow],
          worklist_path: str, scoped_reference: bool = False) -> Outcome:
    c = _c(child)
    # R11.3: a target with no reference shows "needs reference" and stays open.
    open_count = sum(1 for r in rows if r.state in ("open", "needs reference"))
    total = len(rows)
    if scoped_reference:
        table = [
            f"{r.test_id}: before {_seconds(r.baseline_s)} · reference "
            f"{_seconds(r.reference_s)} → now {_seconds(r.now_s)} [{r.state}]"
            for r in rows]
    else:
        table = [f"{r.test_id}: {_seconds(r.baseline_s)} → {_seconds(r.now_s)} [{r.state}]"
                 for r in rows]
    texts = [
        f"phase speed, {format_left(seconds_left)}: {open_count} of {total} targets open",
        f"worklist: {worklist_path}",
        "one rewrite attempt per test; never weaken an assertion; faster means under 80%"]
    if scoped_reference and any(r.state == "needs reference" for r in rows):
        texts.append("run the target's file through ptest before editing it")
    lines = _lines(*texts, *_bounded(table))
    done = f"ptest optimize{c} --done speed"
    if seconds_left <= 0:
        return Outcome(lines, _decision(K.RUN, done, "speed budget used: commit and move on"), 0)
    if open_count == 0:
        return Outcome(lines, _decision(
            K.RUN, done, "speed: no target left: commit and move on"), 0)
    return Outcome(lines, _decision(
        K.CONTINUE, None,
        f"speed: {open_count} of {total} targets left, {format_left(seconds_left)}"), 0)


@_safe
def after(*, child: str | None, dirty: bool, runs: int, reused: bool,
          problem: str | None, restore: Sequence[str] = (),
          unexplained: Sequence[str] = (), commits: Sequence[str] = ()) -> Outcome:
    c = _c(child)
    head = f"phase after: {runs} of 3 full runs used"
    if dirty:
        return Outcome(_lines(head, _DIRTY),
                       _decision(K.FIX_SETUP, f"ptest optimize{c}", _DIRTY), 0)
    failed = _problem_outcome(head, problem)
    if failed is not None:
        return failed
    if restore or unexplained:
        lines = [head]
        if restore:
            lines.append("lost coverage lines: restore these tests (git mv back, drop the row):")
            lines += _bounded(list(restore))
        if unexplained:
            lines.append("no archived test explains these lines (often race paths: the next after run adds its covered lines); if they stay lost, revert the speed commit that lost them:")
            lines += _bounded(list(unexplained))
            if commits:
                lines.append("speed commits (newest first):")
                lines += _bounded(list(commits))
        reason = ("optimize: restore the listed tests first" if restore
                  else "optimize: measure again; lost lines may be race paths")
        # Nothing to restore means no new commit, so a plain gate is reused and
        # measures nothing (persea smoke): force a real run.
        return Outcome(tuple(_line(t) for t in lines),
                       _decision(K.RUN, _full(not restore), reason), 0)
    lines = _lines(head, "a red after run: one fix attempt per failing cluster, else git revert",
                   "a reused gate has no coverage data; --again forces a real run")
    return Outcome(lines, _decision(
        K.RUN, _full(reused), "optimize: measure the suite after the changes"), 0)


@_safe
def not_comparable(*, child: str | None, changed: Sequence[str]) -> Outcome:
    _c(child)
    lines = _lines("before and after are not comparable; changed:", *_bounded(list(changed)),
                   "the archive and commits stay; revert the change or run --abort")
    return Outcome(lines, _decision(
        K.TELL_USER, None, "optimize: before and after are not comparable"), 0)


# ------------------------------------------------------------------ finishing

_FINISHED = {
    "nothing-changed": "optimize finished: nothing changed",
    "lost-lines": "optimize finished: lines still lost, restore the listed tests",
    "after-runs-exhausted": "optimize finished: 3 after runs without a clean comparison",
}


@_safe
def finished(*, outcome: str, summary: Summary) -> Outcome:
    if outcome == "clean":
        reason = ("optimize finished: review tests_archive/ARCHIVE.md" if summary.archived
                  else "optimize finished: nothing archived, review the commits")
    elif outcome == "lost-lines" and not summary.restore:
        reason = "optimize finished: lost lines no archived test explains (often race branches)"
    else:
        reason = _FINISHED[outcome]
    if outcome == "clean":
        coverage = ["coverage: no covered line lost"]
    elif summary.lost:
        coverage = ["coverage: lost lines:"] + _bounded(list(summary.lost))
    elif outcome == "nothing-changed":
        coverage = ["coverage: not compared"]
    else:
        coverage = ["coverage: no clean comparison"]
    lines = [f"tests archived: {summary.archived}, restored: {summary.restored}",
             f"targets: {summary.faster} faster, {summary.left_slow} left slow, "
             f"{summary.not_attempted} not attempted",
             f"serial time: {_seconds(summary.serial_before_s)} → "
             f"{_seconds(summary.serial_after_s)}", *coverage]
    if summary.restore:
        lines.append("restore these tests (git mv back, drop the row):")
        lines += _bounded(list(summary.restore))
    return Outcome(tuple(_line(t) for t in lines), _decision(K.TELL_USER, None, reason), 0)


@_safe
def aborted(*, before_commit: str | None, archived: Sequence[str],
            commits: Sequence[str]) -> Outcome:
    if not archived and not commits:
        # O11.2's reason stays; an empty "undo all" list misled (0.12.2).
        lines = ["aborted: nothing was archived or committed, nothing to undo",
                 f"before commit: {before_commit or 'unknown'}"]
        return Outcome(tuple(_line(t) for t in lines), _decision(
            K.TELL_USER, None, "optimize aborted: archive and commits were kept"), 0)
    lines = ["aborted: the archive and all commits were kept",
             f"before commit: {before_commit or 'unknown'}"]
    if archived:
        lines.append("undo one: git mv each archived test back to its original path, drop its row")
    if commits:
        lines.append("undo all: git revert the session commits below")
    lines += ["archived tests:"] + _bounded(list(archived)) if archived else []
    lines += ["session commits:"] + _bounded(list(commits)) if commits else []
    return Outcome(tuple(_line(t) for t in lines), _decision(
        K.TELL_USER, None, "optimize aborted: archive and commits were kept"), 0)


@_safe
def damaged(*, file: str, action: bool) -> Outcome:
    reason = f"optimize: session state is damaged ({file})"
    return Outcome(_lines(reason), _decision(K.REPORT, None, reason), 2 if action else 0)


@_safe
def runner_mismatch(*, stored: str, current: str, action: bool) -> Outcome:
    reason = "optimize: session runner differs from this project"
    status = (f"session was started for {stored}; this project runs {current}")
    return Outcome(_lines(status, reason),
                   _decision(K.REPORT, None, reason), 2 if action else 0)


@_safe
def busy(*, action: bool) -> Outcome:
    reason = "optimize: session state is busy"
    return Outcome(_lines(reason), _decision(K.RERUN_ONCE, None, reason), 2 if action else 0)
