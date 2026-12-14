"""0.8.0 CLI side of the ``next:`` line.

Oracle: docs/specs/2026-12-14-ptest-0.8.0-next-action.md (D3: one final line
on every run-command exit path, also under -q; N2 exit-path enumeration; N6
exit codes unchanged; N7 -q silences every other ptest line; S4/S5 no
``next:`` before the end; A1 hostile text never reaches the line; acceptance
1-4) and the design's section 2.6 / T3 work list.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import support
from ptest import cli, config as config_api, contracts as C, next_action
from ptest import operations, progress

K = C.NextActionKind
PREFIX = "ptest: next: "
_COMMAND_FIXTURE = Path(__file__).parent / "fixtures" / "command" / "command.py"
_GUARD_FAULTS = _COMMAND_FIXTURE.with_name("guard_faults.py")
_LINE = re.compile(r"^ptest: next: (continue|fix-failures|fix-setup|fix-command|"
                   r"rerun-once|report|run|tell-user)( ptest[^·]*)? · .+$")


def _toml(root: Path, args=("literal",), full_args=("literal",)) -> None:
    project_id = (root / ".ptest.toml").read_text(encoding="utf-8").split(
        'project_id = "', 1)[1].split('"', 1)[0]
    (root / ".ptest.toml").write_text(
        "version = 1\n"
        f'project_id = "{project_id}"\n'
        "[runner]\n"
        f"launcher = {json.dumps([sys.executable, 'command.py'])}\n"
        f"args = {json.dumps(list(args))}\n"
        f"full_args = {json.dumps(list(full_args))}\n"
        'kind = "command"\n'
        'lifecycle = "cooperative-process-group"\n', encoding="utf-8")


def _project(case, domain, *, args=("literal",), full_args=("literal",)):
    root = case.project(domain, kind="command")
    shutil.copy2(_COMMAND_FIXTURE, root / "command.py")
    _toml(root, args, full_args)
    (root / "input.txt").write_text("one", encoding="utf-8")
    support.init_git_repo(root)
    return root


def _mono(case, domain, args_by_child):
    root = domain.root / "mono"
    root.mkdir()
    (root / ".ptest.toml").write_text(
        "version = 2\n[monorepo]\n"
        f"children = {json.dumps(list(args_by_child))}\n", encoding="utf-8")
    for index, (child, args) in enumerate(args_by_child.items()):
        child_root = root / child
        child_root.mkdir()
        shutil.copy2(_COMMAND_FIXTURE, child_root / "command.py")
        (child_root / ".ptest.toml").write_text(
            "version = 1\n"
            f'project_id = "{("%02x" % (index + 1)) * 16}"\n'
            "[runner]\n"
            f"launcher = {json.dumps([sys.executable, 'command.py'])}\n"
            f"args = {json.dumps(list(args))}\n"
            f"full_args = {json.dumps(list(args))}\n"
            'kind = "command"\n'
            'lifecycle = "cooperative-process-group"\n', encoding="utf-8")
    support.init_git_repo(root)
    return root


def _fault(monkeypatch, mode):
    monkeypatch.setenv("TEST_GUARD_FAULT", mode)
    monkeypatch.setattr(
        operations, "_GUARD_SCRIPT",
        f"exec(compile(open({_GUARD_FAULTS.as_posix()!r}).read(),"
        " 'guard_faults', 'exec'))")


def _main(monkeypatch, capsys, root, domain, *args):
    """In-process ``cli.main``: (exit code, stderr before, final next line)."""
    monkeypatch.chdir(root)
    code = cli.main(("--fixture-domain", str(domain.root), *args))
    err = capsys.readouterr().err
    rest, line = support.split_next(err)
    return code, rest, line


def _plain(line):
    assert line is not None and _LINE.match(line), line
    return line[len(PREFIX):]


# ---- support helper ---------------------------------------------------------

def test_split_next_moves_only_a_final_line():
    assert support.split_next("a\nptest: next: continue · passed\n") == (
        "a\n", "ptest: next: continue · passed")
    assert support.split_next("ptest: next: x\nb\n") == (
        "ptest: next: x\nb\n", None)
    assert support.split_next("") == ("", None)
    assert support.split_next("no newline") == ("no newline", None)


# ---- N2: every run-command exit path ends in exactly one final line ---------

def test_pass_prints_one_final_continue_line(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)
    code, rest, line = _main(monkeypatch, capsys, root, domain,
                             "--", "literal", "x")
    assert code == 0
    assert line == "ptest: next: continue · passed"
    assert PREFIX not in rest
    assert rest.splitlines()[-1].startswith("ptest: passed")


def test_fail_prints_fix_failures_with_the_command(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain, args=("exit", "3"))
    code, rest, line = _main(monkeypatch, capsys, root, domain, "--full")
    assert code == 3
    assert line == "ptest: next: fix-failures ptest · failed (exit 3)"
    assert PREFIX not in rest


@pytest.mark.parametrize("mode,code,action", [
    ("problem:execution-timeout:0", 70, "rerun-once"),
    ("problem:queue-timeout:0", 70, "rerun-once"),
    ("problem:protocol-mismatch:0", 70, "rerun-once"),
    ("problem:state-unavailable:0", 70, "report"),
    ("problem:coordinator-corrupt:0", 70, "report"),
])
def test_guard_failures_end_with_one_decided_line(
        case, monkeypatch, capsys, mode, code, action):
    domain = case.domain()
    root = _project(case, domain)
    _fault(monkeypatch, mode)
    got, rest, line = _main(monkeypatch, capsys, root, domain, "--full")
    assert got == code
    assert _plain(line).startswith(action)
    assert PREFIX not in rest


def test_exit_70_twice_is_rerun_once_then_report(case, monkeypatch, capsys):
    """Acceptance 3 end to end through the CLI."""
    domain = case.domain()
    root = _project(case, domain)
    _fault(monkeypatch, "problem:execution-timeout:0")
    _, _, first = _main(monkeypatch, capsys, root, domain, "--", "same")
    _, _, second = _main(monkeypatch, capsys, root, domain, "--", "same")
    assert first == "ptest: next: rerun-once · execution-timeout"
    assert second == "ptest: next: report · execution-timeout repeated"


def test_setup_failure_is_fix_setup(case, monkeypatch, capsys):
    import test_presetup_parallel as presetup

    domain = case.domain(slots=2, jobs=2)
    root, _config = presetup._project(case, domain)
    (root / "fail-setup").write_text("1", encoding="utf-8")
    code, rest, line = _main(monkeypatch, capsys, root, domain, "--full")
    assert code != 0
    assert line == "ptest: next: fix-setup ptest · setup failed (exit 3)"
    assert PREFIX not in rest


@pytest.mark.parametrize("args,reason", [
    (("--workers", "0"), "invalid-bound"),
    (("--workers", "many"), "invalid-config"),
    (("--base",), "invalid-config"),
    (("--full", "--again", "tests/x.py"), "invalid-config"),
    (("frobnicate",), "invalid-config"),
])
def test_usage_errors_are_fix_command(case, monkeypatch, capsys, args, reason):
    domain = case.domain()
    root = _project(case, domain)
    code, rest, line = _main(monkeypatch, capsys, root, domain, *args)
    assert code == 2
    assert line == f"ptest: next: fix-command · {reason}"
    assert PREFIX not in rest


def test_unsafe_fixture_domain_is_fix_command(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)
    monkeypatch.chdir(root)
    code = cli.main(("--fixture-domain", "relative/dir"))
    _, line = support.split_next(capsys.readouterr().err)
    assert code == 2
    assert line == "ptest: next: fix-command · unsafe-path"


def test_unknown_command_prints_help_then_the_line(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)
    monkeypatch.chdir(root)
    code = cli.main(("--fixture-domain", str(domain.root), "frobnicate"))
    err = capsys.readouterr().err
    assert code == 2
    assert err.endswith("ptest: next: fix-command · invalid-config\n")
    assert err.count(PREFIX) == 1


def test_no_project_is_fix_command_initialization_required(
        case, monkeypatch, capsys, tmp_path):
    domain = case.domain()
    bare = tmp_path / "empty"
    bare.mkdir()
    for args in ((), ("tests/test_x.py",)):
        code, rest, line = _main(monkeypatch, capsys, bare, domain, *args)
        assert code == 2
        assert line == "ptest: next: fix-command · initialization-required"
        assert PREFIX not in rest


def test_uncommitted_config_is_tell_user_with_and_without_quiet(
        case, monkeypatch, capsys, tmp_path):
    """Acceptance 4 (row 1) end to end: the warning is quiet-able, the
    decision and its JSON are not."""
    domain = case.domain()
    root = support.init_git_repo(domain.root / "repo",
                                 files={"README.md": "x\n"})
    shutil.copy2(_COMMAND_FIXTURE, root / "command.py")
    support.write_ptest_toml(root, kind="command",
                             launcher=(sys.executable, "command.py"),
                             args=("literal",))
    seen = {}
    for flag in ((), ("-q",)):
        name = f"out{len(flag)}.json"
        code, rest, line = _main(monkeypatch, capsys, root, domain, *flag,
                                 "--result-json", name, "--", "literal", "a")
        assert code == 0, rest
        assert line == (
            "ptest: next: tell-user · .ptest.toml is not committed")
        assert ("is not committed" in rest) is (not flag)
        seen[flag] = json.loads((root / name).read_text())["next_action"]
    assert seen[()] == seen[("-q",)] == {
        "action": "tell-user", "command": None,
        "reason": ".ptest.toml is not committed"}


def test_config_uncommitted_problem_is_tell_user(
        case, monkeypatch, capsys, tmp_path):
    main_repo = support.init_git_repo(tmp_path / "main", files={"a": "1"})
    support.write_ptest_toml(main_repo)
    worktree = tmp_path / "wt"
    support.git(main_repo, "worktree", "add", "-q", str(worktree))
    domain = case.domain()
    code, rest, line = _main(monkeypatch, capsys, worktree, domain)
    assert code == 2
    assert line == ("ptest: next: tell-user · config-uncommitted: commit "
                    ".ptest.toml on the base branch")
    assert "config-uncommitted:" in rest


# ---- no-run outcomes --------------------------------------------------------

def test_every_no_run_record_carries_the_note(monkeypatch, capsys):
    """The ledger entries of runs that executed nothing decide continue."""
    ledger = cli._Ledger()
    monkeypatch.setattr(cli, "_LEDGER", ledger)
    cli._record_no_run(deferred="3 deferred", hint=progress.GATE_HINT)
    cli._record_no_run("api", hint=progress.GATE_HINT_NO_GATE)
    cli._record_no_run("web", note="no tests affected")
    cli._record_no_run("hostile", hint="; rm -rf ~")
    assert [(label, d.action, d.reason) for label, d in ledger.entries] == [
        ("", K.CONTINUE, "3 deferred · gate at spec end"),
        ("api", K.CONTINUE, "gate at spec end (no gate recorded)"),
        ("web", K.CONTINUE, "no tests affected"),
        ("hostile", K.CONTINUE, "nothing to test"),
    ]


def test_bare_run_with_nothing_changed_still_ends_with_a_line(
        case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)
    code, rest, line = _main(monkeypatch, capsys, root, domain)
    # Whatever bare ptest does here (run or report nothing), it ends decided.
    assert code == 0
    assert _plain(line).startswith("continue")
    assert PREFIX not in rest


# ---- monorepo ---------------------------------------------------------------

def test_monorepo_total_then_one_line_naming_the_failing_child(
        case, monkeypatch, capsys):
    domain = case.domain()
    root = _mono(case, domain, {"api": ("literal",), "web": ("exit", "1")})
    code, rest, line = _main(monkeypatch, capsys, root, domain, "--full")
    assert code == 1
    assert line == "ptest: next: fix-failures ptest · web: failed (exit 1)"
    assert re.match(r"ptest: total · failed", rest.splitlines()[-1]), rest
    assert PREFIX not in rest


def test_monorepo_counts_the_other_deciding_children(case, monkeypatch, capsys):
    domain = case.domain()
    root = _mono(case, domain, {"api": ("exit", "1"), "web": ("exit", "1")})
    _, _, line = _main(monkeypatch, capsys, root, domain, "--full")
    assert line == ("ptest: next: fix-failures ptest · "
                    "api: failed (exit 1) +1 more")


def test_monorepo_all_green_is_continue(case, monkeypatch, capsys):
    domain = case.domain()
    root = _mono(case, domain, {"api": ("literal",), "web": ("literal",)})
    code, rest, line = _main(monkeypatch, capsys, root, domain, "--full")
    assert code == 0
    assert line == "ptest: next: continue · api: passed +1 more"


def test_monorepo_cancelled_has_no_total_but_one_line(
        case, monkeypatch, capsys):
    """A SIGINT-cancelled child stops the total line; the one final line
    still decides (cancel is rerun-once, exit 130)."""
    import signal
    from dataclasses import replace

    domain = case.domain()
    root = _mono(case, domain, {"api": ("literal",), "web": ("literal",)})
    original = operations.execute

    def cancelled(*args, **kwargs):
        result = original(*args, **kwargs)
        return replace(result, status=C.Status.CANCELLED, exit_code=130,
                       signal=signal.SIGINT)

    monkeypatch.setattr(operations, "execute", cancelled)
    code, rest, line = _main(monkeypatch, capsys, root, domain, "--full")
    assert code == 130
    assert PREFIX not in rest
    assert "ptest: total" not in rest
    assert line.startswith(PREFIX + "rerun-once"), line
    assert line.count(PREFIX) == 1


def test_monorepo_skipped_children_end_continue(case, monkeypatch, capsys):
    """Children unchanged since their green full run are skipped (no run):
    still one final continue line, after the total."""
    from test_monorepo_full_skip import _children, _green, _monorepo

    domain = case.domain()
    root = _monorepo(case, domain)
    for child in _children(root).values():
        _green(domain, child.config)
    code, rest, line = _main(monkeypatch, capsys, root, domain, "--full")
    assert code == 0, rest
    assert rest.count("unchanged since green") == 2, rest
    assert line == "ptest: next: continue · api: already verified +1 more"
    assert PREFIX not in rest


_RUN_WIDE = re.compile(r"^ptest: no changes(?: vs .+| since last green run)? "
                       r"— nothing to test(?: · (.+))?$")


def test_monorepo_bare_run_with_nothing_changed_anywhere_ends_continue(
        case, monkeypatch, capsys):
    """An unchanged monorepo takes the run-wide no-run branch: one
    ``ptest: no changes …`` line (no per-child line), then a continue line
    whose reason is that line's hint, else ``nothing to test`` (spec row 11,
    design 2.6 no-run outcomes)."""
    domain = case.domain()
    root = _mono(case, domain, {"api": ("literal",), "web": ("literal",)})
    code, rest, line = _main(monkeypatch, capsys, root, domain)
    assert code == 0, rest
    assert "ptest: api · no changes" not in rest, rest
    assert "ptest: web · no changes" not in rest, rest
    wide = [found for found in map(_RUN_WIDE.match, rest.splitlines())
            if found]
    assert len(wide) == 1, rest
    assert line == PREFIX + "continue · " + (wide[0].group(1)
                                             or "nothing to test"), rest
    assert PREFIX not in rest


# ---- no-run outcomes end to end (N2) through cli.main ----------------------
# The planner is stubbed with the helpers of test_changed_default (they pin
# the start lines); these pin the decided final line of each no-run outcome.

def _bare(capsys):
    code = cli.main(())
    rest, line = support.split_next(capsys.readouterr().err)
    return code, rest, line


def test_no_tests_affected_ends_continue_no_tests_affected(
        tmp_path, monkeypatch, capsys):
    from test_changed_default import (
        _capture, _pytest_project, _route_tiered, _tier_report, _tiered)

    _pytest_project(tmp_path, monkeypatch)
    _route_tiered(monkeypatch, tmp_path.name, _tiered(
        selection=_tier_report(deferred=0, gate_recorded=True), reached=0))
    calls = _capture(monkeypatch)
    code, rest, line = _bare(capsys)
    assert (code, calls) == (0, [])
    assert "pkg/core.py → no tests affected\n" in rest, rest
    assert line == "ptest: next: continue · no tests affected"
    assert PREFIX not in rest


def test_nothing_to_run_now_ends_continue_with_the_deferred_gate(
        tmp_path, monkeypatch, capsys):
    from test_changed_default import (
        _capture, _pytest_project, _route_tiered, _tier_report, _tiered)

    _pytest_project(tmp_path, monkeypatch)
    _route_tiered(monkeypatch, tmp_path.name, _tiered(
        selection=_tier_report(deferred=14300, code="g-shared",
                               path="api/models.py"), reached=5))
    calls = _capture(monkeypatch)
    code, rest, line = _bare(capsys)
    assert (code, calls) == (0, [])
    deferred = ("deferred 14300 (shared import-time state via api/models.py)"
                " · gate at spec end")
    assert f"pkg/core.py → nothing to run now · {deferred}\n" in rest, rest
    assert line == f"ptest: next: continue · {deferred}"
    assert PREFIX not in rest


def test_monorepo_child_no_tests_affected_decides_the_line(
        tmp_path, monkeypatch, capsys, monorepo):
    """A child whose change reaches no tests records ``no tests affected``;
    it is not a bare verdict, so it decides ahead of the deferring child."""
    from test_changed_default import (
        _capture, _tier_report, _tiered, _tiered_monorepo)

    _tiered_monorepo(tmp_path, monkeypatch, monorepo, {
        "api": _tiered(changed=("api/x.py",),
                       selection=_tier_report(deferred=0)),
        "web": _tiered(changed=("web/x.py",),
                       selection=_tier_report(deferred=5, path="web/m.py"))})
    calls = _capture(monkeypatch)
    code, rest, line = _bare(capsys)
    assert (code, calls) == (0, [])
    assert re.search(r"^ptest: api · .*no tests affected$", rest, re.M), rest
    assert re.search(r"^ptest: web · .*nothing to run now · deferred 5 ",
                     rest, re.M), rest
    assert line == "ptest: next: continue · api: no tests affected +1 more"
    assert PREFIX not in rest


def test_monorepo_child_with_no_changes_prints_its_line_and_ends_continue(
        tmp_path, monkeypatch, capsys, monorepo):
    """``<child> · no changes`` (per child): a child with an empty changed
    set records the bare ``nothing to test``, so the deferring child
    decides."""
    from test_changed_default import (
        _capture, _tier_report, _tiered, _tiered_monorepo)

    _tiered_monorepo(tmp_path, monkeypatch, monorepo, {
        "api": _tiered(changed=(), selection=_tier_report(deferred=0)),
        "web": _tiered(changed=("web/x.py",),
                       selection=_tier_report(deferred=5, path="web/m.py"))})
    calls = _capture(monkeypatch)
    code, rest, line = _bare(capsys)
    assert (code, calls) == (0, [])
    assert "ptest: api · no changes" in rest.splitlines(), rest
    assert "no changes vs" not in rest, rest
    assert line == ("ptest: next: continue · web: deferred 5 (static reach "
                    "via web/m.py) · gate at spec end +1 more")
    assert PREFIX not in rest


# ---- no line for anything that is not a run ---------------------------------

@pytest.mark.parametrize("args", [
    ("--help",), ("-h",), ("--version",), ("help",), ("help", "guide"),
    ("where",), ("guide",), ("status",), ("history",),
])
def test_inspection_and_help_print_no_next_line(
        case, monkeypatch, capsys, args):
    domain = case.domain()
    root = _project(case, domain)
    monkeypatch.chdir(root)
    cli.main(("--fixture-domain", str(domain.root), *args))
    captured = capsys.readouterr()
    assert PREFIX not in captured.err
    assert PREFIX not in captured.out


# ---- S4 / S5 ----------------------------------------------------------------

def test_no_next_line_before_the_end_line(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)
    seen = []
    original = operations._emit_end

    def spy(*args, **kwargs):
        seen.append(capsys.readouterr().err)
        return original(*args, **kwargs)

    monkeypatch.setattr(operations, "_emit_end", spy)
    code, rest, line = _main(monkeypatch, capsys, root, domain, "--full")
    assert code == 0 and seen
    assert all(PREFIX not in part for part in seen)
    assert line is not None


def test_no_next_line_while_the_run_is_executing(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)
    seen = []
    original = operations.execute

    def spy(*args, **kwargs):
        seen.append(capsys.readouterr().err)
        return original(*args, **kwargs)

    monkeypatch.setattr(operations, "execute", spy)
    _main(monkeypatch, capsys, root, domain, "--", "x")
    assert seen == [""] or all(PREFIX not in part for part in seen)


# ---- N6 / N7 ----------------------------------------------------------------

@pytest.mark.parametrize("args,expected", [
    (("--full",), 3), (("--", "literal", "x"), 0), (("--workers", "0"), 2),
])
def test_exit_codes_are_unchanged_by_the_line(
        case, monkeypatch, capsys, args, expected):
    """N6: the runner's exit code (3), a clean scoped pass (0) and a usage
    error (2) come back exactly as before the line existed."""
    domain = case.domain()
    root = _project(case, domain, args=(), full_args=("exit", "3"))
    code, _, line = _main(monkeypatch, capsys, root, domain, *args)
    assert code == expected
    assert line is not None


def test_quiet_prints_only_the_next_line_on_a_pass(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)
    monkeypatch.chdir(root)
    code = cli.main(("--fixture-domain", str(domain.root), "-q", "--", "x"))
    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == "ptest: next: continue · passed\n"


def test_quiet_failure_keeps_the_line_last(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain, args=("exit", "3"))
    code, rest, line = _main(monkeypatch, capsys, root, domain, "-q", "--full")
    assert code == 3
    assert line == "ptest: next: fix-failures ptest · failed (exit 3)"
    assert "ptest: failed" not in rest


# ---- A1: hostile input never reaches the line -------------------------------

HOSTILE = [";rm -rf ~", "$(id)", "a\nb", "\x1b[31mred", "x" * 10240]


@pytest.mark.parametrize("token", HOSTILE)
def test_hostile_scopes_never_reach_the_line_or_the_json(
        case, monkeypatch, capsys, token):
    domain = case.domain()
    root = _project(case, domain)
    code, rest, line = _main(monkeypatch, capsys, root, domain,
                             "--result-json", "out.json", "--", "literal",
                             token)
    if code == 0:
        assert line == "ptest: next: continue · passed"
        document = json.loads((root / "out.json").read_text())
        assert document["next_action"] == {
            "action": "continue", "command": None, "reason": "passed"}
    else:
        # Control bytes are refused at the argv boundary: a usage error,
        # still one clean line (never the token).
        assert code == 2
        assert line == "ptest: next: fix-command · invalid-config"
    assert token not in line


@pytest.mark.parametrize("token", HOSTILE[:4])
def test_hostile_base_names_never_reach_the_line(
        case, monkeypatch, capsys, token):
    domain = case.domain()
    root = _project(case, domain)
    code, _, line = _main(monkeypatch, capsys, root, domain, "--base", token)
    assert line is not None and _LINE.match(line)
    for fragment in ("rm -rf", "$(id)", "\x1b", "red"):
        assert fragment not in line


# ---- acceptance 4 -----------------------------------------------------------

def test_refused_green_full_run_is_run_doctor_fix_in_line_and_json(
        case, monkeypatch, capsys):
    from ptest import selection_store as S

    domain = case.domain()
    root = _project(case, domain)
    monkeypatch.setattr(
        operations, "_gate_refusal",
        lambda *a, **k: S.GateRefusal(code="unknown-input", paths=(".env",),
                                      total=1))
    code, rest, line = _main(monkeypatch, capsys, root, domain,
                             "--result-json", "out.json", "--full")
    assert code == 0
    assert line == ("ptest: next: run ptest doctor --fix · "
                    + next_action.BASELINE_REFUSED)
    document = json.loads((root / "out.json").read_text())
    assert document["next_action"] == {
        "action": "run", "command": "ptest doctor --fix",
        "reason": next_action.BASELINE_REFUSED}


# ---- A4: a crashing end helper prints the unavailable line ------------------

def test_a_crashing_decision_prints_the_unavailable_line(
        case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(next_action, "aggregate", boom)
    code, rest, line = _main(monkeypatch, capsys, root, domain, "--full")
    assert code == 0
    assert line == ("ptest: next: rerun-once · "
                    + next_action.UNAVAILABLE_REASON)


# ---- N2: Problems raised out of the run (queue, timeout, cancel) ------------

@pytest.mark.parametrize("problem_code,exit_code", [
    ("queue-timeout", 75), ("coordinator-unavailable", 75),
    ("execution-timeout", 124), ("cancelled", 130),
])
def test_problem_exits_end_with_one_decided_line(
        case, monkeypatch, capsys, problem_code, exit_code):
    domain = case.domain()
    root = _project(case, domain)

    def refuse(*args, **kwargs):
        raise C.Problem(code=problem_code, message="refused by the test",
                        phase="admission")

    monkeypatch.setattr(operations, "execute", refuse)
    code, rest, line = _main(monkeypatch, capsys, root, domain, "--full")
    assert code == exit_code
    assert f"{problem_code}: refused by the test" in rest
    assert PREFIX not in rest
    assert line == next_action.render_line(
        next_action.decide_next(next_action.NextInput(
            exit_code=exit_code, problem_code=problem_code)))
    assert _plain(line).startswith("rerun-once")


def test_single_project_cancel_has_one_final_line(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)
    _fault(monkeypatch, "problem:cancelled:0")
    code, rest, line = _main(monkeypatch, capsys, root, domain, "--full")
    assert code == 70
    assert PREFIX not in rest
    assert line is not None and line.startswith(PREFIX + "rerun-once")


# ---- no-run outcomes through the real flow ----------------------------------

def test_already_verified_full_run_ends_continue(case, monkeypatch, capsys):
    from test_monorepo_full_skip import _green

    domain = case.domain()
    root = _project(case, domain)
    config = config_api.resolve_config(root).config
    _green(domain, config)
    code, rest, line = _main(monkeypatch, capsys, root, domain, "--full")
    assert code == 0, rest
    assert "already verified" in rest, rest
    assert line == "ptest: next: continue · already verified"
    assert PREFIX not in rest


def test_joined_full_run_ends_continue(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)
    original = operations._full_pre_admission

    def join(domain_, config, checkout, request, run_id, signals):
        gated = operations._gated_full_result(
            run_id, checkout, config, request, C.Status.PASSED, 0, None)
        assert gated is not None
        return "join", gated, False

    monkeypatch.setattr(operations, "_full_pre_admission", join)
    code, rest, line = _main(monkeypatch, capsys, root, domain, "--full")
    assert original is not operations._full_pre_admission
    assert code == 0, rest
    assert line == "ptest: next: continue · joined the running full run"
    assert PREFIX not in rest


# ---- line text end to end (acceptance 1 and 2) -----------------------------

def test_acceptance_2_counted_failures_say_2_failed(case):
    """The runner reports counts under xdist; two failing tests -> "2 failed"."""
    from test_run_output import _xdist_project

    domain = case.domain(slots=4, jobs=4)
    root = _xdist_project(case, domain)
    path = root / "tests" / "test_logger.py"
    path.write_text(path.read_text().replace(
        "assert True", "assert False", 2), encoding="utf-8")
    done = case.invoke(domain, root, "tests/test_logger.py", timeout=120)
    rest = done.stderr.decode("utf-8", "replace")
    assert done.code == 1, rest
    assert "2 failed" in rest, rest
    assert done.next_line == "ptest: next: fix-failures ptest · 2 failed"
    assert PREFIX not in rest


def test_acceptance_1_bare_pass_with_deferred_names_the_gate(
        case, monkeypatch, capsys):
    from test_tiered_smoke import Project, GATE_HINT

    project = Project.recorded(case)
    project.edit_users_body()
    project.add_field("age: int")
    monkeypatch.chdir(project.root)
    code = cli.main(("--fixture-domain", str(project.domain.root)))
    rest, line = support.split_next(capsys.readouterr().err)
    assert code == 0, rest
    assert project.ran(), "the bare run must execute tests"
    assert re.fullmatch(
        r"ptest: next: continue · deferred \d+ \(.+\) · "
        + re.escape(GATE_HINT), line), line
    assert PREFIX not in rest


@pytest.mark.parametrize("broken", ["raises", "none", "closed"])
def test_a_broken_stderr_never_changes_the_exit_code(
        monkeypatch, broken):
    """A4/N6: writing the final line is best effort."""
    class Raises:
        def isatty(self):
            return False

        def write(self, text):
            raise BrokenPipeError(32, "Broken pipe")

        def flush(self):
            raise BrokenPipeError(32, "Broken pipe")

    class Closed(Raises):
        def write(self, text):
            raise ValueError("I/O operation on closed file")

    monkeypatch.setattr(sys, "stderr", {
        "raises": Raises(), "none": None, "closed": Closed()}[broken])
    cli._end(cli._Ledger(), 0)  # must not raise


def _exit_with_closed_stderr_pipe(cmd, cwd) -> int:
    """Run ``cmd`` with stderr on a pipe whose read end is already closed.

    Every stderr write of the child then fails with EPIPE (Python ignores
    SIGPIPE), deterministically and without a race against a reader.
    """
    read_end, write_end = os.pipe()
    os.close(read_end)
    env = {key: value for key, value in os.environ.items()
           if key not in support.CONTROL_VARS}
    try:
        done = subprocess.run(cmd, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=write_end,
                              timeout=60, start_new_session=True)
    finally:
        os.close(write_end)
    return done.returncode


def test_end_with_a_closed_stderr_pipe_exits_with_the_returned_code(tmp_path):
    """N6: the final line must not leave a failing flush for interpreter
    shutdown: CPython turns a failed shutdown flush into exit 120."""
    code = _exit_with_closed_stderr_pipe(
        [sys.executable, "-c",
         "import sys\nfrom ptest import cli\n"
         "cli._end(cli._Ledger(), 0)\nsys.exit(0)"], tmp_path)
    assert code == 0


def test_quiet_pass_with_a_closed_stderr_pipe_exits_0(case):
    """N6 end to end: a green ``ptest -q`` whose stderr reader is gone exits
    0, as it did before the ``next:`` line existed."""
    domain = case.domain()
    root = _project(case, domain)
    cmd = [sys.executable, "-m", "ptest", "--fixture-domain", str(domain.root)]
    args = ("-q", "--", "literal", "x")
    done = case.invoke(domain, root, *args, timeout=60)
    # Control: with an open stderr the same run passes and -q prints only
    # the final line.
    assert done.code == 0, done.stderr
    assert done.stderr == b"", done.stderr
    assert done.next_line == "ptest: next: continue · passed"
    assert _exit_with_closed_stderr_pipe([*cmd, *args], root) == 0
