"""Keys from a terminal, and lines drawn in place on it.

Everything the terminal was changed for is put back when it closes, whatever
ends it.
"""

import errno
import os
import re
import selectors
import signal
import termios
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager

_ESCAPE = b"\x1b"
_KEYS = {b"\r": "enter", b"\n": "enter", b"\x03": "ctrl-c"}
_SEQUENCES = {
    b"\x1b[A": "up",
    b"\x1bOA": "up",
    b"\x1b[B": "down",
    b"\x1bOB": "down",
    b"\x1b[C": "right",
    b"\x1bOC": "right",
    b"\x1b[D": "left",
    b"\x1bOD": "left",
}
# Commands to a terminal (CSI, SS3), text for one (OSC and such) or Alt and a key.
_WHOLE = re.compile(
    rb"\x1b{1,2}(?:\[[0-?]*[ -/]*[@-~]|O[0-9;]*[@-~]"
    rb"|[\]P^_X][^\x03\x07\x1b]*(?:\x07|\x1b\\)|[^\x03\x1b\[O\]P^_X])",
    re.DOTALL,
)
_BEGUN = re.compile(rb"\x1b{1,2}(?:\[[0-?]*[ -/]*|O[0-9;]*|[\]P^_X][^\x03\x07\x1b]*)?")
_COMMAND = re.compile(rb"\x1b{1,2}[\[O]")
# How long the rest of an arrow key may take before Escape is a key of its own.
_ESCAPE_WAIT = 0.1
_READ_SIZE = 1024
_FALLBACK_SIZE = (80, 24)
_ENDING = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
_GONE = (errno.EIO, errno.ENOTTY, errno.EBADF, errno.ENXIO)

_ERASE = "\r\x1b[J"
_HIDE_CURSOR, _SHOW_CURSOR = "\x1b[?25l", "\x1b[?25h"
_NO_WRAP, _WRAP = "\x1b[?7l", "\x1b[?7h"


class TerminalGone(Exception):
    """The terminal can no longer be read or written."""


class Keys:
    """Turns input into key names, whatever pieces it arrives in.

    A printable character is its own name. Unknown escape sequences are
    dropped whole, as the letters in them are not keys that were pressed.
    """

    def __init__(self) -> None:
        self._pending = b""

    @property
    def waiting(self) -> bool:
        """Whether to call expire if nothing follows soon.

        Not for a command: its end can come late, and must not pass for a key.
        """
        return bool(self._pending) and not _COMMAND.match(self._pending)

    def feed(self, data: bytes) -> list[str]:
        data, self._pending = self._pending + data, b""
        keys = []
        while data:
            if not data.startswith(_ESCAPE):
                char, data = data[:1], data[1:]
                keys.append(_KEYS.get(char) or char.decode("ascii", "replace"))
            elif found := _WHOLE.match(data):
                if key := _SEQUENCES.get(found[0]):
                    keys.append(key)
                data = data[found.end() :]
            else:
                end = _BEGUN.match(data).end()
                # An Escape can be the start of what ends a text, but is never
                # part of a command.
                ends_text = data[end:] == _ESCAPE and not _COMMAND.match(data)
                if end == len(data) or ends_text:
                    self._pending = data
                    break
                data = data[end:]  # broken off by something else
        return keys

    def expire(self) -> list[str]:
        """Nothing followed in time, so a bare Escape was the key."""
        pending, self._pending = self._pending, b""
        return ["escape"] if pending in (_ESCAPE, _ESCAPE * 2) else []


class _Waker:
    """Ends a wait for keys, for another thread or a signal."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reader, self.writer = os.pipe()
        self._open = True
        for end in (self.reader, self.writer):
            os.set_blocking(end, False)

    def wake(self) -> None:
        with self._lock:
            if self._open:
                try:
                    os.write(self.writer, b"x")
                except BlockingIOError:
                    pass  # full, so it wakes anyway

    def clear(self) -> None:
        try:
            while os.read(self.reader, _READ_SIZE):
                pass
        except BlockingIOError:
            pass  # empty

    def close(self) -> None:
        with self._lock:
            self._open = False
            os.close(self.reader)
            os.close(self.writer)


@contextmanager
def _handling(handlers: dict[int, Callable], waker: _Waker) -> Iterator[None]:
    """Only the main thread may set handlers. An ignored signal stays ignored.

    Python itself wakes the wait. A handler could not: it does not run if the
    signal arrives just before the wait begins, until something ends the wait.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {}
    woken = signal.set_wakeup_fd(waker.writer, warn_on_full_buffer=False)
    try:
        for signum, handler in handlers.items():
            before = signal.getsignal(signum)
            if before not in (signal.SIG_IGN, None):
                previous[signum] = before
                signal.signal(signum, handler)
        yield
    finally:
        for signum, before in previous.items():
            signal.signal(signum, before)
        signal.set_wakeup_fd(woken)


def _key_by_key(modes: list) -> list:
    """Without echo, line editing, or keys that signal, suspend or freeze."""
    changed = [*modes[:6], list(modes[6])]
    changed[0] &= ~termios.IXON
    changed[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG | termios.IEXTEN)
    changed[6][termios.VMIN], changed[6][termios.VTIME] = 1, 0
    return changed


def _get_modes(terminal: int) -> list:
    """Read terminal modes, retrying EINTR. Raises TerminalGone, or termios.error."""
    while True:
        try:
            return termios.tcgetattr(terminal)
        except termios.error as error:
            if error.args[0] in _GONE:
                raise TerminalGone from None
            if error.args[0] != errno.EINTR:
                raise


def _set_modes(terminal: int, modes: list) -> None:
    """Drops input that was not read. Raises TerminalGone, or termios.error."""
    while True:
        try:
            termios.tcsetattr(terminal, termios.TCSAFLUSH, modes)
            return
        except termios.error as error:
            if error.args[0] in _GONE:
                raise TerminalGone from None
            if error.args[0] != errno.EINTR:
                raise


class Terminal:
    """Use everything but the constructor and wake inside opened()."""

    def __init__(self, stdin: int, stdout: int, encoding: str = "utf-8"):
        self._stdin, self._stdout = stdin, stdout
        self._encoding = encoding or "utf-8"
        self._keys = Keys()
        self._drawn: tuple | None = None
        self._waker: _Waker | None = None
        self._ended_by: int | None = None
        self._saved_modes: list | None = None
        self._escape_at: float | None = None

    @property
    def ended(self) -> bool:
        """Whether a signal asked for the end. It has its effect on closing."""
        return self._ended_by is not None

    @contextmanager
    def opened(self) -> Iterator[None]:
        self._ended_by = None
        self._drawn = None
        self._escape_at = None
        self._keys = Keys()
        self._waker = _Waker()
        handlers: dict[int, Callable] = {signal.SIGWINCH: self._resized}
        if hasattr(signal, "SIGTSTP"):
            handlers[signal.SIGTSTP] = self._suspend
        if hasattr(signal, "SIGCONT"):
            handlers[signal.SIGCONT] = self._resume
        handlers |= dict.fromkeys(_ENDING, self._end)
        try:
            with _handling(handlers, self._waker), self._changed_modes():
                yield
        finally:
            self._waker.close()
            if self._ended_by is not None:
                signal.raise_signal(self._ended_by)

    @contextmanager
    def _changed_modes(self) -> Iterator[None]:
        """Input typed before the list could be seen, or left over, is dropped."""
        modes = _get_modes(self._stdin)
        self._saved_modes = modes
        try:
            _set_modes(self._stdin, _key_by_key(modes))
            self._write(_HIDE_CURSOR)
            yield
        finally:
            self._saved_modes = None
            try:
                self._write(_ERASE + _WRAP + _SHOW_CURSOR, ignore_ended=True)
            except TerminalGone:
                pass  # nothing left to clean
            try:
                _set_modes(self._stdin, modes)
            except TerminalGone:
                pass  # gone too

    def _resized(self, _signum: int, _frame: object) -> None:
        """Only there so that the signal ends the wait for keys."""

    def _suspend(self, _signum: int, _frame: object) -> None:
        """Restore the terminal before suspending on external SIGTSTP."""
        if self._saved_modes is not None:
            try:
                self._write(_ERASE + _WRAP + _SHOW_CURSOR, ignore_ended=True)
            except TerminalGone:
                pass
            try:
                _set_modes(self._stdin, self._saved_modes)
            except (TerminalGone, termios.error):
                pass
        signal.signal(signal.SIGTSTP, signal.SIG_DFL)
        signal.raise_signal(signal.SIGTSTP)

    def _resume(self, _signum: int, _frame: object) -> None:
        """Re-enter raw mode and force a full redraw after SIGCONT."""
        if hasattr(signal, "SIGTSTP"):
            signal.signal(signal.SIGTSTP, self._suspend)
        if self._saved_modes is not None:
            try:
                _set_modes(self._stdin, _key_by_key(self._saved_modes))
                self._write(_HIDE_CURSOR, ignore_ended=True)
            except (TerminalGone, termios.error):
                pass
        self._drawn = None
        self.wake()

    def _end(self, signum: int, _frame: object) -> None:
        self._ended_by = signum

    def wake(self) -> None:
        """Make keys return at once. Safe from any thread, also after closing."""
        if self._waker is not None:
            self._waker.wake()

    def discard_input(self) -> None:
        """Drop unread terminal input (e.g., before showing a confirmation)."""
        try:
            termios.tcflush(self._stdin, termios.TCIFLUSH)
        except (OSError, termios.error):
            pass

    def size(self) -> tuple[int, int]:
        """Columns and lines."""
        try:
            columns, lines = os.get_terminal_size(self._stdout)
        except OSError:
            raise TerminalGone from None
        return columns or _FALLBACK_SIZE[0], lines or _FALLBACK_SIZE[1]

    def keys(self, longest: float) -> list[str]:
        """Wait for keys, for at most longest seconds. Raises TerminalGone.

        Empty after a wake, a resize or the whole wait.
        """
        waiting = self._keys.waiting
        if waiting:
            now = time.monotonic()
            if self._escape_at is None:
                self._escape_at = now + _ESCAPE_WAIT
            left = self._escape_at - now
            if left <= 0:
                self._escape_at = None
                return self._keys.expire()
            timeout = min(left, longest)
        else:
            self._escape_at = None
            timeout = longest
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self._stdin, selectors.EVENT_READ, "stdin")
                selector.register(self._waker.reader, selectors.EVENT_READ, "waker")
                events = selector.select(timeout)
        except (OSError, ValueError):
            raise TerminalGone from None
        if not events:
            if waiting:
                self._escape_at = None
                return self._keys.expire()
            return []
        ready = {key.data for key, _ in events}
        if "waker" in ready:
            self._waker.clear()
        if "stdin" not in ready:
            if (
                waiting
                and self._escape_at is not None
                and time.monotonic() >= self._escape_at
            ):
                self._escape_at = None
                return self._keys.expire()
            return []
        try:
            data = os.read(self._stdin, _READ_SIZE)
        except BlockingIOError:
            return []
        except OSError:
            data = b""
        if not data:
            raise TerminalGone
        self._escape_at = None
        return self._keys.feed(data)

    def draw(self, lines: Sequence[str]) -> None:
        """Replace what was drawn. There must be no more lines than fit.

        The cursor is left at the start of the first line. It stays there when
        a resize wraps the lines below, so nothing has to be counted to erase
        them.
        """
        drawing = (self.size(), tuple(lines))
        if drawing == self._drawn:
            return
        back = f"\x1b[{len(lines) - 1}A" if len(lines) > 1 else ""
        self._write(_ERASE + _NO_WRAP + "\r\n".join(lines) + _WRAP + back + "\r")
        self._drawn = drawing

    def _write(self, text: str, *, ignore_ended: bool = False) -> None:
        data = text.encode(self._encoding, "replace")
        while data:
            if self._ended_by is not None and not ignore_ended:
                raise TerminalGone
            try:
                data = data[os.write(self._stdout, data) :]
            except BlockingIOError:  # another program left it that way
                if ignore_ended:
                    return
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(self._stdout, selectors.EVENT_WRITE)
                        selector.select(0.1)
                except (OSError, ValueError):
                    raise TerminalGone from None
            except OSError:
                raise TerminalGone from None
