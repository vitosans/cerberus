import re
import unicodedata

import pytest

from cerberus import cli
from cerberus.marks import Color, Look
from cerberus.models import Account, Label, Tool, Usage, Window
from cerberus.usage_bars import bars

COLOR = re.compile(r"\x1b\[[0-9;]+m")
GREEN, AMBER, ORANGE, RED = (f"\x1b[38;5;{n}m" for n in (72, 179, 215, 168))


def _width(text):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def _draw(home, usages, width=100, color=Color.NONE, now=1):
    accounts = [Account(name, Tool.CLAUDE, Label.WORK, home) for name in usages]
    return bars(accounts, usages, now, width, Look(color)).split("\n")


def test_each_limit_has_a_bar_on_its_own_line(home):
    week = Window("week (all models)", 60, "Dec 26, 10pm (America/New_York)")
    lines = _draw(home, {"a": Usage((Window("5h", 100, None), week), measured_at=1)})

    assert lines[0] == "a  work"
    assert "week (all models)  ━" in lines[1]
    assert "  40% used  resets Dec 26, 10pm" in lines[1]
    assert lines[1].count("━") == 8 and lines[1].count("─") == 12
    assert lines[2].count("━") == 0 and "0% used" in lines[2]


def test_every_bar_starts_in_the_same_column(home):
    usages = {
        "a": Usage((Window("週 week", 50, None),), measured_at=1),
        "b": Usage((Window("a longer name", 10, None),), measured_at=1),
    }
    lines = [line for line in _draw(home, usages) if "━" in line]

    assert len(lines) == 2
    assert len({_width(line[: line.index("━")]) for line in lines}) == 1


@pytest.mark.parametrize(
    ("left", "cells", "says"),
    [
        (100, 0, "0%"),
        (99.6, 1, "<1%"),
        (99, 1, "1%"),
        (0.4, 19, "99%"),
        (0, 20, "100%"),
    ],
)
def test_a_bar_is_never_empty_or_full_unless_that_is_true(home, left, cells, says):
    line = _draw(home, {"a": Usage((Window("5h", left, None),), measured_at=1)})[1]

    assert line.count("━") == cells and f" {says} used" in line


@pytest.mark.parametrize(
    ("left", "color"),
    [(100, GREEN), (51, GREEN), (50, AMBER), (20, ORANGE), (5, RED), (0, RED)],
)
def test_the_color_says_how_much_is_left(home, left, color):
    usages = {"a": Usage((Window("5h", left, None),), measured_at=1)}

    drawn, plain = _draw(home, usages, color=Color.INDEXED), _draw(home, usages)

    assert color in drawn[1]
    assert [COLOR.sub("", line) for line in drawn] == plain


def test_errors_ages_credits_and_missing_limits_are_told(home):
    usages = {
        "old": Usage((Window("5h", 40, None),), measured_at=0, error="timed out"),
        "none": Usage(measured_at=7200),
        "paid": Usage(credits=316.3, measured_at=7200),
        "free": Usage(credits=float("inf"), measured_at=7200),
    }
    text = "\n".join(_draw(home, usages, now=7200))

    assert "old   work  unknown: timed out · as of 2h ago" in text
    assert "none  work  no limits reported" in text
    assert re.search(r"credits +316\.30", text)
    assert re.search(r"credits +unlimited", text)


@pytest.mark.parametrize("width", range(60, 130, 7))
def test_it_fits_and_never_cuts_a_number(home, width):
    windows = (Window("週" * 60, 12, "x" * 80), Window("week", 50, "Dec 26, 10pm"))
    usages = {"n" * 90: Usage(windows, measured_at=1, error="why " * 50)}

    lines = _draw(home, usages, width, now=7201)

    assert lines[0].endswith(" · as of 2h ago")
    assert all(_width(line) <= width for line in lines)
    assert "88% used" in lines[1] and "50% used" in lines[2]


def test_control_characters_and_addresses_do_not_get_through(home):
    window = Window("a\x1b[2J\n\u202e", 50, "me@example.com")
    lines = _draw(home, {"a": Usage((window,), measured_at=1)})

    assert len(lines) == 2 and "@" not in lines[1] and "\x1b" not in lines[1]


class _Out:
    def __init__(self, tty, encoding):
        self.tty, self.encoding = tty, encoding

    def isatty(self):
        return self.tty


@pytest.mark.parametrize(
    ("tty", "encoding", "width", "drawn"),
    [
        (True, "utf-8", 80, True),
        (False, "utf-8", 80, False),
        (True, "latin-1", 80, False),
        (True, None, 80, False),
        (True, "cp437", 80, False),
        (True, "cp932", 80, False),
        (True, "utf-8", 59, False),
    ],
)
def test_bars_only_where_they_can_be_seen(monkeypatch, tty, encoding, width, drawn):
    assert cli.shows_bars(_Out(tty, encoding), width) is drawn
