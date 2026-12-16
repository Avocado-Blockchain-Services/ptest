"""Jest scope-pattern translation and hostile input (spec 0.12.0, J5/J24).

Positional scope tokens become anchored, escaped regex patterns after a
final ``--``; literal tokens (from the first token starting with ``-``) pass
through as typed. Every regex character is escaped, so a token can only ever
match itself.
"""
from __future__ import annotations

import re

import pytest

from ptest import contracts as C
from ptest.adapters import jest as jest_adapter


def _split(root, *scope):
    return jest_adapter.split_scope(root, tuple(scope))


def test_directory_file_and_missing_file(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.test.js").write_text("x", encoding="utf-8")
    root_text = str(tmp_path)
    esc_root = jest_adapter.escape_pattern(root_text)

    literal, tail = _split(tmp_path, "src")
    assert literal == ()
    assert tail == ("--", f"^{esc_root}/{jest_adapter.escape_pattern('src')}/")

    literal, tail = _split(tmp_path, "src/a.test.js")
    assert literal == ()
    assert tail == ("--", f"^{esc_root}/{jest_adapter.escape_pattern('src/a.test.js')}$")

    literal, tail = _split(tmp_path, "missing.test.js")
    assert literal == ()
    assert tail == ("--", f"^{esc_root}/{jest_adapter.escape_pattern('missing.test.js')}$")


def test_dot_with_another_path_gives_no_pattern(tmp_path):
    literal, tail = _split(tmp_path, ".", "src/a.test.js")

    assert literal == ()
    assert tail == ()


def test_nextjs_segment_path_is_escaped(tmp_path):
    nested = tmp_path / "app" / "[slug]"
    nested.mkdir(parents=True)
    (nested / "page.test.tsx").write_text("x", encoding="utf-8")

    literal, tail = _split(tmp_path, "app/[slug]/page.test.tsx")

    esc_root = jest_adapter.escape_pattern(str(tmp_path))
    assert literal == ()
    assert tail == ("--", f"^{esc_root}/{jest_adapter.escape_pattern('app/[slug]/page.test.tsx')}$")


def test_root_with_space_and_plus_is_escaped(tmp_path):
    root = tmp_path / "my proj+v1"
    root.mkdir()
    (root / "src").mkdir()
    (root / "src" / "a.test.js").write_text("x", encoding="utf-8")

    literal, tail = _split(root, "src/a.test.js")

    esc_root = jest_adapter.escape_pattern(str(root))
    assert " " in esc_root and "\\+" in esc_root
    assert literal == ()
    assert tail == ("--", f"^{esc_root}/{jest_adapter.escape_pattern('src/a.test.js')}$")


@pytest.mark.parametrize("scope", ["..", "../escape", "/absolute/path", "a\x01b", "a\x7fb"])
def test_hostile_scopes_are_refused(tmp_path, scope):
    with pytest.raises(C.Problem, match="native-config-invalid: jest scope is not a safe relative path"):
        _split(tmp_path, scope)


@pytest.mark.parametrize("token", [".*", "(?!x)", "[a-z]", "a|b", "trail$", "x" * 5000])
def test_regex_text_scopes_match_only_themselves(tmp_path, token):
    literal, tail = _split(tmp_path, token)

    esc_root = jest_adapter.escape_pattern(str(tmp_path))
    assert literal == ()
    assert tail == ("--", f"^{esc_root}/{jest_adapter.escape_pattern(token)}$")


def test_patterns_match_only_the_intended_absolute_path(tmp_path):
    (tmp_path / "src" / "nested").mkdir(parents=True)
    (tmp_path / "src" / "nestedmore").mkdir(parents=True)
    (tmp_path / "tests_archive" / "src" / "nested").mkdir(parents=True)
    _literal, tail = _split(tmp_path, "src/nested")
    pattern = tail[1]

    assert re.search(pattern, str(tmp_path / "src" / "nested" / "x.test.js"))
    assert not re.search(pattern, str(tmp_path / "src" / "nestedmore" / "y.test.js"))
    assert not re.search(pattern, str(tmp_path / "tests_archive" / "src" / "nested" / "z.test.js"))
    assert not re.search(pattern, str(tmp_path / "src" / "nested"))

    _literal, tail = _split(tmp_path, "src/nested/x.test.js")
    file_pattern = tail[1]
    assert re.search(file_pattern, str(tmp_path / "src" / "nested" / "x.test.js"))
    assert not re.search(file_pattern, str(tmp_path / "src" / "nested" / "x.test.jsx"))
    assert not re.search(file_pattern, str(tmp_path / "src" / "nested" / "x.test.js.bak"))


def test_literal_tokens_after_first_dash_stay_typed(tmp_path):
    (tmp_path / "src").mkdir()
    literal, tail = _split(tmp_path, "src", "-t", "adds", "--changedSince=abc")

    esc_root = jest_adapter.escape_pattern(str(tmp_path))
    assert literal == ("-t", "adds", "--changedSince=abc")
    assert tail == ("--", f"^{esc_root}/{jest_adapter.escape_pattern('src')}/")


@pytest.mark.parametrize("flag", ["--runTestsByPath", "--findRelatedTests",
                                  "--runTestsByPath=x", "--findRelatedTests=y"])
def test_no_translation_flags_disable_translation(tmp_path, flag):
    literal, tail = _split(tmp_path, "src/a.test.js", flag)

    assert literal == (flag,)
    assert tail == ("--", "src/a.test.js")


def test_watch_tokens_in_scope_are_refused(tmp_path):
    for token in ("--", "--watch", "--watchAll", "--watchAll=true"):
        with pytest.raises(C.Problem, match="native-config-invalid: jest scope cannot hold"):
            _split(tmp_path, "src", token)


def test_escape_pattern_covers_every_metacharacter():
    assert jest_adapter.escape_pattern("\\^$. *+?()[]{}|") == \
        "\\\\\\^\\$\\. \\*\\+\\?\\(\\)\\[\\]\\{\\}\\|"
    assert jest_adapter.escape_pattern("plain-_/:") == "plain-_/:"
