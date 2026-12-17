"""Pytest facts contract and the runner registry (spec 0.11.0 R2, R2.4, R20).

Oracles: the R2 capability table, the frozen ``RunnerFacts`` contract, the
closed registry. The R2.4 refusal text itself is emitted by the session flow
(T5); here the layer pins its trigger — a kind without an entry — and the
data the refusal reports (the project kind, the stored runner).
"""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from ptest import contracts as C
from ptest import history
from ptest import optimize_facts as F
from ptest import optimize_facts_pytest as P
from ptest import optimize_session as S
from ptest import selection_store
from ptest.adapters import pytest as pytest_adapter

FACTS = P.FACTS

V1_KEYS = frozenset({
    "version", "phase", "child", "created_at", "budget_s", "prune_budget_s",
    "speed_budget_s", "phase_started", "yardstick", "before_commit",
    "before_serial_s", "before_reducible_s", "before_tests", "targets",
    "before_red_runs", "after_runs", "after_reused", "restore_round",
    "compared_commit", "problem", "failed_overflow"})


# ------------------------------------------------------------------ registry


def test_supported_names_both_runners():
    assert F.SUPPORTED == (C.RunnerKind.PYTEST, C.RunnerKind.VITEST,
                           C.RunnerKind.JEST)


def test_pytest_entry_is_the_pytest_facts():
    assert F.facts_for(C.RunnerKind.PYTEST) is FACTS
    assert FACTS.kind is C.RunnerKind.PYTEST


@pytest.mark.parametrize("kind", [C.RunnerKind.GO, C.RunnerKind.CARGO, C.RunnerKind.COMMAND])
def test_kinds_without_an_entry_have_none(kind):
    """R20 rows 1-2, R2.3: the layer trigger of the R2.4 refusal."""
    assert F.facts_for(kind) is None


@pytest.mark.parametrize("kind", [None, "pytest", 42])
def test_non_kinds_have_no_entry(kind):
    assert F.facts_for(kind) is None


def test_pytest_capabilities_match_the_r2_column():
    assert FACTS.capabilities == F.Capabilities(
        times=True, lines=True, archive=True, deps=True,
        test_rows=True, advice=True, scoped_reference=False)
    assert FACTS.scope_caveat is False
    assert FACTS.start_notes == ()


def test_vitest_capability_column_as_specified_for_t3():
    """R2 pins the vitest column too; T3's module must satisfy it.

    Guarded: while T3's module is absent there is nothing to pin, so a
    missing entry passes. Once the module exists, its capabilities,
    ``scope_caveat`` and ``start_notes`` must equal the specified literals.
    """
    facts = F.facts_for(C.RunnerKind.VITEST)
    if facts is None:
        return
    assert facts.capabilities == F.Capabilities(
        times=True, lines=True, archive=True, deps=False,
        test_rows=False, advice=False, scoped_reference=True)
    assert facts.scope_caveat is True
    assert facts.start_notes == (
        "if tsconfig or eslint cover the whole project, exclude tests_archive/ "
        "there first (archived files keep broken relative imports)",)


def test_pytest_ids_are_the_pytest_rules():
    from ptest import optimize_ids as I
    assert FACTS.ids is I.PYTEST_RULES


# ------------------------------------------------------------------ configs


def _config(*, coverage_args=("--cov=src", "--cov-report=term"),
            test_roots=("tests",), kind=C.RunnerKind.PYTEST,
            launcher=("python",)) -> C.Config:
    return C.Config(
        runner=C.RunnerConfig(
            kind=kind, launcher=launcher, args=("-q",), full_args=(),
            test_roots=test_roots, coverage_args=coverage_args, workers=1),
        setup=None,
        resources=C.ResourceConfig(),
        selection=C.SelectionPolicy(enabled=False, closed_inputs=False),
        project_id="ab" * 16,
        config_path=Path("/project/.ptest.toml"),
    )


def _request(mode=C.Mode.FULL, **kw) -> C.RunRequest:
    return C.RunRequest(mode=mode, **kw)


# ------------------------------------------------------------ start refusal


def test_start_refusal_order_no_coverage_dot_root_addopts(tmp_path):
    assert FACTS.start_refusal(_config(coverage_args=()), tmp_path) == "no-coverage"
    assert FACTS.start_refusal(
        _config(test_roots=(".",)), tmp_path) == "dot-root"
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --cov-report=json\n")
    assert FACTS.start_refusal(_config(), tmp_path) == "addopts-json"


def test_start_refusal_none_on_a_good_project(tmp_path):
    (tmp_path / ".ptest.toml").write_text('version = 1\n')
    assert FACTS.start_refusal(_config(), tmp_path) is None


def test_yardstick_matches_session_parts_over_the_same_files(tmp_path):
    (tmp_path / ".ptest.toml").write_text('version = 1\n')
    (tmp_path / "pyproject.toml").write_text('[tool.pytest]\n')
    config = _config()
    files = {name: (tmp_path / name).read_bytes()
             for name in P._CONFIG_FILES if (tmp_path / name).exists()}
    assert FACTS.yardstick(config, tmp_path) == S.yardstick_parts(
        launcher=list(config.runner.launcher), args=list(config.runner.args),
        full_args=list(config.runner.full_args),
        coverage_args=list(config.runner.coverage_args),
        test_roots=list(config.runner.test_roots), files=files)


# ----------------------------------------------------------------- controls


def test_controls_skip_non_runs():
    root = Path("/project")
    config = _config()
    assert FACTS.controls(F.ControlRequest(
        config, _request(setup_only=True), root, None, None)) is None
    assert FACTS.controls(F.ControlRequest(
        config, _request(shadow=True), root, None, None)) is None
    assert FACTS.controls(F.ControlRequest(
        config, _request(mode=C.Mode.PROBE), root, None, None)) is None


def test_controls_none_without_value_or_measurement(tmp_path):
    config = _config(coverage_args=())
    assert FACTS.controls(F.ControlRequest(
        config, _request(), tmp_path, None, None)) is None


def test_controls_measure_before_full_run(tmp_path):
    session_dir = tmp_path / "s"
    session_dir.mkdir()
    controls = FACTS.controls(F.ControlRequest(
        _config(), _request(coverage=True), tmp_path, session_dir, "before"))
    assert controls is not None
    assert controls.var is pytest_adapter.GENERATED
    assert controls.measuring is True
    assert controls.raw is not None and controls.raw.parent == session_dir
    assert controls.value == pytest_adapter.GeneratedControls(
        coverage_json=str(controls.raw), ignore_dir=None)
    assert controls.report is None


def test_controls_carry_the_archive_ignore(tmp_path):
    archive = tmp_path / "tests_archive"
    archive.mkdir()
    (archive / "ARCHIVE.md").write_text("# Archived tests\n")
    config = _config(coverage_args=())
    controls = FACTS.controls(F.ControlRequest(
        config, _request(), tmp_path, None, "speed"))
    assert controls is not None
    assert controls.measuring is False
    assert controls.raw is None
    assert controls.value.ignore_dir == str(tmp_path.resolve() / "tests_archive")


def test_controls_never_raise():
    assert FACTS.controls(None) is None  # type: ignore[arg-type]


# ------------------------------------------------------------------ collect


def _run_case(name):
    return SimpleNamespace(id=name, outcome=C.Outcome.PASSED,
                           setup_s=1.0, call_s=2.0, teardown_s=0.5)


def _evidence(*tests):
    return SimpleNamespace(inventory=SimpleNamespace(tests=list(tests)))


def _output(*, config=None, request=None, evidence=None, nodes=None):
    return F.RunOutput(
        config=config or _config(), request=request or _request(),
        result=SimpleNamespace(), root=Path("/project"),
        evidence=evidence, nodes=dict(nodes or {}))


def test_collect_passed_failed_and_nodes():
    evidence = _evidence(
        _run_case("t/test_a.py::test_ok"),
        SimpleNamespace(id="t/test_a.py::test_bad", outcome=C.Outcome.FAILED,
                        setup_s=0.0, call_s=1.0, teardown_s=0.0),
        SimpleNamespace(id="t/test_a.py::test_err", outcome=C.Outcome.ERROR,
                        setup_s=None, call_s=None, teardown_s=None))
    collected = FACTS.collect(None, _output(evidence=evidence, nodes={"n1": "failed",
                                                                      "n2": "passed",
                                                                      "n3": "error"}))
    assert collected.tests == (history.TestTiming(
        test_id="t/test_a.py::test_ok", file="t/test_a.py",
        setup_s=1.0, call_s=2.0, teardown_s=0.5),)
    assert collected.failed == ("t/test_a.py::test_bad", "t/test_a.py::test_err",
                                "n1", "n3")
    assert collected.raw_lines is None
    assert collected.problem is None


def test_collect_without_inventory_has_no_tests():
    collected = FACTS.collect(None, _output(evidence=SimpleNamespace()))
    assert collected.tests is None
    assert collected.failed == ()


def test_collect_reads_the_private_report_only_when_measuring(tmp_path):
    raw = tmp_path / ("cov-%s.json" % ("0" * 32))
    raw.write_bytes(b"{}")
    controls = F.Controls(var=None, value=None, raw=raw, measuring=True)
    collected = FACTS.collect(controls, _output())
    assert collected.raw_lines == b"{}"
    assert collected.problem is None
    idle = F.Controls(var=None, value=None, raw=raw, measuring=False)
    assert FACTS.collect(idle, _output()).raw_lines is None


def test_collect_missing_report_leaves_lines_to_ready(tmp_path):
    controls = F.Controls(var=None, value=None,
                          raw=tmp_path / "cov-missing.json", measuring=True)
    collected = FACTS.collect(controls, _output())
    assert collected.raw_lines is None
    assert collected.problem is None


def test_collect_never_raises():
    collected = FACTS.collect("bogus", "bogus")  # type: ignore[arg-type]
    assert collected.problem is None


def test_ready_needs_a_published_baseline_and_lines():
    good = F.Collected(tests=(), raw_lines=b"{}")
    assert FACTS.ready(SimpleNamespace(baseline_published=True), good) is True
    assert FACTS.ready(SimpleNamespace(baseline_published=False), good) is False
    assert FACTS.ready(SimpleNamespace(baseline_published=True),
                       F.Collected(tests=())) is False


def test_discard_removes_the_raw_file(tmp_path):
    raw = tmp_path / "cov-x.json"
    raw.write_bytes(b"{}")
    FACTS.discard(F.Controls(var=None, value=None, raw=raw))
    assert not raw.exists()
    FACTS.discard(F.Controls(var=None, value=None, raw=raw))  # never raises


def test_store_times_does_nothing(tmp_path):
    assert FACTS.store_times(tmp_path, "before", F.Collected(), "abc123") is None
    assert list(tmp_path.iterdir()) == []


def test_read_times_from_the_baseline(monkeypatch):
    monkeypatch.setattr(history, "read_baseline_head", lambda d, c: "abc123")
    monkeypatch.setattr(history, "read_baseline_test_timings",
                        lambda d, c: (history.TestTiming("t.py::t", "t.py", 1, 2, 3),))
    times = FACTS.read_times(SimpleNamespace(), SimpleNamespace(), Path("/s"), "after")
    assert times == F.Times(commit="abc123", tests=(history.TestTiming(
        "t.py::t", "t.py", 1, 2, 3),), files=())


def test_read_times_none_without_head_or_timings(monkeypatch):
    monkeypatch.setattr(history, "read_baseline_head", lambda d, c: None)
    monkeypatch.setattr(history, "read_baseline_test_timings", lambda d, c: None)
    assert FACTS.read_times(SimpleNamespace(), SimpleNamespace(), Path("/s"), "before") is None


def test_read_deps_reads_the_selection_store(monkeypatch):
    monkeypatch.setattr(selection_store, "read_test_dependencies",
                        lambda d, p: {"t": 1})
    assert FACTS.read_deps(SimpleNamespace(), _config()) == {"t": 1}


def test_reduce_lines_excludes_test_roots_and_the_archive(tmp_path):
    raw = json.dumps({"files": {
        "src/a.py": {"executed_lines": [1, 2, 3, 5]},
        "tests/test_a.py": {"executed_lines": [1]},
        "tests_archive/t.py": {"executed_lines": [1]},
    }}).encode()
    assert FACTS.reduce_lines(raw, tmp_path, _config()) == {"src/a.py": ((1, 3), (5, 5))}


def test_scope_index_is_the_coverage_one():
    index = FACTS.scope_index("def f():\n    return 1\n")
    assert index.scope_at(2) == "f"


# ------------------------------------------------- v1 resume, runner report


def test_v1_session_resumes_as_pytest(tmp_path):
    session = S.create(tmp_path, now=1000.0, budget_h=4.0, yardstick={}, child=None)
    assert S.load(tmp_path) == session
    assert session.runner == "pytest" and session.version == 1
    doc = json.loads((tmp_path / "session.json").read_bytes())
    assert set(doc) == V1_KEYS and doc["version"] == 1


def test_stored_runner_names_a_mismatch(tmp_path):
    stored = S.create(tmp_path, now=1000.0, budget_h=4.0, yardstick={},
                      child=None, runner="vitest", deps=False)
    assert S.load(tmp_path).runner == "vitest"
    current = C.RunnerKind.PYTEST.value
    assert stored.runner != current  # the session flow reports this (T5)
