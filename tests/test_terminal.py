"""Input decoding. What needs a real terminal is in test_picker.py."""

import pytest

from cerberus.terminal import Keys


def keys(*pieces):
    decoder = Keys()
    return [key for piece in pieces for key in decoder.feed(piece)]


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"\x1b[A", ["up"]),
        (b"\x1bOA", ["up"]),
        (b"\x1b[B", ["down"]),
        (b"\x1bOB", ["down"]),
        (b"\r", ["enter"]),
        (b"\n", ["enter"]),
        (b"\x03", ["ctrl-c"]),
        (b"kjcpdq", list("kjcpdq")),
        (b"j\x1b[Bk\x1b[A\r", ["j", "down", "k", "up", "enter"]),
    ],
)
def test_known_keys(data, expected):
    assert keys(data) == expected
    assert keys(*(bytes([byte]) for byte in data)) == expected


@pytest.mark.parametrize(
    "data",
    [
        b"\x1b[1;5A",
        b"\x1b[?1;2c",  # an answer to a question another program asked
        b"\x1b[200~",
        b"\x1b[<0;10;5M",
        b"\x1bq",  # Alt-q
        b"\x1b\r",
        b"\x1b\x1b[A",
        b"\x1b]11;rgb:1c1c/dddd/cccc\x07",
        b"\x1b]11;rgb:1c1c/dddd/cccc\x1b\\",
    ],
)
def test_unknown_escape_sequences_are_dropped_whole(data):
    assert keys(data + b"j") == ["j"]


@pytest.mark.parametrize("data", [b"\x1a", b"\x00", b"\x7f", "é漢".encode(), b"\xff"])
def test_bytes_that_are_no_key_do_nothing(data):
    assert not set(keys(data)) & set("kjcpdq") - {"enter", "escape", "ctrl-c"}


def test_lone_escape_is_a_key_only_after_a_wait():
    decoder = Keys()
    assert decoder.feed(b"\x1b") == [] and decoder.waiting
    assert decoder.expire() == ["escape"] and not decoder.waiting


def test_escape_that_is_continued_in_time_is_an_arrow():
    decoder = Keys()
    assert decoder.feed(b"\x1b") == []
    assert decoder.feed(b"[B") == ["down"] and not decoder.waiting


def test_a_sequence_begun_is_kept_however_long_it_takes():
    decoder = Keys()
    assert decoder.feed(b"\x1b[?1;2") == [] and not decoder.waiting
    assert decoder.feed(b"c") == []
    assert decoder.feed(b"c") == ["c"]


def test_an_unfinished_text_sequence_expires_without_a_key():
    decoder = Keys()
    assert decoder.feed(b"\x1b]cd") == [] and decoder.waiting
    assert decoder.expire() == []
    assert decoder.feed(b"j") == ["j"]


@pytest.mark.parametrize("begun", [b"\x1b", b"\x1b[", b"\x1b[1;", b"\x1bO", b"\x1b]1"])
def test_ctrl_c_is_seen_inside_any_sequence(begun):
    assert keys(begun, b"\x03") == ["ctrl-c"]
    assert keys(begun + b"\x03") == ["ctrl-c"]
