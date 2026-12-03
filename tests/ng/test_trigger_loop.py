"""0.7.6: one `.ptest.toml` edit must not mean a full suite on every run.

Spec: docs/specs/2026-12-03-ptest-0.7.6-trigger-loop.md (G1-G3, N1-N8).
Bug report: a persea task edited only `[selection] full_triggers` in the API
child's `.ptest.toml`; every bare `ptest` after that, in fresh fixer
worktrees, ran the whole ~19,700-test suite.
"""
from __future__ import annotations

import os
import types
from pathlib import Path

import pytest

from ptest import config_delta
from ptest import contracts as C
from ptest import lastgreen
from ptest.cli import main
from support import git, git_commit_all, init_git_repo, write_ptest_toml

PID = "ab" * 16
_SELECTION = "\n[selection]\nenabled = true\n"


# --- harness ----------------------------------------------------------------

def _capture(monkeypatch, outcomes=None):
    """Stub operations.execute; pop one result namespace per call."""
    outcomes = list(outcomes or [])
    calls = []

    def fake_execute(domain, config, request):
        calls.append(request)
        if outcomes:
            return outcomes.pop(0)
        return types.SimpleNamespace(reasons=(), exit_code=0,
                                     status=C.Status.PASSED, counts=None)

    monkeypatch.setattr("ptest.operations.execute", fake_execute)
    return calls


def _pytest_project(root: Path, selection: str = _SELECTION) -> None:
    write_ptest_toml(root, kind="pytest", launcher=("true",),
                     args=(), full_args=(), project_id=PID)
    with (root / ".ptest.toml").open("a", encoding="utf-8") as handle:
        handle.write(selection)
    (root / "src").mkdir(exist_ok=True)
    (root / "tests").mkdir(exist_ok=True)
    (root / "infra").mkdir(exist_ok=True)
    (root / "infra" / "schema.sql").write_text("-- v1\n", encoding="utf-8")
    (root / "src" / "greet.py").write_text(
        "def hello():\n    return 'hi'\n", encoding="utf-8")
    (root / "tests" / "test_greet.py").write_text(
        "from src.greet import hello\n\n"
        "def test_hello():\n    assert hello() == 'hi'\n", encoding="utf-8")
    for name in ("other", "third", "fourth"):
        (root / "tests" / f"test_{name}.py").write_text(
            f"def test_{name}():\n    assert True\n", encoding="utf-8")


def _feature_branch(root: Path, monkeypatch, selection: str = _SELECTION):
    """main holds the project; a fresh feature branch is checked out."""
    init_git_repo(root, branch="main", files={})
    _pytest_project(root, selection)
    git_commit_all(root, message="project")
    git(root, "checkout", "-qb", "feat")
    monkeypatch.chdir(root)


def _set_selection(root: Path, selection: str) -> None:
    path = root / ".ptest.toml"
    text = path.read_text(encoding="utf-8")
    head, _, _ = text.partition("\n[selection]\n")
    path.write_text(head + selection, encoding="utf-8")


def _edit_greet(root: Path) -> None:
    (root / "src" / "greet.py").write_text(
        "def hello():\n    return 'hi'  # touched\n", encoding="utf-8")


# --- G1: a full_triggers-only edit is not a full trigger --------------------

def test_full_triggers_only_edit_is_not_a_full_trigger(tmp_path, monkeypatch):
    """Spec G1 / bug report: committed edit, fresh worktree (no record)."""
    _feature_branch(tmp_path, monkeypatch)
    _set_selection(tmp_path, _SELECTION + 'full_triggers = ["infra"]\n')
    _edit_greet(tmp_path)
    git_commit_all(tmp_path, message="trigger + source edit")
    calls = _capture(monkeypatch)

    assert main(()) == 0

    assert len(calls) == 1
    assert calls[0].mode is C.Mode.SCOPED
    assert calls[0].argv == ("tests/test_greet.py",)


def test_full_triggers_only_edit_alone_runs_nothing(tmp_path, monkeypatch,
                                                     capsys):
    """Spec G1: the config edit alone reaches no test."""
    _feature_branch(tmp_path, monkeypatch)
    _set_selection(tmp_path, _SELECTION + 'full_triggers = ["infra"]\n')
    calls = _capture(monkeypatch)

    assert main(()) == 0

    assert calls == []
    assert "full suite" not in capsys.readouterr().err


def test_full_triggers_only_edit_under_explicit_base(tmp_path, monkeypatch):
    """Spec G1, cause 5: `--base` skips the record; still not a full run."""
    _feature_branch(tmp_path, monkeypatch)
    _set_selection(tmp_path, _SELECTION + 'full_triggers = ["infra"]\n')
    _edit_greet(tmp_path)
    git_commit_all(tmp_path, message="trigger + source edit")
    calls = _capture(monkeypatch)

    assert main(("--base", "main")) == 0

    assert len(calls) == 1
    assert calls[0].mode is C.Mode.SCOPED


def test_full_triggers_only_edit_uncommitted_on_default_branch(
        tmp_path, monkeypatch):
    """Spec G1: on the default branch the reference is HEAD itself."""
    init_git_repo(tmp_path, branch="main", files={})
    _pytest_project(tmp_path)
    git_commit_all(tmp_path, message="project")
    monkeypatch.chdir(tmp_path)
    _set_selection(tmp_path, _SELECTION + 'full_triggers = ["infra"]\n')
    _edit_greet(tmp_path)
    calls = _capture(monkeypatch)

    assert main(()) == 0

    assert len(calls) == 1
    assert calls[0].mode is C.Mode.SCOPED


def test_comment_only_config_edit_is_not_a_full_trigger(tmp_path,
                                                         monkeypatch):
    """Spec G1: equal after parsing, so a comment changes nothing."""
    _feature_branch(tmp_path, monkeypatch)
    _set_selection(tmp_path, _SELECTION + "# why selection is on\n")
    _edit_greet(tmp_path)
    calls = _capture(monkeypatch)

    assert main(()) == 0

    assert [call.mode for call in calls] == [C.Mode.SCOPED]


@pytest.mark.parametrize("extra", [
    'no_tests = ["src"]\n',
    "dynamic = false\n",
    'always = ["tests/test_other.py"]\n',
    'ignored_inputs = ["infra"]\n',
    'non_input_outputs = ["infra"]\n',
    "full_ratio = 0.5\n",
    'environment = ["FOO"]\n',
    "closed_inputs = true\n",
    'observers = ["tests"]\n',
    'input_roots = ["src"]\n',
    "unknown_key = 1\n",
])
def test_other_selection_key_change_stays_full_trigger(tmp_path, monkeypatch,
                                                       extra):
    """Spec N1: every selection key but full_triggers keeps the trigger."""
    _feature_branch(tmp_path, monkeypatch)
    _set_selection(tmp_path, _SELECTION + extra)
    calls = _capture(monkeypatch)

    main(())

    assert [call.mode for call in calls] == [C.Mode.FULL]


def test_runner_change_stays_full_trigger(tmp_path, monkeypatch):
    """Spec N1: a runner edit next to a full_triggers edit stays full."""
    _feature_branch(tmp_path, monkeypatch)
    path = tmp_path / ".ptest.toml"
    text = path.read_text(encoding="utf-8")
    assert "[runner]" in text
    path.write_text(text.replace("[runner]\n", "[runner]\ntimeout = 99\n", 1)
                    + 'full_triggers = ["infra"]\n', encoding="utf-8")
    calls = _capture(monkeypatch)

    main(())

    assert [call.mode for call in calls] == [C.Mode.FULL]


def test_disabling_selection_stays_full_trigger(tmp_path, monkeypatch):
    """Spec N1: `enabled` is not exempt."""
    _feature_branch(tmp_path, monkeypatch)
    _set_selection(tmp_path, "\n[selection]\nenabled = false\n")
    calls = _capture(monkeypatch)

    main(())

    assert [call.mode for call in calls] == [C.Mode.FULL]


def test_removed_trigger_with_edited_file_runs_full(tmp_path, monkeypatch):
    """Spec N3: old and new triggers both count."""
    _feature_branch(tmp_path, monkeypatch,
                    _SELECTION + 'full_triggers = ["infra"]\n')
    _set_selection(tmp_path, _SELECTION)
    (tmp_path / "infra" / "schema.sql").write_text("-- v2\n",
                                                   encoding="utf-8")
    calls = _capture(monkeypatch)

    main(())

    assert [call.mode for call in calls] == [C.Mode.FULL]


def test_added_trigger_with_edited_file_runs_full(tmp_path, monkeypatch):
    """Spec G1: a newly declared trigger that changed runs everything."""
    _feature_branch(tmp_path, monkeypatch)
    _set_selection(tmp_path, _SELECTION + 'full_triggers = ["infra"]\n')
    (tmp_path / "infra" / "schema.sql").write_text("-- v2\n",
                                                   encoding="utf-8")
    calls = _capture(monkeypatch)

    main(())

    assert [call.mode for call in calls] == [C.Mode.FULL]


# --- G1: the comparison itself fails closed (N2) ----------------------------

def _delta_repo(tmp_path, old: bytes | None, new: bytes):
    init_git_repo(tmp_path, branch="main", files={"a.py": "A = 1\n"})
    if old is not None:
        (tmp_path / ".ptest.toml").write_bytes(old)
        git_commit_all(tmp_path, message="config")
    sha = git(tmp_path, "rev-parse", "HEAD")
    path = tmp_path / ".ptest.toml"
    if path.exists() or path.is_symlink():
        path.unlink()
    path.write_bytes(new)
    return sha


_OLD = b'version = 1\n[selection]\nenabled = true\n'
_NEW = b'version = 1\n[selection]\nenabled = true\nfull_triggers = ["a.py"]\n'


def test_config_delta_returns_old_triggers(tmp_path):
    """Spec G1: the comparison yields the reference commit's triggers."""
    sha = _delta_repo(
        tmp_path,
        b'version = 1\n[selection]\nenabled = true\nfull_triggers = ["x"]\n',
        _NEW)

    assert config_delta.prior_triggers(
        tmp_path, tmp_path, sha) == ("x",)


def test_config_delta_absent_selection_equals_empty(tmp_path):
    """Spec G1: removing the only key leaves an empty table: equal."""
    sha = _delta_repo(tmp_path, b"version = 1\n",
                      b'version = 1\n[selection]\nfull_triggers = ["a.py"]\n')

    assert config_delta.prior_triggers(tmp_path, tmp_path, sha) == ()


@pytest.mark.parametrize("case", [
    "absent-at-reference", "invalid-toml-new", "invalid-toml-old",
    "not-utf8", "oversize", "symlink", "other-key", "bad-old-triggers",
    "no-reference", "dirty-at-point", "triggers-not-list",
])
def test_config_delta_fails_closed(tmp_path, case):
    """Spec N2: anything unclear keeps today's full trigger (None)."""
    old, new, dirty = _OLD, _NEW, frozenset()
    if case == "absent-at-reference":
        old = None
    elif case == "invalid-toml-new":
        new = b"version = = 1\n"
    elif case == "invalid-toml-old":
        old = b"version = = 1\n"
    elif case == "not-utf8":
        new = b'version = 1\n# \xff\n[selection]\nfull_triggers = ["a"]\n'
    elif case == "oversize":
        new = _NEW + b"#" * (config_delta.MAX_CONFIG_BYTES + 1) + b"\n"
    elif case == "other-key":
        new = _NEW + b"dynamic = false\n"
    elif case == "bad-old-triggers":
        old = b'version = 1\n[selection]\nenabled = true\nfull_triggers = ["../x"]\n'
    elif case == "triggers-not-list":
        old = b'version = 1\n[selection]\nenabled = true\nfull_triggers = "x"\n'
    elif case == "dirty-at-point":
        dirty = frozenset({".ptest.toml"})
    sha = _delta_repo(tmp_path, old, new)
    if case == "symlink":
        real = tmp_path / "real.toml"
        real.write_bytes(_NEW)
        (tmp_path / ".ptest.toml").unlink()
        os.symlink(real, tmp_path / ".ptest.toml")
    if case == "no-reference":
        sha = None

    assert config_delta.prior_triggers(
        tmp_path, tmp_path, sha, dirty_at_reference=dirty) is None


def test_config_delta_child_reads_its_own_file(tmp_path):
    """Spec N4: a child compares `<child>/.ptest.toml`, not the root's."""
    init_git_repo(tmp_path, branch="main", files={"api/a.py": "A = 1\n"})
    (tmp_path / "api" / ".ptest.toml").write_bytes(
        b'version = 1\n[selection]\nfull_triggers = ["old"]\n')
    git_commit_all(tmp_path, message="config")
    sha = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "api" / ".ptest.toml").write_bytes(
        b'version = 1\n[selection]\nfull_triggers = ["new"]\n')

    assert config_delta.prior_triggers(
        tmp_path, tmp_path / "api", sha) == ("old",)


# --- G1 in a monorepo child (the persea shape) ------------------------------

def _mono_branch(root: Path, monkeypatch, monorepo):
    monorepo({"api": None}, parent=root, name=None)
    _pytest_project(root / "api")
    init_git_repo(root, branch="main", message="base")
    git(root, "checkout", "-qb", "feat")
    monkeypatch.chdir(root)


def test_child_full_triggers_only_edit_is_not_a_full_trigger(
        tmp_path, monkeypatch, monorepo):
    """Spec G1 / bug report: the API child's own config, committed."""
    _mono_branch(tmp_path, monkeypatch, monorepo)
    _set_selection(tmp_path / "api",
                   _SELECTION + 'full_triggers = ["infra"]\n')
    _edit_greet(tmp_path / "api")
    git_commit_all(tmp_path, message="child trigger + source edit")
    calls = _capture(monkeypatch)

    assert main(()) == 0

    assert len(calls) == 1
    assert calls[0].mode is C.Mode.SCOPED
    assert calls[0].argv == ("tests/test_greet.py",)


def test_monorepo_root_config_edit_stays_full(tmp_path, monkeypatch,
                                              monorepo):
    """Spec N4: the dispatcher manifest stays a byte-level trigger."""
    _mono_branch(tmp_path, monkeypatch, monorepo)
    with (tmp_path / ".ptest.toml").open("a", encoding="utf-8") as handle:
        handle.write("# note\n")
    calls = _capture(monkeypatch)

    main(())

    assert [call.mode for call in calls] == [C.Mode.FULL]


# --- G2/G3: failed runs record their failures; complete full runs move -----

def _failed(files=("tests/test_other.py",), *, complete=True, exit_code=1,
            origin="runner", signal=None, reasons=()):
    """A failed result namespace carrying in-process failure evidence."""
    return types.SimpleNamespace(
        reasons=tuple(reasons), exit_code=1, status=C.Status.FAILED,
        counts=None, runner_exit_code=exit_code, exit_origin=origin,
        signal=signal,
        failures=C.FailureEvidence(files=tuple(files), complete=complete))


def _runner_edit(root: Path) -> None:
    """A `.ptest.toml` edit that must keep forcing the full suite."""
    path = root / ".ptest.toml"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("[runner]\n", "[runner]\ntimeout = 99\n", 1),
                    encoding="utf-8")


def test_failed_full_run_records_failing_files(tmp_path, monkeypatch):
    """Spec G2 / cause 3: a full run's argv is empty; the evidence is not."""
    init_git_repo(tmp_path, branch="main", files={})
    _pytest_project(tmp_path)
    git_commit_all(tmp_path, message="project")
    monkeypatch.chdir(tmp_path)
    calls = _capture(monkeypatch, [_failed(complete=False)])

    assert main(("--full",)) == 1
    assert main(()) == 0

    assert [call.mode for call in calls] == [C.Mode.FULL, C.Mode.SCOPED]
    assert calls[1].argv == ("tests/test_other.py",)


def test_complete_failed_full_run_moves_point(tmp_path, monkeypatch, capsys):
    """Spec G3 / bug report: the retry runs the failures, not everything."""
    _feature_branch(tmp_path, monkeypatch)
    _runner_edit(tmp_path)
    _edit_greet(tmp_path)
    git_commit_all(tmp_path, message="runner + source edit")
    calls = _capture(monkeypatch, [_failed()])

    assert main(()) == 1
    capsys.readouterr()
    assert main(()) == 0

    assert [call.mode for call in calls] == [C.Mode.FULL, C.Mode.SCOPED]
    assert calls[1].argv == ("tests/test_other.py",)
    note = calls[1].changed_note  # printed by operations, stubbed here
    assert "changed since last full run" in note
    assert "1 failing file rerun" in note
    assert "last green run" not in note


def test_partial_point_then_green_is_a_green_point(tmp_path, monkeypatch,
                                                   capsys):
    """Spec G3: a green bare run after a partial point is plain green."""
    _feature_branch(tmp_path, monkeypatch)
    _runner_edit(tmp_path)
    git_commit_all(tmp_path, message="runner edit")
    calls = _capture(monkeypatch, [_failed()])
    assert main(()) == 1
    assert main(()) == 0  # reruns the pinned file and passes
    capsys.readouterr()

    assert main(()) == 0

    assert len(calls) == 2
    err = capsys.readouterr().err
    assert "last green run" in err
    record = lastgreen.load(_state_root(), str(tmp_path), "")
    assert record is not None and not record.partial
    assert record.last_failed == ()


def _state_root() -> Path:
    from ptest import platform
    return Path(platform.domain_paths(None).root)


@pytest.mark.parametrize("variant", [
    "incomplete", "exit-2", "ptest-origin", "signal", "project-filtered",
    "no-files", "over-cap",
])
def test_failed_full_run_without_complete_evidence_keeps_point(
        tmp_path, monkeypatch, variant):
    """Spec N6: anything short of complete evidence leaves the point."""
    _feature_branch(tmp_path, monkeypatch)
    _runner_edit(tmp_path)
    git_commit_all(tmp_path, message="runner edit")
    kwargs = {}
    files = ("tests/test_other.py",)
    if variant == "incomplete":
        kwargs["complete"] = False
    elif variant == "exit-2":
        kwargs["exit_code"] = 2
    elif variant == "ptest-origin":
        kwargs["origin"] = "ptest"
    elif variant == "signal":
        kwargs["signal"] = 15
    elif variant == "project-filtered":
        kwargs["reasons"] = (C.Reason(code="project-filtered",
                                      message="filtered", paths=()),)
    elif variant == "no-files":
        files = ()
    elif variant == "over-cap":
        files = tuple(f"tests/test_{i}.py"
                      for i in range(lastgreen.MAX_LAST_FAILED + 1))
    calls = _capture(monkeypatch, [_failed(files, **kwargs)])

    main(())
    main(())

    assert [call.mode for call in calls] == [C.Mode.FULL, C.Mode.FULL]


def test_scoped_failure_never_moves_point(tmp_path, monkeypatch):
    """Spec N6: only full-mode runs may store a partial point."""
    _feature_branch(tmp_path, monkeypatch)
    _edit_greet(tmp_path)
    git_commit_all(tmp_path, message="source edit")
    calls = _capture(monkeypatch, [_failed(("tests/test_greet.py",))])

    main(())
    record = lastgreen.load(_state_root(), str(tmp_path), "")

    assert [call.mode for call in calls] == [C.Mode.SCOPED]
    assert record is not None and record.commit is None
    assert record.last_failed == ("tests/test_greet.py",)


def test_partial_record_is_version_2(tmp_path):
    """Spec N7: older readers (version 1 only) reject a partial point."""
    init_git_repo(tmp_path, branch="main", files={"a.py": "A = 1\n"})
    domain = tmp_path / "state"
    domain.mkdir()

    assert lastgreen.record_partial(domain, str(tmp_path), "", tmp_path,
                                    ("tests/test_a.py",))

    raw = lastgreen.record_path(domain, str(tmp_path), "").read_bytes()
    payload = __import__("json").loads(raw)
    assert payload["version"] == 2 and payload["partial"] is True
    record = lastgreen.load(domain, str(tmp_path), "")
    assert record is not None and record.partial
    assert record.last_failed == ("tests/test_a.py",)


@pytest.mark.parametrize("payload_edit", [
    {"version": 2},                    # v2 without the partial flag
    {"partial": True},                 # v1 claiming partial
    {"version": 2, "partial": 1},      # non-bool flag
    {"version": 3, "partial": True},   # unknown version
    {"version": 2, "partial": True, "commit": None},
    {"version": 2, "partial": True, "last_failed": []},
])
def test_malformed_partial_records_are_rejected(tmp_path, payload_edit):
    """Spec N7: the cache fails closed on any inconsistent record."""
    import json
    init_git_repo(tmp_path, branch="main", files={"a.py": "A = 1\n"})
    domain = tmp_path / "state"
    domain.mkdir()
    lastgreen.record_pass(domain, str(tmp_path), "", tmp_path)
    path = lastgreen.record_path(domain, str(tmp_path), "")
    payload = json.loads(path.read_bytes())
    payload["last_failed"] = ["tests/test_a.py"]
    payload.update(payload_edit)
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert lastgreen.load(domain, str(tmp_path), "") is None


def test_record_partial_refuses_empty_and_over_cap(tmp_path):
    """Spec N6: no point without failures, none past the cap."""
    init_git_repo(tmp_path, branch="main", files={"a.py": "A = 1\n"})
    domain = tmp_path / "state"
    domain.mkdir()
    over = tuple(f"t{i}.py" for i in range(lastgreen.MAX_LAST_FAILED + 1))

    assert not lastgreen.record_partial(domain, str(tmp_path), "",
                                        tmp_path, ())
    assert not lastgreen.record_partial(domain, str(tmp_path), "",
                                        tmp_path, over)
    assert lastgreen.load(domain, str(tmp_path), "") is None


def test_record_failure_keeps_a_partial_point_partial(tmp_path):
    """Spec N7: merging later failures never turns it into a green point."""
    init_git_repo(tmp_path, branch="main", files={"a.py": "A = 1\n"})
    domain = tmp_path / "state"
    domain.mkdir()
    lastgreen.record_partial(domain, str(tmp_path), "", tmp_path,
                             ("tests/test_a.py",))
    lastgreen.record_failure(domain, str(tmp_path), "", ("tests/test_b.py",))

    record = lastgreen.load(domain, str(tmp_path), "")
    assert record is not None and record.partial
    assert record.last_failed == ("tests/test_a.py", "tests/test_b.py")


def test_failure_evidence_is_not_serialized():
    """Spec G2: the public result document is unchanged."""
    from ptest import operations  # noqa: F401  (contract import order)
    fields = {f.name for f in __import__("dataclasses").fields(C.RunResult)}
    assert "failures" in fields
    import inspect
    assert "failures" not in inspect.getsource(C.serialize_run_result)


# --- real pytest, end to end (integration boundary: the CLI subprocess) ----

_XDIST_INI = {"pytest.ini": "[pytest]\naddopts = -n 2\n"}


@pytest.mark.parametrize("variant", ["advanced", "xdist"])
def test_real_full_failure_then_iteration_runs_only_failures(case, variant):
    """Bug report, end to end: after a full run that failed only in
    tests/test_orders.py, the next bare run reruns that file, not the
    suite. `advanced` reads the authenticated inventory (reuse = true);
    `xdist` reads the dependency ingest against the bridge's counts."""
    from test_tiered_smoke import ALL_TESTS, ORDERS_TESTS, Project
    if variant == "advanced":
        project = Project.recorded(case, reuse=True)
    else:
        project = Project.recorded(case, args=("-q",), workers=2,
                                   files=_XDIST_INI)
    project.edit("app/svc/orders.py", "sum(items)", "sum(items) + 1")
    _runner_edit(project.root)
    project.commit("break orders; runner edit forces the full suite")

    first = project.run()
    assert first.code == 1, first.err[-3000:]
    assert project.ran() == ALL_TESTS
    project.clear_ran()

    second = project.run()
    assert second.code == 1, second.err[-3000:]
    assert "changed since last full run" in second.err, second.err[-3000:]
    assert project.ran() == ORDERS_TESTS
    project.clear_ran()

    project.edit("app/svc/orders.py", "sum(items) + 1", "sum(items)")
    third = project.run()
    assert third.code == 0, third.err[-3000:]
    assert project.ran() <= ORDERS_TESTS | {
        "tests/test_mixed.py::test_mixed_users"}


def test_real_serial_basic_full_failure_keeps_the_point(case):
    """Spec N6 limitation: a serial basic-tier run reports no counts, so
    completeness is unproven; the point stays and the failing files are
    still recorded (G2)."""
    from test_tiered_smoke import ALL_TESTS, Project
    project = Project.recorded(case)
    project.edit("app/svc/orders.py", "sum(items)", "sum(items) + 1")
    _runner_edit(project.root)
    project.commit("break orders; runner edit forces the full suite")

    assert project.run().code == 1
    project.clear_ran()
    second = project.run()

    assert second.code == 1, second.err[-3000:]
    assert "changed since last full run" not in second.err
    assert project.ran() == ALL_TESTS


# --- review findings (Fable review of the 0.7.6 diff) -------------------------

def test_config_delta_is_type_strict(tmp_path):
    """Spec N1 (review finding 3): `1` and `1.0` are different values."""
    sha = _delta_repo(
        tmp_path,
        b"version = 1\n[selection]\nfull_ratio = 1\n",
        b'version = 1\n[selection]\nfull_ratio = 1.0\nfull_triggers = ["a.py"]\n')

    assert config_delta.prior_triggers(tmp_path, tmp_path, sha) is None


def test_partial_consultation_is_not_green(tmp_path):
    """Spec N7 (review finding 2): a partial point never claims green."""
    repo = tmp_path / "repo"
    repo.mkdir()
    init_git_repo(repo, branch="main", files={"a.py": "A = 1\n"})
    domain = tmp_path / "state"
    domain.mkdir()
    lastgreen.record_partial(domain, str(repo), "", repo,
                             ("tests/test_a.py",))

    found = lastgreen.consult(domain, repo, "", fallback_sha=None,
                              fallback_label="HEAD", fallback_changed=())

    assert found.green is False
    assert found.reference.startswith("changed since last full run")
    assert found.changed == ("tests/test_a.py",)


def _evidence_project(tmp_path):
    init_git_repo(tmp_path, branch="main", files={})
    _pytest_project(tmp_path)
    git_commit_all(tmp_path, message="project")
    from ptest import config as config_api
    return config_api.resolve_config(tmp_path).config


def _counted_result(failed=1, collected=4):
    return types.SimpleNamespace(
        status=C.Status.FAILED,
        counts=C.Counts(collected=collected, executed=collected,
                        passed=collected - failed, failed=failed,
                        skipped=0, unknown=0))


_SINK = {"complete": True, "nodes": {
    "tests/test_greet.py::test_hello": "passed",
    "tests/test_other.py::test_other": "failed",
    "tests/test_third.py::test_third": "passed",
    "tests/test_fourth.py::test_fourth": "passed"}}


@pytest.mark.parametrize("errors, complete", [(0, True), (1, False),
                                              (None, False)])
def test_failure_evidence_needs_a_known_zero_collection_errors(
        tmp_path, errors, complete):
    """Spec N6 (review finding 1): a module that failed to collect has no
    node, so only the bridge's zero proves the evidence complete."""
    from ptest import operations
    config = _evidence_project(tmp_path)

    found = operations._failure_evidence(
        config, _counted_result(), None, None, dict(_SINK),
        project_root=tmp_path, collection_errors=errors)

    assert found.files == ("tests/test_other.py",)
    assert found.complete is complete


def test_failure_evidence_refuses_a_file_the_plan_would_drop(tmp_path):
    """Review finding 2: a pinned file under an output dir (`build/`) is
    dropped by the changed-set filter, so it would never be rerun."""
    from ptest import operations
    config = _evidence_project(tmp_path)
    sink = dict(_SINK, nodes=dict(_SINK["nodes"]))
    sink["nodes"]["tests/build/test_gen.py::test_gen"] = "failed"

    found = operations._failure_evidence(
        config, _counted_result(failed=2, collected=5), None, None, sink,
        project_root=tmp_path, collection_errors=0)

    assert "tests/build/test_gen.py" in found.files
    assert found.complete is False


@pytest.mark.parametrize("change", [
    {"collected": 5},          # a collected test has no node
    {"failed": 2},             # the bridge counted another failure
    {"complete": False},       # dependency files incomplete
])
def test_failure_evidence_cross_checks_the_bridge_counts(tmp_path, change):
    """Spec N6: ingest nodes must match the bridge's own counts."""
    from ptest import operations
    config = _evidence_project(tmp_path)
    sink = dict(_SINK, complete=change.get("complete", True))
    result = _counted_result(failed=change.get("failed", 1),
                             collected=change.get("collected", 4))

    found = operations._failure_evidence(
        config, result, None, None, sink, project_root=tmp_path,
        collection_errors=0)

    assert found.complete is False


def test_real_collection_error_keeps_the_point(case):
    """Spec N6 (review finding 1), end to end: with
    `--continue-on-collection-errors` in the project's own pytest config a
    broken module exits 1 next to an ordinary failure; the point stays."""
    from test_tiered_smoke import ALL_TESTS, Project
    project = Project.recorded(case, args=("-q",), workers=2, files={
        "pytest.ini": "[pytest]\naddopts = -n 2 "
                      "--continue-on-collection-errors\n"})
    project.edit("app/svc/orders.py", "sum(items)", "sum(items) + 1")
    (project.root / "tests" / "test_broken.py").write_text(
        "import no_such_module_ptest_076\n\ndef test_x():\n    pass\n")
    _runner_edit(project.root)
    project.commit("break orders, add a module that cannot import")

    first = project.run()
    assert first.code == 1, first.err[-3000:]
    project.clear_ran()
    second = project.run()

    assert "changed since last full run" not in second.err, second.err[-3000:]
    assert project.ran() == ALL_TESTS
