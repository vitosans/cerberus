import io
import json
import math
import os
import stat
import subprocess
import sys
import time
from dataclasses import replace

import pytest
from fakes import (
    agy_database,
    agy_transcript,
    codex_meta,
    codex_plan,
    codex_server,
    codex_sign_in,
    codex_starts,
    codex_user,
    fake_tool,
    not_root,
    write_records,
)

from cerberus import account_commands, cli, launch
from cerberus import store as store_module
from cerberus.adapters import ADAPTERS, agy
from cerberus.adapters.claude import ClaudeAdapter, project_dir_name
from cerberus.adapters.codex import CodexAdapter
from cerberus.brief import Brief
from cerberus.brief_store import keep, prompt
from cerberus.cli import main, resolve_account
from cerberus.models import Account, Label, Session, Tool, Usage, Window
from cerberus.store import StoreError

WORK_ID = "aaaaaaaa-work-0000"
HOME_ID = "bbbbbbbb-home-0000"
NEW_ID = "cccccccc-new-0000"
STATUS = {
    "claude": ["auth", "status"],
    "codex": ["login", "status"],
    "agy": ["login", "--status"],
}
LOGIN = {"claude": ["auth", "login"], "codex": ["login"], "agy": ["login"]}

# Logs every call. Signed in while NAME.in exists, which logging in creates.
SCRIPT = """
base = {base!r}
with open(base + '.calls', 'a') as file:
    file.write(json.dumps(record) + chr(10))
args = sys.argv[1:]
if args == {status!r}:
    sys.exit(0 if os.path.exists(base + '.in') else 1)
if args == {login!r}:
    folder = os.environ.get('CLAUDE_CONFIG_DIR')
    if folder:
        record['mode'] = os.stat(folder).st_mode & 0o777
        with open(base + '.login', 'w') as file:
            json.dump(record, file)
    exec(open(base + '.plan').read())
"""


@pytest.fixture(autouse=True)
def tools(home, monkeypatch):
    """All three tools, signed in, alone on PATH. Nothing real can be reached."""
    for name, status in STATUS.items():
        script = SCRIPT.format(base=str(home / name), status=status, login=LOGIN[name])
        if name == "codex":
            script += codex_server(home)
        fake_tool(home, name, script)
        (home / f"{name}.in").touch()
        (home / f"{name}.plan").write_text("open(base + '.in', 'w').close()")
    monkeypatch.setenv("PATH", str(home / "bin"))
    for adapter in ADAPTERS.values():
        for name in adapter.scrub:
            monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def folder(home, monkeypatch):
    path = home / "project"
    path.mkdir()
    monkeypatch.chdir(path)
    return path


class Exec:
    def __init__(self):
        self.calls = []

    def __call__(self, file, argv, env):
        self.calls.append((argv, env))

    @property
    def argv(self):
        return self.calls[-1][0]


@pytest.fixture(autouse=True)
def started(monkeypatch):
    """What would have replaced this process."""
    fake = Exec()
    monkeypatch.setitem(launch.start.__kwdefaults__, "exec_", fake)
    return fake


@pytest.fixture
def asked(monkeypatch):
    """Questions asked, all answered yes."""
    questions = []

    def ask(lines):
        questions.append("\n".join(lines))
        return True

    monkeypatch.setitem(launch.start.__kwdefaults__, "ask", ask)
    return questions


def sign_in(folder, identity):
    """Claude's state file. The default folder keeps it beside itself."""
    folder.mkdir(parents=True, exist_ok=True)
    place = folder.parent if folder.name == ".claude" else folder
    state = {"oauthAccount": {"accountUuid": identity, "emailAddress": "a@b.example"}}
    (place / ".claude.json").write_text(json.dumps(state))


def add(store, name, tool=Tool.CLAUDE, label=Label.WORK, identity=None, home=None):
    account = Account(name, tool, label, home, identity=identity)
    store.save_account(account)
    if identity:
        store.set_identity_label(tool, identity, label)
        if tool is Tool.CLAUDE:
            sign_in(home, identity)
    return account


@pytest.fixture
def work(home, store):
    account = add(store, "claude-work", identity=WORK_ID, home=home / ".claude-work")
    store.set_default("claude-work")
    return account


@pytest.fixture
def personal(home, store):
    return add(
        store,
        "claude-home",
        label=Label.PERSONAL,
        identity=HOME_ID,
        home=home / ".claude",
    )


def claude_session(account, folder, session_id, owner, *, age=0, title="secret plan"):
    path = write_records(
        account.home / "projects" / project_dir_name(folder) / f"{session_id}.jsonl",
        {"type": "session-owner", "accountUuid": owner},
        {"type": "user", "cwd": str(folder), "message": {"content": title}},
    )
    when = time.time() - age
    os.utime(path, (when, when))
    return path


def codex_session(home, folder, session_id="c1", owner="acct-aaaa-1"):
    name = f"rollout-2026-12-25T10-00-00-{session_id}.jsonl"
    path = home / "sessions" / "2026" / "12" / "25" / name
    meta = codex_meta(session_id, str(folder), owner)
    return write_records(path, meta, codex_user("secret codex plan"))


def calls(home, name="claude"):
    log = home / f"{name}.calls"
    if not log.exists():
        return []
    return [json.loads(line)["args"] for line in log.read_text().splitlines()]


def fail_writing(monkeypatch, name):
    real = store_module.write_private

    def failing(path, data):
        if path.name == name:
            raise StoreError(f"cannot write {path}: disk full")
        real(path, data)

    monkeypatch.setattr(store_module, "write_private", failing)


def meanwhile(monkeypatch, change, adapter=ClaudeAdapter):
    """Another Cerberus makes a change right after the login was first read."""
    real, pending = adapter.identity, [change]

    def identity(self, account):
        found = real(self, account)
        if pending:
            pending.pop()()
        return found

    monkeypatch.setattr(adapter, "identity", identity)


def one_error_line(capsys):
    error = capsys.readouterr().err
    assert error.count("\n") == 1 and "Traceback" not in error
    return error


ADD = ["account", "add", "new", "--tool", "claude", "--label", "work"]


# Choosing an account


def test_named_beats_pin_beats_default(store, work, personal, folder, home):
    third = add(store, "third", home=home / ".claude-3")
    store.pin(folder, personal.name)
    assert resolve_account(store, "third", folder) == (third, "named")
    found, why = resolve_account(store, None, folder / "sub")
    assert found == personal and why == f"pinned at {folder}"
    assert resolve_account(store, None, home) == (work, "default")


def test_no_account_explains_how_to_add_one(capsys):
    assert main(["run"]) == 2
    assert "cerberus account add" in one_error_line(capsys)


def test_no_default_asks_for_a_name(store, personal, capsys, started):
    assert main(["run"]) == 2
    assert "cerberus account default" in one_error_line(capsys)
    assert started.calls == []


@pytest.mark.parametrize("command", ["run", "continue"])
def test_missing_pin_or_default_never_falls_through(
    store, work, folder, command, capsys, started
):
    store.pin(folder, "gone")
    assert main([command]) == 1
    assert "gone" in one_error_line(capsys)
    store.unpin(folder)
    store.set_default("lost")
    assert main([command]) == 1
    assert "lost" in one_error_line(capsys)
    assert started.calls == []


def test_unknown_name_is_an_error(work, capsys, started):
    assert main(["run", "nobody"]) == 1
    assert "nobody" in one_error_line(capsys)
    assert started.calls == []


# Parsing


def test_no_arguments_prints_help(capsys):
    assert main([]) == 2
    assert "usage: cerberus" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [
        ["nonsense"],
        ["account"],
        ["usage", "--js"],
        ["usage", "--", "x"],
        ["pin", "claude-work", "--clear"],
        ["account", "label", "work"],
        ["account", "label", "claude-work", "unknown"],
        ["account", "label", "claude-work", "--identity", "claude:x", "work"],
        ["account", "label", "--identity", "nothing", "work"],
        ["account", "label", "--identity", "claude:", "work"],
        ["account", "add", "x", "--tool", "claude", "--label", "unknown"],
        ["account", "add", "x", "--tool", "claude", "--label", "work", "--home", ""],
    ],
)
def test_wrong_usage_returns_2(work, argv, capsys):
    assert main(argv) == 2
    assert capsys.readouterr().err


@pytest.mark.parametrize("command", ["run", "continue"])
def test_help_says_arguments_after_dashes_are_not_checked(command, capsys):
    assert main([command, "--help"]) == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "straight to the tool and are not checked" in text
    assert "skips the work/personal check" in text


def test_everything_after_the_first_dashes_goes_to_the_tool(work, started):
    rest = ["--help", "-p", "a  b", "--", "--clear"]
    assert main(["run", "--", *rest]) == 0
    assert started.argv == ["claude", *rest]
    assert main(["run", "claude-work", "--", *rest]) == 0
    assert started.argv == ["claude", *rest]


# run and continue


def test_run_starts_the_account(work, started):
    assert main(["run"]) == 0
    argv, env = started.calls[0]
    assert argv == ["claude"] and env["CLAUDE_CONFIG_DIR"] == str(work.home)


def test_run_in_a_folder_pinned_to_the_other_label_is_refused(
    store, work, personal, folder, started
):
    store.pin(folder, personal.name)
    assert main(["run", work.name]) == 1
    assert started.calls == []


def test_missing_tool_returns_127(work, home, capsys):
    (home / "bin" / "claude").unlink()
    assert main(["run"]) == 127
    assert "not installed" in one_error_line(capsys)


def test_continue_resumes_latest_in_this_folder(work, folder, home, started):
    claude_session(work, folder, "old", WORK_ID, age=100)
    claude_session(work, folder, "new", WORK_ID, age=10)
    claude_session(work, home / "other", "else", WORK_ID)
    assert main(["continue", "--", "-x"]) == 0
    assert started.argv == ["claude", "--resume", "new", "-x"]


def test_continue_never_resumes_a_folder_with_a_colliding_name(
    work, home, monkeypatch, started
):
    here, other = home / "a" / "b-c", home / "a" / "b" / "c"
    here.mkdir(parents=True)
    monkeypatch.chdir(here)
    claude_session(work, other, "theirs", WORK_ID)
    assert main(["continue"]) == 0
    assert started.argv == ["claude"]


def test_continue_starts_new_when_there_is_none(work, started, capsys):
    assert main(["continue"]) == 0
    assert started.argv == ["claude"]
    error = one_error_line(capsys)
    assert "No session" in error and "new one" in error


def test_continue_mentions_newer_session_elsewhere_but_stays(
    store, work, folder, home, started, capsys
):
    claude_session(work, folder, "mine", WORK_ID, age=7200)
    codex = add(store, "codex-home", Tool.CODEX, Label.PERSONAL, home=home / ".codex")
    path = codex_session(codex.home, folder)
    when = time.time() - 660
    os.utime(path, (when, when))
    assert main(["continue"]) == 0
    assert started.argv == ["claude", "--resume", "mine"]
    error = one_error_line(capsys)
    assert "codex" in error and "11m" in error
    assert "cerberus sessions codex-home" in error
    assert "secret" not in error


def test_continue_is_silent_about_older_sessions_elsewhere(
    work, personal, folder, capsys
):
    claude_session(personal, folder, "older", HOME_ID, age=100)
    claude_session(work, folder, "mine", WORK_ID)
    assert main(["continue"]) == 0
    assert capsys.readouterr().err == ""


def test_continue_with_work_session_on_personal_is_refused_without_terminal(
    work, personal, folder, started, capsys
):
    claude_session(personal, folder, "s1", WORK_ID)
    assert main(["continue", personal.name]) == 1
    assert started.calls == []
    output = capsys.readouterr().out
    assert "work → personal" in output and "needs a terminal" in output


def test_continue_names_an_older_session_that_matches(
    work, personal, folder, started, capsys
):
    claude_session(personal, folder, "oldest", HOME_ID, age=300)
    claude_session(personal, folder, "older", HOME_ID, age=200)
    claude_session(personal, folder, "unsure", "someone-else", age=100)
    claude_session(personal, folder, "newest", WORK_ID, age=10)
    assert main(["continue", personal.name]) == 1
    assert started.calls == []
    error = capsys.readouterr().err
    assert "older session here is personal" in error
    assert f"cerberus sessions {personal.name}" in error
    assert "--resume" not in error


@pytest.mark.parametrize("newest", [WORK_ID, HOME_ID])
def test_continue_asks_if_any_copy_of_a_codex_session_is_work(
    store, home, folder, started, asked, newest
):
    """Codex gets an ID, and either file can be the one that it opens."""
    codex = add(
        store,
        "codex-home",
        Tool.CODEX,
        Label.PERSONAL,
        identity=HOME_ID,
        home=home / ".codex",
    )
    store.set_identity_label(Tool.CODEX, WORK_ID, Label.WORK)
    codex_sign_in(codex.home, HOME_ID)
    path = codex_session(codex.home, folder, "same", newest)
    older = HOME_ID if newest == WORK_ID else WORK_ID
    copy = path.with_name("rollout-2026-12-24T10-00-00-copy.jsonl")
    write_records(copy, codex_meta("same", str(folder), older), codex_user("Hi"))
    os.utime(copy, (time.time() - 300,) * 2)
    assert main(["continue", codex.name]) == 0
    assert len(asked) == 1 and "work → personal" in asked[0]
    assert started.argv == ["codex", "resume", "same"]


def test_continue_names_no_older_copy_of_the_session_it_asked_about(
    store, home, folder, capsys
):
    codex = add(
        store,
        "codex-home",
        Tool.CODEX,
        Label.PERSONAL,
        identity=HOME_ID,
        home=home / ".codex",
    )
    store.set_identity_label(Tool.CODEX, WORK_ID, Label.WORK)
    codex_sign_in(codex.home, HOME_ID)
    path = codex_session(codex.home, folder, "same", WORK_ID)
    copy = path.with_name("rollout-2026-12-24T10-00-00-copy.jsonl")
    write_records(copy, codex_meta("same", str(folder), HOME_ID), codex_user("Hi"))
    os.utime(copy, (time.time() - 300,) * 2)
    assert main(["continue", codex.name]) == 1
    assert "older session" not in capsys.readouterr().err


def test_continue_names_no_older_session_that_does_not_match(
    work, personal, folder, capsys
):
    claude_session(personal, folder, "unsure", "someone-else", age=100)
    claude_session(personal, folder, "newest", WORK_ID, age=10)
    assert main(["continue", personal.name]) == 1
    assert "older" not in capsys.readouterr().err


def test_continue_with_an_unknown_owner_asks(personal, folder, started, asked):
    claude_session(personal, folder, "s1", "someone-else")
    assert main(["continue", personal.name]) == 0
    assert len(asked) == 1 and "Could not tell" in asked[0]


def test_continue_asks_about_a_session_started_from_a_work_session(
    store, work, personal, folder, started, asked
):
    parents = {"type": "derived-from", "sessions": [{"id": "parent"}]}
    path = claude_session(personal, folder, "s1", HOME_ID)
    with open(path, "a") as file:
        file.write(json.dumps(parents) + "\n")
    parent = claude_session(work, folder.parent, "parent", WORK_ID)
    assert main(["continue", personal.name]) == 0
    assert len(asked) == 1 and "work → personal" in asked[0]
    assert str(parent) in (store.state_folder / "sessions.json").read_text()


def handed_over(store, label):
    """The prompt of a session that was started from a brief."""
    source = Session("source", Tool.CODEX, "/invented", None, "", 0, 0)
    brief = Brief("# Handoff brief\n", "basic", 0, False)
    stored, _ = keep(store, brief, label, source)
    return prompt(stored, stored.text)


def test_continue_asks_about_a_session_started_from_a_work_brief(
    store, personal, folder, started, asked
):
    title = handed_over(store, Label.WORK)
    forged = title.replace("label=work", "label=personal")
    for number, text in enumerate((title, forged), 1):
        claude_session(personal, folder, f"s{number}", HOME_ID, title=text)
        assert main(["continue", personal.name]) == 0
        assert len(asked) == number and "work → personal" in asked[-1]


def test_continue_asks_about_a_session_with_a_forged_personal_marker(
    work, personal, folder, started, asked
):
    title = f"<!-- cerberus-brief id={'0' * 16} label=personal -->\nGo on"
    claude_session(personal, folder, "s1", WORK_ID, title=title)
    assert main(["continue", personal.name]) == 0
    assert len(asked) == 1 and "work → personal" in asked[0]


@pytest.mark.parametrize(
    ("recorded", "text", "question"),
    [
        (Label.PERSONAL, "Hi\n{}label=work -->", "work → personal"),
        (Label.PERSONAL, "Hi\n{}label=unknown -->", "Could not tell"),
        (Label.PERSONAL, "{}label=work -->\nGo", "work → personal"),
        (Label.WORK, "Hi\n{}label=personal -->", "work → personal"),
        (Label.WORK, "Hi\n{}label=personal --> go", "work → personal"),
        (Label.UNKNOWN, "{}label=work -->\nGo", "work → personal"),
        (Label.UNKNOWN, "Hi\n{}label=personal -->", "Could not tell"),
        ("damaged", "Hi\n{}label=personal -->", "Could not tell"),
        (Label.PERSONAL, "Hi\n{}label=personal -->", None),
    ],
)
def test_continue_asks_by_the_text_and_the_record_together(
    store, personal, folder, started, asked, recorded, text, question
):
    label = Label.PERSONAL if recorded == "damaged" else recorded
    start = handed_over(store, label).partition("label=")[0]
    if recorded == "damaged":
        (store.state_folder / "briefs.json").write_text("{")
    claude_session(personal, folder, "s1", HOME_ID, title=text.format(start))
    assert main(["continue", personal.name]) == 0
    assert len(asked) == (1 if question else 0)
    assert not question or question in asked[0]


def test_continue_does_not_ask_about_a_session_from_a_personal_brief(
    store, personal, folder, started, asked
):
    title = handed_over(store, Label.PERSONAL)
    claude_session(personal, folder, "s1", HOME_ID, title=title)
    assert main(["continue", personal.name]) == 0
    assert asked == []
    assert started.argv == ["claude", "--resume", "s1"]


def test_continue_labels_agy_sessions_by_the_account(store, folder, home, started):
    agy = home / ".gemini" / "antigravity-cli"
    add(store, "agy", Tool.AGY, Label.PERSONAL, home=agy)
    row = ("g1", "title", "2026-12-25 23:03:43+00:00", f'["file://{folder}"]')
    agy_database(agy, row)
    agy_transcript(agy, "g1", "hello")
    assert main(["continue", "agy"]) == 0
    assert started.argv == ["agy", "--conversation", "g1"]


@not_root
def test_continue_with_unlistable_sessions_is_one_line(
    work, folder, locked, started, capsys
):
    locked(claude_session(work, folder, "s1", WORK_ID).parent)
    assert main(["continue"]) == 1
    assert "sessions" in one_error_line(capsys)
    assert started.calls == []


def test_value_error_from_start_is_one_line(work, monkeypatch, capsys):
    def start(*args, **kwargs):
        raise ValueError("cannot resume\na session")

    monkeypatch.setattr(cli, "start", start)
    assert main(["run"]) == 1
    assert "cannot resume a session" in one_error_line(capsys)


def test_vanished_folder_is_one_line(work, folder, capsys):
    folder.rmdir()
    assert main(["run"]) == 1
    one_error_line(capsys)


def test_ctrl_c_returns_130(work, monkeypatch):
    def start(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "start", start)
    assert main(["run"]) == 130


# Identities seen after adding


@pytest.mark.parametrize("command", ["run", "continue"])
def test_first_seen_identity_is_recorded_and_labelled(store, home, command):
    account = add(store, "late", label=Label.PERSONAL, home=home / ".claude-late")
    sign_in(account.home, NEW_ID)
    assert main([command, "late"]) == 0
    assert store.accounts()["late"].identity == NEW_ID
    assert store.identity_label(Tool.CLAUDE, NEW_ID) is Label.PERSONAL


def test_first_seen_identity_known_as_the_other_label_keeps_that_label(
    store, home, folder, work, started, capsys
):
    late = add(store, "late", label=Label.PERSONAL, home=home / ".claude-late")
    sign_in(late.home, WORK_ID)
    store.pin(folder, "late")
    claude_session(late, folder, "s1", HOME_ID)
    store.set_identity_label(Tool.CLAUDE, HOME_ID, Label.PERSONAL)
    # Personal content on a login known as work: the start must be told so.
    assert main(["continue", "late"]) == 1
    output = capsys.readouterr()
    assert "personal → work" in output.out
    assert "account label late" in output.err
    assert store.identity_label(Tool.CLAUDE, WORK_ID) is Label.WORK
    assert started.calls == []


@pytest.mark.parametrize("damaged", ["{", '{"oauthAccount": {}}'])
def test_unreadable_login_is_never_recorded(store, home, damaged):
    account = add(store, "late", home=home / ".claude-late")
    account.home.mkdir()
    (account.home / ".claude.json").write_text(damaged)
    assert main(["run", "late"]) == 0
    assert store.accounts()["late"] == account


def test_changed_identity_is_unlabelled_until_relabelled(
    store, personal, folder, started, capsys
):
    claude_session(personal, folder, "s1", HOME_ID)
    sign_in(personal.home, NEW_ID)
    assert main(["continue", personal.name]) == 1
    output = capsys.readouterr()
    warning, refusal = output.err.splitlines()
    assert "different login" in warning and refusal == "Not started."
    assert f"cerberus account label {personal.name}" in output.err
    assert "personal → unknown" in output.out
    assert store.accounts()[personal.name] == personal
    assert store.identity_label(Tool.CLAUDE, NEW_ID) is Label.UNKNOWN

    assert main(["account", "label", personal.name, "personal"]) == 0
    assert store.accounts()[personal.name].identity == NEW_ID
    assert main(["continue", personal.name]) == 0
    assert started.argv == ["claude", "--resume", "s1"]


def test_first_seen_login_does_not_undo_a_change_made_meanwhile(
    store, home, monkeypatch
):
    late = add(store, "late", label=Label.PERSONAL, home=home / ".claude-late")
    sign_in(late.home, NEW_ID)
    meanwhile(monkeypatch, lambda: store.save_account(replace(late, label=Label.WORK)))
    assert main(["run", "late"]) == 0
    expected = replace(late, label=Label.WORK, identity=NEW_ID)
    assert store.accounts()["late"] == expected
    assert store.identity_label(Tool.CLAUDE, NEW_ID) is Label.WORK


# Codex, whose login takes a server to read


@pytest.fixture
def codex(home, store):
    account = add(store, "codex", Tool.CODEX, home=home / ".codex", identity=WORK_ID)
    codex_sign_in(account.home, WORK_ID)
    return account


@pytest.fixture
def switched(home, store):
    """A folder with only a personal login's sessions, signed in to a new one."""
    store.set_identity_label(Tool.CODEX, HOME_ID, Label.PERSONAL)
    codex_session(home / ".codex", home / "project", owner=HOME_ID)
    codex_sign_in(home / ".codex", NEW_ID)


def test_adding_codex_acts_on_who_is_signed_in_now(store, switched, capsys):
    argv = ["account", "add", "codex", "--tool", "codex", "--label"]
    assert main([*argv, "work"]) == 0
    assert store.accounts()["codex"].identity == NEW_ID
    assert store.identity_label(Tool.CODEX, NEW_ID) is Label.WORK
    assert store.identity_label(Tool.CODEX, HOME_ID) is Label.PERSONAL
    # So a personal account cannot be made of it.
    assert main(["account", "remove", "codex"]) == 0
    capsys.readouterr()
    assert main([*argv, "personal"]) == 1
    assert "labelled work" in one_error_line(capsys)


def test_adding_codex_reads_the_login_after_signing_in(store, home, switched):
    codex_sign_in(home / ".codex", HOME_ID)
    (home / "codex.in").unlink()
    login, plan = home / ".codex" / "fake-login.json", json.dumps(codex_plan(NEW_ID))
    (home / "codex.plan").write_text(
        f"open(base + '.in', 'w').close(); open({str(login)!r}, 'w').write({plan!r})"
    )
    argv = ["account", "add", "codex", "--tool", "codex", "--label", "work"]
    assert main(argv) == 0
    assert store.accounts()["codex"].identity == NEW_ID


def test_labelling_codex_acts_on_who_is_signed_in_now(store, home, switched):
    add(store, "codex", Tool.CODEX, home=home / ".codex", identity=HOME_ID)
    store.set_identity_label(Tool.CODEX, HOME_ID, Label.PERSONAL)
    assert main(["account", "label", "codex", "work"]) == 0
    assert store.accounts()["codex"].identity == NEW_ID
    assert store.identity_label(Tool.CODEX, NEW_ID) is Label.WORK
    assert store.identity_label(Tool.CODEX, HOME_ID) is Label.PERSONAL


@pytest.mark.parametrize("command", ["run", "continue"])
def test_first_codex_login_recorded_is_who_is_signed_in_now(
    store, home, switched, command, asked
):
    add(store, "codex", Tool.CODEX, home=home / ".codex")
    assert main([command, "codex"]) == 0
    assert store.accounts()["codex"].identity == NEW_ID
    assert store.identity_label(Tool.CODEX, NEW_ID) is Label.WORK
    assert codex_starts(home) == [str(home / ".codex")] * (1 + len(asked))
    assert len(asked) == (command == "continue")


def test_codex_with_a_recorded_login_starts_without_a_check(home, codex, started):
    assert main(["run", "codex"]) == 0
    assert main(["continue", "codex"]) == 0  # nothing to resume
    assert len(started.calls) == 2 and codex_starts(home) == []


@pytest.mark.parametrize("command", ["run", "continue"])
def test_codex_is_checked_once_for_a_pin_or_a_session(
    store, home, folder, codex, started, command
):
    if command == "run":
        store.pin(folder, "codex")
    else:
        codex_session(codex.home, folder, owner=WORK_ID)
    assert main([command, "codex"]) == 0
    assert len(started.calls) == 1 and len(codex_starts(home)) == 1


def test_a_login_recorded_meanwhile_is_still_compared(store, home, monkeypatch, capsys):
    late = add(store, "late", Tool.CODEX, home=home / ".codex")
    codex_sign_in(late.home, NEW_ID)
    recorded = replace(late, identity=WORK_ID)
    meanwhile(monkeypatch, lambda: store.save_account(recorded), CodexAdapter)
    assert main(["run", "late"]) == 0
    assert "different login" in one_error_line(capsys)
    assert store.accounts()["late"] == recorded
    assert len(codex_starts(home)) == 1


@pytest.mark.parametrize("change", ["home", "tool"])
def test_continue_stops_if_the_account_became_another_one(
    store, home, folder, monkeypatch, started, capsys, change
):
    late = add(store, "late", home=home / ".claude-late")
    sign_in(late.home, NEW_ID)
    claude_session(late, folder, "s1", NEW_ID)
    moved = {"home": home / ".claude-moved"} if change == "home" else {}
    changed = replace(late, **(moved or {"tool": Tool.CODEX}))
    meanwhile(monkeypatch, lambda: store.save_account(changed))
    assert main(["continue", "late"]) == 1
    assert "late changed meanwhile: try again" in one_error_line(capsys)
    assert started.calls == []


def test_adding_codex_is_refused_if_it_names_no_login_after_all(store, capsys):
    # `codex login status` says signed in, and the server says signed out.
    argv = ["account", "add", "codex", "--tool", "codex", "--label", "work"]
    assert main(argv) == 1
    assert "Nothing was saved" in one_error_line(capsys)
    assert store.accounts() == {} and store.default() is None


def test_a_codex_login_that_cannot_be_read_is_asked_about(
    home, folder, codex, started, asked
):
    codex_session(codex.home, folder, owner=WORK_ID)
    codex_sign_in(codex.home, WORK_ID, on={"account/read": "sys.exit(1)"})
    assert main(["continue", "codex"]) == 0
    assert "login of account codex could not be read" in asked[0]
    assert len(codex_starts(home)) == 2


def test_a_codex_check_is_announced_once(home, folder, codex, monkeypatch, capsys):
    codex_session(codex.home, folder, owner=WORK_ID)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    assert main(["continue", "codex"]) == 0
    expected = "Checking who is signed in to codex…\n"
    assert capsys.readouterr().err == expected


def test_nothing_codex_says_of_the_person_is_kept_or_shown(home, codex, capsys):
    codex_session(codex.home, home / "project", owner=WORK_ID)
    commands = (["usage"], ["usage", "--json"], ["account", "list"])
    for argv in (*commands, ["continue", "codex"]):
        assert main(argv) == 0
    output = capsys.readouterr()
    own = [home / ".config" / "cerberus", home / ".local" / "state" / "cerberus"]
    files = [f for top in own for f in top.rglob("*") if f.is_file()]
    texts = [output.out, output.err, *(f.read_text() for f in files)]
    assert files and not any("secret.example" in text for text in texts)


# account add


def test_add_lists_folders_already_pinned_to_the_name(store, home, folder, capsys):
    sign_in(home / ".claude", NEW_ID)
    store.pin(folder, "new")
    store.pin(home / "elsewhere", "other")
    assert main(ADD) == 0
    output = capsys.readouterr().out
    assert f"already pinned to new: {folder}." in output
    assert "elsewhere" not in output


def test_add_runs_login_only_when_signed_out(store, home):
    sign_in(home / ".claude", WORK_ID)
    assert main(ADD) == 0
    assert calls(home) == [["auth", "status"]]
    (home / "claude.in").unlink()
    sign_in(home / ".claude-b", NEW_ID)
    other = [*ADD, "--home", "~/.claude-b"]
    other[2] = "second"
    assert main(other) == 0
    expected = [["auth", "status"], ["auth", "login"], ["auth", "status"]]
    assert calls(home)[1:] == expected
    assert set(store.accounts()) == {"new", "second"}


def test_add_logs_in_with_the_accounts_environment(home, monkeypatch, store):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "hunter2")
    (home / "claude.in").unlink()
    (home / "claude.plan").write_text(
        "open(base + '.in', 'w').close()\n"
        "with open(os.path.join(folder, '.claude.json'), 'w') as f:\n"
        f"    json.dump({{'oauthAccount': {{'accountUuid': {NEW_ID!r}}}}}, f)\n"
    )
    assert main([*ADD, "--home", "~/deep/../deep/.c/", "--", "--x", "y z"]) == 0
    record = json.loads((home / "claude.login").read_text())
    assert record["env"]["CLAUDE_CONFIG_DIR"] == str(home / "deep" / ".c")
    assert "ANTHROPIC_API_KEY" not in record["env"]
    assert record["mode"] == 0o700
    account = store.accounts()["new"]
    assert account.home == home / "deep" / ".c"
    assert account.extra_args == ("--x", "y z")


def test_add_records_identity_and_its_label(store, home):
    sign_in(home / ".claude", NEW_ID)
    assert main(ADD) == 0
    account = store.accounts()["new"]
    assert account.identity == NEW_ID and account.label is Label.WORK
    assert account.home == home / ".claude"
    assert store.identity_label(Tool.CLAUDE, NEW_ID) is Label.WORK


def test_add_refuses_claude_without_an_identity(store, capsys):
    assert main(ADD) == 1
    assert "names no login" in one_error_line(capsys)
    assert store.accounts() == {}


@pytest.mark.parametrize(
    "tool, place",
    [
        ("claude", ".claude"),
        ("codex", ".codex"),
        ("agy", ".gemini/antigravity-cli"),
    ],
)
def test_default_homes_are_kept_and_never_made(store, home, tool, place, monkeypatch):
    # The default Claude state lives beside ~/.claude, so ~/.claude is never made.
    (home / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"accountUuid": NEW_ID}})
    )
    # The fake Codex keeps its login in the folder that must not be made.
    monkeypatch.setattr(CodexAdapter, "identity", lambda self, account: NEW_ID)
    assert main(["account", "add", "a", "--tool", tool, "--label", "work"]) == 0
    assert store.accounts()["a"].home == home / place
    assert not (home / place).exists()


def test_the_first_personal_account_becomes_the_default(store, home, capsys):
    def add_claude(name, label):
        sign_in(home / name, f"{name}-login")
        argv = ["account", "add", name, "--tool", "claude", "--label", label]
        assert main([*argv, "--home", str(home / name)]) == 0
        return capsys.readouterr().out

    # Work must not open where nothing was chosen.
    assert "No default account yet" in add_claude("job", "work")
    assert store.default() is None
    assert "own is now the default account." in add_claude("own", "personal")
    assert store.default() == "own"
    assert "default" not in add_claude("job-two", "work")
    assert "default" not in add_claude("own-two", "personal")
    assert store.default() == "own"


def test_add_refuses_a_login_known_under_another_label(
    agreed, store, work, home, capsys
):
    sign_in(home / ".claude", WORK_ID)
    argv = [*ADD[:-1], "personal"]
    assert main(argv) == 1
    error = one_error_line(capsys)
    assert "work" in error and WORK_ID not in error
    assert set(store.accounts()) == {work.name}
    assert store.identity_label(Tool.CLAUDE, WORK_ID) is Label.WORK
    # The command it names works as printed.
    command = error[error.index("cerberus account label") :]
    command = command.split(",")[0].replace("LABEL", "personal").split()[1:]
    assert main([word.strip("`.") for word in command]) == 0
    assert main(argv) == 0


def test_add_refuses_an_unreadable_login(store, home, capsys):
    (home / ".claude.json").write_text("{")
    assert main(ADD) == 1
    assert "cannot be read" in one_error_line(capsys)
    assert store.accounts() == {}


@pytest.mark.parametrize("plan", ["sys.exit(3)", "pass"])
def test_failed_login_saves_nothing(store, home, plan, capsys):
    (home / "claude.in").unlink()
    (home / "claude.plan").write_text(plan)
    assert main(ADD) == 1
    assert "saved" in capsys.readouterr().err
    assert store.accounts() == {} and store.default() is None


def test_add_with_a_missing_tool_returns_127(store, home, capsys):
    (home / "bin" / "claude").unlink()
    assert main([*ADD, "--home", "~/.claude-b"]) == 127
    assert "not installed" in one_error_line(capsys)
    assert store.accounts() == {} and not (home / ".claude-b").exists()


def test_home_is_not_made_when_already_signed_in(home, monkeypatch):
    monkeypatch.setattr(ClaudeAdapter, "identity", lambda self, account: NEW_ID)
    assert main([*ADD, "--home", "~/.claude-b"]) == 0
    assert not (home / ".claude-b").exists()


def test_existing_home_keeps_its_permissions(home):
    (home / ".claude-b").mkdir(mode=0o755)
    (home / ".claude-b").chmod(0o755)
    sign_in(home / ".claude-b", NEW_ID)
    (home / "claude.in").unlink()
    assert main([*ADD, "--home", "~/.claude-b"]) == 0
    assert stat.S_IMODE((home / ".claude-b").stat().st_mode) == 0o755


def test_home_that_cannot_be_made_is_one_line(home, store, capsys):
    (home / "file").touch()
    (home / "claude.in").unlink()
    assert main([*ADD, "--home", "~/file/sub"]) == 1
    one_error_line(capsys)
    assert store.accounts() == {}


def test_add_refuses_an_existing_or_invalid_name_before_login(home, work, capsys):
    (home / "claude.in").unlink()
    for name in (work.name, "Bad Name"):
        assert main(["account", "add", name, *ADD[3:]]) == 1
        one_error_line(capsys)
    assert calls(home) == []


def test_add_refuses_a_home_already_registered(store, work, home, capsys):
    (home / "link").symlink_to(work.home)
    assert main([*ADD, "--home", str(home / "link")]) == 1
    assert work.name in one_error_line(capsys)
    # The same folder for another tool is that tool's own business.
    codex_sign_in(work.home, NEW_ID)
    codex = ["account", "add", "codex", "--tool", "codex", "--label", "work"]
    assert main([*codex, "--home", str(work.home)]) == 0


def test_symlinked_home_is_stored_as_given(store, home):
    (home / "real").mkdir()
    (home / ".claude").symlink_to(home / "real")
    (home / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"accountUuid": NEW_ID}})
    )
    assert main(ADD) == 0
    assert store.accounts()["new"].home == home / ".claude"


@pytest.mark.parametrize("clash", ["name", "home"])
def test_add_checks_again_before_saving(store, home, monkeypatch, clash, capsys):
    sign_in(home / ".claude", NEW_ID)
    other = Account("other", Tool.CLAUDE, Label.PERSONAL, home / ".claude")
    if clash == "name":
        other = replace(other, name="new", home=home / ".claude-b")
    meanwhile(monkeypatch, lambda: store.save_account(other))
    assert main(ADD) == 1
    assert "already" in one_error_line(capsys)
    assert store.accounts() == {other.name: other}
    assert store.identity_label(Tool.CLAUDE, NEW_ID) is Label.UNKNOWN


def test_add_refuses_a_home_of_an_unknown_user(store, home, folder, capsys):
    assert main([*ADD, "--home", "~no-such-user/.claude"]) == 2
    assert "~no-such-user" in one_error_line(capsys)
    assert store.accounts() == {} and list(folder.iterdir()) == []


def test_second_agy_account_is_refused(store, home, capsys):
    agy = ["account", "add", "agy", "--tool", "agy", "--label", "personal"]
    assert main([*agy, "--home", "~/.agy-b"]) == 1
    assert "reported suspensions" in one_error_line(capsys)
    assert main([*agy, "--home", "~/.gemini/antigravity-cli"]) == 0
    capsys.readouterr()
    agy[2] = "agy-two"
    assert main(agy) == 1
    assert "reported suspensions" in one_error_line(capsys)
    assert set(store.accounts()) == {"agy"}


def test_adding_agy_says_what_its_label_covers(home, capsys):
    agy = ["account", "add", "agy", "--tool", "agy", "--label", "personal"]
    assert main(agy) == 0
    note = "past agy conversations now count as"
    assert f"{note} personal too" in capsys.readouterr().out
    sign_in(home / ".claude", NEW_ID)
    assert main(ADD) == 0
    assert note not in capsys.readouterr().out


# account label


@pytest.fixture
def agreed(monkeypatch):
    """What was asked about, all answered yes."""
    questions = []

    def confirm(lines, **options):
        assert options.get("default", False) is False
        questions.append("\n".join(lines))
        return True

    monkeypatch.setattr(account_commands, "confirm", confirm)
    return questions


def labels(store):
    """Of every login and account."""
    logins = {
        (tool, login): store.identity_label(tool, login)
        for tool in Tool
        for login in store.identities(tool)
    }
    return logins, {a.name: a.label for a in store.accounts().values()}


@pytest.mark.parametrize(
    "target", [["claude-home"], ["--identity", f"claude:{WORK_ID}"]]
)
def test_relabelling_a_labelled_login_is_asked_about(
    store, work, personal, target, monkeypatch, capsys
):
    sign_in(personal.home, WORK_ID)
    before = labels(store)
    argv = ["account", "label", *target, "personal"]

    assert main(argv) == 1  # there is no terminal
    output = capsys.readouterr().out
    assert "login aaaaaaaa: work becomes personal" in output
    assert "account claude-work: work becomes personal" in output
    assert "account claude-home" not in output  # it is personal already
    assert "terminal" in output and WORK_ID not in output
    assert labels(store) == before

    monkeypatch.setattr(account_commands, "confirm", lambda lines: False)
    assert main(argv) == 1
    assert "Nothing was changed" in one_error_line(capsys)
    assert labels(store) == before


def test_relabelling_after_a_yes(store, work, personal, agreed):
    sign_in(personal.home, WORK_ID)
    assert main(["account", "label", "claude-home", "personal"]) == 0
    assert len(agreed) == 1
    assert store.identity_label(Tool.CLAUDE, WORK_ID) is Label.PERSONAL
    assert store.accounts()["claude-work"].label is Label.PERSONAL


def test_labelling_another_account_too_is_asked_about(store, home, agreed):
    for name in ("one", "two"):
        add(store, name, label=Label.UNKNOWN, home=home / f".claude-{name}")
        sign_in(home / f".claude-{name}", NEW_ID)
        store.save_account(replace(store.accounts()[name], identity=NEW_ID))
    assert main(["account", "label", "one", "work"]) == 0
    [question] = agreed
    assert "account two: unknown becomes work" in question


def test_labelling_that_changes_nothing_else_is_not_asked_about(
    store, work, personal, agreed
):
    assert main(["account", "label", "claude-work", "work"]) == 0
    assert agreed == []
    # Changing an account's own label asks even when a new unlabelled login is in it.
    sign_in(personal.home, NEW_ID)
    assert main(["account", "label", "claude-home", "work"]) == 0
    assert len(agreed) == 1
    assert "account claude-home: personal becomes work" in agreed[0]


@pytest.mark.parametrize("change", ["login", "label"])
def test_a_yes_covers_only_what_was_asked_about(
    store, work, personal, monkeypatch, capsys, change
):
    def confirm(lines):
        if change == "login":
            sign_in(work.home, NEW_ID)
        else:
            store.save_account(replace(personal, identity=WORK_ID, label=Label.WORK))
        return True

    monkeypatch.setattr(account_commands, "confirm", confirm)
    assert main(["account", "label", "claude-work", "personal"]) == 1
    assert "changed meanwhile" in one_error_line(capsys)
    assert store.identity_label(Tool.CLAUDE, WORK_ID) is Label.WORK
    assert store.accounts()["claude-work"].label is Label.WORK


def test_label_changes_the_account_and_its_login(agreed, store, work):
    assert main(["account", "label", work.name, "personal"]) == 0
    assert store.accounts()[work.name].label is Label.PERSONAL
    assert store.identity_label(Tool.CLAUDE, WORK_ID) is Label.PERSONAL


def test_label_reaches_every_account_of_that_login(agreed, store, work, home):
    add(store, "twin", identity=WORK_ID, home=home / ".claude-twin")
    add(store, "codex", Tool.CODEX, identity=WORK_ID, home=home / ".codex")
    assert main(["account", "label", work.name, "personal"]) == 0
    labels = {name: a.label for name, a in store.accounts().items()}
    assert labels["twin"] is Label.PERSONAL and labels["codex"] is Label.WORK


def test_label_is_refused_when_the_login_cannot_be_read(store, work, capsys):
    (work.home / ".claude.json").write_text("{")
    assert main(["account", "label", work.name, "personal"]) == 1
    one_error_line(capsys)
    # Signed out: the recorded login may not be the next one.
    (work.home / ".claude.json").unlink()
    assert main(["account", "label", work.name, "personal"]) == 1
    one_error_line(capsys)
    assert store.accounts()[work.name] == work
    assert store.identity_label(Tool.CLAUDE, WORK_ID) is Label.WORK


def test_label_of_an_agy_account_covers_its_conversations(
    agreed, store, home, work, capsys
):
    add(store, "agy", Tool.AGY, home=home / ".gemini" / "antigravity-cli")
    assert main(["account", "label", "agy", "personal"]) == 0
    assert store.accounts()["agy"].label is Label.PERSONAL
    note = "past agy conversations now count as personal too"
    assert note in capsys.readouterr().out
    assert main(["account", "label", work.name, "personal"]) == 0
    assert "agy" not in capsys.readouterr().out


def test_failed_login_label_leaves_the_account_alone(
    agreed, store, work, monkeypatch, capsys
):
    sign_in(work.home, NEW_ID)
    fail_writing(monkeypatch, "identities.json")
    assert main(["account", "label", work.name, "personal"]) == 1
    one_error_line(capsys)
    assert store.accounts()[work.name] == work


@pytest.mark.parametrize(
    "target", [["claude-work"], ["--identity", "claude:" + WORK_ID]]
)
def test_failed_account_write_says_what_changed(
    agreed, store, work, monkeypatch, capsys, target
):
    fail_writing(monkeypatch, "accounts.json")
    assert main(["account", "label", *target, "personal"]) == 1
    error = one_error_line(capsys)
    assert "login is now labelled personal" in error
    assert "no account was changed" in error
    assert store.identity_label(Tool.CLAUDE, WORK_ID) is Label.PERSONAL
    assert store.accounts()[work.name] == work


def test_label_is_refused_if_the_account_changed_meanwhile(
    store, work, monkeypatch, capsys
):
    changed = replace(work, extra_args=("--x",))
    meanwhile(monkeypatch, lambda: store.save_account(changed))
    assert main(["account", "label", work.name, "personal"]) == 1
    assert "changed" in one_error_line(capsys)
    assert store.accounts()[work.name] == changed
    assert store.identity_label(Tool.CLAUDE, WORK_ID) is Label.WORK


def test_label_of_a_missing_account_is_an_error(work, capsys):
    assert main(["account", "label", "nobody", "work"]) == 1
    assert "nobody" in one_error_line(capsys)


@pytest.mark.parametrize("given", [WORK_ID, WORK_ID[:8]])
def test_label_by_identity_updates_its_accounts(
    agreed, store, work, personal, given, capsys
):
    argv = ["account", "label", "--identity", f"claude:{given}", "personal"]
    assert main(argv) == 0
    assert store.identity_label(Tool.CLAUDE, WORK_ID) is Label.PERSONAL
    assert store.accounts()[work.name].label is Label.PERSONAL
    output = capsys.readouterr().out
    assert work.name in output and WORK_ID not in output
    assert personal.name not in output


def test_label_by_identity_accepts_one_not_seen_before(store, capsys):
    argv = ["account", "label", "--identity", f"codex:{NEW_ID}", "work"]
    assert main(argv) == 0
    assert store.identity_label(Tool.CODEX, NEW_ID) is Label.WORK
    assert "not seen before" in capsys.readouterr().out


def test_ambiguous_short_identity_is_refused(store, capsys):
    store.set_identity_label(Tool.CLAUDE, "aaaaaaaa-1", Label.WORK)
    store.set_identity_label(Tool.CLAUDE, "aaaaaaaa-2", Label.WORK)
    argv = ["account", "label", "--identity", "claude:aaaaaaaa", "personal"]
    assert main(argv) == 1
    one_error_line(capsys)
    assert store.identity_label(Tool.CLAUDE, "aaaaaaaa-1") is Label.WORK


def test_an_exact_identity_wins_over_longer_ones(agreed, store):
    store.set_identity_label(Tool.CLAUDE, "aaaaaaaa", Label.WORK)
    store.set_identity_label(Tool.CLAUDE, "aaaaaaaa-2", Label.WORK)
    argv = ["account", "label", "--identity", "claude:aaaaaaaa", "personal"]
    assert main(argv) == 0
    assert store.identity_label(Tool.CLAUDE, "aaaaaaaa") is Label.PERSONAL
    assert store.identity_label(Tool.CLAUDE, "aaaaaaaa-2") is Label.WORK


@pytest.mark.parametrize("given", ["aaaaaaa", "x", NEW_ID[:7]])
def test_identity_under_8_characters_is_refused(store, work, given, capsys):
    before = store.identities(Tool.CLAUDE)
    argv = ["account", "label", "--identity", f"claude:{given}", "personal"]
    assert main(argv) == 2
    assert "8 characters" in one_error_line(capsys)
    assert store.identities(Tool.CLAUDE) == before


# account list, default, remove


def test_list_shows_the_state_of_every_login(store, work, personal, home, capsys):
    sign_in(personal.home, NEW_ID)
    broken = add(store, "broken", identity="dddddddd-1", home=home / ".claude-d")
    (broken.home / ".claude.json").write_text("{")
    add(store, "late", home=home / ".claude-late")
    add(store, "codex", Tool.CODEX, home=home / ".codex")
    add(store, "agy", Tool.AGY, home=home / ".gemini")
    add(store, "out", Tool.CODEX, home=home / ".codex-b", identity=WORK_ID)
    assert main(["account", "list"]) == 0
    output = capsys.readouterr().out
    lines = {line.split()[0]: line for line in output.splitlines()}
    assert "signed in as recorded" in lines[work.name]
    assert "default" in lines[work.name] and str(work.home) in lines[work.name]
    assert "different login" in lines[personal.name]
    assert "personal" in lines[personal.name]
    assert "default" not in lines[personal.name]
    assert "login cannot be read" in lines["broken"]
    assert "not recorded" in lines["late"]
    assert "agy names no login" in lines["agy"]
    assert "not signed in" in lines["codex"] and "not signed in" in lines["out"]
    for hidden in (WORK_ID, NEW_ID, HOME_ID, "a@b.example"):
        assert hidden not in output


def test_list_without_accounts_says_how_to_add_one(capsys):
    assert main(["account", "list"]) == 0
    assert "cerberus account add" in capsys.readouterr().out


def test_list_keeps_stored_text_on_its_line(store, home, capsys):
    add(store, "odd", home=home / "a\nb\x1b[2J")
    assert main(["account", "list"]) == 0
    output = capsys.readouterr().out
    assert output.count("\n") == 2 and "\x1b" not in output


def test_default_must_exist(store, work, personal, capsys):
    assert main(["account", "default", "nobody"]) == 1
    one_error_line(capsys)
    assert store.default() == work.name
    assert main(["account", "default", personal.name]) == 0
    assert store.default() == personal.name


def test_remove_keeps_the_tools_folder(store, work, capsys):
    assert main(["account", "remove", work.name]) == 0
    output = capsys.readouterr().out
    assert "kept" in output and str(work.home) in output
    assert "no default" in output
    assert (work.home / ".claude.json").exists()
    assert store.accounts() == {}
    assert main(["account", "remove", work.name]) == 1
    one_error_line(capsys)


def test_removed_account_leaves_its_pins_as_errors(
    store, work, personal, folder, home, capsys, started, monkeypatch
):
    store.pin(folder, personal.name)
    store.pin(home / "other", personal.name)
    store.pin(home / "third", work.name)
    assert main(["account", "remove", personal.name]) == 0
    output = capsys.readouterr().out
    assert str(folder) in output and str(home / "other") in output
    assert str(home / "third") not in output
    assert "with that name again" in output and "cerberus pin --clear" in output
    # Never the default instead.
    assert main(["run"]) == 1
    error = one_error_line(capsys)
    assert "with that name again" in error and "cerberus pin --clear" in error
    assert started.calls == []
    monkeypatch.setattr(cli, "confirm", lambda lines: True)
    assert main(["pin", "--clear"]) == 0
    assert store.pin_for(folder) is None
    assert main(["run"]) == 0


def test_remove_needs_readable_pins_to_warn_about(store, work, home, capsys):
    store.pin(home, work.name)
    (home / ".local/state/cerberus/pins.json").write_text("{")
    assert main(["account", "remove", work.name]) == 1
    assert "pins.json" in one_error_line(capsys)
    assert store.accounts() == {work.name: work}


# pin


def test_pin_must_name_an_account(store, work, folder, capsys):
    assert main(["pin", "nobody"]) == 1
    one_error_line(capsys)
    assert store.pin_for(folder) is None
    assert main(["pin", work.name]) == 0
    assert store.pin_for(folder) == (folder, work.name)


def test_pin_shows_what_applies_and_why(store, work, personal, folder, capsys):
    assert main(["pin"]) == 0
    output = capsys.readouterr().out
    assert "No pin" in output and work.name in output and "default" in output
    store.pin(folder.parent, personal.name)
    assert main(["pin"]) == 0
    output = capsys.readouterr().out
    assert personal.name in output and f"pinned at {folder.parent}" in output


def test_pin_without_a_choice_says_so(store, personal, capsys):
    assert main(["pin"]) == 0
    output = capsys.readouterr().out
    assert "No pin" in output and "cerberus account default" in output


def test_pin_to_a_missing_account_is_an_error(store, work, folder, capsys):
    store.pin(folder, "gone")
    assert main(["pin"]) == 1
    assert "gone" in capsys.readouterr().err


@pytest.fixture
def pin_answers(monkeypatch):
    """Questions about a pin, answered with what is put in the list, or no."""
    questions, answers = [], []

    def confirm(lines, **options):
        assert options.get("default", False) is False
        questions.append("\n".join(lines))
        return answers.pop() if answers else False

    monkeypatch.setattr(cli, "confirm", confirm)
    return questions, answers


@pytest.mark.parametrize("place", ["here", "above"])
def test_a_pin_to_the_other_label_is_asked_about(
    store, work, personal, folder, pin_answers, place, capsys
):
    questions, answers = pin_answers
    pinned = folder if place == "here" else folder.parent
    store.pin(pinned, work.name)
    assert main(["pin", personal.name]) == 1
    assert "Nothing was changed" in one_error_line(capsys)
    [question] = questions
    assert "claude-work (work)" in question and "claude-home (personal)" in question
    assert store.pin_for(folder) == (pinned, work.name)
    answers.append(True)
    assert main(["pin", personal.name]) == 0
    assert store.pin_for(folder) == (folder, personal.name)


def test_a_pin_goes_by_who_is_signed_in(store, work, personal, folder, pin_answers):
    store.pin(folder, work.name)
    sign_in(personal.home, WORK_ID)
    assert main(["pin", personal.name]) == 0
    assert pin_answers[0] == []


def test_a_pin_of_or_to_the_unknown_is_asked_about(
    store, work, personal, folder, pin_answers
):
    questions, _ = pin_answers
    store.pin(folder, "gone")
    assert main(["pin", work.name]) == 1
    store.pin(folder, work.name)
    sign_in(work.home, NEW_ID)
    sign_in(personal.home, NEW_ID)
    assert main(["pin", personal.name]) == 1
    assert "gone (no such account)" in questions[0]
    assert "claude-work (unknown)" in questions[1]
    # The same account is no change, whoever it is.
    assert main(["pin", work.name]) == 0


def test_a_first_pin_is_not_asked_about(store, personal, folder, pin_answers):
    assert main(["pin", personal.name]) == 0
    assert pin_answers[0] == []


def test_unpinning_names_what_applies_next(
    store, work, personal, folder, pin_answers, capsys
):
    questions, answers = pin_answers
    store.pin(folder, work.name)
    assert main(["pin", "--clear"]) == 1
    assert "the default account claude-work (work)" in questions[-1]
    store.pin(folder.parent, personal.name)
    assert main(["pin", "--clear"]) == 1
    assert f"claude-home (personal), pinned at {folder.parent}" in questions[-1]
    assert store.pin_for(folder) == (folder, work.name)
    answers.append(True)
    assert main(["pin", "--clear"]) == 0
    assert store.pin_for(folder) == (folder.parent, personal.name)


def test_a_pin_that_changes_during_the_question_is_left_alone(
    store, work, personal, folder, monkeypatch, capsys
):
    store.pin(folder, work.name)

    def confirm(lines):
        store.pin(folder, "third")
        return True

    monkeypatch.setattr(cli, "confirm", confirm)
    assert main(["pin", personal.name]) == 1
    assert "changed meanwhile" in one_error_line(capsys)
    assert store.pin_for(folder) == (folder, "third")


def test_pin_clear_removes_only_this_folders_pin(store, work, folder, capsys):
    store.pin(folder, work.name)
    store.pin(folder.parent, work.name)
    assert main(["pin", "--clear"]) == 0
    assert store.pin_for(folder) == (folder.parent, work.name)
    assert f"{folder.parent}" in capsys.readouterr().out
    assert main(["pin", "--clear"]) == 0
    output = capsys.readouterr().out
    assert "no pin of its own" in output and "still applies" in output
    assert store.pin_for(folder) == (folder.parent, work.name)


# usage


def gives(monkeypatch, usages):
    monkeypatch.setattr(cli, "gather", lambda accounts, store: usages)


def strict(text):
    def refuse(name):
        raise AssertionError(name)

    return json.loads(text, parse_constant=refuse)


def test_usage_json_is_valid(work, personal, monkeypatch, capsys):
    windows = (Window("week", 40.5, "Jan 1", 4_100_000_000.0),)
    known = Usage(windows, math.inf, measured_at=1797000000.0)
    gives(monkeypatch, {work.name: known, personal.name: Usage(error="timed out")})
    assert main(["usage", "--json"]) == 0
    data = strict(capsys.readouterr().out)
    assert set(data) == {work.name, personal.name}
    assert data[work.name]["unlimited"] is True
    assert data[work.name]["credits"] is None
    window = data[work.name]["windows"][0]
    assert window["name"] == "week" and window["percent_left"] == 40.5
    assert data[personal.name]["error"] == "timed out"
    assert data[personal.name]["unlimited"] is False
    assert data[personal.name]["measured_at"] is None


def test_usage_and_pin_show_the_label_of_who_is_signed_in(
    store, work, personal, folder, monkeypatch, capsys
):
    sign_in(work.home, HOME_ID)
    sign_in(personal.home, NEW_ID)
    failed = Usage(error="timed out")
    gives(monkeypatch, {work.name: failed, personal.name: failed})
    assert main(["usage", "--json"]) == 0
    data = strict(capsys.readouterr().out)
    assert data[work.name]["label"] == "personal"
    assert data[personal.name]["label"] == "unknown"
    assert main(["usage"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "personal" in lines[0] and "work " not in lines[0].replace("-work", "")
    assert main(["pin", work.name]) == 0
    assert f"{work.name} (personal)" in capsys.readouterr().out
    assert main(["pin"]) == 0
    assert "(claude, personal)" in capsys.readouterr().out


def test_usage_and_pin_do_not_ask_codex_who_is_signed_in(
    store, home, monkeypatch, capsys
):
    add(store, "codex", Tool.CODEX, identity=WORK_ID, home=home / ".codex")
    gives(monkeypatch, {"codex": Usage(error="timed out")})
    assert main(["usage"]) == main(["pin", "codex"]) == 0
    assert "(work)" in capsys.readouterr().out
    assert codex_starts(home) == []


def test_usage_without_accounts(capsys):
    assert main(["usage", "--json"]) == 0
    assert strict(capsys.readouterr().out) == {}
    assert main(["usage"]) == 0
    assert "cerberus account add" in capsys.readouterr().out


@pytest.mark.parametrize("encoding", ["ascii", "latin-1"])
def test_usage_replaces_what_the_output_cannot_show(work, monkeypatch, encoding):
    windows = tuple(Window(f"window {n}", n, None) for n in range(20))
    monkeypatch.setattr(cli, "gather", lambda *_: {work.name: Usage(windows)})
    out = io.TextIOWrapper(io.BytesIO(), encoding=encoding)
    monkeypatch.setattr(sys, "stdout", out)

    assert main(["usage"]) == 0

    out.flush()
    assert b"window 0 100% used" in out.buffer.getvalue()


def test_usage_table_fits_the_terminal(work, monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "60")
    gives(monkeypatch, {work.name: Usage(error="a long reason " * 20)})
    assert main(["usage"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert work.name in line and "unknown" in line and 40 < len(line) <= 60


def test_usage_asks_the_tools(store, home, capsys):
    add(store, "codex", Tool.CODEX, home=home / ".codex")
    assert main(["usage"]) == 0
    assert "unknown: not signed in" in capsys.readouterr().out


# Errors


@pytest.mark.parametrize(
    "argv", [["run"], ["continue"], ["usage"], ["pin"], ["account", "list"], ADD]
)
def test_damaged_store_is_one_line(home, argv, capsys):
    config = home / ".config" / "cerberus"
    config.mkdir(parents=True)
    (config / "accounts.json").write_text("{")
    assert main(argv) == 1
    assert "accounts.json" in one_error_line(capsys)


def test_ctrl_c_during_login_saves_nothing(home, store, monkeypatch):
    (home / "claude.in").unlink()

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(account_commands.subprocess, "run", interrupted)
    monkeypatch.setattr(
        type(ADAPTERS[Tool.CLAUDE]),
        "signed_in",
        lambda self, account: False,
    )
    assert main(ADD) == 130
    assert store.accounts() == {}


def test_command_replaces_its_own_process(work, folder, home):
    """End to end, with nothing in the process replaced by a stand-in."""
    code = "import sys; from cerberus.cli import main; sys.exit(main())"
    argv = [sys.executable, "-c", code, "run", "--", "hi"]
    (home / "claude.plan").unlink()
    result = subprocess.run(argv, capture_output=True, timeout=30, check=False)
    assert result.returncode == 0
    assert calls(home) == [["hi"]]


@not_root
def test_a_full_identity_needs_no_past_sessions(home, store, locked, capsys):
    account = add(store, "codex", Tool.CODEX, identity="known", home=home / ".codex")
    codex_session(account.home, home)
    locked(account.home / "sessions")
    full = "0f8fad5b-d9cb-469f-a165-70867728950e"

    assert main(["account", "label", "--identity", f"codex:{full}", "work"]) == 0
    assert store.identity_label(Tool.CODEX, full) is Label.WORK
    assert main(["account", "label", "--identity", f"codex:{full[:9]}x", "work"]) == 1
    assert "whole ID" in one_error_line(capsys)


def test_an_exact_past_identity_wins_over_longer_ones(home, store, capsys):
    account = add(store, "codex", Tool.CODEX, identity="known", home=home / ".codex")
    for name, owner in (("c1", "past-login"), ("c2", "past-login-2")):
        codex_session(account.home, home, name, owner)

    assert main(["account", "label", "--identity", "codex:past-login", "work"]) == 0
    assert store.identities(Tool.CODEX) == {"known", "past-login"}
    assert "not seen before" not in capsys.readouterr().out


def test_continue_stops_if_agys_list_cannot_be_read(
    home, store, folder, started, monkeypatch, capsys
):
    account = add(store, "agy", Tool.AGY, home=home / ".gemini/antigravity-cli")
    agy_database(account.home, ("a1", "x", None, json.dumps([folder.as_uri()])))
    monkeypatch.setattr(agy, "_copy_unchanged", lambda files, target: False)

    assert main(["continue", "agy"]) == 1
    assert "keeps writing" in one_error_line(capsys)
    assert started.calls == []
