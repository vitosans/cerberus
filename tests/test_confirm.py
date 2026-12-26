import io
import sys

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


@pytest.mark.parametrize("answer", ["y\n", "Y\n"])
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


def test_control_characters_are_replaced():
    hostile = "a\x1b[2Jb\rc\x07d\x7fe\x9bf\udcff\tg\nh"
    stdout = Terminal()
    confirm([hostile], view=hostile, stdin=Terminal("v\nn\n"), stdout=stdout)
    output = stdout.getvalue()
    assert output.count("a?[2Jb?c?d?e?f?\tg\nh") == 2
    assert "\x1b" not in output


def test_streams_are_looked_up_at_call_time(monkeypatch):
    stdout = Terminal()
    monkeypatch.setattr(sys, "stdin", Terminal("y\n"))
    monkeypatch.setattr(sys, "stdout", stdout)
    assert confirm(["cross"]) is True
    assert "cross" in stdout.getvalue()
