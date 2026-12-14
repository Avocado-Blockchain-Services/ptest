"""Validate remote task results and merge them into one simulated verdict.

Spec base section 5 and 0.9.0 amendment M1/M4. Precedence: cancelled 130 >
incomplete 70 > failed 1 > simulated passed 79. ``RemoteOutcome`` is
in-process only: it has no serializer and is never a ``contracts.RunResult``,
so nothing can record it as a real result. Pure: no I/O, no clock.
"""
from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from . import contracts as C
from . import remote_queue as Q

EXIT_SIMULATED_PASS = 79
EXIT_NO_TESTS = 5
EXIT_FAILED = 1
EXIT_INCOMPLETE = 70
EXIT_CANCELLED = 130
NOT_TESTED = "the code was not tested"
NO_TEST_FILES_REASON = "simulated: no test files found"
REASONS = frozenset({"report-invalid", "execution-timeout",
                     "changed-during-run"})

_KEYS = frozenset({"version", "task", "sha256", "files", "collected",
                   "executed", "passed", "failed", "skipped", "failed_ids"})
_COUNTS = ("collected", "executed", "passed", "failed", "skipped")
_MAX_ID_CHARS = 4096
_VERDICT = {C.Status.PASSED: "passed", C.Status.FAILED: "failed",
            C.Status.INCOMPLETE: "incomplete", C.Status.CANCELLED: "cancelled"}
_ALLOWED = frozenset({
    (C.Status.PASSED, EXIT_SIMULATED_PASS), (C.Status.FAILED, EXIT_FAILED),
    (C.Status.FAILED, EXIT_NO_TESTS), (C.Status.INCOMPLETE, EXIT_INCOMPLETE),
    (C.Status.CANCELLED, EXIT_CANCELLED)})


def _is_int(value: object) -> bool:
    return type(value) is int


@dataclass(frozen=True, kw_only=True)
class TaskResult:
    task: int
    sha256: str
    files: tuple[str, ...]
    collected: int
    executed: int
    passed: int
    failed: int
    skipped: int
    failed_ids: tuple[str, ...]


@dataclass(frozen=True, kw_only=True)
class RemoteOutcome:
    status: C.Status
    exit_code: int
    reason: str | None
    tasks: int
    tasks_done: int
    tests: int
    failed_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.status, C.Status) or not _is_int(self.exit_code):
            raise TypeError("status must be Status and exit_code int")
        if (self.status, self.exit_code) not in _ALLOWED:
            raise ValueError("disallowed (status, exit_code) combination")
        for name in ("tasks", "tasks_done", "tests"):
            value = getattr(self, name)
            if not _is_int(value) or value < 0:
                raise ValueError(f"{name} must be a non-negative int")
        if self.tasks_done > self.tasks:
            raise ValueError("tasks_done cannot exceed tasks")
        if (not isinstance(self.failed_ids, tuple)
                or not all(isinstance(i, str) for i in self.failed_ids)):
            raise TypeError("failed_ids must be a tuple of str")
        incomplete = self.status is C.Status.INCOMPLETE
        if incomplete != (self.reason is not None) or (
                incomplete and self.reason not in REASONS):
            raise ValueError("reason is set exactly for incomplete outcomes")
        if self.exit_code == EXIT_NO_TESTS:
            if self.tasks or self.tasks_done or self.tests or self.failed_ids:
                raise ValueError("the empty suite carries no tasks or tests")
        elif self.tasks < 1:
            raise ValueError("a dispatched outcome plans at least one task")
        elif self.status in (C.Status.PASSED, C.Status.FAILED):
            if self.tasks_done != self.tasks:
                raise ValueError("a verdict needs every task result")
            if bool(self.failed_ids) != (self.status is C.Status.FAILED):
                raise ValueError("failed ids belong to a failed verdict only")


def parse_task_result(raw: bytes | None, *, task: int, sha256: str,
                      files: tuple[str, ...]) -> TaskResult | None:
    """The validated result, or None for anything not exactly per base 4."""
    if not isinstance(raw, bytes) or len(raw) > Q.MAX_RESULT_BYTES:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"), parse_constant=_reject)
    except (ValueError, RecursionError):
        return None
    if not isinstance(doc, dict) or set(doc) != _KEYS:
        return None
    if not _is_int(doc["version"]) or doc["version"] != Q.RESULT_VERSION:
        return None
    if not _is_int(doc["task"]) or doc["task"] != task:
        return None
    if doc["sha256"] != sha256 or not isinstance(doc["sha256"], str):
        return None
    got_files = doc["files"]
    if not isinstance(got_files, list) or tuple(got_files) != tuple(files):
        return None
    counts = {name: doc[name] for name in _COUNTS}
    if not all(_is_int(v) and v >= 0 for v in counts.values()):
        return None
    if (counts["passed"] + counts["failed"] + counts["skipped"]
            != counts["executed"] or counts["executed"] > counts["collected"]
            or counts["collected"] < 1):
        return None
    ids = doc["failed_ids"]
    if (not isinstance(ids, list) or len(ids) != counts["failed"]
            or not all(isinstance(i, str) and 1 <= len(i) <= _MAX_ID_CHARS
                       for i in ids)):
        return None
    return TaskResult(task=task, sha256=sha256, files=tuple(files),
                      failed_ids=tuple(ids), **counts)


def _reject(_token: str) -> None:
    raise ValueError("non-finite number")


def merge(job: Q.Job, states: Sequence[Q.TaskState],
          documents: Sequence[bytes | None], *, timed_out: bool,
          cancelled: bool) -> RemoteOutcome:
    """Merge the pre-cancel status/results snapshots into one outcome."""
    count = len(job.buckets)
    if len(states) != count or len(documents) != count:
        raise ValueError("one state and one document per task")
    valid = [parse_task_result(documents[i], task=i, sha256=job.sha256,
                               files=job.buckets[i]) for i in range(count)]
    good = [r for r in valid if r is not None]
    failed_ids = tuple(i for r in good for i in r.failed_ids)
    common = dict(tasks=count, tasks_done=len(good),
                  tests=sum(r.executed for r in good), failed_ids=failed_ids)
    if cancelled:
        return RemoteOutcome(status=C.Status.CANCELLED,
                             exit_code=EXIT_CANCELLED, reason=None, **common)
    if len(good) != count:
        unfinished = any(s in (Q.TaskState.QUEUED, Q.TaskState.RUNNING)
                         for s in states)
        reason = "execution-timeout" if timed_out and unfinished \
            else "report-invalid"
        return RemoteOutcome(status=C.Status.INCOMPLETE,
                             exit_code=EXIT_INCOMPLETE, reason=reason, **common)
    if any(r.failed for r in good):
        return RemoteOutcome(status=C.Status.FAILED, exit_code=EXIT_FAILED,
                             reason=None, **common)
    return RemoteOutcome(status=C.Status.PASSED,
                         exit_code=EXIT_SIMULATED_PASS, reason=None, **common)


def decide_next(outcome: RemoteOutcome) -> C.NextAction:
    """The fixed decision: always ``report``, never a command (M4)."""
    if outcome.exit_code == EXIT_NO_TESTS:
        reason = NO_TEST_FILES_REASON
    else:
        reason = f"simulated {_VERDICT[outcome.status]}: {NOT_TESTED}"
    return C.NextAction(action=C.NextActionKind.REPORT, command=None,
                        reason=reason)


def worst_exit(codes: Iterable[int]) -> int:
    """130 > 70 > 1 > other non-zero (first seen) > 79 > 0; empty is 0."""
    seen = list(codes)
    for code in (EXIT_CANCELLED, EXIT_INCOMPLETE, EXIT_FAILED):
        if code in seen:
            return code
    for code in seen:
        if code not in (0, EXIT_SIMULATED_PASS):
            return code
    return EXIT_SIMULATED_PASS if EXIT_SIMULATED_PASS in seen else 0
