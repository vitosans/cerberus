"""No test can reach a tool that is installed on this machine."""

import shutil
from pathlib import Path

import pytest

TOOLS = ("claude", "codex", "agy")


@pytest.mark.parametrize("name", TOOLS)
def test_an_installed_tool_is_not_on_the_path(name):
    assert shutil.which(name) is None


@pytest.mark.parametrize("name", ["git", "sh", "sleep"])
def test_what_the_stand_ins_need_is_on_the_path(name):
    assert shutil.which(name)


def test_no_test_puts_a_folder_of_the_system_on_its_path():
    folders = ("/usr/bin", "/bin")
    found = [
        f"{path.name}:{number}"
        for path in Path(__file__).parent.glob("*.py")
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if any(f":{folder}" in line for folder in folders) and "PATH" in line
        if path.name not in ("test_isolation.py", "test_brief.py")  # as text there
    ]
    assert found == []
