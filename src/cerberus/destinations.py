"""Which account to hand a session off to, chosen on one line.

It never starts anything: it gives back the name that was chosen.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace

from cerberus.labels import label_now
from cerberus.marks import NO_LOOK, Look, tool_mark
from cerberus.models import Account, Label, Tool
from cerberus.output import clean, one_line
from cerberus.picker import MOVES, NO_POINTER, POINTER, REDRAW_EVERY, paint_line
from cerberus.policy import SOURCES, can_hand_off
from cerberus.store import Store
from cerberus.terminal import Terminal
from cerberus.usage_table import cut, text_width

_HELP = " ←→ or a number to choose  ⏎ hand off  q back"
_HELP_NONE = " q back"
_MOVES = {**MOVES, "left": -1, "right": 1}
_NAME_IN_REASON = 24  # columns, so that the command after it fits in 80
_NO_OTHER = (
    "There is no other account to hand it off to. To add one: cerberus account add"
)


@dataclass(frozen=True)
class Destination:
    account: Account
    label: Label  # of whoever is signed in to it now, as far as that is known


@dataclass(frozen=True)
class Choice:
    title: str  # of the session
    destinations: tuple[Destination, ...]
    refusal: str = ""  # why there is nothing to choose
    selected: int | None = 0  # None until a key chooses


def no_source(tool: Tool) -> str:
    return f"{tool} sessions cannot be read for a brief yet."


def choice_for(source: Account, content: Label, title: str, store: Store) -> Choice:
    """The accounts that a session of the source can be handed off to.

    Those with the label of its content come first, and one of another label is
    never selected beforehand.
    """
    if source.tool not in SOURCES:
        return Choice(title, (), no_source(source.tool))
    found = tuple(
        Destination(account, label_now(account, store))
        for account in store.accounts().values()
        if can_hand_off(source, account)
    )
    if not found:
        return Choice(title, (), _NO_OTHER)
    if content is Label.UNKNOWN:
        return Choice(title, found, selected=None)
    ordered = tuple(sorted(found, key=lambda each: each.label is not content))
    selected = 0 if ordered[0].label is content else None
    return Choice(title, ordered, selected=selected)


def on_key(choice: Choice, key: str) -> tuple[Choice, str | None]:
    """The choice after the key, and the name of the account if that is final."""
    count = len(choice.destinations)
    if not count:
        return choice, None
    if key in _MOVES:
        step = _MOVES[key]
        # From before the first, or from behind the last.
        start = (-1 if step > 0 else 0) if choice.selected is None else choice.selected
        return replace(choice, selected=(start + step) % count), None
    if key in tuple("123456789") and int(key) <= count:
        choice = replace(choice, selected=int(key) - 1)
    elif key != "enter" or choice.selected is None:
        return choice, None
    chosen = choice.destinations[choice.selected]
    # Then the reason is shown, as it is now the selected one.
    refused = chosen.label is Label.UNKNOWN
    return choice, None if refused else chosen.account.name


def _message(choice: Choice) -> str:
    if not choice.destinations:
        return choice.refusal
    if choice.selected is None:
        return ""
    chosen = choice.destinations[choice.selected]
    if chosen.label is not Label.UNKNOWN:
        return ""
    name = cut(chosen.account.name, _NAME_IN_REASON)
    return f"Refused: {name} is unlabelled. To see why: cerberus doctor"


def _cell(number: int, destination: Destination, selected: bool, marks: bool) -> str:
    account, label = destination.account, destination.label
    mark = f"{tool_mark(account.tool)} " if marks else ""
    shown = "unlabelled" if label is Label.UNKNOWN else label.value
    pointer = POINTER if selected else NO_POINTER
    return f"{pointer}{number} {mark}{clean(account.name)} ({shown})"


def _first_shown(cells: Sequence[str], selected: int, width: int) -> int:
    """Leaves out those at the start until the selected one fits."""
    first = 0
    while first < selected and text_width("".join(cells[first : selected + 1])) > width:
        first += 1
    return first


def _accounts_line(choice: Choice, width: int, look: Look) -> str:
    cells = [
        _cell(index + 1, each, index == choice.selected, look.marks)
        for index, each in enumerate(choice.destinations)
    ]
    shown, room = [], width
    for index in range(_first_shown(cells, choice.selected or 0, width), len(cells)):
        cell = cut(cells[index], room)
        room -= text_width(cell)
        if look.color:
            tool = choice.destinations[index].account.tool
            marks = [(tool_mark(tool), tool_mark(tool, look.color))]
            painted = marks if look.marks else []
            cell = paint_line(cell, painted, index == choice.selected)
        shown.append(cell)
        if room <= 0:
            break
    return "".join(shown)


def render(
    choice: Choice, width: int, height: int, *, look: Look = NO_LOOK
) -> list[str]:
    """The lines to show, of which the one with the accounts goes last."""
    header = cut(f'cerberus ─ hand off "{clean(one_line(choice.title))}" to', width)
    accounts = [_accounts_line(choice, width, look)] if choice.destinations else []
    message = _message(choice)
    says = [cut(f" {clean(one_line(message))}", width)] if message else []
    help_line = cut(_HELP if choice.destinations else _HELP_NONE, width)
    parts = [part for part in (accounts, says) if part]
    spaced = [line for part in parts for line in ("", *part)]
    needed = [*accounts, *says]
    for lines in (
        [header, *spaced, "", help_line],
        [header, *needed, help_line],
        [*needed, help_line],
    ):
        if len(lines) <= height:
            return lines
    return needed[:height]


def choose(choice: Choice, tty: Terminal, *, look: Look) -> str | None:
    """The account's name, or None to go back. The terminal must be opened.

    Ctrl-C raises KeyboardInterrupt.
    """
    while not tty.ended:
        width, height = tty.size()
        # The last column stays empty, as writing there can wrap.
        tty.draw(render(choice, max(1, width - 1), height, look=look))
        for key in tty.keys(REDRAW_EVERY):
            if key == "ctrl-c":
                raise KeyboardInterrupt
            if key in ("q", "escape"):
                return None
            choice, name = on_key(choice, key)
            if name is not None:
                return name
    return None
