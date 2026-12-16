"""Vitest facts of ``ptest optimize`` (spec 0.11.0, R5, R6, R7, R13).

The vitest entry of the ``RunnerFacts`` layer: start refusals over the
project's vitest setup (R5), per-test times and per-file overhead over the
ptest reporter's JSON document (R6, R6.7), covered lines over
``coverage-final.json`` (R7), and the R13 yardstick.

This facts module is the only optimize module besides
``optimize_facts_pytest`` that imports the adapter: it uses the pre-existing
adapter readers (``_installed_major``, ``_read_config``, ``_strip_comments``,
``_Unknown``, the config name tuples) and builds the adapter's
``GeneratedControls`` itself in ``controls`` (R1.2). ``controls``,
``discard``, ``collect`` and ``store_times`` never raise.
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
from . import optimize_session as S
from .adapters import vitest as vitest_adapter

_START_NOTES = (
    "if tsconfig or eslint cover the whole project, exclude tests_archive/ "
    "there first (archived files keep broken relative imports)",
)

_REPORT_MAX_BYTES = 128 * 1024 * 1024
_COVERAGE_RAW_MAX_BYTES = 64 * 1024 * 1024
_CONFIG_FILE_MAX_BYTES = 1024 * 1024
_MANIFEST_MAX_BYTES = 64 * 1024
_MAX_IDS = 200_000
_FAILED_STATES = frozenset({"failed", "error"})
_COVERAGE_FILE = "coverage-final.json"
_COMMIT_RE = re.compile(r"[0-9a-f]{7,64}")
_PROJECTS_RE = re.compile(r"\b(?:projects|workspace|browser)\s*:|\bdefineWorkspace\s*\(")
_REPORTERS_RE = re.compile(r"\b(?:reporters|outputFile)\s*:")
_RUNNER_FLAG_NAMES = frozenset({
    "--reporter", "--outputFile", "--coverage", "--config", "--root",
    "--project", "--workspace",
})


# ------------------------------------------------------------- R5: versions


def _package_version(root: Path, package: str) -> str | None:
    """Version of the project-local ``package``, or None when unknown.

    The manifest itself must be a regular file (never a symlink) of bounded
    size; a symlinked package directory (pnpm) is fine. Same rule as the
    adapter's package reader.
    """
    if not package or "\\" in package or "\x00" in package:
        return None
    if any(part in ("", ".", "..") for part in package.split("/")):
        return None
    path = Path(root) / "node_modules" / package / "package.json"
    try:
        stamp = os.lstat(path)
        if not stat.S_ISREG(stamp.st_mode) or stamp.st_size > _MANIFEST_MAX_BYTES:
            return None
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            data = json.loads(stream.read(_MANIFEST_MAX_BYTES + 1).decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    version = data.get("version") if isinstance(data, dict) else None
    return version if isinstance(version, str) else None


def _major(version: str | None) -> int | None:
    match = re.fullmatch(r"(\d+)\.\d+\.\d+(?:[-+][0-9A-Za-z.+-]*)?",
                         version or "")
    return int(match.group(1)) if match else None


def _provider(root: Path) -> tuple[str | None, str | None]:
    """The (provider, version) pair for R5.1, or (None, None)."""
    vitest_major = _major(_package_version(root, "vitest"))
    if vitest_major is None:
        return None, None
    for name in ("@vitest/coverage-v8", "@vitest/coverage-istanbul"):
        version = _package_version(root, name)
        if version is not None and _major(version) == vitest_major:
            return ("v8" if name.endswith("v8") else "istanbul"), version
    return None, None


# ------------------------------------------------------- R5: start refusal


def _runner_flag_tokens(args: object) -> bool:
    """A reporter/coverage/config flag in runner args (R5 row 6)."""
    tokens = args if isinstance(args, (tuple, list)) else ()
    for token in tokens:
        if not isinstance(token, str) or not token:
            continue
        head = token.split("=", 1)[0]
        if head in _RUNNER_FLAG_NAMES:
            return True
        if head.startswith(("--coverage.", "--coverage-")):
            return True
        if token in ("-c", "-r"):
            return True
        for short in ("-c", "-r"):
            if token.startswith(short) and not token.startswith("--"):
                return True
    return False


def _read_project_configs(root: Path) -> list[str] | str:
    """Stripped config texts, or a refusal code when one cannot be read."""
    texts: list[str] = []
    names = vitest_adapter._VITEST_CONFIGS + vitest_adapter._VITE_CONFIGS
    for name in names:
        try:
            text = vitest_adapter._read_config(Path(root), name)
        except vitest_adapter._Unknown:
            return "vitest-reporters"
        if text is None:
            continue
        try:
            texts.append(vitest_adapter._strip_comments(text))
        except vitest_adapter._Unknown:
            return "vitest-reporters"
    return texts


def _start_refusal(config: C.Config, root: Path) -> str | None:
    try:
        major = vitest_adapter._installed_major(Path(root))
    except Exception:
        major = None
    if major is None:
        if not os.path.lexists(Path(root) / "node_modules" / "vitest"):
            return "vitest-not-installed"
        return "vitest-version"
    if major < 3:
        return "vitest-old"
    provider, _version = _provider(Path(root))
    if provider is None:
        return "vitest-coverage-package"
    names = vitest_adapter._WORKSPACE_FILES
    if any(os.path.lexists(Path(root) / name) for name in names):
        return "vitest-projects"
    texts = _read_project_configs(Path(root))
    if isinstance(texts, str):
        return texts
    if any(_PROJECTS_RE.search(text) for text in texts):
        return "vitest-projects"
    if any(_REPORTERS_RE.search(text) for text in texts):
        return "vitest-reporters"
    runner = config.runner
    if _runner_flag_tokens(getattr(runner, "args", ())) or _runner_flag_tokens(
            getattr(runner, "full_args", ())):
        return "vitest-runner-flags"
    return None


# ------------------------------------------------------------- R13: yardstick


def _read_root_files(root: Path) -> dict[str, bytes]:
    """Bounded bytes of every existing root file the yardstick covers.

    The 1 MiB bound matches the pytest precedent
    (``optimize_facts_pytest._CONFIG_FILE_MAX_BYTES``): an existing file
    always yields a key, even an empty one or one past the bound (whose
    hash covers the first bound + 1 bytes). Only a missing or unreadable
    file yields no key, so a lockfile that grows past the old 256 KiB
    adapter-reader bound can never silently leave the yardstick.
    """
    found: dict[str, bytes] = {}
    names = (".ptest.toml", "package.json", "package-lock.json",
             "pnpm-lock.yaml", "yarn.lock") + \
        vitest_adapter._VITEST_CONFIGS + vitest_adapter._VITE_CONFIGS + \
        vitest_adapter._WORKSPACE_FILES
    for name in names:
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
        "test_roots": S.digest(list(runner.test_roots)),
    }
    for name, data in _read_root_files(Path(root)).items():
        parts[name] = hashlib.sha256(data).hexdigest()
    vitest_version = _package_version(Path(root), "vitest") or ""
    provider, provider_version = _provider(Path(root))
    parts["vitest"] = S.digest(vitest_version)
    parts["coverage_provider"] = S.digest(provider or "")
    parts["coverage_package"] = S.digest(provider_version or "")
    return parts


# -------------------------------------------------------------- R4: controls


def _packaged_reporter_bytes() -> bytes:
    """The packaged reporter document, bounded, never through a link."""
    path = Path(__file__).resolve().parent / "resources" / "vitest" / S.REPORTER_COPY
    stamp = os.lstat(path)
    if not stat.S_ISREG(stamp.st_mode):
        raise ValueError("packaged reporter is not a regular file")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        with os.fdopen(fd, "rb") as stream:
            data = stream.read(S.BOUNDS[S.REPORTER_COPY] + 1)
    except OSError:
        raise ValueError("packaged reporter cannot be read") from None
    if not data or len(data) > S.BOUNDS[S.REPORTER_COPY]:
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
        exclude = archive.ignore_dir(root, config) is not None
        if session_dir is None:
            if not exclude:
                return None
            return F.Controls(
                var=vitest_adapter.GENERATED,
                value=vitest_adapter.GeneratedControls(exclude_archive=True),
                report=None, raw=None, measuring=False)
        reporter_path: str | None = None
        report_path: str | None = None
        try:
            packaged = _packaged_reporter_bytes()
            S.write_file(Path(session_dir), S.REPORTER_COPY, packaged)
            reporter_path = str(Path(session_dir) / S.REPORTER_COPY)
            report_path = str(S.new_times_report(Path(session_dir)))
        except (OSError, ValueError, S.SessionError):
            reporter_path, report_path = None, None
        coverage_dir: str | None = None
        provider: str | None = None
        would_measure = False
        if (request.phase in ("before", "after")
                and run_request.mode is C.Mode.FULL
                and not run_request.argv and run_request.coverage):
            provider, _version = _provider(root)
            would_measure = provider is not None
            # R4.1: coverage controls need a report, so a run whose reporter
            # copy failed gets no coverage directory at all (R6.5 records the
            # gap as no-test-data instead of failing the run).
            if provider is not None and report_path is not None:
                try:
                    coverage_dir = str(S.new_coverage_dir(Path(session_dir)))
                except (OSError, ValueError, S.SessionError):
                    coverage_dir, provider = None, None
            else:
                provider = None
        if report_path is None and would_measure:
            # A measuring run that lost its reporter: no reporter or coverage
            # tokens, only the archive exclude if any, and collect records
            # no-test-data.
            return F.Controls(
                var=vitest_adapter.GENERATED,
                value=vitest_adapter.GeneratedControls(exclude_archive=exclude),
                report=None, raw=None, measuring=True)
        if reporter_path is None and report_path is None and not exclude:
            return None
        # R1.2: this facts module builds the adapter's GeneratedControls
        # itself; optimize_run never imports an adapter.
        session = (str(session_dir)
                   if (reporter_path is not None or report_path is not None
                       or coverage_dir is not None)
                   else None)
        return F.Controls(
            var=vitest_adapter.GENERATED,
            value=vitest_adapter.GeneratedControls(
                session_dir=session, exclude_archive=exclude,
                reporter_path=reporter_path, report_path=report_path,
                coverage_dir=coverage_dir, provider=provider),
            report=Path(report_path) if report_path is not None else None,
            raw=Path(coverage_dir) if coverage_dir is not None else None,
            measuring=coverage_dir is not None)
    except Exception:
        return None


def _discard(controls: F.Controls) -> None:
    try:
        if controls is None:
            return
        report = getattr(controls, "report", None)
        if report is not None:
            try:
                os.unlink(report)
            except OSError:
                pass
        raw = getattr(controls, "raw", None)
        if raw is not None:
            S.remove_coverage_dir(Path(raw).parent, Path(raw))
    except Exception:
        return


# --------------------------------------------------------------- R6: collect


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


def _relative_module(module_id: object, root: str) -> str | None:
    """Project-relative file for a report module id, or None to drop it."""
    if (not isinstance(module_id, str) or not module_id or "\\" in module_id
            or "\x00" in module_id or ".." in module_id.split("/")):
        return None
    if not module_id.startswith("/"):
        return None
    if module_id == root:
        return None
    if not module_id.startswith(root + "/"):
        return None
    rel = module_id[len(root) + 1:]
    if not rel or ".." in rel.split("/"):
        return None
    first = rel.split("/", 1)[0]
    if first in (archive.ARCHIVE_DIR, "node_modules"):
        return None
    return rel


def _test_seconds(duration: object, state: object) -> float | None:
    """Call seconds for one test entry, or None when the entry is unusable."""
    if state == "skipped" or duration is None:
        return 0.0
    if isinstance(duration, bool):
        return None
    if isinstance(duration, (int, float)) and duration == duration:
        return max(float(duration), 0.0) / 1000.0
    return None


def _overhead_seconds(diagnostic: object) -> float:
    if not isinstance(diagnostic, dict):
        return 0.0
    total = 0.0
    for key in ("environmentSetupDuration", "prepareDuration",
                "collectDuration", "setupDuration"):
        value = diagnostic.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) and value == value and value > 0:
            total += float(value)
    return total / 1000.0


def _collect_report(root: str, data: bytes) -> tuple[
        tuple[history.TestTiming, ...], tuple[F.FileOverhead, ...], tuple[str, ...]]:
    doc = _parse_report(data)
    calls: dict[str, float] = {}
    order: list[str] = []
    per_file: dict[str, float] = {}
    overhead: dict[str, float] = {}
    failed: list[str] = []
    for entry in doc["files"]:
        if not isinstance(entry, dict):
            continue
        rel = _relative_module(entry.get("moduleId"), root)
        if rel is None:
            continue
        tests = entry.get("tests")
        if not isinstance(tests, list):
            continue
        diagnostic = entry.get("diagnostic")
        overhead.setdefault(rel, _overhead_seconds(diagnostic))
        per_file.setdefault(rel, 0.0)
        module_failed_tests = 0
        for test in tests:
            if not isinstance(test, dict):
                continue
            titles = test.get("titles")
            if (not isinstance(titles, list) or not titles
                    or any(not isinstance(part, str) for part in titles)):
                continue
            seconds = _test_seconds(test.get("duration"), test.get("state"))
            if seconds is None:
                continue
            test_id = I.vitest_test_id(rel, titles)
            if test_id not in calls:
                calls[test_id] = 0.0
                order.append(test_id)
            calls[test_id] += seconds
            per_file[rel] = per_file.get(rel, 0.0) + seconds
            if test.get("state") in _FAILED_STATES:
                failed.append(test_id)
                module_failed_tests += 1
        if entry.get("state") in _FAILED_STATES and module_failed_tests == 0:
            failed.append(rel)
    if len(order) > _MAX_IDS:
        raise ValueError("report names too many tests")
    timings = tuple(
        history.TestTiming(test_id=test_id,
                           file=test_id.split(I.VITEST_SEPARATOR, 1)[0],
                           setup_s=0.0, call_s=calls[test_id], teardown_s=0.0)
        for test_id in order)
    overheads = tuple(
        F.FileOverhead(file=rel, overhead_s=overhead.get(rel, 0.0),
                       tests_s=per_file.get(rel, 0.0))
        for rel in overhead)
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


def _ready(result: C.RunResult, collected: F.Collected) -> bool:
    try:
        return (result.status is C.Status.PASSED and result.exit_code == 0
                and collected.tests is not None
                and collected.raw_lines is not None)
    except Exception:
        return False


def red_without_failed_test(result: object, collected: F.Collected) -> bool:
    """R7.5: a red run whose report shows no failed test and no failed file."""
    try:
        status = getattr(result, "status", None)
        exit_code = getattr(result, "exit_code", None)
        red = status is C.Status.FAILED or (
            isinstance(exit_code, int) and not isinstance(exit_code, bool)
            and exit_code != 0)
        failed = tuple(getattr(collected, "failed", None) or ())
        tests = getattr(collected, "tests", None)
        return bool(red) and not failed and tests is not None
    except Exception:
        return False


# ------------------------------------------------- R6.6: the times files


def _times_name(which: str) -> str:
    if which == "before":
        return "times.before.json"
    if which == "after":
        return "times.after.json"
    raise ValueError("which must be before or after")


def _store_times(directory: Path, which: str, collected: F.Collected,
                 commit: str) -> None:
    try:
        name = _times_name(which)
        tests = getattr(collected, "tests", None)
        if tests is None or not isinstance(commit, str):
            return
        seen_files: dict[str, list[float]] = {}
        test_rows = []
        for timing in tests:
            test_rows.append([timing.test_id, timing.file, timing.call_s])
            seen_files.setdefault(timing.file, [0.0, 0.0])
        for overhead in tuple(getattr(collected, "files", None) or ()):
            slot = seen_files.setdefault(overhead.file, [0.0, 0.0])
            slot[0], slot[1] = overhead.overhead_s, overhead.tests_s
        doc = {"version": 1, "commit": commit, "tests": test_rows,
               "files": [[rel, slot[0], slot[1]] for rel, slot in seen_files.items()]}
        data = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if not data or len(data) > S.BOUNDS[name]:
            return
        S.write_file(Path(directory), name, data)
    except Exception:
        return


def _clean_number(value: object) -> float:
    if isinstance(value, bool):
        raise S.SessionError("damaged", "times")
    if isinstance(value, int):
        value = float(value)
    if not isinstance(value, float) or value != value or value < 0:
        raise S.SessionError("damaged", "times")
    return value


def _read_times(domain: C.DomainPaths, checkout: C.CheckoutIdentity,
                directory: Path, which: str) -> F.Times | None:
    _ = (domain, checkout)
    name = _times_name(which)
    raw = S.read_file(Path(directory), name)
    if raw is None:
        return None
    try:
        doc = json.loads(bytes(raw).decode("utf-8"),
                         parse_constant=_refuse_constant)
    except (UnicodeError, ValueError, RecursionError):
        raise S.SessionError("damaged", name) from None
    if (not isinstance(doc, dict) or set(doc) != {"version", "commit", "tests", "files"}
            or doc.get("version") != 1
            or not isinstance(doc.get("commit"), str)
            or _COMMIT_RE.fullmatch(doc["commit"]) is None
            or not isinstance(doc.get("tests"), list)
            or not isinstance(doc.get("files"), list)):
        raise S.SessionError("damaged", name)
    timings: list[history.TestTiming] = []
    for row in doc["tests"]:
        if (not isinstance(row, list) or len(row) != 3
                or not isinstance(row[0], str) or not isinstance(row[1], str)
                or not row[0] or not row[1]
                or len(row[0]) > I.ID_MAX_CHARS):
            raise S.SessionError("damaged", name)
        try:
            call_s = _clean_number(row[2])
        except S.SessionError:
            raise S.SessionError("damaged", name) from None
        timings.append(history.TestTiming(test_id=row[0], file=row[1],
                                         setup_s=0.0, call_s=call_s,
                                         teardown_s=0.0))
    overheads: list[F.FileOverhead] = []
    for row in doc["files"]:
        if (not isinstance(row, list) or len(row) != 3
                or not isinstance(row[0], str) or not row[0]):
            raise S.SessionError("damaged", name)
        try:
            overhead_s = _clean_number(row[1])
            tests_s = _clean_number(row[2])
        except S.SessionError:
            raise S.SessionError("damaged", name) from None
        overheads.append(F.FileOverhead(file=row[0], overhead_s=overhead_s,
                                        tests_s=tests_s))
    return F.Times(commit=doc["commit"], tests=tuple(timings),
                   files=tuple(overheads))


# -------------------------------------------------------- R7: covered lines


def _coverage_relative(key: object, root: str) -> str | None:
    """Project-relative path for a coverage key, or None to leave it out."""
    if (not isinstance(key, str) or not key or "\\" in key or "\x00" in key
            or len(key) > 4096):
        return None
    if key.startswith("/"):
        if ".." in key.split("/"):
            return None
        if key == root or not key.startswith(root + "/"):
            return None
        rel = key[len(root) + 1:]
    else:
        if ".." in key.split("/"):
            return None
        rel = key
    if not rel:
        return None
    first = rel.split("/", 1)[0]
    if first in (archive.ARCHIVE_DIR, "node_modules"):
        return None
    if I.VITEST_RULES.is_test_file(rel.rsplit("/", 1)[-1]):
        return None
    return rel


def _merge_lines(numbers: list[int]) -> tuple[tuple[int, int], ...]:
    out: list[tuple[int, int]] = []
    for number in sorted(set(numbers)):
        if out and out[-1][1] + 1 == number:
            out[-1] = (out[-1][0], number)
        else:
            out.append((number, number))
    return tuple(out)


def _reduce_lines(raw: bytes, root: Path, config: C.Config) -> cov.Lines:
    _ = config
    if not isinstance(raw, (bytes, bytearray)):
        raise cov.CoverageDataError("coverage report is not bytes")
    if len(raw) > _COVERAGE_RAW_MAX_BYTES:
        raise cov.CoverageDataError("coverage report is larger than 64 MiB")
    try:
        doc = json.loads(bytes(raw).decode("utf-8"),
                         parse_constant=_refuse_constant)
    except (UnicodeError, ValueError, RecursionError, MemoryError):
        raise cov.CoverageDataError("coverage report is not valid UTF-8 JSON") from None
    if not isinstance(doc, dict):
        raise cov.CoverageDataError("coverage report has no per-file object")
    root_text = str(Path(root))
    if (not root_text.startswith("/") or ".." in root_text.split("/")):
        raise cov.CoverageDataError("project root is not an absolute path")
    merged: dict[str, list[int]] = {}
    for key, entry in doc.items():
        rel = _coverage_relative(key, root_text)
        if rel is None:
            continue
        if not isinstance(entry, dict):
            raise cov.CoverageDataError("coverage file entry is malformed")
        statement_map = entry.get("statementMap")
        counts = entry.get("s")
        if not isinstance(statement_map, dict) or not isinstance(counts, dict):
            raise cov.CoverageDataError("coverage file entry is malformed")
        for sid, count in counts.items():
            if isinstance(count, bool) or not isinstance(count, int):
                raise cov.CoverageDataError("coverage count is malformed")
            if count <= 0:
                continue
            claim = statement_map.get(sid)
            if not isinstance(claim, dict):
                raise cov.CoverageDataError("coverage statement is malformed")
            start = claim.get("start")
            if not isinstance(start, dict):
                raise cov.CoverageDataError("coverage statement is malformed")
            line = start.get("line")
            if (isinstance(line, bool) or not isinstance(line, int)
                    or not 1 <= line <= cov.MAX_LINE):
                raise cov.CoverageDataError("coverage line is out of bounds")
            merged.setdefault(rel, []).append(line)
    lines: cov.Lines = {path: _merge_lines(merged[path]) for path in sorted(merged)}
    cov.encode_lines(lines, commit="0" * 40)
    return lines


def _read_deps(_domain: C.DomainPaths,
              _config: C.Config) -> Mapping[str, Any] | None:
    return None


def _scope_index(_source: str) -> Any:
    return None


FACTS = F.RunnerFacts(
    kind=C.RunnerKind.VITEST,
    capabilities=F.Capabilities(times=True, lines=True, archive=True, deps=False,
                                test_rows=False, advice=False,
                                scoped_reference=True),
    ids=I.VITEST_RULES,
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
