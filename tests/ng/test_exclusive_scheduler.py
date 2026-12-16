"""An exclusive lease tolerates session-leaving descendants while it runs.

persea-check starts every step with ``start_new_session=True``. Under an
``exclusive`` lease (the reserved ``ptest:exclusive`` resource) such a live
descendant outside the guard's process group is not an escape while the
command runs (RUNNING/CANCELLING, or UNCERTAIN in setup so a transient
doubt heals), provided this pass found it under a live, unchanged guard.
A dead guard, a step reparented out of the tree, every other lease, and
every state from DRAINING onward keep the escape rule exactly (N1, A4).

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
from contextlib import contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from ptest import contracts as C
from ptest import platform
import ptest.scheduler as scheduler
from ptest.scheduler import enqueue, poll, reconcile, register_guard
from support import PipeBarrier

_WATCHDOG_S = 30.0

# guard -> child (guard's group) -> grandchild (own session, blocks on release).
# In "detach" mode the child exits on a byte from the detach pipe without
# reaping, so the setsid grandchild is reparented out of the guard's tree;
# the guard reaps the child, signals ready again, then blocks on release.
_TREE = r"""
import os, subprocess, sys
role, mode = sys.argv[1], sys.argv[2]
release, ready, detach = (int(fd) for fd in sys.argv[3:6])
if role == "grandchild":
    os.write(ready, b"\0")
    os.read(release, 1)
    sys.exit(0)
following = {"guard": "child", "child": "grandchild"}[role]
proc = subprocess.Popen(
    [sys.executable, __file__, following, *sys.argv[2:]],
    pass_fds=(release, ready, detach), start_new_session=(following == "grandchild"))
if role == "child" and mode == "detach":
    os.read(detach, 1)
    os._exit(0)
code = proc.wait()
if role == "guard" and mode == "detach":
    os.write(ready, b"\0")
    os.read(release, 1)
sys.exit(code)
"""


@contextmanager
def _setsid_tree(tmp_path: Path, mode: str = "plain"):
    """Yield the live tree once its setsid grandchild is running.

    Yields a namespace: ``identity`` (the guard's ProcessIdentity), ``guard``
    (its Popen), ``ready`` and ``detach`` barriers, and ``grandchild``.
    """
    script = tmp_path / "tree.py"
    script.write_text(_TREE)
    release, ready, detach = PipeBarrier(), PipeBarrier(), PipeBarrier()
    fds = (release._read, ready._write, detach._read)
    guard = subprocess.Popen(
        [sys.executable, str(script), "guard", mode, *map(str, fds)],
        pass_fds=fds, start_new_session=True)
    # psutil.Process.kill() re-checks create_time before signalling, so a
    # descendant reaped and recycled meanwhile is never signalled.
    descendants: list[psutil.Process] = []
    try:
        assert ready.wait(_WATCHDOG_S), "setsid grandchild never started"
        descendants = psutil.Process(guard.pid).children(recursive=True)
        identity = platform.process_identity(guard.pid)
        assert identity is not None and identity.pgid == guard.pid
        others = [proc for proc in descendants
                  if platform.process_identity(proc.pid).pgid != identity.pgid]
        # One descendant stays in the guard's group, one left it via setsid.
        assert len(descendants) == 2 and len(others) == 1
        yield SimpleNamespace(identity=identity, guard=guard, ready=ready,
                              detach=detach, grandchild=others[0])
    finally:
        # Releasing the grandchild (and a detached guard) unwinds the tree:
        # each level reaps the next. The detach byte frees a detach-mode
        # child that a failing test left blocked before detaching.
        release.signal()
        release.signal()
        detach.signal()
        try:
            guard.wait(timeout=_WATCHDOG_S)
        except subprocess.TimeoutExpired:
            # guard is our unreaped child: its pid and group id cannot be reused.
            with suppress(ProcessLookupError):
                os.killpg(guard.pid, signal.SIGKILL)
            guard.wait()
        for proc in descendants:
            try:
                proc.kill()
            except psutil.NoSuchProcess:
                pass
        for barrier in (release, ready, detach):
            barrier.close()


def _request(case, domain, label: str, *, locks: tuple = (),
             exclusive: bool | None = None) -> C.AdmissionRequest:
    # An exclusive lease is what ``ptest exclusive`` asks for: the whole
    # machine and the reserved resource. Pass exclusive=False to model a
    # request that carries the resource alone.
    if exclusive is None:
        exclusive = C.EXCLUSIVE_RESOURCE in locks
    identity = platform.process_identity(os.getpid())
    assert identity is not None
    checkout = C.CheckoutIdentity(
        project_id=(label.encode().hex() + "0" * 32)[:32],
        checkout_id=(label.encode().hex() + "1" * 32)[:32],
        root=domain.root / label,
    )
    return C.AdmissionRequest(
        run_id=(label.encode().hex() + "a" * 32)[:32], checkout=checkout,
        owner=identity, slots=1, exclusive=exclusive, locks=locks,
        fixture=domain.fixture)


def _row(domain, run_id: str) -> tuple:
    with sqlite3.connect(domain.ledger) as conn:
        return conn.execute(
            "SELECT state, reason_code FROM jobs WHERE run_id=?", (run_id,)).fetchone()


def _registered(case, domain, guard: C.ProcessIdentity, locks: tuple, *,
                exclusive: bool | None = None):
    ticket = enqueue(domain, _request(case, domain, "lease", locks=locks,
                                      exclusive=exclusive))
    grant = poll(domain, ticket).grant
    assert grant is not None
    assert register_guard(domain, grant, guard)
    return ticket, grant


def _persisted_reconcile(case, domain, label: str) -> None:
    """Persist a reconcile pass the way a newly queued run does."""
    enqueue(domain, _request(case, domain, label))


def test_exclusive_lease_with_setsid_descendant_stays_running(case, tmp_path):
    domain = case.domain()
    with _setsid_tree(tmp_path) as tree:
        guard = tree.identity
        ticket, grant = _registered(case, domain, guard, (C.EXCLUSIVE_RESOURCE,))
        _persisted_reconcile(case, domain, "queued")
        assert _row(domain, grant.run_id) == ("RUNNING", None)
        assert poll(domain, ticket).state is C.LeaseState.RUNNING
        view = {item.run_id: item for item in reconcile(domain)}[grant.run_id]
        assert view.state is C.LeaseState.RUNNING
        assert view.reasons == ()


def test_ordinary_lease_with_setsid_descendant_is_uncertain(case, tmp_path):
    domain = case.domain()
    with _setsid_tree(tmp_path) as tree:
        guard = tree.identity
        _, grant = _registered(case, domain, guard, ("db",))
        _persisted_reconcile(case, domain, "queued")
        assert _row(domain, grant.run_id) == ("UNCERTAIN", "unsupported-detached-descendant")


def test_reserved_resource_without_exclusive_flag_is_uncertain(case, tmp_path):
    # AdmissionRequest does not refuse the ``ptest:`` prefix, so the
    # allowance also requires the row's exclusive flag (defence in depth).
    domain = case.domain()
    with _setsid_tree(tmp_path) as tree:
        guard = tree.identity
        _, grant = _registered(case, domain, guard, (C.EXCLUSIVE_RESOURCE,),
                               exclusive=False)
        _persisted_reconcile(case, domain, "queued")
        assert _row(domain, grant.run_id) == ("UNCERTAIN", "unsupported-detached-descendant")


def test_exclusive_lease_after_draining_keeps_escape_rule(case, tmp_path, monkeypatch):
    domain = case.domain()
    with _setsid_tree(tmp_path) as tree:
        guard = tree.identity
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
    with _setsid_tree(tmp_path) as tree:
        guard = tree.identity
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
    with _setsid_tree(tmp_path) as tree:
        guard = tree.identity
        _, grant = _registered(case, domain, guard, ("db",))
        _transient_doubt(domain, grant.run_id)
        _persisted_reconcile(case, domain, "queued")
        assert _row(domain, grant.run_id) == ("UNCERTAIN", "unsupported-detached-descendant")


def test_exclusive_lease_with_killed_guard_keeps_escape_rule(case, tmp_path):
    domain = case.domain()
    with _setsid_tree(tmp_path) as tree:
        _, grant = _registered(case, domain, tree.identity, (C.EXCLUSIVE_RESOURCE,))
        _persisted_reconcile(case, domain, "first")
        assert _row(domain, grant.run_id) == ("RUNNING", None)
        # Only the guard dies; its child keeps the group alive and the
        # recorded setsid step lives on.
        tree.guard.kill()
        tree.guard.wait()
        _persisted_reconcile(case, domain, "second")
        assert _row(domain, grant.run_id) == ("UNCERTAIN", "unsupported-detached-descendant")


def test_exclusive_lease_with_reparented_setsid_step_keeps_escape_rule(case, tmp_path):
    domain = case.domain()
    with _setsid_tree(tmp_path, mode="detach") as tree:
        _, grant = _registered(case, domain, tree.identity, (C.EXCLUSIVE_RESOURCE,))
        _persisted_reconcile(case, domain, "first")
        assert _row(domain, grant.run_id) == ("RUNNING", None)
        # Double fork: the child exits unreaped-for, the setsid step is
        # reparented out of the live guard's tree.
        tree.detach.signal()
        assert tree.ready.wait(_WATCHDOG_S), "guard never reaped the detaching child"
        under_guard = {proc.pid for proc in psutil.Process(tree.identity.pid).children(recursive=True)}
        assert tree.grandchild.is_running() and tree.grandchild.pid not in under_guard
        _persisted_reconcile(case, domain, "second")
        assert _row(domain, grant.run_id) == ("UNCERTAIN", "unsupported-detached-descendant")


@pytest.mark.parametrize("mode", ["plain", "detach"])
def test_setsid_tree_cleanup_after_early_failure_leaves_no_process(tmp_path, mode):
    procs: list[psutil.Process] = []
    with pytest.raises(AssertionError, match="early failure"):
        with _setsid_tree(tmp_path, mode=mode) as tree:
            guard = psutil.Process(tree.guard.pid)
            procs = [guard, *guard.children(recursive=True)]
            assert len(procs) == 3
            raise AssertionError("early failure")
    # Orphans are reaped by init or a subreaper, so wait (bounded) for them.
    _, alive = psutil.wait_procs(procs, timeout=_WATCHDOG_S)
    for proc in alive:
        with suppress(psutil.NoSuchProcess):
            assert proc.status() == psutil.STATUS_ZOMBIE, proc
