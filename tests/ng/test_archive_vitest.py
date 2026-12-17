"""Archive rules per runner (spec 0.11.0 R10, R18 hostile table, R20.11, R20.16).

Oracles: R10 (rows are files for vitest, duplicate-of/covering name a regular
test file in the suite, only ARCHIVE.md + archived test files with a row +
beside-.snap allowed, failed files never archived, file-level left-slow),
R18 (hostile row ids refused by the R10 id rules, both runners), D10
(node_modules refused for vitest rows only; pytest rows stay 0.10.0).
Pytest parity: with PYTEST_RULES every result is identical to the default.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ptest import archive as A
from ptest import contracts as C
from ptest.optimize_ids import JEST_RULES, PYTEST_RULES, VITEST_RULES
from support import write_file

HEADER = ("| id | cluster | time | reason | covering test |\n"
          "|---|---|---|---|---|\n")
SUITE_TEST = "export const x = 1;\ntest('kept', () => {});\n"


def _doc(*rows, tail=""):
    return ("# Archived tests\n\n" + HEADER
            + "".join(row + "\n" for row in rows) + tail).encode()


def _row(id_="src/a/x.test.ts", cluster="src/a", time="1.2",
         reason="tests-removed-code", covering=""):
    return f"| {id_} | {cluster} | {time} | {reason} | {covering} |"


def _vitest_tree(root: Path, files: dict[str, str] | None = None):
    write_file(root / "tests_archive/ARCHIVE.md", "# Archived tests\n")
    write_file(root / "tests_archive/src/a/x.test.ts", SUITE_TEST)
    write_file(root / "src/a/y.test.ts", SUITE_TEST)
    for rel, content in (files or {}).items():
        write_file(root / rel, content)
    return root


def _parse_vitest(*rows, tail=""):
    return A.parse(_doc(*rows, tail=tail), rules=VITEST_RULES)


# --- valid vitest archive -------------------------------------------------

def test_valid_vitest_archive_passes_check(tmp_path):
    _vitest_tree(tmp_path)
    archive = _parse_vitest(_row())
    assert A.check(tmp_path, archive, rules=VITEST_RULES) == ()


def test_snap_beside_its_test_is_accepted(tmp_path):
    _vitest_tree(tmp_path, {
        "tests_archive/src/a/__snapshots__/x.test.ts.snap": "snap\n",
    })
    archive = _parse_vitest(_row())
    assert A.check(tmp_path, archive, rules=VITEST_RULES) == ()


def test_orphan_snap_is_refused(tmp_path):
    _vitest_tree(tmp_path, {
        "tests_archive/src/a/__snapshots__/zzz.test.ts.snap": "snap\n",
    })
    archive = _parse_vitest(_row())
    assert A.check(tmp_path, archive, rules=VITEST_RULES) == (
        "archive entry is not a test file: src/a/__snapshots__/zzz.test.ts.snap",)


# --- R10.1: rows are files ------------------------------------------------

def test_vitest_test_row_is_refused():
    with pytest.raises(A.ArchiveError) as error:
        _parse_vitest(_row(id_="src/a/x.test.ts > renders empty"))
    assert error.value.message == "row must be a test file for this runner"


def test_vitest_row_with_bad_file_part_is_unsafe():
    with pytest.raises(A.ArchiveError) as error:
        _parse_vitest(_row(id_="src/a/../x.test.ts > renders empty"))
    assert error.value.message == "row id is not a safe test id"


# --- R10.2/R10.3: covering and archive entries -----------------------------

def test_vitest_helper_in_archive_is_refused(tmp_path):
    _vitest_tree(tmp_path, {"tests_archive/src/a/helper.ts": "export {};\n"})
    archive = _parse_vitest(_row())
    assert A.check(tmp_path, archive, rules=VITEST_RULES) == (
        "archive entry is not a test file: src/a/helper.ts",)


def test_vitest_covering_file_that_is_archived_is_refused(tmp_path):
    # The row archives src/a/x.test.ts (moved away); the covering names its
    # old suite path, which is no longer a regular test file in the suite.
    _vitest_tree(tmp_path)
    archive = _parse_vitest(_row(reason="duplicate-of src/a/x.test.ts",
                                 covering="src/a/x.test.ts"))
    assert A.check(tmp_path, archive, rules=VITEST_RULES) == (
        "covering test is not in the suite: src/a/x.test.ts",)


def test_vitest_covering_missing_from_suite_is_refused(tmp_path):
    _vitest_tree(tmp_path)
    archive = _parse_vitest(_row(reason="duplicate-of src/a/gone.test.ts",
                                 covering="src/a/gone.test.ts"))
    assert A.check(tmp_path, archive, rules=VITEST_RULES) == (
        "covering test is not in the suite: src/a/gone.test.ts",)


def test_vitest_covering_must_be_a_test_file(tmp_path):
    _vitest_tree(tmp_path, {"src/a/helper.ts": "export {};\n"})
    with pytest.raises(A.ArchiveError) as error:
        _parse_vitest(_row(reason="duplicate-of src/a/helper.ts",
                           covering="src/a/helper.ts"))
    # 0.12.2: the jest smoke read "unsafe test id" for a safe helper path and
    # could not tell what was wrong; the text now names the file-name rule.
    assert error.value.message == "duplicate-of must be a *.test.* or *.spec.* file"


@pytest.mark.parametrize("rules", [VITEST_RULES, JEST_RULES])
def test_covering_file_without_test_name_names_the_rule(rules):
    # 0.12.2 smoke nit: a covering test under __tests__/ without .test. in
    # its name (J21.1) was refused as "not a safe test id".
    with pytest.raises(A.ArchiveError) as error:
        A.parse(_doc("| src/a/y.test.ts | c | 2.00 | covers-nothing-unique "
                     "| src/__tests__/widget.tsx |"), rules=rules)
    assert error.value.message == "covering test must be a *.test.* or *.spec.* file"


def test_unsafe_covering_path_keeps_the_unsafe_wording():
    with pytest.raises(A.ArchiveError) as error:
        _parse_vitest(_row(reason="covers-nothing-unique", covering="../x.test.ts"))
    assert error.value.message == "covering test is not a safe test id"


def test_vitest_duplicate_of_must_name_the_covering_test():
    with pytest.raises(A.ArchiveError) as error:
        _parse_vitest(_row(reason="duplicate-of src/a/y.test.ts",
                           covering="src/a/z.test.ts"))
    assert error.value.message == "duplicate-of must name the covering test"


def test_vitest_duplicate_of_names_an_unsafe_id():
    with pytest.raises(A.ArchiveError) as error:
        _parse_vitest(_row(reason="duplicate-of src/a/y.test.ts > title",
                           covering="src/a/y.test.ts > title"))
    assert error.value.message == "duplicate-of must be a test file for this runner"


def test_vitest_row_without_covering_needs_tests_removed_code():
    with pytest.raises(A.ArchiveError) as error:
        _parse_vitest(_row(reason="covers-nothing-unique", covering=""))
    assert error.value.message == "row needs a covering test"


# --- R10.4: a failed file is never archived --------------------------------

def test_vitest_failed_file_is_never_archived(tmp_path):
    _vitest_tree(tmp_path)
    archive = _parse_vitest(_row())
    assert A.check(tmp_path, archive, failed=("src/a/x.test.ts",),
                   rules=VITEST_RULES) == (
        "archived test failed in this session: src/a/x.test.ts",)


def test_vitest_failed_title_claims_the_row(tmp_path):
    _vitest_tree(tmp_path)
    archive = _parse_vitest(_row())
    assert A.check(tmp_path, archive,
                   failed=("src/a/x.test.ts > renders empty",),
                   rules=VITEST_RULES) == (
        "archived test failed in this session: src/a/x.test.ts > renders empty",)


def test_vitest_failed_file_outside_the_archive_is_fine(tmp_path):
    _vitest_tree(tmp_path)
    archive = _parse_vitest(_row())
    assert A.check(tmp_path, archive, failed=("src/a/y.test.ts",),
                   rules=VITEST_RULES) == ()


# --- R10.5 + covers/is_left_slow/archived_ids ------------------------------

def test_vitest_file_left_slow_closes_the_files_targets():
    archive = _parse_vitest(
        _row(), tail="## Left slow\n\n- src/a/x.test.ts left-slow: slow setup\n")
    assert A.is_left_slow(archive, "src/a/x.test.ts", rules=VITEST_RULES)
    assert A.is_left_slow(archive, "src/a/x.test.ts > renders empty",
                          rules=VITEST_RULES)
    assert not A.is_left_slow(archive, "src/a/y.test.ts", rules=VITEST_RULES)


def test_vitest_title_left_slow_item_is_accepted():
    archive = _parse_vitest(
        _row(),
        tail="## Left slow\n\n- src/a/x.test.ts > renders empty left-slow: slow\n")
    assert A.is_left_slow(archive, "src/a/x.test.ts > renders empty",
                          rules=VITEST_RULES)
    assert not A.is_left_slow(archive, "src/a/x.test.ts > renders full",
                              rules=VITEST_RULES)


def test_vitest_covers_file_and_titles():
    archive = _parse_vitest(_row())
    assert A.covers(archive, "src/a/x.test.ts", rules=VITEST_RULES)
    assert A.covers(archive, "src/a/x.test.ts > renders empty",
                    rules=VITEST_RULES)
    assert not A.covers(archive, "src/a/y.test.ts", rules=VITEST_RULES)
    assert not A.covers(archive, "src/a/x.test.ts2", rules=VITEST_RULES)


def test_vitest_archived_ids_are_the_file_rows(tmp_path):
    _vitest_tree(tmp_path)
    archive = _parse_vitest(_row())
    assert A.archived_ids(tmp_path, archive, rules=VITEST_RULES) == (
        "src/a/x.test.ts",)


def test_vitest_left_slow_with_bad_id_is_refused():
    with pytest.raises(A.ArchiveError) as error:
        _parse_vitest(
            _row(),
            tail="## Left slow\n\n- node_modules/x.test.ts left-slow: slow\n")
    assert error.value.message == "a left-slow item is not '- <id> left-slow: <why>'"


def test_vitest_bad_left_slow_line_is_refused():
    with pytest.raises(A.ArchiveError) as error:
        _parse_vitest(_row(), tail="## Left slow\n\n- not an item\n")
    assert error.value.message == "a left-slow item is not '- <id> left-slow: <why>'"


# --- R20.16: hostile row ids, both runners ----------------------------------

def _pytest_row(id_):
    return (f"| {id_} | tests/a | 1.5 | covers-nothing-unique "
            f"| tests/m/test_main.py::test_m |")


HOSTILE_IDS = [
    # (row id, rules, expected message or None when the row parses)
    ("../evil.py::test_x", "pytest", "row id is not a safe test id"),
    ("../evil.test.ts", "vitest", "row id is not a safe test id"),
    ("/abs/x.py::test_x", "pytest", "row id is not a safe test id"),
    ("/abs/x.test.ts", "vitest", "row id is not a safe test id"),
    ("tests/a|b.py::test_x", "pytest", "a row needs exactly 5 cells"),
    ("src/a|b.test.ts", "vitest", "a row needs exactly 5 cells"),
    ("tests/a\x01.py::test_x", "pytest", "row id is not a safe test id"),
    ("src/a\x01.test.ts", "vitest", "row id is not a safe test id"),
    ("tests_archive/tests/old.py::test_o", "pytest", "row id is not a safe test id"),
    ("tests_archive/src/o.test.ts", "vitest", "row id is not a safe test id"),
    ("node_modules/x.test.ts", "vitest", "row id is not a safe test id"),
    ("node_modules/x.py::test_x", "pytest", None),
    ("src/a/x.test.ts > renders empty", "vitest",
     "row must be a test file for this runner"),
    ("tests/a/test_x.py::A::b::c::d", "pytest", "row id is not a safe test id"),
    ("src/a b.test.ts", "vitest", "row id is not a safe test id"),
]


@pytest.mark.parametrize("row_id,rules_name,expected", HOSTILE_IDS)
def test_hostile_row_ids_both_runners(row_id, rules_name, expected):
    rules = PYTEST_RULES if rules_name == "pytest" else VITEST_RULES
    row = _pytest_row(row_id) if rules_name == "pytest" else _row(id_=row_id)
    raw = ("# t\n\n" + HEADER + row + "\n").encode()
    if expected is None:
        assert A.parse(raw, rules=rules).rows[0].test_id == row_id
    else:
        with pytest.raises(A.ArchiveError) as error:
            A.parse(raw, rules=rules)
        assert error.value.message == expected


def test_long_row_ids_are_refused_both_runners():
    long_pytest = "t" * 1016 + ".py::test_x"
    long_vitest = "s" * 1017 + ".test.ts"
    assert len(long_pytest) > 1024 and len(long_vitest) > 1024
    raw_pytest = ("# t\n\n" + HEADER + _pytest_row(long_pytest) + "\n").encode()
    raw_vitest = ("# t\n\n" + HEADER + _row(id_=long_vitest) + "\n").encode()
    with pytest.raises(A.ArchiveError) as error:
        A.parse(raw_pytest, rules=PYTEST_RULES)
    assert error.value.message == "row id is not a safe test id"
    with pytest.raises(A.ArchiveError) as error:
        A.parse(raw_vitest, rules=VITEST_RULES)
    assert error.value.message == "row id is not a safe test id"


# --- pytest parity: rules=None behaves like 0.10.0 -------------------------

PYTEST_TEMPLATE = """# Archived tests

| id | cluster | time | reason | covering test |
|---|---|---|---|---|
| tests/a/test_x.py::test_copy | tests/a | 2.31 | duplicate-of tests/a/test_main.py::test_main | tests/a/test_main.py::test_main |
| tests/b/test_old.py | tests/b | 0.80 | tests-removed-code | |

## Left slow

- tests/c/test_y.py::test_big left-slow: not faster after one rewrite
"""

PYTEST_SUITE = "def test_main():\n    assert True\n"


def _pytest_tree(root: Path):
    write_file(root / "tests_archive/ARCHIVE.md", PYTEST_TEMPLATE)
    write_file(root / "tests_archive/tests/a/test_x.py",
               "def test_copy():\n    assert True\n\ndef test_main():\n    assert True\n")
    write_file(root / "tests_archive/tests/b/test_old.py",
               "def test_old():\n    assert True\n")
    write_file(root / "tests/a/test_main.py", PYTEST_SUITE)


def test_pytest_rules_match_the_default(tmp_path):
    _pytest_tree(tmp_path)
    raw = PYTEST_TEMPLATE.encode()
    default = A.parse(raw)
    explicit = A.parse(raw, rules=PYTEST_RULES)
    assert explicit == default
    assert A.load(tmp_path) == A.load(tmp_path, rules=PYTEST_RULES)
    assert (A.archived_ids(tmp_path, default)
            == A.archived_ids(tmp_path, default, rules=PYTEST_RULES))
    assert (A.check(tmp_path, default)
            == A.check(tmp_path, default, rules=PYTEST_RULES))
    for test_id in ("tests/a/test_x.py::test_copy",
                    "tests/a/test_x.py::test_copy[param]",
                    "tests/b/test_old.py::test_old",
                    "tests/c/test_y.py::test_big",
                    "tests/z/test_nope.py::test_x"):
        assert (A.covers(default, test_id)
                == A.covers(default, test_id, rules=PYTEST_RULES))
        assert (A.is_left_slow(default, test_id)
                == A.is_left_slow(default, test_id, rules=PYTEST_RULES))


def test_pytest_check_still_reports_every_violation(tmp_path):
    _pytest_tree(tmp_path)
    write_file(tmp_path / "tests_archive/tests/a/helper_odd.py", "X = 1\n")
    raw = PYTEST_TEMPLATE.encode()
    archive = A.parse(raw, rules=PYTEST_RULES)
    default_violations = A.check(
        tmp_path, archive, failed=("tests/b/test_old.py::test_old",))
    assert default_violations != ()
    assert (A.check(tmp_path, archive,
                    failed=("tests/b/test_old.py::test_old",),
                    rules=PYTEST_RULES) == default_violations)


def test_rules_module_values_are_shared():
    assert A.ARCHIVE_DIR == "tests_archive"
    assert PYTEST_RULES.runner == "pytest"
    assert VITEST_RULES.runner == "vitest"
    assert VITEST_RULES.rows_are_files and not PYTEST_RULES.rows_are_files
