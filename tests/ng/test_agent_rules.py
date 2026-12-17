"""Repository-local coding-agent rule installation."""
from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path

import pytest

from ptest.agent_rules import _legacy_provider_text, apply, preview


def test_exact_released_template_upgrades_to_front_matter_format(tmp_path):
    target = tmp_path / ".claude" / "skills" / "ptest"
    target.mkdir(parents=True)
    legacy = _legacy_provider_text("claude")
    assert b"---" not in legacy
    (target / "SKILL.md").write_bytes(legacy)

    result = apply(tmp_path, agents=("claude",))

    assert result.changed is True
    text = (target / "SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---\nname: ptest\n")
    assert "docs/ptest-agent.md" in text


def test_obsolete_codex_skill_path_is_ignored_and_preserved(tmp_path):
    """The removed `.codex` location is neither read nor written."""
    legacy_dir = tmp_path / ".codex" / "skills" / "ptest"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "SKILL.md").write_text("user-owned codex skill\n", encoding="utf-8")

    result = apply(tmp_path, agents=("codex",))

    assert result.changed is True
    assert (legacy_dir / "SKILL.md").read_text() == "user-owned codex skill\n"
    assert all(".codex/skills/ptest/SKILL.md" not in action
               for action in result.actions)
from ptest.contracts import Problem

FAST_FORWARD_GATE_RULE = (
    "If a merge is fast-forward and the exact tip commit already passed the "
    "required ptest gate, do not rerun ptest solely because of the merge. A "
    "merge commit, new changes, or an untested tip still requires the "
    "applicable ptest gate."
)


def test_preview_is_read_only_and_lists_agent_targets(tmp_path):
    plan = preview(tmp_path)

    assert plan.actions == (
        "create docs/ptest-agent.md",
        "create AGENTS.md",
    )
    assert not (tmp_path / "docs").exists()
    assert not (tmp_path / "AGENTS.md").exists()


def test_apply_preserves_existing_agent_files_and_is_idempotent(tmp_path):
    (tmp_path / "AGENTS.md").write_text("# Existing rules\n", encoding="utf-8")
    (tmp_path / "CLAUDE.md").write_text("# Existing Claude rules\n", encoding="utf-8")

    first = apply(tmp_path)
    second = apply(tmp_path)

    assert first.changed is True
    assert second.changed is False
    guide = (tmp_path / "docs" / "ptest-agent.md").read_text(encoding="utf-8")
    assert "Reuse expensive server/schema setup once per run or worker" in guide
    assert "never globally flush caches" in guide
    assert "ptest --full" in guide
    assert "repository root" in guide
    assert "ptest <project>/" in guide
    assert "api/" not in guide
    assert "--again" in guide
    assert "## Exit codes" not in guide
    assert "`ptest: next:` action" in guide
    assert FAST_FORWARD_GATE_RULE not in guide
    assert "graphify" not in guide
    agents = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert agents.startswith("# Existing rules\n")
    assert agents.count("ptest-agent-rules:start") == 1
    claude = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
    assert claude.startswith("# Existing Claude rules\n")
    assert claude.count("@docs/ptest-agent.md") == 1


def test_apply_rejects_agent_symlink_without_creating_any_rules(tmp_path):
    outside = tmp_path.parent / "outside-agent-rules.md"
    outside.write_text("outside\n", encoding="utf-8")
    (tmp_path / "AGENTS.md").symlink_to(outside)

    with pytest.raises(Problem, match="symlink"):
        apply(tmp_path)

    assert not (tmp_path / "docs").exists()
    assert outside.read_text(encoding="utf-8") == "outside\n"


def test_apply_supports_only_the_in_repo_agents_to_claude_alias(tmp_path):
    claude = tmp_path / "CLAUDE.md"
    claude.write_text("# Shared rules\n", encoding="utf-8")
    (tmp_path / "AGENTS.md").symlink_to("CLAUDE.md")

    result = apply(tmp_path)

    assert result.changed is True
    assert (tmp_path / "AGENTS.md").is_symlink()
    assert (tmp_path / "CLAUDE.md").read_text(encoding="utf-8").count(
        "ptest-agent-rules:start") == 1


def test_apply_rejects_malformed_managed_block_without_touching_existing_text(tmp_path):
    target = tmp_path / "AGENTS.md"
    original = "# Existing\n<!-- ptest-agent-rules:start -->\n"
    target.write_text(original, encoding="utf-8")

    with pytest.raises(Problem, match="malformed"):
        apply(tmp_path)

    assert target.read_text(encoding="utf-8") == original
    assert not (tmp_path / "docs").exists()


def test_provider_skill_preview_and_apply_are_repository_local_and_idempotent(tmp_path):
    plan = preview(tmp_path, agents=("codex", "opencode"))

    assert "create .agents/skills/ptest/SKILL.md" in plan.actions
    assert "create .opencode/skills/ptest/SKILL.md" in plan.actions
    assert not (tmp_path / ".agents").exists()

    result = apply(tmp_path, agents=("codex", "opencode"))
    repeat = apply(tmp_path, agents=("codex", "opencode"))

    assert result.changed is True
    assert repeat.changed is False
    assert "docs/ptest-agent.md" in (
        tmp_path / ".agents/skills/ptest/SKILL.md").read_text()
    assert not (tmp_path.parent / ".agents").exists()


def test_provider_skill_conflict_is_rejected_before_any_rules_write(tmp_path):
    target = tmp_path / ".claude" / "skills" / "ptest"
    target.mkdir(parents=True)
    (target / "SKILL.md").write_text("user skill\n", encoding="utf-8")

    with pytest.raises(Problem, match="already exists"):
        apply(tmp_path, agents=("claude",))

    assert not (tmp_path / "docs").exists()
    assert not (tmp_path / "AGENTS.md").exists()


def test_repository_guide_states_assessment_only_authority():
    """Repair authority must never be inferred from a doctor or prompt request."""
    from importlib.resources import files

    guide = files("ptest").joinpath(
        "resources", "repository-agent-guide.md").read_text(encoding="utf-8")
    flat = " ".join(guide.split())
    assert "assessment authority only" in guide
    assert "separate user instruction" in guide
    assert FAST_FORWARD_GATE_RULE not in guide
    assert "graphify" not in guide
    assert "one initial call per model-assessed item" in flat
    assert "one bounded verification for each valid reply" in flat
    assert "ptest --full" in guide
    assert "--again" in guide
    for section in ("## The loop", "## Monorepo",
                    "## Reading ptest output",
                    "## Test-quality rules", "## Reporting"):
        assert section in guide
    assert "`ptest doctor --offline` is static and sends nothing" in flat
    assert "It uses requested models Codex `gpt-6-sol` and Claude `opus` by default" in flat
    assert "Timing, selection, and parallel-execution items use ptest's own facts" in flat
    assert "omitted decisive callers or failure paths remain unknown" in flat
    assert len(guide.splitlines()) <= 60


def test_local_repair_guide_has_no_repo_internal_workflow():
    from importlib.resources import files

    guide = files("ptest").joinpath(
        "resources", "agent-guide.md").read_text(encoding="utf-8")
    assert FAST_FORWARD_GATE_RULE not in guide
    assert "graphify" not in guide
    assert "run the scoped `ptest` command" in guide
    assert "run one `ptest --full` final gate" in guide


def test_provider_skill_unsafe_parent_is_rejected_before_any_rules_write(tmp_path):
    provider = tmp_path / ".agents"
    provider.mkdir(mode=0o777)
    provider.chmod(0o777)

    with pytest.raises(Problem, match="unsafe"):
        apply(tmp_path, agents=("codex",))

    assert not (tmp_path / "docs").exists()
    assert not (tmp_path / "AGENTS.md").exists()


def test_init_skill_targets_use_canonical_paths_with_front_matter(tmp_path, monkeypatch):
    from ptest.cli import main

    monkeypatch.chdir(tmp_path)
    assert main(("init", "--runner", "pytest", "--agents", "codex,claude")) == 0
    for directory in (".agents", ".claude"):
        text = (tmp_path / directory / "skills/ptest/SKILL.md").read_text()
        assert text.startswith("---\nname: ptest\n")
        assert "description:" in text.split("---", 2)[1]
    assert not (tmp_path / ".codex/skills/ptest/SKILL.md").exists()


def test_every_generated_skill_has_valid_front_matter_and_root_paths(tmp_path):
    result = apply(tmp_path, agents=("claude", "codex", "opencode", "gemini"))

    assert result.changed is True
    seen = set()
    for relative in (".claude/skills/ptest/SKILL.md",
                     ".agents/skills/ptest/SKILL.md",
                     ".opencode/skills/ptest/SKILL.md",
                     ".gemini/skills/ptest/SKILL.md"):
        text = (tmp_path / relative).read_text(encoding="utf-8")
        head = text.split("---", 2)[1]
        assert "name: ptest" in head
        assert "description:" in head
        description = next(line for line in head.splitlines()
                           if line.startswith("description:"))
        assert len(description.split(":", 1)[1].strip()) > 0
        assert "docs/ptest-agent.md" in text
        assert "run tests only through `ptest` from the repository root" in text.lower()
        seen.add(text)
    assert len(seen) >= 2




def test_edited_skill_conflicts_before_any_rules_write(tmp_path):
    target = tmp_path / ".claude" / "skills" / "ptest"
    target.mkdir(parents=True)
    (target / "SKILL.md").write_text("# custom skill\n", encoding="utf-8")

    with pytest.raises(Problem, match="already exists"):
        apply(tmp_path, agents=("claude",))

    assert not (tmp_path / "docs").exists()
    assert not (tmp_path / "AGENTS.md").exists()
    assert (target / "SKILL.md").read_text(encoding="utf-8") == "# custom skill\n"








def test_mid_write_failure_rolls_back_owned_guidance(tmp_path, monkeypatch):
    import ptest.agent_rules as rules_module

    real_create = rules_module._create_leaf
    calls = []

    def failing_create(parent_fd, name, data, **kwargs):
        calls.append(name)
        if len(calls) >= 3:
            raise Problem(code="state-unavailable", message="injected write failure",
                          phase="agent-rules")
        return real_create(parent_fd, name, data, **kwargs)

    monkeypatch.setattr(rules_module, "_create_leaf", failing_create)

    with pytest.raises(Problem, match="injected write failure"):
        apply(tmp_path, agents=("claude",))

    assert not (tmp_path / "docs").exists()
    assert not (tmp_path / "AGENTS.md").exists()
    assert not (tmp_path / ".claude").exists()


def test_rollback_never_overwrites_a_concurrent_edit(tmp_path, monkeypatch):
    import ptest.agent_rules as rules_module

    (tmp_path / "AGENTS.md").write_text("# Existing rules\n", encoding="utf-8")
    real_create = rules_module._create_leaf

    def clobbering_create(parent_fd, name, data, **kwargs):
        if name == "SKILL.md":
            # A concurrent editor lands between our recorded AGENTS.md
            # update and this failure; rollback must leave it alone.
            (tmp_path / "AGENTS.md").write_text(
                "concurrent editor content\n", encoding="utf-8")
            raise Problem(code="state-unavailable", message="injected late failure",
                          phase="agent-rules")
        return real_create(parent_fd, name, data, **kwargs)

    monkeypatch.setattr(rules_module, "_create_leaf", clobbering_create)

    with pytest.raises(Problem, match="restor"):
        apply(tmp_path, agents=("claude",))

    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == "concurrent editor content\n"
    assert not (tmp_path / "docs").exists()
    assert not (tmp_path / ".claude").exists()


def test_rollback_leaves_same_byte_created_file_replacement(tmp_path, monkeypatch):
    import ptest.agent_rules as rules_module

    real_create = rules_module._create_leaf

    def swapping_create(parent_fd, name, data, **kwargs):
        if name == "SKILL.md":
            # A concurrent process replaces the created guide with a new
            # file holding the identical public bytes; rollback must leave
            # the replacement alone instead of deleting it.
            guide = tmp_path / "docs" / "ptest-agent.md"
            payload = guide.read_bytes()
            guide.unlink()
            guide.write_bytes(payload)
            raise Problem(code="state-unavailable", message="injected late failure",
                          phase="agent-rules")
        return real_create(parent_fd, name, data, **kwargs)

    monkeypatch.setattr(rules_module, "_create_leaf", swapping_create)

    with pytest.raises(Problem, match="restor"):
        apply(tmp_path, agents=("claude",))

    guide = tmp_path / "docs" / "ptest-agent.md"
    assert guide.is_file()
    assert b"ptest --full" in guide.read_bytes()


def test_rollback_leaves_same_byte_updated_file_replacement(tmp_path, monkeypatch):
    import ptest.agent_rules as rules_module

    (tmp_path / "AGENTS.md").write_text("# Existing rules\n", encoding="utf-8")
    real_create = rules_module._create_leaf

    def swapping_create(parent_fd, name, data, **kwargs):
        if name == "SKILL.md":
            # Same-byte replacement of the updated file under a new inode;
            # rollback must not restore over it.
            target = tmp_path / "AGENTS.md"
            payload = target.read_bytes()
            target.unlink()
            target.write_bytes(payload)
            raise Problem(code="state-unavailable", message="injected late failure",
                          phase="agent-rules")
        return real_create(parent_fd, name, data, **kwargs)

    monkeypatch.setattr(rules_module, "_create_leaf", swapping_create)

    with pytest.raises(Problem, match="restor"):
        apply(tmp_path, agents=("claude",))

    content = (tmp_path / "AGENTS.md").read_bytes()
    assert b"ptest-agent-rules:start" in content
    assert b"# Existing rules" in content


def test_rollback_leaves_raced_concurrent_directory(tmp_path, monkeypatch):
    import ptest.agent_rules as rules_module

    real_mkdir = os.mkdir
    real_create = rules_module._create_leaf

    def racing_mkdir(path, *args, **kwargs):
        # A concurrent creator wins the race: the directory already exists
        # when our own mkdir runs, so it is foreign and must survive.
        try:
            real_mkdir(path, *args, **kwargs)
        except FileExistsError:
            pass
        return real_mkdir(path, *args, **kwargs)

    def failing_create(parent_fd, name, data, **kwargs):
        if name == "SKILL.md":
            raise Problem(code="state-unavailable", message="injected late failure",
                          phase="agent-rules")
        return real_create(parent_fd, name, data, **kwargs)

    monkeypatch.setattr(os, "mkdir", racing_mkdir)
    monkeypatch.setattr(rules_module, "_create_leaf", failing_create)

    with pytest.raises(Problem):
        apply(tmp_path, agents=("claude",))

    assert (tmp_path / "docs").is_dir()
    assert (tmp_path / ".claude").is_dir()


def test_ancestor_substitution_cannot_redirect_replace(tmp_path, monkeypatch):
    from ptest import agent_rules

    chain = tmp_path / ".agents" / "skills" / "ptest"
    chain.mkdir(parents=True)
    leaf = chain / "SKILL.md"
    leaf.write_text("original\n", encoding="utf-8")
    outside = tmp_path.parent / "outside-ancestor-target"
    outside.mkdir(exist_ok=True)
    real_open = os.open
    swapped: list[bool] = []

    def sneaky_open(path, flags, *args, **kwargs):
        text = os.fspath(path) if isinstance(path, (str, os.PathLike)) else None
        if (not swapped and (flags & os.O_DIRECTORY)
                and (text == str(chain) or text == ".agents")):
            shutil.rmtree(tmp_path / ".agents")
            (tmp_path / ".agents").symlink_to(outside)
            swapped.append(True)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", sneaky_open)

    with pytest.raises(Problem, match="unsafe"):
        agent_rules._replace(tmp_path, leaf, "new content\n", mode=0o644)

    assert swapped == [True]
    assert not (outside / "SKILL.md").exists()
    assert not any(outside.iterdir())


def test_symlink_before_chmod_does_not_change_external_mode(tmp_path, monkeypatch):
    secret = tmp_path.parent / "outside-mode-target"
    secret.write_text("secret\n", encoding="utf-8")
    secret.chmod(0o644)
    target = tmp_path / "AGENTS.md"
    target.write_text("# Existing rules\n", encoding="utf-8")
    target.chmod(0o600)
    real_chmod = os.chmod
    swapped: list[bool] = []

    def sneaky_chmod(path, mode, *args, **kwargs):
        if not swapped and Path(path).name == "AGENTS.md":
            target.unlink()
            target.symlink_to(secret)
            swapped.append(True)
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", sneaky_chmod)

    result = apply(tmp_path)

    assert result.changed is True
    assert stat.S_IMODE(secret.stat().st_mode) == 0o644
    assert secret.read_text(encoding="utf-8") == "secret\n"


def test_fchmod_failure_during_update_leaves_original_intact(tmp_path, monkeypatch):
    import errno

    target = tmp_path / "AGENTS.md"
    original = "# Existing rules\n"
    target.write_text(original, encoding="utf-8")
    target.chmod(0o600)
    real_fchmod = os.fchmod
    failed: list[bool] = []

    def failing_fchmod(fd, mode, *args, **kwargs):
        if not failed and not stat.S_ISDIR(os.fstat(fd).st_mode):
            failed.append(True)
            raise OSError(errno.EIO, "injected fchmod failure")
        return real_fchmod(fd, mode, *args, **kwargs)

    monkeypatch.setattr(os, "fchmod", failing_fchmod)

    with pytest.raises(OSError, match="injected fchmod failure"):
        apply(tmp_path)

    assert failed == [True]
    assert target.read_text(encoding="utf-8") == original
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert not (tmp_path / "docs").exists()


def test_rollback_leaves_file_swapped_between_read_and_replace(tmp_path, monkeypatch):
    import ptest.agent_rules as rules_module

    (tmp_path / "AGENTS.md").write_text("# Existing rules\n", encoding="utf-8")
    real_current = rules_module._current_file
    real_create = rules_module._create_leaf

    def swapping_current(root, parts):
        current, identity = real_current(root, parts)
        if parts[-1] == "AGENTS.md":
            # A concurrent replacement lands after the ownership read but
            # before rollback publishes the restoration; it must survive.
            target = tmp_path / "AGENTS.md"
            target.unlink()
            target.write_bytes(b"attacker rewrite\n")
        return current, identity

    def failing_create(parent_fd, name, data, **kwargs):
        if name == "SKILL.md":
            raise Problem(code="state-unavailable", message="injected late failure",
                          phase="agent-rules")
        return real_create(parent_fd, name, data, **kwargs)

    monkeypatch.setattr(rules_module, "_current_file", swapping_current)
    monkeypatch.setattr(rules_module, "_create_leaf", failing_create)

    with pytest.raises(Problem, match="restor"):
        apply(tmp_path, agents=("claude",))

    assert (tmp_path / "AGENTS.md").read_bytes() == b"attacker rewrite\n"
    assert not (tmp_path / "docs").exists()
    assert not (tmp_path / ".claude").exists()


def test_fsync_failure_during_update_leaves_original_intact(tmp_path, monkeypatch):
    import errno

    import ptest.agent_rules as rules_module

    target = tmp_path / "AGENTS.md"
    original = "# Existing rules\n"
    target.write_text(original, encoding="utf-8")
    target.chmod(0o600)
    guide = tmp_path / "docs" / "ptest-agent.md"
    guide.parent.mkdir(parents=True)
    guide.write_bytes(rules_module._guide())
    real_fsync = os.fsync
    failed: list[bool] = []

    def failing_fsync(fd, *args, **kwargs):
        if not failed and not stat.S_ISDIR(os.fstat(fd).st_mode):
            failed.append(True)
            raise OSError(errno.EIO, "injected fsync failure")
        return real_fsync(fd, *args, **kwargs)

    monkeypatch.setattr(os, "fsync", failing_fsync)

    with pytest.raises(OSError, match="injected fsync failure"):
        apply(tmp_path)

    assert failed == [True]
    assert target.read_text(encoding="utf-8") == original
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    leftovers = [name for name in os.listdir(tmp_path)
                 if name.startswith(".AGENTS.md.ptest-")]
    assert leftovers == []


def test_rollback_leaves_same_byte_file_swapped_between_read_and_replace(
        tmp_path, monkeypatch):
    import ptest.agent_rules as rules_module

    (tmp_path / "AGENTS.md").write_text("# Existing rules\n", encoding="utf-8")
    real_current = rules_module._current_file
    real_create = rules_module._create_leaf

    def swapping_current(root, parts):
        current, identity = real_current(root, parts)
        if parts[-1] == "AGENTS.md":
            # A concurrent replacement lands after the ownership read but
            # before rollback publishes the restoration, holding the
            # identical bytes under a new inode; it must survive.
            target = tmp_path / "AGENTS.md"
            payload = target.read_bytes()
            target.unlink()
            target.write_bytes(payload)
        return current, identity

    def failing_create(parent_fd, name, data, **kwargs):
        if name == "SKILL.md":
            raise Problem(code="state-unavailable", message="injected late failure",
                          phase="agent-rules")
        return real_create(parent_fd, name, data, **kwargs)

    monkeypatch.setattr(rules_module, "_current_file", swapping_current)
    monkeypatch.setattr(rules_module, "_create_leaf", failing_create)

    with pytest.raises(Problem, match="restor"):
        apply(tmp_path, agents=("claude",))

    content = (tmp_path / "AGENTS.md").read_bytes()
    assert b"ptest-agent-rules:start" in content
    assert b"# Existing rules" in content
    assert not (tmp_path / "docs").exists()
    assert not (tmp_path / ".claude").exists()




def test_generated_skill_names_the_loop_without_duplicated_guidance(tmp_path):
    """New skill contract: short loop plus the five-command table only."""
    result = apply(tmp_path, agents=("claude", "codex", "opencode", "gemini"))

    assert result.changed is True
    for relative in (".claude/skills/ptest/SKILL.md",
                     ".agents/skills/ptest/SKILL.md",
                     ".opencode/skills/ptest/SKILL.md",
                     ".gemini/skills/ptest/SKILL.md"):
        text = (tmp_path / relative).read_text(encoding="utf-8")
        assert text.startswith("---\nname: ptest\n")
        head = text.split("---", 2)[1]
        assert "description:" in head
        body = text.split("---", 2)[2].strip("\n").splitlines()
        assert len(body) <= 15
        # The loop: bare ptest after each edit, then the five commands.
        assert "After each edit run bare `ptest` (no project name)" in text
        assert "`ptest`" in text
        assert "`ptest <folder>`" in text
        assert "`ptest <file>`" in text
        assert "`ptest --full <folder>`" in text
        assert "ptest --full" in text
        # Old command-model wording is gone from the shipped skill.
        assert "no baseline or coverage needed" not in text
        assert "`ptest api` runs ALL of api" not in text
        assert "--changed" not in text
        assert "baseline" not in text.lower()
        assert "coverage" not in text.lower()
        # The three never-rules.
        assert "Never invoke pytest, vitest, jest, or npm test directly" in text
        assert "Never cd into a child" in text
        assert "Never rerun the same `ptest --full` without a change" in text
        assert "docs/ptest-agent.md" in text
        assert "output" in text.lower()
        assert "run tests only through `ptest` from the repository root" in text.lower()
        # Merge/graphify guidance lives only in the guide, never in skills.
        assert "graphify" not in text
        assert "fast-forward" not in text


def test_skill_description_fires_on_test_and_code_intents(tmp_path):
    """Each provider frontmatter must trigger on test/code intents."""
    result = apply(tmp_path, agents=("claude", "codex", "opencode", "gemini"))

    assert result.changed is True
    for relative in (".claude/skills/ptest/SKILL.md",
                     ".agents/skills/ptest/SKILL.md",
                     ".opencode/skills/ptest/SKILL.md",
                     ".gemini/skills/ptest/SKILL.md"):
        text = (tmp_path / relative).read_text(encoding="utf-8")
        head = text.split("---", 2)[1]
        description = next(line for line in head.splitlines()
                           if line.startswith("description:")).lower()
        for token in ("run", "add", "change", "verif", "test",
                      "code", "pytest", "vitest", "jest", "npm test"):
            assert token in description, (relative, token)


def test_previous_managed_skill_upgrades_in_place(tmp_path):
    from ptest.agent_rules import _previous_provider_text, _provider_text

    target = tmp_path / ".claude" / "skills" / "ptest"
    target.mkdir(parents=True)
    previous = _previous_provider_text("claude")
    assert b"graphify" in previous
    (target / "SKILL.md").write_bytes(previous)

    plan = preview(tmp_path, agents=("claude",))
    assert "update .claude/skills/ptest/SKILL.md" in plan.actions

    result = apply(tmp_path, agents=("claude",))

    assert result.changed is True
    assert (target / "SKILL.md").read_bytes() == _provider_text("claude")
    assert ("updated", ".claude/skills/ptest/SKILL.md") in [
        (item.action, item.target) for item in result.details]
    repeat = apply(tmp_path, agents=("claude",))
    assert repeat.changed is False


def test_pre_gate_managed_skill_upgrades_in_place(tmp_path):
    """The long skill shipped before the fast-forward-gate lines upgrades too.

    Exact bytes of ``8cd2b54:src/ptest/agent_rules.py`` `_provider_text`
    ("claude"): the long template without the merge-gate/graph tail.
    """
    from ptest.agent_rules import _provider_text

    target = tmp_path / ".claude" / "skills" / "ptest"
    target.mkdir(parents=True)
    pre_gate = (
        "---\n"
        "name: ptest\n"
        "description: Coordinate repository testing through ptest from the repository root.\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "Before running or changing tests, read the repository-root guide\n"
        "`docs/ptest-agent.md`. That path is relative to the repository root,\n"
        "not to this skill directory.\n"
        "\n"
        "Run every test command through `ptest` from the repository root (the\n"
        "directory containing the root `.ptest.toml`). Never invoke pytest,\n"
        "Vitest, or another runner directly.\n"
        "\n"
        "During iteration run the smallest relevant scope, such as\n"
        "`ptest tests/<chosen-test>.py`. In a monorepo, prefix the scope with\n"
        "its declared child, such as `ptest api/tests/<chosen-test>.py`; child\n"
        "`.ptest.toml` files remain authoritative. Run the root full gate\n"
        "`ptest --full` once after the integrated change.\n"
    ).encode("utf-8")
    (target / "SKILL.md").write_bytes(pre_gate)

    plan = preview(tmp_path, agents=("claude",))
    assert "update .claude/skills/ptest/SKILL.md" in plan.actions

    result = apply(tmp_path, agents=("claude",))

    assert result.changed is True
    assert (target / "SKILL.md").read_bytes() == _provider_text("claude")


def test_changed_loop_managed_skill_upgrades_in_place(tmp_path):
    """The short `--changed`-loop skill shipped at c183837 upgrades too.

    Exact bytes of ``c183837:src/ptest/agent_rules.py`` `_provider_text`
    ("claude"): the short pointer naming the `--changed` default loop,
    before the agent-docs rewrite. Real-world twin: repos initialised by
    ptest between c183837 and the rewrite hold exactly these bytes and
    `ptest init` must upgrade them in place, not raise already-exists.
    """
    from ptest.agent_rules import _provider_text

    target = tmp_path / ".claude" / "skills" / "ptest"
    target.mkdir(parents=True)
    changed_loop = (
        "---\n"
        "name: ptest\n"
        "description: Coordinate repository testing through ptest from the repository root.\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "Before running or changing tests, read `docs/ptest-agent.md` (relative to the repository root).\n"
        "Run tests only through `ptest` from the repository root; after each edit run `ptest --changed`.\n"
    ).encode("utf-8")
    (target / "SKILL.md").write_bytes(changed_loop)

    plan = preview(tmp_path, agents=("claude",))
    assert "update .claude/skills/ptest/SKILL.md" in plan.actions

    result = apply(tmp_path, agents=("claude",))

    assert result.changed is True
    assert (target / "SKILL.md").read_bytes() == _provider_text("claude")


def test_pre_graph_managed_skill_upgrades_in_place(tmp_path):
    """The changed-tests-loop skill shipped at 5467c52 upgrades too.

    Exact bytes of ``5467c52:src/ptest/agent_rules.py`` `_provider_text`
    ("claude"): the loop line naming the changed-tests default, before the
    graph-selection default loop. Repos initialised between 5467c52 and the
    flip hold exactly these bytes and `ptest init` must upgrade them in
    place, not raise already-exists.
    """
    from ptest.agent_rules import _pre_graph_provider_text, _provider_text

    target = tmp_path / ".claude" / "skills" / "ptest"
    target.mkdir(parents=True)
    pre_graph = (
        "---\n"
        "name: ptest\n"
        "description: Run, add, change, or verify tests or code in this repo through ptest; pytest, vitest, and npm test intents go through ptest from the repository root.\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "The loop: `ptest` after each edit runs the changed tests; `ptest <path>` runs one test file; `ptest --full` once before handoff runs the integrated gate.\n"
        "Run tests only through `ptest` from the repository root. Never invoke pytest, vitest, or npm test directly. Never cd into a child directory. Never rerun `ptest --full` without a change.\n"
        "Read `docs/ptest-agent.md` (relative to the repository root) for what each ptest output means.\n"
    ).encode("utf-8")
    assert _pre_graph_provider_text("claude") == pre_graph
    (target / "SKILL.md").write_bytes(pre_graph)

    plan = preview(tmp_path, agents=("claude",))
    assert "update .claude/skills/ptest/SKILL.md" in plan.actions

    result = apply(tmp_path, agents=("claude",))

    assert result.changed is True
    assert (target / "SKILL.md").read_bytes() == _provider_text("claude")


def test_pre_green_managed_skill_upgrades_in_place(tmp_path):
    """The branch-base skill upgrades to the last-green-run wording too.

    Exact bytes of the previous `_provider_text` ("claude"): the loop
    line naming the branch-base diff, before the last-green-run
    reference. Repos holding exactly these bytes must upgrade in place,
    not raise already-exists.
    """
    from ptest.agent_rules import _pre_green_provider_text, _provider_text

    target = tmp_path / ".claude" / "skills" / "ptest"
    target.mkdir(parents=True)
    pre_green = (
        "---\n"
        "name: ptest\n"
        "description: Run, add, change, or verify tests or code in this repo through ptest; pytest, vitest, and npm test intents go through ptest from the repository root.\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "`ptest` after each edit runs the tests your change reaches (git diff vs the branch base; no baseline or coverage needed); `ptest <path>` runs one test file; `ptest --full` once before handoff runs the integrated gate.\n"
        "Run tests only through `ptest` from the repository root. Never invoke pytest, vitest, or npm test directly. Never cd into a child directory. Never rerun `ptest --full` without a change.\n"
        "Read `docs/ptest-agent.md` (relative to the repository root) for what each ptest output means.\n"
    ).encode("utf-8")
    assert _pre_green_provider_text("claude") == pre_green
    (target / "SKILL.md").write_bytes(pre_green)

    plan = preview(tmp_path, agents=("claude",))
    assert "update .claude/skills/ptest/SKILL.md" in plan.actions

    result = apply(tmp_path, agents=("claude",))

    assert result.changed is True
    assert (target / "SKILL.md").read_bytes() == _provider_text("claude")


def test_five_command_managed_skill_upgrades_in_place(tmp_path):
    """The 0.3.2 loop-hint skill upgrades to the five-command table.

    Twin: repos initialised by ptest 0.3.2 hold exactly these bytes and
    `ptest init` must upgrade them in place, not raise already-exists.
    The user-edited half is ``test_edited_skill_conflicts_before_any_rules_write``.
    """
    from ptest.agent_rules import (_pre_five_command_provider_text,
                                   _provider_text)

    target = tmp_path / ".claude" / "skills" / "ptest"
    target.mkdir(parents=True)
    old = _pre_five_command_provider_text("claude")
    assert b"`ptest api` runs ALL of api" in old
    (target / "SKILL.md").write_bytes(old)

    plan = preview(tmp_path, agents=("claude",))
    assert "update .claude/skills/ptest/SKILL.md" in plan.actions

    result = apply(tmp_path, agents=("claude",))

    assert result.changed is True
    assert (target / "SKILL.md").read_bytes() == _provider_text("claude")


def test_previous_hashes_cover_five_command_guide():
    """The 0.3.2 guide upgrades instead of conflicting.

    ``5fd9544b...`` is the sha256 of the guide as shipped at 0.3.2
    (last-green-run reference, baseline/coverage wording).
    """
    import ptest.agent_rules as rules_module

    assert "5fd9544b2fbbb648cd32e51a820c57231dd2ff7e840314923e359724ca304aa5" in rules_module._PREVIOUS_GUIDE_SHA256S


def test_every_shipped_skill_version_recognised_as_managed():
    """Every skill template ever shipped must upgrade, not conflict.

    Renders `_provider_text` of every commit that changed
    ``src/ptest/agent_rules.py`` (via `git show` + exec of the template
    functions in isolation) and requires each version, for every
    provider, to be byte-identical to one of the currently recognised
    managed templates (current, legacy, or a previous helper).
    Skips with a clear reason when git history is unavailable.
    """
    import ast
    import subprocess

    import ptest.agent_rules as rules_module

    anchor = Path(__file__).resolve().parent
    try:
        toplevel = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=anchor, capture_output=True, text=True,
            check=True).stdout.strip()
        commits = subprocess.run(
            ["git", "log", "--format=%H", "--",
             "src/ptest/agent_rules.py"],
            cwd=toplevel, capture_output=True, text=True,
            check=True).stdout.split()
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        pytest.skip("git history for agent_rules is unavailable")
    if not commits:
        pytest.skip("git history for agent_rules is unavailable")
    helpers = [
        obj for name, obj in vars(rules_module).items()
        if name.endswith("_provider_text")
        and name != "_provider_target" and callable(obj)
    ]
    assert helpers, "no recognised skill templates found"
    providers = ("claude", "codex", "opencode", "gemini")
    known = {provider: {fn(provider) for fn in helpers}
             for provider in providers}
    missing = []
    for commit in commits:
        try:
            raw = subprocess.run(
                ["git", "show",
                 f"{commit}:src/ptest/agent_rules.py"],
                cwd=toplevel, capture_output=True, check=True).stdout.decode("utf-8")
        except subprocess.CalledProcessError:
            pytest.skip(f"git history for agent_rules is unreadable at {commit}")
        tree = ast.parse(raw)
        stmts = [
            node for node in tree.body
            if (isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id in (
                    "_PROVIDER_DESCRIPTIONS", "_OLD_PROVIDER_DESCRIPTIONS")
                for target in node.targets))
            or (isinstance(node, ast.FunctionDef)
                and "provider_text" in node.name
                and node.name != "_provider_target")
        ]
        namespace: dict = {}
        exec(compile(ast.Module(body=stmts, type_ignores=[]),
                     f"{commit}:src/ptest/agent_rules.py", "exec"),
             namespace)
        if "_provider_text" not in namespace:
            continue
        for provider in providers:
            if namespace["_provider_text"](provider) not in known[provider]:
                missing.append(f"{commit[:7]} {provider}")
    assert not missing, (
        "shipped skill versions missing from the recognised managed set: "
        + ", ".join(missing))


def test_previous_managed_guide_upgrades_in_place(tmp_path, monkeypatch):
    import hashlib

    import ptest.agent_rules as rules_module

    sentinel = b"# old managed guide\n"
    monkeypatch.setattr(rules_module, "_PREVIOUS_GUIDE_SHA256S",
                        frozenset({hashlib.sha256(sentinel).hexdigest()}))
    guide_dir = tmp_path / "docs"
    guide_dir.mkdir()
    (guide_dir / "ptest-agent.md").write_bytes(sentinel)

    plan = preview(tmp_path)
    assert "update docs/ptest-agent.md" in plan.actions

    result = apply(tmp_path)

    assert result.changed is True
    assert (guide_dir / "ptest-agent.md").read_bytes() == rules_module._guide()
    assert ("updated", "docs/ptest-agent.md") in [
        (item.action, item.target) for item in result.details]
    repeat = apply(tmp_path)
    assert repeat.changed is False


def test_previous_hashes_cover_main_pre_change_guide():
    """The guide as shipped on main before the G1 cleanup must upgrade.

    ``0b2ea2...`` is the sha256 of ``main:src/ptest/resources/
    repository-agent-guide.md`` (byte-identical to what init writes);
    ``72f2a5...`` is the older base-commit guide. The current guide
    itself must never classify as previous.
    """
    import hashlib

    import ptest.agent_rules as rules_module

    assert "0b2ea261830578734a9f724e134a1207c651baa160d60b05fe0f025438dd96c6" in rules_module._PREVIOUS_GUIDE_SHA256S
    assert "72f2a5bbfcafc9b74cc2d1a7e621fe6784f67f701315d0503eef06e866989e68" in rules_module._PREVIOUS_GUIDE_SHA256S
    assert "a8f6346d401010b75cc1e402069eb8e6beb41f0edda58972c02b6ff38f9a8caa" in rules_module._PREVIOUS_GUIDE_SHA256S
    assert "f151ca5d379597b20a4dbe97e064139660d973e4169869ff23a245e564253af0" in rules_module._PREVIOUS_GUIDE_SHA256S
    assert "09e59492e026c83bc8e51268bfd18e64b978736531e3a27b80a0a580ee1127ec" in rules_module._PREVIOUS_GUIDE_SHA256S
    assert "2c9ec366c57d69f24053268632132915938098f1ff540dade0963b8206667fe7" in rules_module._PREVIOUS_GUIDE_SHA256S
    assert "f079e0d36f0526ab07b405c59b3204788f40c35bc1965e0985a7868cda7460d6" in rules_module._PREVIOUS_GUIDE_SHA256S
    current = rules_module._guide()
    assert hashlib.sha256(current).hexdigest() not in rules_module._PREVIOUS_GUIDE_SHA256S
    assert rules_module._guide_kind(current.decode("utf-8"), current) == "current"


def test_shipped_guide_documents_config_uncommitted():
    """The bundled agent guide must teach the worktree stop rule."""
    from importlib.resources import files

    guide = files("ptest").joinpath(
        "resources", "repository-agent-guide.md").read_text(encoding="utf-8")
    assert "config-uncommitted" in guide
    assert "never run `ptest init`" in guide


def test_previous_hashes_cover_pre_config_uncommitted_guide():
    """The guide as shipped before the config-uncommitted row must upgrade.

    ``4fd66f8d...`` is the sha256 of
    ``src/ptest/resources/repository-agent-guide.md`` before the
    config-uncommitted row was added.
    """
    import ptest.agent_rules as rules_module

    assert "4fd66f8dea3d1fa6bdb691daa0fe329ec54dd43670a0e2d88bb297552e621f9d" in rules_module._PREVIOUS_GUIDE_SHA256S


def test_every_shipped_guide_version_hashes_into_previous_set():
    """Every guide version ever shipped on this branch must upgrade, not conflict.

    Walks `git log` for the bundled resource and requires each historical
    version's sha256 to classify as managed: either in
    `_PREVIOUS_GUIDE_SHA256S` or byte-identical to the current guide.
    (`ptest init` writes the resource bytes verbatim, so each shipped
    version is exactly what some repo holds.) Skips with a clear reason
    when git history is unavailable.
    """
    import hashlib
    import subprocess

    import ptest.agent_rules as rules_module

    anchor = Path(__file__).resolve().parent
    try:
        toplevel = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=anchor, capture_output=True, text=True,
            check=True).stdout.strip()
        commits = subprocess.run(
            ["git", "log", "--format=%H", "--",
             "src/ptest/resources/repository-agent-guide.md"],
            cwd=toplevel, capture_output=True, text=True,
            check=True).stdout.split()
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        pytest.skip("git history for the guide resource is unavailable")
    if not commits:
        pytest.skip("git history for the guide resource is unavailable")
    current = rules_module._guide()
    current_hash = hashlib.sha256(current).hexdigest()
    allowed = set(rules_module._PREVIOUS_GUIDE_SHA256S) | {current_hash}
    missing = []
    for commit in commits:
        try:
            raw = subprocess.run(
                ["git", "show",
                 f"{commit}:src/ptest/resources/repository-agent-guide.md"],
                cwd=toplevel, capture_output=True, check=True).stdout
        except subprocess.CalledProcessError:
            pytest.skip(f"git history for the guide resource is unreadable at {commit}")
        digest = hashlib.sha256(raw).hexdigest()
        if digest not in allowed:
            missing.append(f"{commit[:7]} {digest}")
    assert not missing, (
        "shipped guide versions missing from _PREVIOUS_GUIDE_SHA256S: "
        + ", ".join(missing))


def test_init_upgrades_old_guide_in_place(tmp_path, monkeypatch):
    """Twin: `ptest init` upgrades a previous-managed guide in place.

    The user-edited half of the twin is ``test_user_edited_guide_still_conflicts_before_any_write``.
    """
    import hashlib

    from ptest.cli import main
    import ptest.agent_rules as rules_module

    old = b"# old managed guide\n"
    monkeypatch.setattr(rules_module, "_PREVIOUS_GUIDE_SHA256S",
                        frozenset({hashlib.sha256(old).hexdigest()}))
    monkeypatch.chdir(tmp_path)
    guide_dir = tmp_path / "docs"
    guide_dir.mkdir()
    (guide_dir / "ptest-agent.md").write_bytes(old)

    assert main(("init", "--runner", "pytest", "--agents", "codex")) == 0
    assert (guide_dir / "ptest-agent.md").read_bytes() == rules_module._guide()


def _outdated_install(tmp_path, monkeypatch):
    """An old ptest guide, an old claude skill and a user-edited gemini skill."""
    import hashlib

    import ptest.agent_rules as rules_module

    old = b"# old managed guide\n"
    monkeypatch.setattr(rules_module, "_PREVIOUS_GUIDE_SHA256S",
                        frozenset({hashlib.sha256(old).hexdigest()}))
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "ptest-agent.md").write_bytes(old)
    claude = tmp_path / ".claude" / "skills" / "ptest" / "SKILL.md"
    claude.parent.mkdir(parents=True)
    claude.write_bytes(rules_module._previous_provider_text("claude"))
    gemini = tmp_path / ".gemini" / "skills" / "ptest" / "SKILL.md"
    gemini.parent.mkdir(parents=True)
    gemini.write_bytes(b"# my own gemini notes\n")
    # Pin modes: a umask 002 machine would otherwise make these 0775.
    for top in (".claude", ".gemini", "docs"):
        for directory in (tmp_path / top, *(tmp_path / top).rglob("*")):
            if directory.is_dir():
                directory.chmod(0o755)
    return rules_module, claude, gemini


def test_installed_providers_counts_only_ptest_managed_skills(tmp_path, monkeypatch):
    rules_module, _, _ = _outdated_install(tmp_path, monkeypatch)
    assert rules_module.installed_providers(tmp_path) == ("claude",)


def test_rules_apply_refreshes_installed_skills_and_clears_the_warning(
        tmp_path, monkeypatch, capsys):
    # The outdated-guidance warning names `ptest rules --apply`, so that
    # command alone (no prompt, no --agents) must make the warning go away.
    from ptest.cli import main

    rules_module, claude, gemini = _outdated_install(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    assert rules_module.guidance_outdated(tmp_path) is True

    assert main(("rules", "--apply")) == 0

    assert (tmp_path / "docs" / "ptest-agent.md").read_bytes() == rules_module._guide()
    assert claude.read_bytes() == rules_module._provider_text("claude")
    assert gemini.read_bytes() == b"# my own gemini notes\n"
    assert not (tmp_path / ".agents").exists()  # never installs a new provider
    assert rules_module.guidance_outdated(tmp_path) is False


def test_init_without_prompt_refreshes_outdated_guidance(tmp_path, monkeypatch):
    # An agent runs `ptest init` with no terminal: there is no agents prompt,
    # yet guidance ptest installed earlier must still be refreshed.
    from ptest.cli import main

    rules_module, claude, gemini = _outdated_install(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)

    assert main(("init", "--runner", "pytest")) == 0

    assert (tmp_path / "docs" / "ptest-agent.md").read_bytes() == rules_module._guide()
    assert claude.read_bytes() == rules_module._provider_text("claude")
    assert gemini.read_bytes() == b"# my own gemini notes\n"
    assert rules_module.guidance_outdated(tmp_path) is False
    # Refresh only: no instruction file is created or edited.
    assert not (tmp_path / "AGENTS.md").exists()
    assert not (tmp_path / "CLAUDE.md").exists()


def test_init_refresh_failure_never_fails_init(tmp_path, monkeypatch, capsys):
    from ptest import contracts as C
    from ptest.cli import main

    rules_module, claude, _ = _outdated_install(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)

    def broken(*args, **kwargs):
        raise C.Problem(code="state-unavailable", message="disk says no",
                        phase="rules")

    monkeypatch.setattr(rules_module, "_replace", broken)

    assert main(("init", "--runner", "pytest")) == 0

    assert (tmp_path / ".ptest.toml").is_file()
    assert ("ptest: agent guidance not refreshed: state-unavailable — run ptest "
            "rules --apply") in capsys.readouterr().err


def test_rules_apply_from_a_subfolder_writes_at_the_repository_root(
        tmp_path, monkeypatch):
    # The warning checks the root; an agent in a subfolder following it must
    # fix the root guidance, never scatter a copy into the subfolder.
    from ptest.cli import main

    rules_module, claude, _ = _outdated_install(tmp_path, monkeypatch)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (tmp_path / ".git" / "config").write_text("")
    sub = tmp_path / "api"
    sub.mkdir()
    monkeypatch.chdir(sub)

    assert main(("rules", "--apply")) == 0

    assert (tmp_path / "docs" / "ptest-agent.md").read_bytes() == rules_module._guide()
    assert claude.read_bytes() == rules_module._provider_text("claude")
    assert not (sub / "docs").exists() and not (sub / "AGENTS.md").exists()
    assert rules_module.guidance_outdated(tmp_path) is False


def test_unsearchable_skill_parent_is_skipped_not_raised(tmp_path, monkeypatch):
    rules_module, claude, _ = _outdated_install(tmp_path, monkeypatch)
    top = tmp_path / ".claude"
    top.chmod(0o600)
    try:
        assert "claude" not in rules_module.installed_providers(tmp_path)
        assert all(rel != ".claude/skills/ptest/SKILL.md"
                   for rel, *_ in rules_module._refresh_targets(tmp_path))
    finally:
        top.chmod(0o755)


def test_group_writable_skill_dir_never_loops_the_warning(tmp_path, monkeypatch):
    # Where git creates directories 0775 (umask 002), apply cannot rewrite
    # the skill (unsafe-path), so the warning must not name a refresh that
    # can never clear it: outdated and refresh agree.
    rules_module, claude, _ = _outdated_install(tmp_path, monkeypatch)
    (tmp_path / "docs" / "ptest-agent.md").write_bytes(rules_module._guide())
    claude.parent.chmod(0o775)
    try:
        assert rules_module.guidance_outdated(tmp_path) is False
        assert rules_module.refresh(tmp_path).changed is False
        assert claude.read_bytes() == rules_module._previous_provider_text("claude")
    finally:
        claude.parent.chmod(0o755)


def test_init_without_prompt_never_installs_new_guidance(tmp_path, monkeypatch):
    from ptest.cli import main

    monkeypatch.chdir(tmp_path)
    assert main(("init", "--runner", "pytest")) == 0
    assert not (tmp_path / "docs" / "ptest-agent.md").exists()
    assert not (tmp_path / "AGENTS.md").exists()


def test_user_edited_guide_still_conflicts_before_any_write(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "ptest-agent.md").write_text(
        "# user guide\n", encoding="utf-8")

    with pytest.raises(Problem, match="already exists"):
        apply(tmp_path)

    assert not (tmp_path / "AGENTS.md").exists()
    assert (tmp_path / "docs" / "ptest-agent.md").read_text(
        encoding="utf-8") == "# user guide\n"


def test_replace_rejects_in_place_edit_before_publish(tmp_path, monkeypatch):
    import ptest.agent_rules as rules_module

    target = tmp_path / "AGENTS.md"
    original = b"# Existing rules\n"
    edited = b"# Edited inplace\n"
    assert len(edited) == len(original)
    target.write_bytes(original)
    before = (target.stat().st_dev, target.stat().st_ino)
    real_fsync = os.fsync
    injected: list[bool] = []

    def sneaky_fsync(fd, *args, **kwargs):
        try:
            stamp = os.fstat(fd)
        except OSError:
            return real_fsync(fd, *args, **kwargs)
        if not injected and stat.S_ISREG(stamp.st_mode):
            injected.append(True)
            writer = os.open(target, os.O_WRONLY | os.O_NOFOLLOW)
            try:
                os.write(writer, edited)
                real_fsync(writer)
            finally:
                os.close(writer)
        return real_fsync(fd, *args, **kwargs)

    monkeypatch.setattr(os, "fsync", sneaky_fsync)

    with pytest.raises(Problem, match="changed during apply"):
        rules_module._replace(tmp_path, target, "new content\n", mode=0o644,
                              expect_bytes=original)

    assert injected == [True]
    assert target.read_bytes() == edited
    assert (target.stat().st_dev, target.stat().st_ino) == before
    leftovers = [name for name in os.listdir(tmp_path)
                 if name.startswith(".AGENTS.md.ptest-")]
    assert leftovers == []


def test_released_3ab75e8_guide_upgrades_in_place(tmp_path):
    """Twin: a repo holding the 0.4.9 guide upgrades cleanly.

    Uses the real `_PREVIOUS_GUIDE_SHA256S` (no monkeypatch): the fixture
    bytes must hash to the registered 87464290… digest, `_guide_kind`
    must say "previous", and `apply` must rewrite it to the current
    bytes. An edited copy still raises already-exists.
    """
    import hashlib

    import ptest.agent_rules as rules_module
    from ptest.contracts import Problem

    fixture = (Path(__file__).resolve().parent / "fixtures" / "previous-guides"
               / "3ab75e8-ptest-agent.md")
    old = fixture.read_bytes()
    assert hashlib.sha256(old).hexdigest() == (
        "874642905132b63140bff23f991399f5f008404463696a4680eb64bacf16af4e")
    assert rules_module._guide_kind(
        old.decode("utf-8"), rules_module._guide()) == "previous"

    guide_dir = tmp_path / "docs"
    guide_dir.mkdir()
    (guide_dir / "ptest-agent.md").write_bytes(old)

    result = apply(tmp_path)

    assert result.changed is True
    assert (guide_dir / "ptest-agent.md").read_bytes() == rules_module._guide()

    (guide_dir / "ptest-agent.md").write_bytes(old + b"\n# user note\n")
    with pytest.raises(Problem, match="already exists"):
        apply(tmp_path)


def test_released_f478189_guide_upgrades_in_place(tmp_path):
    """Twin: a repo holding the 0.4.10 guide upgrades cleanly.

    Uses the real `_PREVIOUS_GUIDE_SHA256S` (no monkeypatch): the fixture
    bytes must hash to the registered fa30a22c… digest, `_guide_kind`
    must say "previous", and `apply` must rewrite it to the current
    bytes. An edited copy still raises already-exists.
    """
    import hashlib

    import ptest.agent_rules as rules_module
    from ptest.contracts import Problem

    fixture = (Path(__file__).resolve().parent / "fixtures" / "previous-guides"
               / "f478189-ptest-agent.md")
    old = fixture.read_bytes()
    assert hashlib.sha256(old).hexdigest() == (
        "fa30a22ce8eb88a1687437fe8f8578c16e81b46ce54af2a955db6b565b8fc062")
    assert rules_module._guide_kind(
        old.decode("utf-8"), rules_module._guide()) == "previous"

    guide_dir = tmp_path / "docs"
    guide_dir.mkdir()
    (guide_dir / "ptest-agent.md").write_bytes(old)

    result = apply(tmp_path)

    assert result.changed is True
    assert (guide_dir / "ptest-agent.md").read_bytes() == rules_module._guide()

    (guide_dir / "ptest-agent.md").write_bytes(old + b"\n# user note\n")
    with pytest.raises(Problem, match="already exists"):
        apply(tmp_path)


def test_released_eec56bd_guide_upgrades_in_place(tmp_path):
    """Oracle: D13. The 0.6.8 guide (sha fe34d675…) upgrades, not conflicts.

    The fixture is the exact committed bytes of 5bf685a; it is registered
    in the real `_PREVIOUS_GUIDE_SHA256S` (no monkeypatch).
    """
    import hashlib

    import ptest.agent_rules as rules_module
    from ptest.contracts import Problem

    fixture = (Path(__file__).resolve().parent / "fixtures" / "previous-guides"
               / "eec56bd-ptest-agent.md")
    old = fixture.read_bytes()
    assert hashlib.sha256(old).hexdigest() == (
        "fe34d675cd084be355eed5e5f71dc7c8f42a4fe1029e1c2d02802352dc165938")
    assert old != rules_module._guide()
    assert rules_module._guide_kind(
        old.decode("utf-8"), rules_module._guide()) == "previous"

    guide_dir = tmp_path / "docs"
    guide_dir.mkdir()
    (guide_dir / "ptest-agent.md").write_bytes(old)

    result = apply(tmp_path)

    assert result.changed is True
    assert (guide_dir / "ptest-agent.md").read_bytes() == rules_module._guide()

    (guide_dir / "ptest-agent.md").write_bytes(old + b"\n# user note\n")
    with pytest.raises(Problem, match="already exists"):
        apply(tmp_path)


def test_released_8050e09_guide_upgrades_in_place(tmp_path):
    """Oracle: spec section 8 / N5. The 0.7.6-0.7.7 guide upgrades, not conflicts.

    The fixture is the exact committed bytes of 8050e09; it is registered in
    the real `_PREVIOUS_GUIDE_SHA256S` (no monkeypatch). An edited copy is
    left alone: it still raises already-exists and its bytes are unchanged.
    """
    import hashlib

    import ptest.agent_rules as rules_module
    from ptest.contracts import Problem

    fixture = (Path(__file__).resolve().parent / "fixtures" / "previous-guides"
               / "8050e09-ptest-agent.md")
    old = fixture.read_bytes()
    assert hashlib.sha256(old).hexdigest() == (
        "227c921602076a4ba7128069e04c74ee295b89ec5238a84edffcab99776c8e09")
    assert old != rules_module._guide()
    assert len(old.decode("utf-8").splitlines()) == 119
    assert rules_module._guide_kind(
        old.decode("utf-8"), rules_module._guide()) == "previous"

    guide_dir = tmp_path / "docs"
    guide_dir.mkdir()
    (guide_dir / "ptest-agent.md").write_bytes(old)

    result = apply(tmp_path)

    assert result.changed is True
    assert (guide_dir / "ptest-agent.md").read_bytes() == rules_module._guide()

    edited = old + b"\n# user note\n"
    (guide_dir / "ptest-agent.md").write_bytes(edited)
    with pytest.raises(Problem, match="already exists"):
        apply(tmp_path)
    assert (guide_dir / "ptest-agent.md").read_bytes() == edited


def test_released_8050e09_skill_upgrades_in_place_and_edited_copy_stays(tmp_path):
    """Oracle: spec section 8 / N5. The 0.7.x skill bytes are known-previous."""
    import ptest.agent_rules as rules_module
    from ptest.contracts import Problem

    for provider in rules_module.SUPPORTED_AGENTS:
        old = rules_module._pre_next_provider_text(provider)
        assert old in rules_module._previous_skill_bytes(provider)
        assert old != rules_module._provider_text(provider)
        assert b"ptest: next:" not in old
        assert b"ptest: next:" in rules_module._provider_text(provider)
        root = tmp_path / provider
        target = root / rules_module._PROVIDER_SKILLS[provider]
        target.parent.mkdir(parents=True)
        target.write_bytes(old)
        apply(root, agents=(provider,))
        assert target.read_bytes() == rules_module._provider_text(provider)
        target.write_bytes(old + b"user edit\n")
        with pytest.raises(Problem, match="already exists"):
            apply(root, agents=(provider,))
        assert target.read_bytes() == old + b"user edit\n"


def test_init_upgrades_every_shipped_skill_version_in_place(tmp_path):
    """Oracle: R35. Every recognised previous skill, including 0.6.8, upgrades.

    Walks `_previous_skill_bytes` for every provider: each version is
    written at the canonical skill path and `apply` must rewrite it to the
    current `_provider_text`, never raise already-exists. The 0.6.8 bytes
    are pinned by their gate row so a no-op `_pre_one_gate` would fail.
    """
    import ptest.agent_rules as rules_module

    providers = {
        "claude": ".claude/skills/ptest/SKILL.md",
        "codex": ".agents/skills/ptest/SKILL.md",
        "opencode": ".opencode/skills/ptest/SKILL.md",
        "gemini": ".gemini/skills/ptest/SKILL.md",
    }
    for provider, relative in providers.items():
        previous = rules_module._previous_skill_bytes(provider)
        assert rules_module._pre_one_gate_provider_text(provider) in previous
        assert b"integrated gate, once before handoff |\n" in (
            rules_module._pre_one_gate_provider_text(provider))
        assert rules_module._pre_one_gate_provider_text(provider) != (
            rules_module._provider_text(provider))
        for index, old in enumerate(previous):
            root = tmp_path / f"{provider}-{index}"
            target = root / relative
            target.parent.mkdir(parents=True)
            target.write_bytes(old)
            result = apply(root, agents=(provider,))
            assert result.changed is True, (provider, index)
            assert target.read_bytes() == rules_module._provider_text(provider)


def test_current_skill_names_the_end_of_spec_gate():
    """Oracle: R35. The current skill says the gate runs once, at the end."""
    import ptest.agent_rules as rules_module

    for provider in ("claude", "codex", "opencode", "gemini"):
        text = rules_module._provider_text(provider).decode("utf-8")
        assert ("| `ptest --full` | integrated gate, once at the end of "
                "the spec or chain before a local merge, by the orchestrator |") in text
        assert "Never run `ptest --full` during a task" in text
        assert "once before handoff" not in text


def test_repository_guides_are_byte_identical_and_state_one_gate():
    """Oracle: R35. docs and resource guide match; the one-gate wording is in both."""
    root = Path(__file__).resolve().parent.parent.parent
    docs = (root / "docs" / "ptest-agent.md").read_bytes()
    resource = (root / "src" / "ptest" / "resources"
                / "repository-agent-guide.md").read_bytes()
    assert docs == resource
    text = docs.decode("utf-8")
    flat = " ".join(text.split())
    assert "| When the whole spec or chain is finished, before merging into a local branch (the orchestrator, once) |" in text
    assert "Before handoff or merge" not in text
    assert ("only the spec's one `ptest --full` gate completes it; it runs "
            "once, at the end of the chain, by the orchestrator, never per task "
            "or handoff") in flat
    assert "Never run `ptest --full` during a task to clear a deferred count" in flat
    assert "chain owner runs one bare `ptest` at the chain tip" in flat
    assert "| 0 | pass |" not in text  # 0.8.0: the exit-code table is gone
    assert "writes no result document and leaves any existing file at that path untouched" in flat
    assert "next: ptest --full" not in text


def test_rules_forbid_filtered_output_and_mid_run_checkout_changes():
    """Oracle: incident 2026-11-11. An agent piped bare `ptest` through
    `grep | tail`, lost the `changed → full suite: <reason>` line, then ran
    `git stash` / `stash pop` in the same worktree while the run was going.
    The guide and every generated skill must forbid both, and the guide must
    say file runs never replace bare `ptest` after an edit.
    """
    import ptest.agent_rules as rules_module

    guide = " ".join(rules_module._guide().decode("utf-8").split())
    assert "never pipe it through `grep`, `tail` or `head` and never discard stderr" in guide
    assert "`--result-json <path>`" in guide
    assert "`ptest <file>` never replaces bare `ptest` after an edit" in guide
    assert ("Leave the checkout alone (no edits, `git stash`, `checkout`, "
            "`reset`, `pull`, `merge`, rebase) until `ptest: next:` prints") in guide
    assert "even if they were changed back before it ended" in guide
    for provider in ("claude", "codex", "opencode", "gemini"):
        skill = rules_module._provider_text(provider).decode("utf-8")
        assert "never pipe it through grep, tail or head" in skill
        assert ("Never edit, stash, check out or reset files in the checkout "
                "while a run is going") in skill
        previous = rules_module._pre_quiet_tree_provider_text(provider)
        assert previous in rules_module._previous_skill_bytes(provider)
        assert b"while a run is going" not in previous


def test_rules_apply_refreshes_a_073_skill_to_the_push_time_coverage_text(tmp_path):
    """Oracle: G7 (user policy 2026-11-20) + upgrade path. A skill generated
    by 0.7.3 is a known previous version, so `ptest rules --apply` rewrites
    it to text that puts `--full --cov` before pushing to origin and
    `--full` at the end of the spec."""
    import ptest.agent_rules as rules_module

    for provider in ("claude", "codex", "opencode", "gemini"):
        previous = rules_module._pre_push_coverage_provider_text(provider)
        assert previous in rules_module._previous_skill_bytes(provider)
        assert previous != rules_module._provider_text(provider)
        root = tmp_path / provider
        root.mkdir()
        target = root / rules_module._PROVIDER_SKILLS[provider]
        target.parent.mkdir(parents=True)
        target.write_bytes(previous)
        result = apply(root, agents=(provider,))
        assert result.changed is True, provider
        text = target.read_bytes()
        assert text == rules_module._provider_text(provider)
        flat = text.decode("utf-8")
        assert "| `ptest --full` | integrated gate, once at the end of the spec or chain before a local merge, by the orchestrator |" in flat
        assert "| `ptest --full --cov` | once more before pushing to origin |" in flat
        assert b"before pushing to origin" not in previous


def test_guides_state_coverage_only_before_pushing_to_origin():
    """Oracle: G7. Both guides and the agent guide put `--cov` at the push."""
    import ptest.agent_rules as rules_module

    guide = " ".join(rules_module._guide().decode("utf-8").split())
    assert "before pushing to origin" in guide
    assert "`ptest --full --cov`" in guide
    assert "`coverage gate still owed before pushing to origin: ptest --full --cov`" in guide
    assert "the spec's one `--full --cov` gate completes it" not in guide
    resource = (Path(__file__).resolve().parent.parent.parent / "src" / "ptest"
                / "resources" / "agent-guide.md").read_text(encoding="utf-8")
    flat = " ".join(resource.split())
    assert "before pushing to origin" in flat
    assert "run one `ptest --full --cov` final gate" not in flat


_PRE_JEST_BUILDER_SHA256S = {
    # Rendered from the committed T6-base bytes (HEAD:src/ptest/agent_rules.py)
    # before the 0.12.0 jest word: every `_pre_*_provider_text` builder must
    # keep rendering these exact bytes (they read `_PRE_JEST_PROVIDER_DESCRIPTIONS`
    # now, never the updated `_PROVIDER_DESCRIPTIONS`), so unedited 0.x-0.11
    # skills still classify as previous managed content and upgrade in place.
    "pre_graph": {
        "claude": "a2651b8926b49d56e8ca37f57eb9fa53a0d278e0b639b1c0949cc0226b34dc0d",
        "codex": "2d5bce384e2a9f5647d887de04cdc130259cadc3f37de3ac973e3eef8174205b",
        "opencode": "a8befb51d063eefd28c406adb66286644182128e74478cd703b18dfc9e38f07f",
        "gemini": "bbfb976125eb6fffeeab8aeb2cd5fa415af9189cef99ce64e110972363c8a59c",
    },
    "pre_green": {
        "claude": "da39c49633e9c2b35ac83631607c28d17761cd149305451e7a21020cc840902f",
        "codex": "4713b99490ff90af5cb6526688d6443c92bc70d770a8d3cc214cfb82f81c85cd",
        "opencode": "8887424a6274f08fdd8bc32bde62974cca6348acfd4aabb758e6526446a3ef0d",
        "gemini": "19442713d16472d74d035c48b684afae3b8f9d94d44d452891111928b0e17852",
    },
    "pre_loop_hint": {
        "claude": "d386a26d27eadc274658f8486de94f4b2fdca5b692cfb7f7ede7b23228a43dca",
        "codex": "571fa29258088d137ec40580b2c8189fbf4bc29cc08f3091f2b3678e8d9b5455",
        "opencode": "5d1fc72e20114ab0ac7cad452e044f928bb61e75a4532e631389d0d4572beda4",
        "gemini": "bddf7c084347840077e926953055732998033ecf12f1a6d09d8cf6d030c6cb0e",
    },
    "pre_five_command": {
        "claude": "545a040b6abe03869a62186cbda042adb5adc2bf7eff11e42d83cd9ab1157d47",
        "codex": "8166cfe15775bbda3a2a8afbfe7821a6e41ef91933827f49eee7a782e72a45f3",
        "opencode": "5317bf96bd55200de2a2964e23a4cb7a52f61517d74bf5595eccb55580b01248",
        "gemini": "11db6cb229793ef34ad3b155c9597f503068c52a72a0cb915e1dd8fcbff2af16",
    },
    "pre_coverage": {
        "claude": "356a3860315a0daad123945b34f230f42fafb65470e59f7cb89664d35f551ecc",
        "codex": "5148ad5b73e5ee889da232c3e30939da9d67d7e26592af5474f669db68e5540b",
        "opencode": "eefa05d27a195b20c8b0a5bad0f2316b3452aa73ba1df1b58ef77f48a6f1d440",
        "gemini": "3ac4b00b7039147833f4fa6de7d9e8ee6a8f4ae43fa91e5d819f14aa5fdd0102",
    },
    "pre_one_gate": {
        "claude": "3c953c3bac1a1e832078ab02bc4261545f9cf01b0311a73ccf7afab231016cdb",
        "codex": "bfac69a705feadbf2117a67d3c3336783f305276332cab2d82987bd43d091c08",
        "opencode": "1ccdec348a893d078f6221bc00f3754f31c69566b83b3eb5e6f1b20554f89e81",
        "gemini": "9b4b8c3aff8312a7e42d680b852f51f6ba211f6d2cb0eb37434306ce7d51a461",
    },
    "pre_quiet_tree": {
        "claude": "5021e25152678710f28d6d5924a0c6851ffcc51392b64ab1c8f6b9312578c55d",
        "codex": "b45ef65a6cfa3777fd2d6ce24c7426ecf0a3e5bfb4849225881ba6e2f8c13f12",
        "opencode": "b87fa1aa1b1f93a4bdef93d94096a2cbeeb4fb9b14162576a5df95a8219cfb7e",
        "gemini": "acd8ed2056f5d015db7c92a67992457997f17785d3539e165f4f5b1ff53e4623",
    },
    "pre_push_coverage": {
        "claude": "6296f1dd5762b5133891d5dabd47714c475a7d914fa10a86fdda881f8e72c9b2",
        "codex": "619d69f1b209d65df73c39a9a11f2c1253c942e50daa984f706f669198522125",
        "opencode": "f988d3c888997b8b3ea1cbbd80b45d765e6a9dc8640ef34efc0dd185d3a5e85c",
        "gemini": "0add768abb8b34a3eaa24525fe620f6503b604b73725649cf53fd5c8d420792b",
    },
    "pre_same_gate": {
        "claude": "47fcec2b3e36603158669a0c5fe700f722f842d65d69abecdbda48bb4f25d2d6",
        "codex": "4544e8372c24592c15b615fcd5efd5a1ad7fb19f6e294a4b4dba245cd07eb43e",
        "opencode": "7c850c906dad77c101f326bb0752485890eb0182e18ff1e09ffda361d072c3d1",
        "gemini": "85a277fcca64235b9cb254235b7d73db03353a1642a10d656fe7e9e124784a8b",
    },
    "pre_next": {
        "claude": "30c36d0edc857db9dad13d7f8b6835317d2c186cc18d480cfd67955e68cb351f",
        "codex": "5fb307aa28128861af6e8012ad4059e15583d29c4347c1e2953fdaa37b7c3048",
        "opencode": "07e3cde8b75d4072666756129e6b8bd28448dad899902397ceb0450e17d57fc3",
        "gemini": "fb79530e96978c4ab204bfa7f2aa06884bfeaa8a13155760f077f489b49731f8",
    },
}


def test_pre_jest_builders_keep_their_shipped_bytes():
    """The 0.12.0 jest word must not leak into the recognised old skills.

    Every `_pre_*_provider_text` builder (plus the snapshot they read) keeps
    the exact bytes ptest shipped at the T6 base commit; only
    `_provider_text` carries the new jest word. Otherwise every installed
    0.x-0.11 skill would suddenly read as a user edit.
    """
    import hashlib

    import ptest.agent_rules as rules_module

    builders = {
        "pre_graph": rules_module._pre_graph_provider_text,
        "pre_green": rules_module._pre_green_provider_text,
        "pre_loop_hint": rules_module._pre_loop_hint_provider_text,
        "pre_five_command": rules_module._pre_five_command_provider_text,
        "pre_coverage": rules_module._pre_coverage_provider_text,
        "pre_one_gate": rules_module._pre_one_gate_provider_text,
        "pre_quiet_tree": rules_module._pre_quiet_tree_provider_text,
        "pre_push_coverage": rules_module._pre_push_coverage_provider_text,
        "pre_same_gate": rules_module._pre_same_gate_provider_text,
        "pre_next": rules_module._pre_next_provider_text,
    }
    assert set(builders) == set(_PRE_JEST_BUILDER_SHA256S)
    for name, fn in builders.items():
        for provider in ("claude", "codex", "opencode", "gemini"):
            digest = hashlib.sha256(fn(provider)).hexdigest()
            assert digest == _PRE_JEST_BUILDER_SHA256S[name][provider], (name, provider)
            assert b"jest" not in fn(provider)


def test_pre_jest_managed_skill_upgrades_in_place(tmp_path):
    """An unedited 0.11 skill (jest-less) upgrades to the jest word in place.

    Twin: a repo holding the exact 0.11 skill bytes must upgrade, not raise
    already-exists; the user-edited half is
    ``test_edited_skill_conflicts_before_any_rules_write``.
    """
    from ptest.agent_rules import _pre_jest_provider_text, _provider_text

    target = tmp_path / ".claude" / "skills" / "ptest"
    target.mkdir(parents=True)
    old = _pre_jest_provider_text("claude")
    assert b"Never invoke pytest, vitest, or npm test directly." in old
    assert b"jest" not in old
    (target / "SKILL.md").write_bytes(old)

    plan = preview(tmp_path, agents=("claude",))
    assert "update .claude/skills/ptest/SKILL.md" in plan.actions

    result = apply(tmp_path, agents=("claude",))

    assert result.changed is True
    assert (target / "SKILL.md").read_bytes() == _provider_text("claude")
    assert b"Never invoke pytest, vitest, jest, or npm test directly." in (
        target / "SKILL.md").read_bytes()
