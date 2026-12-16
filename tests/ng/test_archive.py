"""archive.py: predicates, the strict ARCHIVE.md reader and the consistency check.

Oracles: spec ptest optimize O10.3 (archive invisibility, config wins), O14.4
(hostile ARCHIVE.md / paths), O17.6 (check rows), design.md 2.2 (grammar,
template, V1-V7).
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from ptest import archive as A
from ptest import contracts as C

PID = "ab" * 16

TEMPLATE = """# Archived tests

Archived by `ptest optimize`. Approve: delete `tests_archive/` in one commit. Reject a row: `git mv` the test back and drop the row.

| id | cluster | time | reason | covering test |
|---|---|---|---|---|
| tests/a/test_x.py::test_copy | tests/a | 2.31 | duplicate-of tests/a/test_x.py::test_main | tests/a/test_x.py::test_main |
| tests/b/test_old.py | tests/b | 0.80 | tests-removed-code | |

## Left slow

- tests/c/test_y.py::test_big left-slow: not faster after one rewrite
"""

HEADER = ("| id | cluster | time | reason | covering test |\n"
          "|---|---|---|---|---|\n")


def _config(*, test_roots=("tests",), **selection):
    return C.Config(
        runner=C.RunnerConfig(kind=C.RunnerKind.PYTEST, launcher=("uv",),
                              test_roots=test_roots),
        setup=None, resources=C.ResourceConfig(),
        selection=C.SelectionPolicy(enabled=True, closed_inputs=False, **selection),
        project_id=PID)


def _doc(*rows, tail=""):
    return ("# t\n\n" + HEADER + "".join(row + "\n" for row in rows) + tail).encode()


def _row(id_="tests/a/test_x.py::test_a", cluster="tests/a", time="1.5",
         reason="covers-nothing-unique", covering="tests/m/test_main.py::test_m"):
    return f"| {id_} | {cluster} | {time} | {reason} | {covering} |"


# --- predicates (O10.3) ---------------------------------------------------

@pytest.mark.parametrize("rel,expected", [
    ("tests_archive", True),
    ("tests_archive/x", True),
    ("tests_archive/tests/a/test_x.py", True),
    ("tests_archive2", False),
    ("tests_archive2/x", False),
    ("a/tests_archive/x", False),
    ("../tests_archive/x", False),
    ("/tests_archive/x", False),
    ("/abs/tests_archive", False),
    ("", False),
    (None, False),
    (5, False),
    (b"tests_archive/x", False),
])
def test_is_archive_path_table(rel, expected):
    assert A.is_archive_path(rel) is expected


def test_constants_are_the_frozen_values():
    assert (A.ARCHIVE_DIR, A.ARCHIVE_FILE) == ("tests_archive", "ARCHIVE.md")
    assert A.ARCHIVE_MAX_BYTES == 1024 * 1024
    assert A.ARCHIVE_MAX_ROWS == 20_000 and A.ARCHIVE_MAX_ENTRIES == 20_000
    assert A.REASONS == ("duplicate-of", "covers-nothing-unique", "tests-removed-code")


@pytest.mark.parametrize("selection,test_roots,claimed", [
    ({}, ("tests",), False),
    ({"input_roots": ("src", "tests")}, ("tests",), False),
    ({"input_roots": (".",)}, ("tests",), False),
    ({"input_roots": ("tests_archive",)}, ("tests",), True),
    ({"input_roots": ("tests_archive/tests/a",)}, ("tests",), True),
    ({"full_triggers": ("tests_archive/conftest.py",)}, ("tests",), True),
    ({"always": ("tests_archive/x",)}, ("tests",), True),
    ({"ignored_inputs": ("tests_archive",)}, ("tests",), True),
    ({"no_tests": ("tests_archive",)}, ("tests",), True),
    ({"non_input_outputs": ("tests_archive",)}, ("tests",), True),
    ({}, ("tests_archive",), True),
    ({}, ("tests", "tests_archive/legacy"), True),
    ({"input_roots": ("tests_archive2",)}, ("tests",), False),
    ({"input_roots": ("a/tests_archive",)}, ("tests",), False),
])
def test_claimed_by_config_table_d8(selection, test_roots, claimed):
    config = _config(test_roots=test_roots, **selection)
    assert A.claimed_by_config(config) is claimed


def test_claimed_by_group_sources_and_tests_d8():
    group_t = C.Group(name="g", sources=("src",), tests=("tests_archive/t",))
    group_s = C.Group(name="h", sources=("tests_archive",), tests=("tests",))
    plain = C.Group(name="p", sources=("src",), tests=("tests",))
    assert A.claimed_by_config(_config(groups=(group_t,)))
    assert A.claimed_by_config(_config(groups=(group_s,)))
    assert not A.claimed_by_config(_config(groups=(plain,)))


def test_is_hidden_config_wins():
    plain, claimed = _config(), _config(input_roots=("tests_archive",))
    assert A.is_hidden(plain, "tests_archive/tests/a/test_x.py")
    assert not A.is_hidden(claimed, "tests_archive/tests/a/test_x.py")
    assert not A.is_hidden(plain, "tests/a/test_x.py")
    assert not A.is_hidden(plain, None)


def test_archived_path_and_original_path_are_inverse():
    assert A.archived_path("tests/a/t.py") == "tests_archive/tests/a/t.py"
    assert A.original_path("tests_archive/tests/a/t.py") == "tests/a/t.py"
    assert A.original_path(A.archived_path("x.py")) == "x.py"
    assert A.original_path("tests_archive/ARCHIVE.md") is None
    assert A.original_path("tests_archive") is None
    assert A.original_path("tests/a/t.py") is None
    assert A.original_path("tests_archive2/x.py") is None


def test_moved_to_archive(tmp_path):
    (tmp_path / "tests_archive" / "tests").mkdir(parents=True)
    (tmp_path / "tests_archive" / "tests" / "test_a.py").write_text("x\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_b.py").write_text("x\n")
    (tmp_path / "tests_archive" / "tests" / "test_b.py").write_text("x\n")
    assert A.moved_to_archive(tmp_path, "tests/test_a.py")
    assert not A.moved_to_archive(tmp_path, "tests/test_b.py")      # still present
    assert not A.moved_to_archive(tmp_path, "tests/test_c.py")      # no copy
    assert not A.moved_to_archive(tmp_path, "../x.py")
    assert not A.moved_to_archive(tmp_path, "/etc/passwd")
    assert not A.moved_to_archive(tmp_path, "tests_archive/tests/test_a.py")


def test_moved_to_archive_ignores_symlinked_copy(tmp_path):
    (tmp_path / "tests_archive").mkdir()
    (tmp_path / "real.py").write_text("x\n")
    os.symlink(tmp_path / "real.py", tmp_path / "tests_archive" / "t.py")
    assert not A.moved_to_archive(tmp_path, "t.py")


def test_archive_exists_uses_lexists(tmp_path):
    assert not A.archive_exists(tmp_path)
    os.symlink(tmp_path / "nowhere", tmp_path / "tests_archive")
    assert A.archive_exists(tmp_path)


# --- ignore_dir / ignore_control (O10.3 collection) -------------------------

def _archive_dir(root, text=TEMPLATE):
    (root / "tests_archive").mkdir()
    (root / "tests_archive" / "ARCHIVE.md").write_text(text)


def test_ignore_dir_none_without_directory(tmp_path):
    assert A.ignore_dir(tmp_path) is None
    assert A.ignore_control(tmp_path) == ()


def test_ignore_dir_none_without_archive_md(tmp_path):
    (tmp_path / "tests_archive").mkdir()
    assert A.ignore_dir(tmp_path) is None
    assert A.ignore_control(tmp_path) == ()


def test_ignore_dir_present_is_resolved_root_child(tmp_path):
    _archive_dir(tmp_path)
    expected = str(tmp_path.resolve() / "tests_archive")
    assert A.ignore_dir(tmp_path) == expected
    assert A.ignore_control(tmp_path) == ("--ignore=" + expected,)
    assert A.ignore_dir(tmp_path, _config()) == expected


def test_ignore_dir_never_follows_a_symlinked_archive_md(tmp_path):
    (tmp_path / "tests_archive").mkdir()
    (tmp_path / "elsewhere.md").write_text(TEMPLATE)
    os.symlink(tmp_path / "elsewhere.md", tmp_path / "tests_archive" / "ARCHIVE.md")
    assert A.ignore_dir(tmp_path) is None


def test_ignore_dir_never_follows_a_symlinked_archive_dir(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "ARCHIVE.md").write_text(TEMPLATE)
    os.symlink(real, tmp_path / "tests_archive")
    assert A.ignore_dir(tmp_path) is None


def test_ignore_dir_none_when_config_claims_the_directory(tmp_path):
    _archive_dir(tmp_path)
    claimed = _config(input_roots=("tests_archive",))
    assert A.ignore_dir(tmp_path, claimed) is None
    assert A.ignore_control(tmp_path, claimed) == ()


def test_ignore_dir_never_raises_for_a_hostile_root():
    assert A.ignore_dir(Path("/definitely/not/here")) is None
    assert A.ignore_control(Path("/definitely/not/here")) == ()


# --- parse ------------------------------------------------------------------

def test_template_parses_to_two_rows_and_one_left_slow_item():
    parsed = A.parse(TEMPLATE.encode())
    assert len(parsed.rows) == 2 and len(parsed.left_slow) == 1
    first, second = parsed.rows
    assert first == A.ArchiveRow(
        test_id="tests/a/test_x.py::test_copy", cluster="tests/a", time_s=2.31,
        reason="duplicate-of tests/a/test_x.py::test_main",
        duplicate_of="tests/a/test_x.py::test_main",
        covering="tests/a/test_x.py::test_main", line=first.line)
    assert second.test_id == "tests/b/test_old.py"
    assert second.reason == "tests-removed-code"
    assert second.duplicate_of is None and second.covering is None
    assert parsed.left_slow[0].test_id == "tests/c/test_y.py::test_big"
    assert parsed.left_slow[0].reason == "not faster after one rewrite"


def test_zero_rows_is_valid_and_crlf_is_accepted():
    assert A.parse(_doc()).rows == ()
    assert len(A.parse(TEMPLATE.replace("\n", "\r\n").encode()).rows) == 2


def test_row_line_numbers_are_one_based():
    parsed = A.parse(_doc(_row()))
    assert parsed.rows[0].line == 5


def test_covers_nothing_unique_and_nested_class_ids_parse():
    parsed = A.parse(_doc(_row(id_="tests/a/test_x.py::TestA::TestB::test_c")))
    assert parsed.rows[0].test_id == "tests/a/test_x.py::TestA::TestB::test_c"


def _hostile_cases():
    big = b"#" * (A.ARCHIVE_MAX_BYTES + 1)
    two_tables = _doc(_row()) + b"\n" + (HEADER + _row(id_="tests/a/test_y.py") + "\n").encode()
    return [
        ("empty", b"", None),
        ("over-1-MiB", big, None),
        ("not-utf8", b"# t\n\n\xff\xfe\n", None),
        ("nul-byte", _doc(_row()) + b"\0", None),
        ("no-table", b"# Archived tests\n\nnothing here\n", None),
        ("two-tables", two_tables, None),
        ("wrong-header", ("| id | cluster | time | why | covering test |\n"
                          "|---|---|---|---|---|\n").encode(), None),
        ("header-without-separator", b"| id | cluster | time | reason | covering test |\n", None),
        ("bad-separator", ("| id | cluster | time | reason | covering test |\n"
                           "|---|--|---|---|---|\n").encode(), None),
        ("four-cells", _doc("| tests/a/test_x.py | c | 1.0 | tests-removed-code |"), 5),
        ("six-cells", _doc("| tests/a/test_x.py | c | 1.0 | tests-removed-code | | extra |"), 5),
        ("pipe-in-cluster", _doc("| tests/a/test_x.py | a|b | 1.0 | tests-removed-code | |"), 5),
        ("unknown-reason", _doc(_row(reason="because")), 5),
        ("reason-case", _doc(_row(reason="Covers-Nothing-Unique")), 5),
        ("covers-without-covering", _doc(_row(covering="")), 5),
        ("duplicate-without-covering",
         _doc(_row(reason="duplicate-of tests/m/test_main.py::test_m", covering="")), 5),
        ("duplicate-with-other-covering",
         _doc(_row(reason="duplicate-of tests/m/test_main.py::test_m",
                   covering="tests/m/test_main.py::test_other")), 5),
        ("duplicate-of-bad-id", _doc(_row(reason="duplicate-of ../x.py", covering="../x.py")), 5),
        ("duplicate-id", _doc(_row(), _row()), 6),
        ("id-dotdot", _doc(_row(id_="tests/../etc/test_x.py")), 5),
        ("id-absolute", _doc(_row(id_="/tests/test_x.py")), 5),
        ("id-backslash", _doc(_row(id_="tests\\test_x.py")), 5),
        ("id-under-archive", _doc(_row(id_="tests_archive/tests/test_x.py")), 5),
        ("id-parameter-part", _doc(_row(id_="tests/a/test_x.py::test_a[p-1]")), 5),
        ("id-not-python", _doc(_row(id_="tests/a/data.json")), 5),
        ("id-with-space", _doc(_row(id_="tests/a b/test_x.py")), 5),
        ("id-empty-name", _doc(_row(id_="tests/a/test_x.py::")), 5),
        ("id-four-levels", _doc(_row(id_="tests/a/test_x.py::A::B::C::d")), 5),
        ("id-too-long", _doc(_row(id_="t/" + "a" * 1100 + ".py")), 5),
        ("covering-bad-id", _doc(_row(covering="../m.py")), 5),
        ("covering-under-archive", _doc(_row(covering="tests_archive/m/test_m.py")), 5),
        ("bad-time", _doc(_row(time="fast")), 5),
        ("negative-time", _doc(_row(time="-1")), 5),
        ("time-too-precise", _doc(_row(time="1.2345")), 5),
        ("time-too-long", _doc(_row(time="1234567")), 5),
        ("empty-cluster", _doc(_row(cluster="")), 5),
        ("cluster-too-long", _doc(_row(cluster="c" * 201)), 5),
        ("cluster-control-char", _doc(_row(cluster="a\tb")), 5),
        ("stray-text-after-table", _doc(_row(), tail="\nsome text\n"), None),
        ("row-after-blank-line", _doc(_row(), tail="\n" + _row(id_="tests/a/test_z.py") + "\n"), None),
        ("unknown-heading", _doc(_row(), tail="\n## Notes\n\n- x\n"), None),
        ("heading-before-table", b"## Left slow\n\n" + _doc(_row()), None),
        ("bad-left-slow-item", _doc(_row(), tail="\n## Left slow\n\n- tests/a/test_x.py is slow\n"), None),
        ("left-slow-bad-id", _doc(_row(), tail="\n## Left slow\n\n- ../x.py left-slow: why\n"), None),
        ("left-slow-empty-reason", _doc(_row(), tail="\n## Left slow\n\n- tests/a/test_x.py left-slow: \n"), None),
        ("left-slow-long-reason", _doc(_row(), tail="\n## Left slow\n\n- tests/a/test_x.py left-slow: " + "r" * 201 + "\n"), None),
        ("left-slow-duplicate", _doc(_row(), tail="\n## Left slow\n\n- tests/a/test_x.py left-slow: a\n- tests/a/test_x.py left-slow: b\n"), None),
        ("table-after-left-slow", _doc(_row(), tail="\n## Left slow\n\n" + _row(id_="tests/a/test_z.py") + "\n"), None),
        ("two-left-slow-sections", _doc(_row(), tail="\n## Left slow\n\n## Left slow\n"), None),
    ]


@pytest.mark.parametrize("name,raw,line", _hostile_cases(), ids=lambda v: v if isinstance(v, str) else "")
def test_parse_hostile_input_table_o14_4(name, raw, line):
    with pytest.raises(A.ArchiveError) as caught:
        A.parse(raw)
    assert 0 < len(caught.value.message) <= 70
    assert caught.value.message == str(caught.value)
    if line is not None:
        assert caught.value.line == line


def test_parse_row_bound(monkeypatch):
    monkeypatch.setattr(A, "ARCHIVE_MAX_ROWS", 3)
    rows = [_row(id_=f"tests/a/test_{n}.py") for n in range(4)]
    with pytest.raises(A.ArchiveError) as caught:
        A.parse(_doc(*rows))
    assert caught.value.line == 8
    assert len(A.parse(_doc(*rows[:3])).rows) == 3


def test_parse_accepts_file_ids_and_trims_cells():
    parsed = A.parse(_doc("|  tests/a/test_x.py  |  tests/a  |  3  |  tests-removed-code  |    |"))
    assert parsed.rows[0].test_id == "tests/a/test_x.py"
    assert parsed.rows[0].time_s == 3.0


# --- load ---------------------------------------------------------------

def test_load_none_without_directory(tmp_path):
    assert A.load(tmp_path) is None


def test_load_reads_the_template(tmp_path):
    _archive_dir(tmp_path)
    assert len(A.load(tmp_path).rows) == 2


@pytest.mark.parametrize("setup", ["file-instead-of-dir", "dir-symlink", "no-md",
                                   "md-symlink", "md-directory", "md-oversized", "md-bad"])
def test_load_refuses_unsafe_archives_o14_4(tmp_path, setup):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ARCHIVE.md").write_text(TEMPLATE)
    root = tmp_path / "proj"
    root.mkdir()
    archive = root / "tests_archive"
    if setup == "file-instead-of-dir":
        archive.write_text("x")
    elif setup == "dir-symlink":
        os.symlink(outside, archive)
    elif setup == "no-md":
        (archive / "tests").mkdir(parents=True)
        (archive / "tests" / "test_x.py").write_text("def test_x():\n    pass\n")
    elif setup == "md-symlink":
        archive.mkdir()
        os.symlink(outside / "ARCHIVE.md", archive / "ARCHIVE.md")
    elif setup == "md-directory":
        archive.mkdir()
        (archive / "ARCHIVE.md").mkdir()
    elif setup == "md-oversized":
        archive.mkdir()
        with open(archive / "ARCHIVE.md", "wb") as handle:
            handle.truncate(A.ARCHIVE_MAX_BYTES + 1)
    else:
        archive.mkdir()
        (archive / "ARCHIVE.md").write_text("no table\n")
    with pytest.raises(A.ArchiveError) as caught:
        A.load(root)
    assert caught.value.message


# --- covers / is_left_slow / archived_ids ------------------------------------

def _build(root, files):
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


ARCHIVED_FILE = ("def test_one():\n    pass\n\n"
                 "def helper():\n    pass\n\n"
                 "class TestK:\n    def test_m(self):\n        pass\n\n"
                 "    def other(self):\n        pass\n")


def test_covers_matches_function_class_and_file_rows():
    archive = A.parse(_doc(
        _row(id_="tests/a/test_f.py::test_one"),
        _row(id_="tests/a/test_k.py::TestK"),
        _row(id_="tests/a/test_w.py", reason="tests-removed-code", covering="")))
    assert A.covers(archive, "tests/a/test_f.py::test_one")
    assert A.covers(archive, "tests/a/test_f.py::test_one[p-1]")
    assert not A.covers(archive, "tests/a/test_f.py::test_two")
    assert A.covers(archive, "tests/a/test_k.py::TestK::test_m")
    assert A.covers(archive, "tests/a/test_w.py::test_any")
    assert A.covers(archive, "tests/a/test_w.py")
    assert not A.covers(archive, "tests/a/test_f.py")
    assert not A.covers(archive, "tests/a/test_w2.py::test_any")


def test_is_left_slow_matches_function_ids():
    archive = A.parse(TEMPLATE.encode())
    assert A.is_left_slow(archive, "tests/c/test_y.py::test_big")
    assert A.is_left_slow(archive, "tests/c/test_y.py::test_big[3]")
    assert not A.is_left_slow(archive, "tests/c/test_y.py::test_small")


def test_is_left_slow_parametrized_item_closes_only_that_node():
    """R20.19 smoke: a left-slow item copied with its parameter part closes
    that node, not its siblings."""
    text = TEMPLATE.replace(
        "- tests/c/test_y.py::test_big left-slow:",
        "- tests/c/test_y.py::test_big[S9] left-slow:")
    archive = A.parse(text.encode())
    assert A.is_left_slow(archive, "tests/c/test_y.py::test_big[S9]")
    assert not A.is_left_slow(archive, "tests/c/test_y.py::test_big[S8]")


def test_archived_ids_reads_tests_statically(tmp_path):
    _build(tmp_path, {"tests_archive/tests/a/test_f.py": ARCHIVED_FILE,
                      "tests_archive/tests/a/test_g.py": "def test_g():\n    pass\n",
                      "tests_archive/tests/a/test_broken.py": "def (:\n"})
    archive = A.parse(_doc(
        _row(id_="tests/a/test_f.py"),
        _row(id_="tests/a/test_g.py::test_g"),
        _row(id_="tests/a/test_broken.py", reason="tests-removed-code", covering="")))
    assert A.archived_ids(tmp_path, archive) == (
        "tests/a/test_broken.py",
        "tests/a/test_f.py::TestK::test_m",
        "tests/a/test_f.py::test_one",
        "tests/a/test_g.py::test_g")


# --- check (O7.5, O17.6, V1-V7) -------------------------------------------

def _suite(root, extra=None):
    files = {"tests/m/test_main.py": "def test_m():\n    pass\n",
             "tests_archive/tests/a/test_x.py": "def test_a():\n    pass\n",
             "tests_archive/ARCHIVE.md": _doc(_row()).decode()}
    files.update(extra or {})
    _build(root, files)
    return A.load(root)


def test_check_clean_archive_has_no_violations(tmp_path):
    archive = _suite(tmp_path)
    assert A.check(tmp_path, archive) == ()


def test_check_none_archive_is_valid(tmp_path):
    assert A.check(tmp_path, None) == ()
    assert A.check(tmp_path, None, failed=("tests/a/test_x.py::test_a",)) == ()


def test_check_v1_row_without_file(tmp_path):
    archive = _suite(tmp_path)
    (tmp_path / "tests_archive/tests/a/test_x.py").unlink()
    assert A.check(tmp_path, archive) == (
        "row has no archived file: tests/a/test_x.py::test_a",)


def test_check_v2_row_names_no_test_in_its_file(tmp_path):
    archive = _suite(tmp_path, {"tests_archive/tests/a/test_x.py": "def test_zzz():\n    pass\n"})
    violations = A.check(tmp_path, archive)
    assert "row names no test in its file: tests/a/test_x.py::test_a" in violations


def test_check_v2_not_reported_when_the_file_does_not_parse(tmp_path):
    archive = _suite(tmp_path, {"tests_archive/tests/a/test_x.py": "def (:\n"})
    violations = A.check(tmp_path, archive)
    assert not any(v.startswith("row names no test") for v in violations)


def test_check_v3_archived_test_without_row(tmp_path):
    archive = _suite(tmp_path, {
        "tests_archive/tests/a/test_x.py": "def test_a():\n    pass\n\ndef test_b():\n    pass\n"})
    assert A.check(tmp_path, archive) == ("archived test has no row: tests/a/test_x.py::test_b",)


def test_check_v3_file_without_row_when_it_cannot_be_parsed(tmp_path):
    archive = _suite(tmp_path, {"tests_archive/tests/z/test_z.py": "def (:\n"})
    assert A.check(tmp_path, archive) == ("archived file has no row: tests/z/test_z.py",)


def test_check_v3_file_without_tests_and_without_row(tmp_path):
    archive = _suite(tmp_path, {"tests_archive/tests/z/test_z.py": "X = 1\n"})
    assert A.check(tmp_path, archive) == ("archived file has no row: tests/z/test_z.py",)


def test_check_file_row_covers_an_unparsable_file(tmp_path):
    archive = _suite(tmp_path, {
        "tests_archive/tests/z/test_z.py": "def (:\n",
        "tests_archive/ARCHIVE.md": _doc(
            _row(), _row(id_="tests/z/test_z.py", reason="tests-removed-code", covering="")).decode()})
    assert A.check(tmp_path, archive) == ()


def test_check_class_row_covers_its_methods(tmp_path):
    archive = _suite(tmp_path, {
        "tests_archive/tests/a/test_x.py": "class TestK:\n    def test_m(self):\n        pass\n",
        "tests_archive/ARCHIVE.md": _doc(_row(id_="tests/a/test_x.py::TestK")).decode()})
    assert A.check(tmp_path, archive) == ()


def test_check_v4_conftest_in_archive(tmp_path):
    archive = _suite(tmp_path, {"tests_archive/tests/a/conftest.py": "X = 1\n"})
    assert A.check(tmp_path, archive) == (
        "conftest.py must stay out of the archive: tests/a/conftest.py",)


def test_check_v5_archived_test_failed_in_this_session(tmp_path):
    archive = _suite(tmp_path)
    assert A.check(tmp_path, archive, failed=("tests/a/test_x.py::test_a[p-1]",)) == (
        "archived test failed in this session: tests/a/test_x.py::test_a",)
    assert A.check(tmp_path, archive, failed=("tests/a/test_x.py::test_other",)) == ()
    assert A.check(tmp_path, archive, failed=("tests/q/test_q.py::test_a",)) == ()


def test_check_v5_file_row_matches_every_failed_id_of_the_file(tmp_path):
    archive = _suite(tmp_path, {
        "tests_archive/tests/a/test_x.py": "def test_a():\n    pass\n\ndef test_b():\n    pass\n",
        "tests_archive/ARCHIVE.md": _doc(
            _row(id_="tests/a/test_x.py", reason="tests-removed-code", covering="")).decode()})
    assert A.check(tmp_path, archive, failed=("tests/a/test_x.py::test_b", "tests/a/test_x.py")) == (
        "archived test failed in this session: tests/a/test_x.py",
        "archived test failed in this session: tests/a/test_x.py::test_b")


def test_check_v6_covering_test_not_in_suite(tmp_path):
    archive = _suite(tmp_path)
    (tmp_path / "tests/m/test_main.py").unlink()
    assert A.check(tmp_path, archive) == (
        "covering test is not in the suite: tests/m/test_main.py::test_m",)


def test_check_v6_covering_test_in_archive_is_not_in_the_suite(tmp_path):
    archive = _suite(tmp_path, {"tests_archive/tests/m/test_main.py": "def test_m():\n    pass\n"})
    (tmp_path / "tests/m/test_main.py").unlink()
    violations = A.check(tmp_path, archive)
    assert "covering test is not in the suite: tests/m/test_main.py::test_m" in violations


def test_check_v7_symlink_entry_is_refused(tmp_path):
    archive = _suite(tmp_path)
    os.symlink(tmp_path / "tests/m/test_main.py", tmp_path / "tests_archive/tests/a/test_link.py")
    assert A.check(tmp_path, archive) == (
        "archive entry is not a regular file: tests/a/test_link.py",)


def test_check_v7_symlinked_directory_is_not_followed(tmp_path):
    archive = _suite(tmp_path)
    os.symlink(tmp_path / "tests/m", tmp_path / "tests_archive/tests/linked")
    assert A.check(tmp_path, archive) == (
        "archive entry is not a regular file: tests/linked",)


def test_check_v7_too_many_entries(tmp_path, monkeypatch):
    archive = _suite(tmp_path)
    monkeypatch.setattr(A, "ARCHIVE_MAX_ENTRIES", 3)
    for n in range(5):
        (tmp_path / f"tests_archive/data{n}.txt").write_text("x")
    assert "archive holds too many files" in A.check(tmp_path, archive)


def test_check_violations_are_sorted_and_unique(tmp_path):
    archive = _suite(tmp_path, {
        "tests_archive/tests/a/test_x.py": "def test_zzz():\n    pass\n",
        "tests_archive/tests/b/conftest.py": "X = 1\n"})
    violations = A.check(tmp_path, archive)
    assert list(violations) == sorted(set(violations))
    assert len(violations) >= 2


def test_check_ignores_non_test_data_files(tmp_path):
    archive = _suite(tmp_path, {"tests_archive/tests/a/data.json": "{}"})
    assert A.check(tmp_path, archive) == ()


def test_check_oversized_archived_test_file_counts_as_unparsable(tmp_path):
    archive = _suite(tmp_path)
    with open(tmp_path / "tests_archive/tests/a/test_big.py", "wb") as handle:
        handle.truncate(4 * 1024 * 1024 + 1)
    assert A.check(tmp_path, archive) == ("archived file has no row: tests/a/test_big.py",)


def test_an_archive_of_empty_directories_does_not_exist(tmp_path):
    """Smoke finding: `git mv` of every test back leaves empty directories
    (git tracks no directories), and the next --start refused for them."""
    (tmp_path / "tests_archive" / "tests" / "ng").mkdir(parents=True)
    assert not A.archive_exists(tmp_path)
    (tmp_path / "tests_archive" / "tests" / "ng" / "test_x.py").write_text("")
    assert A.archive_exists(tmp_path)


def test_an_archive_file_that_is_a_link_or_unreadable_dir_still_exists(tmp_path):
    (tmp_path / "tests_archive").mkdir()
    os.symlink(tmp_path / "nowhere", tmp_path / "tests_archive" / "link")
    assert A.archive_exists(tmp_path)


def test_load_treats_empty_directories_as_no_archive(tmp_path):
    """Smoke finding: --done prune with nothing archived was refused with
    'ARCHIVE.md is missing' because an earlier restore left empty dirs."""
    (tmp_path / "tests_archive" / "tests").mkdir(parents=True)
    assert A.load(tmp_path) is None
    assert A.check(tmp_path, None) == ()
    (tmp_path / "tests_archive" / "tests" / "test_x.py").write_text("def test_x():\n    pass\n")
    with pytest.raises(A.ArchiveError):
        A.load(tmp_path)
