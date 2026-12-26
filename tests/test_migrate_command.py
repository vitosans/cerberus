import io
import itertools
import json
import os
import re
import shutil
import signal
import sys

import pytest
from fakes import not_root
from migration import (
    OLD,
    PROJECT,
    contents,
    everything,
    key,
    no_claude,
    tree_hash,
    world,
)

from cerberus import (
    migrate,
    migrate_archive,
    migrate_command,
    migrate_status,
    migrate_undo,
)
from cerberus.cli import main
from cerberus.migrate import MigrationError, load
from cerberus.sessions import SessionIndex
from cerberus.store import Store, StoreError

__all__ = ["no_claude", "world"]  # fixtures


class Terminal(io.StringIO):
    def isatty(self):
        return True


class Script(Terminal):
    """Answers in order. None is Ctrl-C."""

    def __init__(self, *answers, asked=lambda left: None):
        super().__init__()
        self.answers, self.asked = list(answers), asked

    def readline(self, *args):
        answer = self.answers.pop(0)
        self.asked(len(self.answers))
        if answer is None:
            raise KeyboardInterrupt
        return f"{answer}\n"


@pytest.fixture
def run(world, monkeypatch):
    """Run the command at a terminal, and return its code and what it printed."""

    def command(*args, answers=(), asked=lambda left, output: None):
        output = Terminal()
        script = Script(*answers, asked=lambda left: asked(left, output))
        monkeypatch.setattr(sys, "stdin", script)
        monkeypatch.setattr(sys, "stdout", output)
        monkeypatch.setattr(sys, "stderr", output)
        code = main(["migrate", "claude", *args])
        assert script.answers == []
        return code, output.getvalue()

    return command


# History, plugins, personal lists, the mixed session, leave the unknown one,
# memory, and the final question.
SAFE = ["y", "y", "y", "", "", "", "y"]


def crossings(world):
    path = world.state / "crossings.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_without_a_terminal_only_the_plan_is_printed(world, capsys):
    before = tree_hash(world.personal.home, world.work.home)
    assert main(["migrate", "claude"]) == 0
    output = capsys.readouterr().out
    for text in ("Work [2J plan", "Mixed talk", "Unknown talk", "/repo", "2023-11-14"):
        assert text in output
    assert "Private diary" not in output
    assert "\x1b" not in output
    assert "free" in output
    assert tree_hash(world.personal.home, world.work.home) == before
    assert load(world.state) is None


@pytest.mark.parametrize("option", ["--undo", "--archive"])
def test_undo_and_archive_need_a_terminal(world, option, capsys):
    world.apply()
    before = tree_hash(world.personal.home, world.work.home), world.saved()
    assert main(["migrate", "claude", option]) == 1
    after = tree_hash(world.personal.home, world.work.home), world.saved()
    assert after == before
    assert "terminal" in "".join(capsys.readouterr())


def test_enter_changes_nothing(world, run):
    before = tree_hash(world.personal.home, world.work.home)
    code, output = run(answers=["", ""])
    assert code == 0
    assert "Nothing was changed." in output
    assert tree_hash(world.personal.home, world.work.home) == before


def test_the_last_question_defaults_to_no(world, run):
    before = tree_hash(world.personal.home, world.work.home)
    code, output = run(answers=["y", "y", "y", "y", "n", "y", "y", ""])
    assert code == 0
    assert "Make these changes?" in output
    assert "Nothing was changed." in output
    assert crossings(world) == []
    assert tree_hash(world.personal.home, world.work.home) == before


def test_safe_answers_copy_only_all_work_sessions(world, run):
    code, output = run(answers=SAFE)
    assert code == 0
    assert load(world.state).sessions == (key("w1"),)
    assert crossings(world) == []
    assert "Leave all 1 on personal?" in output
    assert "[Y]es  [n]o" in output
    assert "1 file" in output  # the memory folder's size
    done = output.split("Make these changes?")[1]
    replaced = "Replaced the link ~/.claude-work/projects with a folder (1 session)"
    assert done.count(replaced) == 2  # as it happens, and in the summary
    for text in ("plain claude", "--undo", "--archive"):
        assert text in done
    assert "cleanupPeriodDays" in done and "30 days" in done


def test_confirmed_mixed_session_is_logged_as_a_crossing(world, run):
    assert run(answers=["y", "y", "y", "y", "n", "y", "y", "y"])[0] == 0
    logged = {entry["session"]: entry for entry in crossings(world)}
    assert set(logged) == {"u1"}  # as m1 is work, it crossed nothing
    assert logged["u1"]["source"] == "unknown"
    assert logged["u1"]["destination"] == "work"
    assert logged["u1"]["account"] == "claude-work"
    assert "Mixed" not in json.dumps(crossings(world))
    assert world.store.has_consent("m1", world.work)
    assert world.copy("m1").exists() and world.copy("u1").exists()
    assert (world.work_projects / PROJECT / "memory/MEMORY.md").exists()
    run()
    assert len(crossings(world)) == 1


@pytest.fixture
def children(world):
    """Two sessions of the personal login that were started from a work one."""
    first = world.session("c1", "p", title="First child", parents=["w1"])
    os.utime(first, (OLD + 1, OLD + 1))  # so that it is asked about first
    world.session("c2", "p", title="Second child", parents=["c1"])


@pytest.mark.parametrize(
    "answers, copied",
    [
        (["y"], {"c1", "c2"}),
        (["", ""], set()),
        (["n", "y", "", ""], set()),
        (["n", "y", "y", "n"], {"c1"}),
    ],
)
def test_sessions_started_from_work_are_asked_about_together(
    world, run, children, answers, copied
):
    said = []
    code, output = run(
        answers=["y", "", "", *answers, "", "", "y"],
        asked=lambda left, output: said.append(output.getvalue()),
    )
    assert code == 0
    size = sum(world.original(name).stat().st_size for name in ("c1", "c2"))
    assert f"asked about together: 2 sessions, {size} bytes" in said[0]
    assert "First child" in said[0] and "Second child" in said[0]
    assert "2 sessions were started from work sessions" in output
    assert "personal login" in output
    assert "Copy all 2 to claude-work?" in output
    assert ("Choose one by one?" in output) == (answers != ["y"])
    ids = {session.id for session in load(world.state).copied}
    assert ids == {"w1"} | copied
    assert f"({len(copied)} of them not plainly work)" in output
    assert crossings(world) == []
    for name in ("c1", "c2"):
        assert world.copy(name).exists() == (name in copied)
        assert world.store.has_consent(name, world.work) == (name in copied)
        assert world.original(name).exists()


def test_without_such_sessions_the_group_is_not_asked_about(world, run):
    output = run(answers=SAFE)[1]
    assert "started from work sessions, though" not in output.lower()


@pytest.mark.parametrize("answer", ["y", ""])
def test_one_session_started_from_work_is_one_question(world, run, answer):
    world.session("c1", "p", title="Only child", parents=["w1"])
    output = run(answers=["y", "", "", answer, "", "", "y"])[1]
    asked = "Started from a work session, though it ran on the personal login"
    assert output.count(asked) == 1
    assert "Only child" in output.split(asked)[1]
    assert "Copy all" not in output and "one by one?" not in output
    assert world.copy("c1").exists() == (answer == "y")


@pytest.mark.parametrize("answer", ["y", ""])
def test_one_session_started_from_work_is_archived_by_one_question(world, run, answer):
    world.session("c1", "p", title="Only child", parents=["w1"])
    world.apply("c1")
    final = ["y"] if answer else []
    output = run("--archive", answers=["", answer, *final])[1]
    assert "Move this original too?" in output
    assert "of all 1" not in output and "one by one?" not in output
    assert world.original("c1").exists() == (answer == "")


@pytest.mark.parametrize(
    "answers, moved",
    [
        (["y"], {"c1", "c2"}),
        (["", ""], set()),
        (["n", "y", "", "y"], {"c2"}),
    ],
)
def test_the_group_is_archived_together_or_one_by_one(
    world, run, children, answers, moved
):
    world.apply("c1", "c2", "m1")
    files = client_files(world)
    said = []
    final = ["y"] if moved else []
    code, _ = run(
        "--archive",
        answers=["", *answers, "", *final],
        asked=lambda left, output: said.append(output.getvalue()),
    )
    assert code == 0
    for text in ("First child", "~/.claude/projects/-repo/c2.jsonl"):
        assert text in said[1]
    assert "Move the originals of all 2?" in said[1]
    for name in ("c1", "c2"):
        assert world.original(name).exists() == (name not in moved)
    assert world.original("m1").exists()
    assert_all_named(world, files, said[-1])


def test_a_failed_apply_logs_no_crossing(world, run, monkeypatch):
    def fail(*args, **kwargs):
        raise MigrationError("no luck")

    with monkeypatch.context() as patch:
        patch.setattr(migrate, "check_copies", fail)
        code, output = run(answers=["y", "y", "y", "y", "", "", "y"])
    assert code == 1
    assert crossings(world) == []
    assert not world.store.has_consent("m1", world.work)
    assert "no luck" in output and "as it was" in output
    assert "projects.cerberus-staging" in output and "keeps them aside" in output


def test_crossings_that_could_not_be_logged_are_logged_later(world, run, monkeypatch):
    def fail(*args, **kwargs):
        raise StoreError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "log_crossing", fail)
        code, output = run(answers=["y", "", "", "n", "y", "", "y"])
    assert code == 0 and "disk full" in output
    assert load(world.state).state == "done"
    run(answers=[""])
    assert [entry["session"] for entry in crossings(world)] == ["u1"]


# What is said before it is asked


def client_files(world):
    """Every client path, with what it is. Links are not followed."""
    found = {}
    for home in (world.personal.home, world.work.home):
        for path in home.rglob("*"):
            if path.is_symlink():
                found[path] = os.readlink(path)
            elif path.is_file():
                found[path] = path.read_bytes()
            else:
                found[path] = "folder"
    return found


def changed_paths(before, after):
    """The topmost paths that are new, gone or different."""
    names = before.keys() | after.keys()
    changed = {name for name in names if before.get(name) != after.get(name)}
    return {path for path in changed if not changed & set(path.parents)}


def assert_all_named(world, before, text):
    changed = changed_paths(before, client_files(world))
    for path in changed:
        # What is in a folder that is renamed goes with it.
        above = [p for p in path.parents if p.is_relative_to(world.home)]
        names = [f"~/{p.relative_to(world.home)} becomes" for p in above]
        named = f"~/{path.relative_to(world.home)}" in text
        assert named or any(name in text for name in names), path
    return changed


@pytest.mark.parametrize("a, b, c", list(itertools.product("yn", repeat=3)))
def test_every_changed_path_is_named_before_the_last_yes(world, run, a, b, c):
    before = client_files(world)
    said = []

    def asked(left, output):
        assert client_files(world) == before
        said.append(output.getvalue())

    lists = [c] if b == "y" else []
    sessions = ["", "", ""] if a == "y" else []
    final = ["y"] if "y" in (a, b) else []
    code, output = run(answers=[a, b, *lists, *sessions, *final], asked=asked)
    assert code == 0
    changed = assert_all_named(world, before, said[0])
    assert_all_named(world, before, said[-1])
    assert (world.work_projects in changed) == (a == "y")
    assert (world.work_plugins in changed) == (b == "y")
    registry = world.plugins / "installed_plugins.json"
    assert (registry in changed) == (b == c == "y")
    if final:
        done = output.split("Make these changes?")[1]
        for path in (world.work_projects, world.work_plugins, registry):
            assert (
                f"~/{path.relative_to(world.home)}" in done.split("Changed:")[1]
            ) == (path in changed)
    else:
        assert not changed
        assert "Nothing was changed." in output
    if (b, c) == ("y", "n"):
        assert "into the work account's copy" in output


def test_the_section_comes_before_the_first_question(world, run):
    said = []
    run(answers=["", ""], asked=lambda left, output: said.append(output.getvalue()))
    text = said[0]
    assert "This changes files that belong to Claude" in text
    assert "Not touched:" in text
    for name in ("logins", "settings", "CLAUDE.md", "rules", "agents", "skills"):
        assert name in text.split("Not touched:")[1]
    old, new = world.path(world.work), world.path(world.personal)
    short = [p.replace(str(world.home), "~") for p in (old, new)]
    assert text.index(short[0]) < text.index(short[1], text.index(short[0]))
    assert "installed_plugins.json.cerberus-backup" in text
    assert "--undo" in text


def test_a_linked_personal_folder_is_named_too(world, run):
    real = world.link("plugins")
    said = []
    run(answers=["", ""], asked=lambda left, output: said.append(output.getvalue()))
    assert f"~/{real.relative_to(world.home)}" in said[0]


def test_a_later_run_offers_only_the_rest(world, run):
    assert run(answers=["y", "", "", "", "", "y"])[0] == 0
    assert load(world.state).done == ("projects",)
    before = client_files(world)
    code, output = run(answers=["y", "", "y"])
    assert code == 0
    assert "Mixed talk" not in output
    assert load(world.state).done == ("projects", "plugins")
    assert world.work_projects not in assert_all_named(world, before, output)
    code, output = run(answers=["y", "y"])
    assert code == 0
    assert load(world.state).lists == "done"
    code, output = run()
    assert code == 0 and "Already separated" in output


def test_history_can_follow_the_plugins(world, run):
    assert run(answers=["", "y", "y", "y"])[0] == 0
    assert load(world.state).done == ("plugins",)
    assert run(answers=["y", "y", "", "", "y"])[0] == 0
    assert load(world.state).done == ("projects", "plugins")
    assert world.copy("m1").exists()


@pytest.mark.parametrize(
    "answers", [[None], ["y", None], ["y", "y", "y", None], [*SAFE[:-1], None]]
)
def test_ctrl_c_at_a_question_cancels_everything(world, run, answers):
    before = client_files(world)
    code, output = run(answers=answers)
    assert code == 130
    assert load(world.state) is None
    assert crossings(world) == []
    assert "Nothing was changed" in output
    assert client_files(world) == before


def test_ctrl_c_while_copying_stops_between_files(world, run, monkeypatch):
    real = migrate.copy_path

    def interrupted(*args, **kwargs):
        os.kill(os.getpid(), signal.SIGINT)
        return real(*args, **kwargs)

    before = signal.getsignal(signal.SIGINT)
    monkeypatch.setattr(migrate, "copy_path", interrupted)
    code, output = run(answers=SAFE)
    assert code == 130
    assert signal.getsignal(signal.SIGINT) is before
    assert "cerberus migrate claude" in output
    assert "as it was" in output
    assert world.work_projects.is_symlink()
    assert not world.manifest.exists()


def test_an_interrupted_separation_is_finished_after_a_yes(world, run, monkeypatch):
    real = migrate.move

    def failing(source, target):
        real(source, target)
        raise OSError("power cut")

    with monkeypatch.context() as patch:
        patch.setattr(migrate, "move", failing)
        code, output = run(answers=["y", "y", "y", "", "n", "y", "", "y"])
    assert code == 1
    assert "power cut" in output and "--undo" in output
    assert not os.path.lexists(world.work_projects)
    assert crossings(world) == []
    with open(world.original("w1"), "a") as file:
        file.write("more\n")
    world.put(world.work_projects / "-new/n1.jsonl", "new work")
    before = client_files(world)
    assert run(answers=[""])[0] == 0
    assert client_files(world) == before
    said = []
    code, output = run(
        answers=["y"], asked=lambda left, output: said.append(output.getvalue())
    )
    assert code == 0
    assert "continued on personal" in said[0] and "Work [2J plan" in said[0]
    assert_all_named(world, before, said[0])
    assert load(world.state).state == "done"
    assert [entry["session"] for entry in crossings(world)] == ["u1"]


def test_running_it_again_says_it_is_done(world, run):
    world.apply()
    code, output = run()
    assert code == 0
    assert "Already separated" in output


HOW = pytest.mark.parametrize("how", ["put back", "new link"])
ITEMS = pytest.mark.parametrize(
    "items", [("projects",), ("plugins",), ("projects", "plugins")]
)


@HOW
@ITEMS
def test_what_was_shared_again_by_hand_is_not_called_separate(world, run, items, how):
    world.apply("u1")
    world.share_again(items, how)
    before = tree_hash(world.personal.home, world.work.home)
    code, output = run()
    assert code == 1
    assert "Already separated" not in output
    assert "shared with the personal one again" in output
    assert "cerberus doctor" in output and "--archive" not in output
    assert tree_hash(world.personal.home, world.work.home) == before


@ITEMS
def test_undo_of_what_was_shared_again_by_hand_names_doctor(world, run, items):
    world.apply("u1")
    world.share_again(items, "new link")
    before = tree_hash(world.personal.home, world.work.home)
    code, output = run("--undo")
    assert code == 1
    assert "cerberus doctor" in output and "--archive" not in output
    assert tree_hash(world.personal.home, world.work.home) == before


@HOW
@pytest.mark.parametrize("items", [("projects",), ("projects", "plugins")])
def test_archive_never_moves_the_only_copy(world, run, items, how):
    """The work history is the personal one again, so there is no other copy."""
    world.apply("u1")
    world.share_again(items, how)
    before = tree_hash(world.personal.home, world.work.home)
    code, output = run("--archive")
    assert code == 1
    assert "cerberus doctor" in output and "Next" not in output
    with pytest.raises(MigrationError, match="not separate any more"):
        migrate.archive(world.state, [key("w1"), key("u1")])
    assert tree_hash(world.personal.home, world.work.home) == before


@HOW
def test_archive_goes_on_if_only_the_plugins_are_shared_again(world, run, how):
    world.apply()
    world.share_again(("plugins",), how)
    assert run("--archive", answers=["y", "y"])[0] == 0
    assert not world.original("w1").exists() and world.copy("w1").exists()


@pytest.mark.parametrize("of", ["work", "personal"])
def test_archive_skips_a_project_that_is_linked(world, of):
    """The same file under two names is one copy."""
    world.apply()
    first, second = world.projects / PROJECT, world.work_projects / PROJECT
    if of == "work":
        first, second = second, first
    first.rename(world.home / "moved")
    first.symlink_to(second)
    before = contents(second)
    assert migrate.archive(world.state, [key("w1")]) == [key("w1")]
    assert contents(second) == before


def test_archive_refuses_a_personal_history_that_links_to_work(world, run):
    world.apply()
    world.projects.rename(world.home / "moved")
    world.projects.symlink_to(world.work_projects)
    before = contents(world.work_projects)
    assert run("--archive")[0] == 1
    assert contents(world.work_projects) == before


def test_an_undo_with_nothing_to_change_says_so(world, run):
    world.apply()
    world.share_again(("projects", "plugins"), "put back")
    before = client_files(world)
    code, output = run("--undo", answers=["y"])
    assert code == 0
    assert "belong to Claude:" not in output and "Changed:" not in output
    assert "links are back already" in output
    assert "Done. Nothing of Claude's was changed." in output
    assert client_files(world) == before
    assert load(world.state) is None


NOW = "These sessions are only asked about now."


def test_what_is_only_asked_now_is_said_first(world, run, children):
    said = []
    _, output = run(
        answers=["y", "", "", "", "", "", "", "y"],
        asked=lambda left, output: said.append(output.getvalue()),
    )
    assert output.count(NOW) == 1
    assert "--undo" in output.split(NOW)[1].split("[y]es")[0]
    first = next(text for text in said if "Mixed work and other" in text)
    assert NOW in first
    assert "Mixed work and other" not in first.split(NOW)[0]


def test_nothing_is_said_of_questions_that_do_not_come(world, run):
    world.original("m1").unlink()
    world.original("u1").unlink()
    _, output = run(answers=["y", "", "", "y"])
    assert NOW not in output


def test_problems_in_every_part_stop_before_any_question(world, run):
    world.put(world.plugins / "installed_plugins.json", "{")
    world.original("w1").unlink()
    world.original("w1").symlink_to(world.original("p1"))
    world.history(world.work, "w1", "m1")
    code, output = run()
    assert code == 1
    assert "installed_plugins.json" in output and "w1.jsonl is a link" in output


def test_running_claude_is_named_before_any_question(world, run, no_claude):
    (no_claude / "77").mkdir()
    (no_claude / "77/comm").write_text("claude\n")
    code, output = run()
    assert code == 1
    assert "77" in output


def test_a_running_claude_does_not_hide_the_plan(world, no_claude, capsys):
    (no_claude / "77").mkdir()
    (no_claude / "77/comm").write_text("claude\n")
    assert main(["migrate", "claude"]) == 0
    output = capsys.readouterr()
    assert "Mixed talk" in output.out
    assert "77" in output.err


def test_unlistable_history_is_an_error_message(world, run, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("cannot list projects")

    monkeypatch.setattr(migrate_command, "make_plan", fail)
    code, output = run()
    assert code == 1
    assert "cannot list projects" in output


def test_undo_asks_and_says_where_the_copies_are(world, run):
    world.apply()
    before = client_files(world)
    assert run("--undo", answers=[""])[0] == 0
    assert client_files(world) == before
    said = []
    code, output = run(
        "--undo",
        answers=["y"],
        asked=lambda left, output: said.append(output.getvalue()),
    )
    assert code == 0
    assert world.work_projects.is_symlink()
    assert_all_named(world, before, said[0])
    done = output[len(said[0]) :]
    assert "projects.cerberus-undone-" in done
    assert "installed_plugins.json.cerberus-backup" in done


@pytest.mark.parametrize("items", [("projects",), ("plugins",)])
def test_undo_of_one_part_names_only_that(world, run, items):
    world.apply(items=items, lists=False)
    before = client_files(world)
    code, output = run("--undo", answers=["y"])
    assert code == 0
    assert_all_named(world, before, output.split("[y]es")[0])
    other = {"projects": "plugins", "plugins": "projects"}[items[0]]
    assert f"{other}.cerberus-undone" not in output


def test_undo_tells_what_is_missing_and_changed(world, run):
    world.apply("m1", "u1")
    for path in (world.copy("w1"), world.copy("m1"), world.original("m1")):
        path.unlink()
    world.original("u1").unlink()
    world.put(world.work_plugins / "cache/new", "x")
    said = []
    code, output = run(
        "--undo",
        answers=["y"],
        asked=lambda left, output: said.append(output.getvalue()),
    )
    assert code == 0
    assert "2 copied files are gone" in said[0]
    assert "1 of them has no original" in said[0]
    assert "only copy" in said[0] and "only copy" in output[len(said[0]) :]
    assert "cache/new" in said[0]


def test_a_refused_undo_says_why_and_what_works(world, run):
    world.apply()
    world.copy("w1").write_text("more")
    code, output = run("--undo")
    assert code == 1
    assert "w1.jsonl" in output
    assert "cerberus migrate claude --archive" in output


def test_a_stopped_undo_with_new_work_names_a_way_on(world, run, monkeypatch):
    world.apply()

    def fail(*args):
        raise OSError("power cut")

    with monkeypatch.context() as patch:
        patch.setattr(migrate_undo, "move", fail)
        code, output = run("--undo", answers=["y"])
    assert code == 1 and "Go on with: cerberus migrate claude --undo" in output
    for command in ((), ("--archive",)):
        code, output = run(*command)
        assert code == 1 and "cerberus migrate claude --undo" in output
    world.new_work()
    code, output = run("--undo")
    assert code == 1
    assert "n1.jsonl" in output and "cerberus migrate claude --archive" in output
    assert run("--archive", answers=["y", "y"])[0] == 0


def test_a_running_claude_stops_the_lists_alone_too(world, run, no_claude):
    world.apply(lists=False)
    (no_claude / "77").mkdir()
    (no_claude / "77/comm").write_text("claude\n")
    code, output = run()
    assert code == 1 and "77" in output


def test_archive_asks_once_for_work_and_one_by_one_for_mixed(world, run):
    world.session("w2", "w")
    before = contents(world.projects)
    world.apply("m1", "u1")
    files = client_files(world)
    said = []
    code, output = run(
        "--archive",
        answers=["y", "", "y", "y"],
        asked=lambda left, output: said.append(output.getvalue()),
    )
    assert code == 0
    summary = said[-1].split("This will now happen:")[1]
    assert "2 work sessions" in summary and "1 other session" in summary
    for name in ("w1", "w2", "u1"):
        assert f"~/.claude/projects/-repo/{name}.jsonl" in summary
        assert f"archive/claude/-repo/{name}.jsonl" in summary
    assert "m1.jsonl" not in summary
    assert not world.original("w1").exists() and not world.original("w2").exists()
    assert world.original("m1").exists()
    assert not world.original("u1").exists()
    assert "Mixed talk" in output
    assert contents(world.home) >= before
    assert_all_named(world, files, said[-1])
    assert "~/.claude/projects/-repo/w1.jsonl" in said[0]
    assert "~/.local/state/cerberus/archive/claude/-repo/w1.jsonl" in said[0]
    assert "can no longer resume" in said[0]
    assert "~/.claude/projects/-repo/u1.jsonl" in output[len(said[-1]) :]
    assert run("--archive", answers=["n"])[0] == 0


def test_archive_looks_for_a_running_claude_before_any_question(world, run, no_claude):
    world.apply()
    (no_claude / "77").mkdir()
    (no_claude / "77/comm").write_text("claude\n")
    code, output = run("--archive")
    assert code == 1 and "77" in output
    assert "Move the originals" not in output


def test_archive_keeps_the_same_id_in_two_projects_apart(world, run):
    world.session("w1", "w", "p", project="-other")
    world.apply("w1")
    assert run("--archive", answers=["y", "", "y"])[0] == 0
    assert not world.original("w1").exists()
    assert (world.projects / "-other/w1.jsonl").exists()


def test_archive_names_what_it_skipped(world, run):
    world.apply()
    world.original("w1").write_text("more")
    code, output = run("--archive", answers=["y", "y"])
    assert code == 0
    assert "Skipped" in output and "-repo/w1" in output


def test_ctrl_c_in_the_archive_questions_moves_nothing(world, run):
    world.apply("m1")
    for answers in (["y", None], ["y", "", None], ["y", "", ""]):
        code = run("--archive", answers=answers)[0]
        assert code == (0 if answers[-1] == "" else 130)
        assert world.original("w1").exists()
        assert load(world.state).state == "done"


def test_undo_and_archive_exclude_each_other(world, run):
    assert run("--undo", "--archive")[0] == 2


def test_a_second_run_is_refused(world, run):
    with migrate.exclusive(world.state):
        code, output = run()
    assert code == 1
    assert "another" in output


# What the texts promise


def stop_between_renames(world, monkeypatch, moves=1, **options):
    real, count = migrate.move, [moves]

    def failing(*args):
        if count[0] == 0:
            raise OSError("power cut")
        count[0] -= 1
        return real(*args)

    with monkeypatch.context() as patch:
        patch.setattr(migrate, "move", failing)
        with pytest.raises(OSError, match="power cut"):
            world.apply(**options)


def plan_of(world, *items):
    return migrate.make_plan(
        SessionIndex(world.store), world.personal, world.work, items=items
    )


PARTS = ("projects", "plugins")
LINKS = {"projects": "history", "plugins": "plugins"}
WAS_ARCHIVED = {"no": False, "begun": False, "some": True, "all": True}


def subsets(items):
    counts = range(len(items) + 1)
    return [c for n in counts for c in itertools.combinations(items, n)]


def possible_states():
    """(done, later, how far later got, archived), with every combination."""
    for done, archived in itertools.product(subsets(PARTS), WAS_ARCHIVED):
        if archived != "no" and "projects" not in done:
            continue  # only a separate history can be archived
        yield done, (), "", archived
        rest = tuple(item for item in PARTS if item not in done)
        for later in subsets(rest)[1:]:
            yield done, later, "staged", archived
            yield done, later, "renamed", archived
        if "plugins" in done:
            yield done, ("lists",), "staged", archived


STATES = list(possible_states())


def fail_with(monkeypatch, module, name, after, action):
    """Run action, whose call number after + 1 of this function fails."""
    real, count = getattr(module, name), [after]

    def failing(*args, **kwargs):
        if count[0] == 0:
            raise OSError("power cut")
        count[0] -= 1
        return real(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(module, name, failing)
        with pytest.raises(OSError, match="power cut"):
            action()


def make_state(world, monkeypatch, done, later, how, archived):
    if done:
        world.apply(*(("m1",) if "projects" in done else ()), items=done, lists=False)
    both = [key("w1"), key("m1")]
    if archived == "begun":
        fail_with(
            monkeypatch,
            migrate_archive,
            "move",
            0,
            lambda: migrate.archive(world.state, both),
        )
    elif archived != "no":
        chosen = both[:1] if archived == "some" else both
        assert migrate.archive(world.state, chosen) == []
    if later == ("lists",):
        options = {"plan": plan_of(world), "items": (), "lists": True}
        name, after = "change_registries", 0
    elif later:
        options = {"plan": plan_of(world, *later), "items": later, "lists": False}
        name, after = "move", int(how == "renamed")
    if later:
        fail_with(monkeypatch, migrate, name, after, lambda: world.apply(**options))


@pytest.fixture
def always(world, monkeypatch):
    """Run a printed command, giving the same answer to every question."""

    class Same(Terminal):
        def __init__(self, answer):
            super().__init__()
            self.answer = answer

        def readline(self, *args):
            return f"{self.answer}\n"

    def command(text, answer="y"):
        output = Terminal()
        monkeypatch.setattr(sys, "stdin", Same(answer))
        monkeypatch.setattr(sys, "stdout", output)
        monkeypatch.setattr(sys, "stderr", output)
        return main(text.split()[1:]), output.getvalue()

    return command


def commands_in(text):
    found = re.findall(r"cerberus migrate claude(?: --[a-z]+)?", text)
    return list(dict.fromkeys(found))


def is_shared(world, item):
    return (world.work.home / item).is_symlink()


def no_staging(world):
    return not list(world.work.home.glob("*.cerberus-staging"))


def check_separated(world, text):
    if "To finish it" in text:
        assert load(world.state).state != "staged"
        assert no_staging(world)
        return
    assert not is_shared(world, "projects") and not is_shared(world, "plugins")
    assert load(world.state).lists == "done"
    assert no_staging(world)


def check_archived(world, text):
    for session in load(world.state).copied:
        name = f"{session.key}.jsonl"
        assert not (world.projects / name).exists()
        assert (world.archived / name).exists()


def check_undone(world, text):
    named = text.split("To share the ")[1].split(" again")[0]
    kept = "history stays separate" in text
    assert is_shared(world, "projects") == ("history" in named or not kept)
    assert is_shared(world, "plugins")
    assert not ("history" in named and kept)
    assert no_staging(world)


CHECKS = {
    "cerberus migrate claude": check_separated,
    "cerberus migrate claude --archive": check_archived,
    "cerberus migrate claude --undo": check_undone,
}


@pytest.fixture
def again(world):
    """Put the home back as it was when this was first called."""
    copy = world.home.parent / f"{world.home.name}-before"

    def restore():
        if copy.exists():
            shutil.rmtree(world.home)
            shutil.copytree(copy, world.home, symlinks=True)
        else:
            shutil.copytree(world.home, copy, symlinks=True)

    yield restore
    shutil.rmtree(copy, ignore_errors=True)


@pytest.mark.parametrize("done, later, how, archived", STATES)
def test_the_undo_hint_is_what_undo_does(
    world, always, again, monkeypatch, done, later, how, archived
):
    make_state(world, monkeypatch, done, later, how, archived)
    text = migrate_status.state_text(world.store)
    before = everything(world)
    assert ("originals were archived" in text) == WAS_ARCHIVED[archived]
    in_place = bool(done) or how == "renamed"
    assert ("your Claude data is as it was" in text) == (not in_place)
    for item in done:
        if how != "renamed" and later != ("lists",):
            separate = text.split("Separate now: ")[1].split(".")[0]
            assert LINKS[item] in separate
    if how == "staged" and later != ("lists",):
        for item in later:
            assert f"~/.claude-work/{item}.cerberus-staging (" in text
    printed = commands_in(text)
    assert printed
    if "projects" in done and archived != "all" and how != "renamed":
        assert later == ("lists",) or "cerberus migrate claude --archive" in printed
    for command in printed:
        again()
        code, output = always(command)
        assert code == 0, (command, output)
        CHECKS[command](world, text)
        assert everything(world) >= before


@pytest.mark.parametrize(
    "done, later, how, archived", [s for s in STATES if s[2] == "staged"]
)
def test_declining_an_unfinished_part_forgets_it(
    world, always, monkeypatch, done, later, how, archived
):
    make_state(world, monkeypatch, done, later, how, archived)
    links = {item: is_shared(world, item) for item in PARTS}
    before = everything(world)
    code, output = always("cerberus migrate claude", "n")
    assert code == 0
    assert {item: is_shared(world, item) for item in PARTS} == links
    assert everything(world) >= before
    current = load(world.state)
    if later == ("lists",):
        assert migrate.interrupted(current)  # it has begun, so it can only go on
        return
    assert no_staging(world)
    for item in later:
        assert f"Removed the unused copies in ~/.claude-work/{item}." in output
    if done:
        assert (current.done, current.pending) == (done, ())
        assert current.state != "staged"
    else:
        assert current is None


def test_an_undo_discards_an_unfinished_copy(world, run, monkeypatch):
    make_state(world, monkeypatch, ("projects",), ("plugins",), "staged", "no")
    code, output = run("--undo", answers=["y"])
    assert code == 0
    before, after = output.split("[y]es")
    assert "~/.claude-work/plugins.cerberus-staging" in before
    assert "Removed the unused copies in ~/.claude-work/plugins." in after
    assert not list(world.work.home.glob("plugins.cerberus-*"))
    assert is_shared(world, "projects")


def test_an_undo_names_copies_without_a_manifest(world, run, monkeypatch):
    world.apply(items=("projects",), lists=False)
    stop_after_copying(world, monkeypatch, ("plugins",))
    code, output = run("--undo", answers=["y"])
    assert code == 0
    assert "~/.claude-work/plugins.cerberus-staging" in output.split("[y]es")[0]
    assert no_staging(world)


# Unused copies whose originals are gone, and folders of the user's own


def stop_after_copying(world, monkeypatch, items, saved=False):
    """All is copied, and the plan of what to do with it is saved or not."""
    name, after = ("move", 0) if saved else ("check_copies", len(items) - 1)
    options = {"plan": plan_of(world, *items), "items": items, "lists": False}
    fail_with(monkeypatch, migrate, name, after, lambda: world.apply(**options))


ANSWERS = {"decline": ("", "n"), "yes": ("", "y"), "undo": (" --undo", "y")}


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("originals", ["there", "missing", "changed"])
@pytest.mark.parametrize("command", ANSWERS)
@pytest.mark.parametrize("done", [(), ("projects",), ("plugins",)])
def test_the_last_copy_is_never_deleted(
    world, always, monkeypatch, done, command, originals, saved
):
    if done:
        world.apply(items=done, lists=False)
    left = tuple(item for item in PARTS if item not in done)
    stop_after_copying(world, monkeypatch, left, saved)
    before = everything(world)
    if left[0] == "projects":
        original, what = world.original("w1"), "Work [2J plan (-repo/w1.jsonl)"
    else:
        original, what = world.plugins / "cache/tool/run.sh", "cache/tool/run.sh"
    if originals == "missing":
        original.unlink()
    elif originals == "changed":
        original.write_text("something else\n")
    before |= everything(world)
    option, answer = ANSWERS[command]
    code, output = always(f"cerberus migrate claude{option}", answer)
    assert everything(world) >= before
    if command == "undo" and not done:
        assert code == 1 and "othing to undo" in output
        return
    assert code == 0, output
    assert no_staging(world)
    kept = list(world.work.home.glob("*.cerberus-kept-*"))
    if originals == "there":
        assert kept == []
        return
    assert [path.name.split(".")[0] for path in kept] == [left[0]]
    told = output.split(f"aside to ~/.claude-work/{kept[0].name}")[1]
    assert "1 file " in told and what in told
    assert "Claude does not list" in told
    assert ("To bring" in told) == (left[0] == "projects")
    assert ".cerberus-kept-TIMESTAMP" in output.split("[y]es")[0]


@pytest.mark.parametrize("kind", ["folder", "empty", "file", "link"])
@pytest.mark.parametrize("item", PARTS)
@pytest.mark.parametrize("done", [(), ("projects",), PARTS])
def test_a_folder_of_the_user_is_left_alone(
    world, always, capsys, monkeypatch, done, item, kind
):
    if done:
        world.apply(items=done, lists=False)
    own = world.work.home / f"{item}.cerberus-staging"
    if kind == "folder":
        world.put(own / "notes.txt", "mine")
    elif kind == "empty":
        own.mkdir()
    elif kind == "file":
        world.put(own, "mine")
    else:
        own.symlink_to(world.projects)
    before = client_files(world), world.manifest.exists() and world.saved()
    commands = [("", "y"), ("", "n"), *([(" --undo", "y")] if done else [])]
    for option, answer in commands:
        code, output = always(f"cerberus migrate claude{option}", answer)
        assert code == 1, output
        assert f"{own.name}, but Cerberus did not make it" in output
        assert "[y]es" not in output
        after = client_files(world), world.manifest.exists() and world.saved()
        assert after == before
    assert main(["migrate", "claude"]) == 1
    assert client_files(world) == before[0]
    if "projects" in done:
        assert always("cerberus migrate claude --archive")[0] == 0
        assert client_files(world)[own] == before[0][own]


def test_a_folder_the_user_makes_after_a_stopped_run_is_left_alone(
    world, run, monkeypatch
):
    stop_after_copying(world, monkeypatch, PARTS, saved=True)
    assert run(answers=["", ""])[0] == 0
    own = world.put(world.work.home / "projects.cerberus-staging/x", "mine")
    code, output = run()
    assert code == 1 and "did not make it" in output
    assert own.read_text() == "mine"


@pytest.mark.parametrize("ask", [True, False])
def test_without_questions_unused_copies_stay_and_are_named(
    world, run, monkeypatch, capsys, ask
):
    stop_after_copying(world, monkeypatch, PARTS, saved=True)
    world.put(world.plugins / "installed_plugins.json", "{")
    world.history(world.work, "gone")
    world.projects.rename(world.home / "away")
    before = client_files(world)
    if ask:
        code, output = run()
        assert code == 1
    else:
        assert main(["migrate", "claude"]) in (0, 1)
        output = "".join(capsys.readouterr())
    assert client_files(world) == before
    assert "projects.cerberus-staging" in output and "stay for now" in output
    assert "Once you have answered" not in output
    assert "This changes files" not in output


def test_a_plan_without_a_terminal_leaves_unused_copies(world, monkeypatch, capsys):
    stop_after_copying(world, monkeypatch, PARTS, saved=True)
    before = client_files(world)
    assert main(["migrate", "claude"]) == 0
    output = capsys.readouterr().out
    assert client_files(world) == before
    assert "projects.cerberus-staging" in output and "stay for now" in output
    assert "Once you have answered" not in output


def test_what_was_kept_aside_is_named_again(world, run, monkeypatch):
    stop_after_copying(world, monkeypatch, PARTS, saved=True)
    world.original("w1").unlink()
    shutil.rmtree(world.projects / PROJECT / "w1")
    assert "3 files there" in run(answers=["", ""])[1]
    kept = next(world.work.home.glob("projects.cerberus-kept-*"))
    output = run(answers=["", ""])[1]
    assert f"~/.claude-work/{kept.name}" in output.split("[y]es")[0]
    assert kept.exists()


def test_a_cut_off_plugin_list_is_named_and_kept(world, run, monkeypatch):
    world.apply(lists=False)
    options = {"plan": plan_of(world), "items": (), "lists": True}
    fail_with(
        monkeypatch, migrate, "change_registries", 0, lambda: world.apply(**options)
    )
    new = world.put(world.plugins / "installed_plugins.json.cerberus-new", "{ my own")
    before = everything(world)
    code, output = run(answers=["y"])
    assert code == 0
    assert everything(world) >= before
    assert not new.exists()
    said, done = output.split("[y]es")
    assert "installed_plugins.json.cerberus-kept-TIMESTAMP" in said
    assert "installed_plugins.json.cerberus-kept-2" in done


def test_an_archive_folder_that_cannot_be_made_changes_nothing(world, run):
    world.apply(items=("projects",), lists=False)
    world.put(world.state / "archive", "a file in the way")
    before = world.manifest.read_bytes()
    code, output = run("--archive", answers=["y", "y"])
    assert code == 1
    assert world.manifest.read_bytes() == before
    assert "originals were archived" not in output
    assert run("--undo", answers=["y"])[0] == 0
    assert world.work_projects.is_symlink()


def undo_line(text, title):
    block = text.split(f"\n{title}\n")[1]
    return next(line for line in block.splitlines() if "Undo:" in line)


def test_the_undo_lines_of_the_blocks_know_the_state(world, run):
    said = []

    def asked(left, output):
        said.append(output.getvalue())

    run(answers=["y", "", "", "", "", "y"], asked=asked)
    assert "archived" in undo_line(said[0], "History")
    assert "new work" in undo_line(said[0], "Plugins")
    said.clear()
    run(answers=[""], asked=asked)
    assert "history too" in undo_line(said[0], "Plugins")
    migrate.archive(world.state, [key("w1")])
    said.clear()
    run(answers=["y", "", "y"], asked=asked)
    assert "history stays separate" in undo_line(said[0], "Plugins")
    assert run("--undo", answers=["y"])[0] == 0
    assert world.work_plugins.is_symlink() and not world.work_projects.is_symlink()


def test_archiving_says_what_undo_still_does(world, run):
    world.apply()
    code, output = run("--archive", answers=["y", "y"])
    assert code == 0
    assert "no longer works" not in output
    assert (
        output.count("the history stays separate")
        + output.count("The history stays separate")
        >= 2
    )


# Copies left by a run that stopped


def test_a_stopped_later_copy_is_named_with_the_way_on(world, run, monkeypatch):
    world.apply(items=("projects",), lists=False)

    def fail(*args):
        raise MigrationError("no luck")

    with monkeypatch.context() as patch:
        patch.setattr(migrate, "check_copies", fail)
        code, output = run(answers=["y", "", "y"])
    assert code == 1
    assert "~/.claude-work/plugins.cerberus-staging (" in output
    assert "cerberus migrate claude" in output.split("plugins.cerberus-staging (")[1]
    assert run(answers=["y", "", "y"])[0] == 0
    assert not (world.work.home / "plugins.cerberus-staging").exists()


@pytest.mark.parametrize("declined", ["projects", "plugins"])
def test_copies_of_a_declined_part_are_removed(world, run, monkeypatch, declined):
    def fail(*args):
        raise MigrationError("no luck")

    with monkeypatch.context() as patch:
        patch.setattr(migrate, "save", fail)
        assert run(answers=SAFE)[0] == 1
    staging = world.work.home / f"{declined}.cerberus-staging"
    assert staging.exists()
    answers = (
        ["", "y", "", "y"] if declined == "projects" else ["y", "", *[""] * 3, "y"]
    )
    code, output = run(answers=answers)
    assert code == 0
    assert not staging.exists()
    before, after = output.split("Make these changes?")
    assert f"~/.claude-work/{declined}.cerberus-staging" in before.split("will now")[1]
    assert f"Removed the unused copies in ~/.claude-work/{declined}." in after


# Wording


def test_archived_originals_are_not_said_to_be_there(world, run):
    world.apply("m1", items=("projects",), lists=False)
    run("--archive", answers=["y", "", "y"])
    code, output = run(answers=["y", "", "y"])
    assert code == 0
    assert "1 original session is still" in output
    run("--undo", answers=["y"])
    run("--archive", answers=["y", "y"])
    code, output = run(answers=["y", "", "y"])
    assert code == 0
    assert "resumed with plain claude" not in output


@pytest.mark.parametrize("option", [(), ("--undo",)])
def test_new_work_that_was_kept_is_explained(world, run, monkeypatch, option):
    stop_between_renames(world, monkeypatch)
    world.new_work()
    code, output = run(*option, answers=["y"])
    assert code == 0
    text = (
        "New work kept in ~/.claude-work/projects.cerberus-found. Claude does not "
        "list it there: to use it, move its project folders into "
        "~/.claude-work/projects."
    )
    before, after = output.split("[y]es")
    assert text in before and text in after
    assert "copies are kept in ~/.claude-work/projects.cerberus-found" not in output


# Crossings


@pytest.mark.parametrize("option", ["--undo", "--archive"])
def test_damaged_consents_do_not_stop_undo_or_archive(world, run, option):
    world.apply("u1")
    world.put(world.state / "consents.json", "{")
    answers = ["y"] if option == "--undo" else ["y", "", "y"]
    code, output = run(option, answers=answers)
    assert code == 0
    assert output.count("consents.json") == 1
    assert [entry["session"] for entry in crossings(world)] == ["u1"]
    run("--archive") if option == "--undo" else run("--archive", answers=[""])
    assert len(crossings(world)) == 1


# Problems in one part


@not_root
def test_a_plugin_problem_leaves_the_history_to_choose(world, run, locked):
    locked(world.plugins / "cache/tool/run.sh")
    code, output = run(answers=["y", "", "", "", "y"])
    assert code == 0
    assert load(world.state).done == ("projects",)
    said = output.split("This changes files")[0]
    assert "Plugins cannot be separated yet" in said and "run.sh" in said
    assert "History cannot" not in said


@not_root
def test_a_history_problem_leaves_the_plugins_to_choose(world, run, locked):
    locked(world.original("p1"))
    code, output = run(answers=["y", "y", "y"])
    assert code == 0
    assert load(world.state).done == ("plugins",)
    said = output.split("This changes files")[0]
    assert "History cannot be separated yet" in said and "p1" in said
    assert "Plugins cannot" not in said


def test_a_damaged_list_does_not_block_an_interrupted_history(world, run, monkeypatch):
    stop_between_renames(world, monkeypatch, items=("projects",), lists=False)
    world.put(world.plugins / "installed_plugins.json", "{")
    assert run(answers=["y"])[0] == 0
    assert load(world.state).done == ("projects",)
