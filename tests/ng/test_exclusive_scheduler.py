"""An exclusive lease tolerates session-leaving descendants while it runs.

persea-check starts every step with ``start_new_session=True``. Under an
``exclusive`` lease (the reserved ``ptest:exclusive`` resource) such a live
descendant outside the guard's process group is not an escape while the
lease is RUNNING/CANCELLING. Every other lease, and every state from
DRAINING onward, keeps the escape rule exactly (N1, A4).

These tests use real processes: a session-leader guard, its child in the
guard's group, and a grandchild the child starts in a new session. All of
them are synchronized on pipes and released and reaped in ``finally``.
"""
from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import psutil
import pytest

from ptest import contracts as C
from ptest import platform
import ptest.scheduler as scheduler
from ptest.scheduler import enqueue, poll, reconcile, register_guard
from support import PipeBarrier

_WATCHDOG_S = 30.0

# guard -> child (guard's group) -> grandchild (own session, blocks on release)
_TREE = r'''
import os, subprocess, sys
role, release, ready = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
if role == "grandchild":
    os.write(ready, b"\0")
    os.read(release, 1)
    sys.exit(0)
following = {"guard": "child", "child": "grandchild"}[role]
proc = subprocess.Popen(
    [sys.executable, __file__, following, str(release), str(ready)],
    pass_fds=(release, ready), start_new_session=(following == "grandchild"))
sys.exit(proc.wait())
'''


@contextmanager
def _setsid_tree(tmp_path: Path):
    """Yield the live guard identity once its setsid grandchild is running."""
    script = tmp_path / "tree.py"
    script.write_text(_TREE)
    release, ready = PipeBarrier(), PipeBarrier()
    guard = subprocess.Popen(
        [sys.executable, str(script), "guard", str(release._read), str(ready._write)],
        pass_fds=(release._read, ready._write), start_new_session=True)
    descendants: list[int] = []
    try:
        assert ready.wait(_WATCHDOG_S), "setsid grandchild never started"
        descendants = [p.pid for p in psutil.Process(guard.pid).children(recursive=True)]
        identity = platform.process_identity(guard.pid)
        assert identity is not None and identity.pgid == guard.pid
        groups = [platform.process_identity(pid).pgid for pid in descendants]
        # One descendant stays in the guard's group, one left it via setsid.
        assert sorted(pgid == identity.pgid for pgid in groups) == [False, True]
        yield identity
    finally:
        # Releasing the grandchild unwinds the tree: each level reaps the next.
        release.signal()
        try:
            guard.wait(timeout=_WATCHDOG_S)
        except subprocess.TimeoutExpired:
            with _ignore_gone():
                os.killpg(guard.pid, signal.SIGKILL)
            guard.wait()
        for pid in descendants:
            with _ignore_gone():
                os.kill(pid, signal.SIGKILL)
        release.close()
        ready.close()


@contextmanager
def _ignore_gone():
    try:
        yield
    except ProcessLookupError:
        pass


def _request(case, domain, label: str, *, locks: tuple = ()) -> C.AdmissionRequest:
    identity = platform.process_identity(os.getpid())
    assert identity is not None
    checkout = C.CheckoutIdentity(
        project_id=(label.encode().hex() + "0" * 32)[:32],
        checkout_id=(label.encode().hex() + "1" * 32)[:32],
        root=domain.root / label,
    )
    return C.AdmissionRequest(
        run_id=(label.encode().hex() + "a" * 32)[:32], checkout=checkout,
        owner=identity, slots=1, exclusive=False, locks=locks, fixture=domain.fixture)


def _row(domain, run_id: str) -> tuple:
    with sqlite3.connect(domain.ledger) as conn:
        return conn.execute(
            "SELECT state, reason_code FROM jobs WHERE run_id=?", (run_id,)).fetchone()


def _registered(case, domain, guard: C.ProcessIdentity, locks: tuple):
    ticket = enqueue(domain, _request(case, domain, "lease", locks=locks))
    grant = poll(domain, ticket).grant
    assert grant is not None
    assert register_guard(domain, grant, guard)
    return ticket, grant


def _persisted_reconcile(case, domain, label: str) -> None:
    """Persist a reconcile pass the way a newly queued run does."""
    enqueue(domain, _request(case, domain, label))


def test_exclusive_lease_with_setsid_descendant_stays_running(case, tmp_path):
    domain = case.domain()
    with _setsid_tree(tmp_path) as guard:
        ticket, grant = _registered(case, domain, guard, (C.EXCLUSIVE_RESOURCE,))
        _persisted_reconcile(case, domain, "queued")
        assert _row(domain, grant.run_id) == ("RUNNING", None)
        assert poll(domain, ticket).state is C.LeaseState.RUNNING
        view = {item.run_id: item for item in reconcile(domain)}[grant.run_id]
        assert view.state is C.LeaseState.RUNNING
        assert view.reasons == ()


def test_ordinary_lease_with_setsid_descendant_is_uncertain(case, tmp_path):
    domain = case.domain()
    with _setsid_tree(tmp_path) as guard:
        _, grant = _registered(case, domain, guard, ("db",))
        _persisted_reconcile(case, domain, "queued")
        assert _row(domain, grant.run_id) == ("UNCERTAIN", "unsupported-detached-descendant")


def test_exclusive_lease_after_draining_keeps_escape_rule(case, tmp_path, monkeypatch):
    domain = case.domain()
    with _setsid_tree(tmp_path) as guard:
        _, grant = _registered(case, domain, guard, (C.EXCLUSIVE_RESOURCE,))
        _persisted_reconcile(case, domain, "first")
        with monkeypatch.context() as as_guard:
            # mark_draining authenticates its caller as the registered guard.
            as_guard.setattr(os, "getpid", lambda: guard.pid)
            assert scheduler.mark_draining(domain, grant, guard) is True
        assert _row(domain, grant.run_id) == ("DRAINING", None)
        _persisted_reconcile(case, domain, "second")
        assert _row(domain, grant.run_id) == ("UNCERTAIN", "unsupported-detached-descendant")


def test_user_lock_with_ptest_prefix_refused():
    with pytest.raises(ValueError, match="reserved"):
        C.ResourceConfig(locks=("ptest:exclusive",))
    with pytest.raises(ValueError, match="reserved"):
        C.ResourceConfig(locks=("db", "ptest:other"))
    assert C.ResourceConfig(locks=("db",)).locks == ("db",)


def test_admission_request_accepts_reserved_resource(case):
    domain = case.domain()
    request = _request(case, domain, "exclusive", locks=(C.EXCLUSIVE_RESOURCE,))
    assert request.locks == ("ptest:exclusive",)


def _transient_doubt(domain, run_id: str) -> None:
    """Record what one persisted transient pass leaves: healable doubt in setup."""
    with sqlite3.connect(domain.ledger) as conn:
        conn.execute(
            "UPDATE jobs SET state='UNCERTAIN', reason_code='ownership-uncertain',"
            " reason_message='descendant observation was incomplete'"
            " WHERE run_id=? AND state='RUNNING' AND phase='setup'", (run_id,))
    assert _row(domain, run_id) == ("UNCERTAIN", "ownership-uncertain")


def test_exclusive_lease_heals_after_transient_doubt_with_live_setsid_step(
        case, tmp_path, monkeypatch):
    domain = case.domain()
    with _setsid_tree(tmp_path) as guard:
        _, grant = _registered(case, domain, guard, (C.EXCLUSIVE_RESOURCE,))
        _transient_doubt(domain, grant.run_id)
        _persisted_reconcile(case, domain, "queued")
        assert _row(domain, grant.run_id) == ("RUNNING", None)
        with monkeypatch.context() as as_guard:
            as_guard.setattr(os, "getpid", lambda: guard.pid)
            assert scheduler.mark_draining(domain, grant, guard) is True
        assert _row(domain, grant.run_id) == ("DRAINING", None)


def test_ordinary_lease_after_transient_doubt_with_setsid_step_is_uncertain(
        case, tmp_path):
    domain = case.domain()
    with _setsid_tree(tmp_path) as guard:
        _, grant = _registered(case, domain, guard, ("db",))
        _transient_doubt(domain, grant.run_id)
        _persisted_reconcile(case, domain, "queued")
        assert _row(domain, grant.run_id) == ("UNCERTAIN", "unsupported-detached-descendant")
