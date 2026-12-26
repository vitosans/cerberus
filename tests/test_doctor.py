import builtins
import hashlib
import io
import json
import os
import re
import stat
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
from fakes import (
    AGY_TIME,
    agy_database,
    agy_transcript,
    assert_stops,
    codex_meta,
    codex_server,
    codex_sign_in,
    codex_user,
    fake_tool,
    not_root,
    read_pids,
    sleeping_claude,
    write_records,
)
from migration import OLD, PROJECT, no_claude, world

from cerberus import doctor
from cerberus.adapters import ADAPTERS
from cerberus.cli import main
from cerberus.doctor import run
from cerberus.migrate_files import MigrationError
from cerberus.migrate_status import state_text
from cerberus.migrate_undo import undo
from cerberus.models import Account, Label, Tool
from cerberus.sessions import SessionIndex

__all__ = ["no_claude", "world"]  # fixtures

CODEX_ID = "cccccccc-codex-full-0001"
OTHER_ID = "dddddddd-other-full-0002"
SHARED = ("CLAUDE.md", "rules", "agents", "skills", "commands")
LOGIN_FILES = (
    ".claude/.credentials.json",
    ".claude-work/.credentials.json",
    ".codex/auth.json",
    ".gemini/antigravity-cli/antigravity-oauth-token",
)
STATUS = {"claude": ["auth", "status"], "agy": ["login", "--status"]}
# Says its version, and is signed in while NAME.out does not exist.
TOOL = """
if sys.argv[1:] == ['--version']:
    print('{name} 1.2.3 (secret build)')
if sys.argv[1:] == {status!r}:
    sys.exit(os.path.exists({out!r}))
"""


class Terminal(io.StringIO):
    def isatty(self):
        return True


class Script(Terminal):
    """Answers in order. None is Ctrl-C."""

    def __init__(self, *answers, asked):
        super().__init__()
        self.answers, self.asked = list(answers), asked

    def readline(self, *args):
        self.asked()
        answer = self.answers.pop(0)
        if answer is None:
            raise KeyboardInterrupt
        return f"{answer}\n"


@pytest.fixture(autouse=True)
def tools(home, monkeypatch):
    """All three tools, signed in, alone on PATH. Nothing real can be reached."""
    for name in ("claude", "codex", "agy"):
        script = TOOL.format(
            name=name, status=STATUS.get(name), out=str(home / f"{name}.out")
        )
        fake_tool(home, name, script + (codex_server(home) if name == "codex" else ""))
    monkeypatch.setenv("PATH", str(home / "bin"))
    for adapter in ADAPTERS.values():
        for name in adapter.scrub:
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
def codex(world):
    account = Account(
        "codex", Tool.CODEX, Label.WORK, world.home / ".codex", identity=CODEX_ID
    )
    world.store.save_account(account)
    world.store.set_identity_label(Tool.CODEX, CODEX_ID, Label.WORK)
    codex_sign_in(account.home, CODEX_ID)
    codex_session(account, "c1")
    return account


@pytest.fixture
def agy(world):
    folder = world.home / ".gemini" / "antigravity-cli"
    account = Account("agy", Tool.AGY, Label.PERSONAL, folder)
    world.store.save_account(account)
    agy_database(folder, ("a1", "Title", AGY_TIME, "[]"))
    old(agy_transcript(folder, "a1", "Hi"))
    return account


@pytest.fixture
def healthy(world, codex, agy):
    """All in order: separated, shared where it should be, private."""
    for item in SHARED:
        path = world.personal.home / item
        path.write_text("shared") if "." in item else path.mkdir()
        (world.work.home / item).symlink_to(path)
    installed = world.registry(world.personal)
    del installed["plugins"]["gone@shop"]  # it leads nowhere
    world.put_json(world.plugins / "installed_plugins.json", installed)
    world.apply()
    for name in LOGIN_FILES:
        world.put(world.home / name, "secret token").chmod(0o600)
    return world


def old(path, when=OLD):
    os.utime(path, (when, when))
    return path


def codex_session(account, name, owner=CODEX_ID, *, when=OLD, **extra):
    file = f"rollout-2026-12-25T10-00-00-{name}.jsonl"
    path = account.home / "sessions" / "2026" / "12" / "25" / file
    write_records(path, codex_meta(name, owner=owner, **extra), codex_user("Hi"))
    return old(path, when)


def snapshot(home, *left_out):
    """What every path in the home is, without what the fake tools log."""
    logs = {"claude.json", "codex.json", "agy.json", "codex.starts", "codex.requests"}
    found = {}
    for path in sorted(home.rglob("*")):
        name = str(path.relative_to(home))
        if name in logs or name in left_out:
            continue
        info = path.lstat()
        content = b""
        if path.is_symlink():
            content = os.readlink(path).encode()
        elif path.is_file():
            content = path.read_bytes()
        found[name] = (info.st_mode, hashlib.sha256(content).hexdigest())
    return found


def changes(before, after):
    names = before.keys() | after.keys()
    return {name for name in names if before.get(name) != after.get(name)}


def results(world):
    return run(world.store, SessionIndex(world.store))


def check(world, name, group="claude-work"):
    """The one check of that name in the group."""
    [found] = [c for c in results(world) if c.group == group and c.name == name]
    return found


@pytest.fixture
def fix(world, monkeypatch):
    """Run doctor --fix at a terminal. Gives its code and what it printed."""

    def command(*answers, asked=lambda output: None):
        output = Terminal()
        script = Script(*answers, asked=lambda: asked(output.getvalue()))
        monkeypatch.setattr(sys, "stdin", script)
        monkeypatch.setattr(sys, "stdout", output)
        monkeypatch.setattr(sys, "stderr", output)
        code = main(["doctor", "--fix"])
        assert script.answers == []
        return code, output.getvalue()

    return command


# The whole report


def test_a_healthy_home_has_nothing_wrong(healthy, capsys):
    found = results(healthy)
    assert [c for c in found if c.status not in ("ok", "note")] == []
    assert all(c.fix is None for c in found)
    assert main(["doctor"]) == 0


def test_the_report_reads_without_colour(healthy, capsys):
    main(["doctor"])
    lines = capsys.readouterr().out.splitlines()
    headings = [line for line in lines if line and not line.startswith(" ")]
    assert headings[:-1] == [
        "claude-home (claude, personal)",
        "claude-work (claude, work)",
        "codex (codex, work)",
        "agy (agy, personal)",
        "Cerberus",
        "Leftovers",
    ]
    rows = [line.split()[0] for line in lines if line.startswith("  ")]
    assert set(rows) == {"ok", "note"}
    counts = f"{rows.count('ok')} ok, {rows.count('note')} note, 0 warn, 0 fail"
    assert headings[-1] == counts


def test_a_failure_gives_exit_code_1(healthy, capsys):
    (healthy.home / "agy.out").touch()
    assert main(["doctor"]) == 1
    assert capsys.readouterr().out.splitlines()[-1].endswith("1 fail")


def test_warnings_alone_give_exit_code_0(healthy, capsys):
    (healthy.work.home / "rules").unlink()
    assert main(["doctor"]) == 0
    assert " 1 warn, 0 fail" in capsys.readouterr().out


@pytest.mark.parametrize("state", ["healthy", "broken"])
def test_plain_doctor_changes_nothing(healthy, state, capsys):
    if state == "broken":
        break_everything(healthy)
    before = snapshot(healthy.home)
    times = {path: path.lstat().st_mtime_ns for path in healthy.home.rglob("*")}
    main(["doctor"])
    assert snapshot(healthy.home) == before
    changed = {p for p, when in times.items() if p.lstat().st_mtime_ns != when}
    tools = {healthy.personal.home, healthy.work.home, healthy.home / ".codex"}
    tools.add(healthy.home / ".gemini")
    assert not any(p.is_relative_to(tool) for p in changed for tool in tools)


def break_everything(world):
    (world.work.home / "rules").unlink()
    (world.work.home / "agents").unlink()
    (world.work.home / "agents").symlink_to(world.home / "nowhere")
    world.state.chmod(0o755)
    (world.state / "pins.json").write_text('{"version": 1, "pins": {}}')
    (world.state / "pins.json").chmod(0o644)
    world.put(world.state / "sessions.json", "cut off").chmod(0o600)
    world.put_json(world.personal.home / "settings.json", {"theme": "hidden-value"})
    world.put(world.home / ".zshrc", "cld() {\n  claude -c\n}\n")
    world.put(world.personal.home / "bash.log", "secret command")
    (world.personal.home / ".credentials.json").chmod(0o644)


def test_one_crashing_check_does_not_stop_others(healthy, monkeypatch, capsys):
    def crash(*args):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(doctor.checks, "sessions", crash)
    found = check(healthy, "sessions")
    assert (found.status, found.detail) == ("fail", "could not check")
    assert check(healthy, "clean-up").status == "note"
    assert main(["doctor"]) == 1
    output = capsys.readouterr()
    assert "secret detail" not in output.out + output.err


def test_output_has_no_setting_values(healthy, capsys):
    break_everything(healthy)
    healthy.put_json(
        healthy.work.home / "settings.json",
        {"env": {"TOKEN": "hidden-token"}, "apiKeyHelper": "hidden-helper"},
    )
    main(["doctor"])
    output = capsys.readouterr().out
    assert "apiKeyHelper, env, theme" in output
    for secret in (
        "hidden",
        "TOKEN",
        "secret",
        "someone",
        "@secret.example",
        CODEX_ID,
        "Private diary",
    ):
        assert secret not in output


def test_login_files_are_never_opened(healthy, monkeypatch, capsys):
    opened = []

    def record(module, name):
        real = getattr(module, name)

        def recording(file, *args, **kwargs):
            opened.append(Path(str(file)).name)
            return real(file, *args, **kwargs)

        monkeypatch.setattr(module, name, recording)

    for module in (builtins, io, os):
        record(module, "open")
    main(["doctor"])
    assert "accounts.json" in opened
    assert not {Path(name).name for name in LOGIN_FILES} & set(opened)


def test_without_accounts(home, capsys):
    assert main(["doctor"]) == 0
    assert "cerberus account add" in capsys.readouterr().out
    assert not (home / ".local").exists()


def test_a_damaged_accounts_file_is_a_failure(healthy, capsys):
    (healthy.store.config_folder / "accounts.json").write_text("{")
    assert main(["doctor"]) == 1
    output = capsys.readouterr().out
    assert "accounts.json" in output
    assert "Leftovers" in output


def test_other_damaged_records_are_a_failure(healthy):
    (healthy.state / "pins.json").write_text("{")
    found = check(healthy, "records", "Cerberus")
    assert found.status == "fail" and "pins.json" in found.detail


# Tools and logins


def test_the_version_is_shown(healthy):
    for group in ("claude-work", "codex", "agy"):
        found = check(healthy, "tool", group)
        assert found.status == "ok" and "1.2.3" in found.detail
        assert "secret" not in found.detail


def test_a_missing_tool_is_a_failure(healthy):
    (healthy.home / "bin" / "claude").unlink()
    found = check(healthy, "tool")
    assert (found.status, "not installed" in found.detail) == ("fail", True)
    assert check(healthy, "login").status == "fail"
    assert check(healthy, "tool", "agy").status == "ok"


@pytest.mark.parametrize("script", ["sys.exit(3)", "print('hello')"])
def test_a_tool_without_a_version_is_a_failure(healthy, script):
    fake_tool(healthy.home, "agy", script)
    found = check(healthy, "tool", "agy")
    assert found.status == "fail" and "hello" not in found.detail


def test_slow_tools_are_stopped(healthy, monkeypatch):
    monkeypatch.setattr(doctor, "_TOOL_TIME", 1.0)
    pids = sleeping_claude(healthy.home)
    monkeypatch.setenv("PATH", f"{healthy.home / 'bin'}:/usr/bin:/bin")
    begun = time.monotonic()
    found = [c for c in results(healthy) if c.group == "claude-work"]
    assert time.monotonic() - begun < 5
    named = {c.name: c for c in found}
    for name in ("tool", "login"):
        assert named[name].status == "fail" and "in time" in named[name].detail
    assert_stops(*read_pids(pids))


def test_tools_are_asked_at_the_same_time(healthy):
    """Each gives its version only once the other has been asked for its own."""
    for name, other in (("claude", "agy"), ("agy", "claude")):
        wait = (
            "import time\n"
            f"open({str(healthy.home / name)!r} + '.asked', 'w').close()\n"
            "end = time.time() + 5\n"
            f"while not os.path.exists({str(healthy.home / other)!r} + '.asked'):\n"
            "    assert time.time() < end\n"
            "    time.sleep(0.01)\n"
            "print('1.2.3')"
        )
        fake_tool(healthy.home, name, wait)
    assert check(healthy, "tool", "agy").status == "ok"


@pytest.mark.parametrize(
    ("group", "command"),
    [("claude-work", "auth login"), ("agy", "login")],
)
def test_signed_out_is_a_failure(healthy, group, command):
    assert check(healthy, "login", group).status == "ok"
    tool = "claude" if group == "claude-work" else group
    (healthy.home / f"{tool}.out").touch()
    found = check(healthy, "login", group)
    assert found.status == "fail"
    assert f"cerberus run {group} -- {command}" in found.detail


def test_codex_is_asked_through_its_server(healthy, codex):
    assert check(healthy, "login", "codex").status == "ok"
    (codex.home / "fake-login.json").unlink()
    assert check(healthy, "login", "codex").status == "fail"


def test_the_identity_is_the_recorded_one(healthy):
    for group in ("claude-work", "codex"):
        assert check(healthy, "identity", group).status == "ok"


def test_another_login_is_a_warning(healthy, codex):
    codex_sign_in(codex.home, OTHER_ID)
    found = check(healthy, "identity", "codex")
    assert found.status == "warn"
    assert "cerberus account label codex work|personal" in found.detail
    assert OTHER_ID not in found.detail


def test_an_unreadable_login_is_a_warning(healthy):
    (healthy.work.home / ".claude.json").write_text("cut off")
    found = check(healthy, "identity")
    assert found.status == "warn" and "cannot be read" in found.detail


def test_a_login_that_was_never_recorded_is_a_warning(healthy, codex):
    healthy.store.save_account(replace(codex, identity=None))
    found = check(healthy, "identity", "codex")
    assert found.status == "warn" and "not recorded" in found.detail


@pytest.mark.parametrize("signed_in", [True, False])
def test_agy_names_no_login(healthy, signed_in):
    if not signed_in:
        (healthy.home / "agy.out").touch()
    found = check(healthy, "identity", "agy")
    assert found.status == "ok" and "cannot verify" in found.detail


def test_the_label_is_that_of_the_login(healthy, codex):
    assert check(healthy, "label", "codex").status == "ok"
    codex_sign_in(codex.home, OTHER_ID)
    assert "no label" in check(healthy, "label", "codex").detail
    healthy.store.set_identity_label(Tool.CODEX, OTHER_ID, Label.PERSONAL)
    found = check(healthy, "label", "codex")
    assert found.status == "warn" and "personal" in found.detail


def test_an_unlabelled_account_is_a_warning(healthy, agy):
    healthy.store.save_account(replace(agy, label=Label.UNKNOWN))
    found = check(healthy, "label", "agy")
    assert found.status == "warn"
    assert "cerberus account label agy work|personal" in found.detail


@pytest.mark.parametrize(
    ("group", "name"),
    list(zip(("claude-home", "claude-work", "codex", "agy"), LOGIN_FILES, strict=True)),
)
def test_a_login_file_others_can_read_is_a_failure(healthy, group, name):
    assert check(healthy, "login file", group).status == "ok"
    (healthy.home / name).chmod(0o640)
    found = check(healthy, "login file", group)
    assert found.status == "fail" and found.fix is None
    assert f"chmod 600 {healthy.home / name}" in found.detail


# Sessions


def test_past_logins_without_a_label(healthy, codex, capsys):
    assert check(healthy, "past logins", "codex").status == "ok"
    codex_session(codex, "c2", OTHER_ID)
    codex_session(codex, "c3", OTHER_ID, source="exec")
    found = check(healthy, "past logins", "codex")
    command = "cerberus account label --identity codex:dddddddd work|personal"
    assert found.status == "warn"
    assert command in found.detail and "2 past sessions" in found.detail
    assert OTHER_ID not in found.detail

    argv = command.replace("work|personal", "personal").split()[1:]
    assert main(argv) == 0
    assert healthy.store.identity_label(Tool.CODEX, OTHER_ID) is Label.PERSONAL
    assert check(healthy, "past logins", "codex").status == "ok"


@not_root
def test_labelling_needs_the_past_sessions(healthy, codex, locked, capsys):
    locked(codex.home / "sessions")
    argv = ["account", "label", "--identity", "codex:dddddddd", "work"]
    assert main(argv) == 1
    assert healthy.store.identities(Tool.CODEX) == {CODEX_ID}


@pytest.mark.parametrize("group", ["claude-home", "claude-work", "codex", "agy"])
def test_the_newest_session_can_be_read(healthy, group):
    found = check(healthy, "sessions", group)
    assert found.status == "ok" and "1 tried" in found.detail


def spoil(world, group, account):
    """Make every session one that says nothing Cerberus understands."""
    for path in account.home.rglob("*.jsonl"):
        old(write_records(path, {"kind": "new", "text": "secret"}))


def test_unreadable_sessions_are_a_failure(healthy, codex, agy):
    for account in (healthy.personal, codex, agy):
        spoil(healthy, account.name, account)
        found = check(healthy, "sessions", account.name)
        assert found.status == "fail"
        assert "format may have changed" in found.detail


def test_five_sessions_are_tried(healthy, codex):
    for number in range(5):
        path = codex_session(codex, f"n{number}")
        old(write_records(path, {"kind": "new"}), OLD + 10 + number)
    found = check(healthy, "sessions", "codex")
    assert found.status == "fail" and "5 tried" in found.detail
    old(codex_session(codex, "n2"), OLD + 12)
    found = check(healthy, "sessions", "codex")
    assert found.status == "ok" and "3 tried" in found.detail


def test_sessions_that_are_none_do_not_count(healthy, codex):
    for number in range(6):
        codex_session(codex, f"e{number}", when=OLD + 10, source="exec")
    path = codex_session(codex, "live")
    path.write_text('{"half')
    found = check(healthy, "sessions", "codex")
    assert found.status == "ok" and "1 tried" in found.detail


def test_no_sessions_is_no_problem(healthy, codex):
    for path in codex.home.rglob("*.jsonl"):
        path.unlink()
    found = check(healthy, "sessions", "codex")
    assert found.status == "ok" and "no sessions" in found.detail


def test_only_sessions_that_are_none(healthy, codex):
    codex_session(codex, "c1", source="exec")
    assert check(healthy, "sessions", "codex").status == "ok"


@pytest.mark.parametrize("damage", ["gone", "changed"])
def test_a_list_agy_changed_is_a_failure(healthy, agy, damage):
    database = agy.home / "conversation_summaries.db"
    database.unlink() if damage == "gone" else database.write_bytes(b"new" * 99)
    found = check(healthy, "sessions", "agy")
    assert found.status == "fail" and "format may have changed" in found.detail


@not_root
def test_sessions_that_cannot_be_listed_are_a_failure(healthy, codex, locked):
    locked(codex.home / "sessions")
    assert check(healthy, "sessions", "codex").status == "fail"
    assert check(healthy, "past logins", "codex").status == "fail"


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        (None, "30 days"),
        ({"cleanupPeriodDays": 90}, "90 days"),
        ({"cleanupPeriodDays": "secret"}, "unknown"),
        ("cut off", "unknown"),
    ],
)
def test_how_long_claude_keeps_sessions(healthy, settings, expected):
    path = healthy.work.home / "settings.json"
    if isinstance(settings, dict):
        healthy.put_json(path, settings)
    elif settings:
        healthy.put(path, settings)
    found = check(healthy, "clean-up")
    assert found.status == "note"
    assert expected in found.detail and "secret" not in found.detail
    assert "Claude deletes" in found.detail


# What the Claude accounts share


def test_shared_history_and_plugins(world):
    found = check(world, "history and plugins")
    assert found.status == "warn"
    for text in ("history and plugins", "shared", "cerberus migrate claude"):
        assert text in found.detail


def test_only_plugins_shared(world):
    world.work_projects.unlink()
    world.work_projects.mkdir()
    found = check(world, "history and plugins")
    assert found.status == "warn" and found.detail.startswith("plugins")


def test_separate_history_and_plugins(healthy):
    assert check(healthy, "history and plugins").status == "ok"


def test_partly_separate(world):
    world.apply(items=("projects",), lists=False)
    found = check(world, "history and plugins")
    assert (found.status, found.detail) == ("warn", state_text(world.store))
    assert "To separate the rest: cerberus migrate claude" in found.detail


def test_a_separation_that_was_interrupted(world):
    def stop(change):
        raise MigrationError("stopped")

    with pytest.raises(MigrationError):
        world.apply(report=stop)
    found = check(world, "history and plugins")
    assert (found.status, found.detail) == ("warn", state_text(world.store))
    assert "half done" in found.detail


def test_an_undo_that_is_half_done(healthy):
    data = {**healthy.saved(), "undo": "20261226-100000"}
    healthy.manifest.write_text(json.dumps(data))
    found = check(healthy, "history and plugins")
    assert found.status == "warn"
    assert "cerberus migrate claude --undo" in found.detail


def test_a_separation_that_was_undone(healthy):
    undo(healthy.state)
    found = check(healthy, "history and plugins")
    assert found.status == "warn"
    assert "undone" in found.detail and "cerberus migrate claude" in found.detail


def test_a_copy_that_went_missing(healthy):
    healthy.work_projects.rename(healthy.home / "moved")
    found = check(healthy, "history and plugins")
    assert found.status == "warn" and "projects" in found.detail


def test_a_damaged_manifest_is_a_failure(healthy):
    healthy.manifest.write_text("{")
    found = check(healthy, "history and plugins")
    assert found.status == "fail" and "claude.json" in found.detail


def test_accounts_that_share_nothing(world):
    for item in ("projects", "plugins"):
        (world.work.home / item).unlink()
    for item in SHARED:
        world.put(world.personal.home / item, "mine")
    assert check(world, "history and plugins").status == "ok"
    assert check(world, "shared files").status == "ok"


def test_without_an_account_to_share_with(healthy):
    healthy.store.remove_account("claude-home")
    assert check(healthy, "shared files").status == "note"


def test_the_shared_links_are_intact(healthy):
    assert check(healthy, "shared files").status == "ok"


@pytest.mark.parametrize("item", SHARED)
def test_a_missing_shared_link_is_fixable(healthy, item):
    (healthy.work.home / item).unlink()
    found = check(healthy, f"shared {item}")
    assert found.status == "warn" and found.fix is not None
    found.fix()
    assert os.readlink(healthy.work.home / item) == str(healthy.personal.home / item)
    assert check(healthy, "shared files").status == "ok"


def test_what_personal_does_not_have_is_not_missing(healthy):
    (healthy.work.home / "rules").unlink()
    (healthy.personal.home / "rules").rmdir()
    assert check(healthy, "shared files").status == "ok"


@pytest.mark.parametrize("kind", ["broken", "elsewhere", "file", "folder"])
def test_what_is_in_the_way_of_a_link_is_only_reported(healthy, fix, kind):
    path = healthy.work.home / "rules"
    path.unlink()
    if kind == "file":
        path.write_text("mine")
    elif kind == "folder":
        path.mkdir()
    else:
        path.symlink_to(healthy.home / ("gone" if kind == "broken" else "project"))
        (healthy.home / "project").mkdir()
    before = snapshot(healthy.home)
    found = check(healthy, "shared rules")
    assert (found.status, found.fix) == ("warn", None)
    fix()
    assert snapshot(healthy.home) == before


def test_settings_that_differ_are_named(healthy):
    assert check(healthy, "settings").status == "ok"
    healthy.put_json(healthy.personal.home / "settings.json", {"a": 1, "both": 2})
    healthy.put_json(healthy.work.home / "settings.json", {"b": 1, "both": 2})
    found = check(healthy, "settings")
    assert found.status == "warn" and "a, b" in found.detail
    assert "both" not in found.detail


def test_settings_that_cannot_be_read(healthy):
    healthy.put(healthy.personal.home / "settings.json", "[1")
    found = check(healthy, "settings")
    assert found.status == "warn" and "cannot be read" in found.detail


def test_plugin_paths_are_a_note_while_shared(world):
    (world.plugins / "cache/gone").mkdir()
    assert check(world, "plugin lists", "claude-home").status == "note"
    assert check(world, "plugin lists").status == "note"


def test_plugin_paths_that_lead_nowhere_are_a_warning(world):
    found = check(world, "plugin lists", "claude-home")
    assert found.status == "warn" and "1 leads nowhere" in found.detail


def test_plugin_paths_of_the_other_account_are_a_warning(healthy):
    for group in ("claude-home", "claude-work"):
        name = "claude-home" if group == "claude-work" else "claude-work"
        account = healthy.work if group == "claude-work" else healthy.personal
        other = healthy.personal if group == "claude-work" else healthy.work
        path = account.home / "plugins" / "installed_plugins.json"
        entries = [{"installPath": healthy.path(other)}]
        healthy.put_json(path, {"plugins": {"a@shop": entries}})
        found = check(healthy, "plugin lists", group)
        assert found.status == "warn" and name in found.detail


def test_a_plugin_list_that_cannot_be_read(healthy):
    healthy.put(healthy.work_plugins / "installed_plugins.json", "{")
    assert check(healthy, "plugin lists").status == "warn"


# Cerberus's own files


def test_own_files_that_others_can_read(healthy):
    assert check(healthy, "private files", "Cerberus").status == "ok"
    file = healthy.store.config_folder / "accounts.json"
    file.chmod(0o644)
    healthy.state.chmod(0o755)
    found = check(healthy, "private files", "Cerberus")
    assert found.status == "warn" and "accounts.json" in found.detail
    found.fix()
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert stat.S_IMODE(healthy.state.stat().st_mode) == 0o700


def test_one_file_that_cannot_be_made_private_does_not_stop_the_rest(
    healthy, monkeypatch
):
    files = [healthy.put(healthy.state / name, "x") for name in ("a", "b", "c")]
    for file in files:
        file.chmod(0o644)
    found = check(healthy, "private files", "Cerberus")
    real = Path.chmod

    def chmod(self, mode):
        if self == files[1]:
            raise PermissionError(1, "Operation not permitted")
        real(self, mode)

    monkeypatch.setattr(Path, "chmod", chmod)
    files[0].unlink()
    with pytest.raises(PermissionError):
        found.fix()
    assert [stat.S_IMODE(f.stat().st_mode) for f in files[1:]] == [0o644, 0o600]


def test_archived_originals_keep_their_modes(healthy):
    path = healthy.put(healthy.archived / PROJECT / "run.sh", "x")
    path.chmod(0o755)
    for folder in (healthy.archived, healthy.archived.parent):
        folder.chmod(0o700)
    assert check(healthy, "private files", "Cerberus").status == "ok"


@pytest.mark.parametrize("name", ["sessions.json", "usage.json"])
@pytest.mark.parametrize("content", ["cut off", "[]", "{}", '{"version": 1}'])
def test_a_damaged_cache(healthy, name, content):
    assert check(healthy, "caches", "Cerberus").status == "ok"
    path = healthy.put(healthy.state / name, content)
    found = check(healthy, "caches", "Cerberus")
    assert found.status == "warn" and name in found.detail
    found.fix()
    assert not path.exists()


def test_a_cache_that_was_repaired_meanwhile_is_kept(healthy):
    path = healthy.put(healthy.state / "usage.json", "cut off")
    found = check(healthy, "caches", "Cerberus")
    path.write_text('{"version": 1, "entries": {}}')
    found.fix()
    assert path.exists()


# Leftovers


def test_the_old_script_is_a_warning(healthy):
    name = "claude-accounts.sh"
    assert check(healthy, name, "Leftovers").status == "ok"
    healthy.put(healthy.home / "bin" / name, "echo")
    assert check(healthy, name, "Leftovers").status == "warn"


@pytest.mark.parametrize("name", ["claude-work", "cld"])
@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("{name}() {{\n  if true; then {{ x=${{HOME}}; }}; fi\n  claude\n}}\n", "warn"),
        ("function {name} {{ claude; }}\n", "warn"),
        ("{name} ()\n{{\n  claude\n}}\n# cerberus\n", "warn"),
        ("alias {name}='claude -c'\n", "warn"),
        ("{name}() {{\n  x=${{HOME}}\n  cerberus run claude-work\n}}\n", "ok"),
        ("alias {name}='cerberus continue'\n", "ok"),
        ("# {name}() {{ claude; }}\nmy-{name}() {{ claude; }}\n", "ok"),
        (None, "ok"),
    ],
)
def test_old_shell_functions(healthy, name, text, status):
    if text:
        real = healthy.put(healthy.home / "dotfiles/zshrc", text.format(name=name))
        (healthy.home / ".zshrc").symlink_to(real)
    assert check(healthy, f"{name} function", "Leftovers").status == status


def test_leftover_files_are_noted_with_sizes(healthy):
    names = ("command logs", "old login", "state copies")
    for name in names:
        assert check(healthy, name, "Leftovers").status == "ok"
    healthy.put(healthy.personal.home / "bash-commands.log", "x" * 2000)
    healthy.put(healthy.home / ".config/claude/.credentials.json", "x" * 3000)
    healthy.put(healthy.home / ".claude.json.tmp.1", "x" * 4000)
    healthy.put(healthy.work.home / ".claude.json.tmp.2", "x" * 1000)
    for name, size in zip(names, ("2 KB", "3 KB", "5 KB"), strict=True):
        found = check(healthy, name, "Leftovers")
        assert (found.status, found.fix) == ("note", None)
        assert size in found.detail


# --fix


def test_fix_lists_before_changing(healthy, fix):
    break_everything(healthy)
    before = snapshot(healthy.home)
    rules = healthy.work.home / "rules"
    seen = []

    def asked(output):
        if not seen:
            assert snapshot(healthy.home) == before
            first = output.split("[y]es")[0]
            assert "Cerberus's own files" in first
            assert "Files that belong to Claude" in first
            for text in (
                "~/.local/state/cerberus/pins.json: mode 644 becomes 600",
                "~/.local/state/cerberus: mode 755 becomes 700",
                "~/.local/state/cerberus/sessions.json: deleted",
                "~/.claude-work/rules",
                "~/.claude/rules",
                f"To undo: rm {rules}",
            ):
                assert text in first
        seen.append(output)

    code, _ = fix("y", "y", asked=asked)
    assert len(seen) == 2
    assert code == 1  # the login file that others can read is still there
    assert rules.is_symlink()


def test_fix_only_touches_owned_things(healthy, fix):
    break_everything(healthy)
    before = snapshot(healthy.home)
    fix("y", "n")
    own = {".local/state/cerberus", ".local/state/cerberus/pins.json"}
    own.add(".local/state/cerberus/sessions.json")
    assert changes(before, snapshot(healthy.home)) == own


def test_fix_makes_only_the_link_that_was_agreed_to(healthy, fix):
    for item in ("rules", "skills"):
        (healthy.work.home / item).unlink()
    before = snapshot(healthy.home)
    code, _ = fix("n", "y")
    assert code == 0
    assert changes(before, snapshot(healthy.home)) == {".claude-work/skills"}


@pytest.mark.parametrize("answers", [("", ""), ("n", "no"), (None,)])
def test_saying_no_changes_nothing(healthy, fix, answers):
    break_everything(healthy)
    before = snapshot(healthy.home)
    fix(*answers)
    assert snapshot(healthy.home) == before


def test_fix_is_refused_without_a_terminal(healthy, capsys):
    break_everything(healthy)
    before = snapshot(healthy.home)
    assert main(["doctor", "--fix"]) == 1
    output = "".join(capsys.readouterr())
    assert "terminal" in output and "~/.claude-work/rules" in output
    assert snapshot(healthy.home) == before


def test_fix_with_nothing_to_repair(healthy, fix):
    code, output = fix()
    assert code == 0 and "nothing" in output.lower()


def test_fix_never_replaces_what_appeared_meanwhile(healthy, fix):
    path = healthy.work.home / "rules"
    path.unlink()
    code, output = fix("y", asked=lambda output: path.write_text("mine"))
    assert code == 1
    assert path.read_text() == "mine"
    assert re.search(r"Could not .*rules", output)
