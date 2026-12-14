"""Contracts for the remote split planner and the read-only baseline weight reader.

Oracles: base spec section 2 (plan), 0.9.0 amendment M5 (constants), design
D3-D6 / section 2.1-2.2 (frozen interfaces), and invariants (every test file in
exactly one bucket, deterministic plan, strictly read-only reader).
"""
from __future__ import annotations

import hashlib
import math
import os
import random
from pathlib import Path

import pytest

from ptest import contracts as C
from ptest import history as H
from ptest import remote_plan as P
from ptest import source


def _tree(base: Path) -> tuple:
    return tuple(
        (p.relative_to(base).as_posix(), p.lstat().st_mode,
         p.read_bytes() if p.is_file() else None)
        for p in sorted(base.rglob("*"), key=lambda item: item.as_posix()))


def _write(root: Path, rel: str, tests: int = 1) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"def test_{i}():\n    pass\n" for i in range(tests)))
    return rel


def _plan(root, roots, files, weights=None):
    return P.build_plan(root, roots, files, weights=weights)


def _all(plan):
    return [f for bucket in plan.buckets for f in bucket]


# -- constants (M5) ----------------------------------------------------------

def test_constants_are_the_frozen_values():
    assert P.TARGET_TASK_WEIGHT_MEASURED_S == 240.0
    assert P.TARGET_TASK_WEIGHT_COUNTED == 400
    assert P.MAX_TASKS == 32
    assert P.DEFAULT_PYTHON_FILES == ("test_*.py", "*_test.py")
    assert "node_modules" in P.DEFAULT_NORECURSEDIRS and ".*" in P.DEFAULT_NORECURSEDIRS


# -- static_test_count (D5) --------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("", 1),
    ("x = 1\n", 1),
    ("def test_a():\n    pass\n", 1),
    ("def test_a():\n    pass\n\ndef test_b():\n    pass\n", 2),
    ("class T:\n    def test_a(self): pass\n    async def test_b(self): pass\n", 2),
    ("async   def   test_x(): pass\n\tdef test_y(): pass\n", 2),
    ("def helper(): pass\nx = 'def test_inline'\n", 1),
    ("def testing_helper(): pass\n", 1),  # matches the literal rule: prefix 'test'
])
def test_static_count_rule(text, expected):
    assert P.static_test_count(text) == expected


# -- roots, units, test-file selection --------------------------------------

def test_every_test_file_in_exactly_one_bucket_and_nested_duplicate_roots_dropped(tmp_path):
    files = [_write(tmp_path, f"tests/{d}/test_{i}.py") for d in "abc" for i in range(3)]
    files += [_write(tmp_path, "tests/test_loose.py")]
    plan = _plan(tmp_path, ["tests", "tests/a", "tests", "./tests/"], files)
    assert sorted(_all(plan)) == sorted(files)
    assert len(set(_all(plan))) == len(files) == plan.test_files
    assert [u for t in plan.units for u in t] != []
    # nested/duplicate roots changed nothing
    assert plan == _plan(tmp_path, ["tests"], files)


def test_python_files_and_norecursedirs_defaults(tmp_path):
    keep = [_write(tmp_path, "tests/a/test_x.py"), _write(tmp_path, "tests/a/y_test.py")]
    drop = [_write(tmp_path, "tests/a/helper.py"), _write(tmp_path, "tests/node_modules/test_n.py"),
            _write(tmp_path, "tests/.hidden/test_h.py"), _write(tmp_path, "tests/a/build/test_b.py"),
            _write(tmp_path, "tests/a/notes.txt")]
    plan = _plan(tmp_path, ["tests"], keep + drop)
    assert sorted(_all(plan)) == sorted(keep)


def test_norecursedirs_applies_only_below_the_root(tmp_path):
    # the root itself is named 'build'; only components below it are filtered
    f = _write(tmp_path, "build/pkg/test_x.py")
    assert _all(_plan(tmp_path, ["build"], [f])) == [f]


@pytest.mark.parametrize("name, body", [
    ("pytest.ini", "[pytest]\npython_files = check_*.py\nnorecursedirs = skipme\n"),
    ("pyproject.toml",
     '[tool.pytest.ini_options]\npython_files = ["check_*.py"]\nnorecursedirs = ["skipme"]\n'),
])
def test_python_files_and_norecursedirs_from_config(tmp_path, name, body):
    (tmp_path / name).write_text(body)
    keep = _write(tmp_path, "tests/a/check_x.py")
    files = [keep, _write(tmp_path, "tests/a/test_x.py"), _write(tmp_path, "tests/skipme/check_y.py"),
             _write(tmp_path, "tests/build/check_z.py")]  # 'build' no longer excluded: option replaces default
    plan = _plan(tmp_path, ["tests"], files)
    assert sorted(_all(plan)) == sorted([keep, "tests/build/check_z.py"])


@pytest.mark.parametrize("name, body", [
    ("pytest.toml", "[pytest\nbroken"),
    ("pyproject.toml", "[tool.pytest.ini_options]\npython_files = 3\n"),
])
def test_dynamic_config_refuses_invalid_config(tmp_path, name, body):
    (tmp_path / name).write_text(body)
    f = _write(tmp_path, "tests/test_x.py")
    with pytest.raises(C.Problem) as raised:
        _plan(tmp_path, ["tests"], [f])
    assert raised.value.code == "invalid-config" and raised.value.phase == "remote"
    assert "not literal" in raised.value.message


def test_zero_test_folder_is_not_a_unit_loose_files_one_unit_dot_root_one_unit(tmp_path):
    a = _write(tmp_path, "tests/a/test_a.py")
    loose = [_write(tmp_path, "tests/test_l1.py"), _write(tmp_path, "tests/test_l2.py")]
    other = [_write(tmp_path, "tests/empty/helper.py")]
    # Measured weights force two tasks, so "loose files stay together" can fail.
    weights = {a: 300.0, loose[0]: 1.0, loose[1]: 1.0}
    plan = _plan(tmp_path, ["tests"], [a, *loose, *other], weights=weights)
    assert len(plan.buckets) == 2
    units = sorted(u for t in plan.units for u in t)
    assert units == sorted(["tests/a", *loose])
    assert "tests/empty" not in units
    # loose files stay together in one bucket, apart from the heavy folder
    owners = {i for i, b in enumerate(plan.buckets) for f in b if f in loose}
    assert len(owners) == 1
    assert a not in plan.buckets[owners.pop()]

    dot = _plan(tmp_path, ["."], [a, *loose])
    assert len(dot.buckets) == 1 and dot.units == ((".",),)


def test_empty_suite_gives_the_empty_plan(tmp_path):
    f = _write(tmp_path, "tests/helper.py")
    for files in ([], [f]):
        plan = _plan(tmp_path, ["tests"], files)
        assert plan == P.Plan(buckets=(), units=(), test_counts=(), weights=(),
                              test_files=0, measured=False)


# -- N and packing -----------------------------------------------------------

def test_n_follows_counted_target(tmp_path):
    files = [_write(tmp_path, f"t/u{i}/test_x.py", tests=20) for i in range(40)]
    plan = _plan(tmp_path, ["t"], files)
    assert len(plan.buckets) == math.ceil(800 / 400) == 2
    assert not plan.measured
    assert sum(plan.test_counts) == 800
    assert plan.weights == (400.0, 400.0)


def test_n_capped_at_max_tasks_and_at_unit_count(tmp_path):
    big = [_write(tmp_path, f"t/u{i}/test_x.py", tests=2) for i in range(3)]
    assert len(_plan(tmp_path, ["t"], big).buckets) == 1  # tiny
    many = [_write(tmp_path, f"m/u{i}/test_x.py", tests=1) for i in range(40)]
    weights = {f: 10_000.0 for f in many}
    plan = _plan(tmp_path, ["m"], many, weights)
    assert len(plan.buckets) == P.MAX_TASKS == 32
    assert sorted(_all(plan)) == sorted(many)
    few = [_write(tmp_path, f"f/u{i}/test_x.py") for i in range(2)]
    capped = _plan(tmp_path, ["f"], few, {f: 10_000.0 for f in few})
    assert len(capped.buckets) == 2  # min(ceil(20000/240)=84 -> 32, 2 units)


def test_heavy_single_file_gets_own_bucket_and_is_not_split(tmp_path):
    """A file is never split; a file heavier than the target gets its own bucket."""
    heavy = _write(tmp_path, "t/heavy/test_big.py", tests=900)
    light = [_write(tmp_path, f"t/l{i}/test_x.py", tests=1) for i in range(4)]
    plan = _plan(tmp_path, ["t"], [heavy, *light])
    holders = [b for b in plan.buckets if heavy in b]
    assert len(holders) == 1 and holders[0] == (heavy,)
    assert len(plan.buckets) == math.ceil((900 + 4) / 400) == 3
    assert max(plan.weights) == 900.0 and sorted(plan.weights)[:2] == [2.0, 2.0]


def test_folder_heavier_than_the_target_splits_into_its_files(tmp_path):
    """0.9.1 (amendment M11): a folder over the target is split by file, so a
    suite that lives in one folder still spreads across tasks."""
    files = [_write(tmp_path, f"tests/ng/test_{i:02}.py", tests=100) for i in range(12)]
    plan = _plan(tmp_path, ["tests"], files)
    assert len(plan.buckets) == math.ceil(1200 / 400) == 3
    assert sorted(_all(plan)) == sorted(files) and len(set(_all(plan))) == 12
    assert plan.weights == (400.0, 400.0, 400.0)
    # each file is passed to pytest as itself, never the whole folder
    assert all(u.startswith("tests/ng/test_") for t in plan.units for u in t)
    assert plan == _plan(tmp_path, ["tests"], list(reversed(files)))


def test_folder_split_uses_measured_weights_and_dot_root(tmp_path):
    files = [_write(tmp_path, f"test_{i}.py") for i in range(4)]
    weights = {f: 200.0 for f in files}
    plan = _plan(tmp_path, ["."], files, weights)
    assert plan.measured and len(plan.buckets) == math.ceil(800 / 240) == 4
    assert sorted(_all(plan)) == sorted(files)


def test_folder_at_or_under_the_target_stays_one_unit(tmp_path):
    files = [_write(tmp_path, f"t/a/test_{i}.py", tests=100) for i in range(4)]
    plan = _plan(tmp_path, ["t"], files)
    assert plan.units == (("t/a",),) and len(plan.buckets) == 1


def test_lpt_ties_break_by_path_then_lowest_bucket(tmp_path):
    files = [_write(tmp_path, f"t/{d}/test_x.py", tests=200) for d in ("d", "b", "a", "c")]
    plan = _plan(tmp_path, ["t"], files)
    assert len(plan.buckets) == 2
    # equal weights: path order a,b,c,d -> a:0, b:1, c:0 (lowest index tie), d:1
    assert plan.buckets == (("t/a/test_x.py", "t/c/test_x.py"), ("t/b/test_x.py", "t/d/test_x.py"))
    assert plan.units == (("t/a", "t/c"), ("t/b", "t/d"))


def test_plan_is_deterministic_under_shuffled_input(tmp_path):
    files = [_write(tmp_path, f"t/u{i % 7}/test_{i}.py", tests=1 + (i * 37) % 90) for i in range(60)]
    expected = _plan(tmp_path, ["t"], files)
    rng = random.Random(7)
    for _ in range(5):
        shuffled = files[:]
        rng.shuffle(shuffled)
        assert _plan(tmp_path, ["t", "t/u1"], shuffled + shuffled[:5]) == expected


# -- weights -----------------------------------------------------------------

def test_measured_weights_change_the_packing_and_use_the_measured_target(tmp_path):
    files = [_write(tmp_path, f"t/{d}/test_x.py", tests=1) for d in "abcd"]
    counted = _plan(tmp_path, ["t"], files)
    assert len(counted.buckets) == 1 and not counted.measured
    weights = {"t/a/test_x.py": 300.0, "t/b/test_x.py": 100.0,
               "t/c/test_x.py": 100.0, "t/d/test_x.py": 100.0}
    plan = _plan(tmp_path, ["t"], files, weights)
    assert plan.measured is True
    assert len(plan.buckets) == math.ceil(600 / 240) == 3
    assert plan.buckets[0] == ("t/a/test_x.py",)
    assert sorted(plan.weights) == [100.0, 200.0, 300.0]
    assert plan.test_counts == tuple(len(b) for b in plan.buckets)  # static counts, 1 each


def test_files_missing_from_the_baseline_are_weighed_by_scaled_static_count(tmp_path):
    covered = _write(tmp_path, "t/a/test_x.py", tests=1)
    new = _write(tmp_path, "t/b/test_y.py", tests=50)
    plan = _plan(tmp_path, ["t"], [covered, new], {covered: 300.0})
    assert plan.measured and len(plan.buckets) == 2  # ceil(330/240)
    assert sorted(plan.weights) == [pytest.approx(50 * 240 / 400), 300.0]


@pytest.mark.parametrize("weights", [{}, {"other.py": 5.0}, {"t/a/test_x.py": float("nan")},
                                     {"t/a/test_x.py": -1.0}, {"t/a/test_x.py": float("inf")}])
def test_unusable_weights_fall_back_to_counted_without_failing(tmp_path, weights):
    f = _write(tmp_path, "t/a/test_x.py", tests=3)
    plan = _plan(tmp_path, ["t"], [f], weights)
    assert plan.measured is False and plan.weights == (3.0,)


def test_finite_weights_that_sum_to_infinity_still_give_a_valid_plan(tmp_path):
    # oracle: M5 "never fail the run over a weight"; each value is finite, the sum is not
    files = [_write(tmp_path, f"t/{d}/test_x.py") for d in "abcde"]
    plan = _plan(tmp_path, ["t"], files, {f: 1e308 for f in files})
    assert plan.measured is True
    assert 1 <= len(plan.buckets) <= P.MAX_TASKS
    assert all(math.isfinite(w) for w in plan.weights)
    assert sorted(f for b in plan.buckets for f in b) == sorted(files)


def test_unreadable_test_file_counts_one(tmp_path):
    _write(tmp_path, "t/a/test_real.py", tests=5)
    (tmp_path / "t/a").joinpath("test_link.py").symlink_to("test_real.py")
    plan = _plan(tmp_path, ["t"], ["t/a/test_real.py", "t/a/test_link.py"])
    assert plan.weights == (6.0,) and plan.test_counts == (6,)


# -- refusals ----------------------------------------------------------------

def test_scan_limit_read_at_call_time(tmp_path, monkeypatch):
    files = [_write(tmp_path, f"t/u{i}/test_x.py") for i in range(4)]
    monkeypatch.setattr(source, "_MAX_FILES", 3)
    with pytest.raises(C.Problem) as raised:
        _plan(tmp_path, ["t"], files)
    assert (raised.value.code, raised.value.phase) == ("scan-limit", "remote")
    monkeypatch.setattr(source, "_MAX_FILES", 4)
    assert _plan(tmp_path, ["t"], files).test_files == 4


@pytest.mark.parametrize("root", ["missing", "file.txt", "link", "../outside", "/abs", "a/../.."])
def test_bad_roots_refuse_invalid_config(tmp_path, root):
    (tmp_path / "file.txt").write_text("x")
    (tmp_path / "link").symlink_to(tmp_path)
    with pytest.raises(C.Problem) as raised:
        _plan(tmp_path, [root], [])
    assert (raised.value.code, raised.value.phase) == ("invalid-config", "remote")


# -- read_baseline_file_weights ---------------------------------------------

@pytest.fixture
def published(case):
    domain = case.domain()
    checkout = case.checkout(domain)
    snapshot = case.snapshot(digest="88" * 32, compatibility="compat-v1", clean=True, changes=())
    records = (
        C.TestRecord(id="tests/a/test_a.py::t1", file="tests/a/test_a.py", outcome=C.Outcome.PASSED,
                     setup_s=0.5, call_s=1.0, teardown_s=None),
        C.TestRecord(id="tests/a/test_a.py::t2", file="tests/a/test_a.py", outcome=C.Outcome.PASSED,
                     setup_s=None, call_s=2.0, teardown_s=0.25),
        C.TestRecord(id="tests/b/test_b.py::t1", file="tests/b/test_b.py", outcome=C.Outcome.PASSED,
                     setup_s=None, call_s=4.0, teardown_s=None),
    )
    inventory = C.Inventory(adapter="pytest", version="9.1.1", complete=True, tests=records,
                            digest="44" * 32)
    plan = C.Plan(mode=C.Mode.FULL, execution="full", input_digest=snapshot.digest,
                  compatibility=snapshot.compatibility)
    result = case.result(sequence=1, status="passed", mode=C.Mode.FULL, phase="complete", plan=plan,
                         input_before=snapshot, input_after=snapshot, policy_digest="22" * 32,
                         full_gate_eligible=True, project_id=checkout.project_id,
                         checkout_id=checkout.checkout_id)
    outcome = H.publish_outcome(domain, checkout, result, inventory)
    assert outcome.baseline_published is True
    return domain, checkout


def _history_dir(domain, checkout) -> Path:
    return domain.root / "checkouts" / checkout.checkout_id


def test_reader_returns_per_file_sums_and_leaves_the_store_untouched(published):
    domain, checkout = published
    directory = _history_dir(domain, checkout)
    before = _tree(directory)
    mtimes = {p: p.stat().st_mtime_ns for p in directory.rglob("*")}
    weights = H.read_baseline_file_weights(domain, checkout)
    assert weights == {"tests/a/test_a.py": 3.75, "tests/b/test_b.py": 4.0}
    assert _tree(directory) == before  # same bytes, same files, no marker added
    assert {p: p.stat().st_mtime_ns for p in directory.rglob("*")} == mtimes
    assert not (directory / "history-disabled.json").exists()


def test_reader_weights_drive_the_planner(published, tmp_path):
    domain, checkout = published
    weights = H.read_baseline_file_weights(domain, checkout)
    root = tmp_path / "proj"
    files = [_write(root, f) for f in weights]
    scaled = {f: w * 100 for f, w in weights.items()}  # 375s + 400s -> 4 tasks
    plan = P.build_plan(root, ["tests"], files, weights=scaled)
    assert plan.measured and sorted(plan.weights) == [375.0, 400.0]


def test_reader_none_for_missing_domain_dir_and_missing_store(case):
    domain = case.domain()
    checkout = case.checkout(domain)
    assert H.read_baseline_file_weights(domain, checkout) is None
    directory = _history_dir(domain, checkout)
    assert not directory.exists()  # nothing created
    directory.mkdir(parents=True, mode=0o700)
    assert H.read_baseline_file_weights(domain, checkout) is None
    (directory / "history.sqlite3").write_bytes(b"")
    assert H.read_baseline_file_weights(domain, checkout) is None
    assert sorted(p.name for p in directory.iterdir()) == ["history.sqlite3"]


def test_reader_none_for_a_store_without_baseline(case):
    domain = case.domain()
    checkout = case.checkout(domain)
    snapshot = case.snapshot(digest="88" * 32, compatibility="compat-v1", clean=True, changes=())
    plan = C.Plan(mode=C.Mode.FULL, execution="full", input_digest=snapshot.digest,
                  compatibility=snapshot.compatibility)
    failed = case.result(sequence=1, status="failed", mode=C.Mode.FULL, phase="complete", plan=plan,
                         input_before=snapshot, input_after=snapshot, policy_digest="22" * 32,
                         full_gate_eligible=True, project_id=checkout.project_id,
                         checkout_id=checkout.checkout_id)
    H.publish_outcome(domain, checkout, failed, case.inventory(("tests/test_a.py",), outcome="failed"))
    directory = _history_dir(domain, checkout)
    before = _tree(directory)
    assert H.read_baseline_file_weights(domain, checkout) is None
    assert _tree(directory) == before


@pytest.mark.parametrize("garbage", [b"not a database at all" * 50, b"\x00" * 4096])
def test_reader_none_for_a_corrupt_store_and_writes_nothing(published, garbage):
    domain, checkout = published
    directory = _history_dir(domain, checkout)
    (directory / "history.sqlite3").write_bytes(garbage)
    before = _tree(directory)
    assert H.read_baseline_file_weights(domain, checkout) is None
    assert _tree(directory) == before


def test_reader_does_not_route_through_read_history(published, monkeypatch):
    domain, checkout = published

    def boom(*_a, **_k):
        raise AssertionError("must not call read_history or the writable opener")

    monkeypatch.setattr(H, "read_history", boom)
    monkeypatch.setattr(H, "_open_store", boom, raising=False)
    assert H.read_baseline_file_weights(domain, checkout) is not None
