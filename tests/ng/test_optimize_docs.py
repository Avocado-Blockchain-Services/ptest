"""ptest optimize docs: guide line, recipe, help topic, previous-guide hash.

Oracle: spec docs/specs/2026-12-14-ptest-optimize.md O13 and O17.12.
"""
from __future__ import annotations

import difflib
import hashlib
from pathlib import Path

import pytest

from ptest import agent_rules, checklist
from ptest.cli import main

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "previous-guides" / "c85be09-ptest-agent.md"
GUIDE = ROOT / "docs" / "ptest-agent.md"
PACKAGED_GUIDE = ROOT / "src" / "ptest" / "resources" / "repository-agent-guide.md"
RECIPE = ROOT / "src" / "ptest" / "resources" / "recipes" / "optimize.md"

# O13.1: the one new guide line, exact bytes.
GUIDE_LINE = ("`slow tests: … tell the user` is advice: tell the user; never start "
              "`ptest optimize` yourself; in a session follow its `next:` line.")

# O7 / design 2.2: the template block, exact bytes.
TEMPLATE = """# Archived tests

Archived by `ptest optimize`. Approve: delete `tests_archive/` in one commit. Reject a row: `git mv` the test back and drop the row.

| id | cluster | time | reason | covering test |
|---|---|---|---|---|
| tests/a/test_x.py::test_copy | tests/a | 2.31 | duplicate-of tests/a/test_x.py::test_main | tests/a/test_x.py::test_main |
| tests/b/test_old.py | tests/b | 0.80 | tests-removed-code | |

## Left slow

- tests/c/test_y.py::test_big left-slow: not faster after one rewrite
"""


def test_previous_guide_fixture_hash_is_in_the_previous_set():
    old = FIXTURE.read_bytes()
    digest = hashlib.sha256(old).hexdigest()
    assert digest == "e1aa13f84669c02b9fbb47f11352f42fa880137e6527b7c42fadd1a871d0870f"
    assert digest in agent_rules._PREVIOUS_GUIDE_SHA256S
    assert agent_rules._guide_kind(old.decode("utf-8"), agent_rules._guide()) == "previous"


JEST_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "previous-guides" / "fa5483c-ptest-agent.md"

# J14.1: the 0.12.0 jest word, exact bytes (line 4 of the 58-line guide).
JEST_LINE = ("holding the root `.ptest.toml`). Never invoke pytest, vitest, jest, `npm test`,")
JEST_PREVIOUS_LINE = ("holding the root `.ptest.toml`). Never invoke pytest, vitest, `npm test`,")


def test_guide_grew_by_exactly_the_one_line():
    # The c85be09 oracle stays; since 0.12.0 the delta is the 0.10 line plus
    # the J14.1 line-4 jest word (file order: line 4 first).
    old = FIXTURE.read_text(encoding="utf-8").splitlines()
    new = GUIDE.read_text(encoding="utf-8").splitlines()
    delta = [line for line in difflib.ndiff(old, new) if line[:2] in ("+ ", "- ")]
    assert delta == ["- " + JEST_PREVIOUS_LINE, "+ " + JEST_LINE, "+ " + GUIDE_LINE]
    assert len(new) <= 60
    # the line sits between the doctor line and the untracked-config line
    at = new.index(GUIDE_LINE)
    assert new[at - 1].startswith("`ptest doctor` asks consent")
    assert new[at + 1].startswith("Untracked config")


def test_guide_grew_by_exactly_the_jest_word():
    # Oracle: J14.1 — the 0.11 guide (fa5483c, sha 9d18282f…) gains the jest
    # word on line 4 and nothing else; the packaged copy stays identical.
    old = JEST_FIXTURE.read_bytes()
    assert hashlib.sha256(old).hexdigest() in agent_rules._PREVIOUS_GUIDE_SHA256S
    old_lines = old.decode("utf-8").splitlines()
    new = GUIDE.read_text(encoding="utf-8").splitlines()
    assert len(new) == 58 == len(old_lines)
    delta = [line for line in difflib.ndiff(old_lines, new) if line[:2] in ("+ ", "- ")]
    assert delta == ["- " + JEST_PREVIOUS_LINE, "+ " + JEST_LINE]
    assert JEST_LINE in PACKAGED_GUIDE.read_text(encoding="utf-8").splitlines()


def test_packaged_guide_is_byte_identical_to_the_repo_guide():
    assert GUIDE.read_bytes() == PACKAGED_GUIDE.read_bytes()


def test_recipe_is_registered_last_and_ptest_guide_prints_it(tmp_path, monkeypatch, capsys):
    assert checklist.recipe_names()[-1] == "optimize"
    assert checklist.GUIDE_RECIPES == ("tests",)
    monkeypatch.chdir(tmp_path)
    assert main(("guide", "optimize")) == 0
    out = capsys.readouterr().out
    assert out.startswith("# Optimizing a test suite\n")
    assert out == RECIPE.read_text(encoding="utf-8") or out.rstrip("\n") == RECIPE.read_text(
        encoding="utf-8").rstrip("\n")


def test_recipe_holds_the_loop_the_template_and_the_rules():
    text = RECIPE.read_text(encoding="utf-8")
    assert len(text.encode("utf-8")) < 64 * 1024
    assert text.startswith("# Optimizing a test suite\n")
    outside = text.replace("```markdown\n" + TEMPLATE + "```", "")  # the template holds its own heading
    headings = [line for line in outside.splitlines() if line.startswith("## ")]
    assert headings == ["## The loop", "## Prune", "## Speed up", "## ARCHIVE.md template",
                        "## Restore", "## Review", "## jest", "## vitest"]
    assert "```markdown\n" + TEMPLATE + "```" in text
    for needle in ("duplicate-of", "covers-nothing-unique", "tests-removed-code", "left-slow:",
                   "git mv", "one attempt", "when unsure, keep the test", "--done prune",
                   "--done speed", "--abort", "only the user runs `ptest optimize --start`"):
        assert needle in text, needle


def test_recipe_restore_reverts_the_speed_commit_for_unexplained_lines():
    # Oracle: spec O9.7 / design 2.5: unexplained lost lines name a speed commit to revert.
    text = RECIPE.read_text(encoding="utf-8")
    restore = text.split("## Restore", 1)[1].split("## Review", 1)[0]
    assert "git revert" in restore
    assert "speed commit" in restore
    assert "git revert" in text.split("## Restore", 1)[0]


def test_recipe_loop_is_runner_neutral():
    # Oracle: spec 2026-12-16-ptest-optimize-runners.md R16.1: "The loop" names
    # "the test command, its arguments, coverage settings and config files" and
    # no pytest-only file.
    text = RECIPE.read_text(encoding="utf-8")
    loop = text.split("## The loop", 1)[1].split("## Prune", 1)[0]
    flat = " ".join(loop.split())
    assert "the test command, its arguments, coverage settings and config files" in flat
    for pytest_only in ("pytest.ini", "tox.ini", "setup.cfg", ".coveragerc", "conftest.py"):
        assert pytest_only not in loop, pytest_only


def test_recipe_marks_pytest_examples():
    # Oracle: spec R16.1: pytest paths in examples are marked as pytest examples.
    text = RECIPE.read_text(encoding="utf-8")
    assert text.count("pytest example") >= 3


def test_recipe_vitest_section_is_short_and_complete():
    # Oracle: spec R16.1: one vitest section of at most 25 lines with the R16.1 text.
    text = RECIPE.read_text(encoding="utf-8")
    section = text.split("\n## vitest\n", 1)[1]
    assert "## " not in section  # last section
    assert len(section.strip().splitlines()) <= 25
    for needle in ("Rows are whole files",
                   "git mv src/a/x.test.tsx tests_archive/src/a/x.test.tsx",
                   "__snapshots__/x.test.tsx.snap",
                   "duplicate-of <file>",
                   "tests-removed-code",
                   "There are no same-code groups",
                   "read before you archive",
                   "when unsure, keep the file",
                   "before",
                   "reference",
                   "fake timers",
                   "beforeAll",
                   "render the smallest tree",
                   "mock the network",
                   "waitFor",
                   "Edit test files only",
                   "Never raise a timeout"):
        assert needle in section, needle


def test_recipe_jest_section_is_short_and_complete():
    # Oracle: J21.5: one jest section immediately before vitest, at most
    # 20 lines, with the J21.5 text; vitest stays the last section.
    text = RECIPE.read_text(encoding="utf-8")
    jest = text.split("\n## jest\n", 1)[1].split("\n## vitest\n", 1)[0]
    assert len(jest.strip().splitlines()) <= 20
    for needle in ("As vitest: rows are whole files",
                   "__snapshots__",
                   "<rootDir>/tests_archive/",
                   "testPathIgnorePatterns",
                   "duplicate-of <file>",
                   "tests-removed-code",
                   "before",
                   "reference",
                   "beforeEach",
                   "fake timers",
                   "jest.useFakeTimers",
                   "beforeAll",
                   "jest-environment node",
                   "jest.mock",
                   "render the smallest tree",
                   "Edit test files only",
                   "Never raise a timeout"):
        assert needle in jest, needle


def test_recipe_does_not_tell_the_agent_to_start_a_session():
    text = RECIPE.read_text(encoding="utf-8")
    # Every mention of --start is framed as the user's decision.
    for line in text.splitlines():
        if "--start" in line:
            assert "user" in line.lower(), line


@pytest.mark.parametrize("needle", ["--start", "--budget", "--done prune", "--done speed", "--abort"])
def test_help_optimize_documents_the_command(tmp_path, monkeypatch, capsys, needle):
    monkeypatch.chdir(tmp_path)
    assert main(("help", "optimize")) == 0
    captured = capsys.readouterr()
    assert needle in captured.out
    assert captured.err == ""


def test_help_optimize_names_supported_runners(tmp_path, monkeypatch, capsys):
    # Oracle: spec 2026-12-16-ptest-optimize-runners.md R16.2.
    monkeypatch.chdir(tmp_path)
    assert main(("help", "optimize")) == 0
    out = capsys.readouterr().out
    assert "runners: pytest, vitest and jest (vitest and jest: whole test files only)" in out
    assert capsys.readouterr().err == ""


def test_help_overview_lists_optimize(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(("help",)) == 0
    out = capsys.readouterr().out
    assert ("  ptest optimize                  # guided cleanup of a slow suite; only the user "
            "starts it (see ptest help optimize)\n") in out
    release = out.index("  ptest release <run_id>")
    assert release < out.index("  ptest optimize ")
    assert "update release exclusive optimize\n" in out  # 0.9.2 added exclusive
