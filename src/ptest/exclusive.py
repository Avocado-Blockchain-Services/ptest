"""``ptest exclusive -- <command>``: run one command holding the whole machine.

Task 1 only fixes the entry point the CLI dispatches to.
"""
from __future__ import annotations

from pathlib import Path

from . import contracts as C


def run_exclusive(domain: C.DomainPaths, argv: tuple[str, ...], cwd: Path, *,
                  queue_timeout_s: float, timeout_s: float | None,
                  quiet: bool, verbose: bool) -> int:
    """Queue for every slot, run ``argv`` literally, return its exit code."""
    raise NotImplementedError
