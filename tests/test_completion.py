import argparse
import os
import shutil
import subprocess

import pytest

from cerberus import cli, completion
from cerberus.cli import main
from cerberus.models import Account, Label, Tool

BASH = shutil.which("bash", path=os.defpath)
ZSH = shutil.which("zsh", path=os.defpath)
NAMES = ["claude-personal", "claude-work"]

BASH_RUN = """
cerberus() { printf '%s\\n' claude-personal claude-work; }
source "$1"; shift
COMP_WORDS=("$@"); COMP_CWORD=$((${#COMP_WORDS[@]} - 1))
_cerberus
printf '%s\\n' "${COMPREPLY[@]}"
"""

# The stubs print what would be offered. The shell itself drops what does not
# start with the word being typed, so nothing is dropped here.
ZSH_RUN = """
cerberus() { print -l claude-personal claude-work }
compdef() { : }
_describe() { print -l -- ${${(P)@[-1]}%%:*} }
compadd() { print -l -- ${(P)@[-1]} }
compset() { print CUT $2 }
_files() { print FOLDERS }
_default() { print DEFAULT }
source $1; shift
words=("$@"); CURRENT=$#; PREFIX=$words[-1]
_cerberus
:  # it returns 1 when it offers nothing, as zsh expects
"""


def offered(shell: str, tmp_path, *words: str, parser=None, before="") -> list[str]:
    script = tmp_path / shell
    script.write_text(before + completion.script(shell, parser or cli._parser()))
    program, run, flags = {
        "bash": (BASH, BASH_RUN, ["--norc", "--noprofile"]),
        "zsh": (ZSH, ZSH_RUN, ["-f"]),
    }[shell]
    if program is None:
        pytest.skip(f"no {shell} here")
    done = subprocess.run(
        [program, *flags, "-c", run, shell, str(script), "cerberus", *words],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
        cwd=tmp_path,
    )
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""
    return sorted(line for line in done.stdout.splitlines() if line)


BOTH = pytest.mark.parametrize("shell", ["bash", "zsh"])
COMMANDS = sorted(cli._parser()._subparsers._group_actions[0].choices)


def test_every_command_is_known_to_the_test():
    assert COMMANDS == [
        "account",
        "completion",
        "continue",
        "doctor",
        "handoff",
        "migrate",
        "pin",
        "run",
        "sessions",
        "usage",
    ]


@BOTH
def test_first_word_offers_the_commands(shell, tmp_path):
    assert offered(shell, tmp_path, "") == COMMANDS


def test_bash_keeps_what_starts_with_the_typed_part(tmp_path):
    assert offered("bash", tmp_path, "co") == ["completion", "continue"]
    assert offered("bash", tmp_path, "run", "claude-w") == ["claude-work"]


@BOTH
@pytest.mark.parametrize(
    "words",
    [
        ("run", ""),
        ("continue", ""),
        ("sessions", ""),
        ("pin", ""),
        ("handoff", ""),
        ("handoff", "claude-work", "--from", ""),
        ("handoff", "--from", "claude-work", ""),
        ("handoff", "--basic", ""),
        ("account", "default", ""),
        ("account", "remove", ""),
        ("account", "shell", ""),
    ],
)
def test_accounts_are_offered_where_one_is_meant(shell, tmp_path, words):
    assert offered(shell, tmp_path, *words) == NAMES


@BOTH
@pytest.mark.parametrize(
    "words",
    [
        ("run", "claude-work", ""),
        ("account", "add", ""),
        ("account", "list", ""),
        ("handoff", "claude-work", "--session", ""),
        ("account", "label", "--identity", ""),
        ("usage", ""),
        ("account", "label", "claude-work", "work", ""),
        ("account", "shell", "claude-work", "bash", ""),
    ],
)
def test_nothing_is_offered_where_nothing_is_known(shell, tmp_path, words):
    assert offered(shell, tmp_path, *words) == []


@BOTH
def test_sub_commands_are_offered(shell, tmp_path):
    assert offered(shell, tmp_path, "account", "") == sorted(
        ["add", "default", "label", "list", "remove", "shell"]
    )
    assert offered(shell, tmp_path, "migrate", "") == ["claude"]
    assert offered(shell, tmp_path, "completion", "") == ["bash", "zsh"]


@BOTH
def test_values_of_an_option_are_offered(shell, tmp_path):
    add = ("account", "add", "new")
    assert offered(shell, tmp_path, *add, "--tool", "") == ["agy", "claude", "codex"]
    assert offered(shell, tmp_path, *add, "--tool", "codex", "--label", "") == [
        "personal",
        "work",
    ]


@BOTH
def test_a_shell_is_offered_after_the_account(shell, tmp_path):
    assert offered(shell, tmp_path, "account", "shell", "claude-work", "") == [
        "bash",
        "default",
        "zsh",
    ]


@BOTH
def test_a_label_is_offered_after_the_account_or_in_its_place(shell, tmp_path):
    assert offered(shell, tmp_path, "account", "label", "") == sorted(
        [*NAMES, "personal", "work"]
    )
    assert offered(shell, tmp_path, "account", "label", "claude-work", "") == [
        "personal",
        "work",
    ]
    assert offered(
        shell, tmp_path, "account", "label", "--identity", "codex:ab", ""
    ) == sorted([*NAMES, "personal", "work"])


def test_bash_counts_an_identity_it_cut_at_the_colon_as_one_word(tmp_path):
    label = ("account", "label", "--identity", "codex", ":", "ab")
    assert offered("bash", tmp_path, *label, "") == sorted([*NAMES, "personal", "work"])
    assert offered("bash", tmp_path, *label[:-1], "") == []


@BOTH
def test_options_are_offered_after_a_dash(shell, tmp_path):
    assert offered(shell, tmp_path, "handoff", "-") == sorted(
        ["--basic", "--from", "--help", "--session", "-h"]
    )
    assert offered(shell, tmp_path, "migrate", "claude", "-") == sorted(
        ["--archive", "--help", "--undo", "-h"]
    )
    assert "--json" in offered(shell, tmp_path, "usage", "-")


def test_zsh_offers_folders_for_a_home_and_the_usual_after_two_dashes(tmp_path):
    add = ("account", "add", "new", "--home", "")
    assert offered("zsh", tmp_path, *add) == ["FOLDERS"]
    assert offered("zsh", tmp_path, "run", "claude-work", "--", "") == ["DEFAULT"]
    assert offered("zsh", tmp_path, "run", "--", "--mo") == ["DEFAULT"]


def test_bash_offers_folders_for_a_home_and_nothing_of_its_own_after_two_dashes(
    tmp_path,
):
    (tmp_path / "one").mkdir()
    (tmp_path / "file").write_text("")
    assert offered("bash", tmp_path, "account", "add", "new", "--home", "") == ["one"]
    assert offered("bash", tmp_path, "run", "claude-work", "--", "") == []
    assert offered("bash", tmp_path, "run", "--", "-") == []


def test_every_account_argument_is_marked(tmp_path):
    """A new command with an ACCOUNT must offer the names too."""

    def walk(parser):
        for action in parser._actions:
            if hasattr(action, "choices") and isinstance(action.choices, dict):
                for child in action.choices.values():
                    yield from walk(child)
            elif action.metavar in ("ACCOUNT", "SOURCE"):
                yield action

    found = list(walk(cli._parser()))
    assert len(found) >= 6
    assert all(getattr(a, "completes", None) == completion.ACCOUNT for a in found)


@BOTH
def test_text_from_the_commands_cannot_run_in_the_script(shell):
    script = completion.script(shell, cli._parser())
    assert "$(" not in script.replace("$(cerberus completion accounts", "").replace(
        "$(compgen", ""
    ).replace("$((", "")
    assert "`" not in script


def test_a_script_is_printed(capsys, home):
    assert main(["completion", "bash"]) == 0
    assert "complete -F _cerberus cerberus" in capsys.readouterr().out
    assert main(["completion", "zsh"]) == 0
    assert capsys.readouterr().out.startswith("#compdef cerberus\n")


def test_account_names_are_printed_one_a_line(capsys, store, home):
    for name, label in (
        ("claude-work", Label.WORK),
        ("claude-personal", Label.PERSONAL),
    ):
        folder = home / name
        folder.mkdir()
        store.add_account(
            Account(name, Tool.CLAUDE, label, folder, identity=name), lambda: None
        )
    assert main(["completion", "accounts"]) == 0
    printed = capsys.readouterr()
    assert sorted(printed.out.split("\n")[:-1]) == NAMES
    assert printed.err == ""


def test_nothing_is_printed_and_nothing_fails_without_accounts(capsys, home):
    assert main(["completion", "accounts"]) == 0
    assert capsys.readouterr() == ("", "")


def test_unreadable_accounts_print_nothing(capsys, store, home):
    store._accounts_file.parent.mkdir(parents=True, exist_ok=True)
    store._accounts_file.write_text("{ not json")
    assert main(["completion", "accounts"]) == 0
    assert capsys.readouterr() == ("", "")


def test_bash_offers_the_value_after_an_equals_sign(tmp_path):
    add = ("account", "add", "new")
    assert offered("bash", tmp_path, *add, "--tool", "=") == ["agy", "claude", "codex"]
    assert offered("bash", tmp_path, *add, "--tool", "=", "co") == ["codex"]
    assert offered("bash", tmp_path, "handoff", "--from", "=", "claude-work", "") == (
        NAMES
    )
    assert offered("bash", tmp_path, "run", "a", ":", "b", "") == []


def test_zsh_offers_the_value_after_an_equals_sign(tmp_path):
    add = ("account", "add", "new")
    assert offered("zsh", tmp_path, *add, "--tool=co") == [
        "CUT *=",
        "agy",
        "claude",
        "codex",
    ]
    assert offered("zsh", tmp_path, "handoff", "--from=claude-work", "") == NAMES
    assert offered("zsh", tmp_path, "handoff", "--basic=x") == []


def test_bash_keeps_a_folder_with_a_space_whole(tmp_path):
    (tmp_path / "My Folder").mkdir()
    (tmp_path / "star *").mkdir()
    add = ("account", "add", "new", "--home", "")
    assert offered("bash", tmp_path, *add) == ["My Folder", "star *"]


@pytest.mark.parametrize(
    "words",
    [("run", "claude-work", ""), ("usage", ""), ("account", "list", ""), ("",)],
)
def test_bash_works_where_unset_variables_are_errors(tmp_path, words):
    wanted = offered("bash", tmp_path, *words)
    assert offered("bash", tmp_path, *words, before="set -u\n") == wanted


def hostile_parser(marker):
    run = f"$(touch {marker})`touch {marker}`"
    parser = argparse.ArgumentParser(prog="cerberus")
    commands = parser.add_subparsers()
    one = commands.add_parser("one", help=f'it\'s {run} "x" 50%s \\ : a\nb')
    one.add_argument("--flag", help=f"'; touch {marker}; ' {run}", nargs="?")
    return parser


@BOTH
def test_help_text_never_runs(shell, tmp_path):
    marker = tmp_path / "ran"
    parser = hostile_parser(marker)
    assert offered(shell, tmp_path, "", parser=parser) == ["one"]
    assert offered(shell, tmp_path, "one", "-", parser=parser) == sorted(
        ["--flag", "--help", "-h"]
    )
    assert not marker.exists()


@pytest.mark.parametrize("bad", ["$(touch x)", "a b", "a'b", "a,b", "a+b", "", "a:b"])
def test_a_name_or_choice_that_a_shell_could_read_as_more_is_refused(bad):
    for build in (
        lambda p: p.add_argument("--kind", choices=["fine", bad]),
        lambda p: (
            p.add_subparsers().add_parser(bad or "x", help="")
            if bad
            else p.add_argument("place", choices=[bad])
        ),
    ):
        parser = argparse.ArgumentParser(prog="cerberus")
        build(parser)
        for shell in completion.SHELLS:
            with pytest.raises(ValueError):
                completion.script(shell, parser)


def test_a_name_that_is_not_one_is_never_printed(capsys, store, home, monkeypatch):
    monkeypatch.setattr(
        type(store), "accounts", lambda self: {"fine": None, "$(touch x)": None}
    )
    assert main(["completion", "accounts"]) == 0
    assert capsys.readouterr().out == "fine\n"
