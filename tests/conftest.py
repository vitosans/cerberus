import os
import shutil

import pytest

from cerberus.models import Account, Label, Tool
from cerberus.store import Store

# All that the stand-ins, and the lines that a person would paste, need.
_PROGRAMS = (
    *("bash", "cat", "cp", "false", "git", "ln", "mkdir", "mv", "ps", "rm", "sed"),
    *("sh", "sleep", "touch", "true", "wc", "zsh"),
)


@pytest.fixture(scope="session")
def system(tmp_path_factory):
    """A folder of links to only these, as the system's own can hold real tools."""
    folder = tmp_path_factory.mktemp("system")
    for name in _PROGRAMS:
        # The system's own first: another can be a wrapper that looks on PATH.
        if found := shutil.which(name, path=os.defpath) or shutil.which(name):
            (folder / name).symlink_to(found)
    return folder


@pytest.fixture(autouse=True)
def no_real_tools(system, monkeypatch):
    monkeypatch.setenv("PATH", str(system))


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def store(home):
    return Store(home)


@pytest.fixture
def account(home):
    return Account(
        "claude-work", Tool.CLAUDE, Label.WORK, home / ".claude-work", identity="id-1"
    )


@pytest.fixture
def locked():
    """Take all permissions from a path until the test ends."""
    paths = []

    def lock(path):
        paths.append((path, path.stat().st_mode))
        path.chmod(0)

    yield lock
    for path, mode in reversed(paths):
        path.chmod(mode)
