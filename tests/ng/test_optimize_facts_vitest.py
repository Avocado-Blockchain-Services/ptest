"""Vitest facts of ``ptest optimize`` (spec 0.11.0, R2, R5, R6, R7, R13).

Oracles: the R2 vitest capability column, the R5 refusal table, the R6/R6.7
reducer rules over the R17 probe record, the R7 reducer rules, the R13
yardstick parts. Fixtures under ``tests/ng/fixtures/optimize_vitest/`` carry
the probe record's shape (R20.20); the reporter faces static checks only, so
no Node install is needed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ptest import contracts as C
from ptest import history
from ptest import optimize_coverage as cov
from ptest import optimize_facts as F
from ptest import optimize_facts_vitest as V
from ptest import optimize_ids as I
from ptest import optimize_session as S
from ptest.adapters import vitest as vitest_adapter

FACTS = V.FACTS
FIXTURES = Path(__file__).parent / "fixtures" / "optimize_vitest"


# ------------------------------------------------------------------ configs


def _config(*, kind=C.RunnerKind.VITEST, launcher=("node",), args=(),
            full_args=(), test_roots=("tests",)) -> C.Config:
    return C.Config(
        runner=C.RunnerConfig(
            kind=kind, launcher=launcher, args=args, full_args=full_args,
            test_roots=test_roots, workers=1),
        setup=None,
        resources=C.ResourceConfig(),
        selection=C.SelectionPolicy(enabled=False, closed_inputs=False),
        project_id="ab" * 16,
        config_path=Path("/project/.ptest.toml"),
    )


def _request(mode=C.Mode.FULL, **kw) -> C.RunRequest:
    return C.RunRequest(mode=mode, **kw)


def _install(root: Path, package: str, version: str) -> None:
    manifest = root / "node_modules" / package / "package.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"name": package, "version": version}))


def _good_project(root: Path, *, vitest="5.1.2", coverage="5.1.2",
                  provider="@vitest/coverage-v8") -> None:
    _install(root, "vitest", vitest)
    _install(root, provider, coverage)


def _session_dir(root: Path, name="s") -> Path:
    session_dir = root / name
    session_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(session_dir, 0o700)
    return session_dir


# ------------------------------------------------------------------ registry


def test_vitest_entry_is_the_vitest_facts():
    """R20 rows 1-2, R2: the closed registry resolves vitest once T3 lands."""
    assert F.facts_for(C.RunnerKind.VITEST) is FACTS
    assert FACTS.kind is C.RunnerKind.VITEST


def test_vitest_capabilities_match_the_r2_column():
    assert FACTS.capabilities == F.Capabilities(
        times=True, lines=True, archive=True, deps=False,
        test_rows=False, advice=False, scoped_reference=True)
    assert FACTS.scope_caveat is True
    assert FACTS.start_notes == (
        "if tsconfig or eslint cover the whole project, exclude tests_archive/ "
        "there first (archived files keep broken relative imports)",)


def test_vitest_ids_are_the_vitest_rules():
    assert FACTS.ids is I.VITEST_RULES


def test_vitest_has_no_deps_and_no_scope_index():
    assert FACTS.read_deps(None, _config()) is None  # type: ignore[arg-type]
    assert FACTS.scope_index("anything") is None


# ------------------------------------------------------------ start refusal


def test_start_refusal_unreadable_vitest_version(tmp_path):
    """R5 row 1: a directory manifest or a bad version refuses. With no
    node_modules/vitest at all (a fresh worktree, R20.18 smoke) the refusal
    says vitest is not installed yet, since any ptest run sets it up."""
    assert FACTS.start_refusal(_config(), tmp_path) == "vitest-not-installed"
    (tmp_path / "node_modules" / "vitest").mkdir(parents=True)
    assert FACTS.start_refusal(_config(), tmp_path) == "vitest-version"
    _install(tmp_path, "vitest", "not-a-version")
    assert FACTS.start_refusal(_config(), tmp_path) == "vitest-version"


def test_start_refusal_old_major(tmp_path):
    """R5 row 2: vitest below 3 refuses even with a matching coverage package."""
    _good_project(tmp_path, vitest="2.1.9", coverage="2.1.9")
    assert FACTS.start_refusal(_config(), tmp_path) == "vitest-old"


def test_start_refusal_coverage_package(tmp_path):
    """R5 row 3: neither coverage package at the vitest major refuses."""
    _install(tmp_path, "vitest", "5.1.2")
    assert FACTS.start_refusal(_config(), tmp_path) == "vitest-coverage-package"
    _install(tmp_path, "@vitest/coverage-v8", "4.0.0")
    assert FACTS.start_refusal(_config(), tmp_path) == "vitest-coverage-package"
    _install(tmp_path, "@vitest/coverage-istanbul", "5.3.0")
    assert FACTS.start_refusal(_config(), tmp_path) is None


def test_start_refusal_prefers_v8(tmp_path):
    """R5.1: v8 wins when both providers match; its version feeds the yardstick."""
    _good_project(tmp_path)
    _install(tmp_path, "@vitest/coverage-istanbul", "5.9.0")
    assert FACTS.start_refusal(_config(), tmp_path) is None
    yardstick = FACTS.yardstick(_config(), tmp_path)
    assert yardstick["coverage_provider"] == S.digest("v8")


def test_start_refusal_workspace_file_and_project_keys(tmp_path):
    """R5 row 4: workspace files and project/browser keys refuse."""
    _good_project(tmp_path)
    (tmp_path / "vitest.workspace.ts").write_text("export default ['a'];\n")
    assert FACTS.start_refusal(_config(), tmp_path) == "vitest-projects"
    (tmp_path / "vitest.workspace.ts").unlink()
    (tmp_path / "vitest.config.ts").write_text(
        "export default { test: { projects: ['a'] } };\n")
    assert FACTS.start_refusal(_config(), tmp_path) == "vitest-projects"
    (tmp_path / "vitest.config.ts").write_text(
        "export default { test: { browser: { enabled: true } } };\n")
    assert FACTS.start_refusal(_config(), tmp_path) == "vitest-projects"
    (tmp_path / "vitest.config.ts").write_text(
        "import { defineWorkspace } from 'vitest/config';\n"
        "export default defineWorkspace(['a']);\n")
    assert FACTS.start_refusal(_config(), tmp_path) == "vitest-projects"


def test_start_refusal_hidden_config_is_not_refused(tmp_path):
    """R5.4: settings hidden behind an import or mergeConfig do not refuse."""
    _good_project(tmp_path)
    (tmp_path / "vitest.config.ts").write_text(
        "import { mergeConfig } from 'vitest/config';\n"
        "import base from './base-config';\n"
        "export default mergeConfig(base, {});\n")
    assert FACTS.start_refusal(_config(), tmp_path) is None


def test_start_refusal_reporters_and_unreadable_config(tmp_path):
    """R5 row 5: visible reporters/outputFile refuse, as does an unreadable file."""
    _good_project(tmp_path)
    (tmp_path / "vitest.config.ts").write_text(
        "export default { test: { reporters: ['json'] } };\n")
    assert FACTS.start_refusal(_config(), tmp_path) == "vitest-reporters"
    (tmp_path / "vitest.config.ts").write_text(
        "export default { test: { outputFile: 'out.json' } };\n")
    assert FACTS.start_refusal(_config(), tmp_path) == "vitest-reporters"
    (tmp_path / "vitest.config.ts").unlink()
    (tmp_path / "vitest.config.ts").mkdir()
    assert FACTS.start_refusal(_config(), tmp_path) == "vitest-reporters"


def test_start_refusal_reporter_word_inside_a_string_is_ignored(tmp_path):
    """R5 row 5 pins the key form: a glob holding the word does not refuse."""
    _good_project(tmp_path)
    (tmp_path / "vitest.config.ts").write_text(
        "export default { test: { include: ['**/*reporters*.test.ts'] } };\n")
    assert FACTS.start_refusal(_config(), tmp_path) is None


def test_start_refusal_runner_flags(tmp_path):
    """R5 row 6: reporter/coverage/config flags in runner args refuse."""
    _good_project(tmp_path)
    assert FACTS.start_refusal(
        _config(args=("--reporter=json",)), tmp_path) == "vitest-runner-flags"
    assert FACTS.start_refusal(
        _config(full_args=("--coverage.enabled=true",)),
        tmp_path) == "vitest-runner-flags"
    assert FACTS.start_refusal(
        _config(args=("-c", "other.toml")), tmp_path) == "vitest-runner-flags"
    assert FACTS.start_refusal(
        _config(args=("--root=elsewhere",)), tmp_path) == "vitest-runner-flags"
    assert FACTS.start_refusal(_config(), tmp_path) is None


def test_start_refusal_dot_roots_are_normal_for_vitest(tmp_path):
    """R5.2: test_roots ['.'] is not refused (the pytest dot-root stays pytest's)."""
    _good_project(tmp_path)
    assert FACTS.start_refusal(_config(test_roots=(".",)), tmp_path) is None


def test_start_refusal_smoke_shaped_config_starts(tmp_path):
    """R20 row 6: the synthetic copy of the smoke target config starts."""
    _good_project(tmp_path)
    (tmp_path / "coverage-thresholds.ts").write_text(
        "export default { lines: 80 };\n")
    (tmp_path / "vitest.config.ts").write_text(
        (FIXTURES / "smoke-vitest.config.ts").read_text())
    assert FACTS.start_refusal(_config(), tmp_path) is None


# ------------------------------------------------------------------ collect


def _write_report(root: Path, name="times-abc.json") -> Path:
    text = (FIXTURES / "report-basic.json").read_text()
    text = text.replace("/project", str(root))
    path = root / name
    path.write_text(text)
    return path


def _collect(*, root, report, coverage=None, measuring=False):
    controls = F.Controls(
        var=vitest_adapter.GENERATED,
        value=vitest_adapter.GeneratedControls(
            report_path=str(report) if report else None),
        report=report, raw=coverage, measuring=measuring)
    output = F.RunOutput(
        config=_config(), request=_request(), result=object(),
        root=root, evidence=None, nodes={})
    return FACTS.collect(controls, output)


def test_collect_ids_whitespace_duplicates_and_each_instances(tmp_path):
    """R20 row 7, R6.2, R6.4: id shape, folding, duplicate sums, it.each split."""
    report = _write_report(tmp_path)
    collected = _collect(root=tmp_path, report=report)
    assert collected.problem is None
    assert collected.tests is not None
    by_id = {t.test_id: t for t in collected.tests}
    assert by_id["src/math.test.js > math > add > adds"].call_s == pytest.approx(
        0.00217 + 0.001)
    assert by_id["src/math.test.js > math > add > adds 1"].call_s == pytest.approx(
        0.00019)
    assert by_id["src/math.test.js > math > add > adds 2"].call_s == pytest.approx(
        0.00009)
    assert "src/math.test.js >  spaced name > line break" in by_id
    for test in collected.tests:
        assert test.setup_s == 0.0 and test.teardown_s == 0.0
        assert test.file == test.test_id.split(" > ", 1)[0]


def _collect_files_doc(root: Path, entries: list, name="times-hostile.json") -> Path:
    path = root / name
    path.write_text(json.dumps({"version": 1, "files": entries}))
    return path


def _hostile_entry(root: Path, titles_list: list):
    return {
        "moduleId": str(root) + "/src/hostile.test.js",
        "state": "passed",
        "diagnostic": {},
        "tests": [{"duration": 1.0, "state": "passed", "titles": [title]}
                  for title in titles_list],
    }


def test_collect_hostile_titles_are_data_cut_at_1024(tmp_path):
    """R18 hostile-title row, R6.2: control chars, ANSI, markdown,
    left-slow text and a megabyte title stay data, cut at 1024."""
    titles = ["a\x00\x01b", "\x1b[31mred\x1b[0m", "**bold** `code`",
              "slow left-slow: not a worklist item", "m" * 1_000_000]
    report = _collect_files_doc(tmp_path, [_hostile_entry(tmp_path, titles)])
    collected = _collect(root=tmp_path, report=report)
    assert collected.problem is None
    assert collected.tests is not None
    assert len(collected.tests) == len(titles)
    for test in collected.tests:
        assert len(test.test_id) <= I.ID_MAX_CHARS
    by_id = {t.test_id: t for t in collected.tests}
    assert "src/hostile.test.js > slow left-slow: not a worklist item" in by_id


def test_collect_ids_cut_at_1024_and_duplicates_sum(tmp_path):
    """R6.2: ids cut at 1024 chars; titles differing only past the cut
    are one entry with the summed time."""
    stem = "t" * 2000
    report = _collect_files_doc(
        tmp_path, [_hostile_entry(tmp_path, [stem + "A", stem + "B"])],
        name="times-cut.json")
    collected = _collect(root=tmp_path, report=report)
    assert collected.problem is None
    assert collected.tests is not None
    assert len(collected.tests) == 1
    only = collected.tests[0]
    assert len(only.test_id) == I.ID_MAX_CHARS
    assert only.call_s == pytest.approx(0.001 + 0.001)


def test_collect_skipped_with_null_duration_counts_zero(tmp_path):
    """R6.6, R17 probe row 2: a skipped test with null duration counts 0."""
    report = _write_report(tmp_path)
    collected = _collect(root=tmp_path, report=report)
    assert collected.tests is not None
    by_id = {t.test_id: t for t in collected.tests}
    assert by_id["src/math.test.js > math > skipped one"].call_s == 0.0


def test_collect_drops_outside_root_archive_and_node_modules(tmp_path):
    """R6.3: entries outside the root, under tests_archive/node_modules are dropped."""
    report = _write_report(tmp_path)
    collected = _collect(root=tmp_path, report=report)
    assert collected.tests is not None
    ids = [t.test_id for t in collected.tests]
    assert ids and all(
        not i.startswith(("tests_archive/", "node_modules/", "/elsewhere",
                          "../", "relative/")) and "evil" not in i
        for i in ids)


def test_collect_failed_tests_and_bare_file_id(tmp_path):
    """R6.6: failed tests land in failed; a failed module with none adds its file."""
    report = _write_report(tmp_path)
    collected = _collect(root=tmp_path, report=report)
    assert "src/ui.test.tsx > renders" in collected.failed
    assert "src/broken.test.js" in collected.failed
    assert "src/ui.test.tsx > hides" not in collected.failed


def test_collect_per_file_overhead(tmp_path):
    """R6.7, R20 row 7: overhead is the four diagnostic durations in seconds."""
    report = _write_report(tmp_path)
    collected = _collect(root=tmp_path, report=report)
    by_file = {f.file: f for f in collected.files}
    assert by_file["src/math.test.js"].overhead_s == pytest.approx(1.0)
    assert by_file["src/broken.test.js"].overhead_s == pytest.approx(0.1)
    assert by_file["src/math.test.js"].wall_s == pytest.approx(
        by_file["src/math.test.js"].overhead_s
        + by_file["src/math.test.js"].tests_s)


def test_collect_error_missing_and_malformed_report_have_no_data(tmp_path):
    """R6.5, R20 row 7: unusable reports store nothing for a measuring run."""
    session_dir = _session_dir(tmp_path)
    report = session_dir / "times-x.json"
    report.write_text((FIXTURES / "report-error.json").read_text())
    assert _collect(root=tmp_path, report=report).problem == "no-test-data"
    report.write_text((FIXTURES / "report-no-files.json").read_text())
    assert _collect(root=tmp_path, report=report).problem == "no-test-data"
    report.write_text("{not json")
    assert _collect(root=tmp_path, report=report).problem == "no-test-data"
    missing = session_dir / "times-missing.json"
    collected = _collect(root=tmp_path, report=missing)
    assert collected.tests is None and collected.problem == "no-test-data"
    assert collected.raw_lines is None


def test_collect_without_an_expected_report_has_no_problem(tmp_path):
    """R6.5 pins the problem to runs that expected a report."""
    output = F.RunOutput(
        config=_config(), request=_request(), result=object(),
        root=tmp_path, evidence=None, nodes={})
    collected = FACTS.collect(None, output)
    assert collected.tests is None and collected.problem is None
    idle = F.Controls(var=None, value=None, report=None, raw=None,
                      measuring=False)
    assert FACTS.collect(idle, output).problem is None
    lost = F.Controls(var=None, value=None, report=None, raw=None,
                      measuring=True)
    assert FACTS.collect(lost, output).problem == "no-test-data"


def test_collect_report_bound_is_enforced(tmp_path, monkeypatch):
    """R6.1: a report past the bound gives no-test-data without a 128 MiB write."""
    monkeypatch.setattr(V, "_REPORT_MAX_BYTES", 64)
    report = _write_report(tmp_path)
    assert _collect(root=tmp_path, report=report).problem == "no-test-data"


def test_collect_id_cap_gives_no_data(tmp_path, monkeypatch):
    """R6: at most 200 000 ids; past the cap the run stores nothing."""
    monkeypatch.setattr(V, "_MAX_IDS", 2)
    report = _write_report(tmp_path)
    collected = _collect(root=tmp_path, report=report)
    assert collected.tests is None and collected.problem == "no-test-data"


def test_collect_never_raises():
    collected = FACTS.collect("bogus", "bogus")  # type: ignore[arg-type]
    assert collected.problem is None


def test_collect_reads_raw_coverage_only_when_covered(tmp_path):
    """R7.1: raw_lines comes from <vcov>/coverage-final.json of a measuring run."""
    _good_project(tmp_path)
    report = _write_report(tmp_path)
    raw = (FIXTURES / "coverage-final.json").read_text().replace(
        "/project", str(tmp_path))
    vcov = tmp_path / ("vcov-" + "ab" * 16)
    vcov.mkdir()
    (vcov / "coverage-final.json").write_text(raw)
    collected = _collect(root=tmp_path, report=report, coverage=vcov,
                         measuring=True)
    assert collected.raw_lines is not None
    assert b"statementMap" in collected.raw_lines
    idle = _collect(root=tmp_path, report=report)
    assert idle.raw_lines is None


# ------------------------------------------------------------------- lines


def _coverage_bytes(root: Path) -> bytes:
    return (FIXTURES / "coverage-final.json").read_text().replace(
        "/project", str(root)).encode()


def test_reduce_lines_statement_start_rule(tmp_path):
    """R20 row 8, R7.2: a line is covered when a statement starting on it is > 0."""
    lines = FACTS.reduce_lines(_coverage_bytes(tmp_path), tmp_path, _config())
    assert lines == {"src/math.ts": ((1, 1), (5, 5))}


def test_reduce_lines_leaves_out_tests_archive_and_outside(tmp_path):
    """R7.2: test files, tests_archive/, node_modules/ and outside keys are out."""
    lines = FACTS.reduce_lines(_coverage_bytes(tmp_path), tmp_path, _config())
    assert set(lines) == {"src/math.ts"}


def test_reduce_lines_drops_dotdot_keys(tmp_path):
    """R7.2, R18 row 3: coverage keys outside the root or with `..` are out."""
    root = str(tmp_path)
    entry = {"statementMap": {"0": {"start": {"line": 3}}}, "s": {"0": 2}}
    doc = {f"{root}/src/ok.ts": entry,
           f"{root}/../evil.ts": entry,
           "../evil2.ts": entry,
           f"{root}/src/../evil3.ts": entry}
    lines = FACTS.reduce_lines(json.dumps(doc).encode(), tmp_path, _config())
    assert set(lines) == {"src/ok.ts"}


def test_reduce_lines_reduced_bound(tmp_path, monkeypatch):
    """R7.1: a reduced encoding past the 8 MiB bound raises."""
    monkeypatch.setattr(cov, "REDUCED_MAX_BYTES", 16)
    with pytest.raises(cov.CoverageDataError):
        FACTS.reduce_lines(_coverage_bytes(tmp_path), tmp_path, _config())


def test_reduce_lines_bounds_and_shapes(tmp_path, monkeypatch):
    """R7.1 bounds (64 MiB raw, 8 MiB reduced); malformed input raises."""
    monkeypatch.setattr(V, "_COVERAGE_RAW_MAX_BYTES", 16)
    with pytest.raises(cov.CoverageDataError):
        FACTS.reduce_lines(_coverage_bytes(tmp_path), tmp_path, _config())
    with pytest.raises(cov.CoverageDataError):
        FACTS.reduce_lines(b"{not json", tmp_path, _config())
    with pytest.raises((cov.CoverageDataError, ValueError)):
        FACTS.reduce_lines(b"[]", tmp_path, _config())


def test_red_without_failed_test(tmp_path):
    """R7.5, R20 row 8: red with no failed test is the coverage-threshold case."""
    report = _write_report(tmp_path)
    green = _collect(root=tmp_path, report=report)
    red_result = _result(status=C.Status.FAILED, exit_code=1)
    assert V.red_without_failed_test(red_result, green) is False
    passed_only = F.Collected(
        tests=tuple(t for t in green.tests or ()
                    if t.test_id not in green.failed),
        files=green.files, failed=(), raw_lines=green.raw_lines)
    assert V.red_without_failed_test(red_result, passed_only) is True
    assert V.red_without_failed_test(_result(), passed_only) is False
    assert V.red_without_failed_test(
        red_result, F.Collected(tests=None, failed=())) is False


# ------------------------------------------------------------------- ready


def _result(**overrides):
    from types import SimpleNamespace
    values = {"status": C.Status.PASSED, "exit_code": 0,
              "baseline_published": False}
    values.update(overrides)
    return SimpleNamespace(**values)


def _namespace(values):
    from types import SimpleNamespace
    return SimpleNamespace(**values)


def _run_result():
    return _result()


def test_ready_needs_green_tests_and_lines(tmp_path):
    """R6/R7: a measuring run is ready only with parsed tests and raw lines."""
    report = _write_report(tmp_path)
    collected = _collect(root=tmp_path, report=report)
    assert FACTS.ready(_run_result(), collected) is False
    vcov = tmp_path / ("vcov-" + "cd" * 16)
    vcov.mkdir()
    (vcov / "coverage-final.json").write_bytes(_coverage_bytes(tmp_path))
    measured = _collect(root=tmp_path, report=report, coverage=vcov,
                        measuring=True)
    assert FACTS.ready(_run_result(), measured) is True
    red = _namespace({"status": C.Status.FAILED, "exit_code": 1,
                      "baseline_published": False})
    assert FACTS.ready(red, measured) is False


# -------------------------------------------------------------- times files


def test_store_and_read_times_round_trip(tmp_path):
    """R6.6: times.<which>.json keeps the commit, tests and per-file overhead."""
    from ptest import history as H
    session_dir = _session_dir(tmp_path)
    report = _write_report(tmp_path)
    collected = _collect(root=tmp_path, report=report)
    assert collected.tests is not None
    FACTS.store_times(session_dir, "before", collected, "ab" * 20)
    times = FACTS.read_times(None, None, session_dir, "before")  # type: ignore[arg-type]
    assert times is not None and times.commit == "ab" * 20
    assert times.tests == tuple(
        H.TestTiming(test_id=t.test_id, file=t.file, setup_s=0.0,
                     call_s=t.call_s, teardown_s=0.0)
        for t in collected.tests)
    assert times.files == tuple(collected.files)
    assert FACTS.read_times(None, None, session_dir, "after") is None  # type: ignore[arg-type]


def test_read_times_damaged_raises(tmp_path):
    """A damaged times file raises SessionError (the T5 damaged path)."""
    from ptest import optimize_session as S
    session_dir = _session_dir(tmp_path)
    (session_dir / "times.before.json").write_bytes(b"{broken")
    with pytest.raises(S.SessionError):
        FACTS.read_times(None, None, session_dir, "before")  # type: ignore[arg-type]


def test_store_times_never_raises(tmp_path):
    FACTS.store_times(tmp_path, "before", "bogus", "bogus")  # type: ignore[arg-type]


def test_store_times_over_bound_writes_nothing(tmp_path, monkeypatch):
    """R6.6: a times document past the 8 MiB bound is silently not stored."""
    monkeypatch.setitem(S.BOUNDS, "times.before.json", 32)
    session_dir = _session_dir(tmp_path)
    report = _write_report(tmp_path)
    collected = _collect(root=tmp_path, report=report)
    assert collected.tests is not None
    FACTS.store_times(session_dir, "before", collected, "ab" * 20)
    assert not (session_dir / "times.before.json").exists()


# ----------------------------------------------------------------- controls


def test_controls_skip_non_runs(tmp_path):
    root = tmp_path
    config = _config()
    assert FACTS.controls(F.ControlRequest(
        config, _request(setup_only=True), root, None, None)) is None
    assert FACTS.controls(F.ControlRequest(
        config, _request(shadow=True), root, None, None)) is None
    assert FACTS.controls(F.ControlRequest(
        config, _request(mode=C.Mode.PROBE), root, None, None)) is None
    assert FACTS.controls(None) is None  # type: ignore[arg-type]


def test_controls_without_session_need_the_archive(tmp_path):
    """R9.1: outside a session only the archive exclude token is possible."""
    assert FACTS.controls(F.ControlRequest(
        _config(), _request(), tmp_path, None, None)) is None
    archive = tmp_path / "tests_archive"
    archive.mkdir()
    (archive / "ARCHIVE.md").write_text("# Archived tests\n")
    controls = FACTS.controls(F.ControlRequest(
        _config(), _request(), tmp_path, None, None))
    assert controls is not None and controls.measuring is False
    assert controls.report is None and controls.raw is None
    assert controls.var is vitest_adapter.GENERATED
    assert isinstance(controls.value, vitest_adapter.GeneratedControls)
    assert controls.value.exclude_archive is True


def test_controls_session_adds_the_reporter(tmp_path):
    """R4: a session run gets the reporter pair; measuring adds coverage."""
    _good_project(tmp_path)
    session_dir = _session_dir(tmp_path)
    scoped = FACTS.controls(F.ControlRequest(
        _config(), _request(mode=C.Mode.SCOPED),
        tmp_path, session_dir, "speed"))
    assert scoped is not None and scoped.measuring is False
    assert scoped.report is not None and scoped.raw is None
    assert scoped.var is vitest_adapter.GENERATED
    assert scoped.value.provider is None
    assert Path(scoped.value.reporter_path or "").name == S.REPORTER_COPY
    full = FACTS.controls(F.ControlRequest(
        _config(), _request(coverage=True),
        tmp_path, session_dir, "before"))
    assert full is not None and full.measuring is True
    assert full.raw is not None and full.value.coverage_dir is not None
    assert full.value.provider == "v8"
    assert full.report is not None


@pytest.mark.parametrize("archived", [False, True])
def test_controls_reporter_failure_degrades_to_no_test_data(
        tmp_path, monkeypatch, archived):
    """R4.1 + R6.5 (final-review finding): a measuring run whose reporter copy
    cannot be written runs without reporter or coverage tokens (the adapter
    accepts the controls) and collect records no-test-data; no vcov dir is
    left behind."""
    _good_project(tmp_path)
    session_dir = _session_dir(tmp_path)
    if archived:
        archive = tmp_path / "tests_archive"
        archive.mkdir()
        (archive / "ARCHIVE.md").write_text("# Archived tests\n")

    def broken() -> bytes:
        raise OSError("packaged reporter missing")

    monkeypatch.setattr(V, "_packaged_reporter_bytes", broken)
    config = _config()
    controls = FACTS.controls(F.ControlRequest(
        config, _request(coverage=True), tmp_path, session_dir,
        "after" if archived else "before"))
    assert controls is not None and controls.measuring is True
    assert controls.report is None and controls.raw is None
    assert controls.value.coverage_dir is None and controls.value.provider is None
    assert not list(session_dir.glob("vcov-*"))
    token = vitest_adapter.GENERATED.set(controls.value)
    try:
        tokens = vitest_adapter.generated_tokens(config, "full")
    finally:
        vitest_adapter.GENERATED.reset(token)
    assert tokens == ((vitest_adapter.ARCHIVE_EXCLUDE_TOKEN,) if archived else ())
    output = F.RunOutput(
        config=config, request=_request(coverage=True), result=object(),
        root=tmp_path, evidence=None, nodes={})
    assert FACTS.collect(controls, output).problem == "no-test-data"


def test_controls_scoped_full_run_measures_nothing(tmp_path):
    """R4: coverage tokens only for a full run with no caller scope."""
    _good_project(tmp_path)
    session_dir = _session_dir(tmp_path)
    scoped_argv = FACTS.controls(F.ControlRequest(
        _config(), _request(argv=("a.test.ts",), coverage=True),
        tmp_path, session_dir, "before"))
    assert scoped_argv is not None and scoped_argv.measuring is False
    assert scoped_argv.raw is None
    no_cov = FACTS.controls(F.ControlRequest(
        _config(), _request(), tmp_path, session_dir, "before"))
    assert no_cov is not None and no_cov.measuring is False


def test_discard_removes_the_report_and_coverage_dir(tmp_path):
    """R4.6: the raw report and the coverage directory go away after the run."""
    session_dir = _session_dir(tmp_path)
    report = session_dir / "times-x.json"
    report.write_text("{}")
    vcov = tmp_path / ("vcov-" + "ef" * 16)
    vcov.mkdir()
    (vcov / "coverage-final.json").write_text("{}")
    FACTS.discard(F.Controls(var=None, value=None, report=report, raw=vcov))
    assert not report.exists() and not vcov.exists()
    FACTS.discard(None)  # type: ignore[arg-type]


# ----------------------------------------------------------------- yardstick


def test_yardstick_parts_and_bounds(tmp_path):
    """R13: digests of ptest argv plus per-file hashes and provider versions."""
    _good_project(tmp_path)
    (tmp_path / "package.json").write_text('{"name": "x"}\n')
    (tmp_path / "vitest.config.ts").write_text("export default {};\n")
    config = _config(args=("--run",), test_roots=(".",))
    yardstick = FACTS.yardstick(config, tmp_path)
    assert yardstick["launcher"] == S.digest(["node"])
    assert yardstick["args"] == S.digest(["--run"])
    assert yardstick["full_args"] == S.digest([])
    assert yardstick["test_roots"] == S.digest(["."])
    assert yardstick["vitest"] == S.digest("5.1.2")
    assert yardstick["coverage_provider"] == S.digest("v8")
    assert yardstick["coverage_package"] == S.digest("5.1.2")
    import hashlib
    assert yardstick["package.json"] == hashlib.sha256(
        b'{"name": "x"}\n').hexdigest()
    assert len(yardstick) <= 32
    import re
    assert all(re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", key) for key in yardstick)


def test_yardstick_keeps_a_large_lockfile(tmp_path):
    """R13, R18 last row: a 300 000-byte lockfile stays in the yardstick,
    so a dependency change between runs is detected, not silent."""
    _good_project(tmp_path)
    (tmp_path / "package-lock.json").write_bytes(b"x" * 300_000)
    yardstick = FACTS.yardstick(_config(), tmp_path)
    import hashlib
    assert yardstick["package-lock.json"] == hashlib.sha256(
        b"x" * 300_000).hexdigest()
    (tmp_path / "package-lock.json").write_bytes(b"x" * 300_000 + b"y")
    grown = FACTS.yardstick(_config(), tmp_path)
    assert set(grown) == set(yardstick)
    assert grown["package-lock.json"] != yardstick["package-lock.json"]


def test_yardstick_keeps_empty_other_lockfiles_and_past_bound(
        tmp_path, monkeypatch):
    """R13: every existing lockfile yields a key — empty ones, pnpm/yarn,
    and one past the 1 MiB bound (hash of the bounded prefix)."""
    _good_project(tmp_path)
    (tmp_path / "pnpm-lock.yaml").write_text("")
    (tmp_path / "yarn.lock").write_text("yarn lockfile v1\n")
    monkeypatch.setattr(V, "_CONFIG_FILE_MAX_BYTES", 16)
    (tmp_path / "package-lock.json").write_bytes(b"z" * 300)
    yardstick = FACTS.yardstick(_config(), tmp_path)
    import hashlib
    assert yardstick["pnpm-lock.yaml"] == hashlib.sha256(b"").hexdigest()
    assert yardstick["yarn.lock"] == hashlib.sha256(
        b"yarn lockfile v1\n").hexdigest()
    assert yardstick["package-lock.json"] == hashlib.sha256(
        b"z" * 17).hexdigest()


# ----------------------------------------------------------------- reporter


def test_reporter_static_checks():
    """R6.8: the packaged reporter is small, stdlib-only, guarded, total."""
    source = (Path(V.__file__).parent / "resources" / "vitest"
              / S.REPORTER_COPY).read_text()
    assert source.count("\n") < 150
    assert "PTEST_VITEST_REPORT" in source
    assert "startsWith('/')" in source or 'startsWith("/")' in source
    assert "try" in source and "catch" in source
    assert "onTestRunEnd" in source and "moduleId" in source
    for line in source.splitlines():
        assert "from 'node:" in line or "from \"node:" in line or \
            ("from '" not in line and "from \"" not in line and "import(" not in line), \
            f"non-stdlib import: {line}"


def test_reporter_copied_into_the_session_matches_package(tmp_path):
    """The session copy is byte-identical to the packaged reporter."""
    _good_project(tmp_path)
    session_dir = _session_dir(tmp_path)
    controls = FACTS.controls(F.ControlRequest(
        _config(), _request(), tmp_path, session_dir, "speed"))
    assert controls is not None
    packaged = (Path(V.__file__).parent / "resources" / "vitest"
                / S.REPORTER_COPY).read_bytes()
    assert (session_dir / S.REPORTER_COPY).read_bytes() == packaged
    assert Path(controls.value.reporter_path or "").exists()


# ----------------------------------------------------------------- fixtures


def test_report_basic_matches_the_probe_record():
    """R20 row 20: the basic fixture carries the probe record's shape."""
    doc = json.loads((FIXTURES / "report-basic.json").read_text())
    assert set(doc) == {"version", "files"}
    assert doc["version"] == 1
    assert len(doc["files"]) >= 3
    first = doc["files"][0]
    assert set(first) >= {"moduleId", "state", "diagnostic", "tests"}
    assert set(first["diagnostic"]) >= {
        "environmentSetupDuration", "prepareDuration", "collectDuration",
        "setupDuration", "duration"}
    by_titles = [" > ".join(t["titles"]) for t in first["tests"]]
    assert "math > add > adds" in by_titles
    skipped = [t for t in first["tests"] if t["state"] == "skipped"]
    assert skipped and all(t["duration"] is None for t in skipped)
    assert all(first["moduleId"] not in " > ".join(t["titles"])
               for t in first["tests"])


def test_error_and_no_files_fixtures_give_no_test_data(tmp_path):
    """R20 row 7: the error and files-less documents are the R6.5 cases."""
    session_dir = _session_dir(tmp_path)
    for name in ("report-error.json", "report-no-files.json"):
        report = session_dir / f"times-{name}.json"
        report.write_text((FIXTURES / name).read_text())
        collected = _collect(root=tmp_path, report=report)
        assert collected.tests is None
        assert collected.problem == "no-test-data", name


def test_smoke_config_fixture_shape():
    """R20 row 6, D12: synthetic smoke shape, no refusal triggers inside."""
    text = (FIXTURES / "smoke-vitest.config.ts").read_text()
    assert "coverage" in text and "provider" in text and "'v8'" in text
    assert "thresholds" in text and "include" in text
    assert "process.env" in text
    for word in ("reporters", "outputFile", "projects", "workspace", "browser",
                 "defineWorkspace", "mergeConfig"):
        assert word not in text, word
