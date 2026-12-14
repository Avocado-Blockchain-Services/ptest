"""The decision behind the one final ``ptest: next:`` line (0.8.0).

Spec ``docs/specs/2026-12-14-ptest-0.8.0-next-action.md`` section 5 (rows
1-11, first match wins), D3 (the decision never depends on ``-q``), D6/D7
(problems decide by code, never by a bare exit 2), D8 (row 9 is only the
gitignored-inputs gate refusal) and abuse cases A1-A5.

Pure: no I/O, no clock, no environment. The command is only ever one of four
constant templates (``ptest``, ``ptest doctor --fix``, ``ptest release
<32 hex>``, or none); every reason is ptest-owned text passed through
``render.terminal_text`` and bounded to 79 characters. Any internal error
decides ``rerun-once`` / ``next-action-unavailable`` (A4); this module never
raises out of ``decide_safely`` or ``from_result``.
"""
from __future__ import annotations

import hashlib
import json
import re
import signal
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from . import contracts as C
from . import progress, render

K = C.NextActionKind
S = C.Status

NEXT_LINE_PREFIX = "ptest: next: "
UNAVAILABLE_REASON = "next-action-unavailable"
DOCTOR_FIX = "ptest doctor --fix"
BASELINE_REFUSED = "no baseline recorded: gitignored files count as test inputs"
LAST_GATE_REFUSED = (
    "last gate recorded no baseline: gitignored files count as test inputs")
CONFIG_UNCOMMITTED_REASON = "config-uncommitted: commit .ptest.toml on the base branch"
TOML_UNCOMMITTED_REASON = ".ptest.toml is not committed"

#: Outcomes a single unchanged rerun may clear (row 8; a repeat is row 7).
RETRYABLE_CODES = frozenset({
    "incomplete", "protocol-mismatch", "ownership-uncertain", "post-test-stall",
    "queue-timeout", "coordinator-unavailable", "execution-timeout",
    "attempt-decision-timeout", "cancelled"})
#: Outcomes only a person can look into (row 6).
REPORT_CODES = frozenset({
    "coordinator-corrupt", "state-unavailable", "report-conflict",
    "selection-shadow-quarantine"})
TELL_USER_CODES = frozenset({"config-uncommitted"})
DECISIVE_CODES = RETRYABLE_CODES | REPORT_CODES | TELL_USER_CODES

UNAVAILABLE = C.NextAction(
    action=K.RERUN_ONCE, command=None, reason=UNAVAILABLE_REASON)

_STYLE = {
    K.CONTINUE: "green",
    K.FIX_FAILURES: "red",
    K.FIX_SETUP: "red",
    K.FIX_COMMAND: "red",
    K.REPORT: "red",
    K.RERUN_ONCE: "yellow",
    K.TELL_USER: "yellow",
    K.RUN: "cyan",
}

_HEX32 = re.compile(r"[0-9a-f]{32}")
_CODE = re.compile(r"[a-z][a-z0-9-]{0,63}")
_SETUP_DETAIL = re.compile(r"exit -?[0-9]{1,4}")
_BARE_VERDICTS = frozenset({"passed", "no tests needed", "nothing to test"})
_ELLIPSIS = "…"
_SEP = " · "


def release_command(run_id: str) -> str:
    """``ptest release <run_id>``; ValueError unless 32 lowercase hex (A1)."""
    if not isinstance(run_id, str) or not _HEX32.fullmatch(run_id):
        raise ValueError("run id must be 32 lowercase hex characters")
    return f"ptest release {run_id}"


@dataclass(frozen=True, kw_only=True)
class NextInput:
    exit_code: int
    status: C.Status | None = None
    problem_code: str | None = None
    setup_failed: bool = False
    setup_detail: str | None = None
    failed_tests: int = 0
    repeated: bool = False
    stuck_run_id: str | None = None
    config_uncommitted: bool = False
    baseline_refusal: str | None = None
    coverage_owed: bool = False
    deferred: str | None = None
    gate_hint: str | None = None
    note: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.exit_code, int) or isinstance(self.exit_code, bool):
            raise TypeError("exit_code must be int")
        if self.status is not None and not isinstance(self.status, C.Status):
            raise TypeError("status must be Status or None")
        if not isinstance(self.failed_tests, int) or isinstance(
                self.failed_tests, bool) or self.failed_tests < 0:
            raise ValueError("failed_tests must be a non-negative int")
        for name in ("setup_failed", "repeated", "config_uncommitted",
                     "coverage_owed"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be bool")
        for name in ("problem_code", "setup_detail", "deferred", "gate_hint",
                     "note"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{name} must be str or None")
        if self.stuck_run_id is not None:
            release_command(self.stuck_run_id)
        if self.baseline_refusal not in (None, BASELINE_REFUSED,
                                         LAST_GATE_REFUSED):
            raise ValueError("baseline_refusal is not a known refusal")


# ---------------------------------------------------------------- text bounds

def _cut(text: str, limit: int = C.NEXT_REASON_MAX_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:max(limit - 1, 0)] + _ELLIPSIS


def _clean(value: object) -> str:
    return render.terminal_text(value)


def _join_keep_tail(head: str, tail: str | None) -> str:
    """``head · tail`` within 79 characters; the head gives way, the tail stays."""
    if not tail:
        return _cut(head)
    tail_part = _SEP + tail
    room = C.NEXT_REASON_MAX_CHARS - len(tail_part)
    if room < 2:
        return _cut(head + tail_part)
    return _cut(head, room) + tail_part


def _decision(action: K, command: str | None, reason: str) -> C.NextAction:
    text = _cut(_clean(reason)) or "unknown"
    return C.NextAction(action=action, command=command, reason=text)


# ------------------------------------------------------------------- decision

def failure_class(inp: NextInput) -> str | None:
    """The retryable class of a non-green outcome, or None."""
    if inp.exit_code == 0 and inp.status not in (S.INCOMPLETE, S.CANCELLED):
        return None
    if inp.problem_code in RETRYABLE_CODES:
        return inp.problem_code
    if inp.status is S.CANCELLED or inp.exit_code == 130:
        return "cancelled"
    if inp.status is S.INCOMPLETE or inp.exit_code == 70:
        return "incomplete"
    if inp.exit_code == 75:
        return "queue-timeout"
    if inp.exit_code == 124:
        return "execution-timeout"
    return None


def _verdict(status: C.Status | None) -> str:
    if status is S.PASSED:
        return "passed"
    if status is S.NO_TESTS_NEEDED:
        return "no tests needed"
    return "nothing to test"


def decide_next(inp: NextInput) -> C.NextAction:
    """Design 3.1: the first matching row decides."""
    code = inp.problem_code
    if code == "config-uncommitted":
        return _decision(K.TELL_USER, None, CONFIG_UNCOMMITTED_REASON)
    if inp.config_uncommitted:
        return _decision(K.TELL_USER, None, TOML_UNCOMMITTED_REASON)
    if (inp.exit_code == 2 and inp.status in (None, S.NOT_RUN)
            and not inp.setup_failed
            and code not in RETRYABLE_CODES | REPORT_CODES):
        shown = code if code is not None and _CODE.fullmatch(code) else "usage error"
        return _decision(K.FIX_COMMAND, None, shown)
    if inp.setup_failed:
        detail = inp.setup_detail
        if detail is not None and not (
                _SETUP_DETAIL.fullmatch(detail) or _CODE.fullmatch(detail)):
            detail = None
        reason = f"setup failed ({detail})" if detail else "setup failed"
        return _decision(K.FIX_SETUP, C.NEXT_FIX_COMMAND, reason)
    if inp.status is S.FAILED or (
            inp.failed_tests > 0 and inp.status in (S.INCOMPLETE, S.CANCELLED)):
        reason = (f"{inp.failed_tests} failed" if inp.failed_tests > 0
                  else f"failed (exit {inp.exit_code})")
        return _decision(K.FIX_FAILURES, C.NEXT_FIX_COMMAND, reason)
    if code == "ownership-uncertain" and inp.repeated and inp.stuck_run_id:
        return _decision(K.RUN, release_command(inp.stuck_run_id),
                         "ownership-uncertain repeated")
    if code in REPORT_CODES:
        return _decision(K.REPORT, None, code)
    cls = failure_class(inp)
    if cls is not None and inp.repeated:
        return _decision(K.REPORT, None, f"{cls} repeated")
    if cls is not None:
        return _decision(K.RERUN_ONCE, None, cls)
    if inp.exit_code != 0:
        return _decision(K.RERUN_ONCE, None, f"exit {inp.exit_code}")
    if inp.baseline_refusal:
        return _decision(K.RUN, DOCTOR_FIX, inp.baseline_refusal)
    if inp.coverage_owed:
        return _decision(K.CONTINUE, None, progress.COVERAGE_OWED)
    deferred = _clean(inp.deferred) if inp.deferred else None
    hint = _clean(inp.gate_hint) if inp.gate_hint else None
    if deferred:
        return _decision(K.CONTINUE, None, _join_keep_tail(deferred, hint))
    if hint:
        return _decision(K.CONTINUE, None, hint)
    if inp.note:
        return _decision(K.CONTINUE, None, inp.note)
    return _decision(K.CONTINUE, None, _verdict(inp.status))


def decide_safely(build: Callable[[], NextInput]) -> C.NextAction:
    """``decide_next(build())``; any error decides UNAVAILABLE (A4)."""
    try:
        value = build()
        if not isinstance(value, NextInput):
            return UNAVAILABLE
        return decide_next(value)
    except Exception:
        return UNAVAILABLE


# -------------------------------------------------------------- RunResult glue

def _first_decisive_code(result: C.RunResult) -> str | None:
    for reason in result.reasons:
        if reason.code in DECISIVE_CODES:
            return reason.code
    return None


def input_from_result(result: C.RunResult, *, repeated: bool = False,
                      coverage_owed: bool = False,
                      baseline_refusal: str | None = None,
                      config_uncommitted: bool = False,
                      note: str | None = None) -> NextInput:
    """Design 3.3: the facts of one RunResult as a NextInput."""
    status = result.status
    cancelled = status is S.CANCELLED or result.signal == signal.SIGINT
    if cancelled:
        code = "cancelled"
    else:
        code = _first_decisive_code(result)
        if code is None and status is S.INCOMPLETE:
            code = "incomplete"
    setup_failed = (result.exit_origin == "setup" and status is not S.PASSED
                    and not cancelled)
    detail = None
    if setup_failed:
        for attempt in result.attempts:
            if attempt.phase == "setup" and attempt.raw_exit_code is not None:
                detail = f"exit {attempt.raw_exit_code}"
                break
        else:
            detail = result.reasons[0].code if result.reasons else None
    counts = result.counts
    failed = counts.failed if counts is not None and counts.failed else 0
    hint = progress.next_step(status, result.selection)
    if hint not in (progress.GATE_HINT, progress.GATE_HINT_NO_GATE):
        hint = None
    return NextInput(
        exit_code=result.exit_code, status=status, problem_code=code,
        setup_failed=setup_failed, setup_detail=detail, failed_tests=failed,
        repeated=repeated,
        stuck_run_id=result.run_id if code == "ownership-uncertain" else None,
        config_uncommitted=config_uncommitted,
        baseline_refusal=baseline_refusal, coverage_owed=coverage_owed,
        deferred=progress.format_deferred(result.selection), gate_hint=hint,
        note=note)


def from_result(result: C.RunResult, *, repeated: bool = False,
                coverage_owed: bool = False, baseline_refusal: str | None = None,
                config_uncommitted: bool = False,
                note: str | None = None) -> C.NextAction:
    """One decision for a RunResult; never raises (A4)."""
    return decide_safely(lambda: input_from_result(
        result, repeated=repeated, coverage_owed=coverage_owed,
        baseline_refusal=baseline_refusal,
        config_uncommitted=config_uncommitted, note=note))


# ------------------------------------------------------------ repeat detection

def scopes_digest(argv: Sequence[str]) -> str:
    """sha256 of the NUL-joined argv; the argv itself is never stored (A3)."""
    joined = "\0".join(argv).encode("utf-8", "surrogateescape")
    return hashlib.sha256(joined).hexdigest()


def outcome_key(result: C.RunResult, *, scopes: str) -> str | None:
    """Key of a retryable outcome on one exact input, or None (design 3.4)."""
    cls = failure_class(input_from_result(result))
    if cls is None:
        return None
    snapshot = result.input_before
    digest = snapshot.digest if snapshot is not None and snapshot.digest else (
        result.plan.input_digest)
    if not digest:
        return None
    body = {"v": 1, "project": result.project_id, "mode": result.mode.value,
            "scopes": scopes, "options": list(result.command.generated_options),
            "input": digest, "class": cls}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


# ------------------------------------------------------------------ monorepo

def aggregate(children: Sequence[tuple[str, C.NextAction]]) -> C.NextAction:
    """One decision for a monorepo invocation (design 3.5)."""
    if not children:
        return _decision(K.CONTINUE, None, "nothing to test")
    if len(children) == 1 and children[0][0] == "":
        return children[0][1]
    present = {decision.action for _, decision in children}
    winner = next(kind for kind in C.NEXT_ACTION_PRECEDENCE if kind in present)
    same = [(label, decision) for label, decision in children
            if decision.action is winner]
    label, chosen = same[0]
    if winner is K.CONTINUE:
        for candidate in same:
            if candidate[1].reason not in _BARE_VERDICTS:
                label, chosen = candidate
                break
    more = len(same) - 1
    suffix = f" +{more} more" if more else ""
    prefix = f"{_clean(label)}: " if label else ""
    room = C.NEXT_REASON_MAX_CHARS - len(prefix) - len(suffix)
    if room >= 2:
        reason = prefix + _cut(chosen.reason, room) + suffix
    else:
        reason = _cut(prefix + chosen.reason,
                      C.NEXT_REASON_MAX_CHARS - len(suffix)) + suffix
    return _decision(winner, chosen.command, reason)


# -------------------------------------------------------------------- render

def render_line(decision: C.NextAction, *, color: bool = False) -> str:
    """``ptest: next: <action>[ <command>] · <reason>`` as one inert line."""
    head = render.paint("ptest:", "dim", color=color) + " next: "
    action = render.paint(decision.action.value, _STYLE[decision.action],
                          color=color)
    command = f" {decision.command}" if decision.command else ""
    return f"{head}{action}{command}{_SEP}{decision.reason}"
