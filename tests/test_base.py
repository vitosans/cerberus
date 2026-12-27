import pytest

from cerberus.adapters import adapter_for
from cerberus.adapters.base import BRIEF_MARKER, FirstMessage, title_line
from cerberus.models import Label, Tool
from cerberus.output import clean

WORK = "<!-- cerberus-brief id=b1 label=work -->"
PERSONAL = "<!-- cerberus-brief id=b2 label=personal -->"
UNKNOWN = "<!-- cerberus-brief id=b3 label=unknown -->"


def read(*messages):
    """The markers in messages, each as what it holds and what of it was typed."""
    first = FirstMessage()
    for content, typed in messages:
        first.take([content], typed)
    return [(m.brief_id, m.label, m.is_leading) for m in first.markers]


P, W, U = (
    ("b2", Label.PERSONAL),
    ("b1", Label.WORK),
    ("b3", Label.UNKNOWN),
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (PERSONAL, [(*P, True)]),
        (f" \n\t {PERSONAL}  \r\nGo on", [(*P, True)]),
        (f"{PERSONAL} and more", [(*P, False)]),
        (f"See {PERSONAL}", [(*P, False)]),
        (f"{PERSONAL}{PERSONAL}", [(*P, False)]),
        (f"Look at this:\n{PERSONAL}", [(*P, False)]),
        (f"{PERSONAL}\nQuoted: {PERSONAL}", [(*P, True)]),
        (f"{WORK}\nGo on", [(*W, True)]),
        (f"Quoted: `{WORK}` in a sentence", [(*W, False)]),
        (f"{PERSONAL}\n> {WORK} {UNKNOWN}", [(*P, True), (*W, False), (*U, False)]),
        (
            WORK + WORK.replace("work", "personal"),
            [(*W, False), ("b1", Label.PERSONAL, False)],
        ),
        ("<!-- cerberus-brief id=b1 label=other -->", []),
        ("No marker here", []),
        ("", []),
    ],
)
def test_every_marker_in_the_first_message_is_read(text, expected):
    assert read((text, text)) == expected


def test_markers_count_up_to_the_first_typed_message():
    found = read((PERSONAL, None), (WORK, " "), ("Hi", "Hi"), (UNKNOWN, UNKNOWN))
    assert found == [(*P, False), (*W, False)]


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


@pytest.mark.parametrize("tool", [Tool.CLAUDE, Tool.CODEX])
def test_the_first_prompt_is_one_argument_and_no_option(tool):
    prompt = "<!-- a -->\nb  c"
    for before in ((), ("--model", "x")):
        assert adapter_for(tool).prompt_args(prompt, before) == ("--", prompt)


@pytest.mark.parametrize("tool", [Tool.CLAUDE, Tool.CODEX])
def test_options_are_ended_only_once(tool):
    """A second -- would itself be a prompt."""
    args = adapter_for(tool).prompt_args("hello", ("a", "--", "b"))
    assert args == ("hello",)


def test_the_first_prompt_of_agy_is_the_one_value_of_its_option():
    prompt = "<!-- a -->\n-p --help  c"
    for before in ((), ("--model", "x")):
        assert adapter_for(Tool.AGY).prompt_args(prompt, before) == ("-i", prompt)


def test_agy_takes_no_first_prompt_after_the_options_have_ended():
    with pytest.raises(ValueError, match="--"):
        adapter_for(Tool.AGY).prompt_args("hello", ("--",))


def test_agy_takes_no_first_prompt_that_looks_like_an_option():
    with pytest.raises(ValueError, match="option"):
        adapter_for(Tool.AGY).prompt_args("--help", ())
