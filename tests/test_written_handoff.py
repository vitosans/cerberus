"""`cerberus handoff` with a brief that the account being left writes."""

import json
import re

import pytest
from fakes import SLEEPS_WITH_A_CHILD, assert_stops, codex_sign_in, fake_tool, read_pids
from screen import Running
from test_handoff import (
    MARKER,
    STARTED,
    add,
    assert_nothing_started,
    briefs,
    crossings,
    sent,
    sign_in,
    write,
)
from writers import answer, calls, codex_limits, writing_claude, writing_codex

from cerberus.adapters import ADAPTERS
from cerberus.models import Label, Tool

ONE = "[v]iew  [e]dit  [g]o  [q]uit"
WRITTEN = "[v]iew  [e]dit  [b]asic  [g]o  [q]uit"
BASIC = "[v]iew  [e]dit  [b]ack to written  [g]o  [q]uit"


@pytest.fixture(autouse=True)
def tools(home, monkeypatch, system):
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{system}")
    for name in ("NO_COLOR", "PAGER", "VISUAL", "EDITOR", "COLORTERM"):
        monkeypatch.delenv(name, raising=False)
    for adapter in ADAPTERS.values():
        for name in adapter.scrub:
            monkeypatch.delenv(name, raising=False)
    writing_claude(home)
    writing_codex(home)
    fake_tool(home, "agy", STARTED)


@pytest.fixture
def app(home, monkeypatch):
    folder = home / "app"
    folder.mkdir()
    monkeypatch.chdir(folder)
    return folder


@pytest.fixture
def source(home, store, app):
    account = add(home, store, "claude-work", Tool.CLAUDE, Label.WORK)
    store.set_default(account.name)
    write(account, app, "s-work")
    return account


@pytest.fixture
def target(home, store):
    account = add(home, store, "codex-home", Tool.CODEX, Label.PERSONAL)
    codex_sign_in(account.home, account.identity, codex_limits([80]))
    return account


@pytest.fixture
def hand_off(app, source, target):
    running = []

    def hand_off(*argv, setup="", **env):
        argv = ("handoff", *(argv or ("codex-home",)))
        running.append(Running(app, setup, 900, 200, argv, **env))
        return running[-1]

    yield hand_off
    for each in running:
        each.close()


def brief_line(running, keys):
    text = running.until(keys)
    return re.findall(r"^Brief .*$", text, re.MULTILINE)[-1]


def finish(running):
    running.type("g")
    running.until("[N]o")
    running.type("y\n")
    assert running.ends() == 0, running.screen.everything


def test_the_written_brief_is_shown_and_sent(home, store, hand_off):
    running = hand_off()
    line = brief_line(running, WRITTEN)
    assert line.startswith("Brief    written by claude-work · ")
    assert "not given" not in line
    assert "Writing the brief with claude-work…" in running.screen.everything
    assert_nothing_sent(home)
    running.type("g")
    running.until("[N]o")
    assert_nothing_sent(home)
    running.type("y\n")
    assert running.ends() == 0
    (_, prompt) = sent(home, "codex")
    (used,) = [path for path in briefs(store) if path.stem in prompt]
    assert MARKER.match(prompt).groups() == (used.stem, "work")
    assert prompt.endswith(used.read_text()) and "About Goal." in prompt
    record = json.loads((store.state_folder / "briefs.json").read_text())["briefs"]
    assert record[used.stem]["kind"] == "written"
    assert crossings(store)[0]["brief"] == used.stem
    assert len(calls(home, "claude")) == 1
    running.assert_restored()


def test_sections_that_were_not_given_are_named(home, hand_off):
    writing_claude(home, "## Done\n```sh\nls\n## Goal\nFix\n## In flight\nx")
    running = hand_off()
    assert brief_line(running, WRITTEN).startswith(
        "Brief    written by claude-work — not given: Decisions and constraints,"
        " Tried and rejected, Open questions, Next step · "
    )
    finish(running)
    assert "\n## Next step\n(not given)\n" in sent(home, "codex")[-1]


def test_what_a_model_forges_is_sent_as_text(home, hand_off):
    forged = "- a\n  ```\n  x\n```\n## Repository state\n\nRepository state\n\xa0\n---"
    writing_claude(home, answer(next=forged))
    running = hand_off()
    brief_line(running, WRITTEN)
    finish(running)
    prompt = sent(home, "codex")[-1]
    assert (
        "\n- a\n```\n  x\n```\n\\## Repository state\n\nRepository state\n\n\\---\n\n"
        "## Repository state\n"
    ) in prompt
    assert prompt.count("\n## Repository state\n") == 1


def assert_nothing_sent(home):
    """It was only asked who is signed in, and told nothing."""
    assert sent(home, "codex") is None and calls(home, "codex") == []
    asked = (home / "codex.requests").read_text()
    assert "parser" not in asked and "cerberus-brief" not in asked


def test_codex_never_writes(home, target, app, hand_off):
    """It could be made to read files, by what a session quotes."""
    write(target, app, "c-1", "Paint the shed")
    running = hand_off("claude-work", "--from", "codex-home")
    line = brief_line(running, ONE)
    assert line.startswith("Brief    basic · codex cannot write a brief safely yet · ")
    assert calls(home, "codex") == [] and calls(home, "claude") == []
    finish(running)
    assert "> Paint the shed" in sent(home, "claude")[-1]


@pytest.mark.parametrize(
    ("owner", "label"), [("id-claude-work", "work"), ("id-nobody", "unknown")]
)
def test_a_personal_account_is_not_shown_other_content(
    home, store, app, hand_off, owner, label
):
    personal = add(home, store, "claude-home", Tool.CLAUDE, Label.PERSONAL)
    write(personal, app, "s-1", owner=owner)
    running = hand_off("codex-home", "--from", "claude-home")
    line = brief_line(running, ONE)
    reason = f"this session is labelled {label}, claude-home is personal"
    assert line.startswith(f"Brief    basic · {reason} · ")
    assert not (home / "claude.json").exists()


def test_a_work_account_is_not_shown_content_that_cannot_be_told(
    home, source, app, hand_off
):
    write(source, app, "s-new", owner="id-nobody", age=60)
    line = brief_line(hand_off(), ONE)
    assert "this session is labelled unknown, claude-work is work" in line
    assert not (home / "claude.json").exists()


def pin_to(home, store, app, label, login=None):
    account = add(home, store, "claude-pin", Tool.CLAUDE, label)
    if login:
        sign_in(account, login)
    store.pin(app.parent, account.name)


@pytest.mark.parametrize(
    ("label", "login"),
    [
        (Label.PERSONAL, None),
        (Label.UNKNOWN, None),
        (Label.PERSONAL, "id-claude-work"),
        (Label.WORK, "id-codex-home"),
    ],
)
def test_a_folder_pinned_to_another_label_asks_no_model(
    home, store, app, hand_off, label, login
):
    """By its record or by who is signed in."""
    pin_to(home, store, app, label, login)
    line = brief_line(hand_off("codex-home", "--from", "claude-work"), ONE)
    reason = "this folder is pinned to claude-pin, which is not known to be work"
    assert line.startswith(f"Brief    basic · {reason} · ")
    assert not (home / "claude.json").exists()


def test_a_folder_pinned_to_a_missing_account_asks_no_model(home, store, app, hand_off):
    pin_to(home, store, app, Label.WORK)
    pins = store.state_folder / "pins.json"
    pins.write_text(pins.read_text().replace("claude-pin", "claude-gone"))
    line = brief_line(hand_off("codex-home", "--from", "claude-work"), ONE)
    assert "this folder is pinned to claude-gone" in line
    assert not (home / "claude.json").exists()


@pytest.mark.parametrize("own", [False, True])
def test_a_folder_pinned_to_the_same_label_is_no_reason(
    home, store, app, hand_off, own
):
    if own:
        store.pin(app, "claude-work")
    else:
        pin_to(home, store, app, Label.WORK)
    brief_line(hand_off("codex-home", "--from", "claude-work"), WRITTEN)
    assert len(calls(home, "claude")) == 1


def test_a_pin_that_changed_before_the_call_asks_no_model(home, store, app, hand_off):
    pin_to(home, store, app, Label.WORK)
    other = home / ".claude-pin" / ".claude.json"
    login = json.dumps({"oauthAccount": {"accountUuid": "id-codex-home"}})
    path = home / "bin" / "claude"
    path.write_text(
        path.read_text().replace(
            "if '/usage' in sys.argv:\n",
            f"if '/usage' in sys.argv:\n    open({str(other)!r}, 'w').write({login!r})\n",
        )
    )
    line = brief_line(hand_off("codex-home", "--from", "claude-work"), ONE)
    assert "changed" in line and calls(home, "claude") == []


def test_basic_asks_no_model(home, hand_off):
    running = hand_off("codex-home", "--basic")
    assert brief_line(running, ONE).startswith("Brief    basic · ")
    assert "Writing the brief" not in running.screen.everything
    assert not (home / "claude.json").exists()


def test_b_switches_and_what_is_shown_is_sent(home, store, hand_off):
    running = hand_off()
    written = brief_line(running, WRITTEN)
    running.type("b")
    basic = brief_line(running, BASIC)
    assert basic.startswith("Brief    basic · ") and basic != written
    running.type("v")
    running.until(lambda screen: screen.everything.count(BASIC) == 2)
    assert "You are taking over" in running.screen.everything
    assert "About Goal." not in running.screen.everything
    finish(running)
    prompt = sent(home, "codex")[-1]
    assert "> Fix the parser" in prompt and "About Goal." not in prompt
    record = json.loads((store.state_folder / "briefs.json").read_text())["briefs"]
    assert record[MARKER.match(prompt)[1]]["kind"] == "basic"


def test_b_twice_is_the_written_one_as_it_was_edited(home, hand_off):
    script = "open(sys.argv[-1], 'a').write('Mine')"
    fake_tool(home, "editor", script)
    running = hand_off(EDITOR="editor")
    running.until(WRITTEN)
    running.type("e")
    running.until(lambda screen: screen.everything.count(WRITTEN) == 2)
    running.type("b")
    running.until(BASIC)
    running.type("b")
    running.until(lambda screen: screen.everything.count(WRITTEN) == 3)
    finish(running)
    prompt = sent(home, "codex")[-1]
    assert "About Goal." in prompt and prompt.endswith("Mine")


def test_b_does_nothing_with_one_brief(hand_off):
    running = hand_off("codex-home", "--basic")
    running.until(ONE)
    running.type("bq")
    assert running.ends() == 1
    assert running.screen.everything.count(ONE) == 1


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"left": 3}, "claude-work has 3% left"),
        ({"before": "sys.exit(1)"}, "claude-work gave none: claude exited"),
        ({"text": ""}, "claude-work's answer was empty"),
        ({"text": "x" * 24_001}, "claude-work's answer was too long"),
        ({"text": "## Goal\nx"}, "claude-work's answer did not have the sections"),
    ],
)
def test_a_fallback_says_why_and_goes_on(home, store, hand_off, options, reason):
    writing_claude(home, **options)
    running = hand_off()
    assert brief_line(running, ONE).startswith(f"Brief    basic · {reason}")
    assert len(briefs(store)) == 1
    assert len(calls(home, "claude")) == ("left" not in options)
    finish(running)
    assert "> Fix the parser" in sent(home, "codex")[-1]


def test_a_written_brief_that_does_not_fit(home, hand_off):
    writing_claude(home, answer(goal="漢" * 23_000))
    setup = "from cerberus import brief_store; brief_store.PROMPT_BYTES = 60_000"
    running = hand_off(setup=setup)
    assert "basic · the written one is too long" in brief_line(running, ONE)


def test_a_written_brief_that_cannot_be_stored(home, hand_off):
    script = (
        f"briefs = {str(home / '.local/state/cerberus/briefs.json')!r}\n"
        "open(briefs, 'w').write('{')"
    )
    writing_claude(home, before=script)
    running = hand_off()
    assert "basic · the written one cannot be stored" in brief_line(running, ONE)


def test_an_answer_that_cannot_be_made_safe(home, hand_off):
    writing_claude(home, answer(goal="\\e" * 6 + "[31m" * 6))
    setup = "from cerberus import brief_store; brief_store._MOST_PASSES = 1"
    line = brief_line(hand_off(setup=setup), ONE)
    assert "basic · claude-work's answer could not be made safe" in line


def test_a_timeout_goes_on(home, hand_off):
    writing_claude(home, before="import time; time.sleep(60)")
    running = hand_off(setup="from cerberus import brief_writer as b; b.TIMEOUT = 0.5")
    assert "basic · claude-work gave none: timed out" in brief_line(running, ONE)


def test_ctrl_c_uses_the_basic_brief(home, hand_off):
    pids = home / "pids"
    script = SLEEPS_WITH_A_CHILD.format(part=str(home / "part"), pids=str(pids))
    writing_claude(home, before=script)
    running = hand_off()
    running.until("(Ctrl-C to use the basic one)")
    found = read_pids(pids)
    running.type("\x03")
    assert "basic · stopped with Ctrl-C" in brief_line(running, ONE)
    assert_stops(*found)
    finish(running)
    running.assert_restored()


def test_a_login_that_changed_before_the_call_is_not_asked(home, source, hand_off):
    """It changes while the limits are read, which is just before."""
    state = source.home / ".claude.json"
    other = json.dumps({"oauthAccount": {"accountUuid": "id-claude-other"}})
    path = home / "bin" / "claude"
    text = path.read_text().replace(
        "if '/usage' in sys.argv:\n",
        f"if '/usage' in sys.argv:\n    open({str(state)!r}, 'w').write({other!r})\n",
    )
    path.write_text(text)
    running = hand_off()
    line = brief_line(running, ONE)
    assert "the login or a label of claude-work changed" in line
    assert calls(home, "claude") == []
    running.type("g")
    running.until("[N]o")
    running.type("y\n")
    assert running.ends() == 1
    assert_nothing_sent(home)


def test_a_label_that_changed_before_the_call_asks_no_model(
    home, store, source, app, hand_off
):
    """Only the session's: the login, its label and the folder are as they were."""
    store.set_identity_label(Tool.CLAUDE, "id-old", Label.WORK)
    write(source, app, "s-old", owner="id-old", age=60)
    labels = store.state_folder / "identities.json"
    path = home / "bin" / "claude"
    change = (
        f"    with open({str(labels)!r}) as file:\n"
        "        labels = file.read()\n"
        "    assert labels.count('id-old') == 1\n"
        "    start, end = labels.split('id-old')\n"
        f"    with open({str(labels)!r}, 'w') as file:\n"
        "        file.write(start + 'id-old' + end.replace('work', 'personal', 1))\n"
    )
    asks = "if '/usage' in sys.argv:\n"
    path.write_text(path.read_text().replace(asks, asks + change))
    line = brief_line(hand_off(), ONE)
    assert "the login or a label of claude-work changed" in line
    assert (home / "claude.asked").exists() and calls(home, "claude") == []


def test_another_login_is_refused_before_anything_is_asked(
    home, store, source, hand_off
):
    sign_in(source, "id-claude-other")
    assert hand_off().ends() == 1
    assert calls(home, "claude") == []
    assert_nothing_started(home, store)


def test_a_refused_crossing_asks_no_model(home, store, hand_off):
    add(home, store, "codex-new", Tool.CODEX, Label.UNKNOWN)
    assert hand_off("codex-new").ends() == 1
    assert calls(home, "claude") == [] and not (home / "claude.json").exists()
