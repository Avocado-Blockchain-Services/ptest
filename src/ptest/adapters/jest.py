"""Jest execution through the project-local Jest CLI.

``kind = "jest"`` runs ``node node_modules/jest/bin/jest.js`` with ptest-owned
generated options first, then the project's configured options, then caller
scope. Paths from the caller are translated into anchored, escaped regex
patterns after a final ``--``; literal tokens (from the first token starting
with ``-`` on) pass through as typed. ptest claims no per-test results; the
Jest exit code is the outcome.

When the installed Jest (29 or later) and the project's worker settings are
known, ptest caps Jest at the granted slots through ``--maxWorkers`` and the
run shares the machine like any bounded runner. A project's own lower literal
ceiling is kept, never raised. Anything ptest cannot read statically keeps
the exclusive command that reserves the whole machine.
"""
from __future__ import annotations

import contextvars
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from ptest import contracts as C

from . import node_project as _node

JEST_ENTRY = "node_modules/jest/bin/jest.js"
MIN_MAJOR = 29
JEST_EXCLUSIVE_NOTE = ("Jest runs as one exclusive command (node node_modules/jest/bin/jest.js); "
                       "ptest does not own Jest workers, selection or per-test results")
JEST_CAPPED_NOTE = ("ptest caps Jest at the granted workers (--maxWorkers); "
                    "ptest does not own Jest selection or per-test results")
REPORT_ENV = "PTEST_JEST_REPORT"
JEST_CONFIGS = tuple(f"jest.config.{ext}" for ext in ("js", "ts", "mjs", "cjs", "mts", "cts", "json"))
CHANGED_FLAGS = ("--changedSince", "--onlyChanged", "-o", "--lastCommit")
NO_TRANSLATION_FLAGS = ("--findRelatedTests", "--runTestsByPath")
ARGS_PROBLEM = "jest runner args must be options in --name=value form (found: {token})"
_CONFIRMED_WRAPPERS: tuple[str, ...] = ()

_LONG_BOUND_CONTROLS = ("--maxWorkers", "--runInBand", "--config", "--rootDir",
                        "--projects", "--selectProjects", "--ignoreProjects")
_SHORT_BOUND_CONTROLS = ("-w", "-i", "-c")
_WATCH_TOKENS = ("--watch", "--watchAll")
_MAX_WORKERS_LITERAL_RE = re.compile(r"maxWorkers\s*:\s*([1-9][0-9]{0,3})\s*[,}\n]")
_MAX_WORKERS_WORD_RE = re.compile(r"\bmaxWorkers\b")
_PROJECTS_RE = re.compile(r"\bprojects\b")
_PRESET_RE = re.compile(r"\bpreset\b")
_REQUIRE_RE = re.compile(r"\brequire\s*\(\s*['\"`]([^'\"`]+)['\"`]")
_IMPORT_FROM_RE = re.compile(r"\bfrom\s*['\"`]([^'\"`]+)['\"`]")
_IMPORT_CALL_RE = re.compile(r"\bimport\s*\(\s*['\"`]([^'\"`]+)['\"`]")
_IMPORT_BINDING_RE = re.compile(
    r"^\s*import\s+([^'\"`;]+?)\s+from\s*['\"`]([^'\"`]+)['\"`]", re.MULTILINE)
_ESCAPE_RE = re.compile(r"([\\\^$.*+?()\[\]{}|])")


@dataclass(frozen=True, slots=True)
class JestBound:
    """ptest may bound this Jest run; ``limit`` is the project's own ceiling."""

    limit: int | None


_UNSET = object()
DECISION: contextvars.ContextVar = contextvars.ContextVar(
    "ptest_jest_decision", default=_UNSET)


@dataclass(frozen=True, slots=True)
class GeneratedControls:
    """ptest-generated jest controls of one ``execute()`` (optimize).

    ``session_dir`` is the absolute session directory; it is required when
    any path below is set. ``reporter_path``/``report_path`` ride in as
    ``--reporter`` tokens plus ``PTEST_JEST_REPORT``; ``coverage_dir`` rides
    in as the measuring-run coverage tokens on a full plan. None of this
    enters ``args``/``full_args``, the compatibility record or any stored
    config.
    """

    session_dir: str | None = None
    hide_archive: bool = False
    reporter_path: str | None = None
    report_path: str | None = None
    coverage_dir: str | None = None


GENERATED: contextvars.ContextVar[GeneratedControls | None] = contextvars.ContextVar(
    "ptest_jest_generated_controls", default=None)


@dataclass(frozen=True, slots=True)
class ConfigSource:
    """One root Jest config source ptest read statically."""

    name: str     # "jest.config.<ext>" or "package.json"
    text: str     # JS/TS: comment-stripped; jest.config.json: raw; package.json: dumped "jest" value


def _problem(code: str, message: str) -> C.Problem:
    return C.Problem(code=code, message=message, phase="execution")


def installed_major(root: Path) -> int | None:
    """Major version of the project-local Jest, or None when unknown."""
    return _node.major_of(_node.package_version(root, "jest"))


def config_sources(root: Path) -> tuple[ConfigSource, ...]:
    """Every root Jest config source. Raises ``node_project.Unknown`` when a
    source exists but cannot be read."""
    import json as _json

    sources: list[ConfigSource] = []
    for name in JEST_CONFIGS:
        try:
            text = _node._read_config(root, name)
        except _node.Unknown:
            raise
        if text is None:
            continue
        if name.endswith(".json"):
            sources.append(ConfigSource(name=name, text=text))
        else:
            sources.append(ConfigSource(name=name, text=_node._strip_comments(text)))
    try:
        package_text = _node._read_config(root, "package.json")
    except _node.Unknown:
        raise
    if package_text is not None:
        try:
            parsed = _json.loads(package_text)
        except ValueError as exc:
            raise _node.Unknown("package.json") from exc
        if not isinstance(parsed, dict):
            raise _node.Unknown("package.json")
        if "jest" in parsed:
            sources.append(ConfigSource(
                name="package.json",
                text=_json.dumps(parsed["jest"], sort_keys=True)))
    return tuple(sources)


def config_ignores_archive(root: Path) -> bool:
    """True when exactly one config source visibly ignores ``tests_archive/``."""
    try:
        sources = config_sources(root)
    except _node.Unknown:
        return False
    if len(sources) != 1:
        return False
    text = sources[0].text
    return "testPathIgnorePatterns" in text and "tests_archive" in text


def option_problem(tokens: tuple[str, ...], *, coverage: bool = False) -> str | None:
    """The formatted ``ARGS_PROBLEM`` for the first bad token, else None."""
    from ptest import render as _render

    for token in tokens:
        head = token.partition("=")[0]
        bad = False
        if not token.startswith("-") or token == "--":
            bad = True
        elif head in _WATCH_TOKENS:
            bad = True
        elif coverage and not (token.startswith("--coverage")
                               or token.startswith("--collectCoverage")):
            bad = True
        if bad:
            return ARGS_PROBLEM.format(token=_render.terminal_text(token)[:120])
    return None


def escape_pattern(text: str) -> str:
    """Escape every Jest regex metacharacter with a backslash."""
    return _ESCAPE_RE.sub(r"\\\1", text)


def archive_pattern(root_real: str) -> str:
    """The look-ahead pattern matching every path except the archive."""
    return "^(?!(?:" + escape_pattern(root_real) + "/|(?:\\.\\./)*)tests_archive/)"


def split_scope(root_real: Path, scope_argv: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split caller scope into ``(literal tokens, tail)`` (section 2, without
    the archive rule)."""
    tokens = tuple(scope_argv)
    boundary = len(tokens)
    for index, token in enumerate(tokens):
        if token.startswith("-"):
            boundary = index
            break
    path_tokens = tokens[:boundary]
    literal = tokens[boundary:]
    for token in literal:
        head = token.partition("=")[0]
        if token == "--" or head in _WATCH_TOKENS:
            raise _problem("native-config-invalid", f"jest scope cannot hold {token}")
    no_translation = any(
        token.partition("=")[0] in NO_TRANSLATION_FLAGS for token in literal)
    normalized = [_normalize_scope_token(token) for token in path_tokens]
    if no_translation:
        for token in normalized:
            _check_scope_token(token)
        return literal, (() if not normalized else ("--", *normalized))
    if any(token == "." or token == "" for token in normalized):
        return literal, ()
    patterns: list[str] = []
    root_text = str(root_real)
    for token in normalized:
        _check_scope_token(token)
        try:
            is_dir = stat.S_ISDIR(os.lstat(root_real / token).st_mode)
        except OSError:
            is_dir = False
        if is_dir:
            patterns.append("^" + escape_pattern(root_text) + "/" + escape_pattern(token) + "/")
        else:
            patterns.append("^" + escape_pattern(root_text) + "/" + escape_pattern(token) + "$")
    return literal, (() if not patterns else ("--", *patterns))


def _normalize_scope_token(token: str) -> str:
    while token.startswith("./"):
        token = token[2:]
    return token.rstrip("/")


def _check_scope_token(token: str) -> None:
    from ptest import monorepo as _monorepo

    try:
        _monorepo._safe_segments(token)
    except C.Problem:
        raise _problem("native-config-invalid",
                       "jest scope is not a safe relative path") from None


def _checked_path(value: object, *, what: str) -> str | None:
    """The validated absolute generated path, or None when unset."""
    if value is None:
        return None
    if (not isinstance(value, str) or not value or "\x00" in value
            or "\n" in value or "\r" in value):
        raise _problem("native-config-invalid",
                       f"generated jest {what} path is invalid")
    try:
        parsed = Path(value)
    except ValueError as exc:
        raise _problem("native-config-invalid",
                       f"generated jest {what} path is invalid") from exc
    if (not parsed.is_absolute() or value != str(parsed)
            or ".." in parsed.parts):
        raise _problem("native-config-invalid",
                       f"generated jest {what} path is invalid")
    return value


def _generated(config: C.Config) -> GeneratedControls | None:
    """The validated generated controls, or None when none are set."""
    controls = GENERATED.get()
    if controls is None:
        return None
    if not isinstance(controls, GeneratedControls):
        raise _problem("native-config-invalid", "generated jest controls are malformed")
    session = _checked_path(controls.session_dir, what="session directory")
    reporter = _checked_path(controls.reporter_path, what="reporter")
    report = _checked_path(controls.report_path, what="report")
    coverage = _checked_path(controls.coverage_dir, what="coverage directory")
    paths = [path for path in (reporter, report, coverage) if path is not None]
    if paths and session is None:
        raise _problem("native-config-invalid",
                       "generated jest controls need a session directory")
    for path in paths:
        if (str(Path(path).parent) != session
                or Path(path).name in {"", ".", ".."}):
            raise _problem("native-config-invalid",
                           "generated jest controls path is outside the session")
    if coverage is not None and coverage == session:
        raise _problem("native-config-invalid",
                       "generated jest coverage directory is invalid")
    if (reporter is None) != (report is None):
        raise _problem("native-config-invalid",
                       "generated jest reporter controls are incomplete")
    if coverage is not None and report is None:
        raise _problem("native-config-invalid",
                       "generated jest coverage controls need a report")
    if not isinstance(controls.hide_archive, bool):
        raise _problem("native-config-invalid",
                       "generated jest controls are malformed")
    return controls


def generated_tokens(config: C.Config, plan_execution: str) -> tuple[str, ...]:
    """ptest-generated jest argv tokens: the reporter pair, then (on a full
    plan that measures session coverage) the four coverage tokens."""
    controls = _generated(config)
    if controls is None:
        return ()
    tokens: list[str] = []
    if controls.reporter_path is not None:
        tokens += ["--reporters=default", "--reporters=" + controls.reporter_path]
    if controls.coverage_dir is not None and plan_execution == "full":
        tokens += (
            "--coverage",
            "--coverageReporters=json",
            "--coverageDirectory=" + controls.coverage_dir,
            "--coverageThreshold={}",
        )
    return tuple(tokens)


def generated_env(config: C.Config) -> tuple[tuple[str, str], ...]:
    """The worker env carrying the per-run JSON report path, or empty."""
    controls = _generated(config)
    if controls is None or controls.report_path is None:
        return ()
    return ((REPORT_ENV, controls.report_path),)


def measures_session_coverage(config: C.Config, plan_execution: str) -> bool:
    """True when this run's generated argv turns jest coverage on."""
    try:
        controls = _generated(config)
    except Exception:
        return False
    return (controls is not None and controls.coverage_dir is not None
            and plan_execution == "full")


def requested_coverage(config: C.Config) -> tuple[str, ...]:
    """The configured coverage args when this run asked for coverage."""
    if config.runner.kind is C.RunnerKind.JEST and config.runner.coverage_requested:
        return tuple(config.runner.coverage_args)
    return ()


def measures_coverage(config: C.Config, plan_execution: str) -> bool:
    """True when ptest-owned argv turns coverage on for this run."""
    owned = list(config.runner.args)
    if plan_execution == "full":
        owned += list(config.runner.full_args)
    owned += list(requested_coverage(config))
    owned += list(config.runner.scope_argv)
    for token in owned:
        head, eq, value = token.partition("=")
        if head in ("--coverage", "--collectCoverage"):
            if not eq or value != "false":
                return True
    return False


def _owns_workers(tokens: tuple[str, ...]) -> bool:
    for token in tokens:
        for control in _LONG_BOUND_CONTROLS:
            if token == control or token.startswith(control + "="):
                return True
        for short in _SHORT_BOUND_CONTROLS:
            if token == short or (token.startswith(short) and len(token) > len(short)
                                 and not token.startswith("--")):
                return True
    return False


def _changed_flag(tokens: tuple[str, ...]) -> str | None:
    for token in tokens:
        if token == "-o":
            return token
        head = token.partition("=")[0]
        if head in ("--changedSince", "--onlyChanged", "--lastCommit"):
            return head
    return None


def _has_no_translation_flag(tokens: tuple[str, ...]) -> bool:
    return any(token.partition("=")[0] in NO_TRANSLATION_FLAGS for token in tokens)


def _bound_limit_from_js(code: str) -> int | None:
    if _PROJECTS_RE.search(code):
        raise _node.Unknown("projects")
    if _PRESET_RE.search(code):
        raise _node.Unknown("preset")
    sources = (_REQUIRE_RE.findall(code) + _IMPORT_FROM_RE.findall(code)
               + _IMPORT_CALL_RE.findall(code))
    for source in sources:
        if source.startswith((".", "/")):
            raise _node.Unknown(source)
        lowered = source.lower()
        if "jest" in lowered or "config" in lowered:
            raise _node.Unknown(source)
    for names, _source in _IMPORT_BINDING_RE.findall(code):
        for name in re.findall(r"[A-Za-z_$][\w$]*", names.replace(" as ", " ")):
            if name in ("type", "default"):
                continue
            if re.search(r"\.\.\.\s*" + re.escape(name) + r"\b", code):
                raise _node.Unknown(name)
    literals = _MAX_WORKERS_LITERAL_RE.findall(code)
    if len(_MAX_WORKERS_WORD_RE.findall(code)) != len(literals):
        raise _node.Unknown("maxWorkers form")
    return min(int(value) for value in literals) if literals else None


def _bound_limit_from_json(text: str) -> int | None:
    import json as _json

    try:
        parsed = _json.loads(text)
    except ValueError as exc:
        raise _node.Unknown("config") from exc
    if not isinstance(parsed, dict):
        raise _node.Unknown("config")
    if "projects" in parsed:
        raise _node.Unknown("projects")
    if "preset" in parsed:
        raise _node.Unknown("preset")
    if "maxWorkers" not in parsed:
        return None
    value = parsed["maxWorkers"]
    if isinstance(value, bool) or not isinstance(value, int):
        raise _node.Unknown("maxWorkers form")
    if not 1 <= value <= 9999:
        raise _node.Unknown("maxWorkers form")
    return value


def bound(config: C.Config) -> JestBound | None:
    """How ptest may bound this Jest run, or None to stay exclusive."""
    if not isinstance(config, C.Config) or config.runner.kind is not C.RunnerKind.JEST:
        return None
    if _owns_workers(tuple(config.runner.args) + tuple(config.runner.full_args)
                     + tuple(config.runner.scope_argv)):
        return None
    try:
        root = _node._project_root(config, runner="Jest")
    except C.Problem:
        return None
    try:
        if _node._read_config(root, "package.json") is None:
            return None
    except _node.Unknown:
        return None
    major = installed_major(root)
    if major is None or major < MIN_MAJOR:
        return None
    try:
        sources = config_sources(root)
    except (_node.Unknown, RecursionError):
        return None
    if len(sources) > 1:
        return None
    if not sources:
        return JestBound(limit=None)
    source = sources[0]
    try:
        if source.name == "package.json" or source.name.endswith(".json"):
            limit = _bound_limit_from_json(source.text)
        else:
            limit = _bound_limit_from_js(source.text)
    except (_node.Unknown, RecursionError):
        return None
    return JestBound(limit=limit)


def requires_exclusive(config: C.Config) -> bool:
    """Exclusive admission unless ptest can bound this Jest run."""
    return bound(config) is None


def prepare(config: C.Config, plan: C.Plan, grant: C.Grant,
            attempt: C.AttemptIdentity) -> C.PreparedRun:
    """Prepare the literal Jest command for one admitted run."""
    if not isinstance(config, C.Config) or config.runner.kind is not C.RunnerKind.JEST:
        raise _problem("native-config-invalid", "Jest adapter requires runner.kind=jest")
    if not isinstance(plan, C.Plan) or not isinstance(grant, C.Grant) or not isinstance(attempt, C.AttemptIdentity):
        raise TypeError("prepare requires Config, Plan, Grant and AttemptIdentity")
    if plan.execution == "selected":
        raise _problem("unsupported-capability",
                       "literal Jest profiles do not support selected execution")
    if plan.execution not in ("full", "scoped"):
        raise _problem("native-config-invalid", "Jest plan is not executable")
    if plan.files:
        # Scope arrives through the effective runner scope_argv, as for
        # command profiles. Plan.files is a public selection field, not an
        # argv side channel.
        raise _problem(
            "unsupported-capability",
            "literal Jest profiles do not accept public plan files",
        )
    _node._require_node_launcher(config.runner.launcher, runner="Jest")
    root = _node._project_root(config, runner="Jest")
    if config.setup is None and not (root / JEST_ENTRY).exists():
        # Launching node here only prints a MODULE_NOT_FOUND stack trace that
        # reads like a test failure; say what is missing instead.
        from ptest.config import node_install_argv
        install = " ".join(node_install_argv(root) or ("npm", "install"))
        raise _problem(
            "native-config-invalid",
            f"jest is not installed ({JEST_ENTRY} is missing): run {install}, "
            "or declare it as [setup] in .ptest.toml")
    if (root / JEST_ENTRY).exists():
        from ptest import render as _render

        version = _node.package_version(root, "jest")
        major = _node.major_of(version)
        if major is None or major < MIN_MAJOR:
            found = _render.terminal_text(version)[:40] if isinstance(version, str) else "unknown"
            raise _problem(
                "native-config-invalid",
                f"jest 29 or later is needed (found {found})")
    cwd = Path(root).resolve()
    literal, tail = split_scope(cwd, tuple(config.runner.scope_argv))
    owned = list(config.runner.args)
    if plan.execution == "full":
        owned += list(config.runner.full_args)
    coverage = list(requested_coverage(config))
    if measures_session_coverage(config, plan.execution):
        coverage = []
    check_tokens = tuple(owned) + tuple(coverage) + tuple(literal)
    controls = _generated(config)
    hide = controls is not None and controls.hide_archive
    if hide:
        flag = _changed_flag(check_tokens)
        if flag is not None and not config_ignores_archive(cwd):
            raise _problem(
                "native-config-invalid",
                f"jest cannot hide tests_archive/ from {flag}; "
                "add it to testPathIgnorePatterns in the jest config")
        if not tail and flag is None and not _has_no_translation_flag(check_tokens):
            tail = ("--", archive_pattern(str(cwd)))
    decided = DECISION.get()
    bounded = bound(config) if decided is _UNSET else decided
    generated = generated_tokens(config, plan.execution)
    workers = grant.slots
    worker_tokens: tuple[str, ...] = ()
    if bounded is not None:
        if bounded.limit is not None:
            workers = min(workers, bounded.limit)
        worker_tokens = (f"--maxWorkers={workers}",)
    argv = (tuple(config.runner.launcher) + (JEST_ENTRY,) + worker_tokens
            + generated + tuple(owned) + tuple(coverage) + tuple(literal) + tuple(tail))
    env = generated_env(config)
    try:
        summary = C.summarize_command(
            C.RunnerKind.JEST, plan.mode, argv,
            generated_options=worker_tokens,
            workers=grant.slots,
            provenance=(("jest-exclusive-command",) if bounded is None
                        else ("jest-capped-command",)),
        )
    except (TypeError, ValueError) as exc:
        raise _problem(
            "native-config-invalid",
            "literal Jest argv violates the configured bounds",
        ) from exc
    return C.PreparedRun(
        argv=argv, cwd=cwd, env_updates=env,
        capability=C.Capability(
            execution=(C.ExecutionTier.EXCLUSIVE_COMMAND if bounded is None
                       else C.ExecutionTier.BOUNDED_NATIVE),
            selection=False,
            lifecycle="cooperative-process-group",
            limitations=(C.Reason(
                code="unsupported-capability",
                message=JEST_EXCLUSIVE_NOTE if bounded is None else JEST_CAPPED_NOTE,
            ),),
        ),
        summary=summary,
    )
