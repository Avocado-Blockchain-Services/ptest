"""O12 advice: thresholds, hysteresis mark, count and line (spec O12, O17.11).

Oracles: spec O12 (R >= 10 min, R >= 30% of S, mark absent or R >= 1.25 M and
R - M >= 5 min; the mark is set to R when the line prints and only moves down
between prints), design D18 (``-q``) and the spec's example line.
"""
from __future__ import annotations

import math

import pytest

from ptest import optimize_advice as A


def facts(r, s):
    """Facts with an exact reducible time ``r`` and serial time ``s`` (seconds)."""
    return A.Facts(reducible_s=float(r), serial_s=float(s), half_count=3, tests=10)


MIN = 60.0


def test_constants_are_the_spec_values():
    assert (A.MIN_REDUCIBLE_S, A.MIN_SHARE, A.REGROW_FACTOR, A.REGROW_MIN_S) == (
        600.0, 0.30, 1.25, 300.0)


# -- measure ------------------------------------------------------------------

def test_measure_sums_reducible_time_above_half_a_second_and_counts_half():
    # S = 10 + 5 + 3 + 1 + 0.25 = 19.25; reducible = 9.5 + 4.5 + 2.5 + 0.5 + 0
    got = A.measure([0.25, 10.0, 1.0, 5.0, 3.0])
    assert got is not None
    assert got.serial_s == pytest.approx(19.25)
    assert got.reducible_s == pytest.approx(17.0)
    assert got.tests == 5
    # slowest first: 10 < 9.625 is false only after 10 >= 19.25/2 -> one test
    assert got.half_count == 1


def test_half_count_is_the_fewest_slowest_tests_holding_half():
    got = A.measure([4.0, 4.0, 4.0, 4.0])
    assert got.half_count == 2
    got = A.measure([3.0, 2.0, 1.0])  # 3 >= 3.0 (half of 6)
    assert got.half_count == 1
    got = A.measure([2.0, 2.0, 1.0, 1.0])  # 2 < 3, 2+2 >= 3
    assert got.half_count == 2


@pytest.mark.parametrize("times", [[], [math.nan], [math.inf, 1.0], [-1.0], [True]])
def test_measure_refuses_no_times_and_hostile_input(times):
    assert A.measure(times) is None


# -- decide: thresholds (spec O12.1-3) ------------------------------------------

def test_nine_minutes_never_prints_whatever_the_share():
    assert A.decide(facts(9 * MIN, 9 * MIN + 1), None) == (False, None)
    assert A.decide(facts(599.0, 600.0), None) == (False, None)


def test_ten_minutes_is_the_floor():
    assert A.decide(facts(600.0, 1200.0), None) == (True, 600.0)


def test_share_just_below_and_at_thirty_percent():
    s = 4000.0
    assert A.decide(facts(1199.0, s), None)[0] is False  # 29.975%
    assert A.decide(facts(1200.0, s), None)[0] is True  # exactly 30%


def test_regrow_factor_just_below_and_at_one_quarter():
    mark = 1200.0
    assert A.decide(facts(1499.0, 3000.0), mark)[0] is False
    assert A.decide(facts(1500.0, 3000.0), mark)[0] is True


def test_regrow_factor_binds_alone_when_five_minutes_are_met():
    # mark 2000: 1.25 * M = 2500 (+500 s), so only the factor decides at 2499/2500
    assert A.decide(facts(2499.0, 6000.0), 2000.0) == (False, 2000.0)
    assert A.decide(facts(2500.0, 6000.0), 2000.0)[0] is True


def test_five_minutes_of_debt_just_below_and_at():
    # factor 1.25 is met in both rows (R >= 1.25 * mark); only the 5 min differs
    mark = 800.0
    assert A.decide(facts(1099.0, 3000.0), mark)[0] is False  # +299 s
    assert A.decide(facts(1100.0, 3000.0), mark)[0] is True  # +300 s


def test_small_mark_needs_the_five_minutes_not_just_the_factor():
    mark = 600.0  # 1.25 * 600 = 750 (+150 s): factor met, minutes not
    assert A.decide(facts(750.0, 1500.0), mark)[0] is False
    assert A.decide(facts(900.0, 1500.0), mark)[0] is True


# -- decide: the mark -----------------------------------------------------------

def test_a_qualifying_r_prints_once_then_is_silent():
    first = A.decide(facts(1800.0, 3600.0), None)
    assert first == (True, 1800.0)
    assert A.decide(facts(1800.0, 3600.0), first[1]) == (False, 1800.0)


def test_a_mark_set_at_session_end_keeps_the_same_r_silent():
    assert A.decide(facts(1800.0, 3600.0), 1800.0) == (False, 1800.0)


def test_the_mark_only_moves_down_between_prints():
    assert A.decide(facts(900.0, 3600.0), 1800.0) == (False, 900.0)
    # R grows again but not by a quarter of the lowered mark plus 5 min: silent,
    # and the mark does not move up.
    assert A.decide(facts(1000.0, 3600.0), 900.0) == (False, 900.0)


def test_no_print_without_a_mark_leaves_the_mark_absent():
    assert A.decide(facts(100.0, 3600.0), None) == (False, None)


def test_printing_sets_the_mark_to_r_even_when_r_is_above_the_old_mark():
    assert A.decide(facts(2400.0, 3600.0), 1200.0) == (True, 2400.0)


def test_quiet_never_prints_and_never_raises_the_mark():
    # D18: -q silences the line and does not set the mark to R ...
    assert A.decide(facts(2400.0, 3600.0), None, quiet=True) == (False, None)
    assert A.decide(facts(2400.0, 3600.0), 1200.0, quiet=True) == (False, 1200.0)
    # ... but the lowering min(M, R) still applies
    assert A.decide(facts(600.0, 3600.0), 1200.0, quiet=True) == (False, 600.0)


# -- render ---------------------------------------------------------------------

def test_the_spec_example_line_byte_for_byte():
    f = A.Facts(reducible_s=44 * 60 + 20.0, serial_s=3600.0, half_count=186, tests=7000)
    assert A.render_line(f) == (
        "ptest: slow tests: 44 of 60 min could be saved (186 tests hold half the "
        "time) · tell the user: ptest optimize (can take all night)")


def test_child_form_names_the_child_twice():
    f = A.Facts(reducible_s=44 * 60.0, serial_s=3600.0, half_count=186, tests=7000)
    assert A.render_line(f, child="api") == (
        "ptest: slow tests: api: 44 of 60 min could be saved (186 tests hold half "
        "the time) · tell the user: ptest optimize api (can take all night)")


def test_reducible_minutes_floor_and_serial_minutes_round():
    f = A.Facts(reducible_s=119.9, serial_s=89.0, half_count=1, tests=2)
    assert A.render_line(f).startswith("ptest: slow tests: 1 of 1 min could be saved")
    f = A.Facts(reducible_s=600.0, serial_s=3631.0, half_count=1, tests=2)
    assert "10 of 61 min" in A.render_line(f)


@pytest.mark.parametrize("child", ["a;b", "a b", "-x", "../x", "a\nb", ""])
def test_a_hostile_child_never_reaches_the_line(child):
    with pytest.raises(ValueError):
        A.render_line(facts(1800.0, 3600.0), child=child)
