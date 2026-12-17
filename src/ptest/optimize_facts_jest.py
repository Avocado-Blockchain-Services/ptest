"""Jest facts of ``ptest optimize`` (spec J15-J21).

The jest entry of the ``RunnerFacts`` layer: start refusals over the
project's jest setup (J17), per-test times and per-file overhead over the
ptest reporter's JSON document (J18), covered lines over
``coverage-final.json`` (J19, shared with vitest through
``optimize_istanbul``), and the J21 yardstick.

This facts module is the only optimize module besides
``optimize_facts_pytest`` and ``optimize_facts_vitest`` that imports the
adapter: it uses the pre-existing adapter readers (``installed_major``,
``config_sources``) and builds the adapter's ``GeneratedControls`` itself in
``controls`` (R1.2). ``controls``, ``discard``, ``collect`` and
``store_times`` never raise.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Any
from collections.abc import Mapping

from . import archive
from . import contracts as C
from . import files
from . import history
from . import optimize_coverage as cov
from . import optimize_facts as F
from . import optimize_ids as I
from . import optimize_istanbul as istanbul
from . import optimize_session as S
from .adapters import jest as jest_adapter
from .adapters import node_project as _node
from .optimize_facts_vitest import (
    _discard as _discard,
    _ready as _ready,
    _store_times as _store_times,
    _read_times as _read_times,
    red_without_failed_test as red_without_failed_test,
)

_START_NOTES = (
    "if tsconfig or eslint cover the whole project, exclude tests_archive/ "
    "there first (archived files keep broken relative imports)",
)

_REPORT_MAX_BYTES = 128 * 1024 * 1024
_COVERAGE_RAW_MAX_BYTES = 64 * 1024 * 1024
_CONFIG_FILE_MAX_BYTES = 1024 * 1024
_MAX_IDS = 200_000
_FAILED_STATES = frozenset({"failed", "error"})
_ZERO_STATES = frozenset({"pending", "todo", "skipped", "disabled"})
_COVERAGE_FILE = "coverage-final.json"

_PROJECTS_RE = re.compile(r"\bprojects\b")
_REPORTERS_RE = re.compile(r"\breporters\b")
_PROJECT_FLAGS = frozenset(
    {"--projects", "--selectProjects", "--ignoreProjects"})
_LONG_RUNNER_FLAGS = frozenset({
    "--reporters", "--json", "--outputFile", "--config", "-c",
    "--rootDir", "--roots", "--filter", "--shard", "--bail", "-b",
    "--testPathIgnorePatterns", "--testNamePattern", "-t",
    "--changedSince", "--onlyChanged", "-o", "--lastCommit",
    "--onlyFailures", "-f"})
_SHORT_RUNNER_FLAGS = ("-c", "-b", "-t", "-o", "-f")


# ------------------------------------------------------- J17: start refusal


def _has_projects_flag(tokens: object) -> bool:
    """A projects flag in runner args (J17 row 3)."""
    args = tokens if isinstance(tokens, (tuple, list)) else ()
    for token in args:
        if not isinstance(token, str) or not token:
            continue
        if token.partition("=")[0] in _PROJECT_FLAGS:
            return True
    return False


def _runner_flag_tokens(tokens: object) -> bool:
    """A reporter/coverage/config/selection flag in runner args (J17 row 7)."""
    args = tokens if isinstance(tokens, (tuple, list)) else ()
    for token in args:
        if not isinstance(token, str) or not token:
            continue
        head = token.split("=", 1)[0]
        if head in _LONG_RUNNER_FLAGS:
            return True
        if head.startswith("--coverage") or head.startswith("--collectCoverage"):
            return True
        if token in _SHORT_RUNNER_FLAGS:
            return True
        for short in _SHORT_RUNNER_FLAGS:
            if token.startswith(short) and not token.startswith("--"):
                return True
    return False


def _start_refusal(config: C.Config, root: Path) -> str | None:
    try:
        major = jest_adapter.installed_major(Path(root))
    except Exception:
        major = None
    if major is None:
        if not os.path.lexists(Path(root) / "node_modules" / "jest"):
            return "jest-not-installed"
        return "jest-version"
    if major < 29:
        return "jest-old"
    runner = config.runner
    if _has_projects_flag(getattr(runner, "args", ())) or _has_projects_flag(
            getattr(runner, "full_args", ())):
        return "jest-projects"
    try:
        sources = jest_adapter.config_sources(Path(root))
    except _node.Unknown:
        return "jest-reporters"
    if len(sources) > 1:
        return "jest-reporters"
    texts = [source.text for source in sources]
    if any(_PROJECTS_RE.search(text) for text in texts):
        return "jest-projects"
    if any(_REPORTERS_RE.search(text) for text in texts):
        return "jest-reporters"
    if _runner_flag_tokens(getattr(runner, "args", ())) or _runner_flag_tokens(
            getattr(runner, "full_args", ())):
        return "jest-runner-flags"
    # The yardstick holds the jest config bytes from --start, so the archive
    # ignore must be in place before it (keeps bare ptest on changed tests).
    if not jest_adapter.config_ignores_archive(Path(root)):
        return "jest-archive-not-ignored"
    return None


# ------------------------------------------------------- J21: the yardstick


_YARDSTICK_FILES = (
    ".ptest.toml", "package.json", "package-lock.json",
    "pnpm-lock.yaml", "yarn.lock") + jest_adapter.JEST_CONFIGS + (
    "babel.config.js", "babel.config.cjs", "babel.config.mjs",
    "babel.config.cts", "babel.config.json",
    ".babelrc", ".babelrc.json", ".babelrc.js", ".babelrc.cjs",
    ".babelrc.mjs")


def _read_root_files(root: Path) -> dict[str, bytes]:
    """Bounded bytes of every existing root file the yardstick covers.

    An existing file always yields a key, even an empty one or one past the
    bound (whose hash covers the first bound + 1 bytes). Only a missing or
    unreadable file yields no key.
    """
    found: dict[str, bytes] = {}
    for name in _YARDSTICK_FILES:
        try:
            os.lstat(Path(root) / name)
            found[name] = files.read_regular(
                Path(root), name, _CONFIG_FILE_MAX_BYTES + 1)
        except (OSError, C.Problem):
            continue
    return found


def _yardstick(config: C.Config, root: Path) -> dict[str, str]:
    runner = config.runner
    parts = {
        "launcher": S.digest(list(runner.launcher)),
        "args": S.digest(list(runner.args)),
        "full_args": S.digest(list(runner.full_args)),
        "coverage_args": S.digest(list(getattr(runner, "coverage_args", ()))),
        "test_roots": S.digest(list(runner.test_roots)),
    }
    for name, data in _read_root_files(Path(root)).items():
        parts[name] = hashlib.sha256(data).hexdigest()
    parts["jest"] = S.digest(_node.package_version(Path(root), "jest") or "")
    return parts


# ------------------------------------------------------------- J16: controls


def _packaged_reporter_bytes() -> bytes:
    """The packaged reporter document, bounded, never through a link."""
    path = Path(__file__).resolve().parent / "resources" / "jest" / S.JEST_REPORTER_COPY
    stamp = os.lstat(path)
    if not stat.S_ISREG(stamp.st_mode):
        raise ValueError("packaged reporter is not a regular file")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        with os.fdopen(fd, "rb") as stream:
            data = stream.read(S.BOUNDS[S.JEST_REPORTER_COPY] + 1)
    except OSError:
        raise ValueError("packaged reporter cannot be read") from None
    if not data or len(data) > S.BOUNDS[S.JEST_REPORTER_COPY]:
        raise ValueError("packaged reporter is empty or over its bound")
    return data


def _controls(request: F.ControlRequest) -> F.Controls | None:
    try:
        config, run_request = request.config, request.request
        if (run_request.setup_only or run_request.shadow
                or run_request.probe is not None
                or run_request.mode is C.Mode.PROBE):
            return None
        root, session_dir = Path(request.root), request.session_dir
        hidden = archive.ignore_dir(root, config) is not None
        if session_dir is None:
            if not hidden:
                return None
            return F.Controls(
                var=jest_adapter.GENERATED,
                value=jest_adapter.GeneratedControls(hide_archive=True),
                report=None, raw=None, measuring=False)
        reporter_path: str | None = None
        report_path: str | None = None
        try:
            packaged = _packaged_reporter_bytes()
            S.write_file(Path(session_dir), S.JEST_REPORTER_COPY, packaged)
            reporter_path = str(Path(session_dir) / S.JEST_REPORTER_COPY)
            report_path = str(S.new_times_report(Path(session_dir)))
        except (OSError, ValueError, S.SessionError):
            reporter_path, report_path = None, None
        coverage_dir: str | None = None
        would_measure = False
        if (request.phase in ("before", "after")
                and run_request.mode is C.Mode.FULL
                and not run_request.argv and run_request.coverage):
            would_measure = True
            # The coverage controls need a report: a run whose reporter
            # copy failed gets no coverage directory at all, and collect
            # records the gap as no-test-data.
            if report_path is not None:
                try:
                    coverage_dir = str(S.new_jest_coverage_dir(Path(session_dir)))
                except (OSError, ValueError, S.SessionError):
                    coverage_dir = None
        if report_path is None and would_measure:
            # A measuring run that lost its reporter: no reporter or coverage
            # tokens, only the archive hide if any, and collect records
            # no-test-data.
            return F.Controls(
                var=jest_adapter.GENERATED,
                value=jest_adapter.GeneratedControls(hide_archive=hidden),
                report=None, raw=None, measuring=True)
        if reporter_path is None and report_path is None and not hidden:
            return None
        # R1.2: this facts module builds the adapter's GeneratedControls
        # itself; optimize_run never imports an adapter.
        session = (str(session_dir)
                   if (reporter_path is not None or report_path is not None
                       or coverage_dir is not None)
                   else None)
        return F.Controls(
            var=jest_adapter.GENERATED,
            value=jest_adapter.GeneratedControls(
                session_dir=session, hide_archive=hidden,
                reporter_path=reporter_path, report_path=report_path,
                coverage_dir=coverage_dir),
            report=Path(report_path) if report_path is not None else None,
            raw=Path(coverage_dir) if coverage_dir is not None else None,
            measuring=coverage_dir is not None)
    except Exception:
        return None


# -------------------------------------------------------------- J18: collect


def _refuse_constant(_constant: str) -> object:
    raise ValueError("non-finite number")


def _parse_report(data: bytes) -> dict:
    try:
        doc = json.loads(data.decode("utf-8"), parse_constant=_refuse_constant)
    except (UnicodeError, ValueError, RecursionError, MemoryError):
        raise ValueError("report is not valid JSON") from None
    if not isinstance(doc, dict) or "error" in doc:
        raise ValueError("report holds an error document")
    if not isinstance(doc.get("files"), list):
        raise ValueError("report has no files list")
    return doc


def _relative_file(path: object, root: str) -> str | None:
    """Project-relative file for a report path, or None to drop it."""
    if (not isinstance(path, str) or not path or "\\" in path
            or "\x00" in path or ".." in path.split("/")):
        return None
    if not path.startswith("/"):
        return None
    if path == root:
        return None
    if not path.startswith(root + "/"):
        return None
    rel = path[len(root) + 1:]
    if not rel or ".." in rel.split("/"):
        return None
    first = rel.split("/", 1)[0]
    if first in (archive.ARCHIVE_DIR, "node_modules"):
        return None
    return rel


def _test_seconds(duration: object, status: object) -> float | None:
    """Call seconds for one test entry, or None when the entry is unusable."""
    if not isinstance(status, str):
        return None
    if duration is None or status in _ZERO_STATES:
        return 0.0
    if isinstance(duration, bool):
        return None
    if isinstance(duration, (int, float)) and duration == duration:
        return max(float(duration), 0.0) / 1000.0
    return None


def _entry_overhead_ms(entry: Mapping[str, Any], total_ms: float) -> float:
    """Overhead seconds of one file entry over its summed test durations."""
    start = entry.get("start")
    end = entry.get("end")
    env_start = entry.get("envStart")
    for value in (start, end):
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or value != value or value <= 0):
            return 0.0
    earliest = float(start)
    if (not isinstance(env_start, bool)
            and isinstance(env_start, (int, float))
            and env_start == env_start and env_start > 0):
        earliest = min(earliest, float(env_start))
    return max(0.0, float(end) - earliest - total_ms) / 1000.0


def _collect_report(root: str, data: bytes) -> tuple[
        tuple[history.TestTiming, ...], tuple[F.FileOverhead, ...], tuple[str, ...]]:
    doc = _parse_report(data)
    calls: dict[str, float] = {}
    order: list[str] = []
    per_file: dict[str, float] = {}
    durations: dict[str, float] = {}
    overhead_of: dict[str, dict] = {}
    failed: list[str] = []
    for entry in doc["files"]:
        if not isinstance(entry, dict):
            continue
        rel = _relative_file(entry.get("path"), root)
        if rel is None:
            continue
        tests = entry.get("tests")
        if not isinstance(tests, list):
            continue
        overhead_of.setdefault(rel, entry)
        durations.setdefault(rel, 0.0)
        per_file.setdefault(rel, 0.0)
        module_failed_tests = 0
        for test in tests:
            if not isinstance(test, dict):
                continue
            titles = test.get("titles")
            if (not isinstance(titles, list) or not titles
                    or any(not isinstance(part, str) for part in titles)):
                continue
            seconds = _test_seconds(test.get("duration"), test.get("status"))
            if seconds is None:
                continue
            test_id = I.jest_test_id(rel, titles)
            if test_id not in calls:
                calls[test_id] = 0.0
                order.append(test_id)
            calls[test_id] += seconds
            per_file[rel] = per_file.get(rel, 0.0) + seconds
            durations[rel] = durations.get(rel, 0.0) + seconds * 1000.0
            test_status = test.get("status")
            if isinstance(test_status, str) and test_status in _FAILED_STATES:
                failed.append(test_id)
                module_failed_tests += 1
        if entry.get("failed") and module_failed_tests == 0:
            failed.append(rel)
    if len(order) > _MAX_IDS:
        raise ValueError("report names too many tests")
    timings = tuple(
        history.TestTiming(test_id=test_id,
                           file=test_id.split(I.VITEST_SEPARATOR, 1)[0],
                           setup_s=0.0, call_s=calls[test_id], teardown_s=0.0)
        for test_id in order)
    overheads = tuple(
        F.FileOverhead(file=rel, overhead_s=_entry_overhead_ms(entry, durations.get(rel, 0.0)),
                       tests_s=per_file.get(rel, 0.0))
        for rel, entry in overhead_of.items())
    return timings, overheads, tuple(failed)


def _read_bounded_below(parent: Path, name: str, limit: int) -> bytes:
    data = files.read_regular(parent, name, limit + 1)
    if not data or len(data) > limit:
        raise ValueError("report is missing or over its bound")
    return data


def _collect_inner(controls: F.Controls | None, output: F.RunOutput,
                   expected: bool) -> F.Collected:
    if not expected:
        # A measuring run that lost its reporter copy still records the gap.
        try:
            missing = bool(getattr(controls, "measuring", False))
        except Exception:
            missing = False
        return F.Collected(tests=None, files=(), failed=(), raw_lines=None,
                           problem="no-test-data" if missing else None)
    report = getattr(controls, "report", None)
    root = str(Path(output.root))
    parent, name = Path(report).parent, Path(report).name
    try:
        data = _read_bounded_below(parent, name, _REPORT_MAX_BYTES)
        tests, files_overhead, failed = _collect_report(root, data)
    except (OSError, ValueError, C.Problem):
        return F.Collected(tests=None, files=(), failed=(), raw_lines=None,
                           problem="no-test-data")
    raw_lines: bytes | None = None
    raw = getattr(controls, "raw", None)
    if raw is not None:
        try:
            raw_lines = _read_bounded_below(
                Path(raw), _COVERAGE_FILE, _COVERAGE_RAW_MAX_BYTES)
        except (OSError, ValueError, C.Problem):
            raw_lines = None
    return F.Collected(tests=tests, files=files_overhead, failed=failed,
                       raw_lines=raw_lines, problem=None)


def _collect(controls: F.Controls | None, output: F.RunOutput) -> F.Collected:
    try:
        report = getattr(controls, "report", None)
    except Exception:
        report = None
    expected = report is not None
    try:
        return _collect_inner(controls, output, expected)
    except Exception:
        if expected:
            return F.Collected(tests=None, files=(), failed=(), raw_lines=None,
                               problem="no-test-data")
        return F.Collected(tests=None, files=(), failed=(), raw_lines=None,
                           problem=None)


# -------------------------------------------------------- J19: covered lines


def _reduce_lines(raw: bytes, root: Path, config: C.Config) -> cov.Lines:
    _ = config
    return istanbul.reduce_lines(raw, Path(root), is_test=I.is_jest_test_path)


def _read_deps(_domain: C.DomainPaths,
              _config: C.Config) -> Mapping[str, Any] | None:
    return None


def _scope_index(_source: str) -> Any:
    return None


FACTS = F.RunnerFacts(
    kind=C.RunnerKind.JEST,
    capabilities=F.Capabilities(times=True, lines=True, archive=True, deps=False,
                                test_rows=False, advice=False,
                                scoped_reference=True),
    ids=I.JEST_RULES,
    scope_caveat=True,
    start_notes=_START_NOTES,
    start_refusal=_start_refusal,
    yardstick=_yardstick,
    controls=_controls,
    discard=_discard,
    collect=_collect,
    ready=_ready,
    store_times=_store_times,
    read_times=_read_times,
    read_deps=_read_deps,
    reduce_lines=_reduce_lines,
    scope_index=_scope_index,
)
