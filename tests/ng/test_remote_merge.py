"""Remote verdict merge, hostile result documents and the next decision.

Oracles: base spec section 5 precedence (cancelled 130 > incomplete 70 >
failed 1 > simulated passed 79), the frozen pre-cancel snapshot rule (design
2.5), M1 (RemoteOutcome has no serializer), M4 (fixed next: text) and D14
(worst_exit ranking).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ptest import contracts as C
from ptest import remote_merge as M
from ptest import remote_queue as Q

S = C.Status
T = Q.TaskState
SHA = "cd" * 32
BUCKETS = (("a/test_a.py", "a/test_b.py"), ("b/test_c.py",), ("c/test_d.py",))
TESTS = (5, 1, 3)


def job(buckets=BUCKETS, tests=TESTS):
    return Q.Job(buckets=buckets, tests=tests, tar_path=Path("/x/source.tar"),
                 sha256=SHA, deadline_s=60.0)


def run_fake(spec, *, the_job=None, timed_out=False, cancelled=False):
    the_job = the_job or job()
    clock = [0.0]
    queue = Q.FakeQueue(Q.parse_scenario(spec), clock=lambda: clock[0])
    jid = queue.submit(the_job)
    clock[0] = 10_000.0
    states, docs = queue.status(jid), queue.results(jid)
    return M.merge(the_job, states, docs, timed_out=timed_out,
                   cancelled=cancelled), states


def good(**over):
    base = dict(version=1, task=0, sha256=SHA, files=list(BUCKETS[0]),
                collected=5, executed=5, passed=5, failed=0, skipped=0,
                failed_ids=[])
    base.update(over)
    return json.dumps(base).encode()


def parse(raw, **over):
    kw = dict(task=0, sha256=SHA, files=BUCKETS[0])
    kw.update(over)
    return M.parse_task_result(raw, **kw)


# -- merge table ------------------------------------------------------------

@pytest.mark.parametrize("spec,timed_out,status,code,reason,done,ids", [
    ("delay:0", False, S.PASSED, 79, None, 3, ()),
    ("delay:0,fail:0", False, S.FAILED, 1, None, 3,
     ("a/test_a.py::fake-failure",)),
    ("delay:0,fail:0,fail:2", False, S.FAILED, 1, None, 3,
     ("a/test_a.py::fake-failure", "c/test_d.py::fake-failure")),
    ("delay:0,lost:1", False, S.INCOMPLETE, 70, "report-invalid", 2, ()),
    # acceptance 5: failed ids of valid tasks survive an incomplete verdict
    ("delay:0,fail:0,lost:1", False, S.INCOMPLETE, 70, "report-invalid", 2,
     ("a/test_a.py::fake-failure",)),
    ("delay:0,malformed:1", False, S.INCOMPLETE, 70, "report-invalid", 2, ()),
    ("delay:0,wrong-hash:1", False, S.INCOMPLETE, 70, "report-invalid", 2, ()),
    ("delay:0,wrong-files:2", False, S.INCOMPLETE, 70, "report-invalid", 2, ()),
    ("delay:0,hang:1", False, S.INCOMPLETE, 70, "report-invalid", 2, ()),
    ("delay:0,hang:1", True, S.INCOMPLETE, 70, "execution-timeout", 2, ()),
    ("delay:0,fail:0,hang:1", True, S.INCOMPLETE, 70, "execution-timeout", 2,
     ("a/test_a.py::fake-failure",)),
    # lost is read literally: timed out with only lost tasks is report-invalid
    ("delay:0,lost:0,lost:1,lost:2", True, S.INCOMPLETE, 70, "report-invalid",
     0, ()),
    ("delay:0,lost:0,hang:1", True, S.INCOMPLETE, 70, "execution-timeout", 1,
     ()),
    # a clean run that timed out flag-wise but finished is still a pass
    ("delay:0", True, S.PASSED, 79, None, 3, ()),
])
def test_merge_table(spec, timed_out, status, code, reason, done, ids):
    outcome, _ = run_fake(spec, timed_out=timed_out)
    assert (outcome.status, outcome.exit_code, outcome.reason) == (
        status, code, reason)
    assert outcome.tasks == 3 and outcome.tasks_done == done
    assert outcome.failed_ids == ids


def test_passed_counts_every_executed_test():
    outcome, _ = run_fake("delay:0")
    assert outcome.tests == sum(TESTS)


def test_incomplete_tests_count_only_valid_results():
    outcome, _ = run_fake("delay:0,lost:0")
    assert outcome.tests == TESTS[1] + TESTS[2]


@pytest.mark.parametrize("spec", ["delay:0", "delay:0,fail:0", "delay:0,lost:1",
                                  "delay:0,hang:2"])
def test_cancelled_outranks_everything_and_keeps_valid_results(spec):
    outcome, _ = run_fake(spec, cancelled=True, timed_out=True)
    assert (outcome.status, outcome.exit_code, outcome.reason) == (
        S.CANCELLED, 130, None)
    assert outcome.tasks == 3


def test_cancelled_keeps_failed_ids_from_valid_tasks():
    outcome, _ = run_fake("delay:0,fail:0,hang:1", cancelled=True)
    assert outcome.failed_ids == ("a/test_a.py::fake-failure",)


@pytest.mark.parametrize("states,reason", [
    ((T.RUNNING,), "execution-timeout"),
    ((T.QUEUED,), "execution-timeout"),
    ((T.LOST,), "report-invalid"),
    ((T.LOST, T.RUNNING), "execution-timeout"),
])
def test_frozen_pre_cancel_rule_with_timed_out(states, reason):
    the_job = job(buckets=BUCKETS[:len(states)], tests=TESTS[:len(states)])
    outcome = M.merge(the_job, states, (None,) * len(states), timed_out=True,
                      cancelled=False)
    assert (outcome.status, outcome.exit_code, outcome.reason) == (
        S.INCOMPLETE, 70, reason)


def test_not_timed_out_unfinished_is_report_invalid():
    outcome = M.merge(job(buckets=BUCKETS[:1], tests=TESTS[:1]), (T.RUNNING,),
                      (None,), timed_out=False, cancelled=False)
    assert outcome.reason == "report-invalid"


def test_merge_rejects_length_mismatch():
    with pytest.raises(ValueError):
        M.merge(job(), (T.DONE,), (None,), timed_out=False, cancelled=False)


def test_document_for_a_done_task_must_be_valid_for_that_task():
    # a valid document of task 0 delivered in slot 1 is invalid there
    the_job = job()
    docs = [good(), good(), None]
    outcome = M.merge(the_job, (T.DONE,) * 3, docs, timed_out=False,
                      cancelled=False)
    assert outcome.reason == "report-invalid" and outcome.tasks_done == 1


# -- parse_task_result: one hostile-input table -----------------------------

def test_valid_document_parses():
    result = parse(good())
    assert result == M.TaskResult(
        task=0, sha256=SHA, files=BUCKETS[0], collected=5, executed=5,
        passed=5, failed=0, skipped=0, failed_ids=())


def test_valid_failed_document_parses_with_ids():
    result = parse(good(passed=3, failed=2, failed_ids=["a::x", "a::y"]))
    assert result.failed_ids == ("a::x", "a::y")


def test_valid_with_skips_and_partial_execution():
    result = parse(good(collected=9, executed=5, passed=3, failed=0, skipped=2))
    assert (result.collected, result.executed, result.skipped) == (9, 5, 2)


def _drop(key):
    doc = json.loads(good())
    del doc[key]
    return json.dumps(doc).encode()


HOSTILE = {
    "none": (None, {}),
    "str-not-bytes": (good().decode(), {}),
    "oversized": (good() + b" " * Q.MAX_RESULT_BYTES, {}),
    "not-json": (b"{malformed", {}),
    "empty": (b"", {}),
    "bad-utf8": (b"\xff\xfe", {}),
    "json-array": (b"[]", {}),
    "json-null": (b"null", {}),
    "nan": (good().replace(b'"collected": 5', b'"collected": NaN'), {}),
    "deep-nesting": (b"[" * 200_000, {}),
    "extra-key": (good(extra=1), {}),
    "missing-key": (_drop("skipped"), {}),
    "missing-failed-ids": (_drop("failed_ids"), {}),
    "bool-count": (good(passed=True, collected=1, executed=1), {}),
    "float-count": (good(passed=5.0), {}),
    "str-count": (good(passed="5"), {}),
    "negative-count": (good(skipped=-1, passed=6), {}),
    "sum-mismatch": (good(passed=4), {}),
    "executed-over-collected": (good(collected=4), {}),
    "collected-zero": (good(collected=0, executed=0, passed=0), {}),
    "wrong-version": (good(version=2), {}),
    "bool-version": (good(version=True), {}),
    "wrong-task": (good(task=1), {}),
    "bool-task": (good(task=False), {}),
    "wrong-sha": (good(sha256="0" * 64), {}),
    "files-reordered": (good(files=list(reversed(BUCKETS[0]))), {}),
    "files-extra": (good(files=list(BUCKETS[0]) + ["z.py"]), {}),
    "files-not-list": (good(files="a/test_a.py"), {}),
    "ids-count-mismatch": (good(passed=4, failed=1, failed_ids=[]), {}),
    "ids-too-many": (good(failed_ids=["x"]), {}),
    "ids-non-str": (good(passed=4, failed=1, failed_ids=[7]), {}),
    "ids-empty-str": (good(passed=4, failed=1, failed_ids=[""]), {}),
    "ids-too-long": (good(passed=4, failed=1, failed_ids=["x" * 4097]), {}),
    "ids-not-list": (good(passed=4, failed=1, failed_ids="x"), {}),
}


@pytest.mark.parametrize("name", sorted(HOSTILE))
def test_hostile_documents_are_rejected(name):
    raw, over = HOSTILE[name]
    assert parse(raw, **over) is None


def test_id_length_boundary_is_accepted():
    assert parse(good(passed=4, failed=1, failed_ids=["x" * 4096])) is not None


def test_size_boundary():
    pad = Q.MAX_RESULT_BYTES - len(good())
    assert parse(good() + b" " * pad) is not None
    assert parse(good() + b" " * (pad + 1)) is None


# -- RemoteOutcome ----------------------------------------------------------

def outcome(**over):
    base = dict(status=S.PASSED, exit_code=79, reason=None, tasks=3,
                tasks_done=3, tests=9, failed_ids=())
    base.update(over)
    return M.RemoteOutcome(**base)


@pytest.mark.parametrize("status,code,reason", [
    (S.PASSED, 79, None), (S.FAILED, 1, None), (S.CANCELLED, 130, None),
    (S.INCOMPLETE, 70, "report-invalid"), (S.INCOMPLETE, 70, "execution-timeout"),
    (S.INCOMPLETE, 70, "changed-during-run"),
])
def test_allowed_combinations(status, code, reason):
    ids = ("a::x",) if status is S.FAILED else ()
    done = 3 if status in (S.PASSED, S.FAILED) else 1
    assert outcome(status=status, exit_code=code, reason=reason,
                   failed_ids=ids, tasks_done=done)


def test_empty_suite_outcome():
    empty = outcome(status=S.FAILED, exit_code=5, tasks=0, tasks_done=0, tests=0)
    assert M.decide_next(empty).reason == M.NO_TEST_FILES_REASON


@pytest.mark.parametrize("over", [
    dict(status=S.PASSED, exit_code=1), dict(status=S.FAILED, exit_code=79),
    dict(status=S.PASSED, exit_code=0), dict(status=S.NOT_RUN, exit_code=79),
    dict(status=S.NO_TESTS_NEEDED, exit_code=0),
    dict(status=S.INCOMPLETE, exit_code=79, reason="report-invalid"),
    dict(status=S.CANCELLED, exit_code=70),
    dict(status=S.INCOMPLETE, exit_code=70, reason=None),
    dict(status=S.INCOMPLETE, exit_code=70, reason="other"),
    dict(reason="report-invalid"),
    dict(status=S.CANCELLED, exit_code=130, reason="execution-timeout"),
    dict(tasks_done=4), dict(tasks=-1), dict(tests=-1), dict(tasks=True),
    dict(failed_ids=("a",)), dict(failed_ids=["a"]), dict(tasks_done=2),
    dict(status=S.FAILED, exit_code=5, tasks=3),
    dict(status=S.FAILED, exit_code=5, tasks=0, tasks_done=0, tests=0,
         failed_ids=("a",)),
    dict(status=S.PASSED, exit_code=79, tasks=0, tasks_done=0),
    dict(status=S.FAILED, exit_code=1, tasks=0, tasks_done=0,
         failed_ids=("x",)),
    dict(status=S.INCOMPLETE, exit_code=70, reason="report-invalid",
         tasks=0, tasks_done=0),
    dict(status=S.CANCELLED, exit_code=130, tasks=0, tasks_done=0),
    dict(status="passed"), dict(exit_code=True),
])
def test_outcome_rejects_disallowed(over):
    with pytest.raises((ValueError, TypeError)):
        outcome(**over)


def test_outcome_has_no_serializer_and_is_not_a_run_result():
    for name in ("to_dict", "as_dict", "__json__", "to_json", "asdict"):
        assert not hasattr(M.RemoteOutcome, name)
    assert not isinstance(outcome(), C.RunResult)
    assert not hasattr(C, "RemoteOutcome")


def test_outcome_is_frozen():
    with pytest.raises(AttributeError):
        outcome().exit_code = 1  # type: ignore[misc]


# -- decide_next ------------------------------------------------------------

@pytest.mark.parametrize("kw,reason", [
    (dict(), "simulated passed: the code was not tested"),
    (dict(status=S.FAILED, exit_code=1, failed_ids=("a::x",)),
     "simulated failed: the code was not tested"),
    (dict(status=S.INCOMPLETE, exit_code=70, reason="report-invalid",
          tasks_done=1),
     "simulated incomplete: the code was not tested"),
    (dict(status=S.INCOMPLETE, exit_code=70, reason="changed-during-run",
          tasks_done=0),
     "simulated incomplete: the code was not tested"),
    (dict(status=S.CANCELLED, exit_code=130, tasks_done=1),
     "simulated cancelled: the code was not tested"),
    (dict(status=S.FAILED, exit_code=5, tasks=0, tasks_done=0, tests=0),
     "simulated: no test files found"),
])
def test_decide_next_is_always_report_without_command(kw, reason):
    action = M.decide_next(outcome(**kw))
    assert action.action is C.NextActionKind.REPORT
    assert action.command is None
    assert action.reason == reason
    assert len(action.reason) <= C.NEXT_REASON_MAX_CHARS


def test_constants():
    assert (M.EXIT_SIMULATED_PASS, M.EXIT_NO_TESTS) == (79, 5)
    assert M.NOT_TESTED == "the code was not tested"
    assert M.REASONS == {"report-invalid", "execution-timeout",
                         "changed-during-run"}


# -- worst_exit (D14) -------------------------------------------------------

@pytest.mark.parametrize("codes,expected", [
    ([], 0), ([0], 0), ([79], 79), ([0, 79], 79), ([79, 1], 1),
    ([1, 70], 70), ([70, 130, 1], 130), ([79, 5], 5), ([79, 2, 75], 2),
    ([75, 2], 75), ([0, 124, 79], 124), ([5, 1], 1), ([5, 70], 70),
    ([0, 0], 0), ([2, 79, 130], 130), ([79, 79, 3], 3),
])
def test_worst_exit(codes, expected):
    assert M.worst_exit(codes) == expected
