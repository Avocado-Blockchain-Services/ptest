"""Per-runner facts of ``ptest optimize`` (spec 0.11.0, R2, R3).

``RunnerFacts`` is the closed contract every runner implements: its
capabilities, its id grammar, its start refusal and yardstick, and the
run-path hooks (controls, discard, collect, ready, times, deps, lines,
scopes). ``facts_for`` is the closed registry: pytest only, until the vitest
facts module exists; any other kind has no entry and is refused (R2.4).

``controls``, ``discard``, ``collect`` and ``store_times`` never raise: on
trouble they return None, an empty ``Collected`` with ``problem`` set, or do
nothing. ``start_refusal``, ``yardstick`` and ``read_times`` may raise
``optimize_session.SessionError``; ``reduce_lines`` raises
``optimize_coverage.CoverageDataError`` or ``ValueError`` on bad input.
"""
from __future__ import annotations

import contextvars
import importlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import contracts as C
from .history import TestTiming
from .optimize_coverage import Lines
from .optimize_ids import IdRules


@dataclass(frozen=True, slots=True)
class Capabilities:
    times: bool
    lines: bool
    archive: bool
    deps: bool
    test_rows: bool
    advice: bool
    scoped_reference: bool


@dataclass(frozen=True, slots=True)
class FileOverhead:
    file: str
    overhead_s: float          # environment setup + prepare + collect + setup (R6.7)
    tests_s: float             # sum of the file's test times in the same run

    @property
    def wall_s(self) -> float:
        return self.overhead_s + self.tests_s


@dataclass(frozen=True, slots=True)
class Times:                   # one measurement (before or after)
    commit: str
    tests: tuple[TestTiming, ...]
    files: tuple[FileOverhead, ...] = ()


@dataclass(frozen=True, slots=True)
class ControlRequest:
    config: C.Config
    request: C.RunRequest
    root: Path                 # checkout root of the project the run belongs to
    session_dir: Path | None   # <S> when a session is active in this checkout, else None
    phase: str | None          # the session's phase, None without a session


@dataclass(frozen=True, slots=True)
class Controls:
    var: contextvars.ContextVar | None   # the adapter's GENERATED variable; None = set nothing
    value: object | None                 # the adapter's GeneratedControls value
    report: Path | None = None           # per-test report file this run writes (vitest)
    raw: Path | None = None              # raw coverage file (pytest cov-*.json) or directory (vitest vcov-*)
    measuring: bool = False              # this run measures coverage for the session if it is a real full run


@dataclass(frozen=True, slots=True)
class RunOutput:
    config: C.Config
    request: C.RunRequest
    result: C.RunResult
    root: Path
    evidence: object | None = None
    nodes: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Collected:
    tests: tuple[TestTiming, ...] | None = None   # None: no per-test data from this run
    files: tuple[FileOverhead, ...] = ()
    failed: tuple[str, ...] = ()                   # failed test ids; vitest adds bare file ids
    raw_lines: bytes | None = None                 # raw coverage report bytes, when this run measured
    problem: str | None = None                     # None | "no-test-data"


@dataclass(frozen=True, slots=True)
class RunnerFacts:
    kind: C.RunnerKind
    capabilities: Capabilities
    ids: IdRules
    scope_caveat: bool                     # print the R7.4 scope line in the prune status
    start_notes: tuple[str, ...]           # extra status lines after a successful --start
    start_refusal: Callable[[C.Config, Path], str | None]
    yardstick: Callable[[C.Config, Path], dict[str, str]]
    controls: Callable[[ControlRequest], Controls | None]
    discard: Callable[[Controls], None]
    collect: Callable[[Controls | None, RunOutput], Collected]
    ready: Callable[[C.RunResult, Collected], bool]
    store_times: Callable[[Path, str, Collected, str], None]        # (session dir, "before"|"after", collected, commit)
    read_times: Callable[[C.DomainPaths, C.CheckoutIdentity, Path, str], Times | None]
    read_deps: Callable[[C.DomainPaths, C.Config], Mapping[str, Any] | None]
    reduce_lines: Callable[[bytes, Path, C.Config], Lines]
    scope_index: Callable[[str], Any]      # cov.ScopeIndex | None


SUPPORTED = (C.RunnerKind.PYTEST, C.RunnerKind.VITEST, C.RunnerKind.JEST)


def facts_for(kind: object) -> RunnerFacts | None:
    if kind is C.RunnerKind.PYTEST:
        from . import optimize_facts_pytest
        return optimize_facts_pytest.FACTS
    if kind is C.RunnerKind.VITEST:
        try:
            module = importlib.import_module("ptest.optimize_facts_vitest")
        except ModuleNotFoundError as error:
            if error.name != "ptest.optimize_facts_vitest":
                raise
            return None
        return module.FACTS
    if kind is C.RunnerKind.JEST:
        try:
            module = importlib.import_module("ptest.optimize_facts_jest")
        except ModuleNotFoundError as error:
            if error.name != "ptest.optimize_facts_jest":
                raise
            return None
        return module.FACTS
    return None
