"""0.8.1 follow-ups to the 0.8.0 ``next:`` line.

Oracles:
- Bug report (0.8.0 final review): after ``ptest doctor --fix`` declared the
  paths the last gate refused on, every green iteration run still ended
  ``run ptest doctor --fix`` until the next ``--full`` published, so agents
  reran a no-op doctor. Once the current config declares every named path,
  the decision is no longer row 9 and the reminder line says so.
- Spec 2026-12-14 acceptance 4 (row 9), from a real snapshot through the
  real ``_gate_refusal`` and ``_next_input`` (the 0.8.0 tests stubbed
  ``_gate_refusal``).
- Bug report (0.8.0 release): ``ptest --full`` right after ``ptest update``
  reran the whole suite, because the gate's compatibility identity held the
  path of ptest's own interpreter, which is the versioned bundle path. The
  identity now binds the ptest code that runs inside the test process instead.
"""
from __future__ import annotations

import sys
import types
from array import array
from pathlib import Path

import pytest

from ptest import contracts as C, next_action, operations, source
from ptest import selection_store as S

PROJ = "ab" * 16
COMMIT = "ab" * 20
NODE = "tests/test_a.py::test_one"
NOW = 1_000_000.0


# ---- shared builders ---------------------------------------------------------

def _run():
    return S.RunDependencies(
        vocabulary=S.DepVocabulary(paths=("tests/test_a.py", "pkg/a.py"),
                                   functions=((1, "f"),), fixtures=()),
        nodes={NODE: S.RecordedNode(
            nodeid=NODE, outcome="passed",
            deps=S.ContextDeps(functions=array("I"), modules=array("I"),
                               data=array("I"), opaque=False),
            fixtures=array("I"))},
        fixtures={}, ambient=S.ContextDeps(
            functions=array("I"), modules=array("I"), data=array("I"),
            opaque=False),
        complete=True, recording=True, python=(3, 12), inactive_reason=None,
        notes=())


def _record_refusal(domain, paths, total):
    store = S.open_store(domain, PROJ, create=True)
    try:
        store.update(_run(), run_id="11" * 16, recorded_at=NOW - 10,
                     compatibility="c", full=True,
                     digests={"tests/test_a.py": "aa" * 32,
                              "pkg/a.py": "aa" * 32},
                     gate=C.GateMarker(commit=COMMIT, dirty={},
                                       recorded_at=NOW - 3600),
                     refusal=S.GateRefusal(code="unknown-input",
                                           paths=tuple(paths), total=total))
    finally:
        store.close()


def _selection(**declared):
    fields = dict(enabled=True, closed_inputs=False,
                  input_roots=("src", "tests"), ignored_inputs=(),
                  environment=(), full_triggers=("pyproject.toml",),
                  always=(), no_tests=(), non_input_outputs=(),
                  full_ratio=0.70, groups=())
    fields.update(declared)
    return C.SelectionPolicy(**fields)


def _checkout():
    return C.CheckoutIdentity(project_id=PROJ, checkout_id="cd" * 16,
                              root=Path("/tmp/proj"))


_LOUD = types.SimpleNamespace(quiet=False, setup_only=False)


# ---- the doctor --fix loop ---------------------------------------------------

# (refused paths, total, declared tables, still refused?)
DECLARED_ROWS = [
    ("none-declared", (".env",), 1, {}, True),
    ("env-as-output", (".env",), 1, {"non_input_outputs": (".env",)}, False),
    ("data-as-input", ("data/x.csv",), 1, {"ignored_inputs": ("data",)},
     False),
    ("one-of-two", (".env", "data/x.csv"), 2,
     {"non_input_outputs": (".env",)}, True),
    ("both-tables", (".env", "data/x.csv"), 2,
     {"non_input_outputs": (".env",), "ignored_inputs": ("data",)}, False),
    # doctor --fix declares every listed path at once; the record names
    # three, so all three declared reads as fixed. A still-undeclared rest
    # makes the next gate refuse again, which brings the suggestion back.
    ("named-three-of-five", ("a/1", "a/2", "a/3"), 5,
     {"non_input_outputs": ("a",)}, False),
    ("prefix-is-literal", (".env",), 1, {"non_input_outputs": (".en",)}, True),
]


@pytest.mark.parametrize("row,paths,total,declared,refused", DECLARED_ROWS,
                         ids=[r[0] for r in DECLARED_ROWS])
def test_last_gate_refusal_follows_the_current_config(
        domain_factory, case, row, paths, total, declared, refused):
    domain = domain_factory()
    _record_refusal(domain, paths, total)
    config = case.config(runner_kind="pytest",
                         selection=_selection(**declared))
    assert operations._last_gate_refused(
        domain, _checkout(), _LOUD, config) is refused


def test_reminder_line_stops_asking_for_doctor_once_declared(
        domain_factory, case, capsys):
    domain = domain_factory()
    _record_refusal(domain, (".env",), 1)
    undeclared = case.config(runner_kind="pytest", selection=_selection())
    operations._emit_last_gate_refusal(domain, _checkout(), _LOUD, undeclared)
    assert capsys.readouterr().err.endswith("fix: ptest doctor --fix\n")

    declared = case.config(runner_kind="pytest", selection=_selection(
        non_input_outputs=(".env",)))
    operations._emit_last_gate_refusal(domain, _checkout(), _LOUD, declared)
    err = capsys.readouterr().err
    assert err.startswith("ptest: last gate at abababababab (")
    assert "doctor --fix" not in err
    assert err.endswith(
        "declared since: the next ptest --full records a baseline\n")


def test_declared_check_failure_keeps_the_doctor_suggestion(domain_factory):
    # A config the check cannot read never hides the refusal (fail closed).
    domain = domain_factory()
    _record_refusal(domain, (".env",), 1)
    stub = types.SimpleNamespace(
        selection=types.SimpleNamespace(enabled=True),
        runner=types.SimpleNamespace(kind=C.RunnerKind.PYTEST))
    assert operations._last_gate_refused(domain, _checkout(), _LOUD, stub)


@pytest.mark.parametrize("path,declared", [
    (".env", {"non_input_outputs": (".env",)}),
    ("data/x.csv", {"ignored_inputs": ("data",)}),
    ("graphify-out/graph.json", {}),        # built-in output
    ("pkg/.mypy_cache/x", {}),              # built-in cache at any depth
])
def test_declared_helper_matches_the_snapshot_rule(case, path, declared):
    config = case.config(runner_kind="pytest",
                         selection=_selection(**declared))
    assert source.gitignored_path_declared(config, path)
    bare = case.config(runner_kind="pytest", selection=_selection())
    assert source.gitignored_path_declared(bare, path) is bool(
        path.startswith(("graphify-out/", "pkg/.mypy_cache/")))


# ---- acceptance 4 with a real refused gate snapshot -----------------------------

def _refused_gate(case, declared):
    """A real snapshot of a repo whose only difference from a clean tree is
    an undeclared gitignored file, decided through the real ``_gate_refusal``
    and ``_next_input`` (0.8.0 stubbed ``_gate_refusal``)."""
    from support import init_git_repo as _init

    domain = case.domain()
    repo = domain.root / "repo"
    _init(repo, files={"tests/test_a.py": "pass\n",
                       ".gitignore": "local.env\n"}, message="initial")
    (repo / "local.env").write_text("SECRET=1\n", encoding="utf-8")
    source.ensure_fingerprint_key(domain)
    checkout = case.checkout(domain)
    object.__setattr__(checkout, "root", repo)
    config = case.config(checkout=checkout, runner_kind="pytest",
                         selection=_selection(**declared))
    snap = source.snapshot(domain, config, None, None,
                           runtime_identity="a" * 64)
    result = case.result(status=C.Status.PASSED, input_before=snap,
                         input_after=snap)
    facts = operations._NextFacts(domain=domain, config=config,
                                  checkout=checkout,
                                  request=case.request(mode=C.Mode.FULL))
    return snap, next_action.decide_next(operations._next_input(result, facts))


def test_a_real_refused_gate_decides_run_doctor_fix(case):
    snap, got = _refused_gate(case, {})
    assert not snap.clean
    assert [c.new for c in snap.changes if c.kind == "ignored"] == ["local.env"]
    assert got == C.NextAction(action=C.NextActionKind.RUN,
                               command="ptest doctor --fix",
                               reason=next_action.BASELINE_REFUSED)
    assert "SECRET" not in got.reason


def test_the_same_gate_with_the_file_declared_decides_continue(case):
    snap, got = _refused_gate(case, {"non_input_outputs": ("local.env",)})
    assert snap.clean
    assert got.action is C.NextActionKind.CONTINUE


# ---- the gate identity survives a ptest update ---------------------------------

def _snapshot_pair(case, monkeypatch, change):
    from support import init_git_repo as _init

    domain = case.domain()
    _init(domain.root / "repo", files={"tests/test_a.py": "pass\n"},
          message="initial")
    source.ensure_fingerprint_key(domain)
    checkout = case.checkout(domain)
    object.__setattr__(checkout, "root", domain.root / "repo")
    config = case.config(checkout=checkout)
    before = source.snapshot(domain, config, None, None,
                             runtime_identity="a" * 64)
    change(monkeypatch)
    after = source.snapshot(domain, config, None, None,
                            runtime_identity="a" * 64)
    assert before.compatibility and after.compatibility
    assert before.digest == after.digest
    return before, after


def test_a_new_ptest_bundle_path_keeps_the_gate_identity(case, monkeypatch):
    before, after = _snapshot_pair(
        case, monkeypatch,
        lambda mp: mp.setattr(sys, "executable",
                              "/home/u/.local/ptest/.ptest-bundles/"
                              "9.9.9-ffff/venv/bin/python"))
    assert before.compatibility == after.compatibility


def test_changed_in_process_ptest_code_changes_the_gate_identity(
        case, monkeypatch):
    before, after = _snapshot_pair(
        case, monkeypatch,
        lambda mp: mp.setattr(source, "_runtime_code_digest",
                              lambda: "ff" * 32))
    assert before.compatibility != after.compatibility


def _runtime_tree(tmp_path):
    root = tmp_path / "runtime"
    root.mkdir()
    (root / "__init__.py").write_text("", encoding="utf-8")
    (root / "pytest_bridge.py").write_text("X = 1\n", encoding="utf-8")
    (root / "protocol-v1.json").write_text("{}", encoding="utf-8")
    return root


def test_runtime_code_digest_tracks_every_shipped_file(tmp_path):
    root = _runtime_tree(tmp_path)
    first = source.runtime_code_digest_of(root)
    assert first == source.runtime_code_digest_of(root)
    (root / "pytest_bridge.py").write_text("X = 2\n", encoding="utf-8")
    second = source.runtime_code_digest_of(root)
    assert second != first
    (root / "vitest_bridge.mjs").write_text("//\n", encoding="utf-8")
    assert source.runtime_code_digest_of(root) != second


def test_runtime_code_digest_ignores_bytecode_caches(tmp_path):
    root = _runtime_tree(tmp_path)
    first = source.runtime_code_digest_of(root)
    cache = root / "__pycache__"
    cache.mkdir()
    (cache / "pytest_bridge.cpython-314.pyc").write_bytes(b"\0\1")
    assert source.runtime_code_digest_of(root) == first


def test_runtime_code_digest_of_the_installed_package_is_stable():
    digest = source._runtime_code_digest()
    assert isinstance(digest, str) and len(digest) == 64
    assert digest == source._runtime_code_digest()
