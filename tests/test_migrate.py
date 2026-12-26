import errno
import json
import os
import subprocess
from dataclasses import replace

import pytest
from fakes import not_root, write_records
from migration import OLD, PROJECT, contents, no_claude, tree_hash, world

from cerberus import migrate, migrate_checks, migrate_files, migrate_plan
from cerberus.migrate import MigrationError, archive, load, make_plan, undo
from cerberus.models import Label, Tool
from cerberus.sessions import SessionIndex

__all__ = ["no_claude", "world"]  # fixtures


def ids(sessions):
    return sorted(session.id for session in sessions)


def pretend_claude(folder, pid=4242, name="claude"):
    (folder / str(pid)).mkdir()
    (folder / str(pid) / "comm").write_text(f"{name}\n")
    (folder / str(pid) / "cmdline").write_bytes(b"")


# Planning


def test_plan_sorts_work_mixed_unknown_personal(world):
    plan = world.plan()
    assert ids(plan.copy) == ["w1"]
    assert ids(plan.ask) == ["m1"]
    assert ids(plan.unknown) == ["u1"]
    assert plan.memory == (world.projects / PROJECT / "memory",)
    assert plan.problems == ()


def test_plan_asks_about_work_with_unknown_evidence(world):
    world.session("x1", "w", "never-seen")
    world.session("x2", "p", "never-seen")
    plan = world.plan()
    assert "x1" in ids(plan.ask)
    assert "x2" in ids(plan.unknown)


def test_plan_changes_nothing(world):
    before = tree_hash(world.personal.home, world.work.home)
    plan = world.plan()
    assert tree_hash(world.personal.home, world.work.home) == before
    assert plan.bytes_needed > 0


def test_plan_finds_work_sessions_nobody_typed_in(world):
    path = world.projects / PROJECT / "s1.jsonl"
    write_records(path, {"type": "session-owner", "accountUuid": "w"})
    write_records(path.with_name("s2.jsonl"), {"type": "summary"})
    plan = world.plan()
    assert ids(plan.copy) == ["s1", "w1"]
    assert any("1 session file" in note for note in plan.notes)


def test_plan_mentions_work_folders_without_a_transcript(world):
    world.history(world.work, "w1", "m1", "lost")
    world.put(world.projects / PROJECT / "lost/subagents/a.jsonl", "agent")
    assert any("lost" in note for note in world.plan().notes)


@not_root
@pytest.mark.parametrize(
    "inside",
    [
        f".claude/projects/{PROJECT}/p1.jsonl",
        f".claude/projects/{PROJECT}/w1/subagents",
        f".claude/projects/{PROJECT}/memory/MEMORY.md",
        ".claude/plugins/cache/tool/run.sh",
        ".claude-work/history.jsonl",
    ],
)
def test_unreadable_files_are_listed_and_stop_the_apply(world, locked, inside):
    locked(world.home / inside)
    plan = world.plan()
    assert any(inside in problem for problem in plan.problems)
    with pytest.raises(MigrationError, match="cannot"):
        world.apply(plan=plan)
    assert world.work_projects.is_symlink()
    assert not world.manifest.exists()


@not_root
def test_unlistable_project_folder_stops_planning(world, locked):
    locked(world.projects / PROJECT)
    with pytest.raises(OSError):
        world.plan()


def test_a_work_transcript_that_is_a_link_stops_the_apply(world):
    world.original("w1").rename(world.home / "kept.jsonl")
    world.original("w1").symlink_to(world.home / "kept.jsonl")
    with pytest.raises(MigrationError, match="link"):
        world.apply()


def test_linked_memory_is_mentioned_and_never_offered(world):
    memory = world.projects / PROJECT / "memory"
    memory.rename(world.home / "notes")
    memory.symlink_to(world.home / "notes")
    plan = world.plan()
    assert plan.memory == ()
    assert any("memory" in note for note in plan.notes)


@pytest.mark.parametrize("text", ["{", "[]", '{"plugins": {"a": [{"x": "\\ud800"}]}}'])
def test_a_registry_that_cannot_be_rewritten_stops_the_apply(world, text):
    world.put(world.plugins / "installed_plugins.json", text)
    assert any("installed_plugins.json" in p for p in world.plan().problems)


# Who is who


def test_accounts_are_found(world):
    assert migrate_plan.find_accounts(world.store) == (world.personal, world.work)


def test_accounts_need_the_right_labels(world):
    world.store.save_account(replace(world.work, label=Label.PERSONAL))
    with pytest.raises(MigrationError, match="label"):
        migrate_plan.find_accounts(world.store)


@pytest.mark.parametrize("name", ["claude-home", "claude-work"])
def test_both_accounts_must_exist(world, name):
    world.store.remove_account(name)
    with pytest.raises(MigrationError, match="account"):
        migrate_plan.find_accounts(world.store)


def test_two_accounts_sharing_history_are_refused(world):
    other = replace(world.work, name="third", home=world.home / "third")
    other.home.mkdir()
    (other.home / "projects").symlink_to(world.projects)
    world.store.save_account(other)
    with pytest.raises(MigrationError, match="claude-work, third"):
        migrate_plan.find_accounts(world.store)


@pytest.mark.parametrize("state", ["{}", "{", '{"oauthAccount": {"accountUuid": "x"}}'])
def test_both_logins_must_be_as_recorded(world, state):
    (world.work.home / ".claude.json").write_text(state)
    with pytest.raises(MigrationError, match="claude-work"):
        migrate_plan.find_accounts(world.store)


# Checks before anything is written


def test_refuses_while_claude_runs(world, no_claude):
    plan = world.plan()
    pretend_claude(no_claude)
    with pytest.raises(MigrationError, match="4242.*background"):
        world.apply(plan=plan)
    assert not world.manifest.exists()
    assert world.work_projects.is_symlink()


@pytest.mark.parametrize("which", ["personal", "work"])
def test_refuses_while_a_session_is_registered(world, which):
    world.put(getattr(world, which).home / f"sessions/{os.getpid()}.json", "{}")
    with pytest.raises(MigrationError, match=str(os.getpid())):
        world.apply()


@not_root
def test_an_unreadable_session_registry_is_not_empty(world, locked):
    (world.work.home / "sessions").mkdir()
    locked(world.work.home / "sessions")
    with pytest.raises(MigrationError, match="cannot tell"):
        world.apply()


def test_other_programs_do_not_count_as_claude(world, no_claude):
    pretend_claude(no_claude, name="claude-desktop")
    assert world.apply().state == "done"


def test_processes_are_read_from_ps_without_proc(monkeypatch):
    monkeypatch.setattr(migrate_checks.sys, "platform", "darwin")
    listing = " 12 /usr/local/bin/claude\n 13 /bin/zsh\n 14 claude\n"
    monkeypatch.setattr(
        migrate_checks.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, listing, ""),
    )
    assert migrate_checks.claude_processes() == [12, 14]


def test_a_failing_ps_stops(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("no ps")

    monkeypatch.setattr(migrate_checks.sys, "platform", "darwin")
    monkeypatch.setattr(migrate_checks.subprocess, "run", fail)
    with pytest.raises(MigrationError, match="cannot tell"):
        migrate_checks.claude_processes()


def test_refuses_when_disk_is_short(world, monkeypatch):
    plan = world.plan()
    usage = migrate.shutil.disk_usage(world.home)
    short = usage._replace(free=int(plan.bytes_needed * 1.05))
    monkeypatch.setattr(migrate.shutil, "disk_usage", lambda path: short)
    with pytest.raises(MigrationError, match="space"):
        world.apply(plan=plan)
    assert not (world.work.home / "projects.cerberus-staging").exists()


def test_refuses_plugins_that_are_not_shared(world):
    world.work_plugins.unlink()
    world.work_plugins.mkdir()
    with pytest.raises(MigrationError, match="plugins"):
        world.apply()


def test_refuses_sessions_that_were_not_in_the_plan(world):
    plan = world.plan()
    extra = [replace(plan.copy[0], id="other")]
    with pytest.raises(MigrationError, match="plan"):
        migrate.apply(plan, extra, (), world.personal, world.work, world.state)


# Copying


def test_apply_copies_verifies_and_leaves_originals(world):
    before = tree_hash(world.projects)
    manifest = world.apply()
    assert manifest.state == "done"
    assert manifest.sessions == ("w1",)
    assert tree_hash(world.projects) == before
    assert not world.work_projects.is_symlink()
    copied = [p.name for p in (world.work_projects / PROJECT).iterdir()]
    assert sorted(copied) == ["w1", "w1.jsonl"]
    original, copy = world.original("w1"), world.copy("w1")
    assert copy.read_bytes() == original.read_bytes()
    assert copy.stat().st_mtime == OLD
    assert copy.stat().st_mode == original.stat().st_mode
    assert copy.stat().st_ino != original.stat().st_ino
    for folder in (world.work_projects, world.work_projects / PROJECT):
        assert folder.stat().st_mode & 0o777 == 0o700
    assert world.manifest.stat().st_mode & 0o777 == 0o600
    assert f"projects/{PROJECT}/w1.jsonl" in manifest.hashes


def test_companion_folder_and_chosen_memory_are_copied(world):
    world.apply(memory=True)
    copied = world.work_projects / PROJECT
    assert (copied / "w1/subagents/a.jsonl").read_text() == "agent work"
    assert os.readlink(copied / "w1/latest") == "subagents/a.jsonl"
    assert (copied / "memory/MEMORY.md").read_text() == "remember this"


def test_memory_that_was_not_chosen_stays(world):
    world.apply()
    assert not (world.work_projects / PROJECT / "memory").exists()


def test_chosen_mixed_and_unknown_sessions_are_copied(world):
    manifest = world.apply("m1", "u1")
    assert sorted(manifest.sessions) == ["m1", "u1", "w1"]
    assert world.copy("m1").exists() and world.copy("u1").exists()
    assert not world.copy("p1").exists()


def test_plugin_links_are_kept_or_retargeted(world):
    world.apply()
    links = world.work_plugins / "links"
    assert os.readlink(links / "relative") == "../cache/tool"
    assert os.readlink(links / "inside") == world.path(world.work)
    assert os.readlink(links / "outside") == str(world.home / "elsewhere")
    assert (world.work_plugins / "cache/tool/run.sh").stat().st_mode & 0o777 == 0o755


def test_special_files_are_skipped_and_listed(world):
    os.mkfifo(world.plugins / "pipe")
    plan = world.plan()
    assert any("pipe" in note for note in plan.notes)
    world.apply(plan=plan)
    assert not os.path.lexists(world.work_plugins / "pipe")


def test_file_names_that_are_not_text_survive(world):
    name = os.fsencode(world.plugins / "cache") + b"/\xff"
    with open(name, "wb") as file:
        file.write(b"odd")
    world.apply()
    with open(os.fsencode(world.work_plugins / "cache") + b"/\xff", "rb") as file:
        assert file.read() == b"odd"
    undo(world.state)


@pytest.mark.parametrize("change", ["touch", "grow", "add", "remove", "plugin"])
def test_changes_after_planning_stop_the_apply(world, change):
    plan = world.plan()
    if change == "touch":
        os.utime(world.original("w1"))
    elif change == "grow":
        world.original("p1").write_text("more")
    elif change == "add":
        world.session("w2", "w")
    elif change == "remove":
        (world.projects / PROJECT / "w1/latest").unlink()
    else:
        world.put(world.plugins / "cache/new", "new")
    with pytest.raises(MigrationError, match="changed"):
        world.apply(plan=plan)
    assert world.work_projects.is_symlink() and world.work_plugins.is_symlink()


def test_a_change_during_the_copy_stops_it(world):
    def tick(stage):
        if stage == "Checking":
            world.original("w1").write_text("still talking")

    with pytest.raises(MigrationError, match="changed"):
        world.apply(tick=tick)
    assert world.work_projects.is_symlink() and world.work_plugins.is_symlink()


def test_a_copy_that_fails_its_check_is_never_put_in_place(world):
    def tick(stage):
        if stage == "Checking":
            staged = world.work.home / f"projects.cerberus-staging/{PROJECT}/w1.jsonl"
            staged.write_text("damaged")

    with pytest.raises(MigrationError, match="w1.jsonl"):
        world.apply(tick=tick)
    assert world.work_projects.is_symlink() and world.work_plugins.is_symlink()


def test_claude_started_during_the_copy_stops_it(world, no_claude):
    def tick(stage):
        if stage == "Checking" and not list(no_claude.iterdir()):
            pretend_claude(no_claude)

    with pytest.raises(MigrationError, match="4242"):
        world.apply(tick=tick)
    assert world.work_projects.is_symlink() and world.work_plugins.is_symlink()


def test_apply_after_done_is_refused(world):
    world.apply()
    before = tree_hash(world.work.home)
    with pytest.raises(MigrationError, match="already"):
        world.apply(plan=migrate.Plan((), (), (), 0))
    assert tree_hash(world.work.home) == before


# Registries


def test_registries_point_at_their_own_account(world):
    original = (world.plugins / "installed_plugins.json").read_text()
    world.apply()
    for account, other in (
        (world.personal, world.work),
        (world.work, world.personal),
    ):
        installed = world.registry(account)["plugins"]
        assert list(installed) == ["z@shop", "a@shop", "gone@shop"]
        assert installed["z@shop"] == [{"installPath": world.path(account), "é": 1}]
        assert installed["a@shop"][0]["installPath"] == world.path(account)
        known = world.registry(account, "known_marketplaces.json")
        assert known["shop"]["installLocation"] == world.path(account, "marketplaces")
        # The target of this one does not exist, so it is left alone.
        gone = installed["gone@shop"][0]["installPath"]
        assert gone == world.path(world.work, "cache/gone")
    path = world.plugins / "installed_plugins.json"
    assert path.stat().st_mode & 0o777 == 0o600
    backup = path.with_name("installed_plugins.json.cerberus-backup")
    assert backup.read_text() == original
    # Nothing in it needed a change.
    assert not (world.plugins / "known_marketplaces.json.cerberus-backup").exists()


def test_only_the_changed_paths_differ(world):
    path = world.plugins / "installed_plugins.json"
    original = path.read_text()
    world.apply()
    expected = original.replace(world.path(world.work), world.path(world.personal))
    expected = expected.replace(
        world.path(world.personal, "cache/gone"), world.path(world.work, "cache/gone")
    )
    assert path.read_text().replace("cache/gone", "") == expected.replace(
        "cache/gone", ""
    )


def test_an_existing_backup_is_never_overwritten(world):
    path = world.put(world.plugins / "installed_plugins.json.cerberus-backup", "mine")
    original = (world.plugins / "installed_plugins.json").read_bytes()
    world.apply()
    assert path.read_text() == "mine"
    second = path.with_name(path.name + "-2")
    assert second.read_bytes() == original
    undo(world.state)
    assert path.read_text() == "mine"
    assert (world.plugins / "installed_plugins.json").read_bytes() == original


# Undo


def test_undo_restores_symlinks(world):
    before = tree_hash(world.projects)
    registry = (world.plugins / "installed_plugins.json").read_bytes()
    world.apply(memory=True)
    copies = contents(world.work_projects) | contents(world.work_plugins)
    aside = undo(world.state)
    assert os.readlink(world.work_projects) == str(world.projects)
    assert os.readlink(world.work_plugins) == str(world.plugins)
    assert tree_hash(world.projects) == before
    assert (world.plugins / "installed_plugins.json").read_bytes() == registry
    assert not list(world.plugins.glob("*.cerberus-*"))
    assert all(".cerberus-undone-" in path.name for path in aside)
    assert set().union(*map(contents, aside)) == copies
    assert not world.manifest.exists()


def test_the_separation_can_be_done_again_after_an_undo(world):
    world.apply()
    undo(world.state)
    path = world.plugins / "installed_plugins.json"
    path.write_text(path.read_text().replace("user", "project"))
    changed = path.read_bytes()
    world.apply("m1")
    assert world.copy("m1").exists()
    undo(world.state)
    assert path.read_bytes() == changed


@pytest.mark.parametrize(
    "change, named",
    [
        (lambda w: w.copy("w1").write_text("more"), "w1.jsonl"),
        (lambda w: w.copy("w1").unlink(), "w1.jsonl"),
        (lambda w: w.session("n1", "w", account=w.work, project="-new"), "n1.jsonl"),
        (lambda w: w.put(w.work_plugins / "cache/new", "x"), "cache/new"),
        (
            lambda w: w.put(w.work_plugins / "installed_plugins.json", "{}"),
            "installed_plugins.json",
        ),
        (
            lambda w: w.put(w.plugins / "installed_plugins.json", "{}"),
            "installed_plugins.json",
        ),
    ],
)
def test_undo_refuses_after_new_or_changed_work(world, change, named):
    world.apply()
    change(world)
    before = tree_hash(world.home)
    with pytest.raises(MigrationError, match=named):
        undo(world.state)
    assert tree_hash(world.home) == before


def test_undo_lists_at_most_ten_files(world):
    world.apply()
    for number in range(12):
        world.put(world.work_plugins / f"cache/new{number:02}", "x")
    with pytest.raises(MigrationError) as raised:
        undo(world.state)
    assert str(raised.value).count("cache/new") == 10
    assert "2 more" in str(raised.value)


def test_files_claude_rewrites_itself_do_not_stop_an_undo(world):
    world.apply()
    world.put(world.work_plugins / "install-counts-cache.json", "{}")
    world.put(world.work_plugins / ".last_inuse_sweep", "1")
    world.put(world.work_plugins / "data/tool/state", "newer")
    aside = undo(world.state)
    assert b"newer" in set().union(*map(contents, aside))


def test_undo_refuses_while_claude_runs(world, no_claude):
    world.apply()
    pretend_claude(no_claude)
    with pytest.raises(MigrationError, match="4242"):
        undo(world.state)
    assert not world.work_projects.is_symlink()


def test_undo_without_a_separation(world):
    with pytest.raises(MigrationError, match="[Nn]othing"):
        undo(world.state)


def test_undo_refuses_after_archive(world):
    world.apply()
    assert archive(world.state, ["w1"]) == []
    before = tree_hash(world.home)
    with pytest.raises(MigrationError, match="archive"):
        undo(world.state)
    assert tree_hash(world.home) == before


# Archive


def test_archive_moves_only_unchanged_originals(world):
    original = world.original("w1").read_bytes()
    world.apply("m1", "u1")
    world.original("m1").write_text("went on")
    assert archive(world.state, ["w1", "m1"]) == ["m1"]
    assert not world.original("w1").exists()
    assert not (world.projects / PROJECT / "w1").exists()
    moved = world.archived / PROJECT
    assert (moved / "w1.jsonl").read_bytes() == original
    assert (moved / "w1/subagents/a.jsonl").read_text() == "agent work"
    assert moved.stat().st_mode & 0o777 == 0o700
    assert world.original("m1").read_text() == "went on"
    assert world.original("u1").exists() and world.original("p1").exists()
    assert (world.projects / PROJECT / "memory/MEMORY.md").exists()
    assert load(world.state).state == "archived"


def test_archive_accepts_a_copy_that_grew(world):
    world.apply()
    with open(world.copy("w1"), "a") as file:
        file.write("more\n")
    assert archive(world.state, ["w1"]) == []


@pytest.mark.parametrize(
    "change",
    [
        lambda w: w.copy("w1").unlink(),
        lambda w: w.put(w.projects / PROJECT / "w1/new", "x"),
        lambda w: w.put(w.archived / PROJECT / "w1.jsonl", "already here"),
        lambda w: w.put(w.archived / PROJECT / "w1/other", "already here"),
        lambda w: w.original("w1").unlink(),
    ],
)
def test_archive_skips_what_it_cannot_be_sure_of(world, change):
    world.apply()
    change(world)
    before = tree_hash(world.home)
    assert archive(world.state, ["w1"]) == ["w1"]
    assert tree_hash(world.home) == before
    assert load(world.state).state == "done"


def test_archive_again_is_harmless(world):
    world.apply()
    archive(world.state, ["w1"])
    before = tree_hash(world.projects, world.archived)
    assert archive(world.state, ["w1"]) == []
    assert tree_hash(world.projects, world.archived) == before


def other_file_system(monkeypatch, world):
    real = os.rename

    def rename(source, target, **options):
        inside = [str(p).startswith(str(world.archived)) for p in (source, target)]
        if inside[0] != inside[1]:
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(source))
        real(source, target, **options)

    monkeypatch.setattr(os, "rename", rename)


def test_archive_across_file_systems(world, monkeypatch):
    world.apply()
    kept = contents(world.projects / PROJECT)
    other_file_system(monkeypatch, world)
    assert archive(world.state, ["w1"]) == []
    assert not world.original("w1").exists()
    assert not (world.projects / PROJECT / "w1").exists()
    assert contents(world.home) >= kept
    assert (world.archived / PROJECT / "w1.jsonl").stat().st_mtime == OLD
    assert not list(world.archived.rglob("*.cerberus-*"))


def test_archive_refuses_unknown_ids_and_other_states(world):
    with pytest.raises(MigrationError):
        archive(world.state, ["w1"])
    world.apply()
    with pytest.raises(MigrationError, match="p1"):
        archive(world.state, ["p1"])


def test_archive_refuses_while_claude_runs(world, no_claude):
    world.apply()
    pretend_claude(no_claude)
    with pytest.raises(MigrationError, match="4242"):
        archive(world.state, ["w1"])


# The manifest


SESSION = {"id": "x", "project": "-r", "asked": False, "title": "", "updated": 0}


def damage(**changes):
    return lambda data: json.dumps({**data, **changes})


@pytest.mark.parametrize(
    "damaged",
    [
        lambda data: "{",
        lambda data: "[]",
        damage(version=99),
        damage(state="finished"),
        damage(hashes={"projects/../../x": "file:00"}),
        damage(hashes={"/etc/x": "file:00"}),
        damage(hashes=None),
        damage(sessions=[{"id": "../../x"}]),
        damage(sessions=[SESSION | {"id": "../../x"}]),
        damage(sessions=[SESSION | {"id": "never-copied"}]),
        damage(work="relative"),
        damage(links={}),
        damage(undo="../x"),
        damage(registries=[{"path": "/etc/x"}]),
    ],
)
def test_a_damaged_manifest_stops_everything(world, damaged):
    plan = world.plan()
    world.apply(plan=plan)
    world.manifest.write_text(damaged(world.saved()))
    before = tree_hash(world.home)
    for action in (
        lambda: world.apply(plan=plan),
        lambda: undo(world.state),
        lambda: archive(world.state, ["w1"]),
    ):
        with pytest.raises(MigrationError, match="claude.json"):
            action()
    assert tree_hash(world.home) == before


def test_only_one_migration_runs_at_a_time(world):
    with (
        migrate.exclusive(world.state),
        pytest.raises(MigrationError, match="another"),
        migrate.exclusive(world.state),
    ):
        pass


def test_move_never_overwrites(world):
    source = world.put(world.home / "a", "a")
    target = world.put(world.home / "b", "b")
    with pytest.raises(MigrationError, match="exists"):
        migrate_files.move(source, target)
    assert (source.read_text(), target.read_text()) == ("a", "b")


def test_make_plan_uses_the_given_index(world):
    index = SessionIndex(world.store)
    assert make_plan(index, world.personal, world.work).copy[0].tool is Tool.CLAUDE
