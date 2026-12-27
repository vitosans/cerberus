import io
import json
import os
import signal
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from fakes import FakeAdapter, fake_tool

from cerberus.adapters import ADAPTERS, NoAdapter, adapter_for
from cerberus.launch import Handoff, build, login_key, start
from cerberus.models import Account, Label, Session, Tool
from cerberus.policy import Decision


@pytest.fixture
def adapter(monkeypatch):
    fake = FakeAdapter()
    monkeypatch.setitem(ADAPTERS, Tool.CLAUDE, fake)
    return fake


@pytest.fixture(autouse=True)
def surroundings(home, monkeypatch, adapter):
    """A fake claude alone on PATH, and a working folder that is restored."""
    fake_tool(home, "claude")
    monkeypatch.setenv("PATH", str(home / "bin"))
    for name in adapter.scrub:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(home)


@pytest.fixture
def folder(home):
    path = home / "project"
    path.mkdir()
    return path


@pytest.fixture
def personal(home, store):
    account = Account(
        "claude-home", Tool.CLAUDE, Label.PERSONAL, home / ".claude", identity="id-2"
    )
    store.save_account(account)
    return account


@pytest.fixture
def session(home):
    return Session(
        "s-1", Tool.CLAUDE, home / "s-1.jsonl", None, "secret plan", updated=0, size=1
    )


class Exec:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __call__(self, file, argv, env):
        self.calls.append((file, argv, env, Path.cwd()))
        if self.error:
            raise self.error


class Ask:
    def __init__(self, answer=False):
        self.answer = answer
        self.calls = []

    def __call__(self, lines):
        self.calls.append(list(lines))
        return self.answer


def run(account, store, folder, *, args=(), answer=False, **kwargs):
    exec_, ask = Exec(), Ask(answer)
    code = start(account, args, folder, store, exec_=exec_, ask=ask, **kwargs)
    return code, exec_, ask


def crossings(home):
    log = home / ".local" / "state" / "cerberus" / "crossings.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_build_scrubs_and_reports(account):
    c = build(account, ["hi"], {"PATH": "/bin", "ANTHROPIC_API_KEY": "k"})
    assert "ANTHROPIC_API_KEY" not in c.env and c.removed == ("ANTHROPIC_API_KEY",)


def test_build_sets_the_account_over_an_inherited_value(account):
    environ = {"CLAUDE_CONFIG_DIR": "/elsewhere", "TERM": "xterm"}
    c = build(account, [], environ)
    assert c.env == {"CLAUDE_CONFIG_DIR": str(account.home), "TERM": "xterm"}
    assert c.removed == ("CLAUDE_CONFIG_DIR",)
    assert environ["CLAUDE_CONFIG_DIR"] == "/elsewhere"


def test_extra_args_come_before_user_args(account):
    c = build(replace(account, extra_args=("--x",)), ["-p", "hi"], {})
    assert c.argv == ("claude", "--x", "-p", "hi")


def test_unregistered_tool_raises_a_clear_error(monkeypatch):
    monkeypatch.delitem(ADAPTERS, Tool.CODEX, raising=False)
    with pytest.raises(NoAdapter, match="codex"):
        adapter_for(Tool.CODEX)


def test_start_replaces_process(home, account, store, folder):
    code, exec_, ask = run(account, store, folder, args=["hi"])
    assert code == 0 and ask.calls == []
    ((file, argv, env, cwd),) = exec_.calls
    assert file == str(home / "bin" / "claude")
    assert argv == ["claude", "hi"]
    assert env["CLAUDE_CONFIG_DIR"] == str(account.home)
    assert cwd == folder


def test_removed_names_are_printed_without_values(
    account, store, folder, monkeypatch, capsys
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "hunter2")
    run(account, store, folder)
    output = capsys.readouterr()
    assert "ANTHROPIC_API_KEY" in output.err
    assert "hunter2" not in output.out + output.err


def test_missing_tool_returns_127(account, store, folder, personal, home, capsys):
    (home / "bin" / "claude").unlink()
    store.pin(folder, personal.name)
    code, exec_, ask = run(account, store, folder, answer=True)
    assert (code, exec_.calls, ask.calls) == (127, [], [])
    assert capsys.readouterr().err == "claude is not installed or not on PATH\n"


def test_unusable_folder_returns_1(account, store, home, capsys):
    code, exec_, _ = run(account, store, home / "gone")
    assert (code, exec_.calls) == (1, [])
    assert capsys.readouterr().err.count("\n") == 1


def test_failed_exec_returns_126(account, store, folder, capsys):
    exec_ = Exec(OSError("exec format error"))
    assert start(account, [], folder, store, exec_=exec_, ask=Ask()) == 126
    error = capsys.readouterr().err
    assert "exec format error" in error and error.count("\n") == 1


def test_different_pin_asks_and_enter_refuses(account, store, folder, personal):
    store.pin(folder, personal.name)
    code, exec_, ask = run(account, store, folder)
    assert (code, exec_.calls, len(ask.calls)) == (1, [], 1)
    text = "\n".join(ask.calls[0])
    assert "work" in text and "personal" in text and str(folder) in text


def test_yes_to_a_pin_starts_without_consent_or_log(
    account, store, folder, personal, home, session
):
    store.pin(folder, personal.name)
    code, exec_, _ = run(
        account, store, folder, answer=True, resume=session, content=Label.WORK
    )
    assert code == 0 and len(exec_.calls) == 1
    assert not store.has_consent(session.id, account)
    assert crossings(home) == []


def test_same_label_pin_does_not_ask(account, store, folder, home):
    other = replace(account, name="claude-other", home=home / ".claude-other")
    store.save_account(other)
    store.pin(folder, other.name)
    code, _, ask = run(account, store, folder)
    assert code == 0 and ask.calls == []


def test_pin_to_a_removed_account_asks(account, store, folder):
    store.pin(folder, "gone")
    code, _, ask = run(account, store, folder)
    assert code == 1 and len(ask.calls) == 1


def test_pinned_label_follows_who_is_signed_in_there(
    account, store, folder, personal, adapter
):
    store.pin(folder, personal.name)
    store.set_identity_label(Tool.CLAUDE, "id-3", Label.WORK)
    adapter.identities[personal.name] = "id-3"
    code, _, ask = run(account, store, folder)
    assert code == 0 and ask.calls == []


def test_resume_crossing_asks_once_then_remembers_consent(
    account, store, folder, session
):
    crossing = {"resume": session, "content": Label.PERSONAL, "answer": True}
    code, exec_, ask = run(account, store, folder, **crossing)
    assert code == 0 and len(ask.calls) == 1
    assert exec_.calls[0][1] == ["claude", "--resume", "s-1"]
    text = "\n".join(ask.calls[0])
    assert "personal → work" in text and "secret plan" in text
    code, _, ask = run(account, store, folder, **crossing)
    assert code == 0 and ask.calls == []


def test_resume_args_sit_between_extra_and_user_args(account, store, folder, session):
    with_extra = replace(account, extra_args=("--x",))
    _, exec_, _ = run(
        with_extra,
        store,
        folder,
        args=["-p"],
        resume=session,
        content=Label.WORK,
    )
    assert exec_.calls[0][1] == ["claude", "--x", "--resume", "s-1", "-p"]


def test_refused_crossing_stores_nothing(account, store, folder, session, home):
    code, exec_, _ = run(account, store, folder, resume=session, content=Label.PERSONAL)
    assert (code, exec_.calls, crossings(home)) == (1, [], [])
    assert not store.has_consent(session.id, account)


def test_resume_without_a_content_label_asks(account, store, folder, session):
    code, _, ask = run(account, store, folder, resume=session)
    assert code == 1
    text = "\n".join(ask.calls[0])
    assert "Could not tell whether this session is work or personal" in text


def test_content_without_a_session_is_checked(account, store, folder, home):
    code, _, ask = run(account, store, folder, content=Label.PERSONAL, answer=True)
    assert code == 0 and len(ask.calls) == 1
    assert "session" not in crossings(home)[0]


def test_consent_does_not_survive_a_login_switch(
    account, store, folder, session, adapter
):
    store.add_consent(session.id, account)
    crossing = {"resume": session, "content": Label.PERSONAL}
    assert run(account, store, folder, **crossing)[2].calls == []
    store.set_identity_label(Tool.CLAUDE, "id-2", Label.WORK)
    adapter.identities[account.name] = "id-2"
    code, exec_, ask = run(account, store, folder, **crossing)
    assert (code, exec_.calls, len(ask.calls)) == (1, [], 1)


def test_unreadable_login_is_asked_about(account, store, folder, session, adapter):
    adapter.identities[account.name] = None
    code, _, ask = run(account, store, folder, resume=session, content=Label.WORK)
    assert code == 1
    text = "\n".join(ask.calls[0])
    assert f"could not tell whether account {account.name}" in text


def test_a_login_that_could_not_be_read_is_named_as_the_reason(
    account, store, folder, session, adapter
):
    adapter.identities[account.name] = ""
    _, _, ask = run(account, store, folder, resume=session, content=Label.WORK)
    text = "\n".join(ask.calls[0])
    assert f"The login of account {account.name} could not be read" in text
    assert "could not tell" not in text


def test_an_unreadable_login_is_named_for_a_pin_too(
    account, store, folder, personal, adapter
):
    store.pin(folder, personal.name)
    adapter.identities[account.name] = ""
    _, _, ask = run(account, store, folder)
    assert "could not be read" in ask.calls[0][0]


def test_a_no_says_that_nothing_was_started(account, store, folder, personal, capsys):
    store.pin(folder, personal.name)
    run(account, store, folder)
    assert capsys.readouterr().err == "Not started.\n"
    run(account, store, folder, answer=True)
    assert "Not started" not in capsys.readouterr().err


def test_a_declined_session_is_reported_with_the_label_now(
    account, store, folder, session, personal, adapter
):
    adapter.identities[account.name] = personal.identity
    store.set_identity_label(Tool.CLAUDE, personal.identity, Label.PERSONAL)
    declined = []
    given = {"resume": session, "content": Label.WORK, "declined": declined.append}
    run(account, store, folder, answer=True, **given)
    assert declined == []
    session = replace(session, id="s-2")
    run(account, store, folder, **{**given, "resume": session})
    assert declined == [Label.PERSONAL]


def test_a_declined_pin_is_no_declined_session(
    account, store, folder, session, personal
):
    store.pin(folder, personal.name)
    declined = []
    given = {"resume": session, "content": Label.WORK, "declined": declined.append}
    code, _, _ = run(account, store, folder, **given)
    assert code == 1 and declined == []


def test_pin_and_crossing_are_one_prompt(account, store, folder, personal, session):
    store.pin(folder, personal.name)
    _, _, ask = run(account, store, folder, resume=session, content=Label.PERSONAL)
    (lines,) = ask.calls
    assert any("personal → work" in line for line in lines)
    assert any("pinned" in line for line in lines)


def test_confirmed_crossing_is_logged_without_content(
    account, store, folder, session, home
):
    run(account, store, folder, resume=session, content=Label.PERSONAL, answer=True)
    (entry,) = crossings(home)
    assert entry.pop("time") and entry.pop("version")
    assert entry == {
        "source": "personal",
        "destination": "work",
        "account": "claude-work",
        "tool": "claude",
        "session": "s-1",
    }


def test_titles_and_paths_cannot_add_lines(account, store, home, personal, session):
    folder = home / "a\nwork → work"
    folder.mkdir()
    store.pin(folder, personal.name)
    hostile = replace(session, title="plan\nwork → work\u2028work → work")
    _, _, ask = run(account, store, folder, resume=hostile, content=Label.PERSONAL)
    (lines,) = ask.calls
    assert all("\n" not in line and "\u2028" not in line for line in lines)
    assert not any(line.startswith("work → work") for line in lines)


def test_real_exec_runs_the_tool_in_the_folder(home, account, folder):
    program = (
        "import sys; from pathlib import Path\n"
        "from fakes import FakeAdapter\n"
        "from cerberus.adapters import ADAPTERS\n"
        "from cerberus.launch import start\n"
        "from cerberus.models import Account, Label, Tool\n"
        "from cerberus.store import Store\n"
        "ADAPTERS[Tool.CLAUDE] = FakeAdapter()\n"
        "home, folder = map(Path, sys.argv[1:])\n"
        "account = Account('a', Tool.CLAUDE, Label.WORK, home / '.claude-work')\n"
        "sys.exit(start(account, ['hi'], folder, Store(home)))\n"
    )
    environ = {
        **os.environ,
        "ANTHROPIC_API_KEY": "k",
        "PWD": "/somewhere/else",
        "OLDPWD": "/somewhere/older",
        "PYTHONPATH": str(Path(__file__).parent),
    }
    done = subprocess.run(
        [sys.executable, "-c", program, str(home), str(folder)],
        check=False,
        env=environ,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    record = json.loads((home / "claude.json").read_text())
    assert record["args"] == ["hi"] and record["cwd"] == str(folder)
    assert record["env"]["CLAUDE_CONFIG_DIR"] == str(account.home)
    assert "ANTHROPIC_API_KEY" not in record["env"]
    assert record["env"]["PWD"] == str(folder.resolve())
    assert "OLDPWD" not in record["env"]


@pytest.mark.parametrize("error", [None, OSError("no")])
def test_the_tool_gets_the_usual_signals_back(account, store, folder, error):
    """Python ignores these, and an ignored signal stays so in the tool."""
    signals = (signal.SIGPIPE, signal.SIGXFSZ)
    before = [signal.getsignal(each) for each in signals]
    seen = []

    def exec_(*_args):
        seen.extend(signal.getsignal(each) for each in signals)
        if error:
            raise error

    start(account, [], folder, store, exec_=exec_)

    assert seen == [signal.SIG_DFL] * 2
    assert [signal.getsignal(each) for each in signals] == before


@pytest.mark.parametrize("policy", ["decide_resume", "decide_start"])
def test_a_policy_refusal_is_not_asked_about(
    account, store, folder, personal, session, home, monkeypatch, policy
):
    monkeypatch.setattr(f"cerberus.launch.{policy}", lambda *_: Decision.REFUSE)
    store.pin(folder, personal.name)
    code, exec_, ask = run(
        account, store, folder, resume=session, content=Label.WORK, answer=True
    )
    assert (code, exec_.calls, ask.calls, crossings(home)) == (1, [], [], [])
    assert not store.has_consent(session.id, account)


@pytest.mark.parametrize("switched", ["claude-work", "claude-home"])
def test_login_that_changes_during_the_question_refuses(
    account, store, folder, personal, session, home, adapter, capsys, switched
):
    store.pin(folder, personal.name)

    def switch(lines):
        adapter.identities[switched] = "id-9"
        return True

    exec_ = Exec()
    code = start(
        account,
        [],
        folder,
        store,
        resume=session,
        content=Label.PERSONAL,
        exec_=exec_,
        ask=switch,
    )
    assert (code, exec_.calls, crossings(home)) == (1, [], [])
    assert not store.has_consent(session.id, account)
    error = capsys.readouterr().err
    assert "login changed" in error and error.count("\n") == 1


def test_label_that_changes_during_the_question_refuses(
    account, store, folder, session, home, adapter
):
    adapter.identities[account.name] = "id-2"
    store.set_identity_label(Tool.CLAUDE, "id-2", Label.PERSONAL)

    def relabel(lines):
        store.set_identity_label(Tool.CLAUDE, "id-2", Label.UNKNOWN)
        return True

    exec_ = Exec()
    code = start(
        account,
        [],
        folder,
        store,
        resume=session,
        content=Label.WORK,
        exec_=exec_,
        ask=relabel,
    )
    assert (code, exec_.calls, crossings(home)) == (1, [], [])


def test_resuming_another_tools_session_is_an_error(account, store, folder, session):
    exec_, ask = Exec(), Ask(answer=True)
    other = replace(session, tool=Tool.CODEX)
    with pytest.raises(ValueError, match="codex"):
        start(account, [], folder, store, resume=other, exec_=exec_, ask=ask)
    assert (exec_.calls, ask.calls) == ([], [])


def test_consent_is_stored_for_who_is_signed_in_now(
    account, store, folder, session, adapter
):
    adapter.identities[account.name] = "id-2"
    store.set_identity_label(Tool.CLAUDE, "id-2", Label.PERSONAL)
    code, _, _ = run(
        account, store, folder, resume=session, content=Label.WORK, answer=True
    )
    current = replace(account, identity="id-2", label=Label.PERSONAL)
    assert code == 0
    assert store.has_consent(session.id, current)
    assert not store.has_consent(session.id, account)


def test_default_ask_refuses_without_a_terminal(
    account, store, folder, personal, monkeypatch
):
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    store.pin(folder, personal.name)
    exec_ = Exec()
    assert start(account, [], folder, store, exec_=exec_) == 1
    assert exec_.calls == []


def test_yes_to_pin_and_crossing_logs_once_and_starts(
    account, store, folder, personal, session, home
):
    store.pin(folder, personal.name)
    code, exec_, ask = run(
        account, store, folder, resume=session, content=Label.PERSONAL, answer=True
    )
    assert (code, len(exec_.calls), len(ask.calls)) == (0, 1, 1)
    assert len(crossings(home)) == 1
    assert store.has_consent(session.id, account)


@pytest.mark.parametrize("recorded", [None, "id-1"])
def test_yes_for_an_unidentified_login_is_not_remembered(
    account, store, folder, session, adapter, home, recorded
):
    account = replace(account, identity=recorded)
    adapter.identities[account.name] = ""
    crossing = {"resume": session, "content": Label.WORK, "answer": True}

    for times in (1, 2):
        code, exec_, ask = run(account, store, folder, **crossing)

        assert (code, len(exec_.calls), len(ask.calls)) == (0, 1, 1)
        assert len(crossings(home)) == times
    assert crossings(home)[0]["destination"] == "unknown"
    assert not (home / ".local/state/cerberus/consents.json").exists()


def test_no_login_is_read_without_a_pin_or_content(account, store, folder, adapter):
    code, _, _ = run(account, store, folder)
    assert (code, adapter.reads) == (0, [])


@pytest.mark.parametrize("answer", [True, False])
def test_each_login_is_read_once_and_again_after_a_yes(
    account, store, folder, personal, session, adapter, answer
):
    store.pin(folder, personal.name)
    run(account, store, folder, resume=session, content=Label.PERSONAL, answer=answer)
    assert sorted(adapter.reads) == sorted([account.name, personal.name] * (1 + answer))


def test_a_folder_pinned_to_the_started_account_reads_it_once(
    account, store, folder, session, adapter
):
    store.save_account(account)
    store.pin(folder, account.name)
    assert run(account, store, folder)[0] == 0
    assert adapter.reads == [account.name]
    adapter.reads.clear()
    crossing = {"resume": session, "content": Label.PERSONAL, "answer": True}
    assert run(account, store, folder, **crossing)[0] == 0
    assert adapter.reads == [account.name] * 2


def test_a_login_already_read_is_used_and_checked_after_a_yes(
    account, store, folder, session, adapter
):
    store.set_identity_label(Tool.CLAUDE, "id-2", Label.PERSONAL)
    adapter.identities[account.name] = "id-2"
    seen = {login_key(account): "id-2"}
    resume = {"resume": session, "seen": seen}
    assert run(account, store, folder, content=Label.PERSONAL, **resume)[0] == 0
    assert adapter.reads == []
    # Someone else signed in since it was read.
    adapter.identities[account.name] = "id-3"
    code, exec_, _ = run(
        account, store, folder, content=Label.WORK, answer=True, **resume
    )
    assert (code, exec_.calls, adapter.reads) == (1, [], [account.name])


@pytest.mark.parametrize(("slow", "terminal"), [(1, 1), (1, 0), (0, 1)])
def test_a_slow_check_is_announced_once_on_a_terminal(
    account, store, folder, session, adapter, monkeypatch, capsys, slow, terminal
):
    adapter.slow_identity = bool(slow)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: bool(terminal))
    run(account, store, folder, resume=session, content=Label.PERSONAL, answer=True)
    message = f"Checking who is signed in to {account.name}…"
    assert capsys.readouterr().err.count(message) == slow * terminal


# Started from a brief


PROMPT = "<!-- cerberus-brief id=0123456789abcdef label=work -->\nthe prompt"


@pytest.fixture
def brief(account, personal):
    """Of work content, for the personal account, with the question answered."""
    return Handoff(
        PROMPT,
        "0123456789abcdef",
        Label.WORK,
        account,
        personal,
        is_source_current=lambda: True,
        is_content_current=lambda: True,
        agreed=True,
    )


def test_a_brief_is_the_last_argument_and_is_logged(
    account, personal, store, folder, brief, home
):
    started = replace(personal, extra_args=("--x",))
    brief = replace(brief, destination=started)
    code, exec_, ask = run(started, store, folder, args=["--y"], handoff=brief)
    assert code == 0 and ask.calls == []
    assert exec_.calls[0][1] == ["claude", "--x", "--y", "--", PROMPT]
    (line,) = crossings(home)
    assert (line["kind"], line["brief"]) == ("handoff", brief.brief_id)
    assert "the prompt" not in json.dumps(line)


@pytest.mark.parametrize("extra", [(), ("--x", "--", "y")])
def test_a_brief_after_arguments_that_end_the_options(
    personal, store, folder, brief, extra
):
    started = replace(personal, extra_args=extra)
    brief = replace(brief, destination=started)
    args = [] if extra else ["a", "--", "b"]
    _, exec_, _ = run(started, store, folder, args=args, handoff=brief)
    argv = exec_.calls[0][1]
    assert argv[1:] == [*extra, *args, PROMPT] and argv.count("--") == 1


@pytest.mark.parametrize(
    "prompt",
    [
        "",
        "the prompt",
        f"Hello\n{PROMPT}",
        f" {PROMPT}",
        PROMPT.replace("work", "personal"),
        PROMPT.replace("0123", "3210"),
        PROMPT.replace(" -->\n", " --> "),
    ],
)
def test_a_prompt_without_its_marker_is_refused(
    personal, store, folder, brief, home, capsys, prompt
):
    brief = replace(brief, prompt=prompt)
    code, exec_, ask = run(personal, store, folder, handoff=brief, answer=True)
    assert code == 1 and exec_.calls == [] and ask.calls == []
    assert crossings(home) == []
    assert capsys.readouterr().err.count("\n") == 1


def test_a_crossing_that_nobody_agreed_to_is_asked_about(
    personal, store, folder, brief, home
):
    brief = replace(brief, agreed=False)
    code, exec_, ask = run(personal, store, folder, handoff=brief)
    assert code == 1 and exec_.calls == [] and crossings(home) == []
    assert "work → personal" in "\n".join(ask.calls[0])


@pytest.mark.parametrize("unlabelled", ["source", "destination"])
def test_a_brief_from_or_for_an_unlabelled_account_is_refused(
    personal, store, folder, brief, home, adapter, unlabelled
):
    adapter.identities[personal.name] = (
        "nobody" if unlabelled == "destination" else personal.identity
    )
    account = getattr(brief, unlabelled)
    identity = "nobody" if unlabelled == "destination" else account.identity
    unknown = replace(account, label=Label.UNKNOWN, identity=identity)
    brief = replace(brief, **{unlabelled: unknown})
    code, exec_, ask = run(personal, store, folder, handoff=brief, answer=True)
    assert code == 1 and exec_.calls == [] and ask.calls == []
    assert crossings(home) == []


def test_a_login_that_is_not_the_reviewed_one_is_refused(
    personal, store, folder, brief, home, adapter, capsys
):
    """Even if it was seen before, and has the same label."""
    store.set_identity_label(Tool.CLAUDE, "id-3", Label.PERSONAL)
    adapter.identities[personal.name] = "id-3"
    seen = {login_key(personal): personal.identity}
    code, exec_, ask = run(personal, store, folder, handoff=brief, seen=seen)
    assert code == 1 and exec_.calls == [] and ask.calls == []
    assert crossings(home) == []
    assert "changed" in capsys.readouterr().err


def test_only_the_pin_is_asked_about_after_the_crossing(
    account, personal, store, folder, brief, home
):
    store.save_account(account)
    store.pin(folder, account.name)
    code, exec_, ask = run(personal, store, folder, handoff=brief)
    assert code == 1 and exec_.calls == [] and crossings(home) == []
    ((*lines, _),) = ask.calls
    assert len(lines) == 1 and "is pinned to" in lines[0]
    code, exec_, ask = run(personal, store, folder, handoff=brief, answer=True)
    assert code == 0 and len(ask.calls) == 1 and len(crossings(home)) == 1


@pytest.mark.parametrize("which", ["is_source_current", "is_content_current"])
@pytest.mark.parametrize("pinned", [False, True])
def test_a_brief_that_is_no_longer_current_is_refused(
    account, personal, store, folder, brief, home, capsys, pinned, which
):
    """Looked at after any question."""
    if pinned:
        store.save_account(account)
        store.pin(folder, account.name)
    asked = []

    def ask(lines):
        asked.append(lines)
        return True

    looked = []
    brief = replace(brief, **{which: lambda: looked.append(len(asked))})
    exec_ = Exec()
    code = start(personal, [], folder, store, exec_=exec_, ask=ask, handoff=brief)
    assert code == 1 and exec_.calls == [] and crossings(home) == []
    assert looked == [int(pinned)]
    err = capsys.readouterr().err
    assert "try again" in err and err.count("\n") == 1


@pytest.mark.parametrize("pinned", [False, True])
def test_the_logins_are_read_last_but_for_the_content(
    account, personal, store, folder, brief, adapter, pinned
):
    """The destination's after those that can take a while."""
    if pinned:
        store.save_account(account)
        store.pin(folder, account.name)
    looks = {
        name: lambda name=name: adapter.reads.append(name) or True
        for name in ("is_source_current", "is_content_current")
    }
    code, _, _ = run(
        personal, store, folder, handoff=replace(brief, **looks), answer=True
    )
    assert code == 0
    pin = [account.name] if pinned else []
    last = ["is_source_current", *pin, personal.name, "is_content_current"]
    assert adapter.reads[-len(last) :] == last


def test_a_brief_is_no_yes_for_the_session(personal, store, folder, brief, session):
    assert run(personal, store, folder, handoff=brief)[0] == 0
    assert not store.has_consent(session.id, personal)
