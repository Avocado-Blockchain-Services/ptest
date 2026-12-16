"""Jest config validation, detection and fresh config (spec 0.12.0, J2/J3)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from ptest import config as config_api
from ptest import contracts as C
from ptest.config import _fresh_config, init_project, resolve_config

JEST_PROBLEM = "jest runner args must be options in --name=value form (found: {token})"


def _write_config(root: Path, *, runner: str = "jest", launcher: str = "node",
                  args: str = "", full_args: str = "",
                  coverage_args: str | None = None) -> Path:
    lines = [
        "version = 1",
        f'project_id = "{"ab" * 16}"',
        "",
        "[runner]",
        f'kind = "{runner}"',
        f'launcher = ["{launcher}"]',
    ]
    if args:
        lines.append(f"args = {args}")
    if full_args:
        lines.append(f"full_args = {full_args}")
    if coverage_args is not None:
        lines.append(f"coverage_args = {coverage_args}")
    lines += ['test_roots = ["tests"]', "", "[resources]", "", "[selection]", "enabled = false"]
    path = root / ".ptest.toml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _git_root(root: Path) -> None:
    marker = root / ".git"
    marker.mkdir()
    (marker / "HEAD").write_text("ref: refs/heads/main\n")
    (marker / "config").write_text("[core]\n\trepositoryformatversion = 0\n")


# --- J2: options-only args ------------------------------------------------------


@pytest.mark.parametrize("field, value, token", [
    ("args", '["adds"]', "adds"),
    ("args", '["--"]', "--"),
    ("args", '["--watch"]', "--watch"),
    ("args", '["--watchAll=true"]', "--watchAll=true"),
    ("args", '["-t", "adds"]', "adds"),
    ("args", '["--watch=foo"]', "--watch=foo"),
    ("coverage_args", None, "--reporter=default"),
])
def test_jest_config_refusals(tmp_path, field, value, token):
    if field == "args":
        _write_config(tmp_path, args=value)
    else:
        _write_config(tmp_path, coverage_args=f'["{token}"]')

    resolution = resolve_config(tmp_path)

    assert resolution.config is None
    assert resolution.problem is not None
    assert resolution.problem.code == "invalid-config"
    assert resolution.problem.message == JEST_PROBLEM.format(token=token)


@pytest.mark.parametrize("field, value", [
    ("args", '["--testTimeout=10000"]'),
    ("full_args", '["--ci"]'),
    ("coverage_args", '["--coverage"]'),
    ("coverage_args", '["--collectCoverageFrom=src"]'),
])
def test_jest_config_loads(tmp_path, field, value):
    if field == "args":
        _write_config(tmp_path, args=value)
    elif field == "full_args":
        _write_config(tmp_path, full_args=value)
    else:
        _write_config(tmp_path, coverage_args=value)

    resolution = resolve_config(tmp_path)

    assert resolution.problem is None
    assert resolution.config is not None
    assert resolution.config.runner.kind is C.RunnerKind.JEST


def test_jest_coverage_args_refused_for_other_kinds(tmp_path):
    _write_config(tmp_path, runner="vitest", launcher="node",
                  coverage_args='["--coverage"]')

    resolution = resolve_config(tmp_path)

    assert resolution.config is None
    assert resolution.problem is not None
    assert resolution.problem.code == "invalid-config"


# --- J3: detection ----------------------------------------------------------------


@pytest.mark.parametrize("field", ["dependencies", "devDependencies",
                                  "optionalDependencies", "peerDependencies"])
def test_jest_detected_in_each_dependency_table(tmp_path, field):
    root = tmp_path / "repo"
    root.mkdir()
    _git_root(root)
    (root / "package.json").write_text(
        json.dumps({field: {"jest": "29.7.0"}}), encoding="utf-8")

    result = init_project(root, C.InitOptions(
        runner=None, dry_run=True, reveal_command=False))

    assert result.config.runner_kind is C.RunnerKind.JEST


@pytest.mark.parametrize("name", ["jest.config.js", "jest.config.ts", "jest.config.mjs",
                                  "jest.config.cjs", "jest.config.mts",
                                  "jest.config.cts", "jest.config.json"])
def test_jest_detected_for_each_config_name(tmp_path, name):
    root = tmp_path / "repo"
    root.mkdir()
    _git_root(root)
    (root / name).write_text("module.exports = {};\n", encoding="utf-8")

    result = init_project(root, C.InitOptions(
        runner=None, dry_run=True, reveal_command=False))

    assert result.config.runner_kind is C.RunnerKind.JEST


def test_jest_detected_for_package_json_jest_key(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git_root(root)
    (root / "package.json").write_text(
        json.dumps({"jest": {"testEnvironment": "node"}}), encoding="utf-8")

    result = init_project(root, C.InitOptions(
        runner=None, dry_run=True, reveal_command=False))

    assert result.config.runner_kind is C.RunnerKind.JEST


def test_vitest_and_jest_evidence_yields_both_kinds(tmp_path):
    from ptest.contracts import Problem

    root = tmp_path / "repo"
    root.mkdir()
    _git_root(root)
    (root / "package.json").write_text(
        json.dumps({"devDependencies": {"vitest": "3.0.0", "jest": "29.7.0"}}),
        encoding="utf-8")

    with pytest.raises(Problem, match="found vitest, jest here"):
        init_project(root, C.InitOptions(
            runner=None, dry_run=True, reveal_command=False))


def test_init_runner_jest_is_accepted(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git_root(root)

    result = init_project(root, C.InitOptions(
        runner=C.RunnerKind.JEST, dry_run=True, reveal_command=False))

    assert result.config.runner_kind is C.RunnerKind.JEST


# --- J3.3: fresh config ---------------------------------------------------------------


def test_fresh_jest_config_values(tmp_path):
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")

    config = _fresh_config(tmp_path, tmp_path / ".ptest.toml", C.RunnerKind.JEST)

    assert config.runner.kind is C.RunnerKind.JEST
    assert config.runner.launcher == ("node",)
    assert config.runner.args == ()
    assert config.runner.full_args == ("--ci",)
    assert config.runner.coverage_args == ("--coverage",)
    assert config.runner.test_roots == (".",)
    assert config.setup is not None
    assert config.setup.argv == ("npm", "ci")
    assert config.setup.required_paths == ("node_modules",)
    assert config.selection.enabled is False
    assert config.selection.non_input_outputs == ("node_modules", "coverage")


def test_fresh_jest_config_uses_tests_dir_when_present(tmp_path):
    (tmp_path / "tests").mkdir()

    config = _fresh_config(tmp_path, tmp_path / ".ptest.toml", C.RunnerKind.JEST)

    assert config.runner.test_roots == ("tests",)


# --- J3.4: test script advisory --------------------------------------------------------------


@pytest.mark.parametrize("scripts, expected", [
    ({"test": "jest"}, None),
    ({"test": "jest --coverage"}, "jest --coverage"),
    ({}, None),
    ({"lint": "eslint"}, None),
])
def test_jest_test_script_advice(tmp_path, scripts, expected):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": scripts}), encoding="utf-8")

    assert config_api.jest_test_script_advice(tmp_path) == (
        None if expected is None else
        f"ptest: init: package.json test script is \"{expected}\"; "
        "ptest runs jest directly: copy needed flags into [runner] args")


def test_jest_test_script_advice_cuts_at_120(tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": "react-scripts test " + "x" * 200}}),
        encoding="utf-8")

    line = config_api.jest_test_script_advice(tmp_path)

    assert line is not None
    assert len(line.split('"')[1]) == 120


def test_jest_test_script_advice_missing_or_unreadable(tmp_path):
    assert config_api.jest_test_script_advice(tmp_path) is None
    (tmp_path / "package.json").write_text("not json", encoding="utf-8")
    assert config_api.jest_test_script_advice(tmp_path) is None


# --- D12: fresh-interpreter imports ------------------------------------------------------


def test_modules_import_cleanly_in_a_fresh_interpreter():
    for module in ("ptest.config", "ptest.runners", "ptest.adapters.jest"):
        completed = subprocess.run(
            [sys.executable, "-c", f"import {module}"],
            capture_output=True, text=True, timeout=60)
        assert completed.returncode == 0, completed.stderr
