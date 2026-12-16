"""``ptest exclusive -- <command>``: run one command holding the whole machine.

The command queues like a run (strict FIFO, the run's waiting line), takes
every slot of the domain, runs through the run's guard as one attempt with
inherited stdio, and frees the slots when it ends. Nothing is recorded
besides the coordinator's own lease bookkeeping: no history, verified,
last-green, selection, baseline, report or next-action record, and no
``.ptest.toml`` is read.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import signal
import sys
import time
from pathlib import Path

from . import contracts as C
from . import impact, operations, platform, render, scheduler
from .operations import _problem

# ptest's own "the run did not complete" code, as for a run.
_INCOMPLETE = 70
_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def _checkout(cwd: Path) -> C.CheckoutIdentity:
    """The caller's checkout, identified as a run identifies it.

    ``checkout_id`` is the run command's formula, so an exclusive command
    and a run in the same checkout serialize as two runs there do. The
    project id is derived from the root alone: no ``.ptest.toml`` is read.
    """
    root = impact.git_top(cwd)
    if root is None:
        raise C.Problem(code="invalid-config",
                        message="exclusive runs inside a git checkout",
                        phase="config", retryable=False)
    real = os.fsencode(os.path.realpath(root))
    return C.CheckoutIdentity(
        project_id=hashlib.sha256(b"ptest:exclusive:" + real).hexdigest()[:32],
        checkout_id=hashlib.sha256(real).hexdigest()[:32],
        root=root)


def _failed(problem: C.Problem) -> int:
    """Report a ptest failure after admission: one line, ptest's code."""
    print("ptest: " + render.terminal_text(problem), file=sys.stderr)
    return _INCOMPLETE


# What ptest's line says instead of the run wording: exclusive never reads
# .ptest.toml (the guard's timeout text points there) and runs a command,
# not a runner.
_WORDING = {
    "missing-executable": "the command could not be launched",
    "execution-timeout": "the command ran past its {limit_s:.0f}s execution deadline",
}
_UNCONFIRMED = ("ownership-uncertain", "pending grant remains unconfirmed")


def _revoke(domain: C.DomainPaths, ticket: C.Ticket,
            owner: C.ProcessIdentity) -> bool:
    """Cancel a grant no guard registered; True only if the scheduler
    confirmed it. A False return (the row is registered, gone or not ours)
    revoked nothing, exactly like a raised problem."""
    try:
        return scheduler.cancel_pending(domain, ticket, owner) is True
    except C.Problem:
        return False


def _no_gate() -> C.Reason | None:
    # Nothing to revalidate at launch: the attempt always continues.
    return None


def run_exclusive(domain: C.DomainPaths, argv: tuple[str, ...], cwd: Path, *,
                  queue_timeout_s: float, timeout_s: float | None,
                  quiet: bool, verbose: bool) -> int:
    """Queue for every slot, run ``argv`` literally, return its exit code."""
    checkout = _checkout(cwd)
    prepared = C.PreparedRun(argv=tuple(argv), cwd=cwd, report_path=None)
    owner = platform.process_identity(os.getpid())
    if owner is None:
        raise _problem("ownership-uncertain",
                       "caller identity cannot be verified")
    signals = operations._Signals()
    # Under nohup SIGHUP arrives ignored: keep it so (the command inherits
    # the ignored disposition too), never turn a hangup into a cancel.
    previous = {signum: signal.signal(signum, signals.handler)
                for signum in _SIGNALS
                if not (signum == signal.SIGHUP
                        and signal.getsignal(signum) == signal.SIG_IGN)}
    try:
        admission = C.AdmissionRequest(
            run_id=secrets.token_hex(16), checkout=checkout, owner=owner,
            slots=scheduler.effective_limits(domain).max_slots,
            exclusive=True, locks=(C.EXCLUSIVE_RESOURCE,), memory_mb=None,
            deadline=time.monotonic() + queue_timeout_s,
            fixture=domain.fixture)
        admitted = operations.wait_for_grant(
            domain, admission, queue_timeout_s=queue_timeout_s,
            quiet=quiet, verbose=verbose, signals=signals)
        if admitted is None:
            return 128 + signals.number
        ticket, grant = admitted
        # A signal in the narrow GRANTED window cancels before any guard
        # exists; a failed CAS cannot authorize a launch.
        if signals.number is not None:
            if scheduler.cancel_pending(domain, ticket, owner):
                return 128 + signals.number
            raise _problem("ownership-uncertain",
                           "pending cancellation could not be confirmed")
        return _run_admitted(domain, ticket, grant, owner, prepared, signals,
                             timeout_s=timeout_s)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _run_admitted(domain: C.DomainPaths, ticket: C.Ticket, grant: C.Grant,
                  owner: C.ProcessIdentity, prepared: C.PreparedRun,
                  signals: operations._Signals, *,
                  timeout_s: float | None) -> int:
    """Run the granted attempt through the guard, then finalize the lease."""
    limit_s = timeout_s or C.MAX_COMPOUND_TIMEOUT_S
    limit = operations._COMPOUND_TIMEOUT_S.set(limit_s)
    source = operations._COMPOUND_TIMEOUT_SOURCE.set(
        "cli" if timeout_s else "default")
    stall = operations._STALL_TIMEOUT_S.set(None)
    marked = operations._EXCLUSIVE.set(True)
    try:
        raw_guard, frames, _ = operations._run_guard(
            domain, grant, prepared, signals, _no_gate)
    except (C.Problem, OSError):
        # A launch failure before registration is still cancellable; once
        # registered, the live lease stays for scheduler recovery.
        if not _revoke(domain, ticket, owner):
            return _failed(_problem(*_UNCONFIRMED))
        if signals.number is not None:
            return 128 + signals.number
        return _failed(_problem("state-unavailable",
                                "guard execution could not be completed"))
    finally:
        operations._COMPOUND_TIMEOUT_S.reset(limit)
        operations._COMPOUND_TIMEOUT_SOURCE.reset(source)
        operations._STALL_TIMEOUT_S.reset(stall)
        operations._EXCLUSIVE.reset(marked)

    # The run's own handoff and attempt rules (shared with operations._execute);
    # an exclusive run has no setup, launch gate or report to add to them.
    raw, guard_problem = operations._attempt_facts(frames)
    continued, cancelled = operations._command_handoffs(frames)
    if not operations._handoff_valid(frames, continued or cancelled):
        # A missing notification is not proof of no registration: the
        # scheduler CAS alone decides whether the grant can be revoked.
        if not frames.registered:
            if not _revoke(domain, ticket, owner):
                return _failed(_problem(*_UNCONFIRMED))
            # Exclusive-only (the run command keeps protocol-mismatch here):
            # the guard took the caller's cancel before it registered. Its
            # own cancel exit plus the confirmed revoke prove nothing ran
            # under the grant, so this is the caller's own signal, as for a
            # failed launch above; any other guard exit stays a failure.
            if (signals.number is not None and frames.cancel_sent
                    and raw_guard == 128 + signals.guard_signal
                    and frames.invalid is None and not frames.phase
                    and frames.facts is None):
                return 128 + signals.number
        return _failed(_problem("protocol-mismatch",
                                "guard handoff was incomplete"))
    failed, reason = operations._attempt_failure(
        raw, raw_guard, guard_problem, signals.number)
    incomplete = cancelled or failed
    status, code, _, _ = operations._outcome(
        raw, signals.number, guard_problem, incomplete)
    failure: C.Problem | None = None
    if not cancelled and reason is not None:
        # A cancel before the command started is the caller's own signal
        # (128 + signum, no line); everything else here is ptest's failure.
        if incomplete:
            code = _INCOMPLETE
        wording = _WORDING.get(reason.code)
        failure = _problem(reason.code, reason.message if wording is None
                           else wording.format(limit_s=limit_s))

    def unfinalized(message: str) -> int:
        # One line: an earlier failure (say the execution deadline) keeps
        # its code and wording, with the finalization doubt appended.
        if failure is None:
            return _failed(_problem("ownership-uncertain", message))
        return _failed(_problem(failure.code, f"{failure.message}; {message}"))

    try:
        proof = operations._finalize_with_retry(
            lambda: scheduler.begin_finalization(domain, grant))
    except (C.Problem, OSError):
        return unfinalized("guard quiescence could not be confirmed")
    try:
        operations._finalize_with_retry(
            lambda: scheduler.finish(domain, grant, proof, C.Finalization(
                outcome_id=None, status=status, exit_code=code,
                source_valid=False, committed=True)))
    except (C.Problem, OSError):
        return unfinalized("lease finalization could not be confirmed")
    if failure is not None:
        print("ptest: " + render.terminal_text(failure), file=sys.stderr)
    return code
