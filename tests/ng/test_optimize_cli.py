"""``ptest optimize``: grammar, refusals, phases, negative contracts (spec O2-O11, O14, O15, O17).

Command tests run ``cli.main`` in process against a fixture domain and a real
Git repository; the history and selection readers are patched at their module
boundary where a test needs a published baseline (the real writers are covered
by the journey tests at the end, which run real pytest). Every test names its
oracle: a spec clause or a design row of docs/specs/2026-12-14-ptest-optimize.md
and .pipeline/design.md section 2.1.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
from dataclasses import replace
from pathlib import Path

import pytest

import support
from ptest import archive, cli, config as config_api, contracts as C
from ptest import history, operations, runners
from ptest import optimize_coverage as cov
from ptest import optimize_session as S
from ptest import selection_store
from ptest.adapters import pytest as pytest_adapter
from ptest.history import TestTiming

PROJECT_ID = "ab" * 16
COVERAGE = 'coverage_args = ["--cov=src", "--cov-report=term"]'
NEXT = re.compile(r"^ptest: next: (\S+)(?: (ptest[^·]*?))? · (.*)$")


# ---------------------------------------------------------------- helpers

def _project(case, domain, *, extra=COVERAGE, test_roots=("tests",),
             files=None, commit=True):
    root = case.project(domain, kind="pytest")
    support.write_ptest_toml(
        root, kind="pytest", launcher=(sys.executable,), args=("-q", "-p", "no:xdist"),
        test_roots=test_roots, project_id=PROJECT_ID, runner_extra=extra)
    for rel, text in (files or {
            "src/a.py": "def f():\n    return 1\n",
            "tests/test_a.py": "def test_a():\n    assert True\n"}).items():
        support.write_file(root / rel, text)
    support.write_file(root / ".gitignore", "__pycache__/\n.pytest_cache/\n")
    support.init_git_repo(root, commit=commit)
    return root


def _call(monkeypatch, capsys, domain, root, *args):
    monkeypatch.chdir(root)
    code = cli.main(("--fixture-domain", str(domain.root), "optimize", *args))
    captured = capsys.readouterr()
    assert captured.out == ""
    lines = captured.err.splitlines()
    return code, lines


def _next(lines):
    match = NEXT.match(lines[-1])
    assert match, lines[-1]
    assert sum(1 for line in lines if line.startswith("ptest: next: ")) == 1
    return match.group(1), match.group(2), match.group(3)


def _config(root):
    return config_api.resolve_config(root).config


def _checkout(root):
    return operations._checkout(_config(root))


def _dir(domain, root, *, create=False):
    return S.directory(domain, _checkout(root), create=create)


def _head(root):
    return support.git(root, "rev-parse", "HEAD").strip()


def _session(domain, root):
    return S.load(_dir(domain, root))


def _set(domain, root, **changes):
    d = _dir(domain, root)
    S.save(d, replace(S.load(d), **changes))


def _tree(path: Path, skip=()):
    out = {}
    for entry in sorted(path.rglob("*")):
        rel = entry.relative_to(path).as_posix()
        if any(rel == s or rel.startswith(s + "/") for s in skip):
            continue
        if entry.is_symlink():
            out[rel] = "link"
        elif entry.is_file():
            out[rel] = hashlib.sha256(entry.read_bytes()).hexdigest()
        else:
            out[rel] = "dir"
    return out


def _timings(*items):
    return tuple(TestTiming(test_id=i, file=i.split("::")[0], setup_s=0.0,
                            call_s=t, teardown_s=0.0) for i, t in items)


@pytest.fixture
def env(case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain)

    def call(*args):
        return _call(monkeypatch, capsys, domain, root, *args)

    return domain, root, call


@pytest.fixture
def baseline(monkeypatch):
    """Patch the two baseline readers (the writers have their own tests)."""
    state = {"head": None, "timings": _timings(("tests/test_a.py::test_slow", 5.0),
                                               ("tests/test_a.py::test_b", 0.2))}
    monkeypatch.setattr(history, "read_baseline_head", lambda d, c: state["head"])
    monkeypatch.setattr(history, "read_baseline_test_timings",
                        lambda d, c: state["timings"])
    monkeypatch.setattr(selection_store, "read_test_dependencies", lambda d, p: None)
    return state


def _started(env, **kw):
    domain, root, call = env
    code, lines = call("--start", *kw.get("budget", ()))
    assert code == 0, lines
    return _dir(domain, root)


def _lines_at(root, commit, mapping=None):
    return cov.encode_lines(mapping or {"src/a.py": ((1, 2),)}, commit=commit)


# ------------------------------------------------------------- O2 grammar

@pytest.mark.parametrize("args, expected", [
    ((), (None, None, None, None)),
    (("--start",), ("start", None, None, None)),
    (("--start", "--budget", "2.5"), ("start", 2.5, None, None)),
    (("api", "--start"), ("start", None, "api", None)),
    (("--done", "prune"), ("done-prune", None, None, None)),
    (("--done", "speed"), ("done-speed", None, None, None)),
    (("--abort",), ("abort", None, None, None)),
])
def test_o2_grammar_accepts(args, expected):
    """O2: the closed command grammar; child first."""
    parsed = cli.parse_argv(("optimize", *args))
    assert (parsed.optimize_action, parsed.optimize_budget_h, parsed.optimize_child,
            parsed.optimize_error) == expected


@pytest.mark.parametrize("args, code", [
    (("--bogus",), "unknown-option"), (("--json",), "unknown-option"),
    (("-q",), "unknown-option"), (("-v",), "unknown-option"),
    (("--start", "--abort"), "two-actions"),
    (("--done", "prune", "--start"), "two-actions"),
    (("--start", "--budget", "0.4"), "bad-budget"),
    (("--start", "--budget", "24.5"), "bad-budget"),
    (("--start", "--budget", "nan"), "bad-budget"),
    (("--start", "--budget", "-1"), "bad-budget"),
    (("--start", "--budget"), "bad-budget"),
    (("--budget", "2"), "budget-without-start"),
    (("--done",), "bad-done"), (("--done", "after"), "bad-done"),
    (("--start", "extra"), "unknown-option"),
])
def test_o2_usage_errors_are_data_never_raised(args, code):
    """O2.4: wrong use is a refuse code on ParsedArgs, never an exception."""
    assert cli.parse_argv(("optimize", *args)).optimize_error == code


def test_o2_usage_error_is_fix_command_exit_2(env):
    """O2.4 / R5: exit 2 with fix-command and one next line, nothing on stdout."""
    _, _, call = env
    code, lines = call("--start", "--abort")
    assert code == 2
    assert _next(lines) == ("fix-command", None, "optimize: one action at a time")


# ------------------------------------------------------------ O2 refusals

def test_r1_not_pytest(case, monkeypatch, capsys):
    """R1: any other runner is exit 2 fix-command."""
    domain = case.domain()
    root = case.project(domain, kind="command")
    support.init_git_repo(root)
    code, lines = _call(monkeypatch, capsys, domain, root)
    assert code == 2
    assert _next(lines) == (
        "fix-command", None,
        "optimize supports pytest, vitest and jest (this project runs command)")


def test_r2_monorepo_root_without_child_lists_children(case, monkeypatch, capsys):
    """R2: a monorepo root needs one child; the reason names the children."""
    domain = case.domain()
    root = domain.root / "mono"
    root.mkdir()
    (root / ".ptest.toml").write_text(
        'version = 2\n[monorepo]\nchildren = ["api", "web"]\n')
    for name in ("api", "web"):
        (root / name).mkdir()
        support.write_ptest_toml(root / name, kind="pytest", launcher=(sys.executable,),
                                 project_id=("%02x" % len(name)) * 16,
                                 runner_extra=COVERAGE)
    support.init_git_repo(root)
    code, lines = _call(monkeypatch, capsys, domain, root)
    assert code == 2
    assert _next(lines)[0] == "fix-command"
    assert "api web" in lines[-1]
    code, lines = _call(monkeypatch, capsys, domain, root, "nope")
    assert (code, _next(lines)[2]) == (2, "optimize: unknown child")
    code, lines = _call(monkeypatch, capsys, domain, root, "api")
    assert code == 0
    assert _next(lines)[0] == "tell-user"


def test_r2b_child_in_a_standalone_project(env):
    """R2b: a child name where there is no monorepo."""
    _, _, call = env
    code, lines = call("api")
    assert (code, _next(lines)[2]) == (2, "optimize takes no child here")


def test_r10_path_collision_without_session(env):
    """O2.6: a path named optimize and no session is the release wording; a
    session turns the bare call into the status call."""
    domain, root, call = env
    (root / "optimize").mkdir()
    code, lines = call()
    assert code == 2
    assert _next(lines)[2] == "optimize is both a command and a path here"
    assert any("ptest ./optimize" in line for line in lines)
    code, _ = call("--start")
    assert code == 0
    code, lines = call()
    assert code == 0 and _next(lines)[0] != "fix-command"


def test_not_initialized_is_exit_2(tmp_path, monkeypatch, capsys, case):
    """Not initialized: exit 2, a next line, nothing else."""
    domain = case.domain()
    empty = tmp_path / "empty"
    empty.mkdir()
    code, lines = _call(monkeypatch, capsys, domain, empty)
    assert code == 2
    assert _next(lines)[0] == "tell-user"


# ------------------------------------------------------- O4 and O17.2

def test_n1_status_without_session_creates_nothing(env):
    """O17.2 / N1: a status call prints the warning and creates nothing."""
    domain, root, call = env
    before = _tree(domain.root)
    code, lines = call()
    assert code == 0
    action, command, reason = _next(lines)
    assert action == "tell-user" and command is None
    assert "ptest optimize --start" in reason
    assert _tree(domain.root) == before
    assert _dir(domain, root) is None


def test_n2_abort_without_session(env):
    """O2.4 / N2: --abort without a session says no session, exit 0."""
    domain, root, call = env
    before = _tree(domain.root)
    code, lines = call("--abort")
    assert code == 0
    assert "ptest: optimize: no session" in lines
    assert _next(lines) == ("continue", None, "no session")
    assert _tree(domain.root) == before


@pytest.mark.parametrize("flag", ["prune", "speed"])
def test_done_without_session_is_refused(env, flag):
    """R4: --done without a session."""
    _, _, call = env
    code, lines = call("--done", flag)
    assert (code, _next(lines)) == (2, ("fix-command", None, "optimize: no session"))


# -------------------------------------------------------------- --start

def test_start_creates_the_session_and_sends_before(env):
    """O2 / O5.1: --start creates the session and says to measure."""
    domain, root, call = env
    code, lines = call("--start", "--budget", "2")
    assert code == 0
    assert _next(lines) == ("run", "ptest --full --cov --again",
                            "optimize: measure the suite before any change")
    session = _session(domain, root)
    assert (session.phase, session.budget_s, session.prune_budget_s) == (
        "before", 7200, 1800)
    assert {"launcher", "coverage_args", ".ptest.toml"} <= set(session.yardstick)


def test_start_twice_is_refused_r3(env):
    """R3: a second --start."""
    _, _, call = env
    call("--start")
    code, lines = call("--start")
    assert code == 2
    assert _next(lines) == ("fix-command", None,
                            "optimize: a session is already active (phase before)")


def test_start_refusals_r6_to_r9(case, monkeypatch, capsys):
    """R6-R9 and their order: archive, no coverage, dot root, addopts json."""
    def fresh(**kw):
        domain = case.domain()
        return domain, _project(case, domain, **kw)

    domain, root = fresh()
    (root / "tests_archive").mkdir()
    (root / "tests_archive" / "ARCHIVE.md").write_text("# Archived tests\n")
    code, lines = _call(monkeypatch, capsys, domain, root, "--start")
    assert (code, _next(lines)[0]) == (2, "tell-user")
    assert "review tests_archive/ first" in lines[-1]

    domain, root = fresh(extra="")
    code, lines = _call(monkeypatch, capsys, domain, root, "--start")
    assert (code, _next(lines)[0]) == (2, "tell-user")
    assert "coverage_args with --cov" in lines[-1]

    domain, root = fresh(test_roots=(".",))
    code, lines = _call(monkeypatch, capsys, domain, root, "--start")
    assert (code, _next(lines)[0]) == (2, "tell-user")
    assert '"." test root' in lines[-1]

    domain, root = fresh()
    (root / "pytest.ini").write_text("[pytest]\naddopts = --cov-report=json\n")
    support.git_commit_all(root)
    code, lines = _call(monkeypatch, capsys, domain, root, "--start")
    assert (code, _next(lines)[0]) == (2, "tell-user")
    assert "move --cov-report=json to coverage_args" in lines[-1]
    assert _dir(domain, root) is None


# ------------------------------------------------------ before -> prune

def test_before_dirty_tree_is_fix_setup(env):
    """B1: a dirty tracked tree is fix-setup, never a measurement."""
    domain, root, call = env
    call("--start")
    (root / "src/a.py").write_text("def f():\n    return 2\n")
    code, lines = call()
    assert code == 0
    assert _next(lines) == ("fix-setup", "ptest optimize",
                            "optimize: commit or stash tracked changes first")


def test_before_without_lines_asks_for_the_run(env, baseline):
    """B2: no stored line data yet."""
    _, root, call = env
    call("--start")
    baseline["head"] = _head(root)
    _, lines = call()
    assert _next(lines)[:2] == ("run", "ptest --full --cov --again")


def test_before_to_prune_with_line_data(env, baseline):
    """O5.6 / D12: line data at HEAD = baseline head writes the worklist and
    starts prune."""
    domain, root, call = env
    d = _started(env)
    head = baseline["head"] = _head(root)
    S.write_file(d, "before.lines.json", _lines_at(root, head))
    code, lines = call()
    assert code == 0
    action, _, reason = _next(lines)
    assert (action, reason.split(",")[0]) == ("continue", "prune: archive clear duplicates by cluster")
    session = _session(domain, root)
    assert session.phase == "prune" and session.before_commit == head
    assert [t.test_id for t in session.targets] == ["tests/test_a.py::test_slow"]
    assert "Speed-up targets" in (d / "worklist.md").read_text()


def test_before_lines_at_another_commit_do_not_advance(env, baseline):
    """D12: stale line data (HEAD moved) is not a before measurement."""
    domain, root, call = env
    d = _started(env)
    old = _head(root)
    S.write_file(d, "before.lines.json", _lines_at(root, old))
    (root / "src/a.py").write_text("def f():\n    return 3\n")
    support.git_commit_all(root)
    baseline["head"] = _head(root)
    _, lines = call()
    assert _next(lines)[0] == "run"
    assert _session(domain, root).phase == "before"


def test_o17_3_kill_before_save_repeats_the_step(env, baseline, monkeypatch):
    """O17.3: a failure before the final save leaves phase and next line; the
    next call completes the step without a new full run."""
    domain, root, call = env
    d = _started(env)
    head = baseline["head"] = _head(root)
    S.write_file(d, "before.lines.json", _lines_at(root, head))
    real = S.save
    calls = {"n": 0}

    def boom(directory, session):
        calls["n"] += 1
        raise OSError("killed")

    monkeypatch.setattr(S, "save", boom)
    code, lines = call()
    assert code == 2 and calls["n"] == 1
    assert _session(domain, root).phase == "before"
    monkeypatch.setattr(S, "save", real)
    code, lines = call()
    assert code == 0 and _next(lines)[0] == "continue"
    assert _session(domain, root).phase == "prune"


def _status_pair(lines):
    action, command, reason = _next(lines)
    return action, command


@pytest.mark.parametrize("step", ["done-prune", "done-speed", "finish"])
def test_o17_3_kill_before_save_on_every_other_transition(env, baseline, monkeypatch, step):
    """O17.3: for prune->speed, speed->after and finish, a failure before the
    final write leaves the phase and the next line; the next call completes
    the step without a new full run."""
    domain, root, call = env
    if step == "done-prune":
        _in_prune(env, baseline)
        args, phase, done = ("--done", "prune"), "prune", "speed"
        patched = (S, "save")
    elif step == "done-speed":
        _in_speed(env, baseline)
        (root / "tests/test_a.py").write_text("def test_a():\n    assert 1\n")
        support.git_commit_all(root, "speed")
        args, phase, done = ("--done", "speed"), "speed", "after"
        patched = (S, "save")
    else:
        d, _ = _in_after(env, baseline)
        baseline["timings"] = _timings(("tests/test_a.py::test_slow", 1.0))
        _measure_after(domain, root, d, {"src/a.py": ((1, 2),)})
        args, phase, done = (), "after", None
        patched = (S, "finish")
    before_lines = call()[1] if step != "finish" else None
    real = getattr(*patched)

    def boom(*a, **k):
        raise OSError("killed")

    monkeypatch.setattr(*patched, boom)
    code, _ = call(*args)
    assert code == 2
    assert _session(domain, root).phase == phase
    monkeypatch.setattr(*patched, real)
    if step != "finish":
        assert _status_pair(call()[1]) == _status_pair(before_lines)
    code, lines = call(*args)
    assert code == 0, lines
    if done is not None:
        assert _session(domain, root).phase == done
    else:
        assert _session(domain, root) is None
        assert _next(lines)[0] == "tell-user"


@pytest.mark.parametrize("name, data", [
    ("session.json", b"{not json"),
    pytest.param("session.json", b"x" * (S.BOUNDS["session.json"] + 1), id="oversized"),
], ids=["malformed", "oversized"])
def test_o17_3_damaged_or_oversized_session_is_report(env, name, data):
    """O3.2 / E1: a damaged or oversized session.json is report, never a restart."""
    domain, root, call = env
    d = _started(env)
    (d / name).write_bytes(data)
    code, lines = call()
    assert code == 0
    assert _next(lines)[0] == "report"
    code, lines = call("--done", "prune")
    assert code == 2 and _next(lines)[0] == "report"
    code, lines = call("--abort")
    assert code == 0 and _next(lines)[0] == "tell-user"
    assert not (d / "session.json").exists()


# ----------------------------------------------------------- prune phase

def _in_prune(env, baseline):
    domain, root, call = env
    d = _started(env)
    head = baseline["head"] = _head(root)
    S.write_file(d, "before.lines.json", _lines_at(root, head))
    call()
    assert _session(domain, root).phase == "prune"
    return d


def test_p2_prune_deadline_passed(env, baseline):
    """O7.4 / P2: after the deadline the line says to move on."""
    domain, root, call = env
    _in_prune(env, baseline)
    _set(domain, root, phase_started={"before": 0.0, "prune": 1.0})
    code, lines = call()
    assert _next(lines) == ("run", "ptest optimize --done prune",
                            "prune budget used: commit and move on")


def test_done_prune_refuses_dirty_tree_p3(env, baseline):
    """O7.5 / P3: --done prune needs a clean tracked tree."""
    domain, root, call = env
    _in_prune(env, baseline)
    (root / "src/a.py").write_text("def f():\n    return 9\n")
    code, lines = call("--done", "prune")
    assert code == 2
    assert _next(lines) == ("fix-setup", "ptest optimize --done prune",
                            "optimize: commit or stash tracked changes first")
    assert _session(domain, root).phase == "prune"


def _archive_one(root, *, rows=True, failed_ok=True, text=None):
    """git mv a test into the archive and write ARCHIVE.md (as the recipe says)."""
    (root / "tests_archive/tests").mkdir(parents=True)
    shutil.move(root / "tests/test_a.py", root / "tests_archive/tests/test_a.py")
    (root / "tests/test_main.py").write_text("def test_main():\n    assert True\n")
    body = text if text is not None else (
        "# Archived tests\n\n| id | cluster | time | reason | covering test |\n"
        "|---|---|---|---|---|\n"
        "| tests/test_a.py::test_a | tests | 0.10 | duplicate-of "
        "tests/test_main.py::test_main | tests/test_main.py::test_main |\n"
        if rows else "# Archived tests\n\n| id | cluster | time | reason | covering test |\n"
        "|---|---|---|---|---|\n")
    (root / "tests_archive/ARCHIVE.md").write_text(body)
    support.git_commit_all(root, "archive")


@pytest.mark.parametrize("variant, expected", [
    ("no-row", "archived test has no row: tests/test_a.py::test_a"),
    ("bad-reason", "ARCHIVE.md: "),
    ("failed", "archived test failed in this session: tests/test_a.py::test_a"),
])
def test_done_prune_checks_the_archive_o17_6(env, baseline, variant, expected):
    """O7.5 / O17.6: a test without a row, an unknown reason and a failed
    test each refuse with the first violation as the reason."""
    domain, root, call = env
    d = _in_prune(env, baseline)
    if variant == "no-row":
        _archive_one(root, rows=False)
    elif variant == "bad-reason":
        _archive_one(root, text="# x\n\n| id | cluster | time | reason | covering test |\n"
                     "|---|---|---|---|---|\n| tests/test_a.py::test_a | t | 1 | because | x |\n")
    else:
        _archive_one(root)
        S.append_failed(d, ["tests/test_a.py::test_a[1]"])
    code, lines = call("--done", "prune")
    assert code == 2
    action, command, reason = _next(lines)
    assert (action, command) == ("fix-setup", "ptest optimize --done prune")
    assert reason.startswith(expected)
    assert _session(domain, root).phase == "prune"


def test_done_prune_clean_copies_deps_and_starts_speed(env, baseline, monkeypatch):
    """O7.6: archived tests' dependency sets are copied, phase speed starts;
    archiving nothing is valid."""
    domain, root, call = env
    d = _in_prune(env, baseline)
    code, lines = call("--done", "prune")
    assert code == 0
    assert _session(domain, root).phase == "speed"
    assert cov.decode_archived_deps((d / "archived-deps.json").read_bytes()) == {}
    assert _next(lines)[0] == "continue"


def test_done_prune_with_an_archived_test_records_its_deps(env, baseline, monkeypatch):
    """O7.6 / O9.6: the archived test's recorded dependencies are copied by
    function id; a test without data maps to None."""
    domain, root, call = env
    d = _in_prune(env, baseline)
    _archive_one(root)
    dep = selection_store.TestDependencies(
        nodeid="tests/test_a.py::test_a[1]", test_file="tests/test_a.py",
        functions=frozenset({("src/a.py", "f")}), modules=frozenset({"src/a.py"}),
        data=frozenset(), opaque=False)
    monkeypatch.setattr(selection_store, "read_test_dependencies",
                        lambda dom, pid: {dep.nodeid: dep})
    code, lines = call("--done", "prune")
    assert code == 0, lines
    stored = cov.decode_archived_deps((d / "archived-deps.json").read_bytes())
    assert stored["tests/test_a.py::test_a"].functions == frozenset({("src/a.py", "f")})


# ------------------------------------------------------------ speed phase

def _in_speed(env, baseline):
    domain, root, call = env
    d = _in_prune(env, baseline)
    call("--done", "prune")
    assert _session(domain, root).phase == "speed"
    return d


def test_speed_rows_and_s1(env, baseline):
    """O8.5 / S1: one before -> now row per target; the open count in the line."""
    domain, root, call = env
    d = _in_speed(env, baseline)
    code, lines = call()
    assert code == 0
    assert _next(lines)[0] == "continue"
    assert "speed: 1 of 1 targets left" in lines[-1]
    S.record_timings(d, {"tests/test_a.py::test_slow": 1.0})
    _, lines = call()
    assert any("[faster]" in line for line in lines)
    assert _next(lines) == ("run", "ptest optimize --done speed",
                            "speed: no target left: commit and move on")


def test_faster_time_goes_stale_when_the_target_file_changes(env, baseline):
    """persea smoke (0.12.1): after the after phase reverted the speed commit
    the finish line still counted the target faster, from a time measured on
    the reverted bytes. A time counts only while the file is unchanged."""
    domain, root, call = env
    d = _in_speed(env, baseline)
    target_file = root / "tests/test_a.py"
    S.record_timings(d, {"tests/test_a.py::test_slow": 1.0},
                     digests={"tests/test_a.py::test_slow": S.file_digest(target_file)})
    _, lines = call()
    assert any("[faster]" in line for line in lines), lines
    target_file.write_text(target_file.read_text() + "\n# reverted\n")
    _, lines = call()
    assert not any("[faster]" in line for line in lines), lines
    assert any("[open]" in line for line in lines), lines


def test_s2_speed_deadline(env, baseline):
    """O8.6 / S2."""
    domain, root, call = env
    _in_speed(env, baseline)
    _set(domain, root, phase_started={"speed": 1.0})
    _, lines = call()
    assert _next(lines) == ("run", "ptest optimize --done speed",
                            "speed budget used: commit and move on")


def test_left_slow_target_is_closed(env, baseline):
    """O8.5: a target logged left-slow is closed."""
    domain, root, call = env
    _in_speed(env, baseline)
    (root / "tests_archive").mkdir()
    (root / "tests_archive/ARCHIVE.md").write_text(
        "# x\n\n| id | cluster | time | reason | covering test |\n|---|---|---|---|---|\n\n"
        "## Left slow\n\n- tests/test_a.py::test_slow left-slow: not faster\n")
    _, lines = call()
    assert any("[left-slow]" in line for line in lines)
    assert _next(lines)[0] == "run"


def test_left_slow_parametrized_id_closes_that_target(env, baseline):
    """R20.19 smoke: a parametrized id copied from the speed table into
    ## Left slow parses and closes the target."""
    domain, root, call = env
    _in_speed(env, baseline)
    (root / "tests_archive").mkdir()
    (root / "tests_archive/ARCHIVE.md").write_text(
        "# x\n\n| id | cluster | time | reason | covering test |\n|---|---|---|---|---|\n\n"
        "## Left slow\n\n- tests/test_a.py::test_slow[p-1] left-slow: not faster\n")
    _, lines = call()
    assert not any("ARCHIVE.md:" in line for line in lines)


def test_damaged_archive_in_speed_is_said_not_hidden(env, baseline):
    """R20.19 smoke: an ARCHIVE.md that does not parse is named in the speed
    status (it used to show every target open and next: continue)."""
    domain, root, call = env
    _in_speed(env, baseline)
    (root / "tests_archive").mkdir()
    (root / "tests_archive/ARCHIVE.md").write_text(
        "# x\n\n| id | cluster | time | reason | covering test |\n|---|---|---|---|---|\n\n"
        "## Left slow\n\n- not an id at all left-slow: x\n")
    _, lines = call()
    assert any("ARCHIVE.md: line" in line for line in lines)
    assert _next(lines) == ("fix-setup", "ptest optimize",
                            "optimize: fix tests_archive/ARCHIVE.md")


def test_done_speed_nothing_changed_f2(env, baseline):
    """O9.1 / F2: no commit since the before commit finishes at once."""
    domain, root, call = env
    d = _in_speed(env, baseline)
    code, lines = call("--done", "speed")
    assert code == 0
    assert _next(lines) == ("tell-user", None, "optimize finished: nothing changed")
    assert not (d / "session.json").exists()
    assert (d / "last.json").exists() and (d / "mark.json").exists()
    assert S.read_last(d)["outcome"] == "nothing-changed"


def test_done_speed_refuses_a_test_archived_after_prune_d14(env, baseline):
    """O14.1 / D14: archiving after --done prune is refused at --done speed."""
    domain, root, call = env
    _in_speed(env, baseline)
    _archive_one(root)
    code, lines = call("--done", "speed")
    assert code == 2
    action, command, reason = _next(lines)
    assert (action, command) == ("fix-setup", "ptest optimize --done speed")
    assert reason.startswith("archived after --done prune")


def test_done_speed_with_a_commit_starts_after(env, baseline):
    """O8.7: a clean tree and a commit move to phase after (A1)."""
    domain, root, call = env
    _in_speed(env, baseline)
    (root / "tests/test_a.py").write_text("def test_a():\n    assert 1\n")
    support.git_commit_all(root, "speed")
    code, lines = call("--done", "speed")
    assert code == 0
    assert _next(lines) == ("run", "ptest --full --cov",
                            "optimize: measure the suite after the changes")
    assert _session(domain, root).phase == "after"


# ------------------------------------------------------------ after phase

def _in_after(env, baseline, *, archived=False):
    domain, root, call = env
    d = _in_prune(env, baseline)
    before = _session(domain, root).before_commit
    if archived:
        _archive_one(root)
    else:
        (root / "tests/test_a.py").write_text("def test_a():\n    assert 1\n")
        support.git_commit_all(root, "speed")
    code, lines = call("--done", "prune")
    assert code == 0, lines
    code, lines = call("--done", "speed")
    assert code == 0, lines
    assert _session(domain, root).phase == "after"
    return d, before


def _measure_after(domain, root, d, mapping, *, runs=1):
    S.write_file(d, "after.lines.json", cov.encode_lines(mapping, commit=_head(root)))
    _set(domain, root, after_runs=runs)


def test_a2_dirty_tree_in_after(env, baseline):
    """A2."""
    domain, root, call = env
    _in_after(env, baseline)
    (root / "src/a.py").write_text("def f():\n    return 7\n")
    _, lines = call()
    assert _next(lines)[:2] == ("fix-setup", "ptest optimize")


def test_after_clean_comparison_finishes_f1(env, baseline):
    """O9.5 / O11.1 / F1b: no lost line finishes; the mark is set; the session
    files go but last.json and mark.json stay."""
    domain, root, call = env
    d, _ = _in_after(env, baseline)
    baseline["timings"] = _timings(("tests/test_a.py::test_slow", 1.0))
    _measure_after(domain, root, d, {"src/a.py": ((1, 2),)})
    code, lines = call()
    assert code == 0
    assert _next(lines) == ("tell-user", None,
                            "optimize finished: nothing archived, review the commits")
    assert any("coverage: no covered line lost" in line for line in lines)
    assert not (d / "session.json").exists()
    assert S.read_mark(d) == pytest.approx(0.5)


def test_after_lost_line_names_the_archived_test_and_restore_round(env, baseline, monkeypatch):
    """O9.6/O9.7/O9.8 / A4, F3: the lost line names its archived test; one
    restore round; still lost at another commit finishes F3 with no run."""
    domain, root, call = env
    dep = selection_store.TestDependencies(
        nodeid="tests/test_a.py::test_a", test_file="tests/test_a.py",
        functions=frozenset({("src/a.py", "f")}), modules=frozenset({"src/a.py"}),
        data=frozenset(), opaque=False)
    monkeypatch.setattr(selection_store, "read_test_dependencies",
                        lambda dom, pid: {dep.nodeid: dep})
    d, _ = _in_after(env, baseline, archived=True)
    _measure_after(domain, root, d, {"src/a.py": ((1, 1),)})
    code, lines = call()
    assert code == 0
    assert _next(lines) == ("run", "ptest --full --cov",
                            "optimize: restore the listed tests first")
    assert any("tests/test_a.py::test_a" in line for line in lines)
    assert _session(domain, root).restore_round == 1
    # same commit: the same answer, kill-safe and without extra state
    _, again = call()
    assert _next(again) == _next(lines)
    # the agent restores (commit), measures again, still lost -> F3, no run
    (root / "tests_archive/tests/test_a.py").rename(root / "tests/test_a.py")
    (root / "tests_archive/ARCHIVE.md").write_text(
        "# x\n\n| id | cluster | time | reason | covering test |\n|---|---|---|---|---|\n")
    support.git_commit_all(root, "restore")
    _measure_after(domain, root, d, {"src/a.py": ((1, 1),)}, runs=2)
    code, lines = call()
    assert code == 0
    # every listed test is back, so nothing is left to restore (smoke finding)
    assert _next(lines) == ("tell-user", None, "optimize finished: lost lines no archived "
                            "test explains (often race branches)")
    assert any("src/a.py:2" in line for line in lines)
    assert S.read_last(d)["outcome"] == "lost-lines"


def test_lost_lines_are_never_answered_with_measure(env, baseline):
    """O9.7: lost lines whose archived test is no longer archived are still
    listed (as lines to revert), never answered with a plain measure line."""
    domain, root, call = env
    d, _ = _in_after(env, baseline)
    S.write_file(d, "archived-deps.json",
                 cov.encode_archived_deps({"tests/test_a.py::test_a": None}))
    _measure_after(domain, root, d, {"src/a.py": ((1, 1),)})
    code, lines = call()
    assert code == 0
    # nothing is left to restore (persea smoke): no empty "restore these tests" list
    # no restore means no new commit: a plain gate would be reused (persea smoke)
    assert _next(lines)[:2] == ("run", "ptest --full --cov --again")
    assert _next(lines)[2] == "optimize: measure again; lost lines may be race paths"
    assert not any("restore these tests" in line for line in lines)
    assert any("src/a.py:2" in line for line in lines)


def test_after_runs_exhausted_f4(env, baseline):
    """O9.9 / F4: three after runs without a clean comparison."""
    domain, root, call = env
    d, _ = _in_after(env, baseline)
    _set(domain, root, after_runs=3)
    code, lines = call()
    assert code == 0
    assert _next(lines) == ("tell-user", None,
                            "optimize finished: 3 after runs without a clean comparison")


def test_no_line_data_is_report_b4(env, baseline):
    """O5.3 / B4."""
    domain, root, call = env
    _in_after(env, baseline)
    _set(domain, root, problem="no-line-data")
    _, lines = call()
    assert _next(lines)[0] == "report"


@pytest.mark.parametrize("what", ["coverage_args", "test_roots", "pytest.ini", "measured"])
def test_a3_yardstick_and_measured_file_changes(env, baseline, what):
    """O9.4 / A3: a changed yardstick part or measured source file refuses the
    comparison and prints none."""
    domain, root, call = env
    d, _ = _in_after(env, baseline)
    _measure_after(domain, root, d, {"src/a.py": ((1, 2),)})
    if what == "coverage_args":
        support.write_ptest_toml(
            root, kind="pytest", launcher=(sys.executable,), args=("-q", "-p", "no:xdist"),
            test_roots=("tests",), project_id=PROJECT_ID,
            runner_extra='coverage_args = ["--cov=src", "--cov-report=term", "--cov-branch"]')
    elif what == "test_roots":
        (root / "other").mkdir()
        support.write_ptest_toml(
            root, kind="pytest", launcher=(sys.executable,), args=("-q", "-p", "no:xdist"),
            test_roots=("tests", "other"), project_id=PROJECT_ID, runner_extra=COVERAGE)
    elif what == "pytest.ini":
        (root / "pytest.ini").write_text("[pytest]\n")
    else:
        (root / "src/a.py").write_text("def f():\n    return 5\n")
    support.git_commit_all(root, "change")
    S.write_file(d, "after.lines.json", cov.encode_lines({"src/a.py": ((1, 2),)},
                                                          commit=_head(root)))
    code, lines = call()
    assert code == 0
    assert _next(lines) == ("tell-user", None, "optimize: before and after are not comparable")
    assert not any("lost" in line for line in lines)
    assert (d / "session.json").exists()


# ------------------------------------------------------------------ abort

@pytest.mark.parametrize("phase", ["before", "prune", "speed", "after"])
def test_o17_10_abort_in_every_phase_keeps_the_repository(env, baseline, phase):
    """O11.2 / O17.10: --abort ends the session in any phase, leaves the
    repository byte-identical, prints the before commit and the undo ways
    that apply (0.12.2: none here, so it says nothing is to undo), and
    leaves the mark alone."""
    domain, root, call = env
    if phase == "before":
        d = _started(env)
    elif phase == "prune":
        d = _in_prune(env, baseline)
    elif phase == "speed":
        d = _in_speed(env, baseline)
    else:
        d, _ = _in_after(env, baseline)
    S.write_mark(d, 123.0)
    snapshot = _tree(root)
    code, lines = call("--abort")
    assert code == 0
    assert _next(lines) == ("tell-user", None, "optimize aborted: archive and commits were kept")
    if phase == "after":    # _in_after committed a speed change
        assert any("git revert" in line for line in lines), lines
        assert not any("nothing to undo" in line for line in lines), lines
    else:
        assert any("nothing to undo" in line for line in lines), lines
        assert not any("git revert" in line for line in lines), lines
    assert not any("git mv" in line for line in lines), lines    # nothing archived
    assert _tree(root) == snapshot
    assert S.read_mark(d) == 123.0
    assert not (d / "session.json").exists()
    assert S.read_last(d)["outcome"] == "aborted"


# --------------------------------------------- O15.1 / O15.2 negative contracts

def _audited(domain, root, call):
    """Wrap ``call`` so every ptest optimize call proves O15.1 and O15.2: the
    repository, its .git and the state domain outside the session directory
    (leading directories may appear) are byte-identical around it."""
    checkout_id = _checkout(root).checkout_id
    own = f"checkouts/{checkout_id}/optimize"
    leading = {"checkouts", f"checkouts/{checkout_id}"}

    def state():
        return {k: v for k, v in _tree(domain.root, skip=(own, root.name)).items()
                if k not in leading}

    def around(*args):
        before = (state(), _tree(root), _tree(root / ".git"))
        result = call(*args)
        assert (state(), _tree(root), _tree(root / ".git")) == before, args
        return result

    around.state = state
    return around


def test_o15_state_outside_the_session_directory_is_untouched(env, baseline):
    """O15.2: around every ptest optimize call of a journey the state domain is
    byte-identical outside checkouts/<id>/optimize/; O15.1 the repository too."""
    domain, root, call = env
    around = _audited(domain, root, call)
    around()
    around("--start")
    d = _dir(domain, root)
    baseline["head"] = _head(root)
    S.write_file(d, "before.lines.json", _lines_at(root, baseline["head"]))
    around()
    around("--done", "prune")
    around()
    around("--abort")


def test_o15_4_no_forbidden_modules_or_config_keys():
    """O15.4: the command modules spawn only git and open no socket; no new key."""
    for name in ("optimize_cmd.py", "optimize_run.py"):
        text = (Path(__file__).parents[2] / "src/ptest" / name).read_text()
        assert "import socket" not in text
        assert "Popen" not in text and "os.system" not in text
    allowed = re.findall(r'_git\(\s*root,\s*((?:"[^"]+",?\s*)+)', (
        Path(__file__).parents[2] / "src/ptest/optimize_cmd.py").read_text())
    verbs = {a.split(",")[0].strip().strip('"') for a in allowed}
    assert verbs <= {"rev-parse", "status", "diff", "log"}


def test_o15_5_sessions_are_per_checkout(case, monkeypatch, capsys):
    """O15.5: a session in checkout A is invisible to checkout B."""
    domain = case.domain()
    a = _project(case, domain)
    b = _project(case, domain)
    assert _call(monkeypatch, capsys, domain, a, "--start")[0] == 0
    code, lines = _call(monkeypatch, capsys, domain, b)
    assert code == 0
    assert _next(lines)[2].startswith("optimize can take all night")
    assert _call(monkeypatch, capsys, domain, b, "--abort")[1][-1].endswith("no session")


# ---------------------------------------------------------- O14.4 hostile

def _hostile_payloads(name):
    """Empty, oversized, malformed and (lines files) traversal-key payloads."""
    rows = [b"", b"x" * (S.BOUNDS[name] + 1)]
    if name != "worklist.md":  # free-form markdown has no malformed form
        rows.append(b"not json")
    if name.endswith(".lines.json"):
        rows.append(b'{"version":1,"commit":"a","files":{"../x":[[1,2]]}}')
    return rows


@pytest.mark.parametrize("phase, name, args", [
    ("before", "before.lines.json", ()),
    ("prune", "worklist.md", ()),
    ("prune", "failed.json", ("--done", "prune")),
    ("speed", "timings.json", ()),
    ("speed", "archived-deps.json", ("--done", "speed")),
    ("after", "before.lines.json", ()),
    ("after", "after.lines.json", ()),
    ("after", "archived-deps.json", ()),
])
def test_o14_4_hostile_session_files_are_report_never_a_crash(
        env, baseline, phase, name, args):
    """O14.4: a session file that is empty, oversized, malformed or carries a
    traversal key, in a phase that reads it, is a `report` line (exit 0 for a
    status call, 2 for an action) and never a traceback or a silent restart; the
    phase stays and the file is left for the user to inspect."""
    domain, root, call = env
    if phase == "before":
        d = _started(env)
    elif phase == "prune":
        d = _in_prune(env, baseline)
    elif phase == "speed":
        d = _in_speed(env, baseline)
        if args:  # a commit, so --done speed does not short-cut to "nothing changed"
            _archive_one(root)
    else:
        d, _ = _in_after(env, baseline, archived=name == "archived-deps.json")
        if name == "archived-deps.json":
            # a lost line makes the after phase read the archived-deps map
            _measure_after(domain, root, d, {})
    original = (d / name).read_bytes() if (d / name).exists() else None
    for payload in _hostile_payloads(name):
        (d / name).write_bytes(payload)
        code, lines = call(*args)
        assert code == (2 if args else 0), (name, payload[:20], lines)
        assert _next(lines)[0] == "report", (name, payload[:20], lines)
        assert not any("Traceback" in line for line in lines)
        assert _session(domain, root).phase == phase
    if original is None:
        (d / name).unlink()
    else:
        (d / name).write_bytes(original)


def test_o14_4_hostile_archive_md_is_a_refusal(env, baseline):
    """O14.4: an oversized or malformed ARCHIVE.md refuses --done prune."""
    domain, root, call = env
    _in_prune(env, baseline)
    (root / "tests_archive").mkdir()
    for payload in (b"", b"\x00" * 10, b"x" * (archive.ARCHIVE_MAX_BYTES + 1),
                    b"| id | wrong |\n|---|---|\n",
                    b"| id | reason |\n|---|---|\n| ../../etc/passwd | x |\n"):
        (root / "tests_archive/ARCHIVE.md").write_bytes(payload)
        support.git_commit_all(root, "bad")
        code, lines = call("--done", "prune")
        assert code == 2
        assert _next(lines)[:2] == ("fix-setup", "ptest optimize --done prune")
        assert _next(lines)[2].startswith("ARCHIVE.md:")
        assert _session(domain, root).phase == "prune"


def test_template_in_the_recipe_parses():
    """O17.12 / design 2.2: the recipe's ARCHIVE.md template parses to 2 rows and
    1 left-slow item."""
    from ptest import checklist
    text = checklist.load_recipe("optimize")
    block = text.split("## ARCHIVE.md template", 1)[1].split("```markdown\n", 1)[1]
    parsed = archive.parse(block.split("```", 1)[0].encode())
    assert (len(parsed.rows), len(parsed.left_slow)) == (2, 1)


# ----------------------------------------------------- real pytest journeys
#
# Integration boundary: these two tests run real pytest through the ptest
# subprocess harness (each full run of the tiny project costs seconds), so
# they are the only ones that do. Everything above runs in process.

_LIB = "def f(x):\n    return x + 1\n\n\ndef g():\n    return 2\n"
_TESTS = {
    "pkg/__init__.py": "",
    "pkg/lib.py": _LIB,
    "pytest.ini": "[pytest]\npythonpath = .\ncache_dir = .pytest_cache\n",
    ".gitignore": "__pycache__/\n.pytest_cache/\n.coverage\n",
    "tests/test_a.py": ("from pkg.lib import f\n\n\ndef test_main():\n"
                        "    assert f(1) == 2\n"),
    "tests/test_copy.py": ("from pkg.lib import f\n\n\ndef test_copy():\n"
                           "    assert f(2) == 3\n"),
    "tests/test_g.py": "from pkg.lib import g\n\n\ndef test_g():\n    assert g() == 2\n",
}
_REAL_ENV = ("PYTEST_ADDOPTS", "PYTHONDONTWRITEBYTECODE", "PTEST_EXECUTION",
             "PTEST_RUN_ID", "PTEST_GRANT_NONCE", "PTEST_PYTEST_REPORT_PATH",
             "PTEST_PYTEST_ATTEMPT", "PTEST_PYTEST_EXECUTION",
             "PTEST_PYTEST_CHECKOUT_ROOT", "PTEST_PYTEST_CONFIG_PATH")


def _real_project(case, domain):
    root = case.project(domain, kind="pytest")
    support.write_ptest_toml(
        root, kind="pytest", launcher=(sys.executable,), args=("-q", "-p", "no:xdist"),
        test_roots=("tests",), project_id=PROJECT_ID,
        runner_extra='coverage_args = ["--cov=pkg", "--cov-report=term"]',
        tail='[selection]\nnon_input_outputs = [".coverage"]')
    for rel, text in _TESTS.items():
        support.write_file(root / rel, text)
    support.init_git_repo(root)
    return root


def _archive_files(root, *names, covering="tests/test_a.py::test_main"):
    rows = "".join(
        f"| tests/{n}.py | tests | 0.01 | duplicate-of {covering} | {covering} |\n"
        for n in names)
    (root / "tests_archive/tests").mkdir(parents=True, exist_ok=True)
    for n in names:
        shutil.move(root / f"tests/{n}.py", root / f"tests_archive/tests/{n}.py")
    (root / "tests_archive/ARCHIVE.md").write_text(
        "# Archived tests\n\n| id | cluster | time | reason | covering test |\n"
        "|---|---|---|---|---|\n" + rows)
    support.git_commit_all(root, "archive")


def _run_full(case, domain, root, *args):
    completed = case.invoke(domain, root, "--full", *args, timeout=60)
    for exported in root.glob(f"{support.RESULT_EXPORT_PREFIX}*.json"):
        exported.unlink()
    return completed


@pytest.fixture
def real(case, monkeypatch, capsys):
    for name in _REAL_ENV:
        monkeypatch.delenv(name, raising=False)
    domain = case.domain(slots=1, jobs=1)
    root = _real_project(case, domain)

    def call(*args):
        return _call(monkeypatch, capsys, domain, root, *args)

    return domain, root, _audited(domain, root, call)


def test_o17_journey_duplicate_archived_clean_finish(case, real):
    """O17.1-4, 6-9: --start, before run (real pytest-cov), archive one
    duplicate with git mv and a row, --done prune, --done speed, after run,
    finish F1. The archived test is not collected, the raw report is gone."""
    domain, root, call = real
    assert call("--start")[0] == 0
    first = _run_full(case, domain, root, "--cov", "--again")
    assert first.code == 0, first.stderr.decode()
    assert any(k.endswith("history.sqlite3") for k in call.state())  # not a vacuous snapshot
    assert any(k.startswith("last-green/") for k in call.state())
    assert b"before measurement stored; phase prune started" in first.stderr
    assert "optimize session active" in first.next_line
    d = _dir(domain, root)
    assert not list(d.glob("cov-*.json"))
    lines, _ = cov.decode_lines((d / "before.lines.json").read_bytes())
    assert set(lines) == {"pkg/lib.py"}
    code, out = call()
    assert code == 0 and _next(out)[0] == "continue"
    assert _session(domain, root).phase == "prune"
    # a scoped run in phase prune carries no report token and no raw file
    scoped = case.invoke(domain, root, "tests/test_a.py", timeout=60)
    for exported in root.glob(f"{support.RESULT_EXPORT_PREFIX}*.json"):
        exported.unlink()
    assert scoped.code == 0, scoped.stderr.decode()
    assert "optimize session active" in scoped.next_line
    assert not list(d.glob("cov-*.json"))

    _archive_files(root, "test_copy")
    assert call("--done", "prune")[0] == 0
    assert call("--done", "speed")[0] == 0
    assert _next(call()[1])[:2] == ("run", "ptest --full --cov")

    after = _run_full(case, domain, root, "--cov")
    assert after.code == 0, after.stderr.decode()
    assert b"after measurement stored" in after.stderr
    assert after.result["data"]["counts"]["passed"] == 2
    code, out = call()
    assert code == 0, support.git(root, "status", "--porcelain")
    assert _next(out) == ("tell-user", None,
                          "optimize finished: review tests_archive/ARCHIVE.md"), (
        support.git(root, "status", "--porcelain"), out)
    assert any("coverage: no covered line lost" in line for line in out)
    assert not (d / "session.json").exists() and (d / "mark.json").exists()
    # the next full run is an ordinary one again: no raw report, no session note
    third = _run_full(case, domain, root, "--cov", "--again")
    assert third.code == 0 and "optimize session" not in third.next_line
    assert not list(d.glob("cov-*.json"))


def test_o17_journey_lost_line_names_the_test_and_restore_finishes(case, real):
    """O9.6-O9.8 / O17.8: archiving the only test of g() loses its lines; the
    status names that test; after the restore round the session finishes F1."""
    domain, root, call = real
    call("--start")
    assert _run_full(case, domain, root, "--cov", "--again").code == 0
    _archive_files(root, "test_g", covering="tests/test_a.py::test_main")
    assert call("--done", "prune")[0] == 0
    assert call("--done", "speed")[0] == 0
    assert _run_full(case, domain, root, "--cov").code == 0
    code, out = call()
    assert code == 0
    assert _next(out) == ("run", "ptest --full --cov",
                          "optimize: restore the listed tests first")
    assert any("tests/test_g.py" in line for line in out)
    # restore: git mv back, drop the row, commit, measure again
    shutil.move(root / "tests_archive/tests/test_g.py", root / "tests/test_g.py")
    (root / "tests_archive/ARCHIVE.md").write_text(
        "# Archived tests\n\n| id | cluster | time | reason | covering test |\n"
        "|---|---|---|---|---|\n")
    support.git_commit_all(root, "restore")
    assert _run_full(case, domain, root, "--cov").code == 0
    code, out = call()
    assert code == 0
    assert _next(out) == ("tell-user", None,
                          "optimize finished: nothing archived, review the commits")
    assert not (_dir(domain, root) / "session.json").exists()


def test_o17_9_archive_moves_and_deletion_run_no_full_suite(case, real):
    """O10.3 / O17.9: with ARCHIVE.md present a git mv into the archive and the
    later deletion of tests_archive/ in one commit are not inputs: bare ptest
    runs no full suite after either."""
    domain, root, call = real
    assert _run_full(case, domain, root, "--cov", "--again").code == 0
    _archive_files(root, "test_copy")
    for step in ("moved", "deleted"):
        if step == "deleted":
            # the session's own after run recorded the baseline at the archive
            assert _run_full(case, domain, root, "--cov", "--again").code == 0
            shutil.rmtree(root / "tests_archive")
            support.git_commit_all(root, "approve")
        completed = case.invoke(domain, root, timeout=60)
        for exported in root.glob(f"{support.RESULT_EXPORT_PREFIX}*.json"):
            exported.unlink()
        err = completed.stderr.decode()
        assert completed.code == 0, (step, err)
        assert "full suite" not in err and "incomplete-inventory" not in err, (step, err)
        assert completed.next_line.startswith("ptest: next: continue"), completed.next_line


def test_monorepo_child_sessions_are_independent(case, monkeypatch, capsys):
    """O2.1 / O15.5: one session per child; a sibling child and the root see none;
    the before command is the root gate that runs every child."""
    domain = case.domain()
    root = domain.root / "mono"
    root.mkdir()
    (root / ".ptest.toml").write_text('version = 2\n[monorepo]\nchildren = ["api", "web"]\n')
    for number, name in enumerate(("api", "web"), 1):
        (root / name / "tests").mkdir(parents=True)
        support.write_file(root / name / "tests/test_x.py", "def test_x():\n    pass\n")
        support.write_ptest_toml(root / name, kind="pytest", launcher=(sys.executable,),
                                 project_id=("%02x" % number) * 16, runner_extra=COVERAGE)
    support.init_git_repo(root)
    code, lines = _call(monkeypatch, capsys, domain, root, "api", "--start")
    assert code == 0
    assert _next(lines)[:2] == ("run", "ptest --full --cov --again")
    code, lines = _call(monkeypatch, capsys, domain, root, "web")
    assert code == 0 and _next(lines)[0] == "tell-user"
    assert any("ptest optimize web --start" in line for line in lines)
    code, lines = _call(monkeypatch, capsys, domain, root, "api")
    assert _next(lines)[:2] == ("run", "ptest --full --cov --again")
    assert _call(monkeypatch, capsys, domain, root, "web", "--abort")[1][-1].endswith("no session")
    assert _call(monkeypatch, capsys, domain, root, "api", "--abort")[0] == 0


def test_a3_measured_file_change_in_a_monorepo_child(case, monkeypatch, capsys, baseline):
    """O9.5 / O17.8 in a child below the git top level: git prints paths from the
    top level (api/src/a.py), the lines file keys are child-relative (src/a.py);
    a changed measured file must still refuse the comparison, and an unmeasured
    file under another child must not."""
    domain = case.domain()
    root = domain.root / "mono"
    root.mkdir()
    (root / ".ptest.toml").write_text('version = 2\n[monorepo]\nchildren = ["api", "web"]\n')
    for number, name in enumerate(("api", "web"), 1):
        support.write_file(root / name / "src/a.py", "def f():\n    return 1\n")
        support.write_file(root / name / "tests/test_a.py", "def test_a():\n    assert True\n")
        support.write_ptest_toml(root / name, kind="pytest", launcher=(sys.executable,),
                                 project_id=("%02x" % number) * 16, runner_extra=COVERAGE)
    support.init_git_repo(root)

    def call(*args):
        return _call(monkeypatch, capsys, domain, root, "api", *args)

    child = root / "api"
    assert call("--start")[0] == 0
    d = _dir(domain, child)
    head = baseline["head"] = _head(root)
    S.write_file(d, "before.lines.json", _lines_at(root, head))
    call()
    assert _session(domain, child).phase == "prune"
    baseline["timings"] = _timings(("tests/test_a.py::test_slow", 1.0))
    (root / "web/src/a.py").write_text("def f():\n    return 2\n")
    support.git_commit_all(root, "sibling change")
    assert call("--done", "prune")[0] == 0
    assert call("--done", "speed")[0] == 0
    assert _session(domain, child).phase == "after"
    _measure_after(domain, child, d, {"src/a.py": ((1, 2),)})
    (root / "api/src/a.py").write_text("def f():\n    return 5\n")
    support.git_commit_all(root, "measured change")
    S.write_file(d, "after.lines.json", cov.encode_lines({"src/a.py": ((1, 2),)},
                                                          commit=_head(root)))
    code, lines = call()
    assert code == 0
    assert _next(lines) == ("tell-user", None, "optimize: before and after are not comparable")
    assert any("src/a.py" in line for line in lines)


def test_o17_11_advice_line_is_wired_into_a_real_full_run(case, real, monkeypatch, capsys):
    """O12 / O17.11: a green real --full that published a baseline prints the
    slow-tests line once (before the next: line), the next run is silent, and
    the run's next: stays continue. The baseline timings are fabricated."""
    domain, root, _call_unused = real
    slow = (TestTiming("tests/test_a.py::test_main", "tests/test_a.py", 0.0, 1000.0, 0.0),)
    monkeypatch.setattr(history, "read_baseline_test_timings", lambda d, c: slow)
    monkeypatch.chdir(root)
    args = ("--fixture-domain", str(domain.root), "--full", "--again")
    assert cli.main(args) == 0
    err = capsys.readouterr().err.splitlines()
    assert sum("ptest: slow tests: 16 of 17 min could be saved" in l for l in err) == 1
    assert err[-1].startswith("ptest: next: continue")
    assert any("tell the user: ptest optimize (can take all night)" in l for l in err)
    assert cli.main(args) == 0
    err = capsys.readouterr().err
    assert "slow tests" not in err
    assert cli.main(args[:2] + ("-q",) + args[2:]) == 0
    assert "slow tests" not in capsys.readouterr().err


_VOLATILE = re.compile(r"[0-9a-f]{32,64}|\d{4}-\d\d-\d\dT[\d:.+-]+|\d+(?:\.\d+)?s\b|proj-\d+|domain-\d+")


def _scrub(value):
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    if isinstance(value, float):
        return 0.0
    if isinstance(value, str):
        return _VOLATILE.sub("X", value)
    return value


def test_o15_3_without_session_or_archive_a_run_is_unchanged(case, real, monkeypatch, capsys):
    """O15.3: no session and no ARCHIVE.md -> stderr, exit code, next: line and
    --result-json equal those of a run with the optimize hooks patched out."""
    domain, root, _ = real
    other_root = _real_project(case, domain)

    def run(project):
        monkeypatch.chdir(project)
        out = project / "result.json"
        code = cli.main(("--fixture-domain", str(domain.root), "--result-json", "result.json",
                         "--full", "--cov", "--again"))
        err = capsys.readouterr().err
        assert out.exists(), err
        data = json.loads(out.read_text())
        out.unlink()
        return code, _scrub(err.splitlines()), _scrub(data)

    with_hooks = run(root)
    monkeypatch.setattr("ptest.optimize_run.begin", lambda *a, **k: None)
    without_hooks = run(other_root)
    assert with_hooks[0] == 0
    assert with_hooks == without_hooks


def test_o5_4_proofs_do_not_see_the_session(case, real, monkeypatch):
    """O5.4: coverage_proof, repr(RunnerConfig) and doctor --fix's plan are equal
    with and without a session (the generated token never enters the config)."""
    from ptest import doctor_fix, optimize_run
    domain, root, call = real
    resolution = config_api.resolve_config(root)
    request = C.RunRequest(mode=C.Mode.FULL, coverage=True)
    config = operations._coverage_config(resolution.config, request)

    def facts():
        return (pytest_adapter.coverage_proof(config), repr(config.runner),
                doctor_fix.plan_all(root, config_api.resolve_config(root),
                                    tree_drafts=False).change_count)

    plain = facts()
    call("--start")
    ctx = optimize_run.begin(domain, resolution.config, request)
    try:
        assert pytest_adapter.GENERATED.get().coverage_json is not None
        assert facts() == plain
    finally:
        optimize_run.end_controls(ctx)


def test_o17_4_report_token_only_on_full_cov_runs_of_before_and_after(
        case, real, monkeypatch, capsys):
    """O5.3 / O17.4, read from the argv the adapter really builds: the json
    report token is on `--full --cov` in phase before and after only; not on a
    scoped run in prune, not in the run after the session, and the private
    report file never survives a run."""
    domain, root, call = real
    seen = []
    inner = runners.adapter_for(C.RunnerKind.PYTEST)

    class Spy:
        def __getattr__(self, name):
            return getattr(inner, name)

        def prepare(self, *a, **k):
            prepared = inner.prepare(*a, **k)
            seen.append(tuple(prepared.argv))
            return prepared

        def prepare_advanced(self, *a, **k):
            prepared = inner.prepare_advanced(*a, **k)
            seen.append(tuple(prepared.argv))
            return prepared

    monkeypatch.setitem(runners._REGISTRY, C.RunnerKind.PYTEST, Spy())
    for name in _REAL_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(root)
    prefix = ("--fixture-domain", str(domain.root))

    def run(*args):
        seen.clear()
        assert cli.main(prefix + args) == 0
        capsys.readouterr()
        return [a for a in seen if any(t.startswith("--cov-report=json:") for t in a)]

    def token_count(*args):
        return len(run(*args))

    assert token_count("--full", "--cov", "--again") == 0           # no session
    call("--start")
    d = _dir(domain, root)
    assert token_count("--full", "--cov", "--again") == 1           # before
    assert _session(domain, root).phase == "prune"
    assert token_count("tests/test_a.py") == 0                      # scoped, prune
    assert token_count("--full", "--cov", "--again") == 0           # full in prune
    assert call("--done", "prune")[0] == 0
    (root / "tests/test_a.py").write_text(_TESTS["tests/test_a.py"] + "\n")
    support.git_commit_all(root, "speed")
    assert call("--done", "speed")[0] == 0
    assert token_count("--full", "--again") == 0                    # after, no --cov
    assert token_count("--full", "--cov", "--again") == 1           # after
    assert not list(d.glob("cov-*.json"))
    assert call()[0] == 0 and _session(domain, root) is None
    assert token_count("--full", "--cov", "--again") == 0           # session over


def test_unexplained_lines_list_only_speed_commits(tmp_path):
    """Final review (O9.7): the revert list for unexplained lost lines names the
    speed commits only. A prune commit touches tests_archive/ and must not be
    offered for revert, or an agent undoes archive work it is restoring."""
    from ptest import optimize_cmd
    root = tmp_path / "repo"
    support.init_git_repo(root, files={"tests/test_a.py": "def test_a():\n    pass\n",
                                       "tests/test_b.py": "def test_b():\n    pass\n"})
    base = support.git(root, "rev-parse", "HEAD").strip()
    support.git(root, "mv", "tests/test_a.py", "x.py")
    (root / "tests_archive" / "tests").mkdir(parents=True)
    support.git(root, "mv", "x.py", "tests_archive/tests/test_a.py")
    support.git_commit_all(root, "prune: archive test_a")
    (root / "tests" / "test_b.py").write_text("def test_b():\n    assert True\n")
    support.git_commit_all(root, "speed: rewrite test_b")
    listed = optimize_cmd._speed_commits(root, base)
    assert [item.split(" ", 1)[1] for item in listed] == ["speed: rewrite test_b"]


def test_measured_file_rename_counts_as_changed(tmp_path):
    """Final review (O9.5): a measured file renamed after the before commit must
    show its old path, so the comparison refuses instead of losing every line."""
    from ptest import optimize_cmd
    root = tmp_path / "repo"
    support.init_git_repo(root, files={"src/a.py": "x = 1\n" * 20})
    base = support.git(root, "rev-parse", "HEAD").strip()
    support.git(root, "mv", "src/a.py", "src/b.py")
    head = support.git_commit_all(root, "rename").strip()
    assert "src/a.py" in optimize_cmd._changed_between(root, base, head)


def test_lost_lines_at_the_run_cap_finish_in_the_restore_round_too(env, baseline):
    """Smoke-review finding (O9.9): in the restore round at the same commit a
    third after run with lost lines must end the session, never ask again."""
    domain, root, call = env
    d, _ = _in_after(env, baseline)
    _measure_after(domain, root, d, {"src/a.py": ((1, 1),)}, runs=1)
    code, lines = call()
    assert _next(lines)[0] == "run"
    _measure_after(domain, root, d, {"src/a.py": ((1, 1),)}, runs=3)
    code, lines = call()
    assert code == 0
    assert _next(lines)[0] == "tell-user"
    assert S.read_last(d)["outcome"] == "lost-lines"
