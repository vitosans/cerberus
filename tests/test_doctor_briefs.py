"""Doctor's checks of the briefs. None may show a brief's text or title."""

import json
import os
import stat
import time

import pytest
from fakes import not_root
from test_doctor import (
    agy,
    codex,
    fix,
    healthy,
    home,
    no_claude,
    results,
    snapshot,
    tools,
    world,
)

from cerberus.brief import Brief
from cerberus.brief_store import edit_copy, keep
from cerberus.cli import main
from cerberus.models import Label, Session, Tool

__all__ = [
    "agy",
    "codex",
    "fix",
    "healthy",
    "home",
    "no_claude",
    "tools",
    "world",
]  # fixtures

DAY = 86_400
TEXT = "# Handoff brief\n\nPrivate diary\n"


def kept(world, days=0):
    session = Session("s-1", Tool.CLAUDE, "/invented", None, "Private diary", 1, 1)
    brief = Brief(
        text=TEXT, kind="basic", hidden=0, shortened=False, turns_left_out=False
    )
    stored, _ = keep(world.store, brief, Label.WORK, session)
    age(stored.path, days)
    return stored


def age(path, days):
    when = time.time() - days * DAY
    os.utime(path, (when, when))


def found(world):
    return [c for c in results(world) if (c.group, c.name) == ("Cerberus", "briefs")]


def details(world, status):
    return [c.detail for c in found(world) if c.status == status]


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_without_briefs_there_is_nothing_to_say(healthy):
    (check,) = found(healthy)
    assert (check.status, check.detail) == ("ok", "none kept")


def test_kept_briefs_are_counted_with_their_size(healthy):
    kept(healthy), kept(healthy)
    size = len(TEXT.encode())
    assert f"2 briefs kept, {2 * size} bytes" in details(healthy, "ok")
    assert {c.status for c in found(healthy)} == {"ok"}


def test_other_files_do_not_count(healthy):
    folder = kept(healthy).path.parent
    healthy.put(folder / "notes.md", "x" * 500).chmod(0o600)
    assert any("1 brief kept" in each for each in details(healthy, "ok"))


def test_old_briefs_are_waiting_to_be_cleared(healthy):
    old, young = kept(healthy), kept(healthy)
    kept(healthy)
    age(old.path, 31), age(young.path, 29)
    (note,) = details(healthy, "note")
    assert "3 briefs kept" in note and "1 of them is older than 30 days" in note
    assert "next handoff" in note and "cerberus doctor --fix" in note
    assert old.path.exists()


def test_old_briefs_can_be_cleared_now(healthy, fix):
    old, young = kept(healthy), kept(healthy)
    left = edit_copy(healthy.store, old).parent
    age(old.path, 31), age(left, 31)
    before = snapshot(healthy.home)

    code, text = fix("n")
    assert code == 0 and "Nothing was changed" in text
    assert snapshot(healthy.home) == before
    assert "1 brief older than 30 days: deleted. Its label stays recorded" in text
    assert "1 folder left behind by an edit" in text and "unknown" not in text
    assert "Private diary" not in text

    code, text = fix("y")
    assert code == 0 and "Repaired: briefs." in text
    assert not old.path.exists() and not left.exists() and young.path.exists()
    assert healthy.store.issued_label(old.path.stem) is Label.WORK
    assert not details(healthy, "note")
    _, text = fix()
    assert "nothing here that --fix can repair" in text


def test_an_old_brief_that_cannot_be_deleted_is_reported(healthy, fix, monkeypatch):
    old = kept(healthy, days=31)
    age(old.path, 31)

    def failing(*_):
        raise PermissionError

    monkeypatch.setattr("cerberus.brief_store.os.unlink", failing)
    code, text = fix("y")
    assert code == 1 and "Could not repair briefs" in text
    assert old.path.exists()


def test_briefs_that_others_can_read(healthy, fix):
    stored = kept(healthy)
    folder, inside = stored.path.parent, edit_copy(healthy.store, stored)
    folder.chmod(0o755), stored.path.chmod(0o644), inside.chmod(0o640)
    (warning,) = [c for c in found(healthy) if c.status == "warn"]
    assert "cerberus doctor --fix" in warning.detail and not warning.of_claude
    others = [c for c in results(healthy) if c.name == "private files"]
    assert [c.status for c in others] == ["ok"]  # it is said only once

    _, text = fix("n")
    assert mode(folder) == 0o755 and "Nothing was changed" in text
    assert "mode 755 becomes 700" in text and "mode 644 becomes 600" in text
    fix("y")
    assert [mode(p) for p in (folder, stored.path, inside)] == [0o700, 0o600, 0o600]
    assert not [c for c in found(healthy) if c.status == "warn"]


def test_a_linked_folder_is_not_followed(healthy):
    elsewhere = healthy.home / "linked-briefs"
    elsewhere.mkdir(mode=0o755)
    healthy.put(elsewhere / f"{'a' * 16}.md", "x").chmod(0o644)
    (healthy.state / "briefs").symlink_to(elsewhere)
    (warning,) = details(healthy, "warn")
    assert "is a link" in warning
    assert all(c.fix is None for c in found(healthy))


def test_a_linked_state_folder_is_not_called_private(healthy):
    kept(healthy).path.parent.chmod(0o755)
    elsewhere = healthy.home / "linked-state"
    healthy.state.rename(elsewhere)
    healthy.state.symlink_to(elsewhere)
    (warning,) = details(healthy, "warn")
    assert "is a link, so it was not checked" in warning
    assert not any("only you" in each for each in details(healthy, "ok"))
    assert all(c.fix is None for c in found(healthy))


@not_root
def test_a_folder_that_cannot_be_read(healthy, locked):
    locked(kept(healthy).path.parent)
    assert any("cannot look" in each for each in details(healthy, "warn"))
    assert "could not check" not in str(found(healthy))


@pytest.mark.parametrize(
    "data",
    [
        "{",
        json.dumps({"version": 1, "briefs": {"../escape": {}}}),
        json.dumps({"version": 1, "briefs": {"A" * 16: {"label": "work"}}}),
    ],
)
def test_a_record_that_is_damaged_or_has_a_wrong_id(healthy, data):
    kept(healthy)
    healthy.put(healthy.state / "briefs.json", data).chmod(0o600)
    (failure,) = details(healthy, "fail")
    assert "briefs.json" in failure and "escape" not in failure


def test_an_edit_left_behind_is_named_after_a_day(healthy):
    stored = kept(healthy)
    young = edit_copy(healthy.store, stored).parent
    old = edit_copy(healthy.store, stored).parent
    age(old, 2)
    (note,) = details(healthy, "note")
    assert f"/{old.name}" in note and young.name not in note
    assert "~/" in note


def test_the_text_and_title_are_never_shown_and_nothing_changes(healthy, capsys):
    stored = kept(healthy, days=40)
    age(edit_copy(healthy.store, stored).parent, 3)
    stored.path.chmod(0o644)
    before = snapshot(healthy.home)
    main(["doctor"])
    output = capsys.readouterr()
    assert "Private diary" not in output.out + output.err
    assert snapshot(healthy.home) == before
