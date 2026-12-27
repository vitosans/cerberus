"""Whether the repository that a folder names is its own.

Anyone can write a .git, or a file or link in one, that leads to another
repository. Git would then show the files and history of that one as those of the
folder. So all this is looked at before git runs in the folder, which can itself
write in the repository that it finds.
"""

import os
import stat
from collections.abc import Callable, Iterator
from pathlib import Path

ELSEWHERE = "the repository's files are elsewhere"
BORROWED = "it uses another repository's objects"

_MAX_SIZE = 64 * 1024  # bytes of a file that only names folders
_MAX_ENTRIES = 4096  # right under a folder of git's; usually at most 258
# What git reads of a repository, and of a worktree of one.
_PARTS = (
    *("HEAD", "index", "logs", "config", "config.worktree", "commondir"),
    *("objects", "refs", "packed-refs", "reftable", "info", "shallow"),
)
_LISTED = ("objects", "refs", "reftable")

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


def _leads_out(folder: str, place: str) -> bool:
    """Whether a part of a folder of git's is a link to outside of the place."""
    if not all(_is_within(os.path.join(folder, part), place) for part in _PARTS):
        return True
    for part in _LISTED:
        listed = os.path.join(folder, part)
        if not os.path.isdir(listed):
            continue
        with os.scandir(listed) as entries:
            for number, entry in enumerate(entries):
                if number >= _MAX_ENTRIES:
                    return True
                if entry.is_symlink() and not _is_within(entry.path, place):
                    return True
    return False


def _lenders(objects: str) -> Iterator[str]:
    """The other folders in which git looks for what is not in this one."""
    file = os.path.join(objects, "info", "alternates")
    if not os.path.lexists(file):
        return
    for line in _content(file).split(b"\n"):
        if line and not line.startswith(b"#"):
            if line.startswith(b'"'):  # git's own quoting, for odd names only
                raise ValueError("quoted")
            yield _real(objects, line)


def _borrows(objects: str, place: str) -> bool:
    """Whether objects can come from outside of the place, or from a lender of a
    lender of a lender, which is not followed."""
    try:
        for lender in _lenders(objects):
            if not _is_within(lender, place):
                return True
            for next_one in _lenders(lender):
                if not _is_within(next_one, place) or any(_lenders(next_one)):
                    return True
    except (OSError, ValueError):
        return True
    return False


def check_repository(root: str, settings: Settings) -> str | None:
    """The folder with git's files for the root, which holds a .git, or None if git
    does not take that .git either. Raises NotItsOwn."""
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
        if place is None or any(_leads_out(each, place) for each in {files, shared}):
            raise NotItsOwn(ELSEWHERE)
    except (OSError, ValueError):
        raise NotItsOwn(ELSEWHERE) from None
    # It can name a place too, and not only a format.
    formats = settings(shared, "config", "extensions.refStorage")
    if any(set(each) & set("/\\:") for each in formats):
        raise NotItsOwn(ELSEWHERE)
    if _borrows(os.path.join(shared, "objects"), place):
        raise NotItsOwn(BORROWED)
    return files
