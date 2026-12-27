"""Whether the repository that a folder names is its own.

Anyone can write a .git, or a file or link in one, that leads to another
repository. Git would then show the files and history of that one as those of the
folder. So all this is looked at before git runs in the folder, which can itself
write in the repository that it finds.
"""

import os
import stat
import time
from collections.abc import Callable, Iterator
from itertools import count
from pathlib import Path

ELSEWHERE = "the repository's files are elsewhere"
BORROWED = "it uses another repository's objects"
TOO_MANY = "it has too many files to check"

_MAX_SIZE = 64 * 1024  # bytes of a file that only names folders
_MAX_ENTRIES = 50_000  # that are looked at in all
# What git reads of a repository, and of a worktree of one.
_PARTS = (
    *("HEAD", "index", "logs", "config", "config.worktree", "commondir"),
    *("objects", "refs", "packed-refs", "reftable", "info", "shallow"),
)
# Of these, all that is in them.
_WALKED = ("refs", "reftable", "objects/pack", "objects/info")

# Gives the values of a setting in the config file of a folder of git's: the
# folder, the file's name and the setting.
Settings = Callable[[str, str, str], list[str]]


class NotItsOwn(Exception):
    """One of the reasons above."""


def _content(file: str) -> bytes:
    """Raises OSError, or ValueError if it is not a small file. Never waits."""
    if not stat.S_ISREG(os.stat(file).st_mode):
        raise ValueError("not a file")
    with open(file, "rb") as opened:
        content = opened.read(_MAX_SIZE + 1)
    if len(content) > _MAX_SIZE:
        raise ValueError("too large")
    return content


def _real(base: str, name: bytes) -> str:
    """Without links. Raises ValueError if it is no path."""
    if not name or b"\0" in name:
        raise ValueError("no path")
    return os.path.realpath(os.path.join(base, os.fsdecode(name)))


def _named_in(file: str, base: str, start: bytes = b"") -> str:
    """The folder that one of git's files names after the start, as git reads it."""
    return _real(base, _content(file).removeprefix(start).rstrip(b"\r\n"))


def _is_within(path: str, folder: str) -> bool:
    return Path(os.path.realpath(path)).is_relative_to(folder)


def _place(root: str, files: str, shared: str, settings: Settings) -> str | None:
    """The folder that all of the repository has to be in: the root, or for a
    worktree or a submodule of a repository elsewhere, the one with that
    repository's own files. None if that does not name the root as its own."""
    if _is_within(files, root) and _is_within(shared, root):
        return root
    if os.path.dirname(files) == os.path.join(shared, "worktrees"):
        back = _named_in(os.path.join(files, "gitdir"), files)
        # Not what a link leads to, which would be the worktree's own .git.
        return shared if back == os.path.join(root, ".git") else None
    if files != shared:
        return None
    for name in ("config", "config.worktree"):
        if found := settings(files, name, "core.worktree"):
            is_own = _real(files, os.fsencode(found[-1])) == root
            return files if is_own else None
    return None


def _entries(folder: str, seen: Iterator[int], deadline: float) -> list[os.DirEntry]:
    """What is in the folder. Nothing if there is none, as git makes and deletes some
    while others look. Raises NotItsOwn once too many were seen in all."""
    try:
        with os.scandir(folder) as entries:
            found = []
            for entry in entries:
                if next(seen) >= _MAX_ENTRIES:
                    raise NotItsOwn(TOO_MANY)
                if time.monotonic() >= deadline:
                    raise TimeoutError
                found.append(entry)
            return found
    except FileNotFoundError:
        return []


def _leads_out(folder: str, place: str, seen: Iterator[int], deadline: float) -> bool:
    """Whether a part of a folder of git's is a link to outside of the place.

    The files in the folders of single objects are not looked at: there are too many.
    """
    if not all(_is_within(os.path.join(folder, part), place) for part in _PARTS):
        return True
    objects = os.path.join(folder, "objects")
    for entry in _entries(objects, seen, deadline):
        is_single = len(entry.name) == 2  # by the start of their names
        if entry.is_symlink() and (is_single or not _is_within(entry.path, place)):
            return True
    waiting = [os.path.join(folder, part) for part in _WALKED]
    while waiting:
        for entry in _entries(waiting.pop(), seen, deadline):
            if entry.is_dir(follow_symlinks=False):
                waiting.append(entry.path)
            # What is in a folder behind a link would not be looked at.
            elif entry.is_symlink() and (
                entry.is_dir() or not _is_within(entry.path, place)
            ):
                return True
    return False


def _borrows(objects: str) -> bool:
    """Whether git is told to look for objects in other folders too. Which ones does
    not matter: each of them can name more."""
    for name in ("alternates", "http-alternates"):
        file = os.path.join(objects, "info", name)
        if not os.path.lexists(file):
            continue
        try:
            found = os.stat(file)
        except OSError:
            return True
        if found.st_size or not stat.S_ISREG(found.st_mode):
            return True
    return False


def check_repository(root: str, settings: Settings, deadline: float) -> str | None:
    """The folder with git's files for the root, which holds a .git, or None if git
    does not take that .git either.

    Raises NotItsOwn, or TimeoutError once it is later than the deadline."""
    dot_git = os.path.join(root, ".git")
    try:
        if os.path.isdir(dot_git):
            files = os.path.realpath(dot_git)
        elif _content(dot_git).startswith(b"gitdir: "):
            files = _named_in(dot_git, root, b"gitdir: ")
        else:
            return None
        shared, common = files, os.path.join(files, "commondir")
        if os.path.lexists(common):
            shared = _named_in(common, files)
        place = _place(root, files, shared, settings)
        seen = count()
        if place is None or any(
            _leads_out(each, place, seen, deadline) for each in {files, shared}
        ):
            raise NotItsOwn(ELSEWHERE)
    except TimeoutError:
        raise
    except (OSError, ValueError):
        raise NotItsOwn(ELSEWHERE) from None
    # It can name a place too, and not only a format.
    formats = settings(shared, "config", "extensions.refStorage")
    if any(set(each) & set("/\\:") for each in formats):
        raise NotItsOwn(ELSEWHERE)
    if _borrows(os.path.join(shared, "objects")):
        raise NotItsOwn(BORROWED)
    return files
