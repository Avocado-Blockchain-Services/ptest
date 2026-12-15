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
    previous = {signum: signal.signal(signum, signals.handler)
                for signum in _SIGNALS}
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
    try:
        raw_guard, frames, _ = operations._run_guard(
            domain, grant, prepared, signals, _no_gate)
    except (C.Problem, OSError):
        # A launch failure before registration is still cancellable; once
        # registered, the live lease stays for scheduler recovery.
        try:
            scheduler.cancel_pending(domain, ticket, owner)
        except C.Problem:
            pass
        if signals.number is not None:
            return 128 + signals.number
        return _failed(_problem("state-unavailable",
                                "guard execution could not be completed"))
    finally:
        operations._COMPOUND_TIMEOUT_S.reset(limit)
        operations._COMPOUND_TIMEOUT_SOURCE.reset(source)
        operations._STALL_TIMEOUT_S.reset(stall)

    # The handoff rules of a run's command attempt (operations._execute),
    # without setup, gate stops or reports, which an exclusive run never has.
    raw = None if frames.facts is None else frames.facts["raw_exit_code"]
    guard_problem = (None if frames.facts is None
                     or frames.facts["problem"] is None
                     else C.Problem(**frames.facts["problem"]))
    continued = (frames.ready is not None and frames.decision_sent
                 and frames.phase and frames.facts is not None)
    cancelled_before_start = (frames.cancel_sent and frames.ready is not None
                              and not frames.phase and frames.facts is None)
    protocol_valid = (frames.invalid is None and frames.registered
                      and (continued or cancelled_before_start)
                      and frames.draining and frames.eof)
    if not protocol_valid:
        if not frames.registered:
            # A missing notification is not proof of no registration: the
            # scheduler CAS alone decides whether the grant can be revoked.
            try:
                scheduler.cancel_pending(domain, ticket, owner)
            except C.Problem:
                pass
        return _failed(_problem("protocol-mismatch",
                                "guard handoff was incomplete"))

    failure: C.Problem | None = None
    if cancelled_before_start:
        incomplete = True
    elif guard_problem is not None:
        incomplete = (guard_problem.code != "missing-executable"
                      or raw is not None)
        if guard_problem.code == "missing-executable" and not incomplete:
            failure = _problem("missing-executable",
                               "the command could not be launched")
        elif guard_problem.code == "execution-timeout":
            # The guard's text points at .ptest.toml, which exclusive never
            # reads: name the deadline this command actually had.
            failure = _problem("execution-timeout",
                               f"the command ran past its {limit_s:.0f}s "
                               "execution deadline")
        else:
            failure = guard_problem
    elif raw is None or (raw_guard != 0 and signals.number is None):
        incomplete = True
        failure = _problem("state-unavailable",
                           "guard execution did not complete normally")
    else:
        incomplete = False
    status, code, _, _ = operations._outcome(
        raw, signals.number, guard_problem, incomplete)
    if incomplete and not cancelled_before_start:
        # ptest's own failure keeps ptest's code, never the command's.
        code = _INCOMPLETE

    try:
        proof = operations._finalize_with_retry(
            lambda: scheduler.begin_finalization(domain, grant))
    except (C.Problem, OSError):
        return _failed(_problem("ownership-uncertain",
                                "guard quiescence could not be confirmed"))
    try:
        operations._finalize_with_retry(
            lambda: scheduler.finish(domain, grant, proof, C.Finalization(
                outcome_id=None, status=status, exit_code=code,
                source_valid=False, committed=True)))
    except (C.Problem, OSError):
        return _failed(_problem("ownership-uncertain",
                                "lease finalization could not be confirmed"))
    if failure is not None:
        print("ptest: " + render.terminal_text(failure), file=sys.stderr)
    return code
