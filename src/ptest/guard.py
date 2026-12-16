"""Own one admitted process group, reap it, and hand off provisional facts.

Only the live session leader signals its group. DRAINING is not quiescence:
the caller must reap this guard and independently prove group/escape absence.
"""
from __future__ import annotations

import errno
import os
import select
import secrets
import signal
import stat
import struct
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import psutil

from . import contracts as _contracts
from . import leases, platform, scheduler, stall
from .contracts import (
    CANCEL_GRACE_S, CONTROL_FRAME_MAX_BYTES, MANIFEST_MAX_BYTES,
    DEFAULT_COMPOUND_TIMEOUT_S,
    GUARD_PROTOCOL_VERSION,
    MAX_COMPOUND_TIMEOUT_S, MAX_DYNAMIC_COMPOUND_TIMEOUT_S, ControlFrame, LaunchManifest, Problem,
    decode_control_frame, decode_launch_manifest, encode_control_frame,
)

_FRAME_DEADLINE_S = 2.0
_POLL_S = 0.05
_MAX_GROUP_SCAN = 8192
_EXIT_PROTOCOL = 70
_EXIT_REGISTRATION = 75
# Marker stat and group-CPU sample cadence, and the bounded SIGWINCH-to-
# dump wait. Both are read at call time (never bound as default arguments)
# so tests can pin them.
_STALL_POLL_S = 1.0
_DUMP_WAIT_S = _contracts.STALL_DUMP_WAIT_S


def _problem(code: str, message: str) -> Problem:
    return Problem(code=code, message=message, phase="guard", retryable=False)


def _problem_payload(problem: Problem) -> dict:
    return {"code": problem.code, "message": problem.message,
            "phase": problem.phase, "retryable": problem.retryable}


def _compound_limit_s(manifest: LaunchManifest) -> float:
    """Effective compound deadline in seconds for one launch manifest."""
    return min(manifest.compound_timeout_s or DEFAULT_COMPOUND_TIMEOUT_S,
               MAX_COMPOUND_TIMEOUT_S)


def _compound_timeout_message(manifest: LaunchManifest) -> str:
    """Compound-scope expiry text: the limit, its source, and the next step.

    Only a dynamic limit below the dynamic ceiling grows from this run's
    history, so only then is an unchanged rerun worth its cost; a config,
    CLI or ceiling limit would expire again, so the reader reports it.
    """
    source = manifest.compound_timeout_source
    named = f" ({source})" if source is not None else ""
    limit = _compound_limit_s(manifest)
    adaptive = (source in (None, "history", "estimate", "default")
                and limit < MAX_DYNAMIC_COMPOUND_TIMEOUT_S)
    step = ("rerun once unchanged (history raises the next limit)" if adaptive
            else "this limit is fixed, so a rerun would expire again: report it")
    return (f"compound execution deadline expired after {limit:.0f}s{named}; "
            f"{step}; a lasting limit is [runner] timeout / full_timeout in .ptest.toml")


@dataclass
class _State:
    cancel_signal: int | None = None
    problem: Problem | None = None
    spawn_closed: bool = False
    child: subprocess.Popen | None = None
    grace_deadline: float | None = None
    spawned: bool = False
    dump_requested: bool = False
    external_cancel: bool = False
    # Exclusive manifests only: live descendants outside the guard's group,
    # keyed by pid, as psutil handles that pin each process's create time.
    # None for every other run, whose cancel signals the guard's group alone.
    others: dict | None = None

    def cancel(self, signum: int) -> None:
        # First cancellation wins, including signals reflected by our killpg.
        # Any outside cancel (signal handler, control frame) marks the run
        # as externally cancelled: no dump signal and no added dump wait.
        if self.cancel_signal is None:
            self.cancel_signal = signum
        self.spawn_closed = True
        self.external_cancel = True

    def fail(self, problem: Problem, *, dump: bool = False) -> None:
        # First problem wins. A dump is requested only when this call
        # records the first problem while no cancellation was pending;
        # closing the spawn here never marks an external cancellation.
        if self.problem is None:
            self.problem = problem
            if dump and self.cancel_signal is None:
                self.dump_requested = True
        if self.cancel_signal is None:
            self.cancel_signal = signal.SIGTERM
        self.spawn_closed = True


class _StartupCancelled(Exception):
    pass


def _read_exact(fd: int, amount: int, deadline: float, state: _State) -> bytes:
    chunks = bytearray()
    while len(chunks) < amount:
        if state.cancel_signal is not None:
            raise _StartupCancelled
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _problem("protocol-mismatch", "private frame receive timed out")
        ready, _, _ = select.select([fd], [], [], min(remaining, _POLL_S))
        if not ready:
            continue
        piece = os.read(fd, amount - len(chunks))
        if not piece:
            raise _problem("protocol-mismatch", "private frame was truncated")
        chunks.extend(piece)
    return bytes(chunks)


def _read_manifest(fd: int, state: _State) -> LaunchManifest:
    deadline = time.monotonic() + _FRAME_DEADLINE_S
    prefix = _read_exact(fd, 4, deadline, state)
    (length,) = struct.unpack(">I", prefix)
    if length > MANIFEST_MAX_BYTES:
        raise _problem("protocol-mismatch", "launch manifest declares oversize length")
    manifest = decode_launch_manifest(prefix + _read_exact(fd, length, deadline, state))
    # The manifest pipe contains exactly one frame, unlike the control stream.
    # Require its terminating EOF within the same frame deadline.
    while True:
        if state.cancel_signal is not None:
            raise _StartupCancelled
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _problem("protocol-mismatch", "manifest pipe did not close")
        if select.select([fd], [], [], min(remaining, _POLL_S))[0]:
            if os.read(fd, 1):
                raise _problem("protocol-mismatch", "manifest pipe has trailing data")
            return manifest


def _send(fd: int, frame: ControlFrame) -> None:
    raw = encode_control_frame(frame)
    offset = 0
    deadline = time.monotonic() + _FRAME_DEADLINE_S
    while offset < len(raw):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([], [fd], [], max(0, remaining))[1]:
            raise _problem("control-unavailable", "private control send timed out")
        try:
            sent = os.write(fd, raw[offset:])
        except BlockingIOError:
            continue
        if sent <= 0:
            raise _problem("control-unavailable", "private control send made no progress")
        offset += sent


def _emit(fd: int, manifest: LaunchManifest, kind: str, payload: dict) -> None:
    _send(fd, ControlFrame(protocol=GUARD_PROTOCOL_VERSION,
                           run_id=manifest.grant.run_id,
                           nonce=manifest.grant.nonce, kind=kind, payload=payload))


class _Control:
    """Incremental bounded frames; EOF removes the fd from all future polls."""

    def __init__(self, fd: int, manifest: LaunchManifest, state: _State):
        self.fd, self.manifest, self.state = fd, manifest, state
        self.read_open = self.write_open = True
        self.pending = bytearray()
        self.deadline: float | None = None
        self.expected_decision: tuple[str, int, str] | None = None
        self.decision: ControlFrame | None = None

    def disconnected(self) -> None:
        self.read_open = self.write_open = False
        self.state.spawn_closed = True
        self.pending.clear()
        self.deadline = None

    def emit(self, kind: str, payload: dict) -> None:
        if not self.write_open:
            return
        try:
            _emit(self.fd, self.manifest, kind, payload)
        except OSError as exc:
            self.disconnected()
            if exc.errno not in (errno.EPIPE, errno.ECONNRESET):
                self.state.fail(_problem("control-unavailable", "private control send failed"))
        except Problem as exc:
            self.disconnected()
            self.state.fail(exc)

    def _parse(self) -> None:
        if len(self.pending) < 4:
            return
        (length,) = struct.unpack(">I", self.pending[:4])
        if length > CONTROL_FRAME_MAX_BYTES:
            raise _problem("protocol-mismatch", "private control declares oversize length")
        if len(self.pending) < 4 + length:
            return
        frame = decode_control_frame(bytes(self.pending), expected_nonce=self.manifest.grant.nonce)
        if frame.run_id != self.manifest.grant.run_id or frame.kind not in {
                "cancel", "parent-closing", "attempt-decision"}:
            raise _problem("protocol-mismatch", "private control is not for this guard")
        self.pending.clear()
        self.deadline = None
        if frame.kind == "attempt-decision":
            expected = self.expected_decision
            actual = (frame.payload["attempt_id"], frame.payload["generation"],
                      frame.payload["gate_token"])
            if expected is None or actual != expected:
                raise _problem(
                    "protocol-mismatch",
                    "attempt decision does not match the active one-use gate")
            self.expected_decision = None
            self.decision = frame
        elif frame.kind == "cancel":
            self.state.cancel(frame.payload["signal"])
        else:
            self.read_open = False
            self.state.spawn_closed = True

    def poll(self, timeout: float = 0) -> None:
        if not self.read_open:
            if timeout:
                select.select([], [], [], timeout)
            return
        try:
            if self.deadline is not None:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise _problem("protocol-mismatch", "private control receive timed out")
                timeout = min(timeout, remaining)
            if not select.select([self.fd], [], [], timeout)[0]:
                return
            # Read exactly one frame at a time. A bounded batch consumes queued
            # controls before launch without letting a flood starve deadlines.
            for _ in range(16):
                size = (4 - len(self.pending)) if len(self.pending) < 4 else (
                    4 + struct.unpack(">I", self.pending[:4])[0] - len(self.pending))
                piece = os.read(self.fd, size)
                if not piece:
                    if self.pending:
                        raise _problem("protocol-mismatch", "private control was truncated")
                    self.disconnected()
                    return
                if not self.pending:
                    self.deadline = time.monotonic() + _FRAME_DEADLINE_S
                self.pending.extend(piece)
                self._parse()
                if not self.read_open:
                    return
        except BlockingIOError:
            return
        except OSError as exc:
            # Closing a stream with unread guard notifications may produce a
            # reset instead of EOF. Both mean the controller disappeared.
            if exc.errno == errno.ECONNRESET and not self.pending:
                self.disconnected()
                return
            self.pending.clear()
            self.read_open = False
            self.state.fail(_problem("protocol-mismatch", "private control read failed"))
        except (Problem, ValueError, TypeError):
            self.pending.clear()
            self.read_open = False
            self.state.fail(_problem("protocol-mismatch", "invalid private control frame"))

    def await_attempt_decision(
            self, *, attempt_id: str, previous_attempt_id: str | None,
            compound_deadline: float) -> bool:
        now = time.monotonic()
        deadline = min(
            now + self.manifest.attempt_decision_timeout_s, compound_deadline)
        if deadline <= now:
            self.state.fail(_problem(
                "execution-timeout", _compound_timeout_message(self.manifest)))
            return False
        gate_token = secrets.token_hex(16)
        generation = self.manifest.grant.generation
        self.expected_decision = (attempt_id, generation, gate_token)
        self.decision = None
        self.emit("attempt-ready", {
            "attempt_id": attempt_id,
            "previous_attempt_id": previous_attempt_id,
            "generation": generation,
            "gate_token": gate_token,
            "deadline_monotonic": deadline,
        })
        while (self.decision is None and not self.state.spawn_closed
               and self.state.cancel_signal is None):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.expected_decision = None
                self.state.fail(_problem(
                    "attempt-decision-timeout",
                    "attempt decision watchdog expired"))
                return False
            self.poll(min(_POLL_S, remaining))
        if self.decision is None:
            self.expected_decision = None
            return False
        decision = self.decision
        self.decision = None
        if decision.payload["action"] == "stop":
            self.state.spawn_closed = True
            return False
        return True


def _signal_group(identity, signum: int) -> None:
    if (identity.pid != os.getpid() or identity.pgid != identity.pid
            or os.getpgrp() != identity.pid or os.getsid(0) != identity.pid):
        raise _problem("ownership-uncertain", "guard no longer anchors its own group")
    os.killpg(identity.pgid, signum)


class _ScanTruncated(Exception):
    """The process table exceeded the per-pass observation count bound."""


def _scan_group_once(identity) -> bool | None:
    """One bounded process-table pass: True/False, or None when incomplete.

    True is positive evidence (a live same-group member was observed) and
    False requires a complete scan with no live member. None proves
    nothing: the scan exhausted its time budget or the table was
    momentarily unobservable (both worth retrying). A table that exceeds
    the count bound raises _ScanTruncated instead: truncation is
    deterministic, so retrying the same bound cannot complete it.
    """
    deadline = time.monotonic() + _POLL_S
    try:
        for count, proc in enumerate(psutil.process_iter()):
            if count >= _MAX_GROUP_SCAN:
                raise _ScanTruncated
            if time.monotonic() >= deadline:
                return None
            # macOS lists PID 0; getpgid(0) is the caller's own group.
            if proc.pid == identity.pid or proc.pid <= 0:
                continue
            try:
                if os.getpgid(proc.pid) == identity.pgid and proc.status() != psutil.STATUS_ZOMBIE:
                    return True
            except (ProcessLookupError, psutil.NoSuchProcess):
                continue
            except (OSError, psutil.Error):
                return None
    except (OSError, psutil.Error):
        return None
    return False


# An incomplete scan proves nothing, but a transient scheduling stall under
# a parallel suite can exhaust the per-pass time budget while the group is
# already quiescent. Retry time/blind incompleteness until one complete
# pass decides, or a generous deadline expires, so load spikes cannot flip
# run verdicts. Count truncation fails closed immediately: the bound is
# identical on every pass, so retrying cannot complete it. Fail-closed is
# preserved throughout: False still requires one complete scan with no
# live member, an observed member still reports True on the first pass,
# and a retryable-incomplete streak still reports True at the deadline.
_GROUP_SCAN_DEADLINE_S = 10.0
_GROUP_SCAN_RETRY_S = 0.005
# The reap path is already bounded by the cancel grace deadline and
# post-reap ESRCH probes, and cancel latency is itself budgeted by callers:
# scans there stay fast. Patience lives only at the spawn gate, where a
# slow verdict merely delays the next spawn.
_REAP_SCAN_DEADLINE_S = 0.5
# After a cancel has reaped the group, the predecessor check still decides
# the run's verdict: exiting descendants can read as indeterminate for more
# than one pass under load, and a hasty refusal turns a healthy Ctrl-C into
# exit 70. It gets more than the reap scan but stays well inside the cancel
# latency budget (no further spawn follows a cancel).
_CANCEL_QUIESCENCE_DEADLINE_S = 1.5


def _sleep(delay: float) -> None:
    """Wait without the time module.

    The test driver replaces guard.time with a monotonic-only fake clock to
    simulate slow phases; only time.monotonic may be used here. select is
    never patched and waits identically.
    """
    select.select([], [], [], delay)


def _group_needs_cleanup(identity, deadline_s: float | None = None) -> bool:
    """Bounded observation for cancellation effort, NEVER an absence proof.

    Only a caller's post-reap ESRCH probe can prove group absence. A racing fork
    or inaccessible snapshot retains that obligation even after this says no.
    A None budget resolves the module deadline at call time (never as a
    default argument) so tests can pin it without touching callers.
    """
    if deadline_s is None:
        deadline_s = _GROUP_SCAN_DEADLINE_S
    deadline = time.monotonic() + deadline_s
    while True:
        try:
            verdict = _scan_group_once(identity)
        except _ScanTruncated:
            return True
        if verdict is False:
            return False
        if verdict is True:
            return True
        if time.monotonic() >= deadline:
            return True
        _sleep(_GROUP_SCAN_RETRY_S)


def _track_others(identity, others: dict) -> list:
    """Add live descendants outside the guard's group; return the new ones.

    Walks the guard's tree and, below it, every process already tracked: a
    step whose parent died has left the guard's tree, but its own children
    are still its children. Best effort and bounded; the scheduler's own
    walk stays the arbiter of what escaped. The pgid read only classifies:
    every signal goes through the psutil handle, which re-checks the
    process's create time, never through a raw pid that may be recycled.
    """
    found = []
    roots = [None, *others.values()]
    for root in roots:
        try:
            if root is None:
                root = psutil.Process(identity.pid)
            children = root.children(recursive=True)
        except (OSError, psutil.Error):
            continue
        for proc in children:
            if proc.pid in others or len(others) >= _MAX_GROUP_SCAN:
                continue
            try:
                if os.getpgid(proc.pid) == identity.pgid:
                    continue
            except OSError:
                continue
            others[proc.pid] = proc
            found.append(proc)
    return found


def _signal_others(procs, signum: int) -> None:
    for proc in procs:
        try:
            # is_running() re-checks the create time; send_signal then
            # refuses a pid it has seen reused.
            if proc.is_running():
                proc.send_signal(signum)
        except (OSError, psutil.Error):
            continue


def _others_alive(others: dict) -> bool:
    for pid, proc in list(others.items()):
        try:
            if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            pass
        except (OSError, psutil.Error):
            return True  # unobservable: keep waiting, then KILL at the grace
        del others[pid]
    return False


def _kill_others(state: _State, identity) -> None:
    """SIGKILL the tracked other-group descendants (exclusive only)."""
    if state.others is not None:
        _track_others(identity, state.others)
        _signal_others(list(state.others.values()), signal.SIGKILL)


def _cancel_and_reap(state: _State, control: _Control, identity) -> None:
    signum = state.cancel_signal or signal.SIGTERM
    if state.grace_deadline is None:
        state.grace_deadline = time.monotonic() + CANCEL_GRACE_S
        if state.others is not None:
            # Walk before the group signal: a step runner that dies on it
            # takes its steps' sessions out of the guard's tree.
            _track_others(identity, state.others)
        _signal_group(identity, signum)
        if state.others is not None:
            _signal_others(list(state.others.values()), signum)
    while True:
        if state.others is not None:
            # A step started after the first walk gets the same signal.
            _signal_others(_track_others(identity, state.others), signum)
        child_done = state.child is None or state.child.poll() is not None
        if (child_done
                and not (state.others is not None
                         and _others_alive(state.others))
                and not _group_needs_cleanup(
                    identity, deadline_s=_REAP_SCAN_DEADLINE_S)):
            return
        remaining = state.grace_deadline - time.monotonic()
        if remaining <= 0:
            _kill_others(state, identity)
            _signal_group(identity, signal.SIGKILL)
            # Successful killpg includes us: there can be no later handoff.
            os._exit(_EXIT_PROTOCOL)
        control.poll(min(_POLL_S, remaining))


def _ready(control: _Control, state: _State, deadline: float) -> bool:
    control.poll()
    while control.pending and not state.spawn_closed:
        control.poll(_POLL_S)
    if time.monotonic() >= deadline and not state.spawn_closed:
        state.fail(_problem("execution-timeout",
                            _compound_timeout_message(control.manifest)))
    return not state.spawn_closed


def _runner_facts(control: _Control, prepared, attempt_id: str, phase: str,
                  result: int | None, problem: Problem | None) -> None:
    control.emit("runner-facts", {
        "attempt_id": attempt_id, "phase": phase, "raw_exit_code": result,
        "report_name": None if prepared.report_path is None else prepared.report_path.name,
        "problem": None if problem is None else _problem_payload(problem),
    })


# A contended read-only reconcile (parent write transactions hold the
# coordinator lock) is transient pressure, not ancestry evidence. Retry it
# with backoff; scheduler.reconcile already retries internally, so this
# outer budget only covers sustained lockouts. Any non-transient verdict
# still propagates on the first pass.
_RECONCILE_RETRY_DEADLINE_S = 30.0
_RECONCILE_RETRY_BASE_S = 0.005
_RECONCILE_RETRY_MAX_S = 0.5


def _reconcile_for_spawn(domain, deadline=None):
    # Retry budgets compose, never stack: a caller with its own (shorter)
    # deadline passes it in, so one spawn decision cannot burn the scan
    # budget, then the reconcile budget, then the view budget end to end.
    # A single scheduler.reconcile call may still overrun via its own inner
    # transient retry, which returns readable data rather than spinning.
    own = time.monotonic() + _RECONCILE_RETRY_DEADLINE_S
    deadline = own if deadline is None else min(deadline, own)
    delay = _RECONCILE_RETRY_BASE_S
    while True:
        try:
            return scheduler.reconcile(domain)
        except Problem as exc:
            if not scheduler.is_transient_contention(exc):
                raise
            if time.monotonic() >= deadline:
                raise
            _sleep(delay)
            delay = min(_RECONCILE_RETRY_MAX_S, delay * 2)


# A non-RUNNING lease view while this guard is alive is almost always a
# transient observation (an exiting descendant caught mid-reap reads as
# escaped-or-indeterminate for one pass). Genuine escapes and detachments
# persist across passes because the guard never leaves its group, so
# re-viewing for a bounded time cannot launder a real violation: it still
# fails closed once the budget expires.
_LEASE_VIEW_RETRY_DEADLINE_S = 10.0
_LEASE_VIEW_RETRY_S = 0.2


def _running_lease(domain, run_id, deadline_s: float | None = None):
    """Return the live RUNNING view, tolerating transient observations.

    Views are recomputed from current kernel state on every pass
    (reconcile persists nothing), so only a stable non-RUNNING verdict
    survives to the deadline. A None budget resolves the module deadline
    at call time (never as a default argument) so tests can pin it.
    """
    if deadline_s is None:
        deadline_s = _LEASE_VIEW_RETRY_DEADLINE_S
    deadline = time.monotonic() + deadline_s
    while True:
        leases = _reconcile_for_spawn(domain, deadline)
        lease = next(
            (item for item in leases if item.run_id == run_id),
            None,
        )
        if lease is not None and lease.state is scheduler.LeaseState.RUNNING:
            return lease
        if time.monotonic() >= deadline:
            return lease
        _sleep(_LEASE_VIEW_RETRY_S)


def _predecessor_quiescent(
        manifest: LaunchManifest, identity, state: _State) -> bool:
    """Require bounded process and scheduler evidence before another spawn."""
    # A pending cancel owns the timeline now: stay fast so the kill path
    # keeps its own budget. Otherwise be patient: a slow verdict here only
    # delays the next spawn, while a hasty one fails a healthy run.
    cancelling = state.cancel_signal is not None
    scan_budget = (_CANCEL_QUIESCENCE_DEADLINE_S if cancelling
                   else _GROUP_SCAN_DEADLINE_S)
    view_budget = (_CANCEL_QUIESCENCE_DEADLINE_S if cancelling
                   else _LEASE_VIEW_RETRY_DEADLINE_S)
    if _group_needs_cleanup(identity, deadline_s=scan_budget):
        state.fail(_problem(
            "ownership-uncertain",
            "a prior phase still has live or unobservable descendants"))
        return False
    lease = _running_lease(manifest.domain, manifest.grant.run_id,
                           deadline_s=view_budget)
    if lease is None or lease.state is not scheduler.LeaseState.RUNNING:
        state.fail(_problem(
            "ownership-uncertain",
            "scheduler ancestry is not safe for a subsequent spawn"))
        return False
    return True


def _stall_marker_path(report_path: Path) -> Path:
    """The post-test arm marker bound to one attempt's report path."""
    return _contracts.stall_marker_path(report_path)


def _marker_armed(marker: Path) -> bool:
    """True only for a user-owned regular file: never a symlink, FIFO or dir."""
    try:
        stamp = os.lstat(marker)
    except OSError:
        return False
    return stat.S_ISREG(stamp.st_mode) and stamp.st_uid == os.getuid()


def _stall_timeout_s(manifest: LaunchManifest) -> float | None:
    """The stall window in seconds, or None when stall detection is off."""
    value = manifest.stall_timeout_s
    if value is None or value <= 0:
        return None
    return float(value)


class _StallWatcher:
    """Arm on the bridge marker, then feed group CPU into an IdleWindow.

    Detection runs only while the direct child is alive (the caller owns
    that condition: check() is called from inside the child poll loop).
    """

    def __init__(self, marker: Path, stall_s: float, pgid: int,
                 exclude_pid: int) -> None:
        self.marker = marker
        self.stall_s = stall_s
        self.pgid = pgid
        self.exclude_pid = exclude_pid
        self.armed = False
        self.window: stall.IdleWindow | None = None
        self.next_check = 0.0

    def check(self) -> bool:
        now = time.monotonic()
        if now < self.next_check:
            return False
        # _STALL_POLL_S is read at call time so tests can pin the cadence.
        self.next_check = now + _STALL_POLL_S
        if not self.armed:
            if not _marker_armed(self.marker):
                return False
            self.armed = True
            self.window = stall.IdleWindow(self.stall_s)
        assert self.window is not None
        return self.window.observe(
            now, platform.group_cpu_times(
                self.pgid, exclude_pid=self.exclude_pid))


def _stall_watcher_for(manifest: LaunchManifest, prepared, phase: str,
                       identity):
    """Build the stall watcher when every D5 precondition holds."""
    if phase != "execution" or prepared.report_path is None:
        return None
    stall_s = _stall_timeout_s(manifest)
    if stall_s is None:
        return None
    return _StallWatcher(_stall_marker_path(prepared.report_path), stall_s,
                         identity.pgid, identity.pid)


def _dump_and_wait(state: _State, control: _Control, identity) -> None:
    """Send the dump signal, then wait for stacks before the SIGTERM.

    The wait is bounded by _DUMP_WAIT_S (read at call time) and ends
    promptly on an external cancellation. Only time.monotonic is used,
    and control.poll waits via select, so this is fake-clock safe.
    """
    _signal_group(identity, signal.SIGWINCH)
    deadline = time.monotonic() + _DUMP_WAIT_S
    while not state.external_cancel:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        control.poll(min(_POLL_S, remaining))


def _run_one(control: _Control, manifest: LaunchManifest, prepared,
             attempt_id: str,
             phase: str, timeout_s: float | None, compound_deadline: float,
             identity, state: _State) -> int | None:
    ready = _ready(control, state, compound_deadline)
    if ready:
        control.emit("phase", {"phase": phase, "attempt_id": attempt_id})
        # This narrows, but cannot atomically eliminate, the check/fork race.
        ready = _ready(control, state, compound_deadline)
    if not ready:
        if state.problem and state.problem.code == "execution-timeout":
            _runner_facts(control, prepared, attempt_id, phase, None, state.problem)
        return None
    deadline = compound_deadline
    timeout_scope = "compound"
    if timeout_s is not None and time.monotonic() + timeout_s < deadline:
        deadline = time.monotonic() + timeout_s
        timeout_scope = "attempt" if phase == "execution" else "setup"
    problem = None
    result = None
    try:
        state.child = subprocess.Popen(
            prepared.argv, cwd=prepared.cwd,
            env=dict(os.environ, **dict(prepared.env_updates)), close_fds=True)
        state.spawned = True
    except (OSError, ValueError):
        problem = _problem("missing-executable", "runner could not be launched")
        state.spawn_closed = True
    else:
        watcher = _stall_watcher_for(manifest, prepared, phase, identity)
        while state.child.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0 and state.cancel_signal is None:
                if timeout_scope == "compound":
                    state.fail(_problem(
                        "execution-timeout",
                        _compound_timeout_message(manifest)), dump=True)
                else:
                    state.fail(_problem(
                        "execution-timeout",
                        timeout_scope + " execution deadline expired"),
                        dump=True)
            # The deadline check runs first in every pass; the stall check
            # is skipped once a cancellation owns the timeline, so the
            # first problem wins and there is one dump and one kill.
            if (state.cancel_signal is None and watcher is not None
                    and watcher.check()):
                state.fail(_problem(
                    "post-test-stall",
                    "tests finished but runner processes stayed idle for "
                    f"{watcher.stall_s:g}s without exiting"), dump=True)
            if state.cancel_signal is not None:
                if (state.dump_requested and not state.external_cancel
                        and prepared.report_path is not None):
                    _dump_and_wait(state, control, identity)
                _cancel_and_reap(state, control, identity)
                break
            control.poll(min(_POLL_S, max(0, remaining)))
        # Cancellation still owns the group after a promptly exiting direct
        # child; a surviving group member must not escape the grace deadline.
        control.poll()
        if state.cancel_signal is not None:
            _cancel_and_reap(state, control, identity)
        result = state.child.wait()
        state.child = None
        problem = state.problem
    if problem is None and not _predecessor_quiescent(
            manifest, identity, state):
        problem = state.problem
        if state.cancel_signal is not None:
            _cancel_and_reap(state, control, identity)
    _runner_facts(control, prepared, attempt_id, phase, result, problem)
    return result


def run_guard(control_fd: int, manifest_fd: int, lease_fd: int = -1) -> int:
    """Execute only after registration; every ordinary exit contains cleanup.

    ``lease_fd`` is the owner-held run lease passed via ``pass_fds``: it is
    adopted (verified against its sidecar, marked non-inheritable) before
    guard registration and held until return. ``-1`` means no lease and is
    only for test drivers that call this directly.
    """
    if (isinstance(control_fd, bool) or isinstance(manifest_fd, bool)
            or isinstance(lease_fd, bool)
            or not isinstance(control_fd, int) or not isinstance(manifest_fd, int)
            or not isinstance(lease_fd, int)
            or control_fd < 0 or manifest_fd < 0 or lease_fd < -1
            or control_fd == manifest_fd
            or (lease_fd >= 0 and lease_fd in (control_fd, manifest_fd))):
        return _EXIT_PROTOCOL
    state = _State()
    control = identity = None
    handlers = {}
    try:
        def request_cancel(signum, _frame):
            state.cancel(signum)

        # Install before the first potentially blocking manifest/ledger read.
        for signum in (signal.SIGINT, signal.SIGTERM):
            handlers[signum] = signal.signal(signum, request_cancel)
        os.set_blocking(control_fd, False)
        manifest = _read_manifest(manifest_fd, state)
        os.close(manifest_fd)
        manifest_fd = -1
        if manifest.exclusive:
            state.others = {}
        if lease_fd >= 0:
            try:
                leases.adopt_inherited(Path(manifest.domain.root),
                                       manifest.grant.run_id, lease_fd)
            except Exception:
                return _EXIT_REGISTRATION
        control = _Control(control_fd, manifest, state)
        control.poll()
        while control.pending and not state.spawn_closed:
            control.poll(_POLL_S)
        if state.problem:
            return _EXIT_PROTOCOL
        if state.cancel_signal is not None:
            return 128 + state.cancel_signal
        if state.spawn_closed:
            return _EXIT_PROTOCOL
        if not os.getpgrp() == os.getpid() == os.getsid(0):
            os.setsid()
        identity = platform.process_identity(os.getpid())
        if identity is None or identity.uid != os.getuid() or identity.pgid != identity.pid:
            return _EXIT_REGISTRATION
        if not scheduler.register_guard(manifest.domain, manifest.grant, identity):
            return _EXIT_REGISTRATION
        control.emit("registered", {"guard": {
            "pid": identity.pid, "birth": identity.birth, "uid": identity.uid, "pgid": identity.pgid,
        }})
        # None is the bounded default, not permission for an unlimited run.
        compound_deadline = time.monotonic() + _compound_limit_s(manifest)
        if manifest.setup is not None:
            result = _run_one(control, manifest, manifest.setup,
                              manifest.attempt_ids[0],
                              "setup", manifest.setup_timeout_s, compound_deadline, identity, state)
            if result != 0:
                state.spawn_closed = True
        previous_attempt_id = None
        for prepared, attempt_id in zip(
                manifest.attempts, manifest.attempt_ids, strict=True):
            if state.spawn_closed:
                break
            if not _predecessor_quiescent(manifest, identity, state):
                break
            if not control.await_attempt_decision(
                    attempt_id=attempt_id,
                    previous_attempt_id=previous_attempt_id,
                    compound_deadline=compound_deadline):
                break
            _run_one(control, manifest, prepared, attempt_id, "execution",
                     manifest.attempt_timeout_s, compound_deadline, identity, state)
            previous_attempt_id = attempt_id
        control.poll()
        state.spawn_closed = True
        if state.cancel_signal is not None and state.spawned:
            _cancel_and_reap(state, control, identity)
        if not scheduler.mark_draining(manifest.domain, manifest.grant, identity):
            return _EXIT_REGISTRATION
        control.emit("draining", {"provisional_artifact_id": None})
        if state.problem and state.problem.code not in (
                "execution-timeout", "post-test-stall"):
            return _EXIT_PROTOCOL
        return 0 if state.cancel_signal is None else 128 + state.cancel_signal
    except _StartupCancelled:
        return 128 + state.cancel_signal
    except Exception:
        # Guard is an implementation-owned process boundary. Even an unexpected
        # dependency error must not abandon its child or leak raw exception data.
        if identity is not None and control is not None and state.spawned:
            state.cancel(signal.SIGTERM)
            try:
                _cancel_and_reap(state, control, identity)
            except Exception:
                try:
                    _kill_others(state, identity)
                finally:
                    _signal_group(identity, signal.SIGKILL)
        return _EXIT_PROTOCOL
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
        for fd in (control_fd, manifest_fd, lease_fd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


__all__ = ["run_guard"]
