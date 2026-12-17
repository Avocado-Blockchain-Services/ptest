"""Jest in doctor: policy, deterministic answers, recommendations, fix (T3, J12).

Covers J12.4-J12.7: the ``jest_not_inspected`` policy fact and its render
line, SELECT-001/PARALLEL-001 jest answers, the ``jest`` recommendation
identity and Changed-input sentence, the SELECT-001 checklist sentence, the
``node_modules`` doctor fix for jest, and the jest review-context config
names. Static only: no subprocess, no project import.
"""
from __future__ import annotations

import pytest

from ptest import contracts as C
from support import write_file, write_ptest_toml

PID = "ab" * 16


def _repo(root, *, kind="jest", launcher=("node",), test_roots=("tests",),
          files=None):
    root.mkdir(parents=True, exist_ok=True)
    write_ptest_toml(root, kind=kind, launcher=launcher, args=[],
                     full_args=[], test_roots=test_roots, workers=1,
                     project_id=PID)
    for rel, text in (files or {}).items():
        write_file(root / rel, text)
    return root


def _collect(root):
    from ptest import config as config_api
    from ptest import policy_facts

    resolution = config_api.resolve_config(root)
    assert resolution.problem is None, resolution.problem
    assert resolution.config is not None
    return policy_facts.collect(resolution)


def _project(report, name="."):
    matches = [item for item in report.projects if item.project == name]
    assert len(matches) == 1, [item.project for item in report.projects]
    return matches[0]


def _facts(**overrides):
    from ptest import policy_facts

    base = dict(project=".", gates=(), branch=False, branch_sources=(),
                omit=(), omit_total=0, pragma_count=0, pragma_complete=True,
                vitest_not_inspected=False,
                instructions=policy_facts.InstructionScan(), notes=())
    base.update(overrides)
    return policy_facts.ProjectPolicyFacts(**base)


def _report(projects):
    from ptest import policy_facts

    return policy_facts.PolicyReport(projects=tuple(projects))


# ---- J12.5: policy facts --------------------------------------------------

def test_jest_runner_sets_jest_not_inspected(tmp_path):
    _repo(tmp_path, kind="jest")
    project = _project(_collect(tmp_path))
    assert project.jest_not_inspected is True
    assert project.vitest_not_inspected is False


@pytest.mark.parametrize("name", [
    "jest.config.js", "jest.config.ts", "jest.config.mjs",
    "jest.config.cjs", "jest.config.mts", "jest.config.cts",
    "jest.config.json",
])
def test_jest_config_name_sets_jest_not_inspected(tmp_path, name):
    _repo(tmp_path, kind="pytest", launcher=("pytest",),
          files={name: "module.exports = {};\n"})
    project = _project(_collect(tmp_path))
    assert project.jest_not_inspected is True


def test_pytest_without_jest_config_has_no_jest_fact(tmp_path):
    _repo(tmp_path, kind="pytest", launcher=("pytest",))
    project = _project(_collect(tmp_path))
    assert project.jest_not_inspected is False


def test_jest_policy_line_renders_beside_vitest_line():
    from ptest import policy_render

    text = policy_render.render_terminal(
        _report([_facts(jest_not_inspected=True)]))
    assert ("jest coverage thresholds: not inspected (config is code)"
            in text)


def test_jest_policy_line_absent_for_non_jest_projects():
    from ptest import policy_render

    text = policy_render.render_terminal(_report([_facts()]))
    assert "jest coverage thresholds" not in text


def test_jest_policy_line_renders_in_markdown():
    from ptest import policy_render

    text = policy_render.render_markdown(
        _report([_facts(jest_not_inspected=True)]))
    assert "jest coverage thresholds: not inspected (config is code)" in text


# ---- J12.6: deterministic answers ------------------------------------------

def _jest_packet_config(root):
    return C.Config(
        runner=C.RunnerConfig(
            kind=C.RunnerKind.JEST, launcher=("node",),
            test_roots=("tests",),
        ),
        setup=None,
        resources=C.ResourceConfig(),
        selection=C.SelectionPolicy(enabled=False, closed_inputs=False),
        project_id=PID,
        checkout=C.CheckoutIdentity(
            project_id=PID, checkout_id="cd" * 16, root=root),
    )


def test_selection_jest_is_not_applicable(tmp_path):
    from ptest import deterministic_items as DI
    from factories_agents import (
        agent_domain as _domain,
        agent_packet_for as _packet_for,
        agent_resolution as _resolution,
    )

    packet = _packet_for(tmp_path, {".ptest.toml": "[runner]\nkind = \"jest\"\n"})
    answers = DI.answers_for(
        _domain(tmp_path), _resolution(tmp_path, _jest_packet_config(tmp_path)),
        packet)
    answer = answers["SELECT-001"]
    assert answer.status == "not-applicable"
    assert answer.reason == (
        "Jest has no ptest-owned per-test selection; bare ptest delegates "
        "to native --changedSince REF")


def test_parallel_jest_is_satisfied(tmp_path):
    from ptest import deterministic_items as DI
    from factories_agents import (
        agent_domain as _domain,
        agent_packet_for as _packet_for,
        agent_resolution as _resolution,
    )

    write_file(tmp_path / "node_modules" / "jest" / "bin" / "jest.js",
               "module.exports = {};\n")
    packet = _packet_for(tmp_path, {".ptest.toml": "[runner]\nkind = \"jest\"\n"})
    answers = DI.answers_for(
        _domain(tmp_path), _resolution(tmp_path, _jest_packet_config(tmp_path)),
        packet)
    answer = answers["PARALLEL-001"]
    assert answer.status == "satisfied"
    assert answer.reason == "tests run inside jest with its own workers"


# ---- J12.6: recommendations and checklist -----------------------------------

def _run(children=None, provider=None, limitations=None):
    import types

    if children is None:
        children = [{
            "project_id": PID, "scope": "child-a",
            "packet_sha256": "00" * 32,
            "rows": [{"id": "SELECT-001", "status": "satisfied",
                      "rationale": "Selection inputs are declared closed.",
                      "evidence": [{"path": ".ptest.toml", "start_line": 1,
                                    "end_line": 1, "sha256": "11" * 32}],
                      "dropped_citations": 0, "label": None}],
            "score": {"satisfied": 1, "applicable": 1, "percent": 100},
            "findings": [], "limitations": [],
        }]
    return types.SimpleNamespace(
        provider=provider or {"name": "claude", "cli_version": "1.2.3",
                              "profile": "default"},
        children=children,
        limitations=[] if limitations is None else limitations,
    )


def test_jest_suite_identity_is_accepted():
    from ptest.recommendations import render_recommendations

    out = render_recommendations(
        _run(), suite_identities=(("jest", "resolved", "partial"),)
    ).decode("utf-8")
    assert "Suite identity: jest (scoped resolved; full partial)." in out


def test_jest_changed_sentence_in_selection_paragraph():
    from ptest.recommendations import render_recommendations

    out = render_recommendations(_run()).decode("utf-8")
    # Spec J12.6: the exact jest sentence; jest never takes a full-suite fallback.
    assert ("Jest has no ptest-owned per-test selection; bare ptest "
            "delegates to native --changedSince REF.") in out
    assert "Jest child takes the full-suite fallback" not in out


def test_select_001_prompt_names_jest():
    from ptest import checklist

    entry = next(item for item in checklist.CATALOG if item.id == "SELECT-001")
    assert "Jest" in entry.prompt
    assert len(entry.prompt.encode("utf-8")) <= 2048


# ---- J12.4: doctor fix -------------------------------------------------------

def _no_review(monkeypatch):
    monkeypatch.setattr(
        "ptest.cli.agent_providers.resolve_reviewer",
        lambda *args, **kwargs: pytest.fail("fix resolved a reviewer"),
    )
    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews",
        lambda *args, **kwargs: pytest.fail("fix launched a reviewer"),
    )
    monkeypatch.setattr(
        "ptest.operations.execute",
        lambda *args, **kwargs: pytest.fail("fix executed project tests"),
    )


def test_fix_adds_node_modules_to_jest_selection(tmp_path, monkeypatch, capsys):
    from ptest.cli import main

    root = tmp_path / "jestfix"
    root.mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "package-lock.json").write_text('{"lockfileVersion": 3}\n',
                                            encoding="utf-8")
    write_ptest_toml(root, kind="jest", launcher=("node",), args=(),
                     full_args=(), test_roots=("tests",), workers=1,
                     project_id=PID)
    monkeypatch.chdir(root)
    _no_review(monkeypatch)

    assert main(("doctor", "--fix")) == 0
    capsys.readouterr()
    raw = (root / ".ptest.toml").read_text(encoding="utf-8")
    assert 'non_input_outputs = ["node_modules"]' in raw

    assert main(("doctor", "--fix")) == 0
    assert "config is up to date" in capsys.readouterr().out


# ---- J12.7: review context config names ---------------------------------------

def test_jest_config_names_cover_all_forms():
    from ptest import review_context as RC

    assert tuple(RC._JEST_CONFIG_NAMES) == (
        "jest.config.js", "jest.config.ts", "jest.config.mjs",
        "jest.config.cjs", "jest.config.mts", "jest.config.cts",
        "jest.config.json",
    )


def test_jest_project_gets_generic_context_with_config_files(tmp_path):
    from ptest import agent_assessment as AA
    from ptest import review_context as RC

    rels = ("jest.config.js", "package.json", "src/a.test.js")
    for rel in rels:
        write_file(tmp_path / rel, "x\n")
    regular = [(rel, (tmp_path / rel).stat().st_size) for rel in rels]
    limits = AA.EvidenceLimits()
    context = AA._collect_packet_context(
        child_root=tmp_path, scan_start="", runner_kind="jest",
        runner_args=(), runner_full_args=(), test_roots=("tests",),
        regular=regular, state=AA._AdmissionState(), limits=limits,
        max_candidate_read=limits.max_bytes_per_file + 1, cache={},
        deadline=None, progress=lambda: None,
    )
    assert isinstance(context, RC.ReviewContext)
    assert context.runner_kind == "jest"
    assert "jest.config.js" in context.config_paths
    assert "package.json" in context.config_paths
