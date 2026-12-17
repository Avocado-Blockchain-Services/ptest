"""Jest changed-mode routing: bare changed, folders, archive, triggers (J6).

``ptest.impact`` is stubbed here through the ``cli._impact_api`` seam (as in
test_changed_default.py) so these tests pin the ROUTING (request mapping,
notes, selection report) rather than the graph. The verdict shapes themselves
(``kind="jest"``, ``jest_all``, jest-only triggers) are pinned against the
real ``ptest.impact.plan``.
"""
from __future__ import annotations

import sys
import types
from dataclasses import dataclass
from pathlib import Path

import pytest

from ptest import contracts as C
from ptest import impact as real_impact
from ptest import progress
from ptest.cli import main
from support import init_git_repo, write_ptest_toml


# --- stub ptest.impact -------------------------------------------------------

def _install_impact(monkeypatch, *, sha="abc123", label="origin/dev",
                    repo_changed=(), plans):
    mod = types.ModuleType("ptest.impact")

    @dataclass(frozen=True, slots=True)
    class Base:
        sha: str | None
        label: str

    @dataclass(frozen=True, slots=True)
    class Impact:
        kind: str
        changed: tuple = ()
        files: tuple = ()
        direct: int = 0
        via: int = 0
        total: int = 0
        reason: str = ""
        ignored: int = 0
        jest_all: bool = False

    seen: dict = {}
    base = Base(sha, label)
    mod.Base = Base
    mod.Impact = Impact
    mod.git_top = lambda start: Path(start)

    def resolve_base(top, explicit):
        seen["explicit"] = explicit
        return base

    def changed_files(top, resolved):
        seen["base"] = resolved
        return repo_changed

    def plan(top, project_root, config, changed):
        seen.setdefault("projects", []).append(Path(project_root).name)
        return plans[Path(project_root).name]

    mod.resolve_base = resolve_base
    mod.changed_files = changed_files
    mod.plan = plan
    monkeypatch.setitem(sys.modules, "ptest.impact", mod)
    monkeypatch.setattr("ptest.cli._impact_api", lambda: mod)
    return mod, seen


def _capture(monkeypatch):
    calls = []

    def fake_execute(domain, config, request):
        calls.append(request)
        return types.SimpleNamespace(reasons=(), exit_code=0,
                                     status=C.Status.PASSED, counts=None)

    monkeypatch.setattr("ptest.operations.execute", fake_execute)
    return calls


def _standalone(tmp_path, monkeypatch, **toml):
    write_ptest_toml(tmp_path, kind="command", launcher=("true",),
                     args=(), full_args=(), project_id="ab" * 16, **toml)
    monkeypatch.chdir(tmp_path)


def _route_standalone(monkeypatch, project_name, make, *, repo_changed=(),
                      sha="abc123", label="origin/dev"):
    mod, _ = _install_impact(monkeypatch, plans={})
    _, seen = _install_impact(monkeypatch, sha=sha, label=label,
                              repo_changed=repo_changed,
                              plans={project_name: make(mod)})
    return seen


# --- bare changed routing ----------------------------------------------------

def test_bare_jest_delegates_changed_since_argv(tmp_path, monkeypatch):
    _standalone(tmp_path, monkeypatch)
    _route_standalone(
        monkeypatch, tmp_path.name,
        lambda mod: mod.Impact(kind="jest", changed=("src/a.ts",)),
        repo_changed=("src/a.ts",))
    calls = _capture(monkeypatch)

    assert main(()) == 0

    assert len(calls) == 1
    request = calls[0]
    assert request.mode is C.Mode.SCOPED
    assert request.argv == ("--changedSince=abc123",)
    assert request.base is None
    assert request.selection is not None
    assert request.selection.engine == "jest-changed"
    assert request.selection.iteration is True
    assert request.changed_note == (
        "changed vs origin/dev (no green run yet): src/a.ts"
        " → jest --changedSince origin/dev")
    assert request.next_hint is True


def test_bare_jest_without_sha_falls_back_to_head(tmp_path, monkeypatch):
    _standalone(tmp_path, monkeypatch)
    _route_standalone(
        monkeypatch, tmp_path.name,
        lambda mod: mod.Impact(kind="jest", changed=("src/a.ts",)),
        repo_changed=("src/a.ts",), sha=None)
    calls = _capture(monkeypatch)

    assert main(()) == 0

    assert calls[0].argv == ("--changedSince=HEAD",)


def test_bare_jest_archive_routes_every_test_with_note(tmp_path, monkeypatch):
    _standalone(tmp_path, monkeypatch)
    _route_standalone(
        monkeypatch, tmp_path.name,
        lambda mod: mod.Impact(kind="jest", changed=("src/a.ts",),
                               jest_all=True),
        repo_changed=("src/a.ts",))
    calls = _capture(monkeypatch)

    assert main(()) == 0

    assert len(calls) == 1
    request = calls[0]
    assert request.mode is C.Mode.SCOPED
    assert request.argv == (".",)
    assert request.selection is None
    assert request.changed_note == (
        "changed vs origin/dev (no green run yet): src/a.ts → every test "
        "(jest cannot hide tests_archive/ from --changedSince; "
        "add it to testPathIgnorePatterns)")


def test_jest_end_line_gate_hint_on_iterating_selection():
    from ptest.cli import _JEST_REPORT

    assert _JEST_REPORT.engine == "jest-changed"
    assert _JEST_REPORT.iteration is True
    assert progress.next_step(C.Status.PASSED, _JEST_REPORT) == progress.GATE_HINT


def test_coverage_unavailable_names_jest_config_line():
    line = progress.format_coverage_unavailable(
        child=None, runner="jest", config_path=".ptest.toml", color=False)
    assert line == ("ptest: coverage not configured — "
                    "add [runner] coverage_args to .ptest.toml")


def test_coverage_unavailable_keeps_vitest_unsupported():
    line = progress.format_coverage_unavailable(
        child=None, runner="vitest", config_path=".ptest.toml", color=False)
    assert "coverage not supported for vitest" in line


# --- folder routing ----------------------------------------------------------

def test_jest_folder_run_uses_plain_scope_tokens(tmp_path, monkeypatch):
    _standalone(tmp_path, monkeypatch)
    (tmp_path / "src").mkdir()
    _route_standalone(
        monkeypatch, tmp_path.name,
        lambda mod: mod.Impact(kind="jest", changed=("src/a.ts",)),
        repo_changed=("src/a.ts",))
    calls = _capture(monkeypatch)

    assert main(("src",)) == 0

    assert len(calls) == 1
    request = calls[0]
    assert request.mode is C.Mode.SCOPED
    assert request.argv == ("src",)
    assert "--changedSince=abc123" not in request.argv
    assert not any(token.startswith("--changedSince") for token in request.argv)
    assert request.selection is None
    assert request.changed_note == (
        "src → every test under it "
        "(jest cannot narrow --changedSince to a folder)")


def test_jest_folder_run_named_files_are_plain_tokens(tmp_path, monkeypatch):
    _standalone(tmp_path, monkeypatch)
    (tmp_path / "src").mkdir()
    _route_standalone(
        monkeypatch, tmp_path.name,
        lambda mod: mod.Impact(kind="jest", changed=("src/a.ts",)),
        repo_changed=("src/a.ts",))
    calls = _capture(monkeypatch)

    assert main(("src", "src/a.test.ts")) == 0

    assert len(calls) == 1
    assert calls[0].argv == ("src", "src/a.test.ts")
    assert calls[0].selection is None


def test_jest_folder_tokens_helper_never_empty(tmp_path):
    from ptest.cli import _jest_folder_tokens

    assert _jest_folder_tokens(("",), ()) == (".",)
    assert _jest_folder_tokens(("", ""), ()) == (".", ".")
    assert _jest_folder_tokens((), ()) == (".",)
    assert _jest_folder_tokens(("src", ""), ("a.test.ts",)) == (
        "src", ".", "a.test.ts")


def test_jest_monorepo_child_scope_becomes_dot(
        tmp_path, monkeypatch, monorepo):
    monorepo({"web": {"kind": "command", "launcher": ("true",)}},
             parent=tmp_path, name=None)
    init_git_repo(tmp_path, message="base")
    monkeypatch.chdir(tmp_path)
    mod, _ = _install_impact(monkeypatch, plans={})
    _install_impact(monkeypatch, repo_changed=("web/src/a.ts",),
                    plans={"web": mod.Impact(kind="jest",
                                             changed=("src/a.ts",))})
    calls = _capture(monkeypatch)

    assert main(("web/",)) == 0

    assert len(calls) == 1
    request = calls[0]
    assert request.mode is C.Mode.SCOPED
    assert request.argv == (".",)
    assert request.selection is None
    assert request.changed_note == (
        "web → every test under it "
        "(jest cannot narrow --changedSince to a folder)")


# --- impact verdicts (real plan) ----------------------------------------------

def _jest_config(case, **overrides):
    runner = C.RunnerConfig(
        kind=C.RunnerKind.JEST, launcher=("node",), args=(), full_args=(),
        test_roots=(".",), workers=1, lifecycle="cooperative-process-group")
    return case.config(runner=runner, **overrides)


def test_impact_plan_jest_kind_for_ts_change(tmp_path, case):
    config = _jest_config(case)

    verdict = real_impact.plan(tmp_path, tmp_path, config, ("src/a.ts",))

    assert verdict.kind == "jest"
    assert verdict.jest_all is False
    assert verdict.changed == ("src/a.ts",)


def test_impact_plan_jest_all_when_archive_hidden(tmp_path, case):
    archive = tmp_path / "tests_archive"
    archive.mkdir()
    (archive / "ARCHIVE.md").write_text("moved\n", encoding="utf-8")
    config = _jest_config(case)

    verdict = real_impact.plan(tmp_path, tmp_path, config, ("src/a.ts",))

    assert verdict.kind == "jest"
    assert verdict.jest_all is True


def test_impact_plan_jest_changed_since_when_config_ignores_archive(
        tmp_path, case):
    archive = tmp_path / "tests_archive"
    archive.mkdir()
    (archive / "ARCHIVE.md").write_text("moved\n", encoding="utf-8")
    (tmp_path / "jest.config.js").write_text(
        "module.exports = {testPathIgnorePatterns: "
        "['<rootDir>/tests_archive/']};\n",
        encoding="utf-8")
    config = _jest_config(case)

    verdict = real_impact.plan(tmp_path, tmp_path, config, ("src/a.ts",))

    assert verdict.kind == "jest"
    assert verdict.jest_all is False


@pytest.mark.parametrize("trigger", [
    "babel.config.js", "babel.config.cjs", ".babelrc", ".babelrc.json",
    ".swcrc",
])
def test_impact_plan_jest_only_triggers_are_full_for_jest(
        tmp_path, case, trigger):
    config = _jest_config(case)

    verdict = real_impact.plan(tmp_path, tmp_path, config, (trigger,))

    assert verdict.kind == "full"
    assert trigger in verdict.reason


@pytest.mark.parametrize("trigger", [
    "babel.config.js", ".babelrc", ".babelrc.json", ".swcrc",
])
def test_impact_plan_jest_only_triggers_not_full_for_vitest(
        tmp_path, case, trigger):
    runner = C.RunnerConfig(
        kind=C.RunnerKind.VITEST, launcher=("node",), args=(), full_args=(),
        test_roots=(".",), workers=1, lifecycle="cooperative-process-group")
    config = case.config(runner=runner)

    verdict = real_impact.plan(tmp_path, tmp_path, config, (trigger,))

    assert verdict.kind != "full"


def test_impact_plan_old_triggers_unchanged_for_jest(tmp_path, case):
    config = _jest_config(case)

    verdict = real_impact.plan(tmp_path, tmp_path, config, ("package.json",))

    assert verdict.kind == "full"
    assert "package.json is a full trigger" in verdict.reason
