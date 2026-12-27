"""The program dies at every single change to the file system, and is run again."""

import builtins
import errno
import os
import shutil

import pytest
from migration import PROJECT, contents, everything, key, no_claude, world, yes

from cerberus import migrate, migrate_undo
from cerberus.migrate import MigrationError, archive, load, undo
from cerberus.sessions import SessionIndex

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


class Written:
    """An open file whose first writes can be cut off halfway."""

    def __init__(self, file, mortal):
        self._file, self._mortal, self._writes = file, mortal, 0

    def write(self, data):
        self._writes += 1
        if self._writes <= 2:
            try:
                self._mortal.count()
            except Died:
                self._file.write(data[: len(data) // 2])
                raise
        return self._file.write(data)

    def __getattr__(self, name):
        return getattr(self._file, name)

    def __enter__(self):
        return self

    def __exit__(self, *error):
        self._file.close()


class Mortal:
    """Makes os raise from the nth change on, as if the program were gone."""

    def __init__(self, monkeypatch):
        self.left = None
        self.died = False
        for name in CHANGES:
            monkeypatch.setattr(os, name, self._wrap(getattr(os, name)))
        self._real_open, self._real_fdopen = builtins.open, os.fdopen
        monkeypatch.setattr(builtins, "open", self._open)
        monkeypatch.setattr(os, "fdopen", self._fdopen)
        # These sets decide how shutil works, and hold the real functions.
        for name in ("supports_dir_fd", "supports_follow_symlinks", "supports_fd"):
            real = getattr(os, name)
            wrapped = {getattr(os, change) for change in CHANGES} | real
            monkeypatch.setattr(os, name, wrapped)

    def _wrap(self, real):
        def change(*args, **kwargs):
            self.count()
            return real(*args, **kwargs)

        return change

    def count(self):
        if self.left is None:
            return
        if self.left == 0:
            self.died = True
            raise Died
        self.left -= 1

    def _open(self, file, mode="r", *args, **kwargs):
        if not set(mode) & set("wxa"):
            return self._real_open(file, mode, *args, **kwargs)
        self.count()
        return Written(self._real_open(file, mode, *args, **kwargs), self)

    def _fdopen(self, handle, *args, **kwargs):
        return Written(self._real_fdopen(handle, *args, **kwargs), self)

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
    assert contents(world.personal.home) >= before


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


def run_again(world):
    """What `cerberus migrate claude` does after an earlier run stopped."""
    earlier = load(world.state)
    if earlier is not None and migrate.interrupted(earlier):
        migrate.finish(world.state)
    elif earlier is None or earlier.state == "staged":
        world.apply()
    else:
        assert earlier.state == "done"


def test_apply_can_die_anywhere_and_be_run_again(world, mortal, again):
    before = contents(world.home)
    for _ in each_death(mortal, again, world.apply):
        assert contents(world.home) >= before
        stopped = everything(world)
        run_again(world)
        assert_separate(world)
        assert contents(world.home) >= before
        assert everything(world) >= stopped


def test_apply_can_die_anywhere_and_be_undone(world, mortal, again):
    before = contents(world.home)
    personal = contents(world.personal.home)
    for _ in each_death(mortal, again, world.apply):
        stopped = load(world.state)
        if stopped is None or (stopped.pending and not migrate.started(stopped)):
            with pytest.raises(MigrationError, match="[Nn]othing"):
                undo(world.state)
            assert contents(world.personal.home) >= personal
            continue
        found = everything(world)
        undo(world.state)
        assert_shared(world, personal)
        assert everything(world) >= found
        assert contents(world.home) >= before


@pytest.mark.parametrize("gone", [False, True])
def test_clearing_unused_copies_can_die_anywhere(
    world, mortal, again, monkeypatch, gone
):
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "move", stopped_move)
        with pytest.raises(OSError, match="stopped"):
            world.apply()
    if gone:
        world.original("w1").unlink()
    before = everything(world)

    def clear():
        migrate.forget_unfinished(world.state, world.personal.home, world.work.home)

    for _ in each_death(mortal, again, clear):
        assert everything(world) >= before
        clear()
        assert everything(world) >= before
        assert not list(world.work.home.glob("*.cerberus-staging"))
        assert load(world.state) is None
    assert bool(list(world.work.home.glob("projects.cerberus-kept-*"))) == gone
    assert not list(world.work.home.glob("plugins.cerberus-kept-*"))


def stopped_move(*args):
    raise OSError(errno.EIO, "stopped")


def test_undo_can_die_anywhere_and_be_run_again(world, mortal, again):
    personal = contents(world.personal.home)
    world.apply()
    copies = contents(world.work_projects)
    for _ in each_death(mortal, again, lambda: undo(world.state)):
        assert contents(world.home) >= personal | copies
        stopped = everything(world)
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
        assert everything(world) >= stopped


def go_on(world):
    """Do what the messages say until one command works."""
    try:
        run_again(world)
    except MigrationError:
        assert undo(world.state, yes)


def test_new_work_after_a_stopped_apply_blocks_nothing(world, mortal, again):
    before = contents(world.home)
    for _ in each_death(mortal, again, world.apply):
        new = world.new_work()
        stopped = everything(world)
        go_on(world)
        assert everything(world) >= stopped
        assert contents(world.home) >= before | new
        current = load(world.state)
        assert current is None or current.state == "done"


def test_new_work_after_a_stopped_undo_blocks_nothing(world, mortal, again):
    world.apply()
    before = contents(world.home)
    before -= {world.manifest.read_bytes()}
    for _ in each_death(mortal, again, lambda: undo(world.state)):
        new = world.new_work()
        stopped = everything(world)
        if load(world.state) is not None:
            try:
                assert undo(world.state, yes)
            except MigrationError:
                # Nothing was moved yet, so the accounts are simply separate.
                current = load(world.state)
                assert (current.state, current.undo) == ("done", None)
                assert archive(world.state, [key("w1")]) == []
        assert contents(world.home) >= before | new
        assert everything(world) >= stopped


def test_a_part_done_later_can_die_anywhere(world, mortal, again):
    world.apply(items=("projects",), lists=False)
    before = contents(world.home) - {world.manifest.read_bytes()}

    def later():
        plan = migrate.make_plan(
            SessionIndex(world.store), world.personal, world.work, items=("plugins",)
        )
        return world.apply(plan=plan, items=("plugins",))

    for _ in each_death(mortal, again, later):
        stopped = everything(world)
        current = load(world.state)
        assert "projects" in current.done
        if current.state == "staged" and migrate.started(current):
            migrate.finish(world.state)
        elif current.state == "staged" or "plugins" not in current.done:
            later()
        assert_separate(world)
        assert load(world.state).sessions == (key("w1"),)
        assert contents(world.home) >= before
        assert everything(world) >= stopped


def test_undo_of_the_plugins_after_an_archive_can_die_anywhere(world, mortal, again):
    world.apply()
    archive(world.state, [key("w1")])
    before = contents(world.home) - {world.manifest.read_bytes()}
    for _ in each_death(mortal, again, lambda: undo(world.state)):
        stopped = everything(world)
        if "plugins" in load(world.state).items:
            assert undo(world.state)
        assert everything(world) >= stopped
        assert os.readlink(world.work_plugins) == str(world.plugins)
        assert load(world.state).done == ("projects",)
        assert not world.work_projects.is_symlink()
        assert contents(world.home) >= before


def test_a_stopped_undo_that_is_declined_is_as_if_never_begun(world, monkeypatch):
    world.apply()

    def fail(*args):
        raise OSError(errno.EIO, "stopped")

    with monkeypatch.context() as patch:
        patch.setattr(migrate_undo, "move", fail)
        with pytest.raises(OSError, match="stopped"):
            undo(world.state)
    assert load(world.state).undo
    assert undo(world.state, lambda review: False) is None
    assert load(world.state).undo is None


def test_a_stopped_undo_of_a_half_done_separation_blocks_nothing(world, monkeypatch):
    interrupted_between_renames(world, monkeypatch, moves=2)  # the history only

    def fail(*args):
        raise OSError(errno.EIO, "stopped")

    with monkeypatch.context() as patch:
        patch.setattr(migrate_undo, "move", fail)
        with pytest.raises(OSError, match="stopped"):
            undo(world.state)
    world.put(world.work_projects / "-new/n1.jsonl", "new work")

    with pytest.raises(MigrationError, match="n1.jsonl"):
        undo(world.state)
    migrate.finish(world.state)

    assert_separate(world)
    assert (world.work_projects / "-new/n1.jsonl").read_text() == "new work"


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
    names = ["w1", "m1"]
    chosen = [key(name) for name in names]
    for _ in each_death(mortal, again, lambda: archive(world.state, chosen)):
        assert contents(world.home) >= before
        stopped = everything(world)
        assert archive(world.state, chosen) == []
        assert contents(world.home) >= before
        assert everything(world) >= stopped
        for name in names:
            assert not world.original(name).exists()
            assert (world.archived / PROJECT / f"{name}.jsonl").exists()
        assert (world.archived / PROJECT / "w1/subagents/a.jsonl").exists()
        assert not (world.projects / PROJECT / "w1").exists()
        assert not list(world.archived.rglob("*.cerberus-part"))
        assert world.original("p1").exists()


STOPS = {
    "copy": (migrate, "copy_path", 0),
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


@pytest.mark.parametrize("moves", [1, 3])
@pytest.mark.parametrize("action", [migrate.finish, undo])
def test_a_folder_claude_made_between_the_renames_is_kept(
    world, monkeypatch, moves, action
):
    interrupted_between_renames(world, monkeypatch, moves)
    item = "projects" if moves == 1 else "plugins"
    world.put(world.work.home / item / "new/n1.jsonl", "new work")
    action(world.state)
    kept = world.work.home / f"{item}.cerberus-found/new/n1.jsonl"
    assert kept.read_text() == "new work"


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
    interrupted_between_renames(world, monkeypatch, moves=3)
    path = world.plugins / "installed_plugins.json"
    path.write_text(path.read_text().replace("user", "project"))
    changed = path.read_bytes()
    migrate.finish(world.state)
    assert world.registry(world.personal)["plugins"]["a@shop"] == [
        {"installPath": world.path(world.personal), "scope": "project"}
    ]
    assert changed in contents(world.plugins)


def test_originals_continued_since_the_interruption_are_found(world, monkeypatch):
    interrupted_between_renames(world, monkeypatch)
    assert migrate.continued(load(world.state)) == []
    with open(world.original("w1"), "a") as file:
        file.write("more\n")
    assert [s.key for s in migrate.continued(load(world.state))] == [key("w1")]


class Recorder:
    """What reached the disk, in order, by inode."""

    def __init__(self, monkeypatch, world):
        self.events = []
        self.manifest = world.manifest
        real_fsync, real_rename, real_replace = os.fsync, os.rename, os.replace

        def fsync(handle):
            real_fsync(handle)
            self.events.append(("sync", os.fstat(handle).st_ino))

        def rename(source, target):
            real_rename(source, target)
            self.events.append(("rename", os.path.basename(target)))

        def replace(source, target):
            real_replace(source, target)
            name = os.path.basename(target)
            self.events.append(("replace", name))

        real_open = builtins.open

        def opened(file, mode="r", *args, **kwargs):
            found = real_open(file, mode, *args, **kwargs)
            if not set(mode) & set("wxa"):
                return found
            inode, write = os.fstat(found.fileno()).st_ino, found.write

            class Noted(Written):
                def write(_, data):
                    self.events.append(("write", inode))
                    return write(data)

            return Noted(found, None)

        monkeypatch.setattr(os, "fsync", fsync)
        monkeypatch.setattr(os, "rename", rename)
        monkeypatch.setattr(os, "replace", replace)
        monkeypatch.setattr(builtins, "open", opened)


def test_copies_and_manifest_are_on_the_disk_before_the_first_rename(
    world, monkeypatch
):
    recorder = Recorder(monkeypatch, world)
    world.apply("m1", memory=True)
    events = recorder.events
    manifest = events.index(("replace", "claude.json"))
    first = events.index(("rename", "projects.cerberus-link"))
    assert manifest < first
    folder = world.manifest.parent.stat().st_ino
    assert ("sync", folder) in events[manifest:first]
    synced = events[:manifest]
    for root in (world.work_projects, world.work_plugins):
        for path in (root, *root.rglob("*")):
            if path.is_symlink():
                continue
            inode = path.stat().st_ino
            assert ("sync", inode) in synced, path
            last = max(i for i, e in enumerate(synced) if e == ("sync", inode))
            assert ("write", inode) not in synced[last:], path
    assert ("sync", world.work.home.stat().st_ino) in synced
