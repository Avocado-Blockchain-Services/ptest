"""``ptest optimize`` for vitest: end-to-end session flow (spec 0.11.0, R20).

Oracles: R20.1 (R2.4 refusal), R20.2 (v1 resume, runner mismatch), R20.3/10
(generated tokens in full, scoped and --changed runs), R20.5 (the R4.5 line),
R20.8 (R7.5 and failures), R20.9 (R8 without deps), R20.12 (R11 references),
R20.13 (R12 no advice, no mark), R20.14 (R14.3 restamp), R1.2 (no adapter
import in the optimize modules).

Vitest runs are faked: a ``node`` script writes a fixture-shaped JSON report
to ``$PTEST_VITEST_REPORT`` and a ``coverage-final.json`` into the
``--coverage.reportsDirectory`` token, then exits with the ``node-exit``
file's status. Real journeys stay in ``test_optimize_cli.py``.
"""
from __future__ import annotations

import ast
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

import support
from ptest import cli, config as config_api, contracts as C
from ptest import operations
from ptest import optimize, optimize_run, optimize_worklist
from ptest import optimize_session as S
from ptest.adapters import vitest as vitest_adapter
from ptest.history import TestTiming

PROJECT_ID = "cd" * 16
NEXT_PREFIX = "ptest: next: "

VITEST_VERSION = "3.2.7"


def _manifest(root: Path, package: str, version: str) -> None:
    path = root / "node_modules" / package / "package.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"name": package, "version": version}))


def _node_script(*, tests: list, sources: list) -> str:
    """Fake ``node``: record argv, write the report and coverage, exit."""
    payload = {"tests": tests, "sources": sources}
    return "\n".join([
        "#!" + sys.executable,
        "import json, os, sys",
        "from pathlib import Path",
        f"_SPEC = {json.dumps(payload)}",
        "root = Path(os.getcwd())",
        "(root / 'node-record.json').write_text(json.dumps(",
        "    {'argv': sys.argv, 'report_env': os.environ.get('PTEST_VITEST_REPORT')}))",
        "report = os.environ.get('PTEST_VITEST_REPORT')",
        "if report:",
        "    files = []",
        "    for rel, titles, duration_ms, state in _SPEC['tests']:",
        "        files.append({'moduleId': str(root / rel), 'state': state,",
        "            'diagnostic': {'environmentSetupDuration': 100.0,",
        "            'prepareDuration': 200.0, 'collectDuration': 300.0,",
        "            'setupDuration': 400.0},",
        "            'tests': [{'titles': titles, 'state': state,",
        "            'duration': duration_ms}]})",
        "    Path(report).write_text(json.dumps({'version': 1, 'files': files}))",
        "reports_dir = None",
        "for token in sys.argv:",
        "    if token.startswith('--coverage.reportsDirectory='):",
        "        reports_dir = token.split('=', 1)[1]",
        "if reports_dir:",
        "    coverage = {}",
        "    for rel, line in _SPEC['sources']:",
        "        key = str(root / rel)",
        "        coverage[key] = {'path': key,",
        "            'statementMap': {'0': {'start': {'line': line, 'column': 0},",
        "            'end': {'line': line, 'column': 5}}},",
        "            's': {'0': 1}, 'fnMap': {}, 'f': {},",
        "            'branchMap': {}, 'b': {}}",
        "    Path(reports_dir).mkdir(parents=True, exist_ok=True)",
        "    (Path(reports_dir) / 'coverage-final.json').write_text(",
        "        json.dumps(coverage))",
        "exit_file = root / 'node-exit'",
        "raise SystemExit(int(exit_file.read_text().strip()) if exit_file.exists() else 0)",
        "",
    ])


def _project(case, domain, fake_exec, *, tests=None, sources=None,
             test_files=None, extra_src=(), node_version=VITEST_VERSION,
             coverage_version=VITEST_VERSION, with_config=False):
    """A committed vitest project whose ``node`` is faked per test."""
    root = case.project(domain, kind="vitest")
    node = fake_exec("node", _node_script(
        tests=tests or [("tests/a.test.ts", ["adds"], 217.0, "passed")],
        sources=sources or [("src/a.ts", 2)]), bin_dir=root)
    config = (
        "version = 1\n"
        f'project_id = "{PROJECT_ID}"\n'
        "[runner]\n"
        'kind = "vitest"\n'
        f"launcher = {json.dumps([str(node)])}\n"
        "args = []\n"
        "full_args = []\n"
        'test_roots = ["."]\n'
        "workers = 1\n"
        'lifecycle = "cooperative-process-group"\n'
    )
    (root / ".ptest.toml").write_text(config)
    (root / "node_modules" / "vitest" / "vitest.mjs").parent.mkdir(
        parents=True, exist_ok=True)
    (root / "node_modules" / "vitest" / "vitest.mjs").write_text("// fake\n")
    _manifest(root, "vitest", node_version)
    _manifest(root, "@vitest/coverage-v8", coverage_version)
    (root / "package.json").write_text(json.dumps({"name": "fixture"}))
    config += ('[selection]\n'
               'non_input_outputs = ["node_modules", "node-record.json", '
               '"node-exit"]\n')
    (root / ".ptest.toml").write_text(config)
    for rel in (test_files or ("tests/a.test.ts",)):
        support.write_file(root / rel, "test('adds', () => {})\n")
    for rel in ("src/a.ts", *extra_src):
        support.write_file(root / rel, "export function f(): number {\n  return 1\n}\n")
    if with_config:
        support.write_file(root / "vitest.config.ts",
                           "export default { test: { include: ['tests/**'] } }\n")
    support.write_file(root / ".gitignore",
                       "node_modules/\nnode-record.json\nnode-exit\n")
    support.init_git_repo(root)
    return root


def _call(monkeypatch, capsys, domain, root, *args):
    monkeypatch.chdir(root)
    code = cli.main(("--fixture-domain", str(domain.root), "optimize", *args))
    captured = capsys.readouterr()
    assert captured.out == ""
    return code, captured.err.splitlines()


def _next(lines):
    for line in lines:
        if line.startswith(NEXT_PREFIX):
            return line[len(NEXT_PREFIX):]
    raise AssertionError(f"no next line in {lines!r}")


def _config(root):
    return config_api.resolve_config(root).config


def _dir(domain, root):
    return S.directory(domain, operations._checkout(_config(root)), create=True)


# ------------------------------------------------------------- R20.1: refusal

@pytest.mark.parametrize("kind", ["go", "cargo", "command"])
def test_r20_1_other_runners_exit_2_with_kind(kind):
    """R20.1 / R2.4: go, cargo and command exit 2 with the R2.4 line."""
    outcome = optimize.refuse("not-pytest", detail=kind)
    assert outcome.exit_code == 2
    assert outcome.next.action is C.NextActionKind.FIX_COMMAND
    assert outcome.next.reason == (
        f"optimize supports pytest, vitest and jest (this project runs {kind})")
    assert outcome.lines == (
        "ptest: optimize: optimize supports pytest, "
        f"vitest and jest (this project runs {kind})",)


def test_r20_1_command_project_refusal_is_wired(case, monkeypatch, capsys):
    """R20.1: a command project resolves to the same refusal end to end."""
    domain = case.domain()
    root = case.project(domain, kind="command")
    support.init_git_repo(root)
    code, lines = _call(monkeypatch, capsys, domain, root)
    assert code == 2
    assert _next(lines) == (
        "fix-command · optimize supports pytest, "
        "vitest and jest (this project runs command)")


def test_r20_1_capability_table_pins_both_runners():
    """R20.1 / R2: the closed registry holds exactly the R2 values."""
    from ptest import optimize_facts as facts
    from ptest import optimize_facts_jest, optimize_facts_pytest, optimize_facts_vitest
    assert facts.facts_for(C.RunnerKind.PYTEST) is optimize_facts_pytest.FACTS
    assert facts.facts_for(C.RunnerKind.VITEST) is optimize_facts_vitest.FACTS
    assert facts.facts_for(C.RunnerKind.JEST) is optimize_facts_jest.FACTS
    assert facts.facts_for(C.RunnerKind.GO) is None
    assert facts.facts_for(C.RunnerKind.CARGO) is None
    assert facts.facts_for(C.RunnerKind.COMMAND) is None
    assert facts.SUPPORTED == (C.RunnerKind.PYTEST, C.RunnerKind.VITEST,
                               C.RunnerKind.JEST)
    assert optimize_facts_pytest.FACTS.capabilities == facts.Capabilities(
        times=True, lines=True, archive=True, deps=True, test_rows=True,
        advice=True, scoped_reference=False)
    assert optimize_facts_vitest.FACTS.capabilities == facts.Capabilities(
        times=True, lines=True, archive=True, deps=False, test_rows=False,
        advice=False, scoped_reference=True)
    assert optimize_facts_jest.FACTS.capabilities == facts.Capabilities(
        times=True, lines=True, archive=True, deps=False, test_rows=False,
        advice=False, scoped_reference=True)
    assert optimize_facts_pytest.FACTS.scope_caveat is False
    assert optimize_facts_vitest.FACTS.scope_caveat is True
    assert optimize_facts_jest.FACTS.scope_caveat is True
    assert optimize_facts_pytest.FACTS.start_notes == ()
    assert len(optimize_facts_vitest.FACTS.start_notes) == 1
    assert optimize_facts_jest.FACTS.start_notes == (
        "if tsconfig or eslint cover the whole project, exclude tests_archive/ "
        "there first (archived files keep broken relative imports)",)


# --------------------------------------------------- R20.2: resume, mismatch

def test_r20_2_v1_session_resumes_and_mismatch_is_report(
        case, monkeypatch, capsys):
    """R20.2 / R3: a v1 pytest session resumes; a stored runner that differs
    from the project is report, never a silent switch."""
    from ptest import optimize_session as session_mod
    domain = case.domain()
    root = case.project(domain, kind="pytest")
    support.write_ptest_toml(
        root, kind="pytest", launcher=(sys.executable,), args=("-q",),
        test_roots=("tests",), project_id=PROJECT_ID,
        runner_extra='coverage_args = ["--cov=src", "--cov-report=term"]')
    support.write_file(root / "src/a.py", "def f():\n    return 1\n")
    support.write_file(root / "tests/test_a.py", "def test_a():\n    assert True\n")
    support.init_git_repo(root)
    config = _config(root)
    directory = S.directory(
        domain, operations._checkout(config), create=True)
    assert session_mod.Session is S.Session
    created = S.create(directory, now=1000.0, budget_h=4.0,
                       yardstick={"launcher": "a" * 64}, child=None)
    assert created.version == 1
    raw = (directory / "session.json").read_bytes()
    assert b'"version":1' in raw and b"runner" not in raw
    code, lines = _call(monkeypatch, capsys, domain, root)
    assert code == 0
    assert "phase before" in "\n".join(lines)
    S.save(directory, replace(S.load(directory), runner="vitest"))
    code, lines = _call(monkeypatch, capsys, domain, root)
    assert code == 0
    assert ("session was started for vitest; this project runs pytest"
            in "\n".join(lines))
    assert ("report · optimize: session runner differs from this project"
            in _next(lines))


# ------------------------------------------------- R20.3/10: tokens, archive

def _record_argv(root):
    return json.loads((root / "node-record.json").read_text())["argv"]


def _full_cov_request():
    return C.RunRequest(mode=C.Mode.FULL, coverage=True)


def test_r20_3_tokens_follow_the_session(case, fake_exec):
    """R20.3: exclude with an archive, reporter in a session, coverage only
    for a full --cov run of phase before/after."""
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    config = _config(root)
    checkout = operations._checkout(config)
    from ptest import optimize_facts as facts

    def begin(phase=None, request=None, with_archive=False):
        import shutil
        if with_archive:
            (root / "tests_archive").mkdir(exist_ok=True)
            (root / "tests_archive" / "ARCHIVE.md").write_text(
                "# Archive\n")
        directory = None
        if phase is not None:
            directory = S.directory(domain, checkout, create=True)
            session = S.load(directory)
            if session is None or (phase == "before"
                                   and session.phase != "before"):
                shutil.rmtree(directory, ignore_errors=True)
                directory = S.directory(domain, checkout, create=True)
                S.create(directory, now=1000.0, budget_h=4.0,
                         yardstick=facts.facts_for(
                             C.RunnerKind.VITEST).yardstick(config, root),
                         child=None, runner="vitest", deps=False)
                session = S.load(directory)
            if session.phase != phase:
                S.save(directory, S.advance(session, phase, now=1001.0))
        request = request or C.RunRequest(mode=C.Mode.FULL, coverage=False)
        ctx = optimize_run.begin(domain, config, request)
        try:
            if vitest_adapter.GENERATED.get() is None:
                return (), {}
            return vitest_adapter.generated_tokens(config, "full"), dict(
                vitest_adapter.generated_env(config))
        finally:
            optimize_run.end_controls(ctx)

    tokens, _env = begin()
    assert tokens == ()
    tokens, _env = begin(with_archive=True)
    assert tokens == ("--exclude=tests_archive/**",)
    tokens, _env = begin(
        "before", _full_cov_request(), with_archive=True)
    assert tokens[0] == "--exclude=tests_archive/**"
    assert any(token.startswith("--coverage.enabled=true") for token in tokens)
    assert len([token for token in tokens
                if token.startswith("--coverage.")]) == 11
    session_dir = _dir(domain, root)
    tokens, env = begin("prune", C.RunRequest(
        mode=C.Mode.SCOPED, argv=("tests/a.test.ts",)), with_archive=True)
    assert tokens[0] == "--exclude=tests_archive/**"
    assert tokens[1] == "--reporter=default"
    assert tokens[2] == f"--reporter={session_dir / S.REPORTER_COPY}"
    assert len(tokens) == 3
    assert not any(token.startswith("--coverage.") for token in tokens)
    assert env[vitest_adapter.REPORT_ENV].endswith(".json")
    changed = C.RunRequest(mode=C.Mode.AUTOMATIC, changed_note="some note")
    tokens, _env = begin("prune", changed, with_archive=True)
    assert tokens[0] == "--exclude=tests_archive/**"
    assert tokens[1] == "--reporter=default"
    assert not any(token.startswith("--coverage.") for token in tokens)


def test_r20_5_cov_line_only_with_coverage_tokens(case, fake_exec):
    """R20.5 / R4.5: the session-coverage line prints only when the run
    gets the coverage tokens; every other --cov run keeps the old line."""
    from ptest import progress
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    config = _config(root)
    from ptest import optimize_facts as facts
    directory = S.directory(
        domain, operations._checkout(config), create=True)
    S.create(directory, now=1000.0, budget_h=4.0,
             yardstick=facts.facts_for(C.RunnerKind.VITEST).yardstick(
                 config, root),
             child=None, runner="vitest", deps=False)
    measuring = C.RunRequest(mode=C.Mode.FULL, coverage=True)
    ctx = optimize_run.begin(domain, config, measuring)
    try:
        assert vitest_adapter.GENERATED.get() is not None
        assert vitest_adapter.measures_session_coverage(config, "full")
        line = progress.format_session_coverage_measuring()
        assert line == ("ptest: optimize: measuring coverage "
                        "for the session (thresholds off)")
        child_line = progress.format_session_coverage_measuring(child="api")
        assert child_line == ("ptest: api · optimize: measuring coverage "
                              "for the session (thresholds off)")
    finally:
        optimize_run.end_controls(ctx)
    plain = C.RunRequest(mode=C.Mode.SCOPED, argv=("tests/a.test.ts",),
                         coverage=True)
    ctx = optimize_run.begin(domain, config, plain)
    try:
        assert not vitest_adapter.measures_session_coverage(config, "selected")
    finally:
        optimize_run.end_controls(ctx)


def test_r20_10_estimate_skips_the_hidden_archive(case, fake_exec):
    """R20.9/R20.10: with ARCHIVE.md the estimate skips tests_archive/ for
    kind vitest, and the exclude token rides every run shape."""
    domain = case.domain()
    root = _project(case, domain, fake_exec,
                    test_files=("tests/a.test.ts", "tests/b.test.ts"))
    support.write_file(root / "tests_archive/tests/old.test.ts",
                       "test('old', () => {})\n")
    (root / "tests_archive" / "ARCHIVE.md").write_text("# Archive\n")
    config = _config(root)
    assert operations.estimate_test_count(config, root) == 2
    from ptest import optimize_facts as facts
    assert facts.facts_for(
        C.RunnerKind.VITEST).controls.__module__ == "ptest.optimize_facts_vitest"


# --------------------------------------- R20.3/5 end to end through a run

def test_r20_3_full_cov_run_carries_all_tokens_and_measures(
        case, monkeypatch, capsys, fake_exec):
    """R20.3/R20.5 end to end: a --full --cov run in phase before gets the
    exclude, reporter and coverage tokens, prints the R4.5 line, and the
    session stores its lines and moves to prune."""
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    code, lines = _call(monkeypatch, capsys, domain, root, "--start")
    assert code == 0, lines
    assert "exclude tests_archive/ there first" in "\n".join(lines)
    (root / "tests_archive").mkdir(exist_ok=True)
    (root / "tests_archive" / "ARCHIVE.md").write_text(
        "# Archive\n\n"
        "| id | cluster | time | reason | covering test |\n"
        "| --- | --- | --- | --- | --- |\n")
    completed = case.invoke(domain, root, "--full", "--cov", timeout=120)
    assert completed.code == 0, completed.stderr.decode()
    argv = json.loads((root / "node-record.json").read_text())["argv"]
    assert "--exclude=tests_archive/**" in argv
    assert "--reporter=default" in argv
    reporter = [token for token in argv
                if token.startswith("--reporter=") and token != "--reporter=default"]
    assert len(reporter) == 1 and reporter[0].endswith(S.REPORTER_COPY)
    coverage = [token for token in argv if token.startswith("--coverage.")]
    assert "--coverage.enabled=true" in coverage
    assert len(coverage) == 11
    assert ("measuring coverage for the session (thresholds off)"
            in completed.stderr.decode())
    config = _config(root)
    directory = S.directory(domain, operations._checkout(config), create=False)
    session = S.load(directory)
    assert session.phase == "prune"
    assert session.problem is None
    assert (directory / "before.lines.json").exists()
    leftovers = [path.name for path in directory.iterdir()
                 if path.name.startswith("times-") or path.name.startswith("vcov-")]
    assert leftovers == []
    code, lines = _call(monkeypatch, capsys, domain, root,
                        "--done", "prune")
    assert code == 0, lines


def test_r20_8_red_run_with_failed_test_is_fix_failures(
        case, fake_exec):
    """R20.8: a red run whose report names a failed test ends fix-failures."""
    domain = case.domain()
    root = _project(
        case, domain, fake_exec,
        tests=[("tests/a.test.ts", ["adds"], 5.0, "failed")])
    (root / "node-exit").write_text("1")
    completed = case.invoke(domain, root, "--full", timeout=120)
    assert completed.code == 1, completed.stderr.decode()
    data = json.loads((root / "node-record.json").read_text())
    assert "--reporter=default" not in data["argv"]
    assert completed.next_line == (
        "ptest: next: fix-failures ptest · failed (exit 1)")


# ------------------------------------------------- R20.8: red runs, no data

def _green_result(case, root):
    snap = case.snapshot(head=support.git(root, "rev-parse", "HEAD").strip())
    return case.result(status="passed", exit_code=0, baseline_published=False,
                       input_before=snap, input_after=snap)


def _red_result(case, root):
    snap = case.snapshot(head=support.git(root, "rev-parse", "HEAD").strip())
    return case.result(status="failed", exit_code=1, baseline_published=False,
                       input_before=snap, input_after=snap)


def _vitest_env(case, domain, root, fake_exec, *,
                report_tests=None, sources=None):
    """Begin a measuring run; the fake node payload decides the report."""
    if report_tests is not None or sources is not None:
        (root / "node").write_text(_node_script(
            tests=report_tests if report_tests is not None else [],
            sources=sources if sources is not None else []))
    config = _config(root)
    directory = S.directory(domain, operations._checkout(config), create=True)
    from ptest import optimize_facts as facts
    if S.load(directory) is None:
        S.create(directory, now=1000.0, budget_h=4.0,
                 yardstick=facts.facts_for(
                     C.RunnerKind.VITEST).yardstick(config, root),
                 child=None, runner="vitest", deps=False)
    return config, directory


def test_r20_8_red_without_failed_test_is_tell_user(case, fake_exec):
    """R20.8 / R7.5: a red measuring run whose report shows no failed test
    records red-no-failed-test and the status ends tell-user."""
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    config, directory = _vitest_env(case, domain, root, fake_exec)
    ctx = optimize_run.begin(domain, config, _full_cov_request())
    assert ctx is not None and ctx.raw is not None
    report = {"version": 1, "files": [{
        "moduleId": str(root / "tests/a.test.ts"), "state": "passed",
        "diagnostic": {"environmentSetupDuration": 1.0, "prepareDuration": 1.0,
                       "collectDuration": 1.0, "setupDuration": 1.0},
        "tests": [{"titles": ["adds"], "state": "passed", "duration": 5.0}]}]}
    Path(ctx.controls.report).write_text(json.dumps(report))
    coverage_dir = Path(ctx.controls.raw)
    coverage_dir.mkdir(parents=True, exist_ok=True)
    (coverage_dir / "coverage-final.json").write_text(json.dumps({
        str(root / "src/a.ts"): {
            "path": str(root / "src/a.ts"),
            "statementMap": {"0": {"start": {"line": 2, "column": 0},
                                   "end": {"line": 2, "column": 5}}},
            "s": {"0": 1}, "fnMap": {}, "f": {},
            "branchMap": {}, "b": {}}}))
    optimize_run.end_controls(ctx)
    optimize_run.finish(ctx, _red_result(case, root), None)
    assert S.load(directory).problem == "red-no-failed-test"


def test_r20_8_missing_report_is_no_test_data(case, fake_exec):
    """R20.8 / R6.5: a measuring run without a usable report records
    no-test-data and the status ends report."""
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    config, directory = _vitest_env(case, domain, root, fake_exec)
    ctx = optimize_run.begin(domain, config, _full_cov_request())
    assert ctx is not None
    optimize_run.end_controls(ctx)
    optimize_run.finish(ctx, _green_result(case, root), None)
    assert S.load(directory).problem == "no-test-data"


def test_r6_5_and_r7_5_status_lines():
    """R20.8: the two problem texts keep their action and exit code."""
    assert optimize.before(
        child=None, dirty=False, red_runs=0,
        problem="no-test-data").next.action is C.NextActionKind.REPORT
    assert optimize.before(
        child=None, dirty=False, red_runs=0,
        problem="no-test-data").lines == (
        "ptest: optimize: phase before",
        "ptest: optimize: no per-test data from this run")
    failed = optimize.before(
        child=None, dirty=False, red_runs=1, problem="red-no-failed-test")
    assert failed.next.action is C.NextActionKind.TELL_USER
    assert failed.lines == (
        "ptest: optimize: phase before",
        "ptest: optimize: run failed but no test failed "
        "(coverage thresholds?)")


# --------------------------------------------------------- R20.9: R8, no deps

def test_r20_9_worklist_section_a_names_reading_and_budget_is_short():
    """R20.9 / R8.1-2: without deps section (a) is empty with its sentence,
    and the prune budget is min(30 min, H/8)."""
    assert S.budgets_without_deps(4.0) == (1800, 12600)
    timings = (TestTiming("tests/a.test.ts > adds", "tests/a.test.ts",
                          0.0, 5.0, 0.0),)
    worklist = optimize_worklist.build(timings, None, deps_capable=False)
    text = optimize_worklist.render_markdown(worklist)
    assert ("no same-code groups for this runner: archive only by reading"
            in text)
    assert worklist.groups == ()
    assert worklist.deps_capable is False
    with_deps = optimize_worklist.build(timings, None, deps_capable=True)
    assert ("no dependency data: run ptest --full once with selection "
            "recording" in optimize_worklist.render_markdown(with_deps))


def test_r20_9_covers_nothing_unique_needs_dependency_data(
        case, monkeypatch, capsys, fake_exec):
    """R20.9 / R8.3: --done prune refuses a covers-nothing-unique row without
    dependency data."""
    domain = case.domain()
    root = _project(case, domain, fake_exec,
                    test_files=("tests/a.test.ts", "tests/b.test.ts"))
    code, lines = _call(monkeypatch, capsys, domain, root, "--start")
    assert code == 0, lines
    archived = root / "tests_archive/tests/a.test.ts"
    support.write_file(archived, "test('adds', () => {})\n")
    (root / "tests_archive" / "ARCHIVE.md").write_text(
        "# Archive\n\n"
        "| id | cluster | time | reason | covering test |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| tests/a.test.ts | tests | 1.5 | "
        "covers-nothing-unique | tests/b.test.ts |\n")
    directory = S.directory(
        domain, operations._checkout(_config(root)), create=False)
    commit = support.git(root, "rev-parse", "HEAD").strip()
    before = {"src/a.ts": ((2, 2),)}
    from ptest import optimize_coverage as cov
    S.write_file(directory, "before.lines.json",
                 cov.encode_lines(before, commit=commit))
    timings = (TestTiming("tests/a.test.ts > adds", "tests/a.test.ts",
                          0.0, 5.0, 0.0),)
    S.write_file(directory, "times.before.json", json.dumps(
        {"version": 1, "commit": commit,
         "tests": [[t.test_id, t.file, t.call_s] for t in timings],
         "files": [["tests/a.test.ts", 0.1, 5.0]]}).encode())
    code, lines = _call(monkeypatch, capsys, domain, root)
    assert code == 0, lines
    assert "phase prune" in "\n".join(lines)
    code, lines = _call(monkeypatch, capsys, domain, root,
                        "--done", "prune")
    assert code == 2
    assert "row reason needs dependency data" in "\n".join(lines)


def _after_env(case, domain, root, *, runs, restore_round, lost_before,
               lost_after, archived_rows=()):
    """A crafted after session with a lost line, for the R8.5 sequence."""
    config = _config(root)
    directory = S.directory(domain, operations._checkout(config), create=True)
    from ptest import optimize_coverage as cov
    from ptest import optimize_facts as facts
    if S.load(directory) is None:
        S.create(directory, now=1000.0, budget_h=4.0,
                 yardstick=facts.facts_for(
                     C.RunnerKind.VITEST).yardstick(config, root),
                 child=None, runner="vitest", deps=False)
    session = S.load(directory)
    if session.phase != "after":
        for phase in ("prune", "speed", "after"):
            session = S.advance(S.load(directory), phase, now=1001.0)
            S.save(directory, session)
    commit = support.git(root, "rev-parse", "HEAD").strip()
    before = {rel: ((2, 2),) for rel in lost_before}
    after = {rel: ((2, 2),) for rel in lost_after}
    S.write_file(directory, "before.lines.json",
                 cov.encode_lines(before, commit=commit))
    S.write_file(directory, "after.lines.json",
                 cov.encode_lines(after, commit=commit))
    if archived_rows:
        (root / "tests_archive").mkdir(exist_ok=True)
        rows = "\n".join(
            f"| {rel} | tests | 1.5 | tests-removed-code | |"
            for rel in archived_rows)
        (root / "tests_archive" / "ARCHIVE.md").write_text(
            "# Archive\n\n"
            "| id | cluster | time | reason | covering test |\n"
            "| --- | --- | --- | --- | --- |\n" + rows + "\n")
        for rel in archived_rows:
            support.write_file(root / "tests_archive" / rel,
                               "test('old', () => {})\n")
        # The archive is new after --start, so the run is not comparable
        # unless the yardstick matches: recompute it from the live project.
        session = S.load(directory)
        S.save(directory, replace(
            session, yardstick=facts.facts_for(
                C.RunnerKind.VITEST).yardstick(config, root),
            after_runs=runs, restore_round=restore_round,
            compared_commit=commit if restore_round else None,
            before_commit=commit))
    else:
        session = S.load(directory)
        S.save(directory, replace(
            session, after_runs=runs, restore_round=restore_round,
            compared_commit=commit if restore_round else None,
            before_commit=commit))
    return directory


def test_r20_9_lost_lines_end_in_three_after_runs(
        case, monkeypatch, capsys, fake_exec):
    """R20.9 / R8.5: first measure again, then restore every archived file,
    then finish lost-lines."""
    from ptest import optimize_coverage as cov
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    _after_env(case, domain, root, runs=1, restore_round=0,
               lost_before=["src/a.ts"], lost_after=[],
               archived_rows=["tests/a.test.ts"])
    code, lines = _call(monkeypatch, capsys, domain, root)
    text = "\n".join(lines)
    assert code == 0, lines
    assert ("run ptest --full --cov --again · optimize: measure again; "
            "lost lines may be race paths") in text
    _after_env(case, domain, root, runs=2, restore_round=1,
               lost_before=["src/a.ts"], lost_after=[],
               archived_rows=["tests/a.test.ts"])
    code, lines = _call(monkeypatch, capsys, domain, root)
    text = "\n".join(lines)
    assert code == 0, lines
    assert "restore these tests (git mv back, drop the row)" in text
    assert "tests/a.test.ts" in text
    assert ("run ptest --full --cov · optimize: restore the listed tests "
            "first") in text
    _after_env(case, domain, root, runs=3, restore_round=1,
               lost_before=["src/a.ts"], lost_after=[],
               archived_rows=["tests/a.test.ts"])
    code, lines = _call(monkeypatch, capsys, domain, root)
    text = "\n".join(lines)
    assert code == 0, lines
    assert "lost-lines" in text or "lost lines" in text


def test_r20_9_file_targets_share_the_cap():
    """R20.9 / R6.7: file and test targets share the 40-target cap ordered
    by reducible time."""
    from ptest import optimize_facts as facts
    timings = tuple(
        TestTiming(f"tests/t{i}.test.ts > case", f"tests/t{i}.test.ts",
                   0.0, 5.0, 0.0)
        for i in range(50))
    files = tuple(
        facts.FileOverhead(file=f"tests/t{i}.test.ts", overhead_s=3.0,
                           tests_s=0.5)
        for i in range(50))
    worklist = optimize_worklist.build(timings, None, files=files,
                                       deps_capable=False)
    assert len(worklist.targets) == C.OPTIMIZE_TARGET_CAP
    assert all(t.reducible_s >= worklist.targets[-1].reducible_s
               for t in worklist.targets)
    plain = optimize_worklist.build(timings, None, deps_capable=False)
    assert all(" > " in t.test_id for t in plain.targets)


# --------------------------------------------------------- R20.12: references

def _speed_session(case, domain, root, fake_exec, *, targets):
    """A crafted speed session with the given target ids."""
    config = _config(root)
    directory = S.directory(domain, operations._checkout(config), create=True)
    from ptest import optimize_facts as facts
    if S.load(directory) is None:
        S.create(directory, now=1000.0, budget_h=4.0,
                 yardstick=facts.facts_for(
                     C.RunnerKind.VITEST).yardstick(config, root),
                 child=None, runner="vitest", deps=False)
    session = S.load(directory)
    for phase in ("prune", "speed"):
        if session.phase != phase:
            session = S.advance(S.load(directory), phase, now=1001.0)
            S.save(directory, session)
    session = S.load(directory)
    S.save(directory, replace(
        session, targets=tuple(S.Target(test_id, test_id.split(" > ")[0], 4.1)
                               for test_id in targets)))
    return directory


def test_r20_12_no_reference_then_faster_then_open(
        case, monkeypatch, capsys, fake_exec):
    """R20.12 / R11: no reference gives needs reference; under 80% gives
    faster; at 80% or more the target stays open."""
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    target = "tests/a.test.ts > adds"
    directory = _speed_session(case, domain, root, fake_exec, targets=[target])
    code, lines = _call(monkeypatch, capsys, domain, root)
    text = "\n".join(lines)
    assert code == 0, lines
    assert "needs reference" in text
    assert "1 of 1 targets open" in text
    # The harness budget is spent (real clock vs fake session start), so the
    # decision is budget-used; the pin is the reason is NOT "no target left".
    assert _next(lines) == ("run ptest optimize --done speed · "
                            "speed budget used: commit and move on")
    assert "run the target's file through ptest before editing it" in text
    S.record_references(directory, {target: 2.0})
    S.record_references(directory, {target: 1.2})
    code, lines = _call(monkeypatch, capsys, domain, root)
    text = "\n".join(lines)
    assert code == 0, lines
    assert "before 4.1 s · reference 2.0 s → now 1.2 s [faster]" in text, text
    S.record_references(directory, {target: 1.9})
    code, lines = _call(monkeypatch, capsys, domain, root)
    text = "\n".join(lines)
    assert code == 0, lines
    assert "→ now 1.9 s [open]" in text, text


def test_faster_reference_goes_stale_when_the_target_file_changes(
        case, monkeypatch, capsys, fake_exec):
    """persea smoke (0.12.1): a reverted speed commit kept its "faster" state
    from the time measured before the revert."""
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    target = "tests/a.test.ts"
    directory = _speed_session(case, domain, root, fake_exec, targets=[target])
    S.record_references(directory, {target: 2.0})
    S.record_references(directory, {target: 1.2},
                        digests={target: S.file_digest(root / target)})
    code, lines = _call(monkeypatch, capsys, domain, root)
    assert "[faster]" in "\n".join(lines), lines
    (root / target).write_text((root / target).read_text() + "\n// reverted\n")
    code, lines = _call(monkeypatch, capsys, domain, root)
    text = "\n".join(lines)
    assert code == 0, lines
    assert "[faster]" not in text, text
    assert "reference 2.0 s → now unknown [open]" in text, text


def test_file_target_ranks_by_its_overhead_not_its_tests():
    """persea smoke (0.12.1) / R6.7 as decided 2026-12-17: a file target's
    reducible time is its overhead's, so a file of many slow tests neither
    outranks a slower single test nor counts its tests' time twice. Its
    shown time stays the wall time (R11.4)."""
    from ptest import optimize_facts as facts
    timings = (
        TestTiming("tests/big.test.ts > slow", "tests/big.test.ts", 0.0, 10.0, 0.0),
        *(TestTiming(f"tests/f.test.ts > t{i}", "tests/f.test.ts", 0.0, 3.0, 0.0)
          for i in range(10)))
    files = (facts.FileOverhead(file="tests/f.test.ts", overhead_s=2.5, tests_s=30.0),)
    worklist = optimize_worklist.build(timings, None, files=files, deps_capable=False)
    ids = [t.test_id for t in worklist.targets]
    file_target = next(t for t in worklist.targets if t.test_id == "tests/f.test.ts")
    assert file_target.total_s == 32.5
    assert file_target.reducible_s == 2.0
    assert ids.index("tests/big.test.ts > slow") < ids.index("tests/f.test.ts")
    assert ids[-1] == "tests/f.test.ts", ids


def test_r20_12_file_target_shows_overhead(case, monkeypatch, capsys,
                                           fake_exec):
    """R20.12 / R6.7+R11.4: a file target shows its wall time with the
    file-overhead label."""
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    directory = _speed_session(case, domain, root, fake_exec,
                               targets=["tests/a.test.ts"])
    S.record_references(directory, {"tests/a.test.ts": 3.0})
    code, lines = _call(monkeypatch, capsys, domain, root)
    text = "\n".join(lines)
    assert code == 0, lines
    assert "tests/a.test.ts (file overhead)" in text, text


# --------------------------------------------------------------- R20.13: R12

def test_r20_13_green_vitest_full_run_prints_no_advice_and_writes_no_mark(
        case, fake_exec, capsys):
    """R20.13 / R12: advice is off for vitest, so a green full run prints
    no slow-tests line and writes no mark."""
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    config = _config(root)
    slow = tuple(TestTiming(f"tests/t{i}.test.ts > case",
                            f"tests/t{i}.test.ts", 0.0, 500.0, 0.0)
                 for i in range(4))
    from ptest import history as history_mod
    real_timings = history_mod.read_baseline_test_timings
    history_mod.read_baseline_test_timings = lambda d, c: slow
    try:
        ctx = optimize_run.begin(domain, config, _full_cov_request())
        assert ctx is not None
        optimize_run.end_controls(ctx)
        optimize_run.finish(ctx, _green_result(case, root), None)
    finally:
        history_mod.read_baseline_test_timings = real_timings
    assert "slow tests" not in capsys.readouterr().err
    directory = S.directory(
        domain, operations._checkout(config), create=False)
    assert directory is None or S.read_mark(directory) is None


# ------------------------------------------------------------ R20.14: restamp

def test_r20_14_root_run_restamps_prune_once(case, fake_exec):
    """R20.14 / R14.3: after a root gate, child sessions that entered prune
    during the run move to now, once; older sessions are untouched."""
    domain = case.domain()
    root = case.project(domain, kind="command")
    first = root / "first"
    second = root / "second"
    for child in (first, second):
        child.mkdir()
        support.write_ptest_toml(
            child, kind="pytest", launcher=(sys.executable,), args=("-q",),
            test_roots=("tests",), project_id=PROJECT_ID,
            runner_extra='coverage_args = ["--cov=src", "--cov-report=term"]')
        support.write_file(child / "src/a.py", "def f():\n    return 1\n")
        support.write_file(child / "tests/test_a.py",
                           "def test_a():\n    assert True\n")
    support.init_git_repo(root)
    configs = []
    for child in (first, second):
        config = config_api.resolve_config(child).config
        configs.append(config)
        directory = S.directory(
            domain, operations._checkout(config), create=True)
        S.create(directory, now=1000.0, budget_h=4.0,
                 yardstick={"launcher": "a" * 64}, child=None)
        S.save(directory, S.advance(S.load(directory), "prune", now=1500.0))
    before = [S.load(S.directory(
        domain, operations._checkout(config), create=False)).phase_started["prune"]
        for config in configs]
    assert before == [1500.0, 1500.0]
    optimize_run.restamp_root_run(domain, configs, root_started=1400.0)
    after = [S.load(S.directory(
        domain, operations._checkout(config), create=False))
        for config in configs]
    assert all(session.prune_restamped for session in after)
    assert all(session.phase_started["prune"] >= 1500.0 for session in after)
    stamps = [session.phase_started["prune"] for session in after]
    optimize_run.restamp_root_run(domain, configs, root_started=1400.0)
    again = [S.load(S.directory(
        domain, operations._checkout(config), create=False)).phase_started["prune"]
        for config in configs]
    assert again == stamps
    third = root / "third"
    third.mkdir()
    support.write_ptest_toml(
        third, kind="pytest", launcher=(sys.executable,), args=("-q",),
        test_roots=("tests",), project_id=PROJECT_ID,
        runner_extra='coverage_args = ["--cov=src", "--cov-report=term"]')
    config = config_api.resolve_config(third).config
    directory = S.directory(domain, operations._checkout(config), create=True)
    S.create(directory, now=1000.0, budget_h=4.0,
             yardstick={"launcher": "a" * 64}, child=None)
    S.save(directory, S.advance(S.load(directory), "prune", now=1300.0))
    optimize_run.restamp_root_run(domain, [*configs, config],
                                  root_started=1400.0)
    old = S.load(directory)
    assert old.phase_started["prune"] == 1300.0
    assert old.prune_restamped is False


# ------------------------------------------------------------------ R1.2 scan

def test_r1_2_optimize_modules_import_no_adapter():
    """R20 / R1.2: only the two facts modules import an adapter, at any
    nesting level. Each facts module builds its own adapter value, so
    optimize_run needs no adapter import, lazy or otherwise."""
    import pathlib
    modules = ["optimize.py", "optimize_cmd.py", "optimize_run.py",
               "optimize_worklist.py", "optimize_coverage.py",
               "optimize_session.py"]
    base = pathlib.Path(__file__).resolve().parent.parent.parent / "src" / "ptest"
    offenders = []
    for name in modules:
        tree = ast.parse((base / name).read_text())
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                text = ast.dump(node)
                if "adapter" in text:
                    offenders.append(f"{name}:{node.lineno}")
    assert offenders == []

