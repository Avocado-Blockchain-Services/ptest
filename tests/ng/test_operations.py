"""Task11 guarded command execution acceptance fixtures."""
from __future__ import annotations

import json
import os
import select
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

import support
from ptest import contracts as C, config as config_api, operations, platform, scheduler, storage


_COMMAND_FIXTURE = Path(__file__).parent / "fixtures" / "command" / "command.py"
_GUARD_FAULTS = _COMMAND_FIXTURE.with_name("guard_faults.py")


def _command_project(case, domain, *, args=(), full_args=()):
    root = case.project(domain, kind="command")
    shutil.copy2(_COMMAND_FIXTURE, root / "command.py")
    project_id = (root / ".ptest.toml").read_text(encoding="utf-8").split(
        'project_id = "', 1
    )[1].split('"', 1)[0]
    config = (
        "version = 1\n"
        f'project_id = "{project_id}"\n'
        "[runner]\n"
        f"launcher = {json.dumps([sys.executable, 'command.py'])}\n"
        f"args = {json.dumps(list(args))}\n"
        f"full_args = {json.dumps(list(full_args))}\n"
        'kind = "command"\n'
        'lifecycle = "cooperative-process-group"\n'
    )
    (root / ".ptest.toml").write_text(config, encoding="utf-8")
    return root


def _run_data(completed):
    assert completed.result is not None
    assert completed.result["kind"] == "run"
    assert completed.result["error"] is None
    return completed.result["data"]


def test_generic_command_full_retains_selection_disabled_plan_reason(case):
    request = C.RunRequest(mode=C.Mode.FULL)

    plan = operations._plan(request)

    assert plan.execution == "full"
    assert plan.reasons == (C.Reason(
        code="selection-disabled",
        message="command profiles execute the configured full gate",
    ),)


def test_shadow_report_and_guard_exit_codes_must_match():
    evidence = C.AttemptEvidence(
        attempt_id="a001",
        result=C.AttemptResult(
            attempt_id="a001", phase="execution", status=C.Status.PASSED,
            raw_exit_code=0, final_exit_code=0, inventory_complete=True),
        inventory=None, terminal_complete=True, parallel_identity=False,
        runtime_identity=None,
    )
    assert operations._shadow_report_matches_guard(evidence, 0)
    assert not operations._shadow_report_matches_guard(evidence, 1)
    mismatched = replace(evidence, result=replace(evidence.result,
                                                    final_exit_code=1))
    assert not operations._shadow_report_matches_guard(mismatched, 0)


def test_shadow_public_outcome_preserves_raw_first_failure_and_redacts_values():
    outcome = operations._shadow_outcome(raw_codes=(0, 23), gate_count=2)
    assert outcome == (C.Status.FAILED, 23, "runner", None, 23)
    assert all(token not in json.dumps(outcome, default=str)
               for token in ("PTEST_", "--cov", "secret"))


def test_shadow_guard_problem_cannot_be_reported_as_a_pass():
    problem = C.Problem(
        code="ownership-uncertain", message="live descendants", phase="guard")
    outcome = operations._shadow_outcome(
        raw_codes=(0, 0), gate_count=2, guard_problem=problem)
    assert outcome[0:3] == (C.Status.INCOMPLETE, 70, "ptest")


def test_pytest_full_plan_is_the_only_early_full_plan_without_generic_reason(case):
    request = C.RunRequest(mode=C.Mode.FULL)

    plan = operations._plan(request, C.RunnerKind.PYTEST)

    assert plan.execution == "full"
    assert plan.reasons == ()


def test_command_success_preserves_literal_argv_and_streams(case):
    domain = case.domain()
    tokens = ("space value", "quoted 'value'", "--looks-like-a-flag", "$(not shell)", "界")
    root = _command_project(case, domain, args=("literal", *tokens))

    completed = case.invoke(domain, root, timeout=20)

    assert completed.code == 0
    assert json.loads(completed.stdout) == list(tokens)
    # The runner wrote nothing: stderr carries only ptest's own status lines.
    assert completed.stderr.decode().splitlines()
    assert all(line.startswith("ptest:") for line in
               completed.stderr.decode().splitlines())
    result = _run_data(completed)
    assert result["status"] == "passed"
    assert result["runner_exit_code"] == 0
    assert result["counts"] is None
    assert result["full_gate_eligible"] is False
    assert result["baseline_published"] is False
    assert all(token not in json.dumps(result) for token in tokens)


def test_command_preserves_stdout_and_stderr_bytes(case):
    domain = case.domain()
    root = _command_project(case, domain, args=("streams",))

    completed = case.invoke(domain, root, timeout=20)

    assert completed.code == 0
    assert completed.stdout == b"literal stdout\n"
    # Runner bytes stream through untouched next to ptest's own status lines.
    assert b"literal stderr\n" in completed.stderr
    assert all(line in ("literal stderr",) or line.startswith("ptest:")
               for line in completed.stderr.decode().splitlines())


@pytest.mark.parametrize("raw, expected", [(23, 23), ("signal", 143)])
def test_command_failure_preserves_native_exit_precedence(case, raw, expected):
    domain = case.domain()
    root = _command_project(case, domain, args=("signal" if raw == "signal" else "exit",))

    completed = case.invoke(domain, root, timeout=20)

    assert completed.code == expected
    result = _run_data(completed)
    assert result["status"] == "failed"
    assert result["runner_exit_code"] == (-15 if raw == "signal" else 23)
    assert result["exit_code"] == expected


def test_native_profiles_are_rejected_before_admission(case):
    domain = case.domain()
    root = case.project(domain, kind="pytest")
    (root / ".ptest.toml").write_text(
        (root / ".ptest.toml").read_text(encoding="utf-8")
        + 'test_roots = ["tests"]\n',
        encoding="utf-8",
    )

    # Bare `ptest` now routes through the impact graph; the AUTOMATIC
    # (native-profile) engine stays reachable via --shadow.
    completed = case.invoke(domain, root, "--shadow", timeout=20)

    assert completed.code == 2
    assert b"unsupported-capability" in completed.stderr
    assert completed.result is None


def test_command_scope_appends_literal_tail_and_excludes_full_args(case):
    domain = case.domain()
    root = _command_project(case, domain, full_args=("exit",))

    completed = case.invoke(domain, root, "--", "literal", "--full", "界", timeout=20)

    assert completed.code == 0
    assert json.loads(completed.stdout) == ["--full", "界"]
    result = _run_data(completed)
    assert result["plan"]["execution"] == "scoped"


def test_command_completion_releases_exclusive_lease(case):
    domain = case.domain()
    root = _command_project(case, domain, args=("literal", "done"))

    completed = case.invoke(domain, root, timeout=20)

    assert completed.code == 0
    leases = scheduler.reconcile(domain)
    assert len(leases) == 1
    assert leases[0].state.value == "RELEASED"


def _execute(root, domain, *, mode=C.Mode.FULL, **options):
    config = config_api.resolve_config(root).config
    return operations.execute(domain, config, C.RunRequest(mode=mode, **options))


def _git_command_project(case, domain, *, args=()):
    root = _command_project(case, domain, args=args)
    (root / "runtime-input.txt").write_text("original input")
    (root / ".gitignore").write_text("ignored-input.txt\n")
    support.init_git_repo(root)
    return root


def _guard_fault(monkeypatch, mode):
    monkeypatch.setenv("TEST_GUARD_FAULT", mode)
    monkeypatch.setattr(operations, "_GUARD_SCRIPT",
                        f"exec(compile(open({_GUARD_FAULTS.as_posix()!r}).read(), 'guard_faults', 'exec'))")


def _follower(case, domain):
    root = case.project(domain)
    config = config_api.resolve_config(root).config
    return scheduler.enqueue(domain, C.AdmissionRequest(
        run_id=os.urandom(16).hex(), checkout=operations._checkout(config),
        owner=platform.process_identity(os.getpid()), slots=1, exclusive=True,
        fixture=True, deadline=time.monotonic() + 30))


@pytest.mark.parametrize("code", [1, 2])
def test_command_native_failure_codes(case, code):
    domain = case.domain()
    root = _command_project(case, domain, args=("exit", str(code)))
    # Trivial native command, but the budget covers child interpreter
    # startup plus admission under machine load, not the instant command.
    completed = case.invoke(domain, root, timeout=30)
    assert completed.code == code
    assert _run_data(completed)["runner_exit_code"] == code


def test_command_missing_executable_is_failed_127(case):
    domain = case.domain()
    root = _command_project(case, domain)
    config = config_api.resolve_config(root).config
    config = replace(config, runner=replace(config.runner, launcher=("/missing/ptest-runner",)))
    result = operations.execute(domain, config, C.RunRequest(mode=C.Mode.FULL))
    assert (result.status, result.exit_code, result.runner_exit_code) == (C.Status.FAILED, 127, None)
    assert any(reason.code == "missing-executable" for reason in result.reasons)


def test_command_unchanged_source_preserves_runner_result_and_records_snapshots(case):
    domain = case.domain()
    root = _git_command_project(case, domain, args=("exit", "0"))

    result = _execute(root, domain)

    assert (result.status, result.exit_code, result.runner_exit_code) == (C.Status.PASSED, 0, 0)
    assert result.input_before.digest is not None
    assert result.input_before.digest == result.input_after.digest
    assert result.input_before.clean and result.input_after.clean
    assert result.input_before.files == result.input_after.files
    assert result.input_before.compatibility is result.input_after.compatibility is None
    assert result.source_valid is False
    assert any(reason.code == "unknown-input" for reason in result.limitations)
    assert result.baseline_published is False
    assert result.full_gate_eligible is False


@pytest.mark.parametrize("mode, raw, status, final", [
    (C.Mode.FULL, 0, C.Status.INCOMPLETE, 70),
    (C.Mode.FULL, 23, C.Status.INCOMPLETE, 23),
    (C.Mode.AUTOMATIC, 0, C.Status.INCOMPLETE, 70),
    (C.Mode.SCOPED, 0, C.Status.PASSED, 0),
    (C.Mode.SCOPED, 23, C.Status.FAILED, 23),
])
def test_command_tracked_source_change_preserves_mode_exit_contract(case, mode, raw, status, final):
    domain = case.domain()
    root = _git_command_project(case, domain, args=("modify-exit", "runtime-input.txt", str(raw)))

    result = _execute(root, domain, mode=mode, result_path="result.json")

    assert (result.status, result.exit_code, result.runner_exit_code) == (status, final, raw)
    assert result.exit_origin == ("ptest" if final == 70 else "runner")
    assert result.input_before.digest is not None and result.input_after.digest is not None
    assert result.input_before.digest != result.input_after.digest
    assert (root / "runtime-input.txt").read_text() == "runner modification"
    assert result.source_valid is False
    assert result.full_gate_eligible is False
    assert result.baseline_published is False
    assert result.attempts[0].status is status
    assert result.attempts[0].raw_exit_code == raw
    assert result.attempts[0].final_exit_code == final
    assert result.attempts[0].source_valid is False
    changed_reason = next(reason for reason in result.reasons
                          if reason.code == "changed-during-run")
    assert changed_reason.paths == ()
    assert "tracked" in changed_reason.message
    assert "runtime-input.txt" not in changed_reason.message
    assert "runner modification" not in changed_reason.message
    assert len(changed_reason.message) < 256
    exported = json.loads((root / "result.json").read_text())["data"]
    assert exported["status"] == status.value
    assert exported["runner_exit_code"] == raw
    assert exported["exit_code"] == final
    assert exported["source_valid"] is exported["full_gate_eligible"] is exported["baseline_published"] is False
    assert scheduler.reconcile(domain)[0].state is C.LeaseState.RELEASED


def test_command_gitignored_modification_does_not_invalidate_the_run(case):
    """Gitignored paths are output (logs, coverage data), not source."""
    domain = case.domain()
    root = _git_command_project(case, domain, args=("modify-exit", "ignored-input.txt", "0"))
    (root / "ignored-input.txt").write_text("before")

    result = _execute(root, domain)

    assert (result.status, result.exit_code) == (C.Status.PASSED, 0)
    assert not any(reason.code == "changed-during-run" for reason in result.reasons)


@pytest.mark.parametrize("path_class", ["untracked"])
def test_command_changed_path_class_evidence_excludes_paths_and_content(case, path_class):
    domain = case.domain()
    path = f"{path_class}-input.txt"
    root = _git_command_project(case, domain, args=("modify-exit", path, "0"))
    # An unrelated dirty tracked file must not appear in changed-during-run classes.
    (root / "runtime-input.txt").write_text("prior edit")
    (root / path).write_text("before")

    result = _execute(root, domain)

    assert (result.status, result.exit_code) == (C.Status.INCOMPLETE, 70)
    reason = next(reason for reason in result.reasons if reason.code == "changed-during-run")
    assert path_class in reason.message
    assert "classes: tracked" not in reason.message
    assert reason.paths == ()
    assert path not in reason.message and "runner modification" not in reason.message
    assert len(reason.message) < 256


@pytest.mark.parametrize("raw, final", [(0, 70), (23, 23)])
def test_command_known_to_unknown_source_cannot_pass_full_gate(case, raw, final):
    domain = case.domain()
    root = _git_command_project(case, domain, args=("modify-mode-exit", "runtime-input.txt", str(raw)))

    result = _execute(root, domain)

    assert result.input_before.digest is not None
    assert result.input_after.digest is None
    assert (result.status, result.exit_code, result.runner_exit_code) == (C.Status.INCOMPLETE, final, raw)
    assert result.exit_origin == ("ptest" if raw == 0 else "runner")
    assert result.source_valid is result.full_gate_eligible is result.baseline_published is False
    reason = next(reason for reason in result.reasons if reason.code == "unknown-input")
    assert reason.paths == () and "runtime-input.txt" not in reason.message
    assert any(reason.code == "unknown-input" for reason in result.limitations)
    assert scheduler.reconcile(domain)[0].state is C.LeaseState.RELEASED


def test_command_unknown_snapshot_is_not_source_valid_or_gate_eligible(case):
    domain = case.domain()
    root = _command_project(case, domain, args=("exit", "0"))

    result = _execute(root, domain)

    assert (result.status, result.exit_code, result.runner_exit_code) == (C.Status.PASSED, 0, 0)
    assert result.source_valid is False
    assert result.full_gate_eligible is False
    assert result.baseline_published is False
    assert result.input_before.digest is None
    assert result.input_after.digest is None
    assert any(reason.code == "unknown-input" for reason in result.limitations)


def _pytest_project(case, domain, *, workers=1):
    root = case.project(domain, kind="pytest")
    project_id = (root / ".ptest.toml").read_text(encoding="utf-8").split(
        'project_id = "', 1)[1].split('"', 1)[0]
    (root / "tests").mkdir(exist_ok=True)
    (root / "tests" / "test_native.py").write_text("def test_body():\n    assert True\n")
    (root / ".ptest.toml").write_text(
        "version = 1\n"
        f'project_id = "{project_id}"\n'
        "[runner]\n"
        'kind = "pytest"\n'
        f"launcher = {json.dumps([sys.executable])}\n"
        'args = ["-q"]\n'
        "full_args = []\n"
        'test_roots = ["tests"]\n'
        f"workers = {workers}\n"
        'lifecycle = "cooperative-process-group"\n',
        encoding="utf-8",
    )
    return root


def _git_pytest_project(case, domain):
    root = _pytest_project(case, domain)
    config_path = root / ".ptest.toml"
    config_path.write_text(config_path.read_text().replace(
        'args = ["-q"]', 'args = ["-q", "-p", "no:xdist"]'))
    (root / "pytest.ini").write_text("[pytest]\ncache_dir = .pytest_cache\n")
    support.init_git_repo(root)
    return root


def test_pytest_full_missing_source_evidence_is_incomplete_while_command_full_passes(case):
    """Required native identity stops at a001; command full keeps its semantics."""
    domain = case.domain()
    command_root = _command_project(case, domain, args=("exit", "0"))
    command_result = _execute(command_root, domain)
    assert (command_result.status, command_result.exit_code,
            command_result.runner_exit_code) == (C.Status.PASSED, 0, 0)

    pytest_root = _pytest_project(case, domain)
    pytest_result = _execute(pytest_root, domain)

    assert pytest_result.input_before.digest is None
    assert (pytest_result.status, pytest_result.exit_code,
            pytest_result.runner_exit_code) == (C.Status.INCOMPLETE, 70, None)
    assert pytest_result.exit_origin == "ptest"
    assert pytest_result.source_valid is False
    assert pytest_result.full_gate_eligible is False
    assert any(reason.code == "unknown-input" for reason in pytest_result.reasons)
    assert pytest_result.attempts[0].status is C.Status.NOT_RUN
    assert pytest_result.attempts[0].raw_exit_code is None
    assert pytest_result.attempts[0].final_exit_code is None
    assert pytest_result.attempts[0].inventory_complete is False


def test_pytest_full_equal_execution_only_digests_pass_despite_missing_compatibility(case):
    """Equal full-policy digests carry the native outcome; compatibility alone never blocks."""
    domain = case.domain()
    root = _git_pytest_project(case, domain)
    assert 'args = ["-q", "-p", "no:xdist"]' in (root / ".ptest.toml").read_text()

    result = _execute(root, domain)

    assert (result.status, result.exit_code, result.runner_exit_code) == (C.Status.PASSED, 0, 0)
    assert result.exit_origin == "runner"
    assert result.input_before.digest is not None
    assert result.input_before.digest == result.input_after.digest
    assert result.input_before.compatibility is None
    assert result.source_valid is False
    assert result.full_gate_eligible is False
    assert result.baseline_published is False
    assert result.counts is None
    assert any("execution-only" in reason.message for reason in result.limitations)
    assert any("inventory is not complete" in reason.message for reason in result.limitations)
    assert result.attempts[0].inventory_complete is False
    assert scheduler.reconcile(domain)[0].state is C.LeaseState.RELEASED


def test_source_capture_follows_queue_changes_and_precedes_guard_finalization(case, monkeypatch):
    domain = case.domain()
    blocker = _follower(case, domain)
    assert scheduler.poll(domain, blocker).state is C.LeaseState.GRANTED
    root = _git_command_project(case, domain, args=("exit", "0"))
    events, snapshots = [], []
    poll, ensure = scheduler.poll, operations.source.ensure_fingerprint_key
    capture, run_guard = operations.source.snapshot, operations._run_guard
    begin, finish = scheduler.begin_finalization, scheduler.finish

    def queued_edit(*args):
        state = poll(*args)
        if state.state is C.LeaseState.QUEUED:
            assert not events
            assert not (domain.root / "input-hmac.key").exists()
            (root / "runtime-input.txt").write_text("edited while queued")
            events.append("queued-edit")
            assert scheduler.cancel_pending(domain, blocker, platform.process_identity(os.getpid()))
        return state

    def admitted_key(*args):
        assert events == ["queued-edit"]
        leases = scheduler.reconcile(domain)
        assert sum(lease.state is C.LeaseState.GRANTED for lease in leases) == 1
        events.append("key")
        return ensure(*args)

    def observed_capture(*args, **kwargs):
        expected_events = (
            ["queued-edit", "key"] if not snapshots
            else ["queued-edit", "key", "before"] if len(snapshots) == 1
            else ["queued-edit", "key", "before", "gate", "guard-reaped"]
        )
        assert events == expected_events
        assert (root / "runtime-input.txt").read_text() == "edited while queued"
        leases = scheduler.reconcile(domain)
        expected_state = (
            C.LeaseState.GRANTED if not snapshots
            else C.LeaseState.RUNNING if len(snapshots) == 1
            else C.LeaseState.DRAINING)
        assert any(lease.state is expected_state for lease in leases)
        snapshot = capture(*args, **kwargs)
        snapshots.append(snapshot)
        events.append(("before" if len(snapshots) == 1
                       else "gate" if len(snapshots) == 2 else "after"))
        return snapshot

    def observed_guard(*args):
        assert events[-1] == "before"
        result = run_guard(*args)
        frames = result[1]
        assert frames.registered and frames.phase and frames.facts and frames.draining and frames.eof
        assert frames.invalid is None
        events.append("guard-reaped")
        return result

    def observed_begin(*args):
        assert events[-1] == "after" and len(snapshots) == 3
        events.append("finalization")
        return begin(*args)

    def observed_finish(*args):
        assert events[-1] == "finalization"
        exported = json.loads((root / "result.json").read_text())["data"]
        assert args[-1].source_valid is exported["source_valid"] is False
        assert exported["status"] == "passed"
        events.append("exported-finish")
        return finish(*args)

    monkeypatch.setattr(scheduler, "poll", queued_edit)
    monkeypatch.setattr(operations.source, "ensure_fingerprint_key", admitted_key)
    monkeypatch.setattr(operations.source, "snapshot", observed_capture)
    monkeypatch.setattr(operations, "_run_guard", observed_guard)
    monkeypatch.setattr(scheduler, "begin_finalization", observed_begin)
    monkeypatch.setattr(scheduler, "finish", observed_finish)

    result = _execute(root, domain, result_path="result.json")

    assert result.exit_code == 0
    assert result.input_before is snapshots[0] and result.input_after is snapshots[2]
    assert result.input_before.digest is not None
    assert result.input_before.digest == result.input_after.digest
    assert events == ["queued-edit", "key", "before", "gate",
                      "guard-reaped", "after", "finalization",
                      "exported-finish"]


def test_cancellation_during_source_capture_revokes_grant_without_guard_launch(case, monkeypatch):
    domain = case.domain()
    root = _git_command_project(case, domain, args=("marker", "launch-marker"))
    capture = operations.source.snapshot
    launches = []
    launch = operations._launch_guard

    def capture_and_cancel(*args, **kwargs):
        result = capture(*args, **kwargs)
        signal.raise_signal(signal.SIGTERM)
        return result

    def observed_launch(*args):
        launches.append(True)
        return launch(*args)

    monkeypatch.setattr(operations.source, "snapshot", capture_and_cancel)
    monkeypatch.setattr(operations, "_launch_guard", observed_launch)

    result = _execute(root, domain)

    assert (result.status, result.exit_code, result.runner_exit_code) == (C.Status.CANCELLED, 143, None)
    assert not launches
    assert not (root / "launch-marker").exists()
    assert scheduler.reconcile(domain)[0].state is C.LeaseState.CANCELLED


def test_attempt_gate_blocks_launch_when_source_changed_after_admission(
        case, monkeypatch):
    domain = case.domain()
    root = _git_command_project(
        case, domain, args=("marker", "launch-marker"))
    run_guard = operations._run_guard

    def edit_before_ready(*args, **kwargs):
        (root / "runtime-input.txt").write_text("changed before ready")
        return run_guard(*args, **kwargs)

    monkeypatch.setattr(operations, "_run_guard", edit_before_ready)
    result = _execute(root, domain)

    assert (result.status, result.exit_code, result.runner_exit_code) == (
        C.Status.INCOMPLETE, 70, None)
    assert result.source_valid is False
    assert len(result.attempts) == 1
    assert result.attempts[0].status is C.Status.NOT_RUN
    assert result.attempts[0].raw_exit_code is None
    assert result.attempts[0].final_exit_code is None
    assert result.attempts[0].timings is None
    assert not (root / "launch-marker").exists()
    assert any(reason.code == "changed-during-run" for reason in result.reasons)
    assert scheduler.reconcile(domain)[0].state is C.LeaseState.RELEASED


def test_pytest_unknown_identity_stops_at_first_gate_without_launch(case):
    domain = case.domain()
    root = _pytest_project(case, domain)
    marker = root / "native-launched"
    (root / "tests" / "test_native.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('launched')\n"
        "def test_body():\n"
        "    assert True\n"
    )

    result = _execute(root, domain)

    assert not marker.exists()
    assert (result.status, result.exit_code, result.runner_exit_code) == (
        C.Status.INCOMPLETE, 70, None)
    assert result.source_valid is False
    assert result.attempts[0].status is C.Status.NOT_RUN
    assert result.attempts[0].raw_exit_code is None
    assert result.attempts[0].final_exit_code is None
    assert result.attempts[0].timings is None
    assert any(reason.code == "unknown-input" for reason in result.reasons)
    assert scheduler.reconcile(domain)[0].state is C.LeaseState.RELEASED


@pytest.mark.parametrize("boundary", ["ensure_fingerprint_key", "snapshot"])
@pytest.mark.parametrize("failure", [RuntimeError, KeyboardInterrupt])
def test_unexpected_source_capture_failure_cannot_strand_granted_lease(case, monkeypatch, boundary, failure):
    domain = case.domain()
    root = _command_project(case, domain, args=("marker", "launch-marker"))

    def fail(*args, **kwargs):
        raise failure("injected capture failure")

    monkeypatch.setattr(operations.source, boundary, fail)
    with pytest.raises(failure, match="injected capture failure"):
        _execute(root, domain)

    assert not (root / "launch-marker").exists()
    assert scheduler.reconcile(domain)[0].state is C.LeaseState.CANCELLED


def test_command_from_subdirectory_uses_project_root(case):
    domain = case.domain()
    root = _command_project(case, domain, args=("cwd",))
    child = root / "nested"
    child.mkdir()
    # Trivial native command; the budget covers child startup plus
    # admission under machine load, not the instant command itself.
    completed = case.invoke(domain, child, timeout=30)
    assert completed.code == 0
    assert completed.stdout.decode().strip() == str(root)
    exports = list(root.glob("ptest-result-*.json"))
    assert len(exports) == 1
    assert json.loads(exports[0].read_text())["data"]["status"] == "passed"


@pytest.mark.parametrize("code", [0, 23])
def test_export_collision_preserves_native_exit_and_existing_file(case, code):
    domain = case.domain()
    root = _command_project(case, domain, args=("exit", str(code)))
    target = root / "result.json"
    target.write_bytes(b"user-owned sentinel")
    # Trivial native command; the budget covers child startup plus
    # admission under machine load, not the instant command itself.
    completed = case.invoke(domain, root, "--result-json", "result.json", timeout=30)
    assert completed.code == (70 if code == 0 else code)
    assert target.read_bytes() == b"user-owned sentinel"


def test_normal_command_has_no_probe_attempt_timeout(case, monkeypatch):
    domain = case.domain()
    root = _command_project(case, domain, args=("exit", "0"))
    _guard_fault(monkeypatch, "bounded-attempt")
    result = _execute(root, domain)
    assert (result.status, result.exit_code) == (C.Status.PASSED, 0)


@pytest.mark.parametrize("problem, raw, expected", [
    ("execution-timeout", "none", 70), ("execution-timeout", "0", 70),
    ("execution-timeout", "-15", 70), ("execution-timeout", "23", 23),
    ("control-unavailable", "0", 70),
    ("missing-executable", "0", 70),
])
def test_guard_problem_cannot_be_pass_signal_or_missing_executable(case, monkeypatch, problem, raw, expected):
    domain = case.domain()
    root = _command_project(case, domain, args=("exit", "0"))
    _guard_fault(monkeypatch, f"problem:{problem}:{raw}")
    result = _execute(root, domain)
    assert (result.status, result.exit_code) == (C.Status.INCOMPLETE, expected)
    assert result.runner_exit_code == (None if raw == "none" else int(raw))
    assert result.exit_origin == ("runner" if expected == 23 else "ptest")
    assert result.signal is None


def test_guard_problem_reason_names_actual_cause(case, monkeypatch):
    """An ownership/lease guard failure names its cause, never a deadline."""
    domain = case.domain()
    root = _command_project(case, domain, args=("exit", "0"))
    _guard_fault(monkeypatch, "problem:ownership-uncertain:0")
    result = _execute(root, domain)
    assert (result.status, result.exit_code) == (C.Status.INCOMPLETE, 70)
    assert any(reason.code == "ownership-uncertain"
               and reason.message == "injected guard failure"
               for reason in result.reasons)
    assert not any("exceeded its deadline" in reason.message
                   for reason in result.reasons)


@pytest.mark.parametrize("raw, expected", [(0, 130), (1, 1), (2, 2), (-15, 143)])
def test_runner_nonzero_precedes_cooperative_cancel(case, monkeypatch, raw, expected):
    domain = case.domain()
    args = ("signal",) if raw < 0 else ("exit", str(raw))
    root = _command_project(case, domain, args=args)
    run_guard = operations._run_guard

    def cancel_after_facts(*args):
        result = run_guard(*args)
        signal.raise_signal(signal.SIGINT)
        return result

    monkeypatch.setattr(operations, "_run_guard", cancel_after_facts)
    result = _execute(root, domain)
    assert result.exit_code == expected
    assert result.runner_exit_code == raw
    assert result.attempts[0].final_exit_code == expected


@pytest.mark.parametrize("boundary", ["begin_finalization", "finish"])
@pytest.mark.parametrize("raw", [0, 23])
def test_finalization_failure_is_incomplete_and_preserves_runner(case, monkeypatch, boundary, raw):
    domain = case.domain()
    root = _command_project(case, domain, args=("exit", str(raw)))

    def fail(*args):
        raise C.Problem(code="ownership-uncertain", message="injected finalization failure", phase="finalization")

    monkeypatch.setattr(scheduler, boundary, fail)
    result = _execute(root, domain, result_path="result.json")
    assert result.status is C.Status.INCOMPLETE
    assert result.exit_code == (70 if raw == 0 else raw)
    assert result.runner_exit_code == raw
    exported = json.loads((root / "result.json").read_text())["data"]
    assert exported["status"] == "incomplete"
    assert exported["exit_code"] == result.exit_code
    assert scheduler.reconcile(domain)[0].state is not C.LeaseState.RELEASED


def test_export_holds_exclusivity_until_proof_and_publication(case, monkeypatch):
    domain = case.domain(slots=2, jobs=2)
    root = _command_project(case, domain, args=("exit", "0"))
    begin, finish = scheduler.begin_finalization, scheduler.finish
    follower = None

    def observe_begin(*args):
        nonlocal follower
        follower = _follower(case, domain)
        assert scheduler.poll(domain, follower).state is C.LeaseState.QUEUED
        return begin(*args)

    def observe_finish(*args):
        assert scheduler.poll(domain, follower).state is C.LeaseState.QUEUED
        data = json.loads((root / "result.json").read_text())["data"]
        assert data["runner_exit_code"] == 0
        assert data["memory_estimate_mb"] is None
        return finish(*args)

    monkeypatch.setattr(scheduler, "begin_finalization", observe_begin)
    monkeypatch.setattr(scheduler, "finish", observe_finish)
    result = _execute(root, domain, result_path="result.json")
    assert result.exit_code == 0
    assert scheduler.poll(domain, follower).state is C.LeaseState.GRANTED


@pytest.mark.parametrize("fault", ["bad-draining", "early-draining", "missing-draining",
                                   "truncated-draining", "killed-before-draining",
                                   "wrong-attempt", "duplicate-facts", "wrong-nonce", "wrong-run"])
def test_invalid_handoff_retains_lease_and_blocks_follower(case, monkeypatch, fault):
    domain = case.domain(slots=2, jobs=2)
    root = _command_project(case, domain, args=("exit", "0"))
    _guard_fault(monkeypatch, fault)
    result = _execute(root, domain)
    assert result.status is C.Status.INCOMPLETE
    assert result.exit_code != 0
    assert scheduler.reconcile(domain)[0].state is not C.LeaseState.RELEASED
    follower = _follower(case, domain)
    assert scheduler.poll(domain, follower).state is C.LeaseState.QUEUED


def test_incomplete_handoff_normalizes_native_signal(case, monkeypatch):
    domain = case.domain()
    root = _command_project(case, domain, args=("signal",))
    _guard_fault(monkeypatch, "missing-draining")
    result = _execute(root, domain)
    assert (result.status, result.exit_code, result.runner_exit_code) == (C.Status.INCOMPLETE, 143, -15)
    assert result.attempts[0].final_exit_code == 143


def test_startup_cancellation_cannot_strand_unregistered_grant(case, monkeypatch):
    domain = case.domain()
    root = _command_project(case, domain, args=("marker", "launch-marker"))
    _guard_fault(monkeypatch, "startup-cancel")
    launch = operations._launch_guard

    def cancel_during_launch(*args):
        signal.raise_signal(signal.SIGINT)
        return launch(*args)

    monkeypatch.setattr(operations, "_launch_guard", cancel_during_launch)
    result = _execute(root, domain)
    assert result.exit_code == 130
    assert result.runner_exit_code is None
    assert not (root / "launch-marker").exists()
    assert scheduler.reconcile(domain)[0].state is C.LeaseState.CANCELLED


@pytest.mark.parametrize("checkpoint", ["queued", "prepared"])
def test_cancel_before_guard_launch_never_starts_work(case, monkeypatch, checkpoint):
    domain = case.domain()
    if checkpoint == "queued":
        blocker = _follower(case, domain)
        assert scheduler.poll(domain, blocker).state is C.LeaseState.GRANTED
    root = _command_project(case, domain, args=("marker", "launch-marker"))
    if checkpoint == "queued":
        poll = scheduler.poll

        def cancel_queued(*args):
            state = poll(*args)
            signal.raise_signal(signal.SIGTERM)
            return state

        monkeypatch.setattr(scheduler, "poll", cancel_queued)
    else:
        adapter = operations.adapter_for(C.RunnerKind.COMMAND)

        def cancel_prepared(*args):
            prepared = adapter.prepare(*args)
            signal.raise_signal(signal.SIGTERM)
            return prepared

        monkeypatch.setattr(operations, "adapter_for", lambda _: replace(adapter, _prepare=cancel_prepared))
    launches = []
    launch = operations._launch_guard

    def observe_launch(*args):
        launches.append(True)
        return launch(*args)

    monkeypatch.setattr(operations, "_launch_guard", observe_launch)
    result = _execute(root, domain)
    assert result.exit_code == 143
    assert not launches
    assert not (root / "launch-marker").exists()


@pytest.mark.parametrize("raw, expected", [(0, 130), (1, 1), (2, 2)])
def test_running_cancellation_preserves_cooperative_child_exit(case, raw, expected):
    domain = case.domain()
    ready_path = domain.root / "ready"
    os.mkfifo(ready_path)
    ready = os.open(ready_path, os.O_RDWR | os.O_NONBLOCK)
    root = _command_project(case, domain, args=("cancel", str(ready_path), str(raw)))

    def cancel_when_ready():
        assert select.select([ready], [], [], 5)[0], "runner readiness watchdog expired"
        assert os.read(ready, 5) == b"ready"
        os.kill(os.getpid(), signal.SIGINT)

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            cancelled = pool.submit(cancel_when_ready)
            result = _execute(root, domain)
            cancelled.result(timeout=5)
    finally:
        os.close(ready)
    assert result.exit_code == expected
    assert result.runner_exit_code == raw
    assert scheduler.reconcile(domain)[0].state is C.LeaseState.RELEASED


@pytest.mark.parametrize("raw, status", [
    (130, C.Status.CANCELLED), (1, C.Status.FAILED), (2, C.Status.FAILED)])
def test_runner_exit_for_the_cancelling_signal_is_cancelled(case, raw, status):
    """R20.18 smoke bug: vitest exits 130 on its own when ptest is Ctrl-C'd.
    That is the cancellation, not a failure (next: must not say fix-failures);
    any other nonzero exit still wins as a failure. The exit code stays raw."""
    domain = case.domain()
    ready_path = domain.root / "ready"
    os.mkfifo(ready_path)
    ready = os.open(ready_path, os.O_RDWR | os.O_NONBLOCK)
    root = _command_project(case, domain, args=("cancel", str(ready_path), str(raw)))

    def cancel_when_ready():
        assert select.select([ready], [], [], 5)[0], "runner readiness watchdog expired"
        assert os.read(ready, 5) == b"ready"
        os.kill(os.getpid(), signal.SIGINT)

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            cancelled = pool.submit(cancel_when_ready)
            result = _execute(root, domain)
            cancelled.result(timeout=5)
    finally:
        os.close(ready)
    assert result.status is status
    assert result.exit_code == raw
    assert result.runner_exit_code == raw


def test_missing_raw_facts_without_launch_problem_cannot_invent_127(case, monkeypatch):
    domain = case.domain()
    root = _command_project(case, domain, args=("exit", "0"))
    _guard_fault(monkeypatch, "missing-raw")
    result = _execute(root, domain)
    assert result.status is C.Status.INCOMPLETE
    assert result.exit_code == 70
    assert result.runner_exit_code is None


@pytest.mark.parametrize("error", [C.Problem(code="control-unavailable", message="launch failed", phase="guard"), OSError("launch failed")])
def test_guard_launch_failure_returns_incomplete_and_revokes_pending_grant(case, monkeypatch, error):
    domain = case.domain()
    root = _command_project(case, domain, args=("marker", "launch-marker"))

    def fail(*args):
        raise error

    monkeypatch.setattr(operations, "_launch_guard", fail)
    result = _execute(root, domain, result_path="result.json")
    assert (result.status, result.exit_code, result.runner_exit_code) == (C.Status.INCOMPLETE, 70, None)
    assert not (root / "launch-marker").exists()
    assert scheduler.reconcile(domain)[0].state is C.LeaseState.CANCELLED
    assert json.loads((root / "result.json").read_text())["data"]["status"] == "incomplete"


def test_guard_launch_forwards_only_doctor_smoke_manifest(case, monkeypatch):
    """The parent-to-guard boundary allowlists the opt-in smoke manifest only.

    The real-repository smoke test reads ``PTEST_DOCTOR_SMOKE_MANIFEST`` from
    its runner environment, and that runner is a grandchild of the invoking
    ``ptest`` process via the guard. A hostile ``PTEST_*`` name set alongside
    it must still be excluded at the same boundary.
    """
    domain = case.domain()
    root = _command_project(case, domain)
    (root / "command.py").write_text(
        "import json, os\n"
        "open('seen-env.json', 'w').write(json.dumps({"
        "'manifest': os.environ.get('PTEST_DOCTOR_SMOKE_MANIFEST'), "
        "'hostile': os.environ.get('PTEST_HOSTILE_PROBE')}))\n",
        encoding="utf-8",
    )
    # Payload only: the manifest path is echoed through the child env and
    # asserted, never opened on disk.
    monkeypatch.setenv("PTEST_DOCTOR_SMOKE_MANIFEST", "/tmp/smoke-manifest.json")
    monkeypatch.setenv("PTEST_HOSTILE_PROBE", "must-not-cross-guard")

    completed = case.invoke(domain, root, timeout=20)

    assert completed.code == 0
    seen = json.loads((root / "seen-env.json").read_text(encoding="utf-8"))
    assert seen["manifest"] == "/tmp/smoke-manifest.json"
    assert seen["hostile"] is None


_SETUP_SCRIPT = (
    "from pathlib import Path\n"
    "Path('node_modules').mkdir(exist_ok=True)\n"
    "with open('order.log', 'a') as log:\n"
    "    log.write('setup\\n')\n"
)


def _install_vitest_entry(root):
    """What `npm install` leaves behind: the entry ptest launches."""
    entry = root / "node_modules" / "vitest" / "vitest.mjs"
    entry.parent.mkdir(parents=True)
    entry.write_text("// fake vitest\n", encoding="utf-8")


def _vitest_project(case, domain, fake_exec_node, *, args=(), full_args=(),
                    setup=False):
    root = case.project(domain, kind="vitest")
    node = str(fake_exec_node(root))
    if not setup:
        _install_vitest_entry(root)
    project_id = (root / ".ptest.toml").read_text(encoding="utf-8").split(
        'project_id = "', 1
    )[1].split('"', 1)[0]
    config = (
        "version = 1\n"
        f'project_id = "{project_id}"\n'
        "[runner]\n"
        f"launcher = {json.dumps([node])}\n"
        f"args = {json.dumps(list(args))}\n"
        f"full_args = {json.dumps(list(full_args))}\n"
        'kind = "vitest"\n'
        'test_roots = ["."]\n'
        "workers = 1\n"
        'lifecycle = "cooperative-process-group"\n'
    )
    if setup:
        (root / "setup.py").write_text(_SETUP_SCRIPT, encoding="utf-8")
        config += (
            "[setup]\n"
            f"argv = {json.dumps([sys.executable, 'setup.py'])}\n"
            'required_paths = ["node_modules"]\n'
            "network = false\n"
            "lifecycle_scripts = false\n"
        )
    (root / ".ptest.toml").write_text(config, encoding="utf-8")
    return root


def _node_record(root: Path) -> dict:
    return json.loads((root / "node-record.json").read_text(encoding="utf-8"))


def test_vitest_without_install_or_setup_is_refused_before_node(case, fake_exec_node):
    """ufo before pnpm install: say what is missing, never a node stack trace."""
    domain = case.domain()
    root = _vitest_project(case, domain, fake_exec_node)
    shutil.rmtree(root / "node_modules")
    (root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")

    completed = case.invoke(domain, root, "--", "src/a.test.ts", timeout=20)

    assert completed.code == 2
    assert b"vitest is not installed" in completed.stderr
    assert b"pnpm install --frozen-lockfile" in completed.stderr
    assert not (root / "node-record.json").exists()


def test_vitest_scoped_executes_literal_exclusive_command(case, fake_exec_node):
    domain = case.domain()
    root = _vitest_project(case, domain, fake_exec_node)

    completed = case.invoke(domain, root, "--", "src/a.test.ts", timeout=20)

    assert completed.code == 0
    record = _node_record(root)
    assert record["argv"][0] == str(root / "node")
    assert record["argv"][1:] == ["node_modules/vitest/vitest.mjs", "run", "src/a.test.ts"]
    assert record["cwd"] == str(root)
    result = _run_data(completed)
    assert result["status"] == "passed"
    assert result["runner_exit_code"] == 0
    assert result["plan"]["execution"] == "scoped"


def test_vitest_failure_preserves_native_exit(case, fake_exec_node):
    domain = case.domain()
    root = _vitest_project(case, domain, fake_exec_node)
    (root / "node-exit").write_text("1", encoding="utf-8")

    completed = case.invoke(domain, root, "--", "src/a.test.ts", timeout=20)

    assert completed.code == 1
    result = _run_data(completed)
    assert result["status"] == "failed"
    assert result["runner_exit_code"] == 1


def test_vitest_full_appends_full_args(case, fake_exec_node):
    domain = case.domain()
    root = _vitest_project(case, domain, fake_exec_node,
                           args=("--reporter", "verbose"), full_args=("--coverage",))

    completed = case.invoke(domain, root, timeout=20)

    assert completed.code == 0
    record = _node_record(root)
    assert record["argv"][1:] == ["node_modules/vitest/vitest.mjs", "run",
                                  "--reporter", "verbose", "--coverage"]
    assert _run_data(completed)["plan"]["execution"] == "full"


def test_vitest_setup_runs_first_when_required_paths_missing(case, fake_exec_node):
    domain = case.domain()
    root = _vitest_project(case, domain, fake_exec_node, setup=True)

    completed = case.invoke(domain, root, "--", "src/a.test.ts", timeout=20)

    assert completed.code == 0
    assert (root / "order.log").read_text(encoding="utf-8").splitlines() == ["setup", "node"]
    assert (root / "node_modules").is_dir()


def test_vitest_setup_is_skipped_once_current(case, fake_exec_node):
    domain = case.domain()
    root = _vitest_project(case, domain, fake_exec_node, setup=True)

    assert case.invoke(domain, root, "--", "src/a.test.ts", timeout=20).code == 0
    assert case.invoke(domain, root, "--", "src/a.test.ts", timeout=20).code == 0

    assert (root / "order.log").read_text(encoding="utf-8").splitlines() == ["setup", "node", "node"]


def test_setup_summary_kind_matches_vitest_config(case, fake_exec_node):
    from ptest import operations as ops_module
    from ptest.adapters import vitest as vitest_adapter

    domain = case.domain()
    root = _vitest_project(case, domain, fake_exec_node, setup=True)
    config = config_api.resolve_config(root).config
    checkout = case.checkout(domain)
    plan = C.Plan(mode=C.Mode.SCOPED, execution="scoped", files=())
    grant = C.Grant(run_id="ab" * 16, nonce="cd" * 32, slots=1,
                    memory_estimate_mb=None, reserved_memory_mb=None,
                    generation=0, domain_id="ef" * 16)
    attempt = C.AttemptIdentity(run_id=grant.run_id, attempt_id="a001",
                                resource_prefix="pt_prefix", worker_count=1)
    prepared = vitest_adapter.prepare(config, plan, grant, attempt)

    setup_prepared = ops_module._setup_prepared(
        config, replace(checkout, root=root), C.RunRequest(mode=C.Mode.SCOPED),
        prepared, domain, grant, attempt)

    assert setup_prepared is not None
    assert setup_prepared.summary.kind is C.RunnerKind.VITEST


@pytest.mark.parametrize("kind,message", [
    ("go", b"Go packages must be declared in test_roots"),
    ("cargo", b"Cargo option or positional is not qualified"),
])
def test_native_go_cargo_execution_validates_the_profile(case, kind, message):
    """Go/Cargo now execute; an unqualified profile is refused by the adapter."""
    domain = case.domain()
    root = case.project(domain, kind=kind)
    (root / ".ptest.toml").write_text(
        (root / ".ptest.toml").read_text(encoding="utf-8")
        + 'test_roots = ["tests"]\n',
        encoding="utf-8",
    )

    completed = case.invoke(domain, root, timeout=20)

    assert completed.code == 2
    assert b"native profile execution is deferred" not in completed.stderr
    assert message in completed.stderr


def test_monorepo_scope_routes_to_vitest_child(case, fake_exec_node):
    domain = case.domain()
    root = case.project(domain, kind="command")
    web = root / "web"
    web.mkdir()
    node = str(fake_exec_node(web))
    _install_vitest_entry(web)
    (web / ".ptest.toml").write_text(
        "version = 1\n"
        f'project_id = "{"cd" * 16}"\n'
        "[runner]\n"
        f"launcher = {json.dumps([node])}\n"
        "args = []\n"
        "full_args = []\n"
        'kind = "vitest"\n'
        'test_roots = ["."]\n'
        "workers = 1\n"
        'lifecycle = "cooperative-process-group"\n',
        encoding="utf-8",
    )
    (root / ".ptest.toml").write_text(
        "version = 2\n\n[monorepo]\nchildren = [\"web\"]\n", encoding="utf-8")

    completed = case.invoke(domain, root, "--", "web/src/a.test.ts", timeout=20)

    assert completed.code == 0
    record = _node_record(web)
    assert record["argv"][1:] == ["node_modules/vitest/vitest.mjs", "run", "src/a.test.ts"]
    assert record["cwd"] == str(web)


# --- run_setup_only honest skip/failure (shared _finish_setup) ----------------


def _setup_only_config(case, root):
    return case.config(
        setup=C.SetupConfig(
            argv=("true",), required_paths=("made.txt",),
            network=False, lifecycle_scripts=False),
        checkout=C.CheckoutIdentity(
            project_id="ab" * 16, checkout_id="cd" * 16, root=root),
    )


def _stored_setup_fingerprint(domain, config):
    return operations._stored_setup_fingerprint(
        domain, operations._checkout(config))


def test_setup_only_missing_paths_raise_problem(case, tmp_path, monkeypatch):
    """A passing setup that leaves required paths missing is not PASSED."""
    domain = case.domain()
    config = _setup_only_config(case, tmp_path)
    monkeypatch.setattr(
        operations, "execute",
        lambda *args, **kwargs: case.result(status="passed"))
    with pytest.raises(C.Problem, match="required setup path is missing"):
        operations.run_setup_only(domain, config, queue_timeout_s=5)
    assert _stored_setup_fingerprint(domain, config) is None


def test_setup_only_failed_command_records_no_fingerprint(
        case, tmp_path, monkeypatch):
    """A failed setup command returns its result and records no fingerprint."""
    (tmp_path / "made.txt").write_text("x", encoding="utf-8")
    domain = case.domain()
    config = _setup_only_config(case, tmp_path)
    monkeypatch.setattr(
        operations, "execute",
        lambda *args, **kwargs: case.result(status="failed"))
    result = operations.run_setup_only(domain, config, queue_timeout_s=5)
    assert result.status is C.Status.FAILED
    assert _stored_setup_fingerprint(domain, config) is None


def test_setup_only_changed_inputs_raise_problem(case, tmp_path, monkeypatch):
    """Tool/lock inputs changing during setup surface as a Problem."""
    (tmp_path / "made.txt").write_text("x", encoding="utf-8")
    domain = case.domain()
    config = _setup_only_config(case, tmp_path)
    monkeypatch.setattr(
        operations, "execute",
        lambda *args, **kwargs: case.result(status="passed"))
    digests = iter(["a" * 64, "a" * 64, "b" * 64])
    monkeypatch.setattr(
        operations, "_setup_fingerprint",
        lambda *args, **kwargs: next(digests))
    with pytest.raises(C.Problem) as excinfo:
        operations.run_setup_only(domain, config, queue_timeout_s=5)
    assert excinfo.value.code == "changed-during-run"
    assert _stored_setup_fingerprint(domain, config) is None


def test_setup_only_record_failure_raises_problem(case, tmp_path, monkeypatch):
    """An unrecordable fingerprint is a Problem, never a raw OSError."""
    (tmp_path / "made.txt").write_text("x", encoding="utf-8")
    domain = case.domain()
    config = _setup_only_config(case, tmp_path)
    monkeypatch.setattr(
        operations, "execute",
        lambda *args, **kwargs: case.result(status="passed"))

    def _unwritable(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(operations, "_record_setup_fingerprint", _unwritable)
    with pytest.raises(C.Problem) as excinfo:
        operations.run_setup_only(domain, config, queue_timeout_s=5)
    assert excinfo.value.code == "state-unavailable"
    assert _stored_setup_fingerprint(domain, config) is None


# --- Parallel tier (T2): slot requests and parallel-workers reasons ---

def _xdist_project(case, domain, *, addopts):
    root = case.project(domain, kind="pytest")
    project_id = (root / ".ptest.toml").read_text(encoding="utf-8").split(
        'project_id = "', 1
    )[1].split('"', 1)[0]
    (root / "tests").mkdir()
    (root / "tests" / "test_native.py").write_text(
        "def test_body():\n    assert True\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\naddopts = \"%s\"\n" % addopts,
        encoding="utf-8")
    config = (
        "version = 1\n"
        f'project_id = "{project_id}"\n'
        "[runner]\n"
        'kind = "pytest"\n'
        f"launcher = {json.dumps([sys.executable])}\n"
        "args = []\n"
        "full_args = []\n"
        'test_roots = ["tests"]\n'
        "workers = 1\n"
        'lifecycle = "cooperative-process-group"\n'
    )
    (root / ".ptest.toml").write_text(config, encoding="utf-8")
    resolved = config_api.resolve_config(root).config
    assert resolved is not None
    return resolved


def _reason_messages(result):
    return [(reason.code, reason.message) for reason in result.reasons]


def test_parallel_partial_grant_reports_requested_and_granted(case):
    """4 requested, 2 granted: result carries the exact partial message.

    Only merge-stable fields are pinned (workers, generated options, the
    reason); the run outcome itself belongs to the bridge (T1) and its
    integration test (T5).
    """
    from ptest import executability as E

    domain = case.domain(slots=2, jobs=2)
    config = _xdist_project(case, domain, addopts="-n 4")
    assert E.parallel_request(config).reason is None

    result = operations.execute(domain, config, C.RunRequest(mode=C.Mode.SCOPED))

    assert result.granted_workers == 2
    assert result.command.workers == 4
    # Generated -n lives in the adapter argv (covered in test_pytest_adapter);
    # the operations command summary only records the requested worker count.
    assert list(result.command.generated_options) == []
    assert ("parallel-workers", "2 xdist workers (4 requested, 2 granted)") in (
        _reason_messages(result))


def test_parallel_serial_fallback_reports_serial_reason(case):
    domain = case.domain()
    config = _xdist_project(case, domain, addopts="-n 4 --dist=each")

    result = operations.execute(domain, config, C.RunRequest(mode=C.Mode.SCOPED))

    assert result.status == C.Status.PASSED
    assert result.granted_workers == 1
    assert result.command.workers == 1
    assert ("parallel-workers",
            "serial: --dist each is not supported; ptest runs serially") in (
        _reason_messages(result))


def test_parallel_auto_requests_machine_slots(case):
    """-n auto resolves to the machine's max slots with no partial reason."""
    domain = case.domain(slots=2, jobs=2)
    config = _xdist_project(case, domain, addopts="--numprocesses=auto")

    result = operations.execute(domain, config, C.RunRequest(mode=C.Mode.SCOPED))

    assert result.granted_workers == 2
    assert result.command.workers == 2
    assert [code for code, _ in _reason_messages(result)
            if code == "parallel-workers"] == []


def test_parallel_request_workers_cap_limits_request(case, capsys):
    """ptest --workers caps the requested count before admission, and says so."""
    domain = case.domain(slots=4, jobs=4)
    config = _xdist_project(case, domain, addopts="-n 4")

    result = operations.execute(
        domain, config, C.RunRequest(mode=C.Mode.SCOPED, workers=2))

    assert result.granted_workers == 2
    assert result.command.workers == 2
    assert [code for code, _ in _reason_messages(result)
            if code == "parallel-workers"] == []
    # An agent's judgement-call cap is visible to the human reading the run.
    assert ("ptest: --workers 2 caps this run below the project's 4 workers"
            in capsys.readouterr().err)


def test_workers_at_contract_ceiling_is_not_blamed_for_the_cap(case, capsys):
    domain = case.domain(slots=2, jobs=2)
    config = _xdist_project(case, domain, addopts="-n 100")

    operations.execute(domain, config, C.RunRequest(mode=C.Mode.SCOPED, workers=64))

    assert "--workers" not in capsys.readouterr().err


def test_parallel_request_workers_at_or_above_project_is_silent(case, capsys):
    domain = case.domain(slots=4, jobs=4)
    config = _xdist_project(case, domain, addopts="-n 2")

    result = operations.execute(
        domain, config, C.RunRequest(mode=C.Mode.SCOPED, workers=4))

    assert result.granted_workers == 2
    assert "--workers" not in capsys.readouterr().err


def test_parallel_oversized_request_caps_at_contract_ceiling(case):
    """-n 100 is capped to 64 before summary/admission (no ValueError).

    The scheduler then grants min(64, max_slots); the partial-grant reason
    reports the capped request.
    """
    from ptest import executability as E

    domain = case.domain(slots=2, jobs=2)
    config = _xdist_project(case, domain, addopts="-n 100")
    assert E.parallel_request(config).reason is None

    result = operations.execute(domain, config, C.RunRequest(mode=C.Mode.SCOPED))

    assert result.granted_workers == 2
    assert result.command.workers == 64
    assert ("parallel-workers", "2 xdist workers (64 requested, 2 granted)") in (
        _reason_messages(result))


def test_caller_serial_spelling_keeps_qualified_project_serial(case):
    """A caller -n 0 serializes like a configured one (no admission error)."""
    domain = case.domain()
    config = _xdist_project(case, domain, addopts="-n 4")

    result = operations.execute(
        domain, config, C.RunRequest(mode=C.Mode.SCOPED, argv=("-n", "0")))

    assert result.status == C.Status.PASSED
    assert result.granted_workers == 1
    assert result.command.workers == 1
    assert ("parallel-workers", "serial: .ptest.toml sets -n 0") in (
        _reason_messages(result))


def test_parallel_worker_reason_messages():
    from types import SimpleNamespace

    assert operations._parallel_worker_reason(None, 4, 2) is None
    qualified = SimpleNamespace(active=True, reason=None, runs=True)
    assert operations._parallel_worker_reason(qualified, 4, 4) is None
    assert operations._parallel_worker_reason(qualified, 1, 1) is None

    reason = operations._parallel_worker_reason(qualified, 4, 2)
    assert (reason.code, reason.message) == (
        "parallel-workers", "2 xdist workers (4 requested, 2 granted)")

    reason = operations._parallel_worker_reason(qualified, 4, 1)
    assert (reason.code, reason.message) == (
        "parallel-workers", "serial (4 requested, 1 granted)")

    fallback = SimpleNamespace(
        active=True,
        reason="--dist each is not supported; ptest runs serially", runs=True)
    reason = operations._parallel_worker_reason(fallback, 1, 1)
    assert (reason.code, reason.message) == (
        "parallel-workers",
        "serial: --dist each is not supported; ptest runs serially")

    remote = SimpleNamespace(
        active=True,
        reason="remote xdist workers (--tx, --rsyncdir, --px) are not supported",
        runs=False)
    assert operations._parallel_worker_reason(remote, 1, 1) is None

    inactive = SimpleNamespace(active=False, reason=None, runs=True)
    assert operations._parallel_worker_reason(inactive, 1, 1) is None

    reason = operations._parallel_worker_reason(
        qualified, 1, 1, needs_parallel_baseline=True)
    assert (reason.code, reason.message) == (
        "parallel-workers",
        "serial: parallel selection needs a parallel coverage baseline "
        "— run ptest --full once")
    assert operations._parallel_worker_reason(
        None, 1, 1, needs_parallel_baseline=True) is None
    assert operations._parallel_worker_reason(
        qualified, 1, 1, needs_parallel_baseline=False) is None


@pytest.mark.parametrize("detector", ["scheduler", "client", "locked-ledger"])
def test_queue_deadline_problem_is_identical_whichever_path_detects_it(
        case, monkeypatch, detector):
    # The queue deadline can be noticed by the scheduler's recovery view, by
    # the client's own deadline check right after a poll, or by the retry
    # loop while the ledger stays locked. Which one wins is a race decided
    # by machine load, so all three must report the same problem.
    domain = case.domain()
    _follower(case, domain)
    root = _command_project(case, domain, args=("exit", "0"))
    config = config_api.resolve_config(root).config
    poll = scheduler.poll
    deadline = {}

    def forced(domain_arg, ticket):
        if "at" not in deadline:
            deadline["at"] = time.monotonic() + 1.0
        if detector == "scheduler":
            while time.monotonic() < deadline["at"]:
                time.sleep(0.01)
            return poll(domain_arg, ticket)
        if detector == "client":
            state = poll(domain_arg, ticket)
            while time.monotonic() < deadline["at"]:
                time.sleep(0.01)
            return state
        raise storage.TransientContention(
            message="database is locked", phase="scheduler")

    monkeypatch.setattr(scheduler, "poll", forced)
    with pytest.raises(C.Problem) as raised:
        operations.execute(domain, config, C.RunRequest(
            mode=C.Mode.FULL, queue_timeout_s=1))
    problem = raised.value
    assert (problem.code, problem.message, problem.phase, problem.retryable) == (
        "queue-timeout", "admission queue deadline expired", "execution", True)


def test_queue_deadline_while_enqueue_stays_locked_is_the_same_problem(case, monkeypatch):
    domain = case.domain()
    root = _command_project(case, domain, args=("exit", "0"))
    config = config_api.resolve_config(root).config

    def locked(*_args):
        raise storage.TransientContention(
            message="database is locked", phase="scheduler")

    monkeypatch.setattr(scheduler, "enqueue", locked)
    with pytest.raises(C.Problem) as raised:
        operations.execute(domain, config, C.RunRequest(
            mode=C.Mode.FULL, queue_timeout_s=1))
    problem = raised.value
    assert (problem.code, problem.message, problem.phase, problem.retryable) == (
        "queue-timeout", "admission queue deadline expired", "execution", True)


def _install_vitest_version(root, version):
    (root / "node_modules" / "vitest" / "package.json").write_text(
        json.dumps({"name": "vitest", "version": version}), encoding="utf-8")


def _recording_enqueue(monkeypatch):
    # An exported VITEST_* in the caller's shell would change both the
    # bound and what the fake node records.
    for name in ("VITEST_MAX_WORKERS", "VITEST_MAX_THREADS", "VITEST_MAX_FORKS",
                 "VITEST_MIN_THREADS", "VITEST_MIN_FORKS"):
        monkeypatch.delenv(name, raising=False)
    seen = []
    real = scheduler.enqueue

    def record(domain, admission):
        seen.append((admission.exclusive, admission.slots))
        return real(domain, admission)

    monkeypatch.setattr(scheduler, "enqueue", record)
    return seen


@pytest.mark.parametrize("config_workers,cli_workers,expected", [
    (1, None, 2),   # init's default workers=1 is not a choice: half the machine
    (3, None, 3),   # an explicit project worker count is honoured
    (1, 1, 1),      # --workers still lowers the request
])
def test_capped_vitest_shares_the_machine_with_bounded_slots(
        case, fake_exec_node, monkeypatch, config_workers, cli_workers, expected):
    domain = case.domain(slots=4, jobs=2)
    root = _vitest_project(case, domain, fake_exec_node)
    _install_vitest_version(root, "3.2.6")
    toml = root / ".ptest.toml"
    toml.write_text(toml.read_text(encoding="utf-8").replace(
        "workers = 1\n", f"workers = {config_workers}\n"), encoding="utf-8")
    config = config_api.resolve_config(root).config
    seen = _recording_enqueue(monkeypatch)

    result = operations.execute(domain, config, C.RunRequest(
        mode=C.Mode.SCOPED, argv=("src/a.test.ts",), workers=cli_workers))

    assert result.status is C.Status.PASSED
    assert seen == [(False, expected)]
    record = _node_record(root)
    assert record["argv"][1:] == ["node_modules/vitest/vitest.mjs", "run", "src/a.test.ts"]
    assert record["vitest_env"] == {
        "VITEST_MAX_WORKERS": str(expected), "VITEST_MAX_THREADS": str(expected),
        "VITEST_MAX_FORKS": str(expected), "VITEST_MIN_THREADS": "1",
        "VITEST_MIN_FORKS": "1"}


def test_caller_worker_flags_decide_admission_once(case, fake_exec_node, monkeypatch):
    # `ptest src/a.test.ts --pool=threads`: the caller owns the pool, so the
    # run is admitted exclusive and gets no caps -- never bounded slots
    # with an uncapped command.
    domain = case.domain(slots=4, jobs=2)
    root = _vitest_project(case, domain, fake_exec_node)
    _install_vitest_version(root, "3.2.6")
    config = config_api.resolve_config(root).config
    seen = _recording_enqueue(monkeypatch)

    result = operations.execute(domain, config, C.RunRequest(
        mode=C.Mode.SCOPED, argv=("src/a.test.ts", "--pool=threads")))

    assert result.status is C.Status.PASSED
    assert seen == [(True, 1)]
    assert _node_record(root)["vitest_env"] == {}


def test_a_projects_own_ceiling_lowers_the_slot_request(case, fake_exec_node, monkeypatch):
    domain = case.domain(slots=4, jobs=2)
    root = _vitest_project(case, domain, fake_exec_node)
    _install_vitest_version(root, "5.0.1")
    (root / "vitest.config.ts").write_text(
        "export default { test: { maxWorkers: 1 } }", encoding="utf-8")
    config = config_api.resolve_config(root).config
    seen = _recording_enqueue(monkeypatch)

    result = operations.execute(domain, config, C.RunRequest(
        mode=C.Mode.SCOPED, argv=("src/a.test.ts",)))

    assert result.status is C.Status.PASSED
    assert seen == [(False, 1)]
    assert _node_record(root)["vitest_env"]["VITEST_MAX_WORKERS"] == "1"


def test_uncappable_vitest_keeps_exclusive_admission(case, fake_exec_node, monkeypatch):
    domain = case.domain(slots=4, jobs=2)
    root = _vitest_project(case, domain, fake_exec_node)
    config = config_api.resolve_config(root).config
    seen = _recording_enqueue(monkeypatch)

    result = operations.execute(domain, config, C.RunRequest(
        mode=C.Mode.SCOPED, argv=("src/a.test.ts",)))

    assert result.status is C.Status.PASSED
    assert seen == [(True, 1)]
    assert _node_record(root)["argv"][1:] == [
        "node_modules/vitest/vitest.mjs", "run", "src/a.test.ts"]
    assert _node_record(root)["vitest_env"] == {}


# --- dynamic selection recording and ingest (T5) ------------------------------

def _selection_env(monkeypatch, **overrides):
    """Stub operations._selection_engine with a recording fake."""
    import types

    calls: dict = {}
    fake = types.SimpleNamespace()

    def prepare_run(domain, config, request, report_path, run_id):
        calls["prepare"] = (config, request, report_path, run_id)
        return overrides.get("env", ((C.SELECTION_RECORD_ENV, "1"),)), \
            overrides.get("binding")

    def after_run(**kwargs):
        calls["after"] = kwargs

    def cleanup(report_path):
        calls.setdefault("cleanup", []).append(report_path)

    fake.prepare_run = prepare_run
    fake.after_run = after_run
    fake.cleanup = cleanup
    monkeypatch.setattr("ptest.operations._selection_engine", lambda: fake)
    return calls


def _fake_binding(root):
    import types

    return types.SimpleNamespace(path=Path(root) / "native-a001.json")


def _pytest_selection_config(root, **policy):
    from dataclasses import replace

    config = config_api.resolve_config(root).config
    fields = {
        "enabled": True, "closed_inputs": False, "input_roots": (),
        "ignored_inputs": (), "environment": (), "full_triggers": (),
        "always": (), "no_tests": (), "non_input_outputs": (),
        "full_ratio": 0.70, "groups": (), "dynamic": True,
    }
    fields.update(policy)
    return replace(config, selection=C.SelectionPolicy(**fields))


def test_selection_record_env_matrix(case, tmp_path):
    """D9 through the real engine: record env exactly for pytest runs
    with selection enabled and dynamic on; silent otherwise."""
    import types

    from ptest import selection_engine

    domain = case.domain()
    root = _git_pytest_project(case, domain)
    # Outside the project root so a merged-tree binding leaves no litter.
    report = tmp_path / "native-a001.json"
    scoped = C.RunRequest(mode=C.Mode.SCOPED,
                          argv=("tests/test_native.py",))

    def run(config, request):
        env, binding = selection_engine.prepare_run(
            domain, config, request, report, "ab" * 16)
        return env, binding

    env, binding = run(_pytest_selection_config(root), scoped)
    assert (C.SELECTION_RECORD_ENV, "1") in env
    assert binding is None
    # D7: a scoped request with deselect binds exactly when the ingest
    # module exists; without it nothing binds and every test in the
    # argv files runs.
    env, binding = run(
        _pytest_selection_config(root),
        C.RunRequest(mode=C.Mode.SCOPED, argv=("tests/test_native.py",),
                     deselect=("tests/test_native.py::test_body",)))
    assert (C.SELECTION_RECORD_ENV, "1") in env
    try:
        from ptest import selection_ingest as ingest_mod
    except ImportError:
        ingest_mod = None
    if ingest_mod is None:
        assert binding is None
        assert C.SELECTION_DESELECT_ENV not in dict(env)
    else:
        assert binding == C.selection_deselect_path(report)
        assert dict(env)[C.SELECTION_DESELECT_ENV] == str(binding)
        assert binding.is_file()

    silent = [
        _pytest_selection_config(root, dynamic=False),
        _pytest_selection_config(root, enabled=False),
        C.RunRequest(mode=C.Mode.SCOPED, argv=("tests/test_native.py",),
                     shadow=True),
    ]
    for config in silent[:2]:
        assert run(config, scoped) == ((), None)
    assert run(_pytest_selection_config(root), silent[2]) == ((), None)
    command = types.SimpleNamespace(
        runner=types.SimpleNamespace(kind=C.RunnerKind.COMMAND),
        selection=_pytest_selection_config(root).selection)
    assert run(command, scoped) == ((), None)


def test_selection_prepare_run_delegates_to_engine(case, monkeypatch):
    domain = case.domain()
    root = _git_pytest_project(case, domain)
    config = config_api.resolve_config(root).config
    calls = _selection_env(monkeypatch)
    prepared = C.PreparedRun(argv=("pytest",), cwd=root, env_updates=())

    out = operations._selection_prepare_run(
        domain, config,
        C.RunRequest(mode=C.Mode.SCOPED, argv=("tests/test_native.py",)),
        prepared, _fake_binding(root), "ab" * 16)

    assert (C.SELECTION_RECORD_ENV, "1") in out.env_updates
    assert calls["prepare"][0] is config
    assert calls["prepare"][2] == _fake_binding(root).path


def test_selection_prepare_run_never_fails(case, monkeypatch):
    domain = case.domain()
    root = _git_pytest_project(case, domain)
    config = config_api.resolve_config(root).config

    def boom():
        raise ImportError("no selection_engine")

    monkeypatch.setattr("ptest.operations._selection_engine", boom)
    prepared = C.PreparedRun(argv=("pytest",), cwd=root, env_updates=())

    out = operations._selection_prepare_run(
        domain, config,
        C.RunRequest(mode=C.Mode.SCOPED, argv=("tests/test_native.py",)),
        prepared, _fake_binding(root), "ab" * 16)

    assert out is prepared


def test_selection_argv_files_picks_test_files():
    request = C.RunRequest(
        mode=C.Mode.SCOPED,
        argv=("tests/test_a.py", "tests/test_b.py::TestC::test_x",
              "--changed", "not-a-test.txt", "tests/helper.py"))
    assert operations._selection_argv_files(request) == (
        "tests/test_a.py", "tests/test_b.py")


def test_basic_pytest_scoped_pass_with_deselect_records_no_proof(case):
    """N5: a changed-mode scoped pass publishes no baseline, verified
    record or full proof, even with deselect ids."""
    from ptest import history

    domain = case.domain()
    root = _git_pytest_project(case, domain)
    config = config_api.resolve_config(root).config
    checkout = operations._checkout(config)

    result = operations.execute(
        domain, config,
        C.RunRequest(mode=C.Mode.SCOPED, argv=("tests/test_native.py",),
                     deselect=("tests/test_native.py::test_body",)))

    assert (result.status, result.exit_code) == (C.Status.PASSED, 0)
    assert result.baseline_published is False
    assert result.full_gate_eligible is False
    assert result.source_valid is False
    view = history.read_history(domain, checkout)
    assert view.baseline is None


def _failing_setup_project(case, domain):
    """Pytest project whose setup command exits nonzero."""
    root = _pytest_project(case, domain)
    (root / "setup.py").write_text("raise SystemExit(1)\n",
                                   encoding="utf-8")
    config_path = root / ".ptest.toml"
    config_path.write_text(config_path.read_text(encoding="utf-8") + (
        "[setup]\n"
        f"argv = {json.dumps([sys.executable, 'setup.py'])}\n"
        'required_paths = ["node_modules"]\n'
        "network = false\n"
        "lifecycle_scripts = false\n"), encoding="utf-8")
    return root


def test_selection_ingest_cleanup_runs_on_setup_failure(case, monkeypatch):
    """The leak path: a setup failure skips _selection_after_run, but
    execute()'s outer finally still removes the ingest files (the
    stack_dumps.cleanup precedent)."""
    domain = case.domain()
    root = _failing_setup_project(case, domain)
    config = config_api.resolve_config(root).config
    calls = _selection_env(monkeypatch)

    result = operations.execute(
        domain, config,
        C.RunRequest(mode=C.Mode.FULL, argv=()))

    assert "after" not in calls
    assert len(calls.get("cleanup", [])) == 1
    assert str(calls["cleanup"][0]).endswith(".json")
    assert result.status is not C.Status.PASSED


def test_selection_after_run_receives_ingest_flags(case, monkeypatch):
    domain = case.domain()
    root = _git_pytest_project(case, domain)
    config = config_api.resolve_config(root).config
    calls = _selection_env(monkeypatch)

    result = operations.execute(
        domain, config,
        C.RunRequest(mode=C.Mode.SCOPED, argv=("tests/test_native.py",)))

    assert result.status is C.Status.PASSED
    after = calls["after"]
    assert after["execution"] == "scoped"
    assert after["project_id"] == config.project_id
    assert len(after["run_id"]) == 32
    assert after["valid_handoff"] is True
    assert after["argv_files"] == ("tests/test_native.py",)
    assert after["cancelled"] is False
    assert after["setup_failed"] is False


# --- 0.7.0 tiered selection: conditional observers, fingerprint, end line (T6) -

from ptest import ambient_fingerprint, progress  # noqa: E402

_BODY = "tests/test_native.py::test_body"
_OTHER = "tests/test_native.py::test_other"
_FP_A = "a" * 64
_FP_B = "b" * 64


def _conditional_project(case, domain, *, fingerprint=True):
    """A git pytest project whose test file holds an observer and a failing
    neighbour: running the neighbour makes the run FAIL, so a green run proves
    the neighbour stayed deselected."""
    root = _pytest_project(case, domain)
    config_path = root / ".ptest.toml"
    declared = ('ambient_fingerprint = ["fingerprint-command"]\n'
                if fingerprint else "")
    config_path.write_text(config_path.read_text().replace(
        'args = ["-q"]', 'args = ["-q", "-p", "no:xdist"]')
        + "\n[selection]\nenabled = true\n" + declared)
    (root / "pytest.ini").write_text("[pytest]\ncache_dir = .pytest_cache\n")
    (root / "tests" / "test_native.py").write_text(
        "def test_body():\n    assert True\n\n\n"
        "def test_other():\n    assert False\n")
    support.init_git_repo(root)
    return root


def _fingerprint_config(root):
    return config_api.resolve_config(root).config


def _deferred_report(**fields):
    base = dict(
        engine="dynamic", iteration=True, run_now=0, deferred=2,
        deferred_by_reason=(("g-shared", "pkg/models.py", 2),),
        deferred_by_file=(("tests/test_native.py", 2),),
        observers_deferred=1, gate_recorded=True,
        conditional=((_BODY, "g-shared", "pkg/models.py"),))
    base.update(fields)
    return C.SelectionReport(**base)


def _conditional_request(**fields):
    base = dict(
        mode=C.Mode.SCOPED, argv=("tests/test_native.py",),
        deselect=(_BODY, _OTHER), conditional=((_BODY, _FP_A),),
        selection=_deferred_report(), next_hint=True)
    base.update(fields)
    return C.RunRequest(**base)


def _stub_fingerprint(monkeypatch, outcome, seen=None):
    def compute(argv, *, cwd, env, key, cancelled, **kwargs):
        if seen is not None:
            seen.update(argv=tuple(argv), cwd=cwd, env=dict(env),
                        key=key, cancelled=cancelled)
        return outcome() if callable(outcome) else outcome

    monkeypatch.setattr(ambient_fingerprint, "compute", compute)


def _spy_after_run(monkeypatch):
    calls = []
    real = operations._selection_after_run

    def spy(*args, **kwargs):
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(operations, "_selection_after_run", spy)
    return calls


def _spy_rewrite(monkeypatch, *, result=None):
    from ptest import selection_engine

    calls = []
    real = selection_engine.rewrite_binding

    def spy(report_path, run_id, deselect):
        calls.append(tuple(deselect))
        return real(report_path, run_id, deselect) if result is None else result

    monkeypatch.setattr(selection_engine, "rewrite_binding", spy)
    return calls


def test_unchanged_fingerprint_stops_with_no_tests_needed(case, monkeypatch, capsys):
    # Oracle: spec R44 (no T1 node, nothing promoted -> completed decision).
    domain = case.domain()
    root = _conditional_project(case, domain)
    config = _fingerprint_config(root)
    seen = {}
    _stub_fingerprint(monkeypatch, ambient_fingerprint.Outcome(_FP_A, None, ()), seen)
    after = _spy_after_run(monkeypatch)
    rewrites = _spy_rewrite(monkeypatch)

    result = operations.execute(domain, config, _conditional_request(
        result_path="result.json", verbose=True))

    assert (result.status, result.exit_code, result.runner_exit_code) == (
        C.Status.NO_TESTS_NEEDED, 0, 0)
    assert result.full_gate_eligible is False
    assert not any(r.code in ("state-unavailable", "protocol-mismatch")
                   for r in result.reasons)
    assert after == []            # nothing recorded, no outcome, no marker
    assert rewrites == []         # nothing promoted, binding untouched
    assert seen["argv"] == ("fingerprint-command",)
    assert seen["cwd"] == root
    assert isinstance(seen["key"], bytes)
    assert not any(name.startswith("PTEST_") for name in seen["env"]
                   if name in ("PTEST_GRANT_NONCE", "PTEST_RUN_ID"))
    err = capsys.readouterr().err
    assert ("ptest: no tests needed · deferred 2 (shared import-time state "
            "via pkg/models.py)") in err
    assert err.rstrip().endswith("gate at spec end")
    assert "ptest: -v fingerprint: unchanged · 1 observer kept deferred" in err
    document = json.loads((root / "result.json").read_text())["data"]
    assert document["selection"]["observers"]["fingerprint"] == "unchanged"
    assert document["selection"]["run_now"] == 0
    assert document["status"] == "no-tests-needed"
    assert scheduler.reconcile(domain)[0].state is C.LeaseState.RELEASED


def test_unchanged_fingerprint_still_runs_an_explicit_file(case, monkeypatch, capfd):
    # Oracle: spec R40 / guide "ptest <file> always runs it": a literal file
    # beside a conditional-only plan is never a no-tests-needed stop (R44
    # stops only when nothing is left to run).
    domain = case.domain()
    root = _conditional_project(case, domain)
    (root / "tests" / "test_extra.py").write_text(
        "def test_extra():\n    assert True\n")
    support.init_git_repo(root)
    config = _fingerprint_config(root)
    _stub_fingerprint(monkeypatch, ambient_fingerprint.Outcome(_FP_A, None, ()))

    result = operations.execute(domain, config, _conditional_request(
        argv=("tests/test_native.py", "tests/test_extra.py")))

    assert result.status is not C.Status.NO_TESTS_NEEDED
    assert result.status is C.Status.PASSED
    assert "1 passed" in capfd.readouterr().out   # test_extra ran


@pytest.mark.parametrize("outcome,word", [
    (ambient_fingerprint.Outcome(_FP_B, None, ()), "changed"),
    (ambient_fingerprint.Outcome(None, "exit 3", ("boom",)), "absent"),
])
def test_conditional_binding_runs_only_promoted_ids(case, monkeypatch, capsys,
                                                    outcome, word):
    # Oracle: spec R44 (the rewrite drops exactly the promoted ids; T2
    # neighbours stay deselected, absent compares as changed, R43).
    domain = case.domain()
    root = _conditional_project(case, domain)
    config = _fingerprint_config(root)
    _stub_fingerprint(monkeypatch, outcome)
    rewrites = _spy_rewrite(monkeypatch)

    result = operations.execute(domain, config, _conditional_request(
        result_path="result.json", verbose=True))

    # The failing neighbour stayed deselected, so the promoted observer
    # passed and the run is green (exit status never changes for a bad command).
    assert (result.status, result.exit_code) == (C.Status.PASSED, 0)
    assert rewrites == [(_OTHER,)]
    selection = result.selection
    assert selection.fingerprint == word
    assert (selection.run_now, selection.deferred) == (1, 1)
    assert selection.observers_promoted == 1
    document = json.loads((root / "result.json").read_text())["data"]
    assert document["selection"]["observers"]["fingerprint"] == word
    err = capsys.readouterr().err
    if word == "absent":
        assert "ptest: -v fingerprint: absent (exit 3) · treated as changed · 1 observer promoted" in err
        assert "ptest: -v fingerprint stderr: boom" in err
    else:
        assert "ptest: -v fingerprint: changed · 1 observer promoted" in err


def test_unwritable_binding_rewrite_fails_closed(case, monkeypatch):
    # Oracle: spec R44 / design 3.9 (rewrite failure -> state-unavailable stop).
    domain = case.domain()
    root = _conditional_project(case, domain)
    config = _fingerprint_config(root)
    _stub_fingerprint(monkeypatch, ambient_fingerprint.Outcome(_FP_B, None, ()))
    _spy_rewrite(monkeypatch, result=False)
    after = _spy_after_run(monkeypatch)

    result = operations.execute(domain, config, _conditional_request())

    assert result.status is C.Status.INCOMPLETE
    assert any(r.code == "state-unavailable" for r in result.reasons)
    assert result.exit_code == 70


def test_fingerprint_writing_an_input_beats_no_tests_needed(case, monkeypatch):
    # Oracle: R43 (a command that writes a project input fails closed with
    # changed-during-run) and the advisor rule that invalidation wins.
    domain = case.domain()
    root = _conditional_project(case, domain)
    config = _fingerprint_config(root)

    def writer():
        (root / "tests" / "test_native.py").write_text(
            "def test_body():\n    assert True\n\n\n"
            "def test_other():\n    assert False  # touched\n")
        return ambient_fingerprint.Outcome(_FP_A, None, ())

    _stub_fingerprint(monkeypatch, writer)
    after = _spy_after_run(monkeypatch)

    result = operations.execute(domain, config, _conditional_request())

    assert result.status is C.Status.INCOMPLETE
    assert any(r.code == "changed-during-run" for r in result.reasons)
    assert result.exit_code == 70


def test_sigint_during_fingerprint_cancels_run(case, monkeypatch):
    # Oracle: spec R42 (the command is killed when the controller records a
    # cancellation; nothing is ingested; exit 130).
    domain = case.domain()
    root = _conditional_project(case, domain)
    config = _fingerprint_config(root)
    seen = {}

    def interrupted():
        os.kill(os.getpid(), signal.SIGINT)
        deadline = time.monotonic() + 5
        while not seen["cancelled"]() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert seen["cancelled"]()
        return ambient_fingerprint.Outcome(None, "cancelled", ())

    _stub_fingerprint(monkeypatch, interrupted, seen)
    after = _spy_after_run(monkeypatch)

    result = operations.execute(domain, config, _conditional_request())

    assert result.exit_code == 130
    assert result.status is not C.Status.NO_TESTS_NEEDED
    assert not any(call.get("valid_handoff") and not call.get("cancelled")
                   for call in after)
    # The stop decision and the cancel frame race inside the guard: the
    # controller either finalizes (RELEASED/CANCELLED) or, when the handoff
    # was cut short, retains the drained lease for scheduler recovery
    # (DRAINING). R42 pins neither; it pins that no live lease remains.
    assert scheduler.reconcile(domain)[0].state in (
        C.LeaseState.RELEASED, C.LeaseState.CANCELLED, C.LeaseState.DRAINING)


def test_fingerprint_is_recorded_on_a_gate(case, monkeypatch):
    # Oracle: spec R42 ("including gates") and R43 (stored on the run row):
    # a `--full` run computes the fingerprint and hands it to the ingest;
    # its report is not an iteration run and carries the outcome word.
    domain = case.domain()
    root = _conditional_project(case, domain)
    (root / "tests" / "test_native.py").write_text(
        "def test_body():\n    assert True\n")
    subprocess.run(["git", "-C", str(root), "commit", "-qam", "green"],
                   check=True)
    config = _fingerprint_config(root)
    _stub_fingerprint(monkeypatch, ambient_fingerprint.Outcome(_FP_B, None, ()))
    after = _spy_after_run(monkeypatch)

    result = operations.execute(domain, config, C.RunRequest(
        mode=C.Mode.FULL))

    assert after and after[0]["fingerprint"] == _FP_B
    assert result.selection.iteration is False
    assert result.selection.fingerprint == "unchanged"


def test_no_fingerprint_without_the_declaration(case, monkeypatch):
    # Oracle: R41/R42 (a project that declares nothing never runs a command).
    domain = case.domain()
    root = _conditional_project(case, domain, fingerprint=False)
    config = _fingerprint_config(root)

    def boom(*args, **kwargs):
        raise AssertionError("the fingerprint command must not run")

    monkeypatch.setattr(ambient_fingerprint, "compute", boom)
    result = operations.execute(domain, config, C.RunRequest(
        mode=C.Mode.SCOPED, argv=("tests/test_native.py::test_body",)))
    assert result.status is C.Status.PASSED


def test_slow_fingerprint_fits_decision_budget(case, monkeypatch):
    # Oracle: spec R42a (manifest 90 s with the key, 30 s without; both
    # controller checks follow the manifest value).
    domain = case.domain()
    root = _conditional_project(case, domain)
    budgets = []
    real = C.encode_launch_manifest

    def capture(manifest):
        budgets.append(manifest.attempt_decision_timeout_s)
        return real(manifest)

    monkeypatch.setattr(C, "encode_launch_manifest", capture)
    _stub_fingerprint(monkeypatch, ambient_fingerprint.Outcome(_FP_A, None, ()))
    operations.execute(domain, _fingerprint_config(root), _conditional_request())
    plain_root = _conditional_project(case, domain, fingerprint=False)
    operations.execute(domain, _fingerprint_config(plain_root),
                       C.RunRequest(mode=C.Mode.SCOPED,
                                    argv=("tests/test_native.py::test_body",)))

    assert budgets == [90.0, 30.0]
    assert operations._decision_budget_s(("x",)) == C.MAX_ATTEMPT_DECISION_TIMEOUT_S
    assert operations._decision_budget_s(()) == C.DEFAULT_ATTEMPT_DECISION_TIMEOUT_S


def test_frames_read_the_decision_budget_from_the_launch_context():
    # Oracle: R42a. The frames take the budget the launch context carries.
    # That the attempt-ready check really uses it is proven by the real-guard
    # fingerprint tests: with the check on the 30 s constant they end
    # incomplete (protocol-mismatch) against a 90 s manifest.
    import socket

    from ptest import operations as ops

    def deadline_check(budget):
        token = ops._DECISION_TIMEOUT_S.set(budget)
        try:
            left, right = socket.socketpair()
            try:
                frames = ops._Frames(left, None, None)
            finally:
                left.close()
                right.close()
        finally:
            ops._DECISION_TIMEOUT_S.reset(token)
        return frames.decision_timeout_s

    assert deadline_check(30.0) == 30.0
    assert deadline_check(90.0) == 90.0


def test_end_line_notes_deferred_hint_and_forced_full(case, capsys):
    # Oracle: spec R8a/R29/R30 and design 3.9 (note and hint are separate:
    # a monorepo child keeps the note, loses the hint).
    base = case.result(status=C.Status.PASSED, exit_code=0,
                       counts=C.Counts(passed=12))
    deferred = replace(base, selection=_report_for_end(deferred=14300))
    request = C.RunRequest(mode=C.Mode.SCOPED, argv=("tests/a.py",),
                           changed_note="x", next_hint=True)
    operations._emit_end(request, deferred, 0.0)
    err = capsys.readouterr().err
    assert ("ptest: passed · 12 tests · deferred 14300 (static reach via "
            "pkg/models.py) · ") in err
    assert err.rstrip().endswith("gate at spec end")

    child = replace(request, next_hint=False)
    operations._emit_end(child, deferred, 0.0)
    err = capsys.readouterr().err
    assert "deferred 14300 (static reach via pkg/models.py)" in err
    assert "gate at spec end" not in err

    forced = replace(base, selection=C.SelectionReport(
        engine=None, iteration=True, run_now=None, deferred=0,
        full_reason="uv.lock is a full trigger \x1b[31m"))
    operations._emit_end(replace(request, mode=C.Mode.FULL, argv=()),
                         forced, 0.0)
    err = capsys.readouterr().err
    assert "full suite (uv.lock is a full trigger " in err
    assert "\x1b" not in err
    assert "gate at spec end" not in err
    assert "coverage gate" not in err

    clean = replace(base, selection=_report_for_end(deferred=0))
    operations._emit_end(request, clean, 0.0)
    err = capsys.readouterr().err
    assert "deferred" not in err and "gate at spec end" not in err


def _report_for_end(*, deferred):
    return C.SelectionReport(
        engine="dynamic", iteration=True, run_now=12, deferred=deferred,
        deferred_by_reason=(() if not deferred
                            else (("b-static", "pkg/models.py", deferred),)),
        deferred_by_file=(() if not deferred
                          else (("tests/test_m.py", deferred),)),
        gate_recorded=True)


@pytest.mark.parametrize("command", [
    ("plan",), ("status",), ("doctor", "--offline"), ("--changed",)])
def test_fingerprint_never_runs_outside_execute(case, command):
    # Oracle: spec R42 - planning stays pure: `plan`, `status`, `doctor` and a
    # changed run that executes nothing never run the declared command. The
    # command writes a marker file only when it runs.
    domain = case.domain()
    root = _conditional_project(case, domain, fingerprint=False)
    config_path = root / ".ptest.toml"
    marker = root.parent / f"{root.name}-fingerprint-ran"
    config_path.write_text(config_path.read_text() + (
        "ambient_fingerprint = [" + json.dumps(sys.executable) + ', "-c", '
        + json.dumps(f"open({str(marker)!r}, 'w').close()") + "]\n"))
    subprocess.run(["git", "-C", str(root), "commit", "-qam", "declare"],
                   check=True)

    done = subprocess.run(
        [sys.executable, "-m", "ptest", "--fixture-domain", str(domain.root),
         *command],
        cwd=root, capture_output=True, timeout=60,
        env={name: value for name, value in os.environ.items()
             if name not in support.CONTROL_VARS})

    assert not marker.exists(), (command, done.returncode,
                                 done.stderr.decode()[-1500:])


def test_fingerprint_never_runs_in_refine_or_preview(case, monkeypatch):
    # Oracle: spec R42/N11 - planning (`refine`, `preview`) is pure.
    from ptest import selection_engine

    domain = case.domain()
    root = _conditional_project(case, domain)
    config = _fingerprint_config(root)

    def boom(*args, **kwargs):
        raise AssertionError("planning must never run the fingerprint command")

    monkeypatch.setattr(ambient_fingerprint, "compute", boom)
    from ptest import impact

    top = impact.git_top(root)
    static = impact.plan(top, root, config, ("tests/test_native.py",))
    selection_engine.refine(domain, top, root, config,
                            ("tests/test_native.py",), static)
    selection_engine.preview(domain, top, root, config,
                             ("tests/test_native.py",))


@pytest.mark.parametrize("code,stop,status,exit_code", [
    ("no-tests-needed", True, C.Status.NO_TESTS_NEEDED, 0),
    ("no-tests-needed", False, C.Status.INCOMPLETE, 70),
    ("state-unavailable", False, C.Status.INCOMPLETE, 70),
    ("changed-during-run", False, C.Status.INCOMPLETE, 70),
    ("unknown-input", False, C.Status.INCOMPLETE, 70),
])
def test_no_tests_needed_stop_is_completed_decision(
        case, monkeypatch, code, stop, status, exit_code):
    # Oracle: spec R44 - only a stopped handoff whose reason is
    # no-tests-needed AND that the controller decided (nothing left to run)
    # is a completed policy decision; every other stop stays incomplete.
    domain = case.domain()
    root = _conditional_project(case, domain)
    config = _fingerprint_config(root)
    after = _spy_after_run(monkeypatch)

    def decide(state, **kwargs):
        state.ran = True
        state.stop = stop
        return operations._reason(code, "table row")

    monkeypatch.setattr(operations, "_decide_ambient", decide)

    result = operations.execute(domain, config, _conditional_request())

    assert (result.status, result.exit_code) == (status, exit_code)
    assert result.full_gate_eligible is False
    if status is C.Status.NO_TESTS_NEEDED:
        assert result.runner_exit_code == 0
        assert after == []
        assert not any(r.code == "protocol-mismatch" for r in result.reasons)


def test_no_tests_needed_stop_on_the_advanced_tier(case, monkeypatch):
    # Oracle: spec R44 - the completed decision also holds for a project on
    # the advanced (coverage) tier, whose result is published to history; the
    # existing advanced no-tests-needed path is the precedent.
    domain = case.domain()
    root = _conditional_project(case, domain)
    config_path = root / ".ptest.toml"
    config_path.write_text(config_path.read_text().replace(
        'args = ["-q", "-p", "no:xdist"]',
        'args = ["-q", "-p", "no:xdist", "--cov", "--cov-report", "term"]'))
    subprocess.run(["git", "-C", str(root), "commit", "-qam", "advanced"],
                   check=True)
    config = _fingerprint_config(root)
    assert operations.adapter_for(config.runner.kind).qualified_profile(
        config) is not None
    _stub_fingerprint(monkeypatch, ambient_fingerprint.Outcome(_FP_A, None, ()))
    after = _spy_after_run(monkeypatch)

    result = operations.execute(domain, config, _conditional_request())

    assert (result.status, result.exit_code) == (C.Status.NO_TESTS_NEEDED, 0)
    assert after == []
    assert scheduler.reconcile(domain)[0].state is C.LeaseState.RELEASED
