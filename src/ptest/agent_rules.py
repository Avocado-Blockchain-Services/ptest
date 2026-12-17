"""Safe, opt-in repository-local testing rules for coding agents."""
from __future__ import annotations

import importlib.resources
import errno
import hashlib
import os
import re
import secrets
import stat
from dataclasses import dataclass, field
from pathlib import Path

from . import contracts as C
from .contracts import Problem
from . import files

_GUIDE_PATH = "docs/ptest-agent.md"
TEST_POLICY_PATH = "docs/ptest-test-policy.md"
_MARKER_START = "<!-- ptest-agent-rules:start -->"
_MARKER_END = "<!-- ptest-agent-rules:end -->"
_AGENT_FILES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md")
_MAX_FILE_BYTES = 256 * 1024
_PROVIDER_SKILLS = {
    "claude": ".claude/skills/ptest/SKILL.md",
    "codex": ".agents/skills/ptest/SKILL.md",
    "opencode": ".opencode/skills/ptest/SKILL.md",
    "gemini": ".gemini/skills/ptest/SKILL.md",
}
SUPPORTED_AGENTS = tuple(_PROVIDER_SKILLS)
_PROVIDER_DESCRIPTIONS = {
    "claude": "Run, add, change, or verify tests or code in this repo through ptest; pytest, vitest, jest, and npm test intents go through ptest from the repository root.",
    "codex": "Codex: run, add, change, or verify tests or code in this repo through ptest; pytest, vitest, jest, and npm test intents go through ptest. Discovered automatically.",
    "opencode": "Use ptest when you run, add, change, or verify tests or code in this repo; pytest, vitest, jest, and npm test intents go through ptest from the repository root.",
    "gemini": "Run repository tests through ptest whenever you run, add, change, or verify tests or code; pytest, vitest, jest, and npm test intents go through ptest from the repository root.",
}

# Frozen 0.11 descriptions. Every `_pre_*_provider_text` builder below (and
# `_pre_jest_provider_text`) renders the exact bytes ptest shipped before the
# 0.12.0 jest word, so unedited 0.11 skills still classify as previous managed
# content and upgrade in place. Only `_provider_text` reads the updated table.
_PRE_JEST_PROVIDER_DESCRIPTIONS = {
    "claude": "Run, add, change, or verify tests or code in this repo through ptest; pytest, vitest, and npm test intents go through ptest from the repository root.",
    "codex": "Codex: run, add, change, or verify tests or code in this repo through ptest; pytest, vitest, and npm test intents go through ptest. Discovered automatically.",
    "opencode": "Use ptest when you run, add, change, or verify tests or code in this repo; pytest, vitest, and npm test intents go through ptest from the repository root.",
    "gemini": "Run repository tests through ptest whenever you run, add, change, or verify tests or code; pytest, vitest, and npm test intents go through ptest from the repository root.",
}


def _problem(code: str, message: str) -> Problem:
    return Problem(code=code, message=message, phase="agent-rules")


@dataclass(frozen=True, slots=True)
class RulesPlan:
    actions: tuple[str, ...]
    details: tuple = field(default=())

    def __post_init__(self) -> None:
        object.__setattr__(self, "actions",
                            C._as_str_tuple("rules.actions", self.actions))
        object.__setattr__(self, "details",
                            C._check_action_records("rules.details", self.details))


@dataclass(frozen=True, slots=True)
class RulesResult:
    changed: bool
    actions: tuple[str, ...]
    details: tuple = field(default=())

    def __post_init__(self) -> None:
        object.__setattr__(self, "changed", bool(self.changed))
        object.__setattr__(self, "actions",
                            C._as_str_tuple("rules.actions", self.actions))
        object.__setattr__(self, "details",
                            C._check_action_records("rules.details", self.details))


def _detail(target: str, action: str) -> C.ActionRecord:
    return C.ActionRecord(target=target, action=action, source="guidance")


def _legacy_provider_text(provider: str) -> bytes:
    """Exact pre-8cd2b54 shipped template bytes, for upgrade recognition.

    These bytes were written by ``_provider_text`` at the then-canonical
    provider paths before 8cd2b54; they are still ptest-managed at the
    canonical paths today and upgrade in place. This covers content only:
    the obsolete ``.codex/skills/ptest`` location itself is gone and is
    never inspected.
    """
    return (
        f"# ptest skill for {provider}\n\n"
        "Read `docs/ptest-agent.md` before running or changing tests.\n"
        "Run ptest from the monorepo root; prefix focused scopes with the "
        "declared child and use `ptest --full` for the integrated gate.\n"
    ).encode("utf-8")


# Descriptions shipped with every skill version before the agent-docs
# rewrite. Recognition helpers below must keep returning the exact bytes
# those versions wrote, so they use this pinned table instead of
# _PROVIDER_DESCRIPTIONS.
_OLD_PROVIDER_DESCRIPTIONS = {
    "claude": "Coordinate repository testing through ptest from the repository root.",
    "codex": "Run repository tests through ptest; Codex discovers this skill automatically.",
    "opencode": "Run repository tests through ptest from the repository root.",
    "gemini": "Run repository tests through ptest from the repository root.",
}


def _previous_provider_text(provider: str) -> bytes:
    """Exact base-commit skill bytes, recognized as previous managed content.

    The longer pre-shortening template upgrades in place; anything else
    that is not current still raises ``already-exists`` so user edits are
    never clobbered.
    """
    description = _OLD_PROVIDER_DESCRIPTIONS[provider]
    return (
        "---\n"
        "name: ptest\n"
        f"description: {description}\n"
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
        "\n"
        "If a merge is fast-forward and the exact tip commit already passed the required ptest gate, do not rerun ptest solely because of the merge. A merge commit, new changes, or an untested tip still requires the applicable ptest gate.\n"
        "After source merges, run `graphify update .`; skipping duplicate ptest does not skip the graph refresh.\n"
    ).encode("utf-8")


def _pre_gate_provider_text(provider: str) -> bytes:
    """Exact long skill bytes before the fast-forward-gate lines.

    ``8cd2b54:src/ptest/agent_rules.py`` `_provider_text`: the long
    template without the merge-gate/graph tail that ``0c2cb7a`` added.
    Recognized as previous managed content, like `_previous_provider_text`.
    """
    description = _OLD_PROVIDER_DESCRIPTIONS[provider]
    return (
        "---\n"
        "name: ptest\n"
        f"description: {description}\n"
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


def _pre_changed_provider_text(provider: str) -> bytes:
    """Exact skill bytes before the `--changed` default loop.

    The short pointer shipped until the `--changed`-as-default-loop
    change; recognized as previous managed content so it upgrades in
    place, like `_previous_provider_text`.
    """
    description = _OLD_PROVIDER_DESCRIPTIONS[provider]
    return (
        "---\n"
        "name: ptest\n"
        f"description: {description}\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "Before running or changing tests, read `docs/ptest-agent.md` (relative to\n"
        "the repository root). Run tests only through `ptest` from the repository root.\n"
    ).encode("utf-8")


def _pre_rewrite_provider_text(provider: str) -> bytes:
    """Exact skill bytes before the agent-docs rewrite.

    ``c183837:src/ptest/agent_rules.py`` `_provider_text`: the short
    pointer naming the `--changed` default loop. Recognized as previous
    managed content, like `_previous_provider_text`.
    """
    description = _OLD_PROVIDER_DESCRIPTIONS[provider]
    return (
        "---\n"
        "name: ptest\n"
        f"description: {description}\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "Before running or changing tests, read `docs/ptest-agent.md` (relative to the repository root).\n"
        "Run tests only through `ptest` from the repository root; after each edit run `ptest --changed`.\n"
    ).encode("utf-8")


def _pre_graph_provider_text(provider: str) -> bytes:
    """Exact skill bytes before the graph-selection default loop.

    ``5467c52:src/ptest/agent_rules.py`` `_provider_text`: the loop line
    naming the changed-tests default. Recognized as previous managed
    content, like `_previous_provider_text`.
    """
    description = _PRE_JEST_PROVIDER_DESCRIPTIONS[provider]
    return (
        "---\n"
        "name: ptest\n"
        f"description: {description}\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "The loop: `ptest` after each edit runs the changed tests; `ptest <path>` runs one test file; `ptest --full` once before handoff runs the integrated gate.\n"
        "Run tests only through `ptest` from the repository root. Never invoke pytest, vitest, or npm test directly. Never cd into a child directory. Never rerun `ptest --full` without a change.\n"
        "Read `docs/ptest-agent.md` (relative to the repository root) for what each ptest output means.\n"
    ).encode("utf-8")


def _pre_green_provider_text(provider: str) -> bytes:
    """Exact skill bytes before the last-green-run reference.

    The loop line named the branch-base diff for what "changed" means.
    Recognized as previous managed content, like `_previous_provider_text`.
    """
    description = _PRE_JEST_PROVIDER_DESCRIPTIONS[provider]
    return (
        "---\n"
        "name: ptest\n"
        f"description: {description}\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "`ptest` after each edit runs the tests your change reaches (git diff vs the branch base; no baseline or coverage needed); `ptest <path>` runs one test file; `ptest --full` once before handoff runs the integrated gate.\n"
        "Run tests only through `ptest` from the repository root. Never invoke pytest, vitest, or npm test directly. Never cd into a child directory. Never rerun `ptest --full` without a change.\n"
        "Read `docs/ptest-agent.md` (relative to the repository root) for what each ptest output means.\n"
    ).encode("utf-8")


def _pre_loop_hint_provider_text(provider: str) -> bytes:
    """0.3.1 skill (before the bare-ptest/project-name clarification)."""
    description = _PRE_JEST_PROVIDER_DESCRIPTIONS[provider]
    return (
        "---\n"
        "name: ptest\n"
        f"description: {description}\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "`ptest` after each edit runs the tests your change reaches (changed since the last green run; no baseline or coverage needed); `ptest <path>` runs one test file; `ptest --full` once before handoff runs the integrated gate.\n"
        "Run tests only through `ptest` from the repository root. Never invoke pytest, vitest, or npm test directly. Never cd into a child directory. Never rerun `ptest --full` without a change.\n"
        "Read `docs/ptest-agent.md` (relative to the repository root) for what each ptest output means.\n"
    ).encode("utf-8")


def _pre_five_command_provider_text(provider: str) -> bytes:
    """Exact skill bytes before the five-command table.

    The 0.3.2 loop hint named the last-green-run reference and claimed
    ``ptest api`` runs all of a child. Recognized as previous managed
    content, like `_previous_provider_text`, so it upgrades in place.
    """
    description = _PRE_JEST_PROVIDER_DESCRIPTIONS[provider]
    return (
        "---\n"
        "name: ptest\n"
        f"description: {description}\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "After each edit run bare `ptest` (no project name): it runs only the tests your change reaches, changed since the last green run, no baseline or coverage needed. `ptest api` runs ALL of api, `ptest <path>` one file; `ptest --full` once when you are done, before handoff.\n"
        "Run tests only through `ptest` from the repository root. Never invoke pytest, vitest, or npm test directly. Never cd into a child directory. Never rerun `ptest --full` without a change.\n"
        "Read `docs/ptest-agent.md` (relative to the repository root) for what each ptest output means.\n"
    ).encode("utf-8")


def _pre_coverage_provider_text(provider: str) -> bytes:
    """Exact skill bytes before coverage on request (0.6).

    The handoff row named plain ``ptest --full``; it is recognized as
    previous managed content so it upgrades in place.
    """
    description = _PRE_JEST_PROVIDER_DESCRIPTIONS[provider]
    return (
        "---\n"
        "name: ptest\n"
        f"description: {description}\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "After each edit run bare `ptest` (no project name): it runs only the tests your change reaches.\n"
        "| Command | Runs |\n"
        "|---|---|\n"
        "| `ptest` | changed tests, whole repo |\n"
        "| `ptest <folder>` | changed tests under that folder |\n"
        "| `ptest <file>` | that file, always |\n"
        "| `ptest --full <folder>` | all tests under that folder |\n"
        "| `ptest --full` | integrated gate, once before handoff |\n"
        "Run tests only through `ptest` from the repository root. Never invoke pytest, vitest, or npm test directly. Never cd into a child directory. Never rerun `ptest --full` without a change.\n"
        "Read `docs/ptest-agent.md` (relative to the repository root) for what each ptest output means.\n"
    ).encode("utf-8")


def _pre_one_gate_provider_text(provider: str) -> bytes:
    """Skill shipped through 0.6.8 (gate described as once before handoff)."""
    description = _PRE_JEST_PROVIDER_DESCRIPTIONS[provider]
    return (
        "---\n"
        "name: ptest\n"
        f"description: {description}\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "After each edit run bare `ptest` (no project name): it runs only the tests your change reaches.\n"
        "| Command | Runs |\n"
        "|---|---|\n"
        "| `ptest` | changed tests, whole repo |\n"
        "| `ptest <folder>` | changed tests under that folder |\n"
        "| `ptest <file>` | that file, always |\n"
        "| `ptest --full <folder>` | all tests under that folder |\n"
        "| `ptest --full --cov` | integrated gate, once before handoff |\n"
        "Run tests only through `ptest` from the repository root. Never invoke pytest, vitest, or npm test directly. Never cd into a child directory. Never pass `--cov` while iterating. Never rerun `ptest --full` without a change.\n"
        "Read `docs/ptest-agent.md` (relative to the repository root) for what each ptest output means.\n"
    ).encode("utf-8")


def _pre_quiet_tree_provider_text(provider: str) -> bytes:
    """Skill shipped through 0.7.2 (before the whole-output and quiet-checkout rules)."""
    description = _PRE_JEST_PROVIDER_DESCRIPTIONS[provider]
    return (
        "---\n"
        "name: ptest\n"
        f"description: {description}\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "After each edit run bare `ptest` (no project name): it runs only the tests your change reaches.\n"
        "| Command | Runs |\n"
        "|---|---|\n"
        "| `ptest` | changed tests, whole repo |\n"
        "| `ptest <folder>` | changed tests under that folder |\n"
        "| `ptest <file>` | that file, always |\n"
        "| `ptest --full <folder>` | all tests under that folder |\n"
        "| `ptest --full --cov` | integrated gate, once at the end of the spec or chain, by the orchestrator |\n"
        "Run tests only through `ptest` from the repository root. Never invoke pytest, vitest, or npm test directly. Never cd into a child directory. Never pass `--cov` while iterating. Never rerun `ptest --full` without a change. Never run `ptest --full` during a task, not even to clear a `deferred N` count.\n"
        "Read `docs/ptest-agent.md` (relative to the repository root) for what each ptest output means.\n"
    ).encode("utf-8")


def _pre_push_coverage_provider_text(provider: str) -> bytes:
    """Skill shipped through 0.7.3 (coverage gate named as the end-of-spec gate)."""
    description = _PRE_JEST_PROVIDER_DESCRIPTIONS[provider]
    return (
        "---\n"
        "name: ptest\n"
        f"description: {description}\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "After each edit run bare `ptest` (no project name): it runs only the tests your change reaches.\n"
        "| Command | Runs |\n"
        "|---|---|\n"
        "| `ptest` | changed tests, whole repo |\n"
        "| `ptest <folder>` | changed tests under that folder |\n"
        "| `ptest <file>` | that file, always |\n"
        "| `ptest --full <folder>` | all tests under that folder |\n"
        "| `ptest --full --cov` | integrated gate, once at the end of the spec or chain, by the orchestrator |\n"
        "Run tests only through `ptest` from the repository root. Never invoke pytest, vitest, or npm test directly. Never cd into a child directory. Never pass `--cov` while iterating. Never rerun `ptest --full` without a change. Never run `ptest --full` during a task, not even to clear a `deferred N` count.\n"
        "Read ptest's whole output: never pipe it through grep, tail or head. Never edit, stash, check out or reset files in the checkout while a run is going.\n"
        "Read `docs/ptest-agent.md` (relative to the repository root) for what each ptest output means.\n"
    ).encode("utf-8")


def _pre_same_gate_provider_text(provider: str) -> bytes:
    """Exact 0.7.4-dev skill bytes before "the same ``ptest --full``".

    ``afc3e62``/``86163c9``: coverage at the push, unreleased. Recognised
    as previous managed content so ``ptest rules --apply`` upgrades it.
    """
    description = _PRE_JEST_PROVIDER_DESCRIPTIONS[provider]
    return (
        "---\n"
        "name: ptest\n"
        f"description: {description}\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "After each edit run bare `ptest` (no project name): it runs only the tests your change reaches.\n"
        "| Command | Runs |\n"
        "|---|---|\n"
        "| `ptest` | changed tests, whole repo |\n"
        "| `ptest <folder>` | changed tests under that folder |\n"
        "| `ptest <file>` | that file, always |\n"
        "| `ptest --full <folder>` | all tests under that folder |\n"
        "| `ptest --full` | integrated gate, once at the end of the spec or chain before a local merge, by the orchestrator |\n"
        "| `ptest --full --cov` | once more before pushing to origin |\n"
        "Run tests only through `ptest` from the repository root. Never invoke pytest, vitest, or npm test directly. Never cd into a child directory. Never pass `--cov` while iterating. Never rerun `ptest --full` without a change. Never run `ptest --full` during a task, not even to clear a `deferred N` count.\n"
        "Read ptest's whole output: never pipe it through grep, tail or head. Never edit, stash, check out or reset files in the checkout while a run is going.\n"
        "Read `docs/ptest-agent.md` (relative to the repository root) for what each ptest output means.\n"
    ).encode("utf-8")


def _pre_next_provider_text(provider: str) -> bytes:
    """Exact 0.7.x skill bytes (8050e09), before the `ptest: next:` line.

    Recognized as previous managed content so ``ptest rules --apply``
    upgrades an unedited copy in place; an edited copy is left alone (N5).
    """
    description = _PRE_JEST_PROVIDER_DESCRIPTIONS[provider]
    return (
        "---\n"
        "name: ptest\n"
        f"description: {description}\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "After each edit run bare `ptest` (no project name): it runs only the tests your change reaches.\n"
        "| Command | Runs |\n"
        "|---|---|\n"
        "| `ptest` | changed tests, whole repo |\n"
        "| `ptest <folder>` | changed tests under that folder |\n"
        "| `ptest <file>` | that file, always |\n"
        "| `ptest --full <folder>` | all tests under that folder |\n"
        "| `ptest --full` | integrated gate, once at the end of the spec or chain before a local merge, by the orchestrator |\n"
        "| `ptest --full --cov` | once more before pushing to origin |\n"
        "Run tests only through `ptest` from the repository root. Never invoke pytest, vitest, or npm test directly. Never cd into a child directory. Never pass `--cov` while iterating. Never rerun the same `ptest --full` without a change. Never run `ptest --full` during a task, not even to clear a `deferred N` count.\n"
        "Read ptest's whole output: never pipe it through grep, tail or head. Never edit, stash, check out or reset files in the checkout while a run is going.\n"
        "Read `docs/ptest-agent.md` (relative to the repository root) for what each ptest output means.\n"
    ).encode("utf-8")


def _pre_jest_provider_text(provider: str) -> bytes:
    """Exact skill bytes before the 0.12.0 jest word.

    The 0.11 `_provider_text`: the five-command table with the 0.11
    descriptions. Recognized as previous managed content, like
    `_previous_provider_text`, so unedited 0.11 skills upgrade in place.
    """
    description = _PRE_JEST_PROVIDER_DESCRIPTIONS[provider]
    return (
        "---\n"
        "name: ptest\n"
        f"description: {description}\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "After each edit run bare `ptest` (no project name): it runs only the tests your change reaches.\n"
        "| Command | Runs |\n"
        "|---|---|\n"
        "| `ptest` | changed tests, whole repo |\n"
        "| `ptest <folder>` | changed tests under that folder |\n"
        "| `ptest <file>` | that file, always |\n"
        "| `ptest --full <folder>` | all tests under that folder |\n"
        "| `ptest --full` | integrated gate, once at the end of the spec or chain before a local merge, by the orchestrator |\n"
        "| `ptest --full --cov` | once more before pushing to origin |\n"
        "Run tests only through `ptest` from the repository root. Never invoke pytest, vitest, or npm test directly. Never cd into a child directory. Never pass `--cov` while iterating. Never rerun the same `ptest --full` without a change. Never run `ptest --full` during a task, not even to clear a `deferred N` count.\n"
        "Read ptest's whole output: never pipe it through grep, tail or head. Never edit, stash, check out or reset files in the checkout while a run is going.\n"
        "Until `ptest: next:` prints, the run is not over: wait, then do what that line says.\n"
        "Read `docs/ptest-agent.md` (relative to the repository root) for what each `ptest: next:` action means.\n"
    ).encode("utf-8")


def _provider_text(provider: str) -> bytes:
    """Current generated skill: front matter plus the five-command table.

    Shared guidance (the `ptest: next:` actions, scopes, quality rules)
    lives only in `docs/ptest-agent.md`; the skill names just the loop,
    the never-rules and the wait-for-`next:` rule so the two can never
    duplicate or drift. The body stays within fifteen lines.
    """
    description = _PROVIDER_DESCRIPTIONS[provider]
    return (
        "---\n"
        "name: ptest\n"
        f"description: {description}\n"
        "---\n"
        "\n"
        "# ptest skill\n"
        "\n"
        "After each edit run bare `ptest` (no project name): it runs only the tests your change reaches.\n"
        "| Command | Runs |\n"
        "|---|---|\n"
        "| `ptest` | changed tests, whole repo |\n"
        "| `ptest <folder>` | changed tests under that folder |\n"
        "| `ptest <file>` | that file, always |\n"
        "| `ptest --full <folder>` | all tests under that folder |\n"
        "| `ptest --full` | integrated gate, once at the end of the spec or chain before a local merge, by the orchestrator |\n"
        "| `ptest --full --cov` | once more before pushing to origin |\n"
        "Run tests only through `ptest` from the repository root. Never invoke pytest, vitest, jest, or npm test directly. Never cd into a child directory. Never pass `--cov` while iterating. Never rerun the same `ptest --full` without a change. Never run `ptest --full` during a task, not even to clear a `deferred N` count.\n"
        "Read ptest's whole output: never pipe it through grep, tail or head. Never edit, stash, check out or reset files in the checkout while a run is going.\n"
        "Until `ptest: next:` prints, the run is not over: wait, then do what that line says.\n"
        "Read `docs/ptest-agent.md` (relative to the repository root) for what each `ptest: next:` action means.\n"
    ).encode("utf-8")


def _provider_target(root: Path, provider: str) -> tuple[str, Path, bytes | None, str]:
    """Validate one canonical skill target without writing.

    Returns ``(relative, target, existing, kind)`` where ``kind`` is
    ``"missing"``, ``"legacy"`` (exact pre-8cd2b54 shipped template at a
    canonical path, safe to upgrade), ``"previous"`` (exact base-commit
    template, safe to upgrade) or ``"current"`` (already in the generated
    format). Anything else raises before any write.
    """
    if provider not in _PROVIDER_SKILLS:
        raise _problem("unsupported-capability", "agent provider is not supported")
    relative = _PROVIDER_SKILLS[provider]
    parts = relative.split("/")
    cursor = root
    for part in parts[:-1]:
        cursor = cursor / part
        try:
            stamp = os.lstat(cursor)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(stamp.st_mode) or not stat.S_ISDIR(stamp.st_mode):
            raise _problem("unsafe-path", f"agent provider path {relative} is unsafe")
        if stamp.st_uid != os.getuid() or stat.S_IMODE(stamp.st_mode) & 0o022:
            raise _problem("unsafe-path", f"agent provider path {relative} is unsafe")
    target = root / relative
    try:
        stamp = os.lstat(target)
    except FileNotFoundError:
        return relative, target, None, "missing"
    if stat.S_ISLNK(stamp.st_mode) or not stat.S_ISREG(stamp.st_mode):
        raise _problem("unsafe-path", f"agent provider target {relative} is unsafe")
    if stamp.st_size > _MAX_FILE_BYTES:
        raise _problem("invalid-bound", f"agent provider target {relative} exceeds the size limit")
    try:
        current = files.read_regular(root, relative, _MAX_FILE_BYTES + 1)
    except OSError:
        raise _problem("state-unavailable", f"agent provider target {relative} is unavailable") from None
    if current == _provider_text(provider):
        return relative, target, current, "current"
    if current == _legacy_provider_text(provider):
        return relative, target, current, "legacy"
    if current in (_previous_provider_text(provider),
                   _pre_gate_provider_text(provider),
                   _pre_changed_provider_text(provider),
                   _pre_rewrite_provider_text(provider),
                   _pre_graph_provider_text(provider),
                   _pre_green_provider_text(provider),
                   _pre_loop_hint_provider_text(provider),
                   _pre_five_command_provider_text(provider),
                   _pre_coverage_provider_text(provider),
                   _pre_one_gate_provider_text(provider),
                   _pre_quiet_tree_provider_text(provider),
                   _pre_push_coverage_provider_text(provider),
                   _pre_same_gate_provider_text(provider),
                   _pre_next_provider_text(provider),
                   _pre_jest_provider_text(provider)):
        return relative, target, current, "previous"
    raise _problem("already-exists", f"agent provider target {relative} already exists")


def _guide() -> bytes:
    try:
        return importlib.resources.files("ptest").joinpath(
            "resources", "repository-agent-guide.md").read_bytes()
    except OSError:
        raise _problem("state-unavailable", "bundled repository agent guide is unavailable") from None


def _test_policy() -> bytes:
    try:
        return importlib.resources.files("ptest").joinpath(
            "resources", "test-policy.md").read_bytes()
    except OSError:
        raise _problem("state-unavailable", "bundled test policy is unavailable") from None


#: sha256 digests of known previous ``docs/ptest-test-policy.md`` bytes.
#: Same contract as ``_PREVIOUS_GUIDE_SHA256S``: repositories holding
#: exactly these bytes get an in-place policy upgrade; any other differing
#: policy file is a user edit and still raises ``already-exists``. Empty
#: in this release: the policy ships for the first time here.
_PREVIOUS_TEST_POLICY_SHA256S: frozenset[str] = frozenset()


def _policy_reference(name: str) -> str:
    if name == "AGENTS.md":
        return "Before writing or changing tests, read `docs/ptest-test-policy.md`."
    return "@docs/ptest-test-policy.md"


def _block(name: str, *, test_policy: bool = False) -> str:
    reference = ("Before running or changing tests, read `docs/ptest-agent.md`."
                 if name == "AGENTS.md" else "@docs/ptest-agent.md")
    if not test_policy:
        return f"{_MARKER_START}\n{reference}\n{_MARKER_END}\n"
    return (f"{_MARKER_START}\n{reference}\n"
            f"{_policy_reference(name)}\n{_MARKER_END}\n")


def block_variant(text: str, name: str) -> str | None:
    """Classify one instruction file's managed block, if any.

    Returns ``"base"`` for today's block, ``"policy"`` for the block with
    the test-policy reference line, and ``None`` when the file holds no
    block. Anything else inside the markers (extra text, a changed policy
    line, two blocks, unbalanced markers) raises ``invalid-config``.
    """
    starts, ends = text.count(_MARKER_START), text.count(_MARKER_END)
    if starts != ends or starts > 1:
        raise _problem("invalid-config", f"agent rules block in {name} is malformed")
    if not starts:
        return None
    begin = text.find(_MARKER_START)
    end = text.find(_MARKER_END, begin)
    if begin < 0 or end < 0:
        raise _problem("invalid-config", f"agent rules block in {name} is malformed")
    section = text[begin:end + len(_MARKER_END)]
    if section == _block(name).rstrip("\n"):
        return "base"
    if section == _block(name, test_policy=True).rstrip("\n"):
        return "policy"
    raise _problem("invalid-config", f"agent rules block in {name} is malformed")


def test_policy_installed(root: Path) -> bool:
    """True when any instruction file holds the policy block variant.

    Read-only and fail-closed: missing files simply do not count, while
    any problem (symlink, non-regular or unreadable file, malformed
    block) reports False.
    """
    try:
        return _recorded_policy_variant(Path(root))
    except Exception:
        return False


def _recorded_policy_variant(root: Path) -> bool:
    for name in _AGENT_FILES:
        try:
            stamp = os.lstat(root / name)
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if stat.S_ISLNK(stamp.st_mode):
            try:
                alias = os.readlink(root / name)
            except OSError:
                return False
            if name == "AGENTS.md" and alias == "CLAUDE.md":
                continue
            return False
        if not stat.S_ISREG(stamp.st_mode):
            return False
        if stamp.st_size > _MAX_FILE_BYTES:
            return False
        try:
            text = (root / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        if block_variant(text, name) == "policy":
            return True
    return False


def _read_regular(path: Path) -> str | None:
    try:
        stamp = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(stamp.st_mode):
        raise _problem("unsafe-path", f"agent rules target {path.name} is a symlink")
    if not stat.S_ISREG(stamp.st_mode):
        raise _problem("unsafe-path", f"agent rules target {path.name} is not a regular file")
    if stamp.st_size > _MAX_FILE_BYTES:
        raise _problem("invalid-bound", f"agent rules target {path.name} exceeds the size limit")
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise _problem("invalid-config", f"agent rules target {path.name} is not UTF-8 text") from None


def _managed_state(text: str, name: str) -> bool:
    return block_variant(text, name) is not None


# -- coverage-percent instruction lines (read-only) ---------------------------
#
# Shared by doctor's Test policy section and the opt-in test policy, which
# list these lines for the user to edit. ptest never edits user-written lines.

_GATE_SETTING = re.compile(r"(?:--cov-fail-under|fail_under)\s*[=:]?\s*\d",
                           re.IGNORECASE)
_COVERAGE_WORD = re.compile(r"coverage", re.IGNORECASE)
_PERCENT = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d+)?\s?(?:%|percent\b)",
                      re.IGNORECASE)
_INSTRUCTION_LINE_CHARS = 160
_INSTRUCTION_LINE_LIMIT = 20


@dataclass(frozen=True, slots=True)
class InstructionLine:
    """One user-written instruction line that states a coverage percentage.

    ``text`` is the stripped line cut to 160 characters. It is NOT
    sanitized: every renderer must neutralize control and markup
    characters before display.
    """

    path: str
    line: int
    text: str


@dataclass(frozen=True, slots=True)
class InstructionScan:
    lines: tuple[InstructionLine, ...] = ()
    skipped: tuple[tuple[str, str], ...] = ()
    truncated: bool = False


def _states_coverage_percent(line: str) -> bool:
    if _GATE_SETTING.search(line):
        return True
    return bool(_COVERAGE_WORD.search(line) and _PERCENT.search(line))


def _managed_line_numbers(lines: list[str]) -> frozenset[int]:
    """1-based line numbers inside paired ptest managed-block markers."""
    managed: set[int] = set()
    start: int | None = None
    for number, line in enumerate(lines, start=1):
        if _MARKER_START in line:
            start = number
        elif _MARKER_END in line and start is not None:
            managed.update(range(start, number + 1))
            start = None
    return frozenset(managed)


def coverage_instruction_lines(directory: Path) -> InstructionScan:
    """Lines in AGENTS.md/CLAUDE.md/GEMINI.md that state a coverage percentage.

    Read-only, bounded, and never raises for file state or content. Lines
    inside a paired ptest managed block are ignored. A symlink (except the
    AGENTS.md -> CLAUDE.md alias, whose target is scanned as CLAUDE.md), a
    non-regular, oversized, unreadable or non-UTF-8 file is listed in
    ``skipped`` with a plain reason and not read further. At most 20 lines
    are returned; ``truncated`` marks that more exist.
    """
    directory = Path(directory)
    found: list[InstructionLine] = []
    skipped: list[tuple[str, str]] = []
    truncated = False
    for name in _AGENT_FILES:
        if truncated:
            break
        try:
            stamp = os.lstat(directory / name)
        except FileNotFoundError:
            continue
        except OSError:
            skipped.append((name, "unreadable"))
            continue
        if stat.S_ISLNK(stamp.st_mode):
            try:
                alias = os.readlink(directory / name)
            except OSError:
                alias = None
            if not (name == "AGENTS.md" and alias == "CLAUDE.md"):
                skipped.append((name, "symlink"))
            continue
        if not stat.S_ISREG(stamp.st_mode):
            skipped.append((name, "not a regular file"))
            continue
        if stamp.st_size > _MAX_FILE_BYTES:
            skipped.append((name, "oversized"))
            continue
        try:
            raw = bytes(files.read_regular(directory, name, _MAX_FILE_BYTES + 1))
        except (C.Problem, OSError, ValueError):
            skipped.append((name, "unreadable"))
            continue
        if len(raw) > _MAX_FILE_BYTES:
            skipped.append((name, "oversized"))
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            skipped.append((name, "not UTF-8 text"))
            continue
        lines = [line.rstrip("\r") for line in text.split("\n")]
        managed = _managed_line_numbers(lines)
        for number, line in enumerate(lines, start=1):
            if number in managed or not _states_coverage_percent(line):
                continue
            if len(found) >= _INSTRUCTION_LINE_LIMIT:
                truncated = True
                break
            found.append(InstructionLine(
                path=name, line=number,
                text=line.strip()[:_INSTRUCTION_LINE_CHARS]))
    return InstructionScan(lines=tuple(found), skipped=tuple(skipped),
                           truncated=truncated)


def _close_quietly(fd: int | None) -> None:
    if fd is None:
        return
    try:
        os.close(fd)
    except OSError:
        pass


def _open_dir_fd(path: Path) -> int:
    try:
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise _problem("state-unavailable", f"agent rules directory {path} is unavailable") from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _problem("unsafe-path", f"agent rules directory {path} is a symlink") from None
        raise _problem("state-unavailable", f"agent rules directory {path} is unavailable") from None


def _open_component(parent_fd: int, name: str) -> int:
    """Open one child directory without following a trailing symlink."""
    files.validate_single_name(name)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                     dir_fd=parent_fd)
    except FileNotFoundError:
        raise _problem("state-unavailable", f"agent rules directory {name} is unavailable") from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _problem("unsafe-path", f"agent rules path {name} is a symlink") from None
        raise _problem("unsafe-path", f"agent rules path {name} is not a directory") from None
    stamp = os.fstat(fd)
    if not stat.S_ISDIR(stamp.st_mode):
        _close_quietly(fd)
        raise _problem("unsafe-path", f"agent rules path {name} is not a directory")
    return fd


def _walk_existing(root_fd: int, parts: list[str]) -> int:
    """Open every path component no-follow; returns the deepest fd.

    The caller owns the returned fd (which is ``root_fd`` when ``parts``
    is empty). Intermediates are closed before return.
    """
    fd = root_fd
    try:
        for part in parts:
            child = _open_component(fd, part)
            if fd is not root_fd:
                _close_quietly(fd)
            fd = child
        return fd
    except Exception:
        if fd is not root_fd:
            _close_quietly(fd)
        raise


def _write_fully(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        view = view[os.write(fd, view):]
    os.fsync(fd)


def _ensure_child_fd(parent_fd: int, name: str) -> tuple[int, bool, tuple[int, int]]:
    """Ensure one chain component below an open parent directory.

    Returns ``(child_fd, created, identity)`` where ``created`` is true
    only when this call created the directory via ``mkdir``; a directory
    won by a concurrent creator reports ``created=False`` so rollback
    never removes it. The caller owns ``child_fd``.
    """
    files.validate_single_name(name)
    try:
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=parent_fd)
    except FileNotFoundError:
        child = None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _problem("unsafe-path", f"agent rules path {name} is a symlink") from None
        raise _problem("unsafe-path", f"agent rules path {name} is not a directory") from None
    if child is not None:
        stamp = os.fstat(child)
        if (not stat.S_ISDIR(stamp.st_mode) or stamp.st_uid != os.getuid()
                or stat.S_IMODE(stamp.st_mode) & 0o022):
            _close_quietly(child)
            raise _problem("unsafe-path", f"agent rules directory {name} is unsafe")
        return child, False, (stamp.st_dev, stamp.st_ino)
    try:
        os.mkdir(name, 0o700, dir_fd=parent_fd)
    except FileExistsError:
        return _ensure_child_fd(parent_fd, name)
    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=parent_fd)
    try:
        stamp = os.fstat(child)
        if not stat.S_ISDIR(stamp.st_mode) or stamp.st_uid != os.getuid():
            raise _problem("unsafe-path", f"agent rules directory {name} failed creation checks")
        os.fchmod(child, 0o700)
        return child, True, (stamp.st_dev, stamp.st_ino)
    except Exception:
        _close_quietly(child)
        raise


def _ensure_tree(root_fd: int, root: Path, parts: list[str],
                 created_dirs: list[tuple[Path, tuple[int, int]]]) -> int:
    """Ensure every component below an open root directory, no-follow.

    Returns the deepest fd (``root_fd`` when ``parts`` is empty); the
    caller owns it. Only directories this invocation created are
    recorded with their device/inode identity.
    """
    fd = root_fd
    cursor = root
    try:
        for part in parts:
            child, created, identity = _ensure_child_fd(fd, part)
            cursor = cursor / part
            if created:
                created_dirs.append((cursor, identity))
            if fd is not root_fd:
                _close_quietly(fd)
            fd = child
        return fd
    except Exception:
        if fd is not root_fd:
            _close_quietly(fd)
        raise


def _create_leaf(parent_fd: int, name: str, data: bytes) -> tuple[int, int]:
    """Exclusively create one leaf file below an open parent directory.

    Returns the created device/inode identity while the file is still
    referenced descriptor-relatively, so rollback can verify ownership.
    """
    files.validate_single_name(name)
    payload = bytes(data)
    try:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o644, dir_fd=parent_fd)
    except FileExistsError:
        raise _problem("already-exists", f"agent rules target {name} already exists") from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _problem("unsafe-path", f"agent rules target {name} is a symlink") from None
        if exc.errno == errno.ENOENT:
            raise _problem("state-unavailable", f"parent for agent rules target {name} is unavailable") from None
        if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise _problem("state-unavailable", f"agent rules target {name} is unavailable") from None
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise _problem("capacity-exceeded", f"agent rules target {name} exceeded capacity") from None
        raise _problem("unsafe-path", f"agent rules target {name} cannot be created") from None
    try:
        try:
            _write_fully(fd, payload)
            stamp = os.fstat(fd)
            if (not stat.S_ISREG(stamp.st_mode) or stamp.st_nlink != 1
                    or stamp.st_uid != os.getuid()
                    or stat.S_IMODE(stamp.st_mode) != 0o644):
                raise _problem("unsafe-path", f"agent rules target {name} failed creation checks")
            identity = (stamp.st_dev, stamp.st_ino)
        except Exception:
            try:
                os.ftruncate(fd, 0)
                os.fsync(fd)
            except OSError:
                pass
            try:
                owned = os.fstat(fd)
                current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if (current.st_dev, current.st_ino) == (owned.st_dev, owned.st_ino):
                    os.unlink(name, dir_fd=parent_fd)
                    try:
                        os.fsync(parent_fd)
                    except OSError:
                        pass
            except OSError:
                pass
            raise
        try:
            os.fsync(parent_fd)
        except OSError:
            pass
        return identity
    finally:
        _close_quietly(fd)


def _read_leaf_fd(fd: int, name: str) -> bytes:
    """Read bounded bytes from an open regular-file descriptor."""
    chunks: list[bytes] = []
    remaining = _MAX_FILE_BYTES + 1
    while remaining > 0:
        piece = os.read(fd, min(8192, remaining))
        if not piece:
            break
        chunks.append(piece)
        remaining -= len(piece)
    return b"".join(chunks)


def _require_expect_bytes(parent_fd: int, name: str,
                          original_identity: tuple[int, int],
                          expect_bytes: bytes) -> None:
    """Require current leaf bytes to still match a prior verified read."""
    try:
        probe = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=parent_fd)
    except OSError:
        raise _problem("unsafe-path", f"agent rules target {name} changed during apply") from None
    try:
        fresh = os.fstat(probe)
        if ((fresh.st_dev, fresh.st_ino) != original_identity
                or _read_leaf_fd(probe, name) != expect_bytes):
            raise _problem("unsafe-path", f"agent rules target {name} changed during apply")
    finally:
        _close_quietly(probe)


def _replace(root: Path, path: Path, text: str, *, mode: int,
             expect_identity: tuple[int, int] | None = None,
             expect_bytes: bytes | None = None) -> tuple[int, int]:
    """Atomically replace a validated regular file without following links.

    Every ancestor is retained as a no-follow descriptor from ``root``.
    The mode is set with ``fchmod`` and synced on the temporary
    descriptor *before* publication, so nothing published can remain
    unjournaled: every failure point that can raise sits before
    ``os.replace``, and everything after it is non-raising cleanup.

    ``expect_identity``/``expect_bytes`` carry a previously verified
    ownership precondition (used by rollback) into the initial and
    pre-publication checks, so a file swapped between verification and
    replacement is rejected instead of overwritten. Normal updates pass
    the original bytes to preserve the content precondition. Returns
    the published device/inode identity.
    """
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise _problem("unsafe-path", f"agent rules target {path.name} escapes the repository") from None
    parts = list(relative.parts)
    if not parts:
        raise _problem("unsafe-path", "agent rules target is the repository root")
    name = parts[-1]
    files.validate_single_name(name)
    payload = text.encode("utf-8")
    root_fd = _open_dir_fd(root)
    temporary: str | None = None
    try:
        parent_fd = _walk_existing(root_fd, parts[:-1])
        try:
            try:
                original = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                raise _problem("state-unavailable", f"agent rules target {name} is unavailable") from None
            except OSError:
                raise _problem("unsafe-path", f"agent rules target {name} is unsafe") from None
            if stat.S_ISLNK(original.st_mode) or not stat.S_ISREG(original.st_mode):
                raise _problem("unsafe-path", f"agent rules target {name} is unsafe")
            original_identity = (original.st_dev, original.st_ino)
            if expect_identity is not None and original_identity != expect_identity:
                raise _problem("unsafe-path", f"agent rules target {name} changed during apply")
            if expect_bytes is not None:
                _require_expect_bytes(parent_fd, name, original_identity, expect_bytes)
            temporary = f".{name}.ptest-{secrets.token_hex(8)}"
            fd = None
            try:
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o644, dir_fd=parent_fd)
                _write_fully(fd, payload)
                temp_stamp = os.fstat(fd)
                temp_identity = (temp_stamp.st_dev, temp_stamp.st_ino)
                os.fchmod(fd, stat.S_IMODE(mode))
                os.fsync(fd)
            finally:
                _close_quietly(fd)
            try:
                current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except OSError:
                raise _problem("unsafe-path", f"agent rules target {name} changed during apply") from None
            if stat.S_ISLNK(current.st_mode) or (current.st_dev, current.st_ino) != original_identity:
                raise _problem("unsafe-path", f"agent rules target {name} changed during apply")
            if expect_bytes is not None:
                _require_expect_bytes(parent_fd, name, original_identity, expect_bytes)
            os.replace(temporary, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            try:
                os.fsync(parent_fd)
            except OSError:
                pass
            return temp_identity
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary, dir_fd=parent_fd)
                except OSError:
                    pass
            if parent_fd is not root_fd:
                _close_quietly(parent_fd)
    finally:
        _close_quietly(root_fd)


# sha256 digests of known previous ``docs/ptest-agent.md`` bytes.
# Repositories holding exactly these bytes get an in-place guide upgrade;
# any other differing guide is a user edit and still raises
# ``already-exists``. One entry per shipped version of
# ``src/ptest/resources/repository-agent-guide.md`` (`ptest init` writes
# the resource bytes verbatim, so each shipped version is exactly what
# some repo holds); each comment names a shipped commit whose
# ``git show <commit>:src/ptest/resources/repository-agent-guide.md``
# hashes to the entry below it. See
# ``test_every_shipped_guide_version_hashes_into_previous_set``.
_PREVIOUS_GUIDE_SHA256S = frozenset({
    # fa5483c (0.10.0-0.11.0): guide before the 0.12.0 jest word.
    "9d18282f56322d16c4ac8f9afff55ed5849b5c2e73fdf28836b01ab5bf7c5f0b",
    # c85be09 (0.8.0-0.9.1): guide before the 0.10.0 slow-tests advice line.
    "e1aa13f84669c02b9fbb47f11352f42fa880137e6527b7c42fadd1a871d0870f",
    # 2ba3ae4 (0.8.0 dev tip): guide before the "report a repeated rerun-once" wording.
    "e26fdc9121733397832a9520683ee5ebb1c3a2a0e04b31e5ba9776b2a77d0533",
    # 8050e09 (0.7.6-0.7.7): guide before the 0.8.0 `ptest: next:` rewrite.
    "227c921602076a4ba7128069e04c74ee295b89ec5238a84edffcab99776c8e09",
    # 681333f (0.7.4-0.7.5): guide before the 0.7.6 full_triggers and last-full-run rows.
    "ca8bc17c3196b5b19eefe0c721d081addf87ba9b1e93d043b9af153e20ee0ec9",
    # 6671632 (0.7.4 dev tip): guide before the "same ptest --full" wording.
    "bedaf0a8cdc35e462f263689457f5f9d36048132a872b23d0b5e786a6fe704a9",
    # 86163c9 (0.7.4 dev): G7 wording before the G4 rows.
    "6b667d94ed1e4144c5f3cd207c59a388aab54fcf133df72e0c0bd3a50c28dc33",
    # 262a1a6 (0.7.3): guide before 0.7.4 (coverage at push, dynamic reference, last-gate rows).
    "b7c666d8a87aab5bdb15ed55954ec45ee5ef2ae469323a0a9dc77702453c115e",
    # 2c1be1d (0.7.0-0.7.2): guide before the whole-output and quiet-checkout rules.
    "d100a12a27f0324ad734754526373989b34140cf9b052b40724078c473bde514",
    # 6f3ac15 (0.7.0 branch, T5): one-gate guide before the R44 fingerprint row fix.
    "163c9d0b41d75ce124142e5a3ed1edc62a9d942c3630616a5473bcbf59c58495",
    # 4162818 (0.7.0 branch): guide before the stacked-worktree --base sentence.
    "dc1a47abd942e156343c611e5c90e88d1c76ec2300d8ad81e0fd02cfbf35108d",
    # 5bf685a (0.6.8; shipped since eec56bd 0.6.0): guide before one-gate wording.
    "fe34d675cd084be355eed5e5f71dc7c8f42a4fe1029e1c2d02802352dc165938",
    # 0.5.3: guide before coverage on request (handoff was plain --full).
    "9e29563062005a253578552c5551f40cad940bf7a53e1bd7f1240870aaa9dc32",
    # 732d811: guide shipped before native Vitest full-result reuse.
    "6480e8baa993129c6aeee79a9612af2503af117a08ee3e9af203a20361d73511",
    # 93940f4: guide as shipped on main before the G1 cleanup.
    "0b2ea261830578734a9f724e134a1207c651baa160d60b05fe0f025438dd96c6",
    # 66822ca.
    "fd5645f89deb506715c7cf7110ba51b5e3c0146675031e3799efd6c0f9f2df46",
    # 7914c2a (also what the 3f399fb release wrote).
    "22babcd66d575ec65c481c747a8527b9b2ad0b8f206f8d83c0dafa8254c4691c",
    # 73b01b9.
    "1fd32e2c9987144b265ba8e1d76e12d398b7e09af6d2aa1a5edb56900520e2cc",
    # be7c27e.
    "f6f40e2e94e2f66fa548b92ac9622f2c60e20bd36a6c7f2b4cb9774b9747d230",
    # 0c2cb7a: base-commit guide (first fast-forward-gate version).
    "72f2a5bbfcafc9b74cc2d1a7e621fe6784f67f701315d0503eef06e866989e68",
    # fe76ce0.
    "5ff71de45dccc61b34b522c707a41cf6d0c599499be56f83b5867a340bdcf470",
    # e6610a7.
    "0c7cf1594cdfed4579f1b796485998ada1dee5a34ba72366ac3ccd69a7c4e692",
    # 34d5e53.
    "078dc0339477537f34a3f5a6fa380cd794c942c50a015fbbc98613e5461b5096",
    # a86393c (initial snapshot).
    "5d6319fdc79f1819985afabe469ce7adb08bea27a11938b5dd0f0e3b179e7ea2",
    # 5f12d84: guide before the run-output status lines.
    "a9d5171f5023ffe732474be096d85e33cf5873f5b99469b61320ea3180f807a3",
    # 42bf3be: guide before the --changed default loop.
    "0e30bbbc2462dbe178c50ab60c219e2bcb071400f80812fcf89cca99294ad0b2",
    # c183837 (also the c01a4f8 base): guide before sampled evidence review.
    "a8f6346d401010b75cc1e402069eb8e6beb41f0edda58972c02b6ff38f9a8caa",
    # b29b691: rewritten agent guide (before bare-child routing and the
    # never-weaken failure wording).
    "3e01c053ffb8f817967d2950d95dc7d39076e31541e591770844291989a66e9b",
    # e9749ca: never-weaken wording, bare-child and --full <child> rows.
    "63f5e055284cdb6379e9237cc88f0825e8d65e8bf02fd3a4e427298d40d64f42",
    # e665963: feature parent guide before the natural-loop reconciliation.
    "f151ca5d379597b20a4dbe97e064139660d973e4169869ff23a245e564253af0",
    # c22619f: main parent guide before doctor guidance was restored.
    "09e59492e026c83bc8e51268bfd18e64b978736531e3a27b80a0a580ee1127ec",
    # 5467c52: base-commit guide (last guide change before the
    # changed-by-default graph-selection loop).
    "2c9ec366c57d69f24053268632132915938098f1ff540dade0963b8206667fe7",
    # 1e1d270: guide before the last-green-run reference (branch-base diff
    # wording for what "changed" means).
    "f079e0d36f0526ab07b405c59b3204788f40c35bc1965e0985a7868cda7460d6",
    # e70de73 (0.3.1): guide before the bare-ptest/project-name clarification.
    "fb72facbfe7e1104f7f59158d4fe5c01d1a133d5a0ca85feefb868c944f8f0dc",
    # 4e26676 (0.3.2): guide before the five-command table (last-green-run
    # reference, per-child rows, baseline/coverage wording).
    "5fd9544b2fbbb648cd32e51a820c57231dd2ff7e840314923e359724ca304aa5",
    # 80392ca (0.3.3-0.3.5): guide before the config-uncommitted row.
    "4fd66f8dea3d1fa6bdb691daa0fe329ec54dd43670a0e2d88bb297552e621f9d",
    # fcdfe1e: guide with the config-uncommitted row before the
    # update-this-branch reword (R1 review fix round 1).
    "8bb7d5d62b1ae957c59d9c27c943d6e5710e17b63085eda84c55e43df3643322",
    # 0.3.6-0.3.7: guide before the `waiting: <reason>` wait-line row.
    "2639d68b4727643280c02301e1f21c6813dbcce4596d04b5666f2d0fb6b081c2",
    # 0.3.8: guide before the 0.4.0 full-gate workflow.
    "ed005461b423ccc09fd50433c6fdb0fc0ffceb2f95caf80f158a70ae1e7ede82",
    # 0.4.0-0.4.1: guide before the update rows.
    "00ae397ca4360593e329854af6cf4ce6b24624195d2a3083c3379128f771af44",
    # 0.4.2-0.4.4: guide before the no-judgement-flags rule.
    "73c4bad038149411c57473d12c6c7a6e7dbcbf99be9af5ba5955d4f09e45ce90",
    # 0.4.5 draft (7d3f3cd): before per-case timeout remedies.
    "4c91d313e814937be378f16241bf54b2131efdabe1e9d9c444d326452f7652bf",
    # 0.4.5 draft (cd37373): before fixed-limit timeout wording.
    "ee94fdd088deb85016b8064051427651df0f9c9e34556b80364b33049abc0b9c",
    # 72773a3 (0.4.5-0.4.6): guide before the ptest release and monorepo
    # child-skip rows.
    "39c1333a9eed0449ef1a27920f24fa682246a94961faabecd7c1029d6b951233",
    # 8187902 (0.4.7 draft): ptest release row at 101 lines.
    "67e429c2b41d68651e0ef3972e56e4e22e406e49d03325ffa43f470d6a285ffe",
    # T2 (3739452): guide with the hardcoded `api/openapi.json` example,
    # before the `<sibling>` placeholder fix.
    "0796048d2da2f2e150e8b026947a000c34d38dd989ab051621e2654a3154a980",
    # e71ff90 (0.4.7 draft): ptest release row, before the child-skip rows.
    "a9aced45ed86ac1f390e6371aeb1dc8896c0214ef737baa04fc0dddfc5d7ede8",
    # 21b7712 (0.4.7 draft): child-skip rows, before the ptest release row.
    "f4faf6c682dc1052a5a2d98d661f2166210b339b5a5920060835e8cd54b608c4",
    # 04d968c (0.4.8-0.4.9): guide before the post-test-stall row.
    "874642905132b63140bff23f991399f5f008404463696a4680eb64bacf16af4e",
    # 4fb5935 (0.4.10): guide before dependency-recorded selection rows.
    "fa30a22ce8eb88a1687437fe8f8578c16e81b46ce54af2a955db6b565b8fc062",
    # bbf1260 (0.5.2): guide before the Writing tests section.
    "5ac1f26cabd7413c4e68456aae4aa6345c4678d6dca769855463d3e2d196d2d2",
})


def _guide_kind(existing: str | None, guide: bytes) -> str:
    """Classify an installed guide: missing, current, or previous managed."""
    if existing is None:
        return "missing"
    raw = existing.encode("utf-8")
    if raw == guide:
        return "current"
    if hashlib.sha256(raw).hexdigest() in _PREVIOUS_GUIDE_SHA256S:
        return "previous"
    raise _problem("already-exists", "docs/ptest-agent.md already exists and is not ptest-managed")


def _policy_kind(existing: str | None, policy: bytes) -> str:
    """Classify an installed test policy file: missing, current, or previous.

    A policy file that is neither current nor a known previous version is
    a user edit and raises ``already-exists`` before any write.
    """
    if existing is None:
        return "missing"
    raw = existing.encode("utf-8")
    if raw == policy:
        return "current"
    if hashlib.sha256(raw).hexdigest() in _PREVIOUS_TEST_POLICY_SHA256S:
        return "previous"
    raise _problem("already-exists",
                   "docs/ptest-test-policy.md already exists and is not ptest-managed")


def _previous_skill_bytes(provider: str) -> tuple[bytes, ...]:
    """Recognised older skill bytes for one provider (never the current)."""
    return (
        _legacy_provider_text(provider),
        _previous_provider_text(provider),
        _pre_gate_provider_text(provider),
        _pre_changed_provider_text(provider),
        _pre_rewrite_provider_text(provider),
        _pre_graph_provider_text(provider),
        _pre_green_provider_text(provider),
        _pre_loop_hint_provider_text(provider),
        _pre_five_command_provider_text(provider),
        _pre_coverage_provider_text(provider),
        _pre_one_gate_provider_text(provider),
        _pre_quiet_tree_provider_text(provider),
        _pre_push_coverage_provider_text(provider),
        _pre_same_gate_provider_text(provider),
        _pre_next_provider_text(provider),
        _pre_jest_provider_text(provider),
    )


def _refresh_targets(root: Path) -> list[tuple[str, Path, bytes, bytes]]:
    """Managed files that are a recognised older ptest version.

    ``(relative, path, existing, replacement)`` for the guide and for each
    installed provider skill, classified exactly as ``apply`` classifies
    them (``_guide_kind`` hashes, ``_provider_target``), so a file counted
    here is one ``apply`` and ``refresh`` will rewrite. Missing, current,
    user-edited or unsafe files are never targets.
    """
    root = Path(root)
    targets: list[tuple[str, Path, bytes, bytes]] = []
    guide = _guide()
    try:
        raw = files.read_regular(root, _GUIDE_PATH, _MAX_FILE_BYTES + 1)
    except (C.Problem, OSError, ValueError):
        raw = None
    if (raw is not None and raw != guide
            and hashlib.sha256(bytes(raw)).hexdigest() in _PREVIOUS_GUIDE_SHA256S):
        targets.append((_GUIDE_PATH, root / _GUIDE_PATH, bytes(raw), guide))
    if test_policy_installed(root):
        policy = _test_policy()
        try:
            existing_policy = files.read_regular(
                root, TEST_POLICY_PATH, _MAX_FILE_BYTES + 1)
        except (C.Problem, OSError, ValueError):
            existing_policy = None
        if (existing_policy is not None and bytes(existing_policy) != policy
                and hashlib.sha256(bytes(existing_policy)).hexdigest()
                in _PREVIOUS_TEST_POLICY_SHA256S):
            targets.append((TEST_POLICY_PATH, root / TEST_POLICY_PATH,
                            bytes(existing_policy), policy))
    for provider in SUPPORTED_AGENTS:
        try:
            relative, target, existing, kind = _provider_target(root, provider)
        except (C.Problem, OSError):
            continue
        if kind in ("legacy", "previous") and existing is not None:
            targets.append((relative, target, bytes(existing),
                            _provider_text(provider)))
    return targets


def guidance_outdated(root: Path) -> bool:
    """True when ``refresh`` (and so ``rules --apply``) would update a file.

    Read-only and fail-closed: any problem reports False, so the warning
    only ever names a refresh that can actually clear it.
    """
    try:
        return bool(_refresh_targets(root))
    except Exception:
        return False


def refresh(root: Path) -> RulesResult:
    """Rewrite only older ptest-managed guidance in place.

    Never creates a file, never touches AGENTS.md/CLAUDE.md/GEMINI.md, and
    never overwrites a user edit (each write re-checks the bytes it read).
    Each file is replaced atomically on its own.
    """
    root = Path(root)
    details = []
    for relative, target, existing, replacement in _refresh_targets(root):
        try:
            stamp = os.lstat(target)
            _replace(root, target, replacement.decode("utf-8"),
                     mode=stat.S_IMODE(stamp.st_mode), expect_bytes=existing)
        except OSError as error:
            raise _problem("state-unavailable",
                           f"agent guidance {relative} could not be refreshed: "
                           f"{error.strerror or 'write failed'}") from None
        details.append(_detail(relative, "updated"))
    return RulesResult(changed=bool(details),
                       actions=tuple(f"update {item.target}" for item in details),
                       details=tuple(details))


def _validated(root: Path) -> tuple[Path, dict[str, str | None], bytes, str]:
    root = Path(root).resolve(strict=True)
    if not root.is_dir():
        raise _problem("unsafe-path", "agent rules root is not a directory")
    guide = _guide()
    docs = root / "docs"
    if docs.exists() or docs.is_symlink():
        if docs.is_symlink() or not docs.is_dir():
            raise _problem("unsafe-path", "agent rules docs directory is unsafe")
    existing_guide = _read_regular(root / _GUIDE_PATH) if docs.exists() else None
    kind = _guide_kind(existing_guide, guide)
    agents = root / "AGENTS.md"
    try:
        agent_stamp = os.lstat(agents)
    except FileNotFoundError:
        agent_stamp = None
    if agent_stamp is not None and stat.S_ISLNK(agent_stamp.st_mode):
        # A checked-in AGENTS.md -> CLAUDE.md alias is a common local convention.
        # It is the only symlink shape we permit; all other links remain a refused
        # write boundary. The canonical CLAUDE file receives the single block.
        if os.readlink(agents) != "CLAUDE.md":
            raise _problem("unsafe-path", "agent rules target AGENTS.md is a symlink")
        agent_text = None
    else:
        agent_text = _read_regular(agents)
    texts = {"AGENTS.md": agent_text,
             "CLAUDE.md": _read_regular(root / "CLAUDE.md"),
             "GEMINI.md": _read_regular(root / "GEMINI.md")}
    if agent_stamp is not None and stat.S_ISLNK(agent_stamp.st_mode) and texts["CLAUDE.md"] is None:
        raise _problem("unsafe-path", "AGENTS.md alias target CLAUDE.md is unavailable")
    for name, text in texts.items():
        if text is not None:
            _managed_state(text, name)
    return root, texts, guide, kind


def preview(root: Path, *, agents: tuple[str, ...] = (),
            test_policy: bool = False) -> RulesPlan:
    policy = bool(test_policy) or test_policy_installed(root)
    root, texts, guide, guide_kind = _validated(root)
    providers = tuple(dict.fromkeys(agents))
    for provider in providers:
        if provider not in _PROVIDER_SKILLS:
            raise _problem("unsupported-capability", "agent provider is not supported")
    actions: list[str] = []
    details: list[C.ActionRecord] = []
    if guide_kind == "missing":
        actions.append("create docs/ptest-agent.md")
        details.append(_detail(_GUIDE_PATH, "would create"))
    elif guide_kind == "previous":
        actions.append("update docs/ptest-agent.md")
        details.append(_detail(_GUIDE_PATH, "would update"))
    else:
        actions.append(f"already present {_GUIDE_PATH}")
        details.append(_detail(_GUIDE_PATH, "already present"))
    if policy:
        policy_bytes = _test_policy()
        policy_kind = _policy_kind(
            _read_regular(root / TEST_POLICY_PATH), policy_bytes)
        if policy_kind == "missing":
            actions.append(f"create {TEST_POLICY_PATH}")
            details.append(_detail(TEST_POLICY_PATH, "would create"))
        elif policy_kind == "previous":
            actions.append(f"update {TEST_POLICY_PATH}")
            details.append(_detail(TEST_POLICY_PATH, "would update"))
        else:
            actions.append(f"already present {TEST_POLICY_PATH}")
            details.append(_detail(TEST_POLICY_PATH, "already present"))
    existing = [name for name, text in texts.items() if text is not None]
    targets = existing or ["AGENTS.md"]
    for name in targets:
        text = texts[name]
        if text is None:
            actions.append(f"create {name}")
            details.append(_detail(name, "would create"))
        elif policy and block_variant(text, name) == "base":
            actions.append(f"add test-policy reference to {name}")
            details.append(_detail(name, "would update"))
        elif not _managed_state(text, name):
            actions.append(f"append managed reference to {name}")
            details.append(_detail(name, "would update"))
        else:
            actions.append(f"already present {name}")
            details.append(_detail(name, "already present"))
    for provider in providers:
        relative, _, _, kind = _provider_target(root, provider)
        if kind == "missing":
            actions.append(f"create {relative}")
            details.append(_detail(relative, "would create"))
        elif kind in ("legacy", "previous"):
            actions.append(f"update {relative}")
            details.append(_detail(relative, "would update"))
        else:
            actions.append(f"already present {relative}")
            details.append(_detail(relative, "already present"))
    return RulesPlan(actions=tuple(actions), details=tuple(details))


def _current_file(root: Path, parts: list[str]) -> tuple[bytes | None, tuple[int, int] | None]:
    """Read one repository-relative file without following symlinks.

    Returns ``(None, None)`` when the leaf is absent; raises on any
    uncertain identity (substituted ancestors, symlinks, non-regular
    files, unreadable inputs) so rollback leaves the entry in place.
    """
    root_fd = _open_dir_fd(root)
    try:
        parent_fd = _walk_existing(root_fd, parts[:-1])
        try:
            name = parts[-1]
            try:
                stamp = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return None, None
            except OSError:
                raise _problem("unsafe-path", f"agent rules target {name} is unsafe") from None
            if stat.S_ISLNK(stamp.st_mode) or not stat.S_ISREG(stamp.st_mode):
                raise _problem("unsafe-path", f"agent rules target {name} is unsafe")
            identity = (stamp.st_dev, stamp.st_ino)
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=parent_fd)
            except OSError:
                raise _problem("unsafe-path", f"agent rules target {name} is unsafe") from None
            try:
                fresh = os.fstat(fd)
                if (not stat.S_ISREG(fresh.st_mode)
                        or (fresh.st_dev, fresh.st_ino) != identity):
                    raise _problem("unsafe-path", f"agent rules target {name} changed during apply")
                chunks: list[bytes] = []
                remaining = _MAX_FILE_BYTES + 1
                while remaining > 0:
                    piece = os.read(fd, min(8192, remaining))
                    if not piece:
                        break
                    chunks.append(piece)
                    remaining -= len(piece)
                return b"".join(chunks), identity
            finally:
                _close_quietly(fd)
        finally:
            if parent_fd is not root_fd:
                _close_quietly(parent_fd)
    finally:
        _close_quietly(root_fd)


def _relative_parts(root: Path, path: Path) -> list[str] | None:
    try:
        return list(path.relative_to(root).parts)
    except ValueError:
        return None


def _rollback(root: Path,
              created_files: list[tuple[Path, bytes, tuple[int, int]]],
              created_dirs: list[tuple[Path, tuple[int, int]]],
              updated_files: list[tuple[Path, bytes, int, bytes, tuple[int, int]]]) -> list[str]:
    """Restore owned guidance mutations; never touch concurrent edits.

    Ownership is verified by device/inode identity recorded at write
    time, so a concurrent same-byte replacement under a new inode is
    recognized as foreign. Every traversal is descriptor-relative and
    modes are restored with ``fchmod``; anything whose identity is
    uncertain is left in place and reported. Returns the list of owned
    changes that could not be safely reverted.
    """
    incomplete: list[str] = []
    for path, original, mode, written, identity in reversed(updated_files):
        parts = _relative_parts(root, path)
        if not parts:
            incomplete.append(f"{path.name} changed during apply and was left in place")
            continue
        try:
            current, current_identity = _current_file(root, parts)
        except (OSError, Problem):
            incomplete.append(f"{path.name} changed during apply and was left in place")
            continue
        if current is None or current_identity != identity or current != written:
            incomplete.append(f"{path.name} changed during apply and was left in place")
            continue
        try:
            _replace(root, path, original.decode("utf-8"), mode=stat.S_IMODE(mode),
                     expect_identity=identity, expect_bytes=written)
        except (OSError, Problem, UnicodeError):
            incomplete.append(f"{path.name} could not be restored")
    for path, written, identity in reversed(created_files):
        parts = _relative_parts(root, path)
        if not parts:
            incomplete.append(f"{path.name} changed during apply and was left in place")
            continue
        try:
            current, current_identity = _current_file(root, parts)
        except (OSError, Problem):
            incomplete.append(f"{path.name} changed during apply and was left in place")
            continue
        if current is None:
            continue
        if current_identity != identity or current != written:
            incomplete.append(f"{path.name} changed during apply and was left in place")
            continue
        root_fd = _open_dir_fd(root)
        try:
            parent_fd = _walk_existing(root_fd, parts[:-1])
            try:
                check = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
                if (check.st_dev, check.st_ino) != identity:
                    incomplete.append(f"{path.name} changed during apply and was left in place")
                    continue
                try:
                    os.unlink(parts[-1], dir_fd=parent_fd)
                    try:
                        os.fsync(parent_fd)
                    except OSError:
                        pass
                except OSError:
                    incomplete.append(f"{path.name} could not be removed")
            finally:
                if parent_fd is not root_fd:
                    _close_quietly(parent_fd)
        except (OSError, Problem):
            incomplete.append(f"{path.name} could not be removed")
        finally:
            _close_quietly(root_fd)
    for directory, identity in reversed(created_dirs):
        parts = _relative_parts(root, directory)
        if not parts:
            incomplete.append(f"{directory.name} could not be removed")
            continue
        root_fd = _open_dir_fd(root)
        try:
            parent_fd = _walk_existing(root_fd, parts[:-1])
            try:
                try:
                    stamp = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError:
                    incomplete.append(f"{directory.name} could not be removed")
                    continue
                if (not stat.S_ISDIR(stamp.st_mode)
                        or (stamp.st_dev, stamp.st_ino) != identity):
                    incomplete.append(
                        f"{directory.name} changed during apply and was left in place")
                    continue
                try:
                    os.rmdir(parts[-1], dir_fd=parent_fd)
                    try:
                        os.fsync(parent_fd)
                    except OSError:
                        pass
                except OSError:
                    incomplete.append(f"{directory.name} could not be removed")
            finally:
                if parent_fd is not root_fd:
                    _close_quietly(parent_fd)
        except (OSError, Problem):
            incomplete.append(f"{directory.name} could not be removed")
        finally:
            _close_quietly(root_fd)
    return incomplete


def installed_providers(root: Path) -> tuple[str, ...]:
    """Providers whose ptest skill file is installed and ptest-managed.

    Current, legacy and previous templates count; a missing skill or one
    the user edited (or an unsafe path) never does, so refreshing these
    never creates a skill nobody asked for nor overwrites a user's edit.
    """
    found = []
    for provider in SUPPORTED_AGENTS:
        try:
            kind = _provider_target(Path(root), provider)[3]
        except (C.Problem, OSError):
            continue
        if kind in ("current", "legacy", "previous"):
            found.append(provider)
    return tuple(found)


def apply(root: Path, *, agents: tuple[str, ...] = (),
          test_policy: bool = False) -> RulesResult:
    policy = bool(test_policy) or test_policy_installed(root)
    root, texts, guide, guide_kind = _validated(root)
    providers = tuple(dict.fromkeys(agents))
    plan = preview(root, agents=providers, test_policy=test_policy)
    pending = [item for item in plan.details if item.action in ("would create", "would update")]
    if not pending:
        return RulesResult(changed=False, actions=plan.actions, details=plan.details)
    created_files: list[tuple[Path, bytes, tuple[int, int]]] = []
    created_dirs: list[tuple[Path, tuple[int, int]]] = []
    updated_files: list[tuple[Path, bytes, int, bytes, tuple[int, int]]] = []

    def create_file(relative: str, data: bytes) -> None:
        parts = relative.split("/")
        root_fd = _open_dir_fd(root)
        try:
            parent_fd = _ensure_tree(root_fd, root, parts[:-1], created_dirs)
            try:
                identity = _create_leaf(parent_fd, parts[-1], data)
            finally:
                if parent_fd is not root_fd:
                    _close_quietly(parent_fd)
            created_files.append((root.joinpath(*parts), bytes(data), identity))
        finally:
            _close_quietly(root_fd)

    def update_file(target: Path, original_text: str, original_mode: int, new_text: str) -> None:
        identity = _replace(root, target, new_text, mode=stat.S_IMODE(original_mode),
                            expect_bytes=original_text.encode("utf-8"))
        updated_files.append(
            (target, original_text.encode("utf-8"), original_mode,
             new_text.encode("utf-8"), identity))

    observed: list[C.ActionRecord] = []
    try:
        guide_path = root / _GUIDE_PATH
        if guide_kind == "missing":
            create_file(_GUIDE_PATH, guide)
            observed.append(_detail(_GUIDE_PATH, "created"))
        elif guide_kind == "previous":
            original_guide = _read_regular(guide_path)
            if original_guide is None:
                raise _problem("state-unavailable",
                               f"agent rules target {_GUIDE_PATH} is unavailable")
            stamp = os.lstat(guide_path)
            update_file(guide_path, original_guide,
                        stat.S_IMODE(stamp.st_mode),
                        guide.decode("utf-8"))
            observed.append(_detail(_GUIDE_PATH, "updated"))
        else:
            observed.append(_detail(_GUIDE_PATH, "already present"))
        if policy:
            policy_bytes = _test_policy()
            policy_path = root / TEST_POLICY_PATH
            original_policy = _read_regular(policy_path)
            policy_kind = _policy_kind(original_policy, policy_bytes)
            if policy_kind == "missing":
                create_file(TEST_POLICY_PATH, policy_bytes)
                observed.append(_detail(TEST_POLICY_PATH, "created"))
            elif policy_kind == "previous":
                if (original_policy is None or hashlib.sha256(
                        original_policy.encode("utf-8")).hexdigest()
                        not in _PREVIOUS_TEST_POLICY_SHA256S):
                    raise _problem(
                        "already-exists",
                        "docs/ptest-test-policy.md already exists and is not "
                        "ptest-managed")
                stamp = os.lstat(policy_path)
                update_file(policy_path, original_policy,
                            stat.S_IMODE(stamp.st_mode),
                            policy_bytes.decode("utf-8"))
                observed.append(_detail(TEST_POLICY_PATH, "updated"))
            else:
                observed.append(_detail(TEST_POLICY_PATH, "already present"))
        existing = [name for name, text in texts.items() if text is not None]
        for name in existing or ["AGENTS.md"]:
            target, text = root / name, texts[name]
            block = _block(name, test_policy=policy)
            if text is None:
                create_file(name, block.encode("utf-8"))
                observed.append(_detail(name, "created"))
            elif policy and block_variant(text, name) == "base":
                stamp = os.lstat(target)
                begin = text.index(_MARKER_START)
                end = text.index(_MARKER_END, begin) + len(_MARKER_END)
                update_file(target, text, stat.S_IMODE(stamp.st_mode),
                            text[:begin] + block.rstrip("\n") + text[end:])
                observed.append(_detail(name, "updated"))
            elif not _managed_state(text, name):
                stamp = os.lstat(target)
                update_file(target, text, stat.S_IMODE(stamp.st_mode),
                            text.rstrip("\n") + "\n\n" + block)
                observed.append(_detail(name, "updated"))
            else:
                observed.append(_detail(name, "already present"))
        for provider in providers:
            relative, target, existing, kind = _provider_target(root, provider)
            if kind == "current":
                observed.append(_detail(relative, "already present"))
                continue
            if kind in ("legacy", "previous"):
                if existing is None:
                    raise _problem("state-unavailable",
                                   f"agent provider target {relative} is unavailable")
                stamp = os.lstat(target)
                update_file(target, existing.decode("utf-8"),
                            stat.S_IMODE(stamp.st_mode),
                            _provider_text(provider).decode("utf-8"))
                observed.append(_detail(relative, "updated"))
                continue
            payload = _provider_text(provider)
            create_file(relative, payload)
            observed.append(_detail(relative, "created"))
    except Exception as error:
        incomplete = _rollback(root, created_files, created_dirs, updated_files)
        if incomplete:
            raise _problem(
                "state-unavailable",
                f"guidance apply failed ({error}); owned changes could not be "
                "fully restored: " + "; ".join(incomplete)) from error
        raise
    return RulesResult(changed=True, actions=plan.actions, details=tuple(observed))
