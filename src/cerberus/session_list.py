"""The list of one account's sessions to choose from, drawn in place.

It never starts a tool: it gives back what was chosen, once the terminal is as
it was.
"""

import time
from collections.abc import Sequence
from dataclasses import dataclass, replace

from cerberus.models import Account, Label, Session
from cerberus.output import age_text, clean, one_line
from cerberus.picker import (
    MOVES,
    NO_POINTER,
    PLAIN,
    POINTER,
    REDRAW_EVERY,
    SELECTED,
    first_shown,
    what_fits,
)
from cerberus.policy import Decision, decide_resume
from cerberus.terminal import Terminal, TerminalGone
from cerberus.usage_table import cut, pad, text_width

_HELP = " ↑↓ choose  ⏎ resume  q quit"
_ASKS, _NO_ASKS = "! ", "  "
_WHY_ASKS = " ! asks first, unless you agreed before"
_GAP = "  "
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
    """Whether opening it is asked about, as far as no earlier yes covers it."""
    return decide_resume(row.content, account, False) is not Decision.ALLOW


def _header(state: State) -> str:
    label = "unlabelled" if state.label is Label.UNKNOWN else state.label.value
    name = clean(state.account.name)
    return f"cerberus ─ {name} ({label}) ─ {one_line(state.folder)}"


def _around(state: State, height: int) -> tuple[list[str], list[str]]:
    """What goes above and below the rows, leaving things out if it is low."""
    header = _header(state)
    why = [_WHY_ASKS] if any(_asks(row, state.label) for row in state.rows) else []
    choices = (([header, ""], ["", *why, _HELP]), ([header], [*why, _HELP]), ([], why))
    return what_fits(choices, len(state.rows), height) or ([], [])


def _row_line(row: Row, account: Label, age: str) -> str:
    mark = _ASKS if _asks(row, account) else _NO_ASKS
    label = pad(row.content.value, _LABELS)
    return f"{age}{_GAP}{label}{_GAP}{mark}{title_text(row.session)}"


def render(
    state: State, width: int, height: int, *, now: float, color: bool = False
) -> list[str]:
    """The lines to show, scrolled to the selected row if height is too low."""
    above, below = _around(state, height)
    room = max(0, height - len(above) - len(below))
    first = first_shown(state.selected, len(state.rows), room)
    ages = [session_age(row.session, now) for row in state.rows]
    widest = max(map(text_width, ages), default=0)
    lines = []
    for index in range(first, min(first + room, len(state.rows))):
        selected = index == state.selected
        line = _row_line(state.rows[index], state.label, ages[index].rjust(widest))
        line = cut((POINTER if selected else NO_POINTER) + line, width).rstrip()
        lines.append(f"{SELECTED}{line}{PLAIN}" if color and selected else line)
    return [
        *(cut(line, width) for line in above),
        *lines,
        *(cut(line, width) for line in below),
    ]


def _handle(state: State, keys: Sequence[str]) -> tuple[State, bool, Session | None]:
    """The new state, whether the list is done, and the session chosen."""
    for key in keys:
        if key == "ctrl-c":
            raise KeyboardInterrupt
        if key in ("q", "escape"):
            return state, True, None
        if key == "enter":
            return state, True, state.rows[state.selected].session
        state = on_key(state, key)
    return state, False, None


def pick_session(state: State, tty: Terminal, *, color: bool = True) -> Session | None:
    """The session chosen, or None to quit. Ctrl-C raises KeyboardInterrupt."""
    try:
        with tty.opened():
            while not tty.ended:
                width, height = tty.size()
                # The last column stays empty, as writing there can wrap.
                width = max(1, width - 1)
                tty.draw(render(state, width, height, now=time.time(), color=color))
                state, done, chosen = _handle(state, tty.keys(REDRAW_EVERY))
                if done:
                    return chosen
    except TerminalGone:
        pass
    return None
