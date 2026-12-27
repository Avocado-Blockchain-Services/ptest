"""An empty, non-private selection store is a leftover, not a store (0.12.4).

Bug report (persea smoke, 2026-12-27): a zero-byte ``selection.db`` with
mode 0644, made by another program on 2026-10-22 (15 more alike on the
same machine), failed ``open_store`` with ``unsafe-path``. Every later run
fell back to the static rule and recorded nothing, so the project never
recovered: in a 17,000-test project each bare ``ptest`` ran the full suite
for two months.

Oracle: a zero-byte file holds no dependency records, so treating it as
absent loses nothing (the 0.6.5 history-store rule, ``history._empty_leftover``);
the report's own control shows the same empty file at mode 0600 recovers in
one run. A writer therefore makes the leftover private in place (never an
unlink: stores are shared across worktrees and take no lock here, so an
identity-checked unlink could hit a reused inode). Every file that is not
such a leftover keeps the fail-closed checks and is left exactly as it was:
a link, a hard-linked, foreign-owned or non-regular file, or one with
content.
"""
from __future__ import annotations

import os
import stat
import multiprocessing
from pathlib import Path

import pytest

from ptest import contracts as C
from ptest import selection_store as S

PROJ = "ab" * 16


def _db(domain) -> Path:
    return domain.root / "projects" / PROJ / "selection.db"


def _leftover(domain, data: bytes = b"", mode: int = 0o644) -> Path:
    """The project dir as ptest makes it, holding a foreign-made file."""
    S.open_store(domain, PROJ, create=True).close()
    db = _db(domain)
    db.unlink()
    db.write_bytes(data)
    os.chmod(db, mode)
    return db


def test_a_writer_replaces_an_empty_leftover_with_a_private_store(
        domain_factory):
    domain = domain_factory()
    db = _leftover(domain)

    store = S.open_store(domain, PROJ, create=True)
    try:
        assert store.snapshot().runs == {}
    finally:
        store.close()
    stamp = os.lstat(db)
    assert stat.S_IMODE(stamp.st_mode) == 0o600
    assert stamp.st_size > 0
    # The healed store passes the normal reader checks.
    S.open_store(domain, PROJ, create=False).close()


def test_a_reader_treats_an_empty_leftover_as_absent_and_leaves_it(
        domain_factory):
    domain = domain_factory()
    db = _leftover(domain)
    before = os.lstat(db)

    with pytest.raises(C.Problem) as exc:
        S.open_store(domain, PROJ, create=False)

    assert exc.value.code == "state-unavailable"
    assert exc.value.message == "selection store does not exist"
    after = os.lstat(db)
    assert (after.st_ino, after.st_size, stat.S_IMODE(after.st_mode)) == (
        before.st_ino, 0, 0o644)


def _symlink_to_empty(domain, tmp_path):
    db = _leftover(domain)
    target = tmp_path / "elsewhere.db"
    os.rename(db, target)
    os.symlink(target, db)
    return target


def _hard_linked(domain, tmp_path):
    db = _leftover(domain)
    other = tmp_path / "other-name.db"
    os.link(db, other)
    return other


def _with_content(domain, tmp_path):
    return _leftover(domain, data=b"not a database")


def _private_hard_linked(domain, tmp_path):
    db = _leftover(domain, mode=0o600)
    other = tmp_path / "other-name.db"
    os.link(db, other)
    return other


def _fifo(domain, tmp_path):
    db = _leftover(domain)
    db.unlink()
    os.mkfifo(db, 0o644)
    return db


@pytest.mark.parametrize("make", [
    _symlink_to_empty, _hard_linked, _with_content, _private_hard_linked,
    _fifo,
], ids=["symlink", "hard-link", "content", "private-hard-link", "fifo"])
def test_a_file_that_is_not_a_leftover_is_refused_and_kept(
        domain_factory, tmp_path, make):
    domain = domain_factory()
    kept = make(domain, tmp_path)
    before = os.lstat(kept)

    with pytest.raises(C.Problem) as exc:
        S.open_store(domain, PROJ, create=True)

    assert exc.value.code == "unsafe-path"
    after = os.lstat(kept)
    assert (after.st_dev, after.st_ino, after.st_size, after.st_mode) == (
        before.st_dev, before.st_ino, before.st_size, before.st_mode)
    assert os.path.lexists(_db(domain))


def test_a_foreign_owned_leftover_is_refused_and_kept(domain_factory,
                                                      monkeypatch):
    domain = domain_factory()
    db = _leftover(domain)
    before = os.lstat(db)
    real = os.getuid()
    # The project dir check reads getuid first; only the file is foreign.
    real_lstat = os.lstat

    def foreign_lstat(path, *args, **kwargs):
        result = real_lstat(path, *args, **kwargs)
        if os.fspath(path) == os.fspath(db):
            fields = list(result)
            fields[stat.ST_UID] = real + 1
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(os, "lstat", foreign_lstat)

    with pytest.raises(C.Problem) as exc:
        S.open_store(domain, PROJ, create=True)

    assert exc.value.code == "unsafe-path"
    after = real_lstat(db)
    assert (after.st_ino, after.st_mode) == (before.st_ino, before.st_mode)


def test_a_leftover_that_gains_content_before_the_heal_is_kept(
        domain_factory):
    """State: the file checked is not the file healed (it changed since)."""
    domain = domain_factory()
    db = _leftover(domain)
    db.write_bytes(b"written meanwhile")

    assert S._heal_leftover(db) is False

    assert db.read_bytes() == b"written meanwhile"
    assert stat.S_IMODE(os.lstat(db).st_mode) == 0o644


def test_a_leftover_swapped_for_a_link_before_the_heal_is_kept(
        domain_factory, tmp_path):
    domain = domain_factory()
    db = _leftover(domain)
    target = tmp_path / "victim.db"
    target.write_bytes(b"")
    os.chmod(target, 0o644)
    db.unlink()
    os.symlink(target, db)

    assert S._heal_leftover(db) is False

    assert os.path.islink(db)
    assert stat.S_IMODE(os.lstat(target).st_mode) == 0o644


def _open_in_child(domain, barrier, results):
    barrier.wait(timeout=30)
    try:
        S.open_store(domain, PROJ, create=True).close()
    except Exception as exc:  # reported through results
        results.put(f"{type(exc).__name__}: {exc}")
    else:
        results.put("ok")


def test_two_processes_healing_one_leftover_both_open_the_store(
        domain_factory):
    domain = domain_factory()
    _leftover(domain)
    ctx = multiprocessing.get_context("fork")
    barrier = ctx.Barrier(2)
    results = ctx.Queue()
    children = [ctx.Process(target=_open_in_child,
                            args=(domain, barrier, results))
                for _ in range(2)]
    for child in children:
        child.start()
    try:
        outcomes = sorted(results.get(timeout=60) for _ in children)
    finally:
        for child in children:
            child.join(timeout=30)
            if child.is_alive():  # pragma: no cover - owner cleanup
                child.kill()

    assert outcomes == ["ok", "ok"]
    db = _db(domain)
    assert stat.S_IMODE(os.lstat(db).st_mode) == 0o600
    store = S.open_store(domain, PROJ, create=False)
    try:
        assert store.snapshot().runs == {}
    finally:
        store.close()
