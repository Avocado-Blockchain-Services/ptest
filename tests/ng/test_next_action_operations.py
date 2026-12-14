"""0.8.0 operations side of the ``next:`` decision.

Oracle: docs/specs/2026-12-14-ptest-0.8.0-next-action.md (rows 1-11, D3, D8,
D9, N3, A3, A4) and .pipeline design section 2.4/2.5: every RunResult that
``operations.execute`` returns carries ``next_action``; the ``--result-json``
envelope holds the same decision; repeat detection reads a private
``next-outcome.json`` marker (a digest, never argv) and fails open to
``rerun-once``.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import support
from ptest import contracts as C, config as config_api, history, next_action
from ptest import operations, progress
from ptest import selection_store as S

K = C.NextActionKind
_COMMAND_FIXTURE = Path(__file__).parent / "fixtures" / "command" / "command.py"
_GUARD_FAULTS = _COMMAND_FIXTURE.with_name("guard_faults.py")


def _project(case, domain, *, args=("exit", "0")):
    root = case.project(domain, kind="command")
    shutil.copy2(_COMMAND_FIXTURE, root / "command.py")
    project_id = (root / ".ptest.toml").read_text(encoding="utf-8").split(
        'project_id = "', 1)[1].split('"', 1)[0]
    (root / ".ptest.toml").write_text(
        "version = 1\n"
        f'project_id = "{project_id}"\n'
        "[runner]\n"
        f"launcher = {json.dumps([sys.executable, 'command.py'])}\n"
        f"args = {json.dumps(list(args))}\n"
        "full_args = []\n"
        'kind = "command"\n'
        'lifecycle = "cooperative-process-group"\n', encoding="utf-8")
    (root / "input.txt").write_text("one", encoding="utf-8")
    support.init_git_repo(root)
    return root


def _fault(monkeypatch, mode):
    monkeypatch.setenv("TEST_GUARD_FAULT", mode)
    monkeypatch.setattr(
        operations, "_GUARD_SCRIPT",
        f"exec(compile(open({_GUARD_FAULTS.as_posix()!r}).read(),"
        " 'guard_faults', 'exec'))")


def _run(root, domain, *, mode=C.Mode.SCOPED, name="out.json", **options):
    config = config_api.resolve_config(root).config
    path = root / name
    path.unlink(missing_ok=True)
    # Each call is one run, as cli.main makes it: the once-per-run -v hint
    # must not depend on which test ran earlier in this worker.
    progress.reset()
    result = operations.execute(domain, config, C.RunRequest(
        mode=mode, result_path=name, **options))
    return result, json.loads(path.read_text(encoding="utf-8"))


def _doc(document):
    return document["next_action"]


def _stable(text):
    """Stderr with per-run volatile fields (durations, run ids, paths)
    masked, one entry per line so an extra or missing line is visible."""
    text = re.sub(r"\b[0-9a-f]{12,64}\b", "<id>", text)
    text = re.sub(r"\d+(\.\d+)?\s?(ms|s|m)\b", "<dur>", text)
    text = re.sub(r"/\S+", "<path>", text)
    return [line for line in text.splitlines() if line.strip()]


def _markers(domain):
    return sorted(domain.root.rglob("next-outcome.json"))


def _checkout_dir(domain, root):
    config = config_api.resolve_config(root).config
    checkout = operations._checkout(config)
    return domain.root / "checkouts" / checkout.checkout_id


INCOMPLETE = "problem:execution-timeout:0"


def test_green_run_json_equals_result(case):
    domain = case.domain()
    root = _project(case, domain)
    result, document = _run(root, domain)
    assert (result.status, result.exit_code) == (C.Status.PASSED, 0)
    assert result.next_action == C.NextAction(
        action=K.CONTINUE, command=None, reason="passed")
    assert _doc(document) == C.next_action_dict(result.next_action)


def test_failing_run_is_fix_failures(case):
    domain = case.domain()
    root = _project(case, domain, args=("exit", "1"))
    result, document = _run(root, domain)
    assert result.status is C.Status.FAILED
    assert result.next_action.action is K.FIX_FAILURES
    assert result.next_action.command == "ptest"
    assert _doc(document) == C.next_action_dict(result.next_action)


def test_incomplete_twice_is_rerun_once_then_report(case, monkeypatch):
    """Acceptance 3: the same exit-70 outcome on the same tree and command."""
    domain = case.domain()
    root = _project(case, domain)
    _fault(monkeypatch, INCOMPLETE)
    first, doc1 = _run(root, domain)
    second, doc2 = _run(root, domain)
    assert first.exit_code == second.exit_code == 70
    assert first.next_action == C.NextAction(
        action=K.RERUN_ONCE, command=None, reason="execution-timeout")
    assert second.next_action == C.NextAction(
        action=K.REPORT, command=None, reason="execution-timeout repeated")
    assert _doc(doc1) == C.next_action_dict(first.next_action)
    assert _doc(doc2) == C.next_action_dict(second.next_action)


def test_changed_tree_resets_the_repeat(case, monkeypatch):
    domain = case.domain()
    root = _project(case, domain)
    _fault(monkeypatch, INCOMPLETE)
    _run(root, domain)
    (root / "input.txt").write_text("two", encoding="utf-8")
    again, _ = _run(root, domain)
    assert again.next_action.action is K.RERUN_ONCE


def test_changed_scopes_reset_the_repeat(case, monkeypatch):
    domain = case.domain()
    root = _project(case, domain)
    _fault(monkeypatch, INCOMPLETE)
    _run(root, domain, argv=("a",))
    other, _ = _run(root, domain, argv=("b",))
    assert other.next_action.action is K.RERUN_ONCE
    same, _ = _run(root, domain, argv=("b",))
    assert same.next_action.action is K.REPORT


def test_an_intervening_green_run_resets_the_repeat(case, monkeypatch):
    domain = case.domain()
    root = _project(case, domain)
    _fault(monkeypatch, INCOMPLETE)
    _run(root, domain)
    monkeypatch.delenv("TEST_GUARD_FAULT")
    monkeypatch.undo()
    green, _ = _run(root, domain)
    assert green.status is C.Status.PASSED
    assert _markers(domain) == []
    _fault(monkeypatch, INCOMPLETE)
    again, _ = _run(root, domain)
    assert again.next_action.action is K.RERUN_ONCE


def test_ownership_uncertain_repeated_releases_the_stuck_run(case, monkeypatch):
    domain = case.domain()
    root = _project(case, domain)
    _fault(monkeypatch, "problem:ownership-uncertain:0")
    first, _ = _run(root, domain)
    second, document = _run(root, domain)
    assert first.next_action.action is K.RERUN_ONCE
    assert second.next_action == C.NextAction(
        action=K.RUN, command=f"ptest release {second.run_id}",
        reason="ownership-uncertain repeated")
    assert _doc(document)["command"] == f"ptest release {second.run_id}"


def _corrupt_marker(path):
    path.write_text("not json", encoding="utf-8")


def _oversized_marker(path):
    path.write_text(json.dumps({"version": 1, "key": "a" * 64,
                                "pad": "x" * 400}), encoding="utf-8")


def _symlink_marker(path):
    target = path.with_name("elsewhere.json")
    target.write_text(json.dumps({"version": 1, "key": "a" * 64}),
                      encoding="utf-8")
    path.unlink()
    path.symlink_to(target)


@pytest.mark.parametrize("damage", [_corrupt_marker, _oversized_marker,
                                    _symlink_marker])
def test_damaged_marker_fails_open_to_rerun_once(case, monkeypatch, damage):
    domain = case.domain()
    root = _project(case, domain)
    _fault(monkeypatch, INCOMPLETE)
    _run(root, domain)
    (marker,) = _markers(domain)
    damage(marker)
    again, _ = _run(root, domain)
    assert again.next_action.action is K.RERUN_ONCE
    assert again.exit_code == 70


def test_green_run_in_a_fresh_domain_creates_no_history_state(case):
    domain = case.domain()
    root = _project(case, domain)
    before = sorted(p.name for p in domain.root.iterdir())
    result, _ = _run(root, domain)
    assert result.status is C.Status.PASSED
    assert _markers(domain) == []
    assert not (domain.root / "checkouts").exists()
    assert "checkouts" not in before


def test_marker_holds_a_digest_never_argv(case, monkeypatch):
    domain = case.domain()
    root = _project(case, domain)
    _fault(monkeypatch, INCOMPLETE)
    _run(root, domain, argv=("$(id)", "secret-scope"))
    (marker,) = _markers(domain)
    raw = marker.read_bytes()
    assert b"$(id)" not in raw and b"secret-scope" not in raw
    value = json.loads(raw)
    assert set(value) == {"version", "key"}
    assert len(value["key"]) == 64


def test_quiet_changes_nothing_in_the_json(case, monkeypatch):
    domain = case.domain()
    root = _project(case, domain, args=("exit", "1"))
    loud, doc_loud = _run(root, domain)
    quiet, doc_quiet = _run(root, domain, quiet=True)
    assert _doc(doc_loud) == _doc(doc_quiet)
    assert loud.next_action == quiet.next_action


def test_config_uncommitted_is_tell_user_in_result_and_json(case):
    domain = case.domain()
    root = _project(case, domain)
    result, document = _run(root, domain, config_uncommitted=True)
    assert result.status is C.Status.PASSED
    assert result.next_action == C.NextAction(
        action=K.TELL_USER, command=None,
        reason=next_action.TOML_UNCOMMITTED_REASON)
    assert _doc(document) == C.next_action_dict(result.next_action)


def test_gate_refusal_is_run_doctor_fix_in_result_and_json(case, monkeypatch):
    domain = case.domain()
    root = _project(case, domain)
    monkeypatch.setattr(
        operations, "_gate_refusal",
        lambda *a, **k: S.GateRefusal(code="unknown-input", paths=(".env",),
                                      total=1))
    result, document = _run(root, domain, mode=C.Mode.FULL)
    assert result.status is C.Status.PASSED
    assert result.next_action == C.NextAction(
        action=K.RUN, command="ptest doctor --fix",
        reason=next_action.BASELINE_REFUSED)
    assert _doc(document) == C.next_action_dict(result.next_action)


def test_last_gate_refusal_decides_even_when_quiet(case, monkeypatch):
    domain = case.domain()
    root = _project(case, domain)
    monkeypatch.setattr(operations, "_last_gate_refused",
                        lambda *a, **k: True)
    result, document = _run(root, domain, quiet=True)
    assert result.next_action.command == "ptest doctor --fix"
    assert result.next_action.reason == next_action.LAST_GATE_REFUSED
    assert _doc(document)["action"] == "run"


def test_last_gate_refused_is_false_for_non_selection_projects(case):
    domain = case.domain()
    root = _project(case, domain)
    config = config_api.resolve_config(root).config
    checkout = operations._checkout(config)
    assert operations._last_gate_refused(
        domain, checkout, C.RunRequest(mode=C.Mode.SCOPED), config) is False
    assert operations._last_gate_refused(None, None, None, None) is False


def _coverage_args(declared=True, **request):
    config = SimpleNamespace(runner=SimpleNamespace(
        coverage_args=("--cov",) if declared else ()))
    base = dict(mode=C.Mode.FULL, next_hint=False)
    base.update(request)
    return C.RunRequest(**base), config


@pytest.mark.parametrize("declared, request_kw, expected", [
    (True, {}, True),
    (False, {}, False),
    (True, {"coverage": True}, False),
    (True, {"mode": C.Mode.SCOPED}, False),
    (True, {"changed_note": "forced"}, False),
])
def test_coverage_owed_matches_the_end_line_condition(declared, request_kw,
                                                      expected):
    request, config = _coverage_args(declared, **request_kw)
    result = SimpleNamespace(status=C.Status.PASSED, selection=None,
                             signal=None)
    assert operations._coverage_owed(request, result, config) is expected


def test_coverage_owed_needs_a_green_run():
    request, config = _coverage_args()
    failed = SimpleNamespace(status=C.Status.FAILED, selection=None,
                             signal=None)
    assert operations._coverage_owed(request, failed, config) is False


def test_coverage_owed_decides_continue_with_the_gate_reason(case, monkeypatch):
    domain = case.domain()
    root = _project(case, domain)
    monkeypatch.setattr(operations, "_coverage_owed", lambda *a, **k: True)
    result, document = _run(root, domain, mode=C.Mode.FULL)
    assert result.next_action == C.NextAction(
        action=K.CONTINUE, command=None, reason=progress.COVERAGE_OWED)
    assert _doc(document) == C.next_action_dict(result.next_action)


def test_skip_and_join_results_carry_a_note(case, monkeypatch):
    domain = case.domain()
    root = _project(case, domain)
    green, _ = _run(root, domain)
    for action, note in (("skip", "already verified"),
                         ("join", "joined the running full run")):
        monkeypatch.setattr(
            operations, "_full_pre_admission",
            lambda *a, _a=action, **k: (_a, green, False))
        result, document = _run(root, domain, mode=C.Mode.FULL)
        assert result.next_action.action is K.CONTINUE
        assert result.next_action.reason == note
        assert _doc(document) == C.next_action_dict(result.next_action)


def test_setup_failure_is_fix_setup(case):
    import test_presetup_parallel as presetup

    domain = case.domain(slots=2, jobs=2)
    root, config = presetup._project(case, domain)
    (root / "fail-setup").write_text("1", encoding="utf-8")
    result = operations.execute(domain, config, C.RunRequest(
        mode=C.Mode.SCOPED, result_path="result.json"))
    document = json.loads((root / "result.json").read_text(encoding="utf-8"))
    assert result.exit_origin == "setup"
    assert result.next_action == C.NextAction(
        action=K.FIX_SETUP, command="ptest", reason="setup failed (exit 3)")
    assert _doc(document) == C.next_action_dict(result.next_action)


def test_incomplete_reexport_documents_the_returned_decision(case, monkeypatch):
    """A failed export demotes the result to incomplete; no document exists
    but the returned result still carries a decision for what it now is."""
    domain = case.domain()
    root = _project(case, domain)
    config = config_api.resolve_config(root).config
    (root / "taken.json").write_text("{}", encoding="utf-8")
    result = operations.execute(domain, config, C.RunRequest(
        mode=C.Mode.SCOPED, result_path="taken.json"))
    assert result.status is C.Status.INCOMPLETE
    assert result.next_action is not None
    assert result.next_action.action is K.REPORT


def test_a_crashing_decision_changes_neither_result_nor_output(
        case, monkeypatch, capsys):
    domain = case.domain()
    root = _project(case, domain, args=("exit", "1"))
    plain, _ = _run(root, domain)
    plain_err = _stable(capsys.readouterr().err)

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(next_action, "input_from_result", boom)
    monkeypatch.setattr(history, "record_next_outcome", boom)
    monkeypatch.setattr(history, "read_next_outcome", boom)
    result, document = _run(root, domain)
    crashed_err = _stable(capsys.readouterr().err)
    assert (result.status, result.exit_code) == (plain.status, plain.exit_code)
    assert plain_err, "the plain run must print its end line"
    assert crashed_err == plain_err
    assert result.next_action == next_action.UNAVAILABLE
    assert _doc(document) == C.next_action_dict(next_action.UNAVAILABLE)


def test_unwritable_result_path_writes_no_document_but_still_decides(case):
    """N3 at operations level: an export that cannot be written leaves no
    file; the demoted result still carries the decision for what it is."""
    domain = case.domain()
    root = _project(case, domain)
    config = config_api.resolve_config(root).config
    result = operations.execute(domain, config, C.RunRequest(
        mode=C.Mode.SCOPED, result_path="../escape.json"))
    assert not (root.parent / "escape.json").exists()
    assert result.status is C.Status.INCOMPLETE
    assert result.next_action == C.NextAction(
        action=K.REPORT, command=None, reason="state-unavailable")


def test_history_marker_roundtrip_and_clear(case):
    domain = case.domain()
    root = _project(case, domain)
    config = config_api.resolve_config(root).config
    checkout = operations._checkout(config)
    key = "ab" * 32
    assert history.read_next_outcome(domain, checkout) is None
    history.record_next_outcome(domain, checkout, key)
    assert history.read_next_outcome(domain, checkout) == key
    history.record_next_outcome(domain, checkout, "zz")
    assert history.read_next_outcome(domain, checkout) == key
    history.record_next_outcome(domain, checkout, None)
    assert history.read_next_outcome(domain, checkout) is None
    assert _markers(domain) == []
