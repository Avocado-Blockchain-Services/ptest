"""Scenario parser and fake queue (design 2.4; base spec section 4).

Oracles: the PTEST_REMOTE_FAKE grammar in the design (one table of valid and
invalid values), the FakeQueue behaviour list (delay, hang, lost, cancel,
out-of-range index, documents equal ``result_document``), and invariants of
``Job`` (non-empty sorted buckets, one count per bucket).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ptest import contracts as C
from ptest import remote_queue as Q

SHA = "ab" * 32
BUCKETS = (("a/test_a.py", "a/test_b.py"), ("b/test_c.py",), ("c/test_d.py",))
TESTS = (5, 1, 3)


def job(**over):
    base = dict(buckets=BUCKETS, tests=TESTS, tar_path=Path("/x/source.tar"),
                sha256=SHA, deadline_s=60.0)
    base.update(over)
    return Q.Job(**base)


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def docs(queue, jid):
    return [None if raw is None else json.loads(raw) for raw in queue.results(jid)]


# -- parse_scenario ---------------------------------------------------------

@pytest.mark.parametrize("text,delay,tasks", [
    (None, 2.0, ()),
    ("", 2.0, ()),
    ("pass", 2.0, ()),
    ("delay:0", 0.0, ()),
    ("delay:0.5", 0.5, ()),
    ("fail:0,lost:1", 2.0, ((0, "fail"), (1, "lost"))),
    ("delay:0,hang:2", 0.0, ((2, "hang"),)),
    ("lost:3,fail:1,pass", 2.0, ((1, "fail"), (3, "lost"))),
    ("malformed:0,wrong-hash:1,wrong-files:2", 2.0,
     ((0, "malformed"), (1, "wrong-hash"), (2, "wrong-files"))),
    ("delay:3600", 3600.0, ()),
])
def test_parse_scenario_valid(text, delay, tasks):
    scenario = Q.parse_scenario(text)
    assert scenario.delay_s == delay
    assert scenario.tasks == tasks


@pytest.mark.parametrize("text", [
    "bogus", "fail", "fail:", "fail:x", "fail:-1", "fail:1.5", "fail: 1",
    "fail:1 ", "fail:1\n", "fail:١", "FAIL:0", "pass:0",
    "delay", "delay:", "delay:-1", "delay:nan", "delay:inf", "delay:1e2",
    "delay:3600.5", "delay:1,delay:2", "fail:0,lost:0", "fail:0,fail:0",
    ",", "fail:0,", ",fail:0", "fail:0,,lost:1", "x" * 5000,
    "fail:" + "9" * 40,
])
def test_parse_scenario_invalid_is_exit_two_problem(text):
    with pytest.raises(C.Problem) as raised:
        Q.parse_scenario(text)
    assert raised.value.code == "invalid-config"
    assert raised.value.phase == "remote"
    assert Q.FAKE_ENV in raised.value.message


def test_delay_zero_alone_equals_all_pass():
    assert Q.parse_scenario("delay:0") == Q.Scenario(delay_s=0.0)


# -- Job --------------------------------------------------------------------

@pytest.mark.parametrize("over", [
    dict(buckets=()), dict(buckets=((),), tests=(1,)),
    dict(buckets=(("b.py", "a.py"),), tests=(1,)),
    dict(tests=(1, 1)), dict(tests=(0, 1, 1)), dict(sha256="AB" * 32),
    dict(sha256="a" * 63), dict(deadline_s=0.0), dict(deadline_s=float("nan")),
])
def test_job_rejects_invalid(over):
    with pytest.raises((ValueError, TypeError)):
        job(**over)


# -- FakeQueue --------------------------------------------------------------

def test_tasks_become_done_at_delay_and_documents_match_result_document():
    clock = Clock()
    queue = Q.FakeQueue(Q.parse_scenario("delay:5"), clock=clock)
    jid = queue.submit(job())
    assert queue.status(jid) == (Q.TaskState.RUNNING,) * 3
    assert queue.results(jid) == (None, None, None)
    clock.now += 4.9
    assert queue.status(jid) == (Q.TaskState.RUNNING,) * 3
    clock.now += 0.1
    assert queue.status(jid) == (Q.TaskState.DONE,) * 3
    expected = tuple(
        Q.result_document(task=i, sha256=SHA, files=BUCKETS[i],
                          collected=TESTS[i], executed=TESTS[i],
                          passed=TESTS[i], failed=0, skipped=0, failed_ids=())
        for i in range(3))
    assert queue.results(jid) == expected


def test_default_delay_is_two_seconds():
    clock = Clock()
    queue = Q.FakeQueue(Q.Scenario(), clock=clock)
    jid = queue.submit(job())
    clock.now += 1.99
    assert queue.status(jid)[0] is Q.TaskState.RUNNING
    clock.now += 0.01
    assert queue.status(jid)[0] is Q.TaskState.DONE


def test_fail_lost_hang_malformed_wrong_hash_wrong_files():
    clock = Clock()
    scenario = Q.parse_scenario(
        "delay:0,fail:0,lost:1,hang:2,malformed:3,wrong-hash:4,wrong-files:5")
    big = job(buckets=BUCKETS + (("d.py",), ("e.py",), ("f.py",)),
              tests=TESTS + (2, 2, 2))
    queue = Q.FakeQueue(scenario, clock=clock)
    jid = queue.submit(big)
    assert queue.status(jid) == (
        Q.TaskState.DONE, Q.TaskState.LOST, Q.TaskState.RUNNING,
        Q.TaskState.DONE, Q.TaskState.DONE, Q.TaskState.DONE)
    raw = queue.results(jid)
    assert raw[1] is None and raw[2] is None
    fail = json.loads(raw[0])
    assert (fail["passed"], fail["failed"], fail["executed"], fail["collected"]
            ) == (4, 1, 5, 5)
    assert fail["failed_ids"] == [f"a/test_a.py::{Q.FAKE_FAILED_TEST}"]
    assert raw[3] == b"{malformed"
    assert json.loads(raw[4])["sha256"] == Q.WRONG_HASH
    assert json.loads(raw[5])["files"] == ["f.py", Q.WRONG_FILE]
    clock.now += 10_000
    assert queue.status(jid)[2] is Q.TaskState.RUNNING  # hang never finishes


def test_fail_on_single_test_task_keeps_counts_consistent():
    queue = Q.FakeQueue(Q.parse_scenario("delay:0,fail:1"), clock=Clock())
    jid = queue.submit(job())
    doc = docs(queue, jid)[1]
    assert (doc["collected"], doc["executed"], doc["passed"], doc["failed"]) == (
        1, 1, 0, 1)


def test_wrong_hash_never_equals_job_hash_even_for_zero_sha():
    queue = Q.FakeQueue(Q.parse_scenario("delay:0,wrong-hash:0"), clock=Clock())
    jid = queue.submit(job(sha256="0" * 64))
    assert docs(queue, jid)[0]["sha256"] == "1" * 64


def test_cancel_turns_unfinished_lost_and_is_recorded():
    clock = Clock()
    queue = Q.FakeQueue(Q.parse_scenario("delay:5,hang:2"), clock=clock)
    jid = queue.submit(job())
    clock.now += 5
    pre = queue.status(jid)
    assert pre == (Q.TaskState.DONE, Q.TaskState.DONE, Q.TaskState.RUNNING)
    queue.cancel(jid)
    assert queue.cancelled == [jid]
    assert queue.status(jid) == (
        Q.TaskState.DONE, Q.TaskState.DONE, Q.TaskState.LOST)
    assert queue.results(jid)[2] is None
    queue.cancel(jid)
    assert queue.cancelled == [jid, jid]


def test_cancel_before_delay_loses_everything_even_after_time_passes():
    clock = Clock()
    queue = Q.FakeQueue(Q.Scenario(delay_s=5.0), clock=clock)
    jid = queue.submit(job())
    queue.cancel(jid)
    clock.now += 100
    assert queue.status(jid) == (Q.TaskState.LOST,) * 3
    assert queue.results(jid) == (None, None, None)


def test_out_of_range_index_refuses_at_submit():
    queue = Q.FakeQueue(Q.parse_scenario("fail:3"), clock=Clock())
    with pytest.raises(C.Problem) as raised:
        queue.submit(job())
    assert raised.value.code == "invalid-config"
    assert raised.value.phase == "remote"


def test_unknown_job_id_is_a_problem_and_jobs_are_independent():
    clock = Clock()
    queue = Q.FakeQueue(Q.Scenario(delay_s=1.0), clock=clock)
    first, second = queue.submit(job()), queue.submit(job())
    assert first != second and len(first) == 32
    queue.cancel(first)
    clock.now += 1
    assert queue.status(second) == (Q.TaskState.DONE,) * 3
    for call in (queue.status, queue.results, queue.cancel):
        with pytest.raises(C.Problem):
            call("nope")


def test_fake_queue_is_a_queue_and_never_touches_the_tar(tmp_path):
    queue = Q.FakeQueue(Q.Scenario(delay_s=0.0), clock=Clock())
    jid = queue.submit(job(tar_path=tmp_path / "missing.tar"))
    assert queue.status(jid) == (Q.TaskState.DONE,) * 3
    assert not (tmp_path / "missing.tar").exists()


def test_result_document_is_canonical_with_exact_keys():
    raw = Q.result_document(task=1, sha256=SHA, files=["x.py"], collected=2,
                            executed=2, passed=1, failed=1, skipped=0,
                            failed_ids=["x.py::t"])
    assert raw == json.dumps(json.loads(raw), sort_keys=True,
                             separators=(",", ":")).encode()
    assert set(json.loads(raw)) == {
        "version", "task", "sha256", "files", "collected", "executed",
        "passed", "failed", "skipped", "failed_ids"}
    assert json.loads(raw)["version"] == Q.RESULT_VERSION == 1
