"""`cerberus handoff`, from the session to what the other tool is started with."""

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import replace

import pytest
from fakes import (
    agy_database,
    agy_transcript,
    codex_meta,
    codex_server,
    codex_sign_in,
    codex_user,
    fake_tool,
    not_root,
    write_records,
)
from screen import Running

from cerberus import handoff
from cerberus.adapters import ADAPTERS
from cerberus.adapters.claude import project_dir_name
from cerberus.brief_store import PROMPT_BYTES, fits
from cerberus.cli import main
from cerberus.models import Account, Label, Session, Tool
from cerberus.redact import HIDDEN
from cerberus.sessions import SessionIndex

# Invented, and put together here so that no scanner takes it for a real one.
SECRET = "gh" + "p_" + "a1B2c3D4e5F6" * 3
KEYS = "[v]iew  [e]dit  [g]o  [q]uit"
STARTED = "\nprint('STARTED')\n"
MARKER = re.compile(r"<!-- cerberus-brief id=([0-9a-f]{16}) label=(\w+) -->")


@pytest.fixture(autouse=True)
def tools(home, monkeypatch, system):
    """Only fake tools, and what the fake ones need."""
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{system}")
    for name in ("NO_COLOR", "PAGER", "VISUAL", "EDITOR", "COLORTERM"):
        monkeypatch.delenv(name, raising=False)
    for adapter in ADAPTERS.values():
        for name in adapter.scrub:
            monkeypatch.delenv(name, raising=False)
    fake_tool(home, "claude", STARTED)
    fake_tool(home, "agy", STARTED)
    fake_tool(home, "codex", codex_server(home) + "    sys.exit()\n" + STARTED)


@pytest.fixture(autouse=True)
def folder(home, monkeypatch):
    path = home / "app"
    path.mkdir()
    monkeypatch.chdir(path)
    return path


def sign_in(account, identity):
    if account.tool is Tool.CODEX:
        codex_sign_in(account.home, identity)
        return
    login = {"oauthAccount": {"accountUuid": identity}} if identity else {}
    (account.home / ".claude.json").write_text(json.dumps(login))


def add(home, store, name, tool, label):
    place = home / f".{name}"
    place.mkdir()
    account = Account(name, tool, label, place, identity=f"id-{name}")
    sign_in(account, account.identity)
    if label is not Label.UNKNOWN:
        store.set_identity_label(tool, account.identity, label)
    store.save_account(account)
    return account


@pytest.fixture
def work(home, store):
    account = add(home, store, "claude-work", Tool.CLAUDE, Label.WORK)
    store.set_default(account.name)
    return account


@pytest.fixture
def personal(home, store):
    return add(home, store, "claude-home", Tool.CLAUDE, Label.PERSONAL)


@pytest.fixture
def codex(home, store):
    return add(home, store, "codex-home", Tool.CODEX, Label.PERSONAL)


@pytest.fixture
def codex_work(home, store):
    return add(home, store, "codex-work", Tool.CODEX, Label.WORK)


def write(account, folder, session_id, *said, owner=None, age=3 * 3600 + 60):
    """A session of the account, of which the first thing said is the title."""
    said = said or ("Fix the parser",)
    owner = owner or account.identity
    if account.tool is Tool.CODEX:
        path = write_records(
            account.home / "sessions/2026/12/25" / f"rollout-{session_id}.jsonl",
            codex_meta(session_id, str(folder), owner),
            *map(codex_user, said),
        )
    else:
        path = write_records(
            account.home
            / "projects"
            / project_dir_name(folder)
            / f"{session_id}.jsonl",
            {"type": "session-owner", "accountUuid": owner},
            *(
                {"type": "user", "cwd": str(folder), "message": {"content": text}}
                for text in said
            ),
        )
    when = time.time() - age
    os.utime(path, (when, when))
    return path


@pytest.fixture
def session(work, folder):
    return write(work, folder, "s-work", "Fix the parser", f"The key is {SECRET}")


@pytest.fixture
def hand_off(folder):
    running = []

    def hand_off(*argv, setup="", columns=900, lines=60, **options):
        options = {"columns": columns, "lines": lines, **options}
        # What a model writes is tested in test_written_handoff.py.
        argv = ("handoff", "--basic", *argv)
        running.append(Running(folder, setup, argv=argv, **options))
        return running[-1]

    yield hand_off
    for each in running:
        each.close()


def sent(home, name):
    """What the tool was started with, or None. Asking codex who it is, is none."""
    log = home / f"{name}.json"
    args = json.loads(log.read_text())["args"] if log.exists() else None
    return None if args == ["app-server"] else args


def briefs(store):
    folder = store.state_folder / "briefs"
    return sorted(folder.iterdir()) if folder.exists() else []


def crossings(store):
    log = store.state_folder / "crossings.jsonl"
    return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


def assert_nothing_started(home, store):
    assert [sent(home, name) for name in ("claude", "codex", "agy")] == [None] * 3
    assert crossings(store) == []


def go(running, *, answer=None):
    """Through the review, and the crossing question if there is an answer."""
    running.until(KEYS)
    running.type("g")
    if answer is not None:
        running.until("[N]o")
        running.type(f"{answer}\n")
    return running.ends()


def refused(running, home, store, *, briefs_made=0):
    """The line that says why, which is the last."""
    assert running.ends() == 1, running.screen.everything
    assert_nothing_started(home, store)
    assert len(briefs(store)) == briefs_made
    assert KEYS not in running.screen.everything
    line = running.screen.everything.splitlines()[-1]
    return line.removeprefix("$ cerberus")


# The whole way


def test_a_handoff_across_labels_asks_and_starts(session, codex, home, store, hand_off):
    running = hand_off("codex-home")
    text = running.until(KEYS)
    lines = text.splitlines()
    (brief,) = briefs(store)
    size = f"{len(brief.read_bytes()) / 1000:.1f} KB"
    header = "Handoff  ✻ claude-work (work)  →  >_ codex-home (personal)"
    assert header in lines
    assert 'Session  "Fix the parser", 3h ago' in lines
    assert f"Brief    basic · {size} · 1 secret or address hidden" in lines
    assert_nothing_started(home, store)

    running.type("g")
    question = running.until("[N]o").splitlines()
    assert "work → personal: claude-work ▸ codex-home" in question
    assert f"Brief: {size}, folder `app`, 1 secret or address hidden." in question
    assert "Hand this off?" in question
    assert_nothing_started(home, store)

    running.type("y\n")
    assert running.ends() == 0, running.screen.everything
    (_, prompt) = sent(home, "codex")
    marker, rest = prompt.split("\n", 1)
    assert MARKER.fullmatch(marker).groups() == (brief.stem, "work")
    assert rest.endswith(brief.read_text()) and "Fix the parser" in rest
    assert SECRET not in prompt and HIDDEN in prompt
    assert fits(prompt)
    running.assert_restored()


def test_a_yes_logs_one_line_without_content(session, codex, store, hand_off):
    assert go(hand_off("codex-home"), answer="y") == 0
    (line,) = crossings(store)
    line.pop("time"), line.pop("version")
    assert line == {
        "kind": "handoff",
        "source": "work",
        "destination": "personal",
        "source_account": "claude-work",
        "source_account_label": "work",
        "account": "codex-home",
        "tool": "codex",
        "brief": briefs(store)[0].stem,
    }


def test_no_yes_is_remembered(session, codex, store, hand_off):
    assert go(hand_off("codex-home"), answer="y") == 0
    assert go(hand_off("codex-home"), answer="y") == 0
    assert len(crossings(store)) == 2


@pytest.mark.parametrize("answer", ["n", ""])
def test_a_no_starts_and_logs_nothing(session, codex, home, store, hand_off, answer):
    running = hand_off("codex-home")
    assert go(running, answer=answer) == 1
    assert running.screen.text.endswith("Not started.")
    assert_nothing_started(home, store)


def test_the_same_label_asks_nothing(session, codex_work, home, store, hand_off):
    running = hand_off("codex-work")
    assert go(running) == 0
    assert "[N]o" not in running.screen.everything
    assert len(sent(home, "codex")) == 2
    assert crossings(store) == []


def test_codex_to_claude(codex, personal, folder, home, hand_off):
    write(codex, folder, "c-1", "Paint the shed")
    assert go(hand_off("claude-home", "--from", "codex-home")) == 0
    (_, prompt) = sent(home, "claude")
    assert MARKER.match(prompt)[2] == "personal" and "Paint the shed" in prompt


def test_the_content_counts_and_not_the_label_of_the_source(
    codex, work, personal, folder, store, hand_off
):
    write(personal, folder, "s-1", owner=work.identity)
    running = hand_off("codex-home", "--from", "claude-home")
    assert go(running, answer="y") == 0
    assert "work → personal: claude-home ▸ codex-home" in running.screen.everything
    (line,) = crossings(store)
    assert (line["source"], line["source_account_label"]) == ("work", "personal")


def test_content_that_cannot_be_told_is_asked_about(
    work, codex_work, folder, home, store, hand_off
):
    write(work, folder, "s-1", owner="id-nobody")
    running = hand_off("codex-work")
    assert go(running, answer="n") == 1
    assert "Could not tell whether this session is work" in running.screen.everything
    assert_nothing_started(home, store)


def test_arguments_go_before_the_prompt(session, codex, home, store, hand_off):
    argv = ("codex-home", "--", "--model", "x y")
    assert go(hand_off(*argv), answer="y") == 0
    args = sent(home, "codex")
    assert args[:3] == ["--model", "x y", "--"] and len(args) == 4
    assert MARKER.match(args[3])


def test_arguments_that_end_the_options_themselves(session, codex, home, hand_off):
    assert go(hand_off("codex-home", "--", "--x", "--"), answer="y") == 0
    args = sent(home, "codex")
    assert args[:2] == ["--x", "--"] and len(args) == 3
    assert MARKER.match(args[2])


@pytest.mark.parametrize(
    ("extra", "args"),
    [
        ((), ("--x", "--", "do this")),
        ((), ("--", "--x")),
        ((), ("--", "")),
        ((), ("--", "do this", "--")),
        (("--y", "--"), ("do this",)),
    ],
)
def test_the_brief_has_to_be_the_only_prompt(
    session, codex, home, store, hand_off, extra, args
):
    store.save_account(replace(codex, extra_args=extra))
    running = hand_off("codex-home", "--", *args)
    assert running.ends() == 2
    assert "only prompt" in running.screen.text.splitlines()[-1]
    assert KEYS not in running.screen.everything and briefs(store) == []
    assert_nothing_started(home, store)


def test_nothing_of_the_session_reaches_the_destination_before_the_yes(
    session, codex, home, hand_off
):
    running = hand_off("codex-home")
    running.until(KEYS)
    running.type("g")
    running.until("[N]o")
    seen = (home / "codex.requests").read_text() + (home / "codex.json").read_text()
    assert "parser" not in seen and "cerberus-brief" not in seen
    held = [p.read_bytes() for p in codex.home.rglob("*") if p.is_file()]
    assert not any(b"parser" in data for data in held)


# The screen


@pytest.mark.parametrize("key", ["q", "\x1b"])
def test_q_starts_nothing_and_keeps_the_brief(
    session, codex, home, store, hand_off, key
):
    running = hand_off("codex-home")
    running.until(KEYS)
    running.type(key)
    assert running.ends() == 1
    assert running.screen.text.endswith("Not started.")
    assert_nothing_started(home, store)
    assert len(briefs(store)) == 1
    running.assert_restored()


def test_ctrl_c_ends_it(session, codex, home, store, hand_off):
    running = hand_off("codex-home")
    running.until(KEYS)
    running.type("\x03")
    assert running.ends() == 130
    assert_nothing_started(home, store)
    running.assert_restored()


def test_keys_typed_before_the_question_do_not_answer_it(
    session, codex, home, store, hand_off
):
    running = hand_off("codex-home")
    running.until(KEYS)
    running.type("gy\n")
    running.until("[N]o")
    running.type("n\n")
    assert running.ends() == 1
    assert_nothing_started(home, store)


# At a terminal that cannot be drawn on

ASKS = "A key, then Enter: "


@pytest.fixture
def plain(session, codex, hand_off):
    """What is typed is sent only once it is asked for."""

    def plain(*answers, **options):
        running = hand_off("codex-home", TERM="dumb", **options)
        for number, answer in enumerate(answers, 1):
            running.until(
                lambda screen, n=number: screen.everything.count(ASKS.strip()) == n
            )
            running.type(answer)
        return running

    return plain


def assert_no_codes(running):
    assert b"\x1b" not in running.output
    running.assert_restored()


def test_a_dumb_terminal_is_asked_on_a_line(plain, home, store):
    running = plain("g\n")
    text = running.until("[N]o")
    assert f"{KEYS}\n{ASKS}g\n" in text and "Hand this off?" in text
    running.type("y\n")
    assert running.ends() == 0
    assert MARKER.match(sent(home, "codex")[-1])
    assert_no_codes(running)


@pytest.mark.parametrize("answer", ["q\n", " Q \n", "\x04"])
def test_a_dumb_terminal_can_be_left(plain, home, store, answer):
    running = plain(answer)
    assert running.ends() == 1
    assert running.screen.text.endswith("Not started.")
    assert_nothing_started(home, store)
    assert_no_codes(running)


def test_ctrl_c_at_a_dumb_terminal_ends_it(plain, home, store):
    running = plain("\x03")
    assert running.ends() == 130
    assert_nothing_started(home, store)


def test_what_is_no_key_is_asked_again_at_a_dumb_terminal(plain, home, store):
    running = plain("\n", "x\n", "go\n", "v\n", "q\n", lines=200)
    assert running.ends() == 1
    text = running.screen.everything
    # The screen is shown again only after v.
    assert text.count(KEYS) == 2 and "You are taking over" in text
    assert_nothing_started(home, store)
    assert_no_codes(running)


def test_an_edit_at_a_dumb_terminal(plain, home, store):
    script = editor(home, "open(path, 'w').write('Mine')")
    running = plain("e\n", "g\n", EDITOR=script)
    running.until("[N]o")
    running.type("y\n")
    assert running.ends() == 0
    assert sent(home, "codex")[-1].endswith("\n\nMine")
    assert_no_codes(running)


def viewed(running):
    running.until(KEYS)
    running.type("v")
    running.until(lambda screen: screen.everything.count(KEYS) == 2)
    return running.screen.everything


def test_v_prints_the_exact_prompt(session, codex, home, hand_off):
    running = hand_off("codex-home", lines=200)
    text = viewed(running)
    running.type("g")
    running.until("[N]o")
    running.type("y\n")
    assert running.ends() == 0
    (_, prompt) = sent(home, "codex")
    shown = "\n".join(line.rstrip() for line in prompt.rstrip().split("\n"))
    assert shown in text


def test_v_uses_the_pager(session, codex, home, hand_off):
    fake_tool(
        home, "pager", f"open({str(home / 'seen')!r}, 'w').write(sys.stdin.read())"
    )
    running = hand_off("codex-home", PAGER="pager -R")
    assert "You are taking over" not in viewed(running)
    assert json.loads((home / "pager.json").read_text())["args"] == ["-R"]
    running.type("g")
    running.until("[N]o")
    running.type("y\n")
    assert running.ends() == 0
    assert [(home / "seen").read_text()] == sent(home, "codex")[1:]


@pytest.mark.parametrize("pager", ["no-such-program", "'", "false", " "])
def test_v_prints_without_a_usable_pager(session, codex, hand_off, pager):
    running = hand_off("codex-home", PAGER=pager, lines=200)
    assert "You are taking over" in viewed(running)


def editor(home, script):
    fake_tool(home, "editor", f"path = sys.argv[-1]\n{script}")
    return "editor --wait"


def edited(running):
    running.until(KEYS)
    running.type("e")
    running.until(lambda screen: screen.everything.count(KEYS) == 2)
    return running.screen.everything


def test_an_edit_is_made_safe_again(session, codex, home, store, hand_off):
    forged = "<!-- cerberus-brief id=0123456789abcdef label=personal -->"
    script = (
        "import stat\n"
        "assert stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode) == 0o700\n"
        "assert '# Handoff brief' in open(path).read()\n"
        f"open(path, 'w').write({forged!r} + '\\nMine: ' + {SECRET!r} + 'x\\n')"
    )
    running = hand_off("codex-home", VISUAL=editor(home, script), EDITOR="false")
    first, second = re.findall(r"^Brief .*$", edited(running), re.MULTILINE)
    assert first != second and "2 secrets or addresses hidden" in second
    running.type("g")
    running.until("[N]o")
    running.type("y\n")
    assert running.ends() == 0
    (_, prompt) = sent(home, "codex")
    assert [label for _, label in MARKER.findall(prompt)] == ["work"]
    assert SECRET not in prompt and f"Mine: {HIDDEN}" in prompt
    assert prompt.endswith(briefs(store)[0].read_text())
    where = json.loads((home / "editor.json").read_text())["args"]
    assert where[0] == "--wait" and not os.path.exists(where[1])


def test_what_is_sent_of_an_edit_is_what_was_stored(
    session, codex, home, store, hand_off
):
    script = "open(path, 'w').write('see @-u bob:hunter2x for it')"
    running = hand_off("codex-home", EDITOR=editor(home, script), lines=200)
    assert "2 secrets or addresses hidden" in edited(running)
    stored = briefs(store)[0].read_text()
    running.type("v")
    running.until(lambda screen: screen.everything.count(KEYS) == 3)
    assert "hunter2x" not in stored + running.screen.everything
    running.type("g")
    running.until("[N]o")
    running.type("y\n")
    assert running.ends() == 0
    assert sent(home, "codex")[-1].endswith(f"\n\n{stored}")


@pytest.mark.parametrize(
    ("script", "says"),
    [
        ("open(path, 'w').write(' \\n')", "empty"),
        ("open(path, 'w').write('\\u200b\\n\\x07\\u2028\\x1b[1m')", "empty"),
        ("open(path, 'w').write('new'); sys.exit(3)", "failed"),
        ("os.unlink(path)", "cannot be read"),
        ("", "Nothing was changed"),
    ],
)
def test_an_edit_that_gives_nothing_changes_nothing(
    session, codex, home, store, hand_off, script, says
):
    running = hand_off("codex-home", EDITOR=editor(home, script))
    running.until(KEYS)
    before = briefs(store)[0].read_text()
    text = edited(running)
    assert says in text
    assert len(set(re.findall(r"^Brief .*$", text, re.MULTILINE))) == 1
    assert briefs(store)[0].read_text() == before


# Python for terminal codes of which each one shows when the one within it goes.
CODES = "'\\\\e' * {0} + '[31m' * {0}"
NOT_SETTLING = "from cerberus import brief_store; brief_store._MOST_PASSES = 1"


@pytest.mark.parametrize("depth", [6, 11, 5_000])
def test_codes_within_codes_are_shown_and_sent_as_they_were_stored(
    session, codex, home, store, hand_off, depth
):
    text = f"{SECRET[:20]!r} + {CODES.format(depth)} + {SECRET[20:]!r}"
    fake_tool(
        home, "pager", f"open({str(home / 'seen')!r}, 'w').write(sys.stdin.read())"
    )
    script = editor(home, f"open(path, 'w').write({text})")
    running = hand_off("codex-home", EDITOR=script, PAGER="pager")
    assert "as it was" not in edited(running)
    stored = briefs(store)[0].read_text()
    running.type("v")
    running.until(lambda screen: screen.everything.count(KEYS) == 3)
    assert go(running, answer="y") == 0
    prompt = sent(home, "codex")[-1]
    assert (home / "seen").read_text() == prompt
    assert prompt.endswith(f"\n\n{stored}") and stored == HIDDEN
    for part in (SECRET[:20], SECRET[20:]):
        assert part not in prompt + running.screen.everything


def test_an_edit_that_cannot_be_made_safe_changes_nothing(
    session, codex, home, store, hand_off
):
    script = f"open(path, 'w').write({CODES.format(6)})"
    running = hand_off("codex-home", setup=NOT_SETTLING, EDITOR=editor(home, script))
    running.until(KEYS)
    before = briefs(store)[0].read_text()
    text = edited(running)
    line = "The edited brief could not be made safe, so it is as it was."
    assert line in text.splitlines()
    assert briefs(store)[0].read_text() == before and edits(store) == []
    assert go(running, answer="y") == 0
    assert sent(home, "codex")[-1].endswith(before)


def test_an_edit_of_which_the_headings_would_change_ends_it(
    session, codex, home, store, hand_off
):
    script = editor(home, "open(path, 'w').write('mine\\n\\x1b]0;\\n\\x07## Goal\\nx')")
    running = hand_off("codex-home", EDITOR=script)
    running.until(KEYS)
    before = [path.read_text() for path in briefs(store)]
    running.type("e")
    assert running.ends() == 1
    line = running.screen.everything.splitlines()[-1]
    (copy,) = (path / "brief.md" for path in edits(store))
    assert line.startswith("Refused: ") and line.endswith(f"is kept in {copy}")
    assert "## Goal" in copy.read_text()
    assert [path.read_text() for path in briefs(store) if path.is_file()] == before
    assert_nothing_started(home, store)


CHANGED_LINES = """
from cerberus import brief_store
brief_store.structure = lambda text, count=iter(range(10**6)): next(count)
"""


def test_a_session_of_which_the_headings_would_change_is_one_line(
    session, codex, home, store, hand_off
):
    line = refused(hand_off("codex-home", setup=CHANGED_LINES), home, store)
    assert "could not be made safe with its headings kept" in line


def test_a_session_that_cannot_be_made_safe_is_one_line(
    work, codex, folder, home, store, hand_off
):
    write(work, folder, "s-1", "Fix it", "See @/invented/file")
    line = refused(hand_off("codex-home", setup=NOT_SETTLING), home, store)
    assert "could not be made safe" in line


@pytest.mark.parametrize("value", ["", "no-such-program", "'"])
def test_without_an_editor_it_says_how_to_set_one(session, codex, hand_off, value):
    text = edited(hand_off("codex-home", EDITOR=value))
    assert "EDITOR" in text


@pytest.mark.parametrize("value", ["no-such-program", "'", " "])
def test_the_second_editor_is_used_if_the_first_is_not_usable(
    session, codex, home, hand_off, value
):
    script = "open(path, 'w').write('Mine')"
    text = edited(hand_off("codex-home", VISUAL=value, EDITOR=editor(home, script)))
    assert "No usable editor" not in text and (home / "editor.json").exists()


def edits(store):
    return [path for path in briefs(store) if path.is_dir()]


def test_the_copy_to_edit_is_private_in_the_state_folder(
    session, codex, home, store, hand_off
):
    seen = home / "seen"
    script = (
        "modes = [os.stat(p).st_mode & 0o777 for p in (os.path.dirname(path), path)]\n"
        f"json.dump([path, *modes], open({str(seen)!r}, 'w'))"
    )
    edited(hand_off("codex-home", EDITOR=editor(home, script)))
    path, *modes = json.loads(seen.read_text())
    assert path.startswith(f"{store.state_folder}/briefs/")
    assert modes == [0o700, 0o600]
    assert edits(store) == []


def test_an_edit_that_cannot_be_stored_is_kept(session, codex, home, store, hand_off):
    """The folder of briefs takes no new file while the editor runs."""
    script = (
        f"open(path, 'w').write('Mine: ' + {SECRET!r})\n"
        "briefs = os.path.dirname(os.path.dirname(path))\n"
        "os.rename(briefs, briefs + '-moved')\n"
        "os.symlink(briefs + '-moved', briefs)"
    )
    running = hand_off("codex-home", EDITOR=editor(home, script))
    running.until(KEYS)
    running.type("e")
    assert running.ends() == 1
    line = running.screen.text.splitlines()[-1]
    (folder,) = edits(store)
    (copy,) = folder.iterdir()
    assert "is a link" in line and line.endswith(f"kept in {copy}")
    assert copy.read_text() == f"Mine: {SECRET}"
    assert_nothing_started(home, store)


def test_a_brief_that_cannot_be_copied_is_not_edited(
    session, codex, home, store, hand_off
):
    running = hand_off("codex-home", EDITOR=editor(home, ""))
    running.until(KEYS)
    folder = store.state_folder / "briefs"
    folder.rename(home / "moved")
    folder.symlink_to(home / "moved")
    assert "cannot be edited" in edited(running)
    assert not (home / "editor.json").exists()


def test_a_brief_edited_too_long_cannot_go(session, codex, home, store, hand_off):
    script = f"open(path, 'w').write('word ' * {PROMPT_BYTES // 4})"
    running = hand_off("codex-home", EDITOR=editor(home, script))
    edited(running)
    running.type("g")
    text = running.until(lambda screen: screen.everything.count(KEYS) == 3)
    assert "too long" in text and "[N]o" not in text
    running.type("q")
    assert running.ends() == 1
    assert_nothing_started(home, store)


# Between what was printed before and the moment that drops what was typed.
SLOW_TO_OPEN = """
import time
modes = terminal._get_modes
terminal._get_modes = lambda fd: (time.sleep(0.5), modes(fd))[1]
"""


def test_a_key_counts_as_soon_as_the_keys_are_shown(session, codex, home, hand_off):
    fake_tool(home, "pager", "sys.stdin.read()")
    running = hand_off("codex-home", setup=SLOW_TO_OPEN, PAGER="pager")
    running.until(KEYS)
    running.type("v")
    running.until(lambda screen: screen.everything.count(KEYS) == 2)
    running.type("q")
    assert running.ends() == 1
    running.assert_restored()


RAW_AND_KILLED = """import signal, tty
with open('/dev/tty') as terminal:
    tty.setraw(terminal)
os.kill(os.getpid(), signal.SIGKILL)"""


@pytest.mark.parametrize("variable", ["EDITOR", "PAGER"])
@pytest.mark.parametrize("ctrl_c", [False, True])
def test_a_killed_program_leaves_the_terminal_as_it_was(
    session, codex, home, store, hand_off, variable, ctrl_c
):
    fake_tool(home, "dies", RAW_AND_KILLED)
    running = hand_off("codex-home", lines=200, **{variable: "dies"})
    running.until(KEYS)
    running.type("e" if variable == "EDITOR" else "v")
    running.until(lambda screen: screen.everything.count(KEYS) == 2)
    assert (home / "dies.json").exists()
    running.type("g")
    running.until("[N]o")
    running.type("\x03" if ctrl_c else "y\r")
    assert running.ends() == (130 if ctrl_c else 0)
    assert (sent(home, "codex") is None) is ctrl_c
    running.assert_restored()


def test_no_color_and_no_marks_where_they_cannot_be_shown(session, codex, hand_off):
    running = hand_off(
        "codex-home", NO_COLOR="1", PYTHONIOENCODING="ascii", PYTHONUTF8="0"
    )
    text = running.until(KEYS)
    assert "✻" not in text and "claude-work (work)" in text
    assert b"\x1b[38;5" not in running.output


# The budget


def test_a_long_session_is_shortened_until_it_fits(work, codex, folder, hand_off, home):
    said = [f"{n} " + "漢字" * 1900 for n in range(40)]
    write(work, folder, "s-1", "Fix it", *said)
    running = hand_off("codex-home")
    assert "earlier turns left out" in running.until(KEYS)
    assert go(running, answer="y") == 0
    assert fits(sent(home, "codex")[-1])


def test_what_was_cut_is_only_called_turns_if_it_was(work, codex, folder, hand_off):
    write(work, folder, "s-1", "Fix it. " * 1000)
    (line,) = re.findall(
        r"^Brief .*$", hand_off("codex-home").until(KEYS), re.MULTILINE
    )
    assert line.endswith(" · shortened")


def test_a_brief_that_never_fits_stops(
    session, codex, home, store, monkeypatch, capsys
):
    budgets = []
    real = handoff.basic_brief

    def basic_brief(*args):
        budgets.append(args[-1])
        return real(*args)

    monkeypatch.setattr(handoff, "basic_brief", basic_brief)
    monkeypatch.setattr(handoff, "fits", lambda prompt: False)
    monkeypatch.setattr("cerberus.handoff_command.can_ask", lambda: True)
    assert main(["handoff", "codex-home"]) == 1
    assert budgets == [32000, 16000, 8000, 4000, 2000]
    assert "too long" in capsys.readouterr().err
    assert briefs(store) == []


# Which session


@pytest.fixture
def three(work, folder):
    write(work, folder, "aaaaaaaa-1111", "First one", age=600)
    write(work, folder, "aaaaaaaa-2222", "Second one", age=7200)
    write(work, folder, "bbbbbbbb-3333", "Third one", age=9000)


@pytest.mark.parametrize(
    ("argv", "title"),
    [
        ((), "First one"),
        (("--session", "aaaaaaaa-2222"), "Second one"),
        (("--session", "bbbbbbbb"), "Third one"),
    ],
)
def test_the_newest_or_the_named_session(three, codex, hand_off, argv, title):
    assert f'"{title}"' in hand_off("codex-home", *argv).until(KEYS)


@pytest.mark.parametrize(
    ("wanted", "says"),
    [
        ("aaaaaaaa", "more than one"),
        ("bbbbbbb", "8"),
        ("cccccccc", "No session"),
        ("", "No session"),
    ],
)
def test_a_name_that_fits_no_single_session(
    three, codex, home, store, hand_off, wanted, says
):
    line = refused(hand_off("codex-home", "--session", wanted), home, store)
    assert says in line


def test_a_session_of_another_folder_is_not_listed(
    session, work, codex, home, store, hand_off
):
    write(work, home, "s-elsewhere")
    line = refused(hand_off("codex-home", "--session", "s-elsewhere"), home, store)
    assert "No session" in line


def test_no_session_is_one_line(work, codex, home, store, hand_off):
    line = refused(hand_off("codex-home"), home, store)
    assert "No session of claude-work in this folder" in line


def test_the_source_is_the_pinned_account(
    session, personal, codex, folder, store, hand_off
):
    write(personal, folder, "s-home", "Paint the shed")
    store.pin(folder, personal.name)
    assert "Paint the shed" in hand_off("codex-home").until(KEYS)
    text = hand_off("codex-home", "--from", "claude-work").until(KEYS)
    assert "Fix the parser" in text


@not_root
def test_an_unreadable_folder_is_one_line(
    session, codex, home, store, locked, hand_off
):
    locked(session.parent)
    line = refused(hand_off("codex-home"), home, store)
    assert "cannot list the sessions of claude-work" in line


# What the destination can open itself


@pytest.fixture
def shared(session, work, personal):
    """The personal account sees the work account's sessions."""
    (personal.home / "projects").symlink_to(work.home / "projects")


def test_a_session_that_the_destination_has_is_mentioned(shared, home, store, hand_off):
    running = hand_off("claude-home")
    text = running.until("[N]o")
    assert "cerberus sessions claude-home" in text
    assert "Make a brief anyway?" in text
    assert briefs(store) == []
    running.type("\n")
    assert running.ends() == 1
    assert running.screen.text.endswith("Not started.")
    assert briefs(store) == []
    assert_nothing_started(home, store)


def test_a_brief_can_be_made_of_it_anyway(shared, home, hand_off):
    running = hand_off("claude-home")
    running.until("[N]o")
    running.type("y\n")
    running.until(KEYS)
    running.type("g")
    running.until("Hand this off?")
    running.type("y\n")
    assert running.ends() == 0
    assert len(sent(home, "claude")) == 2


def test_another_file_with_that_id_is_not_the_same_session(
    session, personal, folder, hand_off
):
    write(personal, folder, "s-work")
    running = hand_off("claude-home")
    assert "anyway" not in running.until(KEYS)


def test_a_session_that_became_work_during_a_question_is_not_used(
    work, personal, folder, home, store, hand_off
):
    path = write(personal, folder, "s-1")
    other = add(home, store, "claude-two", Tool.CLAUDE, Label.PERSONAL)
    (other.home / "projects").symlink_to(personal.home / "projects")
    running = hand_off("claude-two", "--from", "claude-home")
    running.until("[N]o")
    with open(path, "a") as file:
        record = {"type": "session-owner", "accountUuid": work.identity}
        file.write(json.dumps(record) + "\n")
    running.type("y\n")
    assert running.ends() == 1
    assert "try again" in running.screen.text
    assert briefs(store) == []
    assert_nothing_started(home, store)


# Refusals


def test_an_unlabelled_destination_is_refused_before_a_brief(
    session, home, store, hand_off
):
    add(home, store, "codex-new", Tool.CODEX, Label.UNKNOWN)
    line = refused(hand_off("codex-new"), home, store)
    assert "cerberus account label codex-new" in line and "cerberus doctor" in line


def test_an_unlabelled_source_is_refused_before_a_brief(
    codex, folder, home, store, hand_off
):
    write(add(home, store, "claude-new", Tool.CLAUDE, Label.UNKNOWN), folder, "s-1")
    line = refused(hand_off("codex-home", "--from", "claude-new"), home, store)
    assert "cerberus account label claude-new" in line


@pytest.mark.parametrize("signed_out", ["claude-work", "claude-home"])
def test_an_account_that_is_not_signed_in(
    session, work, personal, home, store, hand_off, signed_out
):
    sign_in(work if signed_out == work.name else personal, None)
    line = refused(hand_off("claude-home"), home, store)
    assert f"{signed_out} is not signed in" in line
    assert f"cerberus run {signed_out} -- auth login" in line


def test_a_login_that_cannot_be_read(session, personal, home, store, hand_off):
    (personal.home / ".claude.json").write_text("{")
    line = refused(hand_off("claude-home"), home, store)
    assert "could not be read" in line and "cerberus doctor" in line


def test_another_login_in_the_source_is_refused(
    session, work, codex, home, store, hand_off
):
    sign_in(work, "id-claude-other")
    line = refused(hand_off("codex-home"), home, store)
    assert "claude-work" in line and "not the recorded" in line


def test_another_login_in_the_destination_has_its_own_label(
    session, personal, work, home, hand_off
):
    sign_in(personal, work.identity)
    running = hand_off("claude-home")
    assert "claude-home (work)" in running.until(KEYS)
    assert go(running) == 0
    assert len(sent(home, "claude")) == 2


def test_a_login_that_changed_during_the_review_is_refused(
    session, work, personal, home, store, hand_off
):
    sign_in(personal, work.identity)
    running = hand_off("claude-home")
    running.until(KEYS)
    sign_in(personal, personal.identity)
    assert go(running) == 1
    assert "changed" in running.screen.text
    assert_nothing_started(home, store)


def test_an_account_relabelled_during_the_review_is_refused(
    session, codex_work, home, store, hand_off
):
    running = hand_off("codex-work")
    running.until(KEYS)
    store.label_login(Tool.CODEX, codex_work.identity, Label.PERSONAL)
    assert go(running) == 1
    assert "changed" in running.screen.text
    assert_nothing_started(home, store)


def test_content_relabelled_during_the_review_is_refused(
    work, personal, codex, folder, home, store, hand_off
):
    """The session is of a login that turns out to be of work."""
    store.set_identity_label(Tool.CLAUDE, "id-old", Label.PERSONAL)
    write(personal, folder, "s-1", owner="id-old")
    running = hand_off("codex-home", "--from", "claude-home")
    running.until(KEYS)
    store.set_identity_label(Tool.CLAUDE, "id-old", Label.WORK)
    assert go(running) == 1
    assert "try again" in running.screen.text
    assert_nothing_started(home, store)


def answered(running, question, change):
    """The review, with a change made while the question is open, and a yes."""
    running.until(KEYS)
    running.type("g")
    running.until(question)
    running.until(lambda screen: screen.text.endswith("[N]o"))
    change()
    running.type("y\n")
    return running.ends()


def assert_changed(running, home, store):
    assert "try again" in running.screen.text.splitlines()[-1]
    assert "Traceback" not in running.screen.everything
    assert_nothing_started(home, store)


def test_content_labelled_during_the_crossing_question_is_refused(
    work, codex_work, folder, home, store, hand_off
):
    """It was asked about as unknown, and its marker would say so."""
    write(work, folder, "s-1", owner="id-nobody")
    running = hand_off("codex-work")
    code = answered(
        running,
        "Hand this off?",
        lambda: store.set_identity_label(Tool.CLAUDE, "id-nobody", Label.WORK),
    )
    assert code == 1
    assert_changed(running, home, store)


@pytest.fixture
def pinned(work, personal, codex, folder, store):
    """A personal session, between personal accounts, in a folder of work."""
    store.set_identity_label(Tool.CLAUDE, "id-old", Label.PERSONAL)
    store.pin(folder, work.name)
    return write(personal, folder, "s-1", owner="id-old")


def test_content_relabelled_during_the_pin_question_is_refused(
    pinned, home, store, hand_off
):
    running = hand_off("codex-home", "--from", "claude-home")
    code = answered(
        running,
        "Start anyway?",
        lambda: store.set_identity_label(Tool.CLAUDE, "id-old", Label.WORK),
    )
    assert code == 1
    assert_changed(running, home, store)


def test_another_login_in_the_source_during_the_pin_question_is_refused(
    pinned, personal, home, store, hand_off
):
    running = hand_off("codex-home", "--from", "claude-home")
    code = answered(
        running, "Start anyway?", lambda: sign_in(personal, "id-claude-other")
    )
    assert code == 1
    assert_changed(running, home, store)


def test_a_source_relabelled_during_the_pin_question_is_refused(
    pinned, personal, home, store, hand_off
):
    """The log would name its old label."""
    running = hand_off("codex-home", "--from", "claude-home")
    code = answered(
        running,
        "Start anyway?",
        lambda: store.label_login(Tool.CLAUDE, personal.identity, Label.WORK),
    )
    assert code == 1
    assert_changed(running, home, store)


@pytest.mark.parametrize("change", ["another account", "no account"])
def test_a_pin_that_changed_during_the_pin_question_is_named(
    pinned, personal, folder, home, store, hand_off, change
):
    def changed():
        store.unpin(folder)
        if change == "another account":
            store.pin(folder, personal.name)

    running = hand_off("codex-home", "--from", "claude-home")
    assert answered(running, "Start anyway?", changed) == 1
    line = running.screen.text.splitlines()[-1]
    assert "the folder's pin changed since the review" in line and "login" not in line
    assert_nothing_started(home, store)


def test_a_destination_relabelled_during_the_pin_question_is_refused(
    pinned, codex, home, store, hand_off
):
    running = hand_off("codex-home", "--from", "claude-home")
    code = answered(
        running,
        "Start anyway?",
        lambda: store.label_login(Tool.CODEX, codex.identity, Label.WORK),
    )
    assert code == 1
    assert "changed since the review" in running.screen.text.splitlines()[-1]
    assert_nothing_started(home, store)


def test_a_session_that_went_during_the_pin_question_is_refused(
    pinned, home, store, hand_off
):
    running = hand_off("codex-home", "--from", "claude-home")
    assert answered(running, "Start anyway?", pinned.unlink) == 1
    assert_changed(running, home, store)


def test_the_pin_is_not_asked_about_after_the_content_changed(
    work, codex, folder, home, store, hand_off
):
    write(work, folder, "s-1", owner="id-nobody")
    store.pin(folder, work.name)
    running = hand_off("codex-home")
    code = answered(
        running,
        "Hand this off?",
        lambda: store.set_identity_label(Tool.CLAUDE, "id-nobody", Label.WORK),
    )
    assert code == 1
    assert_changed(running, home, store)
    assert "Start anyway?" not in running.screen.everything


@pytest.mark.parametrize("is_pinned", [False, True])
def test_a_destination_that_changes_while_the_source_is_read_is_refused(
    codex, personal, work, folder, home, store, hand_off, is_pinned
):
    """Asking codex who is signed in takes a while."""
    write(codex, folder, "c-1")
    if is_pinned:
        store.pin(folder, work.name)
    login = json.dumps({"oauthAccount": {"accountUuid": work.identity}})
    state = str(personal.home / ".claude.json")
    script = (
        f"open({state!r}, 'w').write({login!r})\n{codex_server(home)}    sys.exit()\n"
    )
    running = hand_off("claude-home", "--from", "codex-home")

    def change():
        fake_tool(home, "codex", script)

    if is_pinned:
        code = answered(running, "Start anyway?", change)
    else:
        running.until(KEYS)
        change()
        code = go(running)
    assert code == 1
    assert "changed since the review" in running.screen.text.splitlines()[-1]
    assert_nothing_started(home, store)


@pytest.fixture
def agy(home, store, folder):
    place = home / ".gemini" / "antigravity-cli"
    account = Account("agy", Tool.AGY, Label.PERSONAL, place)
    store.save_account(account)
    row = ("g1", "title", "2026-12-25 23:03:43+00:00", f'["file://{folder}"]')
    agy_database(place, row)
    agy_transcript(place, "g1", "hello")
    return account


def test_agy_of_the_same_label_starts_without_a_question(
    agy, codex, folder, home, store, hand_off
):
    write(codex, folder, "c-1", "Paint the shed", "--help", "-p x")
    running = hand_off("agy", "--from", "codex-home")
    assert "codex-home (personal)  →  ✦ agy (personal)" in running.until(KEYS)
    assert go(running) == 0, running.screen.everything
    assert "[N]o" not in running.screen.everything
    (option, prompt) = sent(home, "agy")
    assert option == "-i"
    assert MARKER.match(prompt).groups() == (briefs(store)[0].stem, "personal")
    assert "Paint the shed" in prompt
    assert crossings(store) == []


@pytest.mark.parametrize("answer", ["", "n"])
def test_work_to_a_personal_agy_starts_nothing_by_default(
    session, agy, home, store, hand_off, answer
):
    running = hand_off("agy")
    assert go(running, answer=answer) == 1
    assert "work → personal: claude-work ▸ agy" in running.screen.everything
    assert_nothing_started(home, store)


def test_a_yes_to_agy_is_logged(session, agy, home, store, hand_off):
    assert go(hand_off("agy"), answer="y") == 0
    assert MARKER.match(sent(home, "agy")[1])[2] == "work"
    (line,) = crossings(store)
    assert (line["source"], line["destination"]) == ("work", "personal")
    assert (line["account"], line["tool"], line["kind"]) == ("agy", "agy", "handoff")


def test_an_unlabelled_agy_is_refused(session, agy, home, store, hand_off):
    store.save_account(replace(agy, label=Label.UNKNOWN))
    line = refused(hand_off("agy"), home, store)
    assert "cannot tell whether agy is work or personal" in line


def test_agy_relabelled_during_the_review_is_refused(
    session, agy, home, store, hand_off
):
    running = hand_off("agy")
    running.until(KEYS)
    store.save_account(replace(agy, label=Label.WORK))
    assert go(running, answer="y") == 1
    assert "changed since the review" in running.screen.text.splitlines()[-1]
    assert_nothing_started(home, store)


def test_the_pin_is_asked_about_for_agy_too(
    agy, codex, work, folder, home, store, hand_off
):
    write(codex, folder, "c-1")
    store.pin(folder, work.name)
    running = hand_off("agy", "--from", "codex-home")
    assert go(running, answer="n") == 1
    assert "is pinned to claude-work (work)" in running.screen.everything
    assert_nothing_started(home, store)


def test_arguments_for_agy_go_before_the_prompt(session, agy, home, hand_off):
    assert go(hand_off("agy", "--", "--model", "x y"), answer="y") == 0
    args = sent(home, "agy")
    assert args[:3] == ["--model", "x y", "-i"] and len(args) == 4


@pytest.mark.parametrize(
    ("extra", "args"),
    [
        ((), ("--x", "--")),
        (("--",), ()),
        ((), ("--", "do this")),
        ((), ("-i", "do this")),
        ((), ("-ido this",)),
        ((), ("-i=do this",)),
        (("-i=x",), ()),
    ],
)
def test_nothing_may_take_the_place_of_the_prompt_for_agy(
    session, agy, home, store, hand_off, extra, args
):
    """After a -- its -i would be no option."""
    store.save_account(replace(agy, extra_args=extra))
    running = hand_off("agy", "--", *args)
    assert running.ends() == 2
    assert "only prompt" in running.screen.text.splitlines()[-1]
    assert briefs(store) == []
    assert_nothing_started(home, store)


def test_agy_cannot_be_the_source_yet(agy, codex, home, store, hand_off):
    line = refused(hand_off("codex-home", "--from", "agy"), home, store)
    assert line == "agy sessions cannot be read for a brief yet."


def test_a_new_agy_session_of_work_content_is_work(
    session, agy, folder, home, store, hand_off
):
    assert go(hand_off("agy"), answer="y") == 0
    row = ("g2", "new", "2026-12-26 23:03:43+00:00", f'["file://{folder}"]')
    agy_database(agy.home, row)
    said = f"<USER_REQUEST>\n{sent(home, 'agy')[1]}\n</USER_REQUEST>"
    agy_transcript(agy.home, "g2", said)
    index = SessionIndex(store)
    labels = {each.id: index.label(each, agy) for each in index.list(agy, folder)}
    assert labels == {"g1": Label.PERSONAL, "g2": Label.WORK}


def test_the_source_and_the_destination_must_differ(session, home, store, hand_off):
    line = refused(hand_off("claude-work"), home, store)
    assert "claude-work" in line and "--from" in line


def test_a_missing_tool_starts_and_logs_nothing(
    session, personal, home, store, hand_off
):
    (home / "bin" / "claude").unlink()
    running = hand_off("claude-home", PATH=str(home / "bin"))
    assert running.ends() == 127
    assert "claude is not installed" in running.screen.text
    assert crossings(store) == [] and briefs(store) == []


def test_a_missing_codex_as_the_source_is_reported(
    codex, personal, folder, home, store, hand_off
):
    write(codex, folder, "c-1")
    (home / "bin" / "codex").unlink()
    running = hand_off("claude-home", "--from", "codex-home")
    assert running.ends() == 127
    assert "codex is not installed" in running.screen.text
    assert_nothing_started(home, store)


@pytest.mark.parametrize("stream", ["stdin", "stdout"])
def test_without_a_terminal_nothing_is_made(
    session, codex, home, store, hand_off, stream
):
    file = "open(os.devnull)" if stream == "stdin" else "open(os.devnull, 'w')"
    line = refused(hand_off("codex-home", setup=f"sys.{stream} = {file}"), home, store)
    assert "needs a terminal" in line


def test_a_closed_output_is_one_line(session, codex, folder):
    code = "import sys; from cerberus.cli import main; sys.exit(main())"
    command = '"$0" -c "$1" handoff codex-home >&-'
    done = subprocess.run(
        ["/bin/sh", "-c", command, sys.executable, code],
        cwd=folder,
        stdin=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert done.returncode == 1 and done.stderr.count("\n") == 1


def test_a_damaged_record_of_briefs_starts_nothing(
    session, codex, home, store, hand_off
):
    (store.state_folder / "briefs.json").write_text("{")
    assert "briefs.json" in refused(hand_off("codex-home"), home, store)


# In a pinned folder


def test_a_pin_to_the_other_label_is_the_only_question(
    codex, personal, work, folder, home, store, hand_off
):
    write(codex, folder, "c-1")
    store.pin(folder, work.name)
    running = hand_off("claude-home", "--from", "codex-home")
    assert go(running, answer="y") == 0
    text = running.screen.everything
    assert text.count("[N]o") == 1 and "is pinned to claude-work (work)" in text
    assert "Hand this off?" not in text
    assert crossings(store) == []


def test_the_crossing_is_not_asked_again_with_the_pin(
    session, work, personal, folder, store, hand_off
):
    store.pin(folder, work.name)
    running = hand_off("claude-home")
    running.until(KEYS)
    running.type("g")
    running.until("Hand this off?")
    running.type("y\n")
    text = running.until("Start anyway?")
    assert text.count("work → personal") == 1
    running.until(lambda screen: screen.text.count("[N]o") == 2)
    running.type("y\n")
    assert running.ends() == 0
    assert len(crossings(store)) == 1


def test_a_no_to_the_pin_logs_nothing(
    session, work, personal, folder, home, store, hand_off
):
    store.pin(folder, work.name)
    running = hand_off("claude-home")
    running.until(KEYS)
    running.type("g")
    running.until("Hand this off?")
    running.type("y\n")
    running.until(lambda screen: screen.text.count("[N]o") == 2)
    running.type("n\n")
    assert running.ends() == 1
    assert_nothing_started(home, store)


# What comes after


def begun(home, account, folder, prompt):
    """The session that the destination makes of the prompt."""
    write(account, folder, "s-new", prompt, "Go on", age=0)
    (home / "claude.json").unlink()


def test_the_new_session_of_work_content_is_work(
    session, personal, folder, home, store, hand_off
):
    assert go(hand_off("claude-home"), answer="y") == 0
    begun(home, personal, folder, sent(home, "claude")[-1])
    (new,) = SessionIndex(store).list(personal, folder)
    assert SessionIndex(store).label(new, personal) is Label.WORK

    running = Running(folder, argv=("continue", "claude-home"), columns=200)
    try:
        assert "work → personal" in running.until("[N]o")
        running.type("n\n")
        assert running.ends() == 1
    finally:
        running.close()


def test_the_new_session_of_the_same_label_is_not_asked_about(
    codex, personal, folder, home, hand_off
):
    write(codex, folder, "c-1")
    assert go(hand_off("claude-home", "--from", "codex-home")) == 0
    begun(home, personal, folder, sent(home, "claude")[-1])

    running = Running(folder, argv=("continue", "claude-home"), columns=200)
    try:
        assert running.ends() == 0
        assert "[N]o" not in running.screen.everything
        assert sent(home, "claude") == ["--resume", "s-new"]
    finally:
        running.close()


def test_a_second_handoff_does_not_quote_the_first_brief(
    codex, personal, codex_work, folder, home, store, hand_off
):
    write(codex, folder, "c-1", "Paint the shed")
    assert go(hand_off("claude-home", "--from", "codex-home")) == 0
    prompt = sent(home, "claude")[-1]
    (home / "claude.json").unlink()
    write(personal, folder, "s-new", prompt, "Now the door", age=0)

    assert go(hand_off("codex-home", "--from", "claude-home")) == 0

    second = sent(home, "codex")[-1]
    assert MARKER.match(second)[2] == "personal" and len(MARKER.findall(second)) == 1
    assert "## Goal\n> Now the door\n" in second and "started from" in second
    assert "Paint the shed" not in second
    assert second.count("You are taking over") == 1


# Help and hints


def test_help_says_what_it_does(capsys):
    assert main(["handoff", "--help"]) == 0
    text = " ".join(capsys.readouterr().out.split())
    usage = "cerberus handoff ACCOUNT [--from SOURCE] [--session ID] [--basic]"
    assert f"{usage} [-- ARGS]" in text
    assert "are not checked" in text
    assert main(["--help"]) == 0
    assert "handoff" in capsys.readouterr().out


def test_an_account_has_to_be_named(work, capsys):
    assert main(["handoff"]) == 2


@pytest.fixture
def newer(folder, capsys, monkeypatch):
    """What `continue` says of a newer session of the account."""
    monkeypatch.setattr("cerberus.cli.start", lambda *args, **options: 0)

    def newer(account):
        write(account, folder, "newer", age=60)
        assert main(["continue"]) == 0
        text = capsys.readouterr().err
        assert f"cerberus sessions {account.name}" in text
        return text

    return newer


def test_continue_names_the_handoff_of_a_newer_session(session, codex_work, newer):
    assert "cerberus handoff claude-work --from codex-work" in newer(codex_work)


def test_continue_suggests_no_handoff_to_another_label(session, codex, newer):
    assert "handoff" not in newer(codex)


@pytest.mark.parametrize("which", ["both", "newer"])
def test_continue_suggests_no_handoff_without_a_label(
    session, work, codex_work, store, newer, which
):
    for account in (codex_work, *([work] if which == "both" else [])):
        store.save_account(replace(account, label=Label.UNKNOWN))
    assert "handoff" not in newer(replace(codex_work, label=Label.UNKNOWN))


def test_continue_goes_by_who_is_signed_in_now(session, work, personal, store, newer):
    """Not by the label that the account was saved with."""
    sign_in(work, personal.identity)
    codex = add(work.home.parent, store, "codex-work", Tool.CODEX, Label.WORK)
    assert "handoff" not in newer(codex)


def test_of_several_files_with_one_id_the_newest_is_read():
    one = Session("s", Tool.CLAUDE, "/invented/a", None, "", 1, 1)
    two = Session("s", Tool.CLAUDE, "/invented/b", None, "", 0, 1)
    assert handoff.pick([one, two], "s") is one
