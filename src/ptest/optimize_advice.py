"""The O12 advice behind ``ptest optimize`` (0.10.0, spec O12).

Pure: no I/O, no clock, no environment. After a green full run that published
a baseline, the caller measures the per-test times and asks :func:`decide`
whether the one advice line prints and what the mark ``M`` becomes. The
thresholds are constants, not configuration (spec O12, O16).
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from . import contracts as C

#: Reducible time below this never prints (a small suite is never nagged).
MIN_REDUCIBLE_S = 600.0
#: Reducible time must be at least this share of the serial time.
MIN_SHARE = 0.30
#: Hysteresis: once told, debt must grow by this factor ...
REGROW_FACTOR = 1.25
#: ... and by at least this many seconds before the line prints again.
REGROW_MIN_S = 300.0


@dataclass(frozen=True, slots=True)
class Facts:
    reducible_s: float
    serial_s: float
    half_count: int
    tests: int


def measure(times: Sequence[float]) -> Facts | None:
    """Reducible and serial time of one baseline; None for nothing usable."""
    try:
        values = []
        for value in times:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            number = float(value)
            if not math.isfinite(number) or number < 0:
                return None
            values.append(number)
    except TypeError:
        return None
    if not values:
        return None
    serial = math.fsum(values)
    reducible = math.fsum(C.optimize_reducible_s(value) for value in values)
    half = 0
    held = 0.0
    if serial > 0:
        for value in sorted(values, reverse=True):
            half += 1
            held += value
            if held >= serial / 2:
                break
    return Facts(reducible_s=reducible, serial_s=serial, half_count=half,
                 tests=len(values))


def decide(facts: Facts, mark: float | None, *,
           quiet: bool = False) -> tuple[bool, float | None]:
    """``(print the line, new mark)`` for one measurement (spec O12).

    Prints iff ``R >= 10 min``, ``R >= 30 %`` of ``S``, and the mark is absent
    or ``R >= 1.25 M`` with ``R - M >= 5 min``; never under ``-q`` (D18). The
    new mark is ``R`` when the line prints, else ``min(M, R)`` when a mark
    exists, else absent.
    """
    reducible = facts.reducible_s
    qualifies = (
        reducible >= MIN_REDUCIBLE_S
        and reducible >= MIN_SHARE * facts.serial_s
        and (mark is None
             or (reducible >= REGROW_FACTOR * mark
                 and reducible - mark >= REGROW_MIN_S)))
    if qualifies and not quiet:
        return True, reducible
    if mark is not None:
        return False, min(mark, reducible)
    return False, None


def render_line(facts: Facts, *, child: str | None = None) -> str:
    """The one advice line; ValueError for a child that is not command-safe."""
    prefix = ""
    command = "ptest optimize"
    if child is not None:
        if not isinstance(child, str) or not C.NEXT_OPTIMIZE_CHILD_PATTERN.fullmatch(child):
            raise ValueError("child cannot be used in a command")
        prefix = f"{child}: "
        command = f"ptest optimize {child}"
    saved = int(facts.reducible_s // 60)
    total = round(facts.serial_s / 60)
    return (f"ptest: slow tests: {prefix}{saved} of {total} min could be saved "
            f"({facts.half_count} tests hold half the time) · tell the user: "
            f"{command} (can take all night)")
