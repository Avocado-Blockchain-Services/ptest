"""Id rule tables for both runners (spec 0.11.0 R10, R18; design D2, D10).

Oracles are literal tables from the spec text and the 0.10.0 grammar — never
calls into ``archive.py`` (D2): the two copies exist side by side until the
archive port deletes its private copies. R18 row 1: ``node_modules`` rows are
valid for pytest and refused for vitest only (D10).
"""
from __future__ import annotations

import pytest

from ptest import optimize_ids as I

P = I.PYTEST_RULES
V = I.VITEST_RULES


# ------------------------------------------------------------- pytest ids


@pytest.mark.parametrize("test_id, expected", [
    ("tests/test_a.py", "tests/test_a.py"),
    ("tests/test_a.py::TestC::test_x", "tests/test_a.py"),
    ("t.py::a::b::c", "t.py"),
])
def test_pytest_file_of(test_id, expected):
    assert P.file_of(test_id) == expected


@pytest.mark.parametrize("node_id, expected", [
    ("a/test_x.py::test_y[p-1]", "a/test_x.py::test_y"),
    ("a/test_x.py::test_y", "a/test_x.py::test_y"),
    ("a/test_x.py", "a/test_x.py"),
])
def test_pytest_function_id(node_id, expected):
    assert P.function_id(node_id) == expected


@pytest.mark.parametrize("row, function_id, expected", [
    ("t/test_a.py::test_x", "t/test_a.py::test_x", True),
    ("t/test_a.py::test_x", "t/test_a.py::test_x[y]", False),  # a parameterised id is not claimed
    ("t/test_a.py", "t/test_a.py::TestC::test_x", True),
    ("t/test_a.py::TestC", "t/test_a.py::TestC::test_x", True),
    ("t/test_a.py::other", "t/test_a.py::TestC::test_x", False),
])
def test_pytest_claims(row, function_id, expected):
    assert P.claims(row, function_id) is expected


VALID_PYTEST_IDS = [
    "tests/test_a.py",
    "tests/test_a.py::test_x",
    "tests/test_a.py::TestC::test_x",
    "t.py::a::b::c",
    "node_modules/test_x.py",  # R18 row 1, D10: pytest rows stay exactly 0.10.0
]


@pytest.mark.parametrize("test_id", VALID_PYTEST_IDS)
def test_pytest_valid_ids(test_id):
    assert P.row_id_problem(test_id) is None
    assert P.valid_ref_id(test_id) is True


@pytest.mark.parametrize("test_id", [
    "",
    "x" * 1025,
    "t.py::a::b::c::d",       # more than 3 names
    "t.py::bad-name",         # segment rules
    "t.py::test_x[p]",        # parameters are not test ids
    "tests/test_a.txt",       # not a .py file
    "/tests/test_a.py",       # absolute
    "tests//test_a.py",       # empty segment
    "tests/./test_a.py",
    "tests/../test_a.py",
    "tests/te st.py::test_x",  # whitespace in a segment
    "tests/te:st.py::test_x",
    "tests/te[st.py::test_x",
    "tests_archive/test_a.py",
    "tests_archive",
])
def test_pytest_invalid_ids(test_id):
    assert P.row_id_problem(test_id) == "row id is not a safe test id"
    assert P.valid_ref_id(test_id) is False


@pytest.mark.parametrize("line, expected", [
    ("- t/test_a.py::test_x left-slow: 3.1s in CI", ("t/test_a.py::test_x", "3.1s in CI")),
    ("- t/test_a.py left-slow: whole file slow", ("t/test_a.py", "whole file slow")),
    ("- t/test_a.py::test_x left-slow: reason   ", ("t/test_a.py::test_x", "reason")),
    ("t/test_a.py::test_x left-slow: why", None),   # no leading "- "
    ("- bad-id left-slow: why", None),              # id invalid
    # R20.19 smoke: the speed table prints parametrized node ids; copied
    # into ## Left slow they must parse (they used to break ARCHIVE.md).
    ("- t/test_a.py::test_x[S9] left-slow: subprocess",
     ("t/test_a.py::test_x[S9]", "subprocess")),
    ("- t/test_a.py::T::test_x[frame-15] left-slow: why",
     ("t/test_a.py::T::test_x[frame-15]", "why")),
    ("- t/test_a.py[S9] left-slow: why", None),     # param on a file id
    ("- t/test_a.py::test_x[] left-slow: why", None),
    ("- t/test_a.py::bad-name[S9] left-slow: why", None),
    ("- t/test_a.py::test_x no-sep why", None),
    ("", None),
])
def test_pytest_split_left_slow(line, expected):
    assert P.split_left_slow(line) == expected


@pytest.mark.parametrize("name, expected", [
    ("test_a.py", True), ("test_x_y.py", True), ("a_test.py", True),
    ("a.py", False), ("conftest.py", False), ("test_a.ts", False),
])
def test_pytest_is_test_file(name, expected):
    assert P.is_test_file(name) is expected


def test_pytest_entry_violation():
    assert P.entry_violation("tests/conftest.py", frozenset()) == \
        "conftest.py must stay out of the archive: tests/conftest.py"
    assert P.entry_violation("tests/test_a.py", frozenset()) is None


def test_pytest_tests_in_file():
    raw = (b"def test_a():\n    pass\n\n"
           b"class TestC:\n    def test_b(self):\n        pass\n"
           b"    class TestInner:\n        def test_c(self):\n            pass\n"
           b"def helper():\n    pass\n")
    assert P.tests_in_file(raw, "t/test_a.py") == (
        "t/test_a.py::test_a", "t/test_a.py::TestC::test_b",
        "t/test_a.py::TestC::TestInner::test_c")
    assert P.tests_in_file(b"def broken(:\n", "t/test_a.py") is None
    assert P.tests_in_file(b"VALUE = 1\n", "t/test_a.py") == ()


# ------------------------------------------------------------- vitest ids


@pytest.mark.parametrize("file_id", [
    "tests/a.test.ts",
    "src/b.spec.tsx",
    "a.test.js",
    "deep/nested/c.spec.mjs",
    "a.test.mts",
    "a.test.cts",
    "a.test.cjs",
    "a.test.jsx",
])
def test_vitest_valid_file_ids(file_id):
    assert V.row_id_problem(file_id) is None
    assert V.valid_ref_id(file_id) is True
    assert V.file_of(file_id) == file_id
    assert V.function_id("x") == "x"


@pytest.mark.parametrize("file_id", [
    "",
    "x" * 1025,
    "/tests/a.test.ts",          # absolute
    "tests\\a.test.ts",          # not POSIX
    "tests//a.test.ts",          # empty segment
    "tests/./a.test.ts",
    "tests/../a.test.ts",
    "../a.test.ts",
    "tests/a.ts",                # wrong extension
    "tests/a.test.ts.bak",
    "tests/te st.test.ts",       # whitespace in a segment
    "tests/te:st.test.ts",
    "tests/te[st.test.ts",
    "tests/te]st.test.ts",
    "tests_archive/a.test.ts",   # archive is never a suite file
    "tests_archive",
    "node_modules/a.test.ts",    # R18 row 1, D10: vitest-only refusal
    "node_modules",
])
def test_vitest_invalid_file_ids(file_id):
    assert V.row_id_problem(file_id) == "row id is not a safe test id"
    assert V.valid_ref_id(file_id) is False


def test_vitest_row_holding_titles_names_the_runner():
    assert V.row_id_problem("tests/a.test.ts > suite > case") == \
        "row must be a test file for this runner"
    assert V.row_id_problem("bogus > suite > case") == "row id is not a safe test id"


def test_vitest_file_of_and_claims():
    test_id = "tests/a.test.ts > suite > case"
    assert V.file_of(test_id) == "tests/a.test.ts"
    assert V.function_id(test_id) == test_id
    assert V.claims("tests/a.test.ts", test_id) is True
    assert V.claims("tests/a.test.ts > suite", test_id) is True
    assert V.claims("tests/a.test.ts > other", test_id) is False
    assert V.claims("tests/b.test.ts", test_id) is False


@pytest.mark.parametrize("line, expected", [
    ("- tests/a.test.ts left-slow: slow file",
     ("tests/a.test.ts", "slow file")),
    ("- tests/a.test.ts > s > t left-slow: slow test",
     ("tests/a.test.ts > s > t", "slow test")),
    ("tests/a.test.ts left-slow: slow", None),   # no leading "- "
    ("- tests/a.test.ts slow", None),            # no separator
    ("- node_modules/a.test.ts left-slow: x", None),
    ("", None),
])
def test_vitest_split_left_slow(line, expected):
    assert V.split_left_slow(line) == expected


def test_vitest_split_left_slow_rejects_nonprintable_titles():
    assert V.split_left_slow("- tests/a.test.ts > s\x01t left-slow: x") is None


@pytest.mark.parametrize("name, expected", [
    ("a.test.ts", True), ("a.spec.tsx", True), ("a.test.mjs", True),
    ("a.ts", False), ("a.test.ts.bak", False), ("conftest.py", False),
])
def test_vitest_is_test_file(name, expected):
    assert V.is_test_file(name) is expected


def test_vitest_entry_violation():
    assert V.entry_violation("tests/a.test.ts", frozenset()) is None
    assert V.entry_violation("tests/data.csv", frozenset()) == \
        "archive entry is not a test file: tests/data.csv"
    assert V.entry_violation("tests/__snapshots__/a.spec.ts.snap",
                             frozenset({"tests/a.spec.ts"})) is None
    assert V.entry_violation("tests/__snapshots__/a.spec.ts.snap",
                             frozenset()) == \
        "archive entry is not a test file: tests/__snapshots__/a.spec.ts.snap"
    assert V.entry_violation("__snapshots__/a.spec.ts.snap",
                             frozenset({"a.spec.ts"})) is None
    assert V.entry_violation("other/b.spec.ts.snap",
                             frozenset({"other/b.spec.ts"})) == \
        "archive entry is not a test file: other/b.spec.ts.snap"
    assert V.entry_violation("tests/conftest.py", frozenset()) == \
        "archive entry is not a test file: tests/conftest.py"


def test_vitest_tests_in_file_is_always_whole_file():
    assert V.tests_in_file(b"whatever", "tests/a.test.ts") is None
    assert V.tests_in_file(b"", "tests/a.test.ts") is None


def test_vitest_test_id_folds_whitespace_and_cuts():
    assert I.vitest_test_id("tests/a.test.ts", ["a  b\tc", "d\ne"]) == \
        "tests/a.test.ts > a b c > d e"
    long_id = I.vitest_test_id("t.test.ts", ["x" * 2000])
    assert len(long_id) == I.ID_MAX_CHARS
    assert long_id.startswith("t.test.ts > ")


# ------------------------------------------------------------------ jest ids

J = I.JEST_RULES


def test_jest_test_file_re_is_the_vitest_object():
    assert I.JEST_TEST_FILE_RE is I.VITEST_TEST_FILE_RE


@pytest.mark.parametrize("file_id", [
    "tests/a.test.ts",
    "src/b.spec.tsx",
    "a.test.js",
    "deep/nested/c.spec.mjs",
    "a.test.mts",
    "a.test.cts",
    "a.test.cjs",
    "a.test.jsx",
])
def test_jest_valid_file_ids(file_id):
    assert J.runner == "jest"
    assert J.row_id_problem(file_id) is None
    assert J.valid_ref_id(file_id) is True
    assert J.file_of(file_id) == file_id


@pytest.mark.parametrize("file_id", [
    "",
    "x" * 1025,
    "/tests/a.test.ts",
    "tests\\a.test.ts",
    "tests//a.test.ts",
    "tests/./a.test.ts",
    "tests/../a.test.ts",
    "../a.test.ts",
    "tests/a.ts",
    "tests/a.test.ts.bak",
    "tests/te st.test.ts",
    "tests_archive/a.test.ts",
    "tests_archive",
    "node_modules/a.test.ts",
    "node_modules",
    "__tests__/helper.js",   # helper: test extension but no name pattern
])
def test_jest_invalid_file_ids(file_id):
    assert J.row_id_problem(file_id) == "row id is not a safe test id"
    assert J.valid_ref_id(file_id) is False


def test_jest_row_holding_titles_names_the_runner():
    assert J.row_id_problem("tests/a.test.ts > suite > case") == \
        "row must be a test file for this runner"


@pytest.mark.parametrize("rel, expected", [
    # 29 forms
    ("src/a.test.js", True),
    ("src/a.spec.jsx", True),
    ("src/a.test.ts", True),
    ("src/a.spec.tsx", True),
    # 30 forms
    ("src/a.test.mjs", True),
    ("src/a.test.cjs", True),
    ("src/a.test.mts", True),
    ("src/a.test.cts", True),
    # __tests__ forms
    ("__tests__/x.mjs", True),
    ("src/__tests__/x.js", True),
    ("src/__tests__/helper.ts", True),
    ("__tests__/helper.js", True),
    # not tests
    ("__tests__/README.md", False),
    ("src/helper.js", False),
    ("src/a.ts", False),
    ("", False),
])
def test_is_jest_test_path(rel, expected):
    assert I.is_jest_test_path(rel) is expected


def test_jest_test_id_matches_vitest():
    assert I.jest_test_id("tests/a.test.ts", ["a  b\tc", "d\ne"]) == \
        "tests/a.test.ts > a b c > d e"
