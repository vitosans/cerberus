"""What is shown while the migration works."""

import signal
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Self

from cerberus.migrate_texts import count_text
from cerberus.output import say

_REDRAW_SECONDS = 0.1
_CLEAR_LINE = "\r\x1b[K"


class Progress:
    """Counts files on one line, and prints each change once it is made.

    Ctrl-C stops before the next file. Where nothing is counted, such as among
    the renames, it waits.
    """

    def __init__(self) -> None:
        self.changes: list[str] = []
        self._stage, self._files, self._drawn = "", 0, 0.0
        self._stop = False

    def __enter__(self) -> Self:
        self._before = signal.signal(signal.SIGINT, self._interrupt)
        return self

    def __exit__(self, *error: object) -> None:
        signal.signal(signal.SIGINT, self._before)
        self._clear()

    @contextmanager
    def paused(self) -> Iterator[None]:
        """For a question, where Ctrl-C has to work at once."""
        self._clear()
        signal.signal(signal.SIGINT, self._before)
        try:
            yield
        finally:
            signal.signal(signal.SIGINT, self._interrupt)

    def _interrupt(self, *signal_and_frame: object) -> None:
        self._stop = True

    def _clear(self) -> None:
        if self._drawn:
            print(_CLEAR_LINE, end="", flush=True)

    def tick(self, stage: str) -> None:
        if self._stop:
            raise KeyboardInterrupt
        self._files = self._files + 1 if stage == self._stage else 1
        self._stage = stage
        now = time.monotonic()
        if sys.stdout.isatty() and now - self._drawn >= _REDRAW_SECONDS:
            self._drawn = now
            text = f"{stage}: {count_text(self._files, 'file')}"
            print(f"{_CLEAR_LINE}{text}", end="", flush=True)

    def report(self, change: str) -> None:
        self._clear()
        self.changes.append(change)
        say(f"{change}.")
