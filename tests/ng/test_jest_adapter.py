"""Jest command preparation contracts (spec 0.12.0, J1/J4/J7/J16/J20 adapter half).

``kind = "jest"`` executes through the project-local Jest CLI:
``node node_modules/jest/bin/jest.js <generated> <args> [<full_args>]
[<coverage_args>] [<literal scope tokens>] [-- <patterns>]``. ptest claims
no per-test results; the Jest exit code is the outcome.
"""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from ptest import contracts as C
from ptest.adapters import jest as jest_adapter
from ptest.runners import adapter_for

RUN_ID = "12" * 16
NONCE = "34" * 32


def _grant(slots: int = 1) -> C.Grant:
    return C.Grant(run_id=RUN_ID, nonce=NONCE, slots=slots, memory_estimate_mb=None,
                   reserved_memory_mb=None, generation=0, domain_id="56" * 16)


def _attempt(workers: int = 1) -> C.AttemptIdentity:
    return C.AttemptIdentity(run_id=RUN_ID, attempt_id="a001",
                             resource_prefix="pt_checkout_run_a001_w000", worker_count=workers)


def _install(root: Path, version: str = "29.7.0") -> None:
    entry = root / "node_modules" / "jest" / "bin" / "jest.js"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("// installed\n", encoding="utf-8")
    (root / "node_modules" / "jest" / "package.json").write_text(
        json.dumps({"name": "jest", "version": version}), encoding="utf-8")
    (root / "package.json").write_text(
        json.dumps({"name": "proj"}), encoding="utf-8")


def _config(case, root=None, **overrides):
    base = Path(root) if root is not None else case.base
    _install(base)
    config = case.config(runner_kind="jest", config_path=base / "ptest.toml")
    runner = replace(config.runner, launcher=("node",))
    if overrides:
        runner = replace(runner, **overrides)
    return replace(config, runner=runner)


def _plan(execution="scoped"):
    mode = C.Mode.FULL if execution == "full" else C.Mode.SCOPED
    return C.Plan(mode=mode, execution=execution, files=())


@pytest.fixture(autouse=True)
def _reset_context():
    token_generated = jest_adapter.GENERATED.set(None)
    token_decision = jest_adapter.DECISION.set(jest_adapter._UNSET)
    yield
    jest_adapter.GENERATED.reset(token_generated)
    jest_adapter.DECISION.reset(token_decision)


# --- J1: registry and version floor ------------------------------------------


def test_jest_entry_literal_is_stable():
    assert jest_adapter.JEST_ENTRY == "node_modules/jest/bin/jest.js"
    assert jest_adapter.MIN_MAJOR == 29


def test_registry_has_jest_in_runner_kind_order(case):
    adapter = adapter_for("jest")
    assert adapter.kind is C.RunnerKind.JEST
    assert adapter_for(C.RunnerKind.JEST) is adapter
    from ptest.runners import registered_kinds
    assert registered_kinds() == tuple(C.RunnerKind)
    assert [kind.value for kind in registered_kinds()] == [
        "pytest", "vitest", "jest", "go", "cargo", "command"]
    assert adapter.mode_for_automatic() == "full"
    assert adapter.caps_natively is True
    assert adapter.capped_note == jest_adapter.JEST_CAPPED_NOTE
    assert adapter.exclusive_note == jest_adapter.JEST_EXCLUSIVE_NOTE
    assert adapter_for("command").caps_natively is False


def test_runner_config_scope_argv_is_jest_only(case):
    with pytest.raises(ValueError, match="scope_argv is supported for jest only"):
        C.RunnerConfig(kind=C.RunnerKind.PYTEST, launcher=("python",),
                       test_roots=("tests",), scope_argv=("a",))
    config = _config(case, scope_argv=("src/a.test.js",))
    assert config.runner.scope_argv == ("src/a.test.js",)


def test_old_jest_is_refused(case):
    _install(case.base, version="28.1.3")
    config = case.config(runner_kind="jest", config_path=case.base / "ptest.toml")
    config = replace(config, runner=replace(config.runner, launcher=("node",)))

    with pytest.raises(C.Problem, match=r"native-config-invalid: jest 29 or later is needed \(found 28\.1\.3\)"):
        jest_adapter.prepare(config, _plan("scoped"), _grant(), _attempt())


def test_unreadable_jest_version_is_refused(case):
    entry = case.base / "node_modules" / "jest" / "bin" / "jest.js"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("// installed\n", encoding="utf-8")
    config = case.config(runner_kind="jest", config_path=case.base / "ptest.toml")
    config = replace(config, runner=replace(config.runner, launcher=("node",)))

    with pytest.raises(C.Problem, match=r"native-config-invalid: jest 29 or later is needed \(found unknown\)"):
        jest_adapter.prepare(config, _plan("scoped"), _grant(), _attempt())


def test_command_kind_is_unchanged(case):
    adapter = adapter_for("command")
    assert adapter.caps_natively is False
    assert adapter.requires_exclusive(case.config(
        runner_kind="command", config_path=case.base / "ptest.toml")) is True


# --- J4: argv -----------------------------------------------------------------


def test_full_plan_argv_order_with_full_args_and_requested_coverage(case):
    config = _config(
        case, args=("--testTimeout=10000",), full_args=("--ci",),
        coverage_args=("--coverage",), coverage_requested=True)
    prepared = jest_adapter.prepare(config, _plan("full"), _grant(), _attempt())

    assert prepared.argv == (
        "node", jest_adapter.JEST_ENTRY, "--maxWorkers=1",
        "--testTimeout=10000", "--ci", "--coverage")
    assert prepared.cwd == case.base.resolve()
    assert prepared.env_updates == ()
    assert prepared.summary.generated_options == ("--maxWorkers=1",)
    assert prepared.summary.provenance == ("jest-capped-command",)
    assert prepared.capability.execution is C.ExecutionTier.BOUNDED_NATIVE
    assert prepared.capability.limitations[0].message == jest_adapter.JEST_CAPPED_NOTE
    # Generated tokens never leak into the configured args.
    assert config.runner.args == ("--testTimeout=10000",)


def test_no_config_source_is_capped_at_the_grant(case):
    _install(case.base)
    config = case.config(runner_kind="jest", config_path=case.base / "ptest.toml")
    config = replace(config, runner=replace(config.runner, launcher=("node",)))

    assert jest_adapter.bound(config) == jest_adapter.JestBound(limit=None)
    assert jest_adapter.requires_exclusive(config) is False
    prepared = jest_adapter.prepare(config, _plan("scoped"), _grant(slots=8), _attempt())
    assert prepared.argv[:3] == ("node", jest_adapter.JEST_ENTRY, "--maxWorkers=8")


def test_scoped_file_argv_is_an_exact_anchored_pattern(case):
    (case.base / "src").mkdir(exist_ok=True)
    target = case.base / "src" / "a.test.js"
    target.write_text("test('x', () => {})\n", encoding="utf-8")
    config = _config(case, scope_argv=("src/a.test.js",))
    prepared = jest_adapter.prepare(config, _plan("scoped"), _grant(), _attempt())

    root = str(case.base.resolve())
    escaped = jest_adapter.escape_pattern(root)
    assert prepared.argv == (
        "node", jest_adapter.JEST_ENTRY, "--maxWorkers=1", "--",
        "^" + escaped + "/" + jest_adapter.escape_pattern("src/a.test.js") + "$")


def test_scoped_directory_argv_matches_everything_below(case):
    (case.base / "src").mkdir(exist_ok=True)
    config = _config(case, scope_argv=("src",))
    prepared = jest_adapter.prepare(config, _plan("scoped"), _grant(), _attempt())

    root = str(case.base.resolve())
    assert prepared.argv == (
        "node", jest_adapter.JEST_ENTRY, "--maxWorkers=1", "--",
        "^" + jest_adapter.escape_pattern(root) + "/"
        + jest_adapter.escape_pattern("src") + "/")


def test_dot_scope_gives_no_pattern(case):
    config = _config(case, scope_argv=(".", "src/a.test.js"))
    prepared = jest_adapter.prepare(config, _plan("scoped"), _grant(), _attempt())

    assert prepared.argv == ("node", jest_adapter.JEST_ENTRY, "--maxWorkers=1")


def test_mixed_literal_tokens_stay_typed_before_patterns(case):
    (case.base / "src").mkdir(exist_ok=True)
    (case.base / "src" / "a.test.js").write_text("x", encoding="utf-8")
    config = _config(case, scope_argv=("src/a.test.js", "-t", "adds"))
    prepared = jest_adapter.prepare(config, _plan("scoped"), _grant(), _attempt())

    root = str(case.base.resolve())
    assert prepared.argv == (
        "node", jest_adapter.JEST_ENTRY, "--maxWorkers=1", "-t", "adds", "--",
        "^" + jest_adapter.escape_pattern(root) + "/"
        + jest_adapter.escape_pattern("src/a.test.js") + "$")


def test_missing_entry_message_names_install(case):
    (case.base / "package.json").write_text("{}", encoding="utf-8")
    (case.base / "package-lock.json").write_text("{}", encoding="utf-8")
    config = case.config(runner_kind="jest", config_path=case.base / "ptest.toml")
    config = replace(config, runner=replace(config.runner, launcher=("node",)))

    with pytest.raises(C.Problem, match=r"native-config-invalid: jest is not installed \(node_modules/jest/bin/jest\.js is missing\): run npm ci, or declare it as \[setup\] in \.ptest\.toml"):
        jest_adapter.prepare(config, _plan("scoped"), _grant(), _attempt())


def test_plan_files_are_refused(case):
    config = _config(case)
    plan = C.Plan(mode=C.Mode.SCOPED, execution="scoped", files=("tests/a.test.js",))

    with pytest.raises(C.Problem, match="plan.files"):
        jest_adapter.prepare(config, plan, _grant(), _attempt())


# --- J7: bound ----------------------------------------------------------------


def _bounded_config(case, config_text, **overrides):
    base = case.base
    _install(base)
    (base / "jest.config.js").write_text(config_text, encoding="utf-8")
    config = case.config(runner_kind="jest", config_path=base / "ptest.toml")
    runner = replace(config.runner, launcher=("node",), **overrides)
    return replace(config, runner=runner)


def test_config_max_workers_is_capped_never_raised(case):
    config = _bounded_config(case, "module.exports = {maxWorkers: 2};")
    prepared = jest_adapter.prepare(config, _plan("full"), _grant(slots=8), _attempt())

    assert prepared.argv[:3] == ("node", jest_adapter.JEST_ENTRY, "--maxWorkers=2")
    assert prepared.summary.generated_options == ("--maxWorkers=2",)
    assert prepared.summary.provenance == ("jest-capped-command",)
    assert prepared.capability.execution is C.ExecutionTier.BOUNDED_NATIVE
    assert prepared.capability.limitations[0].message == jest_adapter.JEST_CAPPED_NOTE


def test_bound_returns_limit_or_none(case):
    assert jest_adapter.bound(_bounded_config(case, "module.exports = {};")).limit is None
    assert jest_adapter.bound(
        _bounded_config(case, "module.exports = {maxWorkers: 4};")).limit == 4


@pytest.mark.parametrize("args", [
    ("--maxWorkers=2",), ("-w",), ("--runInBand",), ("-i",),
    ("--config=x",), ("-c",), ("--rootDir=x",), ("--projects",),
    ("--selectProjects",), ("--ignoreProjects",),
])
def test_worker_owning_runner_args_stay_exclusive(case, args):
    config = _bounded_config(case, "module.exports = {maxWorkers: 4};", args=args)

    assert jest_adapter.bound(config) is None
    prepared = jest_adapter.prepare(config, _plan("scoped"), _grant(slots=8), _attempt())
    # The project's own tokens pass through untouched; ptest adds nothing.
    for token in args:
        assert token in prepared.argv
    assert prepared.summary.generated_options == ()
    assert prepared.summary.provenance == ("jest-exclusive-command",)
    assert prepared.capability.execution is C.ExecutionTier.EXCLUSIVE_COMMAND


@pytest.mark.parametrize("config_text", [
    "module.exports = {projects: ['a']};",
    "module.exports = {preset: 'ts-jest'};",
    "const createJestConfig = require('next/jest');\nmodule.exports = {};",
    "import base from 'shared-config';\nmodule.exports = {...base};",
    "module.exports = {maxWorkers: '50%'};",
    "module.exports = {maxWorkers: 2 + 2};",
])
def test_unknown_config_forms_stay_exclusive(case, config_text):
    config = _bounded_config(case, config_text)

    assert jest_adapter.bound(config) is None
    assert jest_adapter.requires_exclusive(config) is True


def test_two_config_sources_stay_exclusive(case):
    _install(case.base)
    (case.base / "jest.config.js").write_text("module.exports = {};\n", encoding="utf-8")
    (case.base / "jest.config.ts").write_text("export default {};\n", encoding="utf-8")
    config = case.config(runner_kind="jest", config_path=case.base / "ptest.toml")
    config = replace(config, runner=replace(config.runner, launcher=("node",)))

    assert jest_adapter.bound(config) is None


def test_unreadable_version_and_missing_package_json_stay_exclusive(case):
    entry = case.base / "node_modules" / "jest" / "bin" / "jest.js"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("// installed\n", encoding="utf-8")
    config = case.config(runner_kind="jest", config_path=case.base / "ptest.toml")
    config = replace(config, runner=replace(config.runner, launcher=("node",)))

    assert jest_adapter.bound(config) is None
    assert jest_adapter.requires_exclusive(config) is True


def test_decision_context_overrides_bound(case):
    config = _bounded_config(case, "module.exports = {maxWorkers: 4};")
    token = jest_adapter.DECISION.set(jest_adapter.JestBound(limit=3))
    try:
        prepared = jest_adapter.prepare(config, _plan("scoped"), _grant(slots=8), _attempt())
    finally:
        jest_adapter.DECISION.reset(token)

    assert "--maxWorkers=3" in prepared.argv


# --- J16: generated controls ----------------------------------------------------


def _controls_config(case, controls, **overrides):
    config = _config(case, **overrides)
    jest_adapter.GENERATED.set(controls)
    return config


def _session(case):
    session = case.base / "S"
    session.mkdir(exist_ok=True)
    return str(session)


def test_reporter_tokens_and_env(case):
    session = _session(case)
    reporter = session + "/ptest-jest-reporter.cjs"
    report = session + "/times-" + "ab" * 16 + ".json"
    config = _controls_config(
        case, jest_adapter.GeneratedControls(
            session_dir=session, reporter_path=reporter, report_path=report))

    assert jest_adapter.generated_tokens(config, "scoped") == (
        "--reporters=default", "--reporters=" + reporter)
    assert jest_adapter.generated_env(config) == ((jest_adapter.REPORT_ENV, report),)
    prepared = jest_adapter.prepare(config, _plan("scoped"), _grant(), _attempt())
    assert ("--reporters=default", "--reporters=" + reporter) == tuple(prepared.argv[3:5])
    assert prepared.env_updates == ((jest_adapter.REPORT_ENV, report),)


def test_measuring_full_run_replaces_coverage_args(case):
    session = _session(case)
    coverage = session + "/jcov-" + "cd" * 16
    reporter = session + "/ptest-jest-reporter.cjs"
    report = session + "/times-" + "ab" * 16 + ".json"
    config = _controls_config(
        case, jest_adapter.GeneratedControls(
            session_dir=session, reporter_path=reporter, report_path=report,
            coverage_dir=coverage),
        coverage_args=("--coverage",), coverage_requested=True)

    tokens = jest_adapter.generated_tokens(config, "full")
    assert tokens == (
        "--reporters=default", "--reporters=" + reporter,
        "--coverage", "--coverageReporters=json",
        "--coverageDirectory=" + coverage, "--coverageThreshold={}")
    assert jest_adapter.generated_tokens(config, "scoped") == (
        "--reporters=default", "--reporters=" + reporter)
    assert jest_adapter.measures_session_coverage(config, "full") is True
    assert jest_adapter.measures_session_coverage(config, "scoped") is False
    prepared = jest_adapter.prepare(config, _plan("full"), _grant(), _attempt())
    assert prepared.argv.count("--coverage") == 1
    assert "--coverageThreshold={}" in prepared.argv
    assert jest_adapter.requested_coverage(config) == ("--coverage",)
    assert jest_adapter.measures_coverage(config, "full") is True


def test_scoped_run_with_coverage_dir_gets_no_coverage_tokens(case):
    session = _session(case)
    coverage = session + "/jcov-" + "cd" * 16
    reporter = session + "/ptest-jest-reporter.cjs"
    report = session + "/times-" + "ab" * 16 + ".json"
    config = _controls_config(
        case, jest_adapter.GeneratedControls(
            session_dir=session, reporter_path=reporter, report_path=report,
            coverage_dir=coverage))

    assert jest_adapter.generated_tokens(config, "scoped") == (
        "--reporters=default", "--reporters=" + reporter)


@pytest.mark.parametrize("controls", [
    {"session_dir": "/nope", "reporter_path": "relative.js",
     "report_path": "/nope/report.json"},
    {"session_dir": "/nope", "reporter_path": "/nope/../evil.js",
     "report_path": "/nope/report.json"},
    {"session_dir": "/nope", "reporter_path": "/nope/reporter.cjs",
     "report_path": None},
    {"session_dir": "/nope", "reporter_path": None,
     "report_path": "/nope/report.json"},
    {"session_dir": "/nope", "reporter_path": "/nope/reporter.cjs",
     "report_path": "/nope/report.json", "coverage_dir": "/nope"},
    {"session_dir": "/nope", "reporter_path": None,
     "report_path": None, "coverage_dir": "/nope/cov"},
    {"reporter_path": "/s/reporter.cjs", "report_path": "/s/report.json"},
])
def test_generated_path_validation(case, controls):
    _install(case.base)
    config = case.config(runner_kind="jest", config_path=case.base / "ptest.toml")
    config = replace(config, runner=replace(config.runner, launcher=("node",)))
    jest_adapter.GENERATED.set(jest_adapter.GeneratedControls(**controls))

    with pytest.raises(C.Problem, match="native-config-invalid"):
        jest_adapter.generated_tokens(config, "full")


def test_generated_tokens_never_in_config_args(case):
    session = _session(case)
    config = _controls_config(
        case, jest_adapter.GeneratedControls(session_dir=session, hide_archive=True))

    assert config.runner.args == ()
    assert jest_adapter.generated_tokens(config, "full") == ()


# --- J20: archive ----------------------------------------------------------------


def test_config_ignores_archive_table(case):
    _install(case.base)
    assert jest_adapter.config_ignores_archive(case.base) is False
    (case.base / "jest.config.js").write_text(
        "module.exports = {testPathIgnorePatterns: ['<rootDir>/tests_archive/']};\n",
        encoding="utf-8")
    assert jest_adapter.config_ignores_archive(case.base) is True


def test_config_ignores_archive_package_json_key(case):
    _install(case.base)
    (case.base / "package.json").write_text(
        json.dumps({"jest": {"testPathIgnorePatterns": ["tests_archive/"]}}),
        encoding="utf-8")
    assert jest_adapter.config_ignores_archive(case.base) is True


def test_config_ignores_archive_comment_only_and_two_sources(case):
    _install(case.base)
    (case.base / "jest.config.js").write_text(
        "// testPathIgnorePatterns tests_archive\nmodule.exports = {};\n",
        encoding="utf-8")
    assert jest_adapter.config_ignores_archive(case.base) is False
    (case.base / "jest.config.json").write_text(
        json.dumps({"testPathIgnorePatterns": ["tests_archive/"]}),
        encoding="utf-8")
    assert jest_adapter.config_ignores_archive(case.base) is False


def test_archive_lookahead_added_only_with_hide_archive_and_no_tail(case):
    session = _session(case)
    config = _controls_config(
        case, jest_adapter.GeneratedControls(session_dir=session, hide_archive=True))
    prepared = jest_adapter.prepare(config, _plan("scoped"), _grant(), _attempt())

    assert prepared.argv[-2:] == ("--", jest_adapter.archive_pattern(str(case.base.resolve())))


def test_archive_lookahead_exact_for_regex_root(tmp_path):
    root = tmp_path / "my proj+v1"
    root.mkdir()
    _install(root)
    config = C.Config(
        runner=C.RunnerConfig(kind=C.RunnerKind.JEST, launcher=("node",),
                              test_roots=("tests",)),
        setup=None, resources=C.ResourceConfig(),
        selection=C.SelectionPolicy(enabled=False, closed_inputs=False),
        project_id="ab" * 16, config_path=root / "ptest.toml")
    jest_adapter.GENERATED.set(jest_adapter.GeneratedControls(
        session_dir=str(root), hide_archive=True))
    plan = C.Plan(mode=C.Mode.SCOPED, execution="scoped", files=())
    grant = _grant()
    attempt = _attempt()

    prepared = jest_adapter.prepare(config, plan, grant, attempt)

    assert prepared.argv[-1] == jest_adapter.archive_pattern(str(root.resolve()))
    assert prepared.argv[-1] == (
        "^(?!(?:"
        + jest_adapter.escape_pattern(str(root.resolve()))
        + "/|(?:\\.\\./)*)tests_archive/)")
    assert "\\+" in prepared.argv[-1]


@pytest.mark.parametrize("flag", ["--changedSince=abc", "--onlyChanged", "-o", "--lastCommit=abc"])
def test_archive_hide_with_changed_flag_is_refused(case, flag):
    session = _session(case)
    config = _controls_config(
        case, jest_adapter.GeneratedControls(session_dir=session, hide_archive=True),
        scope_argv=(flag,))

    with pytest.raises(C.Problem, match=r"native-config-invalid: jest cannot hide tests_archive/ from .*; add it to testPathIgnorePatterns in the jest config"):
        jest_adapter.prepare(config, _plan("scoped"), _grant(), _attempt())


def test_archive_hide_with_config_ignore_passes_changed_through(case):
    session = _session(case)
    (case.base / "jest.config.js").write_text(
        "module.exports = {testPathIgnorePatterns: ['tests_archive/']};\n",
        encoding="utf-8")
    config = _controls_config(
        case, jest_adapter.GeneratedControls(session_dir=session, hide_archive=True),
        scope_argv=("--changedSince=abc",))
    prepared = jest_adapter.prepare(config, _plan("scoped"), _grant(), _attempt())

    assert "--changedSince=abc" in prepared.argv
    assert not any("tests_archive" in token for token in prepared.argv)
