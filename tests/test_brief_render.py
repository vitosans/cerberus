"""What Cerberus makes of the text of a section: only content is taken from it."""

import random
import re
import time

import pytest

from cerberus.brief_render import (
    headings,
    read_sections,
    render_body,
    render_section,
)

NAMES = ("Goal", "Done")


def body(text):
    return render_body(text.split("\n"))


# Reading


def test_only_an_exact_heading_starts_a_section():
    text = "before\n## Done  \na\n## Goal\n\nb"
    assert read_sections(text, NAMES) == [("Done", ["a"]), ("Goal", ["", "b"])]


@pytest.mark.parametrize(
    "line",
    [
        *(" ## Goal", "##  Goal", "##Goal", "## goal", "# Goal", "### Goal"),
        *("## Goal ##", "## Goal\t", "## Goal\xa0", "##\xa0Goal", "## Goаl"),
        *("## Goal: x", "- ## Goal", "> ## Goal", "## Repository state", "##", ""),
    ],
)
def test_any_other_heading_is_a_line_like_the_rest(line):
    assert read_sections(f"{line}\n## Done\n{line}", NAMES) == [("Done", [line])]


# Text and items


@pytest.mark.parametrize(
    ("text", "written"),
    [
        ("plain, with # and - and `code` in it", None),
        ("  a\t\tb  ", "a  b"),
        ("\u2003\xa0a\u3000b", "a b"),
        ("a < b, <b>x</b>", "a &lt; b, &lt;b>x&lt;/b>"),
        ("<!-- x -->", "&lt;!-- x -->"),
        *((f"{char}x", f"\\{char}x") for char in "#>~=|\\"),
        *((line, f"\\{line}") for line in ("---", "===", "-", "+", "*", "**", "_ _ _")),
        *((line, None) for line in ("-x", "+1 and more", "*a* b", "_a_ b", "__init__")),
        ("**Bold** text", None),
        ("`code` and ``more``", None),
        ("```ls -la``` lists", "\\```ls -la``` lists"),
        ("  2. step", "2\\. step"),
        ("2)\tstep", "2\\) step"),
        *(("1.", "1\\."), ("1. - # x", "1\\. - # x")),
        *((line, None) for line in ("1.5 MB", "12)x", "2026 was")),
        ("2026. That", "2026\\. That"),
        ("  ## Goal", "\\## Goal"),
        ("10 files", None),
        # What would make a table of the line before.
        *(
            (line, f"\\{line}")
            for line in (":-- | --:", "|---|", "-|-", ":-", "--- | -")
        ),
        (":-) a", None),
        ("a\nb", None),
        ("\n\na\n \n\xa0\n\u2028\nb\n\n", "a\n\nb"),
    ],
)
def test_text(text, written):
    assert body(text) == (text if written is None else written)


@pytest.mark.parametrize(
    ("line", "written"),
    [
        *((f"{mark} one", "- one") for mark in ("-", "*", "+")),
        ("    -   one", "- one"),
        ("\t-\tone", "- one"),
        ("-\u2003one", "- one"),
        ("- # one", "- \\# one"),
        ("- - one", "- \\- one"),
        ("- 1. one", "- 1\\. one"),
        ("- **one** two", "- **one** two"),
        ("- :-- | --", "- \\:-- | --"),
        ("- ```ls``` one", "- \\```ls``` one"),
        ("- > <h2>", "- \\> &lt;h2>"),
    ],
)
def test_an_item(line, written):
    assert body(line) == written


# Code


@pytest.mark.parametrize("edge", ["```", "~~~", "`````", "  ```", "\t~~~~", "\xa0```"])
def test_code_is_kept_as_it_is_between_fences_of_backticks(edge):
    code = "# a\n\n\n  <b>\t\xa0- x  \n---\n`y`"
    assert body(f"{edge} sh \n{code}\n{edge}\nafter") == f"```sh\n{code}\n```\nafter"


@pytest.mark.parametrize("length", [3, 4, 10])
def test_a_fence_is_longer_than_any_backticks_in_it(length):
    code = f"echo {'`' * length} ``"
    fence = "`" * (length + 1)
    assert body(f"~~~\n{code}\n~~~") == f"{fence}\n{code}\n{fence}"


def test_code_that_does_not_end_ends_with_its_section():
    assert body("a\n```\nx\n- y") == "a\n```\nx\n- y\n```"


@pytest.mark.parametrize(
    ("words", "written"),
    [
        *((words, words) for words in ("a b", "é", "x" * 21, "{.sh}", "@a", "sh x=1")),
        ("<b>", "&lt;b>"),
        ("# x", "\\# x"),
        ("- x", "\\- x"),
        ("1. x", "1\\. x"),
        ("===", "\\==="),
        ("## Goal", "\\## Goal"),
    ],
)
@pytest.mark.parametrize("fence", ["```", "~~~~", "- ```", "2. ~~~"])
def test_words_before_code_that_name_no_language_are_kept(words, written, fence):
    end = fence.split(" ")[-1]
    assert body(f"a\n{fence} {words}\nx\n{end}") == f"a\n{written}\n```\nx\n```"
    assert body(f"{fence}{words}\n \n{end}\nb") == f"{written}\n\nb"
    assert body(f"{fence}{words}") == written


def test_backticks_after_a_fence_of_tildes_are_text():
    assert body("~~~ ```\nx\n~~~") == "\\```\n```\nx\n```"
    assert body("~~~ a `b`\nx\n~~~") == "a `b`\n```\nx\n```"


@pytest.mark.parametrize("marker", ["-", "*", "2.", "- 1)"])
def test_code_that_starts_in_an_item_ends_at_its_fence(marker):
    written = "a\n```sh\n  ls\n```\nafter"
    assert body(f"a\n{marker} ```sh\n  ls\n  ```\nafter") == written


@pytest.mark.parametrize(
    ("words", "written"),
    [
        ("That was it.", "That was it."),
        ("# x", "\\# x"),
        ("- x", "\\- x"),
        ("<b>", "&lt;b>"),
    ],
)
def test_words_after_the_end_of_code_are_kept(words, written):
    assert body(f"```\nx\n``` {words}\ny") == f"```\nx\n```\n{written}\ny"


def test_a_line_with_code_between_backticks_ends_no_code():
    text = "~~~\n```ls```\n~~~"
    assert body(text) == "````\n```ls```\n````"


@pytest.mark.parametrize(
    ("fence", "inside"),
    [
        *(("```", "~~~"), ("```", "~~~~~"), ("~~~", "```"), ("~~~", "`````")),
        *(("````", "```"), ("````", "``` words"), ("~~~~", "~~~"), ("`````", "````")),
    ],
)
@pytest.mark.parametrize("item", ["", "- "])
def test_a_shorter_or_other_fence_does_not_end_code(fence, inside, item):
    code = f"x\n{inside}\n# y\n{inside}"
    longest = max(3, *(len(run) + 1 for run in re.findall("`+", inside)), 0)
    own = "`" * longest
    written = f"{own}sh\n{code}\n{own}\nafter"
    assert body(f"{item}{fence}sh\n{code}\n{fence}\nafter") == written
    assert body(f"{item}{fence}sh\n{code}\n{fence}{fence[0]}\nafter") == written


def test_code_without_a_line_is_left_out():
    assert body("a\n```sh\n \n```\nb") == "a\n\nb"
    assert body("```") == ""


# The check


def test_the_headings_are_those_outside_of_code():
    text = "# A\nx\n````sh\n# b\n```\n````\n## C\n # d\n#e"
    assert headings(text) == ["# A", "## C", "#e"]


@pytest.mark.parametrize("text", ["```\n# a", "````\n```", "~~~\nx", "``` a b\nx\n```"])
def test_a_fence_that_is_not_as_cerberus_writes_it(text):
    assert headings(text) is None


# Anything

PIECES = [
    *("#", "## ", "### ", "`", "```", "````", "~", "~~~", "<", ">", "-", "- ", "---"),
    *(
        "=",
        "===",
        ":",
        "_",
        "sh",
        " ",
        "    ",
        "\t",
        "\xa0",
        "\u2003",
        "\u3000",
        "\u3164",
        "\u2028",
    ),
    *("\n", "\n", "\n", "\n\n", "\\", "*", "1. ", "|", "x", "[a]: ", "<!--", "<pre>"),
    *("\n## Goal\n", "\n## Done\n", "Repository state", "\n## Repository state\n"),
]
SAFE_LINE = re.compile(
    r"(?:- )?(?!\s|[#>~=|]|```|[-+*](?: |$)|\d+[.)](?: |$)|[-=*_ ]+$|[-:| ]+$)[^<]+|",
    re.ASCII,
)


def assert_only_own_structure(text, names):
    """By a reading of its own: outside of code each line is a heading of these
    names, or text that cannot start or underline anything."""
    left, fence = list(names), ""
    for line in text.split("\n"):
        if fence:
            fence = "" if line.strip() == fence else fence
        elif found := re.fullmatch(r"(`{3,})[\w+-]*", line, re.ASCII):
            fence = found[1]
        elif left and line == f"## {left[0]}":
            left.pop(0)
        else:
            assert SAFE_LINE.fullmatch(line), repr(line)
    assert not fence and not left


def test_no_text_makes_structure_of_its_own():
    dice = random.Random(5)
    for _ in range(20_000):
        text = "## Goal\n" + "".join(dice.choices(PIECES, k=dice.randint(1, 25)))
        found = read_sections(text, NAMES)
        whole = "\n".join(render_section(name, render_body(ls)) for name, ls in found)
        assert_only_own_structure(whole, [name for name, _ in found])
        assert headings(whole) == [f"## {name}" for name, _ in found], repr(text)


@pytest.mark.parametrize(
    "part", [*PIECES, "```\n", "1", "- # ", "x\n---\n", "` ", "2) "]
)
@pytest.mark.parametrize("start", ["", "- ", "```\n", "```"])
def test_two_megabytes_take_seconds(part, start):
    began = time.monotonic()
    text = f"## Goal\n{start}{part * (2_000_000 // len(part))}"
    for _, lines in read_sections(text, NAMES):
        headings(render_body(lines))
    assert time.monotonic() - began < 30


def test_no_word_is_dropped():
    dice = random.Random(8)
    edges = ["```", "````", "~~~", "~~~~", "- ```", "\n", "\n", "\n\n", " ", "- ", "# "]
    for _ in range(20_000):
        words = [f"w{n}." for n in range(dice.randint(1, 12))]  # none is a language
        parts = [dice.choice(edges) + word + dice.choice(edges) for word in words]
        found = body("".join(parts))
        assert re.findall(r"w\d+\.", found) == words, repr("".join(parts))
