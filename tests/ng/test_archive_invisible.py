"""Invisibility of ``tests_archive/`` in snapshot, static plan, impact plan, index, planner, ingest.

Oracle: spec ptest optimize O10.3 (archive content is never an input, a test
moved into the archive selects nothing, the config naming the directory wins),
O17.9 (deleting the archive triggers nothing) and design.md 2.2 "Invisibility".
Real temporary git repositories, in process; no pytest run.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from ptest import archive as A
from ptest.adapters import jest as _jest_adapter
from ptest import contracts as C
from ptest import executability as E
from ptest import impact as I
from ptest import init_smoke as SMOKE
from ptest import operations as OPS
from ptest import selection_ingest as ING
from ptest import selection_planner as PL
from ptest import source_index as SX
from ptest.selection import choose_plan
from ptest.source import ensure_fingerprint_key
from ptest.source import snapshot as _snapshot
from support import git, init_git_repo, write_file
from test_selection_planner import IDX, INP, PF, FI, NODE, RUN, SC, SNAP, VB

ARCHIVE_MD = "# Archived tests\n\n| id | cluster | time | reason | covering test |\n|---|---|---|---|---|\n"
TEST_A = "def test_a():\n    assert True\n"
TEST_B = "def test_b():\n    assert True\n"


def snapshot(*args, **kwargs):
    kwargs.setdefault("runtime_identity", "a" * 64)
    return _snapshot(*args, **kwargs)


def _repo(case, extra=None):
    domain = case.domain()
    files = {"src/a.py": "one\n", "tests/test_a.py": TEST_A, "tests/test_b.py": TEST_B}
    files.update(extra or {})
    root = init_git_repo(domain.root / "repo", files=files, message="initial")
    ensure_fingerprint_key(domain)
    return domain, root


def _config(case, domain, **selection):
    checkout = case.checkout(domain)
    object.__setattr__(checkout, "root", domain.root / "repo")
    policy = C.SelectionPolicy(enabled=True, closed_inputs=True,
                               input_roots=("src", "tests"), **selection)
    return case.config(checkout=checkout, selection=policy)


def _changes(snap):
    return [(c.old, c.new, c.kind) for c in snap.changes]


# --- source.snapshot (O10.3, O17.9) -------------------------------------------

def test_tracked_archive_changes_never_move_the_digest(case):
    domain, root = _repo(case, {"tests_archive/ARCHIVE.md": ARCHIVE_MD,
                                "tests_archive/tests/test_old.py": TEST_A})
    config = _config(case, domain)
    before = snapshot(domain, config, None, None)
    assert before.digest is not None and before.clean
    assert not any(f.path.startswith("tests_archive") for f in before.files)

    write_file(root / "tests_archive/tests/test_old.py", "def test_old():\n    assert 1\n")
    write_file(root / "tests_archive/tests/test_new.py", TEST_B)
    write_file(root / "tests_archive/data.bin", b"\x00\x01")
    git(root, "add", "tests_archive/tests/test_new.py")
    edited = snapshot(domain, config, None, None)
    assert edited.digest == before.digest
    assert edited.compatibility == before.compatibility
    assert edited.clean and edited.changes == () and edited.limitations == ()

    git(root, "add", "-A")
    git(root, "commit", "-qm", "edit archive")
    committed = snapshot(domain, config, None, None)
    assert committed.digest == before.digest and committed.clean

    git(root, "rm", "-rq", "tests_archive")
    git(root, "commit", "-qm", "approve")
    removed = snapshot(domain, config, None, None)
    assert removed.digest == before.digest and removed.clean
    assert removed.limitations == ()


def test_committed_archive_edit_is_no_change_since_a_base(case):
    domain, root = _repo(case, {"tests_archive/ARCHIVE.md": ARCHIVE_MD})
    config = _config(case, domain)
    base = git(root, "rev-parse", "HEAD")
    write_file(root / "tests_archive/tests/test_x.py", TEST_A)
    git(root, "add", "-A")
    git(root, "commit", "-qm", "archive")
    snap = snapshot(domain, config, None, base)
    assert snap.changes == () and snap.clean


def test_untracked_and_ignored_archive_files_are_not_inputs(case):
    domain, root = _repo(case)
    write_file(root / ".gitignore", "tests_archive/cache/\n")
    git(root, "add", ".gitignore")
    git(root, "commit", "-qm", "ignore")
    config = _config(case, domain)
    before = snapshot(domain, config, None, None)
    write_file(root / "tests_archive/tests/test_x.py", TEST_A)
    write_file(root / "tests_archive/cache/blob.dat", b"x" * 64)
    after = snapshot(domain, config, None, None)
    assert after.digest == before.digest
    assert after.clean and after.changes == () and after.limitations == ()


def test_git_mv_into_archive_is_a_renamed_change(case):
    domain, root = _repo(case)
    config = _config(case, domain)
    (root / "tests_archive/tests").mkdir(parents=True)
    git(root, "mv", "tests/test_a.py", "tests_archive/tests/test_a.py")
    snap = snapshot(domain, config, None, None)
    assert _changes(snap) == [("tests/test_a.py", "tests_archive/tests/test_a.py", "renamed")]
    assert all(not f.path.startswith("tests_archive") for f in snap.files)


def test_plain_mv_into_archive_is_a_renamed_change(case):
    domain, root = _repo(case)
    config = _config(case, domain)
    write_file(root / "tests_archive/tests/test_a.py", TEST_A)
    (root / "tests/test_a.py").unlink()
    snap = snapshot(domain, config, None, None)
    assert _changes(snap) == [("tests/test_a.py", "tests_archive/tests/test_a.py", "renamed")]
    assert not snap.clean


def test_move_into_archive_with_edited_content_is_still_renamed(case):
    """Git reports delete + add when the moved file no longer resembles the original."""
    domain, root = _repo(case)
    config = _config(case, domain)
    base = git(root, "rev-parse", "HEAD")
    git(root, "rm", "-q", "tests/test_a.py")
    write_file(root / "tests_archive/tests/test_a.py", "# archived\n" + "x = 1\n" * 40)
    git(root, "add", "-A")
    git(root, "commit", "-qm", "archive a")
    assert "R" not in git(root, "diff", "--raw", "--find-renames", base, "HEAD").split()[4][:1]
    snap = snapshot(domain, config, None, base)
    assert ("tests/test_a.py", "tests_archive/tests/test_a.py", "renamed") in _changes(snap)
    assert all(not (c.old or "").startswith("tests_archive") for c in snap.changes)
    assert not any(c.kind == "deleted" and c.old == "tests/test_a.py" for c in snap.changes)


def test_plain_deletion_stays_deleted(case):
    domain, root = _repo(case)
    config = _config(case, domain)
    (root / "tests/test_a.py").unlink()
    snap = snapshot(domain, config, None, None)
    assert _changes(snap) == [("tests/test_a.py", None, "deleted")]


def test_deletion_with_an_unrelated_archive_file_stays_deleted(case):
    domain, root = _repo(case, {"tests_archive/tests/test_b.py": TEST_B})
    config = _config(case, domain)
    (root / "tests/test_a.py").unlink()
    snap = snapshot(domain, config, None, None)
    assert _changes(snap) == [("tests/test_a.py", None, "deleted")]


def test_moving_a_test_back_out_of_the_archive_is_an_added_file(case):
    domain, root = _repo(case, {"tests_archive/tests/test_c.py": TEST_A})
    config = _config(case, domain)
    git(root, "mv", "tests_archive/tests/test_c.py", "tests/test_c.py")
    snap = snapshot(domain, config, None, None)
    assert _changes(snap) == [(None, "tests/test_c.py", "added")]


def test_config_claiming_the_archive_hides_nothing(case):
    domain, root = _repo(case, {"tests_archive/tests/test_old.py": TEST_A})
    config = _config(case, domain, ignored_inputs=("tests_archive",))
    before = snapshot(domain, config, None, None)
    assert any(f.path == "tests_archive/tests/test_old.py" for f in before.files)
    write_file(root / "tests_archive/tests/test_old.py", "def test_old():\n    pass\n")
    after = snapshot(domain, config, None, None)
    assert after.digest != before.digest
    assert ("tests_archive/tests/test_old.py", "tests_archive/tests/test_old.py", "modified") in _changes(after)


# --- selection.choose_plan -----------------------------------------------------

def _policy():
    return C.SelectionPolicy(
        enabled=True, closed_inputs=True, input_roots=("src", "tests"),
        full_triggers=("pyproject.toml",),
        groups=(C.Group(name="t", sources=("src",), tests=("tests",)),))


_FILES = ("tests/test_a.py", "tests/test_b.py", "tests/test_c.py")


def _history(case, config, files=_FILES):
    old = case.history(with_baseline=True).baseline
    return C.HistoryView(baseline=C.Baseline(
        run_id=old.run_id, head=old.head, input_digest=old.input_digest,
        compatibility="test-compat-v1", inventory=case.inventory(files, outcome="passed"),
        policy_digest=hashlib.sha256(repr(config.selection).encode()).hexdigest(),
        created_at=old.created_at))


def _static(case, changes, files=_FILES, **policy_over):
    config = case.config(selection=replace(_policy(), **policy_over))
    snap = replace(case.snapshot(changes=tuple(changes)), baseline_head="a" * 40)
    return choose_plan(config, snap, _history(case, config, files), case.request())


def test_choose_plan_rename_into_archive_selects_nothing(case):
    plan = _static(case, [C.Change(old="tests/test_a.py", new="tests_archive/tests/test_a.py",
                                   kind="renamed")])
    assert plan.execution == "none"
    assert plan.reasons[0].code == "no-tests-needed"


def test_choose_plan_plain_deletion_of_an_inventory_test_is_unchanged(case):
    plan = _static(case, [C.Change(old="tests/test_a.py", new=None, kind="deleted")])
    assert plan.execution == "full"
    assert plan.reasons[0].code == "incomplete-inventory"


def test_choose_plan_archive_paths_are_never_unknown_input(case):
    for kind, old, new in (("added", None, "tests_archive/x/test_z.py"),
                           ("modified", "tests_archive/ARCHIVE.md", "tests_archive/ARCHIVE.md"),
                           ("untracked", None, "tests_archive/tests/test_z.py"),
                           ("deleted", "tests_archive/tests/test_old.py", None)):
        plan = _static(case, [C.Change(old=old, new=new, kind=kind)])
        assert plan.execution == "none", (kind, plan.reasons)


def test_choose_plan_deleting_the_whole_archive_selects_nothing(case):
    plan = _static(case, [
        C.Change(old="tests_archive/ARCHIVE.md", new=None, kind="deleted"),
        C.Change(old="tests_archive/tests/test_a.py", new=None, kind="deleted")])
    assert plan.execution == "none"


def test_choose_plan_still_selects_a_real_change_next_to_an_archive_move(case):
    narrow = (C.Group(name="t", sources=("src",), tests=("tests/test_b.py",)),)
    files = _FILES + ("tests/test_d.py", "tests/test_e.py", "tests/test_f.py")
    plan = _static(case, [
        C.Change(old="tests/test_a.py", new="tests_archive/tests/test_a.py", kind="renamed"),
        C.Change(old="src/a.py", new="src/a.py", kind="modified")],
        files=files, groups=narrow)
    assert plan.execution == "selected"
    assert plan.files == ("tests/test_b.py",)


_MOVE_G = C.Change(old="tests/g/test_0.py", new="tests_archive/tests/g/test_0.py", kind="renamed")
_EDIT_SRC = C.Change(old="src/a.py", new="src/a.py", kind="modified")
_GZ = (("tests/g/test_0.py", "tests/g/test_1.py")
       + tuple(f"tests/z/test_{n}.py" for n in range(8)))


def _gz_groups(g_tests):
    return (C.Group(name="g", sources=("src",), tests=g_tests),
            C.Group(name="z", sources=("src/z",), tests=("tests/z",)))


def test_choose_plan_broad_group_never_reselects_the_moved_test(case):
    plan = _static(case, [_MOVE_G, _EDIT_SRC], files=_GZ, groups=_gz_groups(("tests/g",)))
    assert plan.execution == "selected"
    assert plan.files == ("tests/g/test_1.py",)


def test_choose_plan_always_prefix_never_reselects_the_moved_test(case):
    plan = _static(case, [_MOVE_G, _EDIT_SRC], files=_GZ,
                   groups=_gz_groups(("tests/g/test_1.py",)), always=("tests/g",))
    assert plan.execution == "selected"
    assert plan.files == ("tests/g/test_1.py",)


def test_choose_plan_prior_failure_in_the_moved_test_is_not_selected(case):
    config = case.config(selection=replace(_policy(), groups=_gz_groups(("tests/g",))))
    history = replace(_history(case, config, _GZ), obligations=(C.Obligation(
        file="tests/g/test_0.py", test_id="tests/g/test_0.py::test_a", sequence=1,
        source_digest=None, compatibility=None, reason="failed"),))
    snap = replace(case.snapshot(changes=(_MOVE_G,)), baseline_head="a" * 40)
    plan = choose_plan(config, snap, history, case.request())
    assert "tests/g/test_0.py" not in plan.files
    assert plan.execution == "full"


def test_choose_plan_config_wins_over_hiding(case):
    claimed = dict(always=(), ignored_inputs=("tests_archive",))
    plan = _static(case, [C.Change(old="tests/test_a.py", new="tests_archive/tests/test_a.py",
                                   kind="renamed")], **claimed)
    assert plan.execution == "full"
    assert plan.reasons[0].code == "incomplete-inventory"


def test_choose_plan_full_trigger_naming_the_archive_wins(case):
    plan = _static(case, [C.Change(old=None, new="tests_archive/conftest.py", kind="added")],
                   full_triggers=("tests_archive/conftest.py",))
    assert plan.execution == "full"
    assert plan.reasons[0].code == "policy-changed"


# --- impact.plan (static plan, O10.3) ------------------------------------------

def _impact_config(**selection):
    sel = {"enabled": True, "closed_inputs": False}
    sel.update(selection)
    return C.Config(
        runner=C.RunnerConfig(kind=C.RunnerKind.PYTEST, launcher=("uv",), test_roots=("tests",)),
        setup=None, resources=C.ResourceConfig(), selection=C.SelectionPolicy(**sel),
        project_id="ab" * 16)


def _impact_repo(tmp_path):
    files = {"pkg/__init__.py": "", "pkg/lib.py": "VALUE = 1\n",
             "tests/test_a.py": "from pkg.lib import VALUE\n\ndef test_a():\n    assert VALUE\n"}
    for n in range(3):
        files[f"tests/test_x{n}.py"] = "def test_x():\n    assert True\n"
    init_git_repo(tmp_path, files=files)
    return tmp_path


def _impact(root, config, base=None):
    changed = I.changed_files(root, I.Base(sha=base, label="x"))
    return I.plan(root, root, config, changed)


def test_impact_plan_move_into_archive_is_not_a_change(tmp_path):
    root = _impact_repo(tmp_path)
    (root / "tests_archive/tests").mkdir(parents=True)
    git(root, "mv", "tests/test_a.py", "tests_archive/tests/test_a.py")
    verdict = _impact(root, _impact_config())
    assert verdict.kind == "none"
    assert verdict.changed == ()


def test_impact_plan_unstaged_move_is_not_a_change(tmp_path):
    root = _impact_repo(tmp_path)
    write_file(root / "tests_archive/tests/test_a.py", "def test_a():\n    pass\n")
    (root / "tests/test_a.py").unlink()
    verdict = _impact(root, _impact_config())
    assert verdict.kind == "none" and verdict.changed == ()


def test_impact_plan_plain_deletion_keeps_todays_result(tmp_path):
    root = _impact_repo(tmp_path)
    (root / "tests/test_a.py").unlink()
    verdict = _impact(root, _impact_config())
    assert "tests/test_a.py" in verdict.changed


def test_impact_plan_deleting_the_archive_is_not_a_change(tmp_path):
    root = _impact_repo(tmp_path)
    write_file(root / "tests_archive/ARCHIVE.md", ARCHIVE_MD)
    write_file(root / "tests_archive/tests/test_old.py", TEST_A)
    git(root, "add", "-A")
    git(root, "commit", "-qm", "archive")
    base = git(root, "rev-parse", "HEAD~1")
    git(root, "rm", "-rq", "tests_archive")
    verdict = _impact(root, _impact_config(), base)
    assert verdict.kind == "none" and verdict.changed == ()


def test_impact_plan_archive_edits_in_a_commit_range_are_not_changes(tmp_path):
    root = _impact_repo(tmp_path)
    base = git(root, "rev-parse", "HEAD")
    write_file(root / "tests_archive/tests/test_old.py", TEST_A)
    write_file(root / "tests_archive/ARCHIVE.md", ARCHIVE_MD)
    git(root, "add", "-A")
    git(root, "commit", "-qm", "archive")
    verdict = _impact(root, _impact_config(), base)
    assert verdict.kind == "none" and verdict.changed == ()


def test_impact_plan_config_naming_the_archive_hides_nothing(tmp_path):
    root = _impact_repo(tmp_path)
    write_file(root / "tests_archive/tests/test_old.py", TEST_A)
    config = _impact_config(input_roots=("tests_archive",))
    verdict = _impact(root, config)
    assert "tests_archive/tests/test_old.py" in verdict.changed


def test_impact_relevant_paths_drop_hidden_and_moved_paths(tmp_path):
    root = _impact_repo(tmp_path)
    write_file(root / "tests_archive/tests/test_a.py", "def test_a():\n    pass\n")
    (root / "tests/test_a.py").unlink()
    kept = I.relevant_paths(root, root, _impact_config(),
                            ["tests/test_a.py", "tests_archive/tests/test_a.py", "pkg/lib.py"])
    assert kept == frozenset({"pkg/lib.py"})


def test_impact_moved_conftest_still_triggers(tmp_path):
    root = _impact_repo(tmp_path)
    write_file(root / "tests/conftest.py", "X = 1\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "conftest")
    write_file(root / "tests_archive/tests/conftest.py", "X = 1\n")
    (root / "tests/conftest.py").unlink()
    assert _impact(root, _impact_config()).kind == "full"


# --- index walk ---------------------------------------------------------------

def _tree(root):
    write_file(root / "pkg/lib.py", "VALUE = 1\n")
    write_file(root / "tests/test_a.py", TEST_A)
    write_file(root / "tests_archive/tests/test_old.py", TEST_A)
    write_file(root / "tests_archive/helper.py", "X = 1\n")


def test_iter_python_files_skips_the_archive(tmp_path):
    _tree(tmp_path)
    assert sorted(SX.iter_python_files(tmp_path)) == ["pkg/lib.py", "tests/test_a.py"]
    assert sorted(SX.iter_python_files(tmp_path, _impact_config())) == ["pkg/lib.py", "tests/test_a.py"]


def test_iter_python_files_with_a_claiming_config_walks_the_archive(tmp_path):
    _tree(tmp_path)
    config = _impact_config(input_roots=("tests_archive",))
    assert "tests_archive/tests/test_old.py" in set(SX.iter_python_files(tmp_path, config))


def test_nested_directory_named_like_the_archive_is_walked(tmp_path):
    _tree(tmp_path)
    write_file(tmp_path / "pkg/tests_archive/mod.py", "Y = 1\n")
    assert "pkg/tests_archive/mod.py" in set(SX.iter_python_files(tmp_path))


def test_build_project_index_never_indexes_the_archive(tmp_path):
    _tree(tmp_path)
    index = SX.build_project_index(tmp_path, _impact_config(), key=None, cache=None)
    assert set(index.files) == {"pkg/lib.py", "tests/test_a.py"}
    assert index.test_files == frozenset({"tests/test_a.py"})


def test_build_project_index_with_a_claiming_config_indexes_it(tmp_path):
    _tree(tmp_path)
    index = SX.build_project_index(
        tmp_path, _impact_config(input_roots=("tests_archive",)), key=None, cache=None)
    assert "tests_archive/tests/test_old.py" in index.files


def test_engine_digests_skip_the_archive(tmp_path):
    from ptest import selection_engine as E
    _tree(tmp_path)
    digests = E._current_digests(b"k" * 32, tmp_path, None)
    assert set(digests) == {"pkg/lib.py", "tests/test_a.py"}
    claimed = E._current_digests(b"k" * 32, tmp_path, None,
                                 config=_impact_config(input_roots=("tests_archive",)))
    assert "tests_archive/tests/test_old.py" in claimed


# --- planner ------------------------------------------------------------------

def test_planner_never_selects_or_escalates_for_an_archived_node():
    vb = VB()
    test_file = "tests_archive/tests/test_b.py"
    nodeid = test_file + "::test_b"
    lib = "pkg/lib.py"
    index = IDX({lib: PF(lib, "d", FI(scopes=[SC("f")])),
                 "tests/test_a.py": PF("tests/test_a.py", "dt", FI(scopes=[SC("test_a")]),
                                       test=True)})
    run = RUN(vb, "r1", {lib: "d", "tests/test_a.py": "dt"}, compat="other-configuration")
    node = NODE(vb, nodeid, test_file, "r1", outcome="failed", funcs=[(lib, "f")])
    decision = PL.plan(INP(index, SNAP(vb, [run], [node])))
    assert decision.files == () and decision.deselect == () and decision.whole_files == ()
    assert decision.selected == 0 and decision.recorded == 0
    assert nodeid not in decision.tiers
    assert all(item[0] != nodeid for item in decision.fallbacks)


def test_planner_node_whose_file_moved_to_the_archive_is_not_selected():
    vb = VB()
    nodeid = "tests/test_gone.py::test_g"
    lib = "pkg/lib.py"
    index = IDX({lib: PF(lib, "d", FI(scopes=[SC("f")]))})
    run = RUN(vb, "r1", {lib: "d"})
    node = NODE(vb, nodeid, "tests/test_gone.py", "r1", outcome="failed", funcs=[(lib, "f")])
    decision = PL.plan(INP(index, SNAP(vb, [run], [node])))
    assert decision.files == () and decision.selected == 0
    assert nodeid not in decision.tiers


# --- ingest -------------------------------------------------------------------

RUN_ID = "ab" * 16


def _deps_payload(pid):
    paths = ["tests/test_a.py", "pkg/a.py", "tests_archive/tests/test_b.py", "tests_archive/d.json"]
    ctx = lambda **kw: {"functions": kw.get("funcs", []), "modules": kw.get("modules", []),
                        "data": kw.get("data", []), "opaque": False}
    return {
        "format": ING.DEPS_FORMAT, "run_id": RUN_ID, "role": "controller", "worker_id": None,
        "pid": pid, "python": [3, 12], "recording": True, "inactive_reason": None,
        "workers": [], "overflow": False, "tamper": False, "deselect": "none", "deselected": 0,
        "paths": paths, "functions": [[1, "f", 10], [2, "g", 5]],
        "ambient": ctx(), "fixtures": [],
        "nodes": [
            {"nodeid": "tests/test_a.py::test_one", "outcome": "passed", "fixtures": [],
             **ctx(funcs=[0, 1], modules=[0, 2], data=[3])},
            {"nodeid": "tests_archive/tests/test_b.py::test_b", "outcome": "passed",
             "fixtures": [], **ctx(funcs=[1])},
        ]}


def _write_report(tmp_path, pid=100):
    reports = tmp_path / "reports"
    reports.mkdir(mode=0o700, exist_ok=True)
    report = reports / ("native-a001-" + "ef" * 16 + ".json")
    path = Path(f"{report}{ING.DEPS_INFIX}{pid}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, json.dumps(_deps_payload(pid)).encode())
    finally:
        os.close(fd)
    return report


def _all_paths(run):
    vocab = run.vocabulary
    return set(vocab.paths)


def test_ingest_drops_hidden_node_ids_and_dependency_paths(tmp_path):
    run = ING.read_run(_write_report(tmp_path), run_id=RUN_ID, expected_workers=1)
    assert run.complete
    assert set(run.nodes) == {"tests/test_a.py::test_one"}
    assert not any(A.is_archive_path(p) for p in _all_paths(run))
    node = run.nodes["tests/test_a.py::test_one"]
    assert not node.deps.opaque
    names = {run.vocabulary.paths[i] for i in node.deps.modules}
    assert names == {"tests/test_a.py"}
    assert len(node.deps.data) == 0


def test_ingest_with_a_claiming_predicate_keeps_the_archive(tmp_path):
    run = ING.read_run(_write_report(tmp_path), run_id=RUN_ID, expected_workers=1,
                       hidden=lambda path: False)
    assert "tests_archive/tests/test_b.py::test_b" in run.nodes
    assert any(A.is_archive_path(p) for p in _all_paths(run))


# --- vitest archive invisibility (R9.2, R10, R20 row 10) -------------------
#
# One test per already-correct site pins the hiding for kind vitest: the
# candidate selection, the smoke candidate, source.snapshot, choose_plan,
# impact.plan, the planner and ingest. The count estimate
# (operations.estimate_test_count) belongs to T5 with the rest of that file.

VITEST_A = "test('a', () => {});\n"


def _vitest_config(test_roots=("src",)):
    return C.Config(
        runner=C.RunnerConfig(kind=C.RunnerKind.VITEST, launcher=("node",),
                              test_roots=test_roots),
        setup=None, resources=C.ResourceConfig(),
        selection=C.SelectionPolicy(enabled=False, closed_inputs=False),
        project_id="ab" * 16)


def _vitest_tree_with_archive(root):
    write_file(root / "src/a.test.ts", VITEST_A + "const extra = 1;\n")
    write_file(root / "tests_archive/ARCHIVE.md", ARCHIVE_MD)
    write_file(root / "tests_archive/src/old.test.ts", VITEST_A)


def test_iter_candidates_skips_hidden_archive_for_vitest(tmp_path):
    _vitest_tree_with_archive(tmp_path)
    config = _vitest_config()
    found = list(E.iter_candidates(
        tmp_path, ".", C.RunnerKind.VITEST, [200], config=config))
    assert "src/a.test.ts" in found
    assert "tests_archive/src/old.test.ts" not in found


def test_iter_candidates_without_archive_md_hides_nothing(tmp_path):
    _vitest_tree_with_archive(tmp_path)
    (tmp_path / "tests_archive/ARCHIVE.md").unlink()
    config = _vitest_config()
    found = list(E.iter_candidates(
        tmp_path, ".", C.RunnerKind.VITEST, [200], config=config))
    assert "src/a.test.ts" in found
    assert "tests_archive/src/old.test.ts" in found


def test_iter_candidates_claimed_archive_is_not_skipped(tmp_path):
    _vitest_tree_with_archive(tmp_path)
    config = _vitest_config(test_roots=("tests_archive",))
    found = list(E.iter_candidates(
        tmp_path, "tests_archive", C.RunnerKind.VITEST, [100], config=config))
    assert "tests_archive/src/old.test.ts" in found


def test_choose_candidate_skips_hidden_archive_for_vitest(tmp_path):
    _vitest_tree_with_archive(tmp_path)
    config = _vitest_config()
    assert (SMOKE.choose_candidate(tmp_path, C.RunnerKind.VITEST, (".",),
                                   config=config) == "src/a.test.ts")


def test_snapshot_digest_ignores_archive_in_a_vitest_layout(case):
    domain = case.domain()
    files = {"src/a.test.ts": VITEST_A, "package.json": "{}\n",
             "tests_archive/ARCHIVE.md": ARCHIVE_MD,
             "tests_archive/src/old.test.ts": VITEST_A}
    root = init_git_repo(domain.root / "repo", files=files, message="initial")
    ensure_fingerprint_key(domain)
    config = _config(case, domain)
    before = snapshot(domain, config, None, None)
    assert before.digest is not None and before.clean
    write_file(root / "tests_archive/src/old.test.ts", "test('o2', () => {});\n")
    after = snapshot(domain, config, None, None)
    assert after.digest == before.digest
    assert after.clean and after.changes == ()


def test_choose_plan_vitest_move_into_archive_selects_nothing(case):
    files = ("src/a.test.ts", "src/b.test.ts", "src/c.test.ts")
    plan = _static(case, [C.Change(old="src/a.test.ts",
                                   new="tests_archive/src/a.test.ts",
                                   kind="renamed")], files=files)
    assert plan.execution == "none"
    assert plan.reasons[0].code == "no-tests-needed"


def test_impact_plan_vitest_move_into_archive_is_not_a_change(tmp_path):
    files = {"package.json": '{"name": "x"}\n', "src/a.test.ts": VITEST_A}
    root = init_git_repo(tmp_path, files=files)
    (root / "tests_archive/src").mkdir(parents=True)
    git(root, "mv", "src/a.test.ts", "tests_archive/src/a.test.ts")
    verdict = _impact(root, _vitest_config())
    assert verdict.kind == "none"
    assert verdict.changed == ()


def test_planner_never_selects_an_archived_vitest_node():
    vb = VB()
    nodeid = "tests_archive/src/a.test.ts"
    lib = "pkg/lib.py"
    index = IDX({lib: PF(lib, "d", FI(scopes=[SC("f")]))})
    run = RUN(vb, "r1", {lib: "d"}, compat="other-configuration")
    node = NODE(vb, nodeid, nodeid, "r1", outcome="failed", funcs=[(lib, "f")])
    decision = PL.plan(INP(index, SNAP(vb, [run], [node])))
    assert decision.files == () and decision.deselect == ()
    assert decision.selected == 0 and decision.recorded == 0
    assert nodeid not in decision.tiers


def _vitest_deps_payload(pid):
    paths = ["src/a.test.ts", "pkg/a.ts", "tests_archive/src/old.test.ts"]
    ctx = lambda **kw: {"functions": kw.get("funcs", []), "modules": kw.get("modules", []),
                        "data": kw.get("data", []), "opaque": False}
    return {
        "format": ING.DEPS_FORMAT, "run_id": RUN_ID, "role": "controller", "worker_id": None,
        "pid": pid, "python": [3, 12], "recording": True, "inactive_reason": None,
        "workers": [], "overflow": False, "tamper": False, "deselect": "none", "deselected": 0,
        "paths": paths, "functions": [[1, "f", 10]],
        "ambient": ctx(), "fixtures": [],
        "nodes": [
            {"nodeid": "src/a.test.ts", "outcome": "passed", "fixtures": [],
             **ctx(funcs=[0], modules=[0, 1])},
            {"nodeid": "tests_archive/src/old.test.ts", "outcome": "passed",
             "fixtures": [], **ctx(funcs=[0])},
        ]}


def test_ingest_drops_hidden_vitest_node_ids(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir(mode=0o700, exist_ok=True)
    report = reports / ("native-a001-" + "ef" * 16 + ".json")
    path = Path(f"{report}{ING.DEPS_INFIX}100")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, json.dumps(_vitest_deps_payload(100)).encode())
    finally:
        os.close(fd)
    run = ING.read_run(report, run_id=RUN_ID, expected_workers=1)
    assert run.complete
    assert set(run.nodes) == {"src/a.test.ts"}
    assert not any(A.is_archive_path(p) for p in _all_paths(run))


# --- jest archive invisibility (J20, J6.4, T5) --------------------------------
#
# A full jest run hides tests_archive/ with the J20 look-ahead only when
# ARCHIVE.md is present and no config claims the directory; a literal
# -o/--onlyChanged scope is refused (J20.4); bare ptest after archiving
# routes every test with the J6.4 note, or back to --changedSince when the
# jest config ignores the archive. Candidates and estimate skip the archive
# for jest, as they do for vitest.

JEST_A = "test('a', () => {});\n"


def _jest_config(test_roots=("src",)):
    return C.Config(
        runner=C.RunnerConfig(kind=C.RunnerKind.JEST, launcher=("node",),
                              test_roots=test_roots),
        setup=None, resources=C.ResourceConfig(),
        selection=C.SelectionPolicy(enabled=False, closed_inputs=False),
        project_id="ab" * 16)


def _jest_tree_with_archive(root):
    write_file(root / "src/a.test.js", JEST_A)
    write_file(root / "tests_archive/ARCHIVE.md", ARCHIVE_MD)
    write_file(root / "tests_archive/src/old.test.js", JEST_A)


def test_iter_candidates_skips_hidden_archive_for_jest(tmp_path):
    _jest_tree_with_archive(tmp_path)
    config = _jest_config()
    found = list(E.iter_candidates(
        tmp_path, ".", C.RunnerKind.JEST, [200], config=config))
    assert "src/a.test.js" in found
    assert "tests_archive/src/old.test.js" not in found


def test_iter_candidates_without_archive_md_hides_nothing(tmp_path):
    _jest_tree_with_archive(tmp_path)
    (tmp_path / "tests_archive/ARCHIVE.md").unlink()
    config = _jest_config()
    found = list(E.iter_candidates(
        tmp_path, ".", C.RunnerKind.JEST, [200], config=config))
    assert "src/a.test.js" in found
    assert "tests_archive/src/old.test.js" in found


def test_iter_candidates_claimed_archive_is_not_skipped_for_jest(tmp_path):
    _jest_tree_with_archive(tmp_path)
    config = _jest_config(test_roots=("tests_archive",))
    found = list(E.iter_candidates(
        tmp_path, "tests_archive", C.RunnerKind.JEST, [100], config=config))
    assert "tests_archive/src/old.test.js" in found


def test_choose_candidate_skips_hidden_archive_for_jest(tmp_path):
    _jest_tree_with_archive(tmp_path)
    config = _jest_config()
    assert (SMOKE.choose_candidate(tmp_path, C.RunnerKind.JEST, (".",),
                                   config=config) == "src/a.test.js")


def test_estimate_skips_the_hidden_archive_for_jest(tmp_path):
    write_file(tmp_path / "tests/a.test.js", JEST_A)
    write_file(tmp_path / "tests/b.test.js", JEST_A)
    write_file(tmp_path / "tests_archive/tests/old.test.js", JEST_A)
    write_file(tmp_path / "tests_archive/ARCHIVE.md", ARCHIVE_MD)
    config = _jest_config(test_roots=(".",))
    assert OPS.estimate_test_count(config, tmp_path) == 2


def _jest_e2e_project(case, domain, fake_exec_node):
    """A committed jest project whose ``node`` only records argv."""
    root = case.project(domain, kind="jest")
    node = str(fake_exec_node(root))
    project_id = (root / ".ptest.toml").read_text(encoding="utf-8").split(
        'project_id = "', 1)[1].split('"', 1)[0]
    (root / ".ptest.toml").write_text(
        "version = 1\n"
        f'project_id = "{project_id}"\n'
        "[runner]\n"
        'kind = "jest"\n'
        f"launcher = {json.dumps([node])}\n"
        "args = []\n"
        "full_args = []\n"
        "coverage_args = []\n"
        'test_roots = ["."]\n'
        "workers = 1\n"
        'lifecycle = "cooperative-process-group"\n'
        "[selection]\n"
        'non_input_outputs = ["node_modules", "node-record.json", '
        '"node-exit"]\n',
        encoding="utf-8")
    entry = root / "node_modules" / "jest" / "bin" / "jest.js"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("// fake jest\n", encoding="utf-8")
    (root / "node_modules" / "jest" / "package.json").write_text(
        json.dumps({"name": "jest", "version": "30.5.2"}),
        encoding="utf-8")
    (root / "package.json").write_text(json.dumps({"name": "proj"}),
                                       encoding="utf-8")
    write_file(root / "tests/a.test.js", JEST_A)
    write_file(root / "src/a.js", "function f() {\n  return 1\n}\n")
    write_file(root / ".gitignore",
               "node_modules/\nnode-record.json\nnode-exit\norder.log\n"
               "ptest-result-*.json\n")
    init_git_repo(root)
    return root


def _node_argv(root):
    return json.loads((root / "node-record.json").read_text(
        encoding="utf-8"))["argv"]


def test_full_run_with_archive_carries_lookahead_once(case, fake_exec_node):
    """J20: a full run with ARCHIVE.md (unclaimed) carries the look-ahead
    exactly once."""
    domain = case.domain()
    root = _jest_e2e_project(case, domain, fake_exec_node)
    (root / "tests_archive").mkdir()
    (root / "tests_archive" / "ARCHIVE.md").write_text(ARCHIVE_MD)
    completed = case.invoke(domain, root, "--full", timeout=60)
    assert completed.code == 0, completed.stderr.decode()
    argv = _node_argv(root)
    lookahead = _jest_adapter.archive_pattern(str(root.resolve()))
    assert argv.count(lookahead) == 1
    assert argv[argv.index("--") + 1:] == [lookahead]


def test_full_run_with_claimed_archive_carries_no_lookahead(
        case, fake_exec_node):
    """J20: a full run with the archive claimed by config hides nothing."""
    domain = case.domain()
    root = _jest_e2e_project(case, domain, fake_exec_node)
    (root / "tests_archive").mkdir()
    (root / "tests_archive" / "ARCHIVE.md").write_text(ARCHIVE_MD)
    with open(root / ".ptest.toml", "a", encoding="utf-8") as handle:
        handle.write('ignored_inputs = ["tests_archive"]\n')
    completed = case.invoke(domain, root, "--full", timeout=60)
    assert completed.code == 0, completed.stderr.decode()
    argv = _node_argv(root)
    assert "--" not in argv
    assert not any(token.startswith("^(") for token in argv)


@pytest.mark.parametrize("flag", ["-o", "--onlyChanged"])
def test_literal_changed_flag_with_archive_is_refused(
        case, fake_exec_node, flag):
    """J20.4: a literal -o/--onlyChanged scope with a hidden archive is
    refused before node starts."""
    domain = case.domain()
    root = _jest_e2e_project(case, domain, fake_exec_node)
    (root / "tests_archive").mkdir()
    (root / "tests_archive" / "ARCHIVE.md").write_text(ARCHIVE_MD)
    completed = case.invoke(domain, root, "--", flag, timeout=60)
    assert completed.code == 2
    assert (f"cannot hide tests_archive/ from {flag}"
            in completed.stderr.decode())
    assert not (root / "node-record.json").exists()


def test_bare_run_after_archiving_runs_every_test_with_note(
        case, fake_exec_node):
    """J6.4: bare ptest after archiving (config ignores nothing) runs '.'
    with the look-ahead and the J6.4 note."""
    domain = case.domain()
    root = _jest_e2e_project(case, domain, fake_exec_node)
    (root / "tests_archive").mkdir()
    (root / "tests_archive" / "ARCHIVE.md").write_text(ARCHIVE_MD)
    write_file(root / "src/a.js", "function f() {\n  return 2\n}\n")
    completed = case.invoke(domain, root, timeout=60)
    assert completed.code == 0, completed.stderr.decode()
    argv = _node_argv(root)
    lookahead = _jest_adapter.archive_pattern(str(root.resolve()))
    assert argv[argv.index("--") + 1:] == [lookahead]
    assert ("every test (jest cannot hide tests_archive/ from "
            "--changedSince" in completed.stderr.decode())


def test_bare_run_with_config_ignore_uses_changed_since(
        case, fake_exec_node):
    """J6.4: bare ptest with testPathIgnorePatterns claiming the archive
    delegates to --changedSince with no look-ahead."""
    domain = case.domain()
    root = _jest_e2e_project(case, domain, fake_exec_node)
    (root / "tests_archive").mkdir()
    (root / "tests_archive" / "ARCHIVE.md").write_text(ARCHIVE_MD)
    write_file(root / "jest.config.js",
               "module.exports = {testPathIgnorePatterns: "
               "['<rootDir>/tests_archive/']};\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "ignore archive")
    write_file(root / "src/a.js", "function f() {\n  return 2\n}\n")
    completed = case.invoke(domain, root, timeout=60)
    assert completed.code == 0, completed.stderr.decode()
    argv = _node_argv(root)
    assert any(token.startswith("--changedSince=") for token in argv)
    assert "--" not in argv
