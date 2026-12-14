"""The remote queue interface and its fake (0.9.0 remote stage 1).

Spec ``docs/superpowers/specs/2026-10-02-remote-fake-queue-design.md`` section
4. ``Queue`` is the seam a later stage backs with a real service; ``FakeQueue``
never opens a socket, never starts a process and never runs a test: its
documents come from the plan's static counts. The ``PTEST_REMOTE_FAKE``
scenario grammar is parsed here; a bad value is a ``C.Problem`` (exit 2).
"""
from __future__ import annotations

import json
import math
import re
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Protocol

from . import contracts as C

FAKE_ENV = "PTEST_REMOTE_FAKE"
DEFAULT_DELAY_S = 2.0
MAX_DELAY_S = 3600.0
MAX_RESULT_BYTES = 1_048_576
RESULT_VERSION = 1
FAKE_FAILED_TEST = "fake-failure"
WRONG_HASH = "0" * 64
WRONG_FILE = "fake_wrong_file.py"

#: Longest accepted PTEST_REMOTE_FAKE value (32 tasks fit many times over).
_MAX_SCENARIO_CHARS = 1024
_KINDS = frozenset({"fail", "lost", "hang", "malformed", "wrong-hash",
                    "wrong-files"})
_INDEX = re.compile(r"[0-9]{1,6}", re.ASCII)
_DELAY = re.compile(r"[0-9]{1,5}(\.[0-9]{1,6})?", re.ASCII)
_SHA256 = re.compile(r"[0-9a-f]{64}", re.ASCII)


class TaskState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    LOST = "lost"


@dataclass(frozen=True, kw_only=True)
class Job:
    buckets: tuple[tuple[str, ...], ...]
    tests: tuple[int, ...]
    tar_path: Path
    sha256: str
    deadline_s: float

    def __post_init__(self) -> None:
        if not isinstance(self.buckets, tuple) or not self.buckets:
            raise ValueError("job needs at least one bucket")
        for bucket in self.buckets:
            if (not isinstance(bucket, tuple) or not bucket
                    or not all(isinstance(name, str) and name for name in bucket)
                    or list(bucket) != sorted(bucket)):
                raise ValueError("each bucket must be a sorted, non-empty "
                                 "tuple of file names")
        if (not isinstance(self.tests, tuple)
                or len(self.tests) != len(self.buckets)
                or not all(type(n) is int and n >= 1 for n in self.tests)):
            raise ValueError("tests needs one count >= 1 per bucket")
        if not isinstance(self.tar_path, Path):
            raise TypeError("tar_path must be a Path")
        if not isinstance(self.sha256, str) or not _SHA256.fullmatch(self.sha256):
            raise ValueError("sha256 must be 64 lowercase hex characters")
        if (isinstance(self.deadline_s, bool)
                or not isinstance(self.deadline_s, (int, float))
                or not math.isfinite(self.deadline_s) or self.deadline_s <= 0):
            raise ValueError("deadline_s must be a positive finite number")


class Queue(Protocol):
    def submit(self, job: Job) -> str: ...
    def status(self, job_id: str) -> tuple[TaskState, ...]: ...
    def results(self, job_id: str) -> tuple[bytes | None, ...]: ...
    def cancel(self, job_id: str) -> None: ...


@dataclass(frozen=True, kw_only=True)
class Scenario:
    delay_s: float = DEFAULT_DELAY_S
    tasks: tuple[tuple[int, str], ...] = ()


def _bad(why: str) -> C.Problem:
    return C.Problem(
        code="invalid-config", phase="remote",
        message=f"{FAKE_ENV} is invalid: {why}")


def parse_scenario(text: str | None) -> Scenario:
    """Parse ``pass``, ``delay:s`` and ``<kind>:i`` items, comma separated."""
    if text is None or text == "":
        return Scenario()
    if not isinstance(text, str) or len(text) > _MAX_SCENARIO_CHARS:
        raise _bad("value is too long")
    delay: float | None = None
    tasks: dict[int, str] = {}
    for item in text.split(","):
        if item == "pass":
            continue
        name, sep, arg = item.partition(":")
        if not sep:
            raise _bad("unknown item")
        if name == "delay":
            if delay is not None or not _DELAY.fullmatch(arg):
                raise _bad("delay must be given once as seconds")
            delay = float(arg)
            if not 0.0 <= delay <= MAX_DELAY_S:
                raise _bad(f"delay must be 0..{MAX_DELAY_S:g} seconds")
        elif name in _KINDS:
            if not _INDEX.fullmatch(arg):
                raise _bad(f"{name} needs a task index")
            index = int(arg)
            if index in tasks:
                raise _bad("at most one scenario per task index")
            tasks[index] = name
        else:
            raise _bad("unknown item")
    return Scenario(delay_s=DEFAULT_DELAY_S if delay is None else delay,
                    tasks=tuple(sorted(tasks.items())))


def result_document(*, task: int, sha256: str, files: Sequence[str],
                    collected: int, executed: int, passed: int, failed: int,
                    skipped: int, failed_ids: Sequence[str]) -> bytes:
    """The per-task result as canonical JSON (the shape stage 3 produces)."""
    return json.dumps({
        "version": RESULT_VERSION, "task": task, "sha256": sha256,
        "files": list(files), "collected": collected, "executed": executed,
        "passed": passed, "failed": failed, "skipped": skipped,
        "failed_ids": list(failed_ids),
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")


@dataclass
class _Entry:
    job: Job
    submitted: float
    frozen: tuple[TaskState, ...] | None = None


class FakeQueue:
    """In-memory queue: tasks finish after ``delay_s`` of the injected clock."""

    def __init__(self, scenario: Scenario, *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._kinds = dict(scenario.tasks)
        self._delay = scenario.delay_s
        self._clock = clock
        self._jobs: dict[str, _Entry] = {}
        self.cancelled: list[str] = []

    def submit(self, job: Job) -> str:
        if any(index >= len(job.buckets) for index in self._kinds):
            raise C.Problem(
                code="invalid-config", phase="remote",
                message=f"{FAKE_ENV} names a task index beyond the "
                        f"{len(job.buckets)} planned tasks")
        job_id = uuid.uuid4().hex
        self._jobs[job_id] = _Entry(job=job, submitted=self._clock())
        return job_id

    def _entry(self, job_id: str) -> _Entry:
        try:
            return self._jobs[job_id]
        except KeyError:
            raise C.Problem(code="invalid-config", phase="remote",
                            message="unknown fake queue job") from None

    def _states(self, entry: _Entry) -> tuple[TaskState, ...]:
        if entry.frozen is not None:
            return entry.frozen
        finished = self._clock() - entry.submitted >= self._delay
        states = []
        for index in range(len(entry.job.buckets)):
            kind = self._kinds.get(index)
            if kind == "hang" or not finished:
                states.append(TaskState.RUNNING)
            elif kind == "lost":
                states.append(TaskState.LOST)
            else:
                states.append(TaskState.DONE)
        return tuple(states)

    def status(self, job_id: str) -> tuple[TaskState, ...]:
        return self._states(self._entry(job_id))

    def results(self, job_id: str) -> tuple[bytes | None, ...]:
        entry = self._entry(job_id)
        states = self._states(entry)
        return tuple(
            self._document(entry.job, index) if state is TaskState.DONE else None
            for index, state in enumerate(states))

    def cancel(self, job_id: str) -> None:
        entry = self._entry(job_id)
        if entry.frozen is None:
            entry.frozen = tuple(
                state if state is TaskState.DONE else TaskState.LOST
                for state in self._states(entry))
        self.cancelled.append(job_id)

    def _document(self, job: Job, index: int) -> bytes:
        kind = self._kinds.get(index)
        bucket = job.buckets[index]
        count = job.tests[index]
        if kind == "malformed":
            return b"{malformed"
        sha256 = job.sha256
        files: tuple[str, ...] = bucket
        passed, failed, failed_ids = count, 0, ()
        if kind == "wrong-hash":
            sha256 = WRONG_HASH if job.sha256 != WRONG_HASH else "1" * 64
        elif kind == "wrong-files":
            files = bucket + (WRONG_FILE,)
        elif kind == "fail":
            passed, failed = count - 1, 1
            failed_ids = (f"{bucket[0]}::{FAKE_FAILED_TEST}",)
        return result_document(
            task=index, sha256=sha256, files=files, collected=count,
            executed=count, passed=passed, failed=failed, skipped=0,
            failed_ids=failed_ids)
