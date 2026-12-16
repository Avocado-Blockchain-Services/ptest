"""Strictly read-only readers behind ptest optimize (design 2.3, O17.5).

Oracles: spec O6.2 / O17.5 (values from stores built with the real writers),
the invariant that a read never changes the store (bytes, mtime, directory
listing: no journal, no marker) and the rule that any damage reads as None.
"""
from __future__ import annotations

import os
import sqlite3
from array import array
from pathlib import Path

import pytest

from ptest import contracts as C
from ptest import history as H
from ptest import selection_store as S

PROJ = "ab" * 16
RUN_A = "11" * 16
RUN_B = "22" * 16
HEAD = "c" * 40


def _tree(base: Path) -> tuple:
    return tuple(
        (p.relative_to(base).as_posix(), p.lstat().st_mode, p.lstat().st_mtime_ns,
         p.read_bytes() if p.is_file() else None)
        for p in sorted(base.rglob("*"), key=lambda item: item.as_posix()))


# -- history readers ----------------------------------------------------------

def _publish(case, domain, checkout, *, sequence, status="passed", mode=C.Mode.FULL,
             execution="full", seconds=None, head=HEAD, records=None):
    snapshot = case.snapshot(digest="88" * 32, compatibility="compat-v1", clean=True,
                             changes=(), head=head)
    inventory = C.Inventory(adapter="pytest", version="9.1.1", complete=True,
                            tests=records or (), digest="44" * 32)
    plan = C.Plan(mode=mode, execution=execution, input_digest=snapshot.digest,
                  compatibility=snapshot.compatibility)
    result = case.result(
        sequence=sequence, status=status, mode=mode, phase="complete", plan=plan,
        input_before=snapshot, input_after=snapshot, policy_digest="22" * 32,
        full_gate_eligible=True, project_id=checkout.project_id,
        checkout_id=checkout.checkout_id,
        timings=C.Timings(execution_s=seconds) if seconds is not None else None)
    return H.publish_outcome(domain, checkout, result, inventory)


RECORDS = (
    C.TestRecord(id="tests/a/test_a.py::t1", file="tests/a/test_a.py", outcome=C.Outcome.PASSED,
                 setup_s=0.5, call_s=1.0, teardown_s=None),
    C.TestRecord(id="tests/a/test_a.py::t2[x]", file="tests/a/test_a.py", outcome=C.Outcome.PASSED,
                 setup_s=None, call_s=2.0, teardown_s=0.25),
    C.TestRecord(id="tests/b/test_b.py::t1", file="tests/b/test_b.py", outcome=C.Outcome.PASSED,
                 setup_s=None, call_s=None, teardown_s=None),
)


@pytest.fixture
def published(case):
    domain = case.domain()
    checkout = case.checkout(domain)
    outcome = _publish(case, domain, checkout, sequence=1, seconds=12.5, records=RECORDS)
    assert outcome.baseline_published is True
    return domain, checkout


def _history_dir(domain, checkout) -> Path:
    return domain.root / "checkouts" / checkout.checkout_id


def test_timings_head_and_seconds_are_read_from_a_real_store(published):
    domain, checkout = published
    timings = H.read_baseline_test_timings(domain, checkout)
    assert [(t.test_id, t.file, t.setup_s, t.call_s, t.teardown_s) for t in timings] == [
        ("tests/a/test_a.py::t1", "tests/a/test_a.py", 0.5, 1.0, 0.0),
        ("tests/a/test_a.py::t2[x]", "tests/a/test_a.py", 0.0, 2.0, 0.25),
        ("tests/b/test_b.py::t1", "tests/b/test_b.py", 0.0, 0.0, 0.0)]
    assert [t.total_s for t in timings] == [1.5, 2.25, 0.0]
    assert H.read_baseline_head(domain, checkout) == HEAD
    assert H.read_last_full_run_seconds(domain, checkout) == 12.5


def test_the_timing_class_is_not_collected_by_pytest():
    assert H.TestTiming.__test__ is False and S.TestDependencies.__test__ is False


def test_history_readers_leave_the_store_bytes_mtimes_and_listing_untouched(published):
    domain, checkout = published
    directory = _history_dir(domain, checkout)
    before = _tree(directory)
    for reader in (H.read_baseline_test_timings, H.read_baseline_head, H.read_last_full_run_seconds):
        assert reader(domain, checkout) is not None
    assert _tree(directory) == before
    assert not (directory / "history-disabled.json").exists()


def test_last_full_run_is_the_newest_full_passed_or_failed_run(case):
    domain = case.domain()
    checkout = case.checkout(domain)
    _publish(case, domain, checkout, sequence=1, seconds=10.0, records=RECORDS)
    _publish(case, domain, checkout, sequence=2, status="failed", seconds=20.0, records=RECORDS)
    assert H.read_last_full_run_seconds(domain, checkout) == 20.0
    _publish(case, domain, checkout, sequence=3, mode=C.Mode.AUTOMATIC, execution="selected",
             seconds=1.0, records=RECORDS)
    assert H.read_last_full_run_seconds(domain, checkout) == 20.0  # a scoped run is not a full run


def test_last_full_run_is_none_without_a_full_run_timing(case):
    domain = case.domain()
    checkout = case.checkout(domain)
    _publish(case, domain, checkout, sequence=1, seconds=None, records=RECORDS)
    assert H.read_last_full_run_seconds(domain, checkout) is None


def test_history_readers_are_none_for_an_empty_inventory(case):
    domain = case.domain()
    checkout = case.checkout(domain)
    _publish(case, domain, checkout, sequence=1, seconds=1.0, records=())
    for reader in (H.read_baseline_test_timings, H.read_baseline_head):
        assert reader(domain, checkout) is None  # no baseline is published for no tests


def test_history_readers_are_none_for_a_missing_store_and_create_nothing(case):
    domain = case.domain()
    checkout = case.checkout(domain)
    for reader in (H.read_baseline_test_timings, H.read_baseline_head, H.read_last_full_run_seconds):
        assert reader(domain, checkout) is None
    assert not _history_dir(domain, checkout).exists()
    _history_dir(domain, checkout).mkdir(parents=True, mode=0o700)
    (_history_dir(domain, checkout) / "history.sqlite3").write_bytes(b"")
    for reader in (H.read_baseline_test_timings, H.read_baseline_head, H.read_last_full_run_seconds):
        assert reader(domain, checkout) is None
    assert sorted(p.name for p in _history_dir(domain, checkout).iterdir()) == ["history.sqlite3"]


@pytest.mark.parametrize("garbage", [b"not a database at all" * 50, b"\x00" * 4096, b"SQLite format 3\x00" + b"\xff" * 300])
def test_history_readers_are_none_for_a_damaged_store_and_write_nothing(published, garbage):
    domain, checkout = published
    directory = _history_dir(domain, checkout)
    store = directory / "history.sqlite3"
    store.write_bytes(garbage)
    before = _tree(directory)
    for reader in (H.read_baseline_test_timings, H.read_baseline_head, H.read_last_full_run_seconds):
        assert reader(domain, checkout) is None
    assert _tree(directory) == before


def test_history_readers_are_none_for_a_truncated_store(published):
    domain, checkout = published
    store = _history_dir(domain, checkout) / "history.sqlite3"
    store.write_bytes(store.read_bytes()[:700])
    for reader in (H.read_baseline_test_timings, H.read_baseline_head, H.read_last_full_run_seconds):
        assert reader(domain, checkout) is None


def test_history_readers_are_none_for_a_store_over_its_size_cap(published, monkeypatch):
    domain, checkout = published
    monkeypatch.setattr(H, "HISTORY_MAX_BYTES", 10)
    for reader in (H.read_baseline_test_timings, H.read_baseline_head, H.read_last_full_run_seconds):
        assert reader(domain, checkout) is None


def test_history_readers_are_none_for_a_symlinked_store(published, tmp_path):
    domain, checkout = published
    store = _history_dir(domain, checkout) / "history.sqlite3"
    real = tmp_path / "elsewhere.sqlite3"
    real.write_bytes(store.read_bytes())
    store.unlink()
    store.symlink_to(real)
    for reader in (H.read_baseline_test_timings, H.read_baseline_head, H.read_last_full_run_seconds):
        assert reader(domain, checkout) is None


def test_history_readers_are_none_for_a_foreign_project_store(case):
    domain = case.domain()
    checkout = case.checkout(domain)
    _publish(case, domain, checkout, sequence=1, seconds=1.0, records=RECORDS)
    foreign = C.CheckoutIdentity(project_id="cd" * 16, checkout_id=checkout.checkout_id,
                                 root=checkout.root)
    for reader in (H.read_baseline_test_timings, H.read_baseline_head, H.read_last_full_run_seconds):
        assert reader(domain, foreign) is None


def test_history_readers_never_route_through_read_history_or_the_writable_opener(published, monkeypatch):
    domain, checkout = published

    def boom(*_a, **_k):
        raise AssertionError("must not call read_history or the writable opener")

    monkeypatch.setattr(H, "read_history", boom)
    monkeypatch.setattr(H, "_open_store", boom, raising=False)
    monkeypatch.setattr(H, "_history_payload", boom, raising=False)
    assert H.read_baseline_test_timings(domain, checkout) is not None
    assert H.read_baseline_head(domain, checkout) is not None
    assert H.read_last_full_run_seconds(domain, checkout) == 12.5


# -- selection dependency reader ---------------------------------------------

def _ctx(funcs=(), modules=(), data=(), opaque=False):
    return S.ContextDeps(functions=array("I", sorted(set(funcs))), modules=array("I", sorted(set(modules))),
                         data=array("I", sorted(set(data))), opaque=opaque)


def _node(nodeid, deps, fixtures=()):
    return S.RecordedNode(nodeid=nodeid, outcome="passed", deps=deps,
                          fixtures=array("I", sorted(set(fixtures))))


PATHS = ("data/in.json", "src/a.py", "src/b.py", "tests/test_a.py")  # sorted vocabulary
FUNCS = ((1, "f"), (1, "Cls.g"), (2, "h"))
FIXTURES = (("tests/conftest.py", "db", "session"),)


def _run(nodes, fixtures=None):
    return S.RunDependencies(
        vocabulary=S.DepVocabulary(paths=PATHS, functions=FUNCS, fixtures=FIXTURES),
        nodes=dict(nodes), fixtures=dict(fixtures or {}), ambient=_ctx(), complete=True,
        recording=True, python=(3, 12), inactive_reason=None, notes=())


def _record(domain, run, run_id=RUN_A, at=1.0, project=PROJ):
    store = S.open_store(domain, project, create=True)
    try:
        store.update(run, run_id=run_id, recorded_at=at, compatibility="compat-v1",
                     digests={p: "aa" * 32 for p in PATHS}, full=True)
    finally:
        store.close()


def _sel_dir(domain, project=PROJ) -> Path:
    return domain.root / "projects" / project


def test_dependencies_are_decoded_with_names_and_flags(domain_factory):
    domain = domain_factory()
    _record(domain, _run({
        "tests/test_a.py::test_one": _node("tests/test_a.py::test_one",
                                           _ctx(funcs=(0, 2), modules=(1,), data=(0,))),
        "tests/test_a.py::test_two": _node("tests/test_a.py::test_two", _ctx(modules=(3,), opaque=True)),
    }))
    deps = S.read_test_dependencies(domain, PROJ)
    one = deps["tests/test_a.py::test_one"]
    assert one == S.TestDependencies(
        nodeid="tests/test_a.py::test_one", test_file="tests/test_a.py",
        functions=frozenset({("src/a.py", "f"), ("src/b.py", "h")}),
        modules=frozenset({"src/a.py"}), data=frozenset({"data/in.json"}), opaque=False)
    assert deps["tests/test_a.py::test_two"].opaque is True
    assert deps["tests/test_a.py::test_two"].modules == frozenset({"tests/test_a.py"})


def test_the_newest_record_per_node_wins(domain_factory):
    domain = domain_factory()
    node = "tests/test_a.py::test_one"
    _record(domain, _run({node: _node(node, _ctx(funcs=(0,)))}), RUN_A, at=1.0)
    _record(domain, _run({node: _node(node, _ctx(funcs=(1,)))}), RUN_B, at=2.0)
    assert S.read_test_dependencies(domain, PROJ)[node].functions == frozenset({("src/a.py", "Cls.g")})


def test_a_fixture_context_is_joined_into_the_node_and_opaque_is_sticky(domain_factory):
    domain = domain_factory()
    joined, plain = "tests/test_a.py::test_joined", "tests/test_a.py::test_plain"
    _record(domain, _run(
        {joined: _node(joined, _ctx(funcs=(0,)), fixtures=(0,)), plain: _node(plain, _ctx(funcs=(0,)))},
        fixtures={0: _ctx(funcs=(2,), modules=(2,), opaque=True)}))
    deps = S.read_test_dependencies(domain, PROJ)
    assert deps[joined].functions == frozenset({("src/a.py", "f"), ("src/b.py", "h")})
    assert deps[joined].modules == frozenset({"src/b.py"})
    assert deps[joined].opaque is True
    assert deps[plain].functions == frozenset({("src/a.py", "f")}) and deps[plain].opaque is False


def test_the_dependency_reader_leaves_the_store_untouched(domain_factory):
    domain = domain_factory()
    node = "tests/test_a.py::test_one"
    _record(domain, _run({node: _node(node, _ctx(funcs=(0,)))}))
    before = _tree(_sel_dir(domain))
    assert S.read_test_dependencies(domain, PROJ) is not None
    assert _tree(_sel_dir(domain)) == before
    assert sorted(p.name for p in _sel_dir(domain).iterdir()) == ["selection.db"]


def test_the_dependency_reader_never_opens_through_the_writable_opener(domain_factory, monkeypatch):
    domain = domain_factory()
    node = "tests/test_a.py::test_one"
    _record(domain, _run({node: _node(node, _ctx(funcs=(0,)))}))

    def boom(*_a, **_k):
        raise AssertionError("writable opener used")

    monkeypatch.setattr(S, "open_store", boom)
    monkeypatch.setattr(S.storage, "open_database", boom)
    assert S.read_test_dependencies(domain, PROJ) is not None


def test_the_dependency_reader_is_none_for_a_missing_store_and_creates_nothing(domain_factory):
    domain = domain_factory()
    assert S.read_test_dependencies(domain, PROJ) is None
    assert not (domain.root / "projects").exists()
    (domain.root / "projects" / PROJ).mkdir(parents=True, mode=0o700)
    assert S.read_test_dependencies(domain, PROJ) is None
    assert list((domain.root / "projects" / PROJ).iterdir()) == []


@pytest.mark.parametrize("garbage", [b"not a database at all" * 50, b"\x00" * 4096,
                                     b"SQLite format 3\x00" + b"\xff" * 300])
def test_the_dependency_reader_is_none_for_a_damaged_store_and_writes_nothing(domain_factory, garbage):
    domain = domain_factory()
    node = "tests/test_a.py::test_one"
    _record(domain, _run({node: _node(node, _ctx(funcs=(0,)))}))
    db = _sel_dir(domain) / "selection.db"
    db.write_bytes(garbage)
    os.chmod(db, 0o600)
    before = _tree(_sel_dir(domain))
    assert S.read_test_dependencies(domain, PROJ) is None
    assert _tree(_sel_dir(domain)) == before


def test_the_dependency_reader_is_none_for_a_truncated_store(domain_factory):
    domain = domain_factory()
    node = "tests/test_a.py::test_one"
    _record(domain, _run({node: _node(node, _ctx(funcs=(0,)))}))
    db = _sel_dir(domain) / "selection.db"
    db.write_bytes(db.read_bytes()[:900])
    os.chmod(db, 0o600)
    assert S.read_test_dependencies(domain, PROJ) is None


def test_the_dependency_reader_is_none_for_a_store_with_an_unknown_schema(domain_factory):
    domain = domain_factory()
    node = "tests/test_a.py::test_one"
    _record(domain, _run({node: _node(node, _ctx(funcs=(0,)))}))
    db = _sel_dir(domain) / "selection.db"
    connection = sqlite3.connect(db)
    connection.execute("UPDATE kv SET value = '99' WHERE key = 'schema_version'")
    connection.commit()
    connection.close()
    assert S.read_test_dependencies(domain, PROJ) is None


def test_the_dependency_reader_is_none_for_an_oversized_store(domain_factory, monkeypatch):
    domain = domain_factory()
    node = "tests/test_a.py::test_one"
    _record(domain, _run({node: _node(node, _ctx(funcs=(0,)))}))
    monkeypatch.setattr(S, "SELECTION_STORE_MAX_BYTES", 10)
    assert S.read_test_dependencies(domain, PROJ) is None


def test_the_dependency_reader_is_none_for_a_symlinked_store(domain_factory, tmp_path):
    domain = domain_factory()
    node = "tests/test_a.py::test_one"
    _record(domain, _run({node: _node(node, _ctx(funcs=(0,)))}))
    db = _sel_dir(domain) / "selection.db"
    real = tmp_path / "elsewhere.db"
    real.write_bytes(db.read_bytes())
    db.unlink()
    db.symlink_to(real)
    assert S.read_test_dependencies(domain, PROJ) is None


@pytest.mark.parametrize("project", ["cd" * 16, "../evil", "", "AB" * 16, "ab" * 15, None])
def test_the_dependency_reader_is_none_for_a_foreign_or_malformed_project_id(domain_factory, project):
    domain = domain_factory()
    node = "tests/test_a.py::test_one"
    _record(domain, _run({node: _node(node, _ctx(funcs=(0,)))}))
    assert S.read_test_dependencies(domain, project) is None
