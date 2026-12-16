"""Bounded, local-only preparation for the native pytest bridge."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import contextvars
import hashlib
import json
import re

from ptest import contracts as C
from ptest.runtime.pytest_bridge import cluster_narrow_name, short_redirect_cluster


_REMOTE_OPTIONS = {"--tx", "--px", "--rsyncdir"}
_PARALLEL_OPTIONS = {
    "-n", "--numprocesses", "--maxprocesses", "--dist",
    "--max-worker-restart", "-f", "--looponfail", "-d", "--distload",
}
_NARROWING_OPTIONS = {
    "--deselect", "--lf", "--last-failed", "--ff", "--failed-first",
    "--sw", "--stepwise", "--sw-skip", "--stepwise-skip", "--testmon",
    "--ignore", "--ignore-glob", "--collect-only", "--co", "--maxfail",
    "--setup-only", "--setup-plan", "--fixtures", "--funcargs",
    "--fixtures-per-test", "--markers", "--cache-show",
    "-h", "--help", "-V", "--version",
}
_FULL_REDIRECT_OPTIONS = {
    "-c", "--config-file", "--rootdir", "--confcutdir", "--noconftest",
    "--pyargs", "-o", "--override-ini", "--basetemp",
}

# Coverage on request: the closed set of pytest-cov options ``[runner]
# coverage_args`` may hold. Value-taking options need one following value;
# ``--cov`` takes an optional one. Nothing else (no narrowing, plugin,
# parallel or redirect control, no ``--no-cov``) can ride in on this key.
_COVERAGE_VALUE_OPTIONS = frozenset({
    "--cov-report", "--cov-config", "--cov-fail-under", "--cov-context"})
_COVERAGE_FLAG_OPTIONS = frozenset({"--cov-branch"})


def coverage_tokens_valid(tokens: tuple[str, ...]) -> bool:
    """True when ``tokens`` are only allowlisted pytest-cov options.

    At least one ``--cov``/``--cov=`` is required: without it pytest-cov
    measures nothing and the request would be an empty promise.
    """
    measured = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if not isinstance(token, str) or not token:
            return False
        option, eq, value = token.partition("=")
        if option == "--cov":
            measured = True
            if eq:
                if not value or value.startswith(("-", "@")):
                    return False
            elif (index + 1 < len(tokens) and tokens[index + 1]
                    and not tokens[index + 1].startswith("-")):
                if tokens[index + 1].startswith("@") or "::" in tokens[index + 1]:
                    return False
                index += 1
        elif option in _COVERAGE_VALUE_OPTIONS:
            if eq:
                if not value or value.startswith(("-", "@")):
                    return False
            else:
                if (index + 1 >= len(tokens) or not tokens[index + 1]
                        or tokens[index + 1].startswith(("-", "@"))):
                    return False
                index += 1
        elif option in _COVERAGE_FLAG_OPTIONS and not eq:
            pass
        else:
            return False
        index += 1
    return measured


# This is the closed, in-product admission catalog.  It deliberately names a
# configuration class rather than trusting a repository-provided profile name:
# a pytest tuple is admissible only when the declared command carries the
# coverage/reporter policy that the advanced bridge will verify after launch.
# The catalog does not discover pytest or certify an installed environment.
_QUALIFIED_PROFILE = "pytest-advanced-v1"


def _qualified_profile_catalog(config: C.Config) -> dict[str, str] | None:
    """Return the static catalog declaration for an advanced pytest tuple."""
    if not isinstance(config, C.Config) or config.runner.kind is not C.RunnerKind.PYTEST:
        return None
    try:
        require_python_launcher(config.runner.launcher)
        controls = tuple(config.runner.args) + tuple(config.runner.full_args)
        reject_unowned_controls(controls, full=False)
    except C.Problem:
        return None
    # The advanced tier is still chosen by declaring coverage, now in args,
    # full_args or coverage_args, so every existing project keeps its tier
    # (doctor --fix copies tokens verbatim). Declaring no longer measures:
    # whether one run measures coverage, and whether its evidence must be
    # complete, follows that run's ptest-owned argv (``measures_coverage``).
    declared = controls + tuple(config.runner.coverage_args)
    has_coverage = any(token == "--cov" or token.startswith("--cov=")
                       for token in declared)
    has_reporter = any(token == "--cov-report" or token.startswith("--cov-report=")
                       for token in declared)
    # ``[runner] reuse = true`` is the other way in, for a project that
    # declares no coverage (spec 2026-10-12, R2).
    if not ((has_coverage and has_reporter) or config.runner.reuse):
        return None
    return {"source": "catalog", "runner": C.RunnerKind.PYTEST.value,
            "profile": _QUALIFIED_PROFILE, "coverage_policy": "on-request",
            "reporter_policy": "terminal"}


def qualified_profile(config: C.Config) -> dict[str, str] | None:
    """Expose the closed catalog lookup to the adapter registry."""
    return _qualified_profile_catalog(config)


ARCHIVE_IGNORE_ENV = "PTEST_PYTEST_ARCHIVE_IGNORE"


@dataclass(frozen=True, slots=True)
class GeneratedControls:
    """ptest-generated pytest controls of one ``execute()`` (optimize, 0.10.0).

    ``coverage_json`` is the absolute path of the raw pytest-cov json report;
    it becomes a token only on a full plan that measures coverage.
    ``ignore_dir`` is the absolute ``tests_archive`` directory, a direct child
    of the resolved project root; it becomes ``--ignore=<ignore_dir>`` on
    every plan. Neither enters ``coverage_args``, ``coverage_proof`` or the
    compatibility record.
    """

    coverage_json: str | None = None
    ignore_dir: str | None = None


GENERATED: contextvars.ContextVar[GeneratedControls | None] = contextvars.ContextVar(
    "ptest_pytest_generated_controls", default=None)


def _generated(config: C.Config) -> GeneratedControls | None:
    """The validated generated controls, or None when none are set."""
    controls = GENERATED.get()
    if controls is None:
        return None
    if not isinstance(controls, GeneratedControls):
        raise _problem("native-config-invalid", "generated pytest controls are malformed")
    report = controls.coverage_json
    if report is not None and (
            not isinstance(report, str) or not report or not report.startswith("/")
            or "\x00" in report or "\n" in report or "\r" in report
            or "::" in report or Path(report).name in {"", ".", ".."}):
        raise _problem("native-config-invalid", "generated coverage report path is invalid")
    ignore = controls.ignore_dir
    if ignore is not None:
        root = str(_project_root(config).resolve())
        if (not isinstance(ignore, str) or "\x00" in ignore
                or not ignore.startswith("/")
                or ignore != str(Path(ignore))
                or Path(ignore).name in {"", ".", ".."}
                or str(Path(ignore).parent) != root):
            raise _problem("native-config-invalid", "generated archive ignore path is invalid")
    return controls


def declared_json_report(config: C.Config, plan_execution: str) -> str | None:
    """Path a json coverage report is declared with in ptest-owned argv.

    Looks at ``args``, the requested ``coverage_args`` and, on a full plan,
    ``full_args``. ``--cov-report=json`` / ``--cov-report json`` mean
    ``coverage.json``; ``json:PATH`` names PATH; otherwise None.
    """
    tokens = tuple(config.runner.args) + requested_coverage(config)
    if plan_execution == "full":
        tokens += tuple(config.runner.full_args)
    for index, token in enumerate(tokens):
        option, eq, value = token.partition("=")
        if option != "--cov-report":
            continue
        if not eq:
            value = tokens[index + 1] if index + 1 < len(tokens) else ""
        kind, colon, path = value.partition(":")
        if kind == "json":
            return path if colon and path else "coverage.json"
    return None


def coverage_json_token(config: C.Config, plan_execution: str) -> tuple[str, ...]:
    """``--cov-report=json:<path>`` for a measured full run with a generated path."""
    controls = _generated(config)
    if (controls is None or controls.coverage_json is None
            or plan_execution != "full"
            or not measures_coverage(config, "full")
            or declared_json_report(config, "full") is not None):
        return ()
    return ("--cov-report=json:" + controls.coverage_json,)


def ignore_token(config: C.Config) -> tuple[str, ...]:
    """``--ignore=<tests_archive>`` when the generated controls carry one."""
    controls = _generated(config)
    if controls is None or controls.ignore_dir is None:
        return ()
    return ("--ignore=" + controls.ignore_dir,)


def _generated_labels(config: C.Config, plan_execution: str) -> tuple[str, ...]:
    labels: tuple[str, ...] = ()
    if coverage_json_token(config, plan_execution):
        labels += ("coverage.report=json",)
    if ignore_token(config):
        labels += ("collection.ignore=tests_archive",)
    return labels


def _owned_env(config: C.Config) -> tuple[tuple[str, str], ...]:
    controls = _generated(config)
    if controls is None or controls.ignore_dir is None:
        return ()
    return ((ARCHIVE_IGNORE_ENV, controls.ignore_dir),)


def _problem(code: str, message: str) -> C.Problem:
    return C.Problem(code=code, message=message, phase="execution")


def _unsupported(message: str) -> C.CompoundSupport:
    return C.CompoundSupport(
        selection=False, parallel_identity=False, profile=None,
        limitations=(C.Reason(code="unsupported-capability", message=message),),
    )


def compound_support(config: C.Config, *, qualified_profile: dict[str, str] | None = None) -> C.CompoundSupport:
    """Return static compound capability without certifying native evidence.

    Native imports, version discovery, collection, coverage and worker probes
    are deliberately absent here.  A profile can only be promoted by a
    caller after consuming a complete authenticated advanced report.
    """
    if not isinstance(config, C.Config) or config.runner.kind is not C.RunnerKind.PYTEST:
        return _unsupported("pytest compound support requires a pytest configuration")
    try:
        require_python_launcher(config.runner.launcher)
        reject_unowned_controls(config.runner.args + config.runner.full_args, full=False)
    except C.Problem:
        return _unsupported("pytest native controls are not owned by the compound profile")
    if qualified_profile is None:
        qualified_profile = _qualified_profile_catalog(config)
    if (not isinstance(qualified_profile, dict)
            or qualified_profile.get("runner") != C.RunnerKind.PYTEST.value
            or qualified_profile.get("profile") != _QUALIFIED_PROFILE
            or (qualified_profile.get("source") == "catalog" and
                (qualified_profile.get("coverage_policy") != "on-request"
                 or qualified_profile.get("reporter_policy") != "terminal"))
            or (qualified_profile.get("source") != "catalog" and
                (not re.fullmatch(r"[0-9a-f]{64}", qualified_profile.get("runtime_identity", ""))
                 or not re.fullmatch(r"[0-9a-f]{64}", qualified_profile.get("inventory_digest", ""))
                 or not re.fullmatch(r"[0-9a-f]{64}", qualified_profile.get("evidence_digest", ""))))):
        return _unsupported(
            "pytest advanced selection and worker identity require consumed native qualification")
    # Parallel identity comes only from consumed evidence: a stored profile
    # earned by a parallel coverage run carries it, while a static catalog
    # declaration or a serial run never does.
    parallel_identity = (
        qualified_profile.get("source") != "catalog"
        and qualified_profile.get("parallel_identity") is True)
    return C.CompoundSupport(
        selection=True, parallel_identity=parallel_identity, profile="pytest-advanced-v1",
        limitations=(),
    )


def _node_id_token(argv: tuple[str, ...], index: int) -> bool:
    """Only positional ``::`` tokens are native node selectors."""
    token = argv[index]
    if "::" not in token or token.startswith("-"):
        return False
    return index == 0 or argv[index - 1] not in {"-W", "--pythonwarnings"}


def reject_unowned_controls(argv: tuple[str, ...], *, full: bool = False) -> None:
    """Reject controls that would bypass the admission grant before import."""
    index = 0
    while index < len(argv):
        token = argv[index]
        # Generated serial spellings neutralize xdist without removing it
        # (blocking xdist breaks conftests that implement xdist hooks).
        # These four spellings are the only accepted parallel-family controls.
        if token in ("-n", "--numprocesses") \
                and index + 1 < len(argv) and argv[index + 1] == "0":
            index += 2
            continue
        if token in ("-n0", "--numprocesses=0"):
            index += 1
            continue
        option = token.split("=", 1)[0]
        if option in _REMOTE_OPTIONS or option in _PARALLEL_OPTIONS:
            raise _problem("native-config-invalid",
                           "pytest remote or parallel control is not ptest-owned")
        # pytest 9 expands @files; do not read a second source of hidden controls.
        # Flag-only short options can precede a value-taking -n/-k/-m in a cluster.
        short = re.match(r"^-[qvxslhVfd]*([nkm])", token)
        if token.startswith("@") or (short and short[1] == "n"):
            raise _problem("native-config-invalid",
                           "pytest remote or parallel control is not ptest-owned")
        redirect_cluster = short_redirect_cluster(token)
        maxfail_zero = (full and option == "--maxfail" and (
            token.partition("=")[2] == "0"
            or ("=" not in token and index + 1 < len(argv) and argv[index + 1] == "0")
        ))
        if full and (option in _NARROWING_OPTIONS or option in _FULL_REDIRECT_OPTIONS
                     or redirect_cluster or _node_id_token(argv, index)
                     or (short and short[1] in {"k", "m"})
                     or cluster_narrow_name(token) is not None) \
                and not maxfail_zero:
            raise _problem("native-config-invalid", "full pytest plans cannot narrow the inventory")
        index += 1


def _validate_full_roots(roots: tuple[str, ...]) -> None:
    """Validate the literal roots before a native parser/project is involved."""
    if not roots or len(set(roots)) != len(roots):
        raise _problem("native-config-invalid", "full pytest roots must be nonempty and unique")
    for root in roots:
        if (not isinstance(root, str) or not root or root == "."
                or root.startswith(("-", "@", "/")) or "\\" in root
                or "::" in root or any(part in {"", ".", ".."} for part in root.split("/"))):
            raise _problem("native-config-invalid", "full pytest roots must be literal project-relative paths")


def _project_root(config: C.Config) -> Path:
    if config.checkout is not None:
        return config.checkout.root
    if config.config_path is not None:
        return config.config_path.parent
    raise _problem("native-config-invalid", "pytest configuration has no project root")


def _serial_suffix(config: C.Config) -> tuple[str, ...]:
    """``("-n", "0")`` when an xdist-active project runs serially.

    ptest generates the serial spelling itself whenever the checked-in
    pytest config activates xdist and the ptest args carry no serial
    spelling of their own.
    """
    # Local import: executability imports this module for admission gates.
    from ptest import executability as _executability
    request = _executability.parallel_request(config)
    ptest_args = tuple(config.runner.args) + tuple(config.runner.full_args)
    if request.active and not _executability._has_serial_spelling(ptest_args):
        return ("-n", "0")
    return ()


def _parallel_suffix(config: C.Config, slots: int) -> tuple[str, ...]:
    """Owned ``-n <granted>`` for a qualified parallel grant.

    A grant above one slot requires the checked-in config and the project
    environment to qualify for the parallel tier; otherwise admission is
    invalid and the bridge (which re-verifies everything) would refuse.
    """
    from ptest import executability as _executability
    request = _executability.parallel_request(config)
    if not request.active or request.reason is not None:
        raise _problem("admission-invalid",
                       "pytest parallel execution requires a qualified xdist request")
    return ("-n", str(slots))


def requested_coverage(config: C.Config) -> tuple[str, ...]:
    """The declared coverage options when this run asked for them, else ()."""
    runner = config.runner
    if runner.kind is not C.RunnerKind.PYTEST or not runner.coverage_requested:
        return ()
    return tuple(runner.coverage_args)


def measures_coverage(config: C.Config, plan_execution: str) -> bool:
    """True when this run's ptest-owned argv turns pytest-cov on.

    Literal ``args`` always count; ``full_args`` only on a full plan;
    ``coverage_args`` only when requested. A project's own addopts are not
    ptest-owned and never make coverage evidence mandatory.
    """
    tokens = tuple(config.runner.args) + requested_coverage(config)
    if plan_execution == "full":
        tokens += tuple(config.runner.full_args)
    return any(token == "--cov" or token.startswith("--cov=") for token in tokens)


def split_coverage_tokens(tokens: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(allowlisted coverage options, everything else) from literal argv.

    Used by ``doctor --fix`` to move coverage out of ``args``/``full_args``
    into ``coverage_args``. Values bind the way pytest's parser binds them
    (``--cov`` takes one optional non-dash value); anything outside the
    allowlist, including ``--no-cov``, stays where it was.
    """
    moved: list[str] = []
    kept: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        option, eq, _value = token.partition("=")
        if option == "--cov":
            moved.append(token)
            if (not eq and index + 1 < len(tokens) and tokens[index + 1]
                    and not tokens[index + 1].startswith(("-", "@"))
                    and "::" not in tokens[index + 1]):
                moved.append(tokens[index + 1])
                index += 1
        elif option in _COVERAGE_VALUE_OPTIONS:
            if eq:
                moved.append(token)
            elif (index + 1 < len(tokens) and tokens[index + 1]
                    and not tokens[index + 1].startswith(("-", "@"))):
                moved.extend((token, tokens[index + 1]))
                index += 1
            else:
                kept.append(token)
        elif option in _COVERAGE_FLAG_OPTIONS and not eq:
            moved.append(token)
        else:
            kept.append(token)
        index += 1
    return tuple(moved), tuple(kept)


def coverage_proof(config: C.Config) -> str | None:
    """Digest of the coverage a full run of ``config`` measures, else None.

    It binds a green full gate to the exact coverage-bearing controls
    (literal args, full_args and requested coverage_args), so a
    ``--full --cov`` request reuses only a green that measured the same
    coverage on the same inputs (spec C9).
    """
    if not isinstance(config, C.Config) or config.runner.kind is not C.RunnerKind.PYTEST:
        return None
    if not measures_coverage(config, "full"):
        return None
    payload = json.dumps([list(config.runner.args), list(config.runner.full_args),
                          list(requested_coverage(config))],
                         separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _coverage_gate_suffix(args: tuple[str, ...]) -> tuple[str, ...]:
    """``("--cov-fail-under=0",)`` for a partial coverage run, else empty.

    A scoped/selected subset can never reach the project's whole-suite
    fail-under gate, so without this every partial ``--cov`` run exits 1
    even when its tests pass. Full runs keep the project's own gate, and
    an explicitly configured ``--cov-fail-under`` is never overridden.
    """
    if not any(token == "--cov" or token.startswith("--cov=")
               for token in args):
        return ()
    for index, token in enumerate(args):
        if token.startswith("--cov-fail-under="):
            return ()
        if token == "--cov-fail-under" and index + 1 < len(args):
            return ()
    return ("--cov-fail-under=0",)


def _bridge_path() -> Path:
    """The guard executes this trusted file with the project interpreter."""
    return Path(__file__).parents[1] / "runtime" / "pytest_bridge.py"


def require_python_launcher(launcher: tuple[str, ...]) -> None:
    """A bridge file is meaningful only when the selected launcher is Python."""
    interpreter = Path(launcher[-1])
    valid_python = interpreter.name in {
        "python", "python3", "python3.11", "python3.12", "python3.13", "python3.14",
    }
    direct = len(launcher) == 1 and (interpreter.is_absolute() or launcher[0] == interpreter.name
                                     or launcher[0] == ".venv/bin/python")
    locked_uv = launcher == ("uv", "run", "--locked", "--no-sync", "python")
    locked_project = (
        len(launcher) == 7
        and launcher[:4] == ("uv", "run", "--locked", "--no-sync")
        and launcher[4] == "--project"
        and Path(launcher[5]).is_absolute()
        and launcher[6] == "python"
    )
    if not valid_python or not (direct or locked_uv or locked_project):
        raise _problem("native-config-invalid",
                       "pytest bridge requires a CPython interpreter launcher")


def inspect_capability(config: C.Config) -> C.Capability:
    """Describe Pytest's static conditional capability without native I/O."""
    if not isinstance(config, C.Config) or config.runner.kind is not C.RunnerKind.PYTEST:
        raise _problem("native-config-invalid", "pytest adapter requires pytest config")
    try:
        require_python_launcher(config.runner.launcher)
    except C.Problem as problem:
        return C.Capability(
            execution=C.ExecutionTier.UNAVAILABLE, selection=False,
            lifecycle="cooperative-process-group",
            limitations=(C.Reason(code=problem.code, message=problem.message),),
        )
    try:
        reject_unowned_controls(config.runner.args + config.runner.full_args
                                 + config.runner.test_roots, full=False)
    except C.Problem:
        return C.Capability(
            execution=C.ExecutionTier.UNAVAILABLE, selection=False,
            lifecycle="cooperative-process-group",
            limitations=(C.Reason(
                code="unsupported-capability",
                message=("pytest basic-serial is unavailable for shared native controls; "
                         "remove parallel, remote or argfile configuration"),
            ),),
        )
    limitations = [C.Reason(
        code="unsupported-capability",
        message=("pytest scoped/full basic-serial is conditional on the provisioned native tuple, "
                 "exact hook policy, comparable bounded Git content and exact checkout-root native "
                 "cache placement; non-Git, nested/custom-cache or over-budget evidence makes full "
                 "incomplete/70; inventory/counts/full gates remain unavailable; "
                 "the parallel tier runs qualified xdist projects with one worker "
                 "per granted slot (-n <granted>), unqualified projects run serially "
                 "with a generated -n 0"),
    ), C.Reason(
        code="unsupported-capability",
        message=("declared setup executes under the guard with its configured network and lifecycle-script "
                 "implications; automatic, shadow and probe remain unavailable; setup/fixtures may skip "
                 "and pytest_collection_finish drops after the final inventory make the run incomplete; "
                 "selection, history, baseline and whole-gate obligations remain unavailable"),
    )]
    if "." in config.runner.test_roots:
        limitations.insert(0, C.Reason(
            code="unsupported-capability",
            message=("pytest full execution is unavailable for a dot test root in this slice; "
                     "the basic-serial capability describes scoped execution only"),
        ))
    try:
        _validate_full_roots(config.runner.test_roots)
        reject_unowned_controls(config.runner.args + config.runner.full_args
                                 + config.runner.test_roots, full=True)
    except C.Problem:
        limitations.insert(0, C.Reason(
            code="unsupported-capability",
            message=("pytest full execution is unavailable for the configured native controls; "
                     "scoped execution remains literal basic-serial"),
        ))
    return C.Capability(
        execution=C.ExecutionTier.BASIC_SERIAL, selection=False,
        lifecycle="cooperative-process-group", limitations=tuple(limitations),
    )


def prepare(config: C.Config, plan: C.Plan, grant: C.Grant,
            attempt: C.AttemptIdentity) -> C.PreparedRun:
    """Create literal pytest argv after the scheduler has granted capacity.

    This deliberately does not import pytest.  The guarded project-interpreter
    bridge is responsible for native configuration parsing and effective-profile
    checks when T11 executes it under the guard.
    """
    if not isinstance(config, C.Config) or config.runner.kind is not C.RunnerKind.PYTEST:
        raise _problem("native-config-invalid", "pytest adapter requires pytest config")
    if not isinstance(plan, C.Plan) or not isinstance(grant, C.Grant) or not isinstance(attempt, C.AttemptIdentity):
        raise TypeError("prepare requires Config, Plan, Grant and AttemptIdentity")
    if grant.run_id != attempt.run_id or grant.slots != attempt.worker_count:
        raise _problem("admission-invalid", "pytest attempt does not match its admission grant")
    if plan.execution == "none":
        raise _problem("native-config-invalid", "pytest bridge cannot execute an empty plan")
    if plan.execution == "selected":
        raise _problem("unsupported-capability", "pytest selection requires qualified native inventory evidence")
    if plan.execution not in {"scoped", "full"}:
        raise _problem("unsupported-capability", "pytest execution mode is unavailable")
    expected_mode = C.Mode.FULL if plan.execution == "full" else C.Mode.SCOPED
    if plan.mode is not expected_mode:
        raise _problem("native-config-invalid", "pytest plan mode does not match execution mode")
    if plan.execution == "full" and plan.files:
        raise _problem("native-config-invalid", "pytest full plans cannot carry scoped files")
    if plan.execution == "full":
        _validate_full_roots(config.runner.test_roots)

    require_python_launcher(config.runner.launcher)
    native = (tuple(config.runner.args) + requested_coverage(config)
              + coverage_json_token(config, plan.execution))
    coverage_gate = (_coverage_gate_suffix(native)
                     if plan.execution == "scoped" else ())
    native += coverage_gate
    literal_controls = native + config.runner.full_args + plan.files
    if plan.execution == "full":
        literal_controls += config.runner.test_roots
    reject_unowned_controls(literal_controls,
                            full=plan.execution == "full")
    native += ignore_token(config)
    if plan.execution == "full":
        native += config.runner.full_args
    else:
        native += plan.files

    if grant.slots >= 2:
        suffix = _parallel_suffix(config, grant.slots)
        generated: tuple[str, ...] = ("pytest-xdist.workers=%d" % grant.slots,)
    elif grant.slots == 1:
        suffix = _serial_suffix(config)
        generated = ()
    else:
        raise _problem("admission-invalid", "pytest admission grant carries no worker slot")
    if coverage_gate:
        generated += ("coverage.fail-under=0",)
    generated += _generated_labels(config, plan.execution)
    if plan.execution == "full":
        native += config.runner.test_roots
    native += suffix
    argv = config.runner.launcher + (str(_bridge_path()),) + native
    execution = C.ExecutionTier.BASIC_SERIAL
    limitations = (() if plan.execution == "scoped" else (C.Reason(
        code="unsupported-capability",
        message="pytest full observes native outcomes only; inventory, source validity and full gates remain unavailable",
    ),))
    return C.PreparedRun(
        argv=argv,
        cwd=_project_root(config),
        env_updates=(
            ("PTEST_BRIDGE_PROTOCOL", str(Path(__file__).parents[1] / "runtime" / "protocol-v1.json")),
            ("PTEST_GRANT_WORKERS", str(grant.slots)),
            ("PTEST_RUN_ID", grant.run_id),
            ("PTEST_EXECUTION", plan.execution),
            ("PTEST_TEST_ROOTS", json.dumps(config.runner.test_roots)),
            ("PTEST_PYTEST_CHECKOUT_ROOT", str(_project_root(config).resolve())),
            ("PTEST_PYTEST_CONFIG_PATH", "" if config.config_path is None
             else str(config.config_path.resolve())),
        ) + _owned_env(config),
        capability=C.Capability(
            execution=execution, selection=False,
            lifecycle="cooperative-process-group",
            limitations=limitations,
        ),
        summary=C.summarize_command(
            C.RunnerKind.PYTEST, plan.mode, argv, workers=grant.slots,
            generated_options=generated, provenance=("pytest-native-bridge",),
        ),
    )


def prepare_advanced(config: C.Config, plan: C.Plan, grant: C.Grant,
                     attempt: C.AttemptIdentity,
                     *, expected_runtime_identity: str | None = None) -> C.PreparedRun:
    """Prepare a native advanced attempt after qualification has been admitted.

    The caller must have a qualified profile from real prior evidence.  This
    function only creates literal argv/env bindings; the bridge revalidates
    every native fact after admission and refuses promotion on drift.
    """
    if not isinstance(config, C.Config) or config.runner.kind is not C.RunnerKind.PYTEST:
        raise _problem("native-config-invalid", "pytest adapter requires pytest config")
    if not isinstance(plan, C.Plan) or not isinstance(grant, C.Grant) or not isinstance(attempt, C.AttemptIdentity):
        raise TypeError("prepare_advanced requires Config, Plan, Grant and AttemptIdentity")
    if grant.run_id != attempt.run_id or grant.slots != attempt.worker_count:
        raise _problem("admission-invalid", "pytest advanced attempt does not match its grant")
    if plan.execution not in {"scoped", "selected", "full"}:
        raise _problem("unsupported-capability", "pytest advanced execution mode is unavailable")
    if plan.execution == "selected" and not plan.files:
        raise _problem("unsupported-capability", "pytest advanced selection requires exact files")
    if plan.execution == "selected" and any(
            not isinstance(path, str) or not path or path.startswith(("-", "@", "/", "\\"))
            or "\x00" in path or "::" in path
            or any(part in {"", ".", ".."} for part in path.replace("\\", "/").split("/"))
            for path in plan.files):
        raise _problem("native-config-invalid", "pytest advanced selection files are unsafe")
    if plan.execution == "selected":
        if len(set(plan.files)) != len(plan.files):
            raise _problem("native-config-invalid", "pytest advanced selection files are duplicated")
    if plan.execution == "full":
        _validate_full_roots(config.runner.test_roots)
    require_python_launcher(config.runner.launcher)
    leading = (tuple(config.runner.args) + requested_coverage(config)
               + coverage_json_token(config, plan.execution))
    coverage_gate = (_coverage_gate_suffix(leading)
                     if plan.execution in {"scoped", "selected"} else ())
    controls = (leading + coverage_gate
                + tuple(config.runner.full_args))
    controls += tuple(config.runner.test_roots if plan.execution == "full" else plan.files)
    reject_unowned_controls(controls, full=plan.execution == "full")
    native = leading + coverage_gate + ignore_token(config)
    generated = ("pytest-xdist.workers=%d" % grant.slots,) if grant.slots > 1 else ()
    if coverage_gate:
        generated += ("coverage.fail-under=0",)
    generated += _generated_labels(config, plan.execution)
    if plan.execution == "selected":
        # The bridge binds selected files to the argv tail, so owned
        # worker controls (parallel "-n N" or the serial suffix) lead the
        # file positionals.
        if grant.slots > 1:
            native += ("-n", str(grant.slots))
        elif grant.slots == 1:
            native += _serial_suffix(config)
    if plan.execution == "full":
        native += tuple(config.runner.full_args) + tuple(config.runner.test_roots)
    else:
        native += tuple(plan.files)
    if grant.slots > 1 and plan.execution != "selected":
        native += ("-n", str(grant.slots))
    elif grant.slots == 1 and plan.execution != "selected":
        native += _serial_suffix(config)
    argv = tuple(config.runner.launcher) + (str(_bridge_path()),) + native
    env = [
        ("PTEST_BRIDGE_PROTOCOL", str(Path(__file__).parents[1] / "runtime" / "protocol-v1.json")),
        ("PTEST_GRANT_WORKERS", str(grant.slots)), ("PTEST_RUN_ID", grant.run_id),
        ("PTEST_GRANT_NONCE", grant.nonce), ("PTEST_EXECUTION", plan.execution),
        ("PTEST_PYTEST_EXECUTION", plan.execution), ("PTEST_PYTEST_PROFILE", "advanced"),
        ("PTEST_PYTEST_ATTEMPT", attempt.attempt_id),
        ("PTEST_WORKER_ID", "w000"), ("PTEST_RESOURCE_PREFIX", attempt.resource_prefix),
        ("PTEST_PYTEST_SELECTED_FILES", json.dumps(plan.files)
         if plan.execution == "selected" else ""),
        ("PTEST_TEST_ROOTS", json.dumps(config.runner.test_roots)),
        ("PTEST_PYTEST_CHECKOUT_ROOT", str(_project_root(config).resolve())),
        ("PTEST_PYTEST_CONFIG_PATH", "" if config.config_path is None else str(config.config_path.resolve())),
        ("PTEST_PYTEST_COMMAND_VARIANTS", json.dumps([
            list(config.runner.launcher) + list(config.runner.args),
            list(config.runner.launcher) + list(config.runner.full_args)
            + list(config.runner.test_roots)])),
        ("PTEST_PYTEST_COVERAGE",
         "1" if measures_coverage(config, plan.execution) else "0"),
    ]
    if expected_runtime_identity is not None:
        if not re.fullmatch(r"[0-9a-f]{64}", expected_runtime_identity):
            raise _problem("native-config-invalid", "expected pytest runtime identity is malformed")
        env.append(("PTEST_EXPECTED_RUNTIME_IDENTITY", expected_runtime_identity))
    env.extend(_owned_env(config))
    return C.PreparedRun(
        argv=argv, cwd=_project_root(config), env_updates=tuple(env),
        capability=C.Capability(
            execution=C.ExecutionTier.ADVANCED, selection=False,
            lifecycle="cooperative-process-group", limitations=()),
        summary=C.summarize_command(
            C.RunnerKind.PYTEST, plan.mode, argv, workers=grant.slots,
            generated_options=generated,
            provenance=("pytest-native-advanced-bridge",)),
    )
