"""Regression tests for code-review fixes across all Cerberus subsystems."""

import io
import json
import os
import stat
import subprocess
import termios
import time
from dataclasses import replace
from pathlib import Path

import pytest
from fakes import (
    agy_database,
    agy_transcript,
    codex_meta,
    codex_user,
    not_root,
    write_records,
)

from cerberus import confirm as confirm_module
from cerberus import (
    doctor_checks,
    doctor_files,
    doctor_split,
    migrate,
    migrate_archive,
    migrate_checks,
    migrate_registry,
    migrate_staging,
    migrate_state,
    migrate_texts,
    migrate_undo,
    migrate_walk,
    picker,
    picker_command,
)
from cerberus import usage as usage_module
from cerberus.adapters import adapter_for, agy, claude, codex, codex_server
from cerberus.adapters.base import check_session_id, folder_entries
from cerberus.cli import main
from cerberus.labels import label_advice, label_changes
from cerberus.marks import Color, Look
from cerberus.migrate_files import MigrationError
from cerberus.models import Account, Label, Tool, Usage, Window
from cerberus.output import age_text, one_line, safe_print
from cerberus.past_use import PastUse, _brought, labels_in
from cerberus.pins import pin_question, unpin_question
from cerberus.sessions import SessionIndex
from cerberus.store import StoreError
from cerberus.terminal import Keys
from cerberus.usage_bars import bars
from cerberus.usage_table import table, used_text

# 1. Session ID validation / argument injection


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "-x",
        "--dangerously-skip-permissions",
        "abc\x00def",
        "has space",
        "line\nbreak",
        "ctrl\x1bseq",
    ],
)
def test_resume_args_rejects_unsafe_session_ids(bad_id):
    with pytest.raises(ValueError, match="invalid session ID"):
        check_session_id(bad_id)
    for tool in Tool:
        with pytest.raises(ValueError, match="invalid session ID"):
            adapter_for(tool).resume_args(bad_id)


# 2. labels._before_adding TypeError and --label unknown


def test_label_advice_before_adding_handles_none_account_identity_and_unknown(
    store, home
):
    unsaved = Account("fresh", Tool.CLAUDE, Label.WORK, home / ".claude-fresh")
    advice = label_advice(unsaved, "12345678-aaaa-bbbb", store)
    assert "12345678" in advice
    assert "--label unknown" not in advice
    assert "--label LABEL" in advice


def test_label_changes_sanitizes_newlines_and_asks_on_own_label_change(store, home):
    work = Account(
        "work", Tool.CLAUDE, Label.WORK, home / ".claude-work", identity="old-id-1234"
    )
    store.save_account(work)
    changes = label_changes(store, Tool.CLAUDE, "new-id-5678", Label.PERSONAL, work)
    assert any("account work: work becomes personal" in line for line in changes)

    store.set_identity_label(Tool.CLAUDE, "ab\ncdefgh", Label.WORK)
    nl_changes = label_changes(store, Tool.CLAUDE, "ab\ncdefgh", Label.PERSONAL, None)
    assert nl_changes and all("\n" not in line for line in nl_changes)


# 3. codex_server error handling & "error": null


def test_codex_server_converts_oserror_in_read_and_end_to_server_error(monkeypatch):
    class BrokenPipe:
        def __init__(self):
            self.closed = False

        def write(self, data):
            return len(data)

        def close(self):
            self.closed = True
            raise OSError("broken pipe")

        def fileno(self):
            raise ValueError("I/O operation on closed file")

    class FakeProc:
        pid = 999999
        returncode = 0
        stdin = BrokenPipe()
        stdout = BrokenPipe()

    conv = codex_server._Conversation(FakeProc(), time.monotonic() + 5)
    with pytest.raises(codex_server.ServerError):
        conv._read()
    # _end must swallow cleanup OSError/ValueError cleanly.
    codex_server._end(FakeProc())


def test_codex_server_allows_null_error_field():
    class FakeProc:
        def __init__(self):
            self.sent = []
            self.stdin = self

        def write(self, data):
            self.sent.append(bytes(data))
            return len(data)

    conv = codex_server._Conversation(FakeProc(), time.monotonic() + 5)
    conv._lines.append(b'{"id": 1, "error": null, "result": {"ok": true}}')
    assert conv.request(1, "initialize", {}) == {"ok": True}


# 4. Agy fail-closed parse_agy & remove_stale_copies resilience


def test_parse_agy_fails_closed_on_unreadable_bucket():
    payload = {
        "command": {
            "data": {
                "groups": [
                    {
                        "name": "Gemini",
                        "buckets": [
                            {"remaining_fraction": 0.9, "window": "weekly"},
                            {"remaining_fraction": "bad", "window": "5h"},
                        ],
                    }
                ]
            }
        }
    }
    assert agy.parse_agy(payload) == ()


def test_agy_remove_stale_copies_continues_after_error(home, monkeypatch):
    state = home / ".local" / "state" / "cerberus"
    state.mkdir(parents=True)
    first = state / "agy-a"
    second = state / "agy-b"
    first.mkdir()
    second.mkdir()
    old = time.time() - 7200
    os.utime(first, (old, old))
    os.utime(second, (old, old))

    real_rmtree = agy.shutil.rmtree

    def flaky(path):
        if Path(path) == first:
            raise OSError("busy")
        real_rmtree(path)

    monkeypatch.setattr(agy.shutil, "rmtree", flaky)
    agy.remove_stale_copies()
    assert first.exists()
    assert not second.exists()


# 5. Dangling symlinks in folder_entries & ClaudeAdapter.identity


def test_folder_entries_raises_on_dangling_symlink(home):
    link = home / "projects"
    link.symlink_to(home / "missing")
    with pytest.raises(FileNotFoundError):
        folder_entries(link)


def test_claude_identity_returns_empty_string_on_dangling_state_symlink(home):
    work = Account("w", Tool.CLAUDE, Label.WORK, home / ".claude-work")
    work.home.mkdir()
    (work.home / ".claude.json").symlink_to(home / "nowhere")
    assert claude.ClaudeAdapter().identity(work) == ""


# 6. past_use edge cases with None timestamps and 0


def test_past_use_labels_in_keeps_unknown_on_corrupted_line_and_zero_timestamp():
    uses = [PastUse("/h", "id-1", Label.WORK, 5000, {"s1": 1000})]
    assert Label.UNKNOWN in labels_in("/h", Label.PERSONAL, "s1", {None}, uses)

    zero_uses = [PastUse("/h", "id-1", Label.WORK, 5000, {"s1": 0})]
    assert labels_in("/h", Label.PERSONAL, "s1", {0, 10}, zero_uses) == (
        Label.PERSONAL,
    )


def test_past_use_brought_keeps_untimestamped_sessions():
    use = PastUse("/old", "id-1", Label.WORK, 5000, {"s1": None, "s2": 100})
    brought = _brought(use, "/new", {"s1": frozenset({None})})
    assert brought.prompts == {"s1": None}


# 7. Store caching & error non-caching + SessionIndex st_ino / merge


@not_root
def test_store_past_uses_does_not_cache_error_state(home, store, locked):
    assert store.past_uses() == []
    state = store.state_folder
    state.mkdir(parents=True, exist_ok=True)
    locked(state)
    with pytest.raises(StoreError):
        store.past_uses()


def test_session_index_invalidates_on_inode_change_and_merges_concurrent_saves(
    home, store
):
    repo = home / "repo"
    repo.mkdir()
    acc = Account("w", Tool.CLAUDE, Label.WORK, home / ".claude-work")
    acc.home.mkdir()
    store.save_account(acc)

    proj = acc.home / "projects" / claude.project_dir_name(repo)
    p1 = write_records(
        proj / "s1.jsonl",
        {"type": "user", "cwd": str(repo), "message": {"content": "hello world"}},
    )
    p2 = write_records(
        proj / "s2.jsonl",
        {"type": "user", "cwd": str(repo), "message": {"content": "other title"}},
    )
    os.utime(p1, (1000, 1000))

    idx1 = SessionIndex(store)
    idx2 = SessionIndex(store)
    assert idx1.read_any(p1).title == "hello world"
    assert idx2.read_any(p2).title == "other title"
    idx1.save()
    idx2.save()
    data = json.loads((store.state_folder / "sessions.json").read_text())
    assert str(p1) in data["entries"] and str(p2) in data["entries"]

    # Replace p1 with a new file of identical size & mtime (different inode).
    replacement = proj / "s1.tmp"
    write_records(
        replacement,
        {"type": "user", "cwd": str(repo), "message": {"content": "HELLO WORLD"}},
    )
    assert replacement.stat().st_size == p1.stat().st_size
    os.utime(replacement, (1000, 1000))
    os.replace(replacement, p1)
    assert SessionIndex(store).read_any(p1).title == "HELLO WORLD"


# 8. account --identity validation & signed-out Claude state


def test_label_identity_rejects_agy_control_chars_and_unknown_short_prefix(
    home, store, capsys
):
    assert main(["account", "label", "--identity", "agy:12345678", "work"]) == 2
    assert "names no login" in capsys.readouterr().err
    assert main(["account", "label", "--identity", "claude:abcd\nefgh", "work"]) == 2
    assert "spaces or control" in capsys.readouterr().err
    assert main(["account", "label", "--identity", "claude:12345678", "work"]) == 1
    assert "whole ID" in capsys.readouterr().err


def test_account_list_shows_not_signed_in_for_signed_out_claude(home, store, capsys):
    acc = Account(
        "work", Tool.CLAUDE, Label.WORK, home / ".claude-work", identity="id-12345678"
    )
    acc.home.mkdir()
    store.save_account(acc)
    assert main(["account", "list"]) == 0
    assert "not signed in" in capsys.readouterr().out


# 9. confirm() fails closed on termios.error


def test_confirm_fails_closed_on_termios_error(monkeypatch):
    class FakeTTY(io.StringIO):
        def isatty(self):
            return True

        def fileno(self):
            return 0

    def boom(*_args):
        raise termios.error(5, "Input/output error")

    monkeypatch.setattr(confirm_module.termios, "tcflush", boom)
    monkeypatch.setattr(confirm_module.os, "isatty", lambda _fd: True)
    stdin = FakeTTY("y\n")
    stdout = FakeTTY()
    # A y typed before the question could be seen may still be waiting.
    assert confirm_module.confirm(["Proceed?"], stdin=stdin, stdout=stdout) is False

    class FailingReadTTY(FakeTTY):
        def readline(self, *_args):
            raise OSError("hung up")

    assert (
        confirm_module.confirm(["Proceed?"], stdin=FailingReadTTY(), stdout=FakeTTY())
        is False
    )


# 10. output.one_line, age_text, safe_print, pins sanitization


def test_output_preserves_multi_spaces_clamps_age_and_handles_ascii():
    assert (
        one_line("chmod 600 '/home/a/My  Work/x'") == "chmod 600 '/home/a/My  Work/x'"
    )
    assert one_line("a\n  b\x1b[2Jc") == "a b [2Jc"
    assert age_text(-120) == "0m"

    class AsciiStream(io.StringIO):
        encoding = "ascii"

    out = AsciiStream()
    safe_print("work → personal", file=out)
    assert "\\u2192" in out.getvalue()


def test_pins_sanitizes_newlines_in_folder_names(home, store):
    parent = home / "line1\nFake prompt"
    child = parent / "sub"
    child.mkdir(parents=True)
    work = Account("work", Tool.CLAUDE, Label.WORK, home / ".claude-work")
    personal = Account("home", Tool.CLAUDE, Label.PERSONAL, home / ".claude")
    store.save_account(work)
    store.save_account(personal)
    store.pin(parent, "work")
    store.pin(child, "home")
    question = unpin_question(store, child)
    assert question is not None and "\n" not in question
    assert pin_question(store, parent, "home") is not None


# 11. doctor safety & edge cases


def test_doctor_own_paths_skips_symlinked_roots(home, store):
    external = home / "dotfiles"
    external.mkdir()
    secret = external / "shared.txt"
    secret.write_text("hi")
    secret.chmod(0o644)
    store.config_folder.parent.mkdir(parents=True, exist_ok=True)
    store.config_folder.symlink_to(external)

    check = doctor_files.private_files(store)
    assert check.status == "warn"  # it says that it did not look there
    assert stat.S_IMODE(secret.stat().st_mode) == 0o644


def test_doctor_caches_flags_symlink_and_boolean_version(home, store):
    store.state_folder.mkdir(parents=True)
    (store.state_folder / "sessions.json").symlink_to(home / "nowhere")
    (store.state_folder / "usage.json").write_text('{"version": true, "entries": {}}')
    check = doctor_files.caches(store)
    assert check.status == "warn"
    assert len(check.change) == 2


@not_root
def test_doctor_login_file_keeps_fail_when_second_agy_path_unreadable(home, locked):
    parent = home / "locked"
    sub = parent / "agy"
    sub.mkdir(parents=True)
    token = sub / "antigravity-oauth-token"
    token.write_text("x")
    token.chmod(0o644)
    # Lock a sibling directory that acts as second path's unreadable parent?
    # Instead, make ../antigravity-oauth-token an unreadable-stat error via symlink loop.
    loop = parent / "antigravity-oauth-token"
    loop.symlink_to(loop)
    acc = Account("agy", Tool.AGY, Label.PERSONAL, sub)
    res = doctor_checks.login_file(acc)
    assert res.status == "fail" and "chmod 600" in res.detail


def test_doctor_label_warns_when_live_identity_is_unreadable(home, store):
    acc = Account("w", Tool.CLAUDE, Label.WORK, home / ".claude-work", identity="id-1")
    store.save_account(acc)
    store.set_identity_label(Tool.CLAUDE, "id-1", Label.WORK)
    res = doctor_checks.label(acc, lambda: doctor_checks.Login(True, ""), store)
    assert res.status == "warn" and "See identity" in res.detail


def test_doctor_split_renaming_escapes_json_chars_and_finishing_checks_symlink(home):
    personal = home / 'dir "quoted"'
    work = home / 'work "quoted"'
    (personal / "plugins").mkdir(parents=True)
    orig = json.dumps({"p": f"{personal}/plugins/x"})
    (personal / "plugins" / "installed_plugins.json").write_text(orig)
    again = work / "plugins.cerberus-again"
    again.mkdir(parents=True)
    (again / "installed_plugins.json").write_text(orig)
    cmds = doctor_split._renaming(personal, work / "plugins")
    assert cmds
    subprocess.run(cmds[0], shell=True, check=True)
    assert json.loads((again / "installed_plugins.json").read_text()) == {
        "p": f"{work}/plugins/x"
    }
    assert "test ! -L" in doctor_split._finishing(work / "projects")


# 12. Picker, Terminal & Usage fixes


def test_picker_pin_agreed_toctou_does_not_flip_unpin_into_pin(home, store):
    folder = home / "repo"
    folder.mkdir()
    work = Account("work", Tool.CLAUDE, Label.WORK, home / ".claude-work")
    personal = Account("home", Tool.CLAUDE, Label.PERSONAL, home / ".claude")
    store.save_account(work)
    store.save_account(personal)
    store.set_default("home")
    store.pin(folder, "work")

    state = picker_command._picker_state([work, personal], store, folder)
    asked = picker_command._change(state, picker.Action.PIN, store, folder)
    assert asked.asking is True and "Unpin" in asked.message

    # Another process unpins before user presses 'y'.
    store.unpin(folder)
    after = picker_command._change(asked, picker.Action.PIN_AGREED, store, folder)
    assert "changed meanwhile" in after.message
    assert store.pin_for(folder) is None


def test_picker_d_confirms_work_default_and_allows_personal_default(home, store):
    folder = home / "repo"
    folder.mkdir()
    work = Account("work", Tool.CLAUDE, Label.WORK, home / ".claude-work")
    personal = Account("home", Tool.CLAUDE, Label.PERSONAL, home / ".claude")
    store.save_account(work)
    store.save_account(personal)

    state = picker_command._picker_state([work, personal], store, folder)
    # Selected is work (index 0): pressing d asks first.
    asked = picker_command._change(state, picker.Action.DEFAULT, store, folder)
    assert asked.asking is True and asked.asking_action is picker.Action.DEFAULT_AGREED
    assert store.default() is None
    # Answering 'y' makes work the default.
    next_state, action = picker.on_key(asked, "y")
    assert action is picker.Action.DEFAULT_AGREED
    done = picker_command._change(next_state, action, store, folder)
    assert store.default() == "work"
    assert not done.asking

    # Selecting personal and pressing d sets it immediately without asking.
    on_personal = replace(done, selected=1)
    immediate = picker_command._change(
        on_personal, picker.Action.DEFAULT, store, folder
    )
    assert not immediate.asking and store.default() == "home"


def test_picker_shows_asking_prompt_on_short_terminal_and_no_false_bar_paint(home):
    rows = tuple(
        picker.Row(
            Account(f"a{i}", Tool.CLAUDE, Label.WORK, home / f".c{i}"),
            Label.WORK,
            Usage((Window("─" * 20, 100.0, None),), measured_at=1000),
            False,
            False,
        )
        for i in range(4)
    )
    st = picker.State(rows, 0, message="[y/N] Confirm?", folder="~", asking=True)
    lines = picker.render(st, 60, height=3, now=1000)
    assert len(lines) <= 3
    assert any("[y/N] Confirm?" in line for line in lines)

    # Narrow render (no bars drawn) must not color 20-dash window name as a bar.
    colored = picker.render(
        replace(st, asking=False, message=""), 70, now=1000, look=Look(Color.INDEXED)
    )
    assert "\x1b[38;" not in colored[2] and "\x1b[2m" not in colored[2]


def test_keys_split_osc_st_does_not_emit_spurious_escape():
    decoder = Keys()
    assert decoder.feed(b"\x1b]11;rgb:0/0/0\x1b") == []
    assert decoder.expire() == []


def test_usage_fallback_preserves_live_error_when_cache_expired(home, store):
    acc = Account("w", Tool.CLAUDE, Label.WORK, home / ".claude-work", identity="id-1")
    entry = {
        "tool": "claude",
        "home": str(acc.home),
        "identity": "id-1",
        "usage": {
            "windows": [["5h", 50.0, None, time.time() - 60]],
            "credits": None,
            "measured_at": time.time() - 120,
            "error": None,
        },
    }
    failed = Usage(error="claude exited with status 1")
    res = usage_module._fallback(acc, "id-1", entry, failed)
    assert res == failed


def test_usage_bars_cuts_huge_credits_and_used_text_handles_edge_values(home):
    acc = Account("work", Tool.CODEX, Label.WORK, home / ".codex")
    huge = Usage((Window("a" * 25, 1e-8, None),), credits=1e40, measured_at=1000)
    rendered = bars([acc], {"work": huge}, 1000, 60, Look())
    assert all(len(line) <= 60 for line in rendered.splitlines())
    assert used_text(Window("w", 1e-8, None)) == "99% used"
    assert used_text(Window("w", float("nan"), None)) == "100% used"
    assert used_text(Window("w", 150.0, None)) == "0% used"

    unlabelled = Account("u", Tool.CLAUDE, Label.UNKNOWN, home / ".c")
    assert "unlabelled" in table([unlabelled], {"u": Usage(error="err")}, 1000, 80)


# 13. Migration fixes


def test_migrate_texts_path_text_does_not_double_home_on_symlinked_home(
    tmp_path, monkeypatch
):
    real_home = tmp_path / "real_home"
    real_home.mkdir()
    link_home = tmp_path / "link_home"
    link_home.symlink_to(real_home)
    monkeypatch.setenv("HOME", str(link_home))
    (real_home / ".claude").mkdir()
    shown = migrate_texts.path_text(link_home / ".claude" / "projects")
    assert "(really " not in shown


def test_migrate_registry_rewritten_rejects_broken_symlink_before_reading(home):
    plugins = home / ".claude" / "plugins"
    plugins.mkdir(parents=True)
    reg = plugins / "installed_plugins.json"
    reg.symlink_to(home / "missing.json")
    with pytest.raises(migrate.MigrationError, match="not a file"):
        migrate_registry.rewritten(
            reg, (str(plugins),), home / ".claude-work" / "plugins"
        )


def test_migrate_walk_ignores_dir_jsonl_and_requires_companion_delimiter(home):
    proj = home / "projects" / "p1"
    proj.mkdir(parents=True)
    (proj / "a.jsonl").write_text("{}\n")
    (proj / "dir.jsonl").mkdir()
    (proj / "artifacts").mkdir()
    (proj / "a").mkdir()
    walked = migrate_walk.walk(home / "projects")
    assert proj / "a.jsonl" in walked.transcripts
    assert proj / "dir.jsonl" not in walked.transcripts
    assert proj / "a" in walked.parts[proj / "a.jsonl"]
    assert proj / "artifacts" not in walked.parts[proj / "a.jsonl"]
    assert proj / "artifacts" in walked.orphans


def test_migrate_checks_does_not_pass_over_a_process_it_may_not_read(
    tmp_path, monkeypatch
):
    hidden = tmp_path / "proc/103"
    hidden.mkdir(parents=True)
    (hidden / "stat").write_bytes(b"103 (claude) S 1 1 1\n")
    (hidden / "comm").write_bytes(b"claude\n")
    for name in ("stat", "comm"):
        (hidden / name).chmod(0)
    monkeypatch.setattr(migrate_checks, "_PROC", tmp_path / "proc")
    if os.getuid() != 0:
        with pytest.raises(MigrationError, match="cannot tell whether Claude"):
            migrate_checks.claude_processes()


def test_migrate_checks_ignores_zombies_and_detects_node_claude(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    proc.mkdir()
    # Zombie claude process -> ignored
    z = proc / "101"
    z.mkdir()
    (z / "stat").write_bytes(b"101 (claude) Z 1 1 1\n")
    (z / "comm").write_bytes(b"claude\n")
    (z / "cmdline").write_bytes(b"claude\x00")
    # Node.js claude-code process -> detected
    n = proc / "102"
    n.mkdir()
    (n / "stat").write_bytes(b"102 (node) S 1 1 1\n")
    (n / "comm").write_bytes(b"node\n")
    (n / "cmdline").write_bytes(b"/usr/bin/node\x00/opt/claude-code/cli.js\x00")
    monkeypatch.setattr(migrate_checks, "_PROC", proc)
    assert migrate_checks._from_proc() == [102]


def test_migrate_staging_recognizes_rewritten_list_for_symlinked_plugins(home):
    real_plugins = home / "shared-plugins"
    real_plugins.mkdir()
    (real_plugins / "p1").mkdir()
    personal = home / ".claude"
    personal.mkdir()
    (personal / "plugins").symlink_to(real_plugins)
    work = home / ".claude-work"
    work.mkdir()
    orig = real_plugins / "installed_plugins.json"
    orig.write_text(
        json.dumps({"plugins": {"p1": [{"installPath": f"{personal}/plugins/p1"}]}})
    )
    staging = work / "plugins.cerberus-staging"
    staging.mkdir()
    (staging / "p1").mkdir()
    staged_list = staging / "installed_plugins.json"
    staged_list.write_bytes(orig.read_bytes())
    migrate_registry.rewrite_staged(staging, personal, work)

    spare = migrate_staging._spare("plugins", personal, work, {})
    assert spare("installed_plugins.json") is True


def test_migrate_undo_release_keeps_undo_when_between_item_restored(home):
    state = home / "state"
    state.mkdir()
    personal = home / ".claude"
    work = home / ".claude-work"
    (personal / "projects").mkdir(parents=True)
    work.mkdir()
    (work / "projects").symlink_to(personal / "projects")
    manifest = migrate_state.Manifest(
        state="done",
        hashes={"projects/p/s.jsonl": "file:" + "0" * 64},
        copied=(),
        personal=personal,
        work=work,
        links={"projects": str(personal / "projects")},
        done=("projects",),
        undo="20261226-120000",
    )
    migrate_state.save(manifest, state)
    migrate_undo._release(manifest, state)
    reloaded = migrate_state.load(state)
    assert reloaded is not None and reloaded.undo == "20261226-120000"


def test_codex_and_agy_resolved_none_does_not_match_none(home, monkeypatch):
    monkeypatch.setattr(codex, "resolved", lambda _p: None)
    c_acc = Account("c", Tool.CODEX, Label.WORK, home / ".codex")
    write_records(
        c_acc.home / "sessions/2026/12/25/rollout-2026-12-25T00-00-00-c1.jsonl",
        codex_meta("c1", "/repo", "acct-w"),
        codex_user("hi"),
    )
    assert codex.CodexAdapter().sessions(c_acc, home / "repo") == []

    monkeypatch.setattr(agy, "resolved", lambda _p: None)
    a_acc = Account("a", Tool.AGY, Label.PERSONAL, home / ".gemini")
    agy_database(a_acc.home, ("a1", "t", "2026-12-25T00:00:00Z", '["file:///repo"]'))
    agy_transcript(a_acc.home, "a1", "hi")
    assert agy.AgyAdapter().conversations(a_acc, home / "repo") == {}


def test_migrate_archive_rechecks_before_same_fs_move(home):
    state = home / "state"
    personal = home / ".claude"
    work = home / ".claude-work"
    src = personal / "projects" / "p" / "s1.jsonl"
    dst = state / "archive" / "claude" / "p" / "s1.jsonl"
    copy = work / "projects" / "p" / "s1.jsonl"
    src.parent.mkdir(parents=True)
    copy.parent.mkdir(parents=True)
    src.write_text("changed\n")
    copy.write_text("original\n")
    part = migrate_archive._Part(src, dst, copy, {"": "file:" + "0" * 64})
    with pytest.raises(migrate.MigrationError, match="changed since it was checked"):
        migrate_archive._move(part, lambda _msg: None)
    assert src.exists() and not dst.exists()


def test_doctor_says_that_a_linked_folder_of_its_own_was_not_checked(home, store):
    store.set_default("x")
    real = home / "elsewhere"
    store.config_folder.rename(real)
    store.config_folder.symlink_to(real)
    (real / "accounts.json").chmod(0o644)

    found = doctor_files.private_files(store)

    assert found.status == "warn"
    assert "is a link, so it was not checked" in found.detail
