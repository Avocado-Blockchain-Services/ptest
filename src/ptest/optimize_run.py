"""Run-path hooks of ``ptest optimize`` (0.10.0, spec O5, O7.3, O8.4, O10.3, O12).

``operations.execute`` calls ``begin`` before a run, ``end_controls`` when the
run is over and ``finish`` after the outcome is recorded. Everything here is
best effort: no function raises, and with no session, no archive and nothing
to advise, a run's argv, environment, output, exit status and result document
are exactly what they were without these hooks.

The hooks ask the per-runner facts layer (``optimize_facts``): ``begin``
builds the adapter's generated controls from the facts ``Controls`` value
(the vitest ``SessionControls`` is mapped onto the adapter's
``GeneratedControls`` here), and ``finish`` collects, measures and discards
through the same layer.
"""
from __future__ import annotations

import contextvars
import os
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import history, progress
from . import contracts as C
from . import optimize_advice as advice
from . import optimize_coverage as cov
from . import optimize_facts as F
from . import optimize_session as S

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
    var: contextvars.ContextVar | None = field(default=None, repr=False)
    facts: object = field(default=None, repr=False)
    controls: object = field(default=None, repr=False)
    measuring: bool = False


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


def _generated_var_and_value(facts: F.RunnerFacts, controls: F.Controls,
                             session_dir: Path | None):
    """The adapter var/value to set for this run; ``(None, None)`` sets nothing.

    The pytest facts value already is the adapter's ``GeneratedControls``.
    The vitest facts value is that module's own ``SessionControls`` and is
    mapped onto the adapter's value here, so the optimize modules never
    import an adapter at module level.
    """
    try:
        if facts.kind is C.RunnerKind.VITEST:
            from .adapters import vitest as vitest_adapter
            value = controls.value
            reporter_path = getattr(value, "reporter_path", None)
            report_path = getattr(value, "report_path", None)
            coverage_dir = getattr(value, "coverage_dir", None)
            session = (str(session_dir)
                       if session_dir is not None and
                       (reporter_path is not None or report_path is not None
                        or coverage_dir is not None)
                       else None)
            return vitest_adapter.GENERATED, vitest_adapter.GeneratedControls(
                session_dir=session,
                exclude_archive=bool(getattr(value, "exclude_archive", False)),
                reporter_path=reporter_path, report_path=report_path,
                coverage_dir=coverage_dir,
                provider=getattr(value, "provider", None))
        if controls.var is not None and controls.value is not None:
            return controls.var, controls.value
        return None, None
    except Exception:
        return None, None


def begin(domain: C.DomainPaths, config: C.Config,
          request: C.RunRequest) -> RunContext | None:
    """Set the generated controls for this run; None when nothing applies."""
    try:
        facts = F.facts_for(config.runner.kind)
        if facts is None:
            return None
        if (request.setup_only or request.shadow or request.probe is not None
                or request.mode is C.Mode.PROBE):
            return None
        from . import operations
        checkout = operations._checkout(config)
        ctx = RunContext(domain=domain, config=config, request=request,
                         checkout=checkout, facts=facts)
        root = Path(checkout.root)
        phase = S.active_phase(domain, checkout)
        if phase is not None:
            ctx.phase = phase
            ctx.directory = S.directory(domain, checkout, create=False)
            session = S.load(ctx.directory) if ctx.directory is not None else None
            ctx.child = None if session is None else session.child
            ctx.note = _note_for(ctx.child)
        controls = facts.controls(F.ControlRequest(
            config=config, request=request, root=root,
            session_dir=ctx.directory, phase=ctx.phase))
        if controls is not None:
            ctx.controls = controls
            ctx.raw = controls.raw
            ctx.measuring = controls.measuring
            var, value = _generated_var_and_value(facts, controls, ctx.directory)
            if var is not None and value is not None:
                ctx.var = var
                ctx.token = var.set(value)
        ctx.sink_token = _SINK.set(ctx)
        return ctx
    except Exception:
        return None


def end_controls(ctx: RunContext | None) -> None:
    if ctx is None:
        return
    for var, token in ((ctx.var, ctx.token), (_SINK, ctx.sink_token)):
        if var is not None and token is not None:
            try:
                var.reset(token)
            except (ValueError, RuntimeError):
                pass
    ctx.token = ctx.sink_token = None
    ctx.var = None


# ------------------------------------------------------------------- finish

def finish(ctx: RunContext | None, result: C.RunResult, evidence=None) -> None:
    """Session ingestion and the O12 line. Never raises, never changes the run."""
    if ctx is None:
        return
    facts = ctx.facts
    if facts is None:
        try:
            facts = F.facts_for(ctx.config.runner.kind)
        except Exception:
            facts = None
    try:
        evidence = evidence if evidence is not None else ctx.evidence
        if ctx.phase is not None and ctx.directory is not None and facts is not None:
            _session(ctx, result, evidence, facts, ctx.controls)
        elif facts is None or facts.capabilities.advice:
            _advice(ctx, result)
    except Exception:
        pass
    finally:
        try:
            if facts is not None and ctx.controls is not None:
                facts.discard(ctx.controls)
        except Exception:
            pass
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


def _red_without_failed(result: C.RunResult, collected: F.Collected,
                        measuring: bool) -> bool:
    """A red measuring run whose report shows no failed test (spec R7.5)."""
    try:
        if not measuring:
            return False
        red = result.status is C.Status.FAILED or (
            isinstance(result.exit_code, int)
            and not isinstance(result.exit_code, bool)
            and result.exit_code != 0)
        return bool(red) and not tuple(collected.failed or ()) \
            and collected.tests is not None
    except Exception:
        return False


def _session(ctx: RunContext, result: C.RunResult, evidence,
             facts: F.RunnerFacts, controls: F.Controls | None) -> None:
    directory = ctx.directory
    try:
        collected = facts.collect(controls, F.RunOutput(
            config=ctx.config, request=ctx.request, result=result,
            root=Path(ctx.checkout.root), evidence=evidence, nodes=ctx.nodes))
    except Exception:
        collected = F.Collected()
    if collected.failed and S.append_failed(directory, collected.failed):
        with S.locked(directory):
            session = S.load(directory)
            if session is not None:
                S.save(directory, replace(session, failed_overflow=True))
    if result.status is C.Status.PASSED and ctx.request.mode is not C.Mode.FULL:
        if facts.capabilities.scoped_reference and ctx.phase == "speed":
            _record_references(ctx, result, collected)
        elif (not facts.capabilities.scoped_reference and facts.capabilities.times
                and _tests(evidence)):
            _record_scoped_timings(ctx, evidence)
    if ctx.phase in _LINES_FILE:
        _measure(ctx, result, facts, controls, collected)


def _record_scoped_timings(ctx: RunContext, evidence) -> None:
    """Pytest O8.4: scoped-run times of the session targets."""
    tests = _tests(evidence)
    directory = ctx.directory
    session = S.load(directory) if directory is not None else None
    if session is not None and session.targets and tests:
        wanted = {t.test_id for t in session.targets}
        times = {t.id: _total(t) for t in tests
                 if t.id in wanted and t.outcome is C.Outcome.PASSED}
        if times:
            S.record_timings(directory, times)


def _record_references(ctx: RunContext, result: C.RunResult,
                       collected: F.Collected) -> None:
    """R11.1: first and latest scoped-run time per speed target."""
    if result.exit_code != 0:
        return
    directory = ctx.directory
    session = S.load(directory)
    if session is None or not session.targets:
        return
    try:
        by_test = {t.test_id: t.call_s for t in (collected.tests or ())}
        walls = {f.file: f.wall_s for f in (collected.files or ())}
    except Exception:
        return
    seconds: dict[str, float] = {}
    for target in session.targets:
        value = by_test.get(target.test_id, walls.get(target.test_id))
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) and value == value and value >= 0:
            seconds[target.test_id] = float(value)
    if seconds:
        try:
            S.record_references(directory, seconds)
        except (ValueError, S.SessionError):
            pass


def _coverage_config(ctx: RunContext) -> C.Config:
    from . import operations
    return operations._coverage_config(ctx.config, ctx.request)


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


def _measure(ctx: RunContext, result: C.RunResult, facts: F.RunnerFacts,
             controls: F.Controls | None, collected: F.Collected) -> None:
    from . import optimize_cmd
    measuring = controls is not None and controls.measuring
    if not measuring:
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
        bad_red = _red_without_failed(result, collected, measuring)
        if ctx.phase == "before":
            if not green:
                S.save(directory, replace(
                    session, before_red_runs=session.before_red_runs + 1,
                    problem="red-no-failed-test" if bad_red else session.problem))
                return
        else:
            session = replace(session, after_runs=session.after_runs + 1,
                              after_reused=False)
            if not green:
                S.save(directory, replace(
                    session, problem="red-no-failed-test" if bad_red
                    else session.problem))
                return
        if not facts.ready(result, collected) and collected.problem == "no-test-data":
            S.save(directory, replace(session, problem="no-test-data"))
            _say(ctx, "no per-test data from this run")
            return
        head = optimize_cmd.head_commit(root)
        before, after = result.input_before, result.input_after
        same = (before is not None and after is not None
                and before.head == after.head == head)
        if head is None or not same or optimize_cmd.tracked_dirty(root):
            S.save(directory, session)
            _say(ctx, "tracked changes present, measurement not stored")
            return
        if collected.tests is not None:
            facts.store_times(directory, ctx.phase, collected, head)
        stored = False
        # Pytest reports may be the project's stale declared file, so only a
        # published baseline counts. A scoped-reference runner reads only this
        # run's fresh session reports, so parsed tests are enough there (R6).
        fresh_report = (measuring and facts.capabilities.scoped_reference
                        and collected.tests is not None)
        raw = collected.raw_lines if (result.baseline_published
                                      or fresh_report) else None
        if raw is not None:
            try:
                lines = facts.reduce_lines(
                    raw, root, _coverage_config(ctx))
                if ctx.phase == "after":
                    lines = _with_earlier_after(directory, lines)
                S.write_file(directory, _LINES_FILE[ctx.phase],
                             cov.encode_lines(lines, commit=head))
                stored = True
            except (cov.CoverageDataError, ValueError):
                stored = False
        problem = None if stored else (collected.problem or "no-line-data")
        session = replace(session, problem=problem)
        S.save(directory, session)
        if not stored:
            _say(ctx, "no per-test data from this run"
                 if problem == "no-test-data"
                 else "no coverage line data from this run")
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


def restamp_root_run(domain: C.DomainPaths, configs, root_started: float) -> None:
    """Restamp the prune start of child sessions entered during a root run.

    Called after ``monorepo.execute_full`` returns: every child session in
    phase prune that entered prune during this root run is moved to now,
    once (spec R14.3). Never raises.
    """
    try:
        from . import operations
        now = _now()
        for config in configs or ():
            try:
                checkout = operations._checkout(config)
                directory = S.directory(domain, checkout, create=False)
                if directory is None:
                    continue
                S.restamp_prune(directory, root_started=root_started, now=now)
            except Exception:
                continue
    except Exception:
        pass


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
    facts = ctx.facts
    try:
        capable = facts.capabilities.advice if facts is not None else True
    except Exception:
        capable = True
    if not capable:
        return
    if not (result.status is C.Status.PASSED and result.exit_code == 0
            and result.baseline_published and _is_real_full(ctx, result)):
        return
    timings = history.read_baseline_test_timings(ctx.domain, ctx.checkout)
    if not timings:
        return
    facts_advice = advice.measure([t.total_s for t in timings])
    if facts_advice is None:
        return
    directory = S.directory(ctx.domain, ctx.checkout, create=False)
    mark = S.read_mark(directory)
    show, new_mark = advice.decide(facts_advice, mark, quiet=ctx.request.quiet)
    if new_mark is not None and new_mark != mark:
        S.write_mark(S.directory(ctx.domain, ctx.checkout, create=True), new_mark)
    if show:
        progress.emit(advice.render_line(facts_advice, child=_child_name(ctx.config)),
                      quiet=ctx.request.quiet)
