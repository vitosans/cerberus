import errno
import json
import os
import subprocess
from dataclasses import replace

import pytest
from fakes import not_root, write_records
from migration import OLD, PROJECT, contents, key, no_claude, tree_hash, world, yes

from cerberus import (
    migrate,
    migrate_archive,
    migrate_checks,
    migrate_files,
    migrate_plan,
    migrate_registry,
    migrate_state,
)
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


def test_plan_knows_what_a_login_that_has_gone_was_prompted_in(world):
    """The personal folder was used with a work login for a while."""
    before = replace(world.personal, identity="w-before", label=Label.WORK)
    world.store.save_account(before)
    world.session("x1", title="Of that time")
    world.history(world.personal, "m1", "p1", "x1")
    world.store.save_account(world.personal)

    assert "x1" in [session.id for session in world.plan().ask]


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
    write_records(
        path.with_name("s3.jsonl"), {"type": "session-owner", "accountUuid": "p"}
    )
    plan = world.plan()
    assert ids(plan.copy) == ["s1", "w1"]
    assert ids(plan.unknown) == ["s2", "u1"]
    marked = next(s for s in plan.unknown if s.id == "s2")
    assert "no typed message" in marked.title
    assert any("1 session file" in n and "personal" in n for n in plan.notes)


def test_plan_groups_personal_sessions_started_from_work(world):
    world.session("c1", "p", parents=["w1"])
    world.session("c2", "p", parents=["c1"])
    world.session("both", "p", parents=["w1", "gone"])
    world.session("plain", "p", parents=["p1"])
    world.session("lost", "p", parents=["gone"])
    world.session("nobody", parents=["w1"])
    world.session("mixed", "p", "w", parents=["w1"])
    world.session("work", "w", parents=["w1", "p1"])
    plan = world.plan()
    assert ids(plan.from_work) == ["both", "c1", "c2"]
    assert ids(plan.ask) == ["m1", "mixed", "nobody"]
    assert ids(plan.unknown) == ["lost", "u1"]
    assert ids(plan.copy) == ["w1", "work"]


def test_planning_keeps_the_parents_it_read_for_the_next_run(world):
    third = replace(world.work, name="third", home=world.home / ".claude-3")
    world.store.save_account(third)
    path = world.session("far", "w", account=third)
    world.session("c1", "p", parents=["far"])
    assert ids(world.plan().from_work) == ["c1"]
    cache = json.loads((world.state / "sessions.json").read_text())
    assert str(path) in cache["entries"]


def test_an_untyped_session_started_from_work_is_in_the_group(world):
    write_records(
        world.original("s1"),
        {"type": "session-owner", "accountUuid": "p"},
        {"type": "derived-from", "sessions": [{"id": "w1"}]},
    )
    plan = world.plan()
    assert ids(plan.from_work) == ["s1"]
    assert not noted(plan, "without a typed message")


def test_the_group_brings_its_memory_and_size_but_is_not_certain(world):
    before = world.plan().bytes_needed
    world.session("c1", "p", parents=["w1"], project="-other")
    memory = world.put(world.projects / "-other/memory/MEMORY.md", "x").parent
    plan = world.plan()
    assert memory in plan.memory
    assert plan.size(plan.from_work[0]) == plan.from_work[0].size
    assert plan.bytes_needed == before


def test_a_session_of_the_group_is_copied_only_if_chosen(world):
    world.session("c1", "p", parents=["w1"])
    world.session("c2", "p", parents=["w1"])
    manifest = world.apply("c1")
    copied = {session.id: session for session in manifest.copied}
    assert sorted(copied) == ["c1", "w1"]
    assert (copied["c1"].asked, copied["c1"].from_work) == (True, True)
    assert copied["c1"].content == "work"
    assert not copied["w1"].from_work
    assert not world.copy("c2").exists() and world.original("c2").exists()


def test_a_change_to_a_session_of_the_group_is_noticed(world):
    world.session("c1", "p", parents=["w1"])
    plan = world.plan()
    world.original("c1").write_text("more")
    with pytest.raises(MigrationError, match="c1.jsonl"):
        world.apply("c1", plan=plan)


def test_a_manifest_from_before_the_group_can_be_used(world):
    world.apply()
    data = world.saved()
    for session in data["sessions"]:
        del session["from_work"]
    world.manifest.write_text(json.dumps(data))
    assert not load(world.state).copied[0].from_work


# Every entry of projects/


def noted(plan, *words):
    return any(all(word in note for word in words) for note in plan.notes)


@pytest.mark.parametrize(
    "place", ["{}.jsonl", "-repo/sub/{}.jsonl", "-repo/memory/{}.jsonl"]
)
def test_transcripts_in_odd_places_are_a_problem_if_they_hold_work(world, place):
    for name, owner in (("odd-w", "w"), ("odd-p", "p")):
        path = world.projects / place.format(name)
        write_records(path, {"type": "session-owner", "accountUuid": owner})
    plan = world.plan()
    assert any("odd-w" in problem for problem in plan.problems)
    assert not any("odd-p" in problem for problem in plan.problems)
    assert noted(plan, "odd-p")
    with pytest.raises(MigrationError, match="odd-w"):
        world.apply(plan=plan)


def test_a_loose_transcript_started_from_work_is_a_problem(world):
    for name, parent in (("odd-w", "w1"), ("odd-p", "p1")):
        write_records(
            world.projects / f"{name}.jsonl",
            {"type": "session-owner", "accountUuid": "p"},
            {"type": "derived-from", "sessions": [{"id": parent}]},
        )
    plan = world.plan()
    assert any("odd-w" in problem for problem in plan.problems)
    assert noted(plan, "odd-p")


def test_a_loose_transcript_of_a_session_started_from_work_is_a_problem(world):
    world.session("c1", "p", parents=["w1"])
    write_records(
        world.projects / "-other/c1/subagents/a.jsonl",
        {"type": "session-owner", "accountUuid": "p"},
    )
    assert any("a.jsonl" in problem for problem in world.plan().problems)


@not_root
def test_an_unreadable_transcript_in_an_odd_place_is_a_problem(world, locked):
    locked(world.put(world.projects / "odd.jsonl", "x"))
    assert any("odd.jsonl" in problem for problem in world.plan().problems)


def test_a_work_folder_without_its_transcript(world):
    world.history(world.work, "w1", "m1", "lost")
    world.put(world.projects / PROJECT / "lost/note", "x")
    plan = world.plan()
    assert noted(plan, "without a transcript", "lost")
    assert plan.problems == ()
    world.put(world.projects / PROJECT / "lost/subagents/a.jsonl", "agent")
    assert any("a.jsonl" in problem for problem in world.plan().problems)


def test_everything_that_bears_the_id_of_a_session_goes_with_it(world):
    folder = world.projects / PROJECT
    world.session("w10", "p")
    world.put(folder / "w1.jsonl.bak", "backup")
    world.put(folder / "w1-tasks/list", "tasks")
    world.put(folder / "w10-tasks/list", "private")
    world.apply()
    copied = world.work_projects / PROJECT
    assert (copied / "w1.jsonl.bak").read_text() == "backup"
    assert (copied / "w1-tasks/list").read_text() == "tasks"
    assert not (copied / "w10-tasks").exists()
    assert archive(world.state, [key("w1")]) == []
    moved = world.archived / PROJECT
    assert (moved / "w1.jsonl.bak").exists() and (moved / "w1-tasks/list").exists()
    assert not (folder / "w1-tasks").exists() and (folder / "w10-tasks").exists()


def test_other_entries_are_counted_and_listed_up_to_ten(world):
    (world.projects / PROJECT / "gone.jsonl").symlink_to("nowhere")
    for number in range(12):
        world.put(world.projects / PROJECT / f"index{number:02}.json", "{}")
    plan = world.plan()
    assert plan.problems == ()
    assert noted(plan, "1 broken link", "gone.jsonl")
    note = next(note for note in plan.notes if "index00.json" in note)
    assert note.startswith("12 ") and note.count("index") == 10
    assert "2 more" in note


def test_a_linked_companion_folder_is_a_problem(world):
    folder = world.projects / PROJECT / "w1"
    folder.rename(world.home / "kept")
    folder.symlink_to(world.home / "kept")
    assert any("w1" in p and "link" in p for p in world.plan().problems)


def test_plugin_links_that_leave_the_folder_are_listed(world):
    (world.plugins / "links/up").symlink_to("../../skills")
    plan = world.plan()
    assert noted(plan, "links/outside", "links/up")
    assert not noted(plan, "links/inside") and not noted(plan, "links/relative")


def test_plugins_that_are_not_shared_show_before_any_question(world):
    world.work_plugins.unlink()
    world.work_plugins.mkdir()
    blocked = world.plan().blocked
    assert any("not a link" in problem for problem in blocked["plugins"])
    assert not blocked["projects"]


# Personal folders that are links themselves


@pytest.mark.parametrize(
    "items", [("plugins",), ("projects",), ("projects", "plugins")]
)
def test_linked_personal_folders(world, items):
    real = {item: world.link(item) for item in items}
    if "plugins" in items:
        world.put_json(
            world.plugins / "known_marketplaces.json",
            {"shop": {"installLocation": str(real["plugins"] / "marketplaces")}},
        )
    before = contents(world.home)
    manifest = world.apply("m1", memory=True)
    assert manifest == load(world.state)
    assert not world.work_projects.is_symlink()
    assert not world.work_plugins.is_symlink()
    assert (world.work_plugins / "cache/tool/run.sh").is_file()
    known = world.registry(world.work, "known_marketplaces.json")
    assert known["shop"]["installLocation"] == world.path(world.work, "marketplaces")
    for account in (world.personal, world.work):
        installed = world.registry(account)["plugins"]
        assert installed["a@shop"][0]["installPath"] == world.path(account)
    for item, folder in real.items():
        assert os.readlink(world.personal.home / item) == str(folder)
    assert contents(world.home) >= before
    undo(world.state)
    assert world.work_plugins.resolve() == world.plugins.resolve()
    assert world.work_projects.resolve() == world.projects.resolve()
    assert contents(world.home) >= before


def test_a_link_is_never_copied_as_a_folder(world):
    (world.home / "link").symlink_to(world.plugins)
    with pytest.raises(MigrationError, match="folder"):
        migrate_files.copy_tree(world.home / "link", world.home / "new", {})
    with pytest.raises(MigrationError, match="folder"):
        migrate_registry.rewrite_staged(
            world.home / "link", world.personal.home, world.work.home
        )


def test_a_manifest_that_could_not_be_loaded_is_not_saved(world):
    manifest = world.apply()
    before = world.manifest.read_bytes()
    with pytest.raises(MigrationError):
        migrate_state.save(replace(manifest, hashes={"plugins": "link:x"}), world.state)
    assert world.manifest.read_bytes() == before


# Parts


def test_history_alone(world):
    before = tree_hash(world.plugins)
    manifest = world.apply(items=("projects",), lists=False)
    assert (manifest.state, manifest.done) == ("done", ("projects",))
    assert not world.work_projects.is_symlink()
    assert world.work_plugins.is_symlink()
    assert tree_hash(world.plugins) == before
    assert archive(world.state, [key("w1")]) == []


def test_plugins_alone_without_the_personal_lists(world):
    before = tree_hash(world.personal.home)
    manifest = world.apply(items=("plugins",), lists=False)
    assert (manifest.done, manifest.sessions) == (("plugins",), ())
    assert world.work_projects.is_symlink()
    assert not world.work_plugins.is_symlink()
    assert tree_hash(world.personal.home) == before
    with pytest.raises(MigrationError, match="history"):
        archive(world.state, [])
    undo(world.state)
    assert world.work_plugins.is_symlink()


def test_parts_can_be_done_later(world):
    world.apply(items=("projects",), lists=False)
    archive(world.state, [key("w1")])
    later = make_plan(
        SessionIndex(world.store), world.personal, world.work, items=("plugins",)
    )
    manifest = world.apply(plan=later, items=("plugins",), lists=False)
    assert manifest.done == ("projects", "plugins")
    assert manifest.state == "archived"
    assert manifest.sessions == (key("w1"),)
    last = make_plan(SessionIndex(world.store), world.personal, world.work, items=())
    assert last.lists
    manifest = world.apply(plan=last, items=(), lists=True)
    assert manifest.lists == "done"
    installed = world.registry(world.personal)["plugins"]
    assert installed["a@shop"][0]["installPath"] == world.path(world.personal)


def test_personal_lists_need_separate_plugins(world):
    with pytest.raises(MigrationError, match="plugins"):
        world.apply(items=("projects",), lists=True)


def test_nothing_chosen_is_refused(world):
    with pytest.raises(MigrationError, match="[Nn]othing"):
        world.apply(items=(), lists=False)


def test_lists_changed_since_the_plan_stop_the_apply(world):
    world.apply(items=("plugins",), lists=False)
    plan = make_plan(SessionIndex(world.store), world.personal, world.work, items=())
    path = world.plugins / "installed_plugins.json"
    path.write_text(path.read_text().replace("user", "project"))
    before = path.read_bytes()
    with pytest.raises(MigrationError, match="changed"):
        world.apply(plan=plan, items=(), lists=True)
    assert path.read_bytes() == before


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
def test_an_unlistable_project_folder_is_a_problem(world, locked):
    locked(world.projects / PROJECT)
    assert any(PROJECT in problem for problem in world.plan().blocked["projects"])


@not_root
def test_a_problem_blocks_only_its_own_part(world, locked):
    script = world.plugins / "cache/tool/run.sh"
    locked(script)
    plan = world.plan()
    assert not plan.blocked["projects"] and plan.blocked["plugins"]
    with pytest.raises(MigrationError, match="run.sh"):
        world.apply(plan=plan)
    assert world.apply(plan=plan, items=("projects",), lists=False).done == (
        "projects",
    )


@not_root
def test_a_history_problem_does_not_block_the_plugins(world, locked):
    locked(world.original("p1"))
    plan = world.plan()
    assert plan.blocked["projects"] and not plan.blocked["plugins"]
    with pytest.raises(MigrationError, match="p1"):
        world.apply(plan=plan)
    assert world.apply(plan=plan, items=("plugins",)).done == ("plugins",)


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


def test_refuses_plugins_that_are_not_shared_any_more(world):
    plan = world.plan()
    world.work_plugins.unlink()
    world.work_plugins.mkdir()
    with pytest.raises(MigrationError, match="plugins"):
        world.apply(plan=plan)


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
    assert manifest.sessions == (key("w1"),)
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
    assert sorted(manifest.sessions) == [key("m1"), key("u1"), key("w1")]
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
        world.apply(plan=EMPTY)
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
    assert second.read_bytes() == original


# Undo


def test_undo_restores_symlinks(world):
    before = tree_hash(world.projects)
    world.apply(memory=True)
    registry = (world.plugins / "installed_plugins.json").read_bytes()
    copies = contents(world.work_projects) | contents(world.work_plugins)
    undone = undo(world.state)
    assert os.readlink(world.work_projects) == str(world.projects)
    assert os.readlink(world.work_plugins) == str(world.plugins)
    assert tree_hash(world.projects) == before
    # The lists stay: their paths are right, and Claude may have changed them.
    assert (world.plugins / "installed_plugins.json").read_bytes() == registry
    backup = world.plugins / "installed_plugins.json.cerberus-backup"
    assert undone.review.backups == (backup,) and backup.exists()
    assert all(".cerberus-undone-" in path.name for path in undone.folders)
    assert set().union(*map(contents, undone.folders)) == copies
    assert not world.manifest.exists()


def test_the_separation_can_be_done_again_after_an_undo(world):
    world.apply()
    undo(world.state)
    world.apply("m1")
    assert world.copy("m1").exists()
    undo(world.state)
    assert world.work_projects.is_symlink()


@pytest.mark.parametrize(
    "change, named",
    [
        (lambda w: w.copy("w1").write_text("more"), "w1.jsonl"),
        (lambda w: w.session("n1", "w", account=w.work, project="-new"), "n1.jsonl"),
        (lambda w: w.put(w.work_projects / PROJECT / "memory/x", "x"), "memory/x"),
    ],
)
def test_undo_refuses_after_new_or_changed_work(world, change, named):
    world.apply()
    change(world)
    before = tree_hash(world.home)
    with pytest.raises(MigrationError, match=named):
        undo(world.state, yes)
    assert tree_hash(world.home) == before


def test_undo_lists_at_most_ten_files(world):
    world.apply()
    for number in range(12):
        world.put(world.work_projects / f"-new/new{number:02}", "x")
    with pytest.raises(MigrationError) as raised:
        undo(world.state)
    assert str(raised.value).count("-new/new") == 10
    assert "2 more" in str(raised.value)


def test_copies_claude_deleted_do_not_stop_an_undo(world):
    world.apply("m1", "u1")
    world.copy("w1").unlink()
    world.copy("m1").unlink()
    world.original("m1").unlink()
    world.original("u1").unlink()
    seen = []
    undone = undo(world.state, lambda review: seen.append(review) or True)
    assert seen == [undone.review]
    assert (undone.review.missing, undone.review.lost) == (2, 1)
    assert undone.review.only_copies == 1
    assert world.work_projects.is_symlink()


@pytest.mark.parametrize(
    "change, named",
    [
        (lambda w: w.put(w.work_plugins / "cache/new", "x"), "cache/new"),
        (lambda w: (w.work_plugins / "cache/tool/run.sh").unlink(), "run.sh"),
        (
            lambda w: w.put(w.work_plugins / "installed_plugins.json", "{}"),
            "installed_plugins.json",
        ),
    ],
)
def test_changed_work_plugins_are_shown_and_kept(world, change, named):
    world.apply()
    change(world)
    kept = contents(world.work_plugins)
    before = tree_hash(world.personal.home, world.work.home)
    seen = []
    assert undo(world.state, lambda review: seen.append(review) or False) is None
    assert any(named in name for name in seen[0].plugins)
    assert tree_hash(world.personal.home, world.work.home) == before
    with pytest.raises(MigrationError, match="plugins"):
        undo(world.state)  # nobody was asked
    undone = undo(world.state, yes)
    assert set().union(*map(contents, undone.folders)) >= kept


def test_undo_leaves_changed_personal_lists_alone(world):
    world.apply()
    path = world.put(world.plugins / "installed_plugins.json", '{"plugins": {}}')
    undo(world.state)
    assert path.read_text() == '{"plugins": {}}'


def test_files_claude_rewrites_itself_do_not_count_as_changed(world):
    world.apply()
    world.put(world.work_plugins / "install-counts-cache.json", "{}")
    world.put(world.work_plugins / ".last_inuse_sweep", "1")
    world.put(world.work_plugins / "data/tool/state", "newer")
    undone = undo(world.state)
    assert undone.review.plugins == ()
    assert b"newer" in set().union(*map(contents, undone.folders))


def test_undo_refuses_while_claude_runs(world, no_claude):
    world.apply()
    pretend_claude(no_claude)
    with pytest.raises(MigrationError, match="4242"):
        undo(world.state)
    assert not world.work_projects.is_symlink()


def test_undo_without_a_separation(world):
    with pytest.raises(MigrationError, match="[Nn]othing"):
        undo(world.state)


def test_undo_after_archive_shares_only_the_plugins(world):
    world.apply()
    archive(world.state, [key("w1")])
    copies = contents(world.work_projects)
    undone = undo(world.state)
    assert undone.review.keeps_history
    assert world.work_plugins.is_symlink()
    assert contents(world.work_projects) == copies
    current = load(world.state)
    assert (current.state, current.done) == ("archived", ("projects",))
    assert current.sessions == (key("w1"),)
    again = make_plan(
        SessionIndex(world.store), world.personal, world.work, items=("plugins",)
    )
    world.apply(plan=again, items=("plugins",), lists=False)
    assert load(world.state).done == ("projects", "plugins")


def test_undo_of_archived_history_is_refused(world):
    world.apply(items=("projects",), lists=False)
    assert archive(world.state, [key("w1")]) == []
    before = tree_hash(world.home)
    with pytest.raises(MigrationError, match="archive"):
        undo(world.state)
    assert tree_hash(world.home) == before


# Archive


def test_archive_moves_only_unchanged_originals(world):
    original = world.original("w1").read_bytes()
    world.apply("m1", "u1")
    world.original("m1").write_text("went on")
    assert archive(world.state, [key("w1"), key("m1")]) == [key("m1")]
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


def stopped_archive(world, monkeypatch, fail):
    world.apply("m1")
    with monkeypatch.context() as patch:
        patch.setattr(migrate_archive, "move", fail)
        with pytest.raises(OSError, match="stopped"):
            archive(world.state, [key("w1")])
    assert world.saved()["state"] == "archived"


def test_an_archive_that_moved_nothing_has_not_begun(world, monkeypatch):
    def fail(*args):
        raise OSError("stopped")

    stopped_archive(world, monkeypatch, fail)
    # Not one that it would have moved, so it says nothing about the archive.
    world.original("m1").unlink()
    assert (load(world.state).state, load(world.state).archiving) == ("done", ())
    assert undo(world.state)
    assert world.work_projects.is_symlink()


@pytest.mark.parametrize(
    "sign",
    [
        lambda w: w.original("w1").unlink(),
        lambda w: w.put(w.archived / PROJECT / "w1.jsonl", "x"),
        lambda w: w.put(w.archived / PROJECT / "w1.jsonl.cerberus-part", "x"),
        lambda w: w.put(w.archived / PROJECT / "w1.cerberus-part/x", "x"),
        lambda w: w.put(w.archived / PROJECT / "m1.jsonl", "x"),
    ],
)
def test_any_sign_of_a_move_means_archiving_began(world, monkeypatch, sign):
    def fail(*args):
        raise OSError("stopped")

    stopped_archive(world, monkeypatch, fail)
    sign(world)
    assert load(world.state).state == "archived"
    assert undo(world.state).review.keeps_history


def relink(path):
    path.unlink()
    path.symlink_to("elsewhere")


def test_archive_accepts_copies_that_grew(world):
    world.apply()
    agent = world.work_projects / PROJECT / "w1/subagents/a.jsonl"
    for path in (world.copy("w1"), agent):
        with open(path, "a") as file:
            file.write("more\n")
    assert archive(world.state, [key("w1")]) == []


@pytest.mark.parametrize(
    "change",
    [
        lambda w: w.copy("w1").unlink(),
        lambda w: w.copy("w1").write_text("short"),
        lambda w: w.copy("w1").write_bytes(b"x" * 9999),
        lambda w: (w.copy("w1").unlink(), w.copy("w1").mkdir()),
        lambda w: (w.copy("w1").unlink(), w.copy("w1").symlink_to(w.original("w1"))),
        lambda w: (w.work_projects / PROJECT / "w1/subagents/a.jsonl").unlink(),
        lambda w: w.put(w.work_projects / PROJECT / "w1/subagents/a.jsonl", "Agent wo"),
        lambda w: relink(w.work_projects / PROJECT / "w1/latest"),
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
    assert archive(world.state, [key("w1")]) == [key("w1")]
    assert tree_hash(world.home) == before
    assert load(world.state).state == "done"


def test_archive_again_is_harmless(world):
    world.apply()
    archive(world.state, [key("w1")])
    before = tree_hash(world.projects, world.archived)
    assert archive(world.state, [key("w1")]) == []
    assert tree_hash(world.projects, world.archived) == before


def test_the_same_id_in_two_projects_is_archived_apart(world):
    world.session("w1", "w", "p", project="-other")
    plan = world.plan()
    assert [s.path.parent.name for s in plan.ask if s.id == "w1"] == ["-other"]
    manifest = world.apply("w1", plan=plan)
    assert sorted(manifest.sessions) == ["-other/w1", "-repo/w1"]
    asked = {session.key: session.asked for session in manifest.copied}
    assert asked == {"-other/w1": True, "-repo/w1": False}
    assert archive(world.state, ["-repo/w1"]) == []
    assert (world.projects / "-other/w1.jsonl").exists()
    assert not world.original("w1").exists()
    (world.projects / "-other/w1.jsonl").write_text("went on")
    assert archive(world.state, ["-other/w1", "-repo/w1"]) == ["-other/w1"]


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
    assert archive(world.state, [key("w1")]) == []
    assert not world.original("w1").exists()
    assert not (world.projects / PROJECT / "w1").exists()
    assert contents(world.home) >= kept
    assert (world.archived / PROJECT / "w1.jsonl").stat().st_mtime == OLD
    assert not list(world.archived.rglob("*.cerberus-*"))


def test_archive_refuses_unknown_ids_and_other_states(world):
    with pytest.raises(MigrationError):
        archive(world.state, [key("w1")])
    world.apply()
    with pytest.raises(MigrationError, match="p1"):
        archive(world.state, [key("p1")])


def test_archive_refuses_while_claude_runs(world, no_claude):
    world.apply()
    pretend_claude(no_claude)
    with pytest.raises(MigrationError, match="4242"):
        archive(world.state, [key("w1")])


# The manifest


EMPTY = migrate.Plan((), (), (), 0)
SESSION = {
    "id": "x",
    "project": "-r",
    "asked": False,
    "content": "work",
    "title": "",
    "updated": 0,
    "names": ["x.jsonl"],
}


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
        lambda data: json.dumps(
            {**data, "sessions": [data["sessions"][0] | {"from_work": "yes"}]}
        ),
        damage(work="relative"),
        damage(links={}),
        damage(done=["skills"]),
        damage(pending=["projects"]),
        damage(lists="maybe"),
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
        lambda: archive(world.state, [key("w1")]),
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
