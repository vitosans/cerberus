"""The shell an account's agent uses: stored, set by a command, given to Claude."""

import json
import subprocess
import sys
from dataclasses import replace

import pytest
from fakes import fake_tool

from cerberus import launch
from cerberus.adapters import ADAPTERS, adapter_for, build_env, session_env
from cerberus.adapters.base import ShellMissing
from cerberus.adapters.claude import ClaudeAdapter
from cerberus.cli import main
from cerberus.models import Account, Label, Tool
from cerberus.store import Store, StoreError

LOGIN = "aaaaaaaa-work-0000"
CLEAR = "cerberus account shell claude-work default"


@pytest.fixture
def shells(home, monkeypatch):
    """A folder that is alone on PATH. Returns a function that puts a shell there."""
    folder = home / "shells"
    folder.mkdir()
    monkeypatch.setenv("PATH", str(folder))

    def put(name, mode=0o755):
        path = folder / name
        path.write_text("#!/bin/sh\n")
        path.chmod(mode)
        return path

    return put


@pytest.fixture
def work(home, store, monkeypatch):
    """A signed-in Claude account that is the default, and a stand-in claude."""
    folder = home / ".claude-work"
    folder.mkdir()
    state = {"oauthAccount": {"accountUuid": LOGIN}}
    (folder / ".claude.json").write_text(json.dumps(state))
    account = Account("claude-work", Tool.CLAUDE, Label.WORK, folder, identity=LOGIN)
    store.save_account(account)
    store.set_identity_label(Tool.CLAUDE, LOGIN, Label.WORK)
    store.set_default(account.name)
    fake_tool(home, "claude")
    for name in ADAPTERS[Tool.CLAUDE].scrub:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SHELL", raising=False)
    project = home / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return account


@pytest.fixture
def started(monkeypatch):
    """The environment of each start that would have replaced this process."""
    environments = []
    monkeypatch.setitem(
        launch.start.__kwdefaults__,
        "exec_",
        lambda file, argv, env: environments.append(env),
    )
    return environments


def stored(home):
    file = home / ".config" / "cerberus" / "accounts.json"
    return json.loads(file.read_text())["accounts"]


def write_accounts(home, **entries):
    file = home / ".config" / "cerberus" / "accounts.json"
    file.parent.mkdir(parents=True, exist_ok=True)
    data = {"version": 1, "accounts": entries, "default": None}
    file.write_text(json.dumps(data))


def entry(home, **extra):
    return {
        "tool": "claude",
        "label": "work",
        "home": str(home / ".claude-work"),
        "extra_args": [],
        "identity": None,
        **extra,
    }


# In accounts.json


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_a_shell_is_stored_with_the_account(store, home, account, shell):
    store.save_account(replace(account, shell=shell))

    assert stored(home)["claude-work"]["shell"] == shell
    assert Store(home).accounts()["claude-work"].shell == shell


def test_no_key_is_written_while_no_shell_is_set(store, home, account):
    store.save_account(account)

    assert "shell" not in stored(home)["claude-work"]


def test_a_file_from_an_older_version_loads_unchanged(store, home):
    write_accounts(home, **{"claude-work": entry(home)})
    file = home / ".config" / "cerberus" / "accounts.json"
    before = file.read_bytes()

    assert store.accounts()["claude-work"].shell is None
    assert file.read_bytes() == before


@pytest.mark.parametrize("shell", ["fish", "/bin/bash", "", "BASH", 3, ["bash"], True])
def test_any_other_shell_in_the_file_is_refused(store, home, shell):
    write_accounts(home, **{"claude-work": entry(home, shell=shell)})

    with pytest.raises(StoreError, match="'claude-work' is not valid"):
        store.accounts()


def test_an_account_with_another_shell_is_not_saved(store, home, account):
    with pytest.raises(StoreError, match="shell"):
        store.save_account(replace(account, shell="fish"))
    assert store.accounts() == {}


# What each tool can take


def test_only_claude_can_take_a_shell():
    assert adapter_for(Tool.CLAUDE).shell_refusal is None
    assert "login shell" in adapter_for(Tool.CODEX).shell_refusal
    assert "no setting" in adapter_for(Tool.AGY).shell_refusal


@pytest.mark.parametrize("tool", [Tool.CODEX, Tool.AGY])
def test_the_other_tools_get_no_variable(home, tool, shells):
    shells("bash")
    account = Account("other", tool, Label.WORK, home / "other", shell="bash")

    env, _ = session_env(adapter_for(tool), account, {})

    assert "CLAUDE_CODE_SHELL" not in env and "SHELL" not in env


# Claude's environment


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_claude_gets_the_absolute_path_of_the_shell(account, shells, shell):
    paths = {name: shells(name) for name in ("bash", "zsh")}

    env = ClaudeAdapter().env(replace(account, shell=shell))

    assert env["CLAUDE_CODE_SHELL"] == str(paths[shell])
    assert env["CLAUDE_CONFIG_DIR"] == str(account.home)


def test_the_shell_is_looked_for_at_each_start(account, shells):
    adapter, bash = ClaudeAdapter(), replace(account, shell="bash")
    path = shells("bash")
    assert adapter.env(bash)["CLAUDE_CODE_SHELL"] == str(path)

    path.unlink()

    with pytest.raises(ShellMissing):
        adapter.env(bash)


def test_a_shell_that_is_not_found_is_named_with_the_way_out(account, shells):
    shells("zsh")

    with pytest.raises(ShellMissing) as refused:
        ClaudeAdapter().env(replace(account, shell="bash"))

    assert "bash" in str(refused.value) and CLEAR in str(refused.value)


def test_a_name_that_is_not_a_known_shell_is_never_looked_for(account, shells):
    shells("fish")

    with pytest.raises(ShellMissing, match="not known"):
        ClaudeAdapter().env(replace(account, shell="fish"))


def test_a_file_that_cannot_be_run_is_not_a_shell(account, shells):
    shells("bash", mode=0o644)

    with pytest.raises(ShellMissing):
        ClaudeAdapter().env(replace(account, shell="bash"))


def test_a_folder_is_not_a_shell(account, shells, home):
    (home / "shells" / "bash").mkdir()

    with pytest.raises(ShellMissing):
        ClaudeAdapter().env(replace(account, shell="bash"))


def test_a_link_to_a_shell_keeps_the_name_that_was_chosen(account, shells, home):
    (home / "shells" / "bash").symlink_to(shells("real-shell"))

    env = ClaudeAdapter().env(replace(account, shell="bash"))

    assert env["CLAUDE_CODE_SHELL"] == str(home / "shells" / "bash")


def test_a_shell_in_a_relative_folder_is_passed_over(
    account, shells, home, monkeypatch
):
    shells("bash")
    monkeypatch.chdir(home / "shells")
    for path in (".", "", "shells"):
        monkeypatch.setenv("PATH", path)
        with pytest.raises(ShellMissing):
            ClaudeAdapter().env(replace(account, shell="bash"))

    other = home / "other"
    other.mkdir()
    (other / "bash").symlink_to(home / "shells" / "bash")
    monkeypatch.setenv("PATH", f".:{other}")
    env = ClaudeAdapter().env(replace(account, shell="bash"))
    assert env["CLAUDE_CODE_SHELL"] == str(other / "bash")


def test_without_a_shell_nothing_is_added(account, shells):
    shells("bash")

    assert "CLAUDE_CODE_SHELL" not in ClaudeAdapter().env(account)


def test_an_inherited_shell_is_left_as_the_user_set_it(account):
    environ = {"CLAUDE_CODE_SHELL": "/the/user/chose/zsh"}

    env, removed = session_env(ClaudeAdapter(), account, environ)

    assert env["CLAUDE_CODE_SHELL"] == "/the/user/chose/zsh"
    assert "CLAUDE_CODE_SHELL" not in removed


def test_the_account_wins_over_an_inherited_shell(account, shells):
    path = shells("bash")
    environ = {"CLAUDE_CODE_SHELL": "/the/user/chose/zsh"}

    env, _ = session_env(ClaudeAdapter(), replace(account, shell="bash"), environ)

    assert env["CLAUDE_CODE_SHELL"] == str(path)


def test_a_question_to_the_tool_needs_no_shell(account, shells):
    """Usage, the version and the login are read even if the shell is gone."""
    missing = replace(account, shell="bash")
    environ = {"CLAUDE_CODE_SHELL": "/the/user/chose/zsh", "A": "1"}

    env, _ = build_env(ClaudeAdapter(), missing, environ)

    assert env == {**environ, "CLAUDE_CONFIG_DIR": str(account.home)}


# A start


def test_a_start_gives_claude_the_shell(
    store, work, shells, started, home, monkeypatch
):
    path = shells("bash")
    store.save_account(replace(work, shell="bash"))
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{home / 'shells'}")

    assert main(["run"]) == 0

    assert [env.get("CLAUDE_CODE_SHELL") for env in started] == [str(path)]


def test_a_start_without_a_shell_adds_nothing(work, shells, started, home, monkeypatch):
    shells("bash")
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{home / 'shells'}")

    assert main(["run"]) == 0

    assert len(started) == 1 and "CLAUDE_CODE_SHELL" not in started[0]


def test_a_start_is_refused_if_the_shell_is_gone(
    store, work, started, home, monkeypatch, capsys
):
    store.save_account(replace(work, shell="zsh"))
    monkeypatch.setenv("PATH", str(home / "bin"))

    assert main(["run"]) == 1

    error = capsys.readouterr().err
    assert error.count("\n") == 1 and "Traceback" not in error
    assert "zsh" in error and CLEAR in error
    assert started == []
    assert not (home / "claude.json").exists()  # the stand-in never ran


def test_the_stand_in_claude_records_the_shell(store, work, system, home):
    """End to end, with nothing in the process replaced by a stand-in."""
    store.save_account(replace(work, shell="bash"))
    code = "import sys; from cerberus.cli import main; sys.exit(main())"
    env = {"HOME": str(home), "PATH": f"{home / 'bin'}:{system}"}

    result = subprocess.run(
        [sys.executable, "-c", code, "run", "--", "hi"],
        capture_output=True,
        timeout=30,
        check=False,
        env={**env, "PYTHONPATH": ":".join(sys.path)},
    )

    assert result.returncode == 0, result.stderr
    record = json.loads((home / "claude.json").read_text())
    assert record["args"] == ["hi"]
    assert record["env"]["CLAUDE_CODE_SHELL"] == str(system / "bash")


# cerberus account shell


def test_the_command_says_that_the_tool_decides(work, capsys):
    assert main(["account", "shell", "claude-work"]) == 0

    assert capsys.readouterr().out == "claude-work has no shell set: claude decides.\n"


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_the_command_sets_and_shows_a_shell(store, work, capsys, shell):
    assert main(["account", "shell", "claude-work", shell]) == 0
    assert shell in capsys.readouterr().out
    assert store.accounts()["claude-work"] == replace(work, shell=shell)

    assert main(["account", "shell", "claude-work"]) == 0
    assert capsys.readouterr().out == f"claude-work uses {shell}.\n"


def test_default_clears_the_shell(store, work, home, capsys):
    store.save_account(replace(work, shell="zsh"))

    assert main(["account", "shell", "claude-work", "default"]) == 0

    assert "claude decides" in capsys.readouterr().out
    assert store.accounts()["claude-work"] == work
    assert "shell" not in stored(home)["claude-work"]


@pytest.mark.parametrize(
    ("tool", "reason"),
    [(Tool.CODEX, "login shell"), (Tool.AGY, "no setting")],
)
def test_a_shell_is_refused_for_a_tool_that_cannot_take_one(
    store, home, capsys, tool, reason
):
    account = Account("other", tool, Label.WORK, home / "other")
    store.save_account(account)

    assert main(["account", "shell", "other", "bash"]) == 1

    error = capsys.readouterr().err
    assert reason in error and "Nothing was changed" in error
    assert store.accounts()["other"] == account
    assert main(["account", "shell", "other", "default"]) == 0
    assert main(["account", "shell", "other"]) == 0
    assert f"{tool} decides" in capsys.readouterr().out


def test_the_command_needs_an_account_that_exists(home, capsys):
    assert main(["account", "shell", "nobody", "bash"]) == 1
    assert "no account named nobody" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["fish", "sh", "/bin/bash", "bash -c x", "BASH"])
def test_only_the_names_are_accepted(store, work, capsys, value):
    assert main(["account", "shell", "claude-work", value]) == 2
    assert store.accounts()["claude-work"] == work


def test_an_account_that_changed_meanwhile_is_not_overwritten(
    store, work, monkeypatch, capsys
):
    monkeypatch.setattr(Store, "replace_account", lambda self, old, new: False)

    assert main(["account", "shell", "claude-work", "bash"]) == 1

    assert "changed meanwhile" in capsys.readouterr().err
    assert store.accounts()["claude-work"] == work
