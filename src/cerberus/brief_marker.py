"""The line that marks a session as started from a brief, and says its label."""

import re

from cerberus.models import Label

_OPENING, _NAME = "<!--", "cerberus-brief"
_START = f"{_OPENING} {_NAME}"
BRIEF_MARKER = re.compile(
    rf"{_START} id=([^\s>]+) label=({'|'.join(label.value for label in Label)}) -->"
)
# What passes for the start of one, also as unmarked leaves it.
LIKE_A_MARKER = re.compile(rf"<!-+\s*{_NAME}")


def marker(brief_id: str, label: Label) -> str:
    """The first line of a prompt, by which its session is labelled."""
    return f"{_START} id={brief_id} label={label} -->"


def unmarked(text: str) -> str:
    """Without a brief marker, which could change a session's label."""
    return text.replace(_START, _START.replace(_OPENING, _OPENING[:-1]))
