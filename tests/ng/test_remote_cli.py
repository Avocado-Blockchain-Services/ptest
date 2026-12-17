"""Remote fake path through the CLI (0.9.0 stage 1, orchestration + wiring).

Oracles: base spec docs/superpowers/specs/2026-10-02-remote-fake-queue-design.md
(section 1 activation, 5 verdicts, 6 output, never-a-real-green, acceptance
1, 2, 5-8) and the amendment docs/specs/2026-12-14-ptest-0.9.0-remote-fake-queue.md
(M2/M3 refusals and stores, M7 monorepo next line, acceptance 9-13). Every test
runs ``cli.main`` in process on a tiny committed pytest project, ``delay:0``
and an explicit ``--timeout``; the fake never runs a test, so nothing here
waits on a real runner.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest

import support
from ptest import cli, contracts as C, history, lastgreen, next_action, operations
from ptest import remote, remote_pack, scheduler, selection_store, source, verified

PREFIX = "ptest: next: "
NOT_TESTED = "the code was not tested"
TIMEOUT = ("--timeout", "30")


class _Local(Exception):
    """Raised by a patched local executor: the local path was entered."""


def _tests(count: int) -> str:
    return "".join(f"def test_{i}():\n    pass\n" for i in range(count))


def _pytest_toml(project_id: str) -> str:
    return support.ptest_toml_text(
        kind="pytest", launcher=(sys.executable,), args=("-q", "-p", "no:xdist"),
        test_roots=("tests",), project_id=project_id)


def _project_id(root: Path) -> str:
    text = (root / ".ptest.toml").read_text(encoding="utf-8")
    return text.split('project_id = "', 1)[1].split('"', 1)[0]


def _project(case, domain, files=None):
    """Committed pytest project: 5 static tests in 2 files, one task."""
    root = case.project(domain, kind="pytest")
    (root / ".ptest.toml").write_text(_pytest_toml(_project_id(root)), encoding="utf-8")
    for name, body in (files or {"tests/test_a.py": _tests(3),
                                 "tests/test_b.py": _tests(2)}).items():
        support.write_file(root / name, body)
    support.init_git_repo(root)
    return root


def _two_task_project(case, domain):
    """Two unit folders of 250 static tests: weight 500 -> two tasks."""
    return _project(case, domain, {"tests/a/test_a.py": _tests(250),
                                   "tests/b/test_b.py": _tests(250)})


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("PTEST_REMOTE", "PTEST_REMOTE_FAKE", "PYTEST_ADDOPTS",
                 "PTEST_EXECUTION", "PTEST_RUN_ID"):
        monkeypatch.delenv(name, raising=False)


def _run(monkeypatch, capsys, root, domain, *args, fake="delay:0", remote_mode="fake"):
    """(exit code, stderr before the final line, final next line)."""
    if remote_mode is not None:
        monkeypatch.setenv("PTEST_REMOTE", remote_mode)
    if fake is not None:
        monkeypatch.setenv("PTEST_REMOTE_FAKE", fake)
    monkeypatch.chdir(root)
    code = cli.main(("--fixture-domain", str(domain.root), *args))
    rest, line = support.split_next(capsys.readouterr().err)
    return code, rest, line


def _full(monkeypatch, capsys, root, domain, *extra, fake="delay:0"):
    return _run(monkeypatch, capsys, root, domain, "--full", *TIMEOUT, *extra, fake=fake)


def _no_run_dirs(domain) -> bool:
    remote_dir = domain.root / "remote"
    return not remote_dir.exists() or not any(remote_dir.iterdir())


def _next(line):
    assert line is not None and line.startswith(PREFIX), line
    return line[len(PREFIX):]


# ---- scenarios end to end (base 4/5/6; acceptance 2, 5) ----------------------

ONE_TASK = [
    ("delay:0", 79, "ptest: simulated passed · 1 tasks · 5 tests · not a real green (exit 79)",
     "passed"),
    ("delay:0,fail:0", 1, "ptest: simulated failed · 1 tasks · 5 tests · 1 failed (exit 1)",
     "failed"),
    ("delay:0,lost:0", 70, "ptest: simulated incomplete · report-invalid · 0/1 tasks (exit 70)",
     "incomplete"),
    ("delay:0,malformed:0", 70,
     "ptest: simulated incomplete · report-invalid · 0/1 tasks (exit 70)", "incomplete"),
    ("delay:0,wrong-hash:0", 70,
     "ptest: simulated incomplete · report-invalid · 0/1 tasks (exit 70)", "incomplete"),
    ("delay:0,wrong-files:0", 70,
     "ptest: simulated incomplete · report-invalid · 0/1 tasks (exit 70)", "incomplete"),
]


@pytest.mark.parametrize("fake,code,end,verdict", ONE_TASK)
def test_one_task_scenarios_end_to_end(case, monkeypatch, capsys, fake, code, end, verdict):
    domain = case.domain()
    root = _project(case, domain)
    got, err, line = _full(monkeypatch, capsys, root, domain, fake=fake)
    assert got == code
    assert f"ptest: {root.name} · remote (simulated) · 1 tasks · 2 test files" in err
    assert end in err.splitlines()
    assert _next(line) == f"report · simulated {verdict}: {NOT_TESTED}"
    assert _no_run_dirs(domain)


def test_failed_node_id_is_printed_on_its_own_line(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)
    _, err, _ = _full(monkeypatch, capsys, root, domain, fake="delay:0,fail:0")
    assert "ptest: failed: tests/test_a.py::fake-failure" in err.splitlines()


def test_two_tasks_one_failed_one_lost_is_incomplete(case, monkeypatch, capsys):
    domain = case.domain()
    root = _two_task_project(case, domain)
    got, err, line = _full(monkeypatch, capsys, root, domain, fake="delay:0,fail:0,lost:1")
    assert got == 70
    assert f"ptest: {root.name} · remote (simulated) · 2 tasks · 2 test files" in err
    assert "ptest: simulated incomplete · report-invalid · 1/2 tasks (exit 70)" in err
    assert _next(line) == f"report · simulated incomplete: {NOT_TESTED}"


def test_two_tasks_pass(case, monkeypatch, capsys):
    domain = case.domain()
    root = _two_task_project(case, domain)
    got, err, line = _full(monkeypatch, capsys, root, domain)
    assert got == 79
    assert ("ptest: simulated passed · 2 tasks · 500 tests · not a real green (exit 79)"
            in err)
    assert _next(line) == f"report · simulated passed: {NOT_TESTED}"


def test_empty_suite_is_exit_5_with_its_own_reason(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain, {"tests/readme.txt": "no tests here\n"})
    got, err, line = _full(monkeypatch, capsys, root, domain)
    assert got == 5
    assert "ptest: simulated failed · no test files found (exit 5)" in err.splitlines()
    assert _next(line) == "report · simulated: no test files found"
    assert _no_run_dirs(domain)


# ---- time seams: deadline, progress, Ctrl-C (base 5; amendment M2) -----------

class _Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _fake_time(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(remote, "_monotonic", clock.monotonic)
    monkeypatch.setattr(remote, "_sleep", clock.sleep)
    return clock


def _spy_queue(monkeypatch):
    made = []
    original = remote._make_queue

    def spy(scenario):
        queue = original(scenario)
        made.append(queue)
        return queue
    monkeypatch.setattr(remote, "_make_queue", spy)
    return made


def test_deadline_gives_execution_timeout_after_the_pre_cancel_snapshot(
        case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)
    _fake_time(monkeypatch)
    made = _spy_queue(monkeypatch)
    got, err, line = _run(monkeypatch, capsys, root, domain, "--full",
                          "--timeout", "1", fake="delay:0,hang:0")
    assert got == 70
    assert "ptest: simulated incomplete · execution-timeout · 0/1 tasks (exit 70)" in err
    assert "report-invalid" not in err
    assert _next(line) == f"report · simulated incomplete: {NOT_TESTED}"
    assert len(made) == 1 and len(made[0].cancelled) == 1
    assert _no_run_dirs(domain)


def test_progress_line_about_every_fifteen_seconds(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)
    _fake_time(monkeypatch)
    _, err, _ = _run(monkeypatch, capsys, root, domain, "--full",
                     "--timeout", "40", fake="delay:0,hang:0")
    progress = [item for item in err.splitlines()
                if re.fullmatch(r"ptest: remote \(simulated\) · 0/1 tasks done · \S+", item)]
    assert len(progress) == 2


def test_ctrl_c_cancels_the_fake_job_and_exits_130(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)
    made = _spy_queue(monkeypatch)

    def interrupt(_seconds):
        raise KeyboardInterrupt
    monkeypatch.setattr(remote, "_sleep", interrupt)
    got, err, line = _full(monkeypatch, capsys, root, domain, fake="delay:0,hang:0")
    assert got == 130
    assert "ptest: simulated cancelled · 0/1 tasks (exit 130)" in err.splitlines()
    assert _next(line) == f"report · simulated cancelled: {NOT_TESTED}"
    assert len(made) == 1 and len(made[0].cancelled) == 1
    assert _no_run_dirs(domain)


@pytest.mark.parametrize("how", ["fresh", "pack"])
def test_changed_during_run_is_incomplete_70_not_a_refusal(
        case, monkeypatch, capsys, how):
    domain = case.domain()
    root = _project(case, domain)
    if how == "fresh":
        monkeypatch.setattr(remote_pack, "fresh", lambda config, listing: False)
    else:
        def changed(listing, run_dir):
            raise remote_pack.ChangedDuringRun("changed")
        monkeypatch.setattr(remote_pack, "write_pack", changed)
    got, err, line = _full(monkeypatch, capsys, root, domain)
    assert got == 70
    assert "ptest: simulated incomplete · changed-during-run · 0/1 tasks (exit 70)" in err
    assert _next(line) == f"report · simulated incomplete: {NOT_TESTED}"
    assert _no_run_dirs(domain)


def test_quiet_keeps_only_the_next_line(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)
    got, err, line = _full(monkeypatch, capsys, root, domain, "-q")
    assert got == 79
    assert err == ""
    assert _next(line) == f"report · simulated passed: {NOT_TESTED}"


# ---- activation (base 1; amendment M2) ---------------------------------------

def test_unknown_value_names_the_accepted_one_on_every_run_command(
        case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)
    for args in ((), ("--full",), ("--full", "tests"), ("tests/test_a.py",)):
        got, err, line = _run(monkeypatch, capsys, root, domain, *args,
                              remote_mode="cloud", fake=None)
        assert got == 2, args
        assert "fake" in err
        assert _next(line).startswith("fix-command"), args


@pytest.mark.parametrize("command", [("help",), ("status",)])
def test_help_and_status_ignore_the_variable(case, monkeypatch, capsys, command):
    domain = case.domain()
    root = _project(case, domain)
    monkeypatch.chdir(root)
    base = cli.main(("--fixture-domain", str(domain.root), *command))
    capsys.readouterr()
    monkeypatch.setenv("PTEST_REMOTE", "cloud")
    assert cli.main(("--fixture-domain", str(domain.root), *command)) == base
    assert "PTEST_REMOTE" not in capsys.readouterr().err


@pytest.mark.parametrize("args,env", [
    (("--full", "tests"), "fake"),   # scoped full request stays local
    ((), "fake"),                    # bare ptest (and its promoted full run)
    (("--full",), ""),               # empty value is off
])
def test_not_activated_stays_local(case, monkeypatch, capsys, args, env):
    domain = case.domain()
    root = _project(case, domain)

    def forbidden(*a, **k):
        raise AssertionError("remote path entered")

    def local(*a, **k):
        raise _Local
    monkeypatch.setattr(remote, "run_project", forbidden)
    monkeypatch.setattr(operations, "execute", local)
    monkeypatch.setenv("PTEST_REMOTE", env)
    monkeypatch.chdir(root)
    try:
        cli.main(("--fixture-domain", str(domain.root), *args))
    except _Local:
        pass
    capsys.readouterr()


def test_unset_never_imports_a_remote_module(case):
    domain = case.domain()
    root = _project(case, domain)
    script = (
        "import sys\n"
        "from types import SimpleNamespace\n"
        "from ptest import cli, contracts as C, operations\n"
        "operations.execute = lambda d, c, r: SimpleNamespace(\n"
        "    reasons=(), exit_code=0, status=C.Status.PASSED, counts=None)\n"
        "cli.main(('--fixture-domain', sys.argv[1], '--full'))\n"
        "cli.main(('--fixture-domain', sys.argv[1]))\n"
        "sys.stdout.write(repr(sorted(\n"
        "    m for m in sys.modules if m.startswith('ptest.remote'))) + '\\n')\n")
    for value in (None, ""):
        env = {k: v for k, v in os.environ.items() if k != "PTEST_REMOTE"}
        if value is not None:
            env["PTEST_REMOTE"] = value
        done = subprocess.run(
            [sys.executable, "-c", script, str(domain.root)], cwd=root, env=env,
            capture_output=True, text=True, timeout=60)
        assert done.stdout.strip().splitlines()[-1] == "[]", done.stderr


# ---- refusals (amendment M3) -------------------------------------------------

@pytest.mark.parametrize("flags,name", [
    (("--workers", "2"), "--workers"),
    (("--no-setup",), "--no-setup"),
    (("--cov",), "--cov"),
    (("--result-json", "out.json"), "--result-json"),
    (("--queue-timeout", "5"), "--queue-timeout"),
    (("--shadow",), "shadow"),
])
def test_unsupported_flags_exit_2_naming_the_flag(case, monkeypatch, capsys, flags, name):
    domain = case.domain()
    root = _project(case, domain)
    got, err, line = _full(monkeypatch, capsys, root, domain, *flags)
    assert got == 2
    assert name in err
    assert _next(line).startswith("fix-command")
    assert _no_run_dirs(domain)
    assert not (root / "out.json").exists()


@pytest.mark.parametrize("flags", [("--again",), ("-q",), ("-v",)])
def test_accepted_flags_still_simulate(case, monkeypatch, capsys, flags):
    domain = case.domain()
    root = _project(case, domain)
    got, _, line = _full(monkeypatch, capsys, root, domain, *flags)
    assert got == 79
    assert _next(line).startswith("report · simulated passed")


@pytest.mark.parametrize("fake", ["bogus", "fail:x", "delay:-1", "fail:5"])
def test_invalid_scenario_is_a_usage_error(case, monkeypatch, capsys, fake):
    domain = case.domain()
    root = _project(case, domain)
    got, err, line = _full(monkeypatch, capsys, root, domain, fake=fake)
    assert got == 2
    assert "PTEST_REMOTE_FAKE" in err
    assert _next(line).startswith("fix-command")
    assert _no_run_dirs(domain)


def test_flags_are_only_refused_on_the_fake_path(case, monkeypatch, capsys):
    """--workers with ``--full <folder>`` is a local request: no refusal."""
    domain = case.domain()
    root = _project(case, domain)

    def local(*a, **k):
        raise _Local
    monkeypatch.setattr(operations, "execute", local)
    monkeypatch.setenv("PTEST_REMOTE", "fake")
    monkeypatch.chdir(root)
    try:
        cli.main(("--fixture-domain", str(domain.root), "--full", "--workers", "2", "tests"))
    except _Local:
        pass
    assert "not available with PTEST_REMOTE" not in capsys.readouterr().err


# ---- never a real green (negative contracts; acceptance 6, 7) ----------------

def _snapshot(domain, root):
    """Bytes of every state file the fake path must leave alone."""
    skip_remote = domain.root / "remote"
    # seen-versions/ is the update-check note every run command writes at
    # startup, before the path is chosen; it is not a result store.
    skip_startup = domain.root / "seen-versions"
    found = {}
    for path in sorted(domain.root.rglob("*")):
        if (root in path.parents or path == root
                or skip_remote in (path, *path.parents)
                or skip_startup in (path, *path.parents)):
            continue
        if path.is_file():
            found[str(path.relative_to(domain.root))] = hashlib.sha256(
                path.read_bytes()).hexdigest()
    return found


def _patch_writers(monkeypatch):
    def boom(name):
        def raiser(*a, **k):
            raise AssertionError(f"fake path called {name}")
        return raiser
    targets = [
        (operations, "execute"), (cli, "_execute"), (cli, "_note_run"),
        (history, "publish_outcome"), (history, "claim_full_lease"),
        (history, "record_next_outcome"), (history, "_withdraw_verified"),
        (history, "read_history"), (history, "read_full_lease"),
        (verified, "record_green"), (verified, "forget"),
        (lastgreen, "record_pass"), (lastgreen, "record_failure"),
        (selection_store, "open_store"), (source, "snapshot"),
        (source, "ensure_fingerprint_key"), (scheduler, "enqueue"),
        (scheduler, "initialize"), (scheduler, "prepare_state_directory"),
    ]
    for module, name in targets:
        monkeypatch.setattr(module, name, boom(f"{module.__name__}.{name}"))


@pytest.mark.parametrize("fake,code", [
    ("delay:0", 79), ("delay:0,fail:0", 1), ("delay:0,lost:0", 70)])
def test_no_state_store_changes_and_no_writer_runs(
        case, monkeypatch, capsys, fake, code):
    domain = case.domain()
    root = _project(case, domain)
    before = _snapshot(domain, root)
    _patch_writers(monkeypatch)
    got, _, line = _full(monkeypatch, capsys, root, domain, fake=fake)
    assert got == code
    assert _next(line).startswith("report · simulated")
    assert _snapshot(domain, root) == before
    assert not list(domain.root.rglob("next-outcome.json"))
    assert _no_run_dirs(domain)


def test_a_real_full_after_a_simulated_pass_still_executes(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)
    before = _snapshot(domain, root)
    assert _full(monkeypatch, capsys, root, domain)[0] == 79
    assert _snapshot(domain, root) == before   # every skip input is unchanged

    def local(*a, **k):
        raise _Local
    monkeypatch.setattr(operations, "execute", local)
    monkeypatch.delenv("PTEST_REMOTE")
    monkeypatch.chdir(root)
    with pytest.raises(_Local):
        cli.main(("--fixture-domain", str(domain.root), "--full"))


def test_agent_guidance_is_byte_identical():
    # Oracle: the 0.9.0 remote spec's "guidance unchanged" contract (M4, acceptance 12).
    # O13.1 of the 0.10.0 optimize spec changes the guide deliberately by one line
    # (the slow-tests advice); J14.1 of the 0.12.0 jest spec changes line 4
    # (the jest word); this pin keeps guarding against any other edit.
    path = Path(__file__).resolve().parents[2] / "docs" / "ptest-agent.md"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == (
        "1377775500da65664b6c775d64cb7d0c3e000fc02d096b5a7de73b99ef11273c")


# ---- monorepo (base 6; amendment M7) -----------------------------------------

def _monorepo(domain):
    root = domain.root / "mono"
    root.mkdir()
    support.write_file(root / ".ptest.toml",
                       'version = 2\n[monorepo]\nchildren = ["py", "web"]\n')
    support.write_file(root / "py" / ".ptest.toml", _pytest_toml("11" * 16))
    support.write_file(root / "py" / "tests" / "test_a.py", _tests(3))
    support.write_file(
        root / "web" / ".ptest.toml",
        support.ptest_toml_text(kind="command", launcher=("true",), args=(),
                                full_args=(), project_id="22" * 16))
    support.write_file(root / "web" / "input.txt", "one\n")
    support.init_git_repo(root)
    return root


def _stub_local(monkeypatch, status, code):
    calls = []

    def fake(domain, config, request):
        calls.append(config)
        decision = next_action.decide_next(
            next_action.NextInput(exit_code=code, status=status))
        return types.SimpleNamespace(reasons=(), exit_code=code, status=status,
                                     counts=None, next_action=decision)
    monkeypatch.setattr(operations, "execute", fake)
    return calls


@pytest.mark.parametrize("status,local_code,code,action", [
    (C.Status.PASSED, 0, 79, "report · simulated passed"),
    (C.Status.FAILED, 1, 1, "fix-failures"),
    (C.Status.INCOMPLETE, 70, 70, "report · simulated passed"),
    (C.Status.FAILED, 2, 2, "fix-failures"),
])
def test_monorepo_simulates_pytest_child_and_runs_the_other_locally(
        case, monkeypatch, capsys, status, local_code, code, action):
    domain = case.domain()
    root = _monorepo(domain)
    calls = _stub_local(monkeypatch, status, local_code)
    got, err, line = _full(monkeypatch, capsys, root, domain)
    assert got == code
    assert len(calls) == 1                       # only the command child ran locally
    assert "ptest: py · remote (simulated) · 1 tasks · 1 test files" in err
    totals = [item for item in err.splitlines() if item.startswith("ptest: total")]
    assert len(totals) == 1 and "simulated" in totals[0]
    assert re.search(r"· 1 simulated · 1 local · .* \(exit %d\)$" % code, totals[0])
    if action is not None:
        assert _next(line).startswith(action)
    assert _no_run_dirs(domain)


def test_monorepo_total_says_simulated_passed_never_plain_passed(
        case, monkeypatch, capsys):
    domain = case.domain()
    root = _monorepo(domain)
    _stub_local(monkeypatch, C.Status.PASSED, 0)
    got, err, line = _full(monkeypatch, capsys, root, domain)
    assert got == 79
    total = next(item for item in err.splitlines() if item.startswith("ptest: total"))
    assert total.startswith("ptest: total · simulated passed · 1 simulated · 1 local")
    assert _next(line) == f"report · simulated passed: {NOT_TESTED}"


def test_monorepo_simulated_failure_is_exit_1(case, monkeypatch, capsys):
    domain = case.domain()
    root = _monorepo(domain)
    _stub_local(monkeypatch, C.Status.PASSED, 0)
    got, err, line = _full(monkeypatch, capsys, root, domain, fake="delay:0,fail:0")
    assert got == 1
    assert "ptest: total · simulated failed · 1 simulated · 1 local" in err
    assert _next(line) == f"report · simulated failed: {NOT_TESTED}"


def test_monorepo_without_pytest_children_is_unchanged(case, monkeypatch, capsys):
    domain = case.domain()
    root = domain.root / "monocmd"
    root.mkdir()
    support.write_file(root / ".ptest.toml",
                       'version = 2\n[monorepo]\nchildren = ["web"]\n')
    support.write_file(
        root / "web" / ".ptest.toml",
        support.ptest_toml_text(kind="command", launcher=("true",), args=(),
                                full_args=(), project_id="33" * 16))
    support.write_file(root / "web" / "input.txt", "one\n")
    support.init_git_repo(root)
    _stub_local(monkeypatch, C.Status.PASSED, 0)
    got, err, _ = _full(monkeypatch, capsys, root, domain)
    assert got == 0
    assert "simulated" not in err


# ---- module-level contracts --------------------------------------------------

def test_requested_accepts_only_fake():
    assert remote.requested("fake") is True
    for value in ("cloud", "FAKE", " fake", "1"):
        with pytest.raises(C.Problem) as raised:
            remote.requested(value)
        assert raised.value.code == "invalid-config" and "fake" in raised.value.message


def test_format_total_names_both_kinds_and_the_verdict():
    assert remote.format_total(1, 2, 79, 3.0).startswith(
        "ptest: total · simulated passed · 1 simulated · 2 local · ")
    assert remote.format_total(2, 0, 130, 1.0).startswith(
        "ptest: total · simulated cancelled · 2 simulated · 0 local · ")
    assert "simulated incomplete" in remote.format_total(1, 1, 70, 1.0)
    assert "simulated failed" in remote.format_total(1, 1, 2, 1.0)
    assert remote.format_total(1, 1, 1, 1.0).endswith("(exit 1)")


# ---- final-review follow-ups (base §1 "run locally, unchanged"; D12) --------

def _command_project(domain, name="cmd"):
    root = domain.root / name
    root.mkdir()
    support.write_file(
        root / ".ptest.toml",
        support.ptest_toml_text(kind="command", launcher=("true",), args=(),
                                full_args=(), project_id="44" * 16))
    support.write_file(root / "input.txt", "one\n")
    support.init_git_repo(root)
    return root


@pytest.mark.parametrize("flags", [("--cov",), ("--workers", "2"),
                                   ("--no-setup",), ("--queue-timeout", "5")])
def test_refused_flags_leave_a_project_the_fake_path_never_touches_local(
        case, monkeypatch, capsys, flags):
    """Review MEDIUM: a non-pytest project runs locally, so nothing is refused."""
    domain = case.domain()
    calls = _stub_local(monkeypatch, C.Status.PASSED, 0)
    for root in (_command_project(domain), _monorepo_without_pytest(domain)):
        calls.clear()
        got, err, _ = _full(monkeypatch, capsys, root, domain, *flags)
        assert "not available with PTEST_REMOTE" not in err
        assert got == 0 and len(calls) == 1


def _monorepo_without_pytest(domain):
    root = domain.root / "monocmd2"
    root.mkdir()
    support.write_file(root / ".ptest.toml",
                       'version = 2\n[monorepo]\nchildren = ["web"]\n')
    support.write_file(
        root / "web" / ".ptest.toml",
        support.ptest_toml_text(kind="command", launcher=("true",), args=(),
                                full_args=(), project_id="55" * 16))
    support.write_file(root / "web" / "input.txt", "one\n")
    support.init_git_repo(root)
    return root


def test_monorepo_refused_flag_with_a_pytest_child_runs_no_child(
        case, monkeypatch, capsys):
    domain = case.domain()
    root = _monorepo(domain)
    calls = _stub_local(monkeypatch, C.Status.PASSED, 0)
    got, err, line = _full(monkeypatch, capsys, root, domain, "--cov")
    assert got == 2 and "--cov" in err
    assert calls == []
    assert _next(line).startswith("fix-command")


def _monorepo_local_first(domain):
    root = domain.root / "mono-web-first"
    root.mkdir()
    support.write_file(root / ".ptest.toml",
                       'version = 2\n[monorepo]\nchildren = ["web", "py"]\n')
    support.write_file(root / "py" / ".ptest.toml", _pytest_toml("66" * 16))
    support.write_file(root / "py" / "tests" / "test_a.py", _tests(3))
    support.write_file(
        root / "web" / ".ptest.toml",
        support.ptest_toml_text(kind="command", launcher=("true",), args=(),
                                full_args=(), project_id="77" * 16))
    support.write_file(root / "web" / "input.txt", "one\n")
    support.init_git_repo(root)
    return root


def test_monorepo_bad_scenario_is_refused_before_any_child_runs(
        case, monkeypatch, capsys):
    """Review LOW: PTEST_REMOTE_FAKE is validated once, before children."""
    domain = case.domain()
    root = _monorepo_local_first(domain)
    calls = _stub_local(monkeypatch, C.Status.PASSED, 0)
    got, err, line = _full(monkeypatch, capsys, root, domain, fake="bogus")
    assert got == 2 and "PTEST_REMOTE_FAKE" in err
    assert calls == []
    assert _next(line).startswith("fix-command")


def test_monorepo_simulated_ctrl_c_starts_no_later_local_child(
        case, monkeypatch, capsys):
    """Review LOW: after a simulated Ctrl-C no later child starts, of any kind."""
    domain = case.domain()
    root = _monorepo(domain)                     # children: py, then web
    calls = _stub_local(monkeypatch, C.Status.PASSED, 0)

    def interrupt(_seconds):
        raise KeyboardInterrupt
    monkeypatch.setattr(remote, "_sleep", interrupt)
    got, _, line = _full(monkeypatch, capsys, root, domain, fake="delay:0,hang:0")
    assert got == 130
    assert calls == []
    assert _next(line) == f"report · simulated cancelled: {NOT_TESTED}"
    assert _no_run_dirs(domain)
