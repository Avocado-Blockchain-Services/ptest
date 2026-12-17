"""The admitted command execution lifecycle.

This module admits the bounded execution slice.  Generic ``command`` profiles
retain their exclusive lifecycle, while Pytest basic-serial scoped runs use one
nonexclusive slot and an executor-owned terminal report.  The scheduler and
guard are the authorities for ownership and process-group quiescence.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from collections.abc import Callable
from datetime import datetime, timezone
import contextvars
import hashlib
import json
import os
import re
import select
import secrets
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

from . import contracts as C
from . import (ambient_fingerprint, config as config_api, executability, files,
               history, leases, monorepo, platform, progress, render, reports,
               scheduler, selection, source, stack_dumps)
from .adapters import jest as jest_adapter
from .adapters import pytest as pytest_adapter
from .adapters import vitest as vitest_adapter
from . import next_action
from . import optimize_run
from . import verified
from . import vitest_full
from .runners import adapter_for


_PHASE = "execution"
_GUARD_SCRIPT = (
    "from ptest.guard import run_guard; "
    "raise SystemExit(run_guard(int(__import__('sys').argv[1]), "
    "int(__import__('sys').argv[2]), int(__import__('sys').argv[3])))"
)
_FRAME_TIMEOUT_S = 2.0
_POLL_S = 0.05
# The resolved compound deadline travels from execute() to _launch_guard
# through this contextvar so both seam signatures stay byte-identical: the
# T4-owned tests monkeypatch the seams with wrappers that forward only
# positional args, and a same-thread wrapper still observes the value.
# Direct or test callers that never resolve see today's 600 s default.
_COMPOUND_TIMEOUT_S: contextvars.ContextVar[float] = contextvars.ContextVar(
    "ptest_compound_timeout_s", default=C.DEFAULT_COMPOUND_TIMEOUT_S)
_COMPOUND_TIMEOUT_SOURCE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "ptest_compound_timeout_source", default="default")
# The resolved post-test stall window travels from execute() to
# _launch_guard through this contextvar, mirroring the compound deadline
# above so the seam signature stays unchanged. Direct callers that never
# resolve see None (no stall detection).
_STALL_TIMEOUT_S: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "ptest_stall_timeout_s", default=None)

# The attempt-decision budget (R42a) travels the same way: 30 s, or 90 s when
# a run computes a declared ambient fingerprint inside its decision.
_DECISION_TIMEOUT_S: contextvars.ContextVar[float] = contextvars.ContextVar(
    "ptest_decision_timeout_s", default=C.DEFAULT_ATTEMPT_DECISION_TIMEOUT_S)

# ``ptest exclusive`` marks its manifest the same way, so the guard's cancel
# also stops the command's descendants outside its process group. Every
# other caller sees False and launches today's manifest unchanged.
_EXCLUSIVE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "ptest_exclusive", default=False)

_STALL_RERUN_SUFFIX = "; rerun once alone, report a repeat"
_STALL_DUMPS_SUFFIX = "; stack dumps above; rerun once alone, report a repeat"


def _stall_timeout_s(config: C.Config) -> float | None:
    """The guard stall window for one config; None disables detection.

    Only the pytest runner carries a report path for the bridge marker and
    dump files, so every other runner maps to None. An absent config value
    means the 120 s default; 0 disables.
    """
    if config.runner.kind is not C.RunnerKind.PYTEST:
        return None
    value = config.runner.stall_timeout_s
    if value is None:
        return C.DEFAULT_STALL_TIMEOUT_S
    if value == 0:
        return None
    return value


def _stall_reason_message(message: str, printed: int) -> str:
    """Append the frozen post-test-stall rerun hint to a guard message."""
    return message + (_STALL_DUMPS_SUFFIX if printed else _STALL_RERUN_SUFFIX)

_ESTIMATE_MAX_FILES = 20000
_ESTIMATE_MAX_FILE_BYTES = 1048576
_VITEST_CASE_RE = re.compile(r"(?:^|[^\w$])(?:it|test)\s*\(")


def estimate_test_count(config: C.Config, root: Path,
                        *, native_count: int | None = None) -> int | None:
    """Up-front test-count estimate for runs with no comparable history.

    Prefers the owned native collection count (a baseline inventory the
    bridge already authenticated, passed as ``native_count``).  The
    bridge deliberately performs no collection before launch, so otherwise
    make a cheap static count of test functions in the configured test
    roots: ``def test_`` / ``async def test_`` lines for pytest, ``it(`` /
    ``test(`` calls for vitest and jest.  Returns None when the runner
    kind has no countable test roots.
    """
    if native_count is not None:
        return max(0, int(native_count))
    kind = config.runner.kind
    if kind is C.RunnerKind.PYTEST:
        suffixes = (".py",)
    elif kind in (C.RunnerKind.VITEST, C.RunnerKind.JEST):
        suffixes = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
                    ".mts", ".cts")
    else:
        return None
    roots = tuple(config.runner.test_roots or ())
    if not roots:
        return None
    hidden_archive = False
    if kind in (C.RunnerKind.VITEST, C.RunnerKind.JEST):
        try:
            from . import archive
            hidden_archive = archive.ignore_dir(root, config) is not None
        except Exception:
            hidden_archive = False
    archive_root = root / "tests_archive"
    total = 0
    scanned = False
    seen = 0
    for name in roots:
        candidate = Path(name)
        base = candidate if candidate.is_absolute() else root / candidate
        try:
            if not base.is_dir():
                continue
        except OSError:
            continue
        scanned = True
        for current, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = [entry for entry in dirs if not entry.startswith(".")]
            if hidden_archive:
                dirs[:] = [entry for entry in dirs
                           if Path(current) / entry != archive_root]
            for filename in files:
                if seen >= _ESTIMATE_MAX_FILES:
                    break
                if not filename.endswith(suffixes):
                    continue
                path = Path(current) / filename
                if hidden_archive and archive_root in path.parents:
                    continue
                try:
                    if not path.is_file() or path.stat().st_size > _ESTIMATE_MAX_FILE_BYTES:
                        continue
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                seen += 1
                if kind is C.RunnerKind.PYTEST:
                    for line in text.splitlines():
                        stripped = line.lstrip()
                        if (stripped.startswith("def test_")
                                or stripped.startswith("async def test_")):
                            total += 1
                else:
                    total += len(_VITEST_CASE_RE.findall(text))
            if seen >= _ESTIMATE_MAX_FILES:
                break
        if seen >= _ESTIMATE_MAX_FILES:
            break
    return total if scanned else None


def resolve_compound_timeout(runner: C.RunnerConfig, request: C.RunRequest,
                             evidence: tuple[float | None, int | None],
                             estimate: int | None = None,
                             *, kill_s: float | None = None,
                             ) -> tuple[float, str]:
    """Resolve the compound execution deadline and name its source.

    Precedence: explicit CLI ``--timeout`` ("cli"), then ``full_timeout``
    for FULL-mode runs or ``timeout`` ("config"), then the dynamic deadline
    from comparable history ("history"), then the up-front test-count
    estimate for runs with no history ("estimate"), else the 600 s default
    ("default").  The dynamic deadline is max(last duration x safety
    factor, test count x per-test budget), clamped to [MIN, MAX_DYNAMIC];
    the estimate is count x per-test budget with a 600 s floor, clamped to
    MAX_DYNAMIC. ``kill_s`` (a recent non-full run killed by its deadline)
    only ever raises a dynamic result to kill_s x safety factor.
    """
    if request.timeout_s is not None:
        return (float(request.timeout_s), "cli")
    if request.mode is C.Mode.FULL and runner.full_timeout_s is not None:
        return (float(runner.full_timeout_s), "config")
    if runner.timeout_s is not None:
        return (float(runner.timeout_s), "config")
    execution_s, total_tests = evidence
    signals: list[float] = []
    if execution_s is not None:
        signals.append(execution_s * C.COMPOUND_TIMEOUT_SAFETY_FACTOR)
    if total_tests is not None:
        signals.append(total_tests * C.COMPOUND_TIMEOUT_PER_TEST_S)
    if signals:
        limited = max(signals)
        limit, source = (min(max(limited, C.MIN_COMPOUND_TIMEOUT_S),
                             C.MAX_DYNAMIC_COMPOUND_TIMEOUT_S), "history")
    elif estimate is not None:
        estimated = max(float(estimate) * C.COMPOUND_TIMEOUT_PER_TEST_S,
                        C.DEFAULT_COMPOUND_TIMEOUT_S)
        limit, source = min(estimated, C.MAX_DYNAMIC_COMPOUND_TIMEOUT_S), "estimate"
    else:
        limit, source = C.DEFAULT_COMPOUND_TIMEOUT_S, "default"
    if kill_s is not None:
        raised = min(kill_s * C.COMPOUND_TIMEOUT_SAFETY_FACTOR,
                     C.MAX_DYNAMIC_COMPOUND_TIMEOUT_S)
        if raised > limit:
            return (raised, "history")
    return (limit, source)


def _no_history_estimate(config: C.Config, checkout: C.CheckoutIdentity,
                         request: C.RunRequest, history_view: C.HistoryView,
                         evidence: tuple[float | None, int | None]) -> int | None:
    """Up-front test-count estimate, or None when it cannot apply.

    Only computed when no comparable history exists and no explicit CLI or
    config timeout short-circuits the resolve, so the static scan never
    costs IO on a run that would ignore it.  The native count is the owned
    baseline inventory when one exists.
    """
    if evidence != (None, None) or request.timeout_s is not None:
        return None
    runner = config.runner
    if runner.timeout_s is not None:
        return None
    if request.mode is C.Mode.FULL and runner.full_timeout_s is not None:
        return None
    baseline = history_view.baseline
    return estimate_test_count(
        config, checkout.root,
        native_count=None if baseline is None else len(baseline.inventory.tests))
# The parent-to-guard boundary strips inherited PTEST_* control variables so
# orchestrator state can never leak into the guard. Keep the configured state
# directory so the guard validates the same domain, and the opt-in doctor
# smoke manifest consumed by the runner grandchild.
_GUARD_ENV_ALLOWLIST = frozenset({"PTEST_DOCTOR_SMOKE_MANIFEST", "PTEST_STATE_DIR"})
_SETUP_MARKER_NAME = "setup-fingerprint.json"
_SETUP_MARKER_MAX_BYTES = 8192
_SETUP_INPUTS = (
    "uv.lock", "pyproject.toml", "package-lock.json", "package.json",
    "pnpm-lock.yaml", "yarn.lock", "setup.py", "setup.cfg",
    "requirements.txt", "requirements-dev.txt", "requirements-test.txt",
    "requirements-tests.txt", "dev-requirements.txt", "test-requirements.txt",
)


def _problem(code: str, message: str, *, phase: str = _PHASE,
             retryable: bool = False) -> C.Problem:
    return C.Problem(code=code, message=message, phase=phase,
                     retryable=retryable)


def _queue_deadline_problem() -> C.Problem:
    # The scheduler's recovery view, the check right after a poll and the
    # locked-ledger retry loops all notice the same expired deadline; which
    # one wins is decided by machine load, so they report one problem.
    return _problem("queue-timeout", scheduler.QUEUE_DEADLINE_MESSAGE,
                    retryable=True)


def _admission_problem(problem: C.Problem) -> C.Problem:
    return _queue_deadline_problem() if problem.code == "queue-timeout" else problem


def _reason(code: str, message: str) -> C.Reason:
    # Public reasons are an intentionally closed vocabulary.  A private guard
    # problem is never copied verbatim into a public result.
    if code not in C.REASON_CODES:
        code = "unknown-input"
    return C.Reason(code=code, message=message)


def _parallel_worker_reason(tier, requested: int, granted: int, *,
                            needs_parallel_baseline: bool = False) -> C.Reason | None:
    """Additive ``parallel-workers`` reason for native pytest xdist runs.

    Emitted only when the scheduler grants fewer slots than the parallel
    tier requested, when an xdist-active project runs serially because
    of a tier fallback, or when a selected run without a parallel
    coverage baseline is forced serial. ``tier`` is the
    ``executability.parallel_request`` for the run config (None for
    non-pytest runners).
    """
    if tier is None:
        return None
    if granted == 1 and needs_parallel_baseline:
        return _reason(
            "parallel-workers",
            "serial: parallel selection needs a parallel coverage baseline "
            "— run ptest --full once")
    if granted < requested:
        if granted >= 2:
            return _reason(
                "parallel-workers",
                f"{granted} xdist workers ({requested} requested, {granted} granted)")
        return _reason(
            "parallel-workers", f"serial ({requested} requested, 1 granted)")
    if granted == 1 and tier.active and tier.reason is not None and tier.runs:
        return _reason("parallel-workers", f"serial: {tier.reason}")
    return None


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _checkout(config: C.Config) -> C.CheckoutIdentity:
    root = (config.checkout.root if config.checkout is not None else
            config.config_path.parent if config.config_path is not None else None)
    if root is None:
        raise _problem("invalid-config", "project root is unavailable", phase="config")
    checkout_id = hashlib.sha256(os.fsencode(os.path.realpath(root))).hexdigest()[:32]
    return C.CheckoutIdentity(project_id=config.project_id,
                              checkout_id=checkout_id, root=root)


def _state_anchor(checkout: C.CheckoutIdentity) -> Path:
    """Anchor the inside-checkout refusal on the Git repository root.

    A nested config (or monorepo child) must still refuse state anywhere
    inside the repository, not just inside its own config directory.
    """
    try:
        return config_api.repository_root(checkout.root)
    except C.Problem:
        return checkout.root


def _project_root(config: C.Config) -> Path:
    return _checkout(config).root


def _summary(config: C.Config, plan: C.Plan, request: C.RunRequest,
             workers: int) -> C.CommandSummary:
    coverage_config = _coverage_config(config, request)
    args = (tuple(config.runner.launcher) + tuple(config.runner.args)
            + pytest_adapter.requested_coverage(coverage_config)
            + jest_adapter.requested_coverage(coverage_config))
    if plan.execution == "full":
        args += tuple(config.runner.full_args)
        if config.runner.kind is C.RunnerKind.PYTEST:
            args += tuple(config.runner.test_roots)
    elif plan.execution == "scoped":
        if config.runner.kind is not C.RunnerKind.JEST:
            args += tuple(request.argv)
    elif plan.execution == "selected":
        args += tuple(plan.files)
    return C.summarize_command(config.runner.kind, plan.mode, args,
                               workers=workers,
                               provenance=(("pytest-native-bridge",)
                                           if config.runner.kind is C.RunnerKind.PYTEST
                                           else ("literal-exclusive-command",)))


def _plan(request: C.RunRequest,
          runner_kind: C.RunnerKind | None = None) -> C.Plan:
    if request.mode is C.Mode.SCOPED:
        return C.Plan(mode=C.Mode.SCOPED, execution="scoped", static_preview=False)
    if request.mode is C.Mode.FULL and runner_kind is C.RunnerKind.PYTEST:
        return C.Plan(mode=C.Mode.FULL, execution="full", static_preview=False)
    # Automatic command mode is a real full command, never a guessed selected
    # subset.  The source/selection lifecycle is intentionally deferred.
    return C.Plan(mode=request.mode, execution="full",
                  reasons=(C.Reason(code="selection-disabled",
                                    message="command profiles execute the configured full gate"),),
                  static_preview=False)


def _policy_digest(config: C.Config) -> str:
    return hashlib.sha256(repr(config.selection).encode()).hexdigest()


def _selection_engine():
    """Dynamic-selection engine, imported lazily at the execution boundary."""
    from . import selection_engine
    return selection_engine


def _selection_prepare_run(domain: C.DomainPaths, config: C.Config,
                           request: C.RunRequest, prepared: C.PreparedRun,
                           report_binding, run_id: str) -> C.PreparedRun:
    """Add the dependency-recording env and deselect binding (design D9).

    A binding write failure still runs with every test in the argv
    files; recording problems never fail the run.
    """
    try:
        engine = _selection_engine()
    except ImportError:
        return prepared
    try:
        env_updates, _binding = engine.prepare_run(
            domain, config, request, report_binding.path, run_id)
    except Exception:
        return prepared
    if not env_updates:
        return prepared
    return replace(prepared,
                   env_updates=prepared.env_updates + tuple(env_updates))


def _selection_argv_files(request: C.RunRequest) -> tuple[str, ...]:
    """Test-file tokens of a scoped argv for record invalidation."""
    files = []
    for token in tuple(getattr(request, "argv", ()) or ()):
        if not isinstance(token, str):
            continue
        path = token.split("::", 1)[0]
        base = path.rsplit("/", 1)[-1]
        if ((base.startswith("test_") and base.endswith(".py"))
                or base.endswith("_test.py")):
            files.append(path)
    return tuple(files)


def _gate_refusal(plan: C.Plan, status: C.Status,
                  input_before: C.InputSnapshot | None,
                  input_after: C.InputSnapshot | None):
    """The refusal the gate's selection transaction records, or None.

    A passing full run that only undeclared gitignored paths kept from
    publishing a baseline refuses: up to three paths the store accepts
    (a monorepo child's ``../`` alias or a hostile name is left out, never
    allowed to cost the run its records) and the total, never content.
    Clearing is a separate step after history publishes a baseline
    (``_clear_gate_refusal``); a clean tree alone proves nothing.
    """
    from . import selection_store
    if (plan.execution != "full" or status is not C.Status.PASSED
            or input_before is None or input_after is None
            or input_before.digest != input_after.digest
            or (input_before.clean and input_after.clean)):
        return None
    paths = progress.ignored_input_paths(input_before, input_after)
    named = [path for path in paths or ()
             if selection_store.refusal_path_ok(path)]
    if not named:
        return None
    return selection_store.GateRefusal(
        code="unknown-input", paths=tuple(named[:3]), total=len(paths))


def _clear_gate_refusal(domain: C.DomainPaths, config: C.Config,
                        checkout: C.CheckoutIdentity, plan: C.Plan,
                        published: bool) -> None:
    """Delete the project's last-gate refusal once a full run actually
    published a baseline (0.7.4 G3). Never raises."""
    if (not published or plan.execution != "full"
            or not _selection_records(config)):
        return
    try:
        _selection_engine().clear_gate_refusal(domain, checkout.project_id)
    except Exception:
        pass


def _selection_records(config: C.Config) -> bool:
    """Whether a run of this project writes the selection store at all."""
    return bool(config.selection.enabled
                and config.runner.kind is C.RunnerKind.PYTEST)


def _emit_last_gate_refusal(domain: C.DomainPaths, checkout: C.CheckoutIdentity,
                            request: C.RunRequest, config: C.Config) -> None:
    """Remind later runs of the project that its last gate recorded no
    baseline (0.7.4 G3). Printed only while a gate could still update the
    record. Never raises, never changes the run."""
    if request.setup_only or request.quiet or not _selection_records(config):
        return
    try:
        line = _selection_engine().gate_refusal_line(
            domain, checkout.project_id, color=sys.stderr.isatty(),
            declared=lambda paths: _refusal_declared(config, paths))
    except Exception:
        return
    if line is not None:
        progress.emit(line, quiet=request.quiet)


def _last_gate_refused(domain: C.DomainPaths, checkout: C.CheckoutIdentity,
                       request: C.RunRequest, config: C.Config) -> bool:
    """Whether the project's last gate recorded a baseline refusal (D8).

    The fact behind ``_emit_last_gate_refusal``'s line, read without
    depending on ``-q`` or on anything printed, so the ``next:`` decision
    and the run document read the same with and without ``-q``. Never raises.
    """
    try:
        if request.setup_only or not _selection_records(config):
            return False
        record = _selection_engine().gate_refusal_record(
            domain, checkout.project_id)
        return record is not None and not _refusal_declared(
            config, record.paths)
    except Exception:
        return False


def _refusal_declared(config: C.Config, paths) -> bool:
    """Whether the current config declares every path the last gate named
    (0.8.1): ``doctor --fix`` (or a hand edit) already did its part, so
    agents are told to continue, not to rerun doctor, until the next gate
    publishes. The record names at most three paths; if an unnamed rest is
    still undeclared, that gate refuses again and the suggestion returns.
    False whenever it cannot tell, keeping the doctor suggestion."""
    try:
        return bool(paths) and all(
            source.gitignored_path_declared(config, path) for path in paths)
    except Exception:
        return False


def _selection_after_run(domain: C.DomainPaths, config: C.Config,
                         checkout: C.CheckoutIdentity,
                         request: C.RunRequest, plan: C.Plan,
                         run_id: str, report_binding,
                         grant, input_before: C.InputSnapshot,
                         input_after: C.InputSnapshot,
                         consumed_report: bool, report_reason,
                         cancelled: bool, guard_problem,
                         setup_failed: bool,
                         fingerprint: str | None = None,
                         status: C.Status | None = None,
                         sink: dict | None = None
                         ) -> C.SelectionGateReport | None:
    """Ingest one native pytest attempt into the selection store.

    Returns the gate report of a complete full-mode ingest (R33), else
    None. Never raises and never changes the run outcome; the audit, gate
    and ``-v`` lines print before the end line.
    """
    try:
        engine = _selection_engine()
    except ImportError:
        return None
    try:
        valid_handoff = bool(consumed_report) and report_reason is None
        unchanged = (input_after is not None
                     and input_after.digest is not None
                     and _source_invalidation(input_before,
                                              input_after) is None)
        argv_files = (None if plan.execution == "full"
                      else _selection_argv_files(request))
        refusal = _gate_refusal(plan, status, input_before, input_after)
        return engine.after_run(
            domain=domain, config=config, project_id=checkout.project_id,
            run_id=run_id, report_path=report_binding.path,
            project_root=checkout.root, expected_workers=grant.slots,
            execution=plan.execution, valid_handoff=valid_handoff,
            unchanged_inputs=unchanged,
            cancelled=bool(cancelled),
            guard_failed=guard_problem is not None,
            setup_failed=bool(setup_failed), argv_files=argv_files,
            verbose=bool(request.verbose), quiet=bool(request.quiet),
            fingerprint=fingerprint, refusal=refusal, sink=sink)
    except Exception:
        return None


#: Runner options that let pytest exit 1 with collected modules never run.
_PARTIAL_COLLECTION_OPTIONS = ("--continue-on-collection-errors",)


def _survives_plan(config: C.Config, project_root,
                   files: tuple[str, ...]) -> bool:
    """Whether every pinned file survives the changed-set filter, so the
    next bare run really reruns it (output dirs and ignored inputs are
    dropped before selection)."""
    try:
        from . import impact as _impact
        top = _impact.git_top(Path(project_root))
        if top is None:
            return False
        prefix = Path(project_root).resolve().relative_to(
            Path(top).resolve()).as_posix()
        prefix = "" if prefix == "." else prefix
        paths = tuple(item if not prefix else f"{prefix}/{item}"
                      for item in files)
        kept = _impact.relevant_paths(top, project_root, config, paths)
        return set(files) <= set(kept)
    except Exception:
        return False


def _failure_evidence(config: C.Config, result: C.RunResult,
                      native_evidence, report_reason,
                      sink: dict | None, *, project_root=None,
                      collection_errors: int | None = None
                      ) -> C.FailureEvidence | None:
    """The failing test files of a failed native pytest run (0.7.6 G2).

    From the authenticated advanced inventory when there is one, else
    from the dependency ingest's node outcomes. ``complete`` only when
    every collected test reached a final outcome: a complete inventory
    without ``unknown`` outcomes, or a complete ingest whose failed and
    error nodes match the bridge's own counts and cover the collection
    (spec N6). Never raises.
    """
    try:
        if result.status is not C.Status.FAILED:
            return None
        # A module that failed to collect has no inventory entry: only a
        # known zero proves every module was collected (review finding 1).
        collected_all = collection_errors == 0
        args = tuple(config.runner.args) + tuple(config.runner.full_args)
        partial_collection = any(
            item.split("=", 1)[0] in _PARTIAL_COLLECTION_OPTIONS
            for item in args)
        bad = (C.Outcome.FAILED, C.Outcome.ERROR)
        inventory = (None if native_evidence is None
                     else native_evidence.inventory)
        if inventory is not None and report_reason is None:
            tests = tuple(inventory.tests)
            files = tuple(sorted({item.file for item in tests
                                  if item.outcome in bad}))
            complete = (bool(inventory.complete)
                        and bool(native_evidence.terminal_complete)
                        and collected_all and not partial_collection
                        and not any(item.outcome is C.Outcome.UNKNOWN
                                    for item in tests)
                        and _survives_plan(config, project_root, files))
            return C.FailureEvidence(files=files, complete=complete)
        nodes = (sink or {}).get("nodes") or {}
        failed = [nodeid for nodeid, outcome in nodes.items()
                  if outcome == "failed"]
        errors = [nodeid for nodeid, outcome in nodes.items()
                  if outcome == "error"]
        files = tuple(sorted({C.selection_test_file(nodeid)
                              for nodeid in failed + errors}))
        if not files:
            return None
        counts = result.counts
        complete = bool(
            (sink or {}).get("complete") and report_reason is None
            and collected_all and not partial_collection
            and counts is not None and counts.collected is not None
            and counts.failed == len(failed)
            and counts.unknown == len(errors)
            and len(nodes) == counts.collected
            and _survives_plan(config, project_root, files))
        return C.FailureEvidence(files=files, complete=complete)
    except Exception:
        return None


# --- declared ambient fingerprint and conditional observers (R42-R45) ---------

@dataclass
class _Ambient:
    """Per-run state of the ambient fingerprint step (computed once)."""

    argv: tuple = ()
    ran: bool = False
    digest: str | None = None
    reason: str | None = None
    promoted: tuple = ()
    # R44: nothing is left to run, so the decision stops with no-tests-needed.
    stop: bool = False


def _ambient_argv(config: C.Config, request: C.RunRequest,
                  report_binding) -> tuple[str, ...]:
    """The declared fingerprint command when this run computes it, else ()."""
    if report_binding is None or config.runner.kind is not C.RunnerKind.PYTEST:
        return ()
    policy = getattr(config, "selection", None)
    argv = tuple(getattr(policy, "ambient_fingerprint", ()) or ())
    if not argv:
        return ()
    try:
        if not _selection_engine().recording_enabled(config, request):
            return ()
    except Exception:
        return ()
    return argv


def _decision_budget_s(ambient_argv: tuple) -> float:
    """The attempt-decision budget (R42a): 90 s when the fingerprint runs."""
    if ambient_argv:
        return C.MAX_ATTEMPT_DECISION_TIMEOUT_S
    return C.DEFAULT_ATTEMPT_DECISION_TIMEOUT_S


def _ambient_key(domain: C.DomainPaths) -> bytes | None:
    try:
        return source._key(domain)
    except Exception:
        return None


def _ambient_env(prepared: C.PreparedRun) -> dict[str, str]:
    """The run's environment for the command: ours plus the adapter's
    updates, without ptest's own control variables (no credentials added)."""
    env = dict(os.environ)
    for name, value in prepared.env_updates:
        if not name.startswith("PTEST_"):
            env[name] = value
    return env


def _emit_fingerprint_verbose(request: C.RunRequest, state: _Ambient,
                              outcome, kept: int, promoted: int) -> None:
    """The R45 ``-v fingerprint:`` line plus at most 10 escaped stderr lines."""
    if not request.verbose:
        return
    if state.digest is None:
        why = render.terminal_text(state.reason or "no output")
        text = (f"absent ({why}) · treated as changed · "
                f"{C.plural(promoted, 'observer')} promoted")
    elif promoted:
        text = f"changed · {C.plural(promoted, 'observer')} promoted"
    else:
        text = f"unchanged · {C.plural(kept, 'observer')} kept deferred"
    progress.emit(f"ptest: -v fingerprint: {text}", quiet=request.quiet)
    for line in tuple(outcome.stderr_tail)[:C.AMBIENT_FINGERPRINT_STDERR_LINES]:
        progress.emit("ptest: -v fingerprint stderr: "
                      + render.terminal_text(line), quiet=request.quiet)


def _decide_ambient(state: _Ambient, *, domain: C.DomainPaths,
                    checkout: C.CheckoutIdentity, request: C.RunRequest,
                    prepared: C.PreparedRun, run_id: str, report_path,
                    cancelled: Callable[[], bool]) -> C.Reason | None:
    """Compute the fingerprint once, promote changed conditional observers.

    Runs inside the attempt decision, after setup and before the source
    capture (R42). Returns a stop reason only when the run must not
    launch: cancellation, or a binding that cannot be rewritten (fail
    closed). Everything else about a broken command is "absent".
    """
    if not state.argv or state.ran:
        return None
    state.ran = True
    key = _ambient_key(domain)
    if key is None:
        outcome = ambient_fingerprint.Outcome(None, "no domain key", ())
    else:
        outcome = ambient_fingerprint.compute(
            state.argv, cwd=checkout.root, env=_ambient_env(prepared),
            key=key, cancelled=cancelled)
    if outcome.reason == "cancelled":
        return _reason("state-unavailable",
                       "ambient fingerprint was cancelled")
    state.digest, state.reason = outcome.digest, outcome.reason
    conditional = tuple(request.conditional or ())
    promoted = tuple(nodeid for nodeid, expected in conditional
                     if outcome.digest is None or expected is None
                     or expected != outcome.digest)
    state.promoted = promoted
    if promoted:
        gone = frozenset(promoted)
        keep = [nodeid for nodeid in request.deselect
                if C.selection_nodeid_safe(nodeid) and nodeid not in gone]
        if not _selection_engine().rewrite_binding(report_path, run_id, keep):
            return _reason("state-unavailable",
                           "the deselect binding could not be rewritten")
    _emit_fingerprint_verbose(request, state, outcome,
                              len(conditional) - len(promoted),
                              len(promoted))
    report = request.selection
    observed = {C.selection_test_file(nodeid) for nodeid, _ in conditional}
    # A literal file the user named runs whole: it is never a no-tests stop.
    only_observers = all(C.selection_test_file(str(item)) in observed
                         for item in request.argv)
    state.stop = bool(conditional and not promoted and report is not None
                      and report.run_now == 0 and only_observers)
    return None


def _final_selection(request: C.RunRequest, plan: C.Plan, state: _Ambient,
                     gate, *, pytest_run: bool) -> C.SelectionReport | None:
    """The result's selection block: the request's report after promotion,
    with the gate counts of a full-mode ingest (R34)."""
    report = request.selection
    if report is None:
        if not pytest_run or plan.execution != "full":
            return None
        report = C.SelectionReport(engine=None, iteration=False,
                                   run_now=None, deferred=0)
    if state.ran:
        try:
            report = _selection_engine().promote_conditional(
                report, state.promoted, state.digest, state.reason)
        except Exception:
            pass
    if isinstance(gate, C.SelectionGateReport):
        report = replace(report, gate=gate)
    return report


def _advanced_plan(config: C.Config, request: C.RunRequest,
                   snapshot: C.InputSnapshot,
                   history_view: C.HistoryView,
                   support: C.CompoundSupport) -> C.Plan:
    """Plan ordinary advanced execution from authenticated static history only."""
    if request.mode is C.Mode.FULL:
        return C.Plan(mode=request.mode, execution="full",
                      input_digest=snapshot.digest,
                      compatibility=snapshot.compatibility,
                      static_preview=False)
    if request.mode is C.Mode.SCOPED:
        return C.Plan(mode=request.mode, execution="scoped",
                      input_digest=snapshot.digest,
                      compatibility=snapshot.compatibility,
                      static_preview=False)
    if request.mode is not C.Mode.AUTOMATIC:
        raise _problem("unsupported-capability", "advanced compound mode is deferred")
    if not support.selection or support.profile is None or support.limitations:
        return _plan(request, config.runner.kind)
    return selection.choose_plan(config, snapshot, history_view, request)


def _coverage_config(config: C.Config, request: C.RunRequest) -> C.Config:
    """``config`` with this run's coverage request applied (private copy).

    ``--cov`` turns on [runner] coverage_args for one pytest or jest run;
    a project that declares none is left as configured (spec C10).
    """
    if (request.coverage
            and config.runner.kind in (C.RunnerKind.PYTEST, C.RunnerKind.JEST)
            and config.runner.coverage_args):
        return replace(config, runner=replace(config.runner,
                                              coverage_requested=True))
    return config


def _requested_coverage_proof(config: C.Config,
                              request: C.RunRequest) -> str | None:
    """The coverage proof a ``--cov`` request needs from a reused green."""
    if not request.coverage:
        return None
    return pytest_adapter.coverage_proof(_coverage_config(config, request))


def _effective_config(config: C.Config, request: C.RunRequest,
                      plan: C.Plan, grant: C.Grant) -> C.Config:
    runner = replace(_coverage_config(config, request).runner,
                     workers=grant.slots)
    if plan.execution == "scoped":
        if config.runner.kind is C.RunnerKind.JEST:
            # Caller scope of a scoped jest run rides in scope_argv, never
            # in args (the adapter translates it after `--`).
            runner = replace(runner,
                             scope_argv=runner.scope_argv + tuple(request.argv))
        else:
            runner = replace(runner, args=runner.args + tuple(request.argv))
    if request.verbose and config.runner.kind is C.RunnerKind.JEST:
        # ptest's -v forwards as --verbose to jest.
        runner = replace(runner, args=tuple(runner.args) + ("--verbose",))
    elif (request.verbose
            and config.runner.kind in (C.RunnerKind.PYTEST, C.RunnerKind.VITEST)):
        # -v in ptest's option position also makes the runner verbose. Only
        # pytest/vitest take it; literal command argv is never rewritten.
        runner = replace(runner, args=tuple(runner.args) + ("-v",))
    # The caller's Config remains the source/policy authority.  This private
    # copy is only for binding the one admitted command argv.
    return replace(config, runner=runner)


def _configured_pytest_command_variants(config: C.Config) -> str:
    """Encode only the configured command variants for native identity.

    Scoped caller arguments are appended to the private effective config for
    execution, but they are a declared per-attempt scope difference rather
    than a change to the configured full-gate identity.  Keep the bridge's
    digest anchored to the committed configuration so a full baseline can
    authorize a later scoped attempt.
    """
    return json.dumps([
        list(config.runner.launcher) + list(config.runner.args),
        list(config.runner.launcher) + list(config.runner.full_args)
        + list(config.runner.test_roots),
    ], separators=(",", ":"))


def _required_paths_issue(config: C.Config,
                          checkout: C.CheckoutIdentity) -> str | None:
    setup = config.setup
    if setup is None:
        return None
    for relative in setup.required_paths:
        path = checkout.root / relative
        try:
            path.lstat()
        except FileNotFoundError:
            return f"required setup path is missing: {relative}"
        except OSError:
            return f"required setup path cannot be verified: {relative}"
        try:
            path.stat()
        except FileNotFoundError:
            return f"required setup path is missing: {relative}"
        except OSError:
            return f"required setup path cannot be verified: {relative}"
    return None


def _setup_fingerprint(config: C.Config,
                       checkout: C.CheckoutIdentity) -> str:
    """Digest the declared setup and local tool/lock inputs, boundedly."""
    setup = config.setup
    if setup is None:
        raise _problem("invalid-config", "setup fingerprint requires a declaration",
                       phase="setup")
    tool_token = setup.argv[0]
    tool_path = None
    if os.path.isabs(tool_token) or "/" in tool_token:
        tool_path = (Path(tool_token) if os.path.isabs(tool_token)
                     else checkout.root / tool_token)
    else:
        for directory in os.get_exec_path(os.environ):
            candidate = Path(directory) / tool_token
            try:
                stamp = candidate.lstat()
            except OSError:
                continue
            if stat.S_ISREG(stamp.st_mode) or stat.S_ISLNK(stamp.st_mode):
                tool_path = candidate
                break
    tool = {"token": tool_token, "path": None, "digest": None, "size": None}
    if tool_path is not None:
        resolved = Path(os.path.realpath(tool_path))
        tool["path"] = str(resolved)
        try:
            stamp = resolved.lstat()
            data = files.read_regular(resolved.parent, resolved.name, 64 * 1024 * 1024)
            tool["digest"] = hashlib.sha256(data).hexdigest()
            tool["size"] = stamp.st_size
        except (C.Problem, OSError):
            # The guard remains the authority for launchability.  A missing or
            # unreadable tool has a distinct identity and cannot look current.
            tool["digest"] = "<unavailable>"
    inputs = []
    for relative in _SETUP_INPUTS:
        path = checkout.root / relative
        try:
            stamp = path.lstat()
        except FileNotFoundError:
            continue
        read_root = checkout.root
        read_relative = relative
        if stat.S_ISLNK(stamp.st_mode):
            resolved = Path(os.path.realpath(path))
            try:
                target_stamp = resolved.lstat()
            except (FileNotFoundError, OSError):
                raise _problem("state-unavailable",
                               "setup tool/lock fingerprint is unavailable",
                               phase="setup") from None
            if not stat.S_ISREG(target_stamp.st_mode):
                continue
            read_root = resolved.parent
            read_relative = resolved.name
        elif not stat.S_ISREG(stamp.st_mode):
            continue
        try:
            data = files.read_regular(read_root, read_relative, 16 * 1024 * 1024)
        except (C.Problem, OSError):
            raise _problem("state-unavailable",
                           "setup tool/lock fingerprint is unavailable",
                           phase="setup") from None
        inputs.append({"path": relative, "digest": hashlib.sha256(data).hexdigest(),
                       "size": len(data)})
    payload = {
        "argv": list(setup.argv),
        "required_paths": list(setup.required_paths),
        "tool": tool,
        "inputs": inputs,
    }
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _setup_marker_dir(domain: C.DomainPaths,
                      checkout: C.CheckoutIdentity,
                      *, create: bool) -> Path | None:
    parent = Path(domain.root) / "checkouts"
    if create:
        parent = files.ensure_private_dir(Path(domain.root), "checkouts")
        return files.ensure_private_dir(parent, checkout.checkout_id)
    try:
        parent.lstat()
    except FileNotFoundError:
        return None
    files.validate_private_dir(parent)
    directory = parent / checkout.checkout_id
    try:
        directory.lstat()
    except FileNotFoundError:
        return None
    files.validate_private_dir(directory)
    return directory


def _stored_setup_fingerprint(domain: C.DomainPaths,
                              checkout: C.CheckoutIdentity) -> str | None:
    directory = _setup_marker_dir(domain, checkout, create=False)
    if directory is None:
        return None
    marker = directory / _SETUP_MARKER_NAME
    try:
        marker.lstat()
    except FileNotFoundError:
        return None
    files.validate_private_file(marker)
    try:
        value = json.loads(files.read_regular(
            directory, _SETUP_MARKER_NAME, _SETUP_MARKER_MAX_BYTES).decode("utf-8"))
    except (C.Problem, OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError):
        return "<invalid>"
    if (not isinstance(value, dict)
            or value.get("version") != 1
            or value.get("checkout_id") != checkout.checkout_id
            or value.get("project_id") != checkout.project_id
            or not isinstance(value.get("fingerprint"), str)
            or len(value["fingerprint"]) != 64):
        return "<invalid>"
    return value["fingerprint"]


def _record_setup_fingerprint(domain: C.DomainPaths,
                              checkout: C.CheckoutIdentity,
                              fingerprint: str) -> None:
    directory = _setup_marker_dir(domain, checkout, create=True)
    assert directory is not None
    payload = json.dumps({
        "version": 1,
        "checkout_id": checkout.checkout_id,
        "project_id": checkout.project_id,
        "fingerprint": fingerprint,
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")
    files.publish_atomic(directory, _SETUP_MARKER_NAME, payload)


def _finish_setup(domain: C.DomainPaths, config: C.Config,
                  checkout: C.CheckoutIdentity, before: str) -> C.Reason | None:
    """Validate a completed setup: required paths, fingerprint, record.

    Shared by the execution gate and :func:`run_setup_only` so both map
    fingerprint and record failures to ``state-unavailable`` (or
    ``changed-during-run``) instead of propagating them.
    """
    issue = _required_paths_issue(config, checkout)
    if issue is not None:
        return _reason(
            "state-unavailable",
            f"declared setup completed but {issue}",
        )
    try:
        after = _setup_fingerprint(config, checkout)
    except (C.Problem, OSError):
        return _reason(
            "state-unavailable",
            "setup tool/lock fingerprint could not be revalidated",
        )
    if after != before:
        return _reason(
            "changed-during-run",
            "setup tool/lock inputs changed during setup",
        )
    try:
        _record_setup_fingerprint(domain, checkout, after)
    except (C.Problem, OSError):
        return _reason(
            "state-unavailable",
            "setup fingerprint state could not be recorded",
        )
    return None


def _required_setup_state(config: C.Config,
                          checkout: C.CheckoutIdentity,
                          domain: C.DomainPaths) -> str | None:
    """Return a bounded missing/stale reason, or None when setup is current."""
    if config.setup is None:
        return None
    issue = _required_paths_issue(config, checkout)
    current = _setup_fingerprint(config, checkout)
    stored = _stored_setup_fingerprint(domain, checkout)
    if issue is not None:
        return issue
    if stored is None:
        return "required setup fingerprint baseline is stale or absent"
    if stored == "<invalid>" or stored != current:
        return "required setup paths are stale for the current tool/lock inputs"
    return None


def setup_blocker(domain: C.DomainPaths, config: C.Config) -> str | None:
    """Bounded missing/stale setup reason, or None when no setup run is due.

    Read-only: never executes setup. Init smoke uses it to skip with the
    exact setup command instead of installing silently.
    """
    if not isinstance(domain, C.DomainPaths) or not isinstance(config, C.Config):
        raise TypeError("setup_blocker requires DomainPaths and Config")
    if config.setup is None:
        return None
    try:
        checkout = _checkout(config)
    except C.Problem:
        return "setup state cannot be determined"
    return _required_setup_state(config, checkout, domain)


def _setup_prepared(config: C.Config, checkout: C.CheckoutIdentity,
                    request: C.RunRequest, prepared: C.PreparedRun,
                    domain: C.DomainPaths,
                    grant: C.Grant, attempt: C.AttemptIdentity) -> C.PreparedRun | None:
    """Build the declared setup child, if required, without running it."""
    if config.setup is None:
        return None
    reason = _required_setup_state(config, checkout, domain)
    if reason is None:
        return None
    if request.no_setup:
        raise _problem("unsupported-capability",
                       f"{reason}; --no-setup forbids required setup",
                       phase="setup")
    setup = config.setup
    identity = (
        ("PTEST_PROJECT_ID", checkout.project_id),
        ("PTEST_CHECKOUT_ID", checkout.checkout_id),
        ("PTEST_RUN_ID", grant.run_id),
        ("PTEST_ATTEMPT_ID", attempt.attempt_id),
        ("PTEST_WORKER_ID", "w000"),
        ("PTEST_RESOURCE_PREFIX", attempt.resource_prefix),
    )
    return C.PreparedRun(
        argv=setup.argv,
        cwd=checkout.root,
        env_updates=identity,
        capability=prepared.capability,
        summary=C.summarize_command(
            config.runner.kind, C.Mode.SCOPED, setup.argv,
            workers=grant.slots, provenance=("declared-setup",)),
    )


def _attempt(grant: C.Grant, checkout: C.CheckoutIdentity) -> C.AttemptIdentity:
    return _attempt_identity(grant, checkout, "a001")


def _attempt_identity(grant: C.Grant, checkout: C.CheckoutIdentity,
                      attempt_id: str, *, workers: int | None = None) -> C.AttemptIdentity:
    worker_count = grant.slots if workers is None else workers
    prefix = f"pt_{checkout.checkout_id[:8]}_{grant.run_id}_{attempt_id}_w000"
    return C.AttemptIdentity(run_id=grant.run_id, attempt_id=attempt_id,
                             resource_prefix=prefix, worker_count=worker_count)


def _result(*, run_id: str, checkout: C.CheckoutIdentity, request: C.RunRequest,
            plan: C.Plan, command: C.CommandSummary, status: C.Status,
            phase: str, started: str, runner_code: int | None,
            exit_code: int, origin: str, signal_number: int | None = None,
            granted: C.Grant | None = None, reasons: tuple = (),
            attempt: C.AttemptResult | None = None,
            attempts_extra: tuple = (),
            limitations: tuple = (), input_before: C.InputSnapshot | None = None,
            input_after: C.InputSnapshot | None = None,
            source_valid: bool = False,
            queue_s: float | None = None, setup_s: float | None = None,
            execution_s: float | None = None,
            finalization_s: float | None = None) -> C.RunResult:
    attempts = tuple(attempts_extra) + (() if attempt is None else (attempt,))
    timings = C.Timings(queue_s=queue_s, execution_s=execution_s,
                         setup_s=setup_s, finalization_s=finalization_s)
    return C.RunResult(
        run_id=run_id, project_id=checkout.project_id,
        checkout_id=checkout.checkout_id, mode=request.mode, status=status,
        phase=phase, started_at=started, finished_at=_iso_now(), plan=plan,
        command=command,
        granted_workers=None if granted is None else granted.slots,
        memory_estimate_mb=None if granted is None else granted.memory_estimate_mb,
        reserved_memory_mb=None if granted is None else granted.reserved_memory_mb,
        runner_exit_code=runner_code, exit_code=exit_code,
        exit_origin=origin, signal=signal_number, source_valid=source_valid,
        full_gate_eligible=False, baseline_published=False, counts=None,
        timings=timings, attempts=attempts, reasons=tuple(reasons),
        limitations=(_reason("unsupported-capability",
                             "command execution has no inventory or verified runtime identity"),
                     *((_reason("unsupported-capability",
                                "pytest full refuses collected-item drops after the final inventory and permits cooperative setup skips; inventory is not complete"),)
                       if request.mode is C.Mode.FULL and command.kind is C.RunnerKind.PYTEST else ()),
                     *tuple(limitations)),
        input_before=input_before, input_after=input_after,
        selection=request.selection,
    )


def _unknown_snapshot(problem: C.Problem | None = None) -> C.InputSnapshot:
    code = "unknown-input" if problem is None else problem.code
    return C.InputSnapshot(
        digest=None, compatibility=None, head=None, clean=False,
        limitations=(_reason(code, "source snapshot is unavailable"),),
    )


def _capture_source(domain: C.DomainPaths, config: C.Config,
                    request: C.RunRequest, *, ensure_key: bool,
                    execution_tier: C.ExecutionTier = C.ExecutionTier.BASIC_SERIAL,
                    runtime_identity: str | None = None,
                    baseline: C.Baseline | None = None) -> C.InputSnapshot:
    """Capture typed source evidence without making it an execution blocker."""
    def normalize(snapshot_item: C.InputSnapshot) -> C.InputSnapshot:
        if snapshot_item.limitations:
            return snapshot_item
        if snapshot_item.digest is None or snapshot_item.compatibility is None:
            return replace(
                snapshot_item,
                limitations=(_reason("unknown-input", "source identity is incomplete"),),
            )
        return snapshot_item

    snapshot_kwargs = {}
    if not isinstance(execution_tier, C.ExecutionTier):
        raise TypeError("execution_tier must be an ExecutionTier")
    # The execution-only basic_serial tier intentionally uses the historical
    # full-content digest. Selection policy is not an execution-tier signal.
    if (config.runner.kind is C.RunnerKind.PYTEST and request.mode is C.Mode.FULL
            and execution_tier is C.ExecutionTier.BASIC_SERIAL):
        snapshot_kwargs["pytest_full_outputs"] = True
    if runtime_identity is not None:
        snapshot_kwargs["runtime_identity"] = runtime_identity

    if ensure_key:
        try:
            source.ensure_fingerprint_key(domain)
        except (C.Problem, OSError) as exc:
            problem = exc if isinstance(exc, C.Problem) else None
            try:
                return normalize(source.snapshot(domain, config, baseline, request.base,
                                                 **snapshot_kwargs))
            except (C.Problem, OSError):
                return _unknown_snapshot(problem)
    try:
        return normalize(source.snapshot(domain, config, baseline, request.base,
                                         **snapshot_kwargs))
    except (C.Problem, OSError):
        return _unknown_snapshot()


def _source_limitations(*snapshots: C.InputSnapshot | None) -> tuple[C.Reason, ...]:
    return _unique_reasons(tuple(limitation for item in snapshots if item is not None
                                 for limitation in item.limitations))


def _unique_reasons(reasons: tuple[C.Reason, ...]) -> tuple[C.Reason, ...]:
    seen = set()
    result = []
    for reason in reasons:
        marker = (reason.code, reason.message, reason.paths)
        if marker not in seen:
            seen.add(marker)
            result.append(reason)
    return tuple(result)


def _changed_path_classes(before: C.InputSnapshot, after: C.InputSnapshot) -> tuple[str, ...]:
    """Summarize recorded changes only; never rescan or disclose their paths."""
    old = {item.path: item for item in before.files}
    new = {item.path: item for item in after.files}
    changed = {path for path in old.keys() | new.keys() if old.get(path) != new.get(path)}
    classified, classes = set(), set()
    for snapshot_item in (before, after):
        for change in snapshot_item.changes:
            paths = {change.old, change.new} & changed
            if not paths:
                continue
            if change.kind in {"untracked", "ignored"}:
                classes.add(change.kind)
            elif change.kind in {"added", "modified", "deleted", "renamed", "mode", "raw"}:
                classes.add("tracked")
            else:
                classes.add("unclassified")
            classified.update(paths)
    # Declared ignored inputs and non-file influences need not have Change
    # records. Missing class evidence is uncertainty, never a guessed class.
    if changed - classified or not classes:
        classes.add("unclassified")
    return tuple(sorted(classes))


def _source_invalidation(before: C.InputSnapshot,
                         after: C.InputSnapshot) -> C.Reason | None:
    if before.digest is None:
        return None
    if after.digest is None or (before.compatibility is not None and after.compatibility is None):
        return _reason("unknown-input",
                       "final source identity is unavailable; verify the final input state")
    if (before.digest != after.digest or
            (before.compatibility is not None and before.compatibility != after.compatibility)):
        changed = _changed_path_classes(before, after)
        if (changed == ("ignored",) and before.digest != after.digest
                and before.compatibility == after.compatibility):
            # Gitignored paths are not source: tests and setup write logs,
            # coverage data and caches there (fastapi: coverage/, log.txt;
            # husky's .husky/_). Tracked and untracked changes still count.
            return None
        classes = ", ".join(changed)
        return _reason("changed-during-run",
                       "relevant source inputs changed during execution; "
                       f"path classes: {classes}; verify the final input state")
    return None


def _source_valid(before: C.InputSnapshot | None,
                  after: C.InputSnapshot | None) -> bool:
    if before is None or after is None:
        return False
    return bool(
        before.digest is not None and after.digest is not None
        and before.compatibility is not None and after.compatibility is not None
        and before.compatibility == after.compatibility
        and before.digest == after.digest
        and not before.limitations and not after.limitations
    )


def _source_complete(snapshot: C.InputSnapshot | None) -> bool:
    """Check one authenticated snapshot without comparing it to itself."""
    return bool(
        snapshot is not None and snapshot.digest is not None
        and snapshot.compatibility is not None and not snapshot.limitations
    )


def _probe_scope_path(config: C.Config, options: C.ProbeOptions) -> Path:
    """Resolve one declared local probe scope without following symlinks."""
    checkout = _checkout(config)
    relative = options.scope
    if (not relative or relative.startswith(("/", "\\"))
            or "\\" in relative
            or any(part in {"", ".", ".."} for part in relative.split("/"))):
        raise _problem("unsafe-path", "probe scope must be a project-relative path")
    if not any(
            relative == root or relative.startswith(root + "/")
            for root in config.runner.test_roots):
        raise _problem("unsafe-path", "probe scope is outside declared test roots")
    candidate = checkout.root / relative
    cursor = checkout.root
    for part in relative.split("/"):
        cursor = cursor / part
        try:
            stamp = cursor.lstat()
        except FileNotFoundError:
            raise _problem("unsafe-path", "probe scope does not exist") from None
        except OSError:
            raise _problem("state-unavailable", "probe scope cannot be verified") from None
        if stat.S_ISLNK(stamp.st_mode):
            raise _problem("unsafe-path", "probe scope crosses a symlink")
    if not candidate.is_file() and not candidate.is_dir():
        raise _problem("unsafe-path", "probe scope is not a file or directory")
    return candidate


class _Signals:
    def __init__(self) -> None:
        self.number: int | None = None

    def handler(self, signum, _frame) -> None:
        if self.number is None:
            self.number = int(signum)

    @property
    def guard_signal(self) -> int | None:
        """The cancellation the guard protocol carries for ``number``.

        The cancel frame admits only SIGINT and SIGTERM. Only ``exclusive``
        also traps SIGHUP (its caller's terminal went away), and forwards
        it as SIGTERM; every other signal is forwarded unchanged.
        """
        if self.number == signal.SIGHUP:
            return int(signal.SIGTERM)
        return self.number


class _Frames:
    """Receive and authenticate one bounded guard frame at a time."""

    def __init__(self, peer: socket.socket, grant: C.Grant,
                 launched: C.ProcessIdentity | None,
                 expected_report_name: str | None = None,
                 expect_setup: bool = False):
        self.peer = peer
        self.grant = grant
        self.launched = launched
        self.expected_report_name = expected_report_name
        self.expect_setup = expect_setup
        self.pending = bytearray()
        self.eof = False
        self.invalid: C.Problem | None = None
        self.registered = False
        self.ready: dict | None = None
        self.decision_sent = False
        self.decision_reason: C.Reason | None = None
        self.setup_phase = False
        self.setup_facts: dict | None = None
        self.phase = False
        self.facts: dict | None = None
        self.draining = False
        self.cancel_sent = False
        self.setup_started_at: float | None = None
        self.setup_elapsed_s: float | None = None
        # The same bound the guard watchdog uses (manifest value, R42a).
        self.decision_timeout_s = _DECISION_TIMEOUT_S.get()

    def _fail(self, message: str) -> None:
        if self.invalid is None:
            self.invalid = _problem("protocol-mismatch", message, phase="guard")

    def _accept(self, frame: C.ControlFrame) -> None:
        if frame.run_id != self.grant.run_id or frame.nonce != self.grant.nonce:
            self._fail("guard frame identity does not match the grant")
            return
        if frame.kind == "registered":
            if (self.registered or self.ready is not None or self.phase
                    or self.setup_phase or self.setup_facts is not None
                    or self.facts is not None or self.draining):
                self._fail("registered frame was duplicated or out of order")
                return
            try:
                identity = C.ProcessIdentity(**frame.payload["guard"])
            except (TypeError, ValueError):
                self._fail("registered guard identity is invalid")
                return
            if self.launched is None or identity != self.launched:
                self._fail("registered guard identity does not match the launch")
                return
            self.registered = True
            return
        if frame.kind == "attempt-ready":
            if (not self.registered or self.ready is not None or self.phase
                    or self.facts is not None or self.draining):
                self._fail("attempt-ready frame was duplicated or out of order")
                return
            if (self.setup_facts is not None and
                    (self.setup_facts["phase"] != "setup"
                     or self.setup_facts["attempt_id"] != "a001"
                     or self.setup_facts["raw_exit_code"] != 0
                     or self.setup_facts["problem"] is not None)):
                self._fail("execution attempt followed unsuccessful setup")
                return
            if self.setup_phase and self.setup_facts is None:
                self._fail("execution attempt preceded setup facts")
                return
            if self.expect_setup and (not self.setup_phase or self.setup_facts is None):
                self._fail("execution attempt preceded expected setup")
                return
            if (frame.payload["attempt_id"] != "a001"
                    or frame.payload["previous_attempt_id"] is not None
                    or frame.payload["generation"] != self.grant.generation
                    or frame.payload["deadline_monotonic"] <= time.monotonic()
                    or frame.payload["deadline_monotonic"] > (
                        time.monotonic()
                        + self.decision_timeout_s + _FRAME_TIMEOUT_S)):
                self._fail("attempt-ready frame does not match the command attempt")
                return
            self.ready = dict(frame.payload)
            return
        if frame.kind == "phase":
            phase = frame.payload["phase"]
            if phase == "setup":
                if (not self.expect_setup or not self.registered or self.setup_phase
                        or self.setup_facts is not None or self.phase
                        or self.facts is not None or self.draining
                        or frame.payload["attempt_id"] != "a001"):
                    self._fail("setup phase frame was out of order")
                    return
                self.setup_phase = True
                self.setup_started_at = time.monotonic()
                return
            if (self.ready is None or not self.decision_sent or self.phase
                    or self.facts is not None or self.draining
                    or self.decision_reason is not None):
                self._fail("phase frame was out of order")
                return
            if (phase != "execution" or frame.payload["attempt_id"] != "a001"):
                self._fail("phase frame does not match the command attempt")
                return
            self.phase = True
            return
        if frame.kind == "runner-facts":
            phase = frame.payload["phase"]
            if phase == "setup":
                if (not self.setup_phase or self.setup_facts is not None
                        or self.phase or self.facts is not None or self.draining
                        or frame.payload["attempt_id"] != "a001"
                        or frame.payload["report_name"] is not None):
                    self._fail("setup runner facts were out of order")
                    return
                self.setup_facts = dict(frame.payload)
                if self.setup_started_at is not None:
                    self.setup_elapsed_s = max(
                        0.0, time.monotonic() - self.setup_started_at)
                return
            if not self.phase or self.facts is not None or self.draining:
                self._fail("runner facts were duplicated or out of order")
                return
            if (frame.payload["attempt_id"] != "a001"
                    or phase != "execution"
                    or frame.payload["report_name"] != self.expected_report_name):
                self._fail("runner facts do not match the command attempt")
                return
            self.facts = dict(frame.payload)
            return
        if frame.kind == "draining":
            handoff_complete = (
                self.facts is not None
                or (self.setup_facts is not None and not self.phase)
                or (self.cancel_sent and self.ready is not None
                    and not self.phase and self.facts is None)
                or (self.ready is not None and self.decision_sent
                    and self.decision_reason is not None and not self.phase)
            )
            if (not handoff_complete or self.draining or
                    frame.payload["provisional_artifact_id"] is not None):
                self._fail("draining frame was duplicated or out of order")
                return
            self.draining = True
            return
        self._fail("caller-only control frame received from guard")

    def drain(self) -> None:
        if self.eof or self.invalid is not None:
            return
        try:
            while True:
                piece = self.peer.recv(65536)
                if not piece:
                    self.eof = True
                    if self.pending:
                        self._fail("guard control frame was truncated")
                    return
                self.pending.extend(piece)
                while len(self.pending) >= 4:
                    size = int.from_bytes(self.pending[:4], "big")
                    if size > C.CONTROL_FRAME_MAX_BYTES:
                        self._fail("guard control frame exceeds its bound")
                        return
                    if len(self.pending) < size + 4:
                        break
                    raw = bytes(self.pending[:size + 4])
                    del self.pending[:size + 4]
                    try:
                        frame = C.decode_control_frame(raw,
                                                       expected_nonce=self.grant.nonce)
                    except C.Problem:
                        self._fail("guard control frame failed authentication")
                        return
                    self._accept(frame)
                    if self.invalid is not None:
                        return
        except (BlockingIOError, InterruptedError):
            return
        except (OSError, ValueError, TypeError):
            self._fail("guard control channel failed")


class _CompoundFrames(_Frames):
    """Controller-side frame state for the ordered multi-attempt guard."""

    def __init__(self, peer: socket.socket, grant: C.Grant,
                 launched: C.ProcessIdentity | None,
                 expected_reports: dict[str, str],
                 expect_setup: bool = False):
        super().__init__(peer, grant, launched, None, expect_setup)
        self.expected_reports = dict(expected_reports)
        self.expected_attempts = tuple(sorted(expected_reports))
        self.ready_by_attempt: dict[str, dict] = {}
        self.facts_by_attempt: dict[str, dict] = {}
        self.phase_by_attempt: set[str] = set()
        self.decision_reasons: dict[str, C.Reason | None] = {}
        self.previous_attempt: str | None = None

    def _accept(self, frame: C.ControlFrame) -> None:
        if frame.run_id != self.grant.run_id or frame.nonce != self.grant.nonce:
            self._fail("guard frame identity does not match the grant")
            return
        if frame.kind == "registered":
            if self.registered or self.draining:
                self._fail("registered frame was duplicated or out of order")
                return
            try:
                identity = C.ProcessIdentity(**frame.payload["guard"])
            except (TypeError, ValueError):
                self._fail("registered guard identity is invalid")
                return
            if self.launched is None or identity != self.launched:
                self._fail("registered guard identity does not match the launch")
                return
            self.registered = True
            return
        if frame.kind == "attempt-ready":
            attempt_id = frame.payload["attempt_id"]
            expected_index = len(self.ready_by_attempt)
            expected_id = self.expected_attempts[expected_index] if expected_index < len(self.expected_attempts) else None
            if (not self.registered or self.ready is not None and self.decision_sent
                    or self.phase or self.draining or attempt_id != expected_id
                    or frame.payload["previous_attempt_id"] != self.previous_attempt
                    or frame.payload["generation"] != self.grant.generation
                    or frame.payload["deadline_monotonic"] <= time.monotonic()
                    or frame.payload["deadline_monotonic"] > time.monotonic() + self.decision_timeout_s + _FRAME_TIMEOUT_S):
                self._fail("attempt-ready frame does not match the compound attempt")
                return
            if self.setup_facts is not None and (
                    self.setup_facts["raw_exit_code"] != 0
                    or self.setup_facts["problem"] is not None):
                self._fail("execution attempt followed unsuccessful setup")
                return
            if self.expect_setup and (not self.setup_phase or self.setup_facts is None):
                self._fail("execution attempt preceded expected setup")
                return
            self.ready = dict(frame.payload)
            self.ready_by_attempt[attempt_id] = dict(frame.payload)
            self.decision_sent = False
            self.decision_reason = None
            self.phase = False
            self.facts = None
            return
        if frame.kind == "phase":
            phase = frame.payload["phase"]
            attempt_id = frame.payload["attempt_id"]
            if phase == "setup":
                if (not self.expect_setup or not self.registered or self.setup_phase
                        or self.setup_facts is not None or self.phase
                        or attempt_id != "a001"):
                    self._fail("setup phase frame was out of order")
                    return
                self.setup_phase = True
                self.setup_started_at = time.monotonic()
                return
            if (attempt_id not in self.ready_by_attempt or not self.decision_sent
                    or self.decision_reason is not None or self.phase
                    or self.facts is not None or phase != "execution"):
                self._fail("execution phase frame was out of order")
                return
            self.phase = True
            self.phase_by_attempt.add(attempt_id)
            return
        if frame.kind == "runner-facts":
            phase = frame.payload["phase"]
            attempt_id = frame.payload["attempt_id"]
            if phase == "setup":
                if (not self.setup_phase or self.setup_facts is not None
                        or self.phase or attempt_id != "a001"
                        or frame.payload["report_name"] is not None):
                    self._fail("setup runner facts were out of order")
                    return
                self.setup_facts = dict(frame.payload)
                self.setup_elapsed_s = max(0.0, time.monotonic() - self.setup_started_at) if self.setup_started_at is not None else None
                return
            if (attempt_id not in self.ready_by_attempt or attempt_id not in self.phase_by_attempt
                    or self.facts is not None or phase != "execution"
                    or frame.payload["report_name"] != self.expected_reports.get(attempt_id)):
                self._fail("runner facts do not match the compound attempt")
                return
            self.facts = dict(frame.payload)
            self.facts_by_attempt[attempt_id] = dict(frame.payload)
            self.phase = False
            self.previous_attempt = attempt_id
            self.decision_sent = False
            self.ready = None
            return
        if frame.kind == "draining":
            observed_all = len(self.facts_by_attempt) == len(self.expected_attempts)
            stopped = self.decision_reason is not None and self.ready is not None and not self.phase
            cancelled = self.cancel_sent and self.ready is not None and not self.phase
            setup_only = self.setup_facts is not None and not self.ready_by_attempt
            if (not (observed_all or stopped or cancelled or setup_only)
                    or self.draining or frame.payload["provisional_artifact_id"] is not None):
                self._fail("draining frame was duplicated or out of order")
                return
            self.draining = True
            return
        self._fail("caller-only control frame received from guard")

    def drain(self) -> None:
        if self.eof or self.invalid is not None:
            return
        try:
            while True:
                piece = self.peer.recv(65536)
                if not piece:
                    self.eof = True
                    if self.pending:
                        self._fail("guard control frame was truncated")
                    return
                self.pending.extend(piece)
                while len(self.pending) >= 4:
                    size = int.from_bytes(self.pending[:4], "big")
                    if size > C.CONTROL_FRAME_MAX_BYTES:
                        self._fail("guard control frame exceeds its bound")
                        return
                    if len(self.pending) < size + 4:
                        break
                    raw = bytes(self.pending[:size + 4])
                    del self.pending[:size + 4]
                    try:
                        frame = C.decode_control_frame(raw, expected_nonce=self.grant.nonce)
                    except C.Problem:
                        self._fail("guard control frame failed authentication")
                        return
                    self._accept(frame)
                    if self.invalid is not None:
                        return
        except (BlockingIOError, InterruptedError):
            return
        except (OSError, ValueError, TypeError):
            self._fail("guard control channel failed")


def _send_cancel(peer: socket.socket, grant: C.Grant, signum: int) -> bool:
    try:
        frame = C.ControlFrame(protocol=C.GUARD_PROTOCOL_VERSION,
                               run_id=grant.run_id,
                               nonce=grant.nonce, kind="cancel",
                               payload={"signal": signum})
        peer.sendall(C.encode_control_frame(frame))
        return True
    except (OSError, C.Problem):
        return False


def _send_attempt_decision(peer: socket.socket, grant: C.Grant,
                           frames: _Frames,
                           reason: C.Reason | None) -> bool:
    if frames.ready is None or frames.decision_sent:
        return False
    action = "continue" if reason is None else "stop"
    payload = {
        "attempt_id": frames.ready["attempt_id"],
        "generation": frames.ready["generation"],
        "gate_token": frames.ready["gate_token"],
        "action": action,
        "reason": None if reason is None else reason.code,
    }
    try:
        frame = C.ControlFrame(
            protocol=C.GUARD_PROTOCOL_VERSION,
            run_id=grant.run_id,
            nonce=grant.nonce,
            kind="attempt-decision",
            payload=payload,
        )
        peer.sendall(C.encode_control_frame(frame))
    except (OSError, C.Problem, TypeError, ValueError):
        frames._fail("attempt decision could not be delivered")
        return False
    frames.decision_sent = True
    frames.decision_reason = reason
    if isinstance(frames, _CompoundFrames):
        frames.decision_reasons[frames.ready["attempt_id"]] = reason
    return True


def _launch_guard(domain: C.DomainPaths, grant: C.Grant,
                  prepared: C.PreparedRun | tuple[C.PreparedRun, ...],
                  setup: C.PreparedRun | None = None) -> tuple[subprocess.Popen, socket.socket,
                                                               _Frames]:
    attempts = prepared if isinstance(prepared, tuple) else (prepared,)
    attempt_ids = tuple(f"a{index:03d}" for index in range(1, len(attempts) + 1))
    manifest = C.LaunchManifest(
        protocol=C.GUARD_PROTOCOL_VERSION,
        domain=domain, grant=grant, setup=setup,
        attempts=attempts, attempt_ids=attempt_ids,
        setup_timeout_s=C.DEFAULT_SETUP_TIMEOUT_S,
        attempt_timeout_s=None,
        compound_timeout_s=_COMPOUND_TIMEOUT_S.get(),
        compound_timeout_source=_COMPOUND_TIMEOUT_SOURCE.get(),
        stall_timeout_s=_STALL_TIMEOUT_S.get(),
        attempt_decision_timeout_s=_DECISION_TIMEOUT_S.get(),
        exclusive=_EXCLUSIVE.get(),
    )
    lease_fd = leases.held_fd(Path(domain.root), grant.run_id)
    if lease_fd is None:
        raise C.Problem(code="ownership-uncertain",
                        message="run lease is not held by this process",
                        phase="execution", retryable=False)
    guard_peer, controller = socket.socketpair()
    manifest_read, manifest_write = os.pipe()
    process: subprocess.Popen | None = None
    try:
        launched = platform.process_identity
        process = subprocess.Popen(
            (os.fspath(Path(sys.executable)), "-c", _GUARD_SCRIPT,
             str(guard_peer.fileno()), str(manifest_read), str(lease_fd)),
            close_fds=True, pass_fds=(guard_peer.fileno(), manifest_read, lease_fd),
            start_new_session=True,
            env={name: value for name, value in os.environ.items()
                 if not name.startswith("PTEST_")
                 or name in _GUARD_ENV_ALLOWLIST},
        )
        guard_peer.close()
        os.close(manifest_read)
        manifest_read = -1
        payload = C.encode_launch_manifest(manifest)
        view = memoryview(payload)
        while view:
            written = os.write(manifest_write, view)
            view = view[written:]
        os.close(manifest_write)
        manifest_write = -1
        controller.setblocking(False)
        launched_identity = launched(process.pid)
        if len(attempts) > 1:
            expected_reports = {
                attempt_id: prepared_item.report_path.name
                for attempt_id, prepared_item in zip(attempt_ids, attempts, strict=True)
                if prepared_item.report_path is not None
            }
            return process, controller, _CompoundFrames(
                controller, grant, launched_identity, expected_reports,
                expect_setup=setup is not None,
            )
        return process, controller, _Frames(
            controller, grant, launched_identity,
            None if attempts[0].report_path is None else attempts[0].report_path.name,
            expect_setup=setup is not None,
        )
    except BaseException:
        if process is not None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
        guard_peer.close()
        controller.close()
        for fd in (manifest_read, manifest_write):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        raise


def _run_guard(domain: C.DomainPaths, grant: C.Grant,
               prepared: C.PreparedRun, signals: _Signals,
               decide: Callable[[], C.Reason | None],
               setup: C.PreparedRun | None = None) -> tuple[int, _Frames,
                                                              float]:
    process, control, frames = _launch_guard(domain, grant, prepared, setup)
    started = time.monotonic()
    cancel_sent = False
    try:
        while process.poll() is None:
            if signals.number is not None and not cancel_sent:
                cancel_sent = _send_cancel(control, grant, signals.guard_signal)
                frames.cancel_sent = cancel_sent
            wait = _POLL_S
            ready, _, _ = select.select([control], [], [], wait)
            if ready:
                frames.drain()
            if (frames.ready is not None and not frames.decision_sent
                    and frames.invalid is None and signals.number is None):
                try:
                    reason = decide()
                except BaseException:
                    reason = _reason(
                        "state-unavailable",
                        "source identity could not be revalidated at launch")
                _send_attempt_decision(control, grant, frames, reason)
            if frames.invalid is not None and not cancel_sent:
                cancel_sent = _send_cancel(control, grant, signal.SIGTERM)
        process.wait()
        # The guard closes its end in finally.  Drain already queued frames and
        # require EOF/truncation evidence before finalization.
        deadline = time.monotonic() + _FRAME_TIMEOUT_S
        while not frames.eof and frames.invalid is None and time.monotonic() < deadline:
            ready, _, _ = select.select([control], [], [], min(_POLL_S, deadline - time.monotonic()))
            if ready:
                frames.drain()
            elif process.poll() is not None:
                frames.drain()
        return int(process.returncode), frames, time.monotonic() - started
    finally:
        control.close()


def _cancel_result(run_id: str, checkout: C.CheckoutIdentity,
                   request: C.RunRequest, plan: C.Plan, command: C.CommandSummary,
                   signal_number: int, queue_s: float) -> C.RunResult:
    return _result(run_id=run_id, checkout=checkout, request=request, plan=plan,
                   command=command, status=C.Status.CANCELLED, phase="admission",
                   started=_iso_now(), runner_code=None,
                   exit_code=128 + signal_number, origin="signal",
                   signal_number=signal_number, queue_s=queue_s)


def _attempt_facts(frames: _Frames) -> tuple[int | None, C.Problem | None]:
    """The execution attempt's raw exit code and guard problem, if reported."""
    if frames.facts is None:
        return None, None
    problem = frames.facts["problem"]
    return (frames.facts["raw_exit_code"],
            None if problem is None else C.Problem(**problem))


def _command_handoffs(frames: _Frames) -> tuple[bool, bool]:
    """The (continued, cancelled) handoffs of a one-attempt command guard.

    Continued: the attempt was released, entered execution and reported
    its facts. Cancelled: a cancel reached the guard after attempt-ready,
    before the attempt started. Callers with setup or a launch gate add
    their own handoffs before ``_handoff_valid``.
    """
    continued = (frames.ready is not None and frames.decision_sent
                 and frames.phase and frames.facts is not None)
    cancelled = (frames.cancel_sent and frames.ready is not None
                 and not frames.phase and frames.facts is None)
    return continued, cancelled


def _handoff_valid(frames: _Frames, handoff: bool) -> bool:
    """A complete, authenticated guard protocol around a known handoff."""
    return (frames.invalid is None and frames.registered and handoff
            and frames.draining and frames.eof)


def _attempt_failure(raw: int | None, raw_guard: int,
                     guard_problem: C.Problem | None,
                     signal_number: int | None, *,
                     stopped_at_gate: bool = False,
                     stall_dumps_printed: int = 0,
                     ) -> tuple[bool, C.Reason | None]:
    """Whether the guard's attempt facts make the run incomplete, and why.

    A missing executable is incomplete only when the runner nevertheless
    reported an exit; any other guard problem, a missing exit (unless the
    launch gate stopped the attempt) or an abnormal guard exit without a
    cancellation is incomplete. Returns (incomplete, reason or None).
    """
    if guard_problem is not None:
        if guard_problem.code == "missing-executable":
            return raw is not None, _reason(
                "missing-executable", "runner could not be launched")
        message = guard_problem.message
        if guard_problem.code == "post-test-stall":
            message = _stall_reason_message(message, stall_dumps_printed)
        return True, _reason(guard_problem.code, message)
    if ((raw is None and not stopped_at_gate)
            or (raw_guard != 0 and signal_number is None)):
        return True, _reason(
            "state-unavailable", "guard execution did not complete normally")
    return False, None


def _outcome(raw: int | None, cancellation: int | None,
             guard_problem: C.Problem | None, incomplete: bool
             ) -> tuple[C.Status, int, str, int | None]:
    """One precedence rule for all post-launch results, including partial ones."""
    if (guard_problem is not None and guard_problem.code == "post-test-stall"
            and cancellation is None):
        # A stall verdict is never diluted by the native code: the tests
        # finished but the runner processes never exited.
        return C.Status.INCOMPLETE, 70, "ptest", None
    if (raw is not None and cancellation is not None
            and raw == 128 + cancellation and not incomplete):
        # The runner exited with the conventional code for the very signal
        # ptest cancelled the run with (vitest exits 130 on SIGINT): the run
        # was cancelled, not failed. The exit code stays the runner's.
        return C.Status.CANCELLED, raw, "signal", cancellation
    if raw is not None and raw > 0:
        return (C.Status.INCOMPLETE if incomplete else C.Status.FAILED,
                raw, "runner", None)
    if raw is not None and raw < 0 and guard_problem is None:
        return (C.Status.INCOMPLETE if incomplete else C.Status.FAILED,
                128 - raw, "signal", -raw)
    if guard_problem is not None and guard_problem.code == "missing-executable" and raw is None:
        return (C.Status.INCOMPLETE if incomplete else C.Status.FAILED,
                127, "runner", None)
    if cancellation is not None:
        return (C.Status.INCOMPLETE if incomplete else C.Status.CANCELLED,
                128 + cancellation, "signal", cancellation)
    if incomplete or raw is None:
        return C.Status.INCOMPLETE, 70, "ptest", None
    return C.Status.PASSED, 0, "runner", None


def _shadow_outcome(
        *, raw_codes: tuple[int | None, ...], gate_count: int,
        decision_reason: C.Reason | None = None,
        report_reason: C.Reason | None = None,
        handoff_complete: bool = True,
        cancellation: int | None = None,
        guard_problem: C.Problem | None = None,
        setup_raw: int | None = None,
        setup_problem: C.Problem | None = None,
        ) -> tuple[C.Status, int, str, int | None, int | None]:
    """Apply the ordinary raw/cancel/guard precedence to a compound run.

    The returned final tuple is ``status, exit_code, origin, signal,
    runner_exit_code``.  Raw runner codes stay distinct from shell-compatible
    final exits; the earliest nonzero raw code wins, otherwise the last
    observed raw code is retained.
    """
    observed = tuple(code for code in raw_codes if code is not None)
    ordered_codes = ((setup_raw,) if setup_raw is not None else ()) + observed
    first_failure = next((code for code in ordered_codes if code != 0), None)
    last_observed = ordered_codes[-1] if ordered_codes else None
    runner_code = (first_failure if first_failure is not None else last_observed)
    if setup_raw is None and setup_problem is None:
        runner_code = first_failure if first_failure is not None else (
            observed[-1] if observed else None)
    pre_execution_invalidation = (
        gate_count == 1 and not observed and decision_reason is not None
        and decision_reason.code in {"changed-during-run", "unknown-input"})
    if pre_execution_invalidation:
        return C.Status.NOT_RUN, 2, "ptest", None, None
    incomplete = bool(
        decision_reason is not None or report_reason is not None
        or not handoff_complete or guard_problem is not None
        or setup_problem is not None
        or (not raw_codes and setup_raw is None and cancellation is None))
    raw = first_failure if first_failure is not None else last_observed
    status, exit_code, origin, signal_number = _outcome(
        raw, cancellation, setup_problem or guard_problem, incomplete)
    if ((setup_raw is not None and setup_raw != 0)
            or setup_problem is not None):
        origin = "setup" if signal_number is None else origin
    return status, exit_code, origin, signal_number, runner_code


def _shadow_report_matches_guard(evidence: C.AttemptEvidence,
                                 guard_raw: int | None) -> bool:
    """Require native terminal facts to agree with authenticated guard facts."""
    return (evidence.result.raw_exit_code == guard_raw
            and evidence.result.final_exit_code == guard_raw)


def _guard_fact_problem(facts: dict | None) -> C.Problem | None:
    payload = None if facts is None else facts.get("problem")
    if payload is None:
        return None
    try:
        return C.Problem(**payload)
    except (TypeError, ValueError):
        return _problem("state-unavailable", "guard reported invalid runner facts",
                        phase="guard")


def _incomplete(result: C.RunResult, reason: C.Reason) -> C.RunResult:
    # The result already contains the centralized native/signal precedence.
    # A later publication/release failure may only replace a zero exit.
    code = result.exit_code or 70
    return replace(
        result, status=C.Status.INCOMPLETE, phase="finalization",
        exit_code=code, exit_origin=result.exit_origin if result.exit_code else "ptest",
        reasons=result.reasons + (reason,),
        attempts=tuple(
            attempt if (attempt.status is C.Status.NOT_RUN
                        or attempt.phase == "setup")
            else replace(
                attempt,
                status=C.Status.INCOMPLETE,
                final_exit_code=(
                    128 - attempt.raw_exit_code
                    if (attempt.raw_exit_code is not None
                        and attempt.raw_exit_code < 0)
                    else code),
            )
            for attempt in result.attempts),
    )


@dataclass
class _NextFacts:
    """Per-``execute`` facts the ``next:`` decision needs beyond the result.

    ``previous`` is the marker read once before anything is recorded;
    ``note`` is set by the pre-admission skip/join branches.
    """
    domain: C.DomainPaths | None = None
    config: C.Config | None = None
    checkout: C.CheckoutIdentity | None = None
    request: C.RunRequest | None = None
    scopes: str | None = None
    previous: str | None = None
    note: str | None = None


_NEXT_FACTS: contextvars.ContextVar[_NextFacts | None] = contextvars.ContextVar(
    "ptest_next_facts", default=None)


def _new_next_facts(domain, config, request) -> _NextFacts:
    """Facts for one ``execute`` call; never raises (A4)."""
    facts = _NextFacts(domain=domain, config=config, request=request)
    try:
        facts.checkout = _checkout(config)
        facts.scopes = next_action.scopes_digest(request.argv)
        if not request.setup_only:
            facts.previous = history.read_next_outcome(domain, facts.checkout)
    except Exception:
        pass
    return facts


def _next_input(result: C.RunResult, facts: _NextFacts) -> next_action.NextInput:
    request = facts.request
    key = (next_action.outcome_key(result, scopes=facts.scopes)
           if facts.scopes is not None else None)
    refusal = None
    if result.status is C.Status.PASSED and result.exit_code == 0:
        if _gate_refusal(result.plan, result.status, result.input_before,
                         result.input_after) is not None:
            refusal = next_action.BASELINE_REFUSED
        elif _last_gate_refused(facts.domain, facts.checkout, request,
                                facts.config):
            refusal = next_action.LAST_GATE_REFUSED
    return next_action.input_from_result(
        result, repeated=key is not None and key == facts.previous,
        coverage_owed=_coverage_owed(request, result, facts.config),
        baseline_refusal=refusal,
        config_uncommitted=request.config_uncommitted, note=facts.note)


def _next_for(result: C.RunResult) -> C.NextAction:
    """The decision for ``result`` under the current run's facts (A4)."""
    facts = _NEXT_FACTS.get()
    if facts is None or facts.request is None:
        return next_action.from_result(result)
    return next_action.decide_safely(lambda: _next_input(result, facts))


def _set_next_note(note: str) -> None:
    facts = _NEXT_FACTS.get()
    if facts is not None:
        facts.note = note


def _export(domain: C.DomainPaths, checkout: C.CheckoutIdentity,
            request: C.RunRequest, result: C.RunResult,
            finalize: Callable[[C.RunResult], None] | None = None) -> C.RunResult:
    finalizing = False
    result = replace(result, next_action=_next_for(result))

    def finish() -> None:
        nonlocal finalizing
        finalizing = True
        finalize(result)

    try:
        if request.result_path is not None:
            files.create_exclusive(
                checkout.root, request.result_path,
                render.render_json(C.PublicDocument(
                    kind="run", ptest_version=C.PTEST_VERSION,
                    domain=None if domain.domain_id is None else {
                        "id": domain.domain_id, "fixture": domain.fixture},
                    data=C.serialize_run_result(result), error=None,
                    next_action=result.next_action,
                )), private=False, after_write=finish if finalize is not None else None,
            )
        elif finalize is not None:
            finish()
    except (C.Problem, OSError):
        if finalizing:
            result = _incomplete(result, _reason("ownership-uncertain", "lease finalization could not be confirmed"))
            # The exclusive writer rolled back only its own export. Publish
            # the incomplete facts without retrying finish; a raced target
            # remains protected by exclusive creation on this second attempt.
            return _export(domain, checkout, request, result)
        result = _incomplete(result, _reason("state-unavailable", "requested result export failed"))
        if finalize is not None:
            try:
                finalize(result)
            except (C.Problem, OSError):
                result = _incomplete(result, _reason("ownership-uncertain", "lease finalization could not be confirmed"))
        result = replace(result, next_action=_next_for(result))
    return result


def _execute_probe(domain: C.DomainPaths, config: C.Config,
                   request: C.RunRequest) -> C.RunResult:
    """Validate probe admission and fail closed until a native probe qualifies.

    Probe observations are only meaningful when the native adapter has proved
    distinct worker identities and namespaced resources.  T12b explicitly
    leaves both first-class probe profiles unsupported, so this path performs
    validation but never acquires a lease, starts setup, or fabricates a
    serial-only observation.
    """
    options = request.probe
    if options is None:
        raise _problem("invalid-config", "probe options are required")
    _probe_scope_path(config, options)
    if config.resources.probe_isolation != "run-worker-namespaced":
        raise _problem("probe-isolation-required",
                       "probe requires run-worker-namespaced isolation")
    if config.runner.kind not in {C.RunnerKind.PYTEST, C.RunnerKind.VITEST}:
        raise _problem("unsupported-capability",
                       "probe requires a qualified pytest or vitest profile")
    adapter = adapter_for(config.runner.kind)
    declared = adapter.qualified_profile(config)
    if declared is None:
        name = "Q-PY-PROBE" if config.runner.kind is C.RunnerKind.PYTEST else "Q-VT-PROBE"
        raise _problem(
            "unsupported-capability",
            f"{name} is unsupported-capability; no native worker identity qualification",
        )
    support = adapter.compound_support(config, qualified_profile=dict(declared))
    if not support.parallel_identity:
        name = "Q-PY-PROBE" if config.runner.kind is C.RunnerKind.PYTEST else "Q-VT-PROBE"
        raise _problem(
            "unsupported-capability",
            f"{name} is unsupported-capability; no native worker identity qualification",
        )
    limits = scheduler.effective_limits(domain)
    if limits.max_slots is not None and limits.max_slots < 2:
        raise _problem(
            "capacity-exceeded",
            "probe requires at least two effective worker slots")
    # A future qualified profile enters the compound executor below.  Keep
    # this explicit until its native worker/resource evidence is available;
    # no static catalog declaration is a probe observation.
    raise _problem("unsupported-capability", "native probe execution is unavailable")


_FINALIZATION_RETRY_DEADLINE_S = 60.0
_FINALIZATION_RETRY_MAX_S = 0.5


def _is_transient_coordinator(exc: BaseException) -> bool:
    # Cause-verified contention only: a plain coordinator-unavailable Problem
    # carries genuine failures too (disk errors, failed commits) that must
    # surface immediately rather than burn the queue/finalization budget.
    return scheduler.is_transient_contention(exc)


def _enqueue_with_retry(domain: C.DomainPaths, admission: C.AdmissionRequest):
    """Admission enqueue waits out transient contention until the deadline.

    The queue deadline is the only budget: a run that would have waited in
    line must not die because the ledger was momentarily locked. Genuine
    verdicts (capacity, nesting, ownership) propagate on the first pass.
    """
    while True:
        try:
            return scheduler.enqueue(domain, admission)
        except C.Problem as exc:
            if not _is_transient_coordinator(exc):
                raise
            if time.monotonic() >= admission.deadline:
                raise _queue_deadline_problem()
            time.sleep(min(C.SCHEDULER_POLL_S,
                           max(0.0, admission.deadline - time.monotonic())))


def _poll_with_retry(domain: C.DomainPaths, ticket: C.Ticket,
                     admission: C.AdmissionRequest):
    """Admission poll treats a locked ledger like a long queue: keep waiting."""
    while True:
        try:
            return scheduler.poll(domain, ticket)
        except C.Problem as exc:
            if not _is_transient_coordinator(exc):
                raise
            if time.monotonic() >= admission.deadline:
                raise _queue_deadline_problem()
            time.sleep(min(C.SCHEDULER_POLL_S,
                           max(0.0, admission.deadline - time.monotonic())))


def wait_for_grant(domain: C.DomainPaths, admission: C.AdmissionRequest, *,
                   queue_timeout_s: float, quiet: bool, verbose: bool,
                   signals: _Signals, waiting_since: float | None = None,
                   ) -> tuple[C.Ticket, C.Grant] | None:
    """Enqueue ``admission`` and wait in FIFO order for its grant.

    Prints the -v admission line and the waiting line exactly as the run
    command always has. Returns None once a signal recorded in ``signals``
    has cancelled the still-queued request (``cancel_pending`` confirmed);
    raises ``C.Problem`` for a queue timeout, an admission problem or an
    unconfirmed cancellation. ``waiting_since`` is the monotonic time the
    waiting line counts from (the run command starts it before its
    pre-admission work); it defaults to the enqueue. The ticket travels
    with the grant: a caller that cannot launch must still cancel it.
    """
    run_id = admission.run_id
    requested_slots = admission.slots
    enqueued_at = time.monotonic() if waiting_since is None else waiting_since
    ticket = _enqueue_with_retry(domain, admission)
    if verbose:
        progress.emit(
            f"ptest: -v admission: requested {requested_slots} "
            f"slot{'s' if requested_slots != 1 else ''}"
            f"{', exclusive' if admission.exclusive else ''}",
            quiet=quiet)
    waited = False
    wait_last = 0.0
    wait_gap = progress.WAIT_REPEAT_S
    while True:
        state = _poll_with_retry(domain, ticket, admission)
        if signals.number is not None and state.state in {
                C.LeaseState.QUEUED, C.LeaseState.GRANTED}:
            if scheduler.cancel_pending(domain, ticket, admission.owner):
                return None
            raise _problem("ownership-uncertain", "pending cancellation could not be confirmed")
        if state.state is C.LeaseState.GRANTED:
            grant = state.grant
            break
        if state.state is C.LeaseState.CANCELLED:
            if state.problem is not None:
                raise _admission_problem(state.problem)
            raise _problem("queue-timeout", "admission did not complete", retryable=True)
        if state.problem is not None and state.state is not C.LeaseState.QUEUED:
            raise _admission_problem(state.problem)
        if time.monotonic() >= admission.deadline:
            raise _queue_deadline_problem()
        elapsed = time.monotonic() - enqueued_at
        if elapsed >= progress.WAIT_FIRST_S and (
                not waited or elapsed - wait_last >= wait_gap):
            first = not waited
            if not first:
                wait_gap = progress.next_wait_gap(wait_gap)
            waited = True
            wait_last = elapsed
            in_use, limit, holders = _waiting_snapshot(domain, run_id)
            free = (max(0, limit - in_use)
                    if limit is not None else None)
            # When enough slots are free, slots are not the reason: name
            # what the run really waits for instead of "N of M free".
            # The scheduler grants min(requested, max_slots): compare
            # and show that, never an impossible request.
            needed = (min(requested_slots, limit) if limit is not None
                      else requested_slots)
            # An exclusive run needs every other run gone, not one free
            # slot: "waiting for 1 slot (0 of 8 free)" misled (0.12.2).
            blocker = (scheduler.admission_blocker(domain, run_id)
                       if admission.exclusive or free is None or free >= needed
                       else None)
            progress.emit(progress.format_waiting(
                needed=needed, free=free, limit=limit,
                timeout_s=queue_timeout_s, holders=holders,
                elapsed_s=None if first else elapsed,
                position=state.position if verbose else None,
                hint=first and progress.claim_hint(),
                blocker=blocker), quiet=quiet)
        time.sleep(min(C.SCHEDULER_POLL_S, max(0, admission.deadline - time.monotonic())))
    if grant is None:
        raise _problem("ownership-uncertain", "scheduler grant was incomplete")
    return ticket, grant


def _finalize_with_retry(action):
    """Finalization waits out transient contention on a bounded budget.

    Retrying begin_finalization re-proves quiescence from scratch; retrying
    finish reuses the same proof, whose checked_at window only widens. Only
    cause-verified contention is retried: ownership verdicts stay
    fail-closed on the first pass.
    """
    deadline = time.monotonic() + _FINALIZATION_RETRY_DEADLINE_S
    delay = C.SCHEDULER_POLL_S
    while True:
        try:
            return action()
        except C.Problem as exc:
            if not _is_transient_coordinator(exc):
                raise
            if time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(_FINALIZATION_RETRY_MAX_S, delay * 2)


def _execute_shadow(domain: C.DomainPaths, config: C.Config,
                    request: C.RunRequest) -> C.RunResult:
    """Run one authenticated selected/full comparison under one guard."""
    if request.mode is not C.Mode.AUTOMATIC:
        raise _problem("invalid-config", "shadow execution requires automatic mode")
    if config.runner.kind is not C.RunnerKind.PYTEST:
        raise _problem("unsupported-capability",
                       "shadow requires a qualified pytest selection profile")
    adapter = adapter_for(config.runner.kind)
    checkout = _checkout(config)
    history_view = history.read_history(domain, checkout)
    catalog = adapter.qualified_profile(config)
    stored = history.read_qualified_profile(domain, checkout, config.runner.kind)
    qualified = None
    if catalog is not None:
        qualified = (dict(catalog) if history_view.baseline is None
                     else (None if stored is None else {"source": "stored", **stored}))
    support = adapter.compound_support(config, qualified_profile=qualified)
    if not support.selection or support.profile is None or support.limitations:
        raise _problem("unsupported-capability",
                       "Q-PY-SELECT is unsupported-capability for this native tuple")
    planning_runtime = (history_view.baseline.runtime_identity
                        if history_view.baseline is not None else None)
    planning_snapshot = _capture_source(
        domain, config, request, ensure_key=False,
        execution_tier=C.ExecutionTier.ADVANCED,
        runtime_identity=planning_runtime,
        baseline=history_view.baseline,
    )
    plans = selection.choose_shadow_plans(
        config, planning_snapshot, history_view,
        request, support)
    if plans.selected.execution != "selected" or not plans.selected.files:
        raise _problem("unsupported-capability",
                       "shadow requires a genuine selected plan below full_ratio")

    run_id = secrets.token_hex(16)
    selected_plan = replace(plans.selected, mode=C.Mode.SHADOW)
    full_plan = replace(plans.full, mode=C.Mode.SHADOW)
    command = _summary(config, selected_plan, request, 1)
    checkout_owner = platform.process_identity(os.getpid())
    if checkout_owner is None:
        raise _problem("ownership-uncertain", "caller identity cannot be verified")
    memory = config.resources.memory_mb_per_worker or None
    owner = checkout_owner
    admission = C.AdmissionRequest(
        run_id=run_id, checkout=checkout, owner=owner, slots=1,
        exclusive=False, locks=config.resources.locks, memory_mb=memory,
        deadline=time.monotonic() + request.queue_timeout_s,
        fixture=domain.fixture,
    )
    ticket = _enqueue_with_retry(domain, admission)
    queue_started = time.monotonic()
    signal_state = _Signals()
    previous = {signum: signal.signal(signum, signal_state.handler)
                for signum in (signal.SIGINT, signal.SIGTERM)}
    grant = None
    bindings: list[reports.NativeReportBinding] = []
    frames: _CompoundFrames | None = None
    try:
        while True:
            state = _poll_with_retry(domain, ticket, admission)
            if signal_state.number is not None and state.state in {
                    C.LeaseState.QUEUED, C.LeaseState.GRANTED}:
                if scheduler.cancel_pending(domain, ticket, owner):
                    return _export(domain, checkout, request, _cancel_result(
                        run_id, checkout, request, selected_plan, command,
                        signal_state.number, time.monotonic() - queue_started))
                raise _problem("ownership-uncertain", "shadow cancellation could not be confirmed")
            if state.state is C.LeaseState.GRANTED:
                grant = state.grant
                break
            if state.state is C.LeaseState.CANCELLED:
                if state.problem is not None:
                    raise _admission_problem(state.problem)
                raise _problem("queue-timeout", "shadow admission did not complete", retryable=True)
            if state.problem is not None and state.state is not C.LeaseState.QUEUED:
                raise _admission_problem(state.problem)
            if time.monotonic() >= admission.deadline:
                raise _queue_deadline_problem()
            time.sleep(min(C.SCHEDULER_POLL_S,
                           max(0.0, admission.deadline - time.monotonic())))
        assert grant is not None
        if signal_state.number is not None:
            if scheduler.cancel_pending(domain, ticket, owner):
                return _export(domain, checkout, request, _cancel_result(
                    run_id, checkout, request, selected_plan, command,
                    signal_state.number, time.monotonic() - queue_started))
            raise _problem("ownership-uncertain",
                           "shadow cancellation could not be confirmed")
        try:
            resolved = config_api.resolve_config(checkout.root)
            if (resolved.problem is not None
                    or resolved.config != replace(config, checkout=None)):
                if scheduler.cancel_pending(domain, ticket, owner):
                    raise _problem(
                        "changed-during-run",
                        "pytest configuration changed while awaiting admission")
                raise _problem("ownership-uncertain",
                               "shadow configuration invalidation could not be released")
        except BaseException:
            if grant is not None:
                try:
                    scheduler.cancel_pending(domain, ticket, owner)
                except (C.Problem, OSError):
                    pass
            raise
        attempts = []
        prepared_runs = []
        for attempt_id, plan in (("a001", selected_plan), ("a002", full_plan)):
            identity = _attempt_identity(grant, checkout, attempt_id, workers=1)
            prepared = adapter.prepare_advanced(
                replace(config, runner=replace(config.runner, workers=1)),
                plan, grant, identity,
                expected_runtime_identity=(history_view.baseline.runtime_identity
                                            if history_view.baseline is not None else None),
            )
            prepared = replace(prepared, env_updates=prepared.env_updates + (
                ("PTEST_PROJECT_ID", checkout.project_id),
                ("PTEST_CHECKOUT_ID", checkout.checkout_id),
                ("PTEST_RUN_ID", grant.run_id),
                ("PTEST_ATTEMPT_ID", attempt_id),
                ("PTEST_WORKER_ID", "w000"),
                ("PTEST_RESOURCE_PREFIX", identity.resource_prefix),
                ("PTEST_PYTEST_COMMAND_VARIANTS", _configured_pytest_command_variants(config)),
            ))
            binding = reports.allocate_report(
                domain, checkout, run_id=grant.run_id, nonce=grant.nonce,
                attempt_id=attempt_id, runner=config.runner.kind,
                execution_mode=plan.execution, effective_profile="advanced",
                coverage_expected=pytest_adapter.measures_coverage(
                    config, plan.execution),
            )
            prepared = replace(
                prepared, report_path=binding.path,
                env_updates=prepared.env_updates + (
                    ("PTEST_PYTEST_REPORT_PATH", str(binding.path)),
                    ("PTEST_GRANT_NONCE", grant.nonce),
                ),
            )
            prepared_runs.append(prepared)
            bindings.append(binding)
            attempts.append(identity)
        setup_prepared = _setup_prepared(
            config, checkout, request, prepared_runs[0], domain, grant,
            attempts[0])

        input_before = _capture_source(
            domain, config, request, ensure_key=True,
            execution_tier=C.ExecutionTier.ADVANCED,
            runtime_identity=(history_view.baseline.runtime_identity
                              if history_view.baseline is not None else None),
            baseline=history_view.baseline,
        )
        planning_invalidation = None
        if not _source_complete(planning_snapshot) or not _source_complete(input_before):
            planning_invalidation = _reason(
                "unknown-input", "shadow comparison input identity is unavailable")
        else:
            planning_invalidation = _source_invalidation(
                planning_snapshot, input_before)
        gate_count = 0
        gate_after: C.InputSnapshot | None = None

        def decide_compound() -> C.Reason | None:
            nonlocal gate_count, gate_after
            gate_count += 1
            if gate_count == 1 and planning_invalidation is not None:
                return planning_invalidation
            gate_after = _capture_source(
                domain, config, request, ensure_key=False,
                execution_tier=C.ExecutionTier.ADVANCED,
                runtime_identity=(history_view.baseline.runtime_identity
                                  if history_view.baseline is not None else None),
                baseline=history_view.baseline,
            )
            if gate_after.digest is None:
                return _reason("unknown-input", "shadow source identity is unavailable")
            return _source_invalidation(input_before, gate_after)

        # The shadow compound always runs the full-gate attempt (a002) next
        # to the selected attempt (a001), so its deadline comes from full
        # evidence alone even though the request mode is AUTOMATIC.
        shadow_evidence = history.comparable_run_evidence(
            domain, checkout, full=True)
        limit, source = resolve_compound_timeout(
            config.runner, request, shadow_evidence,
            _no_history_estimate(config, checkout, request,
                                 history_view, shadow_evidence))
        if request.verbose:
            progress.emit(
                f"ptest: -v compound deadline: {limit:.0f}s ({source})",
                quiet=request.quiet)
        token = _COMPOUND_TIMEOUT_S.set(limit)
        source_token = _COMPOUND_TIMEOUT_SOURCE.set(source)
        stall_token = _STALL_TIMEOUT_S.set(_stall_timeout_s(config))
        try:
            raw_guard, frames, execution_s = _run_guard(
                domain, grant, tuple(prepared_runs), signal_state,
                decide_compound, setup=setup_prepared,
            )
        finally:
            _COMPOUND_TIMEOUT_S.reset(token)
            _COMPOUND_TIMEOUT_SOURCE.reset(source_token)
            _STALL_TIMEOUT_S.reset(stall_token)
        observed = getattr(frames, "facts_by_attempt", {})
        raw_codes = {
            attempt_id: facts["raw_exit_code"]
            for attempt_id, facts in observed.items()
        }
        setup_facts = getattr(frames, "setup_facts", None)
        setup_raw = (None if setup_facts is None
                     else setup_facts.get("raw_exit_code"))
        setup_problem = _guard_fact_problem(setup_facts)
        setup_failed = (
            setup_facts is not None
            and (setup_raw != 0 or setup_problem is not None))
        fact_problems = {
            attempt_id: problem
            for attempt_id, facts in observed.items()
            if (problem := _guard_fact_problem(facts)) is not None
        }
        handoff_complete = bool(frames.registered and frames.draining and frames.eof)
        guard_problem = (frames.invalid or setup_problem
                         or next(iter(fact_problems.values()), None))
        guard_exit_problem = False
        if (raw_guard != 0 and signal_state.number is None
                and guard_problem is None):
            guard_problem = _problem(
                "state-unavailable", "shadow guard exited before clean handoff",
                phase="guard")
            guard_exit_problem = True
        decision_reason = getattr(frames, "decision_reason", None)
        evidence: list[C.AttemptEvidence] = []
        evidence_by_id: dict[str, C.AttemptEvidence] = {}
        report_reason: C.Reason | None = None
        for index, binding in enumerate(bindings):
            attempt_id = f"a{index + 1:03d}"
            if attempt_id not in observed:
                break
            try:
                item = reports.consume_attempt_report(binding)
                if not _shadow_report_matches_guard(
                        item, observed[attempt_id].get("raw_exit_code")):
                    report_reason = _reason(
                        "report-invalid",
                        "shadow native report disagreed with guard facts")
                    break
                evidence.append(item)
                evidence_by_id[attempt_id] = item
            except (C.Problem, OSError):
                report_reason = _reason("report-invalid", "shadow native report was unavailable")
                break
        reasons: tuple[C.Reason, ...] = ()
        if setup_problem is not None:
            code = setup_problem.code if setup_problem.code in C.REASON_CODES else "state-unavailable"
            message = (setup_problem.message if code == setup_problem.code
                       else "guard reported invalid setup facts")
            reasons += (_reason(code, message),)
        stall_printed: dict[str, int] = {}
        for index, binding in enumerate(bindings):
            attempt_problem_id = f"a{index + 1:03d}"
            attempt_problem = fact_problems.get(attempt_problem_id)
            if (signal_state.number is None and attempt_problem is not None
                    and attempt_problem.code in ("post-test-stall", "execution-timeout")):
                # The guard is reaped above; print per attempt in order.
                # Printing never fails the run.
                try:
                    stall_printed[attempt_problem_id] = stack_dumps.emit(
                        binding.path, attempt_problem.code)
                except Exception:
                    stall_printed[attempt_problem_id] = 0
            elif (signal_state.number is None and not handoff_complete
                    and attempt_problem_id not in fact_problems):
                # The guard SIGKILLed itself after grace and this attempt's
                # facts were lost, but its SIGWINCH dumps may be on disk.
                try:
                    stack_dumps.emit(binding.path, "guard handoff incomplete")
                except Exception:
                    pass
        for attempt_id, problem in fact_problems.items():
            code = problem.code if problem.code in C.REASON_CODES else "state-unavailable"
            message = (problem.message if code == problem.code
                       else "guard reported invalid runner facts")
            if code == "post-test-stall":
                message = _stall_reason_message(
                    message, stall_printed.get(attempt_id, 0))
            reasons += (_reason(code, message),)
        if decision_reason is not None:
            reasons += (decision_reason,)
        if report_reason is not None:
            reasons += (report_reason,)
        if gate_count < 2 and decision_reason is None and not setup_failed:
            reasons += (_reason("state-unavailable", "shadow guard handoff was incomplete"),)
        if guard_exit_problem:
            reasons += (_reason("state-unavailable",
                                "shadow guard exited before clean handoff"),)
        input_after = _capture_source(
            domain, config, request, ensure_key=False,
            execution_tier=C.ExecutionTier.ADVANCED,
            runtime_identity=(history_view.baseline.runtime_identity
                              if history_view.baseline is not None else None),
            baseline=history_view.baseline,
        )
        source_valid = _source_valid(input_before, input_after)
        if not source_valid:
            invalidation = _source_invalidation(input_before, input_after)
            if invalidation is not None:
                reasons += (invalidation,)
        # Report evidence starts source-invalid because the native report
        # cannot authenticate the controller's final tree.  Promote that
        # derivative only after the before/after snapshots agree; raw native
        # status, exit code and inventory completeness remain untouched.
        if evidence:
            evidence = [replace(item, result=replace(
                item.result, source_valid=source_valid)) for item in evidence]
            evidence_by_id = {item.attempt_id: item for item in evidence}
        selected_evidence = evidence_by_id.get("a001")
        full_evidence = evidence_by_id.get("a002")
        evidence_incomplete = bool(
            not handoff_complete or guard_problem is not None)
        if evidence_incomplete:
            evidence = [
                replace(item, terminal_complete=False)
                if (not handoff_complete
                    or frames.invalid is not None
                    or fact_problems.get(item.attempt_id) is not None)
                else item
                for item in evidence
            ]
            evidence_by_id = {item.attempt_id: item for item in evidence}
            selected_evidence = evidence_by_id.get("a001")
            full_evidence = evidence_by_id.get("a002")
        verdict = history.derive_shadow_verdict(selected_evidence, full_evidence)
        attempt_results = []
        if setup_facts is not None and not setup_failed:
            attempt_results.append(C.AttemptResult(
                attempt_id="a001", phase="setup", status=C.Status.PASSED,
                raw_exit_code=0, final_exit_code=0, source_valid=False,
                inventory_complete=False,
                timings=C.Timings(setup_s=getattr(frames, "setup_elapsed_s", None)),
            ))
        for index in range(2):
            attempt_id = f"a{index + 1:03d}"
            if attempt_id not in raw_codes:
                attempt_results.append(C.AttemptResult(
                    attempt_id=attempt_id, phase="execution",
                    status=C.Status.NOT_RUN, raw_exit_code=None,
                    final_exit_code=None, source_valid=False,
                    inventory_complete=False, timings=None,
                ))
                continue
            raw = raw_codes[attempt_id]
            item = evidence_by_id.get(attempt_id)
            attempt_problem = fact_problems.get(attempt_id)
            # A guard timeout still carries the child's native signal.  Keep
            # that per-attempt shell mapping (143 for raw -15); the compound
            # aggregate applies deadline precedence separately below.
            attempt_guard_problem = (
                None if raw is not None and raw < 0
                else attempt_problem or (frames.invalid if raw is None else None))
            attempt_incomplete = (
                raw is None
                or attempt_problem is not None
                or (report_reason is not None and item is None)
                or (frames.invalid is not None and item is None))
            attempt_status, attempt_exit, _, _ = _outcome(
                raw, None,
                attempt_guard_problem,
                incomplete=attempt_incomplete)
            attempt_results.append(C.AttemptResult(
                attempt_id=attempt_id, phase="execution", status=attempt_status,
                raw_exit_code=raw, final_exit_code=attempt_exit,
                source_valid=source_valid,
                inventory_complete=item is not None and item.inventory is not None
                and item.inventory.complete,
                timings=None,
            ))
        observed_codes = tuple(
            raw_codes[attempt_id] for attempt_id in ("a001", "a002")
            if attempt_id in raw_codes)
        status, exit_code, origin, signal_number, runner_code = _shadow_outcome(
            raw_codes=observed_codes, gate_count=gate_count,
            decision_reason=decision_reason, report_reason=report_reason,
            handoff_complete=handoff_complete,
            cancellation=signal_state.number,
            guard_problem=guard_problem,
            setup_raw=setup_raw,
            setup_problem=setup_problem,
        )
        if (decision_reason is not None
                and decision_reason.code in {"changed-during-run", "unknown-input"}
                and gate_count == 1 and not observed_codes):
            reasons = (_reason(
                "unsupported-capability",
                "shadow comparison was invalidated before the first attempt"),
                       *reasons)
        if verdict == "incomplete" and status is C.Status.PASSED:
            status, exit_code, origin = C.Status.INCOMPLETE, 70, "ptest"
        if setup_failed:
            setup_status, setup_exit, _, _ = _outcome(
                setup_raw, None, setup_problem,
                incomplete=setup_problem is not None)
            attempt_results = [C.AttemptResult(
                attempt_id="a001", phase="setup", status=setup_status,
                raw_exit_code=setup_raw, final_exit_code=setup_exit,
                source_valid=False, inventory_complete=False,
                timings=C.Timings(setup_s=getattr(frames, "setup_elapsed_s", None)),
            )]
            for attempt_id in ("a001", "a002"):
                attempt_results.append(C.AttemptResult(
                    attempt_id=attempt_id, phase="execution",
                    status=C.Status.NOT_RUN, raw_exit_code=None,
                    final_exit_code=None, source_valid=False,
                    inventory_complete=False, timings=None,
                ))
            origin = "setup" if signal_number is None else origin
        setup_s = getattr(frames, "setup_elapsed_s", None)
        execution_elapsed = max(0.0, execution_s - (setup_s or 0.0))
        result = C.RunResult(
            run_id=run_id, project_id=checkout.project_id,
            checkout_id=checkout.checkout_id, mode=C.Mode.SHADOW,
            status=status, phase="complete", started_at=_iso_now(),
            finished_at=_iso_now(), plan=selected_plan,
            command=command, granted_workers=grant.slots,
            memory_estimate_mb=grant.memory_estimate_mb,
            reserved_memory_mb=grant.reserved_memory_mb,
            runner_exit_code=runner_code, signal=signal_number,
            exit_code=exit_code, exit_origin=origin,
            source_valid=source_valid, full_gate_eligible=False,
            baseline_published=False,
            counts=None, timings=C.Timings(queue_s=time.monotonic() - queue_started,
                                           setup_s=setup_s,
                                           execution_s=execution_elapsed),
            attempts=tuple(attempt_results), reasons=reasons,
            limitations=_source_limitations(input_before, input_after),
            sequence=history.next_sequence(domain, checkout),
            input_before=input_before, input_after=input_after,
            policy_digest=_policy_digest(config),
            runtime_identity=(None if selected_evidence is None
                              else selected_evidence.runtime_identity),
        )
        comparison = C.ShadowComparison(
            selected=selected_evidence, full=full_evidence,
            verdict=verdict, expected_quarantine=plans.quarantine,
        )
        try:
            publication = history.publish_shadow_outcome(
                domain, checkout, result, comparison)
            transition_reasons = ()
            if verdict in {"suspected-miss", "unclassified-divergence"}:
                transition_reasons = (_reason(
                    "selection-shadow-quarantine",
                    "selection is quarantined pending a corrected shadow comparison"),)
            result = replace(
                result,
                reasons=_unique_reasons(
                    result.reasons + transition_reasons + publication.reasons),
            )
            if not publication.committed:
                result = _incomplete(result, _reason(
                    "coordinator-unavailable",
                    "shadow history could not be committed"))
                result = replace(result, reasons=_unique_reasons(result.reasons))
        except (C.Problem, OSError, ValueError, TypeError):
            result = _incomplete(result, _reason(
                "coordinator-unavailable", "shadow history could not be committed"))
        def finalize_shadow(final_result: C.RunResult) -> None:
            if frames.registered:
                proof = _finalize_with_retry(
                                        lambda: scheduler.begin_finalization(domain, grant))
                _finalize_with_retry(
                                        lambda: scheduler.finish(domain, grant, proof, C.Finalization(
                        outcome_id=None, status=final_result.status,
                        exit_code=final_result.exit_code,
                        source_valid=final_result.source_valid, committed=True,
                    )))
                return
            if not scheduler.cancel_pending(domain, ticket, owner):
                raise _problem(
                    "ownership-uncertain",
                    "shadow admission could not be released")
        try:
            return _export(domain, checkout, request, result,
                           finalize=finalize_shadow)
        finally:
            for binding in bindings:
                reports.cleanup_report(binding)
                stack_dumps.cleanup(binding.path)
    except BaseException:
        for binding in bindings:
            reports.cleanup_report(binding)
            stack_dumps.cleanup(binding.path)
        if grant is not None:
            try:
                if frames is not None and frames.registered:
                    proof = _finalize_with_retry(
                                                lambda: scheduler.begin_finalization(domain, grant))
                    _finalize_with_retry(
                                                lambda: scheduler.finish(domain, grant, proof, C.Finalization(
                            outcome_id=None, status=C.Status.INCOMPLETE,
                            exit_code=70, source_valid=False, committed=False,
                        )))
                else:
                    scheduler.cancel_pending(domain, ticket, owner)
            except (C.Problem, OSError):
                pass
        raise
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _setup_failed_line(*, setup_raw: int | None,
                       setup_problem: C.Problem | None) -> str | None:
    """Setup status line: None when the setup is clean, else the failure.

    A zero exit with an attached problem names the problem code — a setup
    that exits 0 is never printed as "setup failed (exit 0)".
    """
    if setup_raw == 0:
        if setup_problem is None:
            return None
        return progress.format_setup_failed(problem_code=setup_problem.code)
    return progress.format_setup_failed(
        exit_code=setup_raw,
        problem_code=(setup_problem.code
                      if setup_raw is None and setup_problem is not None
                      else None))


def _changed_paths(snapshot: C.InputSnapshot) -> list[str]:
    """Distinct changed paths (old/new merged) in first-seen order."""
    paths: list[str] = []
    for change in snapshot.changes:
        for path in (change.old, change.new):
            if path is not None and path not in paths:
                paths.append(path)
    return paths


def _changed_trigger_path(config: C.Config,
                          snapshot: C.InputSnapshot) -> str | None:
    """First changed path that forces a full suite, if any."""
    patterns = tuple(config.selection.full_triggers) + (".ptest.toml",)
    for path in _changed_paths(snapshot):
        if selection._matches(path, patterns):
            return path
    return None


def _unmapped_changed_path(config: C.Config,
                           snapshot: C.InputSnapshot) -> str | None:
    """First changed path outside the declared selection map, if any."""
    policy = config.selection
    covered: set[str] = set(policy.no_tests)
    for group in policy.groups:
        covered.update(group.sources)
        covered.update(group.tests)
    triggers = tuple(policy.full_triggers) + (".ptest.toml",)
    for change in snapshot.changes:
        for path in (change.old, change.new):
            if path is None:
                continue
            if selection._matches(path, triggers):
                continue
            if (change.kind in ("untracked", "ignored")
                    and selection._matches(path, selection.non_input_outputs(
                        policy, tuple(config.runner.test_roots)))):
                continue
            if not selection._matches(path, tuple(covered)):
                return path
    return None


def _emit_start(*, checkout: C.CheckoutIdentity, config: C.Config,
                request: C.RunRequest, plan: C.Plan, workers: int,
                snapshot: C.InputSnapshot | None = None,
                history_view: C.HistoryView | None = None) -> None:
    """One start line naming project, runner, workers and scope.

    The scope is shown as the user typed it (a monorepo route passes the
    repo-root-relative scopes separately from the child-rebased argv).
    In changed mode with a real selection plan, the line names the plan
    instead: the selected subset size, or the full-suite reason in words.
    """
    project = render.terminal_text(checkout.root.name)
    if config.runner.kind is C.RunnerKind.JEST:
        measured = jest_adapter.measures_coverage(
            _coverage_config(config, request), plan.execution)
    else:
        measured = pytest_adapter.measures_coverage(
            _coverage_config(config, request), plan.execution)
    if (vitest_adapter.measures_session_coverage(config, plan.execution)
            or jest_adapter.measures_session_coverage(config, plan.execution)):
        child = _monorepo_child(config)
        progress.emit(progress.format_session_coverage_measuring(
            child=(None if child is None
                   else render.terminal_text(child.declaration)),
            color=sys.stderr.isatty()), quiet=request.quiet)
    elif request.coverage and not measured:
        child = _monorepo_child(config)
        progress.emit(progress.format_coverage_unavailable(
            child=None if child is None else render.terminal_text(child.declaration),
            runner=config.runner.kind.value,
            config_path=_config_label(config),
            color=sys.stderr.isatty()), quiet=request.quiet)
    if request.setup_only:
        progress.emit(progress.format_setup_run_start(
            project, tuple(config.runner.launcher),
            color=sys.stderr.isatty()), quiet=request.quiet)
        return
    if request.changed_note is not None:
        progress.emit(progress.format_impact(
            project, request.changed_note,
            color=sys.stderr.isatty()), quiet=request.quiet)
        if request.verbose:
            progress.emit(
                f"ptest: -v plan: {plan.execution} · mode {plan.mode.value}",
                quiet=request.quiet)
        return
    runner = config.runner.kind.value
    if (request.mode is C.Mode.AUTOMATIC and plan.static_preview
            and snapshot is not None and plan.execution in ("selected", "full")):
        if plan.execution == "selected":
            total = len(plan.files)
            if history_view is not None and history_view.baseline is not None:
                total = len({record.file for record
                             in history_view.baseline.inventory.tests})
            segment = progress.format_changed_selected(
                selected=len(plan.files), total=total,
                changed_files=len(_changed_paths(snapshot)))
        else:
            reason = plan.reasons[0] if plan.reasons else None
            config_path = (config.config_path.name
                           if config.config_path is not None else None)
            if reason is not None and reason.code == "policy-changed":
                changed_path = _changed_trigger_path(config, snapshot)
            elif reason is not None and reason.code == "unknown-input":
                changed_path = _unmapped_changed_path(config, snapshot)
            else:
                changed_path = None
            segment = ("changed → full suite: "
                       + progress.explain_changed_full_reason(
                           reason,
                           config_name=(render.terminal_text(config_path)
                                        if config_path is not None else None),
                           changed_path=(render.terminal_text(changed_path)
                                         if changed_path is not None else None)))
        progress.emit(progress.format_changed_start(
            project=project, runner=runner, segment=segment,
            color=sys.stderr.isatty()), quiet=request.quiet)
        if request.verbose:
            progress.emit(
                f"ptest: -v plan: {plan.execution} · mode {plan.mode.value}",
                quiet=request.quiet)
        return
    shown = request.display_argv if request.display_argv is not None else request.argv
    full = not (request.mode is C.Mode.SCOPED and shown)
    scope = "" if full else render.terminal_text(" ".join(shown))
    fixed = len(f"ptest: {project} · {runner} · {workers} workers · ")
    scope = progress.fit_text(scope, fixed=fixed) if scope else scope
    progress.emit(progress.format_start(
        project=project, runner=runner, workers=workers,
        scope=scope, full=full, color=sys.stderr.isatty(),
        coverage=measured), quiet=request.quiet)
    if request.verbose:
        progress.emit(
            f"ptest: -v plan: {plan.execution} · mode {plan.mode.value}",
            quiet=request.quiet)


def _waiting_snapshot(domain: C.DomainPaths,
                      run_id: str) -> tuple[int, int | None, str]:
    """Best-effort (slots in use, slot limit, holder labels); never raises."""
    try:
        leases = scheduler.reconcile(domain)
    except (C.Problem, OSError):
        return 0, None, ""
    in_use = sum(lease.slots for lease in leases
                 if lease.run_id != run_id and lease.state not in {
                     C.LeaseState.RELEASED, C.LeaseState.CANCELLED})
    try:
        limit = scheduler.effective_limits(domain).max_slots
    except (C.Problem, OSError):
        limit = None
    try:
        holders = [holder for holder in scheduler.queue_holders(domain)
                   if holder.run_id != run_id]
    except (C.Problem, OSError):
        holders = []
    # Holder labels stay whole: each is bounded and escaped by
    # holder_label, and the names are mandated line content. Only the
    # unbounded caller-controlled scope/argv segments are width-fit.
    labels = ", ".join(progress.holder_label(holder.pid) for holder in holders[:3])
    if len(holders) > 3:
        labels += f" (+{len(holders) - 3} more)"
    return in_use, limit, labels


def _baseline_note(*, plan: C.Plan, advanced: bool,
                   result: C.RunResult, color: bool = False) -> str | None:
    """Baseline end-line note, for full runs that can publish a baseline.

    Returns None for selected/scoped runs and for runners without the
    history publication path, leaving their end lines unchanged.
    """
    if not advanced or plan.execution != "full":
        return None
    if getattr(result, "signal", None) == signal.SIGINT:
        # A Ctrl-C run prints only its cancelled end line.
        return None
    return progress.format_baseline_note(result, color=color)


# A refusal before collection leaves no terminal report; one after it is
# recorded as a refusal. Either way the bridge printed why on stderr.
_BRIDGE_REFUSED = ("pytest bridge refused test execution",
                   "native terminal report was unavailable")


def _reuse_only(config: C.Config) -> bool:
    """True when ``reuse`` is the only reason this project runs in the full
    mode: removing it would bring the normal mode back."""
    if not config.runner.reuse:
        return False
    try:
        return pytest_adapter.qualified_profile(
            replace(config, runner=replace(config.runner, reuse=False))) is None
    except (TypeError, ValueError):
        return False


def _config_label(config: C.Config) -> str:
    child = _monorepo_child(config)
    return (".ptest.toml" if child is None
            else render.terminal_text(f"{child.declaration}/.ptest.toml"))


def _end_note(selection: C.SelectionReport | None) -> str | None:
    """End-line note: ``full suite (reason)`` (R8a) or ``deferred N (…)`` (R30)."""
    if selection is None:
        return None
    if selection.full_reason is not None:
        return f"full suite ({render.terminal_text(selection.full_reason)})"
    return progress.format_deferred(selection)


def _coverage_gate_owed(declared: bool, request: C.RunRequest,
                        status: C.Status, selection) -> bool:
    """A plain green `ptest --full` on a project that measures coverage at
    the gate: the coverage gate is still owed (spec C11, R29). A forced full
    suite (R8a) carries a changed_note and never owes it; a gate next-step
    hint takes the place of the coverage hint."""
    next_hint = (progress.next_step(status, selection)
                 if request.next_hint else None)
    return (next_hint is None and declared and not request.coverage
            and request.mode is C.Mode.FULL and status is C.Status.PASSED
            and request.changed_note is None)


def _result_status(result: C.RunResult) -> C.Status:
    """A Ctrl-C run reads as cancelled whatever the guard recorded."""
    return (C.Status.CANCELLED
            if getattr(result, "signal", None) == signal.SIGINT
            else result.status)


def _coverage_owed(request: C.RunRequest, result: C.RunResult,
                   config: C.Config) -> bool:
    """The condition `_emit_end` prints the coverage-owed hint under."""
    return _coverage_gate_owed(
        bool(config.runner.coverage_args), request, _result_status(result),
        getattr(result, "selection", None))


def _emit_end(request: C.RunRequest, result: C.RunResult,
              run_mono: float, *, baseline_note: str | None = None,
              coverage_declared: bool = False,
              reuse_config: str | None = None) -> None:
    """One end line with ptest's own verdict, bridge counts, and duration."""
    if request.verbose:
        line = progress.format_timing(result.timings,
                                      color=sys.stderr.isatty())
        if line is not None:
            progress.emit(line, quiet=request.quiet)
    elapsed_s = time.monotonic() - run_mono
    if request.setup_only and result.status is C.Status.PASSED:
        progress.emit(progress.format_setup_run_done(
            elapsed_s, color=sys.stderr.isatty()), quiet=request.quiet)
        return
    # A Ctrl-C run reads as cancelled whatever the guard recorded: the
    # user stopped it, so the verdict, hint, and exit line match.
    status = _result_status(result)
    selection = getattr(result, "selection", None)
    next_hint = (progress.next_step(status, selection)
                 if request.next_hint else None)
    if next_hint is None and _coverage_gate_owed(
            coverage_declared, request, status, selection):
        next_hint = progress.COVERAGE_OWED
    if (reuse_config is not None and status is C.Status.INCOMPLETE
            and any(reason.message.startswith(_BRIDGE_REFUSED)
                    for reason in result.reasons + result.limitations)):
        # In the full mode only through `reuse`: the guide's "rerun once"
        # would loop, so name both ways out (spec 2026-10-12, R6).
        next_hint = progress.reuse_refused_step(reuse_config)
    hint = (next_hint is None
            and status in (C.Status.FAILED, C.Status.INCOMPLETE,
                           C.Status.NOT_RUN)
            and progress.claim_hint())
    progress.emit(progress.format_end(
        status, counts=result.counts,
        duration_s=elapsed_s, exit_code=result.exit_code,
        hint=hint, color=sys.stderr.isatty(),
        next_step=next_hint, note=_end_note(selection)), quiet=request.quiet)
    if baseline_note is not None:
        progress.emit(baseline_note, quiet=request.quiet)


_FULL_SUMMARY_LIMIT = 50
_FULL_JOIN_POLL_S = 0.1

#: Run ids this process returned from a pre-admission already-verified
#: skip (no tests ran, nothing recorded). Process-local only.
_FULL_SKIP_RUN_IDS: set[str] = set()


def full_gate_skipped(result: object) -> bool:
    """True only for a PASSED skip result minted by this process.

    The run id must have been registered at a ``_full_pre_admission``
    'skip' return. Getattr-based, so fakes without run_id/status
    return False.
    """
    try:
        if getattr(result, "status", None) is not C.Status.PASSED:
            return False
        run_id = getattr(result, "run_id", None)
        return isinstance(run_id, str) and run_id in _FULL_SKIP_RUN_IDS
    except Exception:
        return False


def _remember_full_skip(run_id: str) -> None:
    if len(_FULL_SKIP_RUN_IDS) > 1024:
        _FULL_SKIP_RUN_IDS.clear()
    if isinstance(run_id, str) and run_id:
        _FULL_SKIP_RUN_IDS.add(run_id)


def _monorepo_child(config: C.Config) -> monorepo.ChildOfRoot | None:
    """The checkout as a declared monorepo child, or None. Never raises."""
    try:
        root = (config.checkout.root if config.checkout is not None else
                config.config_path.parent
                if config.config_path is not None else None)
        if root is None:
            return None
        return monorepo.declared_child(Path(root))
    except Exception:
        return None


def _pid_alive(pid: int) -> bool:
    """True when a process with this pid exists (any owner)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _latest_full_summary(domain: C.DomainPaths,
                         checkout: C.CheckoutIdentity) -> dict | None:
    """Newest summary of a run that actually executed the full gate.

    The family is what ran (plan.execution), not the request label, mirroring
    history's comparable-evidence classification. None when unreadable.
    """
    try:
        summaries = history.read_history_summaries(
            domain, checkout, _FULL_SUMMARY_LIMIT)
    except BaseException:
        return None
    for summary in summaries:
        try:
            if not isinstance(summary, dict):
                continue
            plan = summary.get("plan")
            execution = plan.get("execution") if isinstance(plan, dict) else None
            is_full = ((execution == "full") if isinstance(execution, str)
                       else summary.get("mode") == "full")
            if is_full:
                return summary
        except Exception:
            continue
    return None


def _full_skip_inputs(domain: C.DomainPaths, config: C.Config,
                      checkout: C.CheckoutIdentity, request: C.RunRequest,
                      baseline: C.Baseline, *,
                      child: monorepo.ChildOfRoot | None = None
                      ) -> tuple[str, float] | None:
    """(short sha, age_s) when the baseline already verifies current inputs.

    All of: same commit, clean tree, same source digest and compatibility
    (config, lock and trigger fingerprint plus runner identity), same
    selection policy, and the latest full run passed by recording exactly
    this baseline. None on any mismatch or unreadable evidence.

    For a declared monorepo child (``child`` set) the same-commit
    requirement is dropped -- the child-scoped digest already covers the
    child's inputs -- and a shared root dependency change blocks the
    skip instead. Every other condition stays.
    """
    try:
        snapshot = _capture_source(
            domain, config, request, ensure_key=False,
            execution_tier=C.ExecutionTier.ADVANCED,
            runtime_identity=baseline.runtime_identity,
            baseline=None if child is not None else baseline)
    except BaseException:
        # Pre-admission only: the admitted flow re-captures and re-raises
        # aborts itself, so even KeyboardInterrupt runs normally here.
        return None
    if (snapshot.digest != baseline.input_digest
            or snapshot.compatibility != baseline.compatibility
            or (child is None and snapshot.head != baseline.head)
            or not snapshot.clean
            or snapshot.limitations):
        return None
    try:
        if _policy_digest(config) != baseline.policy_digest:
            return None
    except BaseException:
        return None
    latest = _latest_full_summary(domain, checkout)
    if latest is None:
        return None
    try:
        if (latest.get("status") != "passed"
                or latest.get("run_id") != baseline.run_id):
            return None
    except Exception:
        return None
    proof = _requested_coverage_proof(config, request)
    if proof is not None and not any(
            record.checkout_id == checkout.checkout_id
            and record.input_digest == baseline.input_digest
            and record.coverage == proof
            for record in verified.find(domain, checkout.project_id)):
        # --full --cov: this tree passed, but not with this coverage (C9).
        return None
    if child is not None:
        # Last: it costs Git calls, and None (unreadable) means run.
        if monorepo.shared_dependency_changes(
                child.git_root, child.children,
                baseline.head) != ():
            return None
    try:
        created = datetime.fromisoformat(baseline.created_at)
        age_s = max(0.0, time.time() - created.timestamp())
    except (TypeError, ValueError):
        age_s = 0.0
    head = baseline.head or ""
    return (head[:7], age_s)


def full_run_reason(baseline: C.Baseline | None, snapshot: C.InputSnapshot,
                    policy_digest: str, *, last_failed: bool = False,
                    child: bool = False,
                    shared_change: tuple[str, ...] | None = ()) -> str | None:
    """Why a full gate cannot reuse its last green run, for one stderr line.

    With ``child`` (a declared monorepo child) there is no head check: a
    sibling-only commit never explains a child run. Shared root
    dependency evidence follows the digest check instead.
    """
    if snapshot.limitations:
        return f"source evidence is limited: {snapshot.limitations[0].message}"
    ignored = [change.new or change.old or "" for change in snapshot.changes
               if change.kind == "ignored"]
    if not snapshot.clean and ignored and snapshot.files:
        declare = selection.declarable(ignored, snapshot)
        shown = ", ".join(declare[:3]) + (f" (+{len(declare) - 3} more)" if len(declare) > 3 else "")
        return (f"gitignored paths count as test inputs: {shown} — run ptest doctor "
                "--fix, or in .ptest.toml [selection] list the ones tests never read "
                "in non_input_outputs and the ones they read in ignored_inputs")
    if not snapshot.clean:
        return "uncommitted changes in the working tree (see git status)"
    if baseline is None:
        return "no green full run is recorded for this checkout yet"
    if not child and snapshot.head != baseline.head:
        return (f"new commit since the last green ({baseline.head[:7]} -> "
                f"{(snapshot.head or '')[:7]})")
    if baseline.policy_digest != policy_digest:
        return "the selection policy changed since the last green"
    if snapshot.digest != baseline.input_digest or snapshot.compatibility != baseline.compatibility:
        return "inputs, config or runner changed since the last green"
    if child and shared_change is None:
        return ("files outside the child cannot be compared with the last "
                f"green at {baseline.head[:7]}")
    if child and shared_change:
        first, rest = shared_change[0], len(shared_change) - 1
        suffix = f" (+{rest} more)" if rest else ""
        return (f"shared file {first} changed since the last green at "
                f"{baseline.head[:7]}{suffix}")
    if last_failed:
        return "the last full run on this tree did not pass"
    return None


def _summary_digest(summary: dict) -> str | None:
    plan = summary.get("plan") if isinstance(summary, dict) else None
    digest = plan.get("input_digest") if isinstance(plan, dict) else None
    if not digest:
        before = summary.get("input_before") if isinstance(summary, dict) else None
        digest = before.get("digest") if isinstance(before, dict) else None
    return digest if isinstance(digest, str) else None


def _full_verified_elsewhere(domain: C.DomainPaths, config: C.Config,
                             checkout: C.CheckoutIdentity, request: C.RunRequest,
                             *, child: monorepo.ChildOfRoot | None = None
                             ) -> tuple[str, float, str] | None:
    """(short sha, age_s, checkout root) when another checkout of the same
    project passed exactly these inputs: same position in the repository,
    policy, commit, clean source digest and compatibility, and this
    checkout's own latest full run on the same tree did not fail. None
    otherwise. One source capture unless a matching record needs its own
    runtime identity.

    For a declared monorepo child (``child`` set) the commit-equality
    filters are dropped -- the child-scoped digest already covers the
    child's inputs -- and each reused record must additionally show no
    shared root dependency change since its green commit.
    """
    try:
        scope = history.checkout_scope(checkout.root)
        policy = _policy_digest(config)
        native_vitest = config.runner.kind is C.RunnerKind.VITEST
        current_runtime = None
        if native_vitest:
            if not vitest_full.full_command_qualified(config, request):
                return None
            current_runtime = vitest_full.runtime_identity(config)
            if current_runtime is None:
                return None
        proof = _requested_coverage_proof(config, request)
        records = [record for record in verified.find(domain, checkout.project_id)
                   if (native_vitest or record.checkout_id != checkout.checkout_id)
                   and record.scope == scope and record.policy_digest == policy
                   and (not native_vitest or record.runtime_identity == current_runtime)
                   and (proof is None or record.coverage == proof)]
        if not records:
            return None
        first_identity = current_runtime if native_vitest else records[0].runtime_identity
        first = _capture_source(
            domain, config, request, ensure_key=False,
            execution_tier=C.ExecutionTier.ADVANCED,
            runtime_identity=first_identity, baseline=None)
        if not first.clean or not first.digest:
            return None
        if child is None:
            records = [record for record in records
                       if record.head == first.head and record.input_digest == first.digest]
        else:
            records = [record for record in records
                       if record.input_digest == first.digest]
        if not records:
            return None
        latest = _latest_full_summary(domain, checkout)
        if (latest is not None and _summary_digest(latest) == first.digest
                and latest.get("status") != C.Status.PASSED.value):
            # This checkout already saw this exact tree fail or not finish.
            return None
        snapshots = {first_identity: first}
        shared_cache: dict[str, tuple[str, ...] | None] = {}
        for record in records:
            identity = record.runtime_identity
            if identity not in snapshots:
                snapshots[identity] = _capture_source(
                    domain, config, request, ensure_key=False,
                    execution_tier=C.ExecutionTier.ADVANCED,
                    runtime_identity=identity, baseline=None)
            snapshot = snapshots[identity]
            if (not snapshot.clean or snapshot.limitations
                    or snapshot.digest != record.input_digest
                    or snapshot.compatibility != record.compatibility
                    or (child is None and snapshot.head != record.head)):
                continue
            if child is not None:
                if record.head not in shared_cache:
                    shared_cache[record.head] = monorepo.shared_dependency_changes(
                        child.git_root, child.children, record.head)
                if shared_cache[record.head] != ():
                    continue
            try:
                created = datetime.fromisoformat(record.created_at)
                age_s = max(0.0, time.time() - created.timestamp())
            except (TypeError, ValueError):
                age_s = 0.0
            return (record.head[:7], age_s, record.root)
    except BaseException:
        # Pre-admission only: uncertainty means the gate simply runs.
        return None
    return None


def _joined_counts(value: object) -> C.Counts | None:
    """Best-effort counts from a joined run's summary; None when unusable."""
    if not isinstance(value, dict):
        return None
    fields: dict[str, int] = {}
    for key in ("collected", "executed", "passed", "failed", "skipped",
                "unknown"):
        item = value.get(key)
        if item is None:
            continue
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            return None
        fields[key] = item
    try:
        return C.Counts(**fields)
    except (TypeError, ValueError):
        return None


def _gated_full_result(run_id: str, checkout: C.CheckoutIdentity,
                       config: C.Config, request: C.RunRequest,
                       status: C.Status, exit_code: int,
                       counts: C.Counts | None,
                       queue_s: float | None = None) -> C.RunResult | None:
    """Synthetic completed result for a skipped or joined full run.

    Never published: it reports another run's verdict, it is not new
    evidence. None when the verdict cannot be represented.
    """
    try:
        plan = _plan(request, config.runner.kind)
        command = _summary(config, plan, request, 1)
        result = _result(run_id=run_id, checkout=checkout, request=request,
                         plan=plan, command=command, status=status,
                         phase="complete", started=_iso_now(), runner_code=None,
                         exit_code=exit_code, origin="runner", queue_s=queue_s)
        return replace(result, counts=counts)
    except (C.Problem, TypeError, ValueError):
        return None


def _wait_full_verdict(domain: C.DomainPaths, checkout: C.CheckoutIdentity,
                       request: C.RunRequest, lease: dict,
                       signals: _Signals) -> dict | None:
    """Published summary for the leased run, or None when it can't be read.

    Returns None when the lease disappears without a matching summary, its
    owner dies, we are signalled, or the queue timeout expires: every one of
    those runs the suite normally (fail-closed).
    """
    deadline = time.monotonic() + request.queue_timeout_s
    while True:
        if signals.number is not None:
            return None
        try:
            summaries = history.read_history_summaries(
                domain, checkout, _FULL_SUMMARY_LIMIT)
        except BaseException:
            summaries = ()
        for summary in summaries:
            try:
                if (isinstance(summary, dict)
                        and summary.get("run_id") == lease["run_id"]):
                    return summary
            except Exception:
                continue
        live = history.read_full_lease(domain, checkout)
        if (live is None or live.get("run_id") != lease["run_id"]
                or not _pid_alive(live["pid"])):
            return None
        if time.monotonic() >= deadline:
            return None
        time.sleep(min(_FULL_JOIN_POLL_S,
                       max(0.0, deadline - time.monotonic())))


def _full_pre_admission(domain: C.DomainPaths, config: C.Config,
                        checkout: C.CheckoutIdentity, request: C.RunRequest,
                        run_id: str, signals: _Signals
                        ) -> tuple[str, C.RunResult | None, bool]:
    """Pre-admission full gate: skip, join, or run.

    Returns (action, result, lease_claimed). "skip" and "join" carry a
    completed, unpublished result (no start line ran, nothing is admitted);
    "run" carries None and, when lease_claimed, owns the coalescing lease
    until the outer finally releases it. Never raises: any uncertainty
    means ("run", None, False).
    """
    color = sys.stderr.isatty()
    try:
        child = _monorepo_child(config)
    except Exception:
        child = None
    baseline = None
    if not request.again:
        # Pre-admission only (see above): the admitted flow re-raises.
        try:
            baseline = history.read_history(domain, checkout).baseline
        except BaseException:
            baseline = None
        if baseline is not None:
            verdict = _full_skip_inputs(domain, config, checkout, request,
                                        baseline, child=child)
            if verdict is not None:
                short_sha, age_s = verdict
                skipped = _gated_full_result(
                    run_id, checkout, config, request, C.Status.PASSED, 0,
                    None)
                if skipped is not None:
                    if child is not None:
                        progress.emit(progress.format_child_unchanged(
                            child.declaration, short_sha, age_s,
                            color=color), quiet=request.quiet)
                        if request.verbose:
                            triggers = tuple(dict.fromkeys(
                                (".ptest.toml",
                                 *config.selection.full_triggers)))
                            progress.emit(
                                progress.format_child_skip_inputs(
                                    child.declaration, triggers,
                                    color=color), quiet=request.quiet)
                    else:
                        progress.emit(progress.format_already_verified(
                            short_sha, age_s, color=color),
                            quiet=request.quiet)
                    _remember_full_skip(skipped.run_id)
                    return ("skip", skipped, False)
        # Another checkout of this project (a worktree, or the main
        # checkout after a fast-forward) may already have passed exactly
        # this tree.
        elsewhere = _full_verified_elsewhere(domain, config, checkout,
                                             request, child=child)
        if elsewhere is not None:
            short_sha, age_s, where = elsewhere
            skipped = _gated_full_result(
                run_id, checkout, config, request, C.Status.PASSED, 0, None)
            if skipped is not None:
                if child is not None:
                    progress.emit(progress.format_child_unchanged(
                        child.declaration, short_sha, age_s, where=where,
                        color=color), quiet=request.quiet)
                    if request.verbose:
                        triggers = tuple(dict.fromkeys(
                            (".ptest.toml",
                             *config.selection.full_triggers)))
                        progress.emit(
                            progress.format_child_skip_inputs(
                                child.declaration, triggers,
                                color=color), quiet=request.quiet)
                else:
                    progress.emit(progress.format_verified_elsewhere(
                        short_sha, age_s, where, color=color),
                        quiet=request.quiet)
                _remember_full_skip(skipped.run_id)
                return ("skip", skipped, False)
    try:
        snapshot = _capture_source(
            domain, config, request, ensure_key=False,
            execution_tier=C.ExecutionTier.ADVANCED,
            runtime_identity=(baseline.runtime_identity
                              if baseline is not None else None),
            baseline=None if child is not None else baseline)
    except BaseException:
        # Pre-admission only (see above): the admitted flow re-raises.
        return ("run", None, False)
    if not request.again and config.runner.kind is C.RunnerKind.PYTEST:
        # Only runners that record a green baseline can ever skip; others
        # would be told to fix something that never helps.
        latest = _latest_full_summary(domain, checkout)
        shared_change: tuple[str, ...] | None = ()
        if (child is not None and baseline is not None and snapshot.clean
                and snapshot.digest == baseline.input_digest):
            shared_change = monorepo.shared_dependency_changes(
                child.git_root, child.children, baseline.head)
        reason = full_run_reason(
            baseline, snapshot, _policy_digest(config),
            last_failed=(latest is not None
                         and _summary_digest(latest) == snapshot.digest
                         and latest.get("status") != C.Status.PASSED.value),
            child=child is not None, shared_change=shared_change)
        if reason is not None:
            progress.emit(f"ptest: full gate runs: {render.terminal_text(reason)}",
                          quiet=request.quiet)
    digest = snapshot.digest
    if not isinstance(digest, str) or not digest:
        return ("run", None, False)
    if any(change.size is not None for change in snapshot.changes):
        # A gitignored file over the size limit is left out of the digest
        # (0.7.4 G10), so trees differing only in it share one: such a
        # tree never coalesces, as before 0.7.4 when it had no digest.
        return ("run", None, False)
    try:
        sequence = history.next_sequence(domain, checkout)
    except BaseException:
        sequence = 0
    coverage = pytest_adapter.coverage_proof(_coverage_config(config, request))
    lease = {"version": 1, "digest": digest, "run_id": run_id,
             "pid": os.getpid(), "started_at": _iso_now(),
             "sequence": sequence, "coverage": coverage}
    if history.claim_full_lease(domain, checkout, lease):
        return ("run", None, True)
    try:
        live = history.read_full_lease(domain, checkout)
    except BaseException:
        live = None
    if (live is None or live.get("digest") != digest
            or live.get("coverage") != coverage):
        # Different inputs or coverage mode (or an unreadable lease):
        # normal scheduler queueing, without holding a lease for another
        # fingerprint. A --cov run never joins a plain one, nor the reverse.
        return ("run", None, False)
    if not _pid_alive(live["pid"]):
        history.release_full_lease(domain, checkout, live["run_id"])
        if history.claim_full_lease(domain, checkout, lease):
            return ("run", None, True)
        return ("run", None, False)
    progress.emit(progress.format_joined_full_run(live["pid"], color=color),
                  quiet=request.quiet)
    waited_from = time.monotonic()
    summary = _wait_full_verdict(domain, checkout, request, live, signals)
    if summary is None:
        return ("run", None, False)
    try:
        status = C.Status(summary["status"])
        exit_code = summary["exit_code"]
        if isinstance(exit_code, bool) or not isinstance(exit_code, int):
            return ("run", None, False)
    except (KeyError, TypeError, ValueError):
        return ("run", None, False)
    joined = _gated_full_result(run_id, checkout, config, request, status,
                                exit_code, _joined_counts(summary.get("counts")),
                                queue_s=time.monotonic() - waited_from)
    if joined is None:
        return ("run", None, False)
    return ("join", joined, False)


class _SetupAlreadyCurrent(Exception):
    """A setup-only run found setup current once its admission was granted."""


def execute(domain: C.DomainPaths, config: C.Config,
            request: C.RunRequest, *,
            _setup_recheck: Callable[[], bool] | None = None,
            _defer_failure_end: bool = False) -> C.RunResult:
    """Run one admitted command and return its typed outcome.

    ``_defer_failure_end`` (pre-setup only) leaves a non-passing run's end
    line to the caller, which builds its own result and prints it last.

    Every returned result carries ``next_action`` (the decision behind the
    ``next:`` line and the run document); a failure while deciding or
    recording the repeat marker never changes the outcome (A4).
    """
    facts = _new_next_facts(domain, config, request)
    token = _NEXT_FACTS.set(facts)
    # ptest optimize (0.10.0): generated pytest controls and the session note.
    # Best effort; with no session and no archive nothing is set at all.
    optimize = optimize_run.begin(domain, config, request)
    if optimize is not None and optimize.note and facts.note is None:
        facts.note = optimize.note
    try:
        result = _execute(domain, config, request, _setup_recheck=_setup_recheck,
                          _defer_failure_end=_defer_failure_end)
        result = replace(result, next_action=_next_for(result))
    finally:
        _NEXT_FACTS.reset(token)
        optimize_run.end_controls(optimize)
    _record_repeat(facts, result)
    if optimize is not None:
        optimize.skipped = facts.note in optimize_run.SKIP_NOTES
        optimize_run.finish(optimize, result, None)
    return result


def _record_repeat(facts: _NextFacts, result: C.RunResult) -> None:
    """Remember a retryable outcome (or forget it): the repeat marker (D9)."""
    if facts.request is None or facts.request.setup_only or facts.checkout is None:
        return
    try:
        key = (next_action.outcome_key(result, scopes=facts.scopes)
               if facts.scopes is not None else None)
        history.record_next_outcome(facts.domain, facts.checkout, key)
    except Exception:
        pass


def _execute(domain: C.DomainPaths, config: C.Config,
             request: C.RunRequest, *,
             _setup_recheck: Callable[[], bool] | None = None,
             _defer_failure_end: bool = False) -> C.RunResult:
    if not isinstance(domain, C.DomainPaths) or not isinstance(config, C.Config):
        raise TypeError("execute requires DomainPaths and Config")
    if not isinstance(request, C.RunRequest):
        raise TypeError("execute requires RunRequest")
    try:
        checkout: C.CheckoutIdentity | None = _checkout(config)
    except C.Problem:
        # A rootless config keeps the historical dispatch precedence below
        # (capability/mode errors first); the state check needs a root.
        checkout = None
    if checkout is not None:
        # State inside the repository would count ledger/history writes as
        # source changes (and land the secret input key in the working tree);
        # refuse once, before shadow/probe/setup dispatch and any bootstrap.
        platform.validate_state_outside_checkout(domain, _state_anchor(checkout))
    if request.shadow:
        return _execute_shadow(domain, config, request)
    if request.probe is not None or request.mode is C.Mode.PROBE:
        return _execute_probe(domain, config, request)
    native_pytest = config.runner.kind is C.RunnerKind.PYTEST
    native_runner = native_pytest
    vitest_candidate = (config.runner.kind is C.RunnerKind.VITEST
                        and vitest_full.full_command_qualified(config, request))
    adapter = adapter_for(config.runner.kind)
    catalog_profile = (adapter.qualified_profile(config) if native_runner else None)
    if (native_pytest and request.mode is C.Mode.AUTOMATIC
            and (catalog_profile is None or config.config_path is None)):
        raise _problem("unsupported-capability",
                       "pytest automatic selection requires a qualified profile")
    if checkout is None:
        checkout = _checkout(config)
    needs_history = native_runner and (
        request.mode is C.Mode.AUTOMATIC or catalog_profile is not None)
    if needs_history:
        # History qualification is read-only and therefore cannot bootstrap the
        # normal account coordinator. Initialize it before the first-run read.
        scheduler.initialize(domain)
        stored_profile = history.read_qualified_profile(
            domain, checkout, config.runner.kind)
        history_view = history.read_history(domain, checkout)
    else:
        stored_profile = None
        history_view = C.HistoryView(baseline=None, limitations=())
    # A stored observation can refine, but never create, a closed catalog
    # declaration.  Configuration changes therefore revoke admission until
    # the current command matches the registry's static tuple again.
    qualified_profile = None
    if catalog_profile is not None:
        if request.mode is C.Mode.AUTOMATIC and history_view.baseline is not None:
            # Automatic selection after the first baseline must be refined by
            # the consumed authenticated profile. A catalog match alone is
            # enough to establish the first full baseline, but never enough to
            # authorize a repeat selected plan.
            qualified_profile = ({} if stored_profile is None else {
                "source": "stored", **stored_profile})
        else:
            qualified_profile = dict(catalog_profile)
    support = (adapter.compound_support(
                   config, qualified_profile=qualified_profile) if native_runner else
               C.CompoundSupport(
                   selection=False, parallel_identity=False, profile=None,
                   limitations=(_reason("unsupported-capability",
                                        "runner has no compound profile"),)))
    advanced = native_runner and support.profile is not None
    if native_pytest:
        allowed = {C.Mode.SCOPED, C.Mode.FULL}
        if advanced or catalog_profile is not None:
            # A cataloged project may have a prior baseline whose private
            # authenticated profile was removed or invalidated.  Permit the
            # automatic request to fail closed to the configured full gate;
            # only a consumed profile may enter the advanced path above.
            allowed.add(C.Mode.AUTOMATIC)
        if request.mode not in allowed:
            raise _problem("unsupported-capability", "pytest execution requires explicit scope or --full")
        if request.mode is C.Mode.FULL and request.base is not None:
            raise _problem("invalid-config", "--base is unavailable with explicit pytest full execution")
        if request.mode is C.Mode.FULL and "." in config.runner.test_roots:
            raise _problem("unsupported-capability", "pytest full execution does not support a dot test root")
    elif config.runner.kind not in (C.RunnerKind.COMMAND, C.RunnerKind.VITEST,
                                    C.RunnerKind.JEST,
                                    C.RunnerKind.GO, C.RunnerKind.CARGO):
        raise _problem("unsupported-capability", "native profile execution is deferred")
    if request.mode is not C.Mode.SCOPED and request.argv:
        raise _problem("invalid-config", "literal command arguments require scoped mode")
    # A non-native runner is exclusive unless its adapter can bound its own
    # workers; only a capped native runner shares the machine, everything
    # else keeps the whole machine.
    if (not native_runner and not adapter.caps_natively
            and not adapter.requires_exclusive(config)):
        raise _problem("unsupported-capability", "command execution requires exclusive admission")
    run_id = secrets.token_hex(16)
    planning_runtime = (
        history_view.baseline.runtime_identity
        if advanced and request.mode is C.Mode.AUTOMATIC
        and history_view.baseline is not None else None)
    source_baseline = (
        history_view.baseline
        if advanced and request.mode is C.Mode.AUTOMATIC else None)
    planning_snapshot = (_capture_source(
        domain, config, request, ensure_key=False,
        execution_tier=C.ExecutionTier.ADVANCED,
        runtime_identity=planning_runtime, baseline=source_baseline)
                        if advanced else C.InputSnapshot(
                            digest=None, compatibility=None, head=None, clean=False))
    plan = (_advanced_plan(config, request, planning_snapshot,
                           history_view, support)
            if advanced else _plan(request, config.runner.kind))
    if (native_pytest and not advanced and catalog_profile is not None
            and request.mode is C.Mode.AUTOMATIC and plan.execution == "full"):
        # An unqualified repeat automatic request is a basic full gate, not
        # an automatic-mode plan handed to the basic adapter.
        plan = replace(plan, mode=C.Mode.FULL)
    # Section F: a full gate runs the project's own checked-in suite. The
    # run result and the human output carry the label built from the
    # bridge-owned attempt report; the static prediction stays out of the
    # plan so it can never share the real label's code and wording.
    if advanced and plan.execution == "none":
        # A qualified automatic selection may prove that no test is affected.
        # This is a completed policy decision, not a native attempt: do not
        # hand an empty argv to a bridge that cannot authenticate collection.
        started = _iso_now()
        no_tests_valid = _source_valid(planning_snapshot, planning_snapshot)
        try:
            result = _result(
                run_id=run_id, checkout=checkout, request=request, plan=plan,
                command=_summary(config, plan, request, 1),
                status=C.Status.NO_TESTS_NEEDED, phase="complete", started=started,
                runner_code=0, exit_code=0, origin="ptest",
                reasons=plan.reasons, limitations=_source_limitations(planning_snapshot),
                input_before=planning_snapshot, input_after=planning_snapshot,
                source_valid=no_tests_valid)
            result = replace(
                result, sequence=history.next_sequence(domain, checkout),
                policy_digest=_policy_digest(config),
            )
            publication = history.publish_outcome(domain, checkout, result, None)
            result = replace(
                result, baseline_published=publication.baseline_published,
                reasons=_unique_reasons(result.reasons + publication.reasons),
            )
            return _export(domain, checkout, request, result)
        except (C.Problem, OSError):
            return _export(domain, checkout, request, _incomplete(
                result,
                _reason("coordinator-unavailable",
                        "advanced no-tests-needed history could not be committed"),
            ))
    # The command summary is redacted and never includes token values.
    # A qualified xdist pytest project (basic profile) requests its own
    # worker count: an explicit -n N requests N, -n auto requests the
    # machine's max slots, both capped by ptest --workers. [runner] workers
    # is ignored for pytest xdist. Anything else requests one slot.
    # Config -n N is unbounded, but the command summary and admission
    # contracts cap workers/slots at 64, so the request is clamped to that
    # ceiling before _summary/AdmissionRequest; the scheduler still grants
    # min(requested, max_slots).
    # Scoped caller arguments join the runner args before admission (the
    # adapter binds them into the same native argv), so the tier sees the
    # same effective args the adapter will: a caller -n 0 serializes.
    # A --cov request joins too: its coverage options decide whether the
    # pytest-cov pair must qualify for the parallel tier.
    tier_config = _coverage_config(config, request)
    if plan.execution == "scoped" and request.argv:
        if config.runner.kind is C.RunnerKind.JEST:
            tier_config = replace(
                tier_config, runner=replace(
                    tier_config.runner,
                    scope_argv=(tuple(tier_config.runner.scope_argv)
                                + tuple(request.argv))))
        else:
            tier_config = replace(
                tier_config, runner=replace(
                    tier_config.runner,
                    args=tuple(tier_config.runner.args) + tuple(request.argv)))
    if request.verbose and config.runner.kind is C.RunnerKind.JEST:
        # The forwarded --verbose joins the same effective args the adapter
        # binds.
        tier_config = replace(
            tier_config, runner=replace(
                tier_config.runner,
                args=tuple(tier_config.runner.args) + ("--verbose",)))
    elif (request.verbose
            and config.runner.kind in (C.RunnerKind.PYTEST, C.RunnerKind.VITEST)):
        # The forwarded -v joins the same effective args the adapter binds.
        tier_config = replace(
            tier_config, runner=replace(
                tier_config.runner,
                args=tuple(tier_config.runner.args) + ("-v",)))
    tier = (executability.parallel_request(tier_config)
            if native_pytest else None)
    # The serial fallback may come from an environment the declared setup
    # changes (first run in a fresh checkout): set up first, then decide
    # parallelism, so the grant is never resized afterwards. The setup runs
    # inside the admission try, after any --full skip/join decision.
    presetup_pending = (
        tier is not None and tier.environment and tier.active
        and config.setup is not None and not request.no_setup
        and not request.setup_only
        and _required_setup_state(config, checkout, domain) is not None)
    # A non-native runner reserves the whole machine unless ptest can bound
    # it through its adapter: a capped native runner shares the machine, an
    # unknown one keeps it whole. The decision is made once, on the same
    # effective args the adapter binds, and handed to prepare so admission
    # and the command always agree.
    runner_bound = (adapter.native_bound(tier_config)
                    if adapter.caps_natively else None)
    bounded_runner = runner_bound is not None
    exclusive_admission = not native_runner and not bounded_runner
    # A qualified xdist pytest project requests its tier worker count on
    # the basic path. An advanced full or scoped run may do the same: a
    # full run's complete coverage/worker evidence can earn the
    # parallel-identity profile that later selected runs need, while a
    # scoped verdict never depends on coverage completeness. An advanced
    # selected run without that consumed proof stays serial, as does any
    # advanced run the tier does not admit.
    def _slot_decision(tier_: executability.ParallelRequest | None
                       ) -> tuple[int, int, bool]:
        tier_admits = tier_ is not None and tier_.active and tier_.reason is None
        if tier_admits and (not advanced or plan.execution in ("full", "scoped")
                            or support.parallel_identity):
            if tier_.auto:
                requested_slots = scheduler.effective_limits(domain).max_slots
            elif tier_.workers is not None:
                requested_slots = tier_.workers
            else:
                requested_slots = 1
            project_slots = min(requested_slots, 64)
            if request.workers is not None:
                requested_slots = min(requested_slots, request.workers)
            requested_slots = min(requested_slots, 64)
        elif bounded_runner:
            # ptest caps a bounded runner at its grant, so the request is its
            # parallelism: an explicit project worker count, else half the
            # machine (init's default workers=1 is not a choice), never more
            # than --workers.
            requested_slots = (config.runner.workers if config.runner.workers > 1
                               else max(1, (scheduler.effective_limits(domain).max_slots or 2) // 2))
            if runner_bound.limit is not None:
                # Never raise a ceiling the project set itself.
                requested_slots = min(requested_slots, runner_bound.limit)
            project_slots = min(requested_slots, 64)
            if request.workers is not None:
                requested_slots = min(requested_slots, request.workers)
            requested_slots = min(requested_slots, 64)
        else:
            requested_slots = 1 if (native_pytest and not advanced) else min(
                config.runner.workers,
                config.runner.workers if request.workers is None else request.workers,
            )
            project_slots = 1 if (native_pytest and not advanced) else config.runner.workers
        needs_parallel_baseline = (
            advanced and plan.execution == "selected" and not support.parallel_identity
            and tier_admits)
        if needs_parallel_baseline or (advanced and not tier_admits):
            requested_slots = project_slots = 1
        return requested_slots, project_slots, needs_parallel_baseline

    requested_slots, project_slots, needs_parallel_baseline = _slot_decision(tier)
    started = _iso_now()
    run_mono = time.monotonic()

    def _announce() -> C.CommandSummary:
        if request.workers is not None and requested_slots < project_slots:
            # Make a caller's cap visible: the queue already shares the machine,
            # so a lower --workers only slows this run down.
            progress.emit(progress.format_workers_cap(requested_slots, project_slots),
                          quiet=request.quiet)
        summary = _summary(config, plan, request, requested_slots)
        _emit_start(checkout=checkout, config=config, request=request,
                    plan=plan, workers=requested_slots,
                    snapshot=planning_snapshot, history_view=history_view)
        _emit_last_gate_refusal(domain, checkout, request, config)
        return summary

    # With a pre-setup owed, the start line waits for the final worker count.
    command = None if presetup_pending else _announce()

    def _finish(result: C.RunResult) -> C.RunResult:
        if vitest_candidate:
            # Include failed launch, protocol, quiescence and export/finalize
            # early exits; none may leave an older green reusable.
            history._withdraw_verified(domain, checkout, result)
        if not (_defer_failure_end and result.status is not C.Status.PASSED):
            _emit_end(request, result, run_mono,
                      baseline_note=_baseline_note(
                          plan=plan, advanced=advanced, result=result,
                          color=sys.stderr.isatty()),
                      coverage_declared=bool(config.runner.coverage_args),
                      reuse_config=(_config_label(config)
                                    if _reuse_only(config) else None))
        return result

    signals = _Signals()
    previous = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        previous[signum] = signal.signal(signum, signals.handler)
    enqueued_at = time.monotonic()
    queue_s = None
    report_binding = None
    full_lease_claimed = False
    verification_token = None
    try:
        if request.mode is C.Mode.FULL:
            # The pre-admission gate (skip verified work, coalesce
            # duplicates) must never break a run: uncertainty runs normally.
            try:
                action, gated, full_lease_claimed = _full_pre_admission(
                    domain, config, checkout, request, run_id, signals)
            except Exception:
                action, gated, full_lease_claimed = ("run", None, False)
            if action == "skip":
                _set_next_note("already verified")
                return _export(domain, checkout, request, gated)
            if action == "join":
                _set_next_note("joined the running full run")
                return _finish(_export(domain, checkout, request, gated))
        if presetup_pending:
            setup_result = run_setup_only(
                domain, config, queue_timeout_s=request.queue_timeout_s,
                fixture_domain=request.fixture_domain,
                _defer_failure_end=True)
            tier = executability.parallel_request(tier_config, after_setup=True)
            requested_slots, project_slots, needs_parallel_baseline = (
                _slot_decision(tier))
            command = _announce()
            if setup_result is not None and setup_result.status is not C.Status.PASSED:
                # Reported exactly like a setup failure inside the guard:
                # setup-failed line, then the single end line, under the
                # caller's request (so --result-json is written).
                if setup_result.exit_code == 130:
                    failed = _cancel_result(
                        run_id, checkout, request, plan, command, 2,
                        time.monotonic() - run_mono)
                else:
                    progress.emit(progress.format_setup_failed(
                        exit_code=setup_result.runner_exit_code),
                        quiet=request.quiet)
                    setup_s = setup_result.timings.execution_s
                    failed = _result(
                        run_id=run_id, checkout=checkout, request=request,
                        plan=plan, command=command, status=setup_result.status,
                        phase="complete", started=started, runner_code=None,
                        exit_code=setup_result.exit_code, origin="setup",
                        reasons=setup_result.reasons,
                        attempt=C.AttemptResult(
                            attempt_id="a001", phase="setup",
                            status=setup_result.status,
                            raw_exit_code=setup_result.runner_exit_code,
                            final_exit_code=setup_result.exit_code,
                            source_valid=False, inventory_complete=False,
                            timings=C.Timings(setup_s=setup_s)),
                        queue_s=setup_result.timings.queue_s, setup_s=setup_s)
                return _finish(_export(domain, checkout, request, failed))
        owner = platform.process_identity(os.getpid())
        if owner is None:
            raise _problem("ownership-uncertain", "caller identity cannot be verified")
        memory = config.resources.memory_mb_per_worker or None
        admission = C.AdmissionRequest(
            run_id=run_id, checkout=checkout, owner=owner,
            slots=requested_slots, exclusive=exclusive_admission,
            locks=config.resources.locks, memory_mb=memory,
            deadline=time.monotonic() + request.queue_timeout_s,
            fixture=domain.fixture,
        )
        admitted = wait_for_grant(
            domain, admission, queue_timeout_s=request.queue_timeout_s,
            quiet=request.quiet, verbose=request.verbose, signals=signals,
            waiting_since=enqueued_at)
        if admitted is None:
            return _finish(_export(domain, checkout, request, _cancel_result(
                run_id, checkout, request, plan, command,
                signals.number, time.monotonic() - enqueued_at)))
        ticket, grant = admitted
        queue_s = time.monotonic() - enqueued_at
        if request.verbose:
            progress.emit(
                f"ptest: -v grant: {grant.slots} "
                f"slot{'s' if grant.slots != 1 else ''} "
                f"after {progress.format_duration(queue_s)}",
                quiet=request.quiet)
        # A signal delivered in the narrow GRANTED window must cancel before
        # any guard is spawned. A failed CAS cannot authorize another launch.
        if signals.number is not None:
            if scheduler.cancel_pending(domain, ticket, owner):
                return _finish(_export(domain, checkout, request, _cancel_result(
                    run_id, checkout, request, plan, command,
                    signals.number, time.monotonic() - enqueued_at)))
            raise _problem("ownership-uncertain", "pending cancellation could not be confirmed")
        try:
            setup_current = _setup_recheck is not None and _setup_recheck()
        except BaseException:
            # The grant exists but no guard does: release it, never hold it.
            scheduler.cancel_pending(domain, ticket, owner)
            raise
        if setup_current:
            # Another run finished the same setup while this one queued.
            scheduler.cancel_pending(domain, ticket, owner)
            raise _SetupAlreadyCurrent
        if native_runner or vitest_candidate:
            # The queue can outlive edits to the command, resource locks, or
            # project identity. Never launch the previously resolved config
            # under a grant that was obtained for different inputs.
            try:
                resolved = config_api.resolve_config(checkout.root)
                if (resolved.problem is not None
                        or resolved.config != replace(config, checkout=None)):
                    raise _problem("changed-during-run",
                                   "runner configuration changed while awaiting admission")
            except BaseException:
                scheduler.cancel_pending(domain, ticket, owner)
                raise
        attempt = _attempt(grant, checkout)
        effective = _effective_config(config, request, plan, grant)
        expected_runtime_identity = (
            vitest_full.runtime_identity(config) if vitest_candidate else
            history_view.baseline.runtime_identity
            if (advanced and plan.execution == "selected"
                and history_view.baseline is not None)
            else None)
        decision = (adapter.decision.set(runner_bound)
                    if adapter.decision is not None else None)
        try:
            prepared = (adapter.prepare_advanced(
                effective, plan, grant, attempt,
                expected_runtime_identity=expected_runtime_identity)
                        if advanced else adapter.prepare(effective, plan, grant, attempt))
        except BaseException:
            # No guard exists yet, so an adapter rejection must not leave a
            # never-registered GRANTED lease charging the checkout.
            if decision is not None:
                adapter.decision.reset(decision)
                decision = None
            scheduler.cancel_pending(domain, ticket, owner)
            raise
        if decision is not None:
            adapter.decision.reset(decision)
        prepared = replace(prepared, env_updates=prepared.env_updates + (
            ("PTEST_PROJECT_ID", checkout.project_id),
            ("PTEST_CHECKOUT_ID", checkout.checkout_id),
            ("PTEST_RUN_ID", grant.run_id),
            ("PTEST_ATTEMPT_ID", attempt.attempt_id),
            ("PTEST_WORKER_ID", "w000"),
            ("PTEST_RESOURCE_PREFIX", attempt.resource_prefix),
        ))
        if advanced and native_pytest:
            prepared = replace(
                prepared,
                env_updates=prepared.env_updates + (
                    ("PTEST_PYTEST_COMMAND_VARIANTS",
                     _configured_pytest_command_variants(config)),
                ),
            )
        try:
            setup_prepared = _setup_prepared(
                effective, checkout, request, prepared, domain, grant, attempt)
            setup_fingerprint_before = (
                None if setup_prepared is None
                else _setup_fingerprint(effective, checkout))
        except BaseException:
            # No guard exists yet, so a no-setup refusal or setup declaration
            # rejection must release the granted lease without a child.
            scheduler.cancel_pending(domain, ticket, owner)
            raise
        if request.verbose:
            runner_argv = render.terminal_text(" ".join(prepared.argv))
            fixed = len("ptest: -v runner: ")
            progress.emit(
                f"ptest: -v runner: {progress.fit_text(runner_argv, fixed=fixed)}",
                quiet=request.quiet)
        if setup_prepared is None:
            if request.verbose:
                setup_skip = ("none declared" if config.setup is None
                              else "current")
                progress.emit(f"ptest: -v setup: skipped ({setup_skip})",
                              quiet=request.quiet)
        else:
            try:
                stored = _stored_setup_fingerprint(domain, checkout)
            except (C.Problem, OSError):
                # The same read succeeded inside _setup_prepared moments
                # ago; a display re-read must never fail the admitted run.
                stored = "<unreadable>"
            setup_reason = "first run" if stored is None else "inputs changed"
            progress.emit(progress.format_setup_start(
                setup_prepared.argv, reason=setup_reason), quiet=request.quiet)
        if native_runner:
            try:
                report_binding = reports.allocate_report(
                    domain, checkout,
                    run_id=grant.run_id,
                    nonce=grant.nonce,
                    attempt_id=attempt.attempt_id,
                    runner=config.runner.kind,
                    execution_mode=plan.execution,
                    effective_profile=(C.ExecutionTier.ADVANCED.value
                                       if advanced else C.ExecutionTier.BASIC_SERIAL.value),
                    coverage_expected=pytest_adapter.measures_coverage(
                        effective, plan.execution),
                )
            except BaseException:
                scheduler.cancel_pending(domain, ticket, owner)
                raise
            report_env = (
                ("PTEST_GRANT_NONCE", grant.nonce),
                ("PTEST_PYTEST_ATTEMPT", attempt.attempt_id),
                ("PTEST_PYTEST_EXECUTION", plan.execution),
                ("PTEST_PYTEST_REPORT_PATH", str(report_binding.path)),
            )
            prepared = replace(prepared, report_path=report_binding.path,
                               env_updates=prepared.env_updates + report_env)
            if config.runner.kind is C.RunnerKind.PYTEST:
                # Dependency recording (D9) and the deselect binding (D7):
                # env only, never a failure.
                prepared = _selection_prepare_run(
                    domain, config, request, prepared, report_binding,
                    grant.run_id)
        if signals.number is not None:
            if scheduler.cancel_pending(domain, ticket, owner):
                return _finish(_export(domain, checkout, request, _cancel_result(
                    run_id, checkout, request, plan, command, signals.number, queue_s)))
            raise _problem("ownership-uncertain", "pending cancellation could not be confirmed")
        # Capture the initial identity after exclusive admission and queue wait,
        # immediately before launching the admitted command.
        try:
            input_before = _capture_source(
                domain, effective, request, ensure_key=True,
                execution_tier=(C.ExecutionTier.ADVANCED if advanced
                                else C.ExecutionTier.BASIC_SERIAL),
                runtime_identity=expected_runtime_identity,
                baseline=source_baseline)
        except BaseException:
            # Capture has the same pre-launch ownership obligation as prepare.
            scheduler.cancel_pending(domain, ticket, owner)
            raise
        if signals.number is not None:
            if scheduler.cancel_pending(domain, ticket, owner):
                return _finish(_export(domain, checkout, request, _cancel_result(
                    run_id, checkout, request, plan, command, signals.number, queue_s)))
            raise _problem("ownership-uncertain", "pending cancellation could not be confirmed")
        gate_snapshot: C.InputSnapshot | None = None
        ambient = _Ambient(argv=_ambient_argv(config, request, report_binding))

        def decide_attempt() -> C.Reason | None:
            nonlocal gate_snapshot, input_before, expected_runtime_identity, verification_token
            prior_runtime = expected_runtime_identity
            if vitest_candidate and setup_prepared is not None:
                expected_runtime_identity = vitest_full.runtime_identity(effective)
            if setup_prepared is not None:
                setup_reason = _finish_setup(
                    domain, effective, checkout, setup_fingerprint_before)
                if setup_reason is not None:
                    return setup_reason
            if ambient.argv and not ambient.ran:
                # The declared fingerprint runs once, here: after setup and
                # before the source capture, so a command that writes an
                # input file is caught as changed-during-run (R42).
                ambient_reason = _decide_ambient(
                    ambient, domain=domain, checkout=checkout,
                    request=request, prepared=prepared, run_id=run_id,
                    report_path=report_binding.path,
                    cancelled=lambda: signals.number is not None)
                if ambient_reason is not None:
                    return ambient_reason
            gate_snapshot = _capture_source(
                domain, effective, request, ensure_key=False,
                execution_tier=(C.ExecutionTier.ADVANCED if advanced
                                else C.ExecutionTier.BASIC_SERIAL),
                runtime_identity=expected_runtime_identity,
                baseline=source_baseline)
            if vitest_candidate and setup_prepared is not None and prior_runtime is None:
                # A first dependency install supplies runtime authority only
                # after setup; tracked input identity still must stay stable.
                input_before = replace(input_before,
                    compatibility=gate_snapshot.compatibility,
                    limitations=gate_snapshot.limitations)
            if plan.execution == "full" and (advanced or vitest_candidate):
                verification_token = verified.begin_full(
                    domain, checkout.project_id, gate_snapshot.digest,
                    coverage=pytest_adapter.coverage_proof(effective))
            if (native_runner and plan.execution == "full"
                    and (input_before.digest is None
                         or gate_snapshot.digest is None)):
                return _reason(
                    "unknown-input",
                    "required pytest content identity is unavailable")
            invalidation = _source_invalidation(input_before, gate_snapshot)
            if (invalidation is not None
                    and setup_prepared is not None
                    and invalidation.code == "changed-during-run"
                    and _changed_path_classes(input_before, gate_snapshot)
                    == ("ignored",)):
                # Setup writes gitignored outputs by design (npm/pnpm
                # install, husky's prepare hook dir, uv sync); the run is
                # judged against the post-setup state. Tracked or
                # untracked changes by setup still invalidate it.
                input_before = gate_snapshot
                invalidation = None
            if invalidation is None and ambient.stop:
                # R44: no T1 node and nothing promoted. A completed policy
                # decision, taken only when no source invalidation wins.
                return _reason("no-tests-needed", "no tests were executed")
            return invalidation

        try:
            # Evidence follows what will actually run, not the request label:
            # a bare AUTOMATIC request may execute the full gate. Every run
            # reads full-run evidence; only a non-full run adds the newest
            # scoped deadline kill, which can only raise its bound.
            full_run = plan.execution == "full"
            run_evidence = history.comparable_run_evidence(
                domain, checkout, full=full_run)
            limit, source = resolve_compound_timeout(
                effective.runner, request, run_evidence,
                _no_history_estimate(effective, checkout, request,
                                     history_view, run_evidence),
                kill_s=None if full_run else history.non_full_kill_s(domain, checkout))
            if request.verbose:
                progress.emit(
                    f"ptest: -v compound deadline: {limit:.0f}s ({source})",
                    quiet=request.quiet)
            token = _COMPOUND_TIMEOUT_S.set(limit)
            source_token = _COMPOUND_TIMEOUT_SOURCE.set(source)
            stall_token = _STALL_TIMEOUT_S.set(_stall_timeout_s(effective))
            decision_token = _DECISION_TIMEOUT_S.set(
                _decision_budget_s(ambient.argv))
            try:
                raw_guard, frames, execution_s = _run_guard(
                    domain, grant, prepared, signals, decide_attempt,
                    setup_prepared)
            finally:
                _COMPOUND_TIMEOUT_S.reset(token)
                _COMPOUND_TIMEOUT_SOURCE.reset(source_token)
                _STALL_TIMEOUT_S.reset(stall_token)
                _DECISION_TIMEOUT_S.reset(decision_token)
        except (C.Problem, OSError):
            # A launch failure before registration is still cancellable.  Once
            # registration wins the CAS, cancellation deliberately retains the
            # live lease for scheduler recovery instead of guessing release.
            reasons = (_reason("state-unavailable", "guard execution could not be completed"),)
            parallel_reason = _parallel_worker_reason(
                tier, requested_slots, grant.slots,
                needs_parallel_baseline=needs_parallel_baseline)
            if parallel_reason is not None:
                reasons += (parallel_reason,)
            try:
                scheduler.cancel_pending(domain, ticket, owner)
            except C.Problem:
                reasons += (_reason("ownership-uncertain", "pending grant remains unconfirmed"),)
            status, code, origin, number = _outcome(None, signals.number, None, True)
            return _finish(_export(domain, checkout, request, _result(
                run_id=run_id, checkout=checkout, request=request, plan=plan,
                command=command, status=status, phase="execution", started=started,
                runner_code=None, exit_code=code, origin=origin, signal_number=number,
                granted=grant, reasons=reasons,
                limitations=_source_limitations(input_before),
                input_before=input_before, queue_s=queue_s)))
        setup_raw = (None if frames.setup_facts is None
                     else frames.setup_facts["raw_exit_code"])
        setup_problem = (
            None if frames.setup_facts is None
            or frames.setup_facts["problem"] is None
            else C.Problem(**frames.setup_facts["problem"])
        )
        if frames.setup_facts is not None:
            line = _setup_failed_line(setup_raw=setup_raw,
                                      setup_problem=setup_problem)
            progress.emit(
                line if line is not None
                else progress.format_setup_done(frames.setup_elapsed_s),
                quiet=request.quiet)
        setup_failed = (
            frames.setup_facts is not None
            and (setup_raw != 0 or setup_problem is not None)
        )
        raw, guard_problem = _attempt_facts(frames)
        stall_dumps_printed = 0
        if (signals.number is None and guard_problem is not None
                and guard_problem.code in ("post-test-stall", "execution-timeout")
                and prepared.report_path is not None):
            # The guard is reaped above; its SIGWINCH dumps are on disk when
            # the bridge registered them. Printing never fails the run and
            # never reaches JSON, history or exports.
            try:
                stall_dumps_printed = stack_dumps.emit(
                    prepared.report_path, guard_problem.code)
            except Exception:
                stall_dumps_printed = 0
        stopped_at_gate = frames.decision_reason is not None
        continued_handoff, cancelled_handoff = _command_handoffs(frames)
        stopped_handoff = (
            stopped_at_gate and frames.ready is not None
            and frames.decision_sent and not frames.phase
            and frames.facts is None)
        setup_handoff = (
            setup_failed and frames.setup_phase and frames.setup_facts is not None
            and not frames.phase and frames.draining and frames.eof)
        protocol_valid = _handoff_valid(
            frames, continued_handoff or stopped_handoff or cancelled_handoff
            or setup_handoff)
        # Section F: the run label comes from the bridge-owned attempt
        # report consumed below, never from the static prediction above.
        reasons: tuple = ()
        # R44: a stop whose reason is no-tests-needed is a completed policy
        # decision (nothing was left to run), never an incomplete run.
        completed_stop = bool(
            ambient.stop and stopped_handoff and protocol_valid
            and frames.decision_reason is not None
            and frames.decision_reason.code == "no-tests-needed"
            and signals.number is None and not cancelled_handoff)
        incomplete = (not protocol_valid
                      or (stopped_at_gate and not completed_stop)
                      or cancelled_handoff)
        if incomplete:
            if not protocol_valid:
                reasons += (_reason(
                    "protocol-mismatch", "guard handoff was incomplete"),)
        if frames.decision_reason is not None:
            reasons += (frames.decision_reason,)
        if setup_failed:
            if setup_problem is not None:
                if setup_problem.code == "missing-executable":
                    reasons += (_reason("missing-executable", "setup could not be launched"),)
                else:
                    incomplete = True
                    reasons += (_reason("state-unavailable", "declared setup failed in the guard"),)
            if not setup_handoff:
                incomplete = True
            raw = setup_raw
            guard_problem = setup_problem
        else:
            failed, reason = _attempt_failure(
                raw, raw_guard, guard_problem, signals.number,
                stopped_at_gate=stopped_at_gate,
                stall_dumps_printed=stall_dumps_printed)
            if reason is not None:
                incomplete = incomplete or failed
                reasons += (reason,)
        status, final_code, origin, signal_number = _outcome(
            raw, signals.number, guard_problem, incomplete)
        if completed_stop and not incomplete:
            status, final_code, origin, signal_number = (
                C.Status.NO_TESTS_NEEDED, 0, "ptest", None)
        if setup_failed:
            origin = "setup"
        setup_s = frames.setup_elapsed_s
        execution_elapsed = (
            None if setup_failed else max(
                0.0, execution_s - (setup_s or 0.0)))
        setup_attempts = ()
        if frames.setup_facts is not None and not setup_failed:
            setup_attempts = (C.AttemptResult(
                attempt_id="a001", phase="setup", status=C.Status.PASSED,
                raw_exit_code=0, final_exit_code=0, source_valid=False,
                inventory_complete=False,
                timings=C.Timings(setup_s=setup_s),
            ),)
        execution_not_run = stopped_handoff or cancelled_handoff
        attempt_result = C.AttemptResult(
            attempt_id="a001", phase="setup" if setup_failed else "execution",
            status=C.Status.NOT_RUN if execution_not_run else status,
            raw_exit_code=None if execution_not_run else raw,
            final_exit_code=None if execution_not_run else final_code,
            source_valid=False, inventory_complete=False,
            timings=(C.Timings(setup_s=setup_s) if setup_failed else
                     (None if execution_not_run else C.Timings(
                         execution_s=execution_elapsed))),
        )
        parallel_reason = _parallel_worker_reason(
            tier, requested_slots, grant.slots,
            needs_parallel_baseline=needs_parallel_baseline)
        if parallel_reason is not None:
            reasons += (parallel_reason,)
        result = _result(run_id=run_id, checkout=checkout, request=request,
                         plan=plan, command=command, status=status,
                         phase="complete", started=started,
                         runner_code=(0 if completed_stop and not incomplete
                                      else None if setup_failed else raw),
                         exit_code=final_code if final_code is not None else 70,
                         origin=origin, signal_number=signal_number, granted=grant,
                         reasons=reasons, limitations=_source_limitations(input_before),
                         input_before=input_before, attempt=attempt_result,
                         attempts_extra=setup_attempts,
                         queue_s=queue_s, setup_s=setup_s,
                         execution_s=execution_elapsed)
        if not protocol_valid:
            if not frames.registered:
                # A missing notification is not proof of no registration. The
                # scheduler CAS alone decides whether this grant can be revoked.
                try:
                    scheduler.cancel_pending(domain, ticket, owner)
                except C.Problem:
                    result = _incomplete(result, _reason("ownership-uncertain", "pending grant remains unconfirmed"))
            if (signals.number is None and stall_dumps_printed == 0
                    and prepared.report_path is not None):
                # The guard SIGKILLed itself after grace and facts were lost,
                # but its SIGWINCH dumps may still be on disk.
                try:
                    stack_dumps.emit(prepared.report_path, "guard handoff incomplete")
                except Exception:
                    pass
            return _finish(_export(domain, checkout, request, result))
        if (not advanced and guard_problem is not None
                and guard_problem.code == "execution-timeout"
                and guard_problem.message.startswith(
                    "compound execution deadline expired")):
            # A compound-deadline kill on the basic path still leaves
            # history evidence: the elapsed duration grows the next dynamic
            # deadline instead of repeating the same bound.  A per-attempt
            # kill is not compound evidence and is never recorded here.
            # Best-effort: a failed evidence write never fails the run.
            try:
                timed = replace(
                    result, sequence=history.next_sequence(domain, checkout),
                    policy_digest=_policy_digest(config))
                timed_publication = history.publish_outcome(
                    domain, checkout, timed, None)
                result = replace(
                    result,
                    baseline_published=timed_publication.baseline_published,
                    reasons=_unique_reasons(
                        result.reasons + timed_publication.reasons),
                )
            except (C.Problem, OSError):
                pass
        # Only authenticated DRAINING plus guard reap permits this proof. Take
        # the post-run snapshot while the lease is held, before finalization.
        if vitest_candidate:
            expected_runtime_identity = vitest_full.runtime_identity(effective)
        input_after = _capture_source(
            domain, effective, request, ensure_key=False,
            execution_tier=(C.ExecutionTier.ADVANCED if advanced
                            else C.ExecutionTier.BASIC_SERIAL),
            runtime_identity=expected_runtime_identity,
            baseline=source_baseline)
        source_valid = _source_valid(input_before, input_after)
        if stopped_at_gate or (native_pytest and not advanced):
            source_valid = False
        result = replace(
            result,
            source_valid=source_valid,
            input_after=input_after,
            limitations=_unique_reasons(
                result.limitations + _source_limitations(input_after)),
            attempts=tuple(replace(item, source_valid=source_valid)
                           for item in result.attempts),
        )
        invalidation = _source_invalidation(input_before, input_after)
        if (native_runner and plan.execution == "full"
                and (input_before.digest is None or input_after.digest is None)):
            result = _incomplete(result, _reason(
                "unknown-input", "pytest full content evidence is unavailable"))
        elif invalidation is not None:
            if plan.execution == "full":
                result = _incomplete(result, invalidation)
            else:
                result = replace(result, reasons=result.reasons + (invalidation,))
        finalization_started = time.monotonic()
        try:
            proof = _finalize_with_retry(
                                lambda: scheduler.begin_finalization(domain, grant))
        except (C.Problem, OSError):
            return _finish(_export(domain, checkout, request, _incomplete(
                result, _reason("ownership-uncertain", "guard quiescence could not be confirmed"))))
        result = replace(result, timings=replace(result.timings, finalization_s=(
            time.monotonic() - finalization_started)))
        consumed_report = False
        native_evidence: C.AttemptEvidence | None = None
        native_report: reports.NativeTerminalReport | None = None
        report_reason: C.Reason | None = None
        gate_report: C.SelectionGateReport | None = None
        failure_sink: dict = {}
        if native_runner and not setup_failed and not (
                completed_stop and not incomplete):
            try:
                if advanced:
                    native_evidence = reports.consume_attempt_report(report_binding)
                    consumed_report = True
                    observed_runtime = native_evidence.runtime_identity
                    if expected_runtime_identity is not None and (
                            observed_runtime != expected_runtime_identity):
                        report_reason = _reason(
                            "report-invalid",
                            "native runtime identity differs from the qualified baseline",
                        )
                    elif (native_evidence.result.raw_exit_code != raw
                          or native_evidence.result.final_exit_code != raw):
                        report_reason = _reason(
                            "report-invalid",
                            "native terminal evidence did not authenticate the native exit",
                        )
                    elif native_evidence.inventory is None or not native_evidence.inventory.complete:
                        report_reason = _reason(
                            "report-invalid",
                            "native terminal evidence lacks a complete inventory",
                        )
                    else:
                        # The first snapshots were captured before the bridge
                        # could disclose its observed runtime facts. Re-read
                        # both sides with that digest, and require the raw
                        # source identity to remain unchanged. This is the
                        # controller-owned source/runtime cross-check; the
                        # report's source_valid bit is intentionally ignored.
                        verified_after = _capture_source(
                            domain, effective, request, ensure_key=False,
                            execution_tier=C.ExecutionTier.ADVANCED,
                            runtime_identity=observed_runtime,
                            baseline=source_baseline)
                        if (verified_after.digest != input_before.digest
                                or verified_after.digest != input_after.digest):
                            report_reason = _reason(
                                "changed-during-run",
                                "native source identity changed while runtime evidence was authenticated",
                            )
                        elif not _source_complete(verified_after):
                            report_reason = _reason(
                                "unknown-input",
                                "verified native runtime could not produce complete source identity",
                            )
                        else:
                            # The pre-launch snapshot was intentionally taken
                            # before the child disclosed its runtime facts, so
                            # it carried no compatibility MAC.  The unchanged
                            # digest proves that its source inputs are the
                            # same ones authenticated by the terminal
                            # snapshot; bind that already-captured snapshot
                            # to the now-authenticated compatibility instead
                            # of rescanning the tree a second time.
                            verified_before = replace(
                                input_before,
                                compatibility=verified_after.compatibility,
                                limitations=verified_after.limitations,
                            )
                            advanced_plan = replace(
                                result.plan,
                                input_digest=verified_after.digest,
                                compatibility=verified_after.compatibility,
                            )
                            attempts = tuple(
                                replace(
                                    item,
                                    source_valid=True,
                                    inventory_complete=True,
                                ) if item.attempt_id == native_evidence.attempt_id else item
                                for item in result.attempts)
                            result = replace(
                                result,
                                plan=advanced_plan,
                                input_before=verified_before,
                                input_after=verified_after,
                                source_valid=True,
                                runtime_identity=observed_runtime,
                                counts=C.Counts(
                                    collected=len(native_evidence.inventory.tests),
                                    executed=sum(
                                        item.outcome in {C.Outcome.PASSED, C.Outcome.FAILED}
                                        for item in native_evidence.inventory.tests),
                                    passed=sum(
                                        item.outcome is C.Outcome.PASSED
                                        for item in native_evidence.inventory.tests),
                                    failed=sum(
                                        item.outcome is C.Outcome.FAILED
                                        for item in native_evidence.inventory.tests),
                                    skipped=sum(
                                        item.outcome is C.Outcome.SKIPPED
                                        for item in native_evidence.inventory.tests),
                                    unknown=sum(
                                        item.outcome is C.Outcome.UNKNOWN
                                        for item in native_evidence.inventory.tests),
                                ),
                                attempts=attempts,
                                full_gate_eligible=bool(
                                    plan.execution == "full"
                                    and result.status is C.Status.PASSED
                                    and result.runner_exit_code == 0
                                    and native_evidence.result.inventory_complete
                                    and native_evidence.terminal_complete),
                                # Rebuild source limitations from the
                                # authenticated snapshots.  The initial
                                # result carries execution-only placeholders;
                                # once native evidence is verified, retaining
                                # that generic text would make a valid
                                # advanced result look unsupported.  Do not
                                # identify placeholders by their prose.
                                limitations=_source_limitations(verified_after),
                            )
                            if (native_evidence is not None
                                    and native_evidence.result.status is C.Status.PASSED):
                                try:
                                    history.publish_qualified_profile(
                                        domain, checkout, config.runner.kind,
                                        native_evidence,
                                        binding=report_binding)
                                except (C.Problem, OSError):
                                    report_reason = _reason(
                                        "coordinator-unavailable",
                                        "native qualification evidence could not be persisted")
                else:
                    native_report = reports.consume_report(report_binding)
                    consumed_report = True
                    if (native_report.bridge_exit_code != raw
                            or (native_report.terminal_complete and native_report.native_exit_code != raw)):
                        report_reason = _reason(
                            "report-invalid",
                            "native terminal report did not authenticate the native exit",
                        )
                    elif not native_report.terminal_complete:
                        report_reason = _reason("unsupported-capability",
                                                "pytest bridge refused test execution "
                                                "(the ptest-bridge-refusal line above says why)")
                        # An authenticated bridge refusal is not a native test
                        # failure. Retain the observed child code for diagnosis.
                        result = replace(result, exit_origin="ptest")
                    elif native_report.test_counts is not None:
                        # Parallel controller-reconciled test counts ride the
                        # authenticated terminal report: the exit match above
                        # already ties them to the observed child code, and
                        # the bridge refuses anything it cannot reconcile.
                        counts = native_report.test_counts
                        result = replace(result, counts=C.Counts(
                            collected=counts["collected"],
                            executed=counts["executed"],
                            passed=counts["passed"], failed=counts["failed"],
                            skipped=counts["skipped"],
                            unknown=counts["unknown"]))
            except C.Problem as problem:
                code = (problem.code if problem.code in {
                    "capacity-exceeded", "report-invalid", "unsafe-path",
                } else "state-unavailable")
                report_reason = _reason(code, "native terminal report was unavailable")
            if report_reason is not None:
                # Without matching terminal evidence the child code is still
                # preserved, but cannot certify a completed native test run.
                result = _incomplete(result, report_reason)
                if advanced:
                    # A rejected advanced report is not an observation. Never
                    # let a bridge-supplied identity or source bit survive as
                    # controller-owned promotion evidence.
                    result = replace(
                        result, source_valid=False, runtime_identity=None,
                        full_gate_eligible=False,
                        attempts=tuple(replace(item, source_valid=False,
                                               inventory_complete=False)
                                       for item in result.attempts),
                    )
            # Section F "never silent": a narrowed full run is always
            # labelled. The label is built from the bridge-owned report;
            # allowed narrowing with no label means the run is incomplete,
            # never PASSED.
            if native_pytest and plan.execution == "full" and not setup_failed:
                bridge_label = None
                if advanced:
                    if native_evidence is not None and report_reason is None:
                        bridge_label = native_evidence.project_filter_label
                elif (consumed_report and report_reason is None
                        and native_report is not None):
                    bridge_label = reports.project_filter_label(
                        native_report.project_narrowing)
                if bridge_label is not None:
                    result = replace(result, reasons=result.reasons + (
                        _reason("project-filtered", bridge_label),))
                elif (result.status is C.Status.PASSED
                        and executability.full_project_filter_text(
                            checkout.root, config.runner.test_roots) is not None):
                    result = _incomplete(result, _reason(
                        "report-invalid",
                        "bridge allowed project narrowing but reported "
                        "no project filter label"))
            if config.runner.kind is C.RunnerKind.PYTEST \
                    and report_binding is not None:
                # Dependency ingest and self-audit (D10/D11): store-only,
                # never history, never the outcome. Prints the audit and
                # -v lines before the end line.
                gate_report = _selection_after_run(
                    domain, config, checkout, request, plan,
                    run_id=run_id, report_binding=report_binding,
                    grant=grant, input_before=input_before,
                    input_after=input_after,
                    consumed_report=consumed_report,
                    report_reason=report_reason,
                    cancelled=signals.number is not None
                    or cancelled_handoff,
                    guard_problem=guard_problem,
                    setup_failed=setup_failed,
                    fingerprint=ambient.digest if ambient.ran else None,
                    status=result.status, sink=failure_sink)

        # Every real advanced attempt is a private history event, including a
        # native failure or a refused/malformed report. Promotion is possible
        # only when the authenticated evidence above made the controller set
        # full_gate_eligible and runtime/source identity itself.
        if vitest_candidate:
            result = replace(
                result, runtime_identity=expected_runtime_identity,
                plan=replace(result.plan, input_digest=input_after.digest,
                             compatibility=input_after.compatibility),
                full_gate_eligible=(not setup_failed and not stopped_at_gate
                    and source_valid and verification_token is not None),
                limitations=tuple(item for item in result.limitations
                    if not (item.code == "unsupported-capability"
                            and item.message == "command execution has no inventory or verified runtime identity")),
            )
        if advanced or vitest_candidate:
            try:
                sequence = history.next_sequence(domain, checkout)
                result = replace(
                    result,
                    sequence=sequence,
                    policy_digest=_policy_digest(config),
                    reasons=_unique_reasons(
                        result.reasons + (() if report_reason is None else (report_reason,))),
                )
                publication = history.publish_outcome(
                    domain, checkout, result,
                    None if native_evidence is None else native_evidence.inventory,
                    verification_token=verification_token,
                )
                result = replace(
                    result,
                    baseline_published=publication.baseline_published,
                    reasons=_unique_reasons(result.reasons + publication.reasons),
                )
                _clear_gate_refusal(domain, config, checkout, plan,
                                    publication.baseline_published)
            except (C.Problem, OSError) as exc:
                # Name the cause (a store with the wrong mode names its
                # path): "rerun once alone" cannot fix a state problem.
                detail = f": {exc.message}" if isinstance(exc, C.Problem) else ""
                result = _incomplete(
                    result,
                    _reason("coordinator-unavailable",
                            "advanced attempt history could not be committed"
                            + detail),
                )

        result = replace(result, selection=_final_selection(
            request, plan, ambient, gate_report, pytest_run=native_pytest))
        if native_pytest:
            optimize_run.note_evidence(native_evidence, failure_sink)
            if native_evidence is not None:
                collection_errors = native_evidence.collection_errors
            elif native_report is not None:
                collection_errors = native_report.collection_errors
            else:
                collection_errors = None
            result = replace(result, failures=_failure_evidence(
                config, result, native_evidence, report_reason,
                failure_sink, project_root=checkout.root,
                collection_errors=collection_errors))

        def finalize(exported: C.RunResult) -> None:
            _finalize_with_retry(
                                lambda: scheduler.finish(domain, grant, proof, C.Finalization(
                    outcome_id=None, status=exported.status,
                    exit_code=exported.exit_code,
                    source_valid=exported.source_valid, committed=True,
                )))
            if consumed_report:
                reports.cleanup_report(report_binding)

        result = _export(domain, checkout, request, result, finalize=finalize)
        result = replace(
            result,
            timings=replace(result.timings, finalization_s=(
                time.monotonic() - finalization_started)),
        )
        return _finish(result)
    finally:
        if report_binding is not None:
            # Per-attempt marker and dumps go on every outcome, after the
            # guard returned. Cleanup never fails the run and never follows
            # symlinks or touches other attempts' files.
            try:
                stack_dumps.cleanup(report_binding.path)
            except Exception:
                pass
            # Selection ingest files (deselect binding, dep files) get the
            # same every-outcome guarantee: setup failure, pre-launch
            # cancellation and early returns never reach _selection_after_run.
            try:
                _selection_engine().cleanup(report_binding.path)
            except Exception:
                pass
        if full_lease_claimed:
            history.release_full_lease(domain, checkout, run_id)
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def run_setup_only(domain: C.DomainPaths, config: C.Config, *,
                   queue_timeout_s: float,
                   fixture_domain: Path | None = None,
                   _defer_failure_end: bool = False) -> C.RunResult | None:
    """Run the declared setup once, without running any tests.

    The setup executes as a literal exclusive command through
    :func:`execute`: the same argv, checkout root, and identity
    environment :func:`_setup_prepared` declares for setup phases of
    normal runs.  On a passing setup the fingerprint is recorded with
    the same required-paths check and before/after revalidation the
    execution gate performs, so a later ``no_setup`` run proceeds.
    Returns None when no setup run is owed; otherwise returns the setup
    attempt result (a non-passing result leaves the blocker in place).
    Raises ``C.Problem`` for admission or infrastructure failures.
    """
    if not isinstance(domain, C.DomainPaths) or not isinstance(config, C.Config):
        raise TypeError("run_setup_only requires DomainPaths and Config")
    if config.setup is None:
        return None
    checkout = _checkout(config)
    if _required_setup_state(config, checkout, domain) is None:
        return None
    before = _setup_fingerprint(config, checkout)
    # The setup is a literal command: pytest-only runner options
    # (coverage, reuse) never apply to it, and the COMMAND kind rejects them.
    setup_config = replace(
        config,
        runner=replace(
            config.runner, kind=C.RunnerKind.COMMAND,
            launcher=tuple(config.setup.argv), args=(), full_args=(),
            coverage_args=(), coverage_requested=False, reuse=False),
        setup=None)
    try:
        result = execute(
            domain, setup_config,
            C.RunRequest(mode=C.Mode.SCOPED, argv=(),
                         queue_timeout_s=queue_timeout_s,
                         fixture_domain=fixture_domain, setup_only=True),
            _setup_recheck=lambda: _required_setup_state(
                config, checkout, domain) is None,
            _defer_failure_end=_defer_failure_end)
    except _SetupAlreadyCurrent:
        return None
    if result.status is C.Status.PASSED:
        setup_reason = _finish_setup(domain, config, checkout, before)
        if setup_reason is not None:
            raise _problem(setup_reason.code, setup_reason.message,
                           phase="setup")
    return result


__all__ = ["execute", "run_setup_only"]
