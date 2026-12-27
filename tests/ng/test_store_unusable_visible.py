"""An unusable selection store is named, not hidden (0.12.4).

Bug report (persea smoke, 2026-12-27): a store ptest refused kept a
17,000-test project on the static rule for two months, unnoticed because

- a ``full`` verdict printed only ``full suite: N of N test files reaches
  full_ratio 0.7``; the cause, ``dependency store unavailable``, needed
  ``-v`` (a static *selection* already named its reason);
- ``ptest status`` left the project out of its store lines;
- ``ptest doctor --offline`` said nothing about the store.

Oracle: the report's "Why it is hard to notice" list; each surface now
names the store problem without ``-v``. Status and doctor stay read-only.
"""
from __future__ import annotations

import os
import types

import pytest

from ptest import cli
from ptest import selection_engine as E
from ptest import selection_store as S
from ptest.cli import main
from ptest.impact import Impact
from support import write_ptest_toml

PROJ = "ab" * 16
REFUSAL = "selection store must be mode 0600"


# --- the changed line ---------------------------------------------------------

def test_a_full_verdict_names_its_static_reason():
    impact = Impact(kind="full", changed=("pkg/a.py",),
                    reason="2 of 2 test files reaches full_ratio 0.7",
                    static_reason="dependency store unavailable")

    note = cli._impact_note(impact, "x", reference="changed since last green run")

    assert note == ("changed since last green run → full suite: 2 of 2 test "
                    "files reaches full_ratio 0.7 (static: dependency store "
                    "unavailable)")


def test_a_full_verdict_without_a_static_reason_is_unchanged():
    impact = Impact(kind="full", changed=("pyproject.toml",),
                    reason="pyproject.toml is a full trigger")

    note = cli._impact_note(impact, "x", reference="vs main")

    assert note == "vs main → full suite: pyproject.toml is a full trigger"


def test_a_static_reason_is_escaped_on_the_full_line():
    impact = Impact(kind="full", reason="r",
                    static_reason="bad\x1b[31m reason")

    assert "\x1b" not in cli._impact_note(impact, "x", reference="ref")


# --- status and doctor ---------------------------------------------------------

def _broken_store(domain, data: bytes) -> "os.PathLike":
    S.open_store(domain, PROJ, create=True).close()
    db = domain.root / "projects" / PROJ / "selection.db"
    db.unlink()
    db.write_bytes(data)
    os.chmod(db, 0o644)
    return db


@pytest.fixture
def project(case, monkeypatch):
    domain = case.domain()
    root = case.project(domain)
    write_ptest_toml(root, kind="command", launcher=("true",), args=(),
                     full_args=(), test_roots=("tests",), project_id=PROJ)
    (root / "tests").mkdir()
    monkeypatch.chdir(root)
    return domain, root


def _tree(root):
    return {path: (path.read_bytes() if path.is_file() else None,
                   os.lstat(path).st_mode)
            for path in root.rglob("*")}


def test_status_names_an_unusable_store_and_its_path(project, capsys):
    domain, _root = project
    db = _broken_store(domain, b"not a database")
    before = _tree(domain.root)

    assert main(("--fixture-domain", str(domain.root), "status")) == 0

    out = capsys.readouterr().out
    assert (f"selection store: unusable: {REFUSAL} · static selection only "
            f"· {db}") in out.splitlines()
    assert _tree(domain.root) == before


def test_status_is_silent_about_an_empty_leftover(project, capsys):
    """The next run replaces a leftover, so there is nothing to fix."""
    domain, _root = project
    _broken_store(domain, b"")

    assert main(("--fixture-domain", str(domain.root), "status")) == 0

    assert "selection store" not in capsys.readouterr().out


def test_doctor_offline_names_an_unusable_store(project, capsys):
    domain, _root = project
    db = _broken_store(domain, b"not a database")
    before = _tree(domain.root)

    assert main(("--fixture-domain", str(domain.root), "doctor",
                 "--offline")) == 0

    out = capsys.readouterr().out
    assert (f"selection store: unusable: {REFUSAL} · static selection only "
            f"· {db}") in out.splitlines()
    assert _tree(domain.root) == before


def test_doctor_offline_says_nothing_about_a_healthy_store(project, capsys):
    domain, _root = project
    S.open_store(domain, PROJ, create=True).close()

    assert main(("--fixture-domain", str(domain.root), "doctor",
                 "--offline")) == 0

    assert "selection store" not in capsys.readouterr().out


def test_problem_lines_never_advise_removing_the_store(domain_factory):
    """A populated 0644 store needs a chmod, not a delete: agents follow
    printed advice, so the line names the reason and path only."""
    domain = domain_factory()
    _broken_store(domain, b"junk")
    config = types.SimpleNamespace(project_id=PROJ)

    (line,) = E.store_problem_lines(domain, [(None, config)])

    assert "remove" not in line and "delete" not in line


def test_problem_lines_skip_absent_and_healthy_stores(domain_factory):
    domain = domain_factory()
    config = types.SimpleNamespace(project_id=PROJ)
    assert E.store_problem_lines(domain, [(None, config)]) == []
    S.open_store(domain, PROJ, create=True).close()
    assert E.store_problem_lines(domain, [(None, config)]) == []


def test_problem_lines_name_the_monorepo_child(domain_factory):
    domain = domain_factory()
    db = _broken_store(domain, b"junk")
    config = types.SimpleNamespace(project_id=PROJ)

    assert E.store_problem_lines(domain, [("api", config)]) == [
        f"selection store api: unusable: {REFUSAL} · static selection only "
        f"· {db}"]
