"""A small terminal: what a person would see, and a program running in it."""

import codecs
import fcntl
import os
import re
import select
import struct
import subprocess
import sys
import termios
import time
import unicodedata

DEADLINE = 15
ERASE = b"\x1b[J"
_SEQUENCE = re.compile(r"\x1b\[(\??)([\d;]*)([A-Za-z])")


def char_width(char):
    if unicodedata.category(char) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


class Screen:
    """Knows only what the picker may use: anything else is an error."""

    def __init__(self, columns=80, lines=24):
        self.columns, self.lines = columns, lines
        self.scrollback, self.rows = [], [[] for _ in range(lines)]
        self.row = self.column = self.wraps = 0
        self.modes = {"7": True, "25": True}
        self._text = codecs.getincrementaldecoder("utf-8")()
        self._waiting = ""

    def feed(self, data):
        text, self._waiting = self._waiting + self._text.decode(data), ""
        while text:
            if text[0] != "\x1b":
                self._put(text[0])
                text = text[1:]
            elif found := _SEQUENCE.match(text):
                self._control(*found.groups())
                text = text[found.end() :]
            else:
                assert re.fullmatch(r"\x1b(\[\??[\d;]*)?", text), repr(text[:20])
                self._waiting, text = text, ""

    def _control(self, private, numbers, kind):
        if private:
            assert numbers in self.modes and kind in "hl", (numbers, kind)
            self.modes[numbers] = kind == "h"
        elif kind == "A":
            self.row = max(0, self.row - int(numbers or 1))
        elif kind == "J":
            assert numbers in ("", "0")
            self.rows[self.row] = self.rows[self.row][: self.column]
            for row in range(self.row + 1, self.lines):
                self.rows[row] = []
        else:
            assert kind == "m", kind

    def _down(self):
        if self.row < self.lines - 1:
            self.row += 1
            return
        self.scrollback.append(self.rows.pop(0))
        self.rows.append([])

    def _put(self, char):
        if char == "\r":
            self.column = 0
            return
        if char == "\n":
            self._down()
            return
        assert char >= " ", repr(char)
        width = char_width(char)
        if self.column + width > self.columns:
            self.wraps += 1
            if self.modes["7"]:
                self._down()
                self.column = 0
            else:
                self.column = self.columns - width
        row = self.rows[self.row]
        row.extend(" " * (self.column - len(row)))
        row[self.column : self.column + width] = [char, ""][:width]
        self.column += width

    def resize(self, columns, lines):
        """Wraps lines that became too long, as most terminals do."""
        rows, cursor = [], 0
        for index, row in enumerate(self.rows):
            if index == self.row:
                cursor = len(rows)
            cells = "".join(row).rstrip()
            rows += [
                list(cells[i : i + columns])
                for i in range(0, max(1, len(cells)), columns)
            ]
        above = max(0, cursor - lines + 1)
        self.scrollback += rows[:above]
        self.rows = (rows[above:] + [[] for _ in range(lines)])[:lines]
        self.row = cursor - above
        self.columns, self.lines = columns, lines

    @property
    def shown(self):
        return ["".join(row).rstrip() for row in self.rows]

    @property
    def text(self):
        return "\n".join(self.shown).rstrip()

    @property
    def everything(self):
        above = ["".join(row).rstrip() for row in self.scrollback]
        return "\n".join([*above, *self.shown]).rstrip()


CHILD = """
import os, resource, signal, sys
os.login_tty(int(sys.argv[1]))
# Both are ignored in what a shell runs in the background, tests included.
signal.signal(signal.SIGINT, signal.default_int_handler)
signal.signal(signal.SIGQUIT, signal.SIG_DFL)
resource.setrlimit(resource.RLIMIT_CORE, (1, 1))  # the least: no core is made
from cerberus import cli, picker, picker_command, terminal
{setup}
print("$ cerberus", flush=True)
sys.exit(cli.main({argv!r}))
"""


class Running:
    """`cerberus`, without arguments unless given, in a terminal of its own."""

    def __init__(self, folder, setup="", columns=80, lines=24, argv=(), **env):
        self.screen, self.output = Screen(columns, lines), b""
        self.master, self.slave = os.openpty()
        self._set_size(columns, lines)
        self.modes = termios.tcgetattr(self.slave)
        env = {**os.environ, "TERM": "xterm", "LC_ALL": "C.UTF-8", **env}
        code = CHILD.format(setup=setup, argv=list(argv))
        self.process = subprocess.Popen(
            [sys.executable, "-c", code, str(self.slave)],
            cwd=folder,
            env=env,
            pass_fds=(self.slave,),
            start_new_session=True,
        )

    def _set_size(self, columns, lines):
        size = struct.pack("HHHH", lines, columns, 0, 0)
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, size)

    def resize(self, columns, lines):
        """Between two drawings: one made for the old size can come out wrong."""
        self._drawn(0)
        before = self.output.count(ERASE)
        self.screen.resize(columns, lines)
        self._set_size(columns, lines)
        self._drawn(before + 1)

    def _drawn(self, times):
        """Read until that many drawings are complete."""
        self.until(
            lambda _: self.output.count(ERASE) >= times and self.output.endswith(b"A\r")
        )

    def type(self, text):
        os.write(self.master, text.encode())

    def _read(self, wait):
        if not select.select([self.master], [], [], wait)[0]:
            return False
        data = os.read(self.master, 1 << 16)
        self.output += data
        self.screen.feed(data)
        return True

    def until(self, condition):
        """Read until condition, a text or a function of the screen, holds."""
        if isinstance(condition, str):
            text = condition
            condition = lambda screen: text in screen.text
        deadline = time.monotonic() + DEADLINE
        while not condition(self.screen):
            assert time.monotonic() < deadline, self.screen.text
            self._read(0.05)
        return self.screen.text

    def selected(self, name):
        """With or without a tool's mark before the name."""
        row = re.compile(rf"▸ (?:(?:✻ |>_|✦ ) )?{re.escape(name)}")
        return self.until(lambda screen: row.search(screen.text))

    def ends(self):
        """The exit code, after everything it printed was read."""
        deadline = time.monotonic() + DEADLINE
        while self.process.poll() is None:
            assert time.monotonic() < deadline, self.screen.text
            self._read(0.05)
        while self._read(0):
            pass
        return self.process.returncode

    def assert_restored(self):
        assert termios.tcgetattr(self.slave) == self.modes
        assert self.screen.modes == {"7": True, "25": True}

    def close(self):
        try:
            self.process.terminate()  # so that it ends what it started
            self.process.wait(DEADLINE)
        finally:
            self.process.kill()
        os.close(self.master)
        os.close(self.slave)
