"""Replacing secrets and email addresses that are recognised in text.

secret_patterns says which those are. Others are missed.
"""

import re
from collections.abc import Callable
from typing import NamedTuple

from cerberus.secret_patterns import (
    ADDRESS,
    HIDDEN,
    INVISIBLE,
    KEY_RULES,
    RULES,
    SURROGATE,
)

__all__ = ["ADDRESS", "HIDDEN", "Shortened", "cut", "read_length", "redact", "shorten"]

_LEAST_READ = 4000
# The end of what is read of a longer text. A secret there can lack its end, by
# which it would be recognised, so nothing of this is kept.
_UNSURE = 2000
_LONG_RUN = 200
_MOST_PASSES = 5  # what is replaced can make a value of what is beside it
_COULD_BE_SECRET = re.compile(r"[A-Za-z0-9_\-+/=.:@%]")
_SPACE = re.compile(r"\s+")


class _Progress(NamedTuple):
    """A text as replacements are made in it, up to a point that moves along."""

    text: str
    end: int
    count: int = 0  # replacements that start before the end

    def replace(
        self, pattern: re.Pattern, replacement: Callable[[re.Match], str]
    ) -> "_Progress":
        """With each match replaced. One across the end moves it behind."""
        parts, done, end, count = [], 0, self.end, 0
        for match in pattern.finditer(self.text):
            new = replacement(match)
            parts += self.text[done : match.start()], new
            done = match.end()
            if match.start() < self.end:
                count += 1
                end += len(new) - (min(done, self.end) - match.start())
        if not parts:
            return self
        text = "".join(parts) + self.text[done:]
        return _Progress(text, end, self.count + count)

    def tidy(self, pattern: re.Pattern, new: str) -> "_Progress":
        """With each match replaced, which hides nothing."""
        return self.replace(pattern, lambda match: new)._replace(count=self.count)


def _redacted(text: str, end: int, one_line: bool = False, gap: str = "") -> _Progress:
    found = _Progress(text, end).tidy(INVISIBLE, gap).tidy(SURROGATE, "\ufffd")
    if one_line:
        found = _with_rules(found, KEY_RULES)  # they need their lines
        found = found.tidy(_SPACE, " ")
    for _ in range(_MOST_PASSES):
        before = found.count
        found = _with_rules(found, RULES)
        if found.count == before:
            break
    return found


def _with_rules(found: _Progress, rules: tuple) -> _Progress:
    lower = found.text.lower()  # looking for a hint is far faster than a pattern
    for hints, pattern, replacement in rules:
        if any(hint in lower for hint in hints):
            found = found.replace(pattern, replacement)
    return found


def redact(text: str, *, gap: str = "") -> tuple[str, int]:
    """The text with secrets and addresses replaced, and how many were replaced.

    Also with the gap for terminal codes and characters that do not show.
    """
    found = _redacted(text, len(text), gap=gap)
    return found.text, found.count


def _whole_words(text: str, end: int) -> str:
    """The text up to end, without part of what could be a secret or an address.

    A long run of such characters is replaced, if HIDDEN fits.
    """
    for marker in (HIDDEN, ADDRESS):
        start = text.find(marker, max(0, end - len(marker) + 1), end + len(marker) - 1)
        if start != -1 and start < end:
            return text[:start]
    if not _COULD_BE_SECRET.match(text, end):
        return text[:end]
    start = end
    while start and _COULD_BE_SECRET.match(text, start - 1):
        start -= 1
    is_long = start == 0 or end - start >= _LONG_RUN
    fits = start + len(HIDDEN) <= end
    return text[:start] + HIDDEN if is_long and fits else text[:start]


def cut(text: str, limit: int) -> tuple[str, bool]:
    """At most limit characters, ending in "…" if cut (True then).

    Never leaves part of a word that could be the start of a secret or an address.
    """
    if len(text) <= limit:
        return text, False
    return _whole_words(text, limit - 1).rstrip() + "…", True


class Shortened(NamedTuple):
    text: str
    hidden: int  # how many secrets and addresses were replaced
    was_cut: bool


def read_length(limit: int) -> int:
    """How much of a text shorten reads to make at most limit characters of it."""
    return max(4 * limit, _LEAST_READ)


def shorten(
    text: str, limit: int, *, one_line: bool = False, path: bool = False
) -> Shortened:
    """The text redacted and only then cut to limit characters.

    Of a longer text than read_length only that much is read, so one character
    more shows that it is longer. A path is cut at a folder.
    """
    most = read_length(limit)
    is_longer = len(text) > most
    text = text[:most]
    end = most - _UNSURE if is_longer else len(text)
    text, end, hidden = _redacted(text, end, one_line)
    if not is_longer and len(text) <= limit:
        return Shortened(text, hidden, False)
    end = min(end, limit - 1)
    folder = text.rfind("/", 0, end) + 1 if path else 0
    kept = text[:folder] if folder else _whole_words(text, end).rstrip()
    return Shortened(kept + "…", hidden, True)
