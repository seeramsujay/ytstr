"""Terminal text layout."""

import pytest

from ytstr.ui.console import split_keys
from ytstr.ui.text import clock, fit, progress, width


@pytest.mark.parametrize("s", ["hello world", "日本語のタイトル", "é" * 20, "👍 ok", "", "a\tb\nc"])
@pytest.mark.parametrize("columns", [1, 2, 7, 30])
def test_fit_is_exactly_the_requested_width(s, columns):
    assert width(fit(s, columns)) == columns


def test_fit_marks_truncation():
    assert fit("hello world", 6) == "hello…"
    assert fit("hello", 6, pad=False) == "hello"
    assert fit("hello", 0) == ""


def test_control_characters_are_removed():
    assert "\x1b" not in fit("\x1b[2Jevil", 20)


@pytest.mark.parametrize(("seconds", "text"), [(0, "0:00"), (65.9, "1:05"), (3661, "1:01:01"), (-5, "0:00")])
def test_clock(seconds, text):
    assert clock(seconds) == text


@pytest.mark.parametrize(("elapsed", "total"), [(0, 100), (50, 100), (100, 100), (200, 100), (5, 0)])
def test_progress_has_constant_width(elapsed, total):
    assert len(progress(elapsed, total, 20)) == 20


def test_split_keys():
    assert split_keys("a\x1b[C\x1bODn \x1b") == ["a", "\x1b[C", "\x1bOD", "n", " ", "\x1b"]
