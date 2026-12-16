"""Pure coverage-line reduction, comparison and lost-line mapping (spec O5.3, O9.5-7, O14.4, O17.8)."""
from __future__ import annotations

import json

import pytest

from ptest import contracts as C
from ptest import optimize_coverage as OC

ROOT = "/work/proj"


def _report(files: dict) -> bytes:
    return json.dumps({"files": {k: {"executed_lines": v} for k, v in files.items()}}).encode()


def test_reduce_makes_sorted_merged_ranges():
    raw = _report({"src/a.py": [5, 1, 2, 3, 9, 9], "src/b.py": [], "src/c.py": [7]})
    assert OC.reduce_report(raw, project_root=ROOT) == {
        "src/a.py": ((1, 3), (5, 5), (9, 9)), "src/c.py": ((7, 7),)}


def test_reduce_exclusion_prefixes():
    raw = _report({"tests/t.py": [1], "tests_archive/x.py": [1], "tests_other/y.py": [1], "src/a.py": [1]})
    got = OC.reduce_report(raw, project_root=ROOT, exclude=("tests", "tests_archive/"))
    assert sorted(got) == ["src/a.py", "tests_other/y.py"]


def test_reduce_absolute_keys_below_and_outside_root():
    raw = _report({ROOT + "/src/a.py": [1, 2], "/usr/lib/dep.py": [1], ROOT + "x/o.py": [1]})
    assert OC.reduce_report(raw, project_root=ROOT) == {"src/a.py": ((1, 2),)}


@pytest.mark.parametrize("raw", [
    b"",
    b"not json",
    b"\xff\xfe",
    b"[]",
    b"{}",
    b'{"files": []}',
    b'{"files": {"a.py": []}}',
    b'{"files": {"a.py": {"executed_lines": "1"}}}',
    b'{"files": {"a.py": {"executed_lines": ["1"]}}}',
    b'{"files": {"a.py": {"executed_lines": [0]}}}',
    b'{"files": {"a.py": {"executed_lines": [-3]}}}',
    b'{"files": {"a.py": {"executed_lines": [10000001]}}}',
    b'{"files": {"a.py": {"executed_lines": [true]}}}',
    b'{"files": {"a.py": {"executed_lines": [1.5]}}}',
    b'{"files": {"../x.py": {"executed_lines": [1]}}}',
    b'{"files": {"a/../b.py": {"executed_lines": [1]}}}',
    b'{"files": {"a//b.py": {"executed_lines": [1]}}}',
    b'{"files": {"./a.py": {"executed_lines": [1]}}}',
    b'{"files": {"a\\\\b.py": {"executed_lines": [1]}}}',
    b'{"files": {"": {"executed_lines": [1]}}}',
    b'{"files": {"/work/proj/../etc/x.py": {"executed_lines": [1]}}}',
    b"[" * 100000,
    b'{"files":' * 50000,
])
def test_reduce_hostile_input_is_a_data_error(raw):
    with pytest.raises(OC.CoverageDataError) as info:
        OC.reduce_report(raw, project_root=ROOT)
    assert info.value.message


def test_reduce_size_and_file_count_bounds():
    with pytest.raises(OC.CoverageDataError):
        OC.reduce_report(b" " * (OC.RAW_MAX_BYTES + 1), project_root=ROOT)
    many = {f"f{i}.py": [1] for i in range(OC.MAX_FILES + 1)}
    with pytest.raises(OC.CoverageDataError):
        OC.reduce_report(_report(many), project_root=ROOT)


def test_encode_decode_round_trip_and_bounds():
    lines = {"src/a.py": ((1, 3), (5, 5)), "src/b.py": ((2, 2),)}
    raw = OC.encode_lines(lines, commit="abc123")
    assert json.loads(raw) == {"version": 1, "commit": "abc123",
                               "files": {"src/a.py": [[1, 3], [5, 5]], "src/b.py": [[2, 2]]}}
    assert OC.decode_lines(raw) == (lines, "abc123")
    assert OC.encode_lines(lines, commit="abc123") == raw
    huge = {f"src/f{i}.py": tuple((n * 2, n * 2) for n in range(1, 400)) for i in range(1, 3000)}
    with pytest.raises(OC.CoverageDataError):
        OC.encode_lines(huge, commit="abc123")


@pytest.mark.parametrize("doc", [
    {"version": 2, "commit": "ab", "files": {}},
    {"version": True, "commit": "ab", "files": {}},
    {"version": 1, "commit": "XYZ", "files": {}},
    {"version": 1, "commit": "ab", "files": {}, "extra": 1},
    {"version": 1, "commit": "ab"},
    {"version": 1, "commit": "ab", "files": {"a.py": []}},
    {"version": 1, "commit": "ab", "files": {"a.py": [[3, 2]]}},
    {"version": 1, "commit": "ab", "files": {"a.py": [[5, 6], [1, 2]]}},
    {"version": 1, "commit": "ab", "files": {"a.py": [[1, 4], [3, 6]]}},
    {"version": 1, "commit": "ab", "files": {"a.py": [[0, 1]]}},
    {"version": 1, "commit": "ab", "files": {"a.py": [[1, 2, 3]]}},
    {"version": 1, "commit": "ab", "files": {"/abs.py": [[1, 2]]}},
    {"version": 1, "commit": "ab", "files": {"a/../b.py": [[1, 2]]}},
    {"version": 1, "commit": "ab", "files": {"a.py": [[1, 10000001]]}},
])
def test_decode_lines_is_strict(doc):
    with pytest.raises(OC.CoverageDataError):
        OC.decode_lines(json.dumps(doc).encode())


def test_decode_lines_rejects_non_json_and_oversize():
    for raw in (b"", b"nope", b"[]", b" " * (OC.REDUCED_MAX_BYTES + 1)):
        with pytest.raises(OC.CoverageDataError):
            OC.decode_lines(raw)


def test_lost_lines_is_before_minus_after():
    before = {"a.py": ((1, 10),), "b.py": ((3, 4),), "c.py": ((1, 1),)}
    after = {"a.py": ((1, 3), (6, 7)), "c.py": ((1, 1), (9, 9)), "d.py": ((1, 1),)}
    assert OC.lost_lines(before, after) == {"a.py": ((4, 5), (8, 10)), "b.py": ((3, 4),)}
    assert OC.lost_lines(before, before) == {}
    assert OC.count_lines({"a.py": ((4, 5), (8, 10)), "b.py": ((3, 4),)}) == 7


def test_format_ranges_limit_and_singletons():
    lines = {"a.py": ((10, 12), (20, 20)), "b.py": ((1, 1),)}
    assert OC.format_ranges(lines) == ("a.py:10-12", "a.py:20", "b.py:1")
    assert OC.format_ranges(lines, limit=2) == ("a.py:10-12", "a.py:20", "+1 more")


SOURCE = '''\
import os                      # 1
X = 1                          # 2


@deco                          # 5
def f(a,                       # 6
      b):                      # 7
    """doc"""                  # 8
    def inner():               # 9
        return 1               # 10
    return inner               # 11


class C:                       # 14
    attr = 1                   # 15

    @prop                      # 17
    def m(self):               # 18
        class K:               # 19
            z = 2              # 20
        return K               # 21

    class D:                   # 23
        def n(self):           # 24
            return 1           # 25
'''


@pytest.mark.parametrize("line,expected", [
    (1, None), (2, None), (5, None), (6, None), (7, None),
    (8, "f"), (9, "f"), (10, "f"), (11, "f"),
    (14, None), (15, "C"), (17, "C"), (18, "C"),
    (19, "C.m"), (20, "C.m"), (21, "C.m"),
    (23, "C"), (25, "C.D.n"), (999, None),
])
def test_scope_at(line, expected):
    index = OC.scope_index(SOURCE)
    assert index is not None
    assert index.scope_at(line) == expected


DECORATED_FIRST = (
    "class C:\n    @property\n    def m(self):\n        return 1\n\n\n"
    "def f():\n    @dec\n    def inner():\n        return 1\n    return inner\n")


@pytest.mark.parametrize("line,expected", [(2, "C"), (3, "C"), (8, "f"), (9, "f"), (10, "f")])
def test_scope_at_decorated_first_statement(line, expected):
    index = OC.scope_index(DECORATED_FIRST)
    assert index is not None
    assert index.scope_at(line) == expected


def test_scope_index_none_on_syntax_error():
    assert OC.scope_index("def (:\n") is None


def test_scope_matches_selection_normalized_qualname():
    assert C.selection_normalize_qualname("f.<locals>.inner") == "f"
    assert C.selection_normalize_qualname("C.m.<locals>.K") == "C.m"


def _deps(functions=(), modules=(), data=(), opaque=False):
    return OC.ArchivedDeps(frozenset(functions), frozenset(modules), frozenset(data), opaque)


def test_archived_deps_round_trip_and_strict_decode():
    deps = {"tests/t1.py": _deps({("src/a.py", "f")}, {"src/a.py"}, {"d.json"}),
            "tests/t2.py": None, "tests/t3.py": _deps(opaque=True)}
    raw = OC.encode_archived_deps(deps)
    assert OC.decode_archived_deps(raw) == deps
    assert json.loads(raw)["tests"]["tests/t2.py"] is None
    hostile = ["../../etc/passwd", "/abs", "a/../b", "\\x", "a//b", "./a", ""]
    for key in ("m", "d"):
        for bad in hostile:
            entry = {"f": [], "m": [], "d": [], "o": False, key: [bad]}
            with pytest.raises(OC.CoverageDataError):
                OC.decode_archived_deps(json.dumps({"version": 1, "tests": {"t": entry}}).encode())
            with pytest.raises(OC.CoverageDataError):
                OC.encode_archived_deps({"t": _deps(**{"modules" if key == "m" else "data": {bad}})})
    for doc in ({"version": 2, "tests": {}}, {"version": 1}, {"version": 1, "tests": [], },
                {"version": 1, "tests": {"t": {"f": [], "m": [], "d": [], "o": 1}}},
                {"version": 1, "tests": {"t": {"f": [["a"]], "m": [], "d": [], "o": False}}},
                {"version": 1, "tests": {"t": {"f": [], "m": [], "d": [], "o": False, "x": 1}}},
                {"version": 1, "tests": {"t": {"f": [["../a.py", "f"]], "m": [], "d": [], "o": False}}}):
        with pytest.raises(OC.CoverageDataError):
            OC.decode_archived_deps(json.dumps(doc).encode())
    with pytest.raises(OC.CoverageDataError):
        OC.decode_archived_deps(b"nope")


def test_explain_lost_maps_to_the_test_holding_the_function():
    scopes = {"src/a.py": OC.scope_index("def f():\n    return 1\n\n\ndef g():\n    return 2\n")}
    archived = {"tests/tf.py": _deps({("src/a.py", "f")}),
                "tests/tg.py": _deps({("src/a.py", "g")}),
                "tests/tx.py": _deps({("src/other.py", "h")})}
    got = OC.explain_lost({"src/a.py": ((2, 2),)}, archived, scopes)
    assert got.restore == ("tests/tf.py",)
    assert got.unexplained == {}


def test_explain_lost_falls_back_to_file_when_no_candidate_has_the_function():
    scopes = {"src/a.py": OC.scope_index("def f():\n    return 1\n")}
    archived = {"tests/t1.py": _deps({("src/a.py", "other")}),
                "tests/t2.py": _deps(modules={"src/a.py"}),
                "tests/t3.py": _deps({("src/z.py", "f")})}
    got = OC.explain_lost({"src/a.py": ((2, 2),)}, archived, scopes)
    assert got.restore == ("tests/t1.py", "tests/t2.py")


def test_explain_lost_module_level_line_uses_modules():
    scopes = {"src/a.py": OC.scope_index("X = 1\n\n\ndef f():\n    return 1\n")}
    archived = {"tests/t1.py": _deps({("src/a.py", "f")}),
                "tests/t2.py": _deps(modules={"src/a.py"})}
    assert OC.explain_lost({"src/a.py": ((1, 1),)}, archived, scopes).restore == ("tests/t2.py",)


def test_explain_lost_test_without_data_maps_to_every_line_and_nobody_leaves_unexplained():
    archived = {"tests/none.py": None, "tests/opq.py": _deps(opaque=True)}
    got = OC.explain_lost({"src/a.py": ((1, 3),), "src/b.py": ((5, 5),)}, archived, {})
    assert got.restore == ("tests/none.py", "tests/opq.py")
    assert got.unexplained == {}


def test_explain_lost_unheld_line_is_unexplained_with_ranges():
    scopes = {"src/a.py": OC.scope_index("def f():\n    return 1\n\n\ndef g():\n    return 2\n")}
    archived = {"tests/tf.py": _deps({("src/a.py", "f")})}
    got = OC.explain_lost({"src/a.py": ((2, 2),), "src/n.py": ((4, 6),)}, archived, scopes)
    assert got.restore == ("tests/tf.py",)
    assert got.unexplained == {"src/n.py": ((4, 6),)}
    none = OC.explain_lost({"src/a.py": ((1, 6),)}, {}, scopes)
    assert none.restore == () and none.unexplained == {"src/a.py": ((1, 6),)}


def test_explain_lost_huge_range_is_not_walked_line_by_line():
    scopes = {"src/a.py": OC.scope_index("def f():\n    return 1\n")}
    archived = {"tests/tf.py": _deps({("src/a.py", "f")})}
    got = OC.explain_lost({"src/a.py": ((1, OC.MAX_LINE),)}, archived, scopes)
    assert got.restore == ("tests/tf.py",)
    assert got.unexplained == {}
    other = OC.explain_lost({"src/z.py": ((1, OC.MAX_LINE),)}, archived, {"src/z.py": OC.scope_index("x = 1\n")})
    assert other.unexplained == {"src/z.py": ((1, OC.MAX_LINE),)}


def test_union_lines_covers_either_side_and_merges_ranges():
    """O9 after runs add up: a line covered by any after run is not lost."""
    first = {"a.py": ((1, 2), (9, 9)), "b.py": ((4, 4),)}
    second = {"a.py": ((3, 3), (10, 12)), "c.py": ((1, 1),)}
    assert OC.union_lines(first, second) == {
        "a.py": ((1, 3), (9, 12)), "b.py": ((4, 4),), "c.py": ((1, 1),)}
    assert OC.union_lines({}, {}) == {}
