"""Shared helpers for the ``ptest exclusive`` tests that spawn the real CLI.

Synchronization is by pipes and FIFOs only: the test opens every FIFO end
itself (``O_RDWR`` for the release side), so no open or read can wait for a
peer that never comes, and a ``finally`` always releases the command and
kills and reaps the process groups the test started (through the unreaped
``Popen`` it owns, never a bare pid).
"""
from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import support

# A bound for events that do happen, never a deadline a passing test waits out.
EVENT_S = 60.0
# The execution deadline handed to ptest, so a regression fails fast.
EXEC_S = 90


def repo(domain) -> Path:
    return support.init_git_repo(Path(domain.root) / "repo",
                                 files={"README.md": "exclusive\n"})


def child_env() -> dict:
    return {key: value for key, value in os.environ.items()
            if key not in support.CONTROL_VARS}


def spawn(domain, cwd: Path, *argv: str, options: tuple = ("--timeout",
                                                            str(EXEC_S)),
          command: str = "exclusive") -> subprocess.Popen:
    cmd = [sys.executable, "-m", "ptest", "--fixture-domain",
           str(domain.root), command, *options, "--", *argv]
    return subprocess.Popen(cmd, cwd=str(cwd), env=child_env(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)


def reap(procs: list) -> None:
    """Kill and reap every group the test started (handles are unreaped)."""
    for proc in procs:
        if proc.returncode is not None:
            continue  # already reaped: its pid/pgid may be recycled
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.kill()
        except OSError:
            pass
    for proc in procs:
        try:
            proc.communicate(timeout=10)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass


def finish(proc: subprocess.Popen) -> tuple[int, bytes, bytes]:
    out, err = proc.communicate(timeout=EVENT_S)
    return proc.returncode, out, err


def status(domain, cwd: Path) -> dict:
    done = subprocess.run(
        [sys.executable, "-m", "ptest", "--fixture-domain", str(domain.root),
         "status", "--json"], cwd=str(cwd), env=child_env(),
        capture_output=True, timeout=EVENT_S, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["data"]


def read_exactly(fd: int, want: bytes) -> None:
    """Read ``want`` from a pipe within a bound: it arrives while the
    command is still running, which proves nothing is held back."""
    got = b""
    deadline = time.monotonic() + EVENT_S
    while len(got) < len(want):
        left = deadline - time.monotonic()
        ready, _, _ = select.select([fd], [], [], max(left, 0))
        assert ready, f"timed out waiting for {want!r}, got {got!r}"
        chunk = os.read(fd, len(want) - len(got))
        assert chunk, f"stream closed early, got {got!r}"
        got += chunk
    assert got == want


class Fifo:
    """A FIFO the test holds open read-write: release never blocks."""

    def __init__(self, path: Path) -> None:
        os.mkfifo(path)
        self.path = path
        self.fd = os.open(path, os.O_RDWR)

    def release(self) -> None:
        if self.fd is not None:
            os.write(self.fd, b"go\n")

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
