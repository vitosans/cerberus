"""Yes-or-no questions that default to no and need a terminal."""

import sys
import unicodedata
from collections.abc import Sequence
from typing import TextIO

_KEPT = "\n\t"


def _printable(text: str) -> str:
    """Replace what could drive the terminal or cannot be written to it."""
    return "".join(
        "?" if c not in _KEPT and unicodedata.category(c) in ("Cc", "Cs") else c
        for c in text
    )


def _is_terminal(stream: TextIO | None) -> bool:
    return stream is not None and stream.isatty()


def _ask(view: str | None, stdin: TextIO, stdout: TextIO) -> bool:
    prompt = "[y]es  [N]o "
    if view is not None:
        prompt = f"[v]iew  {prompt}"
    while True:
        print(prompt, end="", file=stdout, flush=True)
        answer = stdin.readline().strip().lower()
        if answer != "v" or view is None:
            return answer == "y"
        print(_printable(view), file=stdout)


def confirm(
    lines: Sequence[str],
    *,
    view: str | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> bool:
    """Show lines and return True only if the user answers yes at a terminal."""
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    for line in lines:
        print(_printable(line), file=stdout)
    if not (_is_terminal(stdin) and _is_terminal(stdout)):
        print("Refused: this question needs a terminal.", file=stdout)
        return False
    try:
        return _ask(view, stdin, stdout)
    except (KeyboardInterrupt, UnicodeDecodeError):
        print(file=stdout)
        return False
