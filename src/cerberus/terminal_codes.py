"""Taking terminal codes out of a text, also those that are within each other.

INVISIBLE says what those are. Taking one out can join what is around it to
another, and what is hidden in pieces that way is not found by any pattern.
"""

import re
import string

from cerberus.secret_patterns import INVISIBLE

_MARKS = re.compile(r"([\\\x1b\x07])")  # where a code can start, or a title end
_NO_WIDTH = re.compile(r"[\u00ad\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
# The start of a code as JSON or a shell writes it, up to its bracket.
_MOST_BACKSLASHES = 3  # as JSON within JSON writes it
_WRITTEN = re.compile(rf"\\{{1,{_MOST_BACKSLASHES}}}(?:(?i:u001b|x1b)|033|e)(?=[\[()])")
_LONGEST_START = 9  # characters, with the bracket
_LETTERS = frozenset(string.digits + string.ascii_uppercase)  # after ( or )


def without_codes(text: str) -> str:
    """The text without anything that INVISIBLE matches, also once that is out.

    In a time that grows with the length only, however deep they are nested.
    """
    return without_codes_up_to(text, len(text))[0]


def without_codes_up_to(text: str, end: int) -> tuple[str, int]:
    """Like without_codes, and where a place in the text, the end, is by then."""
    if not INVISIBLE.search(text):
        return text, end
    before, behind = (_NO_WIDTH.sub("", part) for part in (text[:end], text[end:]))
    # What an escape character stood between can be a code without it, but by then
    # none is left.
    for _ in range(2):
        before, behind = _scanned(before, behind)
    return before + behind, len(before)


class _After:
    """The characters that follow the one that is read, the nearest last."""

    def __init__(self) -> None:
        self.chars: list[str] = []
        self.least = 0  # how many of them were there all the time since it was set
        self.spare = 0  # how many backslashes before them belong to a code taken out
        self.title_ends: list[int] = []  # where the title of a window can end
        # For each character, where the row of its kind that starts there ends, so
        # that no row is read twice.
        self._numbers: list[int] = []  # 0 to ?
        self._fillers: list[int] = []  # space to /

    def add(self, text: str) -> None:
        """What stands before them."""
        for char in reversed(text):
            at = len(self.chars)
            self.chars.append(char)
            for ends, first, last in (
                (self._numbers, "0", "?"),
                (self._fillers, " ", "/"),
            ):
                is_in_row = first <= char <= last
                ends.append((ends[-1] if at else -1) if is_in_row else at)

    def take_out(self, start: int) -> bool:
        """Whether a code follows, of which the first characters are its start. It
        is deleted then."""
        end = self._end(len(self.chars) - 1 - start)
        if end is None:
            return False
        self.cut(end)
        return True

    def cut(self, end: int) -> None:
        """Delete the nearest, down to and with the one there."""
        for each in (self.chars, self._numbers, self._fillers):
            del each[end:]
        self.least = min(self.least, end)
        while self.title_ends and self.title_ends[-1] >= end:
            self.title_ends.pop()

    def _end(self, at: int) -> int | None:
        """Where the last character of the code is that has its bracket there."""
        bracket = self.chars[at] if at >= 0 else ""
        if bracket == "]":
            return self.title_ends[-1] if self.title_ends else None
        at -= 1
        if at < 0:
            return None
        if bracket in ("(", ")"):
            return at if self.chars[at] in _LETTERS else None
        if bracket != "[":
            return None
        at = self._numbers[at]
        at = self._fillers[at] if at >= 0 else at
        return at if at >= 0 and "@" <= self.chars[at] <= "~" else None


def _scanned(before: str, behind: str) -> tuple[str, str]:
    """Both parts of a text, without codes. One across them is out of both.

    Read from the end, so that what follows a character has no code any more: only
    one that starts with that character can be there.
    """
    after = _After()
    _read(behind, after)
    after.least = len(after.chars)
    _read(before, after)
    kept, least = after.chars, after.least
    return "".join(reversed(kept[least:])), "".join(reversed(kept[:least]))


def _read(text: str, after: _After) -> None:
    for part in reversed(_MARKS.split(text)):
        if part == "\x1b":  # which is left out in any case
            if after.chars and after.chars[-1] == "\\":
                after.title_ends.append(len(after.chars) - 1)
            else:
                after.take_out(0)
            continue
        if not part:
            continue
        after.add(part)
        if part == "\\":
            near = "".join(after.chars[: -_LONGEST_START - 1 : -1])
            start = _WRITTEN.match(near)
            if start and after.take_out(start.end()):
                after.spare = _MOST_BACKSLASHES - 1
                continue
            if after.spare:
                after.cut(len(after.chars) - 1)
                after.spare -= 1
                continue
        elif part == "\x07":
            after.title_ends.append(len(after.chars) - 1)
        after.spare = 0
