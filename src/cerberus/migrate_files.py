"""Copying, checking and moving folders without losing anything in them.

Symlinks are never followed, nothing existing is ever overwritten, and what is
written is on the disk before a caller relies on it.
"""

import hashlib
import os
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

_CHUNK = 1024 * 1024
_FILE_HASH, _LINK_HASH = "file:", "link:"

# Called with what is being done before each file. It may raise to stop there.
Tick = Callable[[str], None]
# Called with each change to a file of Claude's, in words, once it is made.
Report = Callable[[str], None]


class MigrationError(Exception):
    """Why the migration stops, in words to show."""


class Kind(StrEnum):
    FILE = "file"
    LINK = "link"
    FOLDER = "folder"
    SPECIAL = "special"  # sockets, pipes and devices


@dataclass(frozen=True)
class Entry:
    kind: Kind
    size: int = 0
    mtime_ns: int = 0
    target: str = ""


# Everything below a path, by relative path. The path itself is "".
Tree = dict[str, Entry]


def no_tick(stage: str) -> None:
    """For callers that show no progress."""


def no_report(change: str) -> None:
    """For callers that show no changes."""


def short(path: Path | str) -> str:
    """The path as people write it, with ~ for the home folder."""
    home = str(Path.home())
    text = str(path)
    return f"~{text[len(home) :]}" if text.startswith(f"{home}/") else text


def free_name(path: Path) -> Path:
    """The path itself, or with a number after it if that is taken."""
    candidate, number = path, 2
    while os.path.lexists(candidate):
        candidate = path.with_name(f"{path.name}-{number}")
        number += 1
    return candidate


def require_folder(folder: Path) -> None:
    """A link would make what is done to the copy happen to the original."""
    if folder.is_symlink() or not folder.is_dir():
        raise MigrationError(f"{folder} is not a real folder, so it is not used")


def inside(root: Path, relative: str) -> Path:
    return root / relative if relative else root


def look(path: Path) -> Entry:
    """What is at the path now. Raises OSError."""
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        return Entry(Kind.LINK, target=os.readlink(path))
    if stat.S_ISDIR(info.st_mode):
        return Entry(Kind.FOLDER)
    if stat.S_ISREG(info.st_mode):
        return Entry(Kind.FILE, info.st_size, info.st_mtime_ns)
    return Entry(Kind.SPECIAL)


def scan(root: Path) -> tuple[Tree, list[str]]:
    """What is there, and a line about everything that cannot be read."""
    tree: Tree = {}
    problems: list[str] = []
    waiting = [""] if os.path.lexists(root) else []
    while waiting:
        relative = waiting.pop()
        path = inside(root, relative)
        try:
            entry = look(path)
            if entry.kind is Kind.FOLDER:
                waiting += [os.path.join(relative, name) for name in os.listdir(path)]
        except OSError as error:
            problems.append(f"cannot read {path}: {error.strerror}")
            continue
        if entry.kind is Kind.FILE and not os.access(path, os.R_OK):
            problems.append(f"cannot read {path}: no permission")
        tree[relative] = entry
    return tree, problems


def scan_all(root: Path) -> Tree:
    """What is there. Raises MigrationError if any of it cannot be read."""
    tree, problems = scan(root)
    if problems:
        raise MigrationError("; ".join(problems))
    return tree


def _no_follow(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW)


def hash_bytes(content: bytes) -> str:
    return _FILE_HASH + hashlib.sha256(content).hexdigest()


def hash_file(path: Path, length: int | None = None) -> str:
    """Of the whole file, or of its first length bytes."""
    digest = hashlib.sha256()
    with open(path, "rb", opener=_no_follow) as file:
        left = os.fstat(file.fileno()).st_size if length is None else length
        while chunk := file.read(min(_CHUNK, left)):
            digest.update(chunk)
            left -= len(chunk)
    return _FILE_HASH + digest.hexdigest()


def fingerprint(path: Path, entry: Entry) -> str:
    """The hash of a file, or where a link points."""
    if entry.kind is Kind.LINK:
        return _LINK_HASH + entry.target
    return hash_file(path)


def is_hash(value: object) -> bool:
    return isinstance(value, str) and value.startswith((_FILE_HASH, _LINK_HASH))


def sync_folder(folder: Path) -> None:
    handle = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _private_create(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW, 0o600)


def copy_file(source: Path, target: Path, expected: Entry | None = None) -> str:
    """Copy to a new file, with times and mode, and give the hash of the source.

    With expected, raises MigrationError if the source is not as it was then.
    """
    digest = hashlib.sha256()
    with (
        open(source, "rb", opener=_no_follow) as reader,
        open(target, "xb", opener=_private_create) as writer,
    ):
        while chunk := reader.read(_CHUNK):
            digest.update(chunk)
            writer.write(chunk)
        writer.flush()
        shutil.copystat(source, target, follow_symlinks=False)
        os.fsync(writer.fileno())
    if expected is not None and look(source) != expected:
        raise MigrationError(f"{source} changed while it was copied")
    return _FILE_HASH + digest.hexdigest()


def _same_target(target: str) -> str:
    return target


def _is_empty_folder(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink() and not os.listdir(path)


def copy_tree(
    source: Path,
    target: Path,
    tree: Tree,
    tick: Tick = no_tick,
    link_target: Callable[[str], str] = _same_target,
) -> dict[str, str]:
    """Copy what tree lists to a new or empty folder, and give each file's hash.

    New folders are private. Special files are left out. The caller still has
    to check the copies, with differences.
    """
    require_folder(source)
    hashes = {}
    ordered = sorted(tree, key=lambda relative: Path(relative).parts)
    for relative in ordered:
        entry = tree[relative]
        old, new = inside(source, relative), inside(target, relative)
        tick("Copying")
        if entry.kind is Kind.FOLDER:
            if relative or not _is_empty_folder(new):
                os.mkdir(new, 0o700)
        elif entry.kind is Kind.LINK:
            wanted = link_target(entry.target)
            os.symlink(wanted, new)
            shutil.copystat(old, new, follow_symlinks=False)
            hashes[relative] = _LINK_HASH + wanted
        elif entry.kind is Kind.FILE:
            hashes[relative] = copy_file(old, new, entry)
    for relative in reversed(ordered):
        if tree[relative].kind is Kind.FOLDER:
            times = inside(source, relative).lstat()
            folder = inside(target, relative)
            os.utime(folder, ns=(times.st_atime_ns, times.st_mtime_ns))
            sync_folder(folder)
    return hashes


def copy_path(
    source: Path,
    target: Path,
    tree: Tree,
    tick: Tick = no_tick,
    link_target: Callable[[str], str] = _same_target,
) -> dict[str, str]:
    """copy_tree, for a single file too."""
    if tree[""].kind is Kind.SPECIAL:
        return {}
    if tree[""].kind is Kind.FILE:
        tick("Copying")
        return {"": copy_file(source, target, tree[""])}
    return copy_tree(source, target, tree, tick, link_target)


def differences(
    root: Path,
    hashes: dict[str, str],
    tick: Tick = no_tick,
    ignored: Callable[[str], bool] = lambda relative: False,
) -> list[str]:
    """Relative paths that are missing, added or not as hashes says.

    Folders and special files hold no data and do not count.
    """
    tree = scan_all(root)
    found = {}
    for relative, entry in tree.items():
        if entry.kind in (Kind.FOLDER, Kind.SPECIAL) or ignored(relative):
            continue
        tick("Checking")
        known = relative in hashes  # if not, what it holds does not matter
        found[relative] = fingerprint(inside(root, relative), entry) if known else ""
    expected = {name: value for name, value in hashes.items() if not ignored(name)}
    names = sorted(found.keys() | expected.keys())
    return [name for name in names if found.get(name) != expected.get(name)]


def move(source: Path, target: Path) -> None:
    """Rename to a name that must be free, and have it on the disk."""
    if os.path.lexists(target):
        raise MigrationError(f"{target} already exists, so nothing was moved there")
    os.rename(source, target)
    sync_folder(target.parent)
    if source.parent != target.parent:
        sync_folder(source.parent)


def make_folder(folder: Path) -> None:
    """Make a private folder and any above it that are missing."""
    if folder.is_symlink():
        raise MigrationError(f"{folder} is a link, not a real folder")
    if folder.is_dir():
        return
    make_folder(folder.parent)
    os.mkdir(folder, 0o700)
    sync_folder(folder.parent)
