from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

import pytest

from ptest import contracts as C
from ptest.cli import main, parse_argv
from ptest.runners import adapter_for, registered_kinds
from factories_repo import fake_git_marker
from support import git, init_git_repo, split_next, write_file, write_ptest_toml


# Payload-only scratch label: ProviderResult.scratch never touches the
# filesystem here (real runs use tempfile.mkdtemp); the fixed value keeps
# golden reply bytes stable across xdist workers.
_REVIEW_SCRATCH = "/tmp/ptest-review-test"


def test_root_scope_routes_to_one_child_and_rebases_before_execution(tmp_path, monkeypatch, monorepo):
    monorepo(
        {"api": {"kind": "command", "launcher": ("true",), "args": (),
                 "full_args": (), "project_id": "ab" * 16},
         "web": {"kind": "command", "launcher": ("true",), "args": (),
                 "full_args": (), "project_id": "cd" * 16}},
        parent=tmp_path, name=None)
    monkeypatch.chdir(tmp_path)
    calls = []
    monkeypatch.setattr("ptest.operations.execute", lambda domain, config, request: calls.append((domain, config, request)) or type("R", (), {"reasons": (), "exit_code": 0})())

    assert main(("api/tests/unit",)) == 0
    assert len(calls) == 1
    assert calls[0][2].argv == ("tests/unit",)


def test_bare_child_name_runs_changed_tests_for_that_child(
        tmp_path, monkeypatch, monorepo):
    monorepo(
        {"web": {"kind": "pytest", "launcher": ("python",),
                 "test_roots": ["tests"], "project_id": "cd" * 16}},
        parent=tmp_path, name=None)
    monkeypatch.chdir(tmp_path)
    calls = []
    monkeypatch.setattr("ptest.operations.execute", lambda domain, config, request: calls.append((domain, config, request)) or type("R", (), {"reasons": (), "exit_code": 0})())

    assert main(("web",)) == 0
    assert len(calls) == 1
    request = calls[0][2]
    assert request.mode is C.Mode.SCOPED
    # No git history here, so the change is unselectable: the whole
    # child runs, scoped as a folder rather than the integrated gate.
    assert request.argv == ("tests",)
    assert request.changed_note == "all tests under web"


def test_bare_child_name_with_trailing_slash_runs_changed_for_child(
        tmp_path, monkeypatch, monorepo):
    monorepo(
        {"web": {"kind": "pytest", "launcher": ("python",),
                 "test_roots": ["tests"], "project_id": "cd" * 16}},
        parent=tmp_path, name=None)
    monkeypatch.chdir(tmp_path)
    calls = []
    monkeypatch.setattr("ptest.operations.execute", lambda domain, config, request: calls.append((domain, config, request)) or type("R", (), {"reasons": (), "exit_code": 0})())

    assert main(("web/",)) == 0
    assert len(calls) == 1
    request = calls[0][2]
    assert request.mode is C.Mode.SCOPED
    assert request.argv == ("tests",)
    assert request.changed_note == "all tests under web"


def _full_monorepo(tmp_path, monorepo):
    monorepo(
        {"api": {"kind": "pytest", "launcher": ("python",),
                 "test_roots": ["tests"], "project_id": "ab" * 16},
         "web": {"kind": "command", "launcher": ("true",), "args": (),
                 "full_args": (), "project_id": "cd" * 16}},
        parent=tmp_path, name=None)


def _mock_execute(monkeypatch):
    calls = []
    monkeypatch.setattr("ptest.operations.execute", lambda domain, config, request: calls.append((domain, config, request)) or type("R", (), {"reasons": (), "exit_code": 0})())
    return calls


@pytest.mark.parametrize("json_mode", [False, True])
def test_static_plan_at_monorepo_root_previews_full_for_every_child(
        tmp_path, monkeypatch, capsys, monorepo, json_mode):
    # Bug report 2026-10-15: `ptest plan` at a monorepo root died on an
    # AssertionError traceback with exit 1 (persea cc-auth0-sweep).
    _full_monorepo(tmp_path, monorepo)
    monkeypatch.chdir(tmp_path)
    calls = _mock_execute(monkeypatch)

    assert main(("plan", "--json") if json_mode else ("plan",)) == 0
    captured = capsys.readouterr()
    assert calls == []
    assert "Traceback" not in captured.err
    if json_mode:
        data = C.decode_public_document(captured.out).data
        assert data["execution"] == "full"
        assert data["static_preview"] is True
        assert data["reasons"][0]["code"] == "selection-disabled"
    else:
        assert captured.out.splitlines() == [
            "plan: full (static preview)",
            "api · full (static preview)",
            "web · full (static preview)",
        ]


def test_full_bare_child_runs_all_tests_under_it_without_gate(
        tmp_path, monkeypatch, capsys, monorepo):
    _full_monorepo(tmp_path, monorepo)
    monkeypatch.chdir(tmp_path)
    calls = _mock_execute(monkeypatch)

    assert main(("--full", "web")) == 0
    assert len(calls) == 1
    request = calls[0][2]
    assert request.mode is C.Mode.SCOPED
    # The command-kind child declares no test roots: the folder itself runs.
    assert request.argv == ()
    assert request.changed_note == "all tests under web"
    assert "ptest: total" not in capsys.readouterr().err


def test_full_child_with_trailing_slash_runs_all_there(
        tmp_path, monkeypatch, monorepo):
    _full_monorepo(tmp_path, monorepo)
    monkeypatch.chdir(tmp_path)
    calls = _mock_execute(monkeypatch)

    assert main(("--full", "web/")) == 0
    assert len(calls) == 1
    assert calls[0][2].mode is C.Mode.SCOPED
    assert calls[0][2].changed_note == "all tests under web"


def test_full_exact_test_root_runs_all_tests_there(
        tmp_path, monkeypatch, monorepo):
    _full_monorepo(tmp_path, monorepo)
    (tmp_path / "api" / "tests").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)
    calls = _mock_execute(monkeypatch)

    assert main(("--full", "api/tests")) == 0
    assert len(calls) == 1
    request = calls[0][2]
    assert request.mode is C.Mode.SCOPED
    assert request.argv == ("tests",)
    assert request.changed_note == "all tests under api/tests"


def test_full_subfolder_runs_all_tests_there_without_gate(
        tmp_path, monkeypatch, monorepo):
    _full_monorepo(tmp_path, monorepo)
    (tmp_path / "api" / "tests" / "unit").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)
    calls = _mock_execute(monkeypatch)

    assert main(("--full", "api/tests/unit")) == 0
    assert len(calls) == 1
    request = calls[0][2]
    assert request.mode is C.Mode.SCOPED
    assert request.argv == ("tests/unit",)
    assert request.again is False
    assert request.changed_note == "all tests under api/tests/unit"


def test_full_with_scope_and_again_is_rejected(
        tmp_path, monkeypatch, capsys, monorepo):
    _full_monorepo(tmp_path, monorepo)
    monkeypatch.chdir(tmp_path)
    calls = _mock_execute(monkeypatch)

    assert main(("--full", "--again", "web")) == 2
    assert calls == []
    assert "--again" in capsys.readouterr().err


def test_full_file_scope_is_rejected_with_next_step(
        tmp_path, monkeypatch, capsys, monorepo):
    _full_monorepo(tmp_path, monorepo)
    monkeypatch.chdir(tmp_path)
    calls = _mock_execute(monkeypatch)

    assert main(("--full", "api/tests/test_x.py")) == 2
    assert calls == []
    err = capsys.readouterr().err
    assert "--full" in err
    assert "ptest api/tests/test_x.py" in err


def test_full_unknown_flag_scope_is_rejected(
        tmp_path, monkeypatch, capsys, monorepo):
    _full_monorepo(tmp_path, monorepo)
    monkeypatch.chdir(tmp_path)
    calls = _mock_execute(monkeypatch)

    assert main(("--full", "-k", "slow")) == 2
    assert calls == []
    assert "ptest --full" in capsys.readouterr().err


def test_full_two_children_are_rejected_as_one_project(
        tmp_path, monkeypatch, capsys, monorepo):
    _full_monorepo(tmp_path, monorepo)
    monkeypatch.chdir(tmp_path)
    calls = _mock_execute(monkeypatch)

    assert main(("--full", "api", "web")) == 2
    assert calls == []
    assert "one project at a time" in capsys.readouterr().err


def test_full_with_file_scope_outside_a_monorepo_is_rejected(
        tmp_path, monkeypatch, capsys):
    write_ptest_toml(tmp_path, kind="command", launcher=("true",), args=(),
                     full_args=(), project_id="ab" * 16)
    monkeypatch.chdir(tmp_path)

    assert main(("--full", "tests/test_x.py")) == 2
    err = capsys.readouterr().err
    assert "--full takes a folder, not a file" in err
    assert "ptest tests/test_x.py" in err


def test_report_verification_scopes_follow_dispatcher_route_validation(
        tmp_path, monorepo):
    from ptest import config as config_api
    from ptest import doctor
    from ptest import monorepo as monorepo_api
    from ptest.cli import _recommendation_verification_scopes

    monorepo(
        {"api": {"kind": "command", "launcher": ("true",), "args": (),
                 "full_args": (), "project_id": "ab" * 16}},
        parent=tmp_path, name=None)
    child = tmp_path / "api"
    (child / "tests" / "unit").mkdir(parents=True)
    resolution = config_api.resolve_config(tmp_path)
    domain = C.DomainPaths(
        root=tmp_path, machine_config=tmp_path / ".ptest" / "config.toml",
        ledger=tmp_path / ".ptest" / "ledger",
        marker=tmp_path / ".ptest" / "marker",
        fixture=True, domain_id=None)

    whole = doctor.inspect_workspace(
        domain, resolution, C.DEFAULT_SCAN_LIMITS, None)
    children = monorepo_api.preflight_children(tmp_path, resolution.monorepo)
    bare = monorepo_api.route_scopes(("api",), children)
    assert bare.target.declaration == "api"
    assert bare.scopes == ()
    assert _recommendation_verification_scopes(whole, resolution) == (None,)

    nested = doctor.inspect_workspace(
        domain, resolution, C.DEFAULT_SCAN_LIMITS, "api/tests")
    assert _recommendation_verification_scopes(nested, resolution) == (
        "api/tests",)
    assert monorepo_api.route_scopes(("api/tests",), children).scopes == (
        "tests",)


def test_report_suite_identity_uses_context_status_without_config_paths():
    from types import SimpleNamespace

    from ptest import review_context as RC
    from ptest.cli import _recommendation_suite_identities

    packet = SimpleNamespace(
        runner_kind="vitest",
        context=RC.ReviewContext(
            runner_kind="vitest", config_status="partial",
            suite_profiles=(
                RC.SuiteProfile("scoped", "private-config/vitest.config.ts",
                                "resolved"),
                RC.SuiteProfile("full", "other-config/vitest.config.ts",
                                "partial"),
            )),
    )

    identities = _recommendation_suite_identities((packet,))

    assert identities == (("vitest", "resolved", "partial"),)
    assert "private-config" not in repr(identities)
    assert "other-config" not in repr(identities)


@pytest.mark.parametrize("scope", ["doctor", "--changed"])
def test_report_standalone_route_rejects_cli_command_and_flag_tokens(
        tmp_path, scope):
    from ptest import config as config_api
    from ptest import doctor
    from ptest.cli import _recommendation_verification_scopes

    write_ptest_toml(tmp_path, kind="command", launcher=("true",), args=(),
                       full_args=(), project_id="cd" * 16)
    (tmp_path / scope).mkdir()
    resolution = config_api.resolve_config(tmp_path)
    domain = C.DomainPaths(
        root=tmp_path, machine_config=tmp_path / ".ptest" / "config.toml",
        ledger=tmp_path / ".ptest" / "ledger",
        marker=tmp_path / ".ptest" / "marker",
        fixture=True, domain_id=None)
    workspace = doctor.inspect_workspace(
        domain, resolution, C.DEFAULT_SCAN_LIMITS, scope)

    parsed = parse_argv((scope,))
    assert parsed.command is not None or parsed.runner_argv != (scope,)
    assert _recommendation_verification_scopes(workspace, resolution) == (
        None,)


def test_init_from_monorepo_root_creates_dispatcher_without_cd(tmp_path, monkeypatch, capsys):
    fake_git_marker(tmp_path)
    api = tmp_path / "api"
    web = tmp_path / "web"
    api.mkdir()
    web.mkdir()
    (api / "pyproject.toml").write_text('[project]\ndependencies = ["pytest>=8"]\n')
    (web / "package.json").write_text('{"devDependencies":{"vitest":"1"}}')
    monkeypatch.chdir(tmp_path)

    assert main(("init",)) == 0
    out = capsys.readouterr().out
    assert "api   pytest" in out and "web   vitest" in out
    assert (tmp_path / ".ptest.toml").is_file()
    assert (api / ".ptest.toml").is_file()
    assert (web / ".ptest.toml").is_file()


def test_init_explicit_agent_choice_adds_only_repository_local_skill(tmp_path, monkeypatch):
    fake_git_marker(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["pytest>=8"]\n')
    monkeypatch.chdir(tmp_path)

    assert main(("init", "--runner", "pytest", "--agents", "codex")) == 0
    assert (tmp_path / ".agents/skills/ptest/SKILL.md").is_file()
    assert (tmp_path / "docs/ptest-agent.md").is_file()
    assert not (tmp_path / ".codex/skills/ptest/SKILL.md").exists()
    assert not (tmp_path.parent / ".agents").exists()


def test_root_full_preflights_all_children_then_runs_in_order_and_keeps_first_failure(
        tmp_path, monkeypatch, monorepo):
    monorepo(
        {child: {"kind": "command", "launcher": ("true",), "args": (),
                 "full_args": (), "project_id": project_id * 16}
         for child, project_id in (("api", "ab"), ("web", "cd"))},
        parent=tmp_path, name=None)
    monkeypatch.chdir(tmp_path)
    calls = []
    monkeypatch.setattr(
        "ptest.operations.execute",
        lambda domain, config, request: calls.append((config.config_path.parent.name, request.mode))
        or type("R", (), {"reasons": (), "exit_code": 9 if len(calls) == 1 else 3,
                          "status": C.Status.FAILED, "counts": None})(),
    )

    assert main(("--full",)) == 9
    assert calls == [("api", C.Mode.FULL), ("web", C.Mode.FULL)]


def test_monorepo_total_status_is_worst_of_child_outcomes():
    from ptest.cli import _worst_status

    assert _worst_status([]) is C.Status.PASSED
    assert _worst_status([C.Status.PASSED, C.Status.PASSED]) is C.Status.PASSED
    assert _worst_status([C.Status.PASSED, C.Status.FAILED]) is C.Status.FAILED
    assert _worst_status([C.Status.FAILED, C.Status.INCOMPLETE]) is C.Status.INCOMPLETE
    assert _worst_status([C.Status.FAILED, C.Status.CANCELLED]) is C.Status.CANCELLED
    assert _worst_status(
        [C.Status.INCOMPLETE, C.Status.CANCELLED]) is C.Status.CANCELLED


def test_monorepo_full_total_names_worst_child_status_not_exit_code(
        tmp_path, monkeypatch, capsys, monorepo):
    monorepo(
        {child: {"kind": "command", "launcher": ("true",), "args": (),
                 "full_args": (), "project_id": project_id * 16}
         for child, project_id in (("api", "ab"), ("web", "cd"))},
        parent=tmp_path, name=None)
    monkeypatch.chdir(tmp_path)
    outcomes = iter([
        (3, C.Status.FAILED), (5, C.Status.INCOMPLETE),
    ])
    monkeypatch.setattr(
        "ptest.operations.execute",
        lambda domain, config, request: (
            lambda code, status: type(
                "R", (), {"reasons": (), "exit_code": code,
                          "status": status, "counts": None})())(*next(outcomes)),
    )

    assert main(("--full",)) == 3
    err = capsys.readouterr().err
    total = [line for line in err.splitlines() if line.startswith("ptest: total")]
    assert len(total) == 1, err
    assert re.fullmatch(
        r"ptest: total · incomplete · \d+(\.\d+)?s \(exit 3\)"
        r" · run with ptest -v for scheduling and setup details",
        total[0]), err


@pytest.mark.parametrize("scope", ["", "api", "web/x", "api/../x", "/api/x", "api\\x", "api/x", "api2/x"])
def test_root_scope_rejects_invalid_or_undeclared_scope_before_execution(tmp_path, monkeypatch, scope):
    # Manifest only, no child projects on disk: rejection happens before
    # any child resolution, so the monorepo factory (which creates children)
    # would change the setup under test.
    (tmp_path / ".ptest.toml").write_text(
        'version = 2\n[monorepo]\nchildren = ["api", "web"]\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    calls = []
    monkeypatch.setattr("ptest.operations.execute", lambda *args: calls.append(args))

    assert main((scope,)) == 2
    assert calls == []


def test_execution_parser_stops_at_first_unknown_and_preserves_tail():
    parsed = parse_argv(("--workers", "2", "-k", "--full"))
    assert parsed.mode is C.Mode.SCOPED
    assert parsed.workers == 2
    assert parsed.runner_argv == ("-k", "--full")


def test_init_parser_accepts_explicit_monorepo_child_runner_pairs():
    parsed = parse_argv((
        "init", "--child", "api", "--runner", "pytest",
        "--child", "web", "--runner", "vitest",
    ))

    assert parsed.children == (("api", C.RunnerKind.PYTEST),
                               ("web", C.RunnerKind.VITEST))


def test_init_parser_accepts_explicit_agent_integrations():
    parsed = parse_argv(("init", "--agents", "codex,opencode"))

    assert parsed.agents == ("codex", "opencode")
    assert parsed.agents_explicit is True


@pytest.mark.parametrize("argv", [
    ("init", "--child", "api"),
    ("init", "--child", "api", "--runner", "pytest", "--child", "web"),
    ("init", "--child", "api", "--runner", "unknown"),
])
def test_init_parser_rejects_incomplete_or_unsupported_child_pairs(argv):
    with pytest.raises(C.Problem):
        parse_argv(argv)


@pytest.mark.parametrize("argv", [
    ("-k", "--workers"),
    ("-k", "--full"),
    ("tests/a.py", "--full"),
])
def test_runner_looking_flags_never_resume_ptest_parsing(argv):
    parsed = parse_argv(argv)
    assert parsed.mode is C.Mode.SCOPED
    assert parsed.runner_argv == argv


def test_full_defers_tail_routing_to_dispatch():
    # Monorepo `ptest --full <child>` routes at dispatch; rejection of
    # anything else (here a runner tail) happens there, in plain words --
    # see the full-gate dispatch twins below.
    parsed = parse_argv(("--full", "--", "-k", "slow"))
    assert parsed.mode is C.Mode.FULL
    assert parsed.runner_argv == ("-k", "slow")


def test_changed_rejects_runner_tail():
    with pytest.raises(C.Problem) as exc:
        parse_argv(("--changed", "tests/a.py"))
    assert exc.value.code == "invalid-config"


@pytest.mark.parametrize("command,invalid,code", [
    ("where", ("--unknown",), "invalid-config"),
    ("status", ("--bogus",), "invalid-config"),
    ("doctor", ("--unknown",), "invalid-config"),
    ("doctor", ("--probe", "tests/a.py"), "invalid-config"),
    ("init", ("--unknown",), "invalid-config"),
    ("register", ("--unknown",), "invalid-config"),
    ("plan", ("--unknown",), "invalid-config"),
    ("history", ("--unknown",), "invalid-config"),
])
@pytest.mark.parametrize("json_first", [False, True])
def test_json_error_is_one_descriptor_document(command, invalid, code,
                                               json_first, capsys):
    options = ("--json", *invalid) if json_first else (*invalid, "--json")
    assert main((command, *options)) == 2
    captured = capsys.readouterr()
    document = C.decode_public_document(captured.out)
    assert document.kind == command
    assert document.error.code == code
    assert document.data is None
    assert captured.err == ""


def test_repeated_fixture_domain_is_rejected_before_text_inspection(
        inspection_project, capsys):
    domain, _ = inspection_project
    second_domain = domain.root.parent / "private-second-fixture-token"
    before = _tree_bytes(domain.root.parent)
    argv = ("--fixture-domain", str(domain.root),
            "--fixture-domain", str(second_domain), "where")

    assert main(argv) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "invalid-config: option cannot be repeated\n"
    assert str(domain.root) not in captured.err
    assert str(second_domain) not in captured.err
    assert _tree_bytes(domain.root.parent) == before


def test_repeated_fixture_domain_keeps_json_error_contract_before_bogus_option(
        inspection_project, capsys):
    domain, _ = inspection_project
    second_domain = domain.root.parent / "private-second-fixture-token"
    before = _tree_bytes(domain.root.parent)
    argv = ("--fixture-domain", str(domain.root),
            "--fixture-domain", str(second_domain),
            "where", "--bogus", "--json")

    assert main(argv) == 2

    captured = capsys.readouterr()
    document = C.decode_public_document(captured.out)
    assert document.kind == "where"
    assert document.error.code == "invalid-config"
    assert document.error.message == "option cannot be repeated"
    assert document.data is None
    assert captured.err == ""
    for token in (str(domain.root), str(second_domain), "--bogus"):
        assert token not in captured.out
    assert _tree_bytes(domain.root.parent) == before


SECRET_ARGV = ("/private/launcher-secret", "ODD=token-secret",
               "https://user:password-secret@example.invalid/",
               "--unrecognized-secret", "$(touch injected)", "quoted 'token'; *")


@pytest.fixture
def inspection_project(case, monkeypatch):
    domain = case.domain()
    root = case.project(domain)
    write_ptest_toml(root, kind="command", launcher=tuple(SECRET_ARGV[:2]),
                       args=tuple(SECRET_ARGV[2:4]),
                       full_args=tuple(SECRET_ARGV[4:]),
                       test_roots=("tests",), project_id="ab" * 16)
    (root / "tests").mkdir()
    (root / "tests" / "test_cache.py").write_text(
        "raise RuntimeError('inspection executed project code')\n"
        "cache.flushall()\n", encoding="utf-8",
    )
    monkeypatch.chdir(root)
    return domain, root


def _tree_bytes(root):
    return {path.relative_to(root): path.read_bytes() if path.is_file() else None
            for path in root.rglob("*")}


@pytest.mark.parametrize("command", [
    "where", "register", "init", "plan", "status", "history", "doctor",
])
@pytest.mark.parametrize("json_mode", [False, True])
def test_static_dispatch_is_read_only_redacted_and_contract_valid(
        inspection_project, monkeypatch, capsys, command, json_mode):
    domain, root = inspection_project
    before = _tree_bytes(domain.root)

    _forbid_launch(monkeypatch)
    options = ((("--offline", "--json") if command == "doctor" else ("--json",))
               if json_mode else
               (("--offline",) if command == "doctor" else ()))
    assert main(("--fixture-domain", str(domain.root), command, *options)) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out
    for token in SECRET_ARGV:
        assert token not in captured.out
    assert _tree_bytes(domain.root) == before
    if json_mode:
        document = C.decode_public_document(captured.out)
        assert document.kind == (
            "agent-assessment" if command == "doctor" else command)
        assert document.error is None
        data = document.data
        if command in {"where", "register"}:
            assert data["root"] == str(root)
            assert data["initialized"] is True
            assert [item["argument_count"] for item in data["commands"]] == [4, 6]
        elif command == "init":
            assert data["action"] == "existing"
            assert data["exists"] is True
            assert data["config"]["runner_kind"] == "command"
        elif command == "plan":
            assert data["execution"] == "full"
            assert data["static_preview"] is True
            assert data["reasons"][0]["code"] == "selection-disabled"
        elif command == "status":
            assert data["queued"] == data["active"] == []
            assert data["effective_limits"]["max_slots"] == 1
        elif command == "history":
            assert data == {"summaries": [], "obligations": []}
        else:
            assert data["provider"]["name"] == "offline"
            assert data["publication"]["status"] == "skipped"
            assert [child["scope"] for child in data["children"]] == ["."]
    else:
        if command == "init":
            assert "ptest already configured" in captured.out
            return
        expected = {
            "where": f"root: {root}", "register": "register: initialized",
            "plan": "plan: full (static preview)", "status": "queued: 0\nactive: 0",
            "history": "history: 0 runs", "doctor": "offline · ",
        }
        assert expected[command] in captured.out


def test_rules_requires_explicit_apply_before_writing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    assert main(("rules",)) == 0
    assert "create docs/ptest-agent.md" in capsys.readouterr().out
    assert not (tmp_path / "AGENTS.md").exists()

    assert main(("rules", "--apply")) == 0
    assert "applied:" in capsys.readouterr().out
    assert (tmp_path / "AGENTS.md").exists()


@pytest.mark.parametrize("json_mode", [False, True])
def test_where_reveal_is_labelled_stderr_only_and_never_persisted(
        inspection_project, capsys, json_mode):
    domain, root = inspection_project
    before = _tree_bytes(domain.root)
    options = ("--json",) if json_mode else ()
    assert main(("--fixture-domain", str(domain.root), "where",
                 "--reveal-command", *options)) == 0
    captured = capsys.readouterr()
    label, revealed = captured.err.split(": ", 1)
    assert label == "unredacted-command-disclosure"
    assert json.loads(revealed) == list(SECRET_ARGV)
    assert all(token not in captured.out for token in SECRET_ARGV)
    if json_mode:
        assert C.decode_public_document(captured.out).kind == "where"
    assert _tree_bytes(domain.root) == before


@pytest.mark.parametrize(
    "kind,roots,setup,expected,limitation",
    [
        ("pytest", ("tests",), False, "basic_serial", "inventory"),
        ("pytest", (".",), False, "basic_serial", "dot test root"),
        ("pytest", ("tests",), True, "basic_serial", "collection_finish"),
        ("vitest", ("tests",), False, "exclusive_command",
         "exclusive command"),
    ],
)
@pytest.mark.parametrize("json_mode", [False, True])
def test_where_describes_conditional_pytest_and_prepared_vitest_without_execution(
        case, monkeypatch, capsys, kind, roots, setup, expected, limitation, json_mode):
    domain = case.domain()
    root = case.project(domain, kind=kind)
    project_id = (root / ".ptest.toml").read_text().split('project_id = "', 1)[1].split('"', 1)[0]
    write_ptest_toml(
        root, kind=kind,
        launcher=("python",) if kind == "pytest" else ("node",),
        args=(), full_args=(), test_roots=tuple(roots), workers=8,
        project_id=project_id,
        setup={"argv": ("uv", "sync"), "required_paths": (".venv",),
               "network": True, "lifecycle_scripts": True} if setup else None)
    monkeypatch.chdir(root)
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("where executed a runner"))
    monkeypatch.setattr("socket.create_connection", lambda *a, **k: pytest.fail("where made a network request"))
    args = ("where", "--json") if json_mode else ("where",)
    assert main(("--fixture-domain", str(domain.root), *args)) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    if json_mode:
        payload = C.decode_public_document(captured.out).data
        capability = payload["capability"]
        text = " ".join(item["message"] for item in capability["limitations"])
        assert capability["execution"] == expected
    else:
        assert f"capability: {expected}" in captured.out
        text = captured.out
    assert limitation in text
    if setup:
        assert "declared setup executes" in text


@pytest.mark.parametrize("target", ["tests/test_cache.py", "tests/test_cache.py::test_a", "ab" * 16])
@pytest.mark.parametrize("json_mode", [False, True])
def test_history_filter_fails_closed_instead_of_reporting_wrong_empty_result(
        inspection_project, capsys, target, json_mode):
    domain, _ = inspection_project
    options = ("--json",) if json_mode else ()
    assert main(("--fixture-domain", str(domain.root), "history", target, *options)) == 2
    captured = capsys.readouterr()
    if json_mode:
        document = C.decode_public_document(captured.out)
        assert document.kind == "history"
        assert document.error.code == "unsupported-capability"
        assert document.data is None
        assert captured.err == ""
    else:
        assert captured.out == ""
        assert "unsupported-capability" in captured.err


@pytest.mark.parametrize("options", [
    ("--json",), ("--json", "--write", "guide.md"),
    ("--write", "guide.md", "--json"),
    ("--write", "first.md", "--write", "guide.md"),
])
def test_guide_rejects_invalid_options_before_export(tmp_path, monkeypatch, capsys, options):
    monkeypatch.chdir(tmp_path)
    assert main(("guide", *options)) == 2
    captured = capsys.readouterr()
    assert not (tmp_path / "guide.md").exists()
    assert not (tmp_path / "first.md").exists()
    assert captured.out == ""
    assert "invalid-config" in captured.err
    assert "unknown inspection option" in captured.err


def test_guide_print_and_exclusive_export_match_generated_guide(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(("guide",)) == 0
    captured = capsys.readouterr()
    bundled = captured.out.encode()
    assert b"Doctor assessment checklist" in bundled
    assert b"FIX-001" in bundled and b"TIMING-001" in bundled
    assert captured.err == ""
    assert main(("guide", "--write", "guide.md")) == 0
    captured = capsys.readouterr()
    assert captured.out.encode() == bundled
    assert captured.err == ""
    assert (tmp_path / "guide.md").read_bytes() == bundled
    (tmp_path / "guide.md").write_bytes(b"user-owned replacement")
    assert main(("guide", "--write", "guide.md")) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "already-exists" in captured.err
    assert (tmp_path / "guide.md").read_bytes() == b"user-owned replacement"


def test_guide_export_from_subdirectory_uses_project_root(
        inspection_project, monkeypatch, capsys):
    _, root = inspection_project
    nested = root / "tests"
    monkeypatch.chdir(nested)
    assert main(("guide", "--write", "guide.md")) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert (root / "guide.md").is_file()
    assert (root / "guide.md").read_text() == captured.out
    assert not (nested / "guide.md").exists()


def test_missing_guide_resource_cannot_export_substitute(
        tmp_path, monkeypatch, capsys):
    from ptest import render

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(render.importlib.resources, "files", lambda _package: tmp_path)
    assert main(("guide", "--write", "guide.md")) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "state-unavailable" in captured.err
    assert not (tmp_path / "guide.md").exists()


@pytest.mark.parametrize("json_mode", [False, True])
def test_init_preview_creates_nothing_then_creation_preserves_existing_bytes(
        tmp_path, monkeypatch, capsys, json_mode):
    from ptest.config import resolve_config

    monkeypatch.chdir(tmp_path)
    options = ("--json",) if json_mode else ()
    target = tmp_path / ".ptest.toml"
    for action, extra in (("preview", ("--dry-run",)), ("created", ()), ("existing", ())):
        previous = target.read_bytes() if target.exists() else None
        assert main(("init", "--runner", "pytest", *extra, *options)) == 0
        captured = capsys.readouterr()
        assert captured.err == ""
        if json_mode:
            document = C.decode_public_document(captured.out)
            assert document.kind == "init"
            assert document.error is None
            assert document.data["action"] == action
            assert document.data["exists"] is (action != "preview")
        else:
            human_action = {"preview": "ptest init preview",
                            "created": "ptest initialized",
                            "existing": "ptest already configured"}[action]
            assert human_action in captured.out
            assert f"{human_action}:" not in captured.out
        if action == "preview":
            assert not target.exists()
        else:
            assert resolve_config(tmp_path).config.runner.kind is C.RunnerKind.PYTEST
        if action == "existing":
            assert target.read_bytes() == previous


@pytest.mark.parametrize("json_mode", [False, True])
def test_nonempty_status_and_history_are_real_producer_data(
        inspection_project, case, capsys, json_mode):
    from ptest import history, platform, scheduler

    domain, root = inspection_project
    checkout = C.CheckoutIdentity(project_id="ab" * 16,
        checkout_id=hashlib.sha256(os.fsencode(root)).hexdigest()[:32], root=root)
    owner = platform.process_identity(os.getpid())
    scheduler.enqueue(domain, C.AdmissionRequest(
        run_id="12" * 16, checkout=checkout, owner=owner, slots=1,
        exclusive=True, locks=(), memory_mb=None,
        deadline=time.monotonic() + 60, fixture=True,
    ))
    command = C.summarize_command(C.RunnerKind.COMMAND, C.Mode.FULL,
                                 SECRET_ARGV, workers=1, provenance=("config",))
    result = case.result(sequence=1, project_id=checkout.project_id,
                         checkout_id=checkout.checkout_id, command=command,
                         status="failed", runner_exit_code=1, exit_code=1,
                         full_gate_eligible=False)
    inventory = case.inventory(("tests/test_cache.py",), outcome="failed")
    assert history.publish_outcome(domain, checkout, result, inventory).committed
    before = _tree_bytes(domain.root)
    options = ("--json",) if json_mode else ()
    for name in ("status", "history"):
        assert main(("--fixture-domain", str(domain.root), name, *options)) == 0
        captured = capsys.readouterr()
        assert captured.err == ""
        assert all(token not in captured.out for token in SECRET_ARGV)
        if json_mode:
            document = C.decode_public_document(captured.out)
            assert document.kind == name and document.error is None
            if name == "status":
                assert [item["run_id"] for item in document.data["queued"]] == ["12" * 16]
                assert document.data["queued"][0]["checkout_id"] == checkout.checkout_id
                assert document.data["active"] == []
            else:
                assert [item["run_id"] for item in document.data["summaries"]] == [result.run_id]
                assert document.data["summaries"][0]["status"] == "failed"
                assert any(item["file"] == "tests/test_cache.py"
                           for item in document.data["obligations"])
        else:
            assert captured.out == (
                f"queued: 1\nactive: 0\ndomain: {domain.root}\n"
                if name == "status" else "history: 1 runs\n")
    assert _tree_bytes(domain.root) == before


def _install_selection_status(monkeypatch, lines, seen=None):
    import types as _types

    def status_lines(domain, items):
        if seen is not None:
            seen.append((domain, items))
        return list(lines)

    mod = _types.SimpleNamespace(status_lines=status_lines)
    monkeypatch.setattr("ptest.cli._selection_api", lambda: mod)


def test_status_shows_selection_store_line_only_when_a_store_exists(
        inspection_project, monkeypatch, capsys):
    domain, root = inspection_project
    seen = []
    _install_selection_status(
        monkeypatch,
        ["selection store: 12 tests recorded · 2.0 KB · newest 5.0s ago"],
        seen)

    assert main(("--fixture-domain", str(domain.root), "status")) == 0

    captured = capsys.readouterr()
    assert ("selection store: 12 tests recorded · 2.0 KB · newest 5.0s ago"
            in captured.out)
    assert len(seen) == 1
    items = seen[0][1]
    assert len(items) == 1
    declaration, config = items[0]
    assert declaration is None
    assert config.project_id == "ab" * 16


def test_status_hides_selection_line_without_a_store(
        inspection_project, monkeypatch, capsys):
    domain, _root = inspection_project
    _install_selection_status(monkeypatch, [])
    before = _tree_bytes(domain.root)

    assert main(("--fixture-domain", str(domain.root), "status")) == 0

    captured = capsys.readouterr()
    assert "selection store" not in captured.out
    assert captured.out.startswith("queued: 0\nactive: 0\n")
    assert _tree_bytes(domain.root) == before


def test_status_json_gains_no_selection_data(
        inspection_project, monkeypatch, capsys):
    domain, _root = inspection_project
    _install_selection_status(
        monkeypatch, ["selection store: 1 test recorded · 4 B · newest 1.0s ago"])

    assert main(("--fixture-domain", str(domain.root), "status", "--json")) == 0

    captured = capsys.readouterr()
    document = C.decode_public_document(captured.out)
    assert document.kind == "status"
    assert document.error is None
    assert not any("selection" in key or "store" in key
                   for key in document.data)
    assert captured.err == ""


def test_human_errors_escape_and_bound_path_evidence(
        inspection_project, monkeypatch, capsys):
    from ptest import config

    def unavailable(_cwd):
        raise C.Problem(code="state-unavailable", phase="config",
                        message="bad\x1b[2J\r\n" + "x" * 3000)

    monkeypatch.setattr(config, "resolve_config", unavailable)
    assert main(("where",)) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.count("\n") == 1
    assert "\x1b" not in captured.err and "\r" not in captured.err
    assert "\\x1b[2J" in captured.err
    assert "[truncated]" in captured.err
    assert len(captured.err.encode()) <= 1025


@pytest.mark.parametrize("argv", [("-k", "--json"), ("tests/a.py", "--json"),
                                  ("--", "where", "--json")])
def test_json_inside_literal_execution_tail_stays_runner_data(
        argv, tmp_path, monkeypatch, capsys):
    # Keep this parser negative test outside the repository's native config:
    # it must reject before scheduler admission, independently of setup.
    # Mixed path/flag tails are not pure path scopes, so they keep the
    # legacy literal rejection (pure paths report the missing project).
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "ptest.operations.scheduler.enqueue",
        lambda *args, **kwargs: pytest.fail("parser rejection admitted a run"),
    )
    assert parse_argv(argv).runner_argv == (argv[1:] if argv[0] == "--" else argv)
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "unsupported-capability" in captured.err


@pytest.mark.parametrize("command", ["where", "init"])
def test_human_root_controls_are_escaped_while_json_keeps_typed_path(
        inspection_project, monkeypatch, capsys, command):
    domain, root = inspection_project
    hostile = root.with_name("root\x1b[31m\r\t\x7f\u009b\u202ered")
    root.rename(hostile)
    monkeypatch.chdir(hostile)
    prefix = ("--fixture-domain", str(domain.root), command)
    assert main(prefix) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    for control in ("\x1b", "\r", "\t", "\x7f", "\u009b", "\u202e"):
        assert control not in captured.out
    if command == "where":
        assert "\\x1b[31m" in captured.out
    else:
        # The init banner shows repository-relative targets, so a hostile
        # root name never reaches human output; the banner still renders.
        assert "ptest already configured" in captured.out
    assert main((*prefix, "--json")) == 0
    captured = capsys.readouterr()
    document = C.decode_public_document(captured.out)
    key = "root" if command == "where" else "target"
    expected = hostile if command == "where" else hostile / ".ptest.toml"
    assert document.data[key] == str(expected)
    assert captured.err == ""


@pytest.mark.parametrize("command", ["where", "init"])
def test_human_root_is_bounded_in_utf8_bytes_without_truncating_json(
        inspection_project, monkeypatch, capsys, command):
    domain, root = inspection_project
    parent = domain.root
    for _ in range(10):
        parent /= "界" * 50
    parent.mkdir(parents=True)
    long_root = parent / "project"
    root.rename(long_root)
    monkeypatch.chdir(long_root)
    prefix = ("--fixture-domain", str(domain.root), command)
    assert main(prefix) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    if command == "where":
        assert "[truncated]" in captured.out
    else:
        # The init banner shows repository-relative targets, so a long root
        # name stays out of human output entirely.
        assert "[truncated]" not in captured.out
        assert "ptest already configured" in captured.out
    # The fixed UTF-8 wordmark adds roughly 1.4 KiB; repository-name and
    # hostile-control bounds remain enforced by the assertions above/below.
    assert len(captured.out.encode()) < 2048
    assert main((*prefix, "--json")) == 0
    captured = capsys.readouterr()
    document = C.decode_public_document(captured.out)
    assert document.data["root" if command == "where" else "target"] == str(
        long_root if command == "where" else long_root / ".ptest.toml")
    assert captured.err == ""


def test_runner_registry_is_closed_and_generic_is_exclusive():
    assert registered_kinds() == tuple(C.RunnerKind)
    assert adapter_for(C.RunnerKind.COMMAND).requires_exclusive(
        _command_config())
    with pytest.raises(C.Problem) as exc:
        adapter_for("third-party-plugin")
    assert exc.value.code == "unsupported-capability"


def _command_config():
    return C.Config(
        runner=C.RunnerConfig(kind=C.RunnerKind.COMMAND, launcher=("echo",)),
        setup=None, resources=C.ResourceConfig(),
        selection=C.SelectionPolicy(enabled=False, closed_inputs=False),
        project_id="ab" * 16,
    )


def _write_workers_eight_config(root, kind):
    project_id = (root / ".ptest.toml").read_text().split('project_id = "', 1)[1].split('"', 1)[0]
    write_ptest_toml(root, kind=kind,
                     launcher=("python",) if kind == "pytest" else ("echo",),
                     args=("-q",), test_roots=("tests",), workers=8,
                     project_id=project_id)


@pytest.mark.parametrize("command", ["where", "register"])
def test_pytest_command_summaries_enforce_serial_workers(case, monkeypatch, capsys, command):
    """A configured workers=8 must still serialize as 1 in Pytest summaries."""
    import socket
    import subprocess

    domain = case.domain()
    root = case.project(domain, kind="pytest")
    _write_workers_eight_config(root, "pytest")
    monkeypatch.chdir(root)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("inspection executed a runner"))
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("inspection made a network request"))
    assert main(("--fixture-domain", str(domain.root), command, "--json")) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    data = C.decode_public_document(captured.out).data
    assert data["initialized"] is True
    assert len(data["commands"]) == 2
    summaries = {item["mode"]: item for item in data["commands"]}
    assert set(summaries) == {"scoped", "full"}
    assert summaries["scoped"]["workers"] == 1
    assert summaries["full"]["workers"] == 1


@pytest.mark.parametrize("command", ["where", "register"])
def test_generic_command_summary_preserves_configured_workers(case, monkeypatch, capsys, command):
    """The serial enforcement is Pytest-only; generic commands keep workers=8."""
    import socket
    import subprocess

    domain = case.domain()
    root = case.project(domain, kind="command")
    _write_workers_eight_config(root, "command")
    monkeypatch.chdir(root)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("inspection executed a runner"))
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("inspection made a network request"))
    assert main(("--fixture-domain", str(domain.root), command, "--json")) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    data = C.decode_public_document(captured.out).data
    assert data["initialized"] is True
    assert data["commands"]
    assert [item["workers"] for item in data["commands"]] == [8] * len(data["commands"])


@pytest.mark.parametrize("fixture", ["non_git", "nested_no_root_config", "over_budget"])
@pytest.mark.parametrize("json_mode", [False, True])
def test_where_describes_unverified_source_evidence_statically(
        case, monkeypatch, capsys, fixture, json_mode):
    """Static where states the full-completion evidence condition without checking it."""
    import socket
    import subprocess

    from ptest import source as source_module

    domain = case.domain()
    root = case.project(domain, kind="pytest")
    project_id = (root / ".ptest.toml").read_text().split('project_id = "', 1)[1].split('"', 1)[0]
    test_roots = ["nested/tests"] if fixture == "nested_no_root_config" else ["tests"]
    write_ptest_toml(root, kind="pytest", launcher=("python",), args=(),
                       full_args=(), test_roots=tuple(test_roots),
                       project_id=project_id)
    for path in test_roots:
        (root / path).mkdir(parents=True)
    if fixture == "over_budget":
        with (root / "payload.bin").open("wb") as stream:
            stream.truncate(17 * 1024 * 1024)
    monkeypatch.chdir(root)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("where executed a runner"))
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("where made a network request"))
    monkeypatch.setattr(source_module, "snapshot",
                        lambda *a, **k: pytest.fail("where read source evidence"))
    args = ("where", "--json") if json_mode else ("where",)
    assert main(("--fixture-domain", str(domain.root), *args)) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    if json_mode:
        capability = C.decode_public_document(captured.out).data["capability"]
        assert capability["execution"] == "basic_serial"
        text = " ".join(item["message"] for item in capability["limitations"])
    else:
        assert "capability: basic_serial" in captured.out
        text = captured.out
    assert "incomplete/70" in text


def _monorepo_cli_root(monorepo, base, declarations=("api", "web")):
    """Doctor-review twin dispatcher; test payload files stay explicit."""
    specs = {}
    for index, child in enumerate(declarations):
        specs[child] = {"kind": "command", "launcher": ("true",),
                        "args": (), "full_args": (), "test_roots": ("tests",),
                        "workers": 1,
                        "project_id": (("ab" if index == 0 else "cd")) * 16}
    root = monorepo(specs, parent=base, name=None)
    for child in declarations:
        write_file(root / child / "tests" / "cache_test.py",
                   "def test_cache(client):\n    client.flushall()\n")
    return root


def test_doctor_from_monorepo_root_renders_declared_rows_and_worksheet(
        tmp_path, monkeypatch, capsys, monorepo):
    """Root content must not leak into child rows; every child stays numbered."""
    _monorepo_cli_root(monorepo, tmp_path)
    (tmp_path / "root_noise_test.py").write_text("cache.flushall()\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    _forbid_launch(monkeypatch)
    assert main(("doctor", "--offline")) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.index("api  ") < captured.out.index("web  ")
    assert "root_noise_test.py" not in captured.out
    assert "Parallel execution" in captured.out
    assert "Test timing" in captured.out
    squashed = " ".join(captured.out.split())
    assert ("review failed: offline static run: model review unavailable"
            in squashed)
    assert "offline · " in captured.out and "0 calls" in captured.out
    assert "Unknowns" in captured.out
    assert "Next: ptest " in captured.out
    assert "Report: recommendations.md (skipped)" in captured.out


def test_doctor_offline_json_from_monorepo_root_lists_every_child(
        tmp_path, monkeypatch, capsys, monorepo):
    _monorepo_cli_root(monorepo, tmp_path)
    monkeypatch.chdir(tmp_path)
    assert main(("doctor", "--offline", "--json")) == 0
    captured = capsys.readouterr()
    document = C.decode_public_document(captured.out)
    assert document.kind == "agent-assessment" and document.error is None
    assert document.data["provider"]["name"] == "offline"
    assert [child["scope"] for child in document.data["children"]] == [
        "api", "web"]
    for child in document.data["children"]:
        assert [row["id"] for row in child["rows"]] == list(
            C.AGENT_ASSESSMENT_CHECKLIST_IDS)


def test_doctor_scope_and_unsafe_scope_exit_codes_from_monorepo_root(
        tmp_path, monkeypatch, capsys, monorepo):
    _monorepo_cli_root(monorepo, tmp_path)
    monkeypatch.chdir(tmp_path)
    assert main(("doctor", "--offline", "--scope", "api")) == 0
    captured = capsys.readouterr()
    assert "│ api" in captured.out and "web" not in captured.out
    assert main(("doctor", "--offline", "--scope", "ghost")) == 2
    assert "invalid-config" in capsys.readouterr().err
    assert main(("doctor", "--offline", "--scope", "../api")) == 2
    captured = capsys.readouterr()
    assert "unsafe-path" in captured.err
    assert captured.out == ""
    assert main(("doctor", "--offline", "--scope", "api/.ptest.toml")) == 2
    captured = capsys.readouterr()
    assert "unsafe-path" in captured.err
    assert captured.out == ""


def test_doctor_probe_still_executes_without_checklist(
        tmp_path, monkeypatch, capsys, monorepo):
    calls = []
    _monorepo_cli_root(monorepo, tmp_path, declarations=("api",))
    monkeypatch.chdir(tmp_path / "api")
    monkeypatch.setattr(
        "ptest.operations.execute",
        lambda domain, config, request: calls.append(request) or type(
            "R", (), {"reasons": (), "exit_code": 0})(),
    )
    assert main(("doctor", "--probe", "--scope", "tests/test_probe.py")) == 0
    captured = capsys.readouterr()
    assert len(calls) == 1 and calls[0].mode is C.Mode.PROBE
    assert "FIX-001" not in captured.out


def test_init_agents_all_uses_the_closed_provider_list(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    parsed = parse_argv(("init", "--agents", "all"))
    assert parsed.agents == ("claude", "codex", "opencode", "gemini")
    assert parsed.agents_explicit is True

    assert main(("init", "--runner", "pytest", "--agents", "all")) == 0
    captured = capsys.readouterr()
    for relative in (".claude/skills/ptest/SKILL.md",
                     ".agents/skills/ptest/SKILL.md",
                     ".opencode/skills/ptest/SKILL.md",
                     ".gemini/skills/ptest/SKILL.md"):
        assert (tmp_path / relative).is_file()
    assert "ptest initialized" in captured.out


def test_init_agents_prompt_defaults_to_all_on_enter(tmp_path, monkeypatch, capsys):
    import sys

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *args, **kwargs: "")
    assert main(("init", "--runner", "pytest")) == 0
    captured = capsys.readouterr()
    assert "(default: all)" in captured.err
    for relative in (".claude/skills/ptest/SKILL.md",
                     ".agents/skills/ptest/SKILL.md",
                     ".opencode/skills/ptest/SKILL.md",
                     ".gemini/skills/ptest/SKILL.md"):
        assert (tmp_path / relative).is_file()


def test_init_json_is_non_interactive_and_byte_exact(tmp_path, monkeypatch, capsys):
    import sys

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input",
                        lambda *args, **kwargs: pytest.fail("JSON init prompted"))
    assert main(("init", "--runner", "pytest", "--json")) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    document = C.decode_public_document(captured.out)
    assert document.kind == "init"
    assert document.error is None
    assert document.data["action"] == "created"
    assert set(document.data) == {"action", "target", "exists", "warnings", "config", "commit_paths"}
    assert "ptest initialized" not in captured.out
    assert "██████" not in captured.out
    assert "\x1b" not in captured.out
    assert not (tmp_path / "docs").exists()


def test_init_json_with_explicit_agents_reports_no_prompt(tmp_path, monkeypatch, capsys):
    import sys

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    assert main(("init", "--runner", "pytest", "--agents", "claude",
                 "--json")) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert C.decode_public_document(captured.out).data["action"] == "created"
    assert (tmp_path / ".claude/skills/ptest/SKILL.md").is_file()


def test_human_init_renders_ordered_banner_matching_real_files(
        tmp_path, monkeypatch, capsys):
    import re

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_example.py").write_text(
        "def test_example():\n    assert True\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert main(("init", "--runner", "pytest", "--agents", "claude,codex")) == 0
    captured = capsys.readouterr()

    assert captured.err == ""
    assert f"ptest {C.PTEST_VERSION}" in captured.out
    assert tmp_path.name in captured.out
    assert "\x1b" not in captured.out
    assert "ptest initialized" in captured.out
    assert "┌" not in captured.out
    assert captured.out.index("config     created") < captured.out.index(
        "guidance   created")
    assert re.search(r"config +created +\.ptest\.toml", captured.out)
    assert re.search(r"guidance +created +docs/ptest-agent\.md",
                     captured.out)
    assert "ptest skill for claude" in captured.out
    assert "ptest skill for codex" in captured.out
    assert ".claude/skills/ptest/SKILL.md" not in captured.out
    assert ".codex/skills/ptest/SKILL.md" not in captured.out
    assert (tmp_path / ".agents/skills/ptest/SKILL.md").is_file()
    assert (tmp_path / ".claude/skills/ptest/SKILL.md").is_file()


@pytest.mark.parametrize(("no_color", "has_color"), [(False, True), (True, False)])
def test_tty_human_init_colors_banner_only_without_no_color(
        tmp_path, monkeypatch, capsys, no_color, has_color):
    import sys

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("TERM", "xterm-256color")
    if no_color:
        monkeypatch.setenv("NO_COLOR", "")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)

    assert main(("init", "--runner", "pytest")) == 0
    captured = capsys.readouterr()

    assert f"ptest {C.PTEST_VERSION}" in captured.out
    assert tmp_path.name in captured.out
    assert ("\x1b[" in captured.out) is has_color


@pytest.mark.parametrize("no_color", [False, True])
def test_hostile_repository_name_cannot_inject_terminal_structure(
        tmp_path, monkeypatch, capsys, no_color):
    import sys

    root = tmp_path / "project\x1b[2J\r\nforged"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    if no_color:
        monkeypatch.setenv("NO_COLOR", "")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)

    assert main(("init", "--runner", "pytest")) == 0
    captured = capsys.readouterr()

    if no_color:
        assert "\x1b" not in captured.out
    else:
        stripped = re.sub(r"\x1b\[[0-9;]*m", "", captured.out)
        assert "\x1b" not in stripped
    assert "\x1b[2J" not in captured.out
    assert "\r" not in captured.out
    assert "\nforged" not in captured.out
    assert any("project" in line and "forged" in line
               for line in captured.out.splitlines())


def test_repeat_human_init_reports_already_configured(tmp_path, monkeypatch, capsys):
    import re

    monkeypatch.chdir(tmp_path)
    assert main(("init", "--runner", "pytest", "--agents", "claude")) == 0
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    capsys.readouterr()

    assert main(("init", "--runner", "pytest", "--agents", "claude")) == 0
    captured = capsys.readouterr()

    assert "ptest already configured" in captured.out
    assert "ptest initialized" not in captured.out
    assert re.search(r"config +unchanged +\.ptest\.toml", captured.out)
    assert "already present" not in captured.out
    # File actions group by action: one unchanged line names every file.
    assert re.search(
        r"guidance +unchanged +docs/ptest-agent\.md, AGENTS\.md, "
        r"ptest skill for claude", captured.out)
    assert {path: path.read_bytes() for path in tmp_path.rglob("*")
            if path.is_file()} == before


def test_existing_invalid_config_never_claims_success(tmp_path, monkeypatch, capsys):
    (tmp_path / ".ptest.toml").write_bytes(b"version = 999\n")
    monkeypatch.chdir(tmp_path)

    assert main(("init", "--runner", "pytest")) == 0
    captured = capsys.readouterr()

    assert "attention" in captured.out.lower()
    assert "ptest initialized" not in captured.out
    assert "ptest already configured" not in captured.out


def test_dry_run_reports_planned_verbs_and_writes_nothing(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(("init", "--runner", "pytest", "--agents", "codex",
                 "--dry-run")) == 0
    captured = capsys.readouterr()

    assert "ptest init preview" in captured.out
    assert "would create" in captured.out
    assert "created:" not in captured.out
    assert list(tmp_path.iterdir()) == []
    assert not (tmp_path / ".agents").exists()


def test_guidance_write_failure_emits_no_banner_and_rolls_back(
        tmp_path, monkeypatch, capsys):
    import ptest.agent_rules as rules_module

    real_create = rules_module._create_leaf

    def failing_create(parent_fd, name, data, **kwargs):
        if name == "SKILL.md":
            raise C.Problem(code="state-unavailable", message="injected failure",
                            phase="agent-rules")
        return real_create(parent_fd, name, data, **kwargs)

    monkeypatch.setattr(rules_module, "_create_leaf", failing_create)
    monkeypatch.chdir(tmp_path)

    assert main(("init", "--runner", "pytest", "--agents", "claude")) == 2
    captured = capsys.readouterr()

    assert captured.out == ""
    assert "state-unavailable" in captured.err
    assert "ptest initialized" not in captured.err
    assert (tmp_path / ".ptest.toml").is_file()
    assert not (tmp_path / "docs").exists()
    assert not (tmp_path / "AGENTS.md").exists()
    assert not (tmp_path / ".claude").exists()


def test_human_banner_bounds_deep_paths_without_raw_controls(
        tmp_path, monkeypatch, capsys):
    deep = tmp_path
    for _ in range(12):
        deep /= "nested-project-directory"
    deep.mkdir(parents=True)
    monkeypatch.chdir(deep)

    assert main(("init", "--runner", "pytest")) == 0
    captured = capsys.readouterr()

    assert captured.err == ""
    assert len(captured.out.encode("utf-8")) < 8192
    for control in ("\x1b", "\r", "\x00", "\x07"):
        assert control not in captured.out


# --- Agent-doctor parser/help slice: review grammar, closed modes. ---

def _forbid_launch(monkeypatch, allow_git_ls_tree=False):
    import socket
    import subprocess

    def forbidden(*args, **kwargs):
        pytest.fail("invalid invocation crossed an execution/network boundary")

    if allow_git_ls_tree:
        # Init's commit reminder (T3) performs one best-effort `git ls-tree`
        # read. Gate Popen first so the wrapper captures the genuine Popen;
        # sockets and runner launches stay forbidden below.
        _git_only_popen(monkeypatch,
                        "invalid invocation crossed an execution/network boundary")
    else:
        monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr("ptest.operations.execute", forbidden)


def _git_only_popen(monkeypatch, message):
    """Ban subprocesses except one best-effort `git ls-tree` read.

    Doctor/init-reminder-only: the config.uncommitted finding, the doctor
    mention, and init's commit reminder shell a single `git ls-tree` to
    detect uncommitted ptest files (worktree-safe config); runners and
    anything else stay forbidden.
    """
    import subprocess

    real_popen = subprocess.Popen

    def _allow_git_only(*args, **kwargs):
        command = args[0] if args else kwargs.get("args")
        if (isinstance(command, (tuple, list)) and command
                and command[0] == "git" and "ls-tree" in command):
            return real_popen(*args, **kwargs)
        pytest.fail(message)

    monkeypatch.setattr(subprocess, "Popen", _allow_git_only)


def test_doctor_parser_defaults_request_review_without_launch_flags():
    parsed = parse_argv(("doctor",))

    assert parsed.command == "doctor"
    assert parsed.reviewer is None
    assert parsed.reviewer_explicit is False
    assert parsed.allow_model_review is False
    assert parsed.json is False
    assert parsed.review_timeout_s == 300
    assert parsed.review_timeout_explicit is False
    assert parsed.offline is False


@pytest.mark.parametrize("reviewer", ["auto", "claude", "codex", "opencode"])
def test_doctor_parser_accepts_supported_reviewers(reviewer):
    from ptest.agent_providers import SUPPORTED_REVIEWERS

    assert reviewer == "auto" or reviewer in SUPPORTED_REVIEWERS
    parsed = parse_argv(("doctor", "--reviewer", reviewer))

    assert parsed.reviewer == reviewer
    assert parsed.reviewer_explicit is True


def test_doctor_parser_accepts_full_review_option_set():
    parsed = parse_argv(("doctor", "--reviewer", "codex",
                         "--allow-model-review", "--json",
                         "--review-timeout", "60", "--scope", "tests/x.py"))

    assert parsed.reviewer == "codex"
    assert parsed.allow_model_review is True
    assert parsed.json is True
    assert parsed.review_timeout_s == 60
    assert parsed.review_timeout_explicit is True
    assert parsed.scope == "tests/x.py"


def test_doctor_parser_accepts_offline_json_combination():
    parsed = parse_argv(("doctor", "--offline", "--json"))

    assert parsed.offline is True
    assert parsed.json is True


def test_doctor_parser_accepts_fix_without_consent_flags():
    parsed = parse_argv(("doctor", "--fix", "--offline", "--dry-run"))

    assert parsed.fix is True
    assert parsed.dry_run is True
    assert parsed.offline is True
    assert not hasattr(parsed, "fix_yes")


@pytest.mark.parametrize("argv", [
    ("doctor", "--yes"),
    ("doctor", "--fix", "--yes"),
    ("doctor", "--dry-run"),
    ("doctor", "--fix", "--json"),
    ("doctor", "--fix", "--reviewer", "claude"),
    ("doctor", "--fix", "--allow-model-review"),
    ("doctor", "--fix", "--scope", "tests"),
    ("doctor", "--fix", "--max-files", "3"),
    ("doctor", "--probe", "--scope", "tests/a.py", "--fix"),
])
def test_doctor_parser_rejects_fix_misuse(argv):
    with pytest.raises(C.Problem):
        parse_argv(argv)


@pytest.mark.parametrize("reviewer", ["gemini", "CLAUDE", "all", "none"])
def test_doctor_parser_rejects_unsupported_reviewer(reviewer):
    with pytest.raises(C.Problem):
        parse_argv(("doctor", "--reviewer", reviewer))


@pytest.mark.parametrize("timeout", ["9", "901", "0", "abc", "30.5", ""])
def test_doctor_parser_rejects_out_of_bound_review_timeout(timeout):
    with pytest.raises(C.Problem):
        parse_argv(("doctor", "--review-timeout", timeout))


@pytest.mark.parametrize("argv", [
    ("doctor", "--reviewer", "claude", "--reviewer", "codex"),
    ("doctor", "--allow-model-review", "--allow-model-review"),
    ("doctor", "--review-timeout", "60", "--review-timeout", "61"),
    ("doctor", "--offline", "--offline"),
])
def test_doctor_parser_rejects_repeated_review_options(argv):
    with pytest.raises(C.Problem):
        parse_argv(argv)


@pytest.mark.parametrize("argv", [
    ("doctor", "--probe", "--scope", "tests/a.py", "--reviewer", "claude"),
    ("doctor", "--probe", "--scope", "tests/a.py", "--allow-model-review"),
    ("doctor", "--probe", "--scope", "tests/a.py", "--review-timeout", "60"),
    ("doctor", "--probe", "--scope", "tests/a.py", "--offline"),
    ("doctor", "--probe", "--scope", "tests/a.py", "--json"),
    ("doctor", "--offline", "--reviewer", "claude"),
    ("doctor", "--offline", "--allow-model-review"),
    ("doctor", "--offline", "--review-timeout", "60"),
    ("doctor", "--prompt"),
    ("doctor", "--assessment-json"),
    ("doctor", "--offline", "--prompt"),
])
def test_doctor_parser_rejects_incompatible_modes_before_side_effects(argv):
    with pytest.raises(C.Problem):
        parse_argv(argv)


def test_doctor_parser_accepts_json_and_offline_modes():
    assert parse_argv(("doctor", "--json")).json is True
    assert parse_argv(("doctor", "--offline")).offline is True
    assert parse_argv(("doctor", "--offline", "--scope", "tests")).scope == "tests"
    probe = parse_argv(("doctor", "--probe", "--scope", "tests/a.py")).probe
    assert probe is not None and probe.scope == "tests/a.py"


def test_init_parser_defaults_have_no_review_request():
    parsed = parse_argv(("init",))

    assert parsed.doctor_request is None
    assert parsed.reviewer is None
    assert parsed.allow_model_review is False
    assert parsed.review_timeout_s == 300


def test_init_parser_accepts_doctor_offer_and_review_options():
    parsed = parse_argv(("init", "--doctor", "--reviewer", "opencode",
                         "--allow-model-review", "--review-timeout", "120"))

    assert parsed.doctor_request is True
    assert parsed.reviewer == "opencode"
    assert parsed.allow_model_review is True
    assert parsed.review_timeout_s == 120


def test_init_parser_accepts_no_doctor():
    assert parse_argv(("init", "--no-doctor")).doctor_request is False


@pytest.mark.parametrize("argv", [
    ("init", "--doctor", "--doctor"),
    ("init", "--no-doctor", "--no-doctor"),
    ("init", "--doctor", "--no-doctor"),
    ("init", "--no-doctor", "--doctor"),
    ("init", "--doctor", "--reviewer", "claude", "--reviewer", "codex"),
    ("init", "--doctor", "--allow-model-review", "--allow-model-review"),
    ("init", "--doctor", "--review-timeout", "60", "--review-timeout", "61"),
    ("init", "--json", "--doctor"),
    ("init", "--json", "--reviewer", "claude"),
    ("init", "--json", "--allow-model-review"),
    ("init", "--json", "--review-timeout", "60"),
    ("init", "--dry-run", "--doctor"),
    ("init", "--dry-run", "--reviewer", "claude"),
    ("init", "--dry-run", "--allow-model-review"),
    ("init", "--dry-run", "--review-timeout", "60"),
    ("init", "--no-doctor", "--reviewer", "claude"),
    ("init", "--no-doctor", "--allow-model-review"),
    ("init", "--no-doctor", "--review-timeout", "60"),
    ("init", "--reviewer", "gemini"),
    ("init", "--review-timeout", "901"),
    ("init", "--assessment-json"),
])
def test_init_parser_rejects_incompatible_review_modes(argv):
    with pytest.raises(C.Problem):
        parse_argv(argv)


@pytest.mark.parametrize("argv", [
    ("doctor", "--reviewer", "gemini"),
    ("doctor", "--review-timeout", "5"),
    ("doctor", "--probe", "--scope", "tests/a.py", "--reviewer", "claude"),
    ("doctor", "--json", "--prompt"),
    ("doctor", "--reviewer", "claude", "--prompt"),
    ("init", "--json", "--doctor"),
    ("init", "--dry-run", "--reviewer", "claude"),
    ("init", "--doctor", "--no-doctor"),
])
def test_invalid_review_invocations_exit_two_without_launch(
        tmp_path, monkeypatch, capsys, argv):
    _forbid_launch(monkeypatch)
    monkeypatch.chdir(tmp_path)
    before = _tree_bytes(tmp_path)

    assert main(argv) == 2

    captured = capsys.readouterr()
    assert captured.out == "" or "reviewer" not in captured.out
    assert captured.err.strip() or captured.out.strip()
    assert _tree_bytes(tmp_path) == before


@pytest.mark.parametrize("argv", [
    ("doctor",),
    ("doctor", "--reviewer", "claude"),
    ("doctor", "--reviewer", "auto", "--allow-model-review"),
    ("doctor", "--allow-model-review"),
    ("doctor", "--json"),
])
def test_doctor_without_full_explicit_consent_requires_consent_before_qualification(
        tmp_path, monkeypatch, capsys, argv):
    """Non-TTY review without both explicit provider and consent is consent-required.

    Consent is checked before provider qualification: even an unqualified
    reviewer selection must still report consent-required here, never
    provider-unqualified. No provider process may start.
    """
    import sys

    _forbid_launch(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr("builtins.input",
                        lambda *a, **k: pytest.fail("prompted without consent"))
    before = _tree_bytes(tmp_path)

    assert main(argv) == 2

    captured = capsys.readouterr()
    assert _tree_bytes(tmp_path) == before
    assert "consent-required" in captured.err + captured.out
    assert "provider-unqualified" not in captured.err + captured.out


def test_explicit_provider_and_consent_with_missing_provider_never_launches(
        tmp_path, monkeypatch, capsys):
    """Explicit reviewer plus consent reaches resolution without assuming PATH.

    PATH is emptied so no real installed provider can satisfy resolution;
    the result must be provider-unavailable/unqualified, never a launch and
    never consent-required.
    """
    import sys

    _forbid_launch(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    before = _tree_bytes(tmp_path)

    assert main(("doctor", "--reviewer", "claude",
                 "--allow-model-review")) == 2

    captured = capsys.readouterr()
    assert _tree_bytes(tmp_path) == before
    text = captured.err + captured.out
    assert "provider-unqualified" in text or "provider-unavailable" in text
    assert "consent-required" not in text


def test_explicit_json_without_consent_reports_consent_required(
        tmp_path, monkeypatch, capsys):
    import sys

    _forbid_launch(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)

    assert main(("doctor", "--json")) == 2

    captured = capsys.readouterr()
    document = C.decode_public_document(captured.out)
    assert document.kind == "doctor"
    assert document.error.code == "consent-required"
    assert document.data is None
    assert captured.err == ""


def test_offline_doctor_stays_static_without_launch(
        inspection_project, monkeypatch, capsys):
    _forbid_launch(monkeypatch)
    domain, _ = inspection_project
    before = _tree_bytes(domain.root)

    assert main(("--fixture-domain", str(domain.root),
                 "doctor", "--offline")) == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    assert "offline · " in captured.out and "0 calls" in captured.out
    assert _tree_bytes(domain.root) == before


def test_init_doctor_without_explicit_consent_keeps_files_and_reports_consent(
        tmp_path, monkeypatch, capsys):
    """Non-TTY init --doctor without consent must not launch a reviewer.

    Init files are still written; the review leg reports consent-required
    and the process returns the review exit code.
    """
    import sys

    # T3: init's commit reminder performs one best-effort `git ls-tree`
    # read; allow exactly that, keep everything else forbidden.
    _forbid_launch(monkeypatch, allow_git_ls_tree=True)
    fake_git_marker(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["pytest>=8"]\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)

    assert main(("init", "--runner", "pytest", "--doctor",
                 "--reviewer", "claude")) == 2

    captured = capsys.readouterr()
    assert (tmp_path / ".ptest.toml").is_file()
    assert "consent-required" in captured.err + captured.out
    assert "initialization succeeded; review incomplete" in captured.err + captured.out


def test_init_doctor_on_existing_config_without_consent_keeps_bytes_and_reports_consent(
        tmp_path, monkeypatch, capsys):
    """Existing config uses a separate setup step, then init --doctor still gates."""
    import sys

    # T3: init's commit reminder performs one best-effort `git ls-tree`
    # read; allow exactly that, keep everything else forbidden.
    _forbid_launch(monkeypatch, allow_git_ls_tree=True)
    fake_git_marker(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["pytest>=8"]\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)

    assert main(("init", "--runner", "pytest")) == 0
    capsys.readouterr()
    before = (tmp_path / ".ptest.toml").read_bytes()

    assert main(("init", "--runner", "pytest", "--doctor",
                 "--reviewer", "claude")) == 2

    captured = capsys.readouterr()
    assert (tmp_path / ".ptest.toml").read_bytes() == before
    assert "consent-required" in captured.err + captured.out


@pytest.mark.parametrize("argv", [
    ("doctor",),
    ("doctor", "--reviewer", "claude"),
    ("doctor", "--reviewer", "auto", "--allow-model-review"),
    ("doctor", "--allow-model-review"),
])
def test_non_tty_consent_gate_precedes_reviewer_resolution_and_source_scan(
        tmp_path, monkeypatch, capsys, argv):
    import sys

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(
        "ptest.cli.agent_providers.resolve_reviewer",
        lambda *a, **k: pytest.fail("resolved reviewer before consent"),
    )
    monkeypatch.setattr(
        "ptest.cli.doctor.inspect_workspace",
        lambda *a, **k: pytest.fail("scanned source before consent"),
    )

    assert main(argv) == 2
    captured = capsys.readouterr()
    assert "consent-required" in captured.err


def test_ci_suppresses_tty_prompt_and_requires_explicit_consent_first(
        tmp_path, monkeypatch, capsys):
    import sys

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr("builtins.input", lambda: pytest.fail("prompted in CI"))
    monkeypatch.setattr(
        "ptest.cli.agent_providers.resolve_reviewer",
        lambda *a, **k: pytest.fail("resolved reviewer before consent"),
    )
    monkeypatch.setattr(
        "ptest.cli.doctor.inspect_workspace",
        lambda *a, **k: pytest.fail("scanned source before consent"),
    )

    assert main(("doctor",)) == 2
    assert "consent-required" in capsys.readouterr().err


def _fake_reviewer(name, *, qualified):
    from ptest.agent_providers import ReviewerAdapter

    return ReviewerAdapter(name, f"/fake/{name}", (f"/fake/{name}",),
                           qualified=qualified, qualification_note="test")


def test_tty_auto_review_uses_stable_order_skipping_unavailable(
        inspection_project, tmp_path, monkeypatch, capsys):
    import sys

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PTEST_RECOMMENDATIONS_LOCK_DIR", str(tmp_path / "locks"))
    _fake_qualified_profiles(monkeypatch, unqualified=("opencode",))
    resolved = []
    prompts = []

    def resolve(name, env):
        resolved.append(name)
        if name == "claude":
            raise C.Problem(code="provider-unavailable", message="not installed",
                            phase="provider")
        return _fake_reviewer(name, qualified=True)

    monkeypatch.setattr("ptest.cli.agent_providers.resolve_reviewer", resolve)
    monkeypatch.setattr("builtins.input", lambda: prompts.append("asked") or "yes")
    launches = []
    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews",
        _ok_item_launches(launches, pid=3001))

    assert main(("doctor",)) == 0

    captured = capsys.readouterr()
    assert resolved == ["claude", "codex"]
    assert prompts == ["asked"]
    assert launches and all(name == "codex" for name, _ in launches)
    assert "Choose a reviewer" not in captured.err
    assert "recommendations.md" in captured.out


def test_tty_auto_with_no_qualified_reviewer_never_prompts_or_scans(
        inspection_project, monkeypatch, capsys):
    import sys

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("CI", raising=False)
    _fake_qualified_profiles(monkeypatch, unqualified=("claude", "codex",
                                                       "opencode"))
    resolved = []

    def resolve(name, env):
        resolved.append(name)
        if name == "codex":
            raise C.Problem(code="provider-unavailable", message="not installed",
                            phase="provider")
        return _fake_reviewer(name, qualified=False)

    monkeypatch.setattr("ptest.cli.agent_providers.resolve_reviewer", resolve)
    monkeypatch.setattr("builtins.input", lambda: pytest.fail("prompted without a qualified reviewer"))
    monkeypatch.setattr(
        "ptest.cli.doctor.inspect_workspace",
        lambda *a, **k: pytest.fail("scanned source without a qualified reviewer"),
    )
    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews",
        lambda *a, **k: pytest.fail("launched without a qualified reviewer"),
    )

    assert main(("doctor",)) == 2
    assert resolved == []
    assert "provider-unqualified" in capsys.readouterr().err


def test_tty_doctor_discloses_sanitized_bounded_source_once_and_decline_is_offline(
        inspection_project, monkeypatch, capsys):
    import sys

    domain, root = inspection_project
    hostile = root.with_name("project\x1b[31m\nname")
    root.rename(hostile)
    monkeypatch.chdir(hostile)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("CI", raising=False)

    def resolve(name, env):
        if name != "claude":
            raise C.Problem(code="provider-unavailable",
                            message="not installed", phase="provider")
        return _fake_reviewer("claude", qualified=True)

    monkeypatch.setattr(
        "ptest.cli.agent_providers.resolve_reviewer", resolve)
    _fake_qualified_profiles(monkeypatch)
    prompts = []
    monkeypatch.setattr("builtins.input", lambda: prompts.append(1) or "no")
    scans = []
    real_inspect = __import__("ptest.doctor", fromlist=["inspect_workspace"]).inspect_workspace
    monkeypatch.setattr(
        "ptest.cli.doctor.inspect_workspace",
        lambda *a, **k: scans.append(1) or real_inspect(*a, **k),
    )
    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews",
        lambda *a, **k: pytest.fail("decline launched reviewer"),
    )

    assert main(("doctor",)) == 0

    captured = capsys.readouterr()
    disclosure = captured.err
    assert prompts == [1]
    assert scans == [1, 1]
    assert "claude" in disclosure
    assert r"project\x1b[31m\nname" in disclosure
    assert "gets bounded source excerpts from" in disclosure
    assert "Provider account costs may apply" in disclosure
    assert "cannot perfectly detect secrets" not in disclosure
    assert "Full disclosure: ptest doctor --help" in disclosure
    assert "--offline" in disclosure
    assert "Run this review once? [y/N]:" in disclosure
    head, _, _ = disclosure.partition("Run this review once?")
    assert len([line for line in head.splitlines()
                if line.strip()]) <= 4
    assert "\x1b" not in disclosure
    assert "optimization review is disabled" in (captured.err + captured.out).lower()
    squashed = " ".join(captured.out.split())
    assert ("review failed: offline static run: model review unavailable"
            in squashed)


def test_tty_review_disclosure_names_excluded_source_classes(
        inspection_project, monkeypatch, capsys):
    import sys

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("CI", raising=False)

    def resolve(name, env):
        if name != "claude":
            raise C.Problem(code="provider-unavailable",
                            message="not installed", phase="provider")
        return _fake_reviewer("claude", qualified=True)

    monkeypatch.setattr(
        "ptest.cli.agent_providers.resolve_reviewer", resolve)
    _fake_qualified_profiles(monkeypatch)
    monkeypatch.setattr("builtins.input", lambda: "no")

    assert main(("doctor",)) == 0

    disclosure = capsys.readouterr().err.lower()
    assert ("excluded private files, instructions, dependencies, caches and "
            "build output are omitted") in disclosure
    assert "source may contain undetected secrets" in disclosure
    assert "provider account costs may apply" in disclosure


def test_review_disclosure_terminates_tty_spinner_line(
        tmp_path, monkeypatch, capsys):
    """On a TTY the disclosure starts on a fresh line, not the spinner row."""
    import sys
    from types import SimpleNamespace

    from ptest import cli as cli_module

    adapter = _fake_reviewer("claude", qualified=True)
    resolution = SimpleNamespace(root=tmp_path)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    assert cli_module._render_review_disclosure(
        adapter, resolution, ask=False) is True
    assert capsys.readouterr().err.startswith("\nModel review disclosure")


def test_tty_auto_skips_unqualified_opencode_without_prompting(
        inspection_project, monkeypatch, capsys):
    """Per-provider gate: unqualified opencode never blocks or prompts auto.

    Claude and Codex are qualified but not installed here, so auto finds
    no qualified installed provider and fails closed before any prompt,
    disclosure, or source scan.
    """
    import sys

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("CI", raising=False)
    _fake_qualified_profiles(monkeypatch, unqualified=("opencode",))
    resolved = []
    prompts = []

    def resolve(name, env):
        resolved.append(name)
        raise C.Problem(code="provider-unavailable", message="not installed",
                        phase="provider")

    monkeypatch.setattr("ptest.cli.agent_providers.resolve_reviewer", resolve)
    monkeypatch.setattr("builtins.input", lambda: prompts.append(1) or "yes")
    monkeypatch.setattr(
        "ptest.cli.doctor.inspect_workspace",
        lambda *a, **k: pytest.fail("disabled review scanned after acceptance"),
    )
    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews",
        lambda *a, **k: pytest.fail("accepted review launched provider"),
    )

    assert main(("doctor",)) == 2
    assert prompts == []
    assert resolved == ["claude", "codex"]
    err = capsys.readouterr().err
    assert "provider-unqualified" in err
    assert "install claude or codex" in err
    assert "opencode is not supported" in err


def _review_project(monorepo, root):
    """Two-child v2 project for the shared doctor review path."""
    children = monorepo(
        {name: {"kind": "command", "launcher": ("true",), "args": (),
                "full_args": (), "project_id": project_id * 16}
         for name, project_id in (("api", "ab"), ("web", "cd"))},
        parent=root, name=None)
    for name in ("api", "web"):
        write_file(children / name / "test_example.py",
                   "def test_example():\n    assert True\n")
    return children


def _fake_qualified_profiles(monkeypatch, *, unqualified=()):
    from ptest.agent_providers import QualificationStatus

    statuses = []

    monkeypatch.setattr(
        "ptest.cli.agent_providers.discover_models",
        lambda adapter: ("gpt-6-sol", "gpt-6-astra"))

    def status(name):
        statuses.append(name)
        return QualificationStatus(
            name=name, qualified=name not in unqualified,
            argv=(name,), note="synthetic qualification result")

    monkeypatch.setattr(
        "ptest.cli.agent_providers.qualification_status", status)
    return statuses


def _fake_cli_executable(tmp_path, monkeypatch, name="claude"):
    executable = tmp_path / "bin" / name
    executable.parent.mkdir(exist_ok=True)
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(executable.parent))


def _one_row_reply(request, *, status="unknown", needs=()):
    """One-row private-v3 reply citing IDs offered in this item request."""
    body = json.loads(request)
    units = body["units"]
    evidence = []
    if status in ("satisfied", "gap", "not-applicable") and units:
        evidence = [units[0]["id"]]
    if status in ("satisfied", "gap", "not-applicable") and not evidence:
        status = "unknown"
    finding = ({"summary": "A concrete violation is present.",
                "suggested_change": "Keep cleanup within its owner.",
                "evidence": evidence[:1]}
               if status == "gap" else None)
    return json.dumps({
        "status": status,
        "rationale": "The bounded source evidence does not establish this row.",
        "evidence": evidence,
        "finding": finding,
        "needs": list(needs),
    }).encode("utf-8")


def _ok_item_launches(launches, hook=None, *, pid=1000, status="unknown"):
    """Build a launch_reviews fake answering every item with a valid row."""
    from ptest.agent_providers import ProviderResult

    def launch_many(adapter, requests, timeout_s, *, concurrency=4,
                    on_done=None,
                    progress=None, deadline=None):
        results = []
        for request, schema in requests:
            body = json.loads(request)
            if hook is not None:
                hook(adapter, body, request, timeout_s)
            launches.append((adapter.name, body["packet"]["declaration"]))
            results.append(ProviderResult(
                provider=adapter.name, ok=True,
                assessment=_one_row_reply(request, status=status), error="",
                exit_code=0, timed_out=False, cancelled=False,
                truncated=False, pid=pid + len(launches),
                argv=adapter.argv, scratch=_REVIEW_SCRATCH))
            if on_done is not None:
                on_done(len(results) - 1, results[-1])
        return tuple(results)

    return launch_many


def test_unconfigured_review_foregrounds_config_blocker_and_keeps_public_score(
        tmp_path, monkeypatch, capsys):
    import sys
    from ptest.agent_providers import ProviderResult

    root = tmp_path / "project"
    root.mkdir()
    (root / "test_example.py").write_text(
        "def test_example():\n    assert True\n", encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PTEST_RECOMMENDATIONS_LOCK_DIR", str(tmp_path / "locks"))
    _fake_cli_executable(tmp_path, monkeypatch)
    _fake_qualified_profiles(monkeypatch)
    argv_log = []

    def launch_many(adapter, requests, timeout_s, *, concurrency=4,
                    on_done=None,
                    progress=None, deadline=None):
        results = []
        for request, schema in requests:
            body = json.loads(request)
            assert body["packet"]["scope"] == "."
            assert body["policy"]["item"]["id"]
            argv_log.append(tuple(adapter.argv))
            results.append(ProviderResult(
                provider=adapter.name, ok=True,
                assessment=_one_row_reply(request, status="satisfied"),
                error="", exit_code=0, timed_out=False, cancelled=False,
                truncated=False, pid=8003, argv=adapter.argv,
                scratch=_REVIEW_SCRATCH))
        return tuple(results)

    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews", launch_many)

    assert main(("doctor", "--reviewer", "claude", "--allow-model-review")) == 0

    # The product default reaches the provider as Claude opus.
    assert argv_log
    assert all(item[-2:] == ("--model", "opus") for item in argv_log)

    human = capsys.readouterr()
    squashed = " ".join(human.out.split())
    assert ". unknown" in squashed
    assert ("runs ✗ — no ptest configuration → "
            "run ptest init from the repository root" in squashed)
    assert ("checklist only: ptest cannot run this project yet"
            not in human.out)
    report = (root / "recommendations.md").read_text(encoding="utf-8")
    assert "initialization-required" in report
    assert "ptest is not execution-ready" in report
    assert report.index("initialization-required") < report.index(
        "checks confirmed from evidence")

    assert main(("doctor", "--reviewer", "claude", "--allow-model-review",
                 "--json")) == 0
    document = C.decode_public_document(capsys.readouterr().out.encode("utf-8"))
    assert document.kind == "agent-assessment"
    child = document.data["children"][0]
    assert child["execution"] == {
        "status": "not-executable", "detail": "no ptest configuration",
        "fix": "run ptest init from the repository root",
    }
    assert all(row["label"] for row in child["rows"])
    assert child["score"]["applicable"] == 12
    assert document.data["provider"]["profile"] == (
        "ptest-source-id-v3 requested-model=opus")
    blocker = next(item for item in document.data["limitations"]
                   if item["code"] == "capability-unsupported")
    assert "initialization-required" in blocker["message"]


def test_plan_item_reviews_never_falls_back_to_plain_planner(
        tmp_path, monkeypatch):
    """A planner that rejects ``answers=`` fails instead of silently
    sending every item (TIMING and SELECT included) to the model."""
    import sys
    import types

    from ptest import agent_assessment as assessment_module
    from ptest import cli as cli_module

    fake = types.ModuleType("ptest.deterministic_items")
    fake.answers_for = lambda *args, **kwargs: {}
    monkeypatch.setitem(sys.modules, "ptest.deterministic_items", fake)

    def reject_answers(packet, answers=None):
        # Like the pre-T4 planner: the plain call works, `answers=` does
        # not. A fallback would swallow the TypeError and return here.
        if answers is None:
            return ()
        raise TypeError("answers must be a mapping or None")

    monkeypatch.setattr(assessment_module, "plan_item_reviews",
                        reject_answers)
    with pytest.raises(TypeError):
        cli_module._plan_item_reviews(object(), None, None)


def test_zero_planned_calls_produce_report_without_disclosure_or_launch(
        tmp_path, monkeypatch, capsys):
    """All-skipped reviews produce a report with no disclosure or launch."""
    import sys
    from ptest import agent_assessment as AA
    from ptest import cli

    root = tmp_path / "all-skipped"
    root.mkdir()
    write_ptest_toml(root, kind="command", launcher=("true",), args=(),
                       full_args=(), project_id="ab" * 16)
    (root / "pyproject.toml").write_text(
        "[project]\nname = \"demo\"\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_demo.py").write_text(
        "def test_demo():\n    assert True\n", encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PTEST_RECOMMENDATIONS_LOCK_DIR",
                       str(tmp_path / "locks"))
    _fake_cli_executable(tmp_path, monkeypatch)
    _fake_qualified_profiles(monkeypatch)
    real_plan = AA.plan_item_reviews

    def all_skipped(packet, answers=None):
        return tuple(
            AA.ItemReview(item_id=review.item_id, label=review.label,
                          scope=review.scope, request=None,
                          schema=review.schema, excerpt_paths=(),
                          skip_reason=AA.SKIP_PREFIX + "synthetic skip")
            for review in real_plan(packet))

    monkeypatch.setattr(cli.agent_assessment, "plan_item_reviews",
                        all_skipped)
    monkeypatch.setattr(
        cli.agent_providers, "launch_reviews",
        lambda *a, **k: pytest.fail("zero-call review launched provider"),
    )
    monkeypatch.setattr(
        "builtins.input",
        lambda: pytest.fail("zero-call review prompted for disclosure"),
    )

    assert main(("doctor", "--reviewer", "claude", "--allow-model-review",
                 "--json")) == 0

    document = C.decode_public_document(capsys.readouterr().out)
    assert document.kind == "agent-assessment"
    child = document.data["children"][0]
    assert [row["status"] for row in child["rows"]] == (
        ["not-applicable"] * 12)
    assert child["score"] is None
    assert (root / "recommendations.md").is_file()


def test_only_selected_profile_qualification_gates_source_scan(
        inspection_project, tmp_path, monkeypatch, capsys):
    """Per-provider gate: an unqualified sibling never blocks a qualified pick,
    while the unqualified pick itself fails closed before scan or launch."""
    import sys
    from ptest import cli

    _fake_cli_executable(tmp_path, monkeypatch)
    statuses = _fake_qualified_profiles(monkeypatch, unqualified=("codex",))
    cli._require_review_qualification("claude")
    assert statuses == ["claude"]
    with pytest.raises(C.Problem) as caught:
        cli._require_review_qualification("codex")
    assert caught.value.code == "provider-unqualified"
    statuses.clear()
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(
        "ptest.cli.doctor.inspect_workspace",
        lambda *a, **k: pytest.fail("scanned with an unqualified selection"),
    )
    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews",
        lambda *a, **k: pytest.fail("launched with an unqualified selection"),
    )

    assert main(("doctor", "--reviewer", "codex",
                 "--allow-model-review")) == 2

    assert statuses == ["codex"]
    text = capsys.readouterr().err
    assert "provider-unqualified" in text


def test_doctor_reviews_children_sequentially_and_publishes_one_document(
        case, tmp_path, monkeypatch, capsys, monorepo):
    import time
    import sys
    from ptest import recommendations

    domain = case.domain()
    root = case.project(domain)
    _review_project(monorepo, root)
    (root / "api" / ".env").write_text(
        "API_TOKEN=must-not-enter-review-packet\n", encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PTEST_RECOMMENDATIONS_LOCK_DIR", str(tmp_path / "locks"))
    _fake_cli_executable(tmp_path, monkeypatch)
    _fake_qualified_profiles(monkeypatch)
    launches = []
    requests = []
    timeouts = []
    publication_deadlines = []
    inspect_count = []
    real_inspect = __import__("ptest.doctor", fromlist=["inspect_workspace"]).inspect_workspace
    real_publish = recommendations.publish_recommendations

    def inspect(*args, **kwargs):
        inspect_count.append(1)
        return real_inspect(*args, **kwargs)

    def hook(adapter, body, request, timeout_s):
        item = body["policy"]["item"]
        assert item["id"] in C.AGENT_ASSESSMENT_CHECKLIST_IDS
        assert body["packet"]["declaration"] in ("api", "web")
        requests.append(request)
        timeouts.append(timeout_s)
        assert adapter.argv[-2:] == ("--model", "opus")

    def launch_many(adapter, requests_arg, timeout_s, *, concurrency=4,
                    on_done=None,
                    progress=None, deadline=None):
        assert concurrency == 4
        return _ok_item_launches(launches, hook, pid=1000)(
            adapter, requests_arg, timeout_s, concurrency=concurrency,
            on_done=on_done)

    def publish(root_arg, payload, previous, *, source_proof, **kwargs):
        publication_deadlines.append(kwargs.pop("deadline", None))
        return real_publish(root_arg, payload, previous,
                            source_proof=source_proof, **kwargs)

    monkeypatch.setattr("ptest.cli.doctor.inspect_workspace", inspect)
    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews", launch_many)
    monkeypatch.setattr(recommendations, "publish_recommendations", publish)

    before = time.monotonic()
    assert main(("doctor", "--reviewer", "claude", "--allow-model-review",
                 "--json", "--review-timeout", "60")) == 0
    after = time.monotonic()

    captured = capsys.readouterr()
    document = C.decode_public_document(captured.out)
    assert document.kind == "agent-assessment"
    assert [child["scope"] for child in document.data["children"]] == ["api", "web"]
    assert document.data["provider"]["name"] == "claude"
    assert document.data["provider"]["profile"] == (
        "ptest-source-id-v3 requested-model=opus")
    assert document.data["publication"]["status"] == "created"
    assert set(document.data) == {
        "schema", "provider", "children", "limitations", "publication",
    }
    assert document.data["schema"] == C.AGENT_ASSESSMENT_SCHEMA
    assert document.data["children"][0]["score"] == {
        "satisfied": 0, "applicable": 11, "percent": 0,
    }
    na_rows = [row["id"] for row in document.data["children"][0]["rows"]
               if row["status"] == "not-applicable"]
    assert na_rows == ["SELECT-001"]
    for child in document.data["children"]:
        assert child["execution"]["status"] == "executable"
        assert all(row["label"] for row in child["rows"])
    assert "execution-not-run" in {
        item["code"] for item in document.data["limitations"]
    }
    assert "partial-evidence" in {
        item["code"] for item in document.data["children"][0]["limitations"]
    }
    declarations = [declaration for _, declaration in launches]
    api_count = declarations.count("api")
    web_count = declarations.count("web")
    assert api_count > 0 and web_count > 0
    assert declarations == ["api"] * api_count + ["web"] * web_count
    assert timeouts and all(value == 60 for value in timeouts)
    assert len(publication_deadlines) == 1
    assert publication_deadlines[0] is not None
    assert before <= publication_deadlines[0] - 1800 <= after
    assert len(requests) == api_count + web_count
    assert all(b"must-not-enter-review-packet" not in item for item in requests)
    assert inspect_count == [1, 1]
    assert (root / "recommendations.md").is_file()
    assert captured.err


def test_all_item_failure_keeps_prior_report_and_emits_no_assessment(
        case, tmp_path, monkeypatch, capsys, monorepo):
    import sys
    from ptest.agent_providers import ProviderResult

    domain = case.domain()
    root = case.project(domain)
    _review_project(monorepo, root)
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    _fake_cli_executable(tmp_path, monkeypatch)
    _fake_qualified_profiles(monkeypatch)
    original = b"custom report owned by the user\n"
    (root / "recommendations.md").write_bytes(original)
    launches = []

    def launch_many(adapter, requests, timeout_s, *, concurrency=4,
                    on_done=None,
                    progress=None, deadline=None):
        results = []
        for request, schema in requests:
            body = json.loads(request)
            launches.append(body["packet"]["declaration"])
            results.append(ProviderResult(
                provider=adapter.name, ok=False, assessment=b"",
                error="provider-failed", exit_code=7, timed_out=False,
                cancelled=False, truncated=False, pid=2002,
                argv=adapter.argv, scratch=_REVIEW_SCRATCH))
        return tuple(results)

    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews", launch_many)

    assert main(("doctor", "--reviewer", "claude", "--allow-model-review",
                 "--json")) == 2

    captured = capsys.readouterr()
    failure_document = C.decode_public_document(captured.out)
    assert failure_document.data is None
    assert failure_document.error.code == "provider-failed"
    assert "doctor: reviewing" in captured.err
    assert "provider=" not in captured.err
    assert "elapsed=" not in captured.err
    assert launches
    declarations = [declaration for declaration in launches]
    api_count = declarations.count("api")
    web_count = declarations.count("web")
    assert api_count > 0 and web_count > 0
    assert declarations == ["api"] * api_count + ["web"] * web_count
    assert (root / "recommendations.md").read_bytes() == original


@pytest.mark.parametrize("mutation", ["source", "config", "invalid-config"])
def test_revalidation_rejects_source_or_config_drift_before_publication(
        case, tmp_path, monkeypatch, capsys, mutation, monorepo):
    import sys

    domain = case.domain()
    root = case.project(domain)
    _review_project(monorepo, root)
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    _fake_cli_executable(tmp_path, monkeypatch)
    _fake_qualified_profiles(monkeypatch)
    original = b"custom report owned by the user\n"
    (root / "recommendations.md").write_bytes(original)
    launches = []
    inspect_count = []
    real_inspect = __import__("ptest.doctor", fromlist=["inspect_workspace"]).inspect_workspace

    def inspect(*args, **kwargs):
        inspect_count.append(1)
        return real_inspect(*args, **kwargs)

    mutated = []

    def hook(adapter, body, request, timeout_s):
        declaration = body["packet"]["declaration"]
        if declaration == "web" and not mutated:
            mutated.append(1)
            if mutation == "source":
                target = root / "web" / "test_example.py"
                target.write_bytes(target.read_bytes() + b"\n# changed during review\n")
            elif mutation == "config":
                target = root / "web" / ".ptest.toml"
                target.write_bytes(target.read_bytes() + b"\n# changed during review\n")
            else:
                (root / "web" / ".ptest.toml").write_bytes(b"not valid configuration\n")

    monkeypatch.setattr("ptest.cli.doctor.inspect_workspace", inspect)
    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews",
        _ok_item_launches(launches, hook, pid=4000))

    assert main(("doctor", "--reviewer", "claude", "--allow-model-review",
                 "--json")) == 2

    captured = capsys.readouterr()
    failure_document = C.decode_public_document(captured.out)
    assert failure_document.data is None
    assert failure_document.error.code == "stale-evidence"
    assert mutated == [1]
    declarations = [declaration for _, declaration in launches]
    api_count = declarations.count("api")
    web_count = declarations.count("web")
    assert api_count > 0 and web_count > 0
    assert declarations == ["api"] * api_count + ["web"] * web_count
    assert inspect_count == [1, 1]
    assert (root / "recommendations.md").read_bytes() == original


def test_scoped_review_launches_rebased_evidence_and_rejects_in_scope_drift(
        case, tmp_path, monkeypatch, capsys, monorepo):
    import sys

    domain = case.domain()
    root = case.project(domain)
    _review_project(monorepo, root)
    scoped_source = root / "api" / "tests" / "test_scoped.py"
    scoped_source.parent.mkdir()
    scoped_source.write_text("def test_scoped():\n    assert True\n",
                             encoding="utf-8")
    outside_source = root / "api" / "src" / "outside.py"
    outside_source.parent.mkdir()
    outside_source.write_text("SCOPED_REVIEW_OUTSIDE_SENTINEL_251b\n",
                              encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PTEST_RECOMMENDATIONS_LOCK_DIR",
                      str(tmp_path / "locks"))
    _fake_cli_executable(tmp_path, monkeypatch)
    _fake_qualified_profiles(monkeypatch)
    launches = []
    mutate_during_review = [False]
    mutated = []

    def hook(adapter, body, request, timeout_s):
        packet = body["packet"]
        assert packet["declaration"] == "api"
        assert packet["scope"] == "api/tests"
        assert body["policy"]["item"]["id"] in C.AGENT_ASSESSMENT_CHECKLIST_IDS
        assert all(unit["path"] == "api/tests/test_scoped.py"
                   for unit in body["units"])
        assert b"SCOPED_REVIEW_OUTSIDE_SENTINEL_251b" not in request
        if mutate_during_review[0] and not mutated:
            mutated.append(1)
            scoped_source.write_bytes(
                scoped_source.read_bytes() + b"\n# changed during review\n")

    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews",
        _ok_item_launches(launches, hook, pid=4500))

    argv = ("doctor", "--scope", "api/tests", "--reviewer", "claude",
            "--allow-model-review", "--json")
    assert main(argv) == 0

    public_document = C.decode_public_document(capsys.readouterr().out)
    assert public_document.data["children"][0]["scope"] == "api/tests"
    published = (root / "recommendations.md").read_bytes()
    first_run_launches = len(launches)
    assert first_run_launches > 0

    mutate_during_review[0] = True
    assert main(argv) == 2

    document = C.decode_public_document(capsys.readouterr().out)
    assert document.data is None
    assert document.error.code == "stale-evidence"
    assert len(launches) == 2 * first_run_launches
    assert (root / "recommendations.md").read_bytes() == published


@pytest.mark.parametrize(("case_name", "expected_code", "exit_code"), [
    ("timeout", "provider-failed", 2),
    ("cancel", "review-cancelled", 130),
    ("invalid", "provider-failed", 2),
])
def test_incomplete_or_invalid_provider_result_has_no_report(
        inspection_project, tmp_path, monkeypatch, capsys, case_name,
        expected_code, exit_code):
    import sys
    from ptest.agent_providers import ProviderResult

    _, root = inspection_project
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    _fake_cli_executable(tmp_path, monkeypatch)
    _fake_qualified_profiles(monkeypatch)

    def launch_many(adapter, requests, timeout_s, *, concurrency=4,
                    on_done=None,
                    progress=None, deadline=None):
        results = []
        for _request, _schema in requests:
            timed_out = case_name == "timeout"
            cancelled = case_name == "cancel"
            invalid = case_name == "invalid"
            results.append(ProviderResult(
                provider=adapter.name, ok=invalid,
                assessment=b"{}" if invalid else b"",
                error="" if invalid else ("timeout" if timed_out else
                                          "cancelled" if cancelled else "provider-failed"),
                exit_code=0 if invalid else None,
                timed_out=timed_out, cancelled=cancelled, truncated=False,
                pid=5001, argv=adapter.argv,
                scratch=_REVIEW_SCRATCH))
        return tuple(results)

    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews", launch_many)

    assert main(("doctor", "--reviewer", "claude", "--allow-model-review",
                 "--json")) == exit_code

    captured = capsys.readouterr()
    failure_document = C.decode_public_document(captured.out)
    assert failure_document.data is None
    assert failure_document.error.code == expected_code
    assert not (root / "recommendations.md").exists()


def test_custom_report_conflict_preserves_user_content_after_complete_review(
        inspection_project, tmp_path, monkeypatch, capsys):
    import sys

    _, root = inspection_project
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PTEST_RECOMMENDATIONS_LOCK_DIR", str(tmp_path / "locks"))
    _fake_cli_executable(tmp_path, monkeypatch)
    _fake_qualified_profiles(monkeypatch)
    original = b"human notes: preserve these exactly\n"
    (root / "recommendations.md").write_bytes(original)

    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews",
        _ok_item_launches([], pid=6001))

    assert main(("doctor", "--reviewer", "claude", "--allow-model-review",
                 "--json")) == 2

    captured = capsys.readouterr()
    failure_document = C.decode_public_document(captured.out)
    assert failure_document.data is None
    assert failure_document.error.code == "report-conflict"
    assert (root / "recommendations.md").read_bytes() == original




def test_doctor_followup_reuses_adapter_deadline_and_concurrency_once(
        inspection_project, tmp_path, monkeypatch, capsys):
    import sys
    from ptest import cli
    from ptest.agent_providers import ProviderResult

    _, root = inspection_project
    (root / "tests" / "test_factory.py").write_text(
        "def make_record():\n    return {'records': []}\n\n"
        "def test_factory_isolation():\n"
        "    factory = make_record()\n"
        "    factory['records'].append(1)\n"
        "    assert factory['records'] == [1]\n",
        encoding="utf-8")
    for index in range(25):
        (root / "tests" / f"test_extra_{index:02d}.py").write_text(
            f"def test_extra_{index}():\n    assert True\n",
            encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PTEST_RECOMMENDATIONS_LOCK_DIR", str(tmp_path / "locks"))
    _fake_cli_executable(tmp_path, monkeypatch)
    _fake_qualified_profiles(monkeypatch)
    from ptest import review_evidence as RE

    original_select = RE.select_item_sources

    def select_with_reserve(packet, item_id):
        if item_id != "FIX-001":
            return original_select(packet, item_id)
        excerpt = next(item for item in packet.excerpts
                       if item.path == "tests/test_factory.py")
        lines = excerpt.text.splitlines(keepends=True)
        first_text, reserve_text = "".join(lines[:2]), "".join(lines[3:])
        initial_unit = RE.SourceUnit(
            path=excerpt.path, start_line=excerpt.start_line,
            end_line=excerpt.start_line + 1,
            source_sha256=excerpt.sha256, text=first_text, role="test")
        reserve_unit = RE.SourceUnit(
            path=excerpt.path, start_line=excerpt.start_line + 3,
            end_line=excerpt.end_line,
            source_sha256=excerpt.sha256, text=reserve_text, role="test")
        return (initial_unit,), (reserve_unit,), ()

    monkeypatch.setattr(RE, "select_item_sources", select_with_reserve)
    monkeypatch.setattr(cli, "_REVIEW_TOTAL_TIMEOUT_S", 30)
    clock = [100.0]
    # cli and assessment share Python's time module; patch its clock once so
    # packet collection and provider scheduling observe one deadline.
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])

    real_build = cli.agent_assessment.build_packets
    build_calls = []

    def build_packets(*args, **kwargs):
        build_calls.append(1)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(cli.agent_assessment, "build_packets", build_packets)
    launch_calls = []
    requested_ids = []

    def launch_many(adapter, requests, timeout_s, *, concurrency=4,
                    on_done=None, progress=None, deadline=None):
        bodies = [json.loads(request.decode("utf-8")) for request, _ in requests]
        phase = bodies[0]["packet"]["phase"]
        launch_calls.append((adapter, timeout_s, concurrency, bodies,
                             deadline))
        results = []
        for (request, _schema), body in zip(requests, bodies):
            if (phase == "initial"
                    and body["policy"]["item"]["id"] == "FIX-001"):
                inventory = body["packet"]["omission_inventory"]
                assert inventory
                opaque_id = inventory[0]["id"]
                requested_ids.append(opaque_id)
                reply = _one_row_reply(request, status="unknown",
                                       needs=(opaque_id,))
            elif phase == "evidence-verification":
                assert build_calls == [1], "follow-up must not recollect"
                reply = _one_row_reply(request, status="satisfied")
            else:
                reply = _one_row_reply(request, status="unknown")
            result = ProviderResult(
                provider=adapter.name, ok=True, assessment=reply, error="",
                exit_code=0, timed_out=False, cancelled=False,
                truncated=False, pid=9000 + len(results),
                argv=adapter.argv, scratch=_REVIEW_SCRATCH)
            results.append(result)
            if on_done is not None:
                on_done(len(results) - 1, result)
        if phase == "initial":
            clock[0] += 3.0
        return tuple(results)

    monkeypatch.setattr(cli.agent_providers, "launch_reviews", launch_many)
    assert main(("doctor", "--reviewer", "claude", "--allow-model-review",
                 "--review-concurrency", "2", "--json")) == 0
    document = C.decode_public_document(capsys.readouterr().out)
    assert document.data is not None
    rows = {row["id"]: row["status"]
            for row in document.data["children"][0]["rows"]}
    assert rows["FIX-001"] == "satisfied"
    assert len(launch_calls) == 2
    initial, followup = launch_calls
    assert len(initial[3]) > 1
    assert len(followup[3]) == len(initial[3])
    assert all(body["packet"]["phase"] == "evidence-verification"
               for body in followup[3])
    assert requested_ids
    assert initial[0] is followup[0]
    assert initial[0].argv == followup[0].argv
    assert initial[2] == followup[2] == 2
    assert followup[1] < initial[1]
    assert initial[4] == followup[4] == 130.0
    assert build_calls == [1, 1]


def test_total_review_deadline_prevents_late_provider_launch(
        inspection_project, tmp_path, monkeypatch, capsys):
    import sys
    from ptest import cli

    _, root = inspection_project
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    _fake_cli_executable(tmp_path, monkeypatch)
    _fake_qualified_profiles(monkeypatch)
    monkeypatch.setattr(cli, "_REVIEW_TOTAL_TIMEOUT_S", 0)
    monkeypatch.setattr(
        cli.agent_providers, "launch_reviews",
        lambda *a, **k: pytest.fail("provider launched after total deadline"),
    )

    assert main(("doctor", "--reviewer", "claude", "--allow-model-review",
                 "--json")) == 124

    document = C.decode_public_document(capsys.readouterr().out)
    assert document.data is None
    assert document.error.code == "review-timeout"
    assert not (root / "recommendations.md").exists()


@pytest.mark.parametrize(("timeout_phase", "expected_launches"), [
    ("collecting", 0),
    ("revalidating", None),
])
def test_packet_collection_timeout_prevents_late_provider_and_preserves_report(
        inspection_project, tmp_path, monkeypatch, capsys, timeout_phase,
        expected_launches):
    import sys
    from ptest import cli

    _, root = inspection_project
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PTEST_RECOMMENDATIONS_LOCK_DIR", str(tmp_path / "locks"))
    _fake_cli_executable(tmp_path, monkeypatch)
    _fake_qualified_profiles(monkeypatch)
    original_report = b"keep the last complete report exactly\n"
    report = root / "recommendations.md"
    report.write_bytes(original_report)

    clock = [100.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cli, "_REVIEW_TOTAL_TIMEOUT_S", 10)
    real_build_packets = cli.agent_assessment.build_packets
    build_count = 0
    review_deadline = []
    launches = []
    launch_moments = []

    def build_packets(*args, **kwargs):
        nonlocal build_count
        build_count += 1
        review_deadline.append(kwargs["deadline"])
        if ((timeout_phase == "collecting" and build_count == 1)
                or (timeout_phase == "revalidating" and build_count == 2)):
            clock[0] = kwargs["deadline"]
        return real_build_packets(*args, **kwargs)

    def hook(adapter, body, request, timeout_s):
        launch_moments.append(clock[0])
        assert review_deadline and clock[0] < review_deadline[0]

    monkeypatch.setattr(cli.agent_assessment, "build_packets", build_packets)
    monkeypatch.setattr(
        cli.agent_providers, "launch_reviews",
        _ok_item_launches(launches, hook, pid=8001))

    assert main(("doctor", "--reviewer", "claude", "--allow-model-review",
                 "--json")) == 124

    document = C.decode_public_document(capsys.readouterr().out)
    assert document.data is None
    assert document.error.code == "review-timeout"
    if expected_launches is None:
        assert launch_moments
    else:
        assert launch_moments == []
        assert launches == []
    assert report.read_bytes() == original_report


def test_non_tty_packet_collection_and_revalidation_emit_15_second_heartbeats(
        inspection_project, tmp_path, monkeypatch, capsys):
    import sys
    from ptest import cli

    _, root = inspection_project
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PTEST_RECOMMENDATIONS_LOCK_DIR", str(tmp_path / "locks"))
    _fake_cli_executable(tmp_path, monkeypatch)
    _fake_qualified_profiles(monkeypatch)

    clock = [0.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cli, "_REVIEW_TOTAL_TIMEOUT_S", 100)
    real_build_packets = cli.agent_assessment.build_packets

    def build_packets(*args, **kwargs):
        pulse = kwargs["progress"]
        pulse()
        clock[0] += 15
        pulse()
        return real_build_packets(*args, **kwargs)

    monkeypatch.setattr(cli.agent_assessment, "build_packets", build_packets)
    monkeypatch.setattr(
        cli.agent_providers, "launch_reviews",
        _ok_item_launches([], pid=8002))

    assert main(("doctor", "--reviewer", "claude", "--allow-model-review",
                 "--json")) == 0

    stderr = capsys.readouterr().err
    assert sum("doctor: collecting" in line
               for line in stderr.splitlines()) >= 2
    assert sum("doctor: validating" in line
               for line in stderr.splitlines()) >= 2
    assert "· 15s" in stderr
    assert "|" not in stderr
    assert "%" not in stderr


def test_valid_multi_child_report_proofs_above_256_publish_without_loss(
        case, tmp_path, monkeypatch, capsys, monorepo):
    import sys
    from ptest import cli
    from ptest import recommendations

    domain = case.domain()
    root = case.project(domain)
    children = [f"child{index}" for index in range(5)]
    root = monorepo(
        {name: {"kind": "command", "launcher": ("true",), "args": (),
                "full_args": (), "project_id": f"{index + 1:02x}" * 16}
         for index, name in enumerate(children)},
        parent=root, name=None)
    for name in children:
        child = root / name
        for source_index in range(51):
            (child / f"module_{source_index:02d}.py").write_text(
                "VALUE = 1\n", encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    _fake_cli_executable(tmp_path, monkeypatch)
    _fake_qualified_profiles(monkeypatch)
    launched = []
    collected_packets = []
    published_proofs = []
    real_publish = recommendations.publish_recommendations
    real_build_packets = cli.agent_assessment.build_packets

    def build_packets(*args, **kwargs):
        packets = real_build_packets(*args, **kwargs)
        if not collected_packets:
            collected_packets.append(packets)
        return packets

    def publish(root_arg, payload, previous, *, source_proof, **kwargs):
        published_proofs.append(len(source_proof))
        return real_publish(root_arg, payload, previous,
                            source_proof=source_proof, **kwargs)

    monkeypatch.setattr(cli.agent_assessment, "build_packets",
                        build_packets)
    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews",
        _ok_item_launches(launched, pid=7000))
    monkeypatch.setattr(recommendations, "publish_recommendations", publish)

    assert main(("doctor", "--reviewer", "claude", "--allow-model-review",
                 "--json")) == 0

    document = C.decode_public_document(capsys.readouterr().out)
    assert document.data is not None
    declarations = [declaration for _, declaration in launched]
    counts = [declarations.count(name) for name in children]
    assert all(count > 0 for count in counts)
    assert declarations == [
        name for name, count in zip(children, counts)
        for _ in range(count)]
    assert collected_packets
    assert published_proofs == [sum(
        len(packet.excerpts) for packets in collected_packets
        for packet in packets)]
    assert published_proofs[0] > 256
    assert (root / "recommendations.md").is_file()


# --- Per-provider qualification (2026-09-23 record): explicit, auto, e2e. ---

def _sentinel_bin(tmp_path, monkeypatch, name, sentinel):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    executable = bindir / name
    executable.write_text(
        "#!/bin/sh\ntouch \"" + str(sentinel) + "\"\ncat >/dev/null\n"
        "printf '{\"result\": \"SHOULD-NEVER-RUN\"}'\nexit 0\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    return bindir


def test_opencode_explicit_selection_fails_closed_without_launch(
        tmp_path, monkeypatch, capsys):
    """Explicit opencode plus consent must fail closed before any launch.

    The fake executable is never run: the sentinel file stays absent and
    the report names provider-unqualified with the free-tier reason.
    """
    import sys

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    sentinel = tmp_path / "opencode-launched"
    _sentinel_bin(tmp_path, monkeypatch, "opencode", sentinel)

    assert main(("doctor", "--reviewer", "opencode",
                 "--allow-model-review")) == 2

    captured = capsys.readouterr()
    text = captured.err + captured.out
    assert "provider-unqualified" in text
    assert "FreeTierError" in text
    assert not sentinel.exists()


def test_auto_with_only_opencode_installed_fails_closed(
        tmp_path, monkeypatch, capsys):
    """Auto never selects the unqualified provider, even when it is alone."""
    import sys

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr("builtins.input", lambda: pytest.fail("auto prompted"))
    sentinel = tmp_path / "opencode-launched"
    _sentinel_bin(tmp_path, monkeypatch, "opencode", sentinel)

    assert main(("doctor", "--reviewer", "auto",
                 "--allow-model-review")) == 2

    captured = capsys.readouterr()
    text = captured.err + captured.out
    assert "provider-unqualified" in text
    assert not sentinel.exists()


def test_auto_with_codex_and_opencode_picks_codex(
        inspection_project, tmp_path, monkeypatch, capsys):
    """Auto skips missing claude and unqualified opencode, selecting codex."""
    import sys

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PTEST_RECOMMENDATIONS_LOCK_DIR", str(tmp_path / "locks"))
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name in ("codex", "opencode"):
        executable = bindir / name
        executable.write_text("#!/bin/sh\ncat >/dev/null\nexit 0\n",
                              encoding="utf-8")
        executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.setattr(
        "ptest.cli.agent_providers.discover_models",
        lambda adapter: ("gpt-6-sol", "gpt-6-astra"))
    monkeypatch.setattr("builtins.input", lambda: "yes")
    launches = []

    def hook(adapter, body, request, timeout_s):
        assert adapter.qualified is True

    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews",
        _ok_item_launches(launches, hook, pid=3009))

    assert main(("doctor", "--reviewer", "auto",
                 "--allow-model-review")) == 0

    assert launches and all(name == "codex" for name, _ in launches)


# --- Interactive reviewer choice: TTY menu when reviewer is absent/auto. ---

def _tty_menu_review(monkeypatch, tmp_path, *, answers,
                     unqualified=("opencode",), missing=()):
    """Fake qualified profiles plus resolve; feed answers to each input().

    OpenCode stays unqualified by default, mirroring the real record.
    Returns (resolved, inputs, launches). An answer of EOF raises EOFError.
    """
    import sys

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PTEST_RECOMMENDATIONS_LOCK_DIR",
                       str(tmp_path / "locks"))
    _fake_qualified_profiles(monkeypatch, unqualified=unqualified)
    resolved = []

    def resolve(name, env):
        resolved.append(name)
        if name in missing:
            raise C.Problem(code="provider-unavailable",
                            message="not installed", phase="provider")
        return _fake_reviewer(name, qualified=True)

    monkeypatch.setattr("ptest.cli.agent_providers.resolve_reviewer", resolve)
    inputs = []
    iterator = iter(answers)

    def fake_input(*args):
        inputs.append(args)
        answer = next(iterator)
        if answer is EOFError:
            raise EOFError("no more input")
        return answer

    monkeypatch.setattr("builtins.input", fake_input)
    launches = []
    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews",
        _ok_item_launches(launches, pid=3100))
    return resolved, inputs, launches


@pytest.mark.parametrize("argv", [
    ("doctor",),
    ("doctor", "--reviewer", "auto"),
])
def test_tty_menu_lists_two_in_order_and_selects_second(
        inspection_project, tmp_path, monkeypatch, capsys, argv):
    resolved, inputs, launches = _tty_menu_review(
        monkeypatch, tmp_path, answers=["2", "yes"])

    assert main(argv) == 0

    captured = capsys.readouterr()
    assert resolved == ["claude", "codex"]
    assert launches and all(name == "codex" for name, _ in launches)
    assert len(inputs) == 2
    assert "Choose a reviewer for this review:" in captured.err
    assert captured.err.index("1) claude") < captured.err.index("2) codex")
    assert "Run this review once?" in captured.err
    assert "recommendations.md" in captured.out


def test_tty_menu_select_first_then_decline_is_offline(
        inspection_project, tmp_path, monkeypatch, capsys):
    resolved, inputs, launches = _tty_menu_review(
        monkeypatch, tmp_path, answers=["1", "n"])

    assert main(("doctor",)) == 0

    captured = capsys.readouterr()
    assert resolved == ["claude", "codex"]
    assert launches == []
    assert len(inputs) == 2
    assert "Choose a reviewer for this review:" in captured.err
    assert "Model review disclosure: claude" in captured.err
    assert "optimization review is disabled" in captured.err.lower()
    squashed = " ".join(captured.out.split())
    assert ("review failed: offline static run: model review unavailable"
            in squashed)


@pytest.mark.parametrize("answer", ["", "9", "x", EOFError])
def test_tty_menu_decline_variants_skip_disclosure_scan_and_launch(
        inspection_project, tmp_path, monkeypatch, capsys, answer):
    resolved, inputs, launches = _tty_menu_review(
        monkeypatch, tmp_path, answers=[answer])
    scans = []
    real_inspect = __import__("ptest.doctor", fromlist=["inspect_workspace"]).inspect_workspace
    monkeypatch.setattr(
        "ptest.cli.doctor.inspect_workspace",
        lambda *a, **k: scans.append(1) or real_inspect(*a, **k),
    )

    assert main(("doctor",)) == 0

    captured = capsys.readouterr()
    assert resolved == ["claude", "codex"]
    assert launches == []
    assert len(inputs) == 1
    assert scans == [1]
    assert "Choose a reviewer for this review:" in captured.err
    assert "Run this review once?" not in captured.err
    assert "optimization review is disabled" in captured.err.lower()
    squashed = " ".join(captured.out.split())
    assert ("review failed: offline static run: model review unavailable"
            in squashed)


def test_tty_single_installed_reviewer_skips_menu(
        inspection_project, tmp_path, monkeypatch, capsys):
    resolved, inputs, launches = _tty_menu_review(
        monkeypatch, tmp_path, answers=["yes"], missing=("claude", "opencode"))

    assert main(("doctor",)) == 0

    captured = capsys.readouterr()
    assert resolved == ["claude", "codex"]
    assert launches and all(name == "codex" for name, _ in launches)
    assert len(inputs) == 1
    assert "Choose a reviewer" not in captured.err
    assert "Model review disclosure: codex" in captured.err


def test_tty_menu_never_lists_unqualified_opencode(
        inspection_project, tmp_path, monkeypatch, capsys):
    resolved, inputs, launches = _tty_menu_review(
        monkeypatch, tmp_path, answers=["1", "yes"],
        unqualified=("opencode",))

    assert main(("doctor",)) == 0

    captured = capsys.readouterr()
    assert resolved == ["claude", "codex"]
    assert launches and all(name == "claude" for name, _ in launches)
    assert "1) claude" in captured.err
    assert "2) codex" in captured.err
    assert "opencode" not in captured.err


def test_tty_explicit_reviewer_skips_menu(
        inspection_project, tmp_path, monkeypatch, capsys):
    resolved, inputs, launches = _tty_menu_review(
        monkeypatch, tmp_path, answers=["yes"])

    assert main(("doctor", "--reviewer", "claude")) == 0

    captured = capsys.readouterr()
    assert resolved == ["claude"]
    assert launches and all(name == "claude" for name, _ in launches)
    assert len(inputs) == 1
    assert "Choose a reviewer" not in captured.err
    assert "Model review disclosure: claude" in captured.err


def test_tty_init_doctor_menu_selects_codex_without_consent_prompt(
        tmp_path, monkeypatch, capsys):
    """TTY init --doctor --allow-model-review shows the menu, not y/N."""
    import sys

    marker = tmp_path / ".git"
    marker.mkdir()
    (marker / "HEAD").write_text("ref: refs/heads/main\n")
    (marker / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["pytest>=8"]\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PTEST_RECOMMENDATIONS_LOCK_DIR",
                       str(tmp_path / "locks"))
    _fake_qualified_profiles(monkeypatch, unqualified=("opencode",))
    resolved = []

    def resolve(name, env):
        resolved.append(name)
        return _fake_reviewer(name, qualified=True)

    monkeypatch.setattr("ptest.cli.agent_providers.resolve_reviewer", resolve)
    inputs = []

    def fake_input(*args):
        inputs.append(args)
        return "2"

    monkeypatch.setattr("builtins.input", fake_input)
    launches = []
    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews",
        _ok_item_launches(launches, pid=3100))

    assert main(("init", "--runner", "pytest", "--agents", "none",
                 "--doctor", "--allow-model-review")) == 0

    captured = capsys.readouterr()
    assert resolved == ["claude", "codex"]
    assert launches and all(name == "codex" for name, _ in launches)
    assert len(inputs) == 1
    assert "Choose a reviewer for this review:" in captured.err
    assert "Run this review once?" not in captured.err
    assert "recommendations.md" in captured.out


def _native_replay_executable(bindir, name):
    """Fake provider that wraps a one-row reply in its native envelope."""
    import sys as _sys

    script = "\n".join([
        "#!" + _sys.executable,
        "import json, sys",
        "request = json.load(sys.stdin)",
        "item_id = request['policy']['item']['id']",
        "assert item_id in " + repr(list(C.AGENT_ASSESSMENT_CHECKLIST_IDS)),
        "reply = {'status': 'unknown',",
        "        'rationale': 'The bounded source evidence does not establish this row.',",
        "        'evidence': [], 'finding': None, 'needs': []}",
        "payload = json.dumps(reply)",
    ])
    if name == "claude":
        script += "\n" + "\n".join([
            "envelope = {'type': 'result', 'subtype': 'success',",
            "            'is_error': False, 'num_turns': 1,",
            "            'permission_denials': [], 'result': payload}",
            "sys.stdout.write(json.dumps(envelope))",
        ])
    else:
        script += "\n" + "\n".join([
            "for event in ({'type': 'thread.started', 'thread_id': 'THREAD-E2E'},",
            "              {'type': 'turn.started'},",
            "              {'type': 'item.completed',",
            "               'item': {'id': 'item_0', 'type': 'agent_message',",
            "                        'text': payload}},",
            "              {'type': 'turn.completed', 'usage': {}}):",
            "    sys.stdout.write(json.dumps(event) + '\\n')",
        ])
    executable = bindir / name
    executable.write_text(script + "\n", encoding="utf-8")
    executable.chmod(0o755)


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_native_envelope_end_to_end_publishes_report(
        tmp_path, monkeypatch, capsys, provider):
    """Real per-item launches against a fake native CLI publish the report.

    Each fake executable replays a valid one-row reply inside its
    provider's native envelope; review runs non-interactively and
    writes recommendations.md.
    """
    import sys

    root = tmp_path / "project"
    root.mkdir()
    (root / "test_example.py").write_text(
        "def test_example():\n    assert True\n", encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PTEST_RECOMMENDATIONS_LOCK_DIR", str(tmp_path / "locks"))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _native_replay_executable(bindir, provider)
    monkeypatch.setenv("PATH", str(bindir))
    if provider == "codex":
        monkeypatch.setattr(
            "ptest.cli.agent_providers.discover_models",
            lambda adapter: ("gpt-6-sol", "gpt-6-astra"))

    assert main(("doctor", "--reviewer", provider,
                 "--allow-model-review")) == 0

    capsys.readouterr()
    report = root / "recommendations.md"
    assert report.is_file()
    marker, _body = report.read_bytes().split(b"\n", 1)
    assert re.fullmatch(rb"<!-- ptest-recommendations v1 sha256=[0-9a-f]{64} -->",
                        marker) is not None


_RECORDED_FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "agent_assessment"


def _write_recorded_demo_project(root):
    """Rebuild the round-4 synthetic root project byte-identically.

    Sources the four admitted files from the vendored request packet, then
    adds one NUL-bearing file the packer must skip so the live packet
    carries ``excluded_count == 1`` — the shape that makes ptest emit its
    own partial-evidence limitation scoped ``"."``.
    """
    body = json.loads(
        (_RECORDED_FIXTURE_DIR / "e2e-demo-request.json")
        .read_text(encoding="utf-8"))["packet"]
    wanted = {".ptest.toml", "pyproject.toml", "src/demo/__init__.py",
              "tests/test_demo.py"}
    for item in body["excerpts"]:
        if item["path"] in wanted:
            target = root / item["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(item["text"], encoding="utf-8")
    (root / "notes.bin").write_bytes(b"binary-prefix\x00binary-tail\n")


def _recorded_replay_executable(bindir, name, reply):
    """Fake provider replaying one vendored real row per item, rebound live.

    The recorded row matching the requested item id replays verbatim,
    with citations rebound to the item subset; rows citing outside the
    subset keep their stale binding and become invalid replies, as in
    the per-item contract test.
    """
    import sys as _sys

    script = "\n".join([
        "#!" + _sys.executable,
        "import json, sys",
        "fixture = " + repr(str(_RECORDED_FIXTURE_DIR / reply)),
        "request = json.load(sys.stdin)",
        "item_id = request['policy']['item']['id']",
        "recorded = json.load(open(fixture, encoding='utf-8'))",
        "child = recorded['data']['children'][0]",
        "row = next(r for r in child['rows'] if r['id'] == item_id)",
        "finding = next((f for f in child.get('findings', [])",
        "                if f['id'] == item_id), None)",
        "if finding is not None:",
        "    finding = {'summary': finding['summary'],",
        "               'suggested_change': finding['suggested_change'],",
        "               'evidence': finding['evidence']}",
        "reply = {'status': row['status'], 'rationale': row['rationale'],",
        "         'evidence': row['evidence'], 'finding': finding,",
        "         'needs': []}",
        "payload = json.dumps(reply)",
    ])
    if name == "claude":
        script += "\n" + "\n".join([
            "envelope = {'type': 'result', 'subtype': 'success',",
            "            'is_error': False, 'num_turns': 1,",
            "            'permission_denials': [], 'result': payload}",
            "sys.stdout.write(json.dumps(envelope))",
        ])
    else:
        script += "\n" + "\n".join([
            "for event in ({'type': 'thread.started', 'thread_id': 'THREAD-E2E'},",
            "              {'type': 'turn.started'},",
            "              {'type': 'item.completed',",
            "               'item': {'id': 'item_0', 'type': 'agent_message',",
            "                        'text': payload}},",
            "              {'type': 'turn.completed', 'usage': {}}):",
            "    sys.stdout.write(json.dumps(event) + '\\n')",
        ])
    executable = bindir / name
    executable.write_text(script + "\n", encoding="utf-8")
    executable.chmod(0o755)


@pytest.mark.parametrize("provider,reply", [
    ("claude", "claude-e2e-raw-assessment-3.json"),
    ("codex", "codex-e2e-raw-assessment-1.json"),
])
def test_recorded_round4_replies_without_private_proof_are_rejected(
        tmp_path, monkeypatch, capsys, provider, reply):
    """Historical provider recordings keep their original proof provenance.

    These real replies predate protocol v2, so replaying them through the
    current validator must fail without publishing a report. The synthetic
    envelope may rebind public citations to current request excerpts, but it
    does not invent private proof or needs fields.
    """
    import re
    import sys

    root = tmp_path / "project"
    root.mkdir()
    _write_recorded_demo_project(root)
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PTEST_RECOMMENDATIONS_LOCK_DIR", str(tmp_path / "locks"))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _recorded_replay_executable(bindir, provider, reply)
    monkeypatch.setenv("PATH", str(bindir))
    if provider == "codex":
        monkeypatch.setattr(
            "ptest.cli.agent_providers.discover_models",
            lambda adapter: ("gpt-6-sol", "gpt-6-astra"))

    assert main(("doctor", "--reviewer", provider,
                 "--allow-model-review", "--json")) == 2

    document = C.decode_public_document(capsys.readouterr().out)
    assert document.data is None
    assert document.error.code == "provider-failed"
    assert not (root / "recommendations.md").exists()


# ---- T6: review model flags, resolution helpers, disclosure seam ---------

def test_review_parser_defaults_keep_model_unset_and_concurrency_four():
    parsed = parse_argv(("doctor",))
    assert parsed.review_model is None
    assert parsed.review_model_explicit is False
    assert parsed.review_concurrency == 4
    assert parsed.review_concurrency_explicit is False


@pytest.mark.parametrize("command", ["doctor", "init"])
def test_review_model_and_concurrency_parse_where_reviewer_is_valid(command):
    if command == "doctor":
        parsed = parse_argv(
            ("doctor", "--review-model", "gpt-5.6-luna",
             "--review-concurrency", "2"))
    else:
        parsed = parse_argv(
            ("init", "--doctor", "--review-model", "gpt-5.6-luna",
             "--review-concurrency", "2"))
    assert parsed.review_model == "gpt-5.6-luna"
    assert parsed.review_model_explicit is True
    assert parsed.review_concurrency == 2
    assert parsed.review_concurrency_explicit is True


@pytest.mark.parametrize("argv", [
    ("doctor", "--review-model", "haiku", "--offline"),
    ("doctor", "--review-concurrency", "2", "--offline"),
    ("doctor", "--review-model", "haiku", "--json"),
    ("doctor", "--review-concurrency", "2", "--json"),
    ("doctor", "--review-model", "haiku", "--prompt"),
    ("doctor", "--review-concurrency", "2", "--prompt"),
    ("doctor", "--review-model", "x", "--probe", "--scope", "tests/a.py"),
    ("doctor", "--review-concurrency", "2", "--json"),
    ("doctor", "--review-concurrency", "0"),
    ("doctor", "--review-concurrency", "9"),
    ("doctor", "--review-concurrency", "many"),
    ("doctor", "--review-model", "a", "--review-model", "b"),
    ("doctor", "--review-concurrency", "2", "--review-concurrency", "3"),
    ("init", "--doctor", "--review-model", "haiku", "--json"),
    ("init", "--doctor", "--review-concurrency", "2", "--json"),
    ("init", "--dry-run", "--review-model", "haiku"),
    ("init", "--dry-run", "--review-concurrency", "2"),
    ("init", "--review-model", "haiku"),
    ("init", "--review-concurrency", "2"),
])
def test_review_model_flag_invalid_combos_exit_two_without_launch(
        tmp_path, monkeypatch, capsys, argv):
    _forbid_launch(monkeypatch)
    monkeypatch.chdir(tmp_path)
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert captured.err.strip() or captured.out.strip()


def test_declared_review_model_prefers_flag_env_then_product_default():
    from ptest import cli

    assert cli._declared_review_model(
        "codex", "flag-model", {"PTEST_REVIEW_MODEL": "env-model"}) == \
        "flag-model"
    assert cli._declared_review_model(
        "codex", None, {"PTEST_REVIEW_MODEL": "env-model"}) == "env-model"
    assert cli._declared_review_model("claude", None, {}) == "opus"
    assert cli._declared_review_model("codex", None, {}) == "gpt-6-sol"
    assert cli._declared_review_model("codex", None,
                                      {"PTEST_REVIEW_MODEL": ""}) == "gpt-6-sol"


def test_review_profile_names_source_protocol_and_requested_model():
    from ptest import cli

    assert cli._review_profile("opus") == (
        "ptest-source-id-v3 requested-model=opus")
    assert cli._review_profile(None) == (
        "ptest-source-id-v3 requested-model=provider-default")
    long_profile = cli._review_profile("x" * 256)
    assert long_profile.startswith(
        "ptest-source-id-v3 requested-model=x")
    assert long_profile.endswith("...")
    assert len(long_profile.encode("utf-8")) <= 128
    assert "\n" not in cli._review_profile("model\nname")


def test_declared_review_model_starts_no_subprocess(monkeypatch):
    import subprocess
    from ptest import cli

    monkeypatch.setattr(
        subprocess, "Popen",
        lambda *a, **k: pytest.fail("declared model launched a child"))
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **k: pytest.fail("declared model ran a child"))
    assert cli._declared_review_model(
        "claude", None, {"PTEST_REVIEW_MODEL": "env-model"}) == "env-model"
    assert cli._declared_review_model("codex", None, {}) == "gpt-6-sol"


def _fake_version(monkeypatch, version):
    monkeypatch.setattr("ptest.cli.agent_providers.cli_version",
                        lambda adapter: version)


def _fake_models(monkeypatch, models):
    monkeypatch.setattr("ptest.cli.agent_providers.discover_models",
                        lambda adapter: tuple(models))


def test_resolve_review_model_explicit_model_skips_codex_listing(
        tmp_path, monkeypatch):
    from ptest import cli

    _fake_version(monkeypatch, "codex-cli 0.155.1")
    monkeypatch.setattr(
        "ptest.cli.agent_providers.discover_models",
        lambda adapter: pytest.fail("explicit model must not be listed"))
    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_review",
        lambda *a, **k: pytest.fail("model selection must not launch"))
    adapter = _fake_reviewer("codex", qualified=True)
    model, version = cli._resolve_review_model(
        adapter, tmp_path / "cache", "flag-model")
    assert (model, version) == ("flag-model", "codex-cli 0.155.1")
    assert not (tmp_path / "cache").exists()


def test_resolve_review_model_claude_opus_runs_no_discovery_or_pick(
        monkeypatch):
    from ptest import cli

    _fake_version(monkeypatch, "claude 1.2.3")
    monkeypatch.setattr(
        "ptest.cli.agent_providers.discover_models",
        lambda adapter: pytest.fail("claude must not discover"))
    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_review",
        lambda *a, **k: pytest.fail("claude must not pick"))
    adapter = _fake_reviewer("claude", qualified=True)
    assert cli._resolve_review_model(adapter, Path("/nonexistent"),
                                     "opus") == ("opus", "claude 1.2.3")


def test_resolve_review_model_codex_default_must_be_listed(
        tmp_path, monkeypatch):
    from ptest import cli

    _fake_version(monkeypatch, "codex-cli 0.155.1")
    _fake_models(monkeypatch, ["gpt-6-sol", "gpt-6-astra"])
    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_review",
        lambda *a, **k: pytest.fail("qualification must not launch"))
    adapter = _fake_reviewer("codex", qualified=True)
    model, version = cli._resolve_review_model(
        adapter, tmp_path / "cache", "gpt-6-sol",
        require_listed_default=True)
    assert model == "gpt-6-sol"
    assert version == "codex-cli 0.155.1"
    _fake_models(monkeypatch, ["gpt-6-astra"])
    with pytest.raises(Exception) as exc:
        cli._resolve_review_model(
            adapter, tmp_path / "cache", "gpt-6-sol",
            require_listed_default=True)
    assert getattr(exc.value, "code", None) == "provider-unqualified"
    assert not (tmp_path / "cache").exists()


def _disclosure_resolution(name="project"):
    from types import SimpleNamespace

    return SimpleNamespace(root=Path(name))


def test_review_disclosure_keeps_first_sentence_without_counts(monkeypatch,
                                                              capsys):
    from ptest import cli

    adapter = _fake_reviewer("codex", qualified=True)
    assert cli._render_review_disclosure(
        adapter, _disclosure_resolution(), ask=False) is True
    captured = capsys.readouterr()
    assert captured.err.startswith(
        "Model review disclosure: codex gets bounded source excerpts "
        "from project.")


def test_review_disclosure_states_calls_concurrency_and_model(monkeypatch,
                                                             capsys):
    from ptest import cli

    adapter = _fake_reviewer("codex", qualified=True)
    assert cli._render_review_disclosure(
        adapter, _disclosure_resolution(), ask=False, calls=11,
        concurrency=2, model="gpt-5.6-luna") is True
    captured = capsys.readouterr()
    assert captured.err.startswith("Model review disclosure: codex")
    assert ("gets bounded source excerpts from project: 11 initial + up to "
            "11 verification calls (22 maximum), 2 at a time, requested model "
            "gpt-5.6-luna.") in captured.err


def test_review_disclosure_without_model_labels_unavailable_request(monkeypatch,
                                                                    capsys):
    from ptest import cli

    adapter = _fake_reviewer("codex", qualified=True)
    assert cli._render_review_disclosure(
        adapter, _disclosure_resolution(), ask=False, calls=9,
        concurrency=4, model=None) is True
    captured = capsys.readouterr()
    assert "requested model is unavailable." in captured.err


# --- Round 15 twins: fenced provider replies, counted failure reasons --------


def _fenced_item_launches(launches, *, pid=5000):
    """Answer every item with a Claude-shaped fenced one-row reply."""
    from ptest.agent_providers import ProviderResult

    def launch_many(adapter, requests, timeout_s, *, concurrency=4,
                    on_done=None, progress=None, deadline=None):
        results = []
        for request, schema in requests:
            body = json.loads(request)
            launches.append((adapter.name, body["packet"]["declaration"]))
            bare = _one_row_reply(request)
            fenced = b"```json\n" + bare + b"\n```"
            results.append(ProviderResult(
                provider=adapter.name, ok=True, assessment=fenced, error="",
                exit_code=0, timed_out=False, cancelled=False,
                truncated=False, pid=pid + len(launches),
                argv=adapter.argv, scratch=_REVIEW_SCRATCH))
            if on_done is not None:
                on_done(len(results) - 1, results[-1])
        return tuple(results)

    return launch_many


def test_fenced_item_replies_review_and_publish(case, tmp_path, monkeypatch,
                                                capsys, monorepo):
    """Claude fenced replies validate, so review publishes instead of failing."""
    import sys

    domain = case.domain()
    root = case.project(domain)
    _review_project(monorepo, root)
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PTEST_RECOMMENDATIONS_LOCK_DIR",
                       str(tmp_path / "locks"))
    _fake_cli_executable(tmp_path, monkeypatch)
    _fake_qualified_profiles(monkeypatch)
    launches = []
    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews",
        _fenced_item_launches(launches))

    assert main(("doctor", "--reviewer", "claude", "--allow-model-review",
                 "--json")) == 0

    document = C.decode_public_document(capsys.readouterr().out)
    assert document.kind == "agent-assessment"
    assert launches
    assert (root / "recommendations.md").is_file()


def test_all_item_failure_counts_distinct_reasons(case, tmp_path, monkeypatch,
                                                  capsys, monorepo):
    """An all-failed review names each distinct reason with its count."""
    import sys
    from ptest.agent_providers import ProviderResult

    domain = case.domain()
    root = case.project(domain)
    _review_project(monorepo, root)
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    _fake_cli_executable(tmp_path, monkeypatch)
    _fake_qualified_profiles(monkeypatch)

    def launch_many(adapter, requests, timeout_s, *, concurrency=4,
                    on_done=None, progress=None, deadline=None):
        results = []
        for index, (request, schema) in enumerate(requests):
            if index % 3 == 0:
                results.append(ProviderResult(
                    provider=adapter.name, ok=False, assessment=b"",
                    error="timeout", exit_code=None, timed_out=True,
                    cancelled=False, truncated=False, pid=6100 + index,
                    argv=adapter.argv, scratch=_REVIEW_SCRATCH))
            else:
                results.append(ProviderResult(
                    provider=adapter.name, ok=False, assessment=b"",
                    error="invalid-assessment", exit_code=1, timed_out=False,
                    cancelled=False, truncated=False, pid=6100 + index,
                    argv=adapter.argv, scratch=_REVIEW_SCRATCH))
        return tuple(results)

    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews", launch_many)

    assert main(("doctor", "--reviewer", "claude", "--allow-model-review",
                 "--json")) == 2

    captured = capsys.readouterr()
    failure_document = C.decode_public_document(captured.out)
    assert failure_document.data is None
    assert failure_document.error.code == "provider-failed"
    message = failure_document.error.message
    assert "did not return a valid assessment" in message
    assert "timed out" in message
    assert "invalid reply" in message
    assert "×" in message


def test_empty_init_file_reviews_and_publishes(case, tmp_path, monkeypatch,
                                               capsys, monorepo):
    """A project with an empty tests/__init__.py still reviews and publishes."""
    import sys

    domain = case.domain()
    root = case.project(domain)
    _review_project(monorepo, root)
    for child in ("api", "web"):
        tests_dir = root / child / "tests"
        tests_dir.mkdir(exist_ok=True)
        (tests_dir / "__init__.py").write_bytes(b"")
        (tests_dir / "test_example.py").write_text(
            "def test_example():\n    assert True\n", encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PTEST_RECOMMENDATIONS_LOCK_DIR",
                       str(tmp_path / "locks"))
    _fake_cli_executable(tmp_path, monkeypatch)
    _fake_qualified_profiles(monkeypatch)
    launches = []
    monkeypatch.setattr(
        "ptest.cli.agent_providers.launch_reviews",
        _ok_item_launches(launches, pid=6200))

    assert main(("doctor", "--reviewer", "claude", "--allow-model-review",
                 "--json")) == 0

    document = C.decode_public_document(capsys.readouterr().out)
    assert document.kind == "agent-assessment"
    assert document.data["publication"]["status"] == "created"
    assert (root / "recommendations.md").is_file()


def test_summarize_review_failures_orders_counts_and_bounds_reasons():
    """Validation details aggregate as counted, most-common-first reasons."""
    from ptest import agent_assessment as AA
    from ptest.cli import _summarize_review_failures

    def row(reason):
        return (None, type("Row", (), {
            "rationale": AA.FAILED_PREFIX + reason})())

    summary = _summarize_review_failures(
        [row("invalid reply: not JSON")] * 11)
    assert summary == "11 × invalid reply: not JSON"

    summary = _summarize_review_failures(
        [row("timed out")] * 2 + [row("invalid reply: not JSON")] * 3
        + [row("invalid reply: carries an unknown field")])
    assert summary == ("3 × invalid reply: not JSON; 2 × timed out; "
                       "1 × invalid reply: carries an unknown field")

    long_reason = "invalid reply: " + "x" * 500
    summary = _summarize_review_failures([row(long_reason)])
    assert len(summary) <= 140
    assert summary.startswith("1 × invalid reply: x")

    many = [row(f"reason-{index}") for index in range(10)]
    summary = _summarize_review_failures(many)
    assert "+5 more reasons" in summary


def _forbid_admission(monkeypatch):
    monkeypatch.setattr(
        "ptest.operations.scheduler.enqueue",
        lambda *args, **kwargs: pytest.fail("unknown command admitted a run"),
    )


@pytest.mark.parametrize(("word", "suggestion"), [
    ("install", "ptest init"), ("setup", "ptest init"),
    ("unistall", "ptest uninstall"), ("stauts", "ptest status"),
    ("frobnicate", None),
])
def test_unknown_command_word_says_so_and_shows_help(
        word, suggestion, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _forbid_admission(monkeypatch)
    assert main((word,)) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    first = captured.err.splitlines()[0]
    assert first.startswith(f'ptest: unknown command "{word}"')
    if suggestion is None:
        assert "Did you mean" not in first
    else:
        assert f'Did you mean "{suggestion}"?' in first
    assert "Getting started:" in captured.err
    assert "unsupported-capability" not in captured.err


def test_existing_path_word_stays_runner_data(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "install").mkdir()
    assert parse_argv(("install",)).runner_argv == ("install",)


@pytest.mark.parametrize("argv", [("--", "install"), ("tests/a.py",),
                                  ("test_a.py",), ("-k", "install")])
def test_non_command_shapes_stay_runner_data(argv, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    expected = argv[1:] if argv[0] == "--" else argv
    assert parse_argv(argv).runner_argv == expected


# --- T2: worktree-safe config CLI -------------------------------------------


def _linked_worktree(tmp_path, *, commit_config=False, **toml):
    """main checkout (committed README) + linked worktree at tmp_path/wt."""
    main = init_git_repo(tmp_path / "main", files={"README.md": "x\n"})
    write_ptest_toml(main, **toml)
    if commit_config:
        git(main, "add", ".ptest.toml")
        git(main, "commit", "-q", "-m", "config")
    wt = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "wt", str(wt))
    return main, wt


def _fail_execute(monkeypatch):
    from ptest import operations

    def _fail(domain, config, request):
        pytest.fail("runner executed in config-uncommitted checkout")

    monkeypatch.setattr(operations, "execute", _fail)


def _fake_run(monkeypatch):
    from ptest import operations

    calls = []

    def _fake(domain, config, request):
        calls.append(request)
        return type("R", (), {"reasons": (), "exit_code": 0,
                              "status": C.Status.PASSED, "counts": None,
                              "signal": None})()

    monkeypatch.setattr(operations, "execute", _fake)
    return calls


@pytest.mark.parametrize("argv", [(), ("-k", "foo"), ("tests/test_x.py",)])
def test_t2_bare_and_scoped_run_in_worktree_exit_config_uncommitted(
        tmp_path, monkeypatch, capsys, argv):
    from ptest import agent_rules

    _main, wt = _linked_worktree(tmp_path)
    monkeypatch.chdir(wt)
    _fail_execute(monkeypatch)
    # Force the stale-guidance hint so its absence below is a real
    # assertion: without the config-uncommitted skip it prints first.
    monkeypatch.setattr(agent_rules, "guidance_outdated", lambda root: True)

    assert main(argv) == 2
    err = capsys.readouterr().err
    assert "config-uncommitted:" in err
    assert "Do not run ptest init here" in err
    assert "run ptest init there" not in err
    assert "run ptest init to update" not in err


def test_t2_path_reroute_names_main_child_config(tmp_path, monkeypatch, capsys):
    main_root = init_git_repo(
        tmp_path / "main",
        files={"README.md": "x\n", "api/README.md": "x\n"})
    write_ptest_toml(main_root / "api")
    wt = tmp_path / "wt"
    git(main_root, "worktree", "add", "-q", "-b", "wt", str(wt))
    monkeypatch.chdir(wt)
    _fail_execute(monkeypatch)

    assert main(("api/tests",)) == 2
    err = capsys.readouterr().err
    assert "config-uncommitted:" in err
    assert str(main_root / "api" / ".ptest.toml") in err
    assert "run ptest init there" not in err


def test_t2_missing_path_outside_worktree_keeps_old_line(tmp_path, monkeypatch, capsys):
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)
    _fail_execute(monkeypatch)

    assert main(("api/tests",)) == 2
    err = capsys.readouterr().err
    assert ("ptest: no ptest project for api/tests"
            " — run ptest init there") in err


def test_t2_init_refuses_in_worktree_without_prompt(tmp_path, monkeypatch, capsys):
    import sys

    _main, wt = _linked_worktree(tmp_path)
    monkeypatch.chdir(wt)
    # Pinned to a TTY: without isatty the agents prompt never fires and
    # the input tripwire below would pass vacuously.
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input",
                        lambda *args, **kwargs: pytest.fail("init prompted"))
    before = {path.relative_to(wt): path.read_bytes() if path.is_file() else None
              for path in wt.rglob("*") if ".git" not in path.parts}

    assert main(("init",)) == 2
    err = capsys.readouterr().err
    assert "config-uncommitted:" in err
    assert not (wt / ".ptest.toml").exists()
    after = {path.relative_to(wt): path.read_bytes() if path.is_file() else None
             for path in wt.rglob("*") if ".git" not in path.parts}
    assert after == before


def test_t2_init_from_main_outside_worktree_refuses_before_prompt(
        tmp_path, monkeypatch, capsys):
    import sys

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input",
                        lambda *args, **kwargs: pytest.fail("init prompted"))

    assert main(("init", "--from-main")) == 2
    err = capsys.readouterr().err
    assert "invalid-config" in err
    assert ("--from-main only works in a linked git worktree whose main "
            "checkout has .ptest.toml at this path; nothing was copied") in err
    assert not (tmp_path / ".ptest.toml").exists()


def test_t2_init_json_error_document_in_worktree(tmp_path, monkeypatch, capsys):
    _main, wt = _linked_worktree(tmp_path)
    monkeypatch.chdir(wt)

    assert main(("init", "--json")) == 2
    captured = capsys.readouterr()
    document = C.decode_public_document(captured.out)
    assert document.error is not None
    assert document.error.code == "config-uncommitted"


def _main_tree_snapshot(main_root):
    snapshot = {}
    for path in sorted(main_root.rglob("*")):
        if ".git" in path.relative_to(main_root).parts:
            continue
        if path.is_symlink() or not path.is_file():
            continue
        snapshot[str(path.relative_to(main_root))] = path.read_bytes()
    return snapshot


def test_t2_init_from_main_copies_with_stopgap_and_no_commit_reminder(
        tmp_path, monkeypatch, capsys):
    main_root, wt = _linked_worktree(tmp_path)
    before = _main_tree_snapshot(main_root)
    monkeypatch.chdir(wt)

    assert main(("init", "--from-main", "--agents", "none")) == 0
    captured = capsys.readouterr()
    assert (wt / ".ptest.toml").read_bytes() == (
        main_root / ".ptest.toml").read_bytes()
    assert "temporary stopgap" in captured.out
    assert "Commit these files" not in captured.out
    assert _main_tree_snapshot(main_root) == before


def test_t2_init_from_main_json_has_empty_commit_paths(
        tmp_path, monkeypatch, capsys):
    main_root, wt = _linked_worktree(tmp_path)
    before = _main_tree_snapshot(main_root)
    monkeypatch.chdir(wt)

    assert main(("init", "--from-main", "--agents", "none", "--json")) == 0
    captured = capsys.readouterr()
    document = C.decode_public_document(captured.out)
    assert document.error is None
    assert document.data["commit_paths"] == []
    assert document.data["warnings"]
    assert document.data["warnings"][0]["code"] == "config-uncommitted"
    assert _main_tree_snapshot(main_root) == before


@pytest.mark.parametrize("extra", [("--runner", "pytest"),
                                   ("--child", "api", "--runner", "pytest")])
def test_t2_from_main_rejects_runner_and_child(
        tmp_path, monkeypatch, capsys, extra):
    _main, wt = _linked_worktree(tmp_path)
    monkeypatch.chdir(wt)

    assert main(("init", "--from-main", *extra)) == 2
    err = capsys.readouterr().err
    assert "invalid-config" in err
    assert ("--from-main copies the main checkout's config; it cannot be "
            "combined with --runner or --child") in err
    assert not (wt / ".ptest.toml").exists()


@pytest.mark.parametrize("command", ["register", "plan", "history"])
def test_t2_register_plan_history_json_error_in_worktree(
        tmp_path, monkeypatch, capsys, command):
    _main, wt = _linked_worktree(tmp_path)
    monkeypatch.chdir(wt)

    assert main((command, "--json")) == 2
    captured = capsys.readouterr()
    document = C.decode_public_document(captured.out)
    assert document.error is not None
    assert document.error.code == "config-uncommitted"


def test_t2_where_json_carries_warning_in_worktree(tmp_path, monkeypatch, capsys):
    main_root, wt = _linked_worktree(tmp_path)
    monkeypatch.chdir(wt)

    assert main(("where", "--json")) == 0
    captured = capsys.readouterr()
    document = C.decode_public_document(captured.out)
    assert document.error is None
    assert document.data["warnings"] == [{
        "code": "config-uncommitted",
        "message": document.data["warnings"][0]["message"],
        "paths": [],
    }]
    assert str(main_root / ".ptest.toml") in document.data["warnings"][0]["message"]


def test_t2_where_human_shows_stderr_line_in_worktree(
        tmp_path, monkeypatch, capsys):
    _main, wt = _linked_worktree(tmp_path)
    monkeypatch.chdir(wt)

    assert main(("where",)) == 0
    captured = capsys.readouterr()
    assert "initialized: False" in captured.out
    assert "config-uncommitted:" in captured.err
    assert captured.err.count("config-uncommitted:") == 1


@pytest.mark.parametrize("argv", [("doctor", "--offline"), ("doctor", "--fix")])
def test_t2_doctor_refuses_before_consent_in_worktree(
        tmp_path, monkeypatch, capsys, argv):
    _main, wt = _linked_worktree(tmp_path)
    monkeypatch.chdir(wt)
    monkeypatch.setattr("builtins.input",
                        lambda *args, **kwargs: pytest.fail("doctor prompted"))
    _fail_execute(monkeypatch)

    assert main(argv) == 2
    assert "config-uncommitted" in capsys.readouterr().err


def test_t2_doctor_json_refuses_in_worktree(tmp_path, monkeypatch, capsys):
    _main, wt = _linked_worktree(tmp_path)
    monkeypatch.chdir(wt)
    monkeypatch.setattr("builtins.input",
                        lambda *args, **kwargs: pytest.fail("doctor prompted"))
    _fail_execute(monkeypatch)

    assert main(("doctor", "--json")) == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    document = C.decode_public_document(captured.out)
    assert document.error is not None
    assert document.error.code == "config-uncommitted"


def test_t2_run_warns_once_for_untracked_config(
        tmp_path, monkeypatch, capsys, case):
    root = init_git_repo(tmp_path / "repo", files={"README.md": "x\n"})
    write_ptest_toml(root)
    domain = case.domain()
    monkeypatch.chdir(root)
    calls = _fake_run(monkeypatch)

    assert main(("--fixture-domain", str(domain.root), "tests/test_x.py")) == 0
    assert len(calls) == 1
    captured = capsys.readouterr()
    before, final = split_next(captured.err)
    assert final == "ptest: next: tell-user · .ptest.toml is not committed"
    lines = [line for line in before.splitlines()
             if "not committed" in line]
    assert lines == ["ptest: .ptest.toml is not committed"
                     " — new worktrees won't have it"]


def test_t2_run_warning_quiet_and_committed_and_nongit(
        tmp_path, monkeypatch, capsys, case):
    from ptest import worktree as worktree_api

    root = init_git_repo(tmp_path / "repo", files={"README.md": "x\n"})
    write_ptest_toml(root)
    domain = case.domain()
    monkeypatch.chdir(root)
    _fake_run(monkeypatch)

    assert main(("--fixture-domain", str(domain.root), "-q", "tests/test_x.py")) == 0
    before, final = split_next(capsys.readouterr().err)
    assert "not committed" not in before
    assert final == "ptest: next: tell-user · .ptest.toml is not committed"

    git(root, "add", ".ptest.toml")
    git(root, "commit", "-q", "-m", "config")
    assert main(("--fixture-domain", str(domain.root), "tests/test_x.py")) == 0
    captured = capsys.readouterr()
    assert "not committed" not in captured.err

    plain = tmp_path / "plain"
    plain.mkdir()
    write_ptest_toml(plain)
    monkeypatch.chdir(plain)
    assert main(("--fixture-domain", str(domain.root), "tests/test_x.py")) == 0
    assert "not committed" not in capsys.readouterr().err
    assert worktree_api.uncommitted_config_files(plain) == ()


def test_t2_run_warning_matches_committed_outcome(
        tmp_path, monkeypatch, capfd, case):
    # Real echo runner, deliberately unstubbed: exit status and runner
    # stdout below come from a genuine execution in both states. capfd
    # (not capsys): the echo child writes past python-level capture to
    # the fd. The checkout lives inside the fixture domain so
    # scheduling accepts it.
    domain = case.domain()
    root = init_git_repo(domain.root / "repo", files={"README.md": "x\n"})
    write_ptest_toml(root)
    monkeypatch.chdir(root)

    assert main(("--fixture-domain", str(domain.root), "tests/test_x.py")) == 0
    uncommitted = capfd.readouterr()
    assert "hello" in uncommitted.out
    assert [line for line in uncommitted.err.splitlines()
            if "not committed" in line] != []
    git(root, "add", ".ptest.toml")
    git(root, "commit", "-q", "-m", "config")
    assert main(("--fixture-domain", str(domain.root), "tests/test_x.py")) == 0
    committed = capfd.readouterr()
    assert committed.out == uncommitted.out
    assert [line for line in committed.err.splitlines()
            if "not committed" in line] == []


def test_t2_run_warning_lists_untracked_monorepo_child(
        tmp_path, monkeypatch, capsys, case, monorepo):
    root = init_git_repo(tmp_path / "mono", files={"README.md": "x\n"})
    monorepo(
        {"api": {"kind": "command", "launcher": ("echo",), "args": ("hi",),
                 "full_args": (), "project_id": "ab" * 16},
         "web": {"kind": "command", "launcher": ("echo",), "args": ("hi",),
                 "full_args": (), "project_id": "cd" * 16}},
        parent=root, name=None)
    git(root, "add", ".ptest.toml", "api/.ptest.toml")
    git(root, "commit", "-q", "-m", "partial")
    domain = case.domain()
    monkeypatch.chdir(root)
    calls = _fake_run(monkeypatch)

    assert main(("--fixture-domain", str(domain.root), "web/tests/test_x.py")) == 0
    assert calls
    before, final = split_next(capsys.readouterr().err)
    assert final == "ptest: next: tell-user · .ptest.toml is not committed"
    lines = [line for line in before.splitlines()
             if "not committed" in line]
    assert len(lines) == 1
    assert "web/.ptest.toml" in lines[0]


def test_t2_run_unaffected_when_uncommitted_check_raises(
        tmp_path, monkeypatch, capsys, case):
    from ptest import worktree as worktree_api

    root = init_git_repo(tmp_path / "repo", files={"README.md": "x\n"})
    write_ptest_toml(root)
    domain = case.domain()
    monkeypatch.chdir(root)
    calls = _fake_run(monkeypatch)

    def _boom(_root):
        raise RuntimeError("git is down")

    monkeypatch.setattr(worktree_api, "uncommitted_config_files", _boom)
    assert main(("--fixture-domain", str(domain.root), "tests/test_x.py")) == 0
    assert len(calls) == 1
    assert "not committed" not in capsys.readouterr().err


def test_t2_init_json_commit_paths_lists_config_and_rules(
        tmp_path, monkeypatch, capsys):
    root = init_git_repo(tmp_path / "repo", files={"README.md": "x\n"})
    monkeypatch.chdir(root)

    assert main(("init", "--runner", "pytest", "--agents", "all",
                 "--json")) == 0
    document = C.decode_public_document(capsys.readouterr().out)
    assert document.error is None
    paths = document.data["commit_paths"]
    assert ".ptest.toml" in paths
    assert "docs/ptest-agent.md" in paths
    assert len(paths) > 2
    for rel in paths:
        assert (root / rel).is_file()


def test_t2_init_json_commit_paths_empty_outside_git(
        tmp_path, monkeypatch, capsys):
    # --agents all creates rule files, so [] pins the git_root guard:
    # without it the created rule paths would leak into commit_paths.
    monkeypatch.chdir(tmp_path)

    assert main(("init", "--runner", "pytest", "--agents", "all",
                 "--json")) == 0
    document = C.decode_public_document(capsys.readouterr().out)
    assert document.data["commit_paths"] == []
    assert (tmp_path / ".claude" / "skills" / "ptest" / "SKILL.md").is_file()


def test_t2_doctor_mention_after_offline_grid_for_uncommitted(
        tmp_path, monkeypatch, capsys):
    import socket
    import subprocess

    root = init_git_repo(tmp_path / "repo", files={"README.md": "x\n"})
    write_ptest_toml(root)
    git(root, "add", ".ptest.toml")
    git(root, "commit", "-q", "-m", "config")
    (root / "docs").mkdir()
    (root / "docs" / "ptest-agent.md").write_text(
        "<!-- ptest-agent-rules:start -->\nold\n", encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(socket, "create_connection",
                        lambda *a, **k: pytest.fail("doctor network"))
    # The ls-tree-only gate guards subject behavior (main); fixture
    # git scaffolding runs ungated between phases.
    real_popen = subprocess.Popen

    def _gate():
        _git_only_popen(monkeypatch, "doctor executed a runner")

    def _ungate():
        monkeypatch.setattr(subprocess, "Popen", real_popen)

    _gate()
    assert main(("doctor", "--offline")) == 0
    captured = capsys.readouterr()
    assert "not committed: docs/ptest-agent.md" in captured.out
    assert "commit them on the base branch" in captured.out
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert lines[-1].startswith("not committed:")

    _ungate()
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "rules")
    _gate()
    assert main(("doctor", "--offline")) == 0
    assert "not committed" not in capsys.readouterr().out

    # A new untracked marked rule file keeps the helper non-empty, so
    # the --json absence below is a real assertion (a mere edit of a
    # committed file stays in HEAD's tree and lists nothing).
    from ptest import worktree as worktree_api

    (root / ".claude" / "skills" / "ptest").mkdir(parents=True)
    (root / ".claude" / "skills" / "ptest" / "SKILL.md").write_text(
        "<!-- ptest-agent-rules:start -->\nnew\n", encoding="utf-8")
    assert worktree_api.uncommitted_config_files(
        root, include_agent_rules=True) != ()
    assert main(("doctor", "--offline", "--json")) == 0
    assert "not committed" not in capsys.readouterr().out


def test_t2_doctor_mention_sanitizes_hostile_paths(
        tmp_path, monkeypatch, capsys):
    from ptest import worktree as worktree_module

    root = init_git_repo(tmp_path / "repo", files={"README.md": "x\n"})
    write_ptest_toml(root)
    git(root, "add", ".ptest.toml")
    git(root, "commit", "-q", "-m", "config")
    monkeypatch.chdir(root)
    monkeypatch.setattr(worktree_module, "uncommitted_config_files",
                        lambda *a, **k: ("evil\x85/.ptest.toml",
                                         "bad\u2028/.ptest.toml"))
    _forbid_launch(monkeypatch)

    assert main(("doctor", "--offline")) == 0
    out = capsys.readouterr().out
    assert "not committed:" in out
    assert "\x85" not in out
    assert "\u2028" not in out


def test_where_reports_a_capped_vitest_as_bounded(case, monkeypatch, capsys):
    domain = case.domain()
    root = case.project(domain, kind="vitest")
    package = root / "node_modules" / "vitest" / "package.json"
    package.parent.mkdir(parents=True, exist_ok=True)
    package.write_text('{"name": "vitest", "version": "3.2.6"}', encoding="utf-8")
    project_id = (root / ".ptest.toml").read_text().split('project_id = "', 1)[1].split('"', 1)[0]
    write_ptest_toml(root, kind="vitest", launcher=("node",), args=(), full_args=(),
                     test_roots=("tests",), workers=1, project_id=project_id)
    monkeypatch.chdir(root)

    assert main(("--fixture-domain", str(domain.root), "where", "--json")) == 0
    capability = C.decode_public_document(capsys.readouterr().out).data["capability"]
    assert capability["execution"] == "bounded_native"
    from ptest.adapters import vitest as vitest_adapter
    assert capability["limitations"][0]["message"] == vitest_adapter.VITEST_CAPPED_NOTE


def test_update_parser_accepts_grammar_forms():
    from ptest.cli import ParsedArgs

    assert parse_argv(("update",)) == ParsedArgs(command="update")
    assert parse_argv(("update", "--check")) == ParsedArgs(
        command="update", update_check=True)
    assert parse_argv(("update", "--version", "0.3.8")) == ParsedArgs(
        command="update", update_version="0.3.8")
    assert parse_argv(("update", "--json")) == ParsedArgs(
        command="update", json=True)
    assert parse_argv(("update", "--check", "--json")) == ParsedArgs(
        command="update", update_check=True, json=True)
    assert parse_argv(("upgrade", "--check")) == ParsedArgs(
        command="update", update_check=True)


@pytest.mark.parametrize("argv", [
    ("update", "--check", "--check"),
    ("update", "--json", "--json"),
    ("update", "--version", "0.3.8", "--version", "0.3.9"),
])
def test_update_parser_rejects_repeated_flags(argv):
    with pytest.raises(C.Problem) as excinfo:
        parse_argv(argv)
    assert excinfo.value.code == "invalid-config"
    assert excinfo.value.message == "option cannot be repeated"


def test_update_parser_rejects_check_with_version():
    with pytest.raises(C.Problem) as excinfo:
        parse_argv(("update", "--check", "--version", "0.3.8"))
    assert excinfo.value.code == "invalid-config"
    assert excinfo.value.message == "--check and --version cannot be combined"


def test_update_parser_rejects_missing_version_value():
    with pytest.raises(C.Problem) as excinfo:
        parse_argv(("update", "--version"))
    assert excinfo.value.code == "invalid-config"
    assert excinfo.value.message == "--version must be a release number like 0.3.7"


@pytest.mark.parametrize("hostile", [
    "1.2", "v1.2.3", "../1.2.3", "1.2.3/x", "1.2.3\n", "--check",
])
def test_update_parser_rejects_hostile_version(hostile):
    with pytest.raises(C.Problem) as excinfo:
        parse_argv(("update", "--version", hostile))
    assert excinfo.value.code == "invalid-config"
    assert excinfo.value.message == "--version must be a release number like 0.3.7"


def test_update_parser_rejects_unknown_option():
    with pytest.raises(C.Problem) as excinfo:
        parse_argv(("update", "--bogus"))
    assert excinfo.value.code == "invalid-config"
    assert excinfo.value.message == "unknown inspection option"


def test_release_parser_accepts_grammar_forms():
    from ptest.cli import ParsedArgs

    run_id = "ab" * 16
    assert parse_argv(("release", run_id)) == ParsedArgs(
        command="release", release_run_id=run_id)
    assert parse_argv(("release", run_id, "--force")) == ParsedArgs(
        command="release", release_run_id=run_id, release_force=True)
    assert parse_argv(("release", "--force", run_id)) == ParsedArgs(
        command="release", release_run_id=run_id, release_force=True)


def test_release_parser_rejects_repeated_force():
    with pytest.raises(C.Problem) as excinfo:
        parse_argv(("release", "ab" * 16, "--force", "--force"))
    assert excinfo.value.code == "invalid-config"
    assert excinfo.value.message == "option cannot be repeated"


@pytest.mark.parametrize("argv", [
    ("release",),
    ("release", "xyz"),
    ("release", "AB" + "0" * 30),
    ("release", "a" * 31),
    ("release", "ab" * 16, "extra"),
    ("release", "ab" * 16, "--json"),
    ("release", "ab" * 16, "--bogus"),
])
def test_release_parser_rejects_bad_run_id_and_options(argv):
    with pytest.raises(C.Problem) as excinfo:
        parse_argv(argv)
    assert excinfo.value.code == "invalid-config"


def test_config_upgrade_notice_appears_once_per_version(case, monkeypatch, capsys):
    from ptest import doctor_fix

    domain = case.domain()
    root = case.project(domain, kind="command")
    monkeypatch.chdir(root)
    calls = []
    monkeypatch.setattr(doctor_fix, "plan_all",
                        lambda root, resolution, **kwargs: (
                            calls.append(kwargs), type("Plan", (), {"change_count": 2})())[1])
    run = ("--fixture-domain", str(domain.root), "--full")
    notice = "can improve this config (2 changes) — run ptest doctor --fix"

    main(run)
    assert notice in capsys.readouterr().err
    # Drafts for gitignored files follow the working tree, not the version.
    assert calls == [{"tree_drafts": False}]
    main(run)
    assert notice not in capsys.readouterr().err
    monkeypatch.setattr(C, "PTEST_VERSION", "99.0.0")
    main(("-q",) + run)
    assert notice not in capsys.readouterr().err
    monkeypatch.setattr(C, "PTEST_VERSION", "99.0.1")
    main(run)
    assert "ptest 99.0.1 can improve this config" in capsys.readouterr().err
