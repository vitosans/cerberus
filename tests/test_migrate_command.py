import io
import itertools
import json
import os
import signal
import sys

import pytest
from migration import PROJECT, contents, key, no_claude, tree_hash, world

from cerberus import migrate, migrate_command, migrate_undo
from cerberus.cli import main
from cerberus.migrate import MigrationError, load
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
    assert set(logged) == {"m1", "u1"}
    assert (logged["m1"]["source"], logged["u1"]["source"]) == ("work", "unknown")
    assert logged["m1"]["destination"] == "work"
    assert logged["m1"]["account"] == "claude-work"
    assert "Mixed" not in json.dumps(crossings(world))
    assert world.store.has_consent("m1", world.work)
    assert world.copy("m1").exists() and world.copy("u1").exists()
    assert (world.work_projects / PROJECT / "memory/MEMORY.md").exists()
    run()
    assert len(crossings(world)) == 2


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
    assert "projects.cerberus-staging" in output and "clears" in output


def test_crossings_that_could_not_be_logged_are_logged_later(world, run, monkeypatch):
    def fail(*args, **kwargs):
        raise StoreError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "log_crossing", fail)
        assert run(answers=["y", "", "y", "", "", "y"])[0] == 1
    assert load(world.state).state == "done"
    run(answers=[""])
    assert [entry["session"] for entry in crossings(world)] == ["m1"]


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
        code, output = run(answers=["y", "y", "y", "y", "", "", "y"])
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
    assert [entry["session"] for entry in crossings(world)] == ["m1"]


def test_running_it_again_says_it_is_done(world, run):
    world.apply()
    code, output = run()
    assert code == 0
    assert "Already separated" in output


def test_problems_are_listed_and_stop_before_any_question(world, run):
    world.put(world.plugins / "installed_plugins.json", "{")
    code, output = run()
    assert code == 1
    assert "installed_plugins.json" in output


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
    assert run("--archive", answers=["y"])[0] == 0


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
        answers=["y", "", "y"],
        asked=lambda left, output: said.append(output.getvalue()),
    )
    assert code == 0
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


def test_archive_keeps_the_same_id_in_two_projects_apart(world, run):
    world.session("w1", "w", "p", project="-other")
    world.apply("w1")
    assert run("--archive", answers=["y", ""])[0] == 0
    assert not world.original("w1").exists()
    assert (world.projects / "-other/w1.jsonl").exists()


def test_archive_names_what_it_skipped(world, run):
    world.apply()
    world.original("w1").write_text("more")
    code, output = run("--archive", answers=["y"])
    assert code == 0
    assert "Skipped" in output and "-repo/w1" in output


def test_ctrl_c_in_the_archive_questions_moves_nothing(world, run):
    world.apply("m1")
    assert run("--archive", answers=["y", None])[0] == 130
    assert world.original("w1").exists()


def test_undo_and_archive_exclude_each_other(world, run):
    assert run("--undo", "--archive")[0] == 2


def test_a_second_run_is_refused(world, run):
    with migrate.exclusive(world.state):
        code, output = run()
    assert code == 1
    assert "another" in output
