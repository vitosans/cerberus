"""Printing text that may come from a file, one safe line at a time."""

import re
import sys
import unicodedata

# An address on its own. One inside a path is part of a folder's name.
_BREAK = r"\s<>()\[\]\"',;:"
_EMAIL = re.compile(rf"(?<![^{_BREAK}])[^{_BREAK}/@]+@[\w-]+(?:\.[\w-]+)+(?![\w@/-])")


def without_controls(text: str) -> str:
    """Without control characters, which could redraw the screen."""
    return "".join(
        " " if unicodedata.category(char)[0] == "C" or char in "\u2028\u2029" else char
        for char in text
    )


def clean(text: str) -> str:
    """Without addresses or control characters."""
    return _EMAIL.sub("[hidden]", without_controls(text))


def one_line(text: object) -> str:
    return " ".join(without_controls(str(text)).split())


def age_text(seconds: float) -> str:
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 2 * 86400:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def say(message: str) -> None:
    print(one_line(message))


def warn(message: str) -> None:
    """To stderr at once: the process may be about to be replaced."""
    print(one_line(message), file=sys.stderr, flush=True)
