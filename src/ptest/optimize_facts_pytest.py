"""Pytest facts of ``ptest optimize`` (spec 0.11.0, R2, R3).

Today's pytest behaviour behind the ``RunnerFacts`` contract, so the session
flow can rewire onto the layer with an identical result. Every ``history``,
``selection_store``, ``archive`` and ``session`` call goes through the module
attribute, which the frozen tests monkeypatch.
"""
from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from typing import Any
from collections.abc import Mapping

from . import archive
from . import contracts as C
from . import files
from . import history
from . import optimize_coverage as cov
from . import optimize_facts as F
from . import optimize_ids
from . import optimize_session as S
from . import selection_store
from .adapters import pytest as pytest_adapter

_CONFIG_FILES = (".ptest.toml", "pyproject.toml", "pytest.ini", "tox.ini",
                 "setup.cfg", ".coveragerc")
_CONFIG_FILE_MAX_BYTES = 1024 * 1024
_JSON_REPORT_FILES = ("pyproject.toml", "pytest.ini", "tox.ini", "setup.cfg")


def _read_config_files(root: Path) -> dict[str, bytes]:
    found: dict[str, bytes] = {}
    for name in _CONFIG_FILES:
        try:
            os.lstat(root / name)
            found[name] = files.read_regular(root, name, _CONFIG_FILE_MAX_BYTES + 1)
        except (OSError, C.Problem):
            continue
    return found


def _coverage_measured(config: C.Config) -> bool:
    from . import operations
    runner = config.runner
    if pytest_adapter.qualified_profile(config) is None:
        return False
    requested = replace(config, runner=replace(runner, coverage_requested=True))
    return pytest_adapter.measures_coverage(requested, "full")


def _start_refusal(config: C.Config, root: Path) -> str | None:
    if not _coverage_measured(config):
        return "no-coverage"
    if "." in config.runner.test_roots:
        return "dot-root"
    found = _read_config_files(root)
    for name in _JSON_REPORT_FILES:
        text = found.get(name)
        if text is not None and S.declares_json_report(text.decode("utf-8", "replace")):
            return "addopts-json"
    return None


def _yardstick(config: C.Config, root: Path) -> dict[str, str]:
    runner = config.runner
    return S.yardstick_parts(
        launcher=list(runner.launcher), args=list(runner.args),
        full_args=list(runner.full_args), coverage_args=list(runner.coverage_args),
        test_roots=list(runner.test_roots), files=_read_config_files(root))


def _controls(request: F.ControlRequest) -> F.Controls | None:
    try:
        config, run_request = request.config, request.request
        if (run_request.setup_only or run_request.shadow
                or run_request.probe is not None or run_request.mode is C.Mode.PROBE):
            return None
        from . import operations
        ignore = archive.ignore_dir(request.root, config)
        raw: Path | None = None
        if (request.phase in ("before", "after")
                and run_request.mode is C.Mode.FULL and not run_request.argv
                and request.session_dir is not None):
            raw = S.new_raw_report(request.session_dir)
        value: object | None = None
        if raw is not None or ignore is not None:
            value = pytest_adapter.GeneratedControls(
                coverage_json=None if raw is None else str(raw),
                ignore_dir=ignore)
        measuring = (request.phase in ("before", "after")
                     and pytest_adapter.measures_coverage(
                         operations._coverage_config(config, run_request), "full"))
        if value is None and not measuring:
            return None
        return F.Controls(var=pytest_adapter.GENERATED, value=value,
                          report=None, raw=raw, measuring=measuring)
    except Exception:
        return None


def _discard(controls: F.Controls) -> None:
    try:
        if controls.raw is not None:
            os.unlink(controls.raw)
    except OSError:
        pass


def _failed_ids(evidence: object, nodes: Mapping[str, str]) -> tuple[str, ...]:
    inventory = getattr(evidence, "inventory", None)
    tests = () if inventory is None else tuple(inventory.tests)
    failed = [t.id for t in tests
              if t.outcome in (C.Outcome.FAILED, C.Outcome.ERROR)]
    failed += [str(node) for node, outcome in nodes.items()
               if outcome in ("failed", "error")]
    return tuple(failed)


def _read_raw_report(root: Path, config: C.Config, request: C.RunRequest,
                      raw: Path | None) -> bytes | None:
    from . import operations
    try:
        if raw is not None and os.path.lexists(raw):
            data = files.read_regular(raw.parent, raw.name, cov.RAW_MAX_BYTES + 1)
        else:
            declared = pytest_adapter.declared_json_report(
                operations._coverage_config(config, request), "full")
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


def _collect(controls: F.Controls | None, output: F.RunOutput) -> F.Collected:
    try:
        inventory = getattr(output.evidence, "inventory", None)
        passed = () if inventory is None else tuple(
            t for t in inventory.tests if t.outcome is C.Outcome.PASSED)
        tests: tuple[history.TestTiming, ...] | None = None
        if inventory is not None:
            tests = tuple(
                history.TestTiming(
                    test_id=t.id, file=optimize_ids.PYTEST_RULES.file_of(t.id),
                    setup_s=t.setup_s or 0.0, call_s=t.call_s or 0.0,
                    teardown_s=t.teardown_s or 0.0)
                for t in passed)
        raw_lines: bytes | None = None
        if controls is not None and controls.measuring:
            raw_lines = _read_raw_report(output.root, output.config,
                                           output.request, controls.raw)
        # Never "no-test-data": that is a v2-only problem for the R6.5
        # per-test (vitest) report. A missing pytest report leaves
        # raw_lines None, which ready() already rejects; T5 maps the real
        # full-run case to "no-line-data" as 0.10.0 does.
        return F.Collected(tests=tests, files=(),
                           failed=_failed_ids(output.evidence, output.nodes),
                           raw_lines=raw_lines, problem=None)
    except Exception:
        return F.Collected(tests=None, files=(), failed=(), raw_lines=None,
                           problem=None)


def _ready(result: C.RunResult, collected: F.Collected) -> bool:
    return bool(result.baseline_published) and collected.raw_lines is not None


def _store_times(_directory: Path, _which: str, _collected: F.Collected,
                 _commit: str) -> None:
    return None


def _read_times(domain: C.DomainPaths, checkout: C.CheckoutIdentity,
                _directory: Path, _which: str) -> F.Times | None:
    head = history.read_baseline_head(domain, checkout)
    timings = history.read_baseline_test_timings(domain, checkout)
    if head is None or timings is None:
        return None
    return F.Times(commit=head, tests=tuple(timings), files=())


def _read_deps(domain: C.DomainPaths, config: C.Config) -> Mapping[str, Any] | None:
    return selection_store.read_test_dependencies(domain, config.project_id)


def _reduce_lines(raw: bytes, root: Path, config: C.Config) -> cov.Lines:
    return cov.reduce_report(raw, project_root=str(root),
                            exclude=tuple(config.runner.test_roots) + (archive.ARCHIVE_DIR,))


FACTS = F.RunnerFacts(
    kind=C.RunnerKind.PYTEST,
    capabilities=F.Capabilities(times=True, lines=True, archive=True, deps=True,
                                test_rows=True, advice=True, scoped_reference=False),
    ids=optimize_ids.PYTEST_RULES,
    scope_caveat=False,
    start_notes=(),
    start_refusal=_start_refusal,
    yardstick=_yardstick,
    controls=_controls,
    discard=_discard,
    collect=_collect,
    ready=_ready,
    store_times=_store_times,
    read_times=_read_times,
    read_deps=_read_deps,
    reduce_lines=_reduce_lines,
    scope_index=cov.scope_index,
)
