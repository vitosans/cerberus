import json
import os
import re
import signal
import termios

import pytest
from fakes import (
    assert_stops,
    codex_server,
    codex_starts,
    fake_tool,
    read_pids,
    sleeping_claude,
    write_records,
)
from screen import Running, char_width

from cerberus import cli
from cerberus.adapters import ADAPTERS
from cerberus.adapters.claude import project_dir_name
from cerberus.marks import Color, Look
from cerberus.models import Account, Label, Tool, Usage, Window
from cerberus.picker import Action, Row, State, folder_text, on_key, render

NAMES = ("claude-work", "claude-home", "agy")


def row(name="claude-work", label=Label.WORK, usage=None, **marks):
    account = Account(name, Tool.CLAUDE, Label.WORK, "/invented")
    marks = {"pinned": False, "default": False, **marks}
    return Row(account, label, usage, **marks)


def state(*rows, selected=0, message=""):
    return State(rows, selected, message, folder="~/code/project")


def left(*percents, **others):
    windows = tuple(Window(f"w{p}", p, None) for p in percents)
    return Usage(windows, **others)


# on_key


@pytest.mark.parametrize(("up", "down"), [("up", "down"), ("k", "j")])
def test_arrows_wrap_and_stop_at_no_rows(up, down):
    three = state(*map(row, NAMES))
    assert on_key(three, down) == (state(*map(row, NAMES), selected=1), None)
    assert on_key(three, up)[0].selected == 2
    assert on_key(on_key(three, up)[0], down)[0].selected == 0
    for key in (up, down, "enter", "c", "p", "d"):
        assert on_key(state(), key) == (state(), None)
    assert on_key(state(), "q")[1] is Action.QUIT


@pytest.mark.parametrize(
    ("key", "action"),
    [
        ("enter", Action.START),
        ("c", Action.CONTINUE),
        ("p", Action.PIN),
        ("d", Action.DEFAULT),
        ("q", Action.QUIT),
        ("escape", Action.QUIT),
        ("h", None),
        ("x", None),
        ("Q", None),
    ],
)
def test_each_key_gives_its_action(key, action):
    before = state(*map(row, NAMES), selected=1, message="kept")
    assert on_key(before, key) == (before, action)


# render


@pytest.mark.parametrize("width", [1, 3, 20, 40, 80, 200])
def test_render_never_exceeds_width(width):
    usages = [None, Usage(error="reason " * 30), left(*range(1, 90, 9))]
    rows = [
        row("漢字の名前" * 3 + str(i), Label.UNKNOWN, usage, **marks)
        for i, usage in enumerate(usages)
        for marks in ({}, {"pinned": True}, {"pinned": True, "inherited": True})
    ]
    wide = State(tuple(rows), 1, "漢" * 200, folder="~/漢字" * 40)
    for line in render(wide, width):
        assert sum(map(char_width, line)) <= width


def test_render_at_80_columns():
    rows = (
        row(usage=left(64, 12), pinned=True),
        row("claude-home", Label.PERSONAL, left(69), default=True),
        row("codex", Label.WORK, Usage(credits=406.27)),
        row("agy", Label.PERSONAL),
    )
    assert render(state(*rows, message="Hello"), 79) == [
        "cerberus ─ ~/code/project",
        "",
        " ▸ claude-work  work      w12 88% used · w64 36% used  ★ pinned here",
        "   claude-home  personal  w69 31% used                 default",
        "   codex        work      406.27 credits",
        "   agy          personal  checking…",
        "",
        " Hello",
        " ↑↓ choose  ⏎ start  c continue  p pin  d default  q quit",
    ]


def test_a_wide_list_has_a_bar_for_the_tightest_limit():
    rows = (
        row(usage=left(64, 12), pinned=True),
        row("claude-home", Label.PERSONAL, left(100), default=True),
        row("codex", Label.WORK, Usage(credits=406.27)),
        row("agy", Label.PERSONAL),
    )
    full = "━" * 17 + "─" * 3
    assert render(state(*rows), 100)[2:6] == [
        f" ▸ claude-work  work      {full}  w12 88% used · w64 36% used  ★ pinned here",
        f"   claude-home  personal  {'─' * 20}  w100 0% used                 default",
        f"   codex        work      {' ' * 20}  406.27 credits",
        f"   agy          personal  {' ' * 20}  checking…",
    ]


def test_a_list_without_limits_leaves_no_room_for_bars():
    line = render(state(row(usage=Usage(credits=1))), 120)[2]
    assert line == " ▸ claude-work  work  1.00 credits"


@pytest.mark.parametrize("width", [100, 101, 120, 200])
def test_a_bar_costs_no_number(width):
    usage = left(12, 64, error="reason " * 30)
    line = render(state(row("n" * 60, usage=usage, pinned=True)), width)[2]
    assert "88% used" in line and sum(map(char_width, line)) <= width


def test_a_bar_keeps_its_own_color_in_the_selected_row():
    two = state(row("a", usage=left(11)), row("b", usage=left(90)))
    plain, colored = render(two, 120), render(two, 120, look=Look(Color.INDEXED))
    for index, color in ((2, "\x1b[38;5;215m"), (3, "\x1b[38;5;72m")):
        assert f"{color}━" in colored[index]
        assert re.sub(r"\x1b\[[0-9;]+m", "", colored[index]) == plain[index]
    before, after = colored[2].split("\x1b[38;5;215m")
    assert before == "\x1b[1;36m ▸ a  work  \x1b[0m"
    assert after.endswith("\x1b[1;36m  w11 89% used\x1b[0m")


def test_pin_of_a_parent_folder_says_so():
    text = "\n".join(render(state(row(pinned=True, inherited=True)), 79))
    assert "pinned by a parent folder" in text and "★" not in text


def test_unlabelled_row_says_unlabelled():
    line = render(state(row(label=Label.UNKNOWN)), 79)[2]
    assert "unlabelled" in line and "unknown" not in line


def test_unknown_usage_says_unknown():
    assert (
        "unknown: timed out"
        in render(state(row(usage=Usage(error="timed out"))), 79)[2]
    )


def test_a_marker_never_hides_the_tightest_limit():
    marked = row(usage=left(12, 64), pinned=True, inherited=True)
    for width in (40, 50, 60, 79):
        assert "88% used" in render(state(marked), width)[2]


def test_text_is_cleaned_of_control_characters():
    hostile = "a\x1b[2Jb\nc\u202e"
    rows = (row(hostile, usage=Usage(error=hostile)),)
    dirty = State(rows, 0, hostile, folder=hostile)
    for line in render(dirty, 79):
        assert not set(line) & set("\x1b\n\u202e")


def test_the_selected_row_shows_with_and_without_color():
    two = state(row("a"), row("b"), selected=1)
    plain, colored = render(two, 79), render(two, 79, look=Look(Color.INDEXED))
    assert plain[3].startswith(" ▸ b") and "\x1b" not in "".join(plain)
    assert plain[3] in colored[3] and colored[3].startswith("\x1b[")
    assert colored[3].endswith("\x1b[0m")


@pytest.mark.parametrize("height", range(1, 16))
@pytest.mark.parametrize("selected", [0, 1, 14, 28, 29])
def test_the_selected_row_is_visible_at_any_height(height, selected):
    many = state(*(row(f"n{i}") for i in range(30)), selected=selected, message="m")
    lines = render(many, 79, height=height)
    assert len(lines) <= height
    assert sum(f"▸ n{selected} " in line for line in lines) == 1


def test_a_low_terminal_keeps_the_message_longest():
    lines = render(state(*map(row, NAMES), message="hello"), 79, height=4)
    assert " hello" in lines and len(lines) == 4


def test_folder_text(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    link = tmp_path / "link"
    link.symlink_to(home)
    assert folder_text(home / "a", home) == "~/a"
    assert folder_text(home / "a", link) == "~/a"
    assert folder_text(home, home) == "~"
    assert folder_text(tmp_path / "homes", home) == str(tmp_path / "homes")


# On a terminal of its own


LIMITS = "Current session: 40% used · resets 3pm"
CLAUDE = """
if '/usage' in sys.argv:
    print(json.dumps({{'result': {limits!r}, 'is_error': False}}))
else:
    import termios
    cooked = bool(termios.tcgetattr(0)[3] & termios.ICANON)
    print('STARTED', sys.argv[1:], 'cooked' if cooked else 'raw')
"""


@pytest.fixture(autouse=True)
def path(home, monkeypatch, system):
    """Only fake tools, and what the fake ones need."""
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{system}")
    monkeypatch.delenv("NO_COLOR", raising=False)
    for adapter in ADAPTERS.values():
        for name in adapter.scrub:
            monkeypatch.delenv(name, raising=False)
    fake_tool(home, "claude", CLAUDE.format(limits=LIMITS))
    fake_tool(home, "codex", codex_server(home))
    fake_tool(home, "agy", "sys.exit(1)")


@pytest.fixture
def folder(home):
    path = home / "project"
    path.mkdir()
    return path


def add(home, store, name, label=Label.WORK, tool=Tool.CLAUDE):
    place = home / f".{name}"
    place.mkdir(exist_ok=True)
    identity = f"id-{name}" if tool is Tool.CLAUDE else None
    if identity:
        login = {"oauthAccount": {"accountUuid": identity}}
        (place / ".claude.json").write_text(json.dumps(login))
        store.set_identity_label(tool, identity, label)
    account = Account(name, tool, label, place, identity=identity)
    store.save_account(account)
    return account


@pytest.fixture
def accounts(home, store):
    """Work is the default, so it is the one selected."""
    work = add(home, store, "claude-work")
    personal = add(home, store, "claude-home", Label.PERSONAL)
    store.set_default(work.name)
    return work, personal


@pytest.fixture
def launch(folder):
    running = []

    def launch(setup="", **options):
        running.append(Running(folder, setup, **options))
        return running[-1]

    yield launch
    for each in running:
        each.close()


BOTH_ARRIVED = "40% used"


def arrived(screen):
    return screen.text.count(BOTH_ARRIVED) == 2


def assert_gone(picker):
    """Nothing of the picker is left, on the screen or above it."""
    assert picker.screen.everything == "$ cerberus"


def test_opens_before_refresh_finishes(home, accounts, launch):
    pids = sleeping_claude(home)
    picker = launch()
    text = picker.until("q quit")
    assert text.count("checking…") == 2 and "cerberus ─ ~/project" in text
    found = read_pids(pids)
    picker.type("q")
    assert picker.ends() == 0
    assert_gone(picker)
    picker.assert_restored()
    assert_stops(*found)


def test_limits_fill_in_and_leave_the_selection_alone(accounts, launch):
    picker = launch()
    picker.selected("claude-work")
    picker.type("j")
    picker.selected("claude-home")
    picker.until(arrived)
    picker.selected("claude-home")


def test_a_failed_query_is_unknown_with_its_reason(home, accounts, launch):
    fake_tool(home, "claude", "sys.exit(3)")
    picker = launch()
    picker.until(lambda screen: screen.text.count("unknown: claude exited") == 2)


def test_a_refresh_that_breaks_leaves_nothing_checking(accounts, launch):
    setup = "picker_command.gather = lambda *args, **options: 1 / 0"
    picker = launch(setup)
    picker.until(lambda screen: screen.text.count("unknown: ") == 2)
    picker.type("q")
    assert picker.ends() == 0
    assert_gone(picker)


def test_a_refresh_that_breaks_marks_the_cached_numbers(home, accounts, launch):
    first = launch()
    first.until(arrived)
    first.type("q")
    assert first.ends() == 0
    breaks = """
def gather(accounts, store, children, report):
    report("claude-home", picker.Usage(error="known"))
    1 / 0
picker_command.gather = gather
"""
    text = launch(breaks, columns=110).until("could not read usage")
    work, personal = (line for line in text.splitlines() if "claude-" in line)
    assert "as of 0m ago" in work and BOTH_ARRIVED in work
    assert "unknown: known" in personal


CLOCK = """
import types
from cerberus.marks import Color, Look
from cerberus.models import Usage, Window
later = {later!r}
picker.time = types.SimpleNamespace(
    time=lambda: 5000 if os.path.exists(later) else 1000
)
picker.REDRAW_EVERY = 0.05
def gather(accounts, store, children, report):
    first, last = Window("first", 10, None, 4000), Window("last", 20, None, 6000)
    report("claude-work", Usage((first, last), measured_at=1000))
    report("claude-home", Usage((first,), measured_at=1000))
picker_command.gather = gather
"""


def test_an_open_list_drops_limits_as_they_reset(home, accounts, launch):
    later = home / "later"
    picker = launch(CLOCK.format(later=str(later)), columns=110)
    text = picker.until(lambda screen: screen.text.count("90% used") == 2)
    assert "as of" not in text
    later.touch()
    text = picker.until("unknown: limits have reset since the last reading")
    assert "90% used" not in text and "80% used" in text
    assert "as of 1h ago" in text


def test_expired_limits_are_not_rendered():
    window = Window("week", 10, None, 4000)
    lines = render(state(row(usage=Usage((window,)))), 79, now=4000)
    assert "10%" not in lines[2] and "unknown: limits have reset" in lines[2]


def test_cached_limits_are_in_the_first_frame(home, accounts, launch):
    first = launch()
    first.until(arrived)
    first.type("q")
    assert first.ends() == 0
    sleeping_claude(home)
    second = launch("picker_command.gather = lambda *args, **options: None")
    assert second.until("q quit").count(BOTH_ARRIVED) == 2


@pytest.mark.parametrize("signum", [None, signal.SIGINT])
def test_ctrl_c_restores_terminal(home, accounts, launch, signum):
    pids = sleeping_claude(home)
    picker = launch()
    picker.until("q quit")
    found = read_pids(pids)
    if signum is None:
        picker.type("\x03")
    else:
        picker.process.send_signal(signum)
    assert picker.ends() == 130
    picker.assert_restored()
    assert_gone(picker)
    assert_stops(*found)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT])
def test_ending_signals_restore_terminal(home, accounts, launch, signum):
    pids = sleeping_claude(home)
    picker = launch()
    picker.until("q quit")
    found = read_pids(pids)
    picker.process.send_signal(signum)
    assert picker.ends() == -signum
    picker.assert_restored()
    assert_gone(picker)
    assert_stops(*found)


def test_exception_restores_terminal(home, accounts, launch):
    pids = sleeping_claude(home)
    picker = launch("picker.on_key = lambda state, key: 1 / 0")
    picker.until("q quit")
    found = read_pids(pids)
    picker.type("j")
    assert picker.ends() == 1
    assert "ZeroDivisionError" in picker.screen.everything
    assert "q quit" not in picker.screen.everything
    picker.assert_restored()
    assert_stops(*found)


def test_a_child_is_killed_before_the_tool_starts(home, accounts, launch):
    pids = sleeping_claude(home)
    picker = launch(
        "cli.start = lambda *args, **options: print('START', flush=True) or 0"
    )
    picker.until("q quit")
    found = read_pids(pids)
    picker.type("\r")
    assert picker.ends() == 0
    assert picker.screen.everything == "$ cerberus\nSTART"
    assert_stops(*found)


def test_does_not_use_alternate_screen(accounts, launch):
    picker = launch()
    picker.until(arrived)
    picker.type("j")
    picker.selected("claude-home")
    picker.type("q")
    picker.ends()
    assert picker.screen.wraps == 0
    assert b"\x1b[?1049h" not in picker.output and b"\x1b[?47h" not in picker.output


def test_enter_starts_like_run(accounts, launch):
    picker = launch()
    picker.selected("claude-work")
    picker.type("\r")
    assert picker.ends() == 0
    assert picker.screen.everything == "$ cerberus\nSTARTED [] cooked"
    picker.assert_restored()


@pytest.mark.parametrize("answer", ["y", "n"])
def test_the_work_or_personal_question_is_still_asked(
    accounts, store, folder, launch, answer
):
    store.pin(folder, "claude-home")
    picker = launch()
    picker.selected("claude-home")
    # The y typed too early must not answer a question that was not shown yet.
    picker.type("k\ry\n")
    text = picker.until("[N]o").replace("\n", "")  # which the terminal wrapped
    assert "is pinned to claude-home (personal)" in text and "STARTED" not in text
    picker.type(f"{answer}\n")
    assert picker.ends() == (0 if answer == "y" else 1)
    assert ("STARTED" in picker.screen.text) is (answer == "y")


def test_c_continues_like_continue(accounts, folder, launch):
    work, _ = accounts
    write_records(
        work.home / "projects" / project_dir_name(folder) / "s1.jsonl",
        {"type": "session-owner", "accountUuid": work.identity},
        {"type": "user", "cwd": str(folder), "message": {"content": "plan"}},
    )
    picker = launch()
    picker.selected("claude-work")
    picker.type("c")
    assert picker.ends() == 0
    assert "STARTED ['--resume', 's1'] cooked" in picker.screen.text


def test_p_pins_and_unpins_and_stays_open(accounts, store, folder, launch):
    store.pin(folder.parent, "claude-home")
    picker = launch()
    picker.until(
        lambda s: "▸ ✻  claude-home" in s.text and "by a parent folder" in s.text
    )
    picker.type("kp")
    picker.until("[y/N] Pinned to claude-home (personal). Pin to claude-work (work)")
    picker.type("y")
    picker.until("★ pinned here")
    picker.until("Pinned this folder to claude-work.")
    assert store.pin_for(folder) == (folder, "claude-work")
    picker.type("p")
    picker.until("[y/N] Unpin from claude-work (work)?")
    picker.type("y")
    text = picker.until("Removed this folder's pin.")
    assert "still applies" in text and "pinned by a parent folder" in text
    assert store.pin_for(folder) == (folder.parent, "claude-home")
    picker.selected("claude-work")
    # The parent's pin is not this folder's own, so p adds one.
    picker.type("jp")
    picker.until("Pinned this folder to claude-home.")
    assert store.pin_for(folder) == (folder, "claude-home")


@pytest.mark.parametrize("key", ["n", "p", "\r", "q", "j"])
def test_only_y_answers_a_question_about_a_pin(accounts, store, folder, launch, key):
    store.pin(folder, "claude-work")
    picker = launch()
    picker.selected("claude-work")
    # The y typed too early must not answer a question that was not shown yet.
    picker.type("jpy")
    picker.until("Pin to claude-home (personal) instead?")
    picker.type(key)
    picker.until("Nothing was changed.")
    picker.selected("claude-home")
    assert store.pin_for(folder) == (folder, "claude-work")
    assert picker.process.poll() is None


def test_d_sets_the_default_and_stays_open(accounts, store, launch):
    picker = launch()
    picker.selected("claude-work")
    picker.type("jd")
    picker.until("claude-home is now the default account.")
    assert store.default() == "claude-home"
    picker.selected("claude-home")


@pytest.mark.parametrize("key", ["p", "d"])
def test_a_store_error_is_a_message(home, accounts, store, launch, key):
    picker = launch()
    picker.until(arrived)
    for file in (
        store.state_folder / "pins.json",
        home / ".config" / "cerberus" / "accounts.json",
    ):
        file.write_text("{")
    picker.type(key)
    picker.until("cannot read")
    picker.type("j")
    picker.selected("claude-home")
    picker.type("q")
    assert picker.ends() == 0


def test_an_account_removed_meanwhile_is_a_message(accounts, store, launch):
    picker = launch()
    picker.selected("claude-work")
    store.remove_account("claude-work")
    picker.type("p")
    picker.until("There is no account named claude-work.")


def test_a_missing_default_is_a_message(home, accounts, launch):
    file = home / ".config" / "cerberus" / "accounts.json"
    file.write_text(json.dumps({**json.loads(file.read_text()), "default": "gone"}))
    launch().until("The default names gone, which does not exist.")


def test_a_pin_to_a_missing_account_is_a_message(accounts, store, folder, launch):
    store.pin(folder, "gone")
    text = launch().until("names gone, which does not exist.")
    assert "pinned here" not in text and "▸ ✻  claude-work" in text


@pytest.mark.parametrize("key", ["\x1b", "q"])
def test_escape_and_q_quit(accounts, launch, key):
    picker = launch()
    picker.until("q quit")
    picker.type(key)
    assert picker.ends() == 0
    assert_gone(picker)
    picker.assert_restored()


def test_ctrl_z_and_unknown_keys_do_nothing(accounts, launch):
    picker = launch()
    picker.selected("claude-work")
    # Ctrl-Z, Ctrl-\\ and Ctrl-S are ordinary input while the picker is open.
    modes = termios.tcgetattr(picker.slave)
    assert not modes[3] & termios.ISIG and not modes[0] & termios.IXON
    picker.type("\x1a\x1c\x13\x16xZ\x1b[1;5A\x1b[?1;2c")
    picker.type("\x1b[")
    picker.type("B")
    picker.selected("claude-home")
    assert picker.process.poll() is None


def test_a_resize_redraws(accounts, launch):
    picker = launch()
    picker.until(arrived)
    for columns, lines in ((38, 24), (100, 24), (100, 5), (60, 20)):
        picker.resize(columns, lines)
        for key, label in (("j", "pers"), ("k", "work")):
            picker.type(key)
            picker.until(lambda s, label=label: re.search(f"▸ .* {label}", s.text))
        assert len(picker.screen.text) > 40
    picker.until(lambda screen: "q quit" in screen.text and arrived(screen))
    assert picker.screen.text.count("cerberus ─") == 1
    picker.type("q")
    assert picker.ends() == 0
    assert_gone(picker)


def test_more_accounts_than_lines_scroll(home, store, launch):
    for number in range(30):
        add(home, store, f"n{number:02}", Label.PERSONAL, Tool.AGY)
    picker = launch(lines=10)
    picker.selected("n00")
    picker.type("k")
    picker.selected("n29")
    picker.type("k" * 12)
    picker.selected("n17")
    picker.type("\x1b")
    assert picker.ends() == 0
    assert_gone(picker)


@pytest.mark.parametrize("no_color", ["", "1"])
def test_no_color_is_honoured(accounts, launch, no_color):
    picker = launch(NO_COLOR=no_color)
    picker.until(arrived)
    colored = b"\x1b[0m" in picker.output
    assert colored is not bool(no_color)


def test_labels_are_of_whoever_is_signed_in(home, accounts, store, launch):
    work, _ = accounts
    login = {"oauthAccount": {"accountUuid": "someone-new"}}
    (work.home / ".claude.json").write_text(json.dumps(login))
    add(home, store, "codex", Label.WORK, Tool.CODEX)
    # Without a refresh, so that any start of codex would be for the label.
    picker = launch("picker_command.gather = lambda *args, **options: None")
    text = picker.until("q quit")
    assert "claude-work  unlabelled" in text and "codex        work" in text
    assert codex_starts(home) == []


def test_without_accounts_says_how_to_add_one(launch):
    picker = launch()
    assert picker.ends() == 0
    assert "cerberus account add" in picker.screen.text.replace("\n", "")
    assert "q quit" not in picker.screen.text


def test_a_dumb_terminal_gets_help(accounts, launch):
    picker = launch(TERM="dumb")
    assert picker.ends() == 2
    assert "usage: cerberus" in picker.screen.everything


@pytest.mark.parametrize("stream", ["stdin", "stdout"])
def test_needs_both_ends_to_be_a_terminal(accounts, launch, stream):
    mode = "r" if stream == "stdin" else "w"
    picker = launch(f"sys.{stream} = open(os.devnull, {mode!r})")
    assert picker.ends() == 2
    assert "q quit" not in picker.screen.everything


def test_a_damaged_store_is_one_line(home, accounts, launch):
    (home / ".config" / "cerberus" / "accounts.json").write_text("{")
    picker = launch()
    assert picker.ends() == 1
    assert "cannot read" in picker.screen.text
    assert "Traceback" not in picker.screen.everything


@pytest.mark.parametrize("hangup", ["sent", "ignored"])
def test_a_terminal_that_goes_away_ends_it(home, accounts, launch, hangup):
    pids = sleeping_claude(home)
    ignore = "signal.signal(signal.SIGHUP, signal.SIG_IGN)"
    picker = launch(ignore if hangup == "ignored" else "")
    picker.until("q quit")
    found = read_pids(pids)
    os.close(picker.slave)
    os.close(picker.master)
    try:
        code = picker.process.wait(5)
    finally:
        picker.master, picker.slave = os.openpty()
    assert code == (0 if hangup == "ignored" else -signal.SIGHUP)
    assert_stops(*found)


def test_choices_go_through_the_run_and_continue_commands():
    """The same handlers, so the same checks."""
    for command, handler in (("run", cli._run), ("continue", cli._continue)):
        args = cli._parse([command, "claude-work"])
        assert (args.handler, args.account, args.rest) == (handler, "claude-work", ())
