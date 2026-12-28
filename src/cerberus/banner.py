"""The logo shown above the picker."""

import os
import re
from pathlib import Path
from typing import TextIO

from cerberus.marks import Color, look_for

_FILE = Path(__file__).with_name("banner.ansi")
_COLOUR = re.compile(r"\x1b\[[0-9;]*m")
# Lines left under it for the picker, so that the logo is not pushed off.
_ROOM_BELOW = 8


def size_of(text: str) -> tuple[int, int]:
    """Columns and lines. Every character of the logo is one column wide."""
    lines = _COLOUR.sub("", text).splitlines()
    return max((len(line) for line in lines), default=0), len(lines)


def _size_of_terminal(out: TextIO) -> tuple[int, int] | None:
    try:
        return tuple(os.get_terminal_size(out.fileno()))
    except (OSError, ValueError, AttributeError):
        return None


def show(out: TextIO, size: tuple[int, int] | None = None) -> bool:
    """Print the logo if it can be seen as drawn: on a terminal with full
    colour that it fits in. True if it was printed."""
    if look_for(out).color is not Color.TRUE:
        return False
    size = size or _size_of_terminal(out)
    try:
        text = _FILE.read_text(encoding="utf-8")
        text.encode(out.encoding or "ascii")
    except (OSError, LookupError, UnicodeError):
        return False
    width, height = size_of(text)
    if size is None or size[0] < width or size[1] < height + _ROOM_BELOW:
        return False
    out.write(text + "\n")
    out.flush()
    return True
