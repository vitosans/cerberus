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
