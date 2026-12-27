"""The mark and colour of each tool, in every view that names an account."""

import codecs
import io
import json
import re
import sys
import time

import pytest
from fakes import fake_tool, write_records
from screen import Running, char_width

from cerberus import cli, doctor, session_list, usage_bars
from cerberus.adapters import ADAPTERS
from cerberus.adapters.claude import project_dir_name
from cerberus.cli import main
from cerberus.doctor_checks import Check
from cerberus.marks import (
    Color,
    Look,
    limit_style,
    look_for,
    mark_cell,
    paint,
    tool_mark,
)
from cerberus.models import Account, Label, Session, Tool, Usage, Window
from cerberus.picker import Row, State, render

ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
CLAUDE = "\x1b[38;2;217;119;87m✻\x1b[0m"
CODEX = "\x1b[38;2;203;213;225m>_\x1b[0m"
AGY = "\x1b[38;2;124;196;255m✦\x1b[0m"
MARKS = {Tool.CLAUDE: CLAUDE, Tool.CODEX: CODEX, Tool.AGY: AGY}
FULL = Look(Color.TRUE, marks=True)
PLAIN = Look(Color.NONE, marks=True)
HIGHLIGHT, END = "\x1b[1;36m", "\x1b[0m"


class Out(io.StringIO):
    """Standard output, for the tests to say what it is."""

    def isatty(self):
        return self.tty


def out(encoding="utf-8", tty=True):
    return type("Other", (Out,), {"encoding": encoding, "tty": tty})()


def width_of(line):
    return sum(map(char_width, line))


def bare(text):
    return ESCAPE.sub("", text)


@pytest.fixture(autouse=True)
def environment(home, monkeypatch, system):
    """Only fake tools, on a terminal that knows every colour."""
    for adapter in ADAPTERS.values():
        for name in adapter.scrub:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{system}")
    for name in ("claude", "codex", "agy"):
        fake_tool(home, name, "sys.exit(1)")


@pytest.fixture
def three(home, store):
    """An account of each tool, the names of different lengths."""
    found = [
        Account("home", Tool.CLAUDE, Label.PERSONAL, home / ".claude"),
        Account("codex-work", Tool.CODEX, Label.WORK, home / ".codex"),
        Account("agy", Tool.AGY, Label.PERSONAL, home / ".gemini"),
    ]
    for account in found:
        account.home.mkdir()
        store.save_account(account)
    store.set_default("home")
    return found


def printed(monkeypatch, stream, *argv):
    with monkeypatch.context() as patched:
        patched.setattr(sys, "stdout", stream)
        main(list(argv))
    return stream.getvalue()


# How a colour is written


@pytest.mark.parametrize(
    ("env", "color"),
    [
        ({"COLORTERM": "truecolor"}, Color.TRUE),
        ({"COLORTERM": "24bit"}, Color.TRUE),
        ({"COLORTERM": "yes"}, Color.INDEXED),
        ({"COLORTERM": ""}, Color.INDEXED),
        ({"NO_COLOR": ""}, Color.TRUE),
        ({"NO_COLOR": "1"}, Color.NONE),
        ({"NO_COLOR": "0"}, Color.NONE),
        ({"TERM": "dumb"}, Color.NONE),
    ],
)
def test_the_environment_says_which_colors(monkeypatch, env, color):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert look_for(out()) == Look(color, marks=True)


def test_without_colorterm_there_are_256_colors(monkeypatch):
    monkeypatch.delenv("COLORTERM")
    assert look_for(out()).color is Color.INDEXED


def test_what_is_no_terminal_gets_neither():
    assert look_for(out(tty=False)) == Look(Color.NONE, marks=False)


@pytest.mark.parametrize("encoding", ["ascii", "latin-1", "gbk", "nonsense", None])
def test_an_encoding_without_the_marks_gets_none(encoding):
    assert look_for(out(encoding)) == Look(Color.TRUE, marks=False)


@pytest.mark.parametrize(
    ("tool", "mark", "indexed"),
    [(Tool.CLAUDE, "✻", 173), (Tool.CODEX, ">_", 188), (Tool.AGY, "✦", 117)],
)
def test_each_tool_has_its_mark_and_color(tool, mark, indexed):
    assert tool_mark(tool, Color.TRUE) == MARKS[tool]
    assert tool_mark(tool, Color.INDEXED) == f"\x1b[38;5;{indexed}m{mark}\x1b[0m"
    assert tool_mark(tool) == mark


def test_every_cell_is_equally_wide():
    assert {width_of(mark_cell(tool)) for tool in Tool} == {3}
    for tool in Tool:
        assert bare(mark_cell(tool, Color.TRUE)) == mark_cell(tool)


@pytest.mark.parametrize(
    ("used", "true", "indexed"),
    [
        (0, "112;189;145", 72),
        (49.9, "112;189;145", 72),
        (50, "229;185;108", 179),
        (79.9, "229;185;108", 179),
        (80, "245;158;66", 215),
        (94.9, "245;158;66", 215),
        (95, "224;108;117", 168),
        (100, "224;108;117", 168),
    ],
)
def test_limit_colors_change_at_their_boundaries(used, true, indexed):
    assert limit_style(used, Color.TRUE) == f"\x1b[38;2;{true}m"
    assert limit_style(used, Color.INDEXED) == f"\x1b[38;5;{indexed}m"
    assert limit_style(used, Color.NONE) == ""
    assert paint("x", limit_style(used, Color.NONE), Color.NONE) == "x"
    window = Window("5h", 100 - used, None)
    if used:
        assert usage_bars.bar(window, Color.TRUE).startswith(f"\x1b[38;2;{true}m━")


# cerberus usage


def usages(accounts, *percents):
    """One limit for each account, with this many percent left."""
    now = time.time()
    return {
        account.name: Usage((Window("5h", left, None),), measured_at=now)
        for account, left in zip(accounts, percents, strict=True)
    }


@pytest.fixture
def measured(three, monkeypatch):
    found = usages(three, 60, 11, 100)
    monkeypatch.setattr(cli, "gather", lambda *args: found)
    return three


def test_usage_has_the_mark_before_each_name(measured, monkeypatch):
    text = printed(monkeypatch, out(), "usage")
    headings = [line for line in text.splitlines() if "%" not in line]
    assert [line.split("\x1b[1m")[0] for line in headings] == [
        f"{CLAUDE}  ",
        f"{CODEX} ",
        f"{AGY}  ",
    ]
    assert [bare(line) for line in headings] == [
        "✻  home        personal",
        ">_ codex-work  work",
        "✦  agy         personal",
    ]


@pytest.mark.parametrize(("name", "value"), [("NO_COLOR", "1"), ("TERM", "dumb")])
def test_marks_stay_without_color(measured, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    for argv in (("usage",), ("account", "list"), ("doctor",)):
        text = printed(monkeypatch, out(), *argv)
        assert "\x1b" not in text
        assert all(mark in text for mark in ("✻", ">_", "✦")), argv


def test_piped_and_narrow_usage_is_the_plain_table(measured, monkeypatch):
    table = (
        "home        personal  5h 40% used\n"
        "codex-work  work      5h 89% used\n"
        "agy         personal  5h 0% used\n"
    )
    assert printed(monkeypatch, out(tty=False), "usage") == table
    monkeypatch.setenv("COLUMNS", "59")
    assert printed(monkeypatch, out(), "usage") == table


@pytest.mark.parametrize("tty", [True, False])
def test_json_has_no_marks(measured, monkeypatch, tty):
    text = printed(monkeypatch, out(tty=tty), "usage", "--json")
    assert "\x1b" not in text and list(json.loads(text)) == [a.name for a in measured]
    assert not set(text) & set("✻✦>")


@pytest.mark.parametrize("width", range(60, 130, 7))
def test_a_marked_heading_fits_and_keeps_its_age(home, width):
    for tool in Tool:
        account = Account("n" * 90, tool, Label.UNKNOWN, home)
        usage = Usage((Window("w", 12, None),), measured_at=1, error="why " * 50)
        drawn = usage_bars.bars([account], {account.name: usage}, 7201, width, PLAIN)
        lines = drawn.split("\n")
        assert lines[0].startswith(mark_cell(tool) + "n")
        assert lines[0].endswith(" · as of 2h ago")
        assert all(width_of(line) <= width for line in lines)
        assert "88% used" in lines[1]


# The account picker


def rows(*percents, names=("a", "long-name", "agy")):
    accounts = [
        Account(name, tool, Label.WORK, "/invented")
        for name, tool in zip(names, Tool, strict=True)
    ]
    found = usages(accounts, *percents)
    return tuple(Row(a, a.label, found[a.name], False, False) for a in accounts)


def test_the_picker_has_a_column_of_marks():
    lines = render(State(rows(60, 11, 100), 1), 79, now=time.time(), look=PLAIN)[2:5]
    assert lines == [
        "   ✻  a          work  5h 40% used",
        " ▸ >_ long-name  work  5h 89% used",
        "   ✦  agy        work  5h 0% used",
    ]


@pytest.mark.parametrize("width", [79, 120])
@pytest.mark.parametrize("selected", [0, 1, 2])
def test_a_mark_keeps_its_color_in_the_selected_row(width, selected):
    state, now = State(rows(60, 10, 100), selected), time.time()
    plain = render(state, width, now=now, look=PLAIN)
    colored = render(state, width, now=now, look=FULL)
    assert [bare(line) for line in colored] == plain
    for index, (tool, line) in enumerate(zip(Tool, colored[2:5], strict=True)):
        start = f"{HIGHLIGHT} ▸ {END}" if index == selected else "   "
        gap = " " if tool is Tool.CODEX else "  "
        rest = f"{HIGHLIGHT}" if index == selected else ""
        name = state.rows[index].account.name
        assert line.startswith(f"{start}{MARKS[tool]}{gap}{rest}{name}")


@pytest.mark.parametrize("width", [*range(1, 60), 79, 99, 100, 103, 200])
def test_picker_marks_never_widen_a_line_or_hide_the_tightest_limit(width):
    names = ("漢字" * 9, "n" * 40, "agy")
    now = time.time()
    state = State(rows(60, 10, 0.5, names=names), 1)
    without = render(state, width, now=now)[2:5]
    marked = render(state, width, now=now, look=PLAIN)[2:5]
    for before, after in zip(without, marked, strict=True):
        assert width_of(after) <= width
        assert ("% used" in before) == ("% used" in after)
    colored = render(state, width, now=now, look=FULL)[2:5]
    assert [bare(line).rstrip() for line in colored] == marked


@pytest.mark.parametrize("width", range(20, 110))
@pytest.mark.parametrize("error", [None, "timed out waiting"])
def test_picker_marks_never_hide_an_accounts_only_number(width, error):
    account = Account("codex-work", Tool.CODEX, Label.WORK, "/invented")
    usage = Usage(credits=342.29, measured_at=time.time(), error=error)
    state = State((Row(account, Label.WORK, usage, pinned=False, default=True),), 0)
    now = time.time()
    without = render(state, width, now=now)[2]
    marked = render(state, width, now=now, look=PLAIN)[2]
    assert ("342.29 credits" in without) <= ("342.29 credits" in marked)


# cerberus sessions


def sessions(tool, name="mine"):
    session = Session("s1", tool, "/invented", None, "title", 1000, 1)
    account = Account(name, tool, Label.WORK, "/invented")
    shown = (session_list.Row(session, Label.WORK),)
    return session_list.State(shown, account, Label.WORK, "~/project")


@pytest.mark.parametrize("tool", Tool)
def test_the_sessions_header_has_the_mark(tool):
    state = sessions(tool)
    header = session_list.render(state, 79, 24, now=1000, look=FULL)[0]
    said = "work, login checked on resume" if tool is Tool.CODEX else "work"
    assert header == f"cerberus ─ {MARKS[tool]} mine ({said}) ─ ~/project"
    header = session_list.render(state, 79, 24, now=1000, look=PLAIN)[0]
    assert header == f"cerberus ─ {tool_mark(tool)} mine ({said}) ─ ~/project"


@pytest.mark.parametrize("width", range(1, 60))
@pytest.mark.parametrize("tool", Tool)
def test_the_sessions_header_never_exceeds_the_width(width, tool):
    state = sessions(tool, "漢字" * 9)
    plain = session_list.render(state, width, 24, now=1000, look=PLAIN)
    assert all(width_of(line) <= width for line in plain)
    colored = session_list.render(state, width, 24, now=1000, look=FULL)
    assert [bare(line) for line in colored] == plain


# cerberus account list


def test_account_list_has_the_mark_before_the_tool(three, monkeypatch):
    text = printed(monkeypatch, out(), "account", "list")
    header, *lines = text.splitlines()
    names = ("claude ", "codex ", "agy ")
    for tool, name, line in zip(Tool, names, lines, strict=True):
        gap = " " if tool is Tool.CODEX else "  "
        assert f"  {MARKS[tool]}{gap}{name}" in line
    places = {
        bare(line).index(name, 5) for name, line in zip(names, lines, strict=True)
    }
    assert places == {header.index("TOOL") + 3}
    labels = [bare(lines[0]).index("personal"), bare(lines[1]).index("work ", 12)]
    assert set(labels) == {header.index("LABEL")}


def test_piped_account_list_is_as_it_was(three, monkeypatch):
    home = three[0].home.parent
    agy, codex, claude = ("agy names no login", "login cannot be read", "not recorded")
    assert printed(monkeypatch, out(tty=False), "account", "list") == (
        f"NAME        TOOL    LABEL     DEFAULT  STATE                 HOME\n"
        f"home        claude  personal  default  {claude:<20}  {home}/.claude\n"
        f"codex-work  codex   work      -        {codex:<20}  {home}/.codex\n"
        f"agy         agy     personal  -        {agy:<20}  {home}/.gemini\n"
    )


def test_marks_never_make_a_list_line_too_wide(three, monkeypatch):
    piped = printed(monkeypatch, out(tty=False), "account", "list")
    widest = max(map(len, piped.splitlines()))
    for extra in range(3):
        monkeypatch.setenv("COLUMNS", str(widest + extra))
        assert printed(monkeypatch, out(), "account", "list") == piped
    monkeypatch.setenv("COLUMNS", str(widest + 3))
    assert CLAUDE in printed(monkeypatch, out(), "account", "list")


# cerberus doctor


def test_doctor_has_the_mark_before_each_account(three, monkeypatch):
    text = printed(monkeypatch, out(), "doctor")
    lines = [line for line in text.splitlines() if not line.startswith("  ")]
    assert lines[:-1] == [
        f"{CLAUDE}  home (claude, personal)",
        f"{CODEX} codex-work (codex, work)",
        f"{AGY}  agy (agy, personal)",
        "Cerberus",
        "Leftovers",
    ]


def test_piped_doctor_is_as_it_was(three, monkeypatch):
    marked = printed(monkeypatch, out(), "doctor")
    piped = printed(monkeypatch, out(tty=False), "doctor")
    assert "\x1b" not in piped and not set(piped) & set("✻✦")
    assert piped.startswith("home (claude, personal)\n  ")
    for tool in Tool:
        marked = marked.replace(mark_cell(tool, Color.TRUE), "")
    assert marked == piped


def test_marks_never_make_a_doctor_heading_too_wide(three, monkeypatch):
    found = [Check("tool", "ok", "fine", group=a.name) for a in three]
    widest = len("codex-work (codex, work)")
    for columns, marked in ((widest + 2, False), (widest + 3, True)):
        monkeypatch.setenv("COLUMNS", str(columns))
        with monkeypatch.context() as patched:
            patched.setattr(sys, "stdout", stream := out())
            doctor._show(found, three)
        assert ("✻" in stream.getvalue()) is marked


# Every view


@pytest.mark.parametrize("argv", [("usage",), ("account", "list"), ("doctor",)])
@pytest.mark.parametrize("encoding", ["ascii", "gbk"])
def test_no_mark_where_it_cannot_be_encoded(measured, monkeypatch, argv, encoding):
    text = printed(monkeypatch, out(encoding), *argv)
    assert not set(text) & set("✻✦?") and ">_" not in text and "\\u" not in text


@pytest.mark.parametrize("argv", [(), ("sessions",)])
@pytest.mark.parametrize("encoding", ["utf-8", "gbk", "ascii"])
def test_lists_on_a_terminal_of_their_own(three, home, argv, encoding):
    folder = home / "project"
    write_records(
        three[0].home / "projects" / project_dir_name(folder) / "s1.jsonl",
        {"type": "user", "cwd": str(folder), "message": {"content": "plan"}},
    )
    folder.mkdir()
    running = Running(folder, argv=argv, PYTHONIOENCODING=encoding, PYTHONUTF8="0")
    # Only what is ASCII in every encoding is read back.
    running.screen._text = codecs.getincrementaldecoder(encoding)()
    try:
        running.until("q quit")
        running.type("q")
        assert running.ends() == 0
    finally:
        running.close()
    assert (CLAUDE.encode() in running.output) is (encoding == "utf-8")
    assert (CODEX.encode() in running.output) is (encoding == "utf-8" and not argv)
    assert (b">_" in running.output) is (encoding == "utf-8" and not argv)
