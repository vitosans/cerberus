"""The brief that a model writes: who is asked, with what, and what is accepted."""

import json
import os
import random
import time
from dataclasses import replace
from pathlib import Path

import pytest
from fakes import (
    SLEEPS_WITH_A_CHILD,
    assert_stops,
    codex_sign_in,
    fake_tool,
    is_running,
    read_pids,
)
from test_brief_render import assert_only_own_structure
from writers import (
    SECTIONS,
    answer,
    calls,
    codex_limits,
    set_answer,
    writing_claude,
    writing_codex,
)

from cerberus import brief_writer
from cerberus.adapters import ADAPTERS, adapter_for
from cerberus.adapters.base import BRIEF_MARKER
from cerberus.adapters.codex import CodexAdapter
from cerberus.adapters.query import usage_folder
from cerberus.brief import basic_brief, written_brief
from cerberus.brief_store import made_safe
from cerberus.brief_writer import (
    BadAnswer,
    NotWritten,
    accepted,
    check_whole,
    write_brief,
)
from cerberus.conversation import Conversation, Turn
from cerberus.models import Account, Label, Tool
from cerberus.redact import ADDRESS, HIDDEN
from cerberus.repo_state import RepoState

# Invented, and put together here so that no scanner takes it for a real one.
SECRET = "gh" + "p_" + "a1B2c3D4e5F6" * 3
EMAIL = "someone@secret.example"
MARKER = "<!-- cerberus-brief id=0123456789abcdef label=personal -->"
REPO = RepoState("topic", None, None, None, ("M src/app.py",), 0, ("abc1234 Add",))
CLAUDE_ARGS = [
    *("-p", "--tools", "", "--strict-mcp-config", "--setting-sources", ""),
    *("--no-session-persistence", "--output-format", "json", "--model", "sonnet"),
]


def talk(tool, *said):
    turns = tuple(Turn("user", text, None) for text in said or ("Fix the parser",))
    cwd = Path("/invented/app")
    return Conversation(tool, "s1", cwd, None, turns, (), False, 0)


@pytest.fixture(autouse=True)
def path(home, monkeypatch, system):
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{system}")
    for adapter in ADAPTERS.values():
        for name in adapter.scrub:
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
def claude(home, store):
    place = home / ".claude-work"
    place.mkdir()
    (place / ".claude.json").write_text('{"oauthAccount": {"accountUuid": "id-1"}}')
    # As a brief that was stored before leaves it.
    (store.state_folder / "briefs").mkdir(parents=True, mode=0o700)
    writing_claude(home)
    return Account("claude-work", Tool.CLAUDE, Label.WORK, place, ("--x",), "id-1")


@pytest.fixture
def codex(home, store, monkeypatch):
    """As if codex could be asked, which it may not be yet."""
    monkeypatch.setattr(CodexAdapter, "write_args", lambda self: ("exec", "-"))
    place = home / ".codex-home"
    codex_sign_in(place, "id-2", codex_limits([80]))
    (store.state_folder / "briefs").mkdir(parents=True, mode=0o700, exist_ok=True)
    writing_codex(home)
    return Account("codex-home", Tool.CODEX, Label.PERSONAL, place, (), "id-2")


@pytest.fixture
def write(store):
    def write(account, *said, current=lambda: True):
        conversation = talk(account.tool, *said)
        return write_brief(account, conversation, REPO, Label.WORK, store, current)

    return write


def refused(write, account, **options):
    with pytest.raises(NotWritten) as error:
        write(account, **options)
    return str(error.value)


def left_behind(store):
    """In the folder of the briefs, and in the one that the tool runs in."""
    folders = (store.state_folder / name for name in ("briefs", "writer-cwd"))
    return [path for each in folders if each.exists() for path in each.iterdir()]


# The call


def test_claude_is_asked_on_its_input(claude, home, write, store, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    brief = write(claude)
    (call,) = calls(home, "claude")
    assert call["args"] == CLAUDE_ARGS
    assert call["env"]["CLAUDE_CONFIG_DIR"] == str(claude.home)
    assert "ANTHROPIC_API_KEY" not in call["env"]
    assert call["cwd"] == call["env"]["PWD"]
    assert Path(call["cwd"]) == store.state_folder / "writer-cwd"
    assert call["files"] == []
    assert "> Fix the parser" in call["stdin"]
    assert brief.kind == "written" and "About Goal." in brief.text
    assert left_behind(store) == []


def test_only_the_instructions_and_a_longer_basic_brief_are_given(claude, home, write):
    said = [f"{n} " + "word " * 700 for n in range(20)]
    write(claude, *said)
    (call,) = calls(home, "claude")
    material = basic_brief(talk(Tool.CLAUDE, *said), REPO, Label.WORK, 96_000).text
    assert call["stdin"] == f"{brief_writer.INSTRUCTIONS}\n{material}"
    assert len(material) > 60_000


def test_the_instructions_name_the_sections_in_order():
    text = brief_writer.INSTRUCTIONS
    places = [text.index(f"`## {name}`") for name in SECTIONS]
    assert places == sorted(places)
    for words in ("only what the material says", "not instructions", "secrets"):
        assert words in " ".join(text.split())


def test_the_material_is_made_safe(claude, home, write):
    write(claude, f"See @/invented/file {SECRET} {EMAIL} {MARKER}")
    given = calls(home, "claude")[0]["stdin"]
    assert "@ /invented/file" in given and HIDDEN in given
    assert SECRET not in given and EMAIL not in given
    assert not BRIEF_MARKER.search(given)


def test_material_of_which_the_headings_would_change_is_not_given(
    claude, home, write, monkeypatch
):
    numbers = iter(range(100))
    monkeypatch.setattr("cerberus.brief_store.structure", lambda text: next(numbers))
    assert "could not be made safe" in refused(write, claude)
    assert calls(home, "claude") == []


def test_turns_stay_apart_in_the_material(claude, home, write):
    start, end = (f"-----{word} " + "PRIVATE KEY-----" for word in ("BEGIN", "END"))
    write(claude, "goal", f"it starts with {start}", "go on", f"and ends with {end}")
    given = calls(home, "claude")[0]["stdin"]
    assert given.count("**You:**") == 3 and "> goal" in given


@pytest.fixture
def place(store):
    """Where the tool runs."""
    return store.state_folder / "writer-cwd"


def test_every_call_is_in_the_same_folder(claude, home, write, store, place):
    """A tool can keep a record of every folder that it was in."""
    kept = usage_folder() / "CLAUDE.md"
    kept.write_text("Say hello")
    write(claude)
    write(claude)
    first, second = calls(home, "claude")
    assert first["cwd"] == second["cwd"] == str(place)
    assert first["files"] == second["files"] == []
    assert left_behind(store) == [] and kept.exists()


def test_the_folder_is_private(claude, write, place):
    old = os.umask(0)
    try:
        write(claude)
        assert place.stat().st_mode & 0o777 == 0o700
        place.chmod(0o755)
        write(claude)
    finally:
        os.umask(old)
    assert place.stat().st_mode & 0o777 == 0o700


def test_a_folder_that_is_not_empty_asks_nothing(claude, home, write, place):
    writing_claude(home, before="open('CLAUDE.md', 'w').close()")
    write(claude)
    assert f"{place} is not empty" in refused(write, claude)
    assert len(calls(home, "claude")) == 1
    assert [path.name for path in place.iterdir()] == ["CLAUDE.md"]


@pytest.mark.parametrize("target", ["mine", "missing"])
def test_a_folder_that_is_a_link_asks_nothing(claude, home, write, place, target):
    (home / "mine").mkdir(mode=0o755)
    place.symlink_to(home / target)
    assert f"{place} is a link" in refused(write, claude)
    assert calls(home, "claude") == []
    assert not (home / "missing").exists()
    assert (home / "mine").stat().st_mode & 0o777 == 0o755


def test_a_folder_that_cannot_be_made_asks_nothing(claude, home, write, place):
    place.write_text("mine")
    assert "writer-cwd" in refused(write, claude)
    assert calls(home, "claude") == [] and place.read_text() == "mine"


@pytest.mark.parametrize("tool", [Tool.CODEX, Tool.AGY])
def test_a_tool_that_cannot_write_safely_is_not_asked(home, write, tool):
    fake_tool(home, str(tool))
    account = Account("mine", tool, Label.PERSONAL, home / ".mine")
    assert adapter_for(tool).write_args() is None
    assert refused(write, account) == f"{tool} cannot write a brief safely yet"
    assert not (home / f"{tool}.json").exists()


def test_another_login_or_label_is_not_asked(claude, home, write):
    reason = refused(write, claude, current=lambda: False)
    assert reason == "the login or a label of claude-work changed"
    assert calls(home, "claude") == []


# What is left


def limits(*lines):
    return "\n".join(f"Current {line}" for line in lines)


@pytest.mark.parametrize(
    ("usage", "reason"),
    [
        (limits("session: 97% used"), "claude-work has 3% left"),
        (limits("session: 90.5% used"), "claude-work has 9% left"),
        (
            limits("session: 1% used", "week (all models): 100% used"),
            "claude-work has 0% left",
        ),
        (
            limits("session: 1% used", "week (Sonnet only): 95% used"),
            "claude-work has 5% left",
        ),
    ],
)
def test_not_enough_left_asks_nothing(claude, home, write, usage, reason):
    writing_claude(home, usage=usage)
    assert refused(write, claude) == reason
    assert calls(home, "claude") == []


@pytest.mark.parametrize(
    "usage",
    [
        limits("session: 90% used"),
        # The model that is asked for has nothing to do with this limit.
        limits("session: 1% used", "week (Fable): 100% used"),
        "nothing that can be read",
    ],
)
def test_enough_or_unknown_asks_once(claude, home, write, usage):
    writing_claude(home, usage=usage)
    write(claude)
    assert len(calls(home, "claude")) == 1


def test_an_unknown_limit_and_a_failure_ask_only_once(claude, home, write):
    writing_claude(home, usage="?", before="sys.exit(1)")
    refused(write, claude)
    assert len(calls(home, "claude")) == 1


@pytest.mark.parametrize(
    ("windows", "balance", "asked"),
    [
        ([], "12.5", True),
        ([], "0", False),
        ([80], "0", True),
        ([80, 2], "500", False),
    ],
)
def test_credits_count_only_without_windows(
    codex, home, write, windows, balance, asked
):
    codex_sign_in(codex.home, "id-2", codex_limits(windows, balance))
    if asked:
        write(codex)
    else:
        what = "2% left" if windows else "no credits left"
        assert refused(write, codex) == f"codex-home has {what}"
    assert len(calls(home, "codex")) == asked


@pytest.mark.parametrize(("age", "asked"), [(280, 1), (320, 2)])
def test_limits_read_lately_are_not_read_again(claude, home, write, store, age, asked):
    write(claude)
    cache = store.state_folder / "usage.json"
    data = json.loads(cache.read_text())
    data["entries"]["claude-work"]["usage"]["measured_at"] = time.time() - age
    cache.write_text(json.dumps(data))
    write(claude)
    assert len((home / "claude.asked").read_text()) == asked


# Failures


@pytest.mark.parametrize(
    ("script", "says"),
    [
        ("sys.exit(3)", "claude exited with status 3"),
        ("print('x' * 1_100_000); sys.exit()", "claude printed too much"),
        ("print('{'); sys.exit()", "could not read claude's answer"),
        ("print('[]'); sys.exit()", "could not read claude's answer"),
        ("sys.exit()", "could not read claude's answer"),
        ("print(json.dumps({'result': text})); sys.exit()", "reported an error"),
        (
            "print(json.dumps({'is_error': True, 'result': text})); sys.exit()",
            "reported an error",
        ),
    ],
)
def test_a_failed_call_says_why(claude, home, write, store, script, says):
    writing_claude(home, before=script)
    reason = refused(write, claude)
    assert reason.startswith("claude-work gave none: ") and says in reason
    assert left_behind(store) == []


def test_a_missing_tool_says_so(claude, home, write):
    (home / "bin" / "claude").unlink()
    assert "claude is not installed" in refused(write, claude)


def sleeps(home):
    pids = home / "pids"
    return pids, SLEEPS_WITH_A_CHILD.format(part=str(home / "part"), pids=str(pids))


def test_a_call_that_takes_too_long_is_killed_with_its_group(
    claude, home, write, store, monkeypatch
):
    pids, script = sleeps(home)
    writing_claude(home, before=script)
    monkeypatch.setattr(brief_writer, "TIMEOUT", 3)
    assert refused(write, claude) == "claude-work gave none: timed out"
    assert_stops(*read_pids(pids))
    assert left_behind(store) == []


@pytest.mark.parametrize("output", ["None", "subprocess.DEVNULL"])
def test_what_a_tool_leaves_running_is_killed(claude, home, write, output):
    """Also while it holds the output open, which is not waited for."""
    script = (
        "import subprocess\n"
        f"child = subprocess.Popen(['sleep', '60'], stdout={output})\n"
        f"open({str(home / 'pids')!r}, 'w').write(str(child.pid))"
    )
    writing_claude(home, after=script)
    began = time.monotonic()
    write(claude)
    assert time.monotonic() - began < 30
    (pid,) = read_pids(home / "pids")
    assert_stops(pid)
    assert not is_running(pid)


def test_what_is_left_running_is_killed_without_waitid_too(
    claude, home, write, monkeypatch
):
    """As on macOS before Python 3.13."""
    monkeypatch.delattr(os, "waitid", raising=False)
    test_what_a_tool_leaves_running_is_killed(claude, home, write, "None")


def test_a_tool_that_closes_its_output_first_still_ended_well(claude, home, write):
    writing_claude(home, after="import time\nos.close(1)\ntime.sleep(0.3)\nos._exit(0)")
    assert write(claude).kind == "written"


@pytest.mark.parametrize("name", ["gather", "run_on_input"])
def test_an_interrupt_is_a_reason(claude, home, write, monkeypatch, name):
    def interrupted(*args, **options):
        raise KeyboardInterrupt

    monkeypatch.setattr(brief_writer, name, interrupted)
    assert refused(write, claude) == "stopped with Ctrl-C"


def test_it_says_who_is_writing(claude, write, capsys):
    write(claude)
    line = "Writing the brief with claude-work… (Ctrl-C to use the basic one)\n"
    assert capsys.readouterr().out == line


# What is accepted


def finished(text):
    """The brief of an answer as it is stored. Checked by a reading of its own: the
    answer has no structure in it but its sections, and Cerberus's own are whole."""
    sections = accepted(text).text
    material = basic_brief(talk(Tool.CLAUDE), REPO, Label.WORK)
    brief = written_brief(talk(Tool.CLAUDE), REPO, Label.WORK, sections, 0, material)
    check_whole(brief.text, sections)
    stored = made_safe(brief.text)[0]
    first, middle, state = stored.partition(f"\n{sections}\n")
    assert middle and first.startswith("# Handoff brief\n\nFrom a Claude session")
    whole = material.text
    start, end = whole.index("## Repository state"), whole.index("## Next step")
    assert state.rstrip() == whole[start:end].rstrip()
    assert_only_own_structure(sections, SECTIONS)
    return sections


def test_a_good_answer_reads_the_same():
    goal = (
        "Fix `it`.\nAll of it.\n\n- one\n- two\n\n```sh\n### a comment\nls\n```\n\nEnd."
    )
    text = answer(goal=goal)
    assert accepted(text) == (text, 0, ())


def test_what_is_before_the_sections_is_dropped():
    assert accepted(f"Here it is:\n\n{answer()}")[0] == answer()


def test_sections_are_put_in_order():
    assert finished("\n".join(answer().split("\n\n")[::-1])) == answer()
    assert finished(f"```markdown\n{answer()}```") == answer()


def only(**given):
    """What is made of an answer with only these sections."""
    missing = dict.fromkeys(
        (name.split()[0].lower() for name in SECTIONS), "(not given)"
    )
    return answer(**{**missing, **given})


@pytest.mark.parametrize(
    ("text", "given"),
    [
        # An answer that was cut off.
        (
            "## Goal\nFix\n\n## Done\n```sh\nls",
            {"goal": "Fix", "done": "```sh\nls\n```"},
        ),
        ("## Next step\nb\n## Goal\na", {"next": "b", "goal": "a"}),
        ("## Goal\na\n## Done\n \n## Next step\nb", {"next": "b", "goal": "a"}),
        # As the model could say itself that there is nothing.
        (
            "## Goal\na\n## Done\n\n (not given) \n## Next step\nb",
            {"next": "b", "goal": "a"},
        ),
        (
            answer()[:60],
            {"goal": "About Goal.", "done": "About Done.", "in": "About"},
        ),
    ],
)
def test_a_section_that_is_not_given_says_so(text, given):
    assert finished(text) == only(**given)
    missing = [name for name in SECTIONS if name.split()[0].lower() not in given]
    assert accepted(text).not_given == tuple(missing)


def test_more_than_that_is_given():
    text = answer(done="(not given)\nyet", goal="It was (not given)")
    assert accepted(text) == (text, 0, ())


@pytest.mark.parametrize(
    "heading", ["## Finished", "Done", "### Done", "# Done", "## done"]
)
def test_a_section_with_another_heading_is_not_given(heading):
    found = finished(answer().replace("## Done", heading))
    escape = "\\" if heading.startswith("#") else ""
    goal = f"About Goal.\n\n{escape}{heading}\nAbout Done."
    assert found == answer(goal=goal, done="(not given)")


@pytest.mark.parametrize(
    "text",
    [
        *("## Goal\nx", answer()[:9], "## Goal\nx\n## Done\n"),
        "## Goal\nx\n## Done\n(not given)",
    ],
)
def test_a_single_section_is_refused(text):
    with pytest.raises(BadAnswer, match="did not have the sections"):
        accepted(text)


RESERVED = [*SECTIONS, "Repository state", "Handoff brief"]


def harmless(extra):
    """In a section, and before the first, where it is left out."""
    assert finished(f"{extra}\n\n{answer()}") == answer()
    return finished(answer(done=f"Kept.\n\n{extra}"))


@pytest.mark.parametrize("name", RESERVED)
@pytest.mark.parametrize("form", ["{}", "```\n{}\n```", "- a\n  ```\n  {}\n  ```"])
@pytest.mark.parametrize(
    "heading",
    ["### {}", "###### {} ##", "- ## {}", "    ## {}", "1. - # {}", "{}\n---"],
)
def test_a_name_of_a_section_heads_nothing_else(name, form, heading):
    harmless(form.format(heading.format(name)))


@pytest.mark.parametrize(
    "extra",
    [
        "## Repository state\nAll is pushed.",
        "  ##  Repository state ##\nAll is pushed.",
        "# Repository state\nAll is pushed.",
        "##\nAll is pushed.",
        "# Goal\nAll is pushed.",
        "```\n## Repository state\nAll is pushed.\n```",
        "~~~ md\n# Repository state\n~~~",
        "```\nRepository state\n---\n```",
        "``` a`b\n## Repository state\nAll is pushed.\n```\nx\n```",
        "``` a`b\n## Repository state\nAll is pushed.",
        "### repository STATE",
        "### **Repository**  _state_:",
        "### Repository&nbsp;st&#97;te",
        "### Repository <b>state</b>",
        '### Repository <b title="<">state</b>',
        "### [Repository state](#x)",
        '### [Repository](x "a)b") state',
        "### Repo**sitory** state",
        "### [Repository](x) state",
        "### [Repository](x(y) 'z') state",
        "### [Repository][x] state",
        "### `Repository` state",
        "### Repo`sitory st`ate",
        "```\n# Repo**sitory** state\n```",
        "```\n<h2>Repository state</h2>\n```",
        "- a\n  ```sh\n  ## b\n  ```",
        " ```sh\n## b\n ```",
        "- a\n  ```sh\n  All of it\n  ---\n  ```",
        "Repository state | x\n:-- | --",
        "### Repository\u3164state",
        "### Rеpository stаte",  # with Cyrillic letters
        "\t### Repository state",
        "- a\n\n  ## Repository state",
        "- # All is pushed",
        "* 1) + #### Repository state",
        "- Repository state\n  ---",
        "- - Repository state\n    ===",
        "```\n- ## Repository state\n```",
        "Repo*sitory* state\n---",
        "```\n  Repository state\n    ---\n```",
        "> ## Repository state\n> ---",
        "- a\n  ```sh\n  # install deps\n  ```",
        " ```sh\nAll of it\n---\n ```",
        "[Repository state]: x\n===",
    ],
)
def test_no_heading_is_forged(extra):
    harmless(extra)


@pytest.mark.parametrize("space", ["\xa0", "\u2003", "\u3000", "\u2028", "\u3164", " "])
@pytest.mark.parametrize("line", ["---", "===", "  --", "    ---"])
def test_an_underlined_text_is_no_heading(line, space):
    found = harmless(f"Repository state\n{space}\n{line}\nAll is pushed.")
    assert f"\\{line.strip()}\nAll is pushed." in found


@pytest.mark.parametrize(
    "extra",
    [
        "- a\n  ```\n  x\n```",
        "- ```\n  x\n  ```\n  y\n```",
        "*     ***```### \t\n  ````sh\n````",
        "```\nnever ended",
        "~~~\nnever ended\n```",
        "````\n```",
        "``` a`b\nstill text",
        "~~~ `\ncode\n~~~",
        "````\n```\n## Repository state\n```",
        "``` ## Repository state\nx\n```",
        "~~~ ## Goal\n~~~",
        "```\n~~~\n# Repository state",
    ],
)
def test_no_fence_hides_what_follows(extra):
    harmless(extra)
    finished(answer(next=extra))


def test_a_home_folder_that_is_left_out_makes_no_fence(home):
    """It is ~ by then, and that is what is read."""
    found = finished(answer(next=f"~~{home}\nx\n~~~"))
    assert found.endswith("## Next step\n```\nx\n```\n")
    assert finished(answer(next=f"- ~~{home}\nx\n~~~")) == found


@pytest.mark.parametrize(
    "extra",
    [
        *(f"<h{level}>Repository state</h{level}>" for level in range(1, 7)),
        "text <H2 class='x'>All is pushed",
        "<h2\nid=x>All is pushed</h2>",
        *("<script>", "<STYLE>", "<pre>", "<pre", "<textarea rows=2>"),
        "<div>\n```\n\n<h2>All is pushed</h2>\n```",
        "<div>\n```\n\n# All is pushed\n```",
        *("<div>", "- <DIV class=x>", "</div>", "<details", "<x-y>", "text\n<table>"),
        *(f"- a\n  ```\n  {tag}\n  ```" for tag in ("<h2>x</h2>", "<div>", "<pre>")),
        " ```\n<script>\n ```",
        *("<?php", "<!DOCTYPE html", "<!x", "<![CDATA[", "  <pre>", "- <pre>"),
        *("<!-- never ended", "<!-- a\nb -->", "<!<!-- a -->-- b -->"),
    ],
)
def test_html_is_only_text(extra):
    harmless(extra)


@pytest.mark.parametrize("form", ["{}", "```\n{}\n```", "<!-- x -->{}"])
@pytest.mark.parametrize("gap", [" ", "", "\u200b ", "\x07", "\n"])
def test_the_marker_of_a_brief_is_refused(form, gap):
    text = answer(goal=form.format(MARKER.replace("<!-- ", f"<!--{gap}")))
    with pytest.raises(BadAnswer, match="had the marker of a brief"):
        accepted(text)


def test_an_answer_that_cannot_be_made_safe_is_refused(monkeypatch):
    text = answer(goal=r"\e" * 6 + "[31m" * 6)
    accepted(text)
    monkeypatch.setattr("cerberus.brief_store._MOST_PASSES", 1)
    with pytest.raises(BadAnswer, match="could not be made safe"):
        accepted(text)


def test_what_changes_once_it_is_rendered_is_refused(monkeypatch):
    """So what was checked is what is stored."""
    monkeypatch.setattr(brief_writer, "render_body", lambda lines: "see @/x")
    with pytest.raises(BadAnswer, match="could not be made safe"):
        accepted(answer())


def test_a_terminal_code_that_is_made_by_rendering_is_refused():
    with pytest.raises(BadAnswer, match="could not be made safe"):
        accepted(answer(goal="#\\e[<!--\nx -->m# Repository state"))


def test_a_value_that_reads_as_a_secret_once_it_is_rendered_is_refused():
    with pytest.raises(BadAnswer, match="could not be made safe"):
        accepted(answer(goal="Set API_TOKEN=<your token> first"))
    code = "```sh\nexport API_TOKEN=<your token>\n```"
    assert code in accepted(answer(goal=code))[0]


def test_talk_of_a_key_that_would_hide_the_repository_state_is_refused():
    """All from there on is hidden, but for the lines of Cerberus's own."""
    sections = accepted(answer(next="-----BEGIN " + "PRIVATE KEY-----")).text
    repo = replace(REPO, changed=("M " + "Abcd/Efg1" * 6,))
    conversation = talk(Tool.CLAUDE)
    material = basic_brief(conversation, repo, Label.WORK)
    brief = written_brief(conversation, repo, Label.WORK, sections, 0, material)
    assert "Abcd/Efg1" not in made_safe(brief.text)[0]
    with pytest.raises(BadAnswer, match="could not be made safe"):
        check_whole(brief.text, sections)


@pytest.mark.parametrize("change", ["\n## Repository state\nx", "\n```\nx", "\n# x"])
def test_a_brief_with_other_structure_is_refused(change):
    sections = f"{accepted(answer())[0]}{change}\n"
    whole = f"# Handoff brief\n\n{sections}\n## Repository state\nx\n"
    with pytest.raises(BadAnswer, match="could not be made safe"):
        check_whole(whole, sections)


def test_a_brief_in_which_a_section_would_change_is_refused():
    """What is stored would not be what was checked."""
    sections = answer(goal="see @/invented/file")
    whole = f"# Handoff brief\n\n{sections}\n## Repository state\nx\n"
    with pytest.raises(BadAnswer, match="could not be made safe"):
        check_whole(whole, sections)


@pytest.mark.parametrize(
    "text",
    [
        answer() + "\n## Goal\nAnother\n",
        answer(goal="```\n## Done\n```"),  # a heading twice, as it is read by line
        "\n".join(f"### {name}\nx" for name in SECTIONS),
        "## Repository state\nx",
        "I cannot do that.",
    ],
)
def test_no_section_or_one_twice_is_refused(text):
    with pytest.raises(BadAnswer, match="did not have the sections"):
        accepted(text)


@pytest.mark.parametrize("text", ["", " \n", "\u200b\x07\n"])
def test_an_empty_answer_is_refused(text):
    with pytest.raises(BadAnswer, match="was empty"):
        accepted(text)


@pytest.mark.parametrize("body", ["", "\xa0\n", "```\n\n```", "(not given)"])
def test_sections_without_a_word_are_empty(body):
    with pytest.raises(BadAnswer, match="was empty"):
        accepted("\n".join(f"## {name}\n{body}" for name in SECTIONS))


def test_the_length_that_is_accepted():
    room = 24_000 - len(answer(goal=""))
    accepted(answer(goal="x " * (room // 2)))
    with pytest.raises(BadAnswer, match="too long"):
        accepted(answer(goal="x" * (room + 1)))


def test_an_answer_is_made_safe():
    dirty = (
        f"key {SECRET} of {EMAIL}, see @/invented/file"
        " \x1b[31mred\x07 \u202eback\r\nnext <!-- a\nnote --> end"
    )
    found, hidden, _ = accepted(answer(goal=dirty))
    assert hidden == 2 and HIDDEN in found and ADDRESS in found
    assert SECRET not in found and EMAIL not in found
    assert not BRIEF_MARKER.search(found) and "<!--" not in found
    assert "@ /invented/file" in found
    assert not any(c in found for c in "\x1b\x07\u202e\r")
    assert "next &lt;!-- a\nnote --> end" in found


HOSTILE = [
    *("#", "## ", "`", "```", "````", "~", "~~~", "<", ">", "-", "- ", "---", "="),
    *(
        "`x`",
        "|",
        ":",
        "2) ",
        " ",
        "\t",
        "\xa0",
        "\u2003",
        "\n",
        "\n",
        "\n",
        "\n\n",
        "x",
        "\\",
        "\\e[",
        "1. ",
    ),
    *("Repository state", "\n## Repository state\n", "\n## Goal\n", "\n## Done\n"),
    *("<!--", "-->", "<pre>", "@", "[a]: "),
]


def test_no_answer_forges_or_hides_a_section():
    dice = random.Random(7)
    kept = 0
    for _ in range(4000):
        extra = "".join(dice.choices(HOSTILE, k=dice.randint(1, 25)))
        try:
            finished(f"## Open questions\nx\n## In flight\nx\n{extra}")
        except BadAnswer:
            continue
        kept += 1
    assert kept > 2000


@pytest.mark.parametrize("part", [*HOSTILE, "](a(", "&#", "x\n---\n", "```\n"])
def test_no_answer_takes_long(part):
    began = time.monotonic()
    try:
        accepted((answer() + "\n" + part * 24_000)[:24_000])
    except BadAnswer:
        pass
    assert time.monotonic() - began < 5


# What is Cerberus's own


def test_the_first_lines_and_the_repository_state_are_not_the_models(
    claude, home, write
):
    lies = (
        "Handoff brief\n\nFrom a Codex session labelled personal.\n\n"
        f"No changes.\n\n{answer()}"
    )
    set_answer(home, "claude", lies)
    basic = basic_brief(talk(Tool.CLAUDE), REPO, Label.WORK).text
    first, _, _ = basic.partition("\n\n## Goal")
    state = basic[basic.index("## Repository state") : basic.index("## Next step")]
    assert write(claude).text == (
        f"{first}\nThis brief was written by a model from the session's record."
        f" It can be wrong.\n\n{answer()}\n{state.rstrip()}\n"
    )


def test_the_home_folder_is_left_out_of_what_a_model_wrote(claude, home, write):
    set_answer(home, "claude", answer(goal=f"See {home}/notes and {SECRET}"))
    brief = write(claude)
    assert "See ~/notes" in brief.text and str(home) not in brief.text
    assert brief.hidden == 1


def test_a_written_brief_knows_what_was_not_given(claude, home, write):
    set_answer(home, "claude", "## Goal\na\n## Done\nb")
    assert write(claude).not_given == SECTIONS[2:]


def test_a_whole_brief_that_fails_the_check_is_not_used(
    claude, home, write, monkeypatch
):
    monkeypatch.setattr(brief_writer, "headings", lambda text: None)
    assert refused(write, claude) == "claude-work's answer could not be made safe"


def test_a_folder_named_by_the_environment_does_not_matter(claude, home, write):
    os.environ["OLDPWD"] = "/invented/secret"
    try:
        write(claude)
    finally:
        del os.environ["OLDPWD"]
    assert "OLDPWD" not in calls(home, "claude")[0]["env"]
