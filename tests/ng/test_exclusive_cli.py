"""ptest exclusive: grammar, dispatch, help and exit-code passthrough.

``ptest.exclusive.run_exclusive`` is monkeypatched with a recording fake
(``raising=False``); the real behaviour is covered by later tasks.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ptest import contracts as C
from ptest.cli import main, parse_argv


def _patch_exclusive(monkeypatch, result=0, *, problem=None):
    calls = []

    def fake(domain, argv, cwd, *, queue_timeout_s, timeout_s, quiet, verbose):
        calls.append({"domain": domain, "argv": argv, "cwd": cwd,
                      "queue_timeout_s": queue_timeout_s,
                      "timeout_s": timeout_s, "quiet": quiet,
                      "verbose": verbose})
        if problem is not None:
            raise problem
        return result

    monkeypatch.setattr("ptest.exclusive.run_exclusive", fake, raising=False)
    return calls


def _no_update_check(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("exclusive must be exempt from the update check")

    monkeypatch.setattr("ptest.update.startup_check", forbidden)


def test_parse_exclusive_argv_after_double_dash():
    parsed = parse_argv(["exclusive", "--", "make", "check", "ALL=1"])
    assert parsed.command == "exclusive"
    assert parsed.exclusive_argv == ("make", "check", "ALL=1")


def test_options_before_double_dash():
    parsed = parse_argv(["exclusive", "--queue-timeout", "60", "--timeout",
                         "30", "-q", "-v", "--", "true"])
    assert parsed.queue_timeout_s == 60
    assert parsed.timeout_s == 30
    assert parsed.quiet and parsed.verbose
    assert parsed.exclusive_argv == ("true",)


def test_argv_is_literal_after_double_dash():
    argv = ["ptest", "--full", "-q", "--queue-timeout", "5", "--help", "-h",
            "--json"]
    parsed = parse_argv(["exclusive", "--", *argv])
    assert parsed.exclusive_argv == tuple(argv)
    assert parsed.quiet is False
    assert parsed.queue_timeout_s == 14400
    assert parsed.command == "exclusive"


@pytest.mark.parametrize("argv", [
    ("exclusive",), ("exclusive", "make"), ("exclusive", "--"),
])
def test_missing_double_dash_or_empty_command_exits_two_without_call(
        tmp_path, monkeypatch, capsys, argv):
    monkeypatch.chdir(tmp_path)
    calls = _patch_exclusive(monkeypatch)
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    lines = captured.err.strip().splitlines()
    assert len(lines) == 1 and lines[0].startswith("ptest: ")
    assert calls == []


@pytest.mark.parametrize("argv", [
    ("exclusive", "--full", "--", "true"),
    ("exclusive", "--bogus", "--", "true"),
    ("exclusive", "-q", "-q", "--", "true"),
    ("exclusive", "--timeout", "5", "--timeout", "6", "--", "true"),
])
def test_unknown_or_repeated_option_exits_two(
        tmp_path, monkeypatch, capsys, argv):
    monkeypatch.chdir(tmp_path)
    calls = _patch_exclusive(monkeypatch)
    assert main(argv) == 2
    assert capsys.readouterr().err.startswith("ptest: ")
    assert calls == []


@pytest.mark.parametrize("value", ["0", "86401"])
def test_queue_timeout_out_of_range_exits_two(
        tmp_path, monkeypatch, capsys, value):
    monkeypatch.chdir(tmp_path)
    calls = _patch_exclusive(monkeypatch)
    assert main(("exclusive", "--queue-timeout", value, "--", "true")) == 2
    assert capsys.readouterr().err.startswith("ptest: ")
    assert calls == []


@pytest.mark.parametrize("command", [
    ["x"] * 257,
    ["x" * (16 * 1024 + 1)],
    ["a\x00b"],
])
def test_argv_over_limits_exits_two_before_queue(
        tmp_path, monkeypatch, capsys, command):
    monkeypatch.chdir(tmp_path)
    calls = _patch_exclusive(monkeypatch)
    assert main(("exclusive", "--", *command)) == 2
    captured = capsys.readouterr()
    lines = captured.err.strip().splitlines()
    assert len(lines) == 1 and lines[0].startswith("ptest: ")
    assert calls == []


@pytest.mark.parametrize("code", [0, 3, 70])
def test_dispatch_passes_fixture_domain_cwd_and_options(
        case, tmp_path, monkeypatch, capsys, code):
    domain = case.domain().root
    monkeypatch.chdir(tmp_path)
    _no_update_check(monkeypatch)
    calls = _patch_exclusive(monkeypatch, code)
    assert main(("--fixture-domain", str(domain), "exclusive", "--",
                 "true")) == code
    assert len(calls) == 1
    call = calls[0]
    assert call["domain"].root == domain
    assert call["argv"] == ("true",)
    assert call["cwd"] == Path.cwd()
    assert call["timeout_s"] is None
    assert call["queue_timeout_s"] == 14400
    assert call["quiet"] is False and call["verbose"] is False


def test_no_next_line_and_no_update_check(case, tmp_path, monkeypatch, capsys):
    domain = case.domain().root
    monkeypatch.chdir(tmp_path)
    _no_update_check(monkeypatch)
    _patch_exclusive(monkeypatch, 3)
    assert main(("--fixture-domain", str(domain), "exclusive", "--",
                 "true")) == 3
    captured = capsys.readouterr()
    assert "ptest: next:" not in captured.err
    assert captured.err == ""


def test_ptest_problem_prints_one_error_line_and_keeps_its_code(case, tmp_path, monkeypatch, capsys):
    domain = case.domain().root
    monkeypatch.chdir(tmp_path)
    _patch_exclusive(monkeypatch, problem=C.Problem(
        code="queue-timeout", message="waited too long", phase="scheduler"))
    assert main(("--fixture-domain", str(domain), "exclusive", "--",
                 "true")) == 75
    lines = capsys.readouterr().err.strip().splitlines()
    assert lines == ["ptest: queue-timeout: waited too long"]


def test_json_after_exclusive_is_the_commands(case, tmp_path, monkeypatch, capsys):
    domain = case.domain().root
    monkeypatch.chdir(tmp_path)
    calls = _patch_exclusive(monkeypatch, 0)
    assert main(("--fixture-domain", str(domain), "exclusive", "--",
                 "tool", "--json")) == 0
    assert calls[0]["argv"] == ("tool", "--json")


def test_bare_exclusive_beside_exclusive_dir_names_both(
        tmp_path, monkeypatch, capsys):
    (tmp_path / "exclusive").mkdir()
    monkeypatch.chdir(tmp_path)
    calls = _patch_exclusive(monkeypatch)
    assert main(("exclusive",)) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ptest ./exclusive" in captured.err
    assert "ptest exclusive -- <command>" in captured.err
    assert calls == []


def test_help_topic_and_overview(tmp_path, monkeypatch, capsys):
    from ptest import help as help_api

    monkeypatch.chdir(tmp_path)
    _no_update_check(monkeypatch)
    calls = _patch_exclusive(monkeypatch)
    assert main(("help", "exclusive")) == 0
    direct = capsys.readouterr()
    assert direct.out.strip() == help_api.topic("exclusive").strip()
    assert direct.err == ""
    assert main(("exclusive", "--help")) == 0
    shown = capsys.readouterr()
    assert shown.out == direct.out and shown.err == ""
    assert main(("--help",)) == 0
    overview = capsys.readouterr().out
    assert ("  ptest exclusive -- <command>      # run a command holding the "
            "whole machine (see ptest help exclusive)") in overview.splitlines()
    topic_line = next(line for line in overview.splitlines()
                      if line.startswith("  ptest help <topic>"))
    assert "exclusive" in topic_line
    assert calls == []
