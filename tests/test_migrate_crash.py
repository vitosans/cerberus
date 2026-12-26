"""The program dies at every single change to the file system, and is run again."""

import errno
import os
import shutil

import pytest
from migration import PROJECT, contents, no_claude, world

from cerberus import migrate, migrate_files
from cerberus.migrate import MigrationError, archive, load, undo

__all__ = ["no_claude", "world"]  # fixtures

CHANGES = (
    "chmod",
    "fsync",
    "link",
    "mkdir",
    "rename",
    "replace",
    "rmdir",
    "symlink",
    "unlink",
    "utime",
)
MOST = 1000


class Died(BaseException):
    """Not an Exception, so that nothing can clean up after it."""


class Mortal:
    """Makes os raise from the nth change on, as if the program were gone."""

    def __init__(self, monkeypatch):
        self.left = None
        self.died = False
        for name in CHANGES:
            monkeypatch.setattr(os, name, self._wrap(getattr(os, name)))
        # These sets decide how shutil works, and hold the real functions.
        for name in ("supports_dir_fd", "supports_follow_symlinks", "supports_fd"):
            real = getattr(os, name)
            wrapped = {getattr(os, change) for change in CHANGES} | real
            monkeypatch.setattr(os, name, wrapped)

    def _wrap(self, real):
        def change(*args, **kwargs):
            if self.left is not None:
                if self.left == 0:
                    self.died = True
                    raise Died
                self.left -= 1
            return real(*args, **kwargs)

        return change

    def run(self, action, after: int) -> bool:
        """Whether it died, which it does before its change number after + 1."""
        self.left, self.died = after, False
        try:
            action()
        except Died:
            pass
        finally:
            self.left = None
        return self.died


@pytest.fixture
def mortal(monkeypatch):
    return Mortal(monkeypatch)


@pytest.fixture
def again(world):
    """Put the home back as it was when this was first called."""
    copy = world.home.parent / f"{world.home.name}-before"

    def restore():
        if copy.exists():
            shutil.rmtree(world.home)
            shutil.copytree(copy, world.home, symlinks=True)
        else:
            shutil.copytree(world.home, copy, symlinks=True)

    yield restore
    shutil.rmtree(copy, ignore_errors=True)


def each_death(mortal, again, action):
    """Yield after every way of dying in action, each from the same start."""
    for after in range(MOST):
        again()
        if not mortal.run(action, after):
            assert after > 5
            return
        yield after
    raise AssertionError("it never finished")


def assert_shared(world, before):
    assert os.readlink(world.work_projects) == str(world.projects)
    assert os.readlink(world.work_plugins) == str(world.plugins)
    for name in ("projects", "plugins"):
        assert not os.path.lexists(world.work.home / f"{name}.cerberus-link")
        assert not os.path.lexists(world.work.home / f"{name}.cerberus-staging")
    assert contents(world.personal.home) == before


def assert_separate(world):
    assert load(world.state).state == "done"
    assert not world.work_projects.is_symlink()
    assert world.copy("w1").read_bytes() == world.original("w1").read_bytes()
    assert (world.work_projects / PROJECT / "w1/subagents/a.jsonl").exists()
    for account in (world.personal, world.work):
        installed = world.registry(account)["plugins"]
        assert installed["a@shop"][0]["installPath"] == world.path(account)
    for name in ("projects", "plugins"):
        assert not os.path.lexists(world.work.home / f"{name}.cerberus-staging")
        assert os.path.islink(world.work.home / f"{name}.cerberus-link")


def test_apply_can_die_anywhere_and_be_run_again(world, mortal, again):
    before = contents(world.home)
    for _ in each_death(mortal, again, world.apply):
        assert contents(world.home) >= before
        earlier = load(world.state)
        if earlier is None or not migrate.started(earlier):
            world.apply()
        elif earlier.state == "staged":
            migrate.finish(world.state)
        else:
            assert earlier.state == "done"
        assert_separate(world)
        assert contents(world.home) >= before


def test_apply_can_die_anywhere_and_be_undone(world, mortal, again):
    before = contents(world.home)
    personal = contents(world.personal.home)
    for _ in each_death(mortal, again, world.apply):
        if load(world.state) is None:
            with pytest.raises(MigrationError, match="[Nn]othing"):
                undo(world.state)
            assert contents(world.personal.home) == personal
            continue
        undo(world.state)
        assert_shared(world, personal)
        assert contents(world.home) >= before


def test_undo_can_die_anywhere_and_be_run_again(world, mortal, again):
    personal = contents(world.personal.home)
    world.apply()
    copies = contents(world.work_projects)
    for _ in each_death(mortal, again, lambda: undo(world.state)):
        assert contents(world.home) >= personal | copies
        current = load(world.state)
        if current is not None:
            moved = list(world.work.home.glob("*.cerberus-undone-*"))
            assert current.undo or not moved
            if current.undo:
                with pytest.raises(MigrationError, match="--undo"):
                    world.apply(plan=migrate.Plan((), (), (), 0))
            undo(world.state)
        assert_shared(world, personal)
        assert contents(world.home) >= personal | copies


def split_file_systems(monkeypatch, world):
    real = os.rename

    def rename(source, target, **options):
        inside = [str(p).startswith(str(world.archived)) for p in (source, target)]
        if inside[0] != inside[1]:
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(source))
        real(source, target, **options)

    monkeypatch.setattr(os, "rename", rename)


@pytest.mark.parametrize("split", [False, True])
def test_archive_can_die_anywhere_and_be_run_again(
    world, mortal, again, monkeypatch, split
):
    world.apply("m1")
    if split:
        split_file_systems(monkeypatch, world)
    before = contents(world.home) - {world.manifest.read_bytes()}
    chosen = ["w1", "m1"]
    for _ in each_death(mortal, again, lambda: archive(world.state, chosen)):
        assert contents(world.home) >= before
        companion = world.projects / PROJECT / "w1/subagents/a.jsonl"
        if not all(map(os.path.exists, (companion, *map(world.original, chosen)))):
            with pytest.raises(MigrationError, match="archive"):
                undo(world.state)
        assert archive(world.state, chosen) == []
        assert contents(world.home) >= before
        for name in chosen:
            assert not world.original(name).exists()
            assert (world.archived / PROJECT / f"{name}.jsonl").exists()
        assert (world.archived / PROJECT / "w1/subagents/a.jsonl").exists()
        assert not (world.projects / PROJECT / "w1").exists()
        assert not list(world.archived.rglob("*.cerberus-*"))
        assert world.original("p1").exists()


STOPS = {
    "copy": (migrate_files, "copy_tree", 0),
    "verify": (migrate, "check_copies", 0),
    "manifest": (migrate, "save", 0),
    "rename-projects": (migrate, "move", 0),
    "place-projects": (migrate, "move", 1),
    "rename-plugins": (migrate, "move", 2),
    "place-plugins": (migrate, "move", 3),
    "after-plugins": (migrate, "change_registries", 0),
    "done": (migrate, "save", 1),
}


@pytest.mark.parametrize("stop_at", STOPS)
def test_interrupted_apply_can_be_rerun(world, monkeypatch, stop_at):
    module, name, after = STOPS[stop_at]
    module = migrate if name == "copy_tree" else module
    real, count = getattr(module, name), [after]

    def failing(*args, **kwargs):
        if count[0] == 0:
            raise OSError(errno.EIO, "stopped")
        count[0] -= 1
        return real(*args, **kwargs)

    before = contents(world.home)
    plan = world.plan()
    with monkeypatch.context() as patch:
        patch.setattr(module, name, failing)
        with pytest.raises(OSError, match="stopped"):
            world.apply(plan=plan)
    assert contents(world.home) >= before
    assert world.apply(plan=plan).state == "done"
    assert_separate(world)
    assert contents(world.home) >= before


def interrupted_between_renames(world, monkeypatch, moves=1):
    real, count = migrate.move, [moves]

    def failing(*args):
        if count[0] == 0:
            raise OSError(errno.EIO, "stopped")
        count[0] -= 1
        return real(*args)

    with monkeypatch.context() as patch:
        patch.setattr(migrate, "move", failing)
        with pytest.raises(OSError, match="stopped"):
            world.apply()
    assert not os.path.lexists(world.work_projects) or moves != 1


@pytest.mark.parametrize("action", ["finish", "undo"])
def test_a_folder_claude_made_between_the_renames_is_kept(world, monkeypatch, action):
    interrupted_between_renames(world, monkeypatch)
    new = world.session("n1", "w", account=world.work)
    with pytest.raises(MigrationError, match="projects"):
        getattr(migrate, action)(world.state)
    assert new.exists()


def test_damaged_staging_is_not_put_in_place_later(world, monkeypatch):
    interrupted_between_renames(world, monkeypatch)
    staged = world.work.home / f"projects.cerberus-staging/{PROJECT}/w1.jsonl"
    staged.write_text("damaged")
    with pytest.raises(MigrationError, match="w1.jsonl"):
        migrate.finish(world.state)
    assert not os.path.lexists(world.work_projects)
    undo(world.state)
    assert world.work_projects.is_symlink()


def test_a_registry_changed_between_the_runs_is_kept(world, monkeypatch):
    interrupted_between_renames(world, monkeypatch, moves=4 - 1)
    path = world.plugins / "installed_plugins.json"
    path.write_text(path.read_text().replace("user", "project"))
    changed = path.read_bytes()
    migrate.finish(world.state)
    assert world.registry(world.personal)["plugins"]["a@shop"] == [
        {"installPath": world.path(world.personal), "scope": "project"}
    ]
    undo(world.state)
    assert path.read_bytes() == changed


def test_undoing_unplaced_copies_keeps_a_registry_changed_since(world, monkeypatch):
    interrupted_between_renames(world, monkeypatch, moves=0)
    path = world.put(world.plugins / "installed_plugins.json", '{"plugins": {}}')
    undo(world.state)
    assert path.read_text() == '{"plugins": {}}'
    assert world.work_plugins.resolve() == world.plugins
