"""The list of accounts to choose from, drawn in place.

It never starts a tool: it gives back what was chosen, once the terminal is as
it was and no usage query is left running.
"""

import threading
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from enum import Enum, auto
from pathlib import Path
from queue import Empty, SimpleQueue

from cerberus.adapters.query import Children
from cerberus.marks import MARK_COLUMN, NO_LOOK, PLAIN, Color, Look, mark_cell
from cerberus.models import Account, Label, Usage, Window
from cerberus.nearly_out import hints
from cerberus.output import clean, one_line
from cerberus.terminal import Terminal, TerminalGone
from cerberus.usage import unexpired
from cerberus.usage_bars import CELLS, bar, tightest_first
from cerberus.usage_table import columns, cut, limits_line, pad, text_width, with_hint

_HELP = "↑↓ choose  ⏎ start  c continue  p pin  d default  q quit"
POINTER, NO_POINTER = " ▸ ", "   "
SELECTED = "\x1b[1;36m"
_GAP = "  "
_NUMBERS = ("% used", " credits")  # one of them is in every line with a number
_FEWEST_ROWS = 3  # to show before anything around them
_MOST_AROUND = 5  # header, help, message and two empty lines
# Columns that a row keeps beside its marker, or the marker is shortened, or
# left out.
_ROOM_BESIDE_LONG, _ROOM_BESIDE_SHORT = 44, 24
_BARS_FROM = 97  # columns for a row, so that its text keeps about 75
_CLOSE_WAIT = 1.0
# Seconds, so that ages and limits that have reset are kept up to date.
REDRAW_EVERY = 60

Report = Callable[[str, Usage], None]


class Action(Enum):
    START = auto()
    CONTINUE = auto()
    PIN = auto()
    PIN_AGREED = auto()  # after a question about it
    DEFAULT = auto()
    DEFAULT_AGREED = auto()  # after a question about it
    QUIT = auto()


@dataclass(frozen=True)
class Row:
    account: Account
    label: Label
    usage: Usage | None  # None while it is being asked for
    pinned: bool
    default: bool
    inherited: bool = False  # the pin is a parent folder's
    implied: bool = False  # what a command takes here if it names no account


@dataclass(frozen=True)
class State:
    rows: tuple[Row, ...]
    selected: int
    message: str = ""
    folder: str = ""
    asking: bool = False  # whether the message is a question that y agrees to
    asking_action: Action = Action.PIN_AGREED


MOVES = {"up": -1, "k": -1, "down": 1, "j": 1}
_ACTIONS = {
    "enter": Action.START,
    "c": Action.CONTINUE,
    "p": Action.PIN,
    "d": Action.DEFAULT,
}


def on_key(state: State, key: str) -> tuple[State, Action | None]:
    if state.asking:
        if key == "y":
            return replace(state, asking=False), state.asking_action
        return replace(state, asking=False, message="Nothing was changed."), None
    if key in ("q", "escape"):
        return state, Action.QUIT
    if not state.rows:
        return state, None
    if key in MOVES:
        selected = (state.selected + MOVES[key]) % len(state.rows)
        return replace(state, selected=selected), None
    return state, _ACTIONS.get(key)


def folder_text(folder: Path, home: Path) -> str:
    """The folder, with ~ for home."""
    for start in (home, home.resolve()):
        if folder.is_relative_to(start):
            return str(Path("~") / folder.relative_to(start))
    return str(folder)


def _marker(row: Row, width: int) -> str:
    """Why the row stands out, in fewer words if there is less room."""
    if row.pinned and row.inherited:
        long, short = "pinned by a parent folder", "pinned"
    elif row.pinned:
        long, short = "★ pinned here", "★"
    elif row.default:
        long = short = "default"
    else:
        return ""
    for text, room in ((long, _ROOM_BESIDE_LONG), (short, _ROOM_BESIDE_SHORT)):
        if width - text_width(_GAP + text) >= room:
            return text
    return ""


def _limits(rows: Sequence[Row], now: float) -> list[Usage | None]:
    return [row.usage and unexpired(row.usage, now) for row in rows]


def _tightest(usage: Usage | None) -> Window | None:
    return next(iter(tightest_first(usage)), None) if usage else None


def _body(name: str, label: str, usage: Usage | None, now: float, room: int) -> str:
    if usage is None:
        return cut(_GAP.join((name, label, "checking…")), room)
    return limits_line(name, label, usage, now, room)


def _bodies(
    cells: Sequence[tuple[str, str]],
    usages: Sequence[Usage | None],
    now: float,
    rooms: Sequence[int],
) -> list[str]:
    each = zip(cells, usages, rooms, strict=True)
    return [_body(*cell, usage, now, room) for cell, usage, room in each]


def _with_bars(
    cells: Sequence[tuple[str, str]],
    usages: Sequence[Usage | None],
    now: float,
    rooms: Sequence[int],
) -> list[str] | None:
    """With a bar for the tightest limit. None if a name had to be shortened for
    it, as the bars would not be under each other then."""
    less = [room - CELLS - len(_GAP) for room in rooms]
    bodies = _bodies(cells, usages, now, less)
    lines = []
    for cell, body, usage in zip(cells, bodies, usages, strict=True):
        start = _GAP.join(cell) + _GAP
        if not body.startswith(start):
            return None
        window = _tightest(usage)
        drawn = bar(window, Color.NONE) if window else " " * CELLS
        lines.append(f"{start}{drawn}{_GAP}{body.removeprefix(start)}")
    return lines


def _row_lines(
    rows: Sequence[Row], now: float, width: int, *, allow_bars: bool = True
) -> tuple[list[str], bool]:
    """One line per account, with the markers under each other, and whether bars drew."""
    labels = [
        "unlabelled" if row.label is Label.UNKNOWN else row.label.value for row in rows
    ]
    names = [clean(row.account.name) for row in rows]
    cells = columns(list(zip(names, labels, strict=True)), width)
    usages = _limits(rows, now)
    markers = [_marker(row, width) for row in rows]
    rooms = [width - text_width(_GAP + m) if m else width for m in markers]
    bodies = None
    if allow_bars and width >= _BARS_FROM and any(map(_tightest, usages)):
        bodies = _with_bars(cells, usages, now, rooms)
    has_bars = bodies is not None
    bodies = bodies or _bodies(cells, usages, now, rooms)
    widest = max(map(text_width, bodies), default=0)
    lines = [
        pad(body, min(widest, room)) + _GAP + marker if marker else body
        for body, marker, room in zip(bodies, markers, rooms, strict=True)
    ]
    return lines, has_bars


def _with_marks(
    rows: Sequence[Row], now: float, width: int, *, allow_bars: bool, marks: bool
) -> tuple[list[str], bool, bool]:
    """Like _row_lines, with a column of marks before them, and whether it drew.

    It is left out where a row would lose its tightest limit to it.
    """
    lines, has_bars = _row_lines(rows, now, width, allow_bars=allow_bars)
    if not marks or width <= MARK_COLUMN:
        return lines, has_bars, False
    less, less_bars = _row_lines(rows, now, width - MARK_COLUMN, allow_bars=allow_bars)
    for number in _NUMBERS:
        pairs = zip(lines, less, strict=True)
        if any(number in before and number not in after for before, after in pairs):
            return lines, has_bars, False
    marked = [
        mark_cell(row.account.tool) + line for row, line in zip(rows, less, strict=True)
    ]
    return marked, less_bars, True


def _with_hints(
    lines: Sequence[str],
    rows: Sequence[Row],
    usages: Sequence[Usage | None],
    width: int,
) -> list[str]:
    """After all else, where there is room left."""
    accounts = [replace(row.account, label=row.label) for row in rows]
    names = [account.name for account in accounts]
    implied = next((row.account.name for row in rows if row.implied), None)
    found = hints(accounts, dict(zip(names, usages, strict=True)), implied)
    return [
        with_hint(line, found.get(name, ()), width)
        for name, line in zip(names, lines, strict=True)
    ]


def paint_line(line: str, painted: Sequence[tuple[str, str]], selected: bool) -> str:
    """The parts that have a color of their own in it, and the rest highlighted if
    selected. painted has these parts in order, each without and with its color."""
    done = []
    for plain, colored in [*painted, ("", "")]:
        before, found, after = line.partition(plain) if plain else (line, "", "")
        if plain and not found:
            continue
        done.append(f"{SELECTED}{before}{PLAIN}" if selected and before else before)
        done.append(colored)
        line = after
    return "".join(done)


def _own_colors(
    row: Row, usage: Usage | None, has_marks: bool, has_bars: bool, color: Color
) -> list[tuple[str, str]]:
    """The parts of a row's line that keep their own color, for paint_line."""
    parts = []
    if has_marks:
        parts.append((mark_cell(row.account.tool), mark_cell(row.account.tool, color)))
    if has_bars and (window := _tightest(usage)):
        parts.append((bar(window, Color.NONE), bar(window, color)))
    return parts


def what_fits(
    choices: Sequence[tuple[list[str], list[str]]], rows: int, height: int
) -> tuple[list[str], list[str]] | None:
    """The first choice of lines above and below that leaves room for some rows."""
    fewest = min(rows, _FEWEST_ROWS)
    for above, below in choices:
        if height - len(above) - len(below) >= fewest:
            return above, below
    return None


def first_shown(selected: int, rows: int, room: int) -> int:
    """Where to scroll to, so that the selected row is in the room there is."""
    return max(0, min(selected - room // 2, rows - room))


def _around(state: State, height: int) -> tuple[list[str], list[str]]:
    """What goes above and below the rows, leaving things out if it is low."""
    header = [f"cerberus ─ {one_line(state.folder)}"]
    message = [f" {one_line(state.message)}"] if state.message else []
    choices = (
        ([*header, ""], ["", *message, f" {_HELP}"]),
        (header, [*message, f" {_HELP}"]),
        ([], message),
    )
    if fitting := what_fits(choices, len(state.rows), height):
        return fitting
    # A confirmation question must never be hidden while waiting for y.
    if state.asking and message and height >= 1:
        return [], message
    return [], []


def render(
    state: State,
    width: int,
    *,
    height: int | None = None,
    now: float = 0,
    look: Look = NO_LOOK,
    allow_bars: bool = True,
) -> list[str]:
    """The lines to show, scrolled to the selected row if height is too low."""
    if height is None:
        height = len(state.rows) + _MOST_AROUND
    above, below = _around(state, height)
    room = max(0, height - len(above) - len(below))
    first = first_shown(state.selected, len(state.rows), room)
    lines, usages = [], _limits(state.rows, now)
    row_width = max(1, width - len(POINTER))
    row_lines, has_bars, has_marks = _with_marks(
        state.rows, now, row_width, allow_bars=allow_bars, marks=look.marks
    )
    row_lines = _with_hints(row_lines, state.rows, usages, row_width)
    for index, line in list(enumerate(row_lines))[first : first + room]:
        selected = index == state.selected
        line = cut((POINTER if selected else NO_POINTER) + line, width).rstrip()
        if look.color:
            row = state.rows[index]
            parts = _own_colors(row, usages[index], has_marks, has_bars, look.color)
            line = paint_line(line, parts, selected)
        lines.append(line)
    return [
        *(cut(line, width) for line in above),
        *lines,
        *(cut(line, width) for line in below),
    ]


class _Refresh:
    """The usage queries, asked in the background until they are stopped."""

    def __init__(self, ask: Callable[[Children, Report], object], wake: Callable):
        self._ask, self._wake = ask, wake
        self._children = Children()
        self._answered: set[str] = set()
        self._found: SimpleQueue[tuple[str, Usage] | None] = SimpleQueue()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start_once(self) -> None:
        if self._thread.ident is None:
            self._thread.start()

    def _run(self) -> None:
        # Printed here an error would spoil the list. The rows left without an
        # answer say that there is none.
        with suppress(Exception):
            self._ask(self._children, self._report)
        self._put(None)

    def _report(self, name: str, usage: Usage) -> None:
        self._put((name, usage))

    def _put(self, found: tuple[str, Usage] | None) -> None:
        self._found.put(found)
        self._wake()

    def update(self, state: State) -> State:
        """The state with what was found since the last time."""
        rows = state.rows
        while True:
            try:
                found = self._found.get_nowait()
            except Empty:
                return replace(state, rows=rows)
            if found is None:
                rows = tuple(map(self._ended, rows))
            else:
                name, usage = found
                self._answered.add(name)
                rows = tuple(
                    replace(row, usage=usage) if row.account.name == name else row
                    for row in rows
                )

    def _ended(self, row: Row) -> Row:
        """The row with a reason if it got no answer, beside any older numbers."""
        if row.account.name in self._answered:
            return row
        known = row.usage or Usage()
        return replace(row, usage=replace(known, error="could not read usage"))

    def stop(self) -> None:
        """Kill the tools, and wait a moment for them to be cleaned up."""
        self._children.kill_all()
        if self._thread.ident is not None:
            self._thread.join(_CLOSE_WAIT)


def _choose(
    state: State,
    refresh: _Refresh,
    change: Callable[[State, Action], State],
    tty: Terminal,
    look: Look,
    allow_bars: bool,
) -> tuple[Action, str] | None:
    while not tty.ended:
        width, height = tty.size()
        # The last column stays empty, as writing there can wrap.
        width = max(1, width - 1)
        lines = render(
            state,
            width,
            height=height,
            now=time.time(),
            look=look,
            allow_bars=allow_bars,
        )
        tty.draw(lines)
        refresh.start_once()
        keys = tty.keys(REDRAW_EVERY)
        state = refresh.update(state)
        for key in keys:
            if key == "ctrl-c":
                raise KeyboardInterrupt
            state, action = on_key(state, key)
            if action is Action.QUIT:
                return None
            if action in (Action.START, Action.CONTINUE):
                return action, state.rows[state.selected].account.name
            if action is not None:
                state = change(state, action)
            if state.asking:
                tty.discard_input()
                break  # what was typed before the question is no answer to it
    return None


def pick(
    state: State,
    refresh: Callable[[Children, Report], object],
    change: Callable[[State, Action], State],
    tty: Terminal,
    *,
    look: Look,
    allow_bars: bool = True,
) -> tuple[Action, str] | None:
    """START or CONTINUE and an account's name, or None to quit.

    refresh runs in the background, records the tools it starts and reports
    each account's usage. change carries out the other actions and gives the new
    state. Ctrl-C raises KeyboardInterrupt.
    """
    asking = _Refresh(refresh, tty.wake)
    try:
        with tty.opened():
            try:
                return _choose(state, asking, change, tty, look, allow_bars)
            finally:
                asking.stop()
    except TerminalGone:
        return None
