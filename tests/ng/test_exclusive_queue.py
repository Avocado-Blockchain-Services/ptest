"""ptest exclusive: FIFO order, signals and lease recovery.

Most tests spawn the real CLI (``python -m ptest``) in a fixture domain
through the ``exclusive_cli`` helpers: every wait is on a pipe or a FIFO the
test holds open itself, bounded by ``EVENT_S``, and every ptest gets a small
deadline so a regression fails fast. Processes ptest leaves behind are
followed through ``psutil.Process`` handles (each signal re-checks the
process's start time), never through a bare pid that may be recycled.

The granted-window tests drive ``run_exclusive`` in process through the same
seam technique as ``test_exclusive_run``: the signal is raised from inside
the wrapped step, so it is pending exactly in the window under test.
"""
from __future__ import annotations

import os
import re
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

import support
from exclusive_cli import (EVENT_S, EXEC_S, Fifo, child_env, finish,
                           read_exactly, reap)
from exclusive_cli import repo as make_repo
from exclusive_cli import spawn, status
from ptest import contracts as C
from ptest import exclusive, operations, scheduler

# Deadlines handed to every exclusive the tests start: a regression that
# never grants or never ends fails within them instead of hanging.
_OPTIONS = ("--queue-timeout", str(EXEC_S), "--timeout", str(EXEC_S))
_QUEUE_TIMEOUT_CODE = 75
# 0.12.2: an exclusive run's waiting line names what it waits for (every
# other run gone), not a slot count it does not need.
_WAITING = re.compile(rb"ptest: waiting: (?:[^\n]*; )?this run needs the whole machine; "
                      rb"(\d+) runs? (?:is|are) still active")


def _read_until(fd: int, pattern: re.Pattern) -> bytes:
    """Read a pipe until ``pattern`` matches what was read; return it all."""
    got = b""
    deadline = time.monotonic() + EVENT_S
    while pattern.search(got) is None:
        left = deadline - time.monotonic()
        ready, _, _ = select.select([fd], [], [], max(left, 0))
        assert ready, f"timed out waiting for {pattern.pattern!r}, got {got!r}"
        chunk = os.read(fd, 65536)
        assert chunk, f"stream closed early, got {got!r}"
        got += chunk
    return got


class _Ready:
    """A FIFO the test reads: a writer's one word arrives within a bound.

    The test opens the read end non-blocking first, so the writer's open
    never waits, and a FIFO no writer has opened yet never reads as EOF.
    """

    def __init__(self, path: Path) -> None:
        os.mkfifo(path)
        self.path = path
        self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)

    def wait(self) -> bytes:
        ready, _, _ = select.select([self.fd], [], [], EVENT_S)
        assert ready, "the command never reported ready"
        word = os.read(self.fd, 64)
        assert word, "the command closed ready without a word"
        return word

    def close(self) -> None:
        os.close(self.fd)


def _run_project(case, domain, script: str, *args: str) -> Path:
    """A ``command``-runner project in its own git checkout running
    ``sh -c script sh args...`` for an ordinary ``ptest`` run."""
    root = case.project(domain)
    (root / ".ptest.toml").write_text(support.ptest_toml_text(
        kind="command", launcher=("sh", "-c", script, "sh", *args),
        args=()), encoding="utf-8")
    support.init_git_repo(root)
    return root


def _popen_run(domain, root: Path) -> subprocess.Popen:
    """An ordinary ``ptest --full`` run of ``root``, bounded like the rest."""
    cmd = [sys.executable, "-m", "ptest", "--fixture-domain",
           str(domain.root), *_OPTIONS, "--full"]
    return subprocess.Popen(cmd, cwd=str(root), env=child_env(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)


def _hold(domain, repo: Path, release: Fifo, procs: list):
    """Exclusive A: holds the whole machine until ``release`` is written."""
    holder = spawn(domain, repo, "sh", "-c",
                   'printf ready; read line < "$1"', "sh", str(release.path),
                   options=_OPTIONS)
    procs.append(holder)
    read_exactly(holder.stdout.fileno(), b"ready")
    return holder


def _gone(proc: psutil.Process) -> bool:
    try:
        return (not proc.is_running()
                or proc.status() == psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return True


def _kill(handles: list) -> None:
    for proc in handles:
        try:
            if proc.is_running():
                proc.kill()  # psutil re-checks the start time first
        except psutil.Error:
            pass


def test_fifo_behind_exclusive(case, tmp_path):
    domain = case.domain(slots=2)
    repo = make_repo(domain)
    record = tmp_path / "record"
    record.touch()
    project = _run_project(case, domain, 'printf C >> "$1"', str(record))
    release = Fifo(tmp_path / "release.fifo")
    procs = []
    try:
        holder = _hold(domain, repo, release, procs)
        second = spawn(domain, repo, "sh", "-c", 'printf B >> "$1"', "sh",
                       str(record), options=_OPTIONS)
        procs.append(second)
        # B is queued (its waiting line is out) before C is started.
        b_wait = _read_until(second.stderr.fileno(), _WAITING)
        third = _popen_run(domain, project)
        procs.append(third)
        c_wait = _read_until(third.stderr.fileno(), _WAITING)
        assert record.read_bytes() == b""
        assert second.poll() is None and third.poll() is None
        release.release()
        holder_code, _, holder_err = finish(holder)
        b_code, b_out, b_err = finish(second)
        c_code, _, c_err = finish(third)
    finally:
        release.release()
        reap(procs)
        release.close()
    assert holder_code == 0, holder_err
    # Both print the waiting line: A holds the machine; C also waits for B.
    assert _WAITING.search(b_wait).group(1) == b"1", b_wait
    assert b"queued first" not in b_wait, b_wait
    assert _WAITING.search(c_wait).group(1) == b"1", c_wait
    assert b"ptest: waiting: 1 earlier run is queued first; " in c_wait, c_wait
    holder_text = re.compile(r" — in use by \S+ \(pid \d+\)".encode())
    assert holder_text.search(b_wait) and holder_text.search(c_wait)
    assert b_code == 0, b_wait + b_err
    assert b_out == b""
    assert c_code == 0, c_wait + c_err
    # B was granted, ran and ended before C started.
    assert record.read_bytes() == b"BC"
    data = status(domain, repo)
    assert data["active"] == [] and data["queued"] == []


def test_exclusive_waits_for_running_test_run(case, tmp_path):
    domain = case.domain(slots=2)
    repo = make_repo(domain)
    ready = _Ready(tmp_path / "ready.fifo")
    release = Fifo(tmp_path / "release.fifo")
    project = _run_project(case, domain,
                           'printf ready > "$1"; read line < "$2"',
                           str(ready.path), str(release.path))
    procs = []
    try:
        run = _popen_run(domain, project)
        procs.append(run)
        assert ready.wait() == b"ready"
        waiter = spawn(domain, repo, "true", options=_OPTIONS)
        procs.append(waiter)
        waited = _read_until(waiter.stderr.fileno(), _WAITING)
        assert run.poll() is None and waiter.poll() is None
        release.release()
        run_code, _, run_err = finish(run)
        code, out, err = finish(waiter)
    finally:
        release.release()
        reap(procs)
        release.close()
        ready.close()
    assert run_code == 0, run_err
    assert _WAITING.search(waited).group(1) == b"1", waited
    assert code == 0, waited + err
    assert out == b""
    data = status(domain, repo)
    assert data["active"] == [] and data["queued"] == []


def test_sigint_while_queued_cancels(case, tmp_path):
    domain = case.domain(slots=2)
    repo = make_repo(domain)
    marker = tmp_path / "marker"
    release = Fifo(tmp_path / "release.fifo")
    procs = []
    try:
        holder = _hold(domain, repo, release, procs)
        queued = spawn(domain, repo, "sh", "-c", 'touch "$1"', "sh",
                       str(marker), options=_OPTIONS)
        procs.append(queued)
        waited = _read_until(queued.stderr.fileno(), _WAITING)
        assert len(status(domain, repo)["queued"]) == 1
        queued.send_signal(signal.SIGINT)
        code, out, err = finish(queued)
        during = status(domain, repo)
        assert holder.poll() is None
        release.release()
        holder_code, _, holder_err = finish(holder)
    finally:
        release.release()
        reap(procs)
        release.close()
    assert code == 130, waited + err
    assert out == b""
    # Only the waiting line: a cancel is the caller's own signal.
    lines = (waited + err).decode("utf-8", "replace").splitlines()
    assert all("waiting" in line for line in lines), lines
    assert not marker.exists()
    # No row for B: only A, still running.
    assert during["queued"] == []
    assert [lease["state"] for lease in during["active"]] == ["RUNNING"]
    assert holder_code == 0, holder_err


def test_sigterm_while_running_stops_group_and_frees(case, tmp_path):
    domain = case.domain(slots=2)
    repo = make_repo(domain)
    release = Fifo(tmp_path / "release.fifo")
    procs = []
    handles: list[psutil.Process] = []
    try:
        running = spawn(
            domain, repo, "sh", "-c",
            'sh -c \'read line < "$1"\' sh "$1" & '
            'printf "ready %s %s\\n" $$ $!; read line < "$1"',
            "sh", str(release.path), options=_OPTIONS)
        procs.append(running)
        line = _read_until(running.stdout.fileno(), re.compile(rb"\n"))
        _, command_pid, child_pid = line.split()
        # Both block on the FIFO nobody has written: their pids are theirs.
        command = psutil.Process(int(command_pid))
        child = psutil.Process(int(child_pid))
        handles += [command, child]
        assert os.getpgid(command.pid) == os.getpgid(child.pid)
        assert child.ppid() == command.pid
        running.send_signal(signal.SIGTERM)
        code, _, err = finish(running)
        stopped = [_gone(command), _gone(child)]
        after = spawn(domain, repo, "true", options=_OPTIONS)
        procs.append(after)
        after_code, _, after_err = finish(after)
    finally:
        _kill(handles)
        release.release()
        reap(procs)
        release.close()
    assert code == 128 + signal.SIGTERM, err
    assert stopped == [True, True]
    # Granted without `ptest release`.
    assert after_code == 0, after_err
    data = status(domain, repo)
    assert data["active"] == [] and data["queued"] == []


def test_caller_sigkill_frees_machine_after_command_ends(case, tmp_path):
    domain = case.domain(slots=2)
    repo = make_repo(domain)
    release = Fifo(tmp_path / "release.fifo")
    procs = []
    handles: list[psutil.Process] = []
    try:
        caller = spawn(domain, repo, "sh", "-c",
                       'printf "ready %s\\n" $$; read line < "$1"', "sh",
                       str(release.path), options=_OPTIONS)
        procs.append(caller)
        line = _read_until(caller.stdout.fileno(), re.compile(rb"\n"))
        # The command blocks on the FIFO: its pid, and its guard's, are live.
        command = psutil.Process(int(line.split()[1]))
        guard = command.parent()
        assert guard is not None
        handles += [command, guard]
        caller.kill()
        assert caller.wait(timeout=EVENT_S) == -signal.SIGKILL
        release.release()
        # The bounded event: the next exclusive's command runs at all.
        after = spawn(domain, repo, "sh", "-c", "printf granted",
                      options=_OPTIONS)
        procs.append(after)
        read_exactly(after.stdout.fileno(), b"granted")
        after_code, after_out, after_err = finish(after)
    finally:
        _kill(handles)
        release.release()
        reap(procs)
        release.close()
    assert after_code == 0, after_err
    assert after_out == b""
    assert [_gone(proc) for proc in handles] == [True, True]
    data = status(domain, repo)
    assert data["active"] == [] and data["queued"] == []


def test_queue_timeout_never_runs_the_command(case, tmp_path):
    domain = case.domain(slots=2)
    repo = make_repo(domain)
    marker = tmp_path / "marker"
    release = Fifo(tmp_path / "release.fifo")
    procs = []
    try:
        holder = _hold(domain, repo, release, procs)
        # The one deadline wait in this file: a 1 s queue timeout must end it.
        late = spawn(domain, repo, "sh", "-c", 'touch "$1"', "sh",
                     str(marker), options=("--queue-timeout", "1",
                                           "--timeout", str(EXEC_S)))
        procs.append(late)
        code, out, err = finish(late)
        during = status(domain, repo)
        assert holder.poll() is None
        release.release()
        holder_code, _, holder_err = finish(holder)
    finally:
        release.release()
        reap(procs)
        release.close()
    assert code == _QUEUE_TIMEOUT_CODE, err
    assert out == b""
    lines = err.decode("utf-8", "replace").splitlines()
    timeouts = [line for line in lines
                if line.startswith("ptest: queue-timeout: ")]
    assert len(timeouts) == 1, lines
    assert all("waiting" in line for line in lines
               if line not in timeouts), lines
    assert not marker.exists()
    assert during["queued"] == []
    assert [lease["state"] for lease in during["active"]] == ["RUNNING"]
    assert holder_code == 0, holder_err


_TRAP_TERM = (
    "import os, signal, sys\n"
    "def done(*_):\n"
    "    os.write(1, b'trapped'); os._exit(0)\n"
    "signal.signal(signal.SIGTERM, done)\n"
    "os.write(1, b'ready')\n"
    "open(sys.argv[1]).readline()\n"
)


def test_hangup_while_running_exits_129_when_command_traps_term(
        case, tmp_path):
    # Ruling R11: SIGHUP reaches the command as SIGTERM; the command traps
    # it and exits 0, and ptest still reports the caller's own signal.
    domain = case.domain(slots=2)
    repo = make_repo(domain)
    release = Fifo(tmp_path / "release.fifo")
    procs = []
    # The spawned CLI inherits this process's SIGHUP disposition.
    ambient = _deliverable(signal.SIGHUP)
    try:
        running = spawn(domain, repo, sys.executable, "-c", _TRAP_TERM,
                        str(release.path), options=_OPTIONS)
        procs.append(running)
        read_exactly(running.stdout.fileno(), b"ready")
        running.send_signal(signal.SIGHUP)
        code, out, err = finish(running)
    finally:
        release.release()
        reap(procs)
        release.close()
        signal.signal(signal.SIGHUP, ambient)
    assert out == b"trapped", err  # SIGTERM, not SIGHUP, reached it
    assert code == 128 + signal.SIGHUP, err
    assert err == b""
    data = status(domain, repo)
    assert data["active"] == [] and data["queued"] == []


def test_verbose_prints_only_the_admission_line(case):
    domain = case.domain(slots=2)
    repo = make_repo(domain)
    procs = []
    try:
        proc = spawn(domain, repo, "true", options=("-v",) + _OPTIONS)
        procs.append(proc)
        code, out, err = finish(proc)
    finally:
        reap(procs)
    assert code == 0, err
    assert out == b""
    assert err == b"ptest: -v admission: requested 2 slots, exclusive\n"


# -- the granted window, in process --------------------------------------

_TERMINAL = {C.LeaseState.RELEASED, C.LeaseState.CANCELLED}


def _live(domain):
    return [lease for lease in scheduler.reconcile(domain)
            if lease.state not in _TERMINAL]


def _deliverable(signum):
    """Make SIGHUP deliverable when a detached launcher left it ignored.

    ``run_exclusive`` keeps an ignored SIGHUP ignored by design (nohup),
    so a test that delivers SIGHUP must restore the default first —
    including in a spawned CLI child, which inherits this disposition.
    Returns the ambient disposition so the test can put it back.
    """
    ambient = signal.getsignal(signum)
    if signum == signal.SIGHUP and ambient == signal.SIG_IGN:
        signal.signal(signum, signal.SIG_DFL)
    return ambient


@pytest.mark.parametrize("seam", ["granted", "guard-launch"])
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM,
                                    signal.SIGHUP])
def test_signal_in_granted_window_cancels(case, tmp_path, monkeypatch,
                                          capsys, seam, signum):
    # After the grant, before the guard runs the command: either as
    # wait_for_grant hands the grant back, or as the guard is launched (it
    # is told to cancel before it is told to run the command).
    domain = case.domain(slots=2)
    repo = make_repo(domain)
    marker = tmp_path / "marker"
    sent: list = []
    if seam == "granted":
        real = operations.wait_for_grant

        def step(*args, **kwargs):
            admitted = real(*args, **kwargs)
            assert admitted is not None
            sent.append(admitted[0].run_id)
            os.kill(os.getpid(), signum)
            return admitted

        monkeypatch.setattr(operations, "wait_for_grant", step)
    else:
        real = operations._run_guard

        def step(domain_, grant, *args, **kwargs):
            sent.append(grant.run_id)
            os.kill(os.getpid(), signum)
            return real(domain_, grant, *args, **kwargs)

        monkeypatch.setattr(operations, "_run_guard", step)
    ambient = _deliverable(signum)
    previous = signal.getsignal(signum)
    try:
        code = exclusive.run_exclusive(
            domain, ("sh", "-c", 'touch "$1"', "sh", str(marker)), repo,
            queue_timeout_s=60, timeout_s=30, quiet=True, verbose=False)
        assert signal.getsignal(signum) == previous
    finally:
        signal.signal(signum, ambient)
    assert sent, "the window was never reached"
    assert code == 128 + int(signum)
    assert not marker.exists()
    assert [line for line in capsys.readouterr().err.splitlines()
            if line.startswith("ptest: ")] == []
    rows = {lease.run_id: lease for lease in scheduler.reconcile(domain)}
    assert rows[sent[0]].state in _TERMINAL
    assert _live(domain) == []
