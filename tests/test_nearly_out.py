"""The hint for an account that has nearly used up a limit."""

import json
import math
import re

import pytest
from screen import char_width

from cerberus import cli
from cerberus.marks import NO_LOOK, Color, Look
from cerberus.models import Account, Label, Tool, Usage, Window
from cerberus.nearly_out import NEARLY_OUT, hints, is_nearly_out
from cerberus.picker import Row, State, render
from cerberus.usage_bars import bars
from cerberus.usage_table import table

P, W, U = Label.PERSONAL, Label.WORK, Label.UNKNOWN
SHORT = "nearly out"


def full(name):
    return f"nearly out — hand off with: cerberus handoff {name}"


def used(*percents, **others):
    windows = tuple(Window(f"w{p}", 100 - p, None) for p in percents)
    return Usage(windows, measured_at=1, **others)


def account(name, label=P, tool=Tool.CLAUDE):
    return Account(name, tool, label, "/invented")


def hint(*rows):
    """The hint of the first account. A row is an account and its usage."""
    accounts = [each for each, _ in rows]
    usages = {each.name: usage for each, usage in rows}
    return hints(accounts, usages).get(accounts[0].name)


# When, and which account


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (used(90), True),
        (used(100), True),
        (used(10, 90.5), True),
        (used(89.9), False),
        (used(), False),
        (used(error="timed out"), False),
        (used(95, error="timed out"), True),
        (Usage(credits=0), False),
        (None, False),
    ],
)
def test_the_tightest_limit_decides(usage, expected):
    assert NEARLY_OUT == 90
    assert is_nearly_out(usage) is expected
    assert bool(hint((account("a"), usage))) is expected


def test_the_one_with_the_most_room_is_named():
    rows = [(account("a"), used(95)), (account("b"), used(10, 60))]
    rows += [(account("c"), used(50, 5)), (account("d"), used(70))]
    assert hint(*rows) == (full("c"), SHORT)


def test_an_account_of_another_label_is_never_named():
    others = [(account("b", W), used(1)), (account("c", U), used(1))]
    assert hint((account("a"), used(95)), *others) == (SHORT,)
    assert hint((account("a", U), used(95)), *others) == (SHORT,)


@pytest.mark.parametrize("usage", [used(90), used(), None, Usage(error="not in")])
def test_one_without_known_room_is_not_named(usage):
    assert hint((account("a"), used(95)), (account("b"), usage)) == (SHORT,)


def test_agy_can_be_named_but_cannot_be_handed_off_from():
    agy, other = account("agy", tool=Tool.AGY), account("b")
    assert hint((other, used(95)), (agy, used(1))) == (full("agy"), SHORT)
    assert hint((agy, used(95)), (other, used(1))) == (SHORT,)


# Where it shows


def two():
    accounts = [account("a"), account("b")]
    return accounts, {"a": used(95, 40), "b": used(10)}


def drawn_table(width):
    accounts, usages = two()
    return table(accounts, usages, 1, width, hints(accounts, usages)).split("\n")


def drawn_bars(width, look=NO_LOOK):
    accounts, usages = two()
    found = hints(accounts, usages)
    return bars(accounts, usages, 1, width, look, found).split("\n")


def drawn_picker(width, look=NO_LOOK):
    accounts, usages = two()
    rows = [
        Row(each, each.label, usages[each.name], pinned=each.name == "a", default=False)
        for each in accounts
    ]
    return render(State(tuple(rows), 0), width, now=1, look=look)


@pytest.mark.parametrize(
    ("draw", "least"), [(drawn_table, 20), (drawn_picker, 20), (drawn_bars, 60)]
)
@pytest.mark.parametrize("more", range(0, 130, 3))
def test_it_gives_way_before_any_number(draw, least, more, monkeypatch):
    width = least + more
    lines = draw(width)
    assert all(sum(map(char_width, line)) <= width for line in lines)
    monkeypatch.setattr(f"{__name__}.hints", lambda *_: {})
    monkeypatch.setattr("cerberus.picker.hints", lambda *_: {})
    without = draw(width)
    text = "\n".join(line.rstrip() for line in lines)
    for hidden in (f"\n  {full('b')}", f"  {full('b')}", f"  {SHORT}"):
        text = text.replace(hidden, "")
    assert text == "\n".join(line.rstrip() for line in without)


@pytest.mark.parametrize(
    ("draw", "wide", "narrower"),
    [(drawn_table, 120, 60), (drawn_picker, 130, 79)],
)
def test_it_is_whole_or_short(draw, wide, narrower):
    (line,) = [line for line in draw(wide) if SHORT in line]
    assert line.endswith(full("b")) and "95% used" in line
    (line,) = [line for line in draw(narrower) if SHORT in line]
    assert line.endswith(SHORT) and "95% used" in line and "40% used" in line


def test_under_the_bars_it_has_a_line_of_its_own():
    lines = drawn_bars(100)
    assert lines[3] == f"  {full('b')}"
    colored = drawn_bars(100, Look(Color.INDEXED))
    assert "\x1b[" in colored[3]
    assert [re.sub(r"\x1b\[[0-9;]+m", "", line) for line in colored] == lines


def test_a_number_of_a_limit_that_has_reset_gives_no_hint():
    window = Window("5h", 1, None, resets_at=50)
    row = Row(account("a"), P, Usage((window,), measured_at=1), False, False)
    assert SHORT not in "\n".join(render(State((row,), 0), 150, now=60))


def test_the_label_in_the_list_counts_and_not_the_stored_one():
    rows = (
        Row(account("a", W), P, used(95), False, False),
        Row(account("b", W), W, used(1), False, False),
        Row(account("c", W), P, used(2), False, False),
    )
    assert full("c") in "\n".join(render(State(rows, 0), 150, now=1))


# The command


@pytest.fixture
def usages(store, monkeypatch):
    for name, label in (("a", W), ("b", W), ("c", P)):
        store.save_account(Account(name, Tool.CODEX, label, store.state_folder / name))
    found = {"a": used(95), "b": used(50), "c": Usage(credits=math.inf)}
    monkeypatch.setattr(cli, "gather", lambda accounts, store: found)


def test_usage_json_has_a_boolean_and_no_hint(usages, capsys):
    assert cli.main(["usage", "--json"]) == 0
    text = capsys.readouterr().out
    data = json.loads(text)
    assert {name: each["nearly_out"] for name, each in data.items()} == {
        "a": True,
        "b": False,
        "c": False,
    }
    assert "hand off" not in text


def test_usage_shows_it(usages, capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "120")
    assert cli.main(["usage"]) == 0
    first, *rest = capsys.readouterr().out.splitlines()
    assert first.endswith(full("b")) and SHORT not in "".join(rest)
