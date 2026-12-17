"""Jest execution wiring through operations (J4, J7, J8/J9, J10, J11, J12).

End-to-end runs use a fake ``node`` (a Python script as the launcher target,
as the vitest tests do) recording argv/cwd; unit tests pin the private
effective config, the command summary and the static test count.
"""
from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from ptest import contracts as C
from ptest import operations
from ptest.adapters import jest as jest_adapter


def _install_jest_entry(root: Path, version: str = "29.7.0") -> None:
    """What `npm install` leaves behind: the entry ptest launches."""
    entry = root / "node_modules" / "jest" / "bin" / "jest.js"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("// fake jest\n", encoding="utf-8")
    (root / "node_modules" / "jest" / "package.json").write_text(
        json.dumps({"name": "jest", "version": version}), encoding="utf-8")
    (root / "package.json").write_text(
        json.dumps({"name": "proj"}), encoding="utf-8")


def _jest_project(case, domain, fake_exec_node, *, args=(), full_args=(),
                  coverage_args=(), workers=1):
    root = case.project(domain, kind="jest")
    node = str(fake_exec_node(root))
    _install_jest_entry(root)
    project_id = (root / ".ptest.toml").read_text(encoding="utf-8").split(
        'project_id = "', 1
    )[1].split('"', 1)[0]
    config = (
        "version = 1\n"
        f'project_id = "{project_id}"\n'
        "[runner]\n"
        f"launcher = {json.dumps([node])}\n"
        f"args = {json.dumps(list(args))}\n"
        f"full_args = {json.dumps(list(full_args))}\n"
        f"coverage_args = {json.dumps(list(coverage_args))}\n"
        'kind = "jest"\n'
        'test_roots = ["."]\n'
        f"workers = {workers}\n"
        'lifecycle = "cooperative-process-group"\n'
    )
    (root / ".ptest.toml").write_text(config, encoding="utf-8")
    return root


def _node_record(root: Path) -> dict:
    return json.loads((root / "node-record.json").read_text(encoding="utf-8"))


def _run_data(completed):
    assert completed.result is not None
    assert completed.result["kind"] == "run"
    assert completed.result["error"] is None
    return completed.result["data"]


def _jest_config(case, root=None, **overrides):
    base = Path(root) if root is not None else case.base
    runner = C.RunnerConfig(
        kind=C.RunnerKind.JEST, launcher=("node",), args=(), full_args=(),
        test_roots=(".",), workers=1, lifecycle="cooperative-process-group")
    if overrides:
        runner = replace(runner, **overrides)
    config = case.config(runner=runner)
    return replace(config, checkout=None)


# --- J4: exact argv ------------------------------------------------------------

def test_jest_scoped_file_argv_is_exact(case, fake_exec_node):
    domain = case.domain()
    root = _jest_project(case, domain, fake_exec_node)

    completed = case.invoke(domain, root, "--", "src/a.test.ts", timeout=20)

    assert completed.code == 0
    record = _node_record(root)
    assert record["argv"][0] == str(root / "node")
    assert record["argv"][1:] == [
        "node_modules/jest/bin/jest.js", "--maxWorkers=1",
        "--", "^" + str(root) + "/src/a\\.test\\.ts$"]
    assert record["cwd"] == str(root)
    result = _run_data(completed)
    assert result["status"] == "passed"
    assert result["plan"]["execution"] == "scoped"


def test_jest_scoped_slug_path_becomes_one_exact_pattern(
        case, fake_exec_node):
    domain = case.domain()
    root = _jest_project(case, domain, fake_exec_node)
    target = root / "app" / "[slug]" / "page.test.tsx"
    target.parent.mkdir(parents=True)
    target.write_text("it('x', () => {});\n", encoding="utf-8")

    completed = case.invoke(
        domain, root, "--", "app/[slug]/page.test.tsx", timeout=20)

    assert completed.code == 0
    record = _node_record(root)
    tail = record["argv"][record["argv"].index("--") + 1:]
    assert tail == ["^" + str(root) + "/app/\\[slug\\]/page\\.test\\.tsx$"]


def test_jest_scoped_dot_has_no_pattern(tmp_path):
    # A "." scope (built by the jest_all and folder routes, never typed)
    # translates to no pattern: no "--" separator reaches argv.
    from ptest import config as config_api

    root = tmp_path / "proj"
    root.mkdir()
    (root / ".ptest.toml").write_text(
        "version = 1\n"
        'project_id = "ab1234567890ab1234567890ab123456"\n'
        "[runner]\n"
        'kind = "jest"\n'
        'launcher = ["node"]\n'
        "args = []\n"
        'test_roots = ["."]\n'
        "workers = 1\n"
        'lifecycle = "cooperative-process-group"\n',
        encoding="utf-8")
    _install_jest_entry(root)
    resolution = config_api.resolve_config(root)
    assert resolution.problem is None
    config = replace(resolution.config,
                     runner=replace(resolution.config.runner,
                                    scope_argv=(".",)))
    plan = C.Plan(mode=C.Mode.SCOPED, execution="scoped")
    grant = C.Grant(run_id="12" * 16, nonce="34" * 32, slots=1,
                    memory_estimate_mb=None, reserved_memory_mb=None,
                    generation=0, domain_id="56" * 16)
    attempt = C.AttemptIdentity(
        run_id="12" * 16, attempt_id="a001",
        resource_prefix="pt_checkout_run_a001_w000", worker_count=1)

    prepared = jest_adapter.prepare(config, plan, grant, attempt)

    assert "--" not in prepared.argv
    assert prepared.argv[1] == "node_modules/jest/bin/jest.js"


def test_jest_full_appends_full_args(case, fake_exec_node):
    domain = case.domain()
    root = _jest_project(case, domain, fake_exec_node,
                         args=("--silent",), full_args=("--ci",))

    completed = case.invoke(domain, root, timeout=20)

    assert completed.code == 0
    record = _node_record(root)
    assert record["argv"][1:] == ["node_modules/jest/bin/jest.js",
                                  "--maxWorkers=1",
                                  "--silent", "--ci"]
    assert _run_data(completed)["plan"]["execution"] == "full"


def test_jest_scope_never_in_args_or_summary(case):
    config = _jest_config(case)
    request = C.RunRequest(mode=C.Mode.SCOPED, argv=("src/a.test.ts",))
    plan = C.Plan(mode=C.Mode.SCOPED, execution="scoped")

    effective = operations._effective_config(
        config, request, plan,
        C.Grant(run_id="12" * 16, nonce="34" * 32, slots=1,
                memory_estimate_mb=None, reserved_memory_mb=None,
                generation=0, domain_id="56" * 16))

    assert effective.runner.args == ()
    assert effective.runner.scope_argv == ("src/a.test.ts",)
    summary = operations._summary(config, plan, request, 1)
    # The redacted command summary is the compatibility record: the caller
    # scope must not widen it (launcher only, no scope token).
    assert summary.argument_count == 1
    assert summary.generated_options == ()


def test_jest_without_install_is_refused_before_node(
        case, fake_exec_node):
    domain = case.domain()
    root = _jest_project(case, domain, fake_exec_node)
    shutil.rmtree(root / "node_modules")
    (root / "pnpm-lock.yaml").write_text(
        "lockfileVersion: '9.0'\n", encoding="utf-8")

    completed = case.invoke(domain, root, "--", "src/a.test.ts", timeout=20)

    assert completed.code == 2
    assert b"jest is not installed" in completed.stderr
    assert b"node_modules/jest/bin/jest.js is missing" in completed.stderr
    assert not (root / "node-record.json").exists()


# --- J7: adapter-owned bound decision ------------------------------------------

def test_jest_bounded_caps_workers_at_project_limit(
        case, fake_exec_node):
    domain = case.domain(slots=4)
    root = _jest_project(case, domain, fake_exec_node, workers=8)
    (root / "jest.config.js").write_text(
        "module.exports = {maxWorkers: 2};\n", encoding="utf-8")

    completed = case.invoke(domain, root, "-v", "--", "src/a.test.ts",
                            timeout=20)

    assert completed.code == 0
    record = _node_record(root)
    assert "--maxWorkers=2" in record["argv"]
    assert b"grant: 2 slots" in completed.stderr


def test_jest_prepare_caps_grant_at_project_limit(tmp_path):
    from ptest import config as config_api

    root = tmp_path / "proj"
    root.mkdir()
    (root / ".ptest.toml").write_text(
        "version = 1\n"
        'project_id = "ab1234567890ab1234567890ab123456"\n'
        "[runner]\n"
        'kind = "jest"\n'
        'launcher = ["node"]\n'
        "args = []\n"
        'test_roots = ["."]\n'
        "workers = 1\n"
        'lifecycle = "cooperative-process-group"\n',
        encoding="utf-8")
    _install_jest_entry(root)
    (root / "jest.config.js").write_text(
        "module.exports = {maxWorkers: 2};\n", encoding="utf-8")
    resolution = config_api.resolve_config(root)
    assert resolution.problem is None
    config = resolution.config
    plan = C.Plan(mode=C.Mode.SCOPED, execution="scoped")
    grant = C.Grant(run_id="12" * 16, nonce="34" * 32, slots=4,
                    memory_estimate_mb=None, reserved_memory_mb=None,
                    generation=0, domain_id="56" * 16)
    attempt = C.AttemptIdentity(
        run_id="12" * 16, attempt_id="a001",
        resource_prefix="pt_checkout_run_a001_w000", worker_count=4)

    prepared = jest_adapter.prepare(config, plan, grant, attempt)

    assert "--maxWorkers=2" in prepared.argv


def test_jest_unknown_config_stays_exclusive_without_worker_token(
        case, fake_exec_node):
    domain = case.domain()
    root = _jest_project(case, domain, fake_exec_node)
    (root / "jest.config.js").write_text(
        "const extra = require('./extra.js');\n"
        "module.exports = {maxWorkers: extra};\n",
        encoding="utf-8")

    completed = case.invoke(domain, root, "--", "src/a.test.ts", timeout=20)

    assert completed.code == 0
    record = _node_record(root)
    assert not [token for token in record["argv"]
                if token.startswith("--maxWorkers")]


def test_jest_status_capability_names_bounded_tier_and_note(
        tmp_path, case):
    from ptest import cli
    from ptest import config as config_api

    root = tmp_path / "proj"
    root.mkdir()
    node = "node"
    (root / ".ptest.toml").write_text(
        "version = 1\n"
        'project_id = "ab1234567890ab1234567890ab123456"\n'
        "[runner]\n"
        'kind = "jest"\n'
        f'launcher = ["{node}"]\n'
        "args = []\n"
        'test_roots = ["."]\n'
        "workers = 1\n"
        'lifecycle = "cooperative-process-group"\n',
        encoding="utf-8")
    _install_jest_entry(root)
    resolution = config_api.resolve_config(root)
    assert resolution.problem is None

    payload = cli._where_payload(resolution, None)

    assert payload["capability"]["execution"] == "bounded_native"
    assert payload["capability"]["limitations"] == [{
        "code": "unsupported-capability",
        "message": jest_adapter.JEST_CAPPED_NOTE,
        "paths": []}]


def test_jest_status_capability_names_exclusive_tier_and_note(
        tmp_path, case):
    from ptest import cli
    from ptest import config as config_api

    root = tmp_path / "proj"
    root.mkdir()
    (root / ".ptest.toml").write_text(
        "version = 1\n"
        'project_id = "ab1234567890ab1234567890ab123456"\n'
        "[runner]\n"
        'kind = "jest"\n'
        'launcher = ["node"]\n'
        "args = []\n"
        'test_roots = ["."]\n'
        "workers = 1\n"
        'lifecycle = "cooperative-process-group"\n',
        encoding="utf-8")
    _install_jest_entry(root)
    (root / "jest.config.js").write_text(
        "const extra = require('./extra.js');\n"
        "module.exports = {maxWorkers: extra};\n",
        encoding="utf-8")
    resolution = config_api.resolve_config(root)
    assert resolution.problem is None

    payload = cli._where_payload(resolution, None)

    assert payload["capability"]["execution"] == "exclusive_command"
    assert payload["capability"]["limitations"] == [{
        "code": "unsupported-capability",
        "message": jest_adapter.JEST_EXCLUSIVE_NOTE,
        "paths": []}]


def test_jest_recommendation_suite_reports_jest_identity():
    from ptest import cli

    packet = types_packet("jest")
    identities = cli._recommendation_suite_identities([packet])

    assert identities == (("jest", "resolved", "resolved"),)


def types_packet(kind):
    import types
    return types.SimpleNamespace(
        runner_kind=kind,
        context=types.SimpleNamespace(config_status="resolved",
                                      suite_profiles=()))


# --- J8/J9: exit status ---------------------------------------------------------

def test_jest_failure_preserves_native_exit(case, fake_exec_node):
    domain = case.domain()
    root = _jest_project(case, domain, fake_exec_node)
    (root / "node-exit").write_text("1", encoding="utf-8")

    completed = case.invoke(domain, root, "--", "src/a.test.ts", timeout=20)

    assert completed.code == 1
    result = _run_data(completed)
    assert result["status"] == "failed"
    assert result["runner_exit_code"] == 1
    assert "fix-failures" in completed.next_line


def test_jest_all_lookahead_with_generated_controls_by_hand(tmp_path):
    # D8/T2 half of J6.4: with the facts controls set by hand, a (".",)
    # scope (the jest_all request shape) gains the archive look-ahead.
    from ptest import config as config_api

    root = tmp_path / "proj"
    root.mkdir()
    (root / ".ptest.toml").write_text(
        "version = 1\n"
        'project_id = "ab1234567890ab1234567890ab123456"\n'
        "[runner]\n"
        'kind = "jest"\n'
        'launcher = ["node"]\n'
        "args = []\n"
        'test_roots = ["."]\n'
        "workers = 1\n"
        'lifecycle = "cooperative-process-group"\n',
        encoding="utf-8")
    _install_jest_entry(root)
    resolution = config_api.resolve_config(root)
    assert resolution.problem is None
    config = replace(resolution.config,
                     runner=replace(resolution.config.runner,
                                    scope_argv=(".",)))
    plan = C.Plan(mode=C.Mode.SCOPED, execution="scoped")
    grant = C.Grant(run_id="12" * 16, nonce="34" * 32, slots=1,
                    memory_estimate_mb=None, reserved_memory_mb=None,
                    generation=0, domain_id="56" * 16)
    attempt = C.AttemptIdentity(
        run_id="12" * 16, attempt_id="a001",
        resource_prefix="pt_checkout_run_a001_w000", worker_count=1)
    token = jest_adapter.GENERATED.set(
        jest_adapter.GeneratedControls(hide_archive=True))
    try:
        prepared = jest_adapter.prepare(config, plan, grant, attempt)
    finally:
        jest_adapter.GENERATED.reset(token)

    tail = prepared.argv[prepared.argv.index("--") + 1:]
    assert tuple(tail) == ("^(?!(?:" + str(root.resolve())
                          + "/|(?:\\.\\./)*)tests_archive/)",)


def test_jest_success_is_passed(case, fake_exec_node):
    domain = case.domain()
    root = _jest_project(case, domain, fake_exec_node)

    completed = case.invoke(domain, root, "--", "src/a.test.ts", timeout=20)

    assert completed.code == 0
    assert _run_data(completed)["status"] == "passed"


def test_jest_has_no_stall_window(case):
    assert operations._stall_timeout_s(_jest_config(case)) is None


# --- J10: coverage on request ---------------------------------------------------

def test_jest_cov_appends_coverage_args_after_full_args(
        case, fake_exec_node):
    domain = case.domain()
    root = _jest_project(case, domain, fake_exec_node,
                         full_args=("--ci",),
                         coverage_args=("--coverage", "--collectCoverageFrom=src/**"))

    completed = case.invoke(domain, root, "--cov", timeout=20)

    assert completed.code == 0
    record = _node_record(root)
    assert record["argv"][1:] == [
        "node_modules/jest/bin/jest.js", "--maxWorkers=1", "--ci",
        "--coverage", "--collectCoverageFrom=src/**"]


def test_jest_cov_without_coverage_args_warns_not_configured(
        case, fake_exec_node):
    domain = case.domain()
    root = _jest_project(case, domain, fake_exec_node)

    completed = case.invoke(domain, root, "--cov", timeout=20)

    assert completed.code == 0
    assert b"coverage not configured" in completed.stderr
    assert b"add [runner] coverage_args to" in completed.stderr


def test_vitest_cov_still_reports_not_supported(
        case, fake_exec_node):
    domain = case.domain()
    root = case.project(domain, kind="vitest")
    node = str(fake_exec_node(root))
    (root / "node_modules" / "vitest").mkdir(parents=True)
    (root / "node_modules" / "vitest" / "vitest.mjs").write_text(
        "// fake vitest\n", encoding="utf-8")
    project_id = (root / ".ptest.toml").read_text(encoding="utf-8").split(
        'project_id = "', 1)[1].split('"', 1)[0]
    (root / ".ptest.toml").write_text(
        "version = 1\n"
        f'project_id = "{project_id}"\n'
        "[runner]\n"
        f"launcher = {json.dumps([node])}\n"
        "args = []\n"
        "full_args = []\n"
        'kind = "vitest"\n'
        'test_roots = ["."]\n'
        "workers = 1\n"
        'lifecycle = "cooperative-process-group"\n',
        encoding="utf-8")

    completed = case.invoke(domain, root, "--cov", timeout=20)

    assert completed.code == 0
    assert b"coverage not supported for vitest" in completed.stderr


# --- J11: verbose -----------------------------------------------------------------

def test_jest_verbose_forwards_double_dash_verbose(
        case, fake_exec_node):
    domain = case.domain()
    root = _jest_project(case, domain, fake_exec_node)

    completed = case.invoke(domain, root, "-v", "--", "src/a.test.ts",
                            timeout=20)

    assert completed.code == 0
    record = _node_record(root)
    assert "--verbose" in record["argv"]
    assert "-v" not in record["argv"]


def test_effective_config_verbose_token_per_kind(case):
    scoped = C.Plan(mode=C.Mode.SCOPED, execution="scoped")
    grant = C.Grant(run_id="12" * 16, nonce="34" * 32, slots=1,
                    memory_estimate_mb=None, reserved_memory_mb=None,
                    generation=0, domain_id="56" * 16)

    jest = _jest_config(case)
    verbose = C.RunRequest(mode=C.Mode.SCOPED, argv=(), verbose=True)
    effective = operations._effective_config(jest, verbose, scoped, grant)
    assert effective.runner.args == ("--verbose",)
    assert effective.runner.scope_argv == ()

    pytest_runner = replace(jest.runner, kind=C.RunnerKind.PYTEST)
    pytest_config = replace(jest, runner=pytest_runner)
    effective = operations._effective_config(
        pytest_config, verbose, scoped, grant)
    assert effective.runner.args == ("-v",)


# --- J12: static test count ---------------------------------------------------------

def test_estimate_test_count_counts_jest_cases(tmp_path, case):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.test.ts").write_text(
        "it('one', () => {});\ntest('two', () => {});\n", encoding="utf-8")
    (src / "b.test.tsx").write_text("it('three', () => {});\n",
                                    encoding="utf-8")
    runner = C.RunnerConfig(
        kind=C.RunnerKind.JEST, launcher=("node",), args=(), full_args=(),
        test_roots=(".",), workers=1, lifecycle="cooperative-process-group")
    config = case.config(runner=runner)

    assert operations.estimate_test_count(config, tmp_path) == 3


def test_estimate_test_count_skips_hidden_archive_for_jest(tmp_path, case):
    (tmp_path / "a.test.ts").write_text("it('one', () => {});\n",
                                        encoding="utf-8")
    archive = tmp_path / "tests_archive"
    archive.mkdir()
    (archive / "ARCHIVE.md").write_text("moved\n", encoding="utf-8")
    (archive / "old.test.ts").write_text(
        "it('archived', () => {});\n", encoding="utf-8")
    runner = C.RunnerConfig(
        kind=C.RunnerKind.JEST, launcher=("node",), args=(), full_args=(),
        test_roots=(".",), workers=1, lifecycle="cooperative-process-group")
    config = case.config(runner=runner)

    assert operations.estimate_test_count(config, tmp_path) == 1


# --- J24 rows 1-3: hostile scope ------------------------------------------------------

@pytest.mark.parametrize("token", ["..", "../escape", "/etc/passwd"])
def test_jest_hostile_scope_is_refused_before_node(
        case, fake_exec_node, token):
    domain = case.domain()
    root = _jest_project(case, domain, fake_exec_node)

    completed = case.invoke(domain, root, "--", token, timeout=20)

    assert completed.code == 2
    assert not (root / "node-record.json").exists()


def test_jest_regex_scope_matches_only_itself(
        case, fake_exec_node):
    domain = case.domain()
    root = _jest_project(case, domain, fake_exec_node)
    target = root / "app" / "[slug]"
    target.mkdir(parents=True)
    (target / "page.test.tsx").write_text("it('x', () => {});\n",
                                          encoding="utf-8")

    completed = case.invoke(
        domain, root, "--", "app/[slug]", timeout=20)

    assert completed.code == 0
    record = _node_record(root)
    tail = record["argv"][record["argv"].index("--") + 1:]
    assert tail == ["^" + str(root) + "/app/\\[slug\\]/"]


# --- J3.4: init advisory ------------------------------------------------------------------

def _write_jest_npm_project(root: Path, *, test_script: str) -> None:
    (root / "package.json").write_text(json.dumps({
        "name": "web",
        "scripts": {"test": test_script},
        "devDependencies": {"jest": "^29.7.0"},
    }), encoding="utf-8")


def test_init_on_jest_project_with_plain_jest_script_is_quiet(
        tmp_path, monkeypatch, capsys):
    from ptest.cli import main

    _write_jest_npm_project(tmp_path, test_script="jest")
    monkeypatch.chdir(tmp_path)

    assert main(("init",)) == 0

    assert "test script" not in capsys.readouterr().err


def test_init_on_jest_project_with_wrapped_script_advises(
        tmp_path, monkeypatch, capsys):
    from ptest.cli import main

    _write_jest_npm_project(tmp_path, test_script="react-scripts test")
    monkeypatch.chdir(tmp_path)

    assert main(("init",)) == 0

    err = capsys.readouterr().err
    assert "test script" in err
    assert "ptest runs jest directly" in err


def test_init_advisory_never_in_json_document(tmp_path, monkeypatch, capsys):
    from ptest.cli import main

    _write_jest_npm_project(tmp_path, test_script="react-scripts test")
    monkeypatch.chdir(tmp_path)

    assert main(("init", "--json")) == 0

    out = capsys.readouterr().out
    assert "test script" not in out
