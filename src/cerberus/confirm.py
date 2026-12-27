"""Yes-or-no questions that default to no and need a terminal."""

import os
import sys
import termios
import unicodedata
from collections.abc import Sequence
from typing import TextIO

# Newline, tab and the zero width joiner that emoji are built with.
_KEPT = "\n\t\u200d"
# Control, format (including bidirectional), surrogate, line and paragraph breaks.
_ESCAPED = ("Cc", "Cf", "Cs", "Zl", "Zp")


def _escape(char: str) -> str:
    code = ord(char)
    if code <= 0xFF:
        return f"\\x{code:02x}"
    if code <= 0xFFFF:
        return f"\\u{code:04x}"
    return f"\\U{code:08x}"


def _printable(text: str) -> str:
    """Show as an escape what could drive the terminal or disguise the text."""
    return "".join(
        _escape(c) if c not in _KEPT and unicodedata.category(c) in _ESCAPED else c
        for c in text
    )


def _say(text: str, stdout: TextIO, end: str = "\n") -> None:
    """Write text safely, escaping what the stream cannot encode."""
    encoding = getattr(stdout, "encoding", None) or "utf-8"
    safe = _printable(text).encode(encoding, "backslashreplace").decode(encoding)
    print(safe, end=end, file=stdout, flush=True)


def _discard_typed_ahead(stdin: TextIO) -> None:
    """Drop input typed before the question could be seen.

    Raises OSError or termios.error if a terminal does not let it, as an
    answer could then be one that was typed to something else.
    """
    try:
        fd = stdin.fileno()
    except (AttributeError, ValueError):
        return  # not a real terminal, so nothing is waiting in one
    if os.isatty(fd):
        termios.tcflush(fd, termios.TCIFLUSH)


def _is_terminal(stream: TextIO | None) -> bool:
    return stream is not None and stream.isatty()


def can_ask() -> bool:
    """Whether there is a terminal to ask questions at."""
    return _is_terminal(sys.stdin) and _is_terminal(sys.stdout)


def _ask(view: str | None, default: bool, stdin: TextIO, stdout: TextIO) -> bool:
    prompt = "[Y]es  [n]o " if default else "[y]es  [N]o "
    if view is not None:
        prompt = f"[v]iew  {prompt}"
    while True:
        _discard_typed_ahead(stdin)
        _say(prompt, stdout, end="")
        raw = stdin.readline()
        if raw == "":
            _say("", stdout)
            return default
        answer = raw.strip().lower()
        if answer != "v" or view is None:
            return answer not in ("n", "no") if default else answer in ("y", "yes")
        _say(view, stdout)


def confirm(
    lines: Sequence[str],
    *,
    view: str | None = None,
    default: bool = False,
    cancel: bool = False,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> bool:
    """Show lines and return True only if the user answers yes at a terminal.

    default is the safe answer, given for anything unclear. Only a question
    whose yes changes nothing may set it. With cancel, Ctrl-C is raised as
    KeyboardInterrupt instead of counting as the safe answer.

    Newlines in lines and view are kept, so callers must collapse them in
    titles, paths and names before building lines. Otherwise such a value can
    pass itself off as further lines of the question.
    """
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    for line in lines:
        _say(line, stdout)
    if not (_is_terminal(stdin) and _is_terminal(stdout)):
        _say("Refused: this question needs a terminal.", stdout)
        return default
    try:
        return _ask(view, default, stdin, stdout)
    except KeyboardInterrupt:
        _say("", stdout)
        if cancel:
            raise
        return default
    except (UnicodeDecodeError, OSError, termios.error):
        _say("", stdout)
        return default
