import json
import os

import pytest
from migration import PROJECT, contents, everything, key, no_claude, world

from cerberus import migrate_archive, migrate_staging
from cerberus.migrate import MigrationError
from cerberus.migrate_remove import is_copy, remove_or_keep

__all__ = ["no_claude", "world"]  # fixtures


@pytest.fixture
def pair(tmp_path):
    """A folder of copies and the originals."""
    for name in ("copies", "originals"):
        (tmp_path / name / "sub").mkdir(parents=True)
        (tmp_path / name / "sub/a").write_text("a")
        (tmp_path / name / "b").write_text("b")
        (tmp_path / name / "link").symlink_to("b")
    return tmp_path / "copies", tmp_path / "originals"


def clear(copies, originals, **options):
    return remove_or_keep(
        copies, lambda name: is_copy(copies / name, originals / name), **options
    )


def test_copies_with_all_their_originals_are_removed(pair):
    copies, originals = pair
    assert clear(copies, originals) is None
    assert not copies.exists()
    assert (originals / "sub/a").read_text() == "a"


@pytest.mark.parametrize("change", ["missing", "size", "content", "link", "folder"])
def test_one_file_without_its_original_keeps_the_whole_folder(pair, change):
    copies, originals = pair
    name = "link" if change == "link" else "b"
    (originals / name).unlink()
    if change == "link":
        (originals / name).symlink_to("elsewhere")
    elif change == "folder":
        (originals / name).mkdir()
    elif change != "missing":
        (originals / name).write_text("x" if change == "content" else "longer")
    kept = clear(copies, originals)
    assert kept.only_there == (name,)
    assert kept.folder.name.startswith("copies.cerberus-kept-")
    assert (kept.folder / "sub/a").read_text() == "a"
    assert (kept.folder / "b").read_text() == "b"
    assert not copies.exists()


def test_an_original_that_goes_during_the_removal_is_noticed(pair):
    copies, originals = pair

    def tick(stage):
        if stage == "Removing" and (originals / "b").exists():
            (originals / "b").unlink()

    kept = clear(copies, originals, tick=tick)
    assert kept.only_there == ("b",)
    assert (kept.folder / "b").read_text() == "b"


def test_a_file_is_not_its_own_original(pair):
    copies, originals = pair
    (originals / "sub/a").unlink()
    (originals / "sub").rmdir()
    (originals / "sub").symlink_to(copies / "sub")
    kept = clear(copies, originals)
    assert kept.only_there == ("sub/a",)
    assert (kept.folder / "sub/a").read_text() == "a"


def test_a_folder_that_cannot_be_read_is_kept(pair, monkeypatch):
    copies, originals = pair
    real = os.listdir

    def listdir(path):
        if str(path).endswith("copies/sub"):
            raise PermissionError(13, "Permission denied")
        return real(path)

    monkeypatch.setattr(os, "listdir", listdir)
    kept = clear(copies, originals)
    assert kept.unread
    assert (kept.folder / "b").exists()


def test_kept_folders_never_replace_each_other(pair):
    copies, originals = pair
    first = clear(copies, originals.with_name("none")).folder
    copies.mkdir()
    (copies / "c").write_text("c")
    second = clear(copies, originals).folder
    assert first != second
    assert (first / "b").exists() and (second / "c").exists()


# What Cerberus knows of the folders it made


def test_a_folder_is_recorded_before_it_is_made(world, monkeypatch):
    folder = world.work.home / "projects.cerberus-staging"

    real = migrate_staging._save_record

    def fail(record, state_dir):
        if record[str(folder)]:
            raise OSError("stopped")
        real(record, state_dir)

    with monkeypatch.context() as patch:
        patch.setattr(migrate_staging, "_save_record", fail)
        with pytest.raises(OSError, match="stopped"):
            migrate_staging.make_staging(world.state, folder)
    assert folder.exists()
    assert migrate_staging.foreign(world.state, world.work.home) == []
    # Nothing was copied before the second record, so this is not Cerberus's.
    world.put(folder / "x", "mine")
    assert migrate_staging.foreign(world.state, world.work.home) == [folder]


@pytest.mark.parametrize("text", ["{", "[]", '{"version": 2}', "null"])
def test_a_damaged_record_stops_and_changes_nothing(world, text):
    record = world.put(world.manifest.with_name("claude-staging.json"), text)
    plan = world.plan()
    before = contents(world.home)
    with pytest.raises(MigrationError, match="claude-staging.json"):
        world.apply(plan=plan)
    assert contents(world.home) == before
    assert record.read_text() == text


def test_the_record_is_empty_after_a_separation(world):
    world.apply()
    record = json.loads(world.manifest.with_name("claude-staging.json").read_text())
    assert record["folders"] == {}


# The archive


def test_an_original_stays_if_its_archived_copy_is_not_like_it(world):
    world.apply()
    source = world.original("w1")
    target = world.put(world.archived / PROJECT / "w1.jsonl", "damaged")
    part = migrate_archive._Part(source, target, world.copy("w1"), {})
    said = []
    with pytest.raises(MigrationError, match="stays where it is"):
        migrate_archive._move(part, said.append)
    assert source.exists()
    assert said == []


def test_an_unfinished_copy_in_the_archive_is_kept(world, monkeypatch):
    world.apply()
    real = os.rename

    def rename(source, target, **options):
        if str(world.projects) in str(source) and str(world.archived) in str(target):
            raise OSError(18, "Invalid cross-device link")
        real(source, target, **options)

    monkeypatch.setattr(os, "rename", rename)
    world.put(world.archived / PROJECT / "w1.jsonl.cerberus-part", "half")
    before = everything(world)
    said = []
    assert migrate_archive.archive(world.state, [key("w1")], report=said.append) == []
    assert everything(world) >= before
    assert any("w1.jsonl.cerberus-kept-" in text for text in said)
