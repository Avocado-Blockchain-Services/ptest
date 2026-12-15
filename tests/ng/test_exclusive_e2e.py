"""ptest exclusive through the real CLI (``python -m ptest``).

Every test spawns ptest itself in a fixture domain and a git checkout.
``case.invoke`` is not used: it inserts ``--result-json`` before the command
word. The spawn, FIFO and reap helpers (shared with the queue tests) live in
``exclusive_cli``; their synchronization rules are documented there.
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
import uuid
from pathlib import Path

import psutil
import pytest

from exclusive_cli import EVENT_S as _EVENT_S
from exclusive_cli import Fifo as _Fifo
from exclusive_cli import child_env as _child_env
from exclusive_cli import finish as _finish
from exclusive_cli import read_exactly as _read_exactly
from exclusive_cli import reap as _reap
from exclusive_cli import repo as _repo
from exclusive_cli import spawn as _spawn
from exclusive_cli import status as _status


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
        assert data["active"][0]["ownership"] != "uncertain", data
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
    assert code == 2, text
    assert "ptest: nested-invocation: " in text, text
    assert len([ln for ln in text.splitlines() if ln.startswith("ptest: ")]) \
        == 1, text


_ARGV_SCRIPT = (
    "import os, sys\n"
    "data = b'\\0'.join(a.encode('utf-8', 'surrogateescape') "
    "for a in sys.argv[3:])\n"
    "open(sys.argv[1], 'wb').write(data)\n"
    "sys.stdout.write('ready'); sys.stdout.flush()\n"
    "open(sys.argv[2]).readline()\n"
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
    # Every hostile string carries a unique token, so a byte scan cannot
    # match unrelated bytes by chance.
    token = uuid.uuid4().hex
    hostile = (f";rm -rf ~ {token}", f"$(touch {marker}) {token}",
               f"a\nb-{token}", f"\x1b[31m{token}", "x" * 10240 + token)
    release = _Fifo(tmp_path / "release.fifo")
    procs = []
    try:
        proc = _spawn(domain, repo, sys.executable, str(script), str(written),
                      str(release.path), *hostile)
        procs.append(proc)
        _read_exactly(proc.stdout.fileno(), b"ready")
        # While the command runs: status and every file ptest wrote.
        status = subprocess.run(
            [sys.executable, "-m", "ptest", "--fixture-domain",
             str(domain.root), "status", "--json"], cwd=str(repo),
            env=_child_env(), capture_output=True, timeout=_EVENT_S,
            check=False)
        assert status.returncode == 0, status.stderr
        doc = json.loads(status.stdout)["data"]
        assert len(doc["active"]) == 1, doc
        assert doc["active"][0]["state"] == "RUNNING"
        during = _scan(Path(domain.root), repo)
        assert any(name.startswith("leases") for name in during), sorted(during)
        release.release()
        code, out, err = _finish(proc)
        after = _scan(Path(domain.root), repo)
    finally:
        release.release()
        _reap(procs)
        release.close()
    assert code == 0, err
    assert written.read_bytes() == "\0".join(hostile).encode("utf-8")
    assert not marker.exists()
    needles = [h.encode("utf-8") for h in hostile] + [token.encode()]
    haystacks = {"stderr": err, "stdout": out, "status": status.stdout,
                 "status-err": status.stderr}
    for label, found in (("during", during), ("after", after)):
        assert "coordinator.sqlite3" in found
        for name, blob in found.items():
            haystacks[f"{label}:{name}"] = blob
    for name, blob in haystacks.items():
        for needle in needles:
            assert needle not in blob, (name, needle[:20])


def _scan(root: Path, repo: Path) -> dict:
    """Bytes of every regular file ptest keeps under the domain."""
    found = {}
    for path in sorted(root.rglob("*")):
        if repo in path.parents or path == repo:
            continue
        if path.is_file() and not path.is_symlink():
            found[str(path.relative_to(root))] = path.read_bytes()
    return found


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


# persea-check's shape: the command (the step runner) starts each step with
# start_new_session=True and blocks on it; the step starts a worker in its
# own session and both block on the release FIFO. The step prints
# "<step pid> <worker pid>" once the worker exists. "trap" survives SIGTERM
# and keeps waiting for its step (persea-check's SIGINT join with
# --jobs > 1), then dies of the signal; "die" keeps the default disposition
# and dies without cleanup, orphaning the step's session (persea-check on
# SIGTERM).
_STEPS = (
    "import os, signal, subprocess, sys\n"
    "role, fifo = sys.argv[1], sys.argv[2]\n"
    "if role in ('trap', 'die'):\n"
    "    if role == 'trap':\n"
    "        signal.signal(signal.SIGTERM, lambda *_: None)\n"
    "    step = subprocess.Popen([sys.executable, __file__, 'step', fifo],\n"
    "                            start_new_session=True)\n"
    "    step.wait()\n"
    "    signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
    "    os.kill(os.getpid(), signal.SIGTERM)\n"
    "    sys.exit(1)\n"
    "if role == 'step':\n"
    "    worker = subprocess.Popen([sys.executable, __file__, 'worker', fifo])\n"
    "    os.write(1, f'{os.getpid()} {worker.pid}\\n'.encode())\n"
    "open(fifo).readline()\n"
)


def _read_line(fd: int) -> bytes:
    """One line from a pipe within a bound (the step's pid report)."""
    got = b""
    deadline = time.monotonic() + _EVENT_S
    while not got.endswith(b"\n"):
        left = deadline - time.monotonic()
        ready, _, _ = select.select([fd], [], [], max(left, 0))
        assert ready, f"timed out waiting for a line, got {got!r}"
        chunk = os.read(fd, 1)
        assert chunk, f"stream closed early, got {got!r}"
        got += chunk
    return got


def _dead(proc: psutil.Process) -> bool:
    """Gone, recycled (is_running re-checks create time) or a zombie."""
    try:
        return (not proc.is_running()
                or proc.status() == psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return True


@pytest.mark.parametrize("runner", ["trap", "die"])
def test_cancel_stops_session_leaving_steps(case, tmp_path, runner):
    """SIGTERM to ``ptest exclusive`` also stops the command's steps that
    left its process group, so the lease is freed and the next exclusive
    command is granted without ``ptest release``."""
    domain = case.domain(slots=2)
    repo = _repo(domain)
    script = tmp_path / "steps.py"
    script.write_text(_STEPS, encoding="utf-8")
    release = _Fifo(tmp_path / "release.fifo")
    procs = []
    session: list[psutil.Process] = []
    try:
        first = _spawn(domain, repo, sys.executable, str(script), runner,
                       str(release.path))
        procs.append(first)
        line = _read_line(first.stdout.fileno())
        # Both block on the FIFO, so both are alive while these handles are
        # taken: each pins its process's create time.
        session = [psutil.Process(int(pid)) for pid in line.split()]
        step = session[0]
        assert os.getsid(step.pid) == step.pid != os.getsid(first.pid)
        first.send_signal(signal.SIGTERM)
        code = first.wait(timeout=_EVENT_S)
        # Checked before reading stderr: a surviving step keeps the
        # inherited pipes open, so EOF would never come.
        survivors = [proc.pid for proc in session if not _dead(proc)]
        assert (code, survivors) == (128 + signal.SIGTERM, [])
        _, err = first.communicate(timeout=_EVENT_S)
        assert err == b"", err
        data = _status(domain, repo)
        assert data["active"] == [] and data["queued"] == [], data
        second = _spawn(domain, repo, "true")
        procs.append(second)
        second_code, _, second_err = _finish(second)
        assert second_code == 0, second_err
    finally:
        for proc in session:
            try:
                if proc.is_running():
                    proc.kill()
            except psutil.NoSuchProcess:
                pass
        release.release()
        _reap(procs)
        release.close()


# Runs the real CLI with one finalization call broken (N6): "begin" makes
# scheduler.begin_finalization raise, "finish" scheduler.finish. "timeout"
# also reports the attempt as past its execution deadline, without waiting
# for one, so the line's precedence can be checked.
_BROKEN_FINALIZATION = (
    "import sys\n"
    "from ptest import cli, contracts as C, operations, scheduler\n"
    "call, timeout = sys.argv[1], sys.argv[2] == 'timeout'\n"
    "def broken(*_args, **_kwargs):\n"
    "    raise OSError('injected finalization failure')\n"
    "setattr(scheduler, {'begin': 'begin_finalization',\n"
    "                    'finish': 'finish'}[call], broken)\n"
    "if timeout:\n"
    "    facts = operations._attempt_facts\n"
    "    def timed_out(frames):\n"
    "        return facts(frames)[0], C.Problem(\n"
    "            code='execution-timeout', message='injected',\n"
    "            phase='execution')\n"
    "    operations._attempt_facts = timed_out\n"
    "sys.argv = ['ptest', *sys.argv[3:]]\n"
    "raise SystemExit(cli.main())\n"
)


@pytest.mark.parametrize("call, message", [
    ("begin", "guard quiescence could not be confirmed"),
    ("finish", "lease finalization could not be confirmed"),
])
@pytest.mark.parametrize("timeout", [False, True])
def test_finalization_failure_fails_once_and_lease_recovers(
        case, tmp_path, call, message, timeout):
    domain = case.domain(slots=2)
    repo = _repo(domain)
    wrapper = tmp_path / "broken.py"
    wrapper.write_text(_BROKEN_FINALIZATION, encoding="utf-8")
    procs = []
    try:
        proc = subprocess.Popen(
            [sys.executable, str(wrapper), call,
             "timeout" if timeout else "plain", "--fixture-domain",
             str(domain.root), "exclusive", "--timeout", "90", "--", "true"],
            cwd=str(repo), env=_child_env(), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=True)
        procs.append(proc)
        code, out, err = _finish(proc)
        # The owner has exited: the next exclusive command is granted
        # without `ptest release`.
        after = _status(domain, repo)
        second = _spawn(domain, repo, "true")
        procs.append(second)
        second_code, _, second_err = _finish(second)
    finally:
        _reap(procs)
    text = err.decode("utf-8", "replace")
    assert code == 70, text
    assert out == b""
    lines = text.splitlines()
    expected = ("ptest: execution-timeout: the command ran past its 90s "
                f"execution deadline; {message}" if timeout
                else f"ptest: ownership-uncertain: {message}")
    assert lines == [expected], text
    assert after["active"] == [] and after["queued"] == [], after
    assert second_code == 0, second_err
