"""The usage table: one line per account, the tightest limit always on it."""

import math
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from types import MappingProxyType

from cerberus.adapters.query import reset_text
from cerberus.models import Account, Label, Usage, Window
from cerberus.output import age_text, clean

# By account name what to say beside its limits, the longest way first.
Hints = Mapping[str, Sequence[str]]
NO_HINTS: Hints = MappingProxyType({})

_SHOW_AGE_AFTER = 300
_ZONE = re.compile(r"\s*\([^()]*\)\s*$")
_SHORTEST_CUT_REASON = len("unknown: …")
_SHORTEST_NAME = 8
_SHORTEST_LABEL = 4


def _char_width(char: str) -> int:
    if unicodedata.category(char) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def text_width(text: str) -> int:
    return sum(map(_char_width, text))


def cut(text: str, width: int) -> str:
    if text_width(text) <= width:
        return text
    kept, used = [], 1  # for the "…"
    for char in text:
        used += _char_width(char)
        if used > width:
            break
        kept.append(char)
    return "".join(kept) + "…" if width > 0 else ""


def pad(text: str, width: int) -> str:
    return text + " " * (width - text_width(text))


def _clamped_left(window: Window) -> float:
    left = window.percent_left
    if (
        not isinstance(left, int | float)
        or isinstance(left, bool)
        or not math.isfinite(left)
    ):
        return 0.0
    return min(100.0, max(0.0, float(left)))


def percent_used(window: Window) -> float:
    left = _clamped_left(window)
    used = round(100.0 - left, 6)
    if left > 0 and used >= 100:
        return 99.999999
    return used


def used_text(window: Window) -> str:
    """Rounded down, so 100% only if nothing is left, and 0% only if all is."""
    used = percent_used(window)
    return f"{'<1' if 0 < used < 1 else math.floor(used)}% used"


def _short(name: str) -> str:
    if name == "week (all models)":
        return "week"
    if model := re.fullmatch(r"week \((.+)\)", name):
        return model[1]
    name = re.sub(r"\s+models\b", "", name, flags=re.IGNORECASE)
    return re.sub(r"\bweekly$", "week", name.replace(" and ", "/"))


def reset_words(window: Window) -> str:
    """Empty if it does not say."""
    if window.resets_at is not None:
        when = reset_text(window.resets_at)
    else:
        when = window.resets and _ZONE.sub("", window.resets)
    return f"resets {when}" if when else ""


def _numbers(usage: Usage, reset: bool, short: bool) -> list[str]:
    """The limits, tightest first. Only that one says when it resets."""
    numbers = []
    for window in sorted(usage.windows, key=_clamped_left):
        name = _short(window.name) if short else window.name
        text = f"{name} {used_text(window)}"
        if reset and not numbers and (words := reset_words(window)):
            text += f", {words}"
        numbers.append(text)
    if usage.credits is not None:
        amount = "unlimited" if usage.credits == math.inf else f"{usage.credits:.2f}"
        numbers.append(f"{amount} credits")
    return [clean(number) for number in numbers]


def notes_on(usage: Usage, now: float) -> list[str]:
    """What comes before the numbers: why they are old, and how old."""
    notes = [] if usage.error is None else [f"unknown: {usage.error}"]
    if not usage.windows and usage.credits is None:
        return [clean(note) for note in notes] or ["no limits reported"]
    age = now - usage.measured_at
    if not math.isfinite(age):
        age = 0.0
    if age > _SHOW_AGE_AFTER or usage.error is not None:
        notes.append(f"as of {age_text(max(0, age))} ago")
    return [clean(note) for note in notes]


def _compose(
    name: str, label: str, parts: list[str], more: bool, compact: bool = False
) -> str:
    """more says that something after these parts was left out."""
    gap, dot, end = (" ", "·", "…") if compact else ("  ", " · ", " …")
    return f"{name}{gap}{label}{gap}{dot.join(parts)}{end if more else ''}"


def _cut_window(number: str, width: int) -> str:
    """Cuts the end off a window's name, and nothing off its percentage."""
    name, percent, used = number.rsplit(" ", 2)
    return f"{cut(name, max(width, 1))} {percent} {used}"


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
        return text_width(_compose(name, label, parts, more, compact)) - width

    if usage.error is not None and over() > 0:
        room = text_width(parts[0]) - over()
        fits = room >= _SHORTEST_CUT_REASON
        parts[0] = cut(parts[0], room) if fits else "unknown"
    if over() > 0:
        name = cut(name, max(text_width(name) - over(), _SHORTEST_NAME))
    if over() > 0:
        label = label[:_SHORTEST_LABEL]
    compact = over() > 0
    if compact and over(compact) > 0 and usage.windows:
        room = text_width(number.rsplit(" ", 2)[0]) - over(compact)
        parts[-1] = _cut_window(number, room)
    line = _compose(name, label, parts, more, compact)
    # Only far narrower than 60 columns: better no number than a cut one.
    return line if text_width(line) <= width else cut(f"{name}  {label} …", width)


def limits_line(name: str, label: str, usage: Usage, now: float, width: int) -> str:
    """Drops the reset, then shortens names, then omits the roomiest limits."""
    notes = notes_on(usage, now)
    for reset, short in ((True, False), (False, False), (False, True)):
        parts = [*notes, *_numbers(usage, reset, short)]
        line = _compose(name, label, parts, more=False)
        if text_width(line) <= width:
            return line
    numbers = _numbers(usage, reset=False, short=True)
    for keep in range(len(numbers) - 1, 0, -1):
        line = _compose(name, label, [*notes, *numbers[:keep]], more=True)
        if text_width(line) <= width:
            return line
    if not numbers:
        return cut(_compose(name, label, notes, more=False), width)
    more = len(numbers) > 1
    return _squeeze(name, label, usage, notes, numbers[0], more, width)


def with_hint(line: str, hint: Sequence[str], width: int) -> str:
    """The line with the longest hint that there is still room for, if any."""
    for text in hint:
        longer = f"{line}  {text}"
        if text_width(longer) <= width:
            return longer
    return line


def columns(cells: Sequence[tuple[str, str]], width: int) -> list[tuple[str, str]]:
    """Names and labels, each padded to line up, and long names cut."""
    names = max((text_width(name) for name, _ in cells), default=0)
    names = min(names, width // 4)
    labels = max((text_width(label) for _, label in cells), default=0)
    return [(pad(cut(name, names), names), pad(label, labels)) for name, label in cells]


def table(
    accounts: Iterable[Account],
    usages: dict[str, Usage],
    now: float,
    width: int,
    hints: Hints = NO_HINTS,
) -> str:
    """One line per account, no wider than width."""
    accounts = list(accounts)
    cells = [
        (
            clean(a.name),
            "unlabelled" if a.label is Label.UNKNOWN else clean(a.label.value),
        )
        for a in accounts
    ]
    lines = []
    for account, (name, label) in zip(accounts, columns(cells, width), strict=True):
        usage = usages.get(account.name, Usage(error="not checked"))
        line = limits_line(name, label, usage, now, width)
        lines.append(with_hint(line, hints.get(account.name, ()), width))
    return "\n".join(lines)
