import io
import re
from pathlib import Path

import pytest

from cerberus import banner, cli

ART = Path(banner.__file__).with_name("banner.ansi")
BRANDING = Path(__file__).parent.parent / "branding" / "cerberus-stacked.ansi"
BIG = (120, 60)


class Screen(io.StringIO):
    def __init__(self, terminal=True, encoding="utf-8"):
        super().__init__()
        self._terminal, self._encoding = terminal, encoding

    def isatty(self):
        return self._terminal

    @property
    def encoding(self):
        return self._encoding


@pytest.fixture(autouse=True)
def true_colour(monkeypatch):
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)


def test_the_packaged_logo_is_the_one_in_branding():
    assert ART.read_bytes() == BRANDING.read_bytes()


def test_the_logo_holds_colours_and_text_only():
    """Nothing in it may move the cursor, clear the screen or ring."""
    text = ART.read_text(encoding="utf-8")
    plain = re.sub(r"\x1b\[[0-9;]*m", "", text)
    assert not [c for c in plain if c != "\n" and (ord(c) < 32 or ord(c) == 127)]
    assert text.endswith("\x1b[0m\n")
    assert banner.size_of(text) == (44, 25)


def test_it_is_shown_whole_with_an_empty_line_after():
    out = Screen()
    assert banner.show(out, BIG) is True
    assert out.getvalue() == ART.read_text(encoding="utf-8") + "\n"


@pytest.mark.parametrize("size", [(44, 33), (200, 33), (44, 200)])
def test_it_is_shown_where_it_just_fits(size):
    assert banner.show(Screen(), size) is True


@pytest.mark.parametrize("size", [(43, 60), (120, 32), (0, 0)])
def test_it_is_left_out_where_it_does_not_fit(size):
    out = Screen()
    assert banner.show(out, size) is False
    assert out.getvalue() == ""


@pytest.mark.parametrize(
    "name, value",
    [("NO_COLOR", "1"), ("TERM", "dumb"), ("COLORTERM", ""), ("COLORTERM", "256")],
)
def test_it_is_left_out_without_full_colour(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    out = Screen()
    assert banner.show(out, BIG) is False
    assert out.getvalue() == ""


@pytest.mark.parametrize(
    "out", [Screen(terminal=False), Screen(encoding="ascii"), Screen(encoding=None)]
)
def test_it_is_left_out_where_it_cannot_be_seen_or_written(out):
    assert banner.show(out, BIG) is False
    assert out.getvalue() == ""


def test_it_is_left_out_if_the_file_is_gone(monkeypatch, tmp_path):
    monkeypatch.setattr(banner, "_FILE", tmp_path / "none")
    assert banner.show(Screen(), BIG) is False


def test_it_is_left_out_if_the_size_is_not_known():
    assert banner.show(Screen()) is False  # no terminal behind it


def test_the_logo_comes_before_the_picker(monkeypatch, store):
    done = []
    monkeypatch.setattr(cli.banner, "show", lambda out: done.append("logo"))
    monkeypatch.setattr(cli, "choose", lambda store, cwd: done.append("picker"))
    assert cli._open_picker(store) == 0
    assert done == ["logo", "picker"]


def test_a_command_shows_no_logo(monkeypatch, capsys, home):
    monkeypatch.setattr(cli.banner, "show", lambda out: pytest.fail("shown"))
    assert cli.main(["completion", "accounts"]) == 0
