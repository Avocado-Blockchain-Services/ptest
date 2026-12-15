"""ptest exclusive through the real CLI (``python -m ptest``).

Every test spawns ptest itself in a fixture domain and a git checkout.
``case.invoke`` is not used: it inserts ``--result-json`` before the command
word. Synchronization is by pipes and FIFOs only: the test opens every FIFO
end itself (``O_RDWR`` for the release side), so no open or read can wait
for a peer that never comes, and a ``finally`` always releases the command
and kills and reaps the process groups the test started (through the
unreaped ``Popen`` it owns, never a bare pid).
"""
from __future__ import annotations

import json
import os
import select
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import support

# A bound for events that do happen, never a deadline a passing test waits out.
_EVENT_S = 60.0
# The execution deadline handed to ptest, so a regression fails fast.
_EXEC_S = 90


def _repo(domain) -> Path:
    return support.init_git_repo(Path(domain.root) / "repo",
                                 files={"README.md": "exclusive\n"})


def _child_env() -> dict:
    return {key: value for key, value in os.environ.items()
            if key not in support.CONTROL_VARS}


def _spawn(domain, repo: Path, *argv: str, options: tuple = ("--timeout",
                                                             str(_EXEC_S)),
           command: str = "exclusive") -> subprocess.Popen:
    cmd = [sys.executable, "-m", "ptest", "--fixture-domain",
           str(domain.root), command, *options, "--", *argv]
    return subprocess.Popen(cmd, cwd=str(repo), env=_child_env(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)


def _reap(procs: list) -> None:
    """Kill and reap every group the test started (handles are unreaped)."""
    for proc in procs:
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


def _finish(proc: subprocess.Popen) -> tuple[int, bytes, bytes]:
    out, err = proc.communicate(timeout=_EVENT_S)
    return proc.returncode, out, err


def _status(domain, repo: Path) -> dict:
    done = subprocess.run(
        [sys.executable, "-m", "ptest", "--fixture-domain", str(domain.root),
         "status", "--json"], cwd=str(repo), env=_child_env(),
        capture_output=True, timeout=_EVENT_S, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["data"]


def _read_exactly(fd: int, want: bytes) -> None:
    """Read ``want`` from a pipe within a bound: it arrives while the
    command is still running, which proves nothing is held back."""
    got = b""
    deadline = time.monotonic() + _EVENT_S
    while len(got) < len(want):
        left = deadline - time.monotonic()
        ready, _, _ = select.select([fd], [], [], max(left, 0))
        assert ready, f"timed out waiting for {want!r}, got {got!r}"
        chunk = os.read(fd, len(want) - len(got))
        assert chunk, f"stream closed early, got {got!r}"
        got += chunk
    assert got == want


class _Fifo:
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


_WRITER = (
    "import os, sys\n"
    "out = os.dup(1); err = os.dup(2)\n"
    "for i in range(16):\n"
    "    os.write(out, bytes([65 + i]) * 65536)\n"
    "    os.write(err, bytes([97 + i]) * 4096)\n"
    "sys.exit(3)\n"
)


def test_output_streams_byte_identical(case, tmp_path):
    domain = case.domain(slots=2)
    repo = _repo(domain)
    expected_out = b"".join(bytes([65 + i]) * 65536 for i in range(16))
    expected_err = b"".join(bytes([97 + i]) * 4096 for i in range(16))
    procs = []
    try:
        proc = _spawn(domain, repo, sys.executable, "-c", _WRITER)
        procs.append(proc)
        code, out, err = _finish(proc)
    finally:
        _reap(procs)
    assert code == 3
    assert len(expected_out) == 1 << 20 and len(expected_err) == 1 << 16
    assert out == expected_out
    assert err == expected_err


def test_output_is_live_not_buffered_until_exit(case, tmp_path):
    domain = case.domain(slots=2)
    repo = _repo(domain)
    release = _Fifo(tmp_path / "release.fifo")
    procs = []
    try:
        proc = _spawn(domain, repo, "sh", "-c",
                      'printf ready; read line < "$1"; exit 0',
                      "sh", str(release.path))
        procs.append(proc)
        # "ready" reaches the test while the command is still blocked.
        _read_exactly(proc.stdout.fileno(), b"ready")
        assert proc.poll() is None
        release.release()
        code, out, err = _finish(proc)
    finally:
        release.release()
        _reap(procs)
        release.close()
    assert code == 0
    assert out == b""  # "ready" was consumed above; nothing is added
    assert err == b""


def test_persea_check_pattern_setsid_child(case, tmp_path):
    if shutil.which("setsid") is None:
        pytest.skip("setsid is not installed")
    domain = case.domain(slots=2)
    repo = _repo(domain)
    release = _Fifo(tmp_path / "release.fifo")
    procs = []
    try:
        first = _spawn(
            domain, repo, "sh", "-c",
            'printf ready; setsid sh -c \'read line < "$1"\' sh "$1" & '
            "wait; exit 4", "sh", str(release.path))
        procs.append(first)
        _read_exactly(first.stdout.fileno(), b"ready")
        # A second exclusive command queues behind it, so the queue is polled.
        second = _spawn(domain, repo, "true")
        procs.append(second)
        deadline = time.monotonic() + _EVENT_S
        while True:
            data = _status(domain, repo)
            if data["queued"]:
                break
            assert time.monotonic() < deadline, data
        data = _status(domain, repo)
        assert [lease["state"] for lease in data["active"]] == ["RUNNING"], data
        assert len(data["active"]) == 1
        assert data["active"][0]["slots"] == 2
        assert first.poll() is None and second.poll() is None
        release.release()
        first_code, _, first_err = _finish(first)
        second_code, _, second_err = _finish(second)
    finally:
        release.release()
        _reap(procs)
        release.close()
    assert first_code == 4, first_err
    assert second_code == 0, second_err
    data = _status(domain, repo)
    assert data["active"] == [] and data["queued"] == []


def test_nested_invocation_refused(case):
    domain = case.domain(slots=2)
    repo = _repo(domain)
    procs = []
    try:
        proc = _spawn(domain, repo, sys.executable, "-m", "ptest",
                      "--fixture-domain", str(domain.root), "exclusive",
                      "--timeout", "30", "--", "true")
        procs.append(proc)
        code, out, err = _finish(proc)
    finally:
        _reap(procs)
    text = err.decode("utf-8", "replace")
    # The inner ptest refuses at once; the outer passes its code through.
    assert code == 70, text
    assert "ptest: nested-invocation: " in text, text
    assert len([ln for ln in text.splitlines() if ln.startswith("ptest: ")]) \
        == 1, text


_ARGV_SCRIPT = (
    "import sys\n"
    "data = b'\\0'.join(a.encode('utf-8', 'surrogateescape') "
    "for a in sys.argv[2:])\n"
    "open(sys.argv[1], 'wb').write(data)\n"
)


def test_hostile_argv_not_echoed(case, tmp_path):
    domain = case.domain(slots=2)
    repo = _repo(domain)
    work = tmp_path / "work"
    work.mkdir()
    marker = work / "marker"
    written = work / "argv.bin"
    script = work / "dump.py"
    script.write_text(_ARGV_SCRIPT, encoding="utf-8")
    hostile = (";rm -rf ~", f"$(touch {marker})", "a\nb", "\x1b[31m",
               "x" * 10240)
    procs = []
    try:
        proc = _spawn(domain, repo, sys.executable, str(script), str(written),
                      *hostile)
        procs.append(proc)
        code, out, err = _finish(proc)
        status = subprocess.run(
            [sys.executable, "-m", "ptest", "--fixture-domain",
             str(domain.root), "status", "--json"], cwd=str(repo),
            env=_child_env(), capture_output=True, timeout=_EVENT_S,
            check=False)
    finally:
        _reap(procs)
    assert code == 0, err
    assert written.read_bytes() == "\0".join(hostile).encode("utf-8")
    assert not marker.exists()
    needles = [h.encode("utf-8") for h in hostile[:4]] + [b"x" * 100]
    haystacks = {"stderr": err, "stdout": out, "status": status.stdout,
                 "status-err": status.stderr}
    # Everything ptest wrote under the domain: ledger, journals, sidecars.
    root = Path(domain.root)
    for path in sorted(root.rglob("*")):
        if repo in path.parents or path == repo:
            continue
        if path.is_file() and not path.is_symlink():
            haystacks[str(path.relative_to(root))] = path.read_bytes()
    assert "coordinator.sqlite3" in haystacks
    for name, blob in haystacks.items():
        for needle in needles:
            assert needle not in blob, (name, needle[:20])


def test_status_during_and_after(case, tmp_path):
    domain = case.domain(slots=2)
    repo = _repo(domain)
    release = _Fifo(tmp_path / "release.fifo")
    procs = []
    try:
        proc = _spawn(domain, repo, "sh", "-c",
                      'printf ready; read line < "$1"', "sh",
                      str(release.path))
        procs.append(proc)
        _read_exactly(proc.stdout.fileno(), b"ready")
        during = _status(domain, repo)
        release.release()
        code, _, err = _finish(proc)
    finally:
        release.release()
        _reap(procs)
        release.close()
    assert code == 0, err
    assert during["queued"] == []
    assert len(during["active"]) == 1
    lease = during["active"][0]
    assert lease["state"] == "RUNNING"
    assert lease["slots"] == lease["requested_slots"] == 2
    assert lease["ownership"] != "uncertain"
    after = _status(domain, repo)
    assert after["active"] == [] and after["queued"] == []
