"""Remote full run, stage 1: plan -> pack -> fake queue -> merge (0.9.0).

Development mode only: ``PTEST_REMOTE=fake`` with ``ptest --full``. Nothing
here runs a test, writes a ptest store or takes a coordinator slot; the only
state is the run directory under ``<domain>/remote/``, removed on every
outcome. The verdict is a ``remote_merge.RemoteOutcome``, never a RunResult.
"""
from __future__ import annotations

import os
import time
from collections.abc import Mapping

from . import contracts as C
from . import history, operations, progress, render
from . import remote_merge, remote_pack, remote_plan, remote_queue

ENV = "PTEST_REMOTE"
ACCEPTED = "fake"
PROGRESS_INTERVAL_S = 15.0
POLL_INTERVAL_S = 0.1
_REFUSED = (
    ("--workers", lambda p: p.workers is not None),
    ("--no-setup", lambda p: p.no_setup),
    ("--cov", lambda p: p.coverage),
    ("--result-json", lambda p: p.result_path is not None),
    ("--queue-timeout", lambda p: p.queue_timeout_set),
)
_VERDICTS = {C.Status.PASSED: "passed", C.Status.FAILED: "failed",
             C.Status.INCOMPLETE: "incomplete", C.Status.CANCELLED: "cancelled"}

# Test seams (D16): looked up at call time so tests can drive a fake clock.
_monotonic = time.monotonic
_sleep = time.sleep


def _problem(message: str) -> C.Problem:
    return C.Problem(code="invalid-config", phase="remote", message=message)


def _make_queue(scenario: remote_queue.Scenario) -> remote_queue.FakeQueue:
    return remote_queue.FakeQueue(scenario, clock=lambda: _monotonic())


def requested(value: str) -> bool:
    """Whether a non-empty ``PTEST_REMOTE`` value asks for the fake path."""
    if value == ACCEPTED:
        return True
    raise _problem(f'{ENV} must be "{ACCEPTED}" or unset')


def refused_flag(parsed) -> str | None:
    """The first option the fake path refuses that ``parsed`` carries."""
    for name, present in _REFUSED:
        if present(parsed):
            return name
    return None


def _verdict(code: int) -> str:
    return {130: "cancelled", 70: "incomplete", 79: "passed"}.get(code, "failed")


def format_total(codes_simulated: int, codes_local: int, code: int,
                 duration_s: float) -> str:
    return (f"ptest: total · simulated {_verdict(code)} · "
            f"{codes_simulated} simulated · {codes_local} local · "
            f"{progress.format_duration(duration_s)} (exit {code})")


def _end_line(outcome: remote_merge.RemoteOutcome) -> str:
    if outcome.exit_code == remote_merge.EXIT_NO_TESTS:
        return "ptest: simulated failed · no test files found (exit 5)"
    done = f"{outcome.tasks_done}/{outcome.tasks} tasks"
    code = outcome.exit_code
    if outcome.status is C.Status.PASSED:
        return (f"ptest: simulated passed · {outcome.tasks} tasks · "
                f"{outcome.tests} tests · not a real green (exit {code})")
    if outcome.status is C.Status.FAILED:
        return (f"ptest: simulated failed · {outcome.tasks} tasks · "
                f"{outcome.tests} tests · {len(outcome.failed_ids)} failed "
                f"(exit {code})")
    if outcome.status is C.Status.INCOMPLETE:
        return (f"ptest: simulated incomplete · {outcome.reason} · {done} "
                f"(exit {code})")
    return f"ptest: simulated cancelled · {done} (exit {code})"


def _report(outcome: remote_merge.RemoteOutcome, *, quiet: bool) -> None:
    progress.emit(_end_line(outcome), quiet=quiet)
    for node_id in outcome.failed_ids:
        progress.emit(f"ptest: failed: {render.terminal_text(node_id)}", quiet=quiet)


def _undispatched(status: C.Status, code: int, reason: str | None,
                  tasks: int) -> remote_merge.RemoteOutcome:
    return remote_merge.RemoteOutcome(
        status=status, exit_code=code, reason=reason, tasks=tasks,
        tasks_done=0, tests=0, failed_ids=())


def _wait(queue, job_id: str, job: remote_queue.Job, *, quiet: bool) -> bool:
    """Poll until every task is done or lost; True when the deadline hit."""
    start = _monotonic()
    deadline = start + job.deadline_s
    next_progress = start + PROGRESS_INTERVAL_S
    total = len(job.buckets)
    while True:
        states = queue.status(job_id)
        if all(s in (remote_queue.TaskState.DONE, remote_queue.TaskState.LOST)
               for s in states):
            return False
        now = _monotonic()
        if now >= deadline:
            return True
        if now >= next_progress:
            done = sum(1 for s in states if s is remote_queue.TaskState.DONE)
            progress.emit(
                f"ptest: remote (simulated) · {done}/{total} tasks done · "
                f"{progress.format_duration(now - start)}", quiet=quiet)
            next_progress += PROGRESS_INTERVAL_S
        _sleep(POLL_INTERVAL_S)


def _dispatch(config: C.Config, domain: C.DomainPaths, plan, listing, *,
              timeout_s: float | None, quiet: bool,
              scenario: remote_queue.Scenario) -> remote_merge.RemoteOutcome:
    tasks = len(plan.buckets)
    run_dir = remote_pack.create_run_dir(domain)
    queue = None
    job_id = None
    try:
        try:
            pack = remote_pack.write_pack(listing, run_dir)
            if not remote_pack.fresh(config, listing):
                raise remote_pack.ChangedDuringRun("inputs changed after listing")
        except remote_pack.ChangedDuringRun:
            return _undispatched(C.Status.INCOMPLETE, remote_merge.EXIT_INCOMPLETE,
                                 "changed-during-run", tasks)
        deadline_s = operations.resolve_compound_timeout(
            config.runner, C.RunRequest(mode=C.Mode.FULL, timeout_s=timeout_s),
            (None, None), estimate=sum(plan.test_counts))[0]
        job = remote_queue.Job(
            buckets=plan.buckets, tests=plan.test_counts, tar_path=pack.tar_path,
            sha256=pack.sha256, deadline_s=deadline_s)
        queue = _make_queue(scenario)
        job_id = queue.submit(job)
        try:
            timed_out = _wait(queue, job_id, job, quiet=quiet)
            states = queue.status(job_id)
            documents = queue.results(job_id)
            if timed_out:
                queue.cancel(job_id)
            return remote_merge.merge(job, states, documents,
                                      timed_out=timed_out, cancelled=False)
        except KeyboardInterrupt:
            return _cancel(queue, job_id, job)
    except KeyboardInterrupt:
        if queue is not None and job_id is not None:
            queue.cancel(job_id)
        return _undispatched(C.Status.CANCELLED, remote_merge.EXIT_CANCELLED,
                             None, tasks)
    finally:
        remote_pack.remove_run_dir(run_dir)


def _cancel(queue, job_id: str, job: remote_queue.Job) -> remote_merge.RemoteOutcome:
    queue.cancel(job_id)
    return remote_merge.merge(job, queue.status(job_id), queue.results(job_id),
                              timed_out=False, cancelled=True)


def run_project(config: C.Config, domain: C.DomainPaths, *, label: str,
                timeout_s: float | None, quiet: bool,
                environ: Mapping[str, str] | None = None
                ) -> remote_merge.RemoteOutcome:
    """Plan, pack, submit to the fake queue, wait and merge one pytest project."""
    env = os.environ if environ is None else environ
    scenario = remote_queue.parse_scenario(env.get(remote_queue.FAKE_ENV))
    checkout = operations._checkout(config)
    listing = remote_pack.list_sources(config)
    weights = history.read_baseline_file_weights(domain, checkout)
    plan = remote_plan.build_plan(
        checkout.root, config.runner.test_roots, listing.files, weights=weights)
    if not plan.buckets:
        outcome = remote_merge.RemoteOutcome(
            status=C.Status.FAILED, exit_code=remote_merge.EXIT_NO_TESTS,
            reason=None, tasks=0, tasks_done=0, tests=0, failed_ids=())
        _report(outcome, quiet=quiet)
        return outcome
    progress.emit(
        f"ptest: {render.terminal_text(label)} · remote (simulated) · "
        f"{len(plan.buckets)} tasks · {plan.test_files} test files", quiet=quiet)
    outcome = _dispatch(config, domain, plan, listing, timeout_s=timeout_s,
                        quiet=quiet, scenario=scenario)
    _report(outcome, quiet=quiet)
    return outcome
