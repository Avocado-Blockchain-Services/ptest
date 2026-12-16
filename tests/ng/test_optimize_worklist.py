"""The pure ptest optimize worklist (spec O6, design 2.3, O17.5).

Oracles: spec O6.3a (prune groups), O6.3b (2 s floor, 0.5 s reducible,
80% prefix, 40 cap), design D10 (own-file entries dropped) and the
invariants: deterministic bytes, bounded output, no raw control characters.
"""
from __future__ import annotations

import random

import pytest

from ptest import contracts as C
from ptest import optimize_worklist as W
from ptest.history import TestTiming as Timing
from ptest.selection_store import TestDependencies as Deps


def _t(test_id, *, call=0.0, setup=0.0, teardown=0.0, file=None):
    return Timing(test_id=test_id, file=file or test_id.partition("::")[0],
                  setup_s=setup, call_s=call, teardown_s=teardown)


def _d(test_id, *, functions=(), modules=(), data=(), opaque=False):
    return Deps(nodeid=test_id, test_file=test_id.partition("::")[0],
                functions=frozenset(functions), modules=frozenset(modules),
                data=frozenset(data), opaque=opaque)


SHARED = {"functions": [("src/a.py", "f")]}


def _deps(*pairs):
    return {test_id: _d(test_id, **kw) for test_id, kw in pairs}


def test_constants_are_the_frozen_values():
    assert (W.SLOW_FLOOR_S, W.PREFIX_SHARE, W.GROUP_CAP, W.CLUSTER_CAP) == (2.0, 0.8, 200, 50)
    assert W.GROUP_MEMBERS_SHOWN == 50 and W.MARKDOWN_MAX_BYTES == 2 * 1024 * 1024


# -- prune groups (O6.3a) -----------------------------------------------------

def test_same_file_identical_sets_form_one_group_ranked_by_saving():
    timings = [_t("tests/test_a.py::test_one", call=3.0), _t("tests/test_a.py::test_two", call=1.0),
               _t("tests/test_a.py::test_three", call=2.0)]
    deps = _deps(*((t.test_id, SHARED) for t in timings))
    work = W.build(timings, deps)
    assert len(work.groups) == 1
    group = work.groups[0]
    assert group.file == "tests/test_a.py"
    assert group.members == (("tests/test_a.py::test_one", 3.0), ("tests/test_a.py::test_three", 2.0),
                             ("tests/test_a.py::test_two", 1.0))
    assert group.saving_s == 5.0  # group time 6.0 minus the cheapest member 1.0


def test_another_file_never_joins_a_group():
    timings = [_t("tests/test_a.py::test_x", call=1.0), _t("tests/test_b.py::test_x", call=1.0)]
    deps = _deps(*((t.test_id, SHARED) for t in timings))
    assert W.build(timings, deps).groups == ()


def test_different_sets_do_not_group():
    timings = [_t("tests/test_a.py::test_x", call=1.0), _t("tests/test_a.py::test_y", call=1.0)]
    deps = _deps(("tests/test_a.py::test_x", SHARED),
                 ("tests/test_a.py::test_y", {"functions": [("src/a.py", "g")]}))
    assert W.build(timings, deps).groups == ()


def test_an_opaque_test_never_groups():
    timings = [_t("tests/test_a.py::test_x", call=1.0), _t("tests/test_a.py::test_y", call=1.0),
               _t("tests/test_a.py::test_z", call=1.0)]
    deps = _deps(("tests/test_a.py::test_x", SHARED),
                 ("tests/test_a.py::test_y", {**SHARED, "opaque": True}),
                 ("tests/test_a.py::test_z", SHARED))
    work = W.build(timings, deps)
    assert [m[0] for g in work.groups for m in g.members] == [
        "tests/test_a.py::test_x", "tests/test_a.py::test_z"]


def test_a_test_without_a_dependency_record_never_groups():
    timings = [_t("tests/test_a.py::test_x", call=1.0), _t("tests/test_a.py::test_y", call=1.0)]
    assert W.build(timings, _deps(("tests/test_a.py::test_x", SHARED))).groups == ()


def test_own_file_entries_are_dropped_and_an_empty_set_never_groups():
    # D10: both tests reach only their own file, so nothing remains to compare.
    timings = [_t("tests/test_a.py::test_x", call=1.0), _t("tests/test_a.py::test_y", call=1.0)]
    own = {"functions": [("tests/test_a.py", "test_x")], "modules": ["tests/test_a.py"]}
    own_y = {"functions": [("tests/test_a.py", "test_y")], "modules": ["tests/test_a.py"]}
    assert W.build(timings, _deps(("tests/test_a.py::test_x", own),
                                  ("tests/test_a.py::test_y", own_y))).groups == ()
    # With a shared product dependency left over, the same two tests do group.
    shared_x = {"functions": [*own["functions"], ("src/a.py", "f")], "modules": own["modules"]}
    shared_y = {"functions": [*own_y["functions"], ("src/a.py", "f")], "modules": own_y["modules"]}
    work = W.build(timings, _deps(("tests/test_a.py::test_x", shared_x),
                                  ("tests/test_a.py::test_y", shared_y)))
    assert len(work.groups) == 1


def test_a_parametrized_function_is_one_member_with_summed_time():
    timings = [_t("tests/test_a.py::test_p[1]", call=1.0), _t("tests/test_a.py::test_p[2]", call=2.0),
               _t("tests/test_a.py::test_q", call=0.5)]
    deps = _deps(*((t.test_id, SHARED) for t in timings))
    group = W.build(timings, deps).groups[0]
    assert group.members == (("tests/test_a.py::test_p", 3.0), ("tests/test_a.py::test_q", 0.5))
    assert group.saving_s == 3.0


def test_a_parametrized_function_with_one_opaque_case_never_groups():
    timings = [_t("tests/test_a.py::test_p[1]", call=1.0), _t("tests/test_a.py::test_p[2]", call=1.0),
               _t("tests/test_a.py::test_q", call=1.0)]
    deps = _deps(("tests/test_a.py::test_p[1]", SHARED),
                 ("tests/test_a.py::test_p[2]", {**SHARED, "opaque": True}),
                 ("tests/test_a.py::test_q", SHARED))
    assert W.build(timings, deps).groups == ()


def test_groups_are_cut_at_the_cap_and_ranked_by_saving_then_file():
    timings, deps = [], {}
    for index in range(W.GROUP_CAP + 5):
        file = f"tests/test_{index:03d}.py"
        for name in ("a", "b"):
            test_id = f"{file}::test_{name}"
            timings.append(_t(test_id, call=1.0 + (index % 3)))
            deps[test_id] = _d(test_id, functions=[("src/x.py", "f")])
    work = W.build(timings, deps)
    assert len(work.groups) == W.GROUP_CAP
    savings = [g.saving_s for g in work.groups]
    assert savings == sorted(savings, reverse=True)
    tied = [g.file for g in work.groups if g.saving_s == 1.0]
    assert tied == sorted(tied)


def test_no_dependency_data_gives_no_groups_and_the_note():
    work = W.build([_t("tests/test_a.py::test_x", call=1.0)], None)
    assert work.groups == () and work.deps_available is False
    text = W.render_markdown(work)
    section = text.split("## Prune candidates")[1].split("## Speed-up targets")[0]
    assert "no dependency data: run ptest --full once with selection recording" in section


# -- speed-up targets (O6.3b) -------------------------------------------------

def test_the_two_second_floor_decides_one_case():
    timings = [_t("t/a.py::at_floor", call=2.0), _t("t/a.py::above", call=2.01)]
    assert [t.test_id for t in W.build(timings, {}).targets] == ["t/a.py::above"]


def test_a_target_row_carries_the_phases_and_the_reducible_time():
    work = W.build([_t("t/a.py::slow", setup=1.0, call=4.0, teardown=0.5)], {})
    target = work.targets[0]
    assert (target.setup_s, target.call_s, target.teardown_s) == (1.0, 4.0, 0.5)
    assert target.total_s == 5.5 and target.reducible_s == 5.0 == C.optimize_reducible_s(5.5)


def test_the_prefix_stops_at_the_smallest_prefix_holding_eighty_percent():
    # reducible: 40 + 40 + 10 + 10 = 100 (totals 40.5, 40.5, 10.5, 10.5)
    base = [_t("t/a.py::a", call=40.5), _t("t/a.py::b", call=40.5),
            _t("t/a.py::c", call=10.5), _t("t/a.py::d", call=10.5)]
    # 40 + 40 = 80 >= 0.8 * 100: the third test is not needed.
    assert [t.test_id for t in W.build(base, {}).targets] == ["t/a.py::a", "t/a.py::b"]
    # One test more makes the suite 110: 80 < 88, so the third is added.
    more = [*base, _t("t/a.py::e", call=10.5)]
    assert [t.test_id for t in W.build(more, {}).targets] == ["t/a.py::a", "t/a.py::b", "t/a.py::c"]


def test_a_prefix_just_below_eighty_percent_takes_one_more_test():
    timings = [_t("t/a.py::a", call=40.5), _t("t/a.py::b", call=39.5),
               _t("t/a.py::c", call=10.5), _t("t/a.py::d", call=10.5)]  # 40+39 = 79 < 80
    assert len(W.build(timings, {}).targets) == 3


def test_all_candidates_are_taken_when_they_cannot_reach_the_share():
    timings = [_t("t/a.py::slow", call=3.0)] + [_t(f"t/b.py::fast{i}", call=2.0) for i in range(100)]
    assert [t.test_id for t in W.build(timings, {}).targets] == ["t/a.py::slow"]


def test_forty_one_candidates_give_forty_targets():
    timings = [_t(f"t/a.py::slow{i:02d}", call=3.0) for i in range(41)]
    timings += [_t(f"t/b.py::fast{i}", call=2.0) for i in range(2000)]  # keeps 80% out of reach
    work = W.build(timings, {})
    assert len(work.targets) == C.OPTIMIZE_TARGET_CAP == 40


def test_targets_rank_by_reducible_time_then_id():
    timings = [_t("t/a.py::b", call=5.0), _t("t/a.py::a", call=5.0), _t("t/a.py::c", call=9.0)]
    assert [t.test_id for t in W.build(timings, {}).targets] == ["t/a.py::c", "t/a.py::a", "t/a.py::b"]


# -- clusters -----------------------------------------------------------------

def test_clusters_group_by_folder_ranked_by_reducible_time():
    timings = [_t("t/api/test_a.py::x", call=10.0), _t("t/api/test_b.py::y", call=1.0),
               _t("t/ui/test_c.py::z", call=20.0), _t("test_root.py::r", call=0.2)]
    clusters = W.build(timings, {}).clusters
    assert [(c.folder, c.serial_s, c.reducible_s, c.targets) for c in clusters] == [
        ("t/ui", 20.0, 19.5, 1), ("t/api", 11.0, 10.0, 1), (".", 0.2, 0.0, 0)]


def test_clusters_are_cut_at_the_cap():
    timings = [_t(f"d{i:03d}/test_a.py::x", call=1.0) for i in range(W.CLUSTER_CAP + 7)]
    assert len(W.build(timings, {}).clusters) == W.CLUSTER_CAP


# -- markdown -----------------------------------------------------------------

def _sample():
    timings, deps = [], {}
    for index in range(30):
        test_id = f"tests/d{index % 3}/test_f{index % 5}.py::test_{index}"
        timings.append(_t(test_id, setup=0.1 * (index % 4), call=1.0 + index * 0.37, teardown=0.05))
        deps[test_id] = _d(test_id, functions=[("src/x.py", "f")])
    return timings, deps


def test_sections_and_numbers_are_rendered():
    timings, deps = _sample()
    text = W.render_markdown(W.build(timings, deps))
    assert text.index("## Prune candidates") < text.index("## Speed-up targets") < text.index("## Suggested clusters")
    assert "| test | setup s | call s | teardown s | total s | reducible s |" in text
    assert "### Group 1:" in text
    assert "`tests/d2/test_f4.py::test_29`" in text


def test_same_inputs_give_identical_bytes_and_input_order_does_not_matter():
    timings, deps = _sample()
    first = W.render_markdown(W.build(timings, deps))
    assert first == W.render_markdown(W.build(timings, deps))
    shuffled = list(timings)
    random.Random(7).shuffle(shuffled)
    assert first == W.render_markdown(W.build(shuffled, dict(reversed(list(deps.items())))))
    assert first.encode() == W.render_markdown(W.build(shuffled, deps)).encode()


@pytest.mark.parametrize("raw", ["a\nb", "a`b", "a|b", "a\x00b", "a\x1b[31mb", "a\rb", "a b"])
def test_a_hostile_id_never_reaches_the_markdown_raw(raw):
    test_id = f"t/a.py::{raw}"
    text = W.render_markdown(W.build([_t(test_id, call=5.0)], {}))
    row = next(line for line in text.splitlines() if line.startswith("| `t/a.py::"))
    assert raw not in text
    assert row.count("|") == 7 and row.count("`") == 2
    assert all(ch.isprintable() for ch in row)


def test_a_huge_id_is_rendered_whole_and_a_hundred_thousand_tests_stay_bounded():
    huge = "t/a.py::" + "x" * 4000
    assert huge in W.render_markdown(W.build([_t(huge, call=5.0)], {}))
    timings = [_t(f"tests/d{i % 400}/test_{i % 900}.py::test_{i}", call=0.5 + (i % 7) * 0.9)
               for i in range(100_000)]
    # The contract is the byte bound (O6). No wall-clock bound: under coverage
    # tracing on a loaded machine it failed a real before run at 2.36 s.
    text = W.render_markdown(W.build(timings, {}))
    assert len(text.encode()) <= W.MARKDOWN_MAX_BYTES


def test_output_over_the_limit_drops_rows_with_one_truncated_line(monkeypatch):
    monkeypatch.setattr(W, "MARKDOWN_MAX_BYTES", 600)
    timings = [_t(f"t/a.py::slow{i:02d}", call=3.0) for i in range(30)]
    text = W.render_markdown(W.build(timings, {}))
    assert len(text.encode()) <= 600
    assert text.count("truncated:") == 1
    assert text.rstrip().endswith(W._TRUNCATED)


def test_a_group_shows_at_most_fifty_members_then_a_count():
    timings, deps = [], {}
    for index in range(53):
        test_id = f"t/a.py::test_{index:02d}"
        timings.append(_t(test_id, call=1.0))
        deps[test_id] = _d(test_id, functions=[("src/x.py", "f")])
    text = W.render_markdown(W.build(timings, deps))
    assert text.count("- `t/a.py::test_") == W.GROUP_MEMBERS_SHOWN
    assert "- +3 more" in text


def test_empty_input_renders_every_section_with_a_note():
    text = W.render_markdown(W.build([], {}))
    assert "no group of tests" in text and "no test takes longer" in text and "no clusters" in text


def test_a_folder_holding_half_the_reducible_time_splits_into_files():
    """Smoke finding: ptest's suite lives in one folder, so the folder cluster
    named nothing useful. That folder is listed by file instead."""
    timings = [_t("tests/ng/test_a.py::x", call=10.0), _t("tests/ng/test_b.py::y", call=4.0),
               _t("tests/other/test_c.py::z", call=3.0)]
    clusters = W.build(timings, {}).clusters
    assert [c.folder for c in clusters] == [
        "tests/ng/test_a.py", "tests/ng/test_b.py", "tests/other"]
