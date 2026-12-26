import io
import json
import os
import signal
import sys

import pytest
from migration import PROJECT, contents, no_claude, tree_hash, world

from cerberus import migrate, migrate_command
from cerberus.cli import main
from cerberus.migrate import MigrationError, load

__all__ = ["no_claude", "world"]  # fixtures


class Terminal(io.StringIO):
    def isatty(self):
        return True


class Script(Terminal):
    """Answers in order. None is Ctrl-C."""

    def __init__(self, *answers):
        super().__init__()
        self.answers = list(answers)

    def readline(self, *args):
        answer = self.answers.pop(0)
        if answer is None:
            raise KeyboardInterrupt
        return f"{answer}\n"


@pytest.fixture
def run(world, monkeypatch):
    """Run the command at a terminal, and return its code and what it printed."""

    def command(*args, answers=()):
        script, output = Script(*answers), Terminal()
        monkeypatch.setattr(sys, "stdin", script)
        monkeypatch.setattr(sys, "stdout", output)
        monkeypatch.setattr(sys, "stderr", output)
        code = main(["migrate", "claude", *args])
        assert script.answers == []
        return code, output.getvalue()

    return command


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
    assert run(answers=[""])[0] == 0
    assert tree_hash(world.personal.home, world.work.home) == before


def test_safe_answers_copy_only_all_work_sessions(world, run):
    # Go ahead, the mixed one, leave the unknown ones, memory.
    code, output = run(answers=["y", "", "", ""])
    assert code == 0
    assert load(world.state).sessions == ("w1",)
    assert crossings(world) == []
    assert "Leave all 1 on personal?" in output
    assert "[Y]es  [n]o" in output
    assert "1 file" in output  # the memory folder's size
    for text in ("own history", "plain claude", "--undo", "--archive"):
        assert text in output
    assert "cleanupPeriodDays" in output and "30 days" in output


def test_confirmed_mixed_session_is_logged_as_a_crossing(world, run):
    assert run(answers=["y", "y", "n", "y", "y"])[0] == 0
    logged = {entry["session"]: entry for entry in crossings(world)}
    assert set(logged) == {"m1", "u1"}
    assert logged["m1"]["destination"] == "work"
    assert logged["m1"]["account"] == "claude-work"
    assert "Mixed" not in json.dumps(crossings(world))
    assert world.store.has_consent("m1", world.work)
    assert world.copy("m1").exists() and world.copy("u1").exists()
    assert (world.work_projects / PROJECT / "memory/MEMORY.md").exists()


@pytest.mark.parametrize("answers", [[None], ["y", None], ["y", "y", None]])
def test_ctrl_c_at_a_question_cancels_everything(world, run, answers):
    code, output = run(answers=answers)
    assert code == 130
    assert load(world.state) is None
    assert crossings(world) == []
    assert "Nothing was changed" in output


def test_ctrl_c_while_copying_stops_between_files(world, run, monkeypatch):
    real = migrate.copy_tree

    def interrupted(*args, **kwargs):
        os.kill(os.getpid(), signal.SIGINT)
        return real(*args, **kwargs)

    before = signal.getsignal(signal.SIGINT)
    monkeypatch.setattr(migrate, "copy_tree", interrupted)
    code, output = run(answers=["y", "", "", ""])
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
        code, output = run(answers=["y", "", "", ""])
    assert code == 1
    assert "power cut" in output and "--undo" in output
    assert not os.path.lexists(world.work_projects)
    assert run(answers=[""])[0] == 0
    assert not os.path.lexists(world.work_projects)
    assert run(answers=["y"])[0] == 0
    assert load(world.state).state == "done"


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
    def fail(*args):
        raise OSError("cannot list projects")

    monkeypatch.setattr(migrate_command, "make_plan", fail)
    code, output = run()
    assert code == 1
    assert "cannot list projects" in output


def test_undo_asks_and_says_where_the_copies_are(world, run):
    world.apply()
    assert run("--undo", answers=[""])[0] == 0
    assert not world.work_projects.is_symlink()
    code, output = run("--undo", answers=["y"])
    assert code == 0
    assert world.work_projects.is_symlink()
    assert "projects.cerberus-undone-" in output


def test_a_refused_undo_says_why(world, run):
    world.apply()
    world.copy("w1").write_text("more")
    code, output = run("--undo", answers=["y"])
    assert code == 1
    assert "w1.jsonl" in output


def test_archive_asks_once_for_work_and_one_by_one_for_mixed(world, run):
    world.session("w2", "w")
    before = contents(world.projects)
    world.apply("m1", "u1")
    code, output = run("--archive", answers=["y", "", "y"])
    assert code == 0
    assert not world.original("w1").exists() and not world.original("w2").exists()
    assert world.original("m1").exists()
    assert not world.original("u1").exists()
    assert "Mixed talk" in output
    assert contents(world.home) >= before
    assert run("--archive", answers=["n"])[0] == 0


def test_archive_names_what_it_skipped(world, run):
    world.apply()
    world.original("w1").write_text("more")
    code, output = run("--archive", answers=["y"])
    assert code == 0
    assert "Skipped" in output and "w1" in output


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


def test_errors_leave_a_hint(world, run, monkeypatch):
    def fail(*args, **kwargs):
        raise MigrationError("no luck")

    monkeypatch.setattr(migrate, "check_copies", fail)
    code, output = run(answers=["y", "", "", ""])
    assert code == 1
    assert "no luck" in output and "as it was" in output
