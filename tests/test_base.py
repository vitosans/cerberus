import pytest

from cerberus.adapters.base import BRIEF_MARKER, FirstMessage, marker_label, title_line
from cerberus.models import Label
from cerberus.output import clean

WORK = "<!-- cerberus-brief id=b1 label=work -->"
PERSONAL = "<!-- cerberus-brief id=b2 label=personal -->"
UNKNOWN = "<!-- cerberus-brief id=b3 label=unknown -->"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (PERSONAL, Label.PERSONAL),
        (f"{PERSONAL}\nGo on", Label.PERSONAL),
        (f" \n\t {PERSONAL}  \r\nGo on", Label.PERSONAL),
        (f"{PERSONAL} and more", None),
        (f"See {PERSONAL}", None),
        (f"{PERSONAL}{PERSONAL}", None),
        (f"Look at this:\n{PERSONAL}", None),
        (f"> {PERSONAL}", None),
        (WORK, Label.WORK),
        (f"Quoted: `{WORK}` in a sentence", Label.WORK),
        (f"Line\n\n  {UNKNOWN}", Label.UNKNOWN),
        (f"{PERSONAL}\n> {WORK}", Label.WORK),
        (f"{PERSONAL}\n> {UNKNOWN}", Label.UNKNOWN),
        (f"{UNKNOWN}\n{WORK}", Label.WORK),
        (f"{WORK}\n{UNKNOWN}", Label.WORK),
        (f"{WORK}\n{PERSONAL}", Label.WORK),
        ("<!-- cerberus-brief id=b1 label=other -->", None),
        ("No marker here", None),
        ("", None),
    ],
)
def test_marker_label(text, expected):
    assert marker_label(text) is expected


def test_pattern_captures_id_and_label():
    assert BRIEF_MARKER.search(WORK).groups() == ("b1", "work")


@pytest.mark.parametrize("start", range(40, 81))
def test_an_address_across_the_cut_of_a_title_is_hidden(start):
    before = "w" * (start - 1) + " "
    title = title_line(f"{before}jane.doe@mail.secret.example and more words")
    assert title.startswith(before) and len(title) <= 80
    assert "jane" not in clean(title) and "secret" not in clean(title)


def test_a_title_that_is_not_cut_or_has_no_address_stays():
    short = "ask jane@secret.example"
    assert title_line(short) == short
    assert title_line("a@b " + "x" * 90) == "a@b " + "x" * 76


@pytest.mark.parametrize(
    ("injected", "typed", "expected"),
    [
        ("", PERSONAL, (Label.PERSONAL, "b2")),
        ("", f"{WORK}\nand again {WORK}", (Label.WORK, "b1")),
        (WORK, "Hi", (Label.WORK, "b1")),
        (UNKNOWN, "Hi", (Label.UNKNOWN, "b3")),
        (PERSONAL, "Hi", (None, None)),
        (PERSONAL, WORK, (Label.WORK, "b1")),
        (WORK, PERSONAL, (Label.WORK, None)),
        ("", f"{PERSONAL}\n{UNKNOWN}", (Label.UNKNOWN, None)),
        ("", PERSONAL.replace("b2", "b1") + WORK, (Label.WORK, "b1")),
    ],
)
def test_the_id_goes_with_the_label_unless_there_are_two(injected, typed, expected):
    first = FirstMessage()
    first.take([injected], None)
    first.take([typed], typed)
    first.take([UNKNOWN], UNKNOWN)

    assert (first.marker, first.marker_id) == expected
