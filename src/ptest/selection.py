"""Pure, conservative mapping from a static snapshot to a test plan."""
from __future__ import annotations

import functools
import hashlib
from dataclasses import replace

from . import archive
from . import contracts as C


def _reason(code: str, message: str, paths: tuple = ()) -> C.Reason:
    return C.Reason(code=code, message=message, paths=paths)


def _policy_digest(config: C.Config) -> str:
    return hashlib.sha256(repr(config.selection).encode()).hexdigest()


def _matches(path: str, patterns: tuple) -> bool:
    """Policy entries are literal path prefixes, including metacharacters."""
    return any(path == item or path.startswith(item + "/") for item in patterns)


def _overlaps(left: str, right: str) -> bool:
    return _matches(left, (right,)) or _matches(right, (left,))


#: Tool outputs no test reads, exempt at the project root without any
#: configuration: graphify's knowledge graph and the ruff and mypy caches.
BUILTIN_OUTPUTS = ("graphify-out", ".ruff_cache", ".mypy_cache")

#: The tool caches among them are non-inputs at any depth (a package or a
#: monorepo child keeps its own); a path component names them (0.7.4 G10).
BUILTIN_CACHE_DIRS = (".ruff_cache", ".mypy_cache")


def in_builtin_cache(policy: C.SelectionPolicy, path: str) -> bool:
    """A path below a ``.ruff_cache``/``.mypy_cache`` directory at any depth.

    The config wins: a declared entry equal to or inside that cache
    directory keeps the path an input, like the root built-ins above.
    Child-scope ``../`` aliases never match (they name root-level files).
    """
    if path.startswith("../"):
        return False
    parts = path.split("/")
    for index, part in enumerate(parts):
        if part not in BUILTIN_CACHE_DIRS:
            continue
        prefix = "/".join(parts[:index + 1])
        claimed = (policy.input_roots + policy.full_triggers + policy.always
                   + policy.ignored_inputs + policy.no_tests
                   + tuple(p for group in policy.groups
                           for p in group.sources + group.tests))
        return not any(item == prefix or item.startswith(prefix + "/")
                       for item in claimed)
    return False


@functools.lru_cache(maxsize=64)
def non_input_outputs(policy: C.SelectionPolicy, test_roots: tuple = ()) -> tuple:
    """Declared non-input outputs plus every built-in no config entry claims.

    The config wins: a built-in overlapping an input, trigger, exclusion,
    group or test root is dropped, so it can never hide a declared input
    or make a valid policy invalid. Built-ins are not policy fields, so
    the policy digest (and every baseline) is unchanged by them.
    """
    claimed = (policy.input_roots + policy.full_triggers + policy.always
               + policy.ignored_inputs + policy.no_tests + tuple(test_roots)
               + tuple(path for group in policy.groups
                       for path in group.sources + group.tests))
    builtin = tuple(item for item in BUILTIN_OUTPUTS
                    if item not in policy.non_input_outputs
                    and not any(_overlaps(item, other) for other in claimed))
    return policy.non_input_outputs + builtin


def declarable(ignored: list[str], snapshot: C.InputSnapshot) -> list[str]:
    """Collapse ignored files to the shortest directory holding no tracked,
    untracked or deleted path, so declaring it can never hide another file."""
    ignored_set = set(ignored)
    protected = {item.path for item in snapshot.files if item.path not in ignored_set}
    protected.update(path for change in snapshot.changes if change.kind != "ignored"
                     for path in (change.old, change.new) if path)
    protected_dirs = {"/".join(path.split("/")[:index])
                      for path in protected for index in range(1, path.count("/") + 1)}
    declare = []
    for path in ignored:
        parts = path.split("/")
        chosen = path
        for index in range(1, len(parts)):
            prefix = "/".join(parts[:index])
            if prefix not in protected_dirs:
                chosen = prefix
                break
        declare.append(chosen)
    return sorted(dict.fromkeys(declare))


def _invalid_policy(policy: C.SelectionPolicy, test_roots: tuple = ()) -> bool:
    protected = (policy.input_roots + policy.full_triggers + policy.always
                 + policy.ignored_inputs + test_roots + (".ptest.toml",))
    grouped = tuple(path for group in policy.groups for path in group.sources + group.tests)
    entries = protected + grouped + policy.no_tests + policy.non_input_outputs
    # A bare "." names the checkout root itself (for example a vitest
    # child running everything below it). It is unambiguous — it can
    # never be an escape — so only longer dotted segments stay invalid.
    if any(not path or path.startswith("/") or (path != "."
            and any(part in ("", ".", "..") for part in path.split("/")))
           for path in entries):
        return True
    for prefix in policy.no_tests:
        if any(_overlaps(prefix, item) for item in protected + grouped + policy.non_input_outputs):
            return True
    for output in policy.non_input_outputs:
        if any(_overlaps(output, item) for item in protected + grouped):
            return True
    return False


def _expand(prefixes: tuple, inventory: set[str]) -> set[str] | None:
    selected: set[str] = set()
    for prefix in prefixes:
        matched = {path for path in inventory if _matches(path, (prefix,))}
        if not matched:
            return None
        selected.update(matched)
    return selected


def _full(request: C.RunRequest, snapshot: C.InputSnapshot, code: str, message: str) -> C.Plan:
    return C.Plan(mode=request.mode, execution="full", reasons=(_reason(code, message),),
                  input_digest=snapshot.digest, compatibility=snapshot.compatibility, static_preview=True)


def choose_plan(config: C.Config, snapshot: C.InputSnapshot,
                history: C.HistoryView, request: C.RunRequest) -> C.Plan:
    """Choose only proven group unions; ambiguity is an actual full gate."""
    if request.mode is C.Mode.FULL:
        return _full(request, snapshot, "full-gate-obligation", "explicit full request")
    if request.mode is C.Mode.SCOPED:
        return C.Plan(mode=request.mode, execution="scoped",
                      input_digest=snapshot.digest, compatibility=snapshot.compatibility, static_preview=True)
    policy = config.selection
    if not policy.enabled:
        return _full(request, snapshot, "selection-disabled", "selection is not enabled")
    if not policy.closed_inputs:
        return _full(request, snapshot, "selection-not-closed", "selection is not explicitly closed")
    if _invalid_policy(policy, config.runner.test_roots):
        return _full(request, snapshot, "policy-invalid", "exclusion overlaps an input contract or contains an unsafe prefix")
    if history.selection_quarantine is not None:
        return _full(
            request, snapshot, "selection-shadow-quarantine",
            "selection is quarantined pending a corrected shadow comparison")
    if snapshot.digest is None or snapshot.compatibility is None or snapshot.limitations or history.limitations:
        return _full(request, snapshot, "unknown-input", "static input evidence is incomplete")
    baseline = history.baseline
    if baseline is None:
        return _full(request, snapshot, "no-baseline", "no compatible baseline exists")
    if history.selection_disabled:
        return _full(request, snapshot, "selection-disabled", "history disabled selection")
    if snapshot.head is None or snapshot.baseline_head != baseline.head:
        return _full(request, snapshot, "incompatible-baseline", "snapshot does not cover this baseline's committed delta")
    if baseline.compatibility != snapshot.compatibility or baseline.policy_digest != _policy_digest(config):
        return _full(request, snapshot, "incompatible-baseline", "baseline compatibility or policy changed")
    if baseline.input_digest != snapshot.digest and not snapshot.changes:
        return _full(request, snapshot, "unknown-input", "fingerprint changed without a classifiable path")
    if not baseline.inventory.complete:
        return _full(request, snapshot, "incomplete-inventory", "baseline inventory is incomplete")
    if any(ob.file is None or ob.test_id is None for ob in history.obligations):
        return _full(request, snapshot, "full-gate-obligation", "whole-gate obligation remains")
    inventory = {record.file for record in baseline.inventory.tests}
    claimed = archive.claimed_by_config(config)
    if not claimed:
        # A test moved into tests_archive/ no longer exists at its old path;
        # no group, always prefix or obligation may bring it back (O10.3).
        inventory -= {change.old for change in snapshot.changes
                      if change.old is not None and change.new is not None
                      and archive.is_archive_path(change.new)
                      and not archive.is_archive_path(change.old)}
    selected: set[str] = set()
    for obligation in history.obligations:
        if obligation.file not in inventory:
            return _full(request, snapshot, "prior-failure", "failed test is absent from inventory")
        selected.add(obligation.file)
    for change in snapshot.changes:
        if change.kind not in {"added", "modified", "deleted", "renamed", "untracked", "ignored"}:
            return _full(request, snapshot, "unknown-input", "unclassified source change")
        if not claimed and any(archive.is_archive_path(path)
                               for path in (change.old, change.new)):
            # tests_archive/ is never an input (O10.3). A test moved into it
            # selects nothing; only a visible old path can still be a trigger.
            if change.old is not None and not archive.is_archive_path(change.old) \
                    and _matches(change.old, policy.full_triggers + (".ptest.toml",)):
                return _full(request, snapshot, "policy-changed", "full-trigger input changed")
            if change.new is not None and not archive.is_archive_path(change.new):
                paths = (change.new,)
                change = C.Change(old=None, new=change.new, kind="added")
            else:
                continue
        else:
            paths = tuple(path for path in (change.old, change.new) if path is not None)
        if change.kind in {"deleted", "renamed"} and paths and paths[0] in inventory:
            return _full(request, snapshot, "incomplete-inventory", "inventory test was deleted or renamed")
        for path in paths:
            if _matches(path, policy.full_triggers + (".ptest.toml",)):
                return _full(request, snapshot, "policy-changed", "full-trigger input changed")
            if _matches(path, policy.no_tests):
                continue
            if change.kind in {"untracked", "ignored"} and _matches(
                    path, non_input_outputs(policy, tuple(config.runner.test_roots))):
                continue
            if change.kind == "ignored" and not _matches(path, policy.ignored_inputs):
                return _full(request, snapshot, "unknown-input", "ignored input is not declared")
            involved = [group for group in policy.groups if _matches(path, group.sources) or _matches(path, group.tests)]
            if not involved:
                return _full(request, snapshot, "unknown-input", "changed path has no declared group")
            if path not in inventory and any(_matches(path, group.tests) for group in involved):
                return _full(request, snapshot, "incomplete-inventory", "changed test is absent from inventory")
            for group in involved:
                expanded = _expand(group.tests, inventory)
                if expanded is None:
                    return _full(request, snapshot, "incomplete-inventory", "group test prefix is absent from inventory")
                selected.update(expanded)
            if path in inventory:
                selected.add(path)
    if not selected:
        return C.Plan(mode=request.mode, execution="none", reasons=(_reason("no-tests-needed", "no relevant inputs changed"),),
                      input_digest=snapshot.digest, compatibility=snapshot.compatibility,
                      baseline_run_id=baseline.run_id, static_preview=True)
    always = _expand(policy.always, inventory)
    if always is None:
        return _full(request, snapshot, "incomplete-inventory", "always test prefix is absent from inventory")
    selected.update(always)
    if not selected.issubset(inventory):
        return _full(request, snapshot, "incomplete-inventory", "selected test is absent from inventory")
    if len(selected) / max(1, len(inventory)) >= policy.full_ratio:
        return _full(request, snapshot, "full-gate-obligation", "selection reaches full ratio")
    return C.Plan(mode=request.mode, execution="selected", files=tuple(sorted(selected)),
                  input_digest=snapshot.digest, compatibility=snapshot.compatibility,
                  baseline_run_id=baseline.run_id, static_preview=True)


def choose_shadow_plans(
        config: C.Config, snapshot: C.InputSnapshot,
        history: C.HistoryView, request: C.RunRequest,
        support: C.CompoundSupport) -> C.ShadowPlans:
    """Build a genuine selected/full diagnostic pair without side effects."""
    if not isinstance(support, C.CompoundSupport):
        raise TypeError("shadow support must be CompoundSupport")
    diagnostic_history = history
    quarantine = history.selection_quarantine
    if quarantine is not None:
        unrelated = tuple(
            item for item in history.limitations
            if item.code != "selection-shadow-quarantine")
        if not unrelated:
            diagnostic_history = replace(
                history, selection_quarantine=None, limitations=(),
                selection_disabled=False)
    selected = choose_plan(config, snapshot, diagnostic_history, request)
    if (not support.selection or support.profile is None
            or support.limitations):
        selected = _full(
            request, snapshot, "unsupported-capability",
            "the runner profile is not qualified for selected/full comparison")
    full = _full(
        request, snapshot, "full-gate-obligation",
        "shadow comparison requires the configured full gate")
    return C.ShadowPlans(
        selected=selected, full=full, quarantine=quarantine)
