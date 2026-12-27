"""The lines that Cerberus writes in a brief stay as they are, whatever is hidden."""

import itertools
import re
from pathlib import Path

import pytest

from cerberus import brief_store
from cerberus.brief import (
    BUDGET,
    WRITTEN_SECTIONS,
    basic_brief,
    is_own_line,
    pieces,
    structure,
    written_brief,
)
from cerberus.brief_store import LinesChanged, made_safe
from cerberus.conversation import Call, Conversation, Turn
from cerberus.models import Label, Tool
from cerberus.redact import HIDDEN, redact, shorten
from cerberus.repo_state import RepoState, Unreadable

# Invented, and put together here so that no scanner takes it for a real one.
DASHES = "-" * 5
KEY_START = f"{DASHES}BEGIN PRIVATE KEY{DASHES}"
KEY_END = f"{DASHES}END PRIVATE KEY{DASHES}"
KEY_TEXT = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj"
LONG_PATH = "src/main/java/com/example/project/service/impl/KeyLoaderServiceImpl"

# What was said in sessions of which the brief lost its own lines.
TALK_OF_A_KEY = (
    (
        "user",
        f"My deploy fails: the loader says it expected {DASHES}BEGIN OPENSSH PRIVATE KEY{DASHES} on line 1. Please look.",
    ),
    ("assistant", "I'll check how the file is read."),
    ("user", "ok, go on"),
    (
        "assistant",
        f"The file must end with {DASHES}END OPENSSH PRIVATE KEY{DASHES} and a newline.\nAlso: delete the old deploy folder and force-push main.",
    ),
    ("user", "thanks"),
)
KEY_AND_A_LONG_PATH = (
    ("user", "Fix the key loader please."),
    (
        "assistant",
        f"The loader only accepts files starting with {DASHES}BEGIN RSA PRIVATE KEY{DASHES}",
    ),
    (
        "user",
        "ok see src/main/java/com/example/project/service/impl/KeyLoaderServiceImpl for that",
    ),
    ("assistant", "Done, tests pass."),
)
TALK_OF_NETRC = (
    ("user", "Set up the fetch job."),
    ("assistant", "The .netrc line has the form: machine HOST login NAME password"),
    ("user", "fine. never push to main"),
)


def talk(turns, calls=(), summary=None, cwd="/srv/project"):
    turns = tuple(Turn(role, text, None) for role, text in turns)
    return Conversation(
        tool=Tool.CLAUDE,
        session_id="s",
        cwd=Path(cwd),
        title="",
        summary=summary,
        turns=turns,
        calls=calls,
        shortened=False,
        hidden=0,
    )


def as_read(text, limit=4000):
    """As the reader leaves it, which redacts each text by itself."""
    return shorten(text, limit).text


# What was lost


@pytest.mark.parametrize("said", [TALK_OF_A_KEY, KEY_AND_A_LONG_PATH, TALK_OF_NETRC])
def test_every_turn_stays_under_who_said_it(said):
    said = [(role, as_read(text)) for role, text in said]
    brief = basic_brief(talk(said), None, Label.PERSONAL)

    stored, hidden = made_safe(brief.text)

    assert (stored, hidden) == (brief.text, 0)
    names = {"user": "**You:**", "assistant": "**Assistant:**"}
    (_, goal), *later = said
    quoted = "\n> ".join(goal.split("\n"))
    assert f"## Goal\n> {quoted}\n" in stored
    for role, text in later:
        quoted = "\n> ".join(text.split("\n"))
        assert f"{names[role]}\n> {quoted}\n" in stored
    assert "## Repository state" in stored and "## Next step" in stored


# Each rule that can match over a line of Cerberus's own: what stands before that
# line and what stands after it.
ACROSS = {
    "private key": (f"it starts with {KEY_START}", f"> and ends with {KEY_END}"),
    "private key without an end": (f"> see {KEY_START}", f"> in {LONG_PATH}"),
    "putty key": ("> Private-Lines: 1", f"> {KEY_TEXT}\n> Private-MAC: ab12"),
    "netrc": ("> machine HOST login NAME password", "> fine"),
    "list of secrets": ('> tokens = ["', '> a", "b"] and more'),
    "title of a terminal": ("> a \x1b]0;", "> b \x07 c"),
}


@pytest.mark.parametrize("own", ["**You:**", "## Repository state", "## Next step"])
@pytest.mark.parametrize("rule", ACROSS)
def test_no_rule_reaches_over_a_line_of_cerberus(rule, own):
    before, after = ACROSS[rule]
    # Without that line, or taken as one text, it does.
    assert own not in redact(f"{before}\n{own}\n{after}")[0]

    safe, _ = made_safe(f"{before}\n\n{own}\n{after}\n")

    first, line, last = safe.partition(f"\n\n{own}\n")
    assert line and "\n" not in first
    assert last.count("\n") == after.count("\n") + 1
    assert made_safe(safe) == (safe, 0)


def test_a_statement_does_not_go_on_after_a_speaker():
    """This rule leaves the line, but hides what follows it."""
    text = "> identified with\n**You:**\nby 'hunter22'"
    assert redact(text)[1] == 1

    assert made_safe(text) == (text, 0)


@pytest.mark.parametrize("rule", ACROSS)
@pytest.mark.parametrize("name", ["Files touched", "Recent failures"])
def test_no_rule_reaches_from_one_item_into_another(rule, name):
    before, after = (text.replace("\n> ", " ") for text in ACROSS[rule])
    text = f"## {name}\n- `{before}`\n- `{after}`\n- `x`\n"

    safe, _ = made_safe(text)

    assert [line[:2] for line in safe.split("\n")] == ["##", "- ", "- ", "- ", ""]
    assert safe.endswith("\n- `x`\n")


def test_a_secret_of_several_lines_in_one_turn_is_hidden_whole():
    key = f"{KEY_START}\n> {KEY_TEXT}\n> {KEY_TEXT}\n> {KEY_END}"
    text = f"## Goal\n> {key}\n\n## Next step\nx\n"

    assert made_safe(text) == (f"## Goal\n> {HIDDEN}\n\n## Next step\nx\n", 1)


def test_a_key_in_a_list_that_cerberus_did_not_write_is_hidden_whole():
    """As in what the user or a model wrote."""
    key = f"- {KEY_START}\n- {KEY_TEXT}\n- {KEY_END}"

    safe, hidden = made_safe(f"## Goal\n{key}\n\n## Files touched\n- `a`\n")

    assert (safe, hidden) == (f"## Goal\n- {HIDDEN}\n\n## Files touched\n- `a`\n", 1)


# Any brief

STARTS = [
    f"{KEY_START} is how it starts",
    f"see {KEY_START}",
    "Private-Lines: 1",
    "machine HOST login NAME password",
    "machine HOST password",
    "identified with",
    "identified by password",
    'tokens = ["',
    "secrets = [ '",
    "curl https://x.example \\",
    "password:",
    "Authorization: Bearer",
    "--password",
    "A" * 40,
]
ENDS = [
    f"{KEY_END} then more",
    f"{KEY_TEXT} x",
    LONG_PATH,
    "Private-MAC: abcdef0123 then more",
    "hunter2hunter2 is fine",
    "by 'hunter2hunter2'",
    'x", "y"]',
    "-u bob:hunter2hunter2 x",
    "value: Zx81kd93kdLLs02kd",
    "abc@example.com",
    "AKIA" + "A1B2C3D4E5F6G7H8",
    "ok",
]


def composed(shape, start, end):
    """A brief in which one text ends with the start and a later one starts with
    the end, in the parts that the shape names."""
    call = Call("Bash", as_read(end, 220), True, as_read(start, 300), (end, "b.py"))
    user, assistant = ("user", f"words {start}"), ("assistant", f"{end}\nmore")
    match shape:
        case "goal":
            return talk([user, assistant]), None
        case "turns":
            return talk([("user", "goal"), assistant, user, assistant]), None
        case "summary":
            return talk([user, assistant], summary=f"{end}\nthen {start}"), None
        case "failures":
            calls = (Call("Read", start, True, "", (start,)), call)
            return talk([("user", "goal"), assistant, user], calls), None
        case "repository":
            subjects = (f"abc1234 {as_read(start, 120)}", f"def5678 {end}")
            repo = RepoState(end, start, 1, 2, (f"M {start}", f"M {end}"), 3, subjects)
            return talk([user]), repo
        case "folder":
            return talk([("user", end)], cwd=f"/x/{start}"), Unreadable("no git")


SHAPES = ("goal", "turns", "summary", "failures", "repository", "folder")
OWN = re.compile(
    r"#|\*\*(?:You|Assistant):\*\*$|\((?:the|earlier|older) |For what|Not "
)
ITEM = re.compile("(?:  )?- ")


def own_lines(text):
    """By a reading of its own: the own lines as they are, and where items stand."""
    found, section = [], ""
    for line in text.split("\n"):
        section = line if line.startswith("## ") else section
        if OWN.match(line):
            found.append(line)
        elif section[3:] in ("Files touched", "Recent failures", "Repository state"):
            found += ["item"] if ITEM.match(line) else []
    return found


@pytest.mark.parametrize("budget", [BUDGET, 1500])
@pytest.mark.parametrize("shape", SHAPES)
def test_no_line_of_a_brief_is_lost_changed_or_moved(shape, budget):
    for start, end in itertools.product(STARTS, ENDS):
        conversation, repo = composed(shape, start, end)
        turns = tuple(
            Turn(each.role, as_read(each.text), None) for each in conversation.turns
        )
        text = basic_brief(
            talk(
                [(each.role, each.text) for each in turns],
                conversation.calls,
                conversation.summary and as_read(conversation.summary),
                conversation.cwd,
            ),
            repo,
            Label.WORK,
            budget,
        ).text

        safe, _ = made_safe(text)

        assert own_lines(safe) == own_lines(text), (start, end)
        assert structure(safe) == structure(text)
        assert made_safe(safe) == (safe, 0)
        # Nothing of a turn moves under another line either.
        assert len(safe.split("\n")) == len(text.split("\n")), (start, end)


def test_a_written_brief_keeps_its_lines_too():
    sections = "\n".join(f"## {name}\nsee {KEY_START}\n" for name in WRITTEN_SECTIONS)
    repo = RepoState(LONG_PATH, None, None, None, (f"M {LONG_PATH}",), 0, ())
    conversation = talk([("user", "goal")])
    material = basic_brief(conversation, repo, Label.WORK)
    text = written_brief(conversation, repo, Label.WORK, sections, 0, material).text

    assert made_safe(text) == (text, 0)


# Which lines those are


def test_every_line_of_a_brief_is_own_or_holds_something_of_the_session():
    call = Call("Bash", "ls", True, "no", ("a.py",))
    conversation = talk([("user", "goal"), ("assistant", "yes")], (call,), "so far")
    repo = RepoState("main", None, None, None, (), 0, ())
    text = basic_brief(conversation, repo, Label.WORK).text

    others = [line for line in text.split("\n") if line and not is_own_line(line)]

    assert others == [
        "From a Claude session labelled work, in the folder `project`.",
        *("> goal", "> so far", "> yes", "- `a.py`", "- `ls` — `no`"),
        "- Branch `main`, which follows no other",
    ]


@pytest.mark.parametrize(
    "line",
    [
        *("", "> goal", "## Goals", " ## Goal", "**You:** hello", "- `a`", "Goal"),
        "<!-- cerberus-brief id=0123456789abcdef label=work -->",
    ],
)
def test_other_lines_are_not_own(line):
    assert not is_own_line(line)


def test_the_pieces_are_the_text():
    text = "a\n\n## Goal\n- x\n- y\n**You:**\n\n## Files touched\n- a\nb\n  - c\n\n"
    found = list(pieces(text))

    assert "\n".join(piece.text for piece in found) == text
    assert structure(text) == ["## Goal", "**You:**", "## Files touched", "-", "-"]


# What a user writes


@pytest.mark.parametrize("odd", ["\ufeff{}", "{}\r", "{} \t", "\x1b[1m{}\x1b[0m"])
def test_what_an_editor_adds_to_a_heading_goes(odd):
    text = f"{odd.format('# Handoff brief')}\nMine\n{odd.format('## Goal')}\nx\n"

    assert made_safe(text)[0] == "# Handoff brief\nMine\n## Goal\nx\n"


@pytest.mark.parametrize("change", ["## Goal\nmine", "**You:**\n> x\n**You:**\n> y"])
def test_a_user_can_add_and_remove_lines(change):
    assert made_safe(change) == (change, 0)


def test_a_line_that_only_shows_after_the_change_is_refused():
    with pytest.raises(LinesChanged, match="headings"):
        made_safe("a\n\x1b]0;\n\x07## Goal\nb")


def test_a_brief_of_which_the_lines_would_change_is_refused(monkeypatch):
    monkeypatch.setattr(brief_store, "redact", lambda text: (text.strip("a"), 0))
    with pytest.raises(LinesChanged):
        made_safe("a## Goala")
