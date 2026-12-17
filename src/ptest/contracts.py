"""Frozen shared records, codecs, defaults and schema descriptors (Task0 owned).

Single source of truth for every public record/enum/default, the eight public
JSON documents, the private guard ControlFrame/LaunchManifest framing and the
dependency-free bridge protocol descriptor. Later tasks consume these types
and the generated ``docs/schemas/v1/*.json`` / ``runtime/protocol-v1.json``;
no parallel hand-maintained schemas exist.

Record construction validates strictly (``TypeError`` for wrong Python types,
``ValueError`` for out-of-domain values). Codec entry points translate those
into :class:`Problem` with stable machine codes.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import struct
from array import array
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Protocol

from .checklist import CATALOG as _CHECKLIST_CATALOG

PTEST_VERSION = "0.12.2"
SCHEMA_VERSION = 1
PROTOCOL_VERSION = 1
GUARD_PROTOCOL_VERSION = 2

PUBLIC_KINDS = (
    "init", "register", "plan", "where",
    "status", "history", "doctor", "run",
    "agent-assessment", "uninstall", "update",
)


class Problem(Exception):
    """Typed failure with a stable machine code and no raw details."""

    def __init__(self, *, code: str, message: str, phase: str,
                 retryable: bool = False) -> None:
        if not isinstance(code, str) or not code:
            raise TypeError("Problem code must be a nonempty string")
        if not isinstance(message, str) or not message:
            raise TypeError("Problem message must be a nonempty string")
        if not isinstance(phase, str) or not phase:
            raise TypeError("Problem phase must be a nonempty string")
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.phase = phase
        self.retryable = bool(retryable)


class RunnerKind(str, Enum):
    PYTEST = "pytest"
    VITEST = "vitest"
    JEST = "jest"
    GO = "go"
    CARGO = "cargo"
    COMMAND = "command"


class ExecutionTier(str, Enum):
    ADVANCED = "advanced"
    BASIC_SERIAL = "basic_serial"
    BOUNDED_NATIVE = "bounded_native"
    EXCLUSIVE_COMMAND = "exclusive_command"
    UNAVAILABLE = "unavailable"


class Outcome(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    SKIPPED = "skipped"
    XFAIL = "xfail"
    XPASS = "xpass"
    UNKNOWN = "unknown"


class Mode(str, Enum):
    AUTOMATIC = "automatic"
    SCOPED = "scoped"
    FULL = "full"
    SHADOW = "shadow"
    PROBE = "probe"


class Status(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INCOMPLETE = "incomplete"
    NO_TESTS_NEEDED = "no-tests-needed"
    NOT_RUN = "not-run"


class LeaseState(str, Enum):
    QUEUED = "QUEUED"
    GRANTED = "GRANTED"
    RUNNING = "RUNNING"
    DRAINING = "DRAINING"
    FINALIZING = "FINALIZING"
    RELEASED = "RELEASED"
    CANCELLED = "CANCELLED"
    CANCELLING = "CANCELLING"
    UNCERTAIN = "UNCERTAIN"


class InitAction(str, Enum):
    CREATED = "created"
    PREVIEW = "preview"
    EXISTING = "existing"


MAX_PROMPT_BYTES = 65536
DEFAULT_QUEUE_TIMEOUT_S = 14400.0
MAX_QUEUE_TIMEOUT_S = 86400.0
DEFAULT_SETUP_TIMEOUT_S = 300.0
DEFAULT_ATTEMPT_TIMEOUT_S = 30.0
DEFAULT_ATTEMPT_DECISION_TIMEOUT_S = 30.0
# R41/R42: the ambient fingerprint runs inside the attempt decision, so the
# decision budget grows by exactly its timeout and no more.
AMBIENT_FINGERPRINT_TIMEOUT_S = 60.0
AMBIENT_FINGERPRINT_STDOUT_MAX_BYTES = 16 * 1024 * 1024
AMBIENT_FINGERPRINT_STDERR_MAX_BYTES = 64 * 1024
AMBIENT_FINGERPRINT_STDERR_LINES = 10
MAX_ATTEMPT_DECISION_TIMEOUT_S = (
    DEFAULT_ATTEMPT_DECISION_TIMEOUT_S + AMBIENT_FINGERPRINT_TIMEOUT_S)
DEFAULT_COMPOUND_TIMEOUT_S = 600.0
MIN_COMPOUND_TIMEOUT_S = 60.0
MAX_DYNAMIC_COMPOUND_TIMEOUT_S = 21600.0
MAX_COMPOUND_TIMEOUT_S = 86400.0
COMPOUND_TIMEOUT_SAFETY_FACTOR = 3.0
COMPOUND_TIMEOUT_PER_TEST_S = 0.50
CANCEL_GRACE_S = 3.0
DEFAULT_STALL_TIMEOUT_S = 120.0
MIN_STALL_TIMEOUT_S = 10.0
MAX_STALL_TIMEOUT_S = 86400.0
STALL_DUMP_WAIT_S = 1.0
STALL_MARKER_SUFFIX = ".done"
STACK_DUMP_INFIX = ".stack-"
STACK_DUMP_HEADER_PREFIX = "ptest stack dump: "
SCHEDULER_POLL_S = 0.25
CONTROL_FRAME_MAX_BYTES = 65536
CONTROL_FRAME_MAX_NESTING = 16
MANIFEST_MAX_BYTES = 4194304
MANIFEST_MAX_NESTING = 32
NATIVE_REPORT_MAX_BYTES = 16777216
NATIVE_REPORT_MAX_TESTS = 100000
TEST_ID_MAX_BYTES = 4096
LINE_MAX_BYTES = 65536
PROTOCOL_MAX_DEPTH = 32
PROTOCOL_MAX_EVENTS = 500000
HISTORY_MAX_BYTES = 134217728
HISTORY_MAX_SUMMARIES = 200
HISTORY_RETAIN_DAYS = 30
SHARED_STATE_MAX_BYTES = 1073741824
MAX_PENDING_JOBS = 256
MAX_TERMINAL_SUMMARIES = 256
INPUT_ENVELOPE_MAX_FILES = 100000
INPUT_FILE_MAX_BYTES = 16777216
INPUT_TOTAL_MAX_BYTES = 536870912
INPUT_MAX_ELAPSED_S = 10.0
STATIC_PLAN_INVENTORY_CAP = 10000

REASON_CODES = frozenset({
    "initialization-required", "unsupported-platform", "unsupported-capability",
    "invalid-config", "unsafe-path",
    "missing-executable", "nested-invocation", "queue-timeout",
    "coordinator-unavailable", "coordinator-corrupt", "protocol-mismatch",
    "capacity-exceeded", "ownership-uncertain",
    "unsupported-detached-descendant", "no-baseline", "incompatible-baseline",
    "unknown-input", "policy-invalid", "policy-changed", "prior-failure",
    "full-gate-obligation", "project-filtered", "changed-during-run", "incomplete-inventory",
    "report-invalid", "state-unavailable", "no-tests-needed",
    "selection-disabled", "selection-not-closed", "scan-limit", "static-evidence-insufficient",
    "probe-isolation-required", "unredacted-command-disclosure",
    "already-exists", "invalid-bound", "execution-timeout",
    "attempt-decision-timeout", "selection-shadow-quarantine",
    "probe-no-conflict-observed", "probe-conflict-observed",
    "parallel-workers",
    "config-uncommitted",
    "post-test-stall",
})

FINDING_CODES = frozenset({
    "db.per-test-initialization", "db.cleanup-ownership", "cache.global-flush",
    "resource.fixed-name", "network.fixed-port", "time.blocking-sleep",
    "network.live-target", "process.detached-child", "fixture.shared-mutation",
    "timing.slow-test", "selection.unknown-input",
    "config.uncommitted",
})

REQUIRED_ACTIONS = frozenset({
    "initialize", "choose-runner", "author-command",
    "review-existing-config",
})

RUN_PHASES = frozenset({
    "admission", "setup", "discovery", "execution", "finalization", "complete",
})

EXIT_ORIGINS = frozenset({"ptest", "setup", "runner", "signal"})

READINESS_AREAS = frozenset({"execution", "parallel", "selection", "timing"})
READINESS_STATES = frozenset({
    "ready-for-declared-capability", "blocked", "unknown",
})

CONTROL_KINDS = frozenset({
    "cancel", "parent-closing", "registered", "phase",
    "runner-facts", "draining", "attempt-ready", "attempt-decision",
})

ATTEMPT_DECISION_STOP_REASONS = frozenset({
    "changed-during-run", "unknown-input", "report-invalid",
    "incomplete-inventory", "unsupported-capability", "execution-timeout",
    "state-unavailable", "no-tests-needed",
})

LOCK_PATTERN = re.compile(r"[a-z][a-z0-9_.:-]{0,63}")
# Lock names under this prefix are ptest's own: a project config may not
# declare them, only ptest puts them on an admission request.
RESERVED_LOCK_PREFIX = "ptest:"
# The resource an `exclusive` lease carries (see scheduler._recovery_view).
EXCLUSIVE_RESOURCE = RESERVED_LOCK_PREFIX + "exclusive"
GROUP_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
ATTEMPT_ID_PATTERN = re.compile(r"a(00[1-9]|010)")
HEX_LOWER = frozenset("0123456789abcdef")


def plural(count: int, singular: str) -> str:
    """``1 test`` / ``2 tests``: every displayed count word agrees in number."""
    if count == 1:
        return f"{count} {singular}"
    if (len(singular) > 1 and singular.endswith("y")
            and singular[-2] not in "aeiou"):
        return f"{count} {singular[:-1]}ies"
    return f"{count} {singular}s"


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_str(name: str, value: object, *, allow_empty: bool = False,
               max_len: int | None = None) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be str, got {type(value).__name__}")
    if not allow_empty and not value:
        raise ValueError(f"{name} must be nonempty")
    if max_len is not None and len(value) > max_len:
        raise ValueError(f"{name} exceeds {max_len} characters")
    return value


def _check_int(name: str, value: object, *, lo: int | None = None,
               hi: int | None = None) -> int:
    if not _is_int(value):
        raise TypeError(f"{name} must be int, got {type(value).__name__}")
    if lo is not None and value < lo:
        raise ValueError(f"{name} {value} below minimum {lo}")
    if hi is not None and value > hi:
        raise ValueError(f"{name} {value} above maximum {hi}")
    return value


def _check_float(name: str, value: object, *, lo: float | None = None,
                 hi: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be numeric, got {type(value).__name__}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    if lo is not None and result < lo:
        raise ValueError(f"{name} {result} below minimum {lo}")
    if hi is not None and result > hi:
        raise ValueError(f"{name} {result} above maximum {hi}")
    return result


def _check_bool(name: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be bool, got {type(value).__name__}")
    return value


def _check_enum(name: str, value: object, cls: type) -> Enum:
    if isinstance(value, cls):
        return value
    if isinstance(value, str):
        try:
            return cls(value)
        except ValueError:
            raise ValueError(f"{name} {value!r} is not a {cls.__name__}") from None
    raise TypeError(f"{name} must be {cls.__name__} or str")


def _check_tuple(name: str, value: object, *, elem=None) -> tuple:
    if not isinstance(value, (tuple, list)):
        raise TypeError(f"{name} must be tuple, got {type(value).__name__}")
    items = tuple(value)
    if elem is not None:
        for item in items:
            elem(item)
    return items


def _check_path(name: str, value: object) -> Path:
    if isinstance(value, Path):
        return value
    if isinstance(value, str) and value:
        return Path(value)
    raise TypeError(f"{name} must be a nonempty path")


_HEX_LOWER_RE = re.compile(r"[0-9a-f]*")


def _check_hex(name: str, value: object, length: int) -> str:
    _check_str(name, value)
    if len(value) != length or _HEX_LOWER_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be {length} lowercase hex characters")
    return value


def _check_reason_code(value: object) -> str:
    _check_str("reason.code", value)
    if value not in REASON_CODES:
        raise ValueError(f"unknown reason code {value!r}")
    return value


def _as_str_tuple(name: str, value: object) -> tuple:
    def _one(item: object) -> None:
        _check_str(f"{name}[]", item)
    return _check_tuple(name, value, elem=_one)


def _check_argv_tokens(name: str, value: object, *, allow_empty: bool) -> tuple:
    tokens = _check_tuple(name, value)
    if not allow_empty and not tokens:
        raise ValueError(f"{name} must be nonempty")
    if len(tokens) > 256:
        raise ValueError(f"{name} exceeds 256 tokens")
    total = 0
    for token in tokens:
        _check_str(f"{name}[]", token, allow_empty=True, max_len=16384)
        if "\x00" in token:
            raise ValueError(f"{name}[] must not contain NUL")
        total += len(token.encode("utf-8"))
    if total > 131072:
        raise ValueError(f"{name} exceeds 128 KiB total")
    return tokens


@dataclass(frozen=True, kw_only=True)
class Reason:
    code: str
    message: str
    paths: tuple = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", _check_reason_code(self.code))
        object.__setattr__(self, "message", _check_str("reason.message", self.message, allow_empty=True))
        object.__setattr__(self, "paths", _as_str_tuple("reason.paths", self.paths))


@dataclass(frozen=True, kw_only=True)
class Capability:
    execution: ExecutionTier
    selection: bool
    lifecycle: str
    limitations: tuple = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "execution", _check_enum("capability.execution", self.execution, ExecutionTier))
        object.__setattr__(self, "selection", _check_bool("capability.selection", self.selection))
        if self.lifecycle != "cooperative-process-group":
            raise ValueError("capability.lifecycle must be cooperative-process-group")
        def _check_limitation(item: object) -> None:
            if not isinstance(item, Reason):
                raise TypeError("capability.limitations entries must be Reason")
        object.__setattr__(self, "limitations",
                           _check_tuple("capability.limitations", self.limitations,
                                        elem=_check_limitation))


@dataclass(frozen=True, kw_only=True)
class CommandSummary:
    kind: RunnerKind
    mode: Mode
    argument_count: int
    generated_options: tuple = ()
    workers: int | None = None
    provenance: tuple = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", _check_enum("command.kind", self.kind, RunnerKind))
        object.__setattr__(self, "mode", _check_enum("command.mode", self.mode, Mode))
        object.__setattr__(self, "argument_count", _check_int("command.argument_count", self.argument_count, lo=0))
        for option in _as_str_tuple("command.generated_options", self.generated_options):
            if not re.fullmatch(r"[A-Za-z0-9_.+=:,-]{1,64}", option):
                raise ValueError(f"generated option {option!r} is not ptest-generated")
        if self.workers is not None:
            _check_int("command.workers", self.workers, lo=1, hi=64)
        object.__setattr__(self, "provenance", _as_str_tuple("command.provenance", self.provenance))


def summarize_command(kind, mode, argv, *, generated_options=(),
                      workers=None, provenance=()) -> CommandSummary:
    """Build a redacted command summary: only the count survives from argv."""
    if not isinstance(argv, (tuple, list)):
        raise TypeError("argv must be a sequence")
    for token in argv:
        if not isinstance(token, str):
            raise TypeError("argv tokens must be str")
    return CommandSummary(
        kind=_check_enum("kind", kind, RunnerKind),
        mode=_check_enum("mode", mode, Mode),
        argument_count=len(argv),
        generated_options=tuple(generated_options),
        workers=workers,
        provenance=tuple(provenance),
    )


@dataclass(frozen=True, kw_only=True)
class Group:
    name: str
    sources: tuple
    tests: tuple

    def __post_init__(self) -> None:
        _check_str("group.name", self.name, max_len=64)
        if not GROUP_NAME_PATTERN.fullmatch(self.name):
            raise ValueError(f"group name {self.name!r} is not safe")
        object.__setattr__(self, "sources", _as_str_tuple("group.sources", self.sources))
        object.__setattr__(self, "tests", _as_str_tuple("group.tests", self.tests))
        if not self.sources or not self.tests:
            raise ValueError("group sources and tests must be nonempty")


@dataclass(frozen=True, kw_only=True)
class RunnerConfig:
    kind: RunnerKind
    launcher: tuple
    args: tuple = ()
    full_args: tuple = ()
    test_roots: tuple = ()
    workers: int = 1
    lifecycle: str = "cooperative-process-group"
    timeout_s: float | None = field(default=None, repr=False)
    full_timeout_s: float | None = field(default=None, repr=False)
    stall_timeout_s: float | None = field(default=None, repr=False)
    # Coverage on request: the declared options reach argv only when one run
    # asks for them (``coverage_requested``, set on ptest's private effective
    # copy). Neither enters the repr, which feeds the compatibility
    # fingerprint, so a run with coverage and one without stay comparable.
    coverage_args: tuple = field(default=(), repr=False)
    coverage_requested: bool = field(default=False, repr=False)
    # ``[runner] reuse``: enter the full mode without declaring coverage. It
    # only admits; what counts as proof is unchanged, so it stays out of the
    # compatibility fingerprint like ``coverage_args``.
    reuse: bool = field(default=False, repr=False)
    # Caller scope of one scoped jest run (J5): set only on ptest's private
    # effective copy by operations; never parsed from .ptest.toml; out of repr
    # (compatibility fingerprint) like coverage_requested.
    scope_argv: tuple = field(default=(), repr=False)

    def __post_init__(self) -> None:
        kind = _check_enum("runner.kind", self.kind, RunnerKind)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "launcher", _check_argv_tokens("runner.launcher", self.launcher, allow_empty=False))
        object.__setattr__(self, "args", _check_argv_tokens("runner.args", self.args, allow_empty=True))
        object.__setattr__(self, "full_args", _check_argv_tokens("runner.full_args", self.full_args, allow_empty=True))
        object.__setattr__(self, "test_roots", _as_str_tuple("runner.test_roots", self.test_roots))
        if kind in (RunnerKind.PYTEST, RunnerKind.VITEST, RunnerKind.JEST, RunnerKind.GO, RunnerKind.CARGO):
            if not self.test_roots:
                raise ValueError("first-class profiles require nonempty test_roots")
        object.__setattr__(self, "workers", _check_int("runner.workers", self.workers, lo=1, hi=64))
        if self.lifecycle != "cooperative-process-group":
            raise ValueError("runner.lifecycle must be cooperative-process-group")
        for field_name in ("timeout_s", "full_timeout_s"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _check_float(
                    f"runner.{field_name}", value, lo=1, hi=MAX_COMPOUND_TIMEOUT_S))
        if self.stall_timeout_s is not None:
            stall = _check_float("runner.stall_timeout_s", self.stall_timeout_s,
                                 lo=0, hi=MAX_STALL_TIMEOUT_S)
            if 0 < stall < MIN_STALL_TIMEOUT_S:
                raise ValueError("runner.stall_timeout_s must be 0 or 10-86400")
            object.__setattr__(self, "stall_timeout_s", stall)
        object.__setattr__(self, "coverage_args", _check_argv_tokens(
            "runner.coverage_args", self.coverage_args, allow_empty=True))
        if self.coverage_args and kind not in (RunnerKind.PYTEST, RunnerKind.JEST):
            raise ValueError("runner.coverage_args is supported for pytest and jest only")
        _check_bool("runner.reuse", self.reuse)
        if self.reuse and kind is not RunnerKind.PYTEST:
            raise ValueError("runner.reuse is supported for pytest only")
        object.__setattr__(self, "coverage_requested", _check_bool(
            "runner.coverage_requested", self.coverage_requested))
        object.__setattr__(self, "scope_argv", _check_argv_tokens(
            "runner.scope_argv", self.scope_argv, allow_empty=True))
        if self.scope_argv and kind is not RunnerKind.JEST:
            raise ValueError("runner.scope_argv is supported for jest only")


@dataclass(frozen=True, kw_only=True)
class SetupConfig:
    argv: tuple
    required_paths: tuple
    network: bool
    lifecycle_scripts: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "argv", _check_argv_tokens("setup.argv", self.argv, allow_empty=False))
        object.__setattr__(self, "required_paths", _as_str_tuple("setup.required_paths", self.required_paths))
        if not self.required_paths:
            raise ValueError("setup.required_paths must be nonempty")
        object.__setattr__(self, "network", _check_bool("setup.network", self.network))
        object.__setattr__(self, "lifecycle_scripts", _check_bool("setup.lifecycle_scripts", self.lifecycle_scripts))


@dataclass(frozen=True, kw_only=True)
class ResourceConfig:
    locks: tuple = ()
    memory_mb_per_worker: int = 0
    probe_isolation: str = "undeclared"

    def __post_init__(self) -> None:
        locks = _as_str_tuple("resources.locks", self.locks)
        if len(locks) > 32:
            raise ValueError("resources.locks exceeds 32 entries")
        if len(set(locks)) != len(locks):
            raise ValueError("resources.locks must be unique")
        for lock in locks:
            if not LOCK_PATTERN.fullmatch(lock):
                raise ValueError(f"lock name {lock!r} is not safe")
            if lock.startswith(RESERVED_LOCK_PREFIX):
                raise ValueError(f"lock name {lock!r} is reserved for ptest")
        object.__setattr__(self, "locks", locks)
        object.__setattr__(self, "memory_mb_per_worker",
                           _check_int("resources.memory_mb_per_worker", self.memory_mb_per_worker, lo=0, hi=1048576))
        if self.probe_isolation not in ("undeclared", "run-worker-namespaced"):
            raise ValueError("resources.probe_isolation must be undeclared or run-worker-namespaced")


@dataclass(frozen=True, kw_only=True)
class SelectionPolicy:
    enabled: bool
    closed_inputs: bool
    input_roots: tuple = ()
    ignored_inputs: tuple = ()
    environment: tuple = ()
    full_triggers: tuple = ()
    always: tuple = ()
    no_tests: tuple = ()
    non_input_outputs: tuple = ()
    full_ratio: float = 0.70
    groups: tuple = ()
    # repr=False keeps repr(SelectionPolicy), and so every policy digest
    # derived from it, byte-identical to 0.4.10 for any value of the key.
    dynamic: bool = field(default=True, repr=False)
    # 0.7.0 keys, repr=False for the same reason: a config that does not use
    # them keeps its policy digest and compatibility fingerprint (R46).
    observers: tuple = field(default=(), repr=False)            # literal project-relative prefixes
    ambient_fingerprint: tuple = field(default=(), repr=False)  # argv tokens; () = not declared

    def __post_init__(self) -> None:
        object.__setattr__(self, "enabled", _check_bool("selection.enabled", self.enabled))
        object.__setattr__(self, "closed_inputs", _check_bool("selection.closed_inputs", self.closed_inputs))
        for field in ("input_roots", "ignored_inputs", "environment", "full_triggers",
                      "always", "no_tests", "non_input_outputs"):
            object.__setattr__(self, field, _as_str_tuple(f"selection.{field}", getattr(self, field)))
        object.__setattr__(self, "full_ratio", _check_float("selection.full_ratio", self.full_ratio, lo=0.1, hi=1.0))
        object.__setattr__(self, "dynamic", _check_bool("selection.dynamic", self.dynamic))
        object.__setattr__(self, "observers",
                           _as_str_tuple("selection.observers", self.observers))
        object.__setattr__(self, "ambient_fingerprint", _check_argv_tokens(
            "selection.ambient_fingerprint", self.ambient_fingerprint,
            allow_empty=True))
        object.__setattr__(self, "groups", _check_tuple("selection.groups", self.groups))
        for group in self.groups:
            if not isinstance(group, Group):
                raise TypeError("selection.groups entries must be Group")


@dataclass(frozen=True, kw_only=True)
class CheckoutIdentity:
    project_id: str
    checkout_id: str
    root: Path

    def __post_init__(self) -> None:
        object.__setattr__(self, "project_id", _check_hex("checkout.project_id", self.project_id, 32))
        object.__setattr__(self, "checkout_id", _check_hex("checkout.checkout_id", self.checkout_id, 32))
        object.__setattr__(self, "root", _check_path("checkout.root", self.root))


@dataclass(frozen=True, kw_only=True)
class Config:
    runner: RunnerConfig
    setup: SetupConfig | None
    resources: ResourceConfig
    selection: SelectionPolicy
    project_id: str
    checkout: CheckoutIdentity | None = None
    config_path: Path | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.runner, RunnerConfig):
            raise TypeError("config.runner must be RunnerConfig")
        if self.setup is not None and not isinstance(self.setup, SetupConfig):
            raise TypeError("config.setup must be SetupConfig or None")
        if not isinstance(self.resources, ResourceConfig):
            raise TypeError("config.resources must be ResourceConfig")
        if not isinstance(self.selection, SelectionPolicy):
            raise TypeError("config.selection must be SelectionPolicy")
        object.__setattr__(self, "project_id", _check_hex("config.project_id", self.project_id, 32))
        if self.checkout is not None and not isinstance(self.checkout, CheckoutIdentity):
            raise TypeError("config.checkout must be CheckoutIdentity or None")
        if self.config_path is not None:
            object.__setattr__(self, "config_path", _check_path("config.config_path", self.config_path))


@dataclass(frozen=True, kw_only=True)
class ConfigSummary:
    project_id: str
    runner_kind: RunnerKind
    workers: int
    commands: tuple = ()
    setup_configured: bool = False
    setup_network: bool = False
    setup_lifecycle_scripts: bool = False
    selection_enabled: bool = False
    closed_inputs: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "project_id", _check_hex("config_summary.project_id", self.project_id, 32))
        object.__setattr__(self, "runner_kind", _check_enum("config_summary.runner_kind", self.runner_kind, RunnerKind))
        object.__setattr__(self, "workers", _check_int("config_summary.workers", self.workers, lo=1, hi=64))
        items = _check_tuple("config_summary.commands", self.commands)
        if len(items) != 2:
            raise ValueError("config_summary.commands must hold exactly scoped then full summaries")
        for item in items:
            if not isinstance(item, CommandSummary):
                raise TypeError("config_summary.commands entries must be CommandSummary")
        scoped, full = items
        if scoped.mode != Mode.SCOPED or full.mode != Mode.FULL:
            raise ValueError("config_summary.commands must be scoped then full")
        if scoped.kind is not self.runner_kind or full.kind is not self.runner_kind:
            raise ValueError("config_summary.commands must match runner_kind")
        object.__setattr__(self, "commands", items)
        for field in ("setup_configured", "setup_network",
                      "setup_lifecycle_scripts", "selection_enabled",
                      "closed_inputs"):
            object.__setattr__(self, field, _check_bool(f"config_summary.{field}", getattr(self, field)))


@dataclass(frozen=True, kw_only=True)
class EffectiveLimits:
    max_slots: int | None = None
    max_jobs: int | None = None
    memory_mb: int | None = None
    repo_workers: int | None = None

    def __post_init__(self) -> None:
        if self.max_slots is not None:
            _check_int("limits.max_slots", self.max_slots, lo=1, hi=64)
        if self.max_jobs is not None:
            _check_int("limits.max_jobs", self.max_jobs, lo=1, hi=64)
        if (self.max_slots is None) != (self.max_jobs is None):
            raise ValueError("limits.max_slots/max_jobs are both known or both null")
        if (self.max_slots is not None and self.max_jobs is not None
                and self.max_jobs > self.max_slots):
            raise ValueError("limits.max_jobs must not exceed max_slots")
        if self.memory_mb is not None:
            _check_int("limits.memory_mb", self.memory_mb, lo=64, hi=1048576)
        if self.repo_workers is not None:
            _check_int("limits.repo_workers", self.repo_workers, lo=1, hi=64)


def summarize_config(config: Config, *, scoped: CommandSummary,
                     full: CommandSummary) -> ConfigSummary:
    """Build the allowlisted public config summary; raw argv/env never cross."""
    if not isinstance(config, Config):
        raise TypeError("summarize_config requires Config")
    setup = config.setup
    return ConfigSummary(
        project_id=config.project_id,
        runner_kind=config.runner.kind,
        workers=config.runner.workers,
        commands=(scoped, full),
        setup_configured=setup is not None,
        setup_network=bool(setup is not None and setup.network),
        setup_lifecycle_scripts=bool(
            setup is not None and setup.lifecycle_scripts),
        selection_enabled=config.selection.enabled,
        closed_inputs=config.selection.closed_inputs,
    )


@dataclass(frozen=True, kw_only=True)
class DomainPaths:
    root: Path
    machine_config: Path
    ledger: Path
    marker: Path
    fixture: bool
    domain_id: str | None

    def __post_init__(self) -> None:
        for field in ("root", "machine_config", "ledger", "marker"):
            object.__setattr__(self, field, _check_path(f"domain.{field}", getattr(self, field)))
        object.__setattr__(self, "fixture", _check_bool("domain.fixture", self.fixture))
        if self.domain_id is not None:
            object.__setattr__(self, "domain_id", _check_hex("domain.domain_id", self.domain_id, 32))


@dataclass(frozen=True, kw_only=True)
class ProcessIdentity:
    pid: int
    birth: float
    uid: int
    pgid: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "pid", _check_int("process.pid", self.pid, lo=1))
        object.__setattr__(self, "birth", _check_float("process.birth", self.birth, lo=0))
        object.__setattr__(self, "uid", _check_int("process.uid", self.uid, lo=0))
        object.__setattr__(self, "pgid", _check_int("process.pgid", self.pgid, lo=1))


@dataclass(frozen=True, kw_only=True)
class GroupObservation:
    exists: bool | None
    permission: bool
    checked_at: float

    def __post_init__(self) -> None:
        if self.exists is not None:
            object.__setattr__(self, "exists", _check_bool("group.exists", self.exists))
        object.__setattr__(self, "permission", _check_bool("group.permission", self.permission))
        object.__setattr__(self, "checked_at", _check_float("group.checked_at", self.checked_at, lo=0))


@dataclass(frozen=True, kw_only=True)
class ScanLimits:
    entries: int
    files: int
    file_bytes: int
    total_bytes: int
    findings: int
    output_bytes: int
    elapsed_s: float
    depth: int
    ast_nodes: int

    def __post_init__(self) -> None:
        for field in ("entries", "files", "file_bytes", "total_bytes",
                      "findings", "output_bytes", "depth", "ast_nodes"):
            _check_int(f"scan.{field}", getattr(self, field), lo=0)
        _check_float("scan.elapsed_s", self.elapsed_s, lo=0)


@dataclass(frozen=True, kw_only=True)
class ScanUsage:
    entries: int
    files: int
    file_bytes: int
    total_bytes: int
    findings: int
    output_bytes: int
    elapsed_s: float
    skipped: int
    truncated: bool

    def __post_init__(self) -> None:
        for field in ("entries", "files", "file_bytes", "total_bytes",
                      "findings", "output_bytes", "skipped"):
            _check_int(f"usage.{field}", getattr(self, field), lo=0)
        _check_float("usage.elapsed_s", self.elapsed_s, lo=0)
        _check_bool("usage.truncated", self.truncated)


DEFAULT_SCAN_LIMITS = ScanLimits(
    entries=20000, files=2000, file_bytes=262144, total_bytes=16777216,
    findings=200, output_bytes=262144, elapsed_s=8.0, depth=256,
    ast_nodes=50000,
)

MAX_SCAN_LIMITS = ScanLimits(
    entries=100000, files=10000, file_bytes=1048576, total_bytes=67108864,
    findings=200, output_bytes=262144, elapsed_s=8.0, depth=256,
    ast_nodes=50000,
)


@dataclass(frozen=True, kw_only=True)
class ProbeOptions:
    scope: str
    repeat: int = 2
    workers: int = 2
    attempt_timeout_s: float = 30.0

    def __post_init__(self) -> None:
        _check_str("probe.scope", self.scope)
        _check_int("probe.repeat", self.repeat, lo=1, hi=5)
        _check_int("probe.workers", self.workers, lo=1, hi=64)
        _check_float("probe.attempt_timeout_s", self.attempt_timeout_s, lo=1, hi=120)


@dataclass(frozen=True, kw_only=True)
class Change:
    old: str | None
    new: str | None
    kind: str
    #: Byte size of a gitignored file too large to fingerprint. Run-time
    #: only: ``history._change_dict`` does not persist it, so an older
    #: reader of a stored snapshot never meets the extra key.
    size: int | None = None

    def __post_init__(self) -> None:
        if self.old is not None:
            _check_str("change.old", self.old, allow_empty=True)
        if self.new is not None:
            _check_str("change.new", self.new, allow_empty=True)
        _check_str("change.kind", self.kind)
        if self.size is not None:
            _check_int("change.size", self.size, lo=0, hi=2**62)


@dataclass(frozen=True, kw_only=True)
class FileFingerprint:
    path: str
    digest: str
    mode: int
    size: int

    def __post_init__(self) -> None:
        _check_str("fingerprint.path", self.path)
        _check_hex("fingerprint.digest", self.digest, 64)
        _check_int("fingerprint.mode", self.mode, lo=0)
        _check_int("fingerprint.size", self.size, lo=0)


@dataclass(frozen=True, kw_only=True)
class InputSnapshot:
    digest: str | None
    compatibility: str | None
    head: str | None
    clean: bool
    changes: tuple = ()
    limitations: tuple = ()
    files: tuple = ()
    # Internal provenance for the committed delta; absent evidence fails closed.
    baseline_head: str | None = None

    def __post_init__(self) -> None:
        if self.digest is not None:
            _check_hex("snapshot.digest", self.digest, 64)
        if self.compatibility is not None:
            _check_str("snapshot.compatibility", self.compatibility, allow_empty=True)
        if self.head is not None:
            _check_str("snapshot.head", self.head)
        if self.baseline_head is not None:
            _check_str("snapshot.baseline_head", self.baseline_head)
        object.__setattr__(self, "clean", _check_bool("snapshot.clean", self.clean))
        for field, cls in (("changes", Change), ("limitations", Reason),
                           ("files", FileFingerprint)):
            items = _check_tuple(f"snapshot.{field}", getattr(self, field))
            for item in items:
                if not isinstance(item, cls):
                    raise TypeError(f"snapshot.{field} entries must be {cls.__name__}")
            object.__setattr__(self, field, items)


def normalize_test_id(test_id: str) -> str:
    """Deterministically bound an over-long native test identity.

    Real parametrized node ids (multi-KB URLs, embedded feeds) exceed
    ``TEST_ID_MAX_BYTES``; refusing the run for them loses whole suites.
    Ids within the bound pass through byte-identical.  Longer ids keep
    the longest readable UTF-8 prefix that fits alongside a
    ``…[sha256:<hex>]`` suffix over the full id, so the result stays
    within the bound, stays human-readable, is identical across
    workers/runs, and never collides for distinct full ids.
    """
    if not isinstance(test_id, str):
        raise TypeError(f"test.id must be str, got {type(test_id).__name__}")
    raw = test_id.encode("utf-8")
    if len(raw) <= TEST_ID_MAX_BYTES:
        return test_id
    suffix = "…[sha256:" + hashlib.sha256(raw).hexdigest() + "]"
    budget = TEST_ID_MAX_BYTES - len(suffix.encode("utf-8"))
    prefix = raw[:max(budget, 0)]
    while prefix:
        try:
            head = prefix.decode("utf-8")
            break
        except UnicodeDecodeError:
            prefix = prefix[:-1]
    else:
        head = ""
    return head + suffix


@dataclass(frozen=True, kw_only=True)
class TestRecord:
    id: str
    file: str
    outcome: Outcome
    setup_s: float | None = None
    call_s: float | None = None
    teardown_s: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", normalize_test_id(self.id))
        _check_str("test.id", self.id, max_len=4096)
        _check_str("test.file", self.file)
        object.__setattr__(self, "outcome", _check_enum("test.outcome", self.outcome, Outcome))
        for field in ("setup_s", "call_s", "teardown_s"):
            value = getattr(self, field)
            if value is not None:
                _check_float(f"test.{field}", value, lo=0)


@dataclass(frozen=True, kw_only=True)
class Inventory:
    adapter: str
    version: str
    complete: bool
    tests: tuple = ()
    digest: str = ""

    def __post_init__(self) -> None:
        _check_str("inventory.adapter", self.adapter)
        _check_str("inventory.version", self.version)
        object.__setattr__(self, "complete", _check_bool("inventory.complete", self.complete))
        items = _check_tuple("inventory.tests", self.tests)
        for item in items:
            if not isinstance(item, TestRecord):
                raise TypeError("inventory.tests entries must be TestRecord")
        object.__setattr__(self, "tests", items)
        _check_hex("inventory.digest", self.digest, 64)


@dataclass(frozen=True, kw_only=True)
class Baseline:
    run_id: str
    head: str
    input_digest: str
    compatibility: str
    inventory: Inventory
    policy_digest: str
    created_at: str
    runtime_identity: str | None = None

    def __post_init__(self) -> None:
        _check_hex("baseline.run_id", self.run_id, 32)
        _check_str("baseline.head", self.head)
        _check_hex("baseline.input_digest", self.input_digest, 64)
        _check_str("baseline.compatibility", self.compatibility, allow_empty=True)
        if not isinstance(self.inventory, Inventory):
            raise TypeError("baseline.inventory must be Inventory")
        _check_hex("baseline.policy_digest", self.policy_digest, 64)
        _check_str("baseline.created_at", self.created_at)
        if self.runtime_identity is not None:
            _check_hex("baseline.runtime_identity", self.runtime_identity, 64)


@dataclass(frozen=True, kw_only=True)
class Obligation:
    file: str | None
    test_id: str | None
    sequence: int
    source_digest: str | None
    compatibility: str | None
    reason: str

    def __post_init__(self) -> None:
        if self.file is not None:
            _check_str("obligation.file", self.file)
        if self.test_id is not None:
            object.__setattr__(self, "test_id", normalize_test_id(self.test_id))
            _check_str("obligation.test_id", self.test_id)
        _check_int("obligation.sequence", self.sequence, lo=0)
        if self.source_digest is not None:
            _check_hex("obligation.source_digest", self.source_digest, 64)
        if self.compatibility is not None:
            _check_str("obligation.compatibility", self.compatibility, allow_empty=True)
        _check_str("obligation.reason", self.reason)


@dataclass(frozen=True, kw_only=True)
class CompoundSupport:
    selection: bool
    parallel_identity: bool
    profile: str | None
    limitations: tuple = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "selection",
                           _check_bool("support.selection", self.selection))
        object.__setattr__(
            self, "parallel_identity",
            _check_bool("support.parallel_identity", self.parallel_identity))
        if self.profile is not None:
            _check_str("support.profile", self.profile)
        elif self.selection or self.parallel_identity:
            raise ValueError("qualified support requires a profile")
        items = _check_tuple("support.limitations", self.limitations)
        for item in items:
            if not isinstance(item, Reason):
                raise TypeError("support.limitations entries must be Reason")
        object.__setattr__(self, "limitations", items)


@dataclass(frozen=True, kw_only=True)
class AttemptEvidence:
    attempt_id: str
    result: AttemptResult
    inventory: Inventory | None
    terminal_complete: bool
    parallel_identity: bool
    runtime_identity: str | None
    project_filter_label: str | None = None
    #: Bridge-observed collection errors (0.7.6); None when unknown.
    collection_errors: int | None = None

    def __post_init__(self) -> None:
        _check_str("evidence.attempt_id", self.attempt_id)
        if not ATTEMPT_ID_PATTERN.fullmatch(self.attempt_id):
            raise ValueError("evidence.attempt_id must match a001-a010")
        if not isinstance(self.result, AttemptResult):
            raise TypeError("evidence.result must be AttemptResult")
        if self.result.attempt_id != self.attempt_id:
            raise ValueError("evidence result attempt_id must match")
        if self.inventory is not None and not isinstance(self.inventory, Inventory):
            raise TypeError("evidence.inventory must be Inventory or None")
        object.__setattr__(
            self, "terminal_complete",
            _check_bool("evidence.terminal_complete", self.terminal_complete))
        object.__setattr__(
            self, "parallel_identity",
            _check_bool("evidence.parallel_identity", self.parallel_identity))
        if self.runtime_identity is not None:
            _check_hex("evidence.runtime_identity", self.runtime_identity, 64)
        if self.project_filter_label is not None:
            _check_str("evidence.project_filter_label", self.project_filter_label,
                       max_len=2048)
        if self.collection_errors is not None:
            _check_int("evidence.collection_errors", self.collection_errors, lo=0)


@dataclass(frozen=True, kw_only=True)
class SelectionQuarantine:
    code: str
    run_id: str
    sequence: int
    policy_digest: str
    compatibility: str
    input_digest: str
    verdict: str

    def __post_init__(self) -> None:
        if self.code != "selection-shadow-quarantine":
            raise ValueError(
                "quarantine.code must be selection-shadow-quarantine")
        _check_hex("quarantine.run_id", self.run_id, 32)
        _check_int("quarantine.sequence", self.sequence, lo=0)
        _check_hex("quarantine.policy_digest", self.policy_digest, 64)
        _check_str("quarantine.compatibility", self.compatibility,
                   allow_empty=True)
        _check_hex("quarantine.input_digest", self.input_digest, 64)
        if self.verdict not in ("suspected-miss", "unclassified-divergence"):
            raise ValueError("quarantine.verdict is invalid")


@dataclass(frozen=True, kw_only=True)
class HistoryView:
    baseline: Baseline | None
    obligations: tuple = ()
    selection_disabled: bool = False
    limitations: tuple = ()
    selection_quarantine: SelectionQuarantine | None = None

    def __post_init__(self) -> None:
        if self.baseline is not None and not isinstance(self.baseline, Baseline):
            raise TypeError("history.baseline must be Baseline or None")
        items = _check_tuple("history.obligations", self.obligations)
        for item in items:
            if not isinstance(item, Obligation):
                raise TypeError("history.obligations entries must be Obligation")
        object.__setattr__(self, "obligations", items)
        object.__setattr__(self, "selection_disabled",
                           _check_bool("history.selection_disabled", self.selection_disabled))
        items = _check_tuple("history.limitations", self.limitations)
        for item in items:
            if not isinstance(item, Reason):
                raise TypeError("history.limitations entries must be Reason")
        object.__setattr__(self, "limitations", items)
        if (self.selection_quarantine is not None
                and not isinstance(self.selection_quarantine,
                                   SelectionQuarantine)):
            raise TypeError(
                "history.selection_quarantine must be SelectionQuarantine or None")


@dataclass(frozen=True, kw_only=True)
class Plan:
    mode: Mode
    execution: str
    files: tuple = ()
    reasons: tuple = ()
    input_digest: str | None = None
    compatibility: str | None = None
    baseline_run_id: str | None = None
    static_preview: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", _check_enum("plan.mode", self.mode, Mode))
        if self.execution not in ("full", "selected", "scoped", "none"):
            raise ValueError("plan.execution must be full, selected, scoped or none")
        object.__setattr__(self, "files", _as_str_tuple("plan.files", self.files))
        items = _check_tuple("plan.reasons", self.reasons)
        for item in items:
            if not isinstance(item, Reason):
                raise TypeError("plan.reasons entries must be Reason")
        object.__setattr__(self, "reasons", items)
        if self.input_digest is not None:
            _check_hex("plan.input_digest", self.input_digest, 64)
        if self.compatibility is not None:
            _check_str("plan.compatibility", self.compatibility, allow_empty=True)
        if self.baseline_run_id is not None:
            _check_hex("plan.baseline_run_id", self.baseline_run_id, 32)
        object.__setattr__(self, "static_preview", _check_bool("plan.static_preview", self.static_preview))


@dataclass(frozen=True, kw_only=True)
class ShadowPlans:
    selected: Plan
    full: Plan
    quarantine: SelectionQuarantine | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.selected, Plan):
            raise TypeError("shadow.selected must be Plan")
        if not isinstance(self.full, Plan) or self.full.execution != "full":
            raise TypeError("shadow.full must be a full Plan")
        if (self.quarantine is not None
                and not isinstance(self.quarantine, SelectionQuarantine)):
            raise TypeError(
                "shadow.quarantine must be SelectionQuarantine or None")


@dataclass(frozen=True, kw_only=True)
class ShadowComparison:
    selected: AttemptEvidence | None
    full: AttemptEvidence | None
    verdict: str
    expected_quarantine: SelectionQuarantine | None = None

    def __post_init__(self) -> None:
        for field in ("selected", "full"):
            value = getattr(self, field)
            if value is not None and not isinstance(value, AttemptEvidence):
                raise TypeError(f"comparison.{field} must be AttemptEvidence or None")
        if self.verdict not in (
                "matched", "suspected-miss", "unclassified-divergence",
                "incomplete"):
            raise ValueError("comparison.verdict is invalid")
        if (self.expected_quarantine is not None
                and not isinstance(self.expected_quarantine,
                                   SelectionQuarantine)):
            raise TypeError(
                "comparison.expected_quarantine must be SelectionQuarantine or None")


class NextActionKind(str, Enum):
    """The closed action vocabulary of the final ``ptest: next:`` line (0.8.0)."""
    CONTINUE = "continue"
    FIX_FAILURES = "fix-failures"
    FIX_SETUP = "fix-setup"
    FIX_COMMAND = "fix-command"
    RERUN_ONCE = "rerun-once"
    REPORT = "report"
    RUN = "run"
    TELL_USER = "tell-user"


#: Monorepo aggregation precedence, strongest first.
NEXT_ACTION_PRECEDENCE: tuple = (
    NextActionKind.TELL_USER, NextActionKind.FIX_COMMAND,
    NextActionKind.FIX_SETUP, NextActionKind.FIX_FAILURES,
    NextActionKind.REPORT, NextActionKind.RUN, NextActionKind.RERUN_ONCE,
    NextActionKind.CONTINUE,
)
NEXT_ACTIONS_WITH_COMMAND = frozenset({
    NextActionKind.FIX_FAILURES, NextActionKind.FIX_SETUP, NextActionKind.RUN})
NEXT_FIX_COMMAND = "ptest"
#: A monorepo child as it may appear inside a generated ``ptest optimize``
#: command (0.10.0): plain path segments only, so the command stays inert.
NEXT_OPTIMIZE_CHILD = (
    r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}"
    r"(?:/[A-Za-z0-9_][A-Za-z0-9._-]{0,63}){0,7}")
NEXT_OPTIMIZE_CHILD_PATTERN = re.compile(NEXT_OPTIMIZE_CHILD)
NEXT_RUN_COMMAND_PATTERN = re.compile(
    r"ptest doctor --fix|ptest release [0-9a-f]{32}"
    r"|ptest --full --cov(?: --again)?"
    r"|ptest optimize(?: " + NEXT_OPTIMIZE_CHILD + r")? --done (?:prune|speed)")
#: ``fix-setup`` inside an optimize session names the optimize call to repeat.
NEXT_OPTIMIZE_FIX_COMMAND_PATTERN = re.compile(
    r"ptest optimize(?: " + NEXT_OPTIMIZE_CHILD + r")?(?: --done (?:prune|speed))?")
NEXT_REASON_MAX_CHARS = 79


@dataclass(frozen=True, kw_only=True)
class NextAction:
    """One decided next step: an action, a constant-template command, a reason."""
    action: NextActionKind
    command: str | None
    reason: str

    def __post_init__(self) -> None:
        action = _check_enum("next_action.action", self.action, NextActionKind)
        object.__setattr__(self, "action", action)
        if self.command is not None and not isinstance(self.command, str):
            raise TypeError("next_action.command must be str or None")
        if (action in NEXT_ACTIONS_WITH_COMMAND) != (self.command is not None):
            raise ValueError(
                "next_action.command is set exactly for fix-failures, "
                "fix-setup and run")
        if action is NextActionKind.FIX_FAILURES:
            if self.command != NEXT_FIX_COMMAND:
                raise ValueError("next_action.command must be the fix command")
        elif action is NextActionKind.FIX_SETUP:
            if (self.command != NEXT_FIX_COMMAND
                    and not NEXT_OPTIMIZE_FIX_COMMAND_PATTERN.fullmatch(
                        self.command)):
                raise ValueError("next_action.command must be the fix command")
        elif action is NextActionKind.RUN:
            if not NEXT_RUN_COMMAND_PATTERN.fullmatch(self.command):
                raise ValueError("next_action.command is not a run template")
        if not isinstance(self.reason, str):
            raise TypeError("next_action.reason must be str")
        if not 1 <= len(self.reason) <= NEXT_REASON_MAX_CHARS:
            raise ValueError("next_action.reason must be 1..79 characters")
        if not self.reason.isprintable():
            raise ValueError("next_action.reason must be printable")


def next_action_dict(value: NextAction) -> dict:
    """The public ``next_action`` object: exactly action, command, reason."""
    if not isinstance(value, NextAction):
        raise TypeError("next_action_dict requires NextAction")
    return {"action": value.action.value, "command": value.command,
            "reason": value.reason}


def next_action_from_dict(value: object) -> NextAction:
    """Validate-then-project a public ``next_action`` object.

    Reads exactly action, command and reason; any other key is dropped.
    """
    if not isinstance(value, dict):
        raise _invalid("report-invalid", "next_action must be an object")
    for key in ("action", "command", "reason"):
        if key not in value:
            raise _invalid("report-invalid", f"next_action is missing {key!r}")
    action = value["action"]
    if not isinstance(action, str):
        raise _invalid("report-invalid", "next_action.action must be a string")
    try:
        return NextAction(action=action, command=value["command"],
                          reason=value["reason"])
    except (TypeError, ValueError):
        raise _invalid("report-invalid", "next_action is invalid") from None


@dataclass(frozen=True, kw_only=True)
class RunRequest:
    mode: Mode
    argv: tuple = ()
    base: str | None = None
    workers: int | None = None
    queue_timeout_s: float = DEFAULT_QUEUE_TIMEOUT_S
    no_setup: bool = False
    shadow: bool = False
    result_path: str | None = None
    fixture_domain: Path | None = None
    probe: ProbeOptions | None = None
    verbose: bool = False
    quiet: bool = False
    display_argv: tuple[str, ...] | None = None
    setup_only: bool = False
    timeout_s: float | None = None
    again: bool = False
    changed_note: str | None = None
    next_hint: bool = False
    # ``--cov``: add the project's [runner] coverage_args to this run.
    # Never persisted; reuse proofs record what argv actually measured.
    coverage: bool = False
    # Recorded, unselected node ids inside the scoped argv files; the bridge
    # deselects exactly these (unknown ids always run). Never persisted.
    deselect: tuple = ()
    # R44: (node id, expected fingerprint or None) of conditional observers;
    # scoped mode only, never persisted.
    conditional: tuple = ()
    # Plan-time selection report of an iteration run (None for --full and
    # literal scopes). Never persisted.
    selection: SelectionReport | None = None
    # In-process only, never persisted: uncommitted config paths were found for
    # this invocation (set by cli, read by operations; spec row 1).
    config_uncommitted: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", _check_enum("request.mode", self.mode, Mode))
        object.__setattr__(self, "config_uncommitted",
                           _check_bool("request.config_uncommitted",
                                       self.config_uncommitted))
        object.__setattr__(self, "argv", _check_argv_tokens("request.argv", self.argv, allow_empty=True))
        if self.base is not None:
            _check_str("request.base", self.base)
        if self.workers is not None:
            _check_int("request.workers", self.workers, lo=1, hi=64)
        object.__setattr__(self, "queue_timeout_s",
                           _check_float("request.queue_timeout_s", self.queue_timeout_s, lo=1, hi=86400))
        object.__setattr__(self, "no_setup", _check_bool("request.no_setup", self.no_setup))
        object.__setattr__(self, "shadow", _check_bool("request.shadow", self.shadow))
        if self.result_path is not None:
            _check_str("request.result_path", self.result_path)
        if self.fixture_domain is not None:
            object.__setattr__(self, "fixture_domain", _check_path("request.fixture_domain", self.fixture_domain))
        if self.probe is not None and not isinstance(self.probe, ProbeOptions):
            raise TypeError("request.probe must be ProbeOptions or None")
        object.__setattr__(self, "verbose", _check_bool("request.verbose", self.verbose))
        object.__setattr__(self, "quiet", _check_bool("request.quiet", self.quiet))
        object.__setattr__(self, "setup_only", _check_bool("request.setup_only", self.setup_only))
        if self.display_argv is not None:
            object.__setattr__(self, "display_argv",
                               _check_argv_tokens("request.display_argv", self.display_argv,
                                                  allow_empty=True))
        if self.timeout_s is not None:
            object.__setattr__(self, "timeout_s", _check_float(
                "request.timeout_s", self.timeout_s, lo=1, hi=MAX_COMPOUND_TIMEOUT_S))
        object.__setattr__(self, "again", _check_bool("request.again", self.again))
        object.__setattr__(self, "coverage", _check_bool("request.coverage", self.coverage))
        if self.changed_note is not None:
            _check_str("request.changed_note", self.changed_note)
        object.__setattr__(self, "next_hint",
                           _check_bool("request.next_hint", self.next_hint))
        object.__setattr__(self, "deselect",
                           _check_deselect("request.deselect", self.deselect))
        if self.deselect and self.mode is not Mode.SCOPED:
            raise ValueError("request.deselect requires scoped mode")
        object.__setattr__(self, "conditional",
                           _check_conditional("request.conditional", self.conditional))
        if self.conditional and self.mode is not Mode.SCOPED:
            raise ValueError("request.conditional requires scoped mode")
        if self.selection is not None and not isinstance(
                self.selection, SelectionReport):
            raise TypeError("request.selection must be SelectionReport or None")


@dataclass(frozen=True, kw_only=True)
class AdmissionRequest:
    run_id: str
    checkout: CheckoutIdentity
    owner: ProcessIdentity
    slots: int
    exclusive: bool
    locks: tuple = ()
    memory_mb: int | None = None
    deadline: float = 0.0
    fixture: bool = False

    def __post_init__(self) -> None:
        _check_hex("admission.run_id", self.run_id, 32)
        if not isinstance(self.checkout, CheckoutIdentity):
            raise TypeError("admission.checkout must be CheckoutIdentity")
        if not isinstance(self.owner, ProcessIdentity):
            raise TypeError("admission.owner must be ProcessIdentity")
        _check_int("admission.slots", self.slots, lo=1, hi=64)
        object.__setattr__(self, "exclusive", _check_bool("admission.exclusive", self.exclusive))
        locks = _as_str_tuple("admission.locks", self.locks)
        for lock in locks:
            if not LOCK_PATTERN.fullmatch(lock):
                raise ValueError(f"lock name {lock!r} is not safe")
        object.__setattr__(self, "locks", locks)
        if self.memory_mb is not None:
            if not _is_int(self.memory_mb) or self.memory_mb <= 0:
                raise ValueError("admission.memory_mb must be a positive per-worker estimate or None")
        object.__setattr__(self, "deadline", _check_float("admission.deadline", self.deadline, lo=0))
        object.__setattr__(self, "fixture", _check_bool("admission.fixture", self.fixture))


@dataclass(frozen=True, kw_only=True)
class Ticket:
    run_id: str
    sequence: int

    def __post_init__(self) -> None:
        _check_hex("ticket.run_id", self.run_id, 32)
        _check_int("ticket.sequence", self.sequence, lo=0)


@dataclass(frozen=True, kw_only=True)
class Grant:
    run_id: str
    nonce: str
    slots: int
    memory_estimate_mb: int | None
    reserved_memory_mb: int | None
    generation: int
    domain_id: str

    def __post_init__(self) -> None:
        _check_hex("grant.run_id", self.run_id, 32)
        _check_hex("grant.nonce", self.nonce, 64)
        _check_int("grant.slots", self.slots, lo=1, hi=64)
        for field in ("memory_estimate_mb", "reserved_memory_mb"):
            value = getattr(self, field)
            if value is not None:
                _check_int(f"grant.{field}", value, lo=0)
        _check_int("grant.generation", self.generation, lo=0)
        _check_hex("grant.domain_id", self.domain_id, 32)


@dataclass(frozen=True, kw_only=True)
class AttemptIdentity:
    run_id: str
    attempt_id: str
    resource_prefix: str
    worker_count: int

    def __post_init__(self) -> None:
        _check_hex("attempt.run_id", self.run_id, 32)
        _check_str("attempt.attempt_id", self.attempt_id)
        if not ATTEMPT_ID_PATTERN.fullmatch(self.attempt_id):
            raise ValueError("attempt.attempt_id must match a001-a010")
        _check_str("attempt.resource_prefix", self.resource_prefix, max_len=54)
        if not re.fullmatch(r"[A-Za-z0-9_]+", self.resource_prefix):
            raise ValueError("attempt.resource_prefix must be [A-Za-z0-9_]+ within 54 ASCII")
        _check_int("attempt.worker_count", self.worker_count, lo=1, hi=64)


def stall_marker_path(report_path: Path) -> Path:
    """The post-test arm marker bound to one attempt's native report path.

    The pytest bridge duplicates this rule (it imports no ptest code); the
    guard and the dump printer derive it from here.
    """
    return Path(str(report_path) + STALL_MARKER_SUFFIX)


def stack_dump_path(report_path: Path, pid: int) -> Path:
    """One process's stack dump file bound to one attempt's report path."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ValueError("stack dump pid must be a positive int")
    return Path(f"{report_path}{STACK_DUMP_INFIX}{pid}")


def stack_dump_pid(report_name: str, name: str) -> int | None:
    """The PID in ``name`` when it names a dump file of ``report_name``."""
    prefix = report_name + STACK_DUMP_INFIX
    if not name.startswith(prefix):
        return None
    digits = name[len(prefix):]
    if (not 1 <= len(digits) <= 10 or not digits.isascii()
            or not digits.isdigit() or digits[0] == "0"):
        return None
    return int(digits)



# ---------------------------------------------------------------------------
# Dependency-recorded test selection (ptest 0.5).
#
# One frozen contract shared by impact/source_index (T1), selection_planner
# (T2), selection_store/selection_ingest (T3), the bridge recorder (T4) and
# the integration (T5). The bridge imports no ptest code: it duplicates the
# literal values it needs and its tests pin them equal to these. Nothing here
# reaches RunResult, history or any public JSON (N9): the dependency store is
# a separate SQLite file that older ptest never opens.

SELECTION_PROTOCOL = "ptest-selection-v1"
SOURCE_INDEX_VERSION = 5
SELECTION_STORE_DIR = "projects"
SELECTION_STORE_NAME = "selection.db"
SELECTION_STORE_MAX_BYTES = 128 * 1024 * 1024
SELECTION_STORE_TARGET_BYTES = 96 * 1024 * 1024
SELECTION_RECORDS_PER_NODE = 3
SELECTION_OBSERVER_ROWS_PER_NODE = 64
SELECTION_OBSERVER_ROWS_MAX = 100000
SELECTION_OBSERVER_ALL = "*"
SELECTION_TIER_RUN_NOW = "T1"
SELECTION_TIER_DEFERRED = "T2"
SELECTION_T1_CODES = ("a", "c", "d", "f", "n", "o", "e", "w")
SELECTION_T2_CODES = ("g-shared", "g-reach", "g-data", "b-static", "u-static")
SELECTION_JSON_MAX_REASONS = 5
SELECTION_JSON_MAX_REASON_PATHS = 3
SELECTION_JSON_MAX_FILES = 50
SELECTION_ENGINES = frozenset({"dynamic", "static", "vitest-changed", "jest-changed"})
SELECTION_FINGERPRINT_OUTCOMES = frozenset({"unchanged", "changed", "absent"})
SELECTION_MAX_RUNS = 256
SELECTION_MAX_SIGNATURES = 128
SELECTION_RECORD_ENV = "PTEST_SELECTION_RECORD"
SELECTION_DESELECT_ENV = "PTEST_SELECTION_DESELECT"
SELECTION_DEPS_INFIX = ".deps-"
SELECTION_DEPS_FORMAT = "ptest-selection-deps-v1"
SELECTION_DEPS_MAX_BYTES = 64 * 1024 * 1024
SELECTION_DESELECT_SUFFIX = ".deselect"
SELECTION_DESELECT_FORMAT = "ptest-selection-deselect-v1"
SELECTION_DESELECT_MAX_BYTES = 16 * 1024 * 1024
SELECTION_DESELECT_MAX_IDS = 200000
SELECTION_NODEID_MAX_BYTES = 4096
SELECTION_PATH_MAX_BYTES = 4096
SELECTION_CONTEXT_MAX_FUNCTIONS = 100000
SELECTION_CONTEXT_MAX_DATA = 4096
SELECTION_DATA_MAX_BYTES = 16 * 1024 * 1024
SELECTION_TOOL_IDS = (3, 4, 2)
SELECTION_TOOL_NAME = "ptest-selection"
SELECTION_ABSENT_DIGEST = ""
SELECTION_UNREADABLE_DIGEST = "?"
SELECTION_OUTCOMES = frozenset({
    "passed", "failed", "error", "skipped", "xfailed", "xpassed", "unknown",
})
SELECTION_PASSING_OUTCOMES = frozenset({"passed", "skipped", "xfailed"})
SELECTION_FIXTURE_SCOPES = frozenset({"class", "module", "package", "session"})
SELECTION_STATEMENT_KINDS = frozenset({"def", "class", "import", "assign", "doc", "effect"})
SELECTION_DEFINITION_KINDS = frozenset({"def", "class", "import", "assign"})
SELECTION_SKIP_DIRS = frozenset({
    "node_modules", "__pycache__", "site-packages", "build", "dist", "venv",
    ".tox", "htmlcov",
})
SELECTION_OUTPUT_DIRS = frozenset({
    "build", "dist", "node_modules", ".venv", "venv", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", "htmlcov",
    ".hypothesis",
})
# Spawned executables that can run project Python (basename, fullmatch).
SELECTION_LAUNCHER_PATTERN = (
    r"(?:python|pypy)[0-9.]*(?:\.exe)?|uv|uvx|pytest|py\.test|ptest"
    r"|sh|bash|dash|zsh|fish|env|nohup|timeout|xargs"
)


def _selection_relpath_ok(path: object) -> bool:
    if not isinstance(path, str) or not path or "\x00" in path or "\\" in path:
        return False
    if path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        return False
    try:
        if len(path.encode("utf-8")) > SELECTION_PATH_MAX_BYTES:
            return False
    except UnicodeEncodeError:
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def selection_relpath_safe(path: object) -> bool:
    """A checkout-relative POSIX path that can never escape the checkout."""
    return _selection_relpath_ok(path)


def selection_code_path(path: object) -> bool:
    """A project ``.py`` path the source index walks (impact's skip rules)."""
    if not _selection_relpath_ok(path) or not path.endswith(".py"):
        return False
    parts = path.split("/")
    return not any(part.startswith(".") or part in SELECTION_SKIP_DIRS
                   or part.endswith(".egg-info") for part in parts[:-1]) \
        and not parts[-1].startswith(".")


def selection_data_path(path: object) -> bool:
    """A project data path a test may depend on (never code or tool output)."""
    if not _selection_relpath_ok(path):
        return False
    lowered = path.lower()
    if lowered.endswith((".py", ".pyc", ".pyo")):
        return False
    return not any(part.startswith(".") or part in SELECTION_SKIP_DIRS
                   or part in SELECTION_OUTPUT_DIRS or part.endswith(".egg-info")
                   for part in path.split("/"))


def selection_nodeid_safe(nodeid: object) -> bool:
    """A node id that may be bound for exact-match deselection."""
    if not isinstance(nodeid, str) or "::" not in nodeid or "\x00" in nodeid:
        return False
    try:
        if len(nodeid.encode("utf-8")) > SELECTION_NODEID_MAX_BYTES:
            return False
    except UnicodeEncodeError:
        return False
    return _selection_relpath_ok(nodeid.split("::", 1)[0])


def selection_test_file(nodeid: str) -> str:
    """The test file part of a node id (text before the first ``::``)."""
    return nodeid.split("::", 1)[0]


def selection_function_id(nodeid: str) -> str:
    """The test function of a node id: the id without its parameter part.

    ``a/test_x.py::test_y[p-1]`` -> ``a/test_x.py::test_y``. A file id (no
    ``::``) and an id without a parameter part come back unchanged.
    """
    file, sep, rest = nodeid.partition("::")
    if not sep:
        return nodeid
    return file + sep + rest.split("[", 1)[0]


#: ptest optimize (0.10.0): seconds of a test no rewrite is expected to
#: remove (spec O6.3b, O12), and the closed number of speed-up targets of
#: one session (spec O6.3b, O8.6).
OPTIMIZE_REDUCIBLE_FLOOR_S = 0.5
OPTIMIZE_TARGET_CAP = 40


def optimize_reducible_s(total_s: float) -> float:
    """Reducible time of one test: ``max(0, t - 0.5 s)``."""
    return max(0.0, float(total_s) - OPTIMIZE_REDUCIBLE_FLOOR_S)


def selection_normalize_qualname(qualname: object) -> str | None:
    """Map a raw ``co_qualname`` to its indexed scope; None is module-level code.

    ``f.<locals>.g`` -> ``f``; ``C.m`` -> ``C.m``; ``C.<lambda>`` -> ``C``;
    ``<module>``, ``<genexpr>``, ``<lambda>`` at module level and any invalid
    value -> None.
    """
    if (not isinstance(qualname, str) or not qualname or "\x00" in qualname
            or len(qualname) > 1024):
        return None
    kept: list[str] = []
    for part in qualname.split("."):
        if not part or part.startswith("<"):
            break
        kept.append(part)
    return ".".join(kept) or None


def selection_name_key(path: str, name: str) -> str:
    """Canonical key of one module-level name: ``<path>:<name>``."""
    return f"{path}:{name}"


def selection_key_path(key: str) -> str:
    """The path part of a name key (names never contain ``:``)."""
    return key.rsplit(":", 1)[0]


def selection_file_digest(key: bytes, raw: bytes) -> str:
    """Keyed content digest; byte-identical to ``source.snapshot`` file digests."""
    return hmac.new(key, raw, hashlib.sha256).hexdigest()


def selection_ids(values: Iterable[int]) -> array:
    """The one id-set representation: sorted, unique, ``array('I')``."""
    return array("I", sorted(set(values)))


def selection_static_reach(reverse: Mapping[str, frozenset[str]],
                           seeds: Iterable[str]) -> frozenset[str]:
    """Seeds plus every path that transitively imports one (reverse edges)."""
    queue = [seed for seed in seeds if isinstance(seed, str)]
    seen = set(queue)
    while queue:
        current = queue.pop()
        for importer in reverse.get(current, ()):
            if importer not in seen:
                seen.add(importer)
                queue.append(importer)
    return frozenset(seen)


def selection_store_path(domain_root: Path, project_id: str) -> Path:
    """``<state>/projects/<project_id>/selection.db`` (never created here)."""
    if not isinstance(project_id, str) or not re.fullmatch(r"[0-9a-f]{32}", project_id):
        raise ValueError("selection store needs a 32-hex project id")
    return Path(domain_root) / SELECTION_STORE_DIR / project_id / SELECTION_STORE_NAME


def selection_deps_path(report_path: Path, pid: int) -> Path:
    """One bridge process's dependency file: ``<report>.deps-<pid>``."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ValueError("dependency file pid must be a positive int")
    return Path(f"{report_path}{SELECTION_DEPS_INFIX}{pid}")


def selection_deps_pid(report_name: str, name: str) -> int | None:
    """The PID in ``name`` when it names a dependency file of ``report_name``."""
    prefix = report_name + SELECTION_DEPS_INFIX
    if not name.startswith(prefix):
        return None
    digits = name[len(prefix):]
    if (not 1 <= len(digits) <= 10 or not digits.isascii()
            or not digits.isdigit() or digits[0] == "0"):
        return None
    return int(digits)


def selection_deselect_path(report_path: Path) -> Path:
    """The private deselect binding of one attempt: ``<report>.deselect``."""
    return Path(f"{report_path}{SELECTION_DESELECT_SUFFIX}")


def _check_conditional(name: str, value: object) -> tuple:
    items = _check_tuple(name, value)
    if len(items) > SELECTION_DESELECT_MAX_IDS:
        raise ValueError(f"{name} exceeds {SELECTION_DESELECT_MAX_IDS} node ids")
    checked = []
    for item in items:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise TypeError(f"{name}[] must be (node id, fingerprint or None)")
        nodeid, expected = item
        if not isinstance(nodeid, str):
            raise TypeError(f"{name}[] node id must be str, got {type(nodeid).__name__}")
        if not selection_nodeid_safe(nodeid):
            raise ValueError(f"{name}[] is not a safe node id")
        if expected is not None:
            _check_hex(f"{name}[] fingerprint", expected, 64)
        checked.append((nodeid, expected))
    return tuple(checked)


def _check_deselect(name: str, value: object) -> tuple:
    items = _check_tuple(name, value)
    if len(items) > SELECTION_DESELECT_MAX_IDS:
        raise ValueError(f"{name} exceeds {SELECTION_DESELECT_MAX_IDS} node ids")
    for item in items:
        if not isinstance(item, str):
            raise TypeError(f"{name}[] must be str, got {type(item).__name__}")
        if not selection_nodeid_safe(item):
            raise ValueError(f"{name}[] is not a safe node id")
    return items


# -- source index (T1 builds; T2 diffs; T3 caches the encoded bytes) --------

@dataclass(frozen=True, slots=True)
class ImportIndex:
    """One import of a file, unresolved (content-only, path independent)."""

    level: int                 # 0 absolute; n leading dots
    module: str                # dotted text after the dots ("" for ``from . import x``)
    name: str | None           # None for ``import a.b``; the name for ``from``; "*" for star
    local: str | None          # bound module-level name; None when not at module top level
    aliased: bool              # ``import a.b as c`` binds a.b (else ``import a.b`` binds a)
    statement: int             # index into FileIndex.statements; -1 when nested


@dataclass(frozen=True, slots=True)
class ScopeIndex:
    """One function or method scope (nested code folded into it)."""

    qualname: str              # selection_normalize_qualname form, never "<locals>"
    body: str                  # sha256 hex of the AST-normalised body
    skeleton: str              # sha256 hex: decorators, signature, defaults, returns, type params, async
    refs: tuple[tuple[str, ...], ...]   # raw dotted Load chains in the body and skeleton, sorted, unique
    decorated: bool = False    # any definition of it carries a decorator (an import-time effect)
    local: bool = False        # its skeleton reaches callers only: no registering decorator, no call in it


@dataclass(frozen=True, slots=True)
class ClassIndex:
    """One class (nested classes are their own entries)."""

    qualname: str
    skeleton: str              # bases, keywords, decorators, type params
    body: str                  # non-function class-body statements in order
    refs: tuple[tuple[str, ...], ...]   # raw chains in the skeleton, non-function body and member-function skeletons
    plain: bool = False        # no decorator, keyword or non-builtin base, no call in its body: read only by its users


@dataclass(frozen=True, slots=True)
class StatementIndex:
    """One top-level statement of a module."""

    kind: str                  # one of SELECTION_STATEMENT_KINDS
    bound: tuple[str, ...]     # module-level names bound, sorted; ("*",) for a star import
    refs: tuple[tuple[str, ...], ...]   # raw chains: def/class skeleton only; import none; else whole statement
    fingerprint: str           # def: function skeleton; class: class skeleton; else whole statement


@dataclass(frozen=True, slots=True)
class FileIndex:
    """Everything the planner needs from one file content (cache value)."""

    parsed: bool               # False: unreadable, undecodable, too large or a syntax error
    imports: tuple[ImportIndex, ...]
    scopes: tuple[ScopeIndex, ...]          # sorted by qualname, unique (duplicates merged)
    classes: tuple[ClassIndex, ...]         # sorted by qualname, unique
    statements: tuple[StatementIndex, ...]  # module order


@dataclass(frozen=True, slots=True, eq=False)
class ProjectFile:
    """One indexed file with plan-time resolution (path dependent)."""

    path: str
    digest: str                # selection_file_digest of the bytes; "" when no key
    index: FileIndex
    modules: tuple[str, ...]   # dotted module names (impact._module_names)
    test: bool                 # a test file under a test root
    support: bool              # a non-test file under a test root
    imports: frozenset[str]    # project paths imported anywhere in the file (static edges)
    scope_refs: Mapping[str, frozenset[str]]     # scope qualname -> resolved name keys
    class_refs: Mapping[str, frozenset[str]]     # class qualname -> resolved name keys
    statement_refs: tuple[frozenset[str], ...]   # aligned with index.statements
    statement_bound: tuple[frozenset[str], ...]  # aligned; star imports expanded


@dataclass(frozen=True, slots=True, eq=False)
class ProjectIndex:
    """The current source index of one project (built once per plan)."""

    root: Path
    files: Mapping[str, ProjectFile]
    test_files: frozenset[str]
    reverse: Mapping[str, frozenset[str]]   # path -> importers (+ conftest.py -> tests under its dir)
    unparsed: frozenset[str]
    complete: bool             # False when the walk exceeded impact.MAX_SCAN_FILES


class ParseCache(Protocol):
    """Digest-keyed encoded FileIndex blobs (the store implements it)."""

    def get_many(self, digests: Iterable[str]) -> Mapping[str, bytes]: ...

    def put_many(self, blobs: Mapping[str, bytes]) -> None: ...


@dataclass(frozen=True, slots=True, eq=False)
class PlanningContext:
    """Ambient planning inputs for ``impact.plan`` (set through impact.PLANNING)."""

    key: bytes | None
    cache: ParseCache | None


# -- dependency records (T4 writes files; T3 reads/stores; T2 decides) ------

@dataclass(frozen=True, slots=True, eq=False)
class DepVocabulary:
    """Interned ids. Every id below indexes one of these tuples."""

    paths: tuple[str, ...]                        # path id -> checkout-relative path
    functions: tuple[tuple[int, str], ...]        # function id -> (path id, normalised qualname)
    fixtures: tuple[tuple[str, str, str], ...]    # fixture id -> (baseid, argname, scope)


@dataclass(frozen=True, slots=True, eq=False)
class ContextDeps:
    """What one test, fixture or ambient context executed (selection_ids arrays)."""

    functions: array           # function ids
    modules: array             # path ids whose module body ran in this context
    data: array                # path ids of data files opened
    opaque: bool


def selection_empty_context(*, opaque: bool = False) -> ContextDeps:
    return ContextDeps(functions=array("I"), modules=array("I"),
                       data=array("I"), opaque=opaque)


@dataclass(frozen=True, slots=True, eq=False)
class RunBaseline:
    """The code a run executed against, and its ambient (collection-time) deps."""

    run_id: str
    recorded_at: float
    compatibility: str
    digests: Mapping[int, str]  # path id -> keyed digest for every .py and recorded data path
    ambient: ContextDeps
    fingerprint: str | None = None  # 64-hex HMAC of the run's ambient fingerprint stdout (None = absent)


@dataclass(frozen=True, slots=True, eq=False)
class NodeRecord:
    nodeid: str
    test_file: str
    outcome: str               # one of SELECTION_OUTCOMES
    run_id: str
    deps: ContextDeps
    fixtures: array            # fixture ids (higher-scope fixtures the test used)


@dataclass(frozen=True, slots=True, eq=False)
class FixtureRecord:
    fixture: int
    run_id: str
    deps: ContextDeps


@dataclass(frozen=True, slots=True)
class GateMarker:
    """The last gate's tree (R27); paths are git-top-relative."""

    commit: str                          # HEAD of the gate's checkout (40 or 64 hex)
    dirty: Mapping[str, str | None]      # path dirty at the gate -> keyed digest ("?" oversize, None unreadable/absent)
    recorded_at: float


@dataclass(frozen=True, slots=True, eq=False)
class DependencySnapshot:
    """The whole store as the planner sees it."""

    vocabulary: DepVocabulary
    runs: Mapping[str, RunBaseline]
    nodes: Mapping[str, NodeRecord]   # newest kept record per node id (== records[n][0] when records is set)
    fixtures: Mapping[int, FixtureRecord]
    demotions: Mapping[str, str]   # nodeid -> keyed digest of its test file when demoted
    # Every kept record per node id (<= SELECTION_RECORDS_PER_NODE), newest
    # first by (runs[run_id].recorded_at desc, run_id asc). None means
    # {n: (nodes[n],) for n in nodes} (test fixtures, pre-v2 stores).
    records: Mapping[str, tuple[NodeRecord, ...]] | None = None
    observers: Mapping[str, frozenset[str]] = field(default_factory=dict)  # learned rows: nodeid -> paths ("*" = every path)
    gate: GateMarker | None = None    # None = no usable marker readable from kv
    inventory: frozenset[str] = frozenset()   # node ids of the newest full inventory
    # Each run's own, unmerged fixture_deps row, keyed (dense fixture id,
    # run_id); value.run_id == key's run_id. ``fixtures`` stays the N1 union.
    # Empty means the planner reads only the union (pre-pairing behaviour).
    fixture_runs: Mapping[tuple[int, str], FixtureRecord] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SelectionStoreMeta:
    size_bytes: int
    nodes: int
    runs: int
    newest_recorded_at: float | None
    python: tuple[int, int] | None
    inactive_reason: str | None
    audit_checked: int
    audit_misses: int
    demoted: int
    observers: int = 0         # distinct node ids holding learned observer rows


@dataclass(frozen=True, slots=True, eq=False)
class RecordedNode:
    nodeid: str
    outcome: str
    deps: ContextDeps          # ids into RunDependencies.vocabulary
    fixtures: array


@dataclass(frozen=True, slots=True, eq=False)
class RunDependencies:
    """One run's merged dependency files (run-local vocabulary)."""

    vocabulary: DepVocabulary
    nodes: Mapping[str, RecordedNode]
    fixtures: Mapping[int, ContextDeps]
    ambient: ContextDeps
    complete: bool             # every expected process file present, valid, not dropped
    recording: bool            # at least one process had an active recorder
    python: tuple[int, int] | None
    inactive_reason: str | None
    notes: tuple[str, ...]


# -- planner (T2) -------------------------------------------------------------

@dataclass(frozen=True, slots=True, eq=False)
class SelectionInputs:
    index: ProjectIndex
    deps: DependencySnapshot
    versions: Mapping[str, FileIndex]    # recorded keyed digest -> old FileIndex (when cached)
    data_digests: Mapping[str, str]      # recorded data path -> current digest ("" absent, "?" unreadable)
    compatibility: str                   # current compatibility fingerprint
    changed: frozenset[str]              # git-changed relevant paths under the project
    test_roots: tuple[str, ...]
    since_gate: frozenset[str] = frozenset()   # R9: project-relative, filtered like the changed set
    # Merged map: learned rows plus declared prefixes expanded to {"*"} per matching recorded node.
    observers: Mapping[str, frozenset[str]] = field(default_factory=dict)
    conditional: bool = False   # ambient_fingerprint declared: R16 promotions become conditional (D6)
    audit: bool = False         # the R15 gate-audit plan: R4 keeps today's whole fallback set (D2)
    # Recorded test files moved into tests_archive/ (optimize O10.3): no input change at all.
    archived: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class ChangedUnit:
    kind: str                  # "function" | "name" | "module" | "data" | "file" | "unrecorded"
    label: str                 # path::qualname | path:name | path
    tests: int                 # recorded tests selected because of it


@dataclass(frozen=True, slots=True, kw_only=True)
class SelectionDecision:
    files: tuple[str, ...]        # test files in argv: files holding a T1 node, T1 file keys, conditional nodes' files; sorted
    deselect: tuple[str, ...]     # usable recorded node ids in `files` (not whole) that are not T1, sorted
    whole_files: tuple[str, ...]  # T1 file keys (files with no usable record, test files that changed), sorted
    selected: int                 # T1 recorded nodes
    reached: int                  # passing, not T1, not T2 nodes whose recorded code changed
    recorded: int                 # usable recorded tests in current test files
    total_files: int              # test files on disk
    units: tuple[ChangedUnit, ...]
    fallbacks: tuple[tuple[str, str], ...]   # (node id or test file, reason)
    coverage: float               # share of test files with a usable record
    full_reason: str | None = None   # DEPRECATED (design D3): never set from 0.7.0
    tiers: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    # node id or unrecorded test file -> (SELECTION_TIER_*, code)
    via: Mapping[str, str] = field(default_factory=dict)
    # every T2 key -> the one project path it is deferred via (R30 attribution)
    weights: Mapping[str, int] = field(default_factory=dict)
    # file keys only -> test count (D5); node keys weigh 1
    chosen: Mapping[str, str] = field(default_factory=dict)
    # usable node id -> run id of its chosen record (R22)
    learnable: Mapping[str, frozenset[str]] = field(default_factory=dict)
    # T2 node id -> am | pw of its chosen record's analysis, only when non-empty (R15 a)
    conditional: tuple[tuple[str, str], ...] = ()
    # (node id, chosen run id) of conditional observers (D6), sorted
    observers_promoted: int = 0   # nodes coded T1 "o"
    observers_deferred: int = 0   # observer nodes that are T2, conditional ones included


@dataclass(frozen=True, slots=True)
class DeferredReason:
    code: str                 # one of SELECTION_T2_CODES
    tests: int
    paths: tuple[str, ...]    # top paths by (-tests, path); capped by the caller that serialises


@dataclass(frozen=True, slots=True)
class DeferredFile:
    file: str
    tests: int


@dataclass(frozen=True, slots=True)
class SelectionGateReport:
    previously_deferred: int
    failed: int
    observers_learned: int     # node ids that gained >= 1 row (R33)
    observers_evicted: int     # rows removed by the R14 store cap in this transaction
    unlearned: int             # R15 (b)
    demoted: int               # R15 (c) misses actually demoted


def _check_count(name: str, value: object, *, allow_none: bool = False) -> None:
    if value is None and allow_none:
        return
    _check_int(name, value, lo=0)


@dataclass(frozen=True, kw_only=True)
class SelectionReport:
    engine: str | None                 # "dynamic" | "static" | "vitest-changed" | "jest-changed" | None
    iteration: bool
    run_now: int | None                # T1 test count; None when unknowable
    deferred: int | None               # T2 test count; None when unknowable
    full_reason: str | None = None     # R8a: the start-line reason after "-> full suite: "
    deferred_by_reason: tuple[tuple[str, str, int], ...] = ()
    # COMPLETE aggregate: every (T2 code, via path, tests) with tests > 0, sorted (code order, path)
    deferred_by_file: tuple[tuple[str, int], ...] = ()
    # COMPLETE aggregate: every (test file, deferred tests) with tests > 0, sorted by file
    observers_promoted: int = 0
    observers_deferred: int = 0
    fingerprint: str | None = None     # one of SELECTION_FINGERPRINT_OUTCOMES or None
    fingerprint_reason: str | None = None   # absent reason (R45 "-v"), never serialised
    gate: SelectionGateReport | None = None
    gate_recorded: bool = False        # a usable gate marker exists (drives the R29 hint); never serialised
    conditional: tuple[tuple[str, str, str], ...] = ()
    # (node id, T2 code, via path) of conditional observers, sorted; never serialised

    def __post_init__(self) -> None:
        if self.engine is not None and self.engine not in SELECTION_ENGINES:
            raise ValueError("selection.engine must be dynamic, static, vitest-changed or jest-changed")
        object.__setattr__(self, "iteration",
                           _check_bool("selection.iteration", self.iteration))
        _check_count("selection.run_now", self.run_now, allow_none=True)
        _check_count("selection.deferred", self.deferred, allow_none=True)
        if self.full_reason is not None:
            _check_str("selection.full_reason", self.full_reason)
        by_reason = _check_tuple("selection.deferred_by_reason", self.deferred_by_reason)
        reason_total = 0
        for entry in by_reason:
            if not isinstance(entry, (tuple, list)) or len(entry) != 3:
                raise TypeError("selection.deferred_by_reason entries must be (code, path, tests)")
            code, path, tests = entry
            if code not in SELECTION_T2_CODES:
                raise ValueError(f"selection.deferred_by_reason code {code!r} is not a T2 code")
            if not selection_relpath_safe(path):
                raise ValueError("selection.deferred_by_reason path is not a safe project path")
            reason_total += _check_int("selection.deferred_by_reason tests", tests, lo=0)
        object.__setattr__(self, "deferred_by_reason",
                           tuple((c, p, t) for c, p, t in by_reason))
        by_file = _check_tuple("selection.deferred_by_file", self.deferred_by_file)
        file_total = 0
        for entry in by_file:
            if not isinstance(entry, (tuple, list)) or len(entry) != 2:
                raise TypeError("selection.deferred_by_file entries must be (file, tests)")
            path, tests = entry
            if not selection_relpath_safe(path):
                raise ValueError("selection.deferred_by_file file is not a safe project path")
            file_total += _check_int("selection.deferred_by_file tests", tests, lo=0)
        object.__setattr__(self, "deferred_by_file", tuple((f, t) for f, t in by_file))
        if isinstance(self.deferred, int):
            if reason_total != self.deferred or file_total != self.deferred:
                raise ValueError("selection aggregates must sum to selection.deferred")
        _check_count("selection.observers_promoted", self.observers_promoted)
        _check_count("selection.observers_deferred", self.observers_deferred)
        if (self.fingerprint is not None
                and self.fingerprint not in SELECTION_FINGERPRINT_OUTCOMES):
            raise ValueError("selection.fingerprint must be unchanged, changed or absent")
        if self.fingerprint_reason is not None:
            _check_str("selection.fingerprint_reason", self.fingerprint_reason)
        if self.gate is not None and not isinstance(self.gate, SelectionGateReport):
            raise TypeError("selection.gate must be SelectionGateReport or None")
        object.__setattr__(self, "gate_recorded",
                           _check_bool("selection.gate_recorded", self.gate_recorded))
        conditional = _check_tuple("selection.conditional", self.conditional)
        for entry in conditional:
            if not isinstance(entry, (tuple, list)) or len(entry) != 3:
                raise TypeError("selection.conditional entries must be (node id, code, path)")
            if not selection_nodeid_safe(entry[0]):
                raise ValueError("selection.conditional node id is not safe")
            if entry[1] not in SELECTION_T2_CODES:
                raise ValueError("selection.conditional code is not a T2 code")
            if not selection_relpath_safe(entry[2]):
                raise ValueError("selection.conditional path is not a safe project path")
        object.__setattr__(self, "conditional", tuple(tuple(e) for e in conditional))


def selection_deferred_reasons(report: SelectionReport) -> tuple[DeferredReason, ...]:
    """Per T2 code: tests summed over its paths, top paths by (-tests, path)
    capped at SELECTION_JSON_MAX_REASON_PATHS, entries by (-tests, code order).
    Every code with tests > 0 is returned (at most five, never truncated)."""
    totals: dict[str, int] = {}
    paths: dict[str, list[tuple[int, str]]] = {}
    for code, path, tests in report.deferred_by_reason:
        if tests <= 0:
            continue
        totals[code] = totals.get(code, 0) + tests
        paths.setdefault(code, []).append((tests, path))
    order = {code: index for index, code in enumerate(SELECTION_T2_CODES)}
    entries = []
    for code in sorted(totals, key=lambda c: (-totals[c], order[c])):
        top = sorted(paths[code], key=lambda item: (-item[0], item[1]))
        entries.append(DeferredReason(
            code=code, tests=totals[code],
            paths=tuple(path for _, path in top[:SELECTION_JSON_MAX_REASON_PATHS])))
    return tuple(entries)


def selection_deferred_files(
        report: SelectionReport) -> tuple[tuple[DeferredFile, ...], bool]:
    """The SELECTION_JSON_MAX_FILES files with the most deferred tests (ties
    by path), sorted by path, plus True when more files exist."""
    live = [(path, tests) for path, tests in report.deferred_by_file if tests > 0]
    top = sorted(live, key=lambda item: (-item[1], item[0]))[:SELECTION_JSON_MAX_FILES]
    kept = tuple(DeferredFile(file=path, tests=tests) for path, tests in sorted(top))
    return kept, len(live) > SELECTION_JSON_MAX_FILES


@dataclass(frozen=True, kw_only=True)
class PreparedRun:
    argv: tuple
    cwd: Path
    env_updates: tuple = ()
    report_path: Path | None = None
    capability: Capability | None = None
    summary: CommandSummary | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "argv", _check_argv_tokens("prepared.argv", self.argv, allow_empty=False))
        object.__setattr__(self, "cwd", _check_path("prepared.cwd", self.cwd))
        updates = _check_tuple("prepared.env_updates", self.env_updates)
        for update in updates:
            if not isinstance(update, (tuple, list)) or len(update) != 2:
                raise TypeError("prepared.env_updates entries must be (name, value) pairs")
            _check_str("prepared.env_updates[].name", update[0])
            _check_str("prepared.env_updates[].value", update[1], allow_empty=True)
        object.__setattr__(self, "env_updates", tuple((k, v) for k, v in updates))
        if self.report_path is not None:
            object.__setattr__(self, "report_path", _check_path("prepared.report_path", self.report_path))
        if self.capability is not None and not isinstance(self.capability, Capability):
            raise TypeError("prepared.capability must be Capability or None")
        if self.summary is not None and not isinstance(self.summary, CommandSummary):
            raise TypeError("prepared.summary must be CommandSummary or None")


@dataclass(frozen=True, kw_only=True)
class Counts:
    collected: int | None = None
    executed: int | None = None
    passed: int | None = None
    failed: int | None = None
    skipped: int | None = None
    unknown: int | None = None

    def __post_init__(self) -> None:
        for field in ("collected", "executed", "passed", "failed", "skipped", "unknown"):
            value = getattr(self, field)
            if value is not None:
                _check_int(f"counts.{field}", value, lo=0)


@dataclass(frozen=True, kw_only=True)
class Timings:
    queue_s: float | None = None
    setup_s: float | None = None
    collection_s: float | None = None
    execution_s: float | None = None
    finalization_s: float | None = None

    def __post_init__(self) -> None:
        for field in ("queue_s", "setup_s", "collection_s", "execution_s", "finalization_s"):
            value = getattr(self, field)
            if value is not None:
                _check_float(f"timings.{field}", value, lo=0)


@dataclass(frozen=True, kw_only=True)
class AttemptResult:
    attempt_id: str
    phase: str
    status: Status
    raw_exit_code: int | None = None
    final_exit_code: int | None = None
    source_valid: bool = True
    inventory_complete: bool = False
    timings: Timings | None = None

    def __post_init__(self) -> None:
        _check_str("attempt.attempt_id", self.attempt_id)
        if not ATTEMPT_ID_PATTERN.fullmatch(self.attempt_id):
            raise ValueError("attempt.attempt_id must match a001-a010")
        if self.phase not in RUN_PHASES:
            raise ValueError(f"attempt.phase {self.phase!r} is not a run phase")
        object.__setattr__(self, "status", _check_enum("attempt.status", self.status, Status))
        for field in ("raw_exit_code", "final_exit_code"):
            value = getattr(self, field)
            if value is not None and not _is_int(value):
                raise TypeError(f"attempt.{field} must be int or None")
        object.__setattr__(self, "source_valid", _check_bool("attempt.source_valid", self.source_valid))
        object.__setattr__(self, "inventory_complete",
                           _check_bool("attempt.inventory_complete", self.inventory_complete))
        if self.timings is not None and not isinstance(self.timings, Timings):
            raise TypeError("attempt.timings must be Timings or None")


@dataclass(frozen=True, kw_only=True)
class FailureEvidence:
    """The failing test files of one run, for the last-green cache only.

    0.7.6 G2/G3. Never serialized: the result document is unchanged.
    ``files`` are project-relative test files with a failed or error
    outcome. ``complete`` means authenticated evidence gave every collected
    test a final outcome, so ``files`` are all of the run's failures.
    """

    files: tuple = ()
    complete: bool = False

    def __post_init__(self) -> None:
        items = _check_tuple("failures.files", self.files)
        for item in items:
            _check_str("failures.files[]", item)
        object.__setattr__(self, "complete",
                           _check_bool("failures.complete", self.complete))


@dataclass(frozen=True, kw_only=True)
class RunResult:
    run_id: str
    project_id: str
    checkout_id: str
    mode: Mode
    status: Status
    phase: str
    started_at: str
    finished_at: str
    plan: Plan
    command: CommandSummary
    granted_workers: int | None = None
    memory_estimate_mb: int | None = None
    reserved_memory_mb: int | None = None
    runner_exit_code: int | None = None
    exit_code: int = 0
    exit_origin: str = "runner"
    signal: int | None = None
    source_valid: bool = True
    full_gate_eligible: bool = False
    baseline_published: bool = False
    counts: Counts | None = None
    timings: Timings | None = None
    attempts: tuple = ()
    reasons: tuple = ()
    limitations: tuple = ()
    artifact_id: str | None = None
    sequence: int = 0
    input_before: InputSnapshot | None = None
    input_after: InputSnapshot | None = None
    policy_digest: str | None = None
    runtime_identity: str | None = None
    selection: SelectionReport | None = None
    #: In-process only (0.7.6 G2/G3): never serialized, absent on joined runs.
    failures: FailureEvidence | None = field(default=None, compare=False,
                                             repr=False)
    #: In-process only (0.8.0): the decided next step. Never part of
    #: serialize_run_result or history summaries; --result-json carries it in
    #: the envelope instead.
    next_action: NextAction | None = field(default=None, compare=False,
                                           repr=False)

    def __post_init__(self) -> None:
        if self.next_action is not None and not isinstance(
                self.next_action, NextAction):
            raise TypeError("result.next_action must be NextAction or None")
        _check_hex("result.run_id", self.run_id, 32)
        _check_hex("result.project_id", self.project_id, 32)
        _check_hex("result.checkout_id", self.checkout_id, 32)
        object.__setattr__(self, "mode", _check_enum("result.mode", self.mode, Mode))
        object.__setattr__(self, "status", _check_enum("result.status", self.status, Status))
        if self.phase not in RUN_PHASES:
            raise ValueError(f"result.phase {self.phase!r} is not a run phase")
        _check_str("result.started_at", self.started_at)
        _check_str("result.finished_at", self.finished_at)
        if not isinstance(self.plan, Plan):
            raise TypeError("result.plan must be Plan")
        if not isinstance(self.command, CommandSummary):
            raise TypeError("result.command must be CommandSummary")
        if self.granted_workers is not None:
            _check_int("result.granted_workers", self.granted_workers, lo=1, hi=64)
        for field in ("memory_estimate_mb", "reserved_memory_mb"):
            value = getattr(self, field)
            if value is not None:
                _check_int(f"result.{field}", value, lo=0)
        for field in ("runner_exit_code", "signal"):
            value = getattr(self, field)
            if value is not None and not _is_int(value):
                raise TypeError(f"result.{field} must be int or None")
        _check_int("result.exit_code", self.exit_code)
        if self.exit_origin not in EXIT_ORIGINS:
            raise ValueError("result.exit_origin must be ptest, setup, runner or signal")
        object.__setattr__(self, "source_valid", _check_bool("result.source_valid", self.source_valid))
        object.__setattr__(self, "full_gate_eligible",
                           _check_bool("result.full_gate_eligible", self.full_gate_eligible))
        object.__setattr__(self, "baseline_published",
                           _check_bool("result.baseline_published", self.baseline_published))
        if self.counts is not None and not isinstance(self.counts, Counts):
            raise TypeError("result.counts must be Counts or None")
        if self.timings is not None and not isinstance(self.timings, Timings):
            raise TypeError("result.timings must be Timings or None")
        items = _check_tuple("result.attempts", self.attempts)
        for item in items:
            if not isinstance(item, AttemptResult):
                raise TypeError("result.attempts entries must be AttemptResult")
        object.__setattr__(self, "attempts", items)
        for field in ("reasons", "limitations"):
            items = _check_tuple(f"result.{field}", getattr(self, field))
            for item in items:
                if not isinstance(item, Reason):
                    raise TypeError(f"result.{field} entries must be Reason")
            object.__setattr__(self, field, items)
        if self.artifact_id is not None:
            _check_str("result.artifact_id", self.artifact_id)
        _check_int("result.sequence", self.sequence, lo=0)
        for field in ("input_before", "input_after"):
            value = getattr(self, field)
            if value is not None and not isinstance(value, InputSnapshot):
                raise TypeError(f"result.{field} must be InputSnapshot or None")
        if self.policy_digest is not None:
            _check_hex("result.policy_digest", self.policy_digest, 64)
        if self.runtime_identity is not None:
            _check_hex("result.runtime_identity", self.runtime_identity, 64)
        if self.selection is not None and not isinstance(
                self.selection, SelectionReport):
            raise TypeError("result.selection must be SelectionReport or None")


def serialize_run_result(result: RunResult) -> dict:
    """Explicit allowlisted public run payload; internal fields never leak."""
    if not isinstance(result, RunResult):
        raise TypeError("serialize_run_result requires RunResult")
    command = result.command
    plan = result.plan
    return {
        "run_id": result.run_id,
        "project_id": result.project_id,
        "checkout_id": result.checkout_id,
        "mode": result.mode.value if isinstance(result.mode, Mode) else result.mode,
        "status": result.status.value,
        "phase": result.phase,
        "started_at": result.started_at,
        "finished_at": result.finished_at,
        "plan": _plan_dict(plan),
        "command": _command_dict(command),
        "granted_workers": result.granted_workers,
        "memory_estimate_mb": result.memory_estimate_mb,
        "reserved_memory_mb": result.reserved_memory_mb,
        "runner_exit_code": result.runner_exit_code,
        "exit_code": result.exit_code,
        "exit_origin": result.exit_origin,
        "signal": result.signal,
        "source_valid": result.source_valid,
        "full_gate_eligible": result.full_gate_eligible,
        "baseline_published": result.baseline_published,
        "counts": _counts_dict(result.counts),
        "timings": _timings_dict(result.timings),
        "attempts": [_attempt_dict(item) for item in result.attempts],
        "reasons": [_reason_dict(item) for item in result.reasons],
        "limitations": [_reason_dict(item) for item in result.limitations],
        "artifact_id": result.artifact_id,
        "selection": _selection_dict(result.selection),
    }


def _selection_dict(report: SelectionReport | None) -> dict | None:
    """The R34 block: scalars and capped aggregates only, nothing per test."""
    if report is None:
        return None
    files, truncated = selection_deferred_files(report)
    gate = report.gate
    return {
        "engine": report.engine,
        "iteration": report.iteration,
        "run_now": report.run_now,
        "deferred": report.deferred,
        "full_reason": report.full_reason,
        "deferred_reasons": [
            {"code": item.code, "tests": item.tests, "paths": list(item.paths)}
            for item in selection_deferred_reasons(report)[:SELECTION_JSON_MAX_REASONS]],
        "deferred_files": [{"file": item.file, "tests": item.tests}
                           for item in files],
        "deferred_files_truncated": truncated,
        "observers": {
            "promoted": report.observers_promoted,
            "deferred": report.observers_deferred,
            "fingerprint": report.fingerprint,
        },
        "gate": None if gate is None else {
            "previously_deferred": gate.previously_deferred,
            "failed": gate.failed,
            "observers_learned": gate.observers_learned,
            "observers_evicted": gate.observers_evicted,
            "unlearned": gate.unlearned,
            "demoted": gate.demoted,
        },
    }


def _reason_dict(reason: Reason) -> dict:
    return {
        "code": reason.code,
        "message": reason.message,
        "paths": list(reason.paths),
    }


def _command_dict(command: CommandSummary) -> dict:
    """Shared CommandSummary converter: serializer and fixtures use this."""
    return {
        "kind": command.kind.value,
        "mode": command.mode.value,
        "argument_count": command.argument_count,
        "generated_options": list(command.generated_options),
        "workers": command.workers,
        "provenance": list(command.provenance),
    }


def _plan_dict(plan: Plan) -> dict:
    """Shared Plan converter: serializer and fixtures use this."""
    return {
        "mode": plan.mode.value,
        "execution": plan.execution,
        "files": list(plan.files),
        "reasons": [_reason_dict(item) for item in plan.reasons],
        "input_digest": plan.input_digest,
        "compatibility": plan.compatibility,
        "baseline_run_id": plan.baseline_run_id,
        "static_preview": plan.static_preview,
    }


def _capability_dict(capability: Capability | None) -> dict | None:
    """Shared Capability converter: fixtures and manifest codec use this."""
    if capability is None:
        return None
    return {
        "execution": capability.execution.value,
        "selection": capability.selection,
        "lifecycle": capability.lifecycle,
        "limitations": [_reason_dict(item) for item in capability.limitations],
    }


def _counts_dict(counts: Counts | None) -> dict | None:
    """Shared Counts converter: serializer and fixtures use this."""
    if counts is None:
        return None
    return {
        "collected": counts.collected,
        "executed": counts.executed,
        "passed": counts.passed,
        "failed": counts.failed,
        "skipped": counts.skipped,
        "unknown": counts.unknown,
    }


def _timings_dict(timings: Timings | None) -> dict | None:
    """Shared Timings converter: serializer and fixtures use this."""
    if timings is None:
        return None
    return {
        "queue": timings.queue_s,
        "setup": timings.setup_s,
        "collection": timings.collection_s,
        "execution": timings.execution_s,
        "finalization": timings.finalization_s,
    }


def _attempt_dict(item: AttemptResult) -> dict:
    """Shared attempt-record converter: serializer and fixtures use this."""
    return {
        "attempt_id": item.attempt_id,
        "phase": item.phase,
        "status": item.status.value,
        "raw_exit_code": item.raw_exit_code,
        "final_exit_code": item.final_exit_code,
        "source_valid": item.source_valid,
        "inventory_complete": item.inventory_complete,
        "timings": _timings_dict(item.timings),
    }


def _readiness_dict(item: Readiness) -> dict:
    """Shared Readiness converter for fixtures."""
    return {
        "area": item.area,
        "state": item.state,
        "reasons": [_reason_dict(entry) for entry in item.reasons],
    }


def _finding_dict(item: Finding) -> dict:
    """Shared Finding converter for fixtures."""
    return {
        "code": item.code,
        "severity": item.severity,
        "confidence": item.confidence,
        "path": item.path,
        "line": item.line,
        "evidence_type": item.evidence_type,
        "consequence": item.consequence,
        "remediation": item.remediation,
        "verification": item.verification,
    }


def _lease_dict(item: LeaseView) -> dict:
    """Shared LeaseView converter for fixtures."""
    return {
        "run_id": item.run_id,
        "checkout_id": item.checkout_id,
        "state": item.state.value,
        "sequence": item.sequence,
        "requested_slots": item.requested_slots,
        "slots": item.slots,
        "memory_estimate_mb": item.memory_estimate_mb,
        "reserved_memory_mb": item.reserved_memory_mb,
        "phase": item.phase,
        "age_s": item.age_s,
        "queue_wait_s": item.queue_wait_s,
        "ownership": item.ownership,
        "fixture": item.fixture,
        "reasons": [_reason_dict(entry) for entry in item.reasons],
    }


def _obligation_dict(item: Obligation) -> dict:
    """Shared Obligation converter for fixtures."""
    return {
        "file": item.file,
        "test_id": item.test_id,
        "sequence": item.sequence,
        "source_digest": item.source_digest,
        "compatibility": item.compatibility,
        "reason": item.reason,
    }


def _scan_limits_dict(limits: ScanLimits) -> dict:
    """Shared ScanLimits converter for fixtures."""
    return {
        "entries": limits.entries,
        "files": limits.files,
        "file_bytes": limits.file_bytes,
        "total_bytes": limits.total_bytes,
        "findings": limits.findings,
        "output_bytes": limits.output_bytes,
        "elapsed_s": limits.elapsed_s,
        "depth": limits.depth,
        "ast_nodes": limits.ast_nodes,
    }


def _scan_usage_dict(usage: ScanUsage) -> dict:
    """Shared ScanUsage converter for fixtures."""
    return {
        "entries": usage.entries,
        "files": usage.files,
        "file_bytes": usage.file_bytes,
        "total_bytes": usage.total_bytes,
        "findings": usage.findings,
        "output_bytes": usage.output_bytes,
        "elapsed_s": usage.elapsed_s,
        "skipped": usage.skipped,
        "truncated": usage.truncated,
    }


def _config_summary_dict(summary: ConfigSummary | None) -> dict | None:
    """Shared ConfigSummary converter: serializer and fixtures use this."""
    if summary is None:
        return None
    return {
        "project_id": summary.project_id,
        "runner_kind": summary.runner_kind.value,
        "workers": summary.workers,
        "commands": [_command_dict(item) for item in summary.commands],
        "setup_configured": summary.setup_configured,
        "setup_network": summary.setup_network,
        "setup_lifecycle_scripts": summary.setup_lifecycle_scripts,
        "selection_enabled": summary.selection_enabled,
        "closed_inputs": summary.closed_inputs,
    }


def _effective_limits_dict(limits: EffectiveLimits) -> dict:
    """Shared EffectiveLimits converter: serializer and fixtures use this."""
    if not isinstance(limits, EffectiveLimits):
        raise TypeError("_effective_limits_dict requires EffectiveLimits")
    return {
        "max_slots": limits.max_slots,
        "max_jobs": limits.max_jobs,
        "memory_mb": limits.memory_mb,
        "repo_workers": limits.repo_workers,
    }


@dataclass(frozen=True, kw_only=True)
class Readiness:
    area: str
    state: str
    reasons: tuple = ()

    def __post_init__(self) -> None:
        if self.area not in READINESS_AREAS:
            raise ValueError("readiness.area must be execution, parallel, selection or timing")
        if self.state not in READINESS_STATES:
            raise ValueError("readiness.state must be a closed readiness state")
        items = _check_tuple("readiness.reasons", self.reasons)
        for item in items:
            if not isinstance(item, Reason):
                raise TypeError("readiness.reasons entries must be Reason")
        object.__setattr__(self, "reasons", items)


@dataclass(frozen=True, kw_only=True)
class Finding:
    code: str
    severity: str
    confidence: str
    path: str | None
    line: int | None
    evidence_type: str
    consequence: str
    remediation: str
    verification: str

    def __post_init__(self) -> None:
        _check_str("finding.code", self.code)
        if self.code not in FINDING_CODES:
            raise ValueError(f"unknown finding code {self.code!r}")
        if self.severity not in ("low", "medium", "high"):
            raise ValueError("finding.severity must be low, medium or high")
        if self.confidence not in ("low", "medium", "high"):
            raise ValueError("finding.confidence must be low, medium or high")
        if self.path is not None:
            _check_str("finding.path", self.path)
        if self.line is not None:
            _check_int("finding.line", self.line, lo=1)
        for field in ("evidence_type", "consequence", "remediation", "verification"):
            _check_str(f"finding.{field}", getattr(self, field), max_len=4096)


@dataclass(frozen=True, kw_only=True)
class DoctorReport:
    scope: tuple = ()
    readiness: tuple = ()
    findings: tuple = ()
    limits: ScanLimits | None = None
    usage: ScanUsage | None = None
    limitations: tuple = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "scope", _as_str_tuple("doctor.scope", self.scope))
        items = _check_tuple("doctor.readiness", self.readiness)
        for item in items:
            if not isinstance(item, Readiness):
                raise TypeError("doctor.readiness entries must be Readiness")
        object.__setattr__(self, "readiness", items)
        items = _check_tuple("doctor.findings", self.findings)
        for item in items:
            if not isinstance(item, Finding):
                raise TypeError("doctor.findings entries must be Finding")
        object.__setattr__(self, "findings", items)
        if self.limits is not None and not isinstance(self.limits, ScanLimits):
            raise TypeError("doctor.limits must be ScanLimits or None")
        if self.usage is not None and not isinstance(self.usage, ScanUsage):
            raise TypeError("doctor.usage must be ScanUsage or None")
        items = _check_tuple("doctor.limitations", self.limitations)
        for item in items:
            if not isinstance(item, Reason):
                raise TypeError("doctor.limitations entries must be Reason")
        object.__setattr__(self, "limitations", items)


@dataclass(frozen=True, kw_only=True)
class InitOptions:
    runner: RunnerKind | None
    dry_run: bool
    reveal_command: bool
    children: tuple = ()
    agents: tuple[str, ...] = ()
    from_main: bool = False

    def __post_init__(self) -> None:
        if self.runner is not None:
            object.__setattr__(self, "runner", _check_enum("init.runner", self.runner, RunnerKind))
        for field in ("dry_run", "reveal_command", "from_main"):
            object.__setattr__(self, field, _check_bool(f"init.{field}", getattr(self, field)))
        children = _check_tuple("init.children", self.children)
        for item in children:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                raise TypeError("init.children entries must be path/runner pairs")
            child, runner = item
            _check_str("init.child", child)
            _check_enum("init.child_runner", runner, RunnerKind)
        object.__setattr__(self, "children", tuple((child, _check_enum(
            "init.child_runner", runner, RunnerKind)) for child, runner in children))
        agents = _check_tuple("init.agents", self.agents)
        for agent in agents:
            _check_str("init.agent", agent)
        object.__setattr__(self, "agents", agents)


@dataclass(frozen=True, slots=True)
class ActionRecord:
    """Internal presentation record for one init/config or guidance target.

    Never serialized: ``serialize_init_result`` and the v1 schemas are
    allowlisted and ignore this type. ``target`` is a repository-relative
    display path (or a complete note sentence when ``action`` is ``"note"``).
    """

    target: str
    action: str
    source: str

    def __post_init__(self) -> None:
        _check_str("init.detail.target", self.target)
        if self.action not in _ACTION_RECORD_ACTIONS:
            raise ValueError(
                f"init.detail.action {self.action!r} is not a presentation action")
        if self.source not in ("config", "guidance"):
            raise ValueError(
                f"init.detail.source {self.source!r} must be config or guidance")


_ACTION_RECORD_ACTIONS = frozenset({
    "created", "updated", "already present",
    "would create", "would update", "note",
})


def _check_action_records(name: str, value: object) -> tuple:
    items = _check_tuple(name, value)
    for item in items:
        if not isinstance(item, ActionRecord):
            raise TypeError(f"{name} entries must be ActionRecord")
    return items


def _check_commit_paths(value: object) -> tuple:
    items = _as_str_tuple("init.commit_paths", value)
    for item in items:
        if (not item or item.startswith("/") or "\\" in item
                or item.startswith("./") or "\x00" in item
                or any(part in ("", ".", "..") for part in item.split("/"))):
            raise ValueError(
                "init.commit_paths entries must be repo-relative posix paths")
    return items


@dataclass(frozen=True, kw_only=True)
class InitResult:
    action: InitAction
    target: Path
    exists: bool
    config: ConfigSummary | None
    warnings: tuple = ()
    details: tuple = ()
    commit_paths: tuple = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "action", _check_enum("init.action", self.action, InitAction))
        object.__setattr__(self, "target", _check_path("init.target", self.target))
        object.__setattr__(self, "exists", _check_bool("init.exists", self.exists))
        if (self.action is InitAction.PREVIEW) == self.exists:
            raise ValueError(
                "init.action/exists mismatch: preview needs exists=false, "
                "created/existing need exists=true")
        if self.config is not None and not isinstance(self.config, ConfigSummary):
            raise TypeError("init.config must be ConfigSummary or None")
        items = _check_tuple("init.warnings", self.warnings)
        for item in items:
            if not isinstance(item, Reason):
                raise TypeError("init.warnings entries must be Reason")
        object.__setattr__(self, "warnings", items)
        object.__setattr__(
            self, "details", _check_action_records("init.details", self.details))
        object.__setattr__(
            self, "commit_paths", _check_commit_paths(self.commit_paths))


def select_init_action(*, target_exists: bool, dry_run: bool,
                       created: bool) -> tuple:
    """Frozen init precedence: existing wins even dry-run, then creation, then preview."""
    target_exists = _check_bool("init.target_exists", target_exists)
    dry_run = _check_bool("init.dry_run", dry_run)
    created = _check_bool("init.created", created)
    if target_exists:
        return (InitAction.EXISTING, True)
    if created:
        return (InitAction.CREATED, True)
    if dry_run:
        return (InitAction.PREVIEW, False)
    raise ValueError(
        "absent target without dry-run or creation uses the error "
        "envelope, not a success action")


def serialize_init_result(result: InitResult) -> dict:
    """Explicit allowlisted public init payload; Config never serialized raw."""
    if not isinstance(result, InitResult):
        raise TypeError("serialize_init_result requires InitResult")
    return {
        "action": result.action.value,
        "target": str(result.target),
        "exists": result.exists,
        "warnings": [_reason_dict(item) for item in result.warnings],
        "config": _config_summary_dict(result.config),
        "commit_paths": list(result.commit_paths),
    }


@dataclass(frozen=True, kw_only=True)
class ConfigResolution:
    root: Path
    path: Path | None
    config: Config | None
    monorepo: object | None = None
    provenance: tuple = ()
    warnings: tuple = ()
    problem: Problem | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "root", _check_path("resolution.root", self.root))
        if self.path is not None:
            object.__setattr__(self, "path", _check_path("resolution.path", self.path))
        if self.config is not None and not isinstance(self.config, Config):
            raise TypeError("resolution.config must be Config or None")
        object.__setattr__(self, "provenance", _as_str_tuple("resolution.provenance", self.provenance))
        items = _check_tuple("resolution.warnings", self.warnings)
        for item in items:
            if not isinstance(item, Reason):
                raise TypeError("resolution.warnings entries must be Reason")
        object.__setattr__(self, "warnings", items)
        if self.problem is not None and not isinstance(self.problem, Problem):
            raise TypeError("resolution.problem must be Problem or None")


@dataclass(frozen=True, kw_only=True)
class RegisterPreview:
    root: str
    initialized: bool
    proposed_runner: RunnerKind | None
    commands: tuple = ()
    required_actions: tuple = ()
    warnings: tuple = ()

    def __post_init__(self) -> None:
        _check_str("register.root", self.root)
        object.__setattr__(self, "initialized", _check_bool("register.initialized", self.initialized))
        if self.proposed_runner is not None:
            object.__setattr__(self, "proposed_runner",
                               _check_enum("register.proposed_runner", self.proposed_runner, RunnerKind))
        items = _check_tuple("register.commands", self.commands)
        for item in items:
            if not isinstance(item, CommandSummary):
                raise TypeError("register.commands entries must be CommandSummary")
        object.__setattr__(self, "commands", items)
        actions = _as_str_tuple("register.required_actions", self.required_actions)
        for action in actions:
            if action not in REQUIRED_ACTIONS:
                raise ValueError(f"unknown required action {action!r}")
        object.__setattr__(self, "required_actions", actions)
        items = _check_tuple("register.warnings", self.warnings)
        for item in items:
            if not isinstance(item, Reason):
                raise TypeError("register.warnings entries must be Reason")
        object.__setattr__(self, "warnings", items)


@dataclass(frozen=True, kw_only=True)
class PublishResult:
    committed: bool
    baseline_published: bool
    selection_disabled: bool
    reasons: tuple = ()

    def __post_init__(self) -> None:
        for field in ("committed", "baseline_published", "selection_disabled"):
            object.__setattr__(self, field, _check_bool(f"publish.{field}", getattr(self, field)))
        items = _check_tuple("publish.reasons", self.reasons)
        for item in items:
            if not isinstance(item, Reason):
                raise TypeError("publish.reasons entries must be Reason")
        object.__setattr__(self, "reasons", items)


@dataclass(frozen=True, kw_only=True)
class QuiescenceProof:
    run_id: str
    generation: int
    pgid: int
    checked_at: float
    group_absent: bool
    escaped_survivors: bool

    def __post_init__(self) -> None:
        _check_hex("proof.run_id", self.run_id, 32)
        _check_int("proof.generation", self.generation, lo=0)
        _check_int("proof.pgid", self.pgid, lo=1)
        _check_float("proof.checked_at", self.checked_at, lo=0)
        object.__setattr__(self, "group_absent", _check_bool("proof.group_absent", self.group_absent))
        object.__setattr__(self, "escaped_survivors",
                           _check_bool("proof.escaped_survivors", self.escaped_survivors))


@dataclass(frozen=True, kw_only=True)
class Finalization:
    outcome_id: str | None
    status: Status
    exit_code: int
    source_valid: bool
    committed: bool

    def __post_init__(self) -> None:
        if self.outcome_id is not None:
            _check_str("finalization.outcome_id", self.outcome_id)
        object.__setattr__(self, "status", _check_enum("finalization.status", self.status, Status))
        _check_int("finalization.exit_code", self.exit_code)
        object.__setattr__(self, "source_valid", _check_bool("finalization.source_valid", self.source_valid))
        object.__setattr__(self, "committed", _check_bool("finalization.committed", self.committed))


@dataclass(frozen=True, kw_only=True)
class AdmissionState:
    state: LeaseState
    grant: Grant | None = None
    problem: Problem | None = None
    position: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "state", _check_enum("admission.state", self.state, LeaseState))
        if self.grant is not None and not isinstance(self.grant, Grant):
            raise TypeError("admission.grant must be Grant or None")
        if self.problem is not None and not isinstance(self.problem, Problem):
            raise TypeError("admission.problem must be Problem or None")
        if self.position is not None:
            _check_int("admission.position", self.position, lo=0)


@dataclass(frozen=True, kw_only=True)
class LeaseView:
    run_id: str
    checkout_id: str
    state: LeaseState
    sequence: int
    requested_slots: int
    slots: int
    memory_estimate_mb: int | None
    reserved_memory_mb: int | None
    phase: str
    age_s: float
    queue_wait_s: float
    ownership: str
    fixture: bool
    reasons: tuple = ()

    def __post_init__(self) -> None:
        _check_hex("lease.run_id", self.run_id, 32)
        _check_hex("lease.checkout_id", self.checkout_id, 32)
        object.__setattr__(self, "state", _check_enum("lease.state", self.state, LeaseState))
        _check_int("lease.sequence", self.sequence, lo=0)
        _check_int("lease.requested_slots", self.requested_slots, lo=1, hi=64)
        _check_int("lease.slots", self.slots, lo=0, hi=64)
        for field in ("memory_estimate_mb", "reserved_memory_mb"):
            value = getattr(self, field)
            if value is not None:
                _check_int(f"lease.{field}", value, lo=0)
        _check_str("lease.phase", self.phase)
        _check_float("lease.age_s", self.age_s, lo=0)
        _check_float("lease.queue_wait_s", self.queue_wait_s, lo=0)
        if self.ownership not in ("certain", "uncertain", "gone"):
            raise ValueError("lease.ownership must be certain, uncertain or gone")
        object.__setattr__(self, "fixture", _check_bool("lease.fixture", self.fixture))
        items = _check_tuple("lease.reasons", self.reasons)
        for item in items:
            if not isinstance(item, Reason):
                raise TypeError("lease.reasons entries must be Reason")
        object.__setattr__(self, "reasons", items)


@dataclass(frozen=True, kw_only=True)
class ControlFrame:
    protocol: int
    run_id: str
    nonce: str
    kind: str
    payload: dict

    def __post_init__(self) -> None:
        if (not _is_int(self.protocol)
                or self.protocol != GUARD_PROTOCOL_VERSION):
            raise ValueError("control protocol must be 2")
        _check_hex("control.run_id", self.run_id, 32)
        _check_hex("control.nonce", self.nonce, 64)
        if not _is_known(self.kind, CONTROL_KINDS):
            raise ValueError("control.kind is not a guard kind")
        if not isinstance(self.payload, dict):
            raise TypeError("control.payload must be a dict")
        _require_frame_keys(self.kind, self.payload)
        object.__setattr__(self, "payload", dict(self.payload))


def _require_frame_keys(kind: str, payload: dict) -> None:
    required = {
        "cancel": ("signal",),
        "parent-closing": (),
        "registered": ("guard",),
        "phase": ("phase", "attempt_id"),
        "runner-facts": ("attempt_id", "phase", "raw_exit_code",
                         "report_name", "problem"),
        "draining": ("provisional_artifact_id",),
        "attempt-ready": ("attempt_id", "previous_attempt_id", "generation",
                          "gate_token", "deadline_monotonic"),
        "attempt-decision": ("attempt_id", "generation", "gate_token",
                             "action", "reason"),
    }[kind]
    for key in required:
        if key not in payload:
            raise ValueError(f"control frame {kind!r} requires {key!r}")
    for key in payload:
        if key not in required:
            raise ValueError(
                f"control frame {kind!r} carries an unknown field")
    if kind == "cancel" and payload["signal"] not in (2, 15):
        raise ValueError("cancel signal must be 2 or 15")
    if kind == "registered":
        guard = payload["guard"]
        if not isinstance(guard, dict):
            raise TypeError("registered guard must be an object")
        for key in ("pid", "birth", "uid", "pgid"):
            if key not in guard:
                raise ValueError(f"registered guard requires {key!r}")
        for key in guard:
            if key not in ("pid", "birth", "uid", "pgid"):
                raise ValueError(
                    "registered guard carries an unknown field")
        _check_int("registered.guard.pid", guard["pid"], lo=1)
        _check_float("registered.guard.birth", guard["birth"], lo=0)
        _check_int("registered.guard.uid", guard["uid"], lo=0)
        _check_int("registered.guard.pgid", guard["pgid"], lo=1)
    if kind == "phase":
        if payload["phase"] not in ("setup", "discovery", "execution",
                                    "finalization"):
            raise ValueError("phase payload has an unknown phase")
        if payload["attempt_id"] is not None and not isinstance(
                payload["attempt_id"], str):
            raise TypeError("phase attempt_id must be a string or null")
    if kind == "runner-facts":
        if not isinstance(payload["attempt_id"], str):
            raise TypeError("runner-facts attempt_id must be a string")
        if payload["phase"] not in ("setup", "execution"):
            raise ValueError("runner-facts phase must be setup or execution")
        for key in ("raw_exit_code",):
            if payload[key] is not None and not _is_int(payload[key]):
                raise TypeError(f"runner-facts {key} must be an integer or null")
        if payload["report_name"] is not None and not isinstance(
                payload["report_name"], str):
            raise TypeError("runner-facts report_name must be a string or null")
        if payload["problem"] is not None and not isinstance(
                payload["problem"], dict):
            raise TypeError("runner-facts problem must be an object or null")
        if isinstance(payload["problem"], dict):
            for key in payload["problem"]:
                if key not in ("code", "message", "phase", "retryable"):
                    raise ValueError(
                        "runner-facts problem carries an unknown field")
    if kind == "draining" and payload["provisional_artifact_id"] is not None:
        if not isinstance(payload["provisional_artifact_id"], str):
            raise TypeError(
                "draining provisional_artifact_id must be a string or null")
    if kind in ("attempt-ready", "attempt-decision"):
        attempt_id = payload["attempt_id"]
        if not isinstance(attempt_id, str):
            raise TypeError(f"{kind} attempt_id must be a string")
        if not ATTEMPT_ID_PATTERN.fullmatch(attempt_id):
            raise ValueError(f"{kind} attempt_id must match a001-a010")
        _check_int(f"{kind}.generation", payload["generation"], lo=0)
        _check_hex(f"{kind}.gate_token", payload["gate_token"], 32)
    if kind == "attempt-ready":
        previous = payload["previous_attempt_id"]
        if previous is not None:
            if not isinstance(previous, str):
                raise TypeError(
                    "attempt-ready previous_attempt_id must be a string or null")
            if not ATTEMPT_ID_PATTERN.fullmatch(previous):
                raise ValueError(
                    "attempt-ready previous_attempt_id must match a001-a010")
        _check_float("attempt-ready.deadline_monotonic",
                     payload["deadline_monotonic"], lo=0)
    if kind == "attempt-decision":
        action = payload["action"]
        reason = payload["reason"]
        if action not in ("continue", "stop"):
            raise ValueError("attempt-decision action must be continue or stop")
        if action == "continue" and reason is not None:
            raise ValueError("attempt-decision continue reason must be null")
        if action == "stop" and reason not in ATTEMPT_DECISION_STOP_REASONS:
            raise ValueError("attempt-decision stop reason is invalid")


COMPOUND_TIMEOUT_SOURCES = frozenset({"cli", "config", "history", "estimate", "default"})


@dataclass(frozen=True, kw_only=True)
class LaunchManifest:
    protocol: int
    domain: DomainPaths
    grant: Grant
    setup: PreparedRun | None
    attempts: tuple
    attempt_ids: tuple
    setup_timeout_s: float
    attempt_timeout_s: float | None = None
    compound_timeout_s: float | None = None
    compound_timeout_source: str | None = None
    stall_timeout_s: float | None = None
    attempt_decision_timeout_s: float = DEFAULT_ATTEMPT_DECISION_TIMEOUT_S
    # True only for ``ptest exclusive``: a cancel then also stops the
    # command's descendants outside the guard's process group. Encoded only
    # when True, so every other manifest stays byte-identical.
    exclusive: bool = False

    def __post_init__(self) -> None:
        if (not _is_int(self.protocol)
                or self.protocol != GUARD_PROTOCOL_VERSION):
            raise ValueError("manifest protocol must be 2")
        if not isinstance(self.domain, DomainPaths):
            raise TypeError("manifest.domain must be DomainPaths")
        if not isinstance(self.grant, Grant):
            raise TypeError("manifest.grant must be Grant")
        if self.setup is not None and not isinstance(self.setup, PreparedRun):
            raise TypeError("manifest.setup must be PreparedRun or None")
        attempts = _check_tuple("manifest.attempts", self.attempts)
        if not 1 <= len(attempts) <= 10:
            raise ValueError("manifest.attempts must hold 1-10 entries")
        for item in attempts:
            if not isinstance(item, PreparedRun):
                raise TypeError("manifest.attempts entries must be PreparedRun")
        object.__setattr__(self, "attempts", attempts)
        attempt_ids = _as_str_tuple("manifest.attempt_ids", self.attempt_ids)
        if len(attempt_ids) != len(attempts):
            raise ValueError("manifest.attempt_ids must match attempts in length")
        expected_ids = tuple(
            f"a{index:03d}" for index in range(1, len(attempts) + 1))
        if attempt_ids != expected_ids:
            raise ValueError(
                "manifest.attempt_ids must be distinct and contiguous from a001")
        object.__setattr__(self, "attempt_ids", attempt_ids)
        object.__setattr__(self, "setup_timeout_s",
                           _check_float("manifest.setup_timeout_s", self.setup_timeout_s, lo=0.1))
        for field in ("attempt_timeout_s", "compound_timeout_s"):
            value = getattr(self, field)
            if value is not None:
                object.__setattr__(self, field, _check_float(f"manifest.{field}", value, lo=0.1))
        if (self.compound_timeout_source is not None
                and self.compound_timeout_source not in COMPOUND_TIMEOUT_SOURCES):
            raise ValueError("manifest.compound_timeout_source must be a known deadline source")
        if self.stall_timeout_s is not None:
            object.__setattr__(self, "stall_timeout_s", _check_float(
                "manifest.stall_timeout_s", self.stall_timeout_s,
                lo=0.1, hi=MAX_STALL_TIMEOUT_S))
        object.__setattr__(self, "attempt_decision_timeout_s", _check_float(
            "manifest.attempt_decision_timeout_s",
            self.attempt_decision_timeout_s,
            lo=1.0, hi=MAX_ATTEMPT_DECISION_TIMEOUT_S))
        _check_bool("manifest.exclusive", self.exclusive)


@dataclass(frozen=True, kw_only=True)
class PublicDocument:
    kind: str
    ptest_version: str
    domain: dict | None
    data: dict | None
    error: Problem | None
    next_action: NextAction | None = None

    def __post_init__(self) -> None:
        if self.kind not in PUBLIC_KINDS:
            raise ValueError(f"document kind {self.kind!r} is not public")
        if self.next_action is not None:
            if not isinstance(self.next_action, NextAction):
                raise TypeError("document.next_action must be NextAction or None")
            if self.kind != "run":
                raise ValueError("next_action is carried by run documents only")
        _check_str("document.ptest_version", self.ptest_version)
        if self.domain is not None and not isinstance(self.domain, dict):
            raise TypeError("document.domain must be a dict or None")
        if self.data is not None and not isinstance(self.data, dict):
            raise TypeError("document.data must be a dict or None")
        if self.error is not None and not isinstance(self.error, Problem):
            raise TypeError("document.error must be Problem or None")
        if self.error is not None and self.data is not None:
            raise ValueError("error documents carry a null payload")


def encode_public_document(kind: str, data: dict | None, *,
                           error: Problem | None = None,
                           domain: dict | None = None,
                           next_action: NextAction | None = None) -> bytes:
    """Serialize one public JSON document with explicit allowlisted fields.

    Success payloads run through the same validate-then-project authority
    the consumer uses, so the first emitted bytes already carry exactly the
    descriptor field set; additive unknowns (including argv/env-like keys)
    are dropped, never published. Invalid payload content raises Problem.
    """
    if kind not in PUBLIC_KINDS:
        raise ValueError(f"unknown public kind {kind!r}")
    if error is not None and not isinstance(error, Problem):
        raise TypeError("error must be Problem or None")
    if error is not None and data is not None:
        raise ValueError("error documents carry a null payload")
    if next_action is not None:
        if not isinstance(next_action, NextAction):
            raise TypeError("next_action must be NextAction or None")
        if kind != "run":
            raise ValueError("next_action is carried by run documents only")
    domain = _validate_domain(domain)
    if error is None:
        if not isinstance(data, dict):
            raise TypeError("data must be a dict for success documents")
        _PAYLOAD_VALIDATORS[kind](data)
        data = _PROJECTORS[kind](data)
    envelope = {
        "schema_version": SCHEMA_VERSION,
        "kind": kind,
        "ptest_version": PTEST_VERSION,
        "domain": domain,
        "data": data,
        "error": None if error is None else {
            "code": error.code,
            "message": error.message,
            "phase": error.phase,
            "retryable": error.retryable,
        },
    }
    if next_action is not None:
        envelope["next_action"] = next_action_dict(next_action)
    return (json.dumps(envelope, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _invalid(code: str, message: str) -> Problem:
    return Problem(code=code, message=message, phase="contracts", retryable=False)


def _need_str(data: dict, name: str, *, allow_none: bool = False,
              allow_empty: bool = False):
    if name not in data:
        raise _invalid("report-invalid", f"missing required field {name!r}")
    value = data[name]
    if allow_none and value is None:
        return None
    if not isinstance(value, str) or (not allow_empty and not value):
        raise _invalid("report-invalid", f"field {name!r} must be a nonempty string")
    return value


def _need_int(data: dict, name: str, *, allow_none: bool = False):
    if name not in data:
        raise _invalid("report-invalid", f"missing required field {name!r}")
    value = data[name]
    if allow_none and value is None:
        return None
    if not _is_int(value):
        raise _invalid("report-invalid", f"field {name!r} must be an integer")
    return value


def _need_bool(data: dict, name: str):
    if name not in data:
        raise _invalid("report-invalid", f"missing required field {name!r}")
    value = data[name]
    if not isinstance(value, bool):
        raise _invalid("report-invalid", f"field {name!r} must be a boolean")
    return value


def _need_list(data: dict, name: str) -> list:
    if name not in data:
        raise _invalid("report-invalid", f"missing required field {name!r}")
    value = data[name]
    if not isinstance(value, list):
        raise _invalid("report-invalid", f"field {name!r} must be a list")
    return value


def _check_reason_dict(item: object) -> None:
    if not isinstance(item, dict):
        raise _invalid("report-invalid", "reason entries must be objects")
    for key in ("code", "message", "paths"):
        if key not in item:
            raise _invalid("report-invalid", f"reason is missing {key!r}")
    for key in item:
        if key not in ("code", "message", "paths"):
            raise _invalid("report-invalid",
                           "reason carries an unknown field")
    if not isinstance(item["code"], str) or not item["code"]:
        raise _invalid("report-invalid", "reason.code must be a nonempty string")
    if item["code"] not in REASON_CODES:
        raise _invalid("report-invalid", "reason.code is unknown")
    if not isinstance(item["message"], str):
        raise _invalid("report-invalid", "reason.message must be a string")
    if not isinstance(item["paths"], list) or any(
            not isinstance(path, str) for path in item["paths"]):
        raise _invalid("report-invalid", "reason.paths must be a string list")


def _check_required_keys(item: object, allowed: frozenset, ctx: str) -> dict:
    """Require every known field; additive unknowns are dropped by projection."""
    if not isinstance(item, dict):
        raise _invalid("report-invalid", f"{ctx} must be an object")
    for key in allowed:
        if key not in item:
            raise _invalid("report-invalid", f"{ctx} is missing {key!r}")
    return item


def _check_str_list(value: object, ctx: str) -> list:
    if not isinstance(value, list) or any(not isinstance(entry, str) for entry in value):
        raise _invalid("report-invalid", f"{ctx} must be a string list")
    return value


def _check_number_field(item: dict, name: str, ctx: str, *,
                        allow_none: bool = False, lo: float | None = None):
    value = item[name]
    if allow_none and value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid("report-invalid", f"{ctx} field {name!r} must be a number")
    result = float(value)
    if not math.isfinite(result):
        raise _invalid("report-invalid", f"{ctx} field {name!r} must be finite")
    if lo is not None and result < lo:
        raise _invalid("report-invalid", f"{ctx} field {name!r} is out of range")
    return value


def _check_int_field(item: dict, name: str, ctx: str, *,
                     allow_none: bool = False, lo: int | None = None,
                     hi: int | None = None):
    value = item[name]
    if allow_none and value is None:
        return None
    if not _is_int(value):
        raise _invalid("report-invalid", f"{ctx} field {name!r} must be an integer")
    if lo is not None and value < lo:
        raise _invalid("report-invalid", f"{ctx} field {name!r} is out of range")
    if hi is not None and value > hi:
        raise _invalid("report-invalid", f"{ctx} field {name!r} is out of range")
    return value


def _check_hex_field(item: dict, name: str, ctx: str, length: int, *,
                     allow_none: bool = False):
    value = item[name]
    if allow_none and value is None:
        return None
    if (not isinstance(value, str) or len(value) != length
            or any(char not in HEX_LOWER for char in value)):
        raise _invalid("report-invalid", f"{ctx} field {name!r} must be hex")
    return value


_COMMAND_FIELDS = frozenset({
    "kind", "mode", "argument_count", "generated_options", "workers",
    "provenance",
})


def _is_known(value: object, allowed: frozenset) -> bool:
    """Closed-enum membership that maps unhashable input to unknown."""
    return isinstance(value, str) and value in allowed


def _check_command_dict(item: object, ctx: str = "run.command") -> None:
    _check_required_keys(item, _COMMAND_FIELDS, ctx)
    if not _is_known(item["kind"],
                     frozenset(entry.value for entry in RunnerKind)):
        raise _invalid("report-invalid", f"{ctx} has an unknown kind")
    if not _is_known(item["mode"],
                     frozenset(entry.value for entry in Mode)):
        raise _invalid("report-invalid", f"{ctx} has an unknown mode")
    _check_int_field(item, "argument_count", ctx, lo=0)
    _check_str_list(item["generated_options"], f"{ctx}.generated_options")
    _check_int_field(item, "workers", ctx, allow_none=True, lo=1, hi=64)
    _check_str_list(item["provenance"], f"{ctx}.provenance")


_CAPABILITY_FIELDS = frozenset({
    "execution", "selection", "lifecycle", "limitations",
})


def _check_capability_dict(value: object) -> None:
    if value is None:
        return
    _check_required_keys(value, _CAPABILITY_FIELDS, "where.capability")
    if not _is_known(value["execution"],
                     frozenset(entry.value for entry in ExecutionTier)):
        raise _invalid("report-invalid", "where.capability has an unknown tier")
    if not isinstance(value["selection"], bool):
        raise _invalid("report-invalid", "where.capability.selection must be boolean")
    if value["lifecycle"] != "cooperative-process-group":
        raise _invalid("report-invalid", "where.capability has an unknown lifecycle")
    if not isinstance(value["limitations"], list):
        raise _invalid("report-invalid", "where.capability.limitations must be a list")
    for entry in value["limitations"]:
        _check_reason_dict(entry)


_COUNTS_FIELDS = frozenset({
    "collected", "executed", "passed", "failed", "skipped", "unknown",
})


def _check_counts_dict(value: object) -> None:
    if value is None:
        return
    _check_required_keys(value, _COUNTS_FIELDS, "run.counts")
    for name in ("collected", "executed", "passed", "failed", "skipped",
                 "unknown"):
        _check_int_field(value, name, "run.counts", allow_none=True, lo=0)


_TIMINGS_FIELDS = frozenset({
    "queue", "setup", "collection", "execution", "finalization",
})


def _check_timings_dict(value: object, ctx: str = "run.timings") -> None:
    if value is None:
        return
    _check_required_keys(value, _TIMINGS_FIELDS, ctx)
    for name in ("queue", "setup", "collection", "execution", "finalization"):
        _check_number_field(value, name, ctx, allow_none=True, lo=0)


_ATTEMPT_FIELDS = frozenset({
    "attempt_id", "phase", "status", "raw_exit_code", "final_exit_code",
    "source_valid", "inventory_complete", "timings",
})


def _check_attempt_dict(item: object) -> None:
    _check_required_keys(item, _ATTEMPT_FIELDS, "run.attempts entry")
    _check_str_list([item["attempt_id"]], "run.attempts entry.attempt_id")
    if not ATTEMPT_ID_PATTERN.fullmatch(item["attempt_id"]):
        raise _invalid("report-invalid", "run.attempts entry has a bad attempt_id")
    if not _is_known(item["phase"], RUN_PHASES):
        raise _invalid("report-invalid", "run.attempts entry has an unknown phase")
    if not _is_known(item["status"],
                     frozenset(entry.value for entry in Status)):
        raise _invalid("report-invalid", "run.attempts entry has an unknown status")
    _check_int_field(item, "raw_exit_code", "run.attempts entry", allow_none=True)
    _check_int_field(item, "final_exit_code", "run.attempts entry", allow_none=True)
    for name in ("source_valid", "inventory_complete"):
        if not isinstance(item[name], bool):
            raise _invalid(
                "report-invalid",
                f"run.attempts entry field {name!r} must be boolean")
    if "timings" not in item:
        raise _invalid("report-invalid", "run.attempts entry is missing 'timings'")
    _check_timings_dict(item["timings"], "run.attempts entry.timings")


_READINESS_FIELDS = frozenset({"area", "state", "reasons"})


def _check_readiness_dict(item: object) -> None:
    _check_required_keys(item, _READINESS_FIELDS, "doctor.readiness entry")
    if not _is_known(item["area"], READINESS_AREAS):
        raise _invalid("report-invalid", "doctor.readiness entry has an unknown area")
    if not _is_known(item["state"], READINESS_STATES):
        raise _invalid("report-invalid", "doctor.readiness entry has an unknown state")
    if not isinstance(item["reasons"], list):
        raise _invalid("report-invalid", "doctor.readiness entry reasons must be a list")
    for entry in item["reasons"]:
        _check_reason_dict(entry)


_FINDING_FIELDS = frozenset({
    "code", "severity", "confidence", "path", "line", "evidence_type",
    "consequence", "remediation", "verification",
})


def _check_finding_dict(item: object) -> None:
    _check_required_keys(item, _FINDING_FIELDS, "doctor.findings entry")
    if not _is_known(item["code"], FINDING_CODES):
        raise _invalid("report-invalid", "doctor.findings entry has an unknown code")
    if item["severity"] not in ("low", "medium", "high"):
        raise _invalid("report-invalid", "doctor.findings entry has a bad severity")
    if item["confidence"] not in ("low", "medium", "high"):
        raise _invalid("report-invalid", "doctor.findings entry has a bad confidence")
    if item["path"] is not None and not isinstance(item["path"], str):
        raise _invalid("report-invalid", "doctor.findings entry path must be str/null")
    _check_int_field(item, "line", "doctor.findings entry", allow_none=True, lo=1)
    for name in ("evidence_type", "consequence", "remediation", "verification"):
        if not isinstance(item[name], str):
            raise _invalid(
                "report-invalid",
                f"doctor.findings entry field {name!r} must be a string")


_LEASE_FIELDS = frozenset({
    "run_id", "checkout_id", "state", "sequence", "requested_slots", "slots",
    "memory_estimate_mb", "reserved_memory_mb", "phase", "age_s",
    "queue_wait_s", "ownership", "fixture", "reasons",
})


def _check_lease_dict(item: object, ctx: str) -> None:
    _check_required_keys(item, _LEASE_FIELDS, ctx)
    _check_hex_field(item, "run_id", ctx, 32)
    _check_hex_field(item, "checkout_id", ctx, 32)
    if not _is_known(item["state"],
                     frozenset(entry.value for entry in LeaseState)):
        raise _invalid("report-invalid", f"{ctx} has an unknown state")
    _check_int_field(item, "sequence", ctx, lo=0)
    _check_int_field(item, "requested_slots", ctx, lo=1, hi=64)
    _check_int_field(item, "slots", ctx, lo=0, hi=64)
    _check_int_field(item, "memory_estimate_mb", ctx, allow_none=True, lo=0)
    _check_int_field(item, "reserved_memory_mb", ctx, allow_none=True, lo=0)
    if not isinstance(item["phase"], str) or not item["phase"]:
        raise _invalid("report-invalid", f"{ctx} phase must be a nonempty string")
    _check_number_field(item, "age_s", ctx, lo=0)
    _check_number_field(item, "queue_wait_s", ctx, lo=0)
    if item["ownership"] not in ("certain", "uncertain", "gone"):
        raise _invalid("report-invalid", f"{ctx} has an unknown ownership")
    if not isinstance(item["fixture"], bool):
        raise _invalid("report-invalid", f"{ctx} fixture must be boolean")
    if not isinstance(item["reasons"], list):
        raise _invalid("report-invalid", f"{ctx} reasons must be a list")
    for entry in item["reasons"]:
        _check_reason_dict(entry)


_OBLIGATION_FIELDS = frozenset({
    "file", "test_id", "sequence", "source_digest", "compatibility", "reason",
})


def _check_obligation_dict(item: object) -> None:
    _check_required_keys(item, _OBLIGATION_FIELDS, "history.obligations entry")
    if item["file"] is not None and not isinstance(item["file"], str):
        raise _invalid("report-invalid", "history.obligations entry file bad")
    if item["test_id"] is not None and not isinstance(item["test_id"], str):
        raise _invalid("report-invalid", "history.obligations entry test_id bad")
    _check_int_field(item, "sequence", "history.obligations entry", lo=0)
    _check_hex_field(item, "source_digest", "history.obligations entry", 64,
                     allow_none=True)
    if item["compatibility"] is not None and not isinstance(
            item["compatibility"], str):
        raise _invalid("report-invalid", "history.obligations entry compat bad")
    if not isinstance(item["reason"], str):
        raise _invalid("report-invalid", "history.obligations entry reason bad")


_SCAN_LIMITS_FIELDS = frozenset({
    "entries", "files", "file_bytes", "total_bytes", "findings",
    "output_bytes", "elapsed_s", "depth", "ast_nodes",
})


def _check_scan_limits_dict(item: object) -> None:
    _check_required_keys(item, _SCAN_LIMITS_FIELDS, "doctor.limits")
    for name in ("entries", "files", "file_bytes", "total_bytes", "findings",
                 "output_bytes", "depth", "ast_nodes"):
        _check_int_field(item, name, "doctor.limits", lo=0)
    _check_number_field(item, "elapsed_s", "doctor.limits", lo=0)


_SCAN_USAGE_FIELDS = frozenset({
    "entries", "files", "file_bytes", "total_bytes", "findings",
    "output_bytes", "elapsed_s", "skipped", "truncated",
})


def _check_scan_usage_dict(item: object) -> None:
    _check_required_keys(item, _SCAN_USAGE_FIELDS, "doctor.usage")
    for name in ("entries", "files", "file_bytes", "total_bytes", "findings",
                 "output_bytes", "skipped"):
        _check_int_field(item, name, "doctor.usage", lo=0)
    _check_number_field(item, "elapsed_s", "doctor.usage", lo=0)
    if not isinstance(item["truncated"], bool):
        raise _invalid("report-invalid", "doctor.usage truncated must be boolean")


_CONFIG_SUMMARY_FIELDS = frozenset({
    "project_id", "runner_kind", "workers", "commands",
    "setup_configured", "setup_network", "setup_lifecycle_scripts",
    "selection_enabled", "closed_inputs",
})


def _check_config_summary_dict(value: object, ctx: str) -> None:
    if value is None:
        return
    _check_required_keys(value, _CONFIG_SUMMARY_FIELDS, ctx)
    _check_hex_field(value, "project_id", ctx, 32)
    if not _is_known(value["runner_kind"],
                     frozenset(item.value for item in RunnerKind)):
        raise _invalid("report-invalid", f"{ctx} has an unknown runner_kind")
    _check_int_field(value, "workers", ctx, lo=1, hi=64)
    commands = value["commands"]
    if not isinstance(commands, list) or len(commands) != 2:
        raise _invalid(
            "report-invalid", f"{ctx}.commands must hold scoped then full")
    _check_command_dict(commands[0], f"{ctx}.commands[0]")
    _check_command_dict(commands[1], f"{ctx}.commands[1]")
    if commands[0]["mode"] != "scoped" or commands[1]["mode"] != "full":
        raise _invalid(
            "report-invalid", f"{ctx}.commands must be scoped then full")
    if (commands[0]["kind"] != value["runner_kind"]
            or commands[1]["kind"] != value["runner_kind"]):
        raise _invalid(
            "report-invalid", f"{ctx}.commands must match runner_kind")
    for name in ("setup_configured", "setup_network",
                 "setup_lifecycle_scripts", "selection_enabled",
                 "closed_inputs"):
        if not isinstance(value[name], bool):
            raise _invalid(
                "report-invalid", f"{ctx} field {name!r} must be boolean")


_EFFECTIVE_LIMITS_FIELDS = frozenset({
    "max_slots", "max_jobs", "memory_mb", "repo_workers",
})


def _check_effective_limits_dict(value: object, ctx: str) -> None:
    _check_required_keys(value, _EFFECTIVE_LIMITS_FIELDS, ctx)
    _check_int_field(value, "max_slots", ctx, allow_none=True, lo=1, hi=64)
    _check_int_field(value, "max_jobs", ctx, allow_none=True, lo=1, hi=64)
    if (value["max_slots"] is None) != (value["max_jobs"] is None):
        raise _invalid(
            "report-invalid", f"{ctx} slot/job unknowns must pair")
    if (value["max_slots"] is not None and value["max_jobs"] is not None
            and value["max_jobs"] > value["max_slots"]):
        raise _invalid(
            "report-invalid", f"{ctx} max_jobs exceeds max_slots")
    _check_int_field(value, "memory_mb", ctx, allow_none=True,
                     lo=64, hi=1048576)
    _check_int_field(value, "repo_workers", ctx, allow_none=True,
                     lo=1, hi=64)


def _check_closed(data: dict, name: str, allowed: frozenset,
                  *, allow_none: bool = False):
    value = _need_str(data, name, allow_none=allow_none, allow_empty=True)
    if value is None:
        return None
    if value not in allowed:
        raise _invalid("report-invalid",
                       f"field {name!r} has an unknown value")
    return value


def _validate_run_payload(data: dict) -> None:
    for name in ("run_id", "project_id", "checkout_id"):
        _need_str(data, name)
        _check_hex_field(data, name, "run", 32)
    for name in ("started_at", "finished_at"):
        _need_str(data, name)
    _check_closed(data, "mode", frozenset(item.value for item in Mode))
    _check_closed(data, "status", frozenset(item.value for item in Status))
    _check_closed(data, "phase", RUN_PHASES)
    if "plan" not in data or not isinstance(data["plan"], dict):
        raise _invalid("report-invalid", "run.plan must be an object")
    _validate_plan_payload(data["plan"])
    if "command" not in data or not isinstance(data["command"], dict):
        raise _invalid("report-invalid", "run.command must be an object")
    _check_command_dict(data["command"])
    _need_int(data, "exit_code")
    _check_closed(data, "exit_origin", EXIT_ORIGINS)
    for name in ("granted_workers", "memory_estimate_mb", "reserved_memory_mb",
                 "runner_exit_code", "signal"):
        _need_int(data, name, allow_none=True)
    _check_int_field(data, "granted_workers", "run", allow_none=True,
                     lo=1, hi=64)
    _check_int_field(data, "memory_estimate_mb", "run", allow_none=True,
                     lo=0)
    _check_int_field(data, "reserved_memory_mb", "run", allow_none=True,
                     lo=0)
    for name in ("source_valid", "full_gate_eligible", "baseline_published"):
        _need_bool(data, name)
    for name in ("counts", "timings"):
        if name not in data:
            raise _invalid("report-invalid", f"missing required field {name!r}")
    _need_str(data, "artifact_id", allow_none=True)
    _check_counts_dict(data["counts"])
    _check_timings_dict(data["timings"])
    attempts = _need_list(data, "attempts")
    for attempt in attempts:
        _check_attempt_dict(attempt)
    for name in ("reasons", "limitations"):
        for item in _need_list(data, name):
            _check_reason_dict(item)
    if data.get("selection") is not None:
        _validate_selection_payload(data["selection"])


_SELECTION_KEYS = frozenset({
    "engine", "iteration", "run_now", "deferred", "full_reason",
    "deferred_reasons", "deferred_files", "deferred_files_truncated",
    "observers", "gate"})
_SELECTION_OBSERVER_KEYS = frozenset({"promoted", "deferred", "fingerprint"})
_SELECTION_GATE_KEYS = frozenset({
    "previously_deferred", "failed", "observers_learned",
    "observers_evicted", "unlearned", "demoted"})


def _exact_keys(item: object, keys: frozenset, ctx: str) -> dict:
    if not isinstance(item, dict):
        raise _invalid("report-invalid", f"{ctx} must be an object")
    if set(item) != keys:
        raise _invalid("report-invalid", f"{ctx} has the wrong field set")
    return item


def _validate_selection_payload(block: object) -> None:
    """R34: an object with exactly the documented keys, or null."""
    block = _exact_keys(block, _SELECTION_KEYS, "run.selection")
    _check_closed(block, "engine", SELECTION_ENGINES, allow_none=True)
    _need_bool(block, "iteration")
    for name in ("run_now", "deferred"):
        _need_int(block, name, allow_none=True)
        _check_int_field(block, name, "run.selection", allow_none=True, lo=0)
    _need_str(block, "full_reason", allow_none=True)
    reasons = _need_list(block, "deferred_reasons")
    if len(reasons) > SELECTION_JSON_MAX_REASONS:
        raise _invalid("report-invalid", "run.selection has too many reasons")
    for item in reasons:
        item = _exact_keys(item, frozenset({"code", "tests", "paths"}),
                           "run.selection.deferred_reasons entry")
        _check_closed(item, "code", frozenset(SELECTION_T2_CODES))
        _need_int(item, "tests")
        _check_int_field(item, "tests", "run.selection reason", lo=0)
        paths = _check_str_list(item["paths"], "run.selection reason paths")
        if len(paths) > SELECTION_JSON_MAX_REASON_PATHS:
            raise _invalid("report-invalid", "run.selection reason has too many paths")
    files = _need_list(block, "deferred_files")
    if len(files) > SELECTION_JSON_MAX_FILES:
        raise _invalid("report-invalid", "run.selection has too many files")
    for item in files:
        item = _exact_keys(item, frozenset({"file", "tests"}),
                           "run.selection.deferred_files entry")
        _need_str(item, "file")
        _need_int(item, "tests")
        _check_int_field(item, "tests", "run.selection file", lo=0)
    _need_bool(block, "deferred_files_truncated")
    observers = _exact_keys(block["observers"], _SELECTION_OBSERVER_KEYS,
                            "run.selection.observers")
    for name in ("promoted", "deferred"):
        _need_int(observers, name)
        _check_int_field(observers, name, "run.selection.observers", lo=0)
    _check_closed(observers, "fingerprint", SELECTION_FINGERPRINT_OUTCOMES,
                  allow_none=True)
    if block["gate"] is not None:
        gate = _exact_keys(block["gate"], _SELECTION_GATE_KEYS,
                           "run.selection.gate")
        for name in _SELECTION_GATE_KEYS:
            _need_int(gate, name)
            _check_int_field(gate, name, "run.selection.gate", lo=0)


def _validate_plan_payload(data: dict) -> None:
    _check_closed(data, "mode", frozenset(item.value for item in Mode))
    execution = data.get("execution")
    if execution not in ("full", "selected", "scoped", "none"):
        raise _invalid("report-invalid", "plan.execution has an unknown value")
    files = _need_list(data, "files")
    if any(not isinstance(item, str) for item in files):
        raise _invalid("report-invalid", "plan.files must be a string list")
    for item in _need_list(data, "reasons"):
        _check_reason_dict(item)
    for name in ("input_digest", "compatibility", "baseline_run_id"):
        if name not in data:
            raise _invalid("report-invalid", f"missing required field {name!r}")
        if data[name] is not None and not isinstance(data[name], str):
            raise _invalid("report-invalid", f"plan field {name!r} must be str/null")
    _need_bool(data, "static_preview")


def _validate_where_payload(data: dict) -> None:
    _need_str(data, "root")
    if "config_path" not in data:
        raise _invalid("report-invalid", "missing required field 'config_path'")
    if data["config_path"] is not None and not isinstance(data["config_path"], str):
        raise _invalid("report-invalid", "where.config_path must be a string or null")
    _need_bool(data, "initialized")
    _check_closed(data, "runner_kind", frozenset(item.value for item in RunnerKind),
                  allow_none=True)
    if "capability" not in data:
        raise _invalid("report-invalid", "missing required field 'capability'")
    _check_capability_dict(data["capability"])
    for entry in _need_list(data, "commands"):
        _check_command_dict(entry, "where.commands entry")
    if "effective_limits" not in data or not isinstance(
            data["effective_limits"], dict):
        raise _invalid("report-invalid", "where.effective_limits must be an object")
    _check_effective_limits_dict(
        data["effective_limits"], "where.effective_limits")
    _check_str_list(_need_list(data, "provenance"), "where.provenance")
    for item in _need_list(data, "warnings"):
        _check_reason_dict(item)
    if data.get("domain_root") is not None and not isinstance(
            data["domain_root"], str):
        raise _invalid("report-invalid", "where.domain_root must be a string or null")
    if "domain_from_env" in data and not isinstance(
            data["domain_from_env"], bool):
        raise _invalid("report-invalid", "where.domain_from_env must be a boolean")


def _validate_status_payload(data: dict) -> None:
    if "effective_limits" not in data or not isinstance(
            data["effective_limits"], dict):
        raise _invalid("report-invalid", "status.effective_limits must be an object")
    _check_effective_limits_dict(
        data["effective_limits"], "status.effective_limits")
    for entry in _need_list(data, "queued"):
        _check_lease_dict(entry, "status.queued entry")
    for entry in _need_list(data, "active"):
        _check_lease_dict(entry, "status.active entry")
    if data.get("domain_root") is not None and not isinstance(
            data["domain_root"], str):
        raise _invalid("report-invalid", "status.domain_root must be a string or null")
    if "domain_from_env" in data and not isinstance(
            data["domain_from_env"], bool):
        raise _invalid("report-invalid", "status.domain_from_env must be a boolean")


def _validate_history_payload(data: dict) -> None:
    for entry in _need_list(data, "summaries"):
        if not isinstance(entry, dict):
            raise _invalid(
                "report-invalid", "history.summaries entries must be objects")
        _validate_run_payload(entry)
    for entry in _need_list(data, "obligations"):
        _check_obligation_dict(entry)


def _validate_init_payload(data: dict) -> None:
    if not _is_known(data.get("action"), _INIT_ACTIONS):
        raise _invalid("report-invalid", "init.action is unknown")
    _need_str(data, "target")
    _need_bool(data, "exists")
    if (data["action"] == "preview") == data["exists"]:
        raise _invalid("report-invalid", "init.action/exists mismatch")
    for item in _need_list(data, "warnings"):
        _check_reason_dict(item)
    if "config" not in data:
        raise _invalid("report-invalid", "missing required field 'config'")
    _check_config_summary_dict(data["config"], "init.config")
    if "commit_paths" in data:
        _check_str_list(_need_list(data, "commit_paths"), "init.commit_paths")


def _validate_doctor_payload(data: dict) -> None:
    _check_str_list(_need_list(data, "scope"), "doctor.scope")
    for entry in _need_list(data, "readiness"):
        _check_readiness_dict(entry)
    for entry in _need_list(data, "findings"):
        _check_finding_dict(entry)
    if "limits" not in data:
        raise _invalid("report-invalid", "missing required field 'limits'")
    _check_scan_limits_dict(data["limits"])
    if "usage" not in data:
        raise _invalid("report-invalid", "missing required field 'usage'")
    _check_scan_usage_dict(data["usage"])
    for item in _need_list(data, "limitations"):
        _check_reason_dict(item)


_UNINSTALL_ACTIONS = frozenset({"remove", "kept", "skipped"})


def _check_uninstall_entry(item: object) -> None:
    if not isinstance(item, dict):
        raise _invalid("report-invalid", "uninstall.plan entries must be objects")
    if item.get("action") not in _UNINSTALL_ACTIONS:
        raise _invalid("report-invalid", "uninstall.plan entry has an unknown action")
    _need_str(item, "target", allow_empty=True)
    _need_str(item, "detail", allow_empty=True)


def _validate_uninstall_payload(data: dict) -> None:
    _need_str(data, "root", allow_empty=True)
    _need_bool(data, "dry_run")
    for entry in _need_list(data, "plan"):
        _check_uninstall_entry(entry)
    if "result" not in data or not isinstance(data["result"], dict):
        raise _invalid("report-invalid", "uninstall.result must be an object")
    result = data["result"]
    for name in ("removed", "kept", "skipped"):
        _check_str_list(_need_list(result, name), f"uninstall.result.{name}")
    _need_bool(result, "nothing_to_remove")
    _need_bool(result, "applied")
    if "self" not in data or not isinstance(data["self"], dict):
        raise _invalid("report-invalid", "uninstall.self must be an object")
    selfish = data["self"]
    _need_bool(selfish, "requested")
    _need_str(selfish, "root", allow_none=True, allow_empty=True)
    _need_bool(selfish, "removed")
    _need_bool(selfish, "path_symlink_removed")
    _check_str_list(_need_list(selfish, "kept"), "uninstall.self.kept")
    if data.get("domain_root") is not None and not isinstance(
            data["domain_root"], str):
        raise _invalid("report-invalid",
                       "uninstall.domain_root must be a string or null")
    if "domain_from_env" in data and not isinstance(
            data["domain_from_env"], bool):
        raise _invalid("report-invalid",
                       "uninstall.domain_from_env must be a boolean")


_UPDATE_ACTIONS = ("up-to-date", "available", "updated")


def _validate_update_payload(data: dict) -> None:
    _need_str(data, "running_version")
    _need_str(data, "target_version")
    if data.get("action") not in _UPDATE_ACTIONS:
        raise _invalid("report-invalid", "update.action is unknown")
    _need_bool(data, "check_only")
    _need_str(data, "install_root", allow_none=True)


def _project_update_payload(data: dict) -> dict:
    return {"running_version": data["running_version"],
            "target_version": data["target_version"],
            "action": data["action"],
            "check_only": data["check_only"],
            "install_root": data["install_root"]}


def _validate_register_payload(data: dict) -> None:
    _need_str(data, "root")
    _need_bool(data, "initialized")
    if "proposed_runner" not in data:
        raise _invalid("report-invalid", "missing required field 'proposed_runner'")
    if (data["proposed_runner"] is not None
            and not _is_known(data["proposed_runner"], frozenset(
                item.value for item in RunnerKind))):
        raise _invalid("report-invalid", "register.proposed_runner is unknown")
    for entry in _need_list(data, "commands"):
        _check_command_dict(entry, "register.commands entry")
    actions = _need_list(data, "required_actions")
    for action in actions:
        if not _is_known(action, REQUIRED_ACTIONS):
            raise _invalid("report-invalid",
                           "register.required_actions has an unknown action")
    for item in _need_list(data, "warnings"):
        _check_reason_dict(item)


AGENT_ASSESSMENT_SCHEMA = "ptest.agent-assessment/v1"

# Derived from checklist.CATALOG, the sole ordered catalog authority.
# checklist.py imports this module only lazily (inside load_recipe), so
# either import order resolves without a cycle. The parity test pins the
# derived values against the canonical catalog.
AGENT_ASSESSMENT_CHECKLIST_IDS = tuple(
    entry.id for entry in _CHECKLIST_CATALOG)

AGENT_ASSESSMENT_RECIPES = {
    entry.id: entry.recipe for entry in _CHECKLIST_CATALOG}

AGENT_ASSESSMENT_PROVIDERS = frozenset({"claude", "codex", "opencode", "offline"})

AGENT_ASSESSMENT_STATUSES = frozenset({
    "satisfied", "gap", "unknown", "not-applicable",
})

AGENT_ASSESSMENT_LIMITATION_CODES = frozenset({
    "partial-evidence", "execution-not-run", "timing-unmeasured",
    "dependency-missing", "dependency-unsupported",
    "dependency-uninspectable", "capability-unsupported",
    "same-user-rename-race",
})

AGENT_ASSESSMENT_PUBLICATION_STATUSES = frozenset({
    "created", "replaced", "unchanged", "skipped",
})

_AGENT_ASSESSMENT_BIDI = frozenset({
    0x061C, 0x200E, 0x200F, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
    0x2066, 0x2067, 0x2068, 0x2069,
})

_AA_LINK_RE = re.compile(r"\[[^\]\n]*\]\([^)\n]*\)")
_AA_AUTOLINK_RE = re.compile(
    r"<(?:https?://[^<>\s]*|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+)>")
_AA_BARE_URL_RE = re.compile(r"https?://\S|\bwww\.\S", re.IGNORECASE)
_AA_HTML_RE = re.compile(r"<!--|</?[A-Za-z][^<>\n]*>")
_AA_HEADLINE_RE = re.compile(r"(?m)^[ \t]*#{1,6}(?:\s|$)")
_AA_PERCENT_RE = re.compile(r"\d\s*%")
_AA_COMMAND_RE = re.compile(
    r"\bpy?test\s+(?:--?[A-Za-z]|\S+\.py\b|[\w.-]+/)"
    r"|\buv\s+run\b|\bpython3?\s+-m\b",
    re.IGNORECASE)

# Execution-claim words the model must never use in prose. This is the
# single source: the public predicate below and the review instruction
# both derive from it, so the rule the model reads and the rule both
# filters enforce cannot drift apart. Naming a test library (``pytest``,
# ``ptest``) or config file (``.ptest.toml``) is not an execution claim:
# only command shapes (flags, ``.py`` paths, directory paths, ``uv run``,
# ``python -m``) and result claims are. Bare inflections (passes,
# passing, succeeded, is green) are NOT banned alone: only a result
# subject claiming them (``AA_EXEC_CLAIM_SUBJECTS`` plus
# ``AA_EXEC_CLAIM_VERBS``) is, so ordinary prose such as "the fixture
# passes tmp_path" or "this green path" stays allowed.
AA_EXEC_CLAIM_WORDS = (
    "exit code", "exit status", "test output", "observed",
    "passed", "failed", "executed", "verified",
)

# Result-claim subjects and verbs. A subject stating a verb ("tests
# pass", "the suite succeeded", "ptest is green") claims execution;
# either word alone in other prose does not.
AA_EXEC_CLAIM_SUBJECTS = (
    "test", "tests", "suite", "pytest", "ptest", "build", "run",
    "check", "checks",
)
AA_EXEC_CLAIM_VERBS = (
    "pass", "passes", "passed",
    "succeed", "succeeds", "succeeded",
    "is green", "are green", "was green", "were green",
)


def _aa_exec_claim_pattern(words: tuple) -> str:
    """Build the execution-claim alternative from ``words``.

    Multi-word phrases match across flexible whitespace with word
    boundaries on both ends (so "thesis green" never matches "is
    green"); single words match whole words, except ``observed``
    which keeps its historical substring match.
    """
    parts = []
    for phrase in words:
        tokens = phrase.split()
        if len(tokens) > 1:
            parts.append(r"\b" + r"\s*".join(tokens) + r"\b")
        elif phrase == "observed":
            parts.append(phrase)
        else:
            parts.append(rf"\b{phrase}\b")
    return "|".join(parts)


_AA_EXEC_CLAIM_RE = re.compile(
    _aa_exec_claim_pattern(AA_EXEC_CLAIM_WORDS),
    re.IGNORECASE)
_AA_RESULT_CLAIM_RE = re.compile(
    r"\b(?:" + "|".join(AA_EXEC_CLAIM_SUBJECTS) + r")\s+(?:all\s+)?(?:"
    + _aa_exec_claim_pattern(AA_EXEC_CLAIM_VERBS) + r")",
    re.IGNORECASE)


def aa_prose_is_untrusted(text: str) -> bool:
    """Single predicate: True when model prose carries untrusted content.

    Covers Markdown links, autolinks, bare URLs, HTML, headlines,
    percent figures, table pipes, code backticks, execution claims,
    subject+verb result claims, and observed-command shapes.
    """
    return bool(
        _AA_LINK_RE.search(text)
        or _AA_AUTOLINK_RE.search(text)
        or _AA_BARE_URL_RE.search(text)
        or _AA_HTML_RE.search(text)
        or _AA_HEADLINE_RE.search(text)
        or _AA_PERCENT_RE.search(text)
        or "|" in text
        or "`" in text
        or _AA_EXEC_CLAIM_RE.search(text)
        or _AA_RESULT_CLAIM_RE.search(text)
        or _AA_COMMAND_RE.search(text)
    )

_AGENT_ASSESSMENT_FIELDS = frozenset({
    "schema", "provider", "children", "limitations", "publication",
})
_AGENT_ASSESSMENT_PROVIDER_FIELDS = frozenset({
    "name", "cli_version", "profile",
})
_AGENT_ASSESSMENT_CHILD_FIELDS = frozenset({
    "project_id", "scope", "packet_sha256", "rows", "score", "findings",
    "limitations",
})
_AGENT_ASSESSMENT_ROW_FIELDS = frozenset({
    "id", "status", "rationale", "evidence",
})
# Additive v2 fields stay optional in the validator and are kept by
# projection when present: rows[i]["label"] and child["execution"].
_AGENT_ASSESSMENT_EXECUTION_FIELDS = frozenset({"status", "detail", "fix"})
_AGENT_ASSESSMENT_EXECUTION_STATUSES = frozenset({
    "executable", "caveat", "not-executable",
})
_AGENT_ASSESSMENT_CITATION_FIELDS = frozenset({
    "path", "start_line", "end_line", "sha256",
})
_AGENT_ASSESSMENT_FINDING_FIELDS = frozenset({
    "id", "summary", "suggested_change", "recipe_id", "evidence",
})
_AGENT_ASSESSMENT_SCORE_FIELDS = frozenset({
    "satisfied", "applicable", "percent",
})
_AGENT_ASSESSMENT_LIMITATION_FIELDS = frozenset({
    "code", "message", "paths",
})
_AGENT_ASSESSMENT_PUBLICATION_FIELDS = frozenset({
    "status", "path", "sha256",
})


def _check_aa_text(name: str, value: object, ctx: str, max_bytes: int, *,
                   allow_newline: bool = False) -> str:
    if not isinstance(value, str):
        raise _invalid("report-invalid",
                       f"{ctx} field {name!r} must be a string")
    if not value:
        raise _invalid("report-invalid",
                       f"{ctx} field {name!r} must be nonempty")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise _invalid("report-invalid",
                       f"{ctx} field {name!r} is not valid UTF-8") from None
    if size > max_bytes:
        raise _invalid("report-invalid",
                       f"{ctx} field {name!r} exceeds its bound")
    for char in value:
        code = ord(char)
        if char == "\n":
            if not allow_newline:
                raise _invalid(
                    "report-invalid",
                    f"{ctx} field {name!r} carries controls")
            continue
        if (char == "\t" or code < 0x20 or code == 0x7F
                or 0x80 <= code <= 0x9F
                or code in _AGENT_ASSESSMENT_BIDI):
            raise _invalid("report-invalid",
                           f"{ctx} field {name!r} carries controls")
    return value


def _check_aa_relpath(name: str, value: object, ctx: str,
                      max_bytes: int = 4096) -> str:
    _check_aa_text(name, value, ctx, max_bytes)
    if value.startswith(("/", "\\")) or "\\" in value:
        raise _invalid("report-invalid",
                       f"{ctx} field {name!r} must be root-relative")
    if re.match(r"[A-Za-z]:", value):
        raise _invalid("report-invalid",
                       f"{ctx} field {name!r} must be root-relative")
    if value != ".":
        for part in value.split("/"):
            if part in ("", ".", ".."):
                raise _invalid(
                    "report-invalid",
                    f"{ctx} field {name!r} is not normalized")
    return value


def _check_aa_citation(item: object, ctx: str) -> None:
    _check_required_keys(item, _AGENT_ASSESSMENT_CITATION_FIELDS, ctx)
    _check_aa_relpath("path", item["path"], ctx)
    _check_int_field(item, "start_line", ctx, lo=1, hi=2147483647)
    _check_int_field(item, "end_line", ctx, lo=1, hi=2147483647)
    if item["start_line"] > item["end_line"]:
        raise _invalid("report-invalid",
                       f"{ctx} has an inverted line interval")
    _check_hex_field(item, "sha256", ctx, 64)


def _check_aa_evidence(value: object, ctx: str, *, min_items: int) -> None:
    if not isinstance(value, list):
        raise _invalid("report-invalid", f"{ctx} must be a list")
    if len(value) < min_items or len(value) > 16:
        raise _invalid("report-invalid", f"{ctx} has an invalid size")
    seen = set()
    for index, entry in enumerate(value):
        _check_aa_citation(entry, f"{ctx}[{index}]")
        key = (entry["path"], entry["start_line"], entry["end_line"],
               entry["sha256"])
        if key in seen:
            raise _invalid("report-invalid",
                           f"{ctx} carries duplicate citations")
        seen.add(key)


def _reject_aa_untrusted_content(name: str, text: str, ctx: str) -> None:
    if aa_prose_is_untrusted(text):
        raise _invalid("report-invalid",
                       f"{ctx} field {name!r} carries untrusted content")


def _check_aa_row(item: object, ctx: str, index: int) -> None:
    _check_required_keys(item, _AGENT_ASSESSMENT_ROW_FIELDS, ctx)
    if item["id"] != AGENT_ASSESSMENT_CHECKLIST_IDS[index]:
        raise _invalid("report-invalid",
                       f"{ctx} breaks canonical checklist order")
    if not _is_known(item["status"], AGENT_ASSESSMENT_STATUSES):
        raise _invalid("report-invalid", f"{ctx} has an unknown status")
    _check_aa_text("rationale", item["rationale"], ctx, 2048,
                   allow_newline=True)
    if "label" in item:
        _check_aa_text("label", item["label"], ctx, 64)
    _check_aa_evidence(item["evidence"], f"{ctx}.evidence",
                       min_items=0 if item["status"] == "unknown" else 1)
    if item["status"] == "not-applicable":
        # Structural floor only: JSON syntax cannot prove semantic
        # applicability, and length alone does not prove non-applicability.
        # Require a meaningful rationale (>=24 non-whitespace characters)
        # plus cited evidence; affirmative-evidence checking belongs to the
        # later packet validator.
        rationale = item["rationale"]
        if sum(1 for char in rationale if not char.isspace()) < 24:
            raise _invalid("report-invalid",
                           f"{ctx} needs a specific not-applicable rationale")


def _check_aa_finding(item: object, ctx: str) -> None:
    _check_required_keys(item, _AGENT_ASSESSMENT_FINDING_FIELDS, ctx)
    row_id = item["id"]
    if row_id not in AGENT_ASSESSMENT_RECIPES:
        raise _invalid("report-invalid",
                       f"{ctx} names an unknown checklist ID")
    for name in ("summary", "suggested_change"):
        text = _check_aa_text(name, item[name], ctx, 2048,
                              allow_newline=True)
        _reject_aa_untrusted_content(name, text, ctx)
    expected = AGENT_ASSESSMENT_RECIPES[row_id]
    recipe = item["recipe_id"]
    if expected is None:
        if recipe is not None:
            raise _invalid("report-invalid",
                           f"{ctx} must leave recipe_id null")
    elif recipe not in (None, expected):
        raise _invalid("report-invalid",
                       f"{ctx} has an unexpected recipe_id")
    _check_aa_evidence(item["evidence"], f"{ctx}.evidence", min_items=1)


def _check_aa_score(value: object, rows: list, ctx: str) -> None:
    na_count = sum(1 for row in rows
                   if row["status"] == "not-applicable")
    satisfied = sum(1 for row in rows if row["status"] == "satisfied")
    if na_count == len(rows):
        if value is not None:
            raise _invalid("report-invalid",
                           f"{ctx} must be null when every row is N/A")
        return
    if not isinstance(value, dict):
        raise _invalid("report-invalid", f"{ctx} must be an object")
    _check_required_keys(value, _AGENT_ASSESSMENT_SCORE_FIELDS, ctx)
    applicable = len(rows) - na_count
    bound = len(AGENT_ASSESSMENT_CHECKLIST_IDS)
    _check_int_field(value, "satisfied", ctx, lo=0, hi=bound)
    _check_int_field(value, "applicable", ctx, lo=1, hi=bound)
    _check_int_field(value, "percent", ctx, lo=0, hi=100)
    if (value["satisfied"] != satisfied
            or value["applicable"] != applicable
            or value["percent"] != (100 * satisfied) // applicable):
        raise _invalid("report-invalid", f"{ctx} miscomputes the score")


def _check_aa_limitation(item: object, ctx: str) -> None:
    _check_required_keys(item, _AGENT_ASSESSMENT_LIMITATION_FIELDS, ctx)
    if not _is_known(item["code"], AGENT_ASSESSMENT_LIMITATION_CODES):
        raise _invalid("report-invalid", f"{ctx} has an unknown code")
    _check_aa_text("message", item["message"], ctx, 512,
                   allow_newline=True)
    paths = item["paths"]
    if not isinstance(paths, list) or len(paths) > 16:
        raise _invalid("report-invalid", f"{ctx}.paths has an invalid size")
    for path in paths:
        _check_aa_relpath("paths[]", path, ctx)


def _check_aa_publication(item: object, ctx: str) -> None:
    _check_required_keys(item, _AGENT_ASSESSMENT_PUBLICATION_FIELDS, ctx)
    if item["status"] not in AGENT_ASSESSMENT_PUBLICATION_STATUSES:
        raise _invalid("report-invalid", f"{ctx} has an unknown status")
    if item["path"] != "recommendations.md":
        raise _invalid("report-invalid",
                       f"{ctx} has an unsupported path")
    _check_hex_field(item, "sha256", ctx, 64)


def _check_aa_execution(value: object, ctx: str) -> None:
    if not isinstance(value, dict):
        raise _invalid("report-invalid", f"{ctx} must be an object")
    if set(value) != set(_AGENT_ASSESSMENT_EXECUTION_FIELDS):
        raise _invalid("report-invalid", f"{ctx} has unexpected keys")
    if value["status"] not in _AGENT_ASSESSMENT_EXECUTION_STATUSES:
        raise _invalid("report-invalid", f"{ctx} has an unknown status")
    _check_aa_text("detail", value["detail"], ctx, 512, allow_newline=True)
    if value["fix"] is not None:
        _check_aa_text("fix", value["fix"], ctx, 512, allow_newline=True)


def _check_aa_child(item: object, ctx: str) -> None:
    _check_required_keys(item, _AGENT_ASSESSMENT_CHILD_FIELDS, ctx)
    if "execution" in item:
        _check_aa_execution(item["execution"], f"{ctx}.execution")
    _check_hex_field(item, "project_id", ctx, 32)
    _check_aa_relpath("scope", item["scope"], ctx)
    _check_hex_field(item, "packet_sha256", ctx, 64)
    rows = item["rows"]
    if (not isinstance(rows, list)
            or len(rows) != len(AGENT_ASSESSMENT_CHECKLIST_IDS)):
        count = len(AGENT_ASSESSMENT_CHECKLIST_IDS)
        raise _invalid("report-invalid",
                       f"{ctx}.rows must hold all {count} checklist rows")
    for index, entry in enumerate(rows):
        _check_aa_row(entry, f"{ctx}.rows[{index}]", index)
    _check_aa_score(item["score"], rows, f"{ctx}.score")
    findings = item["findings"]
    if not isinstance(findings, list):
        raise _invalid("report-invalid", f"{ctx}.findings must be a list")
    gap_ids = [row["id"] for row in rows if row["status"] == "gap"]
    for index, entry in enumerate(findings):
        _check_aa_finding(entry, f"{ctx}.findings[{index}]")
    if [entry["id"] for entry in findings] != gap_ids:
        raise _invalid("report-invalid",
                       f"{ctx}.findings must match the gap rows")
    limitations = item["limitations"]
    if not isinstance(limitations, list) or len(limitations) > 64:
        raise _invalid("report-invalid",
                       f"{ctx}.limitations has an invalid size")
    for index, entry in enumerate(limitations):
        _check_aa_limitation(entry, f"{ctx}.limitations[{index}]")


def _validate_agent_assessment_payload(data: dict) -> None:
    _check_required_keys(data, _AGENT_ASSESSMENT_FIELDS, "assessment")
    if data["schema"] != AGENT_ASSESSMENT_SCHEMA:
        raise _invalid("report-invalid", "assessment.schema is unknown")
    provider = data["provider"]
    _check_required_keys(provider, _AGENT_ASSESSMENT_PROVIDER_FIELDS,
                         "assessment.provider")
    if not _is_known(provider["name"], AGENT_ASSESSMENT_PROVIDERS):
        raise _invalid("report-invalid",
                       "assessment.provider has an unknown name")
    _check_aa_text("cli_version", provider["cli_version"],
                   "assessment.provider", 128)
    _check_aa_text("profile", provider["profile"], "assessment.provider",
                   128)
    children = data["children"]
    if not isinstance(children, list) or not 1 <= len(children) <= 256:
        raise _invalid("report-invalid",
                       "assessment.children has an invalid size")
    for index, child in enumerate(children):
        _check_aa_child(child, f"assessment.children[{index}]")
    limitations = data["limitations"]
    if not isinstance(limitations, list) or len(limitations) > 64:
        raise _invalid("report-invalid",
                       "assessment.limitations has an invalid size")
    for index, entry in enumerate(limitations):
        _check_aa_limitation(entry, f"assessment.limitations[{index}]")
    if not isinstance(data["publication"], dict):
        raise _invalid("report-invalid",
                       "assessment.publication must be an object")
    _check_aa_publication(data["publication"], "assessment.publication")


_PAYLOAD_VALIDATORS = {
    "run": _validate_run_payload,
    "plan": _validate_plan_payload,
    "where": _validate_where_payload,
    "status": _validate_status_payload,
    "history": _validate_history_payload,
    "init": _validate_init_payload,
    "doctor": _validate_doctor_payload,
    "register": _validate_register_payload,
    "agent-assessment": _validate_agent_assessment_payload,
    "uninstall": _validate_uninstall_payload,
    "update": _validate_update_payload,
}


_INIT_ACTIONS = frozenset(item.value for item in InitAction)


def _project_reason(item: dict) -> dict:
    return {"code": item["code"], "message": item["message"],
            "paths": list(item["paths"])}


def _project_command(item: dict) -> dict:
    return {"kind": item["kind"], "mode": item["mode"],
            "argument_count": item["argument_count"],
            "generated_options": list(item["generated_options"]),
            "workers": item["workers"],
            "provenance": list(item["provenance"])}


def _project_plan(item: dict) -> dict:
    return {"mode": item["mode"], "execution": item["execution"],
            "files": list(item["files"]),
            "reasons": [_project_reason(entry)
                        for entry in item["reasons"]],
            "input_digest": item["input_digest"],
            "compatibility": item["compatibility"],
            "baseline_run_id": item["baseline_run_id"],
            "static_preview": item["static_preview"]}


def _project_capability(value: object) -> dict | None:
    if value is None:
        return None
    return {"execution": value["execution"],
            "selection": value["selection"],
            "lifecycle": value["lifecycle"],
            "limitations": [_project_reason(entry)
                            for entry in value["limitations"]]}


def _project_counts(value: object) -> dict | None:
    if value is None:
        return None
    return {name: value[name] for name in _COUNTS_FIELDS}


def _project_timings(value: object) -> dict | None:
    if value is None:
        return None
    return {name: value[name] for name in _TIMINGS_FIELDS}


def _project_attempt(item: dict) -> dict:
    return {"attempt_id": item["attempt_id"], "phase": item["phase"],
            "status": item["status"],
            "raw_exit_code": item["raw_exit_code"],
            "final_exit_code": item["final_exit_code"],
            "source_valid": item["source_valid"],
            "inventory_complete": item["inventory_complete"],
            "timings": _project_timings(item["timings"])}


def _project_readiness(item: dict) -> dict:
    return {"area": item["area"], "state": item["state"],
            "reasons": [_project_reason(entry)
                        for entry in item["reasons"]]}


def _project_finding(item: dict) -> dict:
    return {name: item[name] for name in _FINDING_FIELDS}


def _project_lease(item: dict) -> dict:
    return {
        "run_id": item["run_id"], "checkout_id": item["checkout_id"],
        "state": item["state"], "sequence": item["sequence"],
        "requested_slots": item["requested_slots"],
        "slots": item["slots"],
        "memory_estimate_mb": item["memory_estimate_mb"],
        "reserved_memory_mb": item["reserved_memory_mb"],
        "phase": item["phase"], "age_s": item["age_s"],
        "queue_wait_s": item["queue_wait_s"],
        "ownership": item["ownership"], "fixture": item["fixture"],
        "reasons": [_project_reason(entry)
                    for entry in item["reasons"]],
    }


def _project_obligation(item: dict) -> dict:
    return {name: item[name] for name in _OBLIGATION_FIELDS}


def _project_scan_limits(item: dict) -> dict:
    return {name: item[name] for name in _SCAN_LIMITS_FIELDS}


def _project_scan_usage(item: dict) -> dict:
    return {name: item[name] for name in _SCAN_USAGE_FIELDS}


def _project_config_summary(value: object) -> dict | None:
    if value is None:
        return None
    return {
        "project_id": value["project_id"],
        "runner_kind": value["runner_kind"],
        "workers": value["workers"],
        "commands": [_project_command(entry)
                     for entry in value["commands"]],
        "setup_configured": value["setup_configured"],
        "setup_network": value["setup_network"],
        "setup_lifecycle_scripts": value["setup_lifecycle_scripts"],
        "selection_enabled": value["selection_enabled"],
        "closed_inputs": value["closed_inputs"],
    }


def _project_effective_limits(item: dict) -> dict:
    return {name: item[name] for name in _EFFECTIVE_LIMITS_FIELDS}


def _project_selection(block: dict | None) -> dict | None:
    if block is None:
        return None
    return {
        "engine": block["engine"], "iteration": block["iteration"],
        "run_now": block["run_now"], "deferred": block["deferred"],
        "full_reason": block["full_reason"],
        "deferred_reasons": [
            {"code": entry["code"], "tests": entry["tests"],
             "paths": list(entry["paths"])}
            for entry in block["deferred_reasons"]],
        "deferred_files": [{"file": entry["file"], "tests": entry["tests"]}
                           for entry in block["deferred_files"]],
        "deferred_files_truncated": block["deferred_files_truncated"],
        "observers": {"promoted": block["observers"]["promoted"],
                      "deferred": block["observers"]["deferred"],
                      "fingerprint": block["observers"]["fingerprint"]},
        "gate": None if block["gate"] is None else {
            name: block["gate"][name] for name in (
                "previously_deferred", "failed", "observers_learned",
                "observers_evicted", "unlearned", "demoted")},
    }


def _project_run(item: dict) -> dict:
    projected = _project_run_core(item)
    if "selection" in item:
        projected["selection"] = _project_selection(item["selection"])
    return projected


def _project_run_core(item: dict) -> dict:
    return {
        "run_id": item["run_id"], "project_id": item["project_id"],
        "checkout_id": item["checkout_id"], "mode": item["mode"],
        "status": item["status"], "phase": item["phase"],
        "started_at": item["started_at"],
        "finished_at": item["finished_at"],
        "plan": _project_plan(item["plan"]),
        "command": _project_command(item["command"]),
        "granted_workers": item["granted_workers"],
        "memory_estimate_mb": item["memory_estimate_mb"],
        "reserved_memory_mb": item["reserved_memory_mb"],
        "runner_exit_code": item["runner_exit_code"],
        "exit_code": item["exit_code"],
        "exit_origin": item["exit_origin"], "signal": item["signal"],
        "source_valid": item["source_valid"],
        "full_gate_eligible": item["full_gate_eligible"],
        "baseline_published": item["baseline_published"],
        "counts": _project_counts(item["counts"]),
        "timings": _project_timings(item["timings"]),
        "attempts": [_project_attempt(entry)
                     for entry in item["attempts"]],
        "reasons": [_project_reason(entry)
                    for entry in item["reasons"]],
        "limitations": [_project_reason(entry)
                        for entry in item["limitations"]],
        "artifact_id": item["artifact_id"],
    }


def _project_where_payload(data: dict) -> dict:
    return {
        "root": data["root"], "config_path": data["config_path"],
        "initialized": data["initialized"],
        "runner_kind": data["runner_kind"],
        "capability": _project_capability(data["capability"]),
        "commands": [_project_command(entry)
                     for entry in data["commands"]],
        "effective_limits": _project_effective_limits(
            data["effective_limits"]),
        "provenance": list(data["provenance"]),
        "warnings": [_project_reason(entry)
                     for entry in data["warnings"]],
        "domain_root": data.get("domain_root"),
        "domain_from_env": data.get("domain_from_env", False),
    }


def _project_status_payload(data: dict) -> dict:
    return {
        "effective_limits": _project_effective_limits(
            data["effective_limits"]),
        "queued": [_project_lease(entry) for entry in data["queued"]],
        "active": [_project_lease(entry) for entry in data["active"]],
        "domain_root": data.get("domain_root"),
        "domain_from_env": data.get("domain_from_env", False),
    }


def _project_history_payload(data: dict) -> dict:
    return {
        "summaries": [_project_run(entry)
                      for entry in data["summaries"]],
        "obligations": [_project_obligation(entry)
                        for entry in data["obligations"]],
    }


def _project_init_payload(data: dict) -> dict:
    return {
        "action": data["action"], "target": data["target"],
        "exists": data["exists"],
        "warnings": [_project_reason(entry)
                     for entry in data["warnings"]],
        "config": _project_config_summary(data["config"]),
        "commit_paths": list(data.get("commit_paths", [])),
    }


def _project_doctor_payload(data: dict) -> dict:
    return {
        "scope": list(data["scope"]),
        "readiness": [_project_readiness(entry)
                      for entry in data["readiness"]],
        "findings": [_project_finding(entry)
                     for entry in data["findings"]],
        "limits": _project_scan_limits(data["limits"]),
        "usage": _project_scan_usage(data["usage"]),
        "limitations": [_project_reason(entry)
                        for entry in data["limitations"]],
    }


def _project_register_payload(data: dict) -> dict:
    return {
        "root": data["root"], "initialized": data["initialized"],
        "proposed_runner": data["proposed_runner"],
        "commands": [_project_command(entry)
                     for entry in data["commands"]],
        "required_actions": list(data["required_actions"]),
        "warnings": [_project_reason(entry)
                     for entry in data["warnings"]],
    }


def _project_uninstall_entry(item: dict) -> dict:
    return {"action": item["action"], "target": item["target"],
            "detail": item["detail"]}


def _project_uninstall_payload(data: dict) -> dict:
    return {
        "root": data["root"], "dry_run": data["dry_run"],
        "plan": [_project_uninstall_entry(entry)
                 for entry in data["plan"]],
        "result": {
            "removed": list(data["result"]["removed"]),
            "kept": list(data["result"]["kept"]),
            "skipped": list(data["result"]["skipped"]),
            "nothing_to_remove": data["result"]["nothing_to_remove"],
            "applied": data["result"]["applied"],
        },
        "self": {
            "requested": data["self"]["requested"],
            "root": data["self"]["root"],
            "removed": data["self"]["removed"],
            "path_symlink_removed": data["self"]["path_symlink_removed"],
            "kept": list(data["self"]["kept"]),
        },
        "domain_root": data.get("domain_root"),
        "domain_from_env": data.get("domain_from_env", False),
    }


def _project_aa_citation(item: dict) -> dict:
    return {"path": item["path"], "start_line": item["start_line"],
            "end_line": item["end_line"], "sha256": item["sha256"]}


def _project_aa_evidence(value: list) -> list:
    return [_project_aa_citation(entry) for entry in value]


def _project_aa_row(item: dict) -> dict:
    row = {"id": item["id"], "status": item["status"],
           "rationale": item["rationale"],
           "evidence": _project_aa_evidence(item["evidence"])}
    if "label" in item:
        row["label"] = item["label"]
    return row


def _project_aa_finding(item: dict) -> dict:
    return {"id": item["id"], "summary": item["summary"],
            "suggested_change": item["suggested_change"],
            "recipe_id": item["recipe_id"],
            "evidence": _project_aa_evidence(item["evidence"])}


def _project_aa_score(value: object) -> dict | None:
    if value is None:
        return None
    return {"satisfied": value["satisfied"],
            "applicable": value["applicable"],
            "percent": value["percent"]}


def _project_aa_limitation(item: dict) -> dict:
    return {"code": item["code"], "message": item["message"],
            "paths": list(item["paths"])}


def _project_aa_publication(item: dict) -> dict:
    return {"status": item["status"], "path": item["path"],
            "sha256": item["sha256"]}


def _project_aa_child(item: dict) -> dict:
    child = {
        "project_id": item["project_id"], "scope": item["scope"],
        "packet_sha256": item["packet_sha256"],
        "rows": [_project_aa_row(entry) for entry in item["rows"]],
        "score": _project_aa_score(item["score"]),
        "findings": [_project_aa_finding(entry)
                     for entry in item["findings"]],
        "limitations": [_project_aa_limitation(entry)
                        for entry in item["limitations"]],
    }
    if "execution" in item:
        execution = item["execution"]
        child["execution"] = {"status": execution["status"],
                              "detail": execution["detail"],
                              "fix": execution["fix"]}
    return child


def _project_agent_assessment_payload(data: dict) -> dict:
    return {
        "schema": data["schema"],
        "provider": {"name": data["provider"]["name"],
                     "cli_version": data["provider"]["cli_version"],
                     "profile": data["provider"]["profile"]},
        "children": [_project_aa_child(entry)
                     for entry in data["children"]],
        "limitations": [_project_aa_limitation(entry)
                        for entry in data["limitations"]],
        "publication": _project_aa_publication(data["publication"]),
    }


_PROJECTORS: dict = {
    "run": _project_run,
    "plan": _project_plan,
    "where": _project_where_payload,
    "status": _project_status_payload,
    "history": _project_history_payload,
    "init": _project_init_payload,
    "doctor": _project_doctor_payload,
    "register": _project_register_payload,
    "agent-assessment": _project_agent_assessment_payload,
    "uninstall": _project_uninstall_payload,
    "update": _project_update_payload,
}


def _project_domain(value: object) -> dict | None:
    if value is None:
        return None
    return {"id": value["id"], "fixture": value["fixture"]}


def _validate_domain(value: object) -> dict | None:
    """Validate a public envelope domain and project onto known fields."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _invalid("report-invalid", "domain must be an object or null")
    if set(("id", "fixture")) - set(value):
        raise _invalid("report-invalid", "domain requires id and fixture")
    try:
        _check_hex("domain.id", value["id"], 32)
    except (TypeError, ValueError):
        raise _invalid("report-invalid", "domain.id must be 32 hex") from None
    if not isinstance(value["fixture"], bool):
        raise _invalid("report-invalid", "domain.fixture must be boolean")
    return _project_domain(value)


def decode_public_document(raw: bytes | str | bytearray) -> PublicDocument:
    """Parse and strictly validate one public JSON document."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            raise _invalid("report-invalid", "document is not UTF-8") from None
    elif isinstance(raw, str):
        text = raw
    else:
        raise TypeError("document must be bytes or str")
    try:
        envelope = json.loads(text)
    except (RecursionError, ValueError):
        raise _invalid("report-invalid", "document is not JSON") from None
    if not isinstance(envelope, dict):
        raise _invalid("report-invalid", "document must be a JSON object")
    version = envelope.get("schema_version")
    if not _is_int(version):
        raise _invalid("report-invalid", "schema_version must be an integer")
    if version != SCHEMA_VERSION:
        raise _invalid("protocol-mismatch",
                       "unsupported schema major version")
    kind = envelope.get("kind")
    if kind not in PUBLIC_KINDS:
        raise _invalid("report-invalid", "unknown document kind")
    ptest_version = envelope.get("ptest_version")
    if not isinstance(ptest_version, str) or not ptest_version:
        raise _invalid("report-invalid", "ptest_version must be a nonempty string")
    domain = _validate_domain(envelope.get("domain"))
    error_raw = envelope.get("error")
    error = None
    if error_raw is not None:
        if not isinstance(error_raw, dict):
            raise _invalid("report-invalid", "error must be an object or null")
        for key in ("code", "message", "phase", "retryable"):
            if key not in error_raw:
                raise _invalid("report-invalid", f"error is missing {key!r}")
        if not isinstance(error_raw["code"], str) or not error_raw["code"]:
            raise _invalid("report-invalid", "error.code must be nonempty")
        if not isinstance(error_raw["message"], str):
            raise _invalid("report-invalid", "error.message must be a string")
        if not isinstance(error_raw["phase"], str) or not error_raw["phase"]:
            raise _invalid("report-invalid", "error.phase must be nonempty")
        if not isinstance(error_raw["retryable"], bool):
            raise _invalid("report-invalid", "error.retryable must be boolean")
        error = Problem(code=error_raw["code"], message=error_raw["message"],
                        phase=error_raw["phase"], retryable=error_raw["retryable"])
    data = envelope.get("data")
    if error is not None:
        if data is not None:
            raise _invalid("report-invalid", "error documents carry a null payload")
    else:
        if not isinstance(data, dict):
            raise _invalid("report-invalid", "success documents carry an object payload")
        _PAYLOAD_VALIDATORS[kind](data)
        data = _PROJECTORS[kind](data)
    next_action = None
    if kind == "run" and envelope.get("next_action") is not None:
        next_action = next_action_from_dict(envelope["next_action"])
    return PublicDocument(kind=kind, ptest_version=ptest_version,
                          domain=domain, data=data, error=error,
                          next_action=next_action)


def _check_nesting(value: object, limit: int, depth: int = 0) -> None:
    """Reject nesting past ``limit`` without recursing (parser-safe)."""
    stack = [(value, depth)]
    while stack:
        node, at = stack.pop()
        if isinstance(node, dict):
            items = node.values()
        elif isinstance(node, (list, tuple)):
            items = node
        else:
            continue
        if at >= limit:
            raise _invalid("protocol-mismatch", "frame nesting exceeds the bound")
        for item in items:
            stack.append((item, at + 1))


def _reject_duplicate_members(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result


def _reject_nonfinite_json(_value: str) -> object:
    raise ValueError("non-finite JSON number")


def _decode_private_json(body: bytes) -> object:
    return json.loads(
        body.decode("utf-8"),
        object_pairs_hook=_reject_duplicate_members,
        parse_constant=_reject_nonfinite_json,
    )


def _frame_object(frame: ControlFrame) -> dict:
    return {
        "protocol": frame.protocol,
        "run_id": frame.run_id,
        "nonce": frame.nonce,
        "kind": frame.kind,
        "payload": frame.payload,
    }


def encode_control_frame(frame: ControlFrame) -> bytes:
    """Length-prefixed private guard frame; rejects oversize before send."""
    if not isinstance(frame, ControlFrame):
        raise TypeError("encode_control_frame requires ControlFrame")
    _check_nesting(_frame_object(frame), CONTROL_FRAME_MAX_NESTING)
    body = json.dumps(_frame_object(frame), sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    if len(body) > CONTROL_FRAME_MAX_BYTES:
        raise _invalid("protocol-mismatch", "control frame exceeds 65536 bytes")
    return struct.pack(">I", len(body)) + body


def decode_control_frame(data: bytes | bytearray, *,
                         expected_nonce: str | None = None) -> ControlFrame:
    """Parse one length-prefixed frame; truncated/oversize/foreign rejected."""
    raw = bytes(data)
    if len(raw) < 4:
        raise _invalid("protocol-mismatch", "control frame truncation: no length prefix")
    (length,) = struct.unpack(">I", raw[:4])
    if length > CONTROL_FRAME_MAX_BYTES:
        raise _invalid("protocol-mismatch", "control frame declares oversize length")
    body = raw[4:]
    if len(body) < length:
        raise _invalid("protocol-mismatch", "control frame truncation: short body")
    if len(body) > length:
        raise _invalid("protocol-mismatch", "control frame has trailing data")
    try:
        obj = _decode_private_json(body)
    except (RecursionError, UnicodeDecodeError, ValueError):
        raise _invalid("protocol-mismatch", "control frame is not JSON") from None
    if not isinstance(obj, dict):
        raise _invalid("protocol-mismatch", "control frame must be an object")
    for key in obj:
        if key not in ("protocol", "run_id", "nonce", "kind", "payload"):
            raise _invalid("protocol-mismatch",
                           "control frame carries an unknown field")
    if (not _is_int(obj.get("protocol"))
            or obj["protocol"] != GUARD_PROTOCOL_VERSION):
        raise _invalid("protocol-mismatch", "control frame has the wrong protocol")
    try:
        _check_hex("control.run_id", obj.get("run_id"), 32)
        _check_hex("control.nonce", obj.get("nonce"), 64)
    except (TypeError, ValueError):
        raise _invalid("protocol-mismatch", "control frame has a bad run or nonce") from None
    kind = obj.get("kind")
    if not _is_known(kind, CONTROL_KINDS):
        raise _invalid("protocol-mismatch", "control frame kind is unknown")
    payload = obj.get("payload")
    if not isinstance(payload, dict):
        raise _invalid("protocol-mismatch", "control frame payload must be an object")
    if expected_nonce is not None and obj["nonce"] != expected_nonce:
        raise _invalid("protocol-mismatch", "control frame has the wrong nonce")
    _check_nesting(payload, CONTROL_FRAME_MAX_NESTING)
    try:
        return ControlFrame(protocol=GUARD_PROTOCOL_VERSION,
                            run_id=obj["run_id"], nonce=obj["nonce"],
                            kind=kind, payload=payload)
    except (TypeError, ValueError):
        raise _invalid("protocol-mismatch",
                       "control frame payload failed validation") from None


def _prepared_dict(prepared: PreparedRun) -> dict:
    return {
        "argv": list(prepared.argv),
        "cwd": str(prepared.cwd),
        "env_updates": [[key, value] for key, value in prepared.env_updates],
        "report_path": None if prepared.report_path is None else str(prepared.report_path),
        "capability": _capability_dict(prepared.capability),
        "summary": (None if prepared.summary is None
                    else _command_dict(prepared.summary)),
    }


def _domain_dict(domain: DomainPaths) -> dict:
    return {
        "root": str(domain.root),
        "machine_config": str(domain.machine_config),
        "ledger": str(domain.ledger),
        "marker": str(domain.marker),
        "fixture": domain.fixture,
        "domain_id": domain.domain_id,
    }


def _grant_dict(grant: Grant) -> dict:
    return {
        "run_id": grant.run_id,
        "nonce": grant.nonce,
        "slots": grant.slots,
        "memory_estimate_mb": grant.memory_estimate_mb,
        "reserved_memory_mb": grant.reserved_memory_mb,
        "generation": grant.generation,
        "domain_id": grant.domain_id,
    }


def _manifest_object(manifest: LaunchManifest) -> dict:
    setup = manifest.setup
    return {
        "protocol": manifest.protocol,
        "domain": _domain_dict(manifest.domain),
        "grant": _grant_dict(manifest.grant),
        "setup": None if setup is None else _prepared_dict(setup),
        "attempts": [_prepared_dict(item) for item in manifest.attempts],
        "attempt_ids": list(manifest.attempt_ids),
        "setup_timeout_s": manifest.setup_timeout_s,
        "attempt_timeout_s": manifest.attempt_timeout_s,
        "compound_timeout_s": manifest.compound_timeout_s,
        "compound_timeout_source": manifest.compound_timeout_source,
        "stall_timeout_s": manifest.stall_timeout_s,
        "attempt_decision_timeout_s": manifest.attempt_decision_timeout_s,
    } | ({"exclusive": True} if manifest.exclusive else {})


def encode_launch_manifest(manifest: LaunchManifest) -> bytes:
    """Serialize a private launch manifest with explicit path strings."""
    if not isinstance(manifest, LaunchManifest):
        raise TypeError("encode_launch_manifest requires LaunchManifest")
    _check_nesting(_manifest_object(manifest), MANIFEST_MAX_NESTING)
    body = json.dumps(_manifest_object(manifest), sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    if len(body) > MANIFEST_MAX_BYTES:
        raise _invalid("protocol-mismatch", "launch manifest exceeds 4 MiB")
    return struct.pack(">I", len(body)) + body


def _build_domain(raw: object) -> DomainPaths:
    if not isinstance(raw, dict):
        raise _invalid("protocol-mismatch", "manifest domain must be an object")
    for key in raw:
        if key not in ("root", "machine_config", "ledger", "marker",
                       "fixture", "domain_id"):
            raise _invalid("protocol-mismatch",
                           "manifest domain carries an unknown field")
    try:
        return DomainPaths(
            root=raw["root"], machine_config=raw["machine_config"],
            ledger=raw["ledger"], marker=raw["marker"],
            fixture=raw["fixture"], domain_id=raw["domain_id"],
        )
    except (KeyError, TypeError, ValueError):
        raise _invalid("protocol-mismatch",
                       "manifest domain failed validation") from None


def _build_grant(raw: object) -> Grant:
    if not isinstance(raw, dict):
        raise _invalid("protocol-mismatch", "manifest grant must be an object")
    for key in raw:
        if key not in ("run_id", "nonce", "slots", "memory_estimate_mb",
                       "reserved_memory_mb", "generation", "domain_id"):
            raise _invalid("protocol-mismatch",
                           "manifest grant carries an unknown field")
    try:
        return Grant(
            run_id=raw["run_id"], nonce=raw["nonce"], slots=raw["slots"],
            memory_estimate_mb=raw["memory_estimate_mb"],
            reserved_memory_mb=raw["reserved_memory_mb"],
            generation=raw["generation"], domain_id=raw["domain_id"],
        )
    except (KeyError, TypeError, ValueError):
        raise _invalid("protocol-mismatch",
                       "manifest grant failed validation") from None


def _build_prepared(raw: object) -> PreparedRun:
    if not isinstance(raw, dict):
        raise _invalid("protocol-mismatch", "manifest attempt must be an object")
    for key in raw:
        if key not in ("argv", "cwd", "env_updates", "report_path",
                       "capability", "summary"):
            raise _invalid("protocol-mismatch",
                           "manifest attempt carries an unknown field")
    try:
        capability = None
        if raw.get("capability") is not None:
            cap = raw["capability"]
            if not isinstance(cap, dict):
                raise _invalid("protocol-mismatch",
                               "manifest capability must be an object")
            for key in cap:
                if key not in ("execution", "selection", "lifecycle",
                               "limitations"):
                    raise _invalid(
                        "protocol-mismatch",
                        "manifest capability carries an unknown field")
            entries = []
            for item in cap.get("limitations", []):
                if not isinstance(item, dict):
                    raise _invalid("protocol-mismatch",
                                   "manifest limitation must be an object")
                for key in item:
                    if key not in ("code", "message", "paths"):
                        raise _invalid(
                            "protocol-mismatch",
                            "manifest limitation carries an unknown field")
                entries.append(item)
            capability = Capability(
                execution=cap["execution"], selection=cap["selection"],
                lifecycle=cap["lifecycle"],
                limitations=tuple(
                    Reason(code=item["code"], message=item["message"],
                           paths=tuple(item["paths"]))
                    for item in entries
                ),
            )
        summary = None
        if raw.get("summary") is not None:
            node = raw["summary"]
            if not isinstance(node, dict):
                raise _invalid("protocol-mismatch",
                               "manifest summary must be an object")
            for key in node:
                if key not in ("kind", "mode", "argument_count",
                               "generated_options", "workers", "provenance"):
                    raise _invalid("protocol-mismatch",
                                   "manifest summary carries an unknown field")
            summary = CommandSummary(
                kind=node["kind"], mode=node["mode"],
                argument_count=node["argument_count"],
                generated_options=tuple(node.get("generated_options", ())),
                workers=node.get("workers"),
                provenance=tuple(node.get("provenance", ())),
            )
        return PreparedRun(
            argv=tuple(raw["argv"]), cwd=raw["cwd"],
            env_updates=tuple((key, value) for key, value in raw.get("env_updates", [])),
            report_path=raw.get("report_path"),
            capability=capability, summary=summary,
        )
    except (KeyError, TypeError, ValueError):
        raise _invalid("protocol-mismatch",
                       "manifest attempt failed validation") from None


def decode_launch_manifest(data: bytes | bytearray) -> LaunchManifest:
    """Parse a length-prefixed manifest; shape violations are rejected."""
    raw = bytes(data)
    if len(raw) < 4:
        raise _invalid("protocol-mismatch", "manifest truncation: no length prefix")
    (length,) = struct.unpack(">I", raw[:4])
    if length > MANIFEST_MAX_BYTES:
        raise _invalid("protocol-mismatch", "manifest declares oversize length")
    body = raw[4:]
    if len(body) < length:
        raise _invalid("protocol-mismatch", "manifest truncation: short body")
    if len(body) > length:
        raise _invalid("protocol-mismatch", "manifest has trailing data")
    try:
        obj = _decode_private_json(body)
    except (RecursionError, UnicodeDecodeError, ValueError):
        raise _invalid("protocol-mismatch", "manifest is not JSON") from None
    if (not isinstance(obj, dict)
            or not _is_int(obj.get("protocol"))
            or obj["protocol"] != GUARD_PROTOCOL_VERSION):
        raise _invalid("protocol-mismatch", "manifest has the wrong protocol")
    for key in obj:
        if key not in ("protocol", "domain", "grant", "setup", "attempts",
                       "attempt_ids", "setup_timeout_s", "attempt_timeout_s",
                       "compound_timeout_s", "compound_timeout_source",
                       "stall_timeout_s", "attempt_decision_timeout_s",
                       "exclusive"):
            raise _invalid("protocol-mismatch",
                           "manifest carries an unknown field")
    _check_nesting(obj, MANIFEST_MAX_NESTING)
    try:
        setup = None
        if obj.get("setup") is not None:
            setup = _build_prepared(obj["setup"])
        attempts = tuple(_build_prepared(item) for item in obj["attempts"])
        return LaunchManifest(
            protocol=GUARD_PROTOCOL_VERSION,
            domain=_build_domain(obj["domain"]),
            grant=_build_grant(obj["grant"]), setup=setup,
            attempts=attempts, attempt_ids=tuple(obj["attempt_ids"]),
            setup_timeout_s=obj["setup_timeout_s"],
            attempt_timeout_s=obj.get("attempt_timeout_s"),
            compound_timeout_s=obj.get("compound_timeout_s"),
            compound_timeout_source=obj.get("compound_timeout_source"),
            stall_timeout_s=obj.get("stall_timeout_s"),
            attempt_decision_timeout_s=obj.get(
                "attempt_decision_timeout_s", DEFAULT_ATTEMPT_DECISION_TIMEOUT_S),
            exclusive=obj.get("exclusive", False),
        )
    except (KeyError, TypeError, ValueError):
        raise _invalid("protocol-mismatch",
                       "manifest body failed validation") from None


def _next_action_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "action": {"type": "string",
                       "enum": [kind.value for kind in NextActionKind]},
            "command": {"type": ["string", "null"]},
            "reason": {"type": "string", "minLength": 1,
                       "maxLength": NEXT_REASON_MAX_CHARS},
        },
        "required": ["action", "command", "reason"],
    }


def _envelope_schema(kind: str, data_schema: dict) -> dict:
    schema = _base_envelope_schema(kind, data_schema)
    if kind == "run":
        schema["properties"]["next_action"] = _next_action_schema()
    return schema


def _base_envelope_schema(kind: str, data_schema: dict) -> dict:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": f"ptest public document: {kind}",
        "type": "object",
        "properties": {
            "schema_version": {"type": "integer", "const": SCHEMA_VERSION},
            "kind": {"type": "string", "const": kind},
            "ptest_version": {"type": "string"},
            "domain": {
                "type": ["object", "null"],
                "properties": {
                    "id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
                    "fixture": {"type": "boolean"},
                },
                "required": ["id", "fixture"],
            },
            "data": data_schema,
            "error": {
                "type": ["object", "null"],
                "properties": {
                    "code": {"type": "string"},
                    "message": {"type": "string"},
                    "phase": {"type": "string"},
                    "retryable": {"type": "boolean"},
                },
                "required": ["code", "message", "phase", "retryable"],
            },
        },
        "required": ["schema_version", "kind", "ptest_version", "domain",
                     "data", "error"],
    }


def _reason_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "code": {"type": "string"},
            "message": {"type": "string"},
            "paths": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["code", "message", "paths"],
    }


def _command_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": [item.value for item in RunnerKind]},
            "mode": {"type": "string", "enum": [item.value for item in Mode]},
            "argument_count": {"type": "integer", "minimum": 0},
            "generated_options": {"type": "array", "items": {"type": "string"}},
            "workers": {"type": ["integer", "null"], "minimum": 1, "maximum": 64},
            "provenance": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["kind", "mode", "argument_count", "generated_options",
                     "workers", "provenance"],
    }


def _plan_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": [item.value for item in Mode]},
            "execution": {"type": "string",
                          "enum": ["full", "selected", "scoped", "none"]},
            "files": {"type": "array", "items": {"type": "string"}},
            "reasons": {"type": "array", "items": _reason_schema()},
            "input_digest": {"type": ["string", "null"]},
            "compatibility": {"type": ["string", "null"]},
            "baseline_run_id": {"type": ["string", "null"]},
            "static_preview": {"type": "boolean"},
        },
        "required": ["mode", "execution", "files", "reasons", "input_digest",
                     "compatibility", "baseline_run_id", "static_preview"],
    }


def _capability_schema() -> dict:
    """Shared Capability descriptor: single authority for schema + decode."""
    return {
        "type": ["object", "null"],
        "properties": {
            "execution": {"type": "string",
                          "enum": [item.value for item in ExecutionTier]},
            "selection": {"type": "boolean"},
            "lifecycle": {"type": "string",
                          "const": "cooperative-process-group"},
            "limitations": {"type": "array", "items": _reason_schema()},
        },
        "required": ["execution", "selection", "lifecycle", "limitations"],
    }


def _counts_schema() -> dict:
    """Shared Counts descriptor: single authority for schema + decode."""
    return {
        "type": ["object", "null"],
        "properties": {
            name: {"type": ["integer", "null"], "minimum": 0}
            for name in ("collected", "executed", "passed", "failed",
                         "skipped", "unknown")
        },
        "required": ["collected", "executed", "passed", "failed", "skipped",
                     "unknown"],
    }


def _timings_schema() -> dict:
    """Shared Timings descriptor: single authority for schema + decode."""
    return {
        "type": ["object", "null"],
        "properties": {
            name: {"type": ["number", "null"], "minimum": 0}
            for name in ("queue", "setup", "collection", "execution",
                         "finalization")
        },
        "required": ["queue", "setup", "collection", "execution",
                     "finalization"],
    }


def _attempt_schema() -> dict:
    """Shared attempt-record descriptor: single authority for schema + decode."""
    return {
        "type": "object",
        "properties": {
            "attempt_id": {"type": "string", "pattern": "^a(00[1-9]|010)$"},
            "phase": {"type": "string", "enum": sorted(RUN_PHASES)},
            "status": {"type": "string",
                       "enum": [item.value for item in Status]},
            "raw_exit_code": {"type": ["integer", "null"]},
            "final_exit_code": {"type": ["integer", "null"]},
            "source_valid": {"type": "boolean"},
            "inventory_complete": {"type": "boolean"},
            "timings": _timings_schema(),
        },
        "required": ["attempt_id", "phase", "status", "raw_exit_code",
                     "final_exit_code", "source_valid", "inventory_complete",
                     "timings"],
    }


def _readiness_schema() -> dict:
    """Shared Readiness descriptor: single authority for schema + decode."""
    return {
        "type": "object",
        "properties": {
            "area": {"type": "string", "enum": sorted(READINESS_AREAS)},
            "state": {"type": "string", "enum": sorted(READINESS_STATES)},
            "reasons": {"type": "array", "items": _reason_schema()},
        },
        "required": ["area", "state", "reasons"],
    }


def _finding_schema() -> dict:
    """Shared Finding descriptor: single authority for schema + decode."""
    return {
        "type": "object",
        "properties": {
            "code": {"type": "string", "enum": sorted(FINDING_CODES)},
            "severity": {"type": "string",
                         "enum": ["low", "medium", "high"]},
            "confidence": {"type": "string",
                           "enum": ["low", "medium", "high"]},
            "path": {"type": ["string", "null"]},
            "line": {"type": ["integer", "null"], "minimum": 1},
            "evidence_type": {"type": "string"},
            "consequence": {"type": "string"},
            "remediation": {"type": "string"},
            "verification": {"type": "string"},
        },
        "required": ["code", "severity", "confidence", "path", "line",
                     "evidence_type", "consequence", "remediation",
                     "verification"],
    }


def _lease_schema() -> dict:
    """Shared LeaseView descriptor: single authority for schema + decode."""
    return {
        "type": "object",
        "properties": {
            "run_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
            "checkout_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
            "state": {"type": "string",
                      "enum": [item.value for item in LeaseState]},
            "sequence": {"type": "integer", "minimum": 0},
            "requested_slots": {"type": "integer", "minimum": 1, "maximum": 64},
            "slots": {"type": "integer", "minimum": 0, "maximum": 64},
            "memory_estimate_mb": {"type": ["integer", "null"], "minimum": 0},
            "reserved_memory_mb": {"type": ["integer", "null"], "minimum": 0},
            "phase": {"type": "string"},
            "age_s": {"type": "number", "minimum": 0},
            "queue_wait_s": {"type": "number", "minimum": 0},
            "ownership": {"type": "string",
                          "enum": ["certain", "uncertain", "gone"]},
            "fixture": {"type": "boolean"},
            "reasons": {"type": "array", "items": _reason_schema()},
        },
        "required": ["run_id", "checkout_id", "state", "sequence",
                     "requested_slots", "slots", "memory_estimate_mb",
                     "reserved_memory_mb", "phase", "age_s", "queue_wait_s",
                     "ownership", "fixture", "reasons"],
    }


def _obligation_schema() -> dict:
    """Shared Obligation descriptor: single authority for schema + decode."""
    return {
        "type": "object",
        "properties": {
            "file": {"type": ["string", "null"]},
            "test_id": {"type": ["string", "null"]},
            "sequence": {"type": "integer", "minimum": 0},
            "source_digest": {"type": ["string", "null"],
                              "pattern": "^([0-9a-f]{64})$"},
            "compatibility": {"type": ["string", "null"]},
            "reason": {"type": "string"},
        },
        "required": ["file", "test_id", "sequence", "source_digest",
                     "compatibility", "reason"],
    }


def _scan_limits_schema() -> dict:
    """Shared ScanLimits descriptor: single authority for schema + decode."""
    fields = {
        name: {"type": "integer", "minimum": 0}
        for name in ("entries", "files", "file_bytes", "total_bytes",
                     "findings", "output_bytes", "depth", "ast_nodes")
    }
    fields["elapsed_s"] = {"type": "number", "minimum": 0}
    return {
        "type": "object",
        "properties": fields,
        "required": ["entries", "files", "file_bytes", "total_bytes",
                     "findings", "output_bytes", "elapsed_s", "depth",
                     "ast_nodes"],
    }


def _scan_usage_schema() -> dict:
    """Shared ScanUsage descriptor: single authority for schema + decode."""
    fields = {
        name: {"type": "integer", "minimum": 0}
        for name in ("entries", "files", "file_bytes", "total_bytes",
                     "findings", "output_bytes", "skipped")
    }
    fields["elapsed_s"] = {"type": "number", "minimum": 0}
    fields["truncated"] = {"type": "boolean"}
    return {
        "type": "object",
        "properties": fields,
        "required": ["entries", "files", "file_bytes", "total_bytes",
                     "findings", "output_bytes", "elapsed_s", "skipped",
                     "truncated"],
    }


def _selection_schema() -> dict:
    """The nullable R34 ``selection`` block of a run document."""
    counter = {"type": ["integer", "null"], "minimum": 0}
    count = {"type": "integer", "minimum": 0}
    return {
        "type": ["object", "null"],
        "properties": {
            "engine": {"type": ["string", "null"],
                       "enum": sorted(SELECTION_ENGINES) + [None]},
            "iteration": {"type": "boolean"},
            "run_now": counter,
            "deferred": counter,
            "full_reason": {"type": ["string", "null"]},
            "deferred_reasons": {
                "type": "array", "maxItems": SELECTION_JSON_MAX_REASONS,
                "items": {
                    "type": "object",
                    "properties": {
                        "code": {"type": "string",
                                 "enum": list(SELECTION_T2_CODES)},
                        "tests": count,
                        "paths": {"type": "array",
                                  "maxItems": SELECTION_JSON_MAX_REASON_PATHS,
                                  "items": {"type": "string"}},
                    },
                    "required": ["code", "tests", "paths"],
                },
            },
            "deferred_files": {
                "type": "array", "maxItems": SELECTION_JSON_MAX_FILES,
                "items": {
                    "type": "object",
                    "properties": {"file": {"type": "string"}, "tests": count},
                    "required": ["file", "tests"],
                },
            },
            "deferred_files_truncated": {"type": "boolean"},
            "observers": {
                "type": "object",
                "properties": {
                    "promoted": count, "deferred": count,
                    "fingerprint": {
                        "type": ["string", "null"],
                        "enum": sorted(SELECTION_FINGERPRINT_OUTCOMES) + [None]},
                },
                "required": ["promoted", "deferred", "fingerprint"],
            },
            "gate": {
                "type": ["object", "null"],
                "properties": {name: count for name in (
                    "previously_deferred", "failed", "observers_learned",
                    "observers_evicted", "unlearned", "demoted")},
                "required": ["previously_deferred", "failed",
                             "observers_learned", "observers_evicted",
                             "unlearned", "demoted"],
            },
        },
        "required": ["engine", "iteration", "run_now", "deferred",
                     "full_reason", "deferred_reasons", "deferred_files",
                     "deferred_files_truncated", "observers", "gate"],
    }


def _run_data_schema(*, selection: bool) -> dict:
    schema = _run_data_core_schema()
    if selection:
        schema["properties"]["selection"] = _selection_schema()
    return schema


def _run_data_core_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "run_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
            "project_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
            "checkout_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
            "mode": {"type": "string", "enum": [item.value for item in Mode]},
            "status": {"type": "string", "enum": [item.value for item in Status]},
            "phase": {"type": "string",
                      "enum": sorted(RUN_PHASES)},
            "started_at": {"type": "string"},
            "finished_at": {"type": "string"},
            "plan": _plan_schema(),
            "command": _command_schema(),
            "granted_workers": {"type": ["integer", "null"], "minimum": 1},
            "memory_estimate_mb": {"type": ["integer", "null"], "minimum": 0},
            "reserved_memory_mb": {"type": ["integer", "null"], "minimum": 0},
            "runner_exit_code": {"type": ["integer", "null"]},
            "exit_code": {"type": "integer"},
            "exit_origin": {"type": "string", "enum": sorted(EXIT_ORIGINS)},
            "signal": {"type": ["integer", "null"]},
            "source_valid": {"type": "boolean"},
            "full_gate_eligible": {"type": "boolean"},
            "baseline_published": {"type": "boolean"},
            "counts": _counts_schema(),
            "timings": _timings_schema(),
            "attempts": {"type": "array", "items": _attempt_schema()},
            "reasons": {"type": "array", "items": _reason_schema()},
            "limitations": {"type": "array", "items": _reason_schema()},
            "artifact_id": {"type": ["string", "null"]},
        },
        "required": ["run_id", "project_id", "checkout_id", "mode", "status",
                     "phase", "started_at", "finished_at", "plan", "command",
                     "granted_workers", "memory_estimate_mb",
                     "reserved_memory_mb", "runner_exit_code", "exit_code",
                     "exit_origin", "signal", "source_valid",
                     "full_gate_eligible", "baseline_published", "counts",
                     "timings", "attempts", "reasons", "limitations",
                     "artifact_id"],
    }


def _config_summary_schema() -> dict:
    """Shared ConfigSummary descriptor: single authority for schema + decode."""
    return {
        "type": ["object", "null"],
        "properties": {
            "project_id": {"type": "string",
                           "pattern": "^[0-9a-f]{32}$"},
            "runner_kind": {"type": "string",
                            "enum": [item.value for item in RunnerKind]},
            "workers": {"type": "integer", "minimum": 1, "maximum": 64},
            "commands": {"type": "array", "items": _command_schema(),
                         "minItems": 2, "maxItems": 2},
            "setup_configured": {"type": "boolean"},
            "setup_network": {"type": "boolean"},
            "setup_lifecycle_scripts": {"type": "boolean"},
            "selection_enabled": {"type": "boolean"},
            "closed_inputs": {"type": "boolean"},
        },
        "required": ["project_id", "runner_kind", "workers", "commands",
                     "setup_configured", "setup_network",
                     "setup_lifecycle_scripts", "selection_enabled",
                     "closed_inputs"],
    }


def _effective_limits_schema() -> dict:
    """Shared EffectiveLimits descriptor: single authority for schema + decode."""
    return {
        "type": "object",
        "properties": {
            "max_slots": {"type": ["integer", "null"],
                          "minimum": 1, "maximum": 64},
            "max_jobs": {"type": ["integer", "null"],
                         "minimum": 1, "maximum": 64},
            "memory_mb": {"type": ["integer", "null"],
                          "minimum": 64, "maximum": 1048576},
            "repo_workers": {"type": ["integer", "null"],
                             "minimum": 1, "maximum": 64},
        },
        "required": ["max_slots", "max_jobs", "memory_mb", "repo_workers"],
    }


def _aa_citation_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "start_line": {"type": "integer", "minimum": 1,
                           "maximum": 2147483647},
            "end_line": {"type": "integer", "minimum": 1,
                         "maximum": 2147483647},
            "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        },
        "required": ["path", "start_line", "end_line", "sha256"],
    }


def _aa_execution_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "status": {"type": "string",
                       "enum": ["executable", "caveat", "not-executable"]},
            "detail": {"type": "string", "minLength": 1, "maxLength": 512},
            "fix": {"type": ["string", "null"], "minLength": 1,
                    "maxLength": 512},
        },
        "required": ["status", "detail", "fix"],
        "additionalProperties": False,
    }


def _aa_row_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "id": {"type": "string",
                   "enum": list(AGENT_ASSESSMENT_CHECKLIST_IDS)},
            "status": {"type": "string",
                       "enum": ["satisfied", "gap", "unknown",
                                "not-applicable"]},
            "rationale": {"type": "string"},
            "evidence": {"type": "array", "items": _aa_citation_schema(),
                         "minItems": 0, "maxItems": 16},
            "label": {"type": "string", "minLength": 1, "maxLength": 64},
        },
        "required": ["id", "status", "rationale", "evidence"],
    }


def _aa_finding_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "id": {"type": "string",
                   "enum": list(AGENT_ASSESSMENT_CHECKLIST_IDS)},
            "summary": {"type": "string"},
            "suggested_change": {"type": "string"},
            "recipe_id": {"type": ["string", "null"]},
            "evidence": {"type": "array", "items": _aa_citation_schema(),
                         "minItems": 1, "maxItems": 16},
        },
        "required": ["id", "summary", "suggested_change", "recipe_id",
                     "evidence"],
    }


def _aa_score_schema() -> dict:
    bound = len(AGENT_ASSESSMENT_CHECKLIST_IDS)
    return {
        "type": ["object", "null"],
        "properties": {
            "satisfied": {"type": "integer", "minimum": 0,
                          "maximum": bound},
            "applicable": {"type": "integer", "minimum": 1,
                           "maximum": bound},
            "percent": {"type": "integer", "minimum": 0, "maximum": 100},
        },
        "required": ["satisfied", "applicable", "percent"],
    }


def _aa_limitation_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "code": {"type": "string",
                     "enum": sorted(AGENT_ASSESSMENT_LIMITATION_CODES)},
            "message": {"type": "string"},
            "paths": {"type": "array", "items": {"type": "string"},
                      "maxItems": 16},
        },
        "required": ["code", "message", "paths"],
    }


def _aa_child_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "project_id": {"type": "string",
                           "pattern": "^[0-9a-f]{32}$"},
            "scope": {"type": "string"},
            "packet_sha256": {"type": "string",
                              "pattern": "^[0-9a-f]{64}$"},
            "rows": {"type": "array", "items": _aa_row_schema(),
                     "minItems": len(AGENT_ASSESSMENT_CHECKLIST_IDS),
                     "maxItems": len(AGENT_ASSESSMENT_CHECKLIST_IDS)},
            "score": _aa_score_schema(),
            "findings": {"type": "array", "items": _aa_finding_schema()},
            "limitations": {"type": "array",
                            "items": _aa_limitation_schema(),
                            "maxItems": 64},
            "execution": _aa_execution_schema(),
        },
        "required": ["project_id", "scope", "packet_sha256", "rows",
                     "score", "findings", "limitations"],
    }


def _agent_assessment_data_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "schema": {"type": "string",
                       "const": "ptest.agent-assessment/v1"},
            "provider": {
                "type": "object",
                "properties": {
                    "name": {"type": "string",
                             "enum": sorted(AGENT_ASSESSMENT_PROVIDERS)},
                    "cli_version": {"type": "string"},
                    "profile": {"type": "string"},
                },
                "required": ["name", "cli_version", "profile"],
            },
            "children": {"type": "array", "items": _aa_child_schema(),
                         "minItems": 1, "maxItems": 256},
            "limitations": {"type": "array",
                            "items": _aa_limitation_schema(),
                            "maxItems": 64},
            "publication": {
                "type": "object",
                "properties": {
                    "status": {"type": "string",
                               "enum": sorted(
                                   AGENT_ASSESSMENT_PUBLICATION_STATUSES)},
                    "path": {"type": "string",
                             "const": "recommendations.md"},
                    "sha256": {"type": "string",
                               "pattern": "^[0-9a-f]{64}$"},
                },
                "required": ["status", "path", "sha256"],
            },
        },
        "required": ["schema", "provider", "children", "limitations",
                     "publication"],
    }


PUBLIC_SCHEMAS: dict = {
    "run": _envelope_schema("run", _run_data_schema(selection=True)),
    "plan": _envelope_schema("plan", _plan_schema()),
    "where": _envelope_schema("where", {
        "type": "object",
        "properties": {
            "root": {"type": "string"},
            "config_path": {"type": ["string", "null"]},
            "initialized": {"type": "boolean"},
            "runner_kind": {"type": ["string", "null"],
                            "enum": [item.value for item in RunnerKind] + [None]},
            "capability": _capability_schema(),
            "commands": {"type": "array", "items": _command_schema()},
            "effective_limits": _effective_limits_schema(),
            "provenance": {"type": "array", "items": {"type": "string"}},
            "warnings": {"type": "array", "items": _reason_schema()},
            "domain_root": {"type": ["string", "null"]},
            "domain_from_env": {"type": "boolean"},
        },
        "required": ["root", "config_path", "initialized", "runner_kind",
                     "capability", "commands", "effective_limits",
                     "provenance", "warnings"],
    }),
    "status": _envelope_schema("status", {
        "type": "object",
        "properties": {
            "effective_limits": _effective_limits_schema(),
            "queued": {"type": "array", "items": _lease_schema()},
            "active": {"type": "array", "items": _lease_schema()},
            "domain_root": {"type": ["string", "null"]},
            "domain_from_env": {"type": "boolean"},
        },
        "required": ["effective_limits", "queued", "active"],
    }),
    "history": _envelope_schema("history", {
        "type": "object",
        "properties": {
            "summaries": {"type": "array",
                          "items": _run_data_schema(selection=False)},
            "obligations": {"type": "array", "items": _obligation_schema()},
        },
        "required": ["summaries", "obligations"],
    }),
    "init": _envelope_schema("init", {
        "type": "object",
        "properties": {
            "action": {"type": "string",
                       "enum": ["created", "preview", "existing"]},
            "target": {"type": "string"},
            "exists": {"type": "boolean"},
            "warnings": {"type": "array", "items": _reason_schema()},
            "config": _config_summary_schema(),
            "commit_paths": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["action", "target", "exists", "warnings", "config"],
    }),
    "register": _envelope_schema("register", {
        "type": "object",
        "properties": {
            "root": {"type": "string"},
            "initialized": {"type": "boolean"},
            "proposed_runner": {
                "type": ["string", "null"],
                "enum": [item.value for item in RunnerKind] + [None],
            },
            "commands": {"type": "array", "items": _command_schema()},
            "required_actions": {"type": "array",
                                 "items": {"type": "string",
                                           "enum": sorted(REQUIRED_ACTIONS)}},
            "warnings": {"type": "array", "items": _reason_schema()},
        },
        "required": ["root", "initialized", "proposed_runner", "commands",
                     "required_actions", "warnings"],
    }),
    "agent-assessment": _envelope_schema(
        "agent-assessment", _agent_assessment_data_schema()),
    "uninstall": _envelope_schema("uninstall", {
        "type": "object",
        "properties": {
            "root": {"type": "string"},
            "dry_run": {"type": "boolean"},
            "plan": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "action": {"type": "string",
                               "enum": ["remove", "kept", "skipped"]},
                    "target": {"type": "string"},
                    "detail": {"type": "string"},
                },
                "required": ["action", "target", "detail"],
            }},
            "result": {"type": "object", "properties": {
                "removed": {"type": "array", "items": {"type": "string"}},
                "kept": {"type": "array", "items": {"type": "string"}},
                "skipped": {"type": "array", "items": {"type": "string"}},
                "nothing_to_remove": {"type": "boolean"},
                "applied": {"type": "boolean"},
            }, "required": ["removed", "kept", "skipped",
                            "nothing_to_remove", "applied"]},
            "self": {"type": "object", "properties": {
                "requested": {"type": "boolean"},
                "root": {"type": ["string", "null"]},
                "removed": {"type": "boolean"},
                "path_symlink_removed": {"type": "boolean"},
                "kept": {"type": "array", "items": {"type": "string"}},
            }, "required": ["requested", "root", "removed",
                            "path_symlink_removed", "kept"]},
            "domain_root": {"type": ["string", "null"]},
            "domain_from_env": {"type": "boolean"},
        },
        "required": ["root", "dry_run", "plan", "result", "self"],
    }),
    "update": _envelope_schema("update", {
        "type": "object",
        "properties": {
            "running_version": {"type": "string"},
            "target_version": {"type": "string"},
            "action": {"type": "string", "enum": list(_UPDATE_ACTIONS)},
            "check_only": {"type": "boolean"},
            "install_root": {"type": ["string", "null"]},
        },
        "required": ["running_version", "target_version", "action",
                     "check_only", "install_root"],
    }),
}

PROTOCOL_V1_DESCRIPTOR: dict = {
    "protocol": PROTOCOL_VERSION,
    "control_frame": {
        "protocol": GUARD_PROTOCOL_VERSION,
        "prefix": "uint32-big-endian-byte-length",
        "encoding": "utf-8-json-object",
        "max_bytes": CONTROL_FRAME_MAX_BYTES,
        "max_nesting": CONTROL_FRAME_MAX_NESTING,
        "required": ["protocol", "run_id", "nonce", "kind", "payload"],
        "kinds": {
            "cancel": {"signal": [2, 15]},
            "parent-closing": {},
            "registered": {"guard": "ProcessIdentity"},
            "phase": {"phase": "setup|discovery|execution|finalization",
                      "attempt_id": "string|null"},
            "runner-facts": {
                "attempt_id": "string",
                "phase": "setup|execution",
                "raw_exit_code": "integer|null",
                "report_name": "string|null",
                "problem": "Problem|null",
            },
            "draining": {"provisional_artifact_id": "string|null"},
            "attempt-ready": {
                "attempt_id": "string",
                "previous_attempt_id": "string|null",
                "generation": "integer",
                "gate_token": "lowercase-hex-32",
                "deadline_monotonic": "finite-number",
            },
            "attempt-decision": {
                "attempt_id": "string",
                "generation": "integer",
                "gate_token": "lowercase-hex-32",
                "action": "continue|stop",
                "reason": "decision-stop-reason|null",
            },
        },
    },
    "launch_manifest": {
        "protocol": GUARD_PROTOCOL_VERSION,
        "prefix": "uint32-big-endian-byte-length",
        "encoding": "utf-8-json-object",
        "max_bytes": MANIFEST_MAX_BYTES,
        "max_nesting": MANIFEST_MAX_NESTING,
        "required": ["protocol", "domain", "grant", "setup", "attempts",
                     "attempt_ids", "setup_timeout_s", "attempt_timeout_s",
                     "compound_timeout_s"],
        "attempts": {"min_items": 1, "max_items": 10},
    },
    "bridge_event": {
        "encoding": "utf-8-json-lines",
        "protocol": PROTOCOL_VERSION,
        "required": ["protocol", "run_id", "nonce", "event"],
        "events": ["inventory", "test-outcome", "terminal"],
        "max_events": PROTOCOL_MAX_EVENTS,
        "max_line_bytes": LINE_MAX_BYTES,
        "max_depth": PROTOCOL_MAX_DEPTH,
    },
    "limits": {
        "max_prompt_bytes": MAX_PROMPT_BYTES,
        "native_report_max_bytes": NATIVE_REPORT_MAX_BYTES,
        "native_report_max_tests": NATIVE_REPORT_MAX_TESTS,
        "test_id_max_bytes": TEST_ID_MAX_BYTES,
    },
}


def display_setup(argv: object) -> str:
    """Setup argv as shown to people: a ``sh -c`` script shows just the script."""
    parts = [str(part) for part in (argv or ())]
    if len(parts) == 3 and parts[:2] == ["sh", "-c"]:
        return parts[2]
    return " ".join(parts)
