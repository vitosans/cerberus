"""The list of one account's sessions to choose from, drawn in place.

It never starts a tool: it gives back what was chosen, once the terminal is as
it was.
"""

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

from cerberus.adapters import adapter_for
from cerberus.destinations import Choice, choose
from cerberus.marks import NO_LOOK, PLAIN, Look, tool_mark
from cerberus.models import Account, Label, Session
from cerberus.output import age_text, clean, one_line
from cerberus.picker import (
    MOVES,
    NO_POINTER,
    POINTER,
    REDRAW_EVERY,
    SELECTED,
    first_shown,
    what_fits,
)
from cerberus.policy import Decision, decide_resume
from cerberus.terminal import Terminal, TerminalGone
from cerberus.usage_table import cut, pad, text_width

_HELP = " ↑↓ choose  ⏎ resume  h hand off  q quit"
_SHORT_HELP = " ⏎ resume  h hand off  q quit"  # where that is too wide
_ASKS, _NO_ASKS = "! ", "  "
_WHAT_ASKS_MEANS = " ! work/personal differs or is unknown"
_GAP = "  "
_BEFORE_NAME = "cerberus ─ "
_LABELS = max(len(label) for label in Label)


@dataclass(frozen=True)
class Row:
    session: Session
    content: Label


@dataclass(frozen=True)
class State:
    rows: tuple[Row, ...]  # at least one
    account: Account
    label: Label  # of whoever is signed in to the account now
    folder: str
    selected: int = 0


@dataclass(frozen=True)
class HandOff:
    """That the session is to be handed off, and to which account."""

    session: Session
    destination: str


def on_key(state: State, key: str) -> State:
    if key not in MOVES:
        return state
    return replace(state, selected=(state.selected + MOVES[key]) % len(state.rows))


def title_text(session: Session) -> str:
    """The title, which another program wrote, as one safe line."""
    return clean(one_line(session.title))


def session_age(session: Session, now: float) -> str:
    return age_text(now - session.updated)


def _asks(row: Row, account: Label) -> bool:
    """Whether the labels differ or cannot be told, so that it can be asked about."""
    return decide_resume(row.content, account, False) is not Decision.ALLOW


def _header(state: State, marks: bool) -> str:
    label = "unlabelled" if state.label is Label.UNKNOWN else state.label.value
    if adapter_for(state.account.tool).slow_identity:
        label += ", login checked on resume"  # until then it is the stored one
    name = clean(state.account.name)
    mark = f"{tool_mark(state.account.tool)} " if marks else ""
    return f"{_BEFORE_NAME}{mark}{name} ({label}) ─ {one_line(state.folder)}"


def _paint_header(line: str, state: State, look: Look) -> str:
    """With the mark in its color, if the line was not cut before its end."""
    before = _BEFORE_NAME + tool_mark(state.account.tool)
    if not look.marks or not line.startswith(before):
        return line
    mark = tool_mark(state.account.tool, look.color)
    return f"{_BEFORE_NAME}{mark}{line.removeprefix(before)}"


def _around(
    state: State, width: int, height: int, marks: bool
) -> tuple[list[str], list[str]]:
    """What goes above and below the rows, leaving things out if it is low."""
    header = _header(state, marks)
    why = (
        [_WHAT_ASKS_MEANS] if any(_asks(row, state.label) for row in state.rows) else []
    )
    keys = _HELP if text_width(_HELP) <= width else _SHORT_HELP
    choices = (([header, ""], ["", *why, keys]), ([header], [*why, keys]), ([], why))
    return what_fits(choices, len(state.rows), height) or ([], [])


def _row_line(row: Row, account: Label, age: str) -> str:
    mark = _ASKS if _asks(row, account) else _NO_ASKS
    label = pad(row.content.value, _LABELS)
    return f"{age}{_GAP}{label}{_GAP}{mark}{title_text(row.session)}"


def render(
    state: State, width: int, height: int, *, now: float, look: Look = NO_LOOK
) -> list[str]:
    """The lines to show, scrolled to the selected row if height is too low."""
    above, below = _around(state, width, height, look.marks)
    room = max(0, height - len(above) - len(below))
    first = first_shown(state.selected, len(state.rows), room)
    ages = [session_age(row.session, now) for row in state.rows]
    widest = max(map(text_width, ages), default=0)
    lines = []
    for index in range(first, min(first + room, len(state.rows))):
        selected = index == state.selected
        line = _row_line(state.rows[index], state.label, ages[index].rjust(widest))
        line = cut((POINTER if selected else NO_POINTER) + line, width).rstrip()
        lines.append(f"{SELECTED}{line}{PLAIN}" if look.color and selected else line)
    return [
        *(_paint_header(cut(line, width), state, look) for line in above),
        *lines,
        *(cut(line, width) for line in below),
    ]


def _handle(state: State, keys: Sequence[str]) -> tuple[State, str | None]:
    """The new state, and which of enter, h and q was pressed, if any. The keys
    after that one are dropped."""
    for key in keys:
        if key == "ctrl-c":
            raise KeyboardInterrupt
        if key in ("q", "escape"):
            return state, "q"
        if key in ("enter", "h"):
            return state, key
        state = on_key(state, key)
    return state, None


def pick_session(
    state: State, tty: Terminal, offer: Callable[[Session], Choice], *, look: Look
) -> Session | HandOff | None:
    """The session to resume or to hand off, or None to quit.

    offer gives the accounts to choose from after h. Ctrl-C raises
    KeyboardInterrupt.
    """
    try:
        with tty.opened():
            while not tty.ended:
                width, height = tty.size()
                # The last column stays empty, as writing there can wrap.
                width = max(1, width - 1)
                tty.draw(render(state, width, height, now=time.time(), look=look))
                state, key = _handle(state, tty.keys(REDRAW_EVERY))
                session = state.rows[state.selected].session
                if key == "q":
                    return None
                if key == "enter":
                    return session
                if key == "h":
                    choice = offer(session)
                    tty.discard_input()  # typed before the choice was shown
                    if name := choose(choice, tty, look=look):
                        return HandOff(session, name)
    except TerminalGone:
        pass
    return None
