"""Run-path hooks of ``ptest optimize`` (0.10.0, spec O5, O7.3, O8.4, O10.3, O12).

``operations.execute`` calls ``begin`` before a run, ``end_controls`` when the
run is over and ``finish`` after the outcome is recorded. Everything here is
best effort: no function raises, and with no session, no archive and nothing
to advise, a run's argv, environment, output, exit status and result document
are exactly what they were without these hooks.
"""
from __future__ import annotations

import contextvars
import os
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import archive, files, history, progress
from . import contracts as C
from . import optimize_advice as advice
from . import optimize_coverage as cov
from . import optimize_session as S
from .adapters import pytest as pytest_adapter

_LINES_FILE = {"before": "before.lines.json", "after": "after.lines.json"}
SKIP_NOTES = ("already verified", "joined the running full run")
_PREFIX = "ptest: optimize: "


@dataclass
class RunContext:
    domain: C.DomainPaths
    config: C.Config
    request: C.RunRequest
    checkout: C.CheckoutIdentity
    directory: Path | None = None
    phase: str | None = None
    child: str | None = None
    raw: Path | None = None
    note: str | None = None
    token: contextvars.Token | None = None
    sink_token: contextvars.Token | None = None
    skipped: bool = False
    evidence: object = field(default=None, repr=False)
    #: node id -> outcome of the selection ingest, used when there is no evidence
    nodes: dict = field(default_factory=dict, repr=False)


_SINK: contextvars.ContextVar[RunContext | None] = contextvars.ContextVar(
    "ptest_optimize_run", default=None)


def note_evidence(evidence, sink: dict | None = None) -> None:
    """Called by ``operations._execute`` with the run's authenticated evidence
    and the selection ingest's node outcomes (the fallback for failed ids)."""
    ctx = _SINK.get()
    if ctx is not None:
        ctx.evidence = evidence
        nodes = (sink or {}).get("nodes")
        ctx.nodes = dict(nodes) if isinstance(nodes, dict) else {}


# -------------------------------------------------------------------- begin

def _note_for(child: str | None) -> str:
    tail = (f" {child}" if child and C.NEXT_OPTIMIZE_CHILD_PATTERN.fullmatch(child)
            else "")
    return f"optimize session active: run ptest optimize{tail}"


def begin(domain: C.DomainPaths, config: C.Config,
          request: C.RunRequest) -> RunContext | None:
    """Set the generated pytest controls for this run; None when not a pytest run."""
    try:
        if (config.runner.kind is not C.RunnerKind.PYTEST or request.setup_only
                or request.shadow or request.probe is not None
                or request.mode is C.Mode.PROBE):
            return None
        from . import operations
        checkout = operations._checkout(config)
        ctx = RunContext(domain=domain, config=config, request=request,
                         checkout=checkout)
        ignore = archive.ignore_dir(Path(checkout.root), config)
        phase = S.active_phase(domain, checkout)
        if phase is not None:
            ctx.phase = phase
            ctx.directory = S.directory(domain, checkout, create=False)
            session = S.load(ctx.directory) if ctx.directory is not None else None
            ctx.child = None if session is None else session.child
            ctx.note = _note_for(ctx.child)
            if (phase in _LINES_FILE and request.mode is C.Mode.FULL
                    and not request.argv and ctx.directory is not None):
                ctx.raw = S.new_raw_report(ctx.directory)
        if ctx.raw is not None or ignore is not None:
            ctx.token = pytest_adapter.GENERATED.set(pytest_adapter.GeneratedControls(
                coverage_json=None if ctx.raw is None else str(ctx.raw),
                ignore_dir=ignore))
        ctx.sink_token = _SINK.set(ctx)
        return ctx
    except Exception:
        return None


def end_controls(ctx: RunContext | None) -> None:
    if ctx is None:
        return
    for var, token in ((pytest_adapter.GENERATED, ctx.token), (_SINK, ctx.sink_token)):
        if token is not None:
            try:
                var.reset(token)
            except (ValueError, RuntimeError):
                pass
    ctx.token = ctx.sink_token = None


# ------------------------------------------------------------------- finish

def finish(ctx: RunContext | None, result: C.RunResult, evidence=None) -> None:
    """Session ingestion and the O12 line. Never raises, never changes the run."""
    if ctx is None:
        return
    try:
        evidence = evidence if evidence is not None else ctx.evidence
        if ctx.phase is not None and ctx.directory is not None:
            _session(ctx, result, evidence)
        else:
            _advice(ctx, result)
    except Exception:
        pass
    finally:
        _drop_raw(ctx)


def _drop_raw(ctx: RunContext) -> None:
    if ctx.raw is not None:
        try:
            os.unlink(ctx.raw)
        except OSError:
            pass


def _is_real_full(ctx: RunContext, result: C.RunResult) -> bool:
    return (ctx.request.mode is C.Mode.FULL and not ctx.request.argv
            and result.plan.execution == "full" and not ctx.skipped)


def _tests(evidence) -> tuple:
    inventory = getattr(evidence, "inventory", None)
    return () if inventory is None else tuple(inventory.tests)


def _total(test) -> float:
    return sum(x or 0.0 for x in (test.setup_s, test.call_s, test.teardown_s))


def _say(ctx: RunContext, text: str) -> None:
    progress.emit(_PREFIX + text, quiet=ctx.request.quiet)


def _session(ctx: RunContext, result: C.RunResult, evidence) -> None:
    directory = ctx.directory
    tests = _tests(evidence)
    failed = [t.id for t in tests if t.outcome in (C.Outcome.FAILED, C.Outcome.ERROR)]
    failed += [str(node) for node, outcome in ctx.nodes.items()
               if outcome in ("failed", "error")]
    if failed and S.append_failed(directory, failed):
        with S.locked(directory):
            session = S.load(directory)
            if session is not None:
                S.save(directory, replace(session, failed_overflow=True))
    if (result.status is C.Status.PASSED and ctx.request.mode is not C.Mode.FULL
            and tests):
        session = S.load(directory)
        if session is not None and session.targets:
            wanted = {t.test_id for t in session.targets}
            times = {t.id: _total(t) for t in tests
                     if t.id in wanted and t.outcome is C.Outcome.PASSED}
            if times:
                S.record_timings(directory, times)
    if ctx.phase in _LINES_FILE:
        _measure(ctx, result)


def _coverage_config(ctx: RunContext) -> C.Config:
    from . import operations
    return operations._coverage_config(ctx.config, ctx.request)


def _read_report(ctx: RunContext) -> bytes | None:
    """Raw coverage json: the private report, or the project's declared one."""
    root = Path(ctx.checkout.root)
    try:
        if ctx.raw is not None and os.path.lexists(ctx.raw):
            data = files.read_regular(ctx.raw.parent, ctx.raw.name,
                                      cov.RAW_MAX_BYTES + 1)
        else:
            declared = pytest_adapter.declared_json_report(
                _coverage_config(ctx), "full")
            if declared is None:
                return None
            path = Path(declared)
            if path.is_absolute():
                try:
                    path = path.relative_to(root.resolve())
                except ValueError:
                    return None
            if ".." in path.parts:
                return None
            data = files.read_regular(root, path.as_posix(), cov.RAW_MAX_BYTES + 1)
    except (OSError, C.Problem, ValueError):
        return None
    return data if 0 < len(data) <= cov.RAW_MAX_BYTES else None


def _with_earlier_after(directory: Path, lines):
    """Add the covered lines of this session's earlier after runs (O9).

    A line some after run covered is not lost: coverage of race and retry
    branches varies run to run, and blaming those on a speed commit would
    revert good work. Measured source cannot change in a session (O9.5), so
    line numbers stay comparable. A damaged earlier file adds nothing.
    """
    raw = S.read_file(directory, "after.lines.json")
    if raw is None:
        return lines
    try:
        earlier, _commit = cov.decode_lines(raw)
    except cov.CoverageDataError:
        return lines
    return cov.union_lines(earlier, lines)


def _measure(ctx: RunContext, result: C.RunResult) -> None:
    from . import optimize_cmd
    config = _coverage_config(ctx)
    if not pytest_adapter.measures_coverage(config, "full"):
        return
    directory = ctx.directory
    if ctx.skipped and ctx.phase == "after":
        with S.locked(directory):
            session = S.load(directory)
            if session is not None and session.phase == "after":
                S.save(directory, replace(session, after_reused=True))
        return
    if not _is_real_full(ctx, result) or result.status not in (
            C.Status.PASSED, C.Status.FAILED):
        return
    root = Path(ctx.checkout.root)
    with S.locked(directory):
        session = S.load(directory)
        if session is None or session.phase != ctx.phase:
            return
        green = result.status is C.Status.PASSED and result.exit_code == 0
        if ctx.phase == "before":
            if not green:
                S.save(directory, replace(
                    session, before_red_runs=session.before_red_runs + 1))
                return
        else:
            session = replace(session, after_runs=session.after_runs + 1,
                              after_reused=False)
            if not green:
                S.save(directory, session)
                return
        head = optimize_cmd.head_commit(root)
        before, after = result.input_before, result.input_after
        same = (before is not None and after is not None
                and before.head == after.head == head)
        if head is None or not same or optimize_cmd.tracked_dirty(root):
            S.save(directory, session)
            _say(ctx, "tracked changes present, measurement not stored")
            return
        stored = False
        raw = _read_report(ctx) if result.baseline_published else None
        if raw is not None:
            try:
                lines = cov.reduce_report(
                    raw, project_root=str(root),
                    exclude=tuple(config.runner.test_roots) + (archive.ARCHIVE_DIR,))
                if ctx.phase == "after":
                    lines = _with_earlier_after(directory, lines)
                S.write_file(directory, _LINES_FILE[ctx.phase],
                             cov.encode_lines(lines, commit=head))
                stored = True
            except (cov.CoverageDataError, ValueError):
                stored = False
        session = replace(session, problem=None if stored else "no-line-data")
        S.save(directory, session)
        if not stored:
            _say(ctx, "no coverage line data from this run")
            return
        if ctx.phase == "after":
            _say(ctx, "after measurement stored")
            return
    moved = optimize_cmd.advance_before(
        ctx.domain, ctx.config, directory, session, now=_now())
    _say(ctx, "before measurement stored; phase prune started"
         if moved.phase == "prune" else "before measurement stored")


def _now() -> float:
    import time
    return time.time()


# ---------------------------------------------------------------------- O12

def _child_name(config: C.Config) -> str | None:
    try:
        from . import operations
        child = operations._monorepo_child(config)
        return None if child is None else child.declaration
    except Exception:
        return None


def _advice(ctx: RunContext, result: C.RunResult) -> None:
    """One slow-tests line after a green full run that published a baseline (O12)."""
    if not (result.status is C.Status.PASSED and result.exit_code == 0
            and result.baseline_published and _is_real_full(ctx, result)):
        return
    timings = history.read_baseline_test_timings(ctx.domain, ctx.checkout)
    if not timings:
        return
    facts = advice.measure([t.total_s for t in timings])
    if facts is None:
        return
    directory = S.directory(ctx.domain, ctx.checkout, create=False)
    mark = S.read_mark(directory)
    show, new_mark = advice.decide(facts, mark, quiet=ctx.request.quiet)
    if new_mark is not None and new_mark != mark:
        S.write_mark(S.directory(ctx.domain, ctx.checkout, create=True), new_mark)
    if show:
        progress.emit(advice.render_line(facts, child=_child_name(ctx.config)),
                      quiet=ctx.request.quiet)
