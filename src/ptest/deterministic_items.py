"""Deterministic doctor answers for SELECT-001, TIMING-001, and PARALLEL-001.

These three checklist items need no model call: SELECT-001 is answered from
the child's own runner kind and ``[selection]`` policy, TIMING-001 is
answered from ptest's own run/timing history, and PARALLEL-001 is answered
from the executability facts (runs, parallel workers and dist mode, or the
serial-fallback reason). History access is read-only
(``history.read_history`` and ``history.read_history_summaries`` only); the
scheduler is never initialized. ``answers_for`` never raises: anything
unresolvable yields ``{}`` or an ``unknown`` answer, and an uncitable
answer degrades in ``agent_assessment.assemble_child``.

PARALLEL-001 carries one provisional step: when no parallel runner is
configured, the enabling suggestion is gated on the parallel-safety items
(FIX-002, DB-001, DB-002, CACHE-001, RESOURCE-001, NETWORK-001,
PROCESS-001, TIME-001), whose outcomes exist only after the model replies.
``answers_for`` plans the safe provisional fix ("resolve the
parallel-safety gaps first"); the doctor flow finalizes it with
``finalize_parallel`` once the sibling rows are assembled.
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path

from . import contracts as C
from . import history as history_api
from .checklist import PARALLEL_ITEM_ID, PARALLEL_SAFETY_IDS
from .executability import NOT_CONFIGURED_PARALLEL

DETERMINISTIC_ITEM_IDS: tuple[str, ...] = (
    "SELECT-001", "TIMING-001", PARALLEL_ITEM_ID)

_NO_PREFIX = "no — "

_SAFETY_FIRST_FIX = "Resolve the parallel-safety gaps first."

_VALID_STATUSES = frozenset({"satisfied", "gap", "unknown", "not-applicable"})

_SLOW_S = 3.0


@dataclass(frozen=True, slots=True)
class DeterministicAnswer:
    """One model-free answer for a deterministic checklist item."""

    item_id: str                           # one of DETERMINISTIC_ITEM_IDS
    status: str                            # satisfied | gap | unknown | not-applicable
    reason: str                            # one plain sentence, no prefix, no backticks
    evidence_paths: tuple[str, ...] = ()   # packet excerpt paths to cite
    finding_summary: str | None = None     # gap only; trusted prose
    finding_change: str | None = None      # gap only; trusted prose

    def __post_init__(self) -> None:
        if not isinstance(self.item_id, str) or (
                self.item_id not in DETERMINISTIC_ITEM_IDS):
            raise ValueError(
                f"answer.item_id {self.item_id!r} is not deterministic")
        if not isinstance(self.status, str) or (
                self.status not in _VALID_STATUSES):
            raise ValueError(f"answer status {self.status!r} is unknown")
        if not isinstance(self.reason, str) or not self.reason:
            raise TypeError("answer.reason must be nonempty prose")
        if "`" in self.reason:
            raise ValueError("answer.reason must carry no backticks")
        if self.reason.startswith("Answered by ptest: "):
            raise ValueError("answer.reason must carry no ptest-owned prefix")
        evidence_paths = self.evidence_paths
        if not isinstance(evidence_paths, (tuple, list)):
            raise TypeError("answer.evidence_paths must be a tuple")
        for path in tuple(evidence_paths):
            if not isinstance(path, str) or not path:
                raise TypeError("answer.evidence_paths entries must be str")
        object.__setattr__(self, "evidence_paths", tuple(evidence_paths))
        if self.status == "gap":
            for field in ("finding_summary", "finding_change"):
                text = getattr(self, field)
                if not isinstance(text, str) or not text:
                    raise TypeError(f"answer.{field} must be nonempty prose")
                if C.aa_prose_is_untrusted(text):
                    raise ValueError(
                        f"answer.{field} carries untrusted content")
        elif (self.finding_summary is not None
                or self.finding_change is not None):
            raise ValueError("non-gap answers carry no finding")


def _cfg(declaration: str) -> str:
    return ".ptest.toml" if declaration == "." else f"{declaration}/.ptest.toml"


def _child_config(resolution, declaration: str):
    """Return the packet child's config, or None when it does not resolve."""
    if not isinstance(resolution, C.ConfigResolution):
        return None
    if declaration == "." and isinstance(resolution.config, C.Config):
        return resolution.config
    manifest = resolution.monorepo
    if manifest is None:
        return None
    from .monorepo import diagnose_child

    diagnosis = diagnose_child(resolution.root, declaration)
    if diagnosis.kind == "ok" and isinstance(diagnosis.config, C.Config):
        return diagnosis.config
    return None


def _checkout_identity(config: C.Config, resolution, declaration: str):
    """Mirror ``cli._checkout`` for the packet child, without side effects."""
    if config.checkout is not None:
        root = config.checkout.root
    elif config.config_path is not None:
        root = config.config_path.parent
    elif declaration == ".":
        root = Path(resolution.root)
    else:
        root = Path(resolution.root) / declaration
    checkout_id = hashlib.sha256(
        os.fsencode(os.path.realpath(root))).hexdigest()[:32]
    return C.CheckoutIdentity(project_id=config.project_id,
                              checkout_id=checkout_id, root=root)


def _select_answer(config: C.Config, cfg: str,
                   evidence: tuple[str, ...], *,
                   parallel_active: bool = False) -> DeterministicAnswer:
    runner = config.runner.kind.value
    if runner in ("vitest", "command"):
        return DeterministicAnswer(
            item_id="SELECT-001", status="not-applicable",
            reason=(
                "ptest does not own Vitest per-test selection; in root "
                "monorepos, explicit-base ptest --changed --base REF "
                "delegates an affected child to native --changed REF, "
                "while without an explicit base an affected Vitest child "
                "uses the full-suite fallback"
                if runner == "vitest" else
                "ptest has no automatic test selection for command runners; "
                "every run is scoped or full"),
            evidence_paths=evidence)
    if runner == "jest":
        return DeterministicAnswer(
            item_id="SELECT-001", status="not-applicable",
            reason=("Jest has no ptest-owned per-test selection; bare ptest "
                    "delegates to native --changedSince REF"),
            evidence_paths=evidence)
    policy = config.selection
    if not policy.enabled:
        return DeterministicAnswer(
            item_id="SELECT-001", status="gap",
            reason=(f"automatic changed-input selection is disabled in "
                    f"{cfg}; explicit file/path scopes still work"),
            evidence_paths=evidence,
            finding_summary=(
                f"Automatic changed-input selection is disabled in {cfg}; "
                "explicit file/path scopes still work."),
            finding_change=_select_fix(config, cfg,
                                       parallel_active=parallel_active))
    if not policy.closed_inputs or not policy.input_roots:
        return DeterministicAnswer(
            item_id="SELECT-001", status="gap",
            reason=(f"automatic selection falls back to the full suite "
                    f"because inputs are not declared closed in {cfg}"),
            evidence_paths=evidence,
            finding_summary=(
                f"Selection inputs are not declared closed in {cfg}; "
                "automatic selection must use the full-suite fallback."),
            finding_change=_select_fix(config, cfg,
                                       parallel_active=parallel_active))
    return DeterministicAnswer(
        item_id="SELECT-001", status="satisfied",
        reason=(f"selection is enabled with closed inputs "
                f"({len(policy.input_roots)} input roots, "
                f"{len(policy.full_triggers)} full triggers); unknown input "
                "widens to the full suite"),
        evidence_paths=evidence)


_SAFE_NAME = re.compile(r"[A-Za-z0-9._/@+=,~-]+")
_GITIGNORED_NAMED = 3


def _gitignored_answer(config: C.Config, cfg: str, evidence: tuple[str, ...],
                       answer: DeterministicAnswer) -> DeterministicAnswer:
    """Turn a satisfied SELECT-001 into a gap when gitignored files count as inputs.

    Undeclared gitignored files make the tree unclean, so a passing full run
    records no baseline: ``--full`` can never skip and other checkouts cannot
    reuse the green. The names come from the content-free listing
    (``source.undeclared_gitignored``), so the answer is the same on every
    run. Only names made of plain path characters are printed; the count
    still covers every path.
    """
    from . import selection as selection_api
    from . import source

    if answer.status != "satisfied":
        return answer
    listing = source.undeclared_gitignored(config)
    if listing is None:
        return answer   # not a Git worktree: nothing to count
    if listing.failed:
        # Satisfied would claim a check that never happened.
        return DeterministicAnswer(
            item_id="SELECT-001", status="unknown",
            reason=("gitignored files were not checked: Git could not list "
                    "them, so whether a baseline can be recorded is unknown"),
            evidence_paths=evidence)
    if not listing.paths:
        return answer
    declare = selection_api.declarable(list(listing.paths),
                                       listing.as_snapshot())
    named = [path for path in declare if _SAFE_NAME.fullmatch(path)]
    shown = ", ".join(named[:_GITIGNORED_NAMED])
    if len(declare) > _GITIGNORED_NAMED or len(named) < len(declare):
        shown += (", " if shown else "") + \
            f"+{len(declare) - min(len(named), _GITIGNORED_NAMED)} more"
    partial = (f" (the listing stopped after {listing.examined} directory "
               "entries)" if listing.truncated else "")
    summary = (f"{C.plural(len(listing.paths), 'gitignored file')} count as "
               f"test inputs and no baseline can be recorded: {shown}{partial}.")
    tables = source.declare_tables(list(listing.paths),
                                     complete=not listing.truncated)
    outputs = f"[selection] {tables}"
    fix = (f"Run ptest doctor --fix, or declare them in {cfg}: {outputs}. "
           ".env files and symlinks belong in non_input_outputs; "
           "ignored_inputs refuses a worktree's symlinked .env.")
    if C.aa_prose_is_untrusted(summary) or C.aa_prose_is_untrusted(fix):
        return answer
    return DeterministicAnswer(
        item_id="SELECT-001", status="gap",
        reason=summary[:-1], evidence_paths=evidence,
        finding_summary=summary, finding_change=fix)


def _select_fix(config: C.Config, cfg: str, *,
                parallel_active: bool = False) -> str:
    """Concrete fix naming the closed-inputs policy (and coverage first).

    The advanced tier is chosen by declaring coverage. Since 0.6 that is
    ``[runner] coverage_args``, which measures only runs that pass --cov, so
    the fix costs nothing per run. A parallel project takes the same
    profile as a serial one: there is no serial tradeoff to state.
    """
    from .adapters import pytest as pytest_adapter

    try:
        qualified = pytest_adapter.qualified_profile(config) is not None
    except Exception:
        qualified = False
    fix = (f"Enable selection with closed_inputs, input_roots, and "
           f"full_triggers in {cfg}.")
    if config.runner.kind is C.RunnerKind.PYTEST:
        if parallel_active:
            fix += (" Test selection needs the full mode: set [runner] "
                    "reuse = true, or declare [runner] coverage_args with --cov "
                    "and --cov-report (measured only on runs that ask for "
                    f"it), and a [selection] policy in {cfg}. Run a parallel "
                    "full baseline once to unlock parallel selection.")
        elif not qualified:
            fix += (" For pytest outside the full mode, first set [runner] "
                    "reuse = true, or declare [runner] coverage_args with "
                    "--cov and --cov-report (measured only on runs that ask "
                    "for it).")
    return fix


def _completed_full_runs(summaries) -> list:
    runs = []
    for summary in summaries:
        if not isinstance(summary, dict):
            continue
        if summary.get("mode") != "full":
            continue
        if summary.get("status") not in ("passed", "failed"):
            continue
        runs.append(summary)
    return runs


def _whole_run_s(summary: dict) -> float:
    # Keys are the public history payload names emitted by
    # ``contracts._timings_dict`` (``queue``, ``setup``, ``collection``,
    # ``execution``, ``finalization``), not the ``Timings`` attribute names.
    # ``queue`` is included: the serialized run attributes all five parts
    # to the run, and the whole-run figure sums every recorded part.
    timings = summary.get("timings")
    if not isinstance(timings, dict):
        return 0.0
    total = 0.0
    for key in ("queue", "setup", "collection", "execution",
                "finalization"):
        value = timings.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) and value >= 0:
            total += float(value)
    return total


def _timing_answer(domain: C.DomainPaths, config: C.Config, resolution,
                   declaration: str,
                   evidence: tuple[str, ...]) -> DeterministicAnswer:
    checkout = _checkout_identity(config, resolution, declaration)
    view = history_api.read_history(domain, checkout)
    summaries = history_api.read_history_summaries(domain, checkout)
    baseline = view.baseline
    timed = ()
    if baseline is not None:
        timed = tuple(test.call_s for test in baseline.inventory.tests
                      if test.call_s is not None)
    if timed:
        slow = sum(1 for duration in timed if duration > _SLOW_S)
        slowest = max(timed)
        return DeterministicAnswer(
            item_id="TIMING-001", status="satisfied",
            reason=(f"ptest recorded per-test timings for {len(timed)} "
                    f"tests in the last clean full run; {slow} take over "
                    f"3 s (slowest {slowest:.1f} s)"),
            evidence_paths=evidence)
    full_runs = _completed_full_runs(summaries)
    if full_runs:
        seconds = _whole_run_s(full_runs[0])
        return DeterministicAnswer(
            item_id="TIMING-001", status="unknown",
            reason=(f"ptest has whole-run timing only (last full run "
                    f"{seconds:.1f} s); per-test timings are not recorded "
                    "for this runner"),
            evidence_paths=evidence)
    if view.selection_disabled:
        return DeterministicAnswer(
            item_id="TIMING-001", status="unknown",
            reason="ptest history is unavailable, so timing cannot be read",
            evidence_paths=())
    if config.runner.kind is C.RunnerKind.PYTEST:
        reason = ("no timing history yet: run ptest --full once for "
                  "whole-run timing; per-test timings need pytest "
                  f"coverage and selection set up in {_cfg(declaration)}")
    else:
        reason = "no timing history yet: run ptest --full once"
    return DeterministicAnswer(
        item_id="TIMING-001", status="unknown", reason=reason,
        evidence_paths=())


#: Serial-fallback reasons that come from the environment (xdist or the
#: pytest-cov/coverage pair not installed yet, multiple installs,
#: unqualified version, unverifiable launcher) rather than the pytest
#: configuration. These get an environment fix, never a "clear the serial
#: fallback" config fix.
_ENVIRONMENT_PARALLEL_MARKERS: tuple[str, ...] = (
    "pytest-xdist is not installed",
    "more than one pytest-xdist",
    "is not qualified",
    "cannot verify pytest-xdist",
    "pytest-cov",
)

#: Trailing executability phrase stripped from the serial reason before
#: the finding summary is built, so the summary names it once.
_SERIAL_TAIL = "; ptest runs serially"


def parallel_suggestion() -> str:
    """Enabling suggestion for the not-configured PARALLEL-001 gap."""
    return ("Add pytest-xdist to the project environment and request "
            "workers with -n auto in the pytest configuration.")


def _parallel_environment_fix(facts: dict, serial_reason: str,
                              cfg: str) -> str:
    """Environment fix for an environment serial-fallback reason.

    The fix follows the reason: an unverifiable launcher names the
    ``[runner] launcher`` setting, an unqualified xdist names the
    qualified install, and a missing or duplicated install keeps the
    setup/install fix.
    """
    from . import executability as executability_api

    if "cannot verify pytest-xdist" in serial_reason:
        return ("set [runner] launcher to an absolute interpreter or "
                '["uv", "run", "--locked", "--no-sync", "python"] '
                f"in {cfg}")
    if "pytest-cov" in serial_reason:
        if "more than one pytest-cov" in serial_reason:
            return ("remove the duplicate pytest-cov install "
                    "from the project environment")
        pair = executability_api.COVERAGE_SUPPORTED
        if "cannot verify pytest-cov" in serial_reason:
            return ("set [runner] launcher to an absolute interpreter or "
                    '["uv", "run", "--locked", "--no-sync", "python"] '
                    f"in {cfg}")
        setup = facts.get("setup")
        if isinstance(setup, str) and setup.strip():
            return (f"run the project setup ({setup}) "
                    "so ptest can use pytest-cov with coverage")
        return f"install {pair}"
    if "is not qualified" in serial_reason:
        return f"install {executability_api.XDIST_SUPPORTED}"
    setup = facts.get("setup")
    if isinstance(setup, str) and setup.strip():
        return (f"run the project setup ({setup}) "
                "so ptest can use pytest-xdist")
    return f"install {executability_api.XDIST_SUPPORTED}"


def _parallel_unknown(runner: str) -> str:
    if runner == "command":
        return ("ptest cannot tell whether this command runner "
                "parallelizes tests")
    return "ptest cannot tell whether this project runs tests in parallel"


def _parallel_answer(facts: dict | None, runner: str,
                     evidence: tuple[str, ...], cfg: str) -> DeterministicAnswer:
    """Build the PARALLEL-001 answer from one child's executability facts.

    The not-configured answer always plans the safe provisional fix
    ("resolve the parallel-safety gaps first"); the doctor flow swaps
    in the enabling suggestion with ``finalize_parallel`` once the
    sibling safety outcomes are known.
    """
    if facts is None:
        return DeterministicAnswer(
            item_id=PARALLEL_ITEM_ID, status="unknown",
            reason=("ptest cannot read the parallel configuration "
                    "for this project"),
            evidence_paths=())
    parallel = facts.get("parallel")
    short = facts.get("parallel_short")
    if runner == "vitest":
        if short == "inside vitest":
            return DeterministicAnswer(
                item_id=PARALLEL_ITEM_ID, status="satisfied",
                reason="tests run inside vitest with its own workers",
                evidence_paths=evidence)
        return DeterministicAnswer(
            item_id=PARALLEL_ITEM_ID, status="unknown",
            reason=_parallel_unknown(runner),
            evidence_paths=evidence)
    if runner == "jest":
        if short == "inside jest":
            return DeterministicAnswer(
                item_id=PARALLEL_ITEM_ID, status="satisfied",
                reason="tests run inside jest with its own workers",
                evidence_paths=evidence)
        return DeterministicAnswer(
            item_id=PARALLEL_ITEM_ID, status="unknown",
            reason=_parallel_unknown(runner),
            evidence_paths=evidence)
    if runner == "pytest":
        if isinstance(short, str) and short != "no":
            return DeterministicAnswer(
                item_id=PARALLEL_ITEM_ID, status="satisfied",
                reason=f"pytest runs in parallel with {parallel}",
                evidence_paths=evidence)
        if parallel == NOT_CONFIGURED_PARALLEL:
            return DeterministicAnswer(
                item_id=PARALLEL_ITEM_ID, status="gap",
                reason="no parallel runner is configured for this project",
                evidence_paths=evidence,
                finding_summary=("No parallel runner is configured, so "
                                 "tests run serially under ptest."),
                finding_change=_SAFETY_FIRST_FIX)
        if isinstance(parallel, str) and parallel.startswith(_NO_PREFIX):
            serial_reason = parallel[len(_NO_PREFIX):]
            serial_short = serial_reason.split(_SERIAL_TAIL)[0]
            if any(marker in serial_reason
                   for marker in _ENVIRONMENT_PARALLEL_MARKERS):
                fix = (facts.get("parallel_fix")
                       or _parallel_environment_fix(
                           facts, serial_reason, cfg))
            else:
                fix = (facts.get("parallel_fix") or facts.get("runs_fix")
                       or f"Clear the serial fallback in the pytest "
                       f"configuration ({serial_reason}) so ptest runs with "
                       f"xdist workers.")
            return DeterministicAnswer(
                item_id=PARALLEL_ITEM_ID, status="gap",
                reason=f"pytest configures xdist but {serial_reason}",
                evidence_paths=evidence,
                finding_summary=("pytest configures xdist but ptest runs "
                                 f"serially: {serial_short}"),
                finding_change=fix)
        return DeterministicAnswer(
            item_id=PARALLEL_ITEM_ID, status="unknown",
            reason=_parallel_unknown(runner),
            evidence_paths=evidence)
    return DeterministicAnswer(
        item_id=PARALLEL_ITEM_ID, status="unknown",
        reason=_parallel_unknown(runner),
        evidence_paths=evidence)


def _addopts_source(config: C.Config, resolution,
                      declaration: str) -> str | None:
    """Packet-relative addopts file behind a satisfied pytest parallel fact.

    Mirrors ``executability._project_root`` without side effects; the
    returned path carries the packet's declaration prefix (or none at the
    root). None when no config file defines the addopts the facts came
    from. Read-only: never raises.
    """
    from . import executability as executability_api

    try:
        if config.config_path is not None:
            root = config.config_path.parent
        elif config.checkout is not None:
            root = config.checkout.root
        elif declaration == ".":
            root = Path(resolution.root)
        else:
            root = Path(resolution.root) / declaration
        source = executability_api.addopts_source(root)
    except Exception:
        return None
    if source is None:
        return None
    return source if declaration == "." else f"{declaration}/{source}"


def parallel_answer_for(domain: C.DomainPaths,
                        resolution: C.ConfigResolution, packet,
                        *, facts: dict | None = None,
                        ) -> DeterministicAnswer | None:
    """Answer PARALLEL-001 for one packet; never raises.

    Returns None when the packet's child config does not resolve. The
    not-configured answer always plans the safe provisional fix; the
    doctor flow finalizes it with ``finalize_parallel`` once the
    sibling safety outcomes are known. Read-only: executability facts
    are read, never written, and the scheduler is never touched.
    Callers that already hold this packet's facts pass them in so the
    config is checked once, not twice.
    """
    from . import executability as executability_api

    try:
        declaration = packet.declaration
        config = _child_config(resolution, declaration)
        if config is None:
            return None
        cfg = _cfg(declaration)
        excerpt_paths = {excerpt.path for excerpt in packet.excerpts}
        evidence = (cfg,) if cfg in excerpt_paths else ()
        if facts is None:
            try:
                facts = executability_api.check_config(
                    config, project=declaration).facts()
            except Exception:
                facts = None
        runner = config.runner.kind.value
        answer = _parallel_answer(facts, runner, evidence, cfg)
        if answer.status == "satisfied" and runner == "pytest" and evidence:
            source = _addopts_source(config, resolution, declaration)
            if source is not None and source in excerpt_paths:
                answer = replace(
                    answer, evidence_paths=answer.evidence_paths + (source,))
        return answer
    except Exception:
        return None


def finalize_parallel(answer: DeterministicAnswer | None,
                      safety_gap: bool | None) -> DeterministicAnswer | None:
    """Finalize a planned PARALLEL-001 answer against the safety outcomes.

    The planned not-configured answer carries the safe provisional fix
    ("resolve the parallel-safety gaps first"); when no safety item has a
    gap, swap in the parallel enabling suggestion. Anything else (no
    answer, another fix, an actual safety gap) passes through unchanged.
    Pure: no executability re-read, no model call.
    """
    if (answer is not None and answer.finding_change == _SAFETY_FIRST_FIX
            and safety_gap is False):
        return replace(answer, finding_change=parallel_suggestion())
    return answer


def _packet_facts(config: C.Config, declaration: str) -> dict | None:
    """One executability facts dict for a packet's child; None if unreadable."""
    from . import executability as executability_api

    try:
        return executability_api.check_config(
            config, project=declaration).facts()
    except Exception:
        return None


def _select_input_answer(config: C.Config, cfg: str,
                         evidence: tuple[str, ...], *,
                         parallel_active: bool) -> DeterministicAnswer:
    answer = _select_answer(config, cfg, evidence,
                            parallel_active=parallel_active)
    try:
        return _gitignored_answer(config, cfg, evidence, answer)
    except Exception:
        return answer


def _answers_for(domain: C.DomainPaths, resolution: C.ConfigResolution,
                 packet,
                 facts: dict | None = None) -> dict[str, DeterministicAnswer]:
    declaration = packet.declaration
    config = _child_config(resolution, declaration)
    if config is None:
        return {}
    cfg = _cfg(declaration)
    excerpt_paths = {excerpt.path for excerpt in packet.excerpts}
    evidence = (cfg,) if cfg in excerpt_paths else ()
    try:
        timing = _timing_answer(domain, config, resolution,
                                declaration, evidence)
    except Exception:
        timing = DeterministicAnswer(
            item_id="TIMING-001", status="unknown",
            reason="ptest history is unavailable, so timing cannot be read",
            evidence_paths=())
    if facts is None:
        facts = _packet_facts(config, declaration)
    parallel = parallel_answer_for(domain, resolution, packet, facts=facts)
    parallel_fact = facts.get("parallel") if isinstance(facts, dict) else None
    parallel_active = (isinstance(parallel_fact, str)
                       and parallel_fact != NOT_CONFIGURED_PARALLEL)
    answers = {
        "SELECT-001": _select_input_answer(
            config, cfg, evidence, parallel_active=parallel_active),
        "TIMING-001": timing,
    }
    if parallel is not None:
        answers[PARALLEL_ITEM_ID] = parallel
    return answers


def answers_for(domain: C.DomainPaths, resolution: C.ConfigResolution,
                packet,
                facts: dict | None = None) -> dict[str, DeterministicAnswer]:
    """Answer the deterministic items for one packet; never raises.

    Returns ``{}`` when the packet's child config does not resolve, and an
    ``unknown`` TIMING answer when history is unavailable. The PARALLEL-001
    answer carries the safe provisional fix when no parallel runner is
    configured (see ``parallel_answer_for``). Read-only: history is read,
    never written, and the scheduler is never touched. Callers that
    already hold this packet's executability facts pass them in so the
    config is checked once per packet.
    """
    try:
        return _answers_for(domain, resolution, packet, facts)
    except Exception:
        return {}


__all__ = ["DETERMINISTIC_ITEM_IDS", "PARALLEL_SAFETY_IDS",
           "DeterministicAnswer", "answers_for", "parallel_answer_for",
           "finalize_parallel", "parallel_suggestion"]
