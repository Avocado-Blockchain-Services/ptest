"""Session schema v1/v2, references, restamp and raw-report helpers (spec 0.11.0 R8.2, R11.1, R14.3).

Oracles: design 2.5 and the task acceptance rows. Every document below is
built from public ``optimize_session`` behaviour; hostile-input shapes follow
``test_optimize_session.py``.
"""
from __future__ import annotations

import hashlib
import json
import stat
from dataclasses import replace

import pytest

from ptest import optimize_session as S

YARD = {"launcher": "a" * 64}


@pytest.fixture
def d(tmp_path):
    path = tmp_path / "s"
    path.mkdir(mode=0o700)
    return path


def mk(d, **kw):
    args = dict(now=1000.0, budget_h=4.0, yardstick=YARD, child=None)
    args.update(kw)
    return S.create(d, **args)


def doc_of(d):
    return json.loads((d / "session.json").read_bytes())


# ------------------------------------------------------------- schema v1/v2


def test_pytest_create_writes_version_1_with_the_old_key_set(d):
    session = mk(d)
    assert (session.version, session.runner, session.prune_restamped) == (1, "pytest", False)
    stored = doc_of(d)
    assert stored["version"] == 1
    assert set(stored) == {
        "version", "phase", "child", "created_at", "budget_s", "prune_budget_s",
        "speed_budget_s", "phase_started", "yardstick", "before_commit",
        "before_serial_s", "before_reducible_s", "before_tests", "targets",
        "before_red_runs", "after_runs", "after_reused", "restore_round",
        "compared_commit", "problem", "failed_overflow"}
    assert S.load(d) == session


def test_vitest_create_writes_version_2(d):
    session = mk(d, runner="vitest", deps=False)
    assert (session.version, session.runner, session.prune_restamped) == (2, "vitest", False)
    assert (session.prune_budget_s, session.speed_budget_s) == (1800, 12600)
    stored = doc_of(d)
    assert stored["version"] == 2
    assert stored["runner"] == "vitest" and stored["prune_restamped"] is False
    assert S.load(d) == session


def test_create_refuses_an_unknown_runner(d):
    with pytest.raises(ValueError):
        mk(d, runner="go")


def test_create_without_deps_uses_the_capped_prune_budget(d):
    assert S.budgets_without_deps(4.0) == (1800, 12600)
    session = mk(d, deps=False)
    assert (session.prune_budget_s, session.speed_budget_s) == S.budgets_without_deps(4.0)
    assert session.version == 1  # pytest fields still write version 1


@pytest.mark.parametrize("hours", [0.49, 24.01, float("nan"), -1, True])
def test_budgets_without_deps_refuse_like_budgets(hours):
    with pytest.raises(ValueError):
        S.budgets_without_deps(hours)


def test_version_2_with_the_v1_key_set_is_damaged(d):
    mk(d)
    stored = doc_of(d)
    stored["version"] = 2
    (d / "session.json").write_bytes(json.dumps(stored).encode())
    with pytest.raises(S.SessionError):
        S.load(d)


def test_version_2_with_an_unknown_runner_is_damaged(d):
    mk(d, runner="vitest", deps=False)
    stored = doc_of(d)
    stored["runner"] = "go"
    (d / "session.json").write_bytes(json.dumps(stored).encode())
    with pytest.raises(S.SessionError):
        S.load(d)


def test_version_1_with_v2_keys_is_damaged(d):
    mk(d)
    stored = doc_of(d)
    stored.update({"runner": "pytest", "prune_restamped": False})
    (d / "session.json").write_bytes(json.dumps(stored).encode())
    with pytest.raises(S.SessionError):
        S.load(d)


def test_v2_problems_round_trip_and_v1_rejects_them(d):
    mk(d)
    stored = doc_of(d)
    stored["version"] = 2
    stored.update({"runner": "pytest", "prune_restamped": False,
                   "problem": "no-test-data"})
    (d / "session.json").write_bytes(json.dumps(stored).encode())
    assert S.load(d).problem == "no-test-data"
    S.save(d, replace(S.load(d), problem="red-no-failed-test"))
    assert S.load(d).problem == "red-no-failed-test"
    S.save(d, replace(S.load(d), problem=None))
    assert doc_of(d)["version"] == 1  # back to plain pytest fields: version 1


# ------------------------------------------------------------------ restamp


def _to_prune(d, session, now=2000.0):
    session = S.advance(session, "prune", now=now)
    S.save(d, session)
    return S.load(d)


def test_restamp_moves_the_prune_start_once(d):
    session = _to_prune(d, mk(d))
    assert S.restamp_prune(d, root_started=1500.0, now=2500.0) is True
    moved = S.load(d)
    assert moved.prune_restamped is True
    assert moved.phase_started["prune"] == 2500.0
    assert S.restamp_prune(d, root_started=1500.0, now=2600.0) is False
    assert S.load(d).phase_started["prune"] == 2500.0


def test_restamp_refuses_an_older_prune_start(d):
    session = _to_prune(d, mk(d), now=2000.0)
    assert S.restamp_prune(d, root_started=2000.1, now=2500.0) is False
    assert S.load(d) == session


def test_restamp_needs_the_prune_phase(d):
    session = mk(d)
    assert S.restamp_prune(d, root_started=0.0, now=2500.0) is False
    assert S.load(d) == session


def test_restamp_on_v1_leaves_a_version_2_file(d):
    _to_prune(d, mk(d))
    assert S.restamp_prune(d, root_started=1000.0, now=2500.0) is True
    stored = doc_of(d)
    assert stored["version"] == 2
    assert stored["runner"] == "pytest" and stored["prune_restamped"] is True
    assert S.load(d).prune_restamped is True


# --------------------------------------------------------------- references


def test_references_absent_then_first_then_latest(d):
    assert S.read_references(d) == {}
    S.record_references(d, {"t/test_a.py::test_x": 4.1, "t/test_a.py::test_y": 1.9})
    first = S.read_references(d)
    assert first["t/test_a.py::test_x"] == S.Reference(4.1, 1, 4.1, 1)
    S.record_references(d, {"t/test_a.py::test_x": 1.2})
    second = S.read_references(d)
    assert second["t/test_a.py::test_x"] == S.Reference(4.1, 1, 1.2, 2)
    assert second["t/test_a.py::test_y"] == S.Reference(1.9, 1, 1.9, 1)
    stored = json.loads((d / "references.json").read_bytes())
    assert stored["version"] == 1 and stored["runs"] == 2
    assert stored["targets"]["t/test_a.py::test_x"] == [4.1, 1, 1.2, 2]


def test_references_reject_bad_values(d):
    with pytest.raises(ValueError):
        S.record_references(d, {"": 1.0})
    with pytest.raises(ValueError):
        S.record_references(d, {"t": float("nan")})
    assert S.read_references(d) == {}


def test_damaged_references_raise(d):
    (d / "references.json").write_bytes(b'{"version":1,"runs":"x","targets":{}}')
    with pytest.raises(S.SessionError):
        S.read_references(d)
    with pytest.raises(S.SessionError):
        S.record_references(d, {"t": 1.0})


# ------------------------------------------------- reports, coverage dirs


def test_new_times_report_names(d):
    first, second = S.new_times_report(d), S.new_times_report(d)
    assert first != second and first.parent == d
    assert first.name.startswith("times-") and first.suffix == ".json"
    assert not first.exists()


def test_new_coverage_dir_mode_and_remove(d, tmp_path):
    path = S.new_coverage_dir(d)
    assert path.parent == d
    assert stat.S_IMODE(path.lstat().st_mode) == 0o700
    (path / "coverage-final.json").write_text("{}")
    (path / "empty").mkdir()
    link = path / "evil"
    link.symlink_to(tmp_path)
    S.remove_coverage_dir(d, path)
    assert not path.exists()
    assert tmp_path.exists()  # the link target is never followed
    S.remove_coverage_dir(d, path)  # a missing path never raises


def test_remove_coverage_dir_refuses_foreign_paths(d, tmp_path):
    other = tmp_path / ("vcov-%s" % ("1" * 32))
    other.mkdir()
    (other / "x").write_text("x")
    S.remove_coverage_dir(d, other)
    assert other.exists()
    foreign = d / "coverage"
    foreign.mkdir()
    S.remove_coverage_dir(d, foreign)
    assert foreign.exists()
    bogus = d / "not-a-dir"
    S.remove_coverage_dir(d, bogus)  # never raises


def test_sweep_removes_times_reports_and_coverage_dirs(d):
    stale = d / ("times-%s.json" % ("2" * 32))
    stale.write_bytes(b"{}")
    vcov = d / ("vcov-%s" % ("3" * 32))
    vcov.mkdir()
    (vcov / "coverage-final.json").write_text("{}")
    kept = d / "times-notes.json"
    kept.write_bytes(b"x")
    S.write_file(d, "worklist.md", b"w")
    S.sweep_raw_reports(d)
    assert not stale.exists() and not vcov.exists()
    assert kept.exists()


def test_sweep_removes_a_killed_runs_nested_tmp(d, tmp_path):
    """R4.6 / R20.18 smoke: a killed vitest run leaves <vcov>/.tmp/coverage-*.json;
    the sweep removes the whole tree (it used to leave it behind silently),
    and a link inside it is removed, never followed."""
    vcov = d / ("vcov-%s" % ("4" * 32))
    (vcov / ".tmp").mkdir(parents=True)
    (vcov / ".tmp" / "coverage-0.json").write_text("{}")
    (vcov / ".tmp" / "deeper").mkdir()
    (vcov / ".tmp" / "deeper" / "x.json").write_text("{}")
    target = tmp_path / "outside"
    target.mkdir()
    (target / "keep.txt").write_text("keep")
    (vcov / ".tmp" / "link").symlink_to(target)
    S.sweep_raw_reports(d)
    assert not vcov.exists()
    assert (target / "keep.txt").read_text() == "keep"


def test_digest_is_the_canonical_sha256():
    assert S.digest({"b": 1, "a": [1, 2]}) == hashlib.sha256(
        json.dumps({"b": 1, "a": [1, 2]},
                   sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_new_bounds_reject_oversized_writes(d):
    with pytest.raises(ValueError):
        S.write_file(d, "references.json", b"x" * (S.BOUNDS["references.json"] + 1))
    with pytest.raises(ValueError):
        S.write_file(d, "times.before.json", b"x" * (S.BOUNDS["times.before.json"] + 1))
