import io
import os
import select
import sys
import threading
import time

import pytest

from cerberus.confirm import confirm


class Terminal(io.StringIO):
    def isatty(self):
        return True


class Interrupted(Terminal):
    def readline(self, *args):
        raise KeyboardInterrupt


class Undecodable(Terminal):
    def readline(self, *args):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")


def ask(answers, **kwargs):
    stdout = Terminal()
    result = confirm(
        ["work to personal"], stdin=Terminal(answers), stdout=stdout, **kwargs
    )
    return result, stdout.getvalue()


@pytest.mark.parametrize("answer", ["\n", "n\n", "x\n", "", "v\n"])
def test_anything_but_yes_is_no(answer):
    assert ask(answer)[0] is False


@pytest.mark.parametrize("answer", ["y\n", "Y\n", "yes\n", " YES \n"])
def test_yes(answer):
    assert ask(answer)[0] is True


def test_prints_lines_and_prompt_without_view():
    output = ask("n\n")[1]
    assert "work to personal\n" in output
    assert "[y]es  [N]o" in output
    assert "[v]iew" not in output


def test_view_shows_text_and_asks_again():
    result, output = ask("v\ny\n", view="the brief text")
    assert result is True
    assert "the brief text" in output
    assert output.count("[v]iew  [y]es  [N]o") == 2


def test_empty_view_is_still_offered():
    assert "[v]iew" in ask("n\n", view="")[1]


@pytest.mark.parametrize(
    "stdin,stdout",
    [(io.StringIO("y\n"), Terminal()), (Terminal("y\n"), io.StringIO())],
)
def test_refused_without_a_terminal(stdin, stdout):
    assert confirm(["cross"], stdin=stdin, stdout=stdout) is False
    assert "needs a terminal" in stdout.getvalue()


def test_refused_when_stdin_is_missing(monkeypatch):
    stdout = Terminal()
    monkeypatch.setattr(sys, "stdin", None)
    assert confirm(["cross"], stdout=stdout) is False
    assert "needs a terminal" in stdout.getvalue()


@pytest.mark.parametrize("stdin", [Interrupted(), Undecodable()])
def test_unreadable_answer_is_no(stdin):
    assert confirm(["cross"], stdin=stdin, stdout=Terminal()) is False


def shown(text):
    """What confirm writes for text given both as a line and as the view."""
    stdout = Terminal()
    confirm([text], view=text, stdin=Terminal("v\nn\n"), stdout=stdout)
    return stdout.getvalue()


@pytest.mark.parametrize(
    "hostile,escape",
    [
        ("\u202e", r"\u202e"),
        ("\u2066", r"\u2066"),
        ("\u200b", r"\u200b"),
        ("\u2028", r"\u2028"),
        ("\u2029", r"\u2029"),
        ("\U000e0041", r"\U000e0041"),
        ("\x1b", r"\x1b"),
        ("\r", r"\x0d"),
        ("\x7f", r"\x7f"),
        ("\x9b", r"\x9b"),
        ("\xad", r"\xad"),
        ("\udcff", r"\udcff"),
    ],
)
def test_disguising_characters_are_escaped(hostile, escape):
    output = shown(f"a{hostile}b")
    assert output.count(f"a{escape}b") == 2
    assert hostile not in output


@pytest.mark.parametrize(
    "text",
    ["a\tb\nc", "\U0001f469\u200d\U0001f4bb", "café e\u0301 Żółć", "仕事と個人"],
)
def test_ordinary_text_is_unchanged(text):
    assert shown(text).count(text) == 2


class Latin1(io.TextIOWrapper):
    def __init__(self):
        super().__init__(io.BytesIO(), encoding="latin-1", newline="\n")

    def isatty(self):
        return True


def test_characters_stdout_cannot_encode_are_escaped():
    stdout = Latin1()
    text = "café → 仕 \U0001f4bb"
    assert confirm([text], view=text, stdin=Terminal("v\ny\n"), stdout=stdout)
    stdout.flush()
    output = stdout.buffer.getvalue().decode("latin-1")
    assert output.count(r"café \u2192 \u4ed5 \U0001f4bb") == 2


class Bare:
    """A terminal stand-in that has no fileno at all."""

    def isatty(self):
        return True

    def readline(self):
        return "y\n"


def test_stream_without_fileno_still_works():
    assert confirm(["cross"], stdin=Bare(), stdout=Terminal()) is True


TIMEOUT = 5


class Pty:
    """A pseudo-terminal: master is the user's side, stdin and stdout confirm's."""

    def __init__(self):
        self.master, slave = os.openpty()
        self.stdin = open(slave, encoding="utf-8")  # noqa: SIM115, closed in close()
        self.stdout = open(os.dup(slave), "w", encoding="utf-8")  # noqa: SIM115
        self.results = []
        self.seen = b""
        self.thread = threading.Thread(target=self._confirm, daemon=True)

    def _confirm(self):
        self.results.append(confirm(["cross"], stdin=self.stdin, stdout=self.stdout))

    def type_ahead(self, text):
        os.write(self.master, text.encode())
        assert select.select([self.stdin], [], [], TIMEOUT)[0], "input lost"

    def wait_for(self, text):
        deadline = time.monotonic() + TIMEOUT
        while text not in self.seen:
            left = max(0, deadline - time.monotonic())
            assert select.select([self.master], [], [], left)[0], "no prompt"
            self.seen += os.read(self.master, 1024)

    def close(self):
        # Closing the user's side first releases a reader that is still waiting.
        os.close(self.master)
        if self.thread.ident is not None:
            self.thread.join(TIMEOUT)
        if not self.thread.is_alive():
            self.stdin.close()
            try:
                self.stdout.close()
            except OSError:
                pass


@pytest.fixture
def pty():
    terminal = Pty()
    yield terminal
    terminal.close()


@pytest.mark.parametrize(
    "before,after,expected",
    [("y\n", "\n", False), ("n\n", "y\n", True), ("", "y\n", True)],
)
def test_only_input_typed_after_the_prompt_counts(pty, before, after, expected):
    if before:
        pty.type_ahead(before)
    pty.thread.start()
    pty.wait_for(b"[N]o ")
    os.write(pty.master, after.encode())
    pty.thread.join(TIMEOUT)
    assert pty.results == [expected]


class TypesDuringView(Terminal):
    """Types yes while the view is being shown, before the next prompt."""

    def __init__(self, pty):
        super().__init__()
        self.pty = pty
        self.prompts = 0

    def write(self, text):
        if text == "the brief":
            self.pty.type_ahead("y\n")
        written = super().write(text)
        if "[N]o" in text:
            self.prompts += 1
            answer = {1: "v\n", 2: "\n"}[self.prompts]
            os.write(self.pty.master, answer.encode())
        return written


def test_typed_ahead_input_is_discarded_before_every_prompt(pty):
    stdout = TypesDuringView(pty)

    def run():
        pty.results.append(
            confirm(["cross"], view="the brief", stdin=pty.stdin, stdout=stdout)
        )

    pty.thread = threading.Thread(target=run, daemon=True)
    pty.thread.start()
    pty.thread.join(TIMEOUT)
    assert pty.results == [False]


def test_streams_are_looked_up_at_call_time(monkeypatch):
    stdout = Terminal()
    monkeypatch.setattr(sys, "stdin", Terminal("y\n"))
    monkeypatch.setattr(sys, "stdout", stdout)
    assert confirm(["cross"]) is True
    assert "cross" in stdout.getvalue()


@pytest.mark.parametrize(
    "answer, expected",
    [("\n", True), ("y\n", True), ("x\n", True), ("n\n", False), ("no\n", False)],
)
def test_a_question_whose_safe_answer_is_yes(answer, expected):
    result, output = ask(answer, default=True)
    assert result is expected
    assert "[Y]es  [n]o" in output


def test_without_a_terminal_the_safe_answer_is_given():
    out = io.StringIO()
    assert confirm(["Leave?"], default=True, stdin=io.StringIO("n\n"), stdout=out)


def test_ctrl_c_can_be_told_from_no():
    with pytest.raises(KeyboardInterrupt):
        confirm(["Go?"], cancel=True, stdin=Interrupted(), stdout=Terminal())
