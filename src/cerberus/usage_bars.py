"""The limits as bars: one line per limit, under the account that they are for."""

import math
from collections.abc import Iterable

from cerberus.models import Account, Usage, Window
from cerberus.output import clean
from cerberus.usage_table import (
    cut,
    notes_on,
    pad,
    percent_used,
    reset_words,
    text_width,
    used_text,
)

LEAST_WIDTH = 60  # columns, below which the plain table is easier to read
FULL, EMPTY = "━", "─"
CELLS = 20
_BESIDE_NAME = 2 + 2 + CELLS + 2 + len("100% used")
_BOLD, _DIM, _PLAIN = "\x1b[1m", "\x1b[2m", "\x1b[0m"
_GREEN, _YELLOW, _RED = "\x1b[32m", "\x1b[33m", "\x1b[31m"
_PLENTY, _LITTLE = 50, 20  # percent left


def _paint(text: str, style: str, color: bool) -> str:
    return f"{style}{text}{_PLAIN}" if color and text else text


def _style(left: float) -> str:
    if left > _PLENTY:
        return _GREEN
    return _YELLOW if left > _LITTLE else _RED


def bar(window: Window, color: bool) -> str:
    """It fills up. Full only if nothing is left, and empty only if all is."""
    used = percent_used(window)
    full = max(math.floor(used / 100 * CELLS), 1 if used > 0 else 0)
    style = _style(window.percent_left)
    rest = EMPTY * (CELLS - full)
    return _paint(FULL * full, style, color) + _paint(rest, _DIM, color)


def _limit(window: Window, names: int, width: int, color: bool) -> str:
    name = pad(cut(clean(window.name), names), names)
    text = used_text(window).rjust(len("100% used"))
    used = _paint(text, _style(window.percent_left), color)
    reset = clean(reset_words(window))
    if not reset or names + _BESIDE_NAME + 2 + text_width(reset) > width:
        reset = ""
    end = f"  {_paint(reset, _DIM, color)}" if reset else ""
    return f"  {name}  {bar(window, color)}  {used}{end}"


def _heading(
    account: Account, notes: list[str], names: int, width: int, color: bool
) -> str:
    """Shortens the reason in the notes before the age of the numbers."""
    name = pad(cut(clean(account.name), names), names)
    start = f"  {clean(account.label.value)}  "
    reason, *age = notes or [""]
    end = "".join(f" · {note}" for note in age)
    reason = cut(reason, width - names - text_width(start + end))
    rest = cut(f"{start}{reason}{end}".rstrip(), width - names)
    return _paint(name, _BOLD, color) + _paint(rest, _DIM, color)


def tightest_first(usage: Usage) -> list[Window]:
    """The tightest first."""
    return sorted(usage.windows, key=lambda window: window.percent_left)


def bars(
    accounts: Iterable[Account],
    usages: dict[str, Usage],
    now: float,
    width: int,
    color: bool,
) -> str:
    """No line is wider than width, which is at least LEAST_WIDTH."""
    accounts = list(accounts)
    found = [usages.get(a.name, Usage(error="not checked")) for a in accounts]
    names = [clean(window.name) for usage in found for window in usage.windows]
    longest = max(text_width(name) for name in [*names, "credits"])
    limits = min(longest, width - _BESIDE_NAME)
    longest = max((text_width(clean(a.name)) for a in accounts), default=0)
    headings = min(longest, width // 3)
    lines = []
    for account, usage in zip(accounts, found, strict=True):
        notes = notes_on(usage, now)
        lines.append(_heading(account, notes, headings, width, color))
        lines += [
            _limit(window, limits, width, color) for window in tightest_first(usage)
        ]
        if usage.credits is not None:
            unlimited = usage.credits == math.inf
            amount = "unlimited" if unlimited else f"{usage.credits:.2f}"
            lines.append(f"  {pad('credits', limits)}  {amount}")
    return "\n".join(lines)
