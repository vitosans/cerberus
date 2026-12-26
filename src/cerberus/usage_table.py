"""The usage table: one line per account, the tightest limit always on it."""

import math
import re
import unicodedata
from collections.abc import Iterable

from cerberus.adapters.query import reset_text
from cerberus.models import Account, Usage, Window

_SHOW_AGE_AFTER = 300
_EMAIL = re.compile(r"\S*@\S*")
_ZONE = re.compile(r"\s*\([^()]*\)\s*$")
_SHORTEST_CUT_REASON = len("unknown: …")
_SHORTEST_NAME = 8
_SHORTEST_LABEL = 4


def _clean(text: str) -> str:
    """Without addresses or control characters, which could redraw the screen."""
    safe = "".join(
        " " if unicodedata.category(char)[0] == "C" or char in "\u2028\u2029" else char
        for char in text
    )
    return _EMAIL.sub("[hidden]", safe)


def _char_width(char: str) -> int:
    if unicodedata.category(char) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def _width(text: str) -> int:
    return sum(map(_char_width, text))


def _cut(text: str, width: int) -> str:
    if _width(text) <= width:
        return text
    kept, used = [], 1  # for the "…"
    for char in text:
        used += _char_width(char)
        if used > width:
            break
        kept.append(char)
    return "".join(kept) + "…" if width > 0 else ""


def _pad(text: str, width: int) -> str:
    return text + " " * (width - _width(text))


def _age(seconds: float) -> str:
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 2 * 86400:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def _percent(left: float) -> str:
    """Rounded down, and never to 0% while something is left."""
    return "<1%" if 0 < left < 1 else f"{math.floor(round(left, 6))}%"


def _short(name: str) -> str:
    if name == "week (all models)":
        return "week"
    if model := re.fullmatch(r"week \((.+)\)", name):
        return model[1]
    name = re.sub(r"\s+models\b", "", name, flags=re.IGNORECASE)
    return re.sub(r"\bweekly$", "week", name.replace(" and ", "/"))


def _reset(window: Window) -> str:
    if window.resets_at is not None:
        when = reset_text(window.resets_at)
    else:
        when = window.resets and _ZONE.sub("", window.resets)
    return f", resets {when}" if when else ""


def _numbers(usage: Usage, reset: bool, short: bool) -> list[str]:
    """The limits, tightest first. Only that one says when it resets."""
    numbers = []
    for window in sorted(usage.windows, key=lambda window: window.percent_left):
        name = _short(window.name) if short else window.name
        text = f"{name} {_percent(window.percent_left)} left"
        if reset and not numbers:
            text += _reset(window)
        numbers.append(text)
    if usage.credits is not None:
        amount = "unlimited" if usage.credits == math.inf else f"{usage.credits:.2f}"
        numbers.append(f"{amount} credits")
    return [_clean(number) for number in numbers]


def _notes(usage: Usage, now: float) -> list[str]:
    """What comes before the numbers: why they are old, and how old."""
    notes = [] if usage.error is None else [f"unknown: {usage.error}"]
    if not usage.windows and usage.credits is None:
        return [_clean(note) for note in notes] or ["no limits reported"]
    age = now - usage.measured_at
    if age > _SHOW_AGE_AFTER or usage.error is not None:
        notes.append(f"as of {_age(max(0, age))} ago")
    return [_clean(note) for note in notes]


def _compose(
    name: str, label: str, parts: list[str], more: bool, compact: bool = False
) -> str:
    """more says that something after these parts was left out."""
    gap, dot, end = (" ", "·", "…") if compact else ("  ", " · ", " …")
    return f"{name}{gap}{label}{gap}{dot.join(parts)}{end if more else ''}"


def _cut_window(number: str, width: int) -> str:
    """Cuts the end off a window's name, and nothing off its percentage."""
    name, percent, left = number.rsplit(" ", 2)
    return f"{_cut(name, max(width, 1))} {percent} {left}"


def _squeeze(
    name: str,
    label: str,
    usage: Usage,
    notes: list[str],
    number: str,
    more: bool,
    width: int,
) -> str:
    """One limit only. Makes room without losing it or its age.

    Shortens the reason, then the account name, then the label, then what
    stands between them, then the window's name.
    """
    name, label, parts = name.rstrip(), label.rstrip(), [*notes, number]

    def over(compact: bool = False) -> int:
        return _width(_compose(name, label, parts, more, compact)) - width

    if usage.error is not None and over() > 0:
        room = _width(parts[0]) - over()
        fits = room >= _SHORTEST_CUT_REASON
        parts[0] = _cut(parts[0], room) if fits else "unknown"
    if over() > 0:
        name = _cut(name, max(_width(name) - over(), _SHORTEST_NAME))
    if over() > 0:
        label = label[:_SHORTEST_LABEL]
    compact = over() > 0
    if compact and over(compact) > 0 and usage.windows:
        room = _width(number.rsplit(" ", 2)[0]) - over(compact)
        parts[-1] = _cut_window(number, room)
    line = _compose(name, label, parts, more, compact)
    # Only far narrower than 60 columns: better no number than a cut one.
    return line if _width(line) <= width else _cut(f"{name}  {label} …", width)


def _line(name: str, label: str, usage: Usage, now: float, width: int) -> str:
    """Drops the reset, then shortens names, then omits the roomiest limits."""
    notes = _notes(usage, now)
    for reset, short in ((True, False), (False, False), (False, True)):
        parts = [*notes, *_numbers(usage, reset, short)]
        line = _compose(name, label, parts, more=False)
        if _width(line) <= width:
            return line
    numbers = _numbers(usage, reset=False, short=True)
    for keep in range(len(numbers) - 1, 0, -1):
        line = _compose(name, label, [*notes, *numbers[:keep]], more=True)
        if _width(line) <= width:
            return line
    if not numbers:
        return _cut(_compose(name, label, notes, more=False), width)
    more = len(numbers) > 1
    return _squeeze(name, label, usage, notes, numbers[0], more, width)


def table(
    accounts: Iterable[Account],
    usages: dict[str, Usage],
    now: float,
    width: int,
) -> str:
    """One line per account, no wider than width."""
    rows = [(_clean(a.name), _clean(a.label.value), a.name) for a in accounts]
    names = max((_width(row[0]) for row in rows), default=0)
    names = min(names, width // 4)
    labels = max((_width(row[1]) for row in rows), default=0)
    lines = []
    for name, label, key in rows:
        usage = usages.get(key, Usage(error="not checked"))
        name, label = _pad(_cut(name, names), names), _pad(label, labels)
        lines.append(_line(name, label, usage, now, width))
    return "\n".join(lines)
