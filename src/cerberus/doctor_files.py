"""Doctor's checks of Cerberus's own files, and of what it replaces or found.

What belongs to others is only looked at, and its contents are never shown.
"""

import json
import os
import re
import shlex
import shutil
import stat
from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path

from cerberus.account_commands import HOW_TO_ADD
from cerberus.brief_store import briefs_folder
from cerberus.doctor_checks import OTHERS, Check, reason
from cerberus.migrate_files import short
from cerberus.migrate_state import archive_folder, some
from cerberus.migrate_texts import size_text
from cerberus.models import Account, Label, Tool
from cerberus.output import one_line
from cerberus.store import Store

_CACHES = ("sessions.json", "usage.json")
_OLD_SCRIPT = "claude-accounts.sh"
_WORK_FUNCTION, _LAST_FUNCTION = "claude-work", "cld"


def records(store: Store) -> Check:
    if problems := store.problems():
        return Check("records", "fail", "; ".join(problems))
    if not store.accounts():
        return Check("records", "note", HOW_TO_ADD)
    return Check("records", "ok", "accounts, pins and labels can be read")


_Found = tuple[Sequence[tuple[Path, Path]], Sequence[OSError]]


def own_paths(
    store: Store, *, only: Path | None = None, without: Path | None = None
) -> _Found:
    """Cerberus's folders and files as (root, relative). Links are left out.
    Either all, or only one folder with what is in it, or all without that.

    Symlinked roots are skipped so doctor --fix never touches files outside
    Cerberus's own folders. So is what is inside the archive, whose folder is
    private: the originals in there keep the permissions that Claude gave them.
    """
    roots = (store.config_folder, store.state_folder)
    archive = Path(os.path.realpath(archive_folder(store.state_folder)))
    found: list[tuple[Path, Path]] = []
    errors: list[OSError] = []
    for root in roots:
        if root.is_symlink() or not root.is_dir():
            continue
        waiting = [Path(".")]
        while waiting:
            relative = waiting.pop()
            folder = root / relative
            if folder == without:
                continue
            found.append((root, relative))
            if Path(os.path.realpath(folder)) == archive:
                continue
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        child = (
                            Path(entry.name)
                            if relative == Path(".")
                            else relative / entry.name
                        )
                        if entry.is_dir(follow_symlinks=False):
                            waiting.append(child)
                        elif entry.is_file(follow_symlinks=False):
                            found.append((root, child))
            except OSError as error:
                errors.append(error)
    if only is None:
        return found, errors
    inside = [
        (r, relative) for r, relative in found if (r / relative).is_relative_to(only)
    ]
    # Of a folder that could not be listed, which is the file of its error.
    failed = [e for e in errors if e.filename and Path(e.filename).is_relative_to(only)]
    return inside, failed


def _private_mode(path: Path) -> tuple[int, int]:
    """Its permissions now, and without those of others."""
    mode = stat.S_IMODE(path.lstat().st_mode)
    return mode, mode & ~OTHERS


def _chmod_no_follow(root: Path, relative: Path) -> None:
    """Tighten permissions stepping from root with O_NOFOLLOW at every level."""
    dir_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    fd = os.open(root, dir_flags)
    try:
        if relative == Path("."):
            mode = stat.S_IMODE(os.fstat(fd).st_mode)
            os.fchmod(fd, mode & ~OTHERS)
            return
        for part in relative.parts[:-1]:
            nxt = os.open(part, dir_flags, dir_fd=fd)
            os.close(fd)
            fd = nxt
        leaf = relative.name
        info = os.lstat(leaf, dir_fd=fd)
        if stat.S_ISLNK(info.st_mode):
            return
        private = stat.S_IMODE(info.st_mode) & ~OTHERS
        try:
            leaf_fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        except PermissionError:
            os.chmod(leaf, private, dir_fd=fd)
            return
        try:
            os.fchmod(leaf_fd, private)
        finally:
            os.close(leaf_fd)
    finally:
        os.close(fd)


def _make_private(items: Sequence[tuple[Path, Path]]) -> None:
    """Of all that can be, before the first error is raised."""
    errors = []
    for root, relative in items:
        try:
            _chmod_no_follow(root, relative)
        except FileNotFoundError:
            continue  # it went meanwhile
        except OSError as error:
            errors.append(error)
    if errors:
        raise errors[0]


def private_check(
    name: str,
    paths: Sequence[tuple[Path, Path]],
    unread: Sequence[OSError],
) -> Check:
    """Whether only the user can read what own_paths found, and the fix if not."""
    found: dict[tuple[Path, Path], str] = {}
    errors = list(unread)
    for root, relative in paths:
        path = root if relative == Path(".") else root / relative
        try:
            now, private = _private_mode(path)
        except OSError as error:
            errors.append(error)
            continue
        if now != private:
            found[(root, relative)] = (
                f"{one_line(short(path))}: mode {now:o} becomes {private:o}"
            )
    if not found and errors:
        detail = f"cannot look at all of them: {reason(errors[0])}"
        return Check(name, "warn", detail)
    if not found:
        return Check(name, "ok", "only you can read them")
    names = some(
        [short(root if rel == Path(".") else root / rel) for root, rel in found]
    )
    extra = f" (some could not be read: {reason(errors[0])})" if errors else ""
    return Check(
        name,
        "warn",
        f"others may read {names}{extra}. Make them private: cerberus doctor --fix",
        fix=lambda: _make_private(tuple(found)),
        change=tuple(found.values()),
    )


def private_files(store: Store) -> Check:
    """Of all but the briefs, which have a check of their own."""
    paths, errors = own_paths(store, without=briefs_folder(store))
    check = private_check("private files", paths, errors)
    linked = [
        root for root in (store.config_folder, store.state_folder) if root.is_symlink()
    ]
    if check.status == "ok" and linked:
        detail = f"{one_line(short(linked[0]))} is a link, so it was not checked"
        return replace(check, status="warn", detail=detail)
    return check


def _is_damaged(path: Path) -> bool:
    """Whether it is there but no cache at all. Raises OSError if unreadable."""
    if path.is_symlink():
        return True
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return False
    except (ValueError, RecursionError):
        return True
    return not (
        isinstance(data, dict)
        and type(data.get("version")) is int
        and isinstance(data.get("entries"), dict)
    )


def _delete_damaged(paths: Sequence[Path]) -> None:
    """Unless another Cerberus has written a good one since."""
    errors = []
    for path in paths:
        try:
            if _is_damaged(path):
                path.unlink(missing_ok=True)
        except OSError as error:
            errors.append(error)
    if errors:
        raise errors[0]


def caches(store: Store) -> Check:
    """Both only save time, and are made again when they are needed."""
    paths = [store.state_folder / name for name in _CACHES]
    try:
        damaged = tuple(path for path in paths if _is_damaged(path))
    except OSError as error:
        return Check("caches", "warn", f"cannot be read: {reason(error)}")
    if not damaged:
        return Check("caches", "ok", "in order")
    names = some([short(path) for path in damaged])
    return Check(
        "caches",
        "warn",
        f"damaged, which only costs time: {names}. Delete: cerberus doctor --fix",
        fix=lambda: _delete_damaged(damaged),
        change=tuple(
            f"{one_line(short(path))}: deleted. It only saves time, and is made again"
            for path in damaged
        ),
    )


# What Cerberus replaces, and what others left behind


def old_script() -> Check:
    found = shutil.which(_OLD_SCRIPT, mode=os.F_OK)
    if found is None:
        return Check(_OLD_SCRIPT, "ok", "not installed")
    detail = (
        f"still installed, though Cerberus replaces it. When you no longer use it: "
        f"rm {shlex.quote(found)}"
    )
    return Check(_OLD_SCRIPT, "warn", detail)


def _bodies(text: str, name: str) -> Iterator[str]:
    """What each function or alias of that name in a shell file runs."""
    name = re.escape(name)
    yield from re.findall(rf"^[ \t]*alias[ \t]+{name}=(.*)$", text, re.MULTILINE)
    start = rf"^[ \t]*(?:function[ \t]+{name}[ \t]*(?:\(\))?|{name}[ \t]*\(\))\s*\{{"
    for match in re.finditer(start, text, re.MULTILINE):
        depth, end = 1, match.end()
        while depth and end < len(text):
            depth += {"{": 1, "}": -1}.get(text[end], 0)
            end += 1
        yield text[match.end() : end]


def _work_command(accounts: Sequence[Account]) -> str:
    """What starts the work account, or adds it if there is none."""
    work = [a.name for a in accounts if a.tool is Tool.CLAUDE and a.label is Label.WORK]
    if work:
        name = _WORK_FUNCTION if _WORK_FUNCTION in work else work[0]
        return f"Let it call: cerberus run {name}"
    names = {account.name for account in accounts}
    name = "NAME" if _WORK_FUNCTION in names else _WORK_FUNCTION
    home = shlex.quote(str(Path.home() / ".claude-work"))
    return (
        "There is no work account for it to start yet. Add it: cerberus account add "
        f"{name} --tool claude --label work --home {home}"
    )


def old_functions(accounts: Sequence[Account]) -> list[Check]:
    path = Path.home() / ".zshrc"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        text = ""
    except OSError as error:
        detail = f"cannot read {short(path)}: {reason(error)}"
        return [Check("shell functions", "warn", detail)]
    found = []
    advice = {
        _WORK_FUNCTION: _work_command(accounts),
        _LAST_FUNCTION: "Let it call: cerberus continue",
    }
    for name, command in advice.items():
        check = Check(f"{name} function", "ok", f"none in {short(path)} goes around it")
        if any("cerberus" not in body for body in _bodies(text, name)):
            detail = (
                f"{name} in {short(path)} starts Claude without Cerberus, so without "
                f"its checks. {command}"
            )
            check = replace(check, status="warn", detail=detail)
        found.append(check)
    return found


def _sizes(name: str, paths: Sequence[Path], none: str, about: str) -> Check:
    """A note on files that Cerberus leaves alone, by lstat only."""
    sizes = {}
    for path in paths:
        try:
            sizes[path] = path.lstat().st_size
        except OSError:
            continue  # it went, or leads nowhere
    if not sizes:
        return Check(name, "ok", none)
    listed = some([f"{short(p)} ({size_text(size)})" for p, size in sizes.items()])
    total = size_text(sum(sizes.values()))
    return Check(name, "note", f"{total} in all: {listed}. {about}")


def leftover_files(claude_homes: Sequence[Path]) -> list[Check]:
    home = Path.home()
    seen: dict[str, Path] = {}
    for folder in (home, home / ".claude", *claude_homes):
        seen.setdefault(os.path.realpath(folder), folder)
    copies = [
        p for folder in seen.values() for p in sorted(folder.glob(".claude.json.tmp.*"))
    ]
    logs = sorted((home / ".claude").glob("*.log"))
    old = sorted(p for p in (home / ".config" / "claude").glob("*") if p.is_file())
    return [
        _sizes(
            "command logs",
            logs,
            "none in ~/.claude",
            "Hooks of every Claude account may write there, work ones too",
        ),
        _sizes(
            "old login",
            old,
            "nothing in ~/.config/claude",
            "Claude now keeps its login elsewhere",
        ),
        _sizes(
            "state copies",
            copies,
            "no .claude.json.tmp files",
            "Claude left them behind when it was stopped while saving",
        ),
    ]
