"""Choosing where to hand a session off to, from `cerberus sessions`."""

import json
import re
import time
from dataclasses import replace

import pytest
from screen import Running, char_width
from test_handoff import (
    KEYS,
    MARKER,
    add,
    agy,
    assert_nothing_started,
    briefs,
    codex,
    crossings,
    folder,
    personal,
    sent,
    tools,
    work,
    write,
)
from writers import calls, writing_claude

from cerberus.destinations import Choice, Destination, choice_for, on_key, render
from cerberus.marks import NO_LOOK, Color, Look
from cerberus.models import Account, Label, Tool

__all__ = ["agy", "codex", "folder", "personal", "tools", "work"]  # fixtures

WHERE = "q back"


@pytest.fixture
def sessions(folder):
    running = []

    def sessions(*argv, columns=200, lines=60, **options):
        options = {"columns": columns, "lines": lines, **options}
        running.append(Running(folder, argv=("sessions", *argv), **options))
        return running[-1]

    yield sessions
    for each in running:
        each.close()


@pytest.fixture
def two(work, folder):
    """Newest first: Garden and Budget."""
    write(work, folder, "s-garden", "Garden", age=300)
    write(work, folder, "s-budget", "Budget", age=9000)


def choosing(running, *, down=0):
    running.until("h hand off")
    running.type("j" * down + "h")
    return running.until(WHERE)


# Pure


def choice(*labels, selected=0, tools=(Tool.CLAUDE, Tool.CODEX, Tool.AGY), refusal=""):
    accounts = tuple(
        Destination(Account(f"n{i}", tools[i % 3], label, "/invented"), label)
        for i, label in enumerate(labels, 1)
    )
    return Choice("Garden", accounts, refusal, selected)


P, W, U = Label.PERSONAL, Label.WORK, Label.UNKNOWN


@pytest.mark.parametrize(
    ("key", "selected", "chosen"),
    [
        ("right", 1, None),
        ("down", 1, None),
        ("left", 2, None),
        ("up", 2, None),
        ("enter", 0, "n1"),
        ("1", 0, "n1"),
        ("2", 1, "n2"),
        ("3", 2, None),
        ("4", 0, None),
        ("0", 0, None),
        ("²", 0, None),
        ("x", 0, None),
    ],
)
def test_arrows_move_and_a_number_or_enter_chooses(key, selected, chosen):
    after, name = on_key(choice(P, W, U), key)
    assert (after.selected, name) == (selected, chosen)


@pytest.mark.parametrize(
    ("key", "selected", "chosen"),
    [
        *(("enter", None, None), ("x", None, None)),
        *(("right", 0, None), ("down", 0, None), ("left", 2, None), ("up", 2, None)),
        *(("1", 0, "n1"), ("3", 2, None)),
    ],
)
def test_enter_does_nothing_until_one_is_chosen(key, selected, chosen):
    after, name = on_key(choice(P, W, U, selected=None), key)
    assert (after.selected, name) == (selected, chosen)


@pytest.mark.parametrize("look", [NO_LOOK, Look(Color.INDEXED, marks=True)])
def test_without_a_chosen_one_no_account_is_pointed_at(look):
    lines = render(choice(P, W, selected=None), 79, 24, look=look)
    assert "▸" not in "".join(lines) and "Refused" not in "".join(lines)
    assert "1 " in lines[2] and "n2 (work)" in lines[2]
    assert render(choice(P, W, selected=None), 12, 24)


@pytest.fixture
def mixed(home, store, work):
    """The others in the order: personal, unlabelled, work, personal, work."""
    labels = {"c1": P, "c2": U, "c3": W, "c4": P, "c5": W}
    for name, label in labels.items():
        add(home, store, name, Tool.CODEX, label)
    return work


@pytest.mark.parametrize(
    ("content", "names", "selected"),
    [
        (W, ["c3", "c5", "c1", "c2", "c4"], 0),
        (P, ["c1", "c4", "c2", "c3", "c5"], 0),
        (U, ["c1", "c2", "c3", "c4", "c5"], None),
    ],
)
def test_accounts_with_the_label_of_the_session_come_first(
    mixed, store, content, names, selected
):
    found = choice_for(mixed, content, "Garden", store)
    assert [each.account.name for each in found.destinations] == names
    assert found.selected == selected


def test_an_unlabelled_account_is_not_chosen_and_says_why():
    before = choice(P, U, selected=1)
    assert on_key(before, "enter") == (before, None)
    text = "\n".join(render(before, 120, 24))
    assert "n2 (unlabelled)" in text
    assert "Refused: n2 is unlabelled. To see why: cerberus doctor" in text
    assert "Refused" not in "\n".join(render(choice(P, U), 120, 24))


@pytest.mark.parametrize("name", ["claude-personal", "n" * 90])
def test_the_command_in_the_reason_fits_80_columns(name):
    unlabelled = Destination(Account(name, Tool.CODEX, U, "/invented"), U)
    lines = render(Choice("Garden", (unlabelled,)), 79, 24)
    assert any(line.endswith("cerberus doctor") for line in lines)


def test_without_an_account_no_key_chooses():
    none = choice(refusal="There is no other account.")
    for key in ("enter", "1", "right"):
        assert on_key(none, key) == (none, None)
    assert "There is no other account." in "\n".join(render(none, 80, 24))


def test_render_is_one_line_of_accounts():
    assert render(choice(P, W, selected=1), 79, 24, look=Look(marks=True)) == [
        'cerberus ─ hand off "Garden" to',
        "",
        "   1 >_ n1 (personal) ▸ 2 ✦ n2 (work)",
        "",
        " ←→ or a number to choose  ⏎ hand off  q back",
    ]


@pytest.mark.parametrize("width", [1, 3, 20, 40, 79, 200])
@pytest.mark.parametrize("height", [1, 2, 3, 5, 24])
@pytest.mark.parametrize("selected", [0, 5, 11])
def test_it_fits_and_shows_the_selected_one(width, height, selected):
    many = choice(*[P, W, U] * 4, selected=selected)
    plain = render(many, width, height, look=Look(marks=True))
    colored = render(many, width, height, look=Look(Color.INDEXED, marks=True))
    assert [re.sub(r"\x1b\[[0-9;]+m", "", line) for line in colored] == plain
    assert len(plain) <= height
    assert all(sum(map(char_width, line)) <= width for line in plain)
    if width >= 40:
        assert any(f"▸ {selected + 1} " in line for line in plain)


def test_the_title_and_names_are_safe():
    hostile = replace(choice(P), title="a\x1b[2Jb\nc\u202e me@secret.example")
    text = "".join(render(hostile, 200, 24, look=NO_LOOK))
    assert not set(text) & set("\x1b\n\u202e") and "secret.example" not in text


# On a terminal


def test_h_hands_the_chosen_session_off(
    two, work, personal, codex, home, store, sessions
):
    running = sessions()
    text = choosing(running, down=1)
    assert 'hand off "Budget" to' in text
    assert "1 ✻ claude-home (personal)" in text and "2 >_ codex-home" in text
    assert "claude-work" not in text
    running.type("2")
    running.until(KEYS)
    assert "✻ claude-work (work)  →  >_ codex-home (personal)" in running.screen.text
    assert 'Session  "Budget"' in running.screen.text
    assert sent(home, "codex") is None
    running.type("g")
    question = running.until("[N]o")
    assert "work → personal: claude-work ▸ codex-home" in question
    running.type("y\n")
    assert running.ends() == 0, running.screen.everything
    (_, prompt) = sent(home, "codex")
    marker = MARKER.match(prompt)
    assert marker[2] == "work" and "Budget" in prompt and "Garden" not in prompt
    (line,) = crossings(store)
    assert line["brief"] == marker[1] and line["source_account"] == "claude-work"
    running.assert_restored()


def test_a_no_to_the_crossing_starts_nothing(two, codex, home, store, sessions):
    running = sessions()
    choosing(running)
    running.type("1")
    running.until(KEYS)
    running.type("g")
    running.until("[N]o")
    running.type("\n")
    assert running.ends() == 1
    assert running.screen.text.endswith("Not started.")
    assert sent(home, "codex") is None and crossings(store) == []


def test_enter_takes_no_account_of_another_label(two, codex, home, store, sessions):
    running = sessions()
    assert "▸" not in choosing(running)
    running.type("\r\r")
    time.sleep(0.3)
    running.type("\x1b[C")
    assert "▸ 1 >_ codex-home (personal)" in running.until("▸ 1")
    assert briefs(store) == []
    running.type("\r")
    running.until(KEYS)


def test_enter_takes_the_first_account_of_the_same_label(
    home, store, codex, two, sessions
):
    """Whatever was added first."""
    add(home, store, "codex-work", Tool.CODEX, Label.WORK)
    running = sessions()
    text = choosing(running)
    assert "▸ 1 >_ codex-work (work)   2 >_ codex-home (personal)" in text
    running.type("\r")
    running.until(KEYS)
    assert "→  >_ codex-work (work)" in running.screen.text


def test_the_account_being_left_writes_the_brief_here_too(two, codex, home, sessions):
    writing_claude(home)
    running = sessions()
    choosing(running)
    running.type("1")
    assert "Brief    written by claude-work" in running.until("[b]asic")
    assert len(calls(home, "claude")) == 1


@pytest.mark.parametrize("key", ["q", "\x1b"])
def test_going_back_to_the_list_does_nothing(two, codex, home, store, sessions, key):
    running = sessions()
    choosing(running, down=1)
    running.type(key)
    text = running.until("h hand off")
    assert re.search(r"▸ .*Budget", text)
    assert briefs(store) == []
    running.type("q")
    assert running.ends() == 0
    assert running.screen.everything == "$ cerberus"
    assert_nothing_started(home, store)
    running.assert_restored()


def test_ctrl_c_at_the_choice_ends_it(two, codex, home, store, sessions):
    running = sessions()
    choosing(running)
    running.type("\x03")
    assert running.ends() == 130
    assert_nothing_started(home, store)
    running.assert_restored()


def test_keys_typed_before_the_choice_do_not_answer_it(two, codex, store, sessions):
    running = sessions()
    running.until("h hand off")
    running.type("h1")
    running.until(WHERE)
    assert briefs(store) == []


SLOW = """
import os, time
from cerberus import sessions_command
real = sessions_command.choice_for
def slow(*args):
    open({asked!r}, "w").close()
    while not os.path.exists({typed!r}):
        time.sleep(0.01)
    return real(*args)
sessions_command.choice_for = slow
"""


def test_keys_typed_while_the_choice_is_made_do_not_answer_it(
    two, codex, home, store, sessions
):
    asked, typed = home / "asked", home / "typed"
    running = sessions(setup=SLOW.format(asked=str(asked), typed=str(typed)))
    running.until("h hand off")
    running.type("h")
    running.until(lambda _: asked.exists())
    running.type("1")
    time.sleep(0.2)  # until the terminal has it
    typed.touch()
    running.until(WHERE)
    running.type("q")
    running.until("h hand off")
    assert briefs(store) == []


def test_an_unlabelled_account_is_shown_and_refused(two, codex, home, store, sessions):
    store.save_account(replace(codex, label=Label.UNKNOWN))
    running = sessions()
    assert "codex-home (unlabelled)" in choosing(running)
    running.type("1\r")
    assert "codex-home is unlabelled" in running.until("Refused")
    running.type("q")
    running.until("h hand off")
    assert briefs(store) == []
    assert_nothing_started(home, store)


def test_agy_is_offered_but_its_own_sessions_are_not(two, agy, home, store, sessions):
    running = sessions()
    choosing(running)
    running.type("1")
    running.until(KEYS)
    assert "→  ✦ agy (personal)" in running.screen.text
    running.type("q")
    assert running.ends() == 1

    running = sessions("agy")
    text = choosing(running)
    assert "agy sessions cannot be read for a brief yet." in text
    assert "claude-work" not in text


def test_without_another_account_it_says_so(two, sessions):
    assert "no other account" in choosing(sessions())


def test_what_is_printed_has_no_hint_of_it(two, codex, folder, sessions):
    running = sessions("--json")
    assert running.ends() == 0
    rows = json.loads(running.screen.everything.removeprefix("$ cerberus"))
    assert set(rows[0]) == {"id", "tool", "updated", "label", "title"}
