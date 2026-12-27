"""The mark and colour of each tool, and how any colour is written."""

import os
from collections.abc import Sequence
from dataclasses import dataclass
from enum import IntEnum
from functools import cache
from typing import TextIO

from cerberus.models import Tool
from cerberus.usage_table import pad, text_width

PLAIN = "\x1b[0m"
_RGB = tuple[int, int, int]
_TOOLS: dict[Tool, tuple[str, _RGB]] = {
    Tool.CLAUDE: ("✻", (0xD9, 0x77, 0x57)),
    Tool.CODEX: (">_", (0xCB, 0xD5, 0xE1)),
    Tool.AGY: ("✦", (0x7C, 0xC4, 0xFF)),
}
_LIMITS: tuple[tuple[int, _RGB], ...] = (  # from this percent used
    (95, (0xE0, 0x6C, 0x75)),
    (80, (0xF5, 0x9E, 0x42)),
    (50, (0xE5, 0xB9, 0x6C)),
)
_UNDER_ALL_LIMITS = (0x70, 0xBD, 0x91)
MARK_COLUMN = max(text_width(mark) for mark, _ in _TOOLS.values()) + 1

# The 256 colours after the first 16, which each terminal sets as it likes.
_LEVELS = (0, 95, 135, 175, 215, 255)
_INDEXED: tuple[_RGB, ...] = (
    *((r, g, b) for r in _LEVELS for g in _LEVELS for b in _LEVELS),
    *((8 + 10 * step,) * 3 for step in range(24)),
)


class Color(IntEnum):
    """Which colours can be written. NONE is false."""

    NONE = 0
    INDEXED = 1
    TRUE = 2


@dataclass(frozen=True)
class Look:
    """What a view may use beside its text."""

    color: Color = Color.NONE
    marks: bool = False


NO_LOOK = Look()


def _can_encode(encoding: str | None) -> bool:
    try:
        "".join(mark for mark, _ in _TOOLS.values()).encode(encoding or "ascii")
    except (LookupError, UnicodeEncodeError):
        return False
    return True


def _color_of_terminal() -> Color:
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return Color.NONE
    if os.environ.get("COLORTERM") in ("truecolor", "24bit"):
        return Color.TRUE
    return Color.INDEXED


def look_for(out: TextIO | None) -> Look:
    """Neither marks nor colour where no person sees them, or nothing is shown."""
    if out is None or not out.isatty():
        return NO_LOOK
    return Look(_color_of_terminal(), _can_encode(out.encoding))


def paint(text: str, style: str, color: Color) -> str:
    return f"{style}{text}{PLAIN}" if color and text else text


@cache
def _style(rgb: _RGB, color: Color) -> str:
    if color is Color.NONE:
        return ""
    if color is Color.TRUE:
        return "\x1b[38;2;{};{};{}m".format(*rgb)

    def distance(index: int) -> int:
        pairs = zip(_INDEXED[index], rgb, strict=True)
        return sum((one - other) ** 2 for one, other in pairs)

    return f"\x1b[38;5;{16 + min(range(len(_INDEXED)), key=distance)}m"


def limit_style(used: float, color: Color) -> str:
    """The colour of a limit of which this many percent are used."""
    found = (rgb for start, rgb in _LIMITS if used >= start)
    return _style(next(found, _UNDER_ALL_LIMITS), color)


def tool_mark(tool: Tool, color: Color = Color.NONE) -> str:
    mark, rgb = _TOOLS[tool]
    return paint(mark, _style(rgb, color), color)


def mark_cell(tool: Tool, color: Color = Color.NONE) -> str:
    """The mark in a column of its own, MARK_COLUMN wide."""
    plain = tool_mark(tool)
    return tool_mark(tool, color) + pad(plain, MARK_COLUMN)[len(plain) :]


def marks_fit(plain: Sequence[str], marked: Sequence[str], width: int) -> bool:
    """Whether no line becomes wider than width only because of its mark."""
    pairs = zip(plain, marked, strict=True)
    return not any(text_width(a) <= width < text_width(b) for a, b in pairs)
