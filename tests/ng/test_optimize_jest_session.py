"""``ptest optimize`` for jest: end-to-end session flow (spec J15-J21, T5).

Oracles: R2.4/J15 (go/cargo/command refusal, exit 2), J17 (``--start``
refusals and start notes through the CLI), J16 (generated tokens follow
the session; the measuring run replaces ``coverage_args``), R4.5 (the
session-coverage line), R7.5 (red with/without a failed test), R6.5
(missing report), R11 (scoped reference pair), R12 (no advice, no mark),
J20 (look-ahead in full runs), J21 (yardstick carries the jest digest).

Jest runs are faked: a ``node`` script writes a J18.2 document to
``$PTEST_JEST_REPORT`` and a ``coverage-final.json`` into the
``--coverageDirectory=`` token, then exits with the ``node-exit`` file's
status. No Node install. Real journeys stay in ``test_optimize_cli.py``.
"""
from __future__ import annotations

import json
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

import support
from ptest import cli, config as config_api, contracts as C
from ptest import operations
from ptest import optimize, optimize_run
from ptest import optimize_session as S
from ptest.adapters import jest as jest_adapter

PROJECT_ID = "cd" * 16
NEXT_PREFIX = "ptest: next: "

JEST_VERSIONS = ["29.7.0", "30.5.2"]


def _node_script(*, tests, sources) -> str:
    """Fake ``node``: record argv, write the J18.2 report and coverage, exit."""
    payload = {"tests": tests, "sources": sources}
    return "\n".join([
        "#!" + sys.executable,
        "import json, os, sys",
        "from pathlib import Path",
        f"_SPEC = {json.dumps(payload)}",
        "root = Path(os.getcwd())",
        "(root / 'node-record.json').write_text(json.dumps(",
        "    {'argv': sys.argv, 'report_env': os.environ.get('PTEST_JEST_REPORT')}))",
        "report = os.environ.get('PTEST_JEST_REPORT')",
        "if report:",
        "    files = []",
        "    failed_tests = 0",
        "    failed_files = 0",
        "    for rel, titles, duration_ms, state in _SPEC['tests']:",
        "        if titles is None:",
        "            files.append({'path': str(root / rel), 'failed': True,",
        "                'start': 0, 'end': 0, 'runtime': 0, 'envStart': 0,",
        "                'tests': []})",
        "            failed_files += 1",
        "            continue",
        "        dur = 0 if duration_ms is None else duration_ms",
        "        failed = state in ('failed', 'error')",
        "        failed_tests += 1 if failed else 0",
        "        failed_files += 1 if failed else 0",
        "        files.append({'path': str(root / rel), 'failed': failed,",
        "            'start': 1000, 'end': 2000 + dur, 'runtime': dur,",
        "            'envStart': 900,",
        "            'tests': [{'titles': titles, 'status': state,",
        "            'duration': duration_ms}]})",
        "    Path(report).write_text(json.dumps({'version': 1,",
        "        'failedTests': failed_tests, 'failedFiles': failed_files,",
        "        'files': files}))",
        "reports_dir = None",
        "for token in sys.argv:",
        "    if token.startswith('--coverageDirectory='):",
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


def _install_jest(root: Path, version: str) -> None:
    entry = root / "node_modules" / "jest" / "bin" / "jest.js"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("// fake jest\n", encoding="utf-8")
    (root / "node_modules" / "jest" / "package.json").write_text(
        json.dumps({"name": "jest", "version": version}), encoding="utf-8")
    (root / "package.json").write_text(
        json.dumps({"name": "fixture"}), encoding="utf-8")


def _project(case, domain, fake_exec, *, tests=None, sources=None,
             test_files=None, extra_src=(), version="30.5.2",
             install=True, args=(), full_args=(),
             coverage_args=("--coverage", "--collectCoverageFrom=src/**"),
             test_roots=(".",)):
    """A committed jest project whose ``node`` is faked per test."""
    root = case.project(domain, kind="jest")
    node = fake_exec("node", _node_script(
        tests=tests if tests is not None else [("tests/a.test.js", ["adds"], 217.0, "passed")],
        sources=sources if sources is not None else [("src/a.js", 2)]), bin_dir=root)
    if install:
        _install_jest(root, version)
    config = (
        "version = 1\n"
        f'project_id = "{PROJECT_ID}"\n'
        "[runner]\n"
        'kind = "jest"\n'
        f"launcher = {json.dumps([str(node)])}\n"
        f"args = {json.dumps(list(args))}\n"
        f"full_args = {json.dumps(list(full_args))}\n"
        f"coverage_args = {json.dumps(list(coverage_args))}\n"
        f"test_roots = {json.dumps(list(test_roots))}\n"
        "workers = 1\n"
        'lifecycle = "cooperative-process-group"\n'
    )
    (root / ".ptest.toml").write_text(config)
    config += ('[selection]\n'
               'non_input_outputs = ["node_modules", "node-record.json", '
               '"node-exit"]\n')
    (root / ".ptest.toml").write_text(config)
    for rel in (test_files or ("tests/a.test.js",)):
        support.write_file(root / rel, "test('adds', () => {});\n")
    for rel in ("src/a.js", *extra_src):
        support.write_file(root / rel, "function f() {\n  return 1\n}\n")
    # --start needs the archive ignored in the jest config (with-jest smoke).
    support.write_file(root / "jest.config.js",
                       'module.exports = {testPathIgnorePatterns: '
                       '["/node_modules/", "<rootDir>/tests_archive/"]};\n')
    support.write_file(root / ".gitignore",
                       "node_modules/\nnode-record.json\nnode-exit\nnode\n"
                       "order.log\nptest-result-*.json\n")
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


def _dir(domain, root, create=True):
    return S.directory(domain, operations._checkout(_config(root)), create=create)


def _record(root):
    return json.loads((root / "node-record.json").read_text())["argv"]


def _full_cov_request():
    return C.RunRequest(mode=C.Mode.FULL, coverage=True)


# ------------------------------------------------- R2.4/J15: other runners

@pytest.mark.parametrize("kind", ["go", "cargo", "command"])
def test_r24_other_runners_exit_2_with_kind(kind):
    """R2.4 / J15: go, cargo and command exit 2 with the J15 text."""
    outcome = optimize.refuse("not-pytest", detail=kind)
    assert outcome.exit_code == 2
    assert outcome.next.action is C.NextActionKind.FIX_COMMAND
    assert outcome.next.reason == (
        f"optimize supports pytest, vitest and jest (this project runs {kind})")
    assert outcome.lines == (
        "ptest: optimize: optimize supports pytest, "
        f"vitest and jest (this project runs {kind})",)


def test_r24_command_project_is_refused_end_to_end(
        case, monkeypatch, capsys):
    """R2.4 / J15: a command project resolves to the same refusal end to end
    (go and cargo fail config resolution first; the unit pin above covers
    their refusal text)."""
    domain = case.domain()
    root = case.project(domain, kind="command")
    support.init_git_repo(root)
    code, lines = _call(monkeypatch, capsys, domain, root)
    assert code == 2
    assert _next(lines) == (
        "fix-command · optimize supports pytest, "
        "vitest and jest (this project runs command)")


# ------------------------------------------------- J17: --start refusals

def test_start_refuses_without_a_readable_jest_version(
        case, monkeypatch, capsys, fake_exec):
    """J17 row 1: no jest install refuses before any session exists. With no
    node_modules/jest at all the line says it is not installed yet (the 0.11
    vitest smoke found a fresh worktree hit the version wording)."""
    domain = case.domain()
    root = _project(case, domain, fake_exec, install=False)
    code, lines = _call(monkeypatch, capsys, domain, root, "--start")
    assert code == 2
    assert _next(lines) == (
        "tell-user · optimize: jest is not installed yet "
        "(any ptest run here installs it)")
    assert _dir(domain, root, create=False) is None


def test_start_refuses_jest_below_29(case, monkeypatch, capsys, fake_exec):
    """J17: jest 28 refuses; 29 and 30 start (parametrized below)."""
    domain = case.domain()
    root = _project(case, domain, fake_exec, version="28.9.3")
    code, lines = _call(monkeypatch, capsys, domain, root, "--start")
    assert code == 2
    assert _next(lines) == (
        "tell-user · optimize: jest 29 or later is needed")


def test_start_refuses_projects_flags(case, monkeypatch, capsys, fake_exec):
    """J17 row 3: --projects in runner args refuses through the CLI."""
    domain = case.domain()
    root = _project(case, domain, fake_exec, args=("--projects",))
    code, lines = _call(monkeypatch, capsys, domain, root, "--start")
    assert code == 2
    assert _next(lines) == (
        "tell-user · optimize: jest projects are not supported")


def test_start_refuses_a_reporters_config(case, monkeypatch, capsys, fake_exec):
    """J17 rows 4/6: a jest config naming reporters refuses."""
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    support.write_file(root / "jest.config.js",
                       "module.exports = {reporters: ['default']};\n")
    support.git(root, "add", "-A")
    support.git(root, "commit", "-qm", "config")
    code, lines = _call(monkeypatch, capsys, domain, root, "--start")
    assert code == 2
    assert _next(lines) == (
        "tell-user · optimize: this jest config sets reporters, "
        "or cannot be read")


def test_start_refuses_runner_flags(case, monkeypatch, capsys, fake_exec):
    """J17 row 7: selection flags in runner args refuse (not coverage_args)."""
    domain = case.domain()
    root = _project(case, domain, fake_exec, args=("--changedSince=abc",))
    code, lines = _call(monkeypatch, capsys, domain, root, "--start")
    assert code == 2
    assert _next(lines) == (
        "tell-user · optimize: remove reporter/coverage/config/selection "
        "flags from runner args")


@pytest.mark.parametrize("version", JEST_VERSIONS)
def test_start_sends_before_with_notes_and_jest_yardstick(
        case, monkeypatch, capsys, fake_exec, version):
    """J17: jest 29 and 30 start; the tsconfig note prints; yardstick pins jest
    and the jest config (whose archive ignore --start now requires)."""
    domain = case.domain()
    root = _project(case, domain, fake_exec, version=version)
    code, lines = _call(monkeypatch, capsys, domain, root, "--start")
    assert code == 0, lines
    text = "\n".join(lines)
    assert "testPathIgnorePatterns" not in text
    assert "exclude tests_archive/ there first" in text
    assert _next(lines) == ("run ptest --full --cov --again · "
                            "optimize: measure the suite before any change")
    session = S.load(_dir(domain, root))
    assert session.phase == "before"
    assert session.runner == "jest"
    assert "jest" in session.yardstick
    assert "jest.config.js" in session.yardstick
    assert len(session.yardstick) <= 28


def test_start_refuses_until_the_jest_config_ignores_the_archive(
        case, monkeypatch, capsys, fake_exec):
    """with-jest smoke (0.12): adding the ignore after --start changed the
    yardstick's jest config bytes, so the session ended not comparable.
    --start refuses until the ignore is in place, and creates no session."""
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    (root / "jest.config.js").write_text("module.exports = {};\n")
    code, lines = _call(monkeypatch, capsys, domain, root, "--start")
    assert code == 2
    assert _next(lines) == (
        "tell-user · optimize: add <rootDir>/tests_archive/ to jest "
        "testPathIgnorePatterns first")
    assert not (_dir(domain, root) / "session.json").exists()


# ------------------------------------------------- J16: tokens follow the session

def test_tokens_follow_the_session(case, fake_exec):
    """J16: the reporter pair rides every session run; coverage tokens only
    ride a full --cov run of phase before/after; nothing rides without one."""
    from ptest import optimize_facts as facts
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    config = _config(root)
    checkout = operations._checkout(config)

    def begin(phase=None, request=None):
        directory = None
        if phase is not None:
            directory = S.directory(domain, checkout, create=True)
            session = S.load(directory)
            if session is None or (phase == "before"
                                   and session.phase != "before"):
                import shutil
                shutil.rmtree(directory, ignore_errors=True)
                directory = S.directory(domain, checkout, create=True)
                S.create(directory, now=time.time(), budget_h=4.0,
                         yardstick=facts.facts_for(
                             C.RunnerKind.JEST).yardstick(config, root),
                         child=None, runner="jest", deps=False)
                session = S.load(directory)
            if session.phase != phase:
                S.save(directory, S.advance(session, phase, now=time.time()))
        request = request or C.RunRequest(mode=C.Mode.FULL, coverage=False)
        ctx = optimize_run.begin(domain, config, request)
        try:
            if jest_adapter.GENERATED.get() is None:
                return (), {}
            return jest_adapter.generated_tokens(config, "full"), dict(
                jest_adapter.generated_env(config))
        finally:
            optimize_run.end_controls(ctx)

    tokens, _env = begin()
    assert tokens == ()
    tokens, _env = begin(
        "before", _full_cov_request())
    assert tokens[0] == "--reporters=default"
    assert tokens[1].endswith(S.JEST_REPORTER_COPY)
    assert ("--coverage", "--coverageReporters=json") == tuple(tokens[2:4])
    assert tokens[4].startswith("--coverageDirectory=")
    assert tokens[5] == "--coverageThreshold={}"
    assert len(tokens) == 6
    assert "--collectCoverageFrom=src/**" not in tokens
    session_dir = _dir(domain, root)
    tokens, env = begin("prune", C.RunRequest(
        mode=C.Mode.SCOPED, argv=("tests/a.test.js",)))
    assert tokens[0] == "--reporters=default"
    assert tokens[1] == f"--reporters={session_dir / S.JEST_REPORTER_COPY}"
    assert len(tokens) == 2
    assert not any(token.startswith("--coverage") for token in tokens)
    assert env[jest_adapter.REPORT_ENV].endswith(".json")
    changed = C.RunRequest(mode=C.Mode.AUTOMATIC, changed_note="some note")
    tokens, _env = begin("prune", changed)
    assert tokens[0] == "--reporters=default"
    assert tokens[1].endswith(S.JEST_REPORTER_COPY)
    assert not any(token.startswith("--coverage") for token in tokens)


# --------------------------------------- J16/R4.5 end to end through a run

@pytest.mark.parametrize("version", JEST_VERSIONS)
def test_full_cov_run_carries_all_tokens_and_measures(
        case, monkeypatch, capsys, fake_exec, version):
    """J16/R4.5 end to end: a --full --cov run in phase before gets the
    reporter pair, the four coverage tokens (replacing coverage_args) and
    the archive look-ahead; the session stores its times and lines and
    moves to prune."""
    domain = case.domain()
    root = _project(case, domain, fake_exec, version=version)
    code, lines = _call(monkeypatch, capsys, domain, root, "--start")
    assert code == 0, lines
    (root / "tests_archive").mkdir(exist_ok=True)
    (root / "tests_archive" / "ARCHIVE.md").write_text(
        "# Archive\n\n"
        "| id | cluster | time | reason | covering test |\n"
        "| --- | --- | --- | --- | --- |\n")
    completed = case.invoke(domain, root, "--full", "--cov", timeout=120)
    assert completed.code == 0, completed.stderr.decode()
    argv = _record(root)
    session_dir = S.directory(
        domain, operations._checkout(_config(root)), create=False)
    assert argv[0] == str(root / "node")
    assert argv[1] == "node_modules/jest/bin/jest.js"
    assert argv[2] == "--maxWorkers=1"
    assert argv[3] == "--reporters=default"
    assert argv[4] == f"--reporters={session_dir / S.JEST_REPORTER_COPY}"
    assert argv[5] == "--coverage"
    assert argv[6] == "--coverageReporters=json"
    assert argv[7].startswith("--coverageDirectory=")
    coverage_dir = Path(argv[7].split("=", 1)[1])
    assert coverage_dir.parent == session_dir
    assert argv[8] == "--coverageThreshold={}"
    assert "--collectCoverageFrom=src/**" not in argv
    lookahead = jest_adapter.archive_pattern(str(root.resolve()))
    assert argv[9:] == ["--", lookahead]
    assert ("measuring coverage for the session (thresholds off)"
            in completed.stderr.decode())
    session = S.load(session_dir)
    assert session.phase == "prune"
    assert session.problem is None
    import json as _json
    times = _json.loads((session_dir / "times.before.json").read_bytes())
    assert times["tests"] == [["tests/a.test.js > adds", "tests/a.test.js", 0.217]]
    assert times["files"] == [["tests/a.test.js", 1.1, 0.217]]
    from ptest import optimize_coverage as cov
    lines_doc, commit = cov.decode_lines(
        S.read_file(session_dir, "before.lines.json"))
    assert lines_doc == {"src/a.js": ((2, 2),)}
    assert commit == support.git(root, "rev-parse", "HEAD").strip()
    leftovers = [path.name for path in session_dir.iterdir()
                 if path.name.startswith("times-") or path.name.startswith("jcov-")]
    assert leftovers == []
    code, lines = _call(monkeypatch, capsys, domain, root,
                        "--done", "prune")
    assert code == 0, lines
    assert S.load(session_dir).phase == "speed"


def test_r45_cov_line_only_with_coverage_tokens(case, fake_exec):
    """R4.5: the session-coverage line prints only when the run gets the
    coverage tokens; any other --cov run keeps the old line."""
    from ptest import progress
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    config = _config(root)
    from ptest import optimize_facts as facts
    directory = S.directory(
        domain, operations._checkout(config), create=True)
    S.create(directory, now=time.time(), budget_h=4.0,
             yardstick=facts.facts_for(C.RunnerKind.JEST).yardstick(
                 config, root),
             child=None, runner="jest", deps=False)
    measuring = C.RunRequest(mode=C.Mode.FULL, coverage=True)
    ctx = optimize_run.begin(domain, config, measuring)
    try:
        assert jest_adapter.GENERATED.get() is not None
        assert jest_adapter.measures_session_coverage(config, "full")
        line = progress.format_session_coverage_measuring()
        assert line == ("ptest: optimize: measuring coverage "
                        "for the session (thresholds off)")
        child_line = progress.format_session_coverage_measuring(child="api")
        assert child_line == ("ptest: api · optimize: measuring coverage "
                              "for the session (thresholds off)")
    finally:
        optimize_run.end_controls(ctx)
    plain = C.RunRequest(mode=C.Mode.SCOPED, argv=("tests/a.test.js",),
                         coverage=True)
    ctx = optimize_run.begin(domain, config, plain)
    try:
        assert not jest_adapter.measures_session_coverage(config, "selected")
    finally:
        optimize_run.end_controls(ctx)


# ------------------------------------------------- R7.5/R6.5: red runs, no data

def _green_result(case, root):
    snap = case.snapshot(head=support.git(root, "rev-parse", "HEAD").strip())
    return case.result(status="passed", exit_code=0, baseline_published=False,
                       input_before=snap, input_after=snap)


def _red_result(case, root):
    snap = case.snapshot(head=support.git(root, "rev-parse", "HEAD").strip())
    return case.result(status="failed", exit_code=1, baseline_published=False,
                       input_before=snap, input_after=snap)


def _jest_env(case, domain, root, fake_exec, *,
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
        S.create(directory, now=time.time(), budget_h=4.0,
                 yardstick=facts.facts_for(
                     C.RunnerKind.JEST).yardstick(config, root),
                 child=None, runner="jest", deps=False)
    return config, directory


def test_red_run_with_failed_test_is_fix_failures(case, fake_exec):
    """R7.5: a red run whose report names a failed test ends fix-failures."""
    domain = case.domain()
    root = _project(
        case, domain, fake_exec,
        tests=[("tests/a.test.js", ["adds"], 5.0, "failed")])
    (root / "node-exit").write_text("1")
    completed = case.invoke(domain, root, "--full", timeout=120)
    assert completed.code == 1, completed.stderr.decode()
    data = json.loads((root / "node-record.json").read_text())
    assert "--reporters=default" not in data["argv"]
    assert data["report_env"] is None
    assert "--maxWorkers=1" in data["argv"]
    assert completed.next_line == (
        "ptest: next: fix-failures ptest · failed (exit 1)")


def test_red_without_failed_test_is_tell_user(case, fake_exec):
    """R7.5: a red measuring run whose report shows no failed test records
    red-no-failed-test and the status ends tell-user."""
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    config, directory = _jest_env(case, domain, root, fake_exec)
    ctx = optimize_run.begin(domain, config, _full_cov_request())
    assert ctx is not None and ctx.raw is not None
    report = {"version": 1, "failedTests": 0, "failedFiles": 0, "files": [{
        "path": str(root / "tests/a.test.js"), "failed": False,
        "start": 1000, "end": 2000, "runtime": 5, "envStart": 900,
        "tests": [{"titles": ["adds"], "status": "passed",
                   "duration": 5.0}]}]}
    Path(ctx.controls.report).write_text(json.dumps(report))
    coverage_dir = Path(ctx.controls.raw)
    coverage_dir.mkdir(parents=True, exist_ok=True)
    (coverage_dir / "coverage-final.json").write_text(json.dumps({
        str(root / "src/a.js"): {
            "path": str(root / "src/a.js"),
            "statementMap": {"0": {"start": {"line": 2, "column": 0},
                                   "end": {"line": 2, "column": 5}}},
            "s": {"0": 1}, "fnMap": {}, "f": {},
            "branchMap": {}, "b": {}}}))
    optimize_run.end_controls(ctx)
    optimize_run.finish(ctx, _red_result(case, root), None)
    assert S.load(directory).problem == "red-no-failed-test"


def test_missing_report_is_no_test_data(case, fake_exec):
    """R6.5: a measuring run without a usable report records no-test-data
    and the status ends report."""
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    config, directory = _jest_env(case, domain, root, fake_exec)
    ctx = optimize_run.begin(domain, config, _full_cov_request())
    assert ctx is not None
    optimize_run.end_controls(ctx)
    optimize_run.finish(ctx, _green_result(case, root), None)
    assert S.load(directory).problem == "no-test-data"


def test_r6_5_and_r7_5_status_lines():
    """R6.5/R7.5: the two problem texts keep their action and exit code."""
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


# --------------------------------------------------------- R11: references

def _speed_session(case, domain, root, fake_exec, *, targets):
    """A crafted speed session with the given target ids."""
    config = _config(root)
    directory = S.directory(domain, operations._checkout(config), create=True)
    from ptest import optimize_facts as facts
    if S.load(directory) is None:
        S.create(directory, now=time.time(), budget_h=4.0,
                 yardstick=facts.facts_for(
                     C.RunnerKind.JEST).yardstick(config, root),
                 child=None, runner="jest", deps=False)
    session = S.load(directory)
    for phase in ("prune", "speed"):
        if session.phase != phase:
            session = S.advance(S.load(directory), phase, now=time.time())
            S.save(directory, session)
    session = S.load(directory)
    S.save(directory, replace(
        session, targets=tuple(S.Target(test_id, test_id.split(" > ")[0], 4.1)
                               for test_id in targets)))
    return directory


def _rewrite_node(root, duration_ms):
    (root / "node").write_text(_node_script(
        tests=[("tests/a.test.js", ["adds"], duration_ms, "passed")],
        sources=[("src/a.js", 2)]))


def test_speed_scoped_pair_records_reference_then_compares(
        case, monkeypatch, capsys, fake_exec):
    """R11: the first scoped run records the reference (needs reference);
    the second compares it (faster, then open)."""
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    target = "tests/a.test.js > adds"
    directory = _speed_session(case, domain, root, fake_exec, targets=[target])
    code, lines = _call(monkeypatch, capsys, domain, root)
    text = "\n".join(lines)
    assert code == 0, lines
    assert "needs reference" in text
    assert "1 of 1 targets open" in text
    _rewrite_node(root, 2000.0)
    completed = case.invoke(domain, root, "tests/a.test.js", timeout=120)
    assert completed.code == 0, completed.stderr.decode()
    argv = _record(root)
    assert argv[3] == "--reporters=default"
    assert argv[4].endswith(S.JEST_REPORTER_COPY)
    assert argv[-1] == f"^{root.resolve()}/tests/a\\.test\\.js$"
    assert "--" in argv
    code, lines = _call(monkeypatch, capsys, domain, root)
    text = "\n".join(lines)
    assert code == 0, lines
    assert "needs reference" not in text
    _rewrite_node(root, 1200.0)
    completed = case.invoke(domain, root, "tests/a.test.js", timeout=120)
    assert completed.code == 0, completed.stderr.decode()
    code, lines = _call(monkeypatch, capsys, domain, root)
    text = "\n".join(lines)
    assert code == 0, lines
    assert "before 4.1 s · reference 2.0 s → now 1.2 s [faster]" in text, text
    # persea smoke (0.12.1): a revert of the speed edit left the target
    # "faster" on a time measured before the revert. Changed bytes = stale.
    test_file = root / "tests/a.test.js"
    test_file.write_text(test_file.read_text() + "\n// reverted\n")
    code, lines = _call(monkeypatch, capsys, domain, root)
    text = "\n".join(lines)
    assert code == 0, lines
    assert "reference 2.0 s → now unknown [open]" in text, text
    _rewrite_node(root, 1900.0)
    completed = case.invoke(domain, root, "tests/a.test.js", timeout=120)
    assert completed.code == 0, completed.stderr.decode()
    code, lines = _call(monkeypatch, capsys, domain, root)
    text = "\n".join(lines)
    assert code == 0, lines
    assert "→ now 1.9 s [open]" in text, text


def test_speed_file_target_shows_overhead(case, monkeypatch, capsys,
                                          fake_exec):
    """R11.4: a file target shows its wall time with the file-overhead label."""
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    directory = _speed_session(case, domain, root, fake_exec,
                               targets=["tests/a.test.js"])
    _rewrite_node(root, 3000.0)
    completed = case.invoke(domain, root, "tests/a.test.js", timeout=120)
    assert completed.code == 0, completed.stderr.decode()
    code, lines = _call(monkeypatch, capsys, domain, root)
    text = "\n".join(lines)
    assert code == 0, lines
    assert "tests/a.test.js (file overhead)" in text, text


# --------------------------------------------------------------- R12: no advice

def test_green_jest_full_run_prints_no_advice_and_writes_no_mark(
        case, fake_exec, capsys):
    """R12: advice is off for jest, so a green full run prints no
    slow-tests line and writes no mark."""
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    config = _config(root)
    from ptest import history as history_mod
    from ptest.history import TestTiming
    slow = tuple(TestTiming("tests/a.test.js > adds",
                            "tests/a.test.js", 0.0, 500.0, 0.0)
                 for _ in range(4))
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


# ------------------------------------------------- after, finish (drive)

def test_finish_counts_an_untouched_target_as_not_attempted(
        case, monkeypatch, capsys, fake_exec):
    """persea smoke (0.12): a target nobody ran has state "needs reference"
    under scoped references (R11.3: it stays open), yet the finish line said
    "0 not attempted" for 39 such targets."""
    domain = case.domain()
    root = _project(case, domain, fake_exec,
                    tests=[("tests/a.test.js", ["adds"], 5000.0, "passed")])
    code, lines = _call(monkeypatch, capsys, domain, root, "--start")
    assert code == 0, lines
    completed = case.invoke(domain, root, "--full", "--cov", timeout=120)
    assert completed.code == 0, completed.stderr.decode()
    code, lines = _call(monkeypatch, capsys, domain, root, "--done", "prune")
    assert code == 0, lines
    assert S.load(_dir(domain, root)).targets, "the 5 s test must be a target"
    support.write_file(root / "NOTES.md", "speed: nothing tried\n")
    support.git(root, "add", "-A")
    support.git(root, "commit", "-qm", "notes")
    code, lines = _call(monkeypatch, capsys, domain, root, "--done", "speed")
    assert code == 0, lines
    completed = case.invoke(domain, root, "--full", "--cov", timeout=120)
    assert completed.code == 0, completed.stderr.decode()
    code, lines = _call(monkeypatch, capsys, domain, root)
    assert code == 0, lines
    targets = [line for line in lines if "targets:" in line]
    assert targets, lines
    assert targets[0].endswith("targets: 0 faster, 0 left slow, 1 not attempted"), targets


def test_after_clean_comparison_finishes(case, monkeypatch, capsys, fake_exec):
    """O9.5/O11.1/F1b: from a real drive (start, before, prune, speed with
    a committed test change, after) a clean comparison finishes the
    session; the session files go and the mark stays unset (R12)."""
    domain = case.domain()
    root = _project(case, domain, fake_exec)
    code, lines = _call(monkeypatch, capsys, domain, root, "--start")
    assert code == 0, lines
    completed = case.invoke(domain, root, "--full", "--cov", timeout=120)
    assert completed.code == 0, completed.stderr.decode()
    code, lines = _call(monkeypatch, capsys, domain, root,
                        "--done", "prune")
    assert code == 0, lines
    assert S.load(_dir(domain, root)).phase == "speed"
    support.write_file(root / "tests/a.test.js",
                       "test('adds', () => {});\ntest('adds again', () => {});\n")
    support.git(root, "add", "-A")
    support.git(root, "commit", "-qm", "speed")
    code, lines = _call(monkeypatch, capsys, domain, root,
                        "--done", "speed")
    assert code == 0, lines
    assert _next(lines) == ("run ptest --full --cov · "
                            "optimize: measure the suite after the changes")
    directory = _dir(domain, root)
    assert S.load(directory).phase == "after"
    completed = case.invoke(domain, root, "--full", "--cov", timeout=120)
    assert completed.code == 0, completed.stderr.decode()
    code, lines = _call(monkeypatch, capsys, domain, root)
    assert code == 0, lines
    assert _next(lines) == ("tell-user · optimize finished: nothing archived, "
                            "review the commits")
    assert any("coverage: no covered line lost" in line for line in lines)
    assert not (directory / "session.json").exists()
    # R12: no advice for jest, and no mark either.
    assert S.read_mark(directory) is None
