"""ptest exclusive: admit the whole machine, run through the guard, finalize.

Every test drives the real scheduler and the real guard in a fixture domain.
``run_exclusive`` installs signal handlers, so it always runs on the main
thread; a test that must look inside a live run synchronizes with the
command through FIFOs (the guard closes inherited descriptors, so a
``PipeBarrier`` cannot reach the command) from one helper thread.
"""
from __future__ import annotations

import os
import secrets
import signal
import threading
import time
from pathlib import Path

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


def _observed_run(domain, repo, tmp_path, on_ready):
    """Run a command that reports ready, then blocks until released.

    ``run_exclusive`` stays on the main thread. A helper thread waits for
    the command's ``ready``, calls ``on_ready()`` and, when that returns
    True, releases the command. Returns (exit code, what on_ready returned
    or raised).
    """
    ready = tmp_path / "ready.fifo"
    release = tmp_path / "release.fifo"
    os.mkfifo(ready)
    os.mkfifo(release)
    seen: list = []

    def observe() -> None:
        # Blocks until the command opens its end; EOF without data means the
        # test unblocked us after the run ended without ever starting.
        with open(ready, "rb") as stream:
            started = stream.read()
        if not started:
            return
        let_go = True
        try:
            outcome = on_ready()
            let_go = outcome is True
            seen.append(outcome)
        except BaseException as exc:  # reported by the main thread
            seen.append(exc)
        finally:
            if let_go:
                with open(release, "wb") as stream:
                    stream.write(b"go\n")

    observer = threading.Thread(target=observe, daemon=True)
    observer.start()
    try:
        code = _run(domain, ("sh", "-c",
                             'printf ready > "$1"; read line < "$2"',
                             "sh", str(ready), str(release)), repo)
    finally:
        # The run is over. An observer still blocked on a FIFO the command
        # never opened gets the missing peer: an EOF on ``ready``, or a
        # reader for its ``release`` write. Held until the observer ends.
        peers = []
        if observer.is_alive():
            for path, flags in ((ready, os.O_WRONLY), (release, os.O_RDONLY)):
                try:
                    peers.append(os.open(path, flags | os.O_NONBLOCK))
                except OSError:
                    pass
        observer.join(_EVENT_S)
        for fd in peers:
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
    previous = signal.getsignal(signal.SIGHUP)

    def hang_up() -> bool:
        os.kill(os.getpid(), signal.SIGHUP)
        return False  # the command is never released: the signal ends it

    code, _ = _observed_run(domain, repo, tmp_path, hang_up)
    assert code == 128 + signal.SIGTERM
    assert signal.getsignal(signal.SIGHUP) == previous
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
    previous = signal.getsignal(signum)
    try:
        code = _run(domain, ("sh", "-c", "exit 0"), repo)
    finally:
        released = release()
    assert released
    assert signal.getsignal(signum) == previous
    assert sent, "the exclusive request was never queued"
    assert code == 128 + int(signum)
    rows = {lease.run_id: lease for lease in scheduler.reconcile(domain)}
    assert rows[sent[0]].state is C.LeaseState.CANCELLED
    assert _live(domain) == []
