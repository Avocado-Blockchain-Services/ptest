"""Session state of ``ptest optimize`` (0.10.0, spec O3, design D5 and 2.5).

One private directory per checkout, ``<history dir>/optimize/`` (mode 0700),
holds ``session.json`` and its sibling files. Every write is atomic
(``files.publish_atomic``); every read is bounded and strict. A file that is
over its bound, not a regular file or unparsable is ``SessionError("damaged")``:
the caller reports it, a session is never silently restarted (O3.2, O14.4).

Mutating helpers that read-modify-write (``append_failed``, ``record_timings``,
``finish``) take :func:`locked` themselves; the lock is re-entrant inside one
process so a caller holding it may call them. No project file is touched and no
subprocess runs here.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from . import contracts as C
from . import files, history

SCHEMA_VERSION = 2
DIR_NAME = "optimize"
RUNNERS = ("pytest", "vitest", "jest")
PRUNE_CAP_NO_DEPS_S = 1800
REPORTER_COPY = "ptest-vitest-reporter.mjs"
JEST_REPORTER_COPY = "ptest-jest-reporter.cjs"
PHASES = ("before", "prune", "speed", "after", "finished")
DEFAULT_BUDGET_H = 4.0
MIN_BUDGET_H = 0.5
MAX_BUDGET_H = 24.0
PRUNE_CAP_S = 3600
FAILED_CAP = 10_000
AFTER_RUNS_MAX = 3
BEFORE_RED_MAX = 2
LOCK_NAME = "session.lock"
LOCK_WAIT_S = 2.0
OUTCOMES = ("clean", "nothing-changed", "lost-lines", "after-runs-exhausted", "aborted")

_MIB = 1024 * 1024
BOUNDS: Mapping[str, int] = {
    "session.json": 256 * 1024,
    "before.lines.json": 8 * _MIB,
    "after.lines.json": 8 * _MIB,
    "archived-deps.json": 8 * _MIB,
    "failed.json": 8 * _MIB,
    "worklist.md": 2 * _MIB,
    "timings.json": 256 * 1024,
    "mark.json": 1024,
    "last.json": 256 * 1024,
    "times.before.json": 8 * _MIB,
    "times.after.json": 8 * _MIB,
    "references.json": 256 * 1024,
    "measured.json": 512 * 1024,
    REPORTER_COPY: 64 * 1024,
    JEST_REPORTER_COPY: 64 * 1024,
}
_KEPT = ("mark.json", "last.json")
_ID_MAX = 4096
_HEX64 = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{7,64}")
_PART = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_RAW = re.compile(r"cov-[0-9a-f]{32}\.json")
_TIMES = re.compile(r"times-[0-9a-f]{32}\.json")
_VCOV = re.compile(r"vcov-[0-9a-f]{32}")
_JCOV = re.compile(r"jcov-[0-9a-f]{32}")
_YARDSTICK_FILES = (".ptest.toml", "pyproject.toml", "pytest.ini", "tox.ini",
                    "setup.cfg", ".coveragerc")
_JSON_REPORT = re.compile(r"--cov-report(?:=|[\s\"',]+)json(?![\w-])")


class SessionError(Exception):
    """kind is damaged | busy | unavailable; file names the file when known."""

    def __init__(self, kind: str, file: str | None = None) -> None:
        super().__init__(f"{kind}: {file}" if file else kind)
        self.kind = kind
        self.file = file


@dataclass(frozen=True, slots=True)
class Target:
    test_id: str
    file: str
    baseline_s: float


@dataclass(frozen=True, slots=True)
class Session:
    version: int
    phase: str
    child: str | None
    created_at: float
    budget_s: int
    prune_budget_s: int
    speed_budget_s: int
    phase_started: Mapping[str, float]
    yardstick: Mapping[str, str]
    before_commit: str | None
    before_serial_s: float | None
    before_reducible_s: float | None
    before_tests: int | None
    targets: tuple[Target, ...]
    before_red_runs: int
    after_runs: int
    after_reused: bool
    restore_round: int
    compared_commit: str | None
    problem: str | None
    failed_overflow: bool
    runner: str = "pytest"
    prune_restamped: bool = False


# ------------------------------------------------------------------- budgets

def _budget_hours(hours: float) -> float:
    if isinstance(hours, bool) or not isinstance(hours, (int, float)):
        raise ValueError("budget must be a number of hours")
    value = float(hours)
    if not math.isfinite(value) or not MIN_BUDGET_H <= value <= MAX_BUDGET_H:
        raise ValueError("budget must be 0.5 to 24 hours")
    return value


def budgets(hours: float) -> tuple[int, int]:
    """``(prune_s, speed_s)``; ValueError outside 0.5..24 hours (spec O2.3)."""
    value = _budget_hours(hours)
    total = round(value * 3600)
    prune = round(min(PRUNE_CAP_S, value * 3600 / 4))
    return prune, total - prune


def budgets_without_deps(hours: float) -> tuple[int, int]:
    """``(prune_s, speed_s)`` without dependency data (spec R8.2)."""
    value = _budget_hours(hours)
    total = round(value * 3600)
    prune = round(min(PRUNE_CAP_NO_DEPS_S, value * 3600 / 8))
    return prune, total - prune


# ------------------------------------------------------------------- locking

_HELD = threading.local()


@contextmanager
def locked(directory: Path) -> Iterator[None]:
    """flock ``session.lock`` (2 s, then busy); re-entrant within a process."""
    held = getattr(_HELD, "keys", None)
    if held is None:
        held = _HELD.keys = set()
    key = str(directory)
    if key in held:
        yield
        return
    try:
        fd = os.open(os.path.join(key, LOCK_NAME),
                     os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        raise SessionError("unavailable", LOCK_NAME) from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SessionError("unavailable", LOCK_NAME)
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise SessionError("busy", LOCK_NAME) from None
                time.sleep(0.02)
        held.add(key)
        try:
            yield
        finally:
            held.discard(key)
    finally:
        os.close(fd)


# --------------------------------------------------------------------- files

def _name(name: str) -> int:
    if name not in BOUNDS:
        raise ValueError("not a session file name")
    return BOUNDS[name]


def directory(domain: C.DomainPaths, checkout: C.CheckoutIdentity, *,
              create: bool) -> Path | None:
    try:
        base = history._history_directory(domain, checkout, create=create)
    except Exception:
        raise SessionError("unavailable") from None
    if base is None:
        return None
    try:
        if create:
            return files.ensure_private_dir(base, DIR_NAME)
        path = base / DIR_NAME
        try:
            os.lstat(path)
        except FileNotFoundError:
            return None
        files.validate_private_dir(path)
        return path
    except C.Problem:
        raise SessionError("damaged", DIR_NAME) from None
    except OSError:
        raise SessionError("unavailable", DIR_NAME) from None


def read_file(directory: Path, name: str) -> bytes | None:
    """Bounded read; None when absent; damaged for anything else odd."""
    bound = _name(name)
    try:
        os.lstat(directory / name)
    except FileNotFoundError:
        return None
    except OSError:
        raise SessionError("damaged", name) from None
    try:
        data = files.read_regular(directory, name, bound + 1)
    except C.Problem:
        raise SessionError("damaged", name) from None
    if not data or len(data) > bound:
        raise SessionError("damaged", name)
    return data


def write_file(directory: Path, name: str, data: bytes) -> Path:
    bound = _name(name)
    if not isinstance(data, (bytes, bytearray)) or not data or len(data) > bound:
        raise ValueError("data is empty or over the bound of this file")
    try:
        return files.publish_atomic(directory, name, bytes(data))
    except C.Problem:
        raise SessionError("damaged", name) from None
    except OSError:
        raise SessionError("unavailable", name) from None


def remove_file(directory: Path, name: str) -> None:
    _name(name)
    path = directory / name
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return
    if stat.S_ISDIR(mode):
        raise SessionError("damaged", name)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        raise SessionError("unavailable", name) from None


def _json(name: str, data: bytes) -> object:
    def refuse(_constant: str) -> object:
        raise ValueError("non-finite number")
    try:
        return json.loads(data.decode("utf-8"), parse_constant=refuse)
    except (UnicodeError, ValueError, RecursionError):
        raise SessionError("damaged", name) from None


def _dump(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


# ------------------------------------------------------------------- session

_KEYS = frozenset({
    "version", "phase", "child", "created_at", "budget_s", "prune_budget_s",
    "speed_budget_s", "phase_started", "yardstick", "before_commit",
    "before_serial_s", "before_reducible_s", "before_tests", "targets",
    "before_red_runs", "after_runs", "after_reused", "restore_round",
    "compared_commit", "problem", "failed_overflow"})
_KEYS_V2 = _KEYS | {"runner", "prune_restamped"}
_PROBLEMS = (None, "no-line-data")
_PROBLEMS_V2 = _PROBLEMS + ("no-test-data", "red-no-failed-test")


def _bad() -> SessionError:
    return SessionError("damaged", "session.json")


def _num(value: object, *, none: bool = False) -> float | None:
    if value is None and none:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _bad()
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise _bad()
    return number


def _int(value: object, *, top: int = 10**9, none: bool = False) -> int | None:
    if value is None and none:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= top:
        raise _bad()
    return value


def _text(value: object, pattern: re.Pattern | None = None, *, none: bool = False,
          limit: int = _ID_MAX) -> str | None:
    if value is None and none:
        return None
    if not isinstance(value, str) or not 1 <= len(value) <= limit or not value.isprintable():
        raise _bad()
    if pattern is not None and not pattern.fullmatch(value):
        raise _bad()
    return value


def _decode(raw: bytes) -> Session:
    doc = _json("session.json", raw)
    if not isinstance(doc, dict):
        raise _bad()
    version = doc.get("version")
    if version == 1:
        return _decode_fields(doc, version=1, runner="pytest",
                             prune_restamped=False, problems=_PROBLEMS)
    if version == 2:
        return _decode_fields(doc, version=2, runner="pytest",
                             prune_restamped=False, problems=_PROBLEMS_V2)
    raise _bad()


def _decode_fields(doc: dict, *, version: int, runner: str,
                   prune_restamped: bool, problems: tuple) -> Session:
    if set(doc) != (_KEYS if version == 1 else _KEYS_V2):
        raise _bad()
    phase = doc["phase"]
    if phase not in PHASES:
        raise _bad()
    started = doc["phase_started"]
    if not isinstance(started, dict) or not set(started) <= set(PHASES):
        raise _bad()
    started = {k: _num(v) for k, v in started.items()}
    yard = doc["yardstick"]
    if not isinstance(yard, dict) or len(yard) > 32:
        raise _bad()
    for key, value in yard.items():
        _text(key, _PART)
        _text(value, _HEX64)
    raw_targets = doc["targets"]
    if not isinstance(raw_targets, list) or len(raw_targets) > C.OPTIMIZE_TARGET_CAP:
        raise _bad()
    targets = []
    for item in raw_targets:
        if not isinstance(item, dict) or set(item) != {"test_id", "file", "baseline_s"}:
            raise _bad()
        targets.append(Target(_text(item["test_id"]), _text(item["file"]),
                              _num(item["baseline_s"])))
    child = _text(doc["child"], C.NEXT_OPTIMIZE_CHILD_PATTERN, none=True)
    budget, prune, speed = (_int(doc[k], top=86400) for k in
                            ("budget_s", "prune_budget_s", "speed_budget_s"))
    if prune + speed != budget or prune > PRUNE_CAP_S:
        raise _bad()
    if not isinstance(doc["after_reused"], bool) or not isinstance(doc["failed_overflow"], bool):
        raise _bad()
    if doc["problem"] not in problems:
        raise _bad()
    if version == 2:
        if doc["runner"] not in RUNNERS:
            raise _bad()
        if not isinstance(doc["prune_restamped"], bool):
            raise _bad()
        runner = doc["runner"]
        prune_restamped = doc["prune_restamped"]
    return Session(
        version=version, phase=phase, child=child,
        created_at=_num(doc["created_at"]), budget_s=budget, prune_budget_s=prune,
        speed_budget_s=speed, phase_started=started, yardstick=dict(yard),
        before_commit=_text(doc["before_commit"], _COMMIT, none=True),
        before_serial_s=_num(doc["before_serial_s"], none=True),
        before_reducible_s=_num(doc["before_reducible_s"], none=True),
        before_tests=_int(doc["before_tests"], none=True), targets=tuple(targets),
        before_red_runs=_int(doc["before_red_runs"], top=1000),
        after_runs=_int(doc["after_runs"], top=1000), after_reused=doc["after_reused"],
        restore_round=_int(doc["restore_round"], top=1000),
        compared_commit=_text(doc["compared_commit"], _COMMIT, none=True),
        problem=doc["problem"], failed_overflow=doc["failed_overflow"],
        runner=runner, prune_restamped=prune_restamped)


def _encode(session: Session) -> bytes:
    if (session.runner == "pytest" and not session.prune_restamped
            and session.problem in _PROBLEMS):
        doc = {key: getattr(session, key) for key in _KEYS}
        doc["version"] = 1
    else:
        doc = {key: getattr(session, key) for key in _KEYS}
        doc["version"] = 2
        doc["runner"] = session.runner
        doc["prune_restamped"] = session.prune_restamped
    doc["phase_started"] = dict(session.phase_started)
    doc["yardstick"] = dict(session.yardstick)
    doc["targets"] = [{"test_id": t.test_id, "file": t.file, "baseline_s": t.baseline_s}
                      for t in session.targets]
    data = _dump(doc)
    if len(data) > BOUNDS["session.json"]:
        raise ValueError("session is over its bound")
    _decode(data)  # never publish what load would refuse
    return data


def load(directory: Path) -> Session | None:
    raw = read_file(directory, "session.json")
    return None if raw is None else _decode(raw)


def save(directory: Path, session: Session) -> None:
    write_file(directory, "session.json", _encode(session))


def create(directory: Path, *, now: float, budget_h: float,
           yardstick: Mapping[str, str], child: str | None,
           runner: str = "pytest", deps: bool = True) -> Session:
    if runner not in RUNNERS:
        raise ValueError("unknown runner")
    prune, speed = budgets_without_deps(budget_h) if not deps else budgets(budget_h)
    if os.path.lexists(directory / "session.json"):
        raise ValueError("a session file already exists")
    session = Session(
        version=1 if runner == "pytest" else 2, phase="before", child=child,
        created_at=float(now),
        budget_s=prune + speed, prune_budget_s=prune, speed_budget_s=speed,
        phase_started={"before": float(now)}, yardstick=dict(yardstick),
        before_commit=None, before_serial_s=None, before_reducible_s=None,
        before_tests=None, targets=(), before_red_runs=0, after_runs=0,
        after_reused=False, restore_round=0, compared_commit=None, problem=None,
        failed_overflow=False, runner=runner, prune_restamped=False)
    with locked(directory):
        save(directory, session)
    return session


def restamp_prune(directory: Path, *, root_started: float, now: float) -> bool:
    """Move the prune phase start to ``now`` once per root run (spec R14.3).

    True when restamped: the session is in prune, was not restamped before,
    and its prune start is at or after the root run start.
    """
    with locked(directory):
        session = load(directory)
        if session is None or session.phase != "prune" or session.prune_restamped:
            return False
        start = session.phase_started.get("prune")
        if start is None or start < root_started:
            return False
        started = dict(session.phase_started)
        started["prune"] = float(now)
        save(directory, replace(session, phase_started=started, prune_restamped=True))
        return True


def active_phase(domain: C.DomainPaths, checkout: C.CheckoutIdentity) -> str | None:
    """The stored phase; None for no session or any error. Creates nothing."""
    try:
        path = directory(domain, checkout, create=False)
        if path is None:
            return None
        session = load(path)
        return None if session is None else session.phase
    except Exception:
        return None


def advance(session: Session, phase: str, *, now: float) -> Session:
    if phase not in PHASES or PHASES.index(phase) <= PHASES.index(session.phase):
        raise ValueError("a session only moves forward")
    started = dict(session.phase_started)
    started[phase] = float(now)
    return replace(session, phase=phase, phase_started=started)


def seconds_left(session: Session, *, now: float) -> float | None:
    budget = {"prune": session.prune_budget_s, "speed": session.speed_budget_s}.get(session.phase)
    start = session.phase_started.get(session.phase)
    if budget is None or start is None:
        return None
    return start + budget - float(now)


# -------------------------------------------------------- failed ids, timings

def _id_list(name: str, data: bytes | None, key: str) -> list:
    if data is None:
        return []
    doc = _json(name, data)
    if not isinstance(doc, dict) or set(doc) != {"version", key} or doc["version"] != 1:
        raise SessionError("damaged", name)
    return doc[key]


def read_failed(directory: Path) -> frozenset[str]:
    ids = _id_list("failed.json", read_file(directory, "failed.json"), "ids")
    if (not isinstance(ids, list) or len(ids) > FAILED_CAP
            or any(not isinstance(i, str) or not 0 < len(i) <= _ID_MAX for i in ids)):
        raise SessionError("damaged", "failed.json")
    return frozenset(ids)


def append_failed(directory: Path, ids: Iterable[str]) -> bool:
    """Merge ids; True when the cap (or the file bound) dropped some."""
    with locked(directory):
        merged = set(read_failed(directory))
        size = sum(len(i) + 4 for i in merged) + 64
        hit = False
        for item in ids:
            if not isinstance(item, str) or not 0 < len(item) <= _ID_MAX or item in merged:
                continue
            if len(merged) >= FAILED_CAP or size + len(item) + 4 > BOUNDS["failed.json"]:
                hit = True
                continue
            merged.add(item)
            size += len(item) + 4
        write_file(directory, "failed.json",
                   _dump({"version": 1, "ids": sorted(merged)}))
        return hit


def read_timings(directory: Path) -> dict[str, float]:
    raw = _id_list("timings.json", read_file(directory, "timings.json"), "timings")
    if raw == []:
        return {}
    if not isinstance(raw, dict):
        raise SessionError("damaged", "timings.json")
    out = {}
    for key, value in raw.items():
        if (not 0 < len(key) <= _ID_MAX or isinstance(value, bool)
                or not isinstance(value, (int, float)) or not math.isfinite(value)
                or value < 0):
            raise SessionError("damaged", "timings.json")
        out[key] = float(value)
    return out


def record_timings(directory: Path, timings: Mapping[str, float], *,
                   digests: Mapping[str, str | None] | None = None) -> None:
    """Merge; the newest value wins; the oldest entries give way to the bound.

    ``digests`` ties each time to the bytes of its file (``record_measured``)."""
    fresh = {}
    for key, value in timings.items():
        if (not isinstance(key, str) or not 0 < len(key) <= _ID_MAX
                or isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            raise ValueError("timings need test ids and finite non-negative seconds")
        fresh[key] = float(value)
    with locked(directory):
        merged = read_timings(directory)
        for key, value in fresh.items():
            merged.pop(key, None)
            merged[key] = value
        data = _dump({"version": 1, "timings": merged})
        while len(data) > BOUNDS["timings.json"] and merged:
            for key in list(merged)[:max(1, len(merged) // 10)]:
                del merged[key]
            data = _dump({"version": 1, "timings": merged})
        write_file(directory, "timings.json", data)
        if digests is not None:
            _record_measured_locked(directory, digests)


# --------------------------------------------------------------- references

@dataclass(frozen=True, slots=True)
class Reference:
    """First and latest measurement of one target (spec R11.1)."""
    reference_s: float
    reference_run: int
    now_s: float
    now_run: int


def _references_doc(directory: Path) -> tuple[int, dict[str, list]]:
    """``(runs, targets)``; ``({}, ...)`` when absent; damaged on bad file."""
    raw = read_file(directory, "references.json")
    if raw is None:
        return 0, {}
    doc = _json("references.json", raw)
    if (not isinstance(doc, dict) or set(doc) != {"version", "runs", "targets"}
            or doc["version"] != 1):
        raise SessionError("damaged", "references.json")
    runs = doc["runs"]
    targets = doc["targets"]
    if (isinstance(runs, bool) or not isinstance(runs, int) or runs < 0
            or not isinstance(targets, dict)):
        raise SessionError("damaged", "references.json")
    for key, value in targets.items():
        if (not isinstance(key, str) or not 0 < len(key) <= _ID_MAX
                or not isinstance(value, list) or len(value) != 4):
            raise SessionError("damaged", "references.json")
        ref_s, ref_run, now_s, now_run = value
        for number in (ref_s, now_s):
            if (isinstance(number, bool) or not isinstance(number, (int, float))
                    or not math.isfinite(number) or number < 0):
                raise SessionError("damaged", "references.json")
        for count in (ref_run, now_run):
            if isinstance(count, bool) or not isinstance(count, int) or count < 1:
                raise SessionError("damaged", "references.json")
    return runs, dict(targets)


def read_references(directory: Path) -> dict[str, Reference]:
    """First and latest measurement per target; ``{}`` when absent."""
    _, targets = _references_doc(directory)
    return {key: Reference(reference_s=float(value[0]), reference_run=value[1],
                           now_s=float(value[2]), now_run=value[3])
            for key, value in targets.items()}


def record_references(directory: Path, seconds: Mapping[str, float], *,
                      digests: Mapping[str, str | None] | None = None) -> None:
    """Count one more run; a new id keeps this run as its reference (R11.1).

    ``digests`` ties each latest time to the bytes of its file (``record_measured``)."""
    fresh: dict[str, float] = {}
    for key, value in seconds.items():
        if (not isinstance(key, str) or not 0 < len(key) <= _ID_MAX
                or isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            raise ValueError("references need test ids and finite non-negative seconds")
        fresh[key] = float(value)
    with locked(directory):
        runs, targets = _references_doc(directory)
        runs += 1
        for key, value in fresh.items():
            if key in targets:
                targets[key] = [targets[key][0], targets[key][1], value, runs]
            else:
                targets[key] = [value, runs, value, runs]
        data = _dump({"version": 1, "runs": runs, "targets": targets})
        if len(data) > BOUNDS["references.json"]:
            raise ValueError("references are over their bound")
        write_file(directory, "references.json", data)
        if digests is not None:
            _record_measured_locked(directory, digests)


# ------------------------------------------------------- measured file bytes

FILE_DIGEST_MAX_BYTES = 16 * _MIB


def file_digest(path: Path) -> str | None:
    """sha256 hex of a regular file's bytes; None when it is missing, not a
    regular file, unreadable or over 16 MiB."""
    try:
        # O_NONBLOCK: a FIFO at the path must not hang the status line.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(FILE_DIGEST_MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(data) > FILE_DIGEST_MAX_BYTES:
        return None
    return hashlib.sha256(data).hexdigest()


def read_measured(directory: Path) -> dict[str, str]:
    """Target id -> digest of its file when its latest time was measured.

    A time whose file has other bytes now is stale (0.12.2: a reverted speed
    commit kept its "faster" state). Absent file (sessions from 0.12.1): {}."""
    raw = _id_list("measured.json", read_file(directory, "measured.json"), "digests")
    if raw == []:
        return {}
    if not isinstance(raw, dict):
        raise SessionError("damaged", "measured.json")
    for key, value in raw.items():
        if (not 0 < len(key) <= _ID_MAX or not isinstance(value, str)
                or not _HEX64.fullmatch(value)):
            raise SessionError("damaged", "measured.json")
    return dict(raw)


def _record_measured_locked(directory: Path, digests: Mapping[str, str | None]) -> None:
    merged = read_measured(directory)
    for key, value in digests.items():
        if not isinstance(key, str) or not 0 < len(key) <= _ID_MAX:
            raise ValueError("measured digests need test ids")
        merged.pop(key, None)
        if isinstance(value, str) and _HEX64.fullmatch(value):
            merged[key] = value
    data = _dump({"version": 1, "digests": merged})
    while len(data) > BOUNDS["measured.json"] and merged:
        for key in list(merged)[:max(1, len(merged) // 10)]:
            del merged[key]
        data = _dump({"version": 1, "digests": merged})
    write_file(directory, "measured.json", data)


def measured_is_stale(measured: Mapping[str, str], test_id: str, path: Path) -> bool:
    """True when ``test_id``'s latest time was measured on other file bytes."""
    recorded = measured.get(test_id)
    return recorded is not None and file_digest(path) != recorded


# ------------------------------------------------------------------ the mark

def read_mark(directory: Path | None) -> float | None:
    if directory is None:
        return None
    raw = read_file(directory, "mark.json")
    if raw is None:
        return None
    doc = _json("mark.json", raw)
    if not isinstance(doc, dict) or set(doc) != {"version", "reducible_s"} or doc["version"] != 1:
        raise SessionError("damaged", "mark.json")
    value = doc["reducible_s"]
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value < 0):
        raise SessionError("damaged", "mark.json")
    return float(value)


def write_mark(directory: Path, value: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or value < 0:
        raise ValueError("mark must be a finite non-negative number")
    write_file(directory, "mark.json", _dump({"version": 1, "reducible_s": float(value)}))


# ------------------------------------------------------ raw reports, finishing

def new_raw_report(directory: Path) -> Path:
    return directory / f"cov-{secrets.token_hex(16)}.json"


def new_times_report(directory: Path) -> Path:
    """A fresh per-test report path (vitest); the file is not created."""
    return directory / f"times-{secrets.token_hex(16)}.json"


def new_coverage_dir(directory: Path) -> Path:
    """Create an empty ``vcov-<32 hex>`` directory (vitest), mode 0700."""
    path = directory / f"vcov-{secrets.token_hex(16)}"
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        raise ValueError("a coverage directory already exists") from None
    except OSError:
        raise SessionError("unavailable", path.name) from None
    try:
        os.chmod(path, 0o700)
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            raise SessionError("damaged", path.name)
    except OSError:
        raise SessionError("unavailable", path.name) from None
    return path


def new_jest_coverage_dir(directory: Path) -> Path:
    """Create an empty ``jcov-<32 hex>`` directory (jest), mode 0700."""
    path = directory / f"jcov-{secrets.token_hex(16)}"
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        raise ValueError("a coverage directory already exists") from None
    except OSError:
        raise SessionError("unavailable", path.name) from None
    try:
        os.chmod(path, 0o700)
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            raise SessionError("damaged", path.name)
    except OSError:
        raise SessionError("unavailable", path.name) from None
    return path


def remove_coverage_dir(directory: Path, path: Path) -> None:
    """Remove a ``vcov-<32 hex>`` or ``jcov-<32 hex>`` directory below ``directory``.

    Entries go one by one (unlink/rmdir on lstat results, never through a
    link). Anything else — a foreign name, a link, a missing path — is left
    alone. Never raises.
    """
    try:
        if (path.parent != directory
                or not (_VCOV.fullmatch(path.name)
                        or _JCOV.fullmatch(path.name))):
            return
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            return
        _empty_tree(path, depth=_VCOV_MAX_DEPTH)
        os.rmdir(path)
    except (OSError, ValueError):
        return


#: Vitest leaves ``<vcov>/.tmp/coverage-*.json`` behind when a run is killed;
#: a few levels cover every layout a provider writes.
_VCOV_MAX_DEPTH = 4


def _empty_tree(path: Path, *, depth: int) -> None:
    """Unlink files and links, and empty then remove real subdirectories, up
    to ``depth`` levels below ``path``. A link is removed as a link, never
    followed."""
    with os.scandir(path) as handle:
        entries = list(handle)
    for entry in entries:
        try:
            mode = entry.stat(follow_symlinks=False).st_mode
        except OSError:
            continue
        try:
            if stat.S_ISDIR(mode):
                if depth > 1:
                    _empty_tree(Path(entry.path), depth=depth - 1)
                os.rmdir(entry.path)
            else:
                os.unlink(entry.path)
        except OSError:
            continue


def sweep_raw_reports(directory: Path) -> None:
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return
    for entry in entries:
        try:
            if ((_RAW.fullmatch(entry.name) or _TIMES.fullmatch(entry.name))
                    and entry.is_file(follow_symlinks=False)):
                os.unlink(entry.path)
            elif _VCOV.fullmatch(entry.name) or _JCOV.fullmatch(entry.name):
                remove_coverage_dir(directory, Path(entry.path))
        except OSError:
            continue


def finish(directory: Path, session: Session | None, *, outcome: str,
           summary: Mapping[str, object], now: float) -> None:
    """Write ``last.json``, drop every other session file, ``session.json`` last."""
    if outcome not in OUTCOMES:
        raise ValueError("unknown outcome")
    doc = {"version": 1, "outcome": outcome, "finished_at": float(now),
           "phase": None if session is None else session.phase,
           "before_commit": None if session is None else session.before_commit,
           "summary": dict(summary)}
    try:
        data = _dump(doc)
    except (TypeError, ValueError):
        raise ValueError("summary must be plain JSON") from None
    if len(data) > BOUNDS["last.json"]:
        raise ValueError("summary is over its bound")
    with locked(directory):
        write_file(directory, "last.json", data)
        for name in BOUNDS:
            if name not in _KEPT and name != "session.json":
                remove_file(directory, name)
        sweep_raw_reports(directory)
        remove_file(directory, "session.json")


def read_last(directory: Path) -> dict | None:
    raw = read_file(directory, "last.json")
    if raw is None:
        return None
    doc = _json("last.json", raw)
    if (not isinstance(doc, dict) or doc.get("version") != 1
            or doc.get("outcome") not in OUTCOMES
            or not isinstance(doc.get("summary"), dict)):
        raise SessionError("damaged", "last.json")
    return doc


# ------------------------------------------------------------------ yardstick

def _digest(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def digest(value: object) -> str:
    """The public form of ``_digest``: sha256 hex of the canonical json."""
    return _digest(value)


def yardstick_parts(*, launcher, args, full_args, coverage_args, test_roots,
                    files: Mapping[str, bytes]) -> dict[str, str]:
    parts = {"launcher": _digest(launcher), "args": _digest(args),
             "full_args": _digest(full_args), "coverage_args": _digest(coverage_args),
             "test_roots": _digest(test_roots)}
    for name in _YARDSTICK_FILES:
        if name in files:
            parts[name] = hashlib.sha256(bytes(files[name])).hexdigest()
    return parts


def yardstick_changes(stored: Mapping[str, str], current: Mapping[str, str]) -> tuple[str, ...]:
    return tuple(sorted(name for name in set(stored) | set(current)
                        if stored.get(name) != current.get(name)))


def declares_json_report(text: str) -> bool:
    return bool(_JSON_REPORT.search(text))
