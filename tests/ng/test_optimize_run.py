"""Run-path hooks of ptest optimize, in process with fabricated results.

Oracles: spec O5.3-O5.6 (generated report path, reduction, before commit),
O7.3 (failed ids), O8.4 (scoped timings), O9.9 (after-run counting), O10.3
(archive ignore), O12 (advice line and mark), O15.3 (no session, no archive:
nothing changes) and design D12, D13, D17. Real pytest journeys live in
test_optimize_cli.py (journeys); here the run result is fabricated and the history
readers are patched at their module boundary.
"""
from __future__ import annotations

import json
import sys
import types

import pytest

import support
from ptest import config as config_api, contracts as C, history, operations
from ptest import optimize_run, selection_store
from ptest import optimize_coverage as cov
from ptest import optimize_session as S
from ptest.adapters import pytest as pytest_adapter
from ptest.history import TestTiming

PROJECT_ID = "ab" * 16
COVERAGE = 'coverage_args = ["--cov=src", "--cov-report=term"]'


def _project(case, domain, *, extra=COVERAGE):
    root = case.project(domain, kind="pytest")
    support.write_ptest_toml(root, kind="pytest", launcher=(sys.executable,),
                             args=("-q",), test_roots=("tests",),
                             project_id=PROJECT_ID, runner_extra=extra)
    support.write_file(root / "src/a.py", "def f():\n    return 1\n")
    support.write_file(root / "tests/test_a.py", "def test_a():\n    assert True\n")
    support.write_file(root / ".gitignore", "__pycache__/\n")
    support.init_git_repo(root)
    return root


class Env:
    def __init__(self, case, extra=COVERAGE):
        self.case = case
        self.domain = case.domain()
        self.root = _project(case, self.domain, extra=extra)
        self.config = config_api.resolve_config(self.root).config
        self.checkout = operations._checkout(self.config)
        self.head = support.git(self.root, "rev-parse", "HEAD").strip()

    def session(self, phase="before", **changes):
        d = S.directory(self.domain, self.checkout, create=True)
        s = S.create(d, now=1000.0, budget_h=4.0, yardstick={"launcher": "a" * 64},
                     child=None)
        if phase != "before":
            s = S.advance(s, phase, now=1001.0)
        from dataclasses import replace
        s = replace(s, **changes)
        S.save(d, s)
        return d

    def request(self, **kw):
        base = dict(mode=C.Mode.FULL, coverage=True)
        base.update(kw)
        return C.RunRequest(**base)

    def result(self, *, status="passed", published=True, head=None, **kw):
        head = head or self.head
        snap = self.case.snapshot(head=head)
        return self.case.result(
            status=status, exit_code=0 if status == "passed" else 1,
            baseline_published=published and status == "passed",
            input_before=snap, input_after=snap, **kw)

    def begin(self, request=None):
        return optimize_run.begin(self.domain, self.config, request or self.request())


@pytest.fixture
def env(case):
    return Env(case)


@pytest.fixture(autouse=True)
def _readers(monkeypatch):
    state = {"head": None, "timings": (TestTiming("tests/test_a.py::test_slow",
                                                   "tests/test_a.py", 0.0, 5.0, 0.0),)}
    monkeypatch.setattr(history, "read_baseline_head", lambda d, c: state["head"])
    monkeypatch.setattr(history, "read_baseline_test_timings",
                        lambda d, c: state["timings"])
    monkeypatch.setattr(selection_store, "read_test_dependencies", lambda d, p: None)
    return state


@pytest.fixture
def state(_readers):
    return _readers


def _report(*, files=None):
    return json.dumps({"files": files or {
        "src/a.py": {"executed_lines": [1, 2, 3]},
        "tests/test_a.py": {"executed_lines": [1, 2]}}}).encode()


def _finish(ctx, result, **kw):
    optimize_run.end_controls(ctx)
    optimize_run.finish(ctx, result, kw.get("evidence"))


# ------------------------------------------------------------------ begin

def test_o15_3_no_session_no_archive_sets_nothing(env):
    """O15.3: with no session and no ARCHIVE.md nothing is generated."""
    ctx = env.begin()
    try:
        assert pytest_adapter.GENERATED.get() is None
        assert ctx.note is None and ctx.raw is None
    finally:
        optimize_run.end_controls(ctx)
    assert pytest_adapter.GENERATED.get() is None


def test_o10_3_archive_ignore_is_generated_and_reset(env):
    """O10.3: ARCHIVE.md present -> the ignore control, reset afterwards."""
    (env.root / "tests_archive").mkdir()
    (env.root / "tests_archive/ARCHIVE.md").write_text("x")
    ctx = env.begin()
    controls = pytest_adapter.GENERATED.get()
    assert controls.ignore_dir == str(env.root.resolve() / "tests_archive")
    assert controls.coverage_json is None
    optimize_run.end_controls(ctx)
    assert pytest_adapter.GENERATED.get() is None


@pytest.mark.parametrize("phase, request_kw, expect_raw", [
    ("before", {}, True), ("after", {}, True),
    ("prune", {}, False), ("speed", {}, False),
    ("before", {"mode": C.Mode.SCOPED, "argv": ("tests/test_a.py",), "coverage": False},
     False),
    ("before", {"mode": C.Mode.AUTOMATIC}, False),
])
def test_o17_4_report_path_only_for_full_runs_of_before_and_after(
        env, phase, request_kw, expect_raw):
    """O5.3 / O17.4: the private report path exists only for a full run in
    phase before or after, inside the session directory."""
    d = env.session(phase)
    ctx = env.begin(env.request(**request_kw))
    try:
        controls = pytest_adapter.GENERATED.get()
        if expect_raw:
            assert ctx.raw.parent == d and ctx.raw.name.startswith("cov-")
            assert controls.coverage_json == str(ctx.raw)
        else:
            assert ctx.raw is None
            assert controls is None
        assert ctx.note == "optimize session active: run ptest optimize"
    finally:
        optimize_run.end_controls(ctx)


def test_begin_skips_other_runners_and_probe_runs(env):
    """Hooks apply to real pytest runs only."""
    command = env.case.config(runner_kind="command")
    assert optimize_run.begin(env.domain, command, env.request()) is None
    assert optimize_run.begin(env.domain, env.config, env.request(shadow=True)) is None


def test_note_names_a_child_only_when_it_is_a_safe_command_word(env):
    """D17 / D3: the child appears in the note only if the pattern allows it."""
    assert optimize_run._note_for("api") == "optimize session active: run ptest optimize api"
    assert optimize_run._note_for("a b;rm") == "optimize session active: run ptest optimize"


# ----------------------------------------------------------- before phase

def test_o5_6_green_before_run_stores_lines_and_starts_prune(env, state, capsys):
    """O5.3/O5.6/D12: the raw report is reduced (test code excluded), stored at
    HEAD, removed; the baseline head matches, so the phase becomes prune."""
    d = env.session("before")
    state["head"] = env.head
    ctx = env.begin()
    ctx.raw.write_bytes(_report())
    _finish(ctx, env.result())
    lines, commit = cov.decode_lines((d / "before.lines.json").read_bytes())
    assert commit == env.head and lines == {"src/a.py": ((1, 3),)}
    assert not ctx.raw.exists()
    session = S.load(d)
    assert session.phase == "prune" and session.before_commit == env.head
    assert (d / "worklist.md").exists()
    assert "before measurement stored; phase prune started" in capsys.readouterr().err


def test_quiet_silences_the_hook_line(env, state, capsys):
    """-q silences every ptest line of the hook."""
    env.session("before")
    state["head"] = env.head
    ctx = env.begin(env.request(quiet=True))
    ctx.raw.write_bytes(_report())
    _finish(ctx, env.result())
    assert capsys.readouterr().err == ""


def test_red_before_run_counts_and_keeps_the_phase(env):
    """O5.2: a red run stays in before and is counted."""
    d = env.session("before")
    ctx = env.begin()
    _finish(ctx, env.result(status="failed"))
    session = S.load(d)
    assert (session.phase, session.before_red_runs) == ("before", 1)
    assert not (d / "before.lines.json").exists()


def test_pytest_red_run_without_failed_tests_keeps_the_0_10_0_path(env):
    """R7.5/R12: the red-without-failed rule is scoped to scoped-reference
    runners only. A red pytest measuring run with no failed test (for example
    a coverage-threshold failure) keeps the 0.10.0 red path: it is counted
    and sets no problem."""
    d = env.session("before")
    ctx = env.begin()
    _finish(ctx, env.result(status="failed"), evidence=_evidence(
        _record("tests/test_a.py::test_a", "passed")))
    session = S.load(d)
    assert (session.phase, session.before_red_runs) == ("before", 1)
    assert session.problem is None
    assert not (d / "before.lines.json").exists()


@pytest.mark.parametrize("report", [None, b"x" * (cov.RAW_MAX_BYTES + 1), b"not json",
                                    b'{"files":{"../x":{"executed_lines":[1]}}}'],
                         ids=["missing", "oversized", "malformed", "traversal"])
def test_o5_3_missing_or_bad_report_is_no_line_data(env, state, report):
    """O5.3 / O14.4: a missing, oversized or malformed report sets the problem
    (the status is report) and stores nothing; the raw file is gone."""
    d = env.session("before")
    state["head"] = env.head
    ctx = env.begin()
    if report is not None:
        ctx.raw.write_bytes(report)
    _finish(ctx, env.result())
    assert S.load(d).problem == "no-line-data"
    assert not (d / "before.lines.json").exists()
    assert not ctx.raw.exists()


def test_dirty_tree_stores_nothing(env, state, capsys):
    """O5.6: a dirty tracked tree is not measured (fix-setup follows)."""
    d = env.session("before")
    state["head"] = env.head
    ctx = env.begin()
    ctx.raw.write_bytes(_report())
    (env.root / "src/a.py").write_text("changed = 1\n")
    _finish(ctx, env.result())
    assert not (d / "before.lines.json").exists()
    assert "tracked changes present, measurement not stored" in capsys.readouterr().err


def test_reused_or_joined_gate_stores_nothing(env, state):
    """D12: a gate that was skipped or joined is not a measurement."""
    d = env.session("before")
    ctx = env.begin()
    ctx.skipped = True
    _finish(ctx, env.result())
    assert not (d / "before.lines.json").exists()
    assert S.load(d).before_red_runs == 0 and S.load(d).problem is None


def test_o5_5_declared_json_report_is_read_in_place_and_kept(case, state):
    """O5.5: a json report declared in coverage_args is read from its own path
    inside the project and never removed."""
    env = Env(case, extra='coverage_args = ["--cov=src", "--cov-report=json:out/c.json"]')
    d = env.session("before")
    state["head"] = env.head
    ctx = env.begin()
    assert pytest_adapter.coverage_json_token(env.config, "full") == ()
    (env.root / "out").mkdir()
    (env.root / "out/c.json").write_bytes(_report())
    _finish(ctx, env.result())
    assert (d / "before.lines.json").exists()
    assert (env.root / "out/c.json").exists()


# ------------------------------------------------------------ after phase

def test_o9_9_after_runs_are_counted_green_or_red(env):
    """O9.9: every real coverage full run in phase after counts."""
    d = env.session("after")
    ctx = env.begin()
    ctx.raw.write_bytes(_report())
    _finish(ctx, env.result())
    session = S.load(d)
    assert session.after_runs == 1
    assert cov.decode_lines((d / "after.lines.json").read_bytes())[1] == env.head
    ctx = env.begin()
    _finish(ctx, env.result(status="failed"))
    assert S.load(d).after_runs == 2


def test_d13_reused_gate_in_after_sets_the_flag(env):
    """D13: a reused or joined gate in phase after asks for --again next."""
    d = env.session("after")
    ctx = env.begin()
    ctx.skipped = True
    _finish(ctx, env.result())
    session = S.load(d)
    assert session.after_reused is True and session.after_runs == 0


# ------------------------------------------------- failed ids, timings (O7.3, O8.4)

def _evidence(*records):
    return types.SimpleNamespace(inventory=types.SimpleNamespace(tests=tuple(records)))


def _record(test_id, outcome, call=1.0):
    return C.TestRecord(id=test_id, file=test_id.split("::")[0],
                        outcome=C.Outcome(outcome), setup_s=0.5, call_s=call,
                        teardown_s=0.25)


def test_o7_3_failed_ids_of_any_run_are_recorded(env):
    """O7.3: failed and error test ids of every run while a session is active."""
    d = env.session("prune")
    ctx = env.begin(env.request(mode=C.Mode.SCOPED, argv=("tests",), coverage=False))
    _finish(ctx, env.result(status="failed"), evidence=_evidence(
        _record("tests/test_a.py::test_a", "failed"),
        _record("tests/test_a.py::test_b", "error"),
        _record("tests/test_a.py::test_c", "passed")))
    assert S.read_failed(d) == {"tests/test_a.py::test_a", "tests/test_a.py::test_b"}


def test_o8_4_green_scoped_run_stores_target_times(env):
    """O8.4: a green non-full run stores the total time of the session's targets."""
    d = env.session("speed", targets=(S.Target("tests/test_a.py::test_slow",
                                                "tests/test_a.py", 5.0),))
    ctx = env.begin(env.request(mode=C.Mode.SCOPED, argv=("tests/test_a.py",),
                                coverage=False))
    _finish(ctx, env.result(mode=C.Mode.SCOPED), evidence=_evidence(
        _record("tests/test_a.py::test_slow", "passed", call=1.0),
        _record("tests/test_a.py::test_other", "passed")))
    assert S.read_timings(d) == {"tests/test_a.py::test_slow": 1.75}
    # 0.12.2: the time is tied to the bytes it was measured on.
    assert S.read_measured(d) == {
        "tests/test_a.py::test_slow": S.file_digest(env.root / "tests/test_a.py")}


def test_hooks_never_raise(env, monkeypatch):
    """O12 / design: any error in a hook is silence."""
    env.session("before")
    ctx = env.begin()
    monkeypatch.setattr(S, "locked", lambda d: (_ for _ in ()).throw(RuntimeError("boom")))
    optimize_run.end_controls(ctx)
    optimize_run.finish(ctx, env.result(), None)
    optimize_run.finish(None, env.result(), None)


# ---------------------------------------------------------------------- O12

def _slow(n_slow=1, total=1000.0, fast=0, fast_s=0.1):
    items = [TestTiming(f"tests/t.py::slow{i}", "tests/t.py", 0.0, total / n_slow, 0.0)
             for i in range(n_slow)]
    items += [TestTiming(f"tests/t.py::fast{i}", "tests/t.py", 0.0, fast_s, 0.0)
              for i in range(fast)]
    return tuple(items)


def test_o12_line_prints_once_and_the_mark_blocks_the_next(env, state, capsys):
    """O12.1-3: R >= 10 min and >= 30% of S prints once; the mark silences the
    next run at the same R; the next: decision is not touched."""
    state["timings"] = _slow()
    ctx = env.begin()
    _finish(ctx, env.result())
    err = capsys.readouterr().err
    assert ("ptest: slow tests: 16 of 17 min could be saved (1 tests hold half the time)"
            " · tell the user: ptest optimize (can take all night)") in err
    d = S.directory(env.domain, env.checkout, create=False)
    assert S.read_mark(d) == pytest.approx(999.5)
    ctx = env.begin()
    _finish(ctx, env.result())
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("what", ["red", "unpublished", "scoped", "skipped", "no-timings",
                                  "small", "session"])
def test_o12_silent_and_mark_untouched(env, state, capsys, what):
    """O12: red, reused, non-full runs, runs without timings, a small suite and
    an active session print nothing and never move the mark."""
    state["timings"] = _slow()
    request = env.request()
    result = env.result()
    if what == "red":
        result = env.result(status="failed")
    elif what == "unpublished":
        result = env.result(published=False)
    elif what == "scoped":
        request = env.request(mode=C.Mode.SCOPED, argv=("tests",), coverage=False)
    elif what == "no-timings":
        state["timings"] = None
    elif what == "small":
        state["timings"] = _slow(total=100.0)
    elif what == "session":
        env.session("prune")
    ctx = env.begin(request)
    ctx.skipped = what == "skipped"
    _finish(ctx, result)
    assert "slow tests" not in capsys.readouterr().err
    d = S.directory(env.domain, env.checkout, create=False)
    if d is not None:
        assert S.read_mark(d) is None


def test_o12_quiet_prints_nothing_but_lowers_the_mark(env, state, capsys):
    """D18: -q prints nothing and does not raise the mark."""
    state["timings"] = _slow()
    ctx = env.begin(env.request(quiet=True))
    _finish(ctx, env.result())
    assert capsys.readouterr().err == ""
    d = S.directory(env.domain, env.checkout, create=False)
    assert d is None or S.read_mark(d) is None


def test_o7_3_failed_ids_fall_back_to_the_selection_sink(env):
    """O7.3: with no authenticated evidence (refused report, basic scoped run)
    the failed node ids of the selection ingest's sink are recorded."""
    d = env.session("prune")
    ctx = env.begin(env.request(mode=C.Mode.SCOPED, argv=("tests",), coverage=False))
    optimize_run.note_evidence(None, {"nodes": {"tests/test_a.py::test_a": "failed",
                                                "tests/test_a.py::test_b": "passed"}})
    _finish(ctx, env.result(status="failed"))
    assert S.read_failed(d) == {"tests/test_a.py::test_a"}


def test_after_runs_add_up_their_covered_lines(env):
    """Smoke finding (O9): race branches (an exit race, an already-exists
    race) were covered before and missed by one after run, which blamed a good
    speed commit. Covered lines of the session's after runs add up."""
    d = env.session("after")
    ctx = env.begin()
    ctx.raw.write_bytes(_report(files={"src/a.py": {"executed_lines": [1, 2, 5]}}))
    _finish(ctx, env.result())
    ctx = env.begin()
    ctx.raw.write_bytes(_report(files={"src/a.py": {"executed_lines": [1, 3]},
                                       "src/b.py": {"executed_lines": [7]}}))
    _finish(ctx, env.result())
    lines, commit = cov.decode_lines((d / "after.lines.json").read_bytes())
    assert commit == env.head
    assert lines == {"src/a.py": ((1, 3), (5, 5)), "src/b.py": ((7, 7),)}
    assert S.load(d).after_runs == 2


def test_a_damaged_earlier_after_file_adds_nothing(env):
    d = env.session("after")
    (d / "after.lines.json").write_bytes(b"{not json")
    ctx = env.begin()
    ctx.raw.write_bytes(_report())
    _finish(ctx, env.result())
    lines, _ = cov.decode_lines((d / "after.lines.json").read_bytes())
    assert lines == {"src/a.py": ((1, 3),)}
