"""The one rule for deleting: only what has an identical original right now.

Everything the migration deletes goes through remove_files, which checks each
file again right before it is deleted. What has no original is moved aside.
"""

import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cerberus.migrate_files import (
    Kind,
    Tick,
    free_name,
    hash_file,
    inside,
    look,
    move,
    no_tick,
    scan,
    scan_all,
    sync_folder,
)

_MARK = ".cerberus-"

# Whether the file at this relative path can be made again from its original,
# as both are at the moment of the call.
Spare = Callable[[str], bool]


@dataclass(frozen=True)
class Kept:
    """A folder or file that was moved aside instead of deleted."""

    folder: Path
    only_there: tuple[str, ...]  # what has no identical original
    unread: bool  # not all of it could be read


def _same_place(path: Path, other: Path) -> bool:
    """Whether both names lead to one directory entry, through links or not."""
    return path.name.casefold() == other.name.casefold() and os.path.samefile(
        path.parent, other.parent
    )


def is_copy(path: Path, original: Path) -> bool:
    """Whether the original is there now, is another file, and holds the same."""
    try:
        entry, other = look(path), look(original)
        if entry.kind is not other.kind or _same_place(path, original):
            return False
        if entry.kind is Kind.LINK:
            return entry.target == other.target
        return (
            entry.kind is Kind.FILE
            and entry.size == other.size
            and hash_file(path) == hash_file(original)
        )
    except OSError:
        return False  # not sure, so it is not one


def remove_files(root: Path, spare: Spare, tick: Tick = no_tick) -> list[str]:
    """Delete what spare allows, one by one, and then the empty folders.

    Gives the relative paths of the files that stay.
    """
    tree = scan_all(root)
    left = []
    for name in sorted(tree, key=lambda name: Path(name).parts, reverse=True):
        path = inside(root, name)
        if tree[name].kind is Kind.FOLDER:
            if not os.listdir(path):
                os.rmdir(path)
            continue
        tick("Removing")
        if spare(name):
            os.unlink(path)
        else:
            left.append(name)
    sync_folder(root.parent)
    return left


def _base_name(path: Path) -> str:
    return path.name.rsplit(_MARK, 1)[0]


def kept_pattern(path: Path) -> Path:
    """The name that remove_or_keep would give it, to show before."""
    return path.with_name(f"{_base_name(path)}{_MARK}kept-TIMESTAMP")


def kept_before(folder: Path) -> list[Path]:
    """All that was ever moved aside in this folder and is still there."""
    if not folder.is_dir():
        return []
    names = sorted(name for name in os.listdir(folder) if f"{_MARK}kept-" in name)
    return [folder / name for name in names]


def remove_or_keep(root: Path, spare: Spare, tick: Tick = no_tick) -> Kept | None:
    """Delete it if every file in it is spare. If not, move all of it aside."""
    if not os.path.lexists(root):
        return None
    tree, problems = scan(root)
    only = []
    for name in sorted(tree):
        if tree[name].kind is not Kind.FOLDER:
            tick("Checking")
            if not spare(name):
                only.append(name)
    if not only and not problems:
        only = remove_files(root, spare, tick)
        if not os.path.lexists(root):
            return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    folder = free_name(root.with_name(f"{_base_name(root)}{_MARK}kept-{stamp}"))
    move(root, folder)
    return Kept(folder, tuple(sorted(only)), bool(problems))
