import pytest

from cerberus.models import Account, Label, Tool
from cerberus.store import Store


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
