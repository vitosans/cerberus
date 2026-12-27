"""Replacing secrets and email addresses that are recognised in text.

secret_patterns says which those are. Others are missed.
"""

import re
from array import array
from collections.abc import Callable
from typing import NamedTuple

from cerberus.secret_patterns import (
    ADDRESS,
    HIDDEN,
    KEY_RULES,
    RULES,
    SURROGATE,
)
from cerberus.terminal_codes import without_codes, without_codes_up_to

__all__ = [
    "ADDRESS",
    "HIDDEN",
    "Shortened",
    "cut",
    "hidden_parts",
    "read_length",
    "redact",
    "shorten",
]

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


def _redacted(text: str, end: int, one_line: bool = False) -> _Progress:
    found = _Progress(*without_codes_up_to(text, end)).tidy(SURROGATE, "\ufffd")
    if one_line:
        found = _with_rules(found, KEY_RULES)  # they need their lines
        found = found.tidy(_SPACE, " ")
        # A space can be a part of a code, where a line break is none.
        found = _Progress(*without_codes_up_to(found.text, found.end), found.count)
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


def redact(text: str) -> tuple[str, int]:
    """The text with secrets and addresses replaced, and how many were replaced.

    Also without terminal codes, however they are nested, and characters that do
    not show.
    """
    found = _redacted(text, len(text))
    return found.text, found.count


class Hidden(NamedTuple):
    """A part of a text that redact would replace, and with what."""

    start: int
    end: int
    mark: str


def hidden_parts(text: str) -> list[Hidden]:
    """All that redact would hide in a text without terminal codes, in order, for a
    text of which some lines have to stay whatever is around them."""
    places = None  # where each character left was in the text, or -1 in a mark
    left = text
    for _ in range(_MOST_PASSES):
        before = left
        for hints, pattern, replacement in RULES:
            lower = left.lower()
            if not any(hint in lower for hint in hints):
                continue
            matches = list(pattern.finditer(left))
            if not matches:
                continue
            if places is None:
                places = array("q", range(len(text)))
            texts, kept, done = [], array("q"), 0
            for match in matches:
                new = replacement(match)
                mark = ADDRESS if new.endswith(ADDRESS) else HIDDEN
                start = match.start() + len(new) - len(mark)  # after what is kept
                texts += left[done:start], mark
                kept += places[done:start] + array("q", [-1]) * len(mark)
                done = match.end()
            left = "".join(texts) + left[done:]
            places = kept + places[done:]
        if left == before:
            break
    return _gaps(left, places, len(text)) if places is not None else []


def _gaps(left: str, places: array, length: int) -> list[Hidden]:
    """The parts of a text of that length that the marks stand for."""
    found, end, at = [], 0, 0  # up to where the text and what is left of it are read
    while at < len(places):
        if places[at] != -1:
            end, at = places[at] + 1, at + 1
            continue
        begin = at
        while at < len(places) and places[at] == -1:
            at += 1
        start, end = end, places[at] if at < len(places) else length
        found.append(
            Hidden(start, end, ADDRESS if left[begin:at] == ADDRESS else HIDDEN)
        )
    return found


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
    more shows that it is longer. Terminal codes do not count: they are taken out
    first, as a cut within them would leave a part of what they split. A path is
    cut at a folder.
    """
    text = without_codes(text)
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
