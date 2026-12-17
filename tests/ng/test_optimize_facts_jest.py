"""Jest facts of ``ptest optimize`` (spec J15-J21).

Oracles: the J15 capability column, the J16 generated-controls table, the J17
``--start`` refusal rows, the J18 reporter document over the appendix probe
record (Jest 29 and 30 shapes), the J19 istanbul reducer over both providers,
the J21 id-grammar and yardstick tables. Fixtures under
``tests/ng/fixtures/optimize_jest/`` carry the probe record's shape; the
reporter faces static checks only, so no Node install is needed.
"""
from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from ptest import archive
from ptest import contracts as C
from ptest import optimize as O
from ptest import optimize_coverage as cov
from ptest import optimize_facts as F
from ptest import optimize_facts_vitest as V
from ptest import optimize_ids as I
from ptest import optimize_session as S
from ptest.adapters import jest as jest_adapter

FIXTURES = Path(__file__).parent / "fixtures" / "optimize_jest"


# ------------------------------------------------------------------ configs


def _config(*, kind=C.RunnerKind.JEST, launcher=("node",), args=(),
            full_args=(), coverage_args=(), coverage_requested=False,
            test_roots=("tests",)) -> C.Config:
    return C.Config(
        runner=C.RunnerConfig(
            kind=kind, launcher=launcher, args=args, full_args=full_args,
            coverage_args=coverage_args,
            coverage_requested=coverage_requested,
            test_roots=test_roots, workers=1),
        setup=None,
        resources=C.ResourceConfig(),
        selection=C.SelectionPolicy(enabled=False, closed_inputs=False),
        project_id="ab" * 16,
        config_path=Path("/project/.ptest.toml"),
    )


def _request(mode=C.Mode.FULL, **kw) -> C.RunRequest:
    return C.RunRequest(mode=mode, **kw)


def _install_jest(root: Path, version: str = "30.5.2") -> None:
    manifest = root / "node_modules" / "jest" / "package.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"name": "jest", "version": version}))
    entry = root / "node_modules" / "jest" / "bin" / "jest.js"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("#!/usr/bin/env node\n")


def _good_project(root: Path, version: str = "30.5.2") -> None:
    _install_jest(root, version)


_IGNORING_CONFIG = (
    'module.exports = {testPathIgnorePatterns: '
    '["/node_modules/", "<rootDir>/tests_archive/"]};\n')


def _startable_project(root: Path, version: str = "30.5.2") -> None:
    """A project --start accepts: jest installed and the archive ignored."""
    _good_project(root, version)
    (root / "jest.config.js").write_text(_IGNORING_CONFIG)


def _session_dir(root: Path, name="s") -> Path:
    session_dir = root / name
    session_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(session_dir, 0o700)
    return session_dir


def _hide_archive(root: Path) -> None:
    hidden = root / archive.ARCHIVE_DIR
    hidden.mkdir(exist_ok=True)
    (hidden / "ARCHIVE.md").write_text("# Archived tests\n")


def _controls_request(root: Path, session_dir: Path | None, *,
                      phase: str | None = None,
                      mode=C.Mode.FULL, argv=(), coverage=False,
                      config: C.Config | None = None) -> F.ControlRequest:
    return F.ControlRequest(
        config=_config() if config is None else config,
        request=_request(mode, argv=argv, coverage=coverage),
        root=root, session_dir=session_dir, phase=phase)


def _plan_full() -> C.Plan:
    return C.Plan(mode=C.Mode.FULL, execution="full")


def _grant(slots: int = 4) -> C.Grant:
    return C.Grant(run_id="12" * 16, nonce="34" * 32, slots=slots,
                   memory_estimate_mb=None, reserved_memory_mb=None,
                   generation=0, domain_id="56" * 16)


def _attempt() -> C.AttemptIdentity:
    return C.AttemptIdentity(
        run_id="12" * 16, attempt_id="a001",
        resource_prefix="pt_checkout_run_a001_w000", worker_count=1)


def _prepare(config: C.Config, plan: C.Plan | None = None) -> C.PreparedRun:
    return jest_adapter.prepare(config, _plan_full() if plan is None else plan,
                                _grant(), _attempt())


def _installed_config(root: Path, **kw) -> C.Config:
    """A config rooted at ``root`` with a jest 30 install present."""
    _install_jest(root)
    return replace(_config(**kw), config_path=root / ".ptest.toml")


# ----------------------------------------------------------------- registry


def test_jest_entry_is_the_jest_facts():
    """J15: the closed registry resolves jest once T4 lands."""
    from ptest import optimize_facts_jest as J

    assert F.facts_for(C.RunnerKind.JEST) is J.FACTS
    assert J.FACTS.kind is C.RunnerKind.JEST


def test_supported_has_three_entries():
    """J15 / J26 row 12: the capability table has three entries."""
    assert F.SUPPORTED == (C.RunnerKind.PYTEST, C.RunnerKind.VITEST,
                           C.RunnerKind.JEST)


def test_other_kinds_still_have_no_facts():
    """J15: go, cargo, command and unknown resolve to no entry."""
    assert F.facts_for(C.RunnerKind.GO) is None
    assert F.facts_for(C.RunnerKind.CARGO) is None
    assert F.facts_for(C.RunnerKind.COMMAND) is None


def test_jest_capabilities_match_the_j15_column():
    from ptest import optimize_facts_jest as J

    assert J.FACTS.capabilities == F.Capabilities(
        times=True, lines=True, archive=True, deps=False,
        test_rows=False, advice=False, scoped_reference=True)
    assert J.FACTS.scope_caveat is True
    assert J.FACTS.start_notes == (
        "if tsconfig or eslint cover the whole project, exclude tests_archive/ "
        "there first (archived files keep broken relative imports)",)


def test_jest_ids_are_the_jest_rules():
    from ptest import optimize_facts_jest as J

    assert J.FACTS.ids is I.JEST_RULES


def test_jest_has_no_deps_and_no_scope_index():
    from ptest import optimize_facts_jest as J

    assert J.FACTS.read_deps(None, _config()) is None  # type: ignore[arg-type]
    assert J.FACTS.scope_index("anything") is None


# ------------------------------------------------------- J15 refusal text


@pytest.mark.parametrize("kind", ["go", "cargo", "command"])
def test_j15_other_runners_get_the_new_refusal_text(kind):
    """J15 / J26 row 12: go, cargo, command get the three-runner line."""
    outcome = O.refuse("not-pytest", detail=kind)
    assert outcome.exit_code == 2
    assert outcome.next.action is O.K.FIX_COMMAND
    assert outcome.next.reason == (
        f"optimize supports pytest, vitest and jest (this project runs {kind})")


def test_j15_refusals_table_holds_the_new_text():
    action, reason = O._REFUSALS["not-pytest"]
    assert action is O.K.FIX_COMMAND
    assert reason == ("optimize supports pytest, vitest and jest "
                      "(this project runs <kind>)")


@pytest.mark.parametrize("code, reason", [
    ("jest-not-installed", "optimize: jest is not installed yet (any ptest run here installs it)"),
    ("jest-archive-not-ignored",
     "optimize: add <rootDir>/tests_archive/ to jest testPathIgnorePatterns first"),
    ("jest-version", "optimize: the installed jest version cannot be read"),
    ("jest-old", "optimize: jest 29 or later is needed"),
    ("jest-projects", "optimize: jest projects are not supported"),
    ("jest-reporters", "optimize: this jest config sets reporters, or cannot be read"),
    ("jest-runner-flags", "optimize: remove reporter/coverage/config/selection flags from runner args"),
])
def test_jest_refusal_codes_are_tell_user(code, reason):
    action, line = O._REFUSALS[code]
    assert action is O.K.TELL_USER
    assert line == reason


# ------------------------------------------------------------ start refusal


def _refusal(root: Path, config: C.Config | None = None) -> str | None:
    from ptest import optimize_facts_jest as J

    return J.FACTS.start_refusal(_config() if config is None else config, root)


def test_start_refusal_unreadable_jest_version(tmp_path):
    """J17 row 1: a directory manifest or a bad version refuses. With no
    node_modules/jest at all (a fresh worktree; the 0.11 vitest smoke found
    the same case) the refusal says jest is not installed yet."""
    assert _refusal(tmp_path) == "jest-not-installed"
    (tmp_path / "node_modules" / "jest").mkdir(parents=True)
    assert _refusal(tmp_path) == "jest-version"
    _install_jest(tmp_path, "not-a-version")
    assert _refusal(tmp_path) == "jest-version"


def test_start_refusal_old_major(tmp_path):
    """J17.1: jest below 29 refuses."""
    _install_jest(tmp_path, "28.9.3")
    assert _refusal(tmp_path) == "jest-old"


@pytest.mark.parametrize("flag", [
    "--projects", "--selectProjects", "--ignoreProjects",
    "--projects=a", "--selectProjects=a,b", "--ignoreProjects=a"])
@pytest.mark.parametrize("field", ["args", "full_args"])
def test_start_refusal_projects_flags(tmp_path, flag, field):
    """J17 row 3a: project flags in args or full_args refuse."""
    _good_project(tmp_path)
    config = _config(**{field: (flag,)})  # type: ignore[arg-type]
    assert _refusal(tmp_path, config) == "jest-projects"


def test_start_refusal_unreadable_config(tmp_path):
    """J17 row 4a: a config ptest cannot read refuses as reporters."""
    _good_project(tmp_path)
    (tmp_path / "jest.config.js").symlink_to("nowhere-missing")
    assert _refusal(tmp_path) == "jest-reporters"


def test_start_refusal_two_config_sources(tmp_path):
    """J17 row 4b: more than one config source refuses as reporters."""
    _good_project(tmp_path)
    (tmp_path / "jest.config.js").write_text("module.exports = {};\n")
    (tmp_path / "package.json").write_text(json.dumps({"jest": {}}))
    assert _refusal(tmp_path) == "jest-reporters"


def test_start_refusal_config_names_projects(tmp_path):
    """J17 row 5: a config source naming projects refuses as projects."""
    _good_project(tmp_path)
    (tmp_path / "jest.config.js").write_text(
        "module.exports = {projects: ['a', 'b']};\n")
    assert _refusal(tmp_path) == "jest-projects"


def test_start_refusal_config_names_reporters(tmp_path):
    """J17 row 6: a config source naming reporters refuses as reporters."""
    _good_project(tmp_path)
    (tmp_path / "jest.config.js").write_text(
        "module.exports = {reporters: ['default']};\n")
    assert _refusal(tmp_path) == "jest-reporters"


J17_ROW3_FLAGS = [
    "--reporters", "--reporters=default", "--json", "--outputFile",
    "--outputFile=x", "--coverage", "--coverage=false",
    "--coverageDirectory=x", "--collectCoverage",
    "--collectCoverageFrom=src/**", "--config", "--config=x", "-c",
    "-c=x", "--rootDir", "--rootDir=x", "--roots", "--roots=x",
    "--filter", "--filter=x", "--shard", "--shard=1/2", "--bail", "-b",
    "-b1", "--testPathIgnorePatterns", "--testPathIgnorePatterns=x",
    "--testNamePattern", "--testNamePattern=x", "-t", "-tx",
    "--changedSince", "--changedSince=abc", "--onlyChanged", "-o",
    "--lastCommit", "--onlyFailures", "-f",
]


@pytest.mark.parametrize("flag", J17_ROW3_FLAGS)
@pytest.mark.parametrize("field", ["args", "full_args"])
def test_start_refusal_runner_flags(tmp_path, flag, field):
    """J17 row 7: reporter/coverage/config/selection flags refuse."""
    _good_project(tmp_path)
    config = _config(**{field: (flag,)})  # type: ignore[arg-type]
    assert _refusal(tmp_path, config) == "jest-runner-flags"


def test_start_refusal_ignores_coverage_args(tmp_path):
    """J17: coverage_args legitimately holds --coverage; never refused."""
    _startable_project(tmp_path)
    config = _config(coverage_args=("--coverage",))
    assert _refusal(tmp_path, config) is None


def test_start_refusal_dot_test_roots_start(tmp_path):
    """J17.2: test_roots = ['.'] is never refused."""
    _startable_project(tmp_path)
    config = _config(test_roots=(".",))
    assert _refusal(tmp_path, config) is None


def test_start_refusal_clean_project_starts(tmp_path):
    _startable_project(tmp_path)
    assert _refusal(tmp_path) is None
    _startable_project(tmp_path, version="29.7.0")
    assert _refusal(tmp_path) is None


@pytest.mark.parametrize("config_text", [
    None,                                            # no config source at all
    "module.exports = {};\n",                        # a config that ignores nothing
    'module.exports = {testPathIgnorePatterns: ["/node_modules/"]};\n',
])
def test_start_refusal_archive_not_ignored(tmp_path, config_text):
    """Smoke finding (with-jest, 0.12): the yardstick holds the jest config
    bytes from --start, so adding the archive ignore after --start made the
    session not comparable. --start now needs the ignore already in place."""
    _good_project(tmp_path)
    if config_text is not None:
        (tmp_path / "jest.config.js").write_text(config_text)
    assert _refusal(tmp_path) == "jest-archive-not-ignored"


# --------------------------------------------------------------- J16 controls


def _controls(root: Path, session_dir: Path | None, **kw) -> F.Controls | None:
    from ptest import optimize_facts_jest as J

    return J.FACTS.controls(_controls_request(root, session_dir, **kw))


def test_controls_without_session_need_the_archive(tmp_path):
    """J16 row 1: outside a session only the archive hide is possible."""
    assert _controls(tmp_path, None) is None
    _hide_archive(tmp_path)
    controls = _controls(tmp_path, None)
    assert controls is not None
    assert controls.var is jest_adapter.GENERATED
    assert controls.value == jest_adapter.GeneratedControls(hide_archive=True)
    assert controls.report is None
    assert controls.raw is None
    assert controls.measuring is False


def test_controls_setup_only_shadow_and_probe_get_nothing(tmp_path):
    """Setup-only, shadow and probe runs never carry generated tokens."""
    from ptest import optimize_facts_jest as J

    session_dir = _session_dir(tmp_path)
    _hide_archive(tmp_path)
    base = _controls_request(tmp_path, session_dir, phase="before")
    assert J.FACTS.controls(replace(
        base, request=replace(base.request, setup_only=True))) is None
    assert J.FACTS.controls(replace(
        base, request=replace(base.request, shadow=True))) is None
    assert J.FACTS.controls(replace(
        base, request=replace(base.request, mode=C.Mode.PROBE))) is None


def test_controls_session_carries_reporter_pair(tmp_path):
    """J16 row 2: a session run carries the reporter copy and report path."""
    session_dir = _session_dir(tmp_path)
    controls = _controls(tmp_path, session_dir, phase="prune",
                         mode=C.Mode.SCOPED)
    assert controls is not None
    assert controls.var is jest_adapter.GENERATED
    value = controls.value
    assert isinstance(value, jest_adapter.GeneratedControls)
    assert value.session_dir == str(session_dir)
    assert value.hide_archive is False
    assert value.reporter_path == str(session_dir / S.JEST_REPORTER_COPY)
    assert value.coverage_dir is None
    assert controls.report is not None
    assert controls.report.parent == session_dir
    assert controls.report.name.startswith("times-")
    assert controls.raw is None
    assert controls.measuring is False
    assert (session_dir / S.JEST_REPORTER_COPY).exists()


def test_controls_session_hides_the_archive(tmp_path):
    """J16 row 1, in a session: hide_archive follows the archive predicate."""
    session_dir = _session_dir(tmp_path)
    _hide_archive(tmp_path)
    controls = _controls(tmp_path, session_dir, phase="before")
    assert controls is not None
    assert controls.value.hide_archive is True


def test_controls_measuring_run_carries_coverage_dir(tmp_path):
    """J16 row 3: before/after full runs with --cov measure into jcov-."""
    session_dir = _session_dir(tmp_path)
    config = _config()
    request = F.ControlRequest(
        config=config,
        request=_request(C.Mode.FULL, argv=(), coverage=True),
        root=tmp_path, session_dir=session_dir, phase="before")
    from ptest import optimize_facts_jest as J

    controls = J.FACTS.controls(request)
    assert controls is not None
    assert controls.measuring is True
    assert controls.raw is not None
    assert controls.raw.parent == session_dir
    assert controls.raw.name.startswith("jcov-")
    assert controls.raw.is_dir()
    assert (controls.value.coverage_dir) == str(controls.raw)


def test_controls_coverage_needs_full_before_after_and_no_argv(tmp_path):
    """J16 row 3 conditions: scoped, prune-phase, argv or no --cov: no dir."""
    session_dir = _session_dir(tmp_path)
    assert _controls(tmp_path, session_dir, phase="before",
                      mode=C.Mode.SCOPED, coverage=True).measuring is False
    assert _controls(tmp_path, session_dir, phase="prune",
                      coverage=True).measuring is False
    assert _controls(tmp_path, session_dir, phase="after", argv=("x",),
                      coverage=True).measuring is False
    assert _controls(tmp_path, session_dir, phase="after",
                      coverage=False).measuring is False


def test_controls_reporter_lost_while_measuring(tmp_path, monkeypatch):
    """J16: a measuring run that lost its reporter records the gap."""
    import ptest.optimize_facts_jest as J

    session_dir = _session_dir(tmp_path)
    monkeypatch.setattr(J, "_packaged_reporter_bytes",
                        lambda: (_ for _ in ()).throw(ValueError("gone")))
    controls = _controls(tmp_path, session_dir, phase="before", coverage=True)
    assert controls is not None
    assert controls.measuring is True
    assert controls.report is None
    assert controls.value == jest_adapter.GeneratedControls(
        hide_archive=False)


def test_controls_reporter_lost_without_measuring_hides_only(tmp_path, monkeypatch):
    """A lost reporter copy outside a measuring run still hides the archive."""
    import ptest.optimize_facts_jest as J

    session_dir = _session_dir(tmp_path)
    _hide_archive(tmp_path)
    monkeypatch.setattr(J, "_packaged_reporter_bytes",
                        lambda: (_ for _ in ()).throw(ValueError("gone")))
    controls = _controls(tmp_path, session_dir, phase="prune",
                         mode=C.Mode.SCOPED)
    assert controls is not None
    assert controls.measuring is False
    assert controls.report is None
    assert controls.value == jest_adapter.GeneratedControls(hide_archive=True)


def test_measuring_run_replaces_coverage_args(tmp_path):
    """J16.2: the four generated tokens replace coverage_args (not appended)."""
    session_dir = _session_dir(tmp_path)
    controls = _controls(tmp_path, session_dir, phase="before", coverage=True)
    assert controls is not None and controls.measuring is True
    config = _installed_config(
        tmp_path,
        coverage_args=("--coverage", "--collectCoverageFrom=src/**"),
        coverage_requested=True)
    token = jest_adapter.GENERATED.set(controls.value)
    try:
        prepared = _prepare(config)
    finally:
        jest_adapter.GENERATED.reset(token)
    assert "--coverage" in prepared.argv
    assert "--coverageReporters=json" in prepared.argv
    assert (f"--coverageDirectory={controls.raw}") in prepared.argv
    assert "--coverageThreshold={}" in prepared.argv
    assert "--collectCoverageFrom=src/**" not in prepared.argv


def test_prepare_refuses_bad_generated_paths(tmp_path):
    """J16 / R4.1: path validation refuses what the vitest row refuses."""
    session_dir = _session_dir(tmp_path)
    good_reporter = str(session_dir / S.JEST_REPORTER_COPY)
    good_report = str(session_dir / "times-abc.json")
    bad_values = [
        # relative reporter path
        jest_adapter.GeneratedControls(
            session_dir=str(session_dir), reporter_path="relative.cjs",
            report_path=good_report),
        # reporter without report
        jest_adapter.GeneratedControls(
            session_dir=str(session_dir), reporter_path=good_reporter),
        # coverage without report
        jest_adapter.GeneratedControls(
            session_dir=str(session_dir),
            coverage_dir=str(session_dir / "jcov-abc")),
        # path outside the session
        jest_adapter.GeneratedControls(
            session_dir=str(session_dir), reporter_path="/elsewhere/r.cjs",
            report_path="/elsewhere/t.json"),
        # paths without a session directory
        jest_adapter.GeneratedControls(
            reporter_path=good_reporter, report_path=good_report),
    ]
    config = _installed_config(tmp_path)
    for value in bad_values:
        token = jest_adapter.GENERATED.set(value)
        try:
            with pytest.raises(C.Problem):
                _prepare(config)
        finally:
            jest_adapter.GENERATED.reset(token)


def test_prepare_accepts_facts_controls(tmp_path):
    """J16: the controls _controls builds pass adapter validation."""
    session_dir = _session_dir(tmp_path)
    controls = _controls(tmp_path, session_dir, phase="before", coverage=True)
    assert controls is not None
    token = jest_adapter.GENERATED.set(controls.value)
    try:
        prepared = _prepare(_installed_config(tmp_path))
    finally:
        jest_adapter.GENERATED.reset(token)
    assert prepared.argv[1] == "node_modules/jest/bin/jest.js"


# ---------------------------------------------------------------- J18 collect


def _write_doc(root: Path, name: str, doc: object) -> Path:
    path = root / name
    path.write_bytes(json.dumps(doc).encode("utf-8"))
    return path


def _fixture_doc(name: str, root: Path) -> dict:
    text = (FIXTURES / name).read_text(encoding="utf-8")
    return json.loads(text.replace("<root>", str(root)))


def _passed_result():
    from types import SimpleNamespace

    return SimpleNamespace(status=C.Status.PASSED, exit_code=0)


def _collect(root: Path, report: Path | None,
             *, measuring: bool = True) -> F.Collected:
    from ptest import optimize_facts_jest as J

    output = F.RunOutput(config=_config(), request=_request(),
                         result=_passed_result(), root=root)
    controls = F.Controls(var=None, value=None,
                          report=report if report is not None else None,
                          raw=None, measuring=measuring)
    return J.FACTS.collect(controls, output)


def test_collect_jest30_ids_times_and_overhead(tmp_path):
    """J18: the appendix document yields ids, pending/todo as 0, 30 overhead."""
    _write_doc(tmp_path, "times.json", _fixture_doc("report-jest30.json", tmp_path))
    collected = _collect(tmp_path, tmp_path / "times.json")
    assert collected.problem is None
    assert collected.tests is not None
    by_id = {t.test_id: t for t in collected.tests}
    base = "src/math.test.js"
    assert by_id[f"{base} > math > add > adds"].call_s == 0.0
    assert by_id[f"{base} > math > add > adds 1"].call_s == pytest.approx(0.001)
    assert by_id[f"{base} > math > add > adds 2"].call_s == 0.0
    assert by_id[f"{base} > math > add > is slow"].call_s == pytest.approx(0.121)
    assert by_id[f"{base} > math > skipped one"].call_s == 0.0
    assert by_id[f"{base} > math > todo one"].call_s == 0.0
    assert by_id[f"{base} > top level"].call_s == pytest.approx(0.001)
    assert collected.failed == ()
    overhead = {f.file: f for f in collected.files}
    assert set(overhead) == {base}
    # wall = end - envStart (30 reports the environment load before start)
    assert overhead[base].overhead_s == pytest.approx((147 - 123) / 1000)
    assert overhead[base].tests_s == pytest.approx(0.123)


def test_collect_jest29_shape_without_env_start(tmp_path):
    """J18: the 29 perfStats shape (envStart null) still yields an overhead."""
    _write_doc(tmp_path, "times.json", _fixture_doc("report-jest29.json", tmp_path))
    collected = _collect(tmp_path, tmp_path / "times.json")
    assert collected.problem is None
    assert collected.tests is not None
    assert len(collected.tests) == 7
    by_id = {t.test_id: t for t in collected.tests}
    assert by_id["src/math.test.js > math > add > adds 1"].call_s == pytest.approx(0.001)
    overhead = {f.file: f for f in collected.files}
    # wall = end - start; the suite is otherwise identical to the 30 fixture
    assert overhead["src/math.test.js"].overhead_s == pytest.approx(
        (144 - 121 - 1 - 1) / 1000)


def test_collect_failed_test_is_failed(tmp_path):
    """J18.4: a failed status marks the id failed."""
    root = str(tmp_path)
    doc = {
        "version": 1, "failedTests": 1, "failedFiles": 0,
        "files": [{
            "path": f"{root}/src/a.test.js", "failed": True,
            "start": 1000, "end": 1200, "runtime": 200, "envStart": None,
            "tests": [
                {"titles": ["suite", "ok"], "status": "passed", "duration": 10},
                {"titles": ["suite", "bad"], "status": "failed", "duration": 5},
            ]}],
    }
    _write_doc(tmp_path, "times.json", doc)
    collected = _collect(tmp_path, tmp_path / "times.json")
    assert collected.problem is None
    assert collected.failed == ("src/a.test.js > suite > bad",)


def test_collect_suite_failed_to_load_yields_bare_file_id(tmp_path):
    """J18.4: a file failed with no failed test fails as its bare id."""
    _write_doc(tmp_path, "times.json",
               _fixture_doc("report-suite-failed.json", tmp_path))
    collected = _collect(tmp_path, tmp_path / "times.json")
    assert collected.problem is None
    assert collected.tests == ()
    assert collected.failed == ("src/broken.test.js",)
    overhead = {f.file: f for f in collected.files}
    assert overhead["src/broken.test.js"].overhead_s == 0.0


def test_collect_error_document_is_no_test_data(tmp_path):
    """J18 / R6.5: an error document collects as no-test-data."""
    _write_doc(tmp_path, "times.json",
               _fixture_doc("report-error.json", tmp_path))
    collected = _collect(tmp_path, tmp_path / "times.json")
    assert collected.tests is None
    assert collected.problem == "no-test-data"


@pytest.mark.parametrize("payload", [
    b"{not json",
    b"[1, 2]",
    json.dumps({"version": 1}).encode(),
    json.dumps({"version": 1, "files": {}}).encode(),
])
def test_collect_malformed_documents_are_no_test_data(tmp_path, payload):
    """J18 / R6.5: malformed documents collect as no-test-data, never raise."""
    report = tmp_path / "times.json"
    report.write_bytes(payload)
    collected = _collect(tmp_path, report)
    assert collected.tests is None
    assert collected.problem == "no-test-data"


def test_collect_missing_report_is_no_test_data_when_measuring(tmp_path):
    collected = _collect(tmp_path, tmp_path / "times-missing.json",
                         measuring=True)
    assert collected.tests is None
    assert collected.problem == "no-test-data"


def test_collect_no_report_without_measuring_is_quiet(tmp_path):
    collected = _collect(tmp_path, None, measuring=False)
    assert collected.tests is None
    assert collected.problem is None


def test_collect_drops_outside_root_archive_and_node_modules(tmp_path):
    """J18 / R6.3: entries outside the root, archive and node_modules drop."""
    root = str(tmp_path)
    doc = {
        "version": 1, "failedTests": 0, "failedFiles": 0,
        "files": [
            {"path": f"{root}/src/ok.test.js", "failed": False,
             "start": 1000, "end": 1100, "runtime": 100, "envStart": None,
             "tests": [{"titles": ["t"], "status": "passed", "duration": 5}]},
            {"path": f"{root}/tests_archive/src/old.test.js", "failed": False,
             "start": 1000, "end": 1100, "runtime": 100, "envStart": None,
             "tests": [{"titles": ["t"], "status": "passed", "duration": 5}]},
            {"path": f"{root}/node_modules/pkg/x.test.js", "failed": False,
             "start": 1000, "end": 1100, "runtime": 100, "envStart": None,
             "tests": [{"titles": ["t"], "status": "passed", "duration": 5}]},
            {"path": "/elsewhere/out.test.js", "failed": False,
             "start": 1000, "end": 1100, "runtime": 100, "envStart": None,
             "tests": [{"titles": ["t"], "status": "passed", "duration": 5}]},
            {"path": f"{root}/../evil.test.js", "failed": False,
             "start": 1000, "end": 1100, "runtime": 100, "envStart": None,
             "tests": [{"titles": ["t"], "status": "passed", "duration": 5}]},
        ],
    }
    _write_doc(tmp_path, "times.json", doc)
    collected = _collect(tmp_path, tmp_path / "times.json")
    assert collected.problem is None
    assert collected.tests is not None
    assert [t.test_id for t in collected.tests] == ["src/ok.test.js > t"]


def test_collect_skipped_and_disabled_statuses_count_zero(tmp_path):
    """J18.4: pending/todo/skipped/disabled and null durations are never targets."""
    root = str(tmp_path)
    doc = {
        "version": 1, "failedTests": 0, "failedFiles": 0,
        "files": [{
            "path": f"{root}/src/s.test.js", "failed": False,
            "start": 1000, "end": 1100, "runtime": 100, "envStart": None,
            "tests": [
                {"titles": ["a"], "status": "pending", "duration": None},
                {"titles": ["b"], "status": "todo", "duration": None},
                {"titles": ["c"], "status": "skipped", "duration": 3},
                {"titles": ["d"], "status": "disabled", "duration": 3},
                {"titles": ["e"], "status": "passed", "duration": None},
            ]}],
    }
    _write_doc(tmp_path, "times.json", doc)
    collected = _collect(tmp_path, tmp_path / "times.json")
    assert collected.problem is None
    assert collected.tests is not None
    assert {t.test_id: t.call_s for t in collected.tests} == {
        "src/s.test.js > a": 0.0, "src/s.test.js > b": 0.0,
        "src/s.test.js > c": 0.0, "src/s.test.js > d": 0.0,
        "src/s.test.js > e": 0.0}


def test_collect_hostile_status_drops_the_entry_not_the_report(tmp_path):
    """J24: a non-string status drops one entry; the report still collects."""
    root = str(tmp_path)
    doc = {
        "version": 1, "failedTests": 0, "failedFiles": 0,
        "files": [{
            "path": f"{root}/src/s.test.js", "failed": False,
            "start": 1000, "end": 1100, "runtime": 100, "envStart": None,
            "tests": [
                {"titles": ["good"], "status": "passed", "duration": 5},
                {"titles": ["evil"], "status": ["failed"], "duration": 5},
                {"titles": ["odd"], "status": "passed", "duration": "5"},
            ]}],
    }
    _write_doc(tmp_path, "times.json", doc)
    collected = _collect(tmp_path, tmp_path / "times.json")
    assert collected.problem is None
    assert collected.tests is not None
    assert [t.test_id for t in collected.tests] == ["src/s.test.js > good"]
    assert collected.failed == ()


def test_collect_too_many_ids_is_no_test_data(tmp_path, monkeypatch):
    """J18: more than 200 000 ids collects as no-test-data."""
    import ptest.optimize_facts_jest as J

    monkeypatch.setattr(J, "_MAX_IDS", 1)
    _write_doc(tmp_path, "times.json", _fixture_doc("report-jest30.json", tmp_path))
    collected = _collect(tmp_path, tmp_path / "times.json")
    assert collected.tests is None
    assert collected.problem == "no-test-data"


# -------------------------------------------------------- reporter resource


def _reporter_text() -> str:
    return (Path(__file__).resolve().parent.parent.parent
            / "src" / "ptest" / "resources" / "jest"
            / "ptest-jest-reporter.cjs").read_text(encoding="utf-8")


def test_reporter_is_small_commonjs_using_only_node_fs():
    """J18.1: at most 80 lines, CommonJS, only node:fs, one hook."""
    text = _reporter_text()
    assert len(text.splitlines()) <= 80
    assert "require('node:fs')" in text or 'require("node:fs")' in text
    assert "import " not in text
    assert "onRunComplete" in text
    assert "onTestResult" not in text
    assert "onTestFileResult" not in text


def test_reporter_writes_only_to_an_absolute_report_path():
    """J18.1 / J24: only the absolute PTEST_JEST_REPORT is ever written."""
    text = _reporter_text()
    assert "PTEST_JEST_REPORT" in text
    assert "startsWith('/')" in text or 'startsWith("/")' in text


def test_reporter_never_throws_and_reports_errors_as_documents():
    """J18.1: errors become {"error": "<text>"} documents, never a throw."""
    text = _reporter_text()
    assert "try" in text and "catch" in text
    assert '{"error"' in text or "{ error" in text or '"error"' in text
    assert len(re.findall(r"require\(", text)) == 1


def test_session_helpers_sweep_jcov_directories(tmp_path):
    """D9: the --start sweep and finish remove jcov- dirs, keep foreign ones."""
    session_dir = _session_dir(tmp_path)
    jcov = S.new_jest_coverage_dir(session_dir)
    assert jcov.parent == session_dir
    assert stat.S_IMODE(os.stat(jcov).st_mode) == 0o700
    (jcov / "coverage-final.json").write_bytes(b"{}")
    foreign = session_dir / "jcov-nothex"
    foreign.mkdir()
    S.sweep_raw_reports(session_dir)
    assert not jcov.exists()
    assert foreign.exists()
    jcov2 = S.new_jest_coverage_dir(session_dir)
    S.remove_coverage_dir(session_dir, jcov2)
    assert not jcov2.exists()
    S.remove_coverage_dir(session_dir, foreign)
    assert foreign.exists()


# ------------------------------------------------------------------ J19 lines


def _coverage_doc(name: str, root: Path) -> bytes:
    text = (FIXTURES / name).read_text(encoding="utf-8")
    return text.replace("<root>", str(root)).encode("utf-8")


def test_both_providers_reduce_to_the_same_lines(tmp_path):
    """J19: the babel and v8 coverage shapes reduce to the same lines."""
    from ptest import optimize_facts_jest as J

    babel = J.FACTS.reduce_lines(
        _coverage_doc("coverage-final-babel.json", tmp_path), tmp_path,
        _config())
    v8 = J.FACTS.reduce_lines(
        _coverage_doc("coverage-final-v8.json", tmp_path), tmp_path, _config())
    assert babel == v8
    assert babel == {"src/math.js": ((1, 2), (4, 5))}


def test_reduce_lines_leaves_out_tests_archive_and_outside(tmp_path):
    """J19.2 / R7.2: test files, archive, node_modules and outside are out."""
    from ptest import optimize_facts_jest as J

    lines = J.FACTS.reduce_lines(
        _coverage_doc("coverage-final-babel.json", tmp_path), tmp_path,
        _config())
    assert set(lines) == {"src/math.js"}
    assert "src/math.js" in lines


def test_reduce_lines_rejects_non_bytes_like_vitest(tmp_path):
    """J19.2: a non-bytes document keeps the vitest message."""
    from ptest import optimize_facts_jest as J

    with pytest.raises(cov.CoverageDataError) as jest_error:
        J.FACTS.reduce_lines("not-bytes", tmp_path, _config())  # type: ignore[arg-type]
    with pytest.raises(cov.CoverageDataError) as vitest_error:
        V.FACTS.reduce_lines("not-bytes", tmp_path, _config())  # type: ignore[arg-type]
    assert str(jest_error.value) == str(vitest_error.value)


@pytest.mark.parametrize("raw", [b"{not json", b"[]"])
def test_reduce_lines_rejects_bad_documents_like_vitest(tmp_path, raw):
    """J19.2: every CoverageDataError message matches the vitest text."""
    from ptest import optimize_facts_jest as J

    with pytest.raises(cov.CoverageDataError) as jest_error:
        J.FACTS.reduce_lines(raw, tmp_path, _config())
    with pytest.raises(cov.CoverageDataError) as vitest_error:
        V.FACTS.reduce_lines(raw, tmp_path, _config())
    assert str(jest_error.value) == str(vitest_error.value)


def test_reduce_lines_rejects_oversize_documents_like_vitest(tmp_path):
    """J19.2: the 64 MiB bound keeps the vitest message."""
    from ptest import optimize_facts_jest as J

    raw = b"x" * (64 * 1024 * 1024 + 1)
    with pytest.raises(cov.CoverageDataError) as jest_error:
        J.FACTS.reduce_lines(raw, tmp_path, _config())
    with pytest.raises(cov.CoverageDataError) as vitest_error:
        V.FACTS.reduce_lines(raw, tmp_path, _config())
    assert str(jest_error.value) == str(vitest_error.value)


@pytest.mark.parametrize("make", [
    lambda root: {f"{root}/src/a.js": []},
    lambda root: {f"{root}/src/a.js": {"s": {"0": True},
                                       "statementMap": {"0": {"start": {"line": 1}}}}},
    lambda root: {f"{root}/src/a.js": {"s": {"0": 1},
                                       "statementMap": {"0": {"start": {"line": 0}}}}},
    lambda root: {f"{root}/src/a.js": {"s": {"0": 1},
                                       "statementMap": {"0": {"start": {}}}}},
])
def test_reduce_lines_malformed_entries_match_vitest(tmp_path, make):
    """J19.2: malformed per-file entries keep the vitest messages."""
    from ptest import optimize_facts_jest as J

    raw = json.dumps(make(str(tmp_path))).encode()
    with pytest.raises(cov.CoverageDataError) as jest_error:
        J.FACTS.reduce_lines(raw, tmp_path, _config())
    with pytest.raises(cov.CoverageDataError) as vitest_error:
        V.FACTS.reduce_lines(raw, tmp_path, _config())
    assert str(jest_error.value) == str(vitest_error.value)


def test_istanbul_module_has_no_adapter_import():
    """J19.2: the shared reducer imports no adapter, at any nesting level."""
    import ast
    import pathlib

    base = pathlib.Path(__file__).resolve().parent.parent.parent / "src" / "ptest"
    tree = ast.parse((base / "optimize_istanbul.py").read_text())
    offenders = [node.lineno for node in ast.walk(tree)
                 if isinstance(node, (ast.Import, ast.ImportFrom))
                 and "adapter" in ast.dump(node)]
    assert offenders == []


# ------------------------------------------------- J21 ids and yardstick


@pytest.mark.parametrize("test_id", [
    "src/a.test.js",
    "src/nested/b.spec.ts",
    "src/c.test.tsx",
    "__tests__/d.test.mjs",
    "a/b/c.test.cts",
])
def test_jest_row_ids_are_whole_files(test_id):
    """J21.1: rows are whole files matching the name pattern."""
    assert I.JEST_RULES.row_id_problem(test_id) is None
    assert I.JEST_RULES.valid_ref_id(test_id) is True
    assert I.JEST_RULES.file_of(test_id) == test_id


@pytest.mark.parametrize("test_id", [
    "",
    "x" * 1025,
    "tests_archive/a.test.js",
    "tests_archive",
    "node_modules/a.test.js",  # R18 row 1: refused for jest as for vitest
    "node_modules/pkg/a.test.js",
    "src/a.js",  # not a test file, R18
    "src/__tests__/helper.js",  # J21.1: __tests__/-only files are no rows
    "__tests__/helper.ts",
    "/src/a.test.js",  # absolute
    "src//a.test.js",  # empty segment
    "src/./a.test.js",
    "src/../a.test.js",
    "src/te st.test.js",  # whitespace in a segment
    "src/te:st.test.js",
    "src/te[st.test.js",
])
def test_jest_hostile_ids_are_refused(test_id):
    """J21 / R18 rows with runner=jest: hostile ids are data, never rows."""
    assert I.JEST_RULES.row_id_problem(test_id) == "row id is not a safe test id"
    assert I.JEST_RULES.valid_ref_id(test_id) is False


def test_jest_test_ids_fold_whitespace_and_cut():
    """J18.3: jest_test_id folds whitespace and cuts at 1024, like vitest."""
    assert (I.jest_test_id("src/a.test.js", ["math", "is   slow"])
            == "src/a.test.js > math > is slow")
    long_id = I.jest_test_id("src/a.test.js", ["t" * 2000])
    assert len(long_id) == I.ID_MAX_CHARS


def test_yardstick_keys_cover_launcher_args_and_root_files(tmp_path):
    """J21.2: launcher, args, full_args, coverage_args, test_roots, digests."""
    from ptest import optimize_facts_jest as J

    _good_project(tmp_path)
    (tmp_path / ".ptest.toml").write_bytes(b"version = 1\n")
    (tmp_path / "package.json").write_bytes(b'{"name": "x"}')
    (tmp_path / "jest.config.js").write_bytes(b"module.exports = {};\n")
    parts = J.FACTS.yardstick(_config(), tmp_path)
    assert parts["launcher"] == S.digest(["node"])
    assert parts["args"] == S.digest([])
    assert parts["full_args"] == S.digest([])
    assert parts["coverage_args"] == S.digest([])
    assert parts["test_roots"] == S.digest(["tests"])
    import hashlib

    assert parts[".ptest.toml"] == hashlib.sha256(b"version = 1\n").hexdigest()
    assert parts["jest"] == S.digest("30.5.2")
    assert len(parts) <= 32


def test_yardstick_worst_case_stays_within_the_session_limit(tmp_path):
    """J21.2: every root file present still fits the 32-key session limit."""
    from ptest import optimize_facts_jest as J

    _good_project(tmp_path)
    for name in (".ptest.toml", "package.json", "package-lock.json",
                 "pnpm-lock.yaml", "yarn.lock",
                 "jest.config.js", "jest.config.ts", "jest.config.mjs",
                 "jest.config.cjs", "jest.config.mts", "jest.config.cts",
                 "jest.config.json", "babel.config.js", "babel.config.cjs",
                 "babel.config.mjs", "babel.config.cts", "babel.config.json",
                 ".babelrc", ".babelrc.json", ".babelrc.js", ".babelrc.cjs",
                 ".babelrc.mjs"):
        (tmp_path / name).write_bytes(b"x")
    parts = J.FACTS.yardstick(_config(), tmp_path)
    assert len(parts) == 28
    assert len(parts) <= 32


def test_yardstick_missing_files_yield_no_key(tmp_path):
    """J21.2: a missing or unreadable root file yields no yardstick key."""
    from ptest import optimize_facts_jest as J

    _good_project(tmp_path)
    parts = J.FACTS.yardstick(_config(), tmp_path)
    assert ".ptest.toml" not in parts
    assert "jest.config.js" not in parts
    assert parts["jest"] == S.digest("30.5.2")


def test_times_round_trip_and_ready_and_discard(tmp_path):
    """T4 owns the vitest session helpers by delegation (same semantics)."""
    from ptest import optimize_facts_jest as J

    _write_doc(tmp_path, "times.json", _fixture_doc("report-jest30.json", tmp_path))
    jcov = tmp_path / ("jcov-" + "cd" * 16)
    jcov.mkdir()
    (jcov / "coverage-final.json").write_bytes(
        _coverage_doc("coverage-final-babel.json", tmp_path))
    jcov_collected = _collect(tmp_path, tmp_path / "times.json")
    assert jcov_collected.tests is not None
    result = _passed_result()
    assert J.FACTS.ready(result, jcov_collected) is False
    raw_controls = F.Controls(var=None, value=None,
                              report=tmp_path / "times.json", raw=jcov,
                              measuring=True)
    measured = J.FACTS.collect(raw_controls, F.RunOutput(
        config=_config(), request=_request(), result=_passed_result(),
        root=tmp_path))
    assert measured.tests is not None
    assert measured.raw_lines is not None
    assert J.FACTS.ready(result, measured) is True
    assert J.red_without_failed_test(result, measured) is False
    session_dir = _session_dir(tmp_path)
    J.FACTS.store_times(session_dir, "before", measured, "ab12cd3")
    assert J.FACTS.read_times(None, None, session_dir, "before") is not None  # type: ignore[arg-type]
    controls = F.Controls(var=None, value=None, report=tmp_path / "times.json",
                          raw=None, measuring=False)
    J.FACTS.discard(controls)
    assert not (tmp_path / "times.json").exists()




