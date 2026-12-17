"""ptest exclusive: admit the whole machine, run through the guard, finalize.

Every test drives the real scheduler and the real guard in a fixture domain.
``run_exclusive`` installs signal handlers, so it always runs on the main
thread; a test that must look inside a live run synchronizes with the
command through FIFOs (the guard closes inherited descriptors, so a
``PipeBarrier`` cannot reach the command) from one helper thread that a
stop pipe always ends.
"""
from __future__ import annotations

import os
import secrets
import select
import signal
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import support
from ptest import contracts as C
from ptest import exclusive, operations, platform, scheduler

# A bound for events that do happen (a command start, a thread unwinding),
# never a deadline a passing test waits out.
_EVENT_S = 60.0
_TERMINAL = {C.LeaseState.RELEASED, C.LeaseState.CANCELLED}


def _repo(domain: C.DomainPaths, name: str = "repo") -> Path:
    # A fixture domain admits only checkouts inside its own root.
    return support.init_git_repo(Path(domain.root) / name,
                                 files={"README.md": "exclusive\n"})


def _run(domain, argv, cwd, *, timeout_s=None, quiet=True, verbose=False):
    return exclusive.run_exclusive(
        domain, tuple(argv), cwd, queue_timeout_s=60, timeout_s=timeout_s,
        quiet=quiet, verbose=verbose)


def _live(domain):
    return [lease for lease in scheduler.reconcile(domain)
            if lease.state not in _TERMINAL]


def _deliverable(signum):
    """Make SIGHUP deliverable when a detached launcher left it ignored.

    ``run_exclusive`` keeps an ignored SIGHUP ignored by design (nohup),
    so a test that delivers SIGHUP must restore the default first.
    Returns the ambient disposition so the test can put it back.
    """
    ambient = signal.getsignal(signum)
    if signum == signal.SIGHUP and ambient == signal.SIG_IGN:
        signal.signal(signum, signal.SIG_DFL)
    return ambient


@pytest.mark.parametrize("code", [0, 1, 2, 70, 255])
def test_exit_code_passthrough(case, code):
    domain = case.domain(slots=2)
    repo = _repo(domain)
    assert _run(domain, ("sh", "-c", f"exit {code}"), repo) == code
    assert _live(domain) == []


def test_killed_command_maps_to_128_plus_signal(case):
    domain = case.domain(slots=2)
    repo = _repo(domain)
    assert _run(domain, ("sh", "-c", "kill -TERM $$"), repo) == 128 + 15
    assert _live(domain) == []


def _observed_run(domain, repo, tmp_path, on_ready, *, timeout_s=None):
    """Run a command that reports ready, then blocks until released.

    ``run_exclusive`` stays on the main thread. A helper thread waits for
    the command's ``ready``, calls ``on_ready()`` and, when that returns
    True, releases the command. Returns (exit code, what on_ready returned).

    No open and no wait here can block forever: the test holds ``ready``
    open read-only non-blocking and ``release`` read-write, so neither side
    of either FIFO waits for a peer; the helper waits on ``ready`` or a stop
    pipe that ``finally`` always writes.
    """
    ready = tmp_path / "ready.fifo"
    release = tmp_path / "release.fifo"
    os.mkfifo(ready)
    os.mkfifo(release)
    fds: list[int] = []
    ready_fd = os.open(ready, os.O_RDONLY | os.O_NONBLOCK)
    fds.append(ready_fd)
    release_fd = os.open(release, os.O_RDWR)
    fds.append(release_fd)
    stop_read, stop_write = os.pipe()
    fds += [stop_read, stop_write]
    seen: list = []

    def observe() -> None:
        woken, _, _ = select.select([ready_fd, stop_read], [], [])
        if ready_fd not in woken or not os.read(ready_fd, 64):
            return  # stopped, or the command closed ready without a word
        let_go = True
        try:
            outcome = on_ready()
            let_go = outcome is True
            seen.append(outcome)
        except BaseException as exc:  # reported by the main thread
            seen.append(exc)
        finally:
            if let_go:
                os.write(release_fd, b"go\n")

    observer = threading.Thread(target=observe, daemon=True)
    try:
        observer.start()
        code = _run(domain, ("sh", "-c",
                             'printf ready > "$1"; read line < "$2"',
                             "sh", str(ready), str(release)), repo,
                    timeout_s=timeout_s)
    finally:
        os.write(stop_write, b"x")
        observer.join(_EVENT_S)
        for fd in fds:
            os.close(fd)
    assert not observer.is_alive()
    assert len(seen) == 1, seen
    assert not isinstance(seen[0], BaseException), seen[0]
    return code, seen[0]


def test_grants_whole_machine_and_frees_it(case, tmp_path):
    domain = case.domain(slots=2)
    repo = _repo(domain)
    during: list = []

    def look() -> bool:
        during.extend(scheduler.reconcile(domain))
        return True

    code, _ = _observed_run(domain, repo, tmp_path, look)
    assert code == 0
    running = [lease for lease in during if lease.state not in _TERMINAL]
    assert len(running) == 1, during
    assert running[0].slots == 2
    assert running[0].state is C.LeaseState.RUNNING
    assert _live(domain) == []


def test_hangup_while_running_stops_the_command(case, tmp_path):
    # The guard's cancel frame carries only SIGINT/SIGTERM: a SIGHUP to
    # ptest reaches the command's group as SIGTERM, never as a crash.
    domain = case.domain(slots=2)
    repo = _repo(domain)
    ambient = _deliverable(signal.SIGHUP)
    previous = signal.getsignal(signal.SIGHUP)

    def hang_up() -> bool:
        os.kill(os.getpid(), signal.SIGHUP)
        return False  # the command is never released: the signal ends it

    # A bounded deadline: if SIGHUP stopped reaching the command, the run
    # ends at it (70) instead of blocking for the 86400 s guard maximum.
    try:
        code, _ = _observed_run(domain, repo, tmp_path, hang_up, timeout_s=30)
        assert code == 128 + signal.SIGTERM
        assert signal.getsignal(signal.SIGHUP) == previous
    finally:
        signal.signal(signal.SIGHUP, ambient)
    assert _live(domain) == []


def test_hangup_ignored_under_nohup_keeps_running(case, tmp_path):
    # nohup leaves SIGHUP ignored: ptest keeps that disposition, so a
    # hangup neither cancels the run nor reaches the command.
    domain = case.domain(slots=2)
    repo = _repo(domain)
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        def hang_up() -> bool:
            assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
            os.kill(os.getpid(), signal.SIGHUP)
            return True  # released: the command ends on its own

        code, _ = _observed_run(domain, repo, tmp_path, hang_up, timeout_s=30)
        assert code == 0
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, previous)
    assert _live(domain) == []


def _tree(root: Path, *, skip: Path | None = None) -> dict[str, bytes | None]:
    found: dict[str, bytes | None] = {}
    for path in sorted(root.rglob("*")):
        if skip is not None and (path == skip or skip in path.parents):
            continue
        if path.is_symlink() or not path.is_file():
            found[str(path.relative_to(root))] = None
        else:
            found[str(path.relative_to(root))] = path.read_bytes()
    return found


def test_writes_no_records(case):
    domain = case.domain(slots=2)
    repo = _repo(domain)
    root = Path(domain.root)
    # Bring the coordinator into existence first, so "before" already holds
    # the ledger every admission writes.
    assert _run(domain, ("true",), repo) == 0
    state_before = _tree(root, skip=repo)
    repo_before = _tree(repo, skip=repo / ".git")

    assert _run(domain, ("sh", "-c", "echo out; echo err >&2"), repo) == 0

    state_after = _tree(root, skip=repo)
    repo_after = _tree(repo, skip=repo / ".git")
    assert repo_after == repo_before
    assert support.git(repo, "status", "--porcelain") == ""
    changed = {name for name in set(state_before) | set(state_after)
               if state_before.get(name, b"<absent>")
               != state_after.get(name, b"<absent>")}
    # Only the coordinator ledger and the per-run lease files may change.
    bookkeeping = {name for name in changed
                   if name.startswith("coordinator.sqlite3")
                   or name.split(os.sep)[0] == "leases"}
    assert changed == bookkeeping, sorted(changed - bookkeeping)
    for name in state_after:
        lowered = name.lower()
        for record in ("history", "verified", "last-green", "last_green",
                       "selection", "baseline", "report", "next"):
            assert record not in lowered, name


@pytest.mark.parametrize("toml", [None, "this is [not toml\n"])
def test_works_without_ptest_toml(case, toml):
    domain = case.domain(slots=2)
    repo = _repo(domain)
    if toml is not None:
        # Never read, so never validated: a broken file changes nothing.
        (repo / ".ptest.toml").write_text(toml, encoding="utf-8")
    else:
        assert not (repo / ".ptest.toml").exists()
    assert _run(domain, ("true",), repo) == 0


def test_outside_git_checkout_is_invalid(case):
    domain = case.domain(slots=2)
    plain = Path(domain.root) / "plain"
    plain.mkdir()
    with pytest.raises(C.Problem) as raised:
        _run(domain, ("true",), plain)
    assert raised.value.code == "invalid-config"
    # Refused before anything was queued.
    if Path(domain.ledger).exists():
        assert scheduler.reconcile(domain) == ()


def test_timeout_lowers_deadline(case, tmp_path, capsys):
    domain = case.domain(slots=2)
    repo = _repo(domain)
    never = tmp_path / "never.fifo"
    os.mkfifo(never)
    # The one deadline wait in this file: the command blocks on a FIFO
    # nobody writes, and the 1 s execution deadline must end it.
    code = _run(domain, ("sh", "-c", 'read line < "$1"', "sh", str(never)),
                repo, timeout_s=1)
    assert code == 70
    err = capsys.readouterr().err
    assert "ptest: execution-timeout: " in err
    assert _live(domain) == []


def _hold_machine(domain, repo):
    """Occupy every slot with a granted, never-launched lease."""
    owner = platform.process_identity(os.getpid())
    assert owner is not None
    checkout = C.CheckoutIdentity(project_id="ab" * 16,
                                  checkout_id="cd" * 16, root=repo)
    ticket = scheduler.enqueue(domain, C.AdmissionRequest(
        run_id=secrets.token_hex(16), checkout=checkout, owner=owner,
        slots=2, exclusive=True, deadline=time.monotonic() + 300,
        fixture=True))
    assert scheduler.poll(domain, ticket).state is C.LeaseState.GRANTED
    return lambda: scheduler.cancel_pending(domain, ticket, owner)


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM,
                                    signal.SIGHUP])
def test_queued_signal_cancels_and_returns_128_plus_signum(
        case, monkeypatch, signum):
    domain = case.domain(slots=2)
    repo = _repo(domain)
    release = _hold_machine(domain, repo)
    real_poll = operations._poll_with_retry
    sent = []

    def poll_then_signal(domain_, ticket, admission):
        state = real_poll(domain_, ticket, admission)
        if state.state is C.LeaseState.QUEUED and not sent:
            sent.append(ticket.run_id)
            # Delivered to the main thread before the loop's next check.
            os.kill(os.getpid(), signum)
        return state

    monkeypatch.setattr(operations, "_poll_with_retry", poll_then_signal)
    ambient = _deliverable(signum)
    previous = signal.getsignal(signum)
    try:
        code = _run(domain, ("sh", "-c", "exit 0"), repo)
        assert signal.getsignal(signum) == previous
    finally:
        released = release()
        signal.signal(signum, ambient)
    assert released
    assert sent, "the exclusive request was never queued"
    assert code == 128 + int(signum)
    rows = {lease.run_id: lease for lease in scheduler.reconcile(domain)}
    assert rows[sent[0]].state is C.LeaseState.CANCELLED
    assert _live(domain) == []


@pytest.mark.parametrize("unconfirmed", ["raises", "returns-false"])
@pytest.mark.parametrize("signum", [None, signal.SIGTERM])
def test_unconfirmed_cancel_after_launch_failure_says_so(
        case, monkeypatch, capsys, signum, unconfirmed):
    # The guard never launched and the grant could not be revoked: ptest
    # failed, so it prints its one line and its code even when a signal is
    # pending, never a silent 128 + signum. A cancel_pending that returns
    # False revoked nothing, exactly like one that raises.
    domain = case.domain(slots=2)
    repo = _repo(domain)
    real_cancel = scheduler.cancel_pending
    pending: list = []

    def launch_fails(*_args, **_kwargs):
        if signum is not None:
            os.kill(os.getpid(), signum)
        raise C.Problem(code="state-unavailable", message="launch failed",
                        phase="execution")

    def cancel_unconfirmed(domain_, ticket, owner):
        pending.append((ticket, owner))
        if unconfirmed == "returns-false":
            return False
        raise C.Problem(code="coordinator-unavailable",
                        message="ledger unavailable", phase="execution")

    monkeypatch.setattr(operations, "_run_guard", launch_fails)
    monkeypatch.setattr(scheduler, "cancel_pending", cancel_unconfirmed)
    try:
        code = _run(domain, ("true",), repo)
    finally:
        for ticket, owner in pending:
            real_cancel(domain, ticket, owner)
    assert len(pending) == 1
    assert code == 70
    lines = [line for line in capsys.readouterr().err.splitlines()
             if line.startswith("ptest: ")]
    assert lines == [
        "ptest: ownership-uncertain: pending grant remains unconfirmed"]
    assert _live(domain) == []


def _unregistered_cancel_frames() -> SimpleNamespace:
    """The frames of a guard that took the cancel before it registered:
    no registration, no attempt-ready, no phase, no facts, EOF."""
    return SimpleNamespace(
        registered=False, ready=None, decision_sent=False, phase=False,
        facts=None, cancel_sent=True, invalid=None, draining=False, eof=True)


def _stub_guard(monkeypatch, signum, raw_guard):
    """Replace the guard launch: the caller's signal arrives, the guard
    reports ``raw_guard`` with unregistered-cancel frames, nothing runs."""
    def guard(_domain, _grant, _prepared, _signals, _decide, *_rest):
        os.kill(os.getpid(), signum)
        return raw_guard, _unregistered_cancel_frames(), 0.0

    monkeypatch.setattr(operations, "_run_guard", guard)


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM,
                                    signal.SIGHUP])
def test_unregistered_cancel_is_the_callers_signal(
        case, monkeypatch, capsys, signum):
    # The guard's own pre-registration cancel exit (128 + the signal it was
    # sent; SIGHUP travels as SIGTERM) and a confirmed revoke: 128 + signum.
    domain = case.domain(slots=2)
    repo = _repo(domain)
    sent = signal.SIGTERM if signum == signal.SIGHUP else signum
    ambient = _deliverable(signum)
    try:
        _stub_guard(monkeypatch, signum, 128 + int(sent))
        assert _run(domain, ("true",), repo) == 128 + int(signum)
        assert [line for line in capsys.readouterr().err.splitlines()
                if line.startswith("ptest: ")] == []
    finally:
        signal.signal(signum, ambient)
    assert _live(domain) == []


def test_unregistered_cancel_with_unconfirmed_revoke_fails(
        case, monkeypatch, capsys):
    # cancel_pending returning False revoked nothing (the guard may have
    # registered in the ledger before it died): ptest's failure, not a
    # clean signal.
    domain = case.domain(slots=2)
    repo = _repo(domain)
    real_cancel = scheduler.cancel_pending
    pending: list = []

    def cancel_refused(domain_, ticket, owner):
        pending.append((ticket, owner))
        return False

    _stub_guard(monkeypatch, signal.SIGTERM, 128 + signal.SIGTERM)
    monkeypatch.setattr(scheduler, "cancel_pending", cancel_refused)
    try:
        code = _run(domain, ("true",), repo)
    finally:
        for ticket, owner in pending:
            real_cancel(domain, ticket, owner)
    assert len(pending) == 1
    assert code == 70
    lines = [line for line in capsys.readouterr().err.splitlines()
             if line.startswith("ptest: ")]
    assert lines == [
        "ptest: ownership-uncertain: pending grant remains unconfirmed"]
    assert _live(domain) == []


@pytest.mark.parametrize("raw_guard", [70, 75, 0, 128 + signal.SIGKILL])
def test_unregistered_guard_crash_is_not_a_clean_signal(
        case, monkeypatch, capsys, raw_guard):
    # A pending signal and a confirmed revoke, but the guard ended some
    # other way than its own cancel exit (protocol 70, registration 75,
    # killed): the handoff failure stays ptest's, with its one line.
    domain = case.domain(slots=2)
    repo = _repo(domain)
    _stub_guard(monkeypatch, signal.SIGTERM, raw_guard)
    assert _run(domain, ("true",), repo) == 70
    lines = [line for line in capsys.readouterr().err.splitlines()
             if line.startswith("ptest: ")]
    assert lines == ["ptest: protocol-mismatch: guard handoff was incomplete"]
    assert _live(domain) == []
