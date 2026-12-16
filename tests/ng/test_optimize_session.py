"""Session persistence of ptest optimize (design D5, 2.5; spec O3, O14.4, O17.3).

Oracles: spec O3 (location, mode 0700, atomic, bounded, phases forward only,
deadlines keep counting, corrupt -> report never restart), O2.3 budgets, O7.3
failed.json cap 10 000, O9.4 yardstick parts, design D5 finish order.
"""
from __future__ import annotations

import json
import os
import stat
from dataclasses import replace

import pytest

from ptest import optimize_session as S

YARD = {"launcher": "a" * 64, "coverage_args": "b" * 64}


@pytest.fixture
def env(case):
    domain = case.domain()
    checkout = case.checkout(domain)
    return domain, checkout


@pytest.fixture
def d(env):
    path = S.directory(*env, create=True)
    assert path is not None
    return path


def mk(d, **kw):
    args = dict(now=1000.0, budget_h=4.0, yardstick=YARD, child=None)
    args.update(kw)
    return S.create(d, **args)


@pytest.mark.parametrize("hours, expected", [
    (0.5, (450, 1350)), (2, (1800, 5400)), (4, (3600, 10800)), (24, (3600, 82800))])
def test_budgets(hours, expected):
    assert S.budgets(hours) == expected


@pytest.mark.parametrize("hours", [0.49, 24.01, float("nan"), -1, True])
def test_budgets_refuse(hours):
    with pytest.raises(ValueError):
        S.budgets(hours)


def test_directory_mode_and_location(env, d):
    domain, checkout = env
    assert d == domain.root / "checkouts" / checkout.checkout_id / "optimize"
    assert stat.S_IMODE(d.lstat().st_mode) == 0o700
    s = mk(d)
    assert stat.S_IMODE((d / "session.json").lstat().st_mode) == 0o600
    assert S.load(d) == s


def test_directory_absent_without_create(env):
    assert S.directory(*env, create=False) is None
    assert S.active_phase(*env) is None
    domain, _ = env
    assert not (domain.root / "checkouts").exists() or not any(domain.root.rglob("optimize"))


def test_round_trip_and_active_phase(env, d):
    s = mk(d, child="api")
    assert s.phase == "before" and s.child == "api"
    assert (s.budget_s, s.prune_budget_s, s.speed_budget_s) == (14400, 3600, 10800)
    assert S.active_phase(*env) == "before"
    s2 = S.advance(s, "prune", now=2000.0)
    S.save(d, s2)
    assert S.load(d).phase == "prune"
    assert S.active_phase(*env) == "prune"


def test_create_refuses_over_an_existing_session(d):
    mk(d)
    with pytest.raises(ValueError):
        mk(d)


def test_advance_only_forward():
    s = S.Session  # noqa: F841
    import tempfile, pathlib
    with tempfile.TemporaryDirectory() as t:
        p = pathlib.Path(t)
        os.chmod(p, 0o700)
        s = mk(p)
        for phase in ("prune", "speed", "after", "finished"):
            s = S.advance(s, phase, now=5.0)
        assert s.phase == "finished"
        for bad in ("before", "finished", "prune", "nope"):
            with pytest.raises(ValueError):
                S.advance(s, bad, now=6.0)


def test_seconds_left_counts_across_reload(d):
    s = S.advance(mk(d, now=1000.0), "prune", now=2000.0)
    S.save(d, s)
    again = S.load(d)
    assert S.seconds_left(again, now=2000.0) == 3600
    assert S.seconds_left(again, now=2000.0 + 3700) == -100
    s = S.advance(again, "speed", now=9000.0)
    assert S.seconds_left(s, now=9060.0) == 10800 - 60
    before = S.load(d)
    assert S.seconds_left(replace(before, phase="before"), now=1.0) is None
    assert S.seconds_left(replace(before, phase="after"), now=1.0) is None


# -- hostile files (O17.3, O14.4) ------------------------------------------------

def good_doc(d):
    mk(d)
    return json.loads((d / "session.json").read_bytes())


def put(d, name, data):
    path = d / name
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        path.rmdir()
    path.write_bytes(data)
    os.chmod(path, 0o600)


def mutations(doc):
    def with_(**kw):
        new = dict(doc)
        new.update(kw)
        return json.dumps(new).encode()
    t = {"test_id": "t/test_a.py::t", "file": "t/test_a.py", "baseline_s": 3.0}
    extra = dict(doc, extra=1)
    yield "empty", b""
    yield "not-json", b"{nope"
    yield "list", b"[]"
    yield "unknown-key", json.dumps(extra).encode()
    yield "missing-key", json.dumps({k: v for k, v in doc.items() if k != "phase"}).encode()
    yield "version", with_(version=2)
    yield "phase", with_(phase="sideways")
    yield "targets41", with_(targets=[t] * 41)
    yield "negative", with_(after_runs=-1)
    yield "bool-int", with_(after_runs=True)
    yield "bad-hex", with_(before_commit="XYZ")
    yield "bad-yard", with_(yardstick={"launcher": "short"})
    yield "nan", json.dumps(doc).replace('"created_at": 1000.0', '"created_at": NaN').encode()
    yield "oversized", b"{" + b" " * (256 * 1024 + 8) + b"}"
    yield "child", with_(child="a;b")


def test_hostile_session_json_is_damaged_never_a_fresh_session(env, d):
    doc = good_doc(d)
    for label, data in list(mutations(doc)):
        put(d, "session.json", data)
        with pytest.raises(S.SessionError) as err:
            S.load(d)
        assert err.value.kind == "damaged" and err.value.file == "session.json", label
        assert S.active_phase(*env) is None, label
        assert sorted(p.name for p in d.iterdir()
                      if p.name != "session.lock") == ["session.json"], label


@pytest.mark.parametrize("kind", ["symlink", "dir", "fifo"])
def test_non_regular_session_json_is_damaged(env, d, kind, tmp_path):
    (d / "session.json").unlink() if (d / "session.json").exists() else None
    if kind == "symlink":
        target = tmp_path / "t"
        target.write_bytes(b"{}")
        (d / "session.json").symlink_to(target)
    elif kind == "dir":
        (d / "session.json").mkdir()
    else:
        os.mkfifo(d / "session.json")
    with pytest.raises(S.SessionError) as err:
        S.load(d)
    assert (err.value.kind, err.value.file) == ("damaged", "session.json")
    assert S.active_phase(*env) is None


@pytest.mark.parametrize("name", sorted(set(S.BOUNDS) - {"session.json"}))
def test_every_file_rejects_hostile_replacements(d, name, tmp_path):
    S.write_file(d, name, b"x")
    assert S.read_file(d, name) == b"x"
    (d / name).write_bytes(b"x" * (S.BOUNDS[name] + 1))
    with pytest.raises(S.SessionError) as err:
        S.read_file(d, name)
    assert (err.value.kind, err.value.file) == ("damaged", name)
    (d / name).write_bytes(b"")
    with pytest.raises(S.SessionError):
        S.read_file(d, name)
    (d / name).unlink()
    assert S.read_file(d, name) is None
    (d / name).symlink_to(tmp_path)
    with pytest.raises(S.SessionError):
        S.read_file(d, name)
    (d / name).unlink()
    (d / name).mkdir()
    with pytest.raises(S.SessionError):
        S.read_file(d, name)
    (d / name).rmdir()


def test_write_file_bounds_and_closed_names(d):
    with pytest.raises(ValueError):
        S.write_file(d, "mark.json", b"x" * 1025)
    with pytest.raises(ValueError):
        S.write_file(d, "../escape", b"x")
    with pytest.raises(ValueError):
        S.write_file(d, "other.txt", b"x")
    assert S.BOUNDS["session.json"] == 256 * 1024
    assert S.BOUNDS["after.lines.json"] == 8 * 1024 * 1024
    assert S.BOUNDS["worklist.md"] == 2 * 1024 * 1024
    assert S.BOUNDS["mark.json"] == 1024
    S.write_file(d, "worklist.md", b"w")
    S.remove_file(d, "worklist.md")
    S.remove_file(d, "worklist.md")
    assert S.read_file(d, "worklist.md") is None


def test_failed_ids_cap_and_merge(d):
    assert S.read_failed(d) == frozenset()
    assert S.append_failed(d, ["a::t", "b::t"]) is False
    assert S.append_failed(d, ["a::t", "c::t"]) is False
    assert S.read_failed(d) == {"a::t", "b::t", "c::t"}
    assert S.append_failed(d, [f"t/test_x.py::t{i}" for i in range(S.FAILED_CAP)]) is True
    got = S.read_failed(d)
    assert len(got) == S.FAILED_CAP
    assert {"a::t", "b::t", "c::t"} <= got


@pytest.mark.parametrize("data", [b"", b"{", b'{"version":1}', b'{"version":2,"ids":[]}',
                                  b'{"version":1,"ids":[1]}', b'{"version":1,"ids":"x"}'])
def test_failed_json_hostile(d, data):
    put(d, "failed.json", data)
    with pytest.raises(S.SessionError) as err:
        S.read_failed(d)
    assert err.value.file == "failed.json"


def test_record_timings_merges_newest_wins(d):
    assert S.read_timings(d) == {}
    S.record_timings(d, {"a": 1.0, "b": 2.0})
    S.record_timings(d, {"b": 0.5, "c": 3.0})
    assert S.read_timings(d) == {"a": 1.0, "b": 0.5, "c": 3.0}
    with pytest.raises(ValueError):
        S.record_timings(d, {"a": float("nan")})


def test_timings_stay_inside_their_bound(d):
    S.record_timings(d, {f"t/test_{i:06d}.py::{'x' * 200}": 1.0 for i in range(3000)})
    assert (d / "timings.json").stat().st_size <= S.BOUNDS["timings.json"]
    assert len(S.read_timings(d)) > 0


def test_mark_round_trip_and_hostile(d, tmp_path):
    assert S.read_mark(None) is None
    assert S.read_mark(d) is None
    S.write_mark(d, 1234.5)
    assert S.read_mark(d) == 1234.5
    for data in (b"", b"{", b'{"version":1,"reducible_s":-1}', b'{"version":1}'):
        put(d, "mark.json", data)
        with pytest.raises(S.SessionError):
            S.read_mark(d)
    with pytest.raises(ValueError):
        S.write_mark(d, float("inf"))


def test_lock_busy_after_two_seconds(d, monkeypatch):
    monkeypatch.setattr(S, "LOCK_WAIT_S", 0.2)
    import fcntl
    fd = os.open(d / "session.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(S.SessionError) as err:
            with S.locked(d):
                pass
        assert err.value.kind == "busy"
    finally:
        os.close(fd)
    with S.locked(d):
        with S.locked(d):  # re-entrant in one process
            pass


def test_raw_report_names_and_sweep(d, tmp_path):
    a, b = S.new_raw_report(d), S.new_raw_report(d)
    assert a != b and a.parent == d
    import re
    assert re.fullmatch(r"cov-[0-9a-f]{32}\.json", a.name) and not a.exists()
    a.write_bytes(b"{}")
    (d / ("cov-" + "0" * 32 + ".json")).symlink_to(tmp_path)
    (d / "cov-notes.json").write_bytes(b"x")
    (d / ("cov-" + "1" * 32 + ".json.d")).mkdir()
    S.write_file(d, "worklist.md", b"w")
    S.sweep_raw_reports(d)
    assert not a.exists()
    assert (d / ("cov-" + "0" * 32 + ".json")).is_symlink()
    assert (d / "cov-notes.json").exists() and (d / "worklist.md").exists()
    assert (d / ("cov-" + "1" * 32 + ".json.d")).is_dir()


def test_finish_keeps_mark_and_last_and_removes_session_last(d, monkeypatch):
    s = mk(d)
    S.write_file(d, "worklist.md", b"w")
    S.write_file(d, "before.lines.json", b"{}")
    S.write_mark(d, 10.0)
    S.new_raw_report(d).write_bytes(b"{}")
    order = []
    real = os.unlink
    monkeypatch.setattr(os, "unlink", lambda p, *a, **k: (order.append(os.path.basename(p)), real(p, *a, **k))[1])
    S.finish(d, s, outcome="clean", summary={"archived": 2}, now=5000.0)
    names = sorted(p.name for p in d.iterdir() if p.name != "session.lock")
    assert names == ["last.json", "mark.json"]
    assert order[-1] == "session.json"
    last = S.read_last(d)
    assert last["outcome"] == "clean" and last["summary"] == {"archived": 2}
    assert S.read_mark(d) == 10.0
    assert S.load(d) is None
    with pytest.raises(ValueError):
        S.finish(d, None, outcome="weird", summary={}, now=1.0)


def test_finish_without_session_for_abort_of_a_damaged_one(d):
    put(d, "session.json", b"{broken")
    S.finish(d, None, outcome="aborted", summary={}, now=1.0)
    assert S.load(d) is None and S.read_last(d)["outcome"] == "aborted"


def test_read_last_hostile(d):
    assert S.read_last(d) is None
    for data in (b"", b"[]", b'{"version":1,"outcome":"bogus"}'):
        put(d, "last.json", data)
        with pytest.raises(S.SessionError):
            S.read_last(d)


# -- yardstick (O9.4) ------------------------------------------------------------

def parts(**kw):
    base = dict(launcher=["uv", "run"], args=["-q"], full_args=[], coverage_args=["--cov=src"],
                test_roots=["tests"], files={"pytest.ini": b"[pytest]\n", "other.txt": b"z"})
    base.update(kw)
    return S.yardstick_parts(**base)


def test_yardstick_parts_and_changes():
    base = parts()
    assert set(base) == {"launcher", "args", "full_args", "coverage_args", "test_roots",
                         "pytest.ini"}
    assert all(len(v) == 64 for v in base.values())
    assert parts() == base
    assert S.yardstick_changes(base, base) == ()
    assert S.yardstick_changes(base, parts(coverage_args=["--cov=lib"])) == ("coverage_args",)
    assert S.yardstick_changes(base, parts(test_roots=["t2"])) == ("test_roots",)
    assert S.yardstick_changes(base, parts(files={"pytest.ini": b"[pytest]\nx=1\n"})) == ("pytest.ini",)
    assert S.yardstick_changes(base, parts(files={"pytest.ini": b"[pytest]\n", "tox.ini": b"t"})) == ("tox.ini",)
    assert S.yardstick_changes(base, parts(files={})) == ("pytest.ini",)
    assert S.yardstick_changes(base, parts(args=["-v"], full_args=["-x"])) == ("args", "full_args")


@pytest.mark.parametrize("text, expected", [
    ("--cov-report=json", True), ("--cov-report json", True),
    ("--cov-report=json:out.json", True), ('"--cov-report", "json"', True),
    ("addopts = --cov-report=json --cov", True),
    ("--cov-report=term-missing", False), ("--cov-report=xml", False),
    ("--cov-report=jsonx", False), ("", False), ("cov-report json", False)])
def test_declares_json_report(text, expected):
    assert S.declares_json_report(text) is expected


def test_active_phase_never_raises_on_bad_domain():
    assert S.active_phase(object(), object()) is None
