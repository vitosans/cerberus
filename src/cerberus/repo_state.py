"""What git says about the folder a session was in.

Git is only read, with nothing that would let the repository's own settings run
a program, and nothing that uses the network.
"""

import os
import secrets
import shutil
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from cerberus.adapters.query import UsageError, run_tool
from cerberus.output import one_line
from cerberus.redact import read_length, shorten

_MAX_CHANGED = 25
_MAX_COMMITS = 8
_MAX_NAME = 200  # of a branch
_MAX_PATH = 200
_MAX_SUBJECT = 120
_MAX_OUTPUT = 8 * 1024 * 1024  # bytes of one command
_MAX_STATUS = 64 * 1024 * 1024  # which has a line for each change
_MAX_POINTER = 64 * 1024  # bytes of a file that only names a folder
_MAX_HEADERS = 10  # of the status, which has at most five

_NOT_INSTALLED = "git is not installed"
_TOO_SLOW = "git did not answer in time"
_REFUSED = "git refused the folder"
_ELSEWHERE = "the repository's files are elsewhere"
_FAILED = "git could not read the repository"

_READ_ONLY = (
    "--no-optional-locks",
    *("-c", "core.fsmonitor=false"),
    *("-c", "core.hooksPath=/dev/null"),
)
# The options override settings that would hide something or run a program:
# git runs in a submodule to see its changes, and gpg to show a signature.
_STATUS = (
    *("status", "--porcelain=v2", "--branch", "-z", "--no-renames"),
    *("--untracked-files=normal", "--ignore-submodules=dirty"),
)
# Git cuts a subject to more than is read of it, and fills up a shorter one.
_LOG = (
    *("log", f"-{_MAX_COMMITS}", "-z", "--abbrev=7"),
    f"--format=%h%x09%<({read_length(_MAX_SUBJECT) + 100},trunc)%s",
    *("--no-show-signature", "--encoding=UTF-8"),
)
# Other GIT_ variables can point to another repository or write a trace.
_KEPT_VARIABLES = {
    "GIT_CEILING_DIRECTORIES",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_CONFIG_SYSTEM",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_EXEC_PATH",
}
# How many fields stand before the path: of a change, and of a conflict.
_FIELDS_BEFORE_PATH = {b"1": 8, b"u": 10}

_Git = Callable[..., bytes]


@dataclass(frozen=True)
class RepoState:
    """Its texts are redacted, cut and one line each, but still untrusted."""

    branch: str | None  # None when detached
    upstream: str | None
    ahead: int | None  # None without an upstream, or if that is gone
    behind: int | None
    changed: tuple[str, ...]  # "M path" lines, at most 25
    more_changed: int  # how many more there are
    commits: tuple[str, ...]  # "abc1234 subject", the last 8


@dataclass(frozen=True)
class Unreadable:
    """There may be a repository, but it could not be read."""

    reason: str  # one of the fixed texts above


def repo_state(cwd: Path, timeout: float = 5.0) -> RepoState | Unreadable | None:
    """None if cwd is in no git repository with files. Never raises."""
    if not os.path.isdir(cwd):
        return None
    if shutil.which("git") is None:
        return Unreadable(_NOT_INSTALLED)
    deadline = time.monotonic() + timeout
    try:
        return _read(os.path.realpath(cwd), deadline)
    except (UsageError, OSError, ValueError, LookupError, RuntimeError):
        return Unreadable(_TOO_SLOW if time.monotonic() >= deadline else _FAILED)


def _read(folder: str, deadline: float) -> RepoState | Unreadable | None:
    git = partial(_run_git, folder, deadline)
    root = _repository_folder(folder)
    # Before git runs in it, as that can itself write in the repository it finds.
    if root and not _is_own_repository(root, partial(_run_git, root, deadline)):
        return Unreadable(_ELSEWHERE)
    try:
        found = git(_environment(), "rev-parse", "--show-toplevel")
    except UsageError:
        if time.monotonic() >= deadline:
            raise
        return Unreadable(_REFUSED) if root else None
    # A setting can name any folder, whose files git would then list.
    if root != os.path.realpath(os.fsdecode(found.removesuffix(b"\n"))):
        return Unreadable(_ELSEWHERE)
    filters = _without_filters(git(_environment(), "config", "--list", "-z"))
    return _read_state(partial(git, _environment() | filters))


def _repository_folder(folder: str) -> str | None:
    """The nearest folder, from this one up, that holds a .git."""
    for candidate in (Path(folder), *Path(folder).parents):
        if os.path.lexists(candidate / ".git"):
            return str(candidate)
    return None


def _named_folder(file: str, base: str, start: bytes = b"") -> str | None:
    """The folder that one of git's files names, from the base, as git reads it. None
    if it does not begin with the start. Raises OSError or ValueError."""
    if not stat.S_ISREG(os.stat(file).st_mode):
        raise ValueError("not a file")
    with open(file, "rb") as opened:
        content = opened.read(_MAX_POINTER + 1)
    if not content.startswith(start):
        return None
    name = content.removeprefix(start).rstrip(b"\r\n")
    if not name or b"\0" in name or len(content) > _MAX_POINTER:
        raise ValueError("no path")
    return os.path.realpath(os.path.join(base, os.fsdecode(name)))


def _is_own_repository(root: str, git: _Git) -> bool:
    """Whether the .git in the folder is a repository of its own, or belongs to one
    elsewhere that says so itself: as a worktree or a submodule of it.

    Anyone can write a .git that names another repository, whose files and history
    git would then show as those of this folder.
    """
    dot_git = os.path.join(root, ".git")
    try:
        files = dot_git
        if not os.path.isdir(dot_git):
            files = _named_folder(dot_git, root, b"gitdir: ")
            if files is None:
                return True  # git does not take it either
        files = os.path.realpath(files)
        shared = files
        if os.path.lexists(common := os.path.join(files, "commondir")):
            shared = _named_folder(common, files)
        if all(Path(each).is_relative_to(root) for each in (files, shared)):
            return True
        if os.path.dirname(files) == os.path.join(shared, "worktrees"):
            # Not what a link leads to, which would be the worktree's own .git.
            return _named_folder(os.path.join(files, "gitdir"), files) == dot_git
        return files == shared and _is_submodule(files, root, git)
    except (OSError, ValueError):
        return False


def _is_submodule(files: str, root: str, git: _Git) -> bool:
    """Whether the settings among these files name the folder as theirs."""
    # Named here, so that git does not look for it by the .git in the folder.
    env = _environment() | {"GIT_DIR": files}
    for name in ("config", "config.worktree"):
        settings = os.path.join(files, name)
        try:
            found = git(env, "config", "--file", settings, "-z", "core.worktree")
        except UsageError:  # there is none
            continue
        place = os.fsdecode(found.removesuffix(b"\0"))
        return os.path.realpath(os.path.join(files, place)) == root
    return False


def _environment() -> dict[str, str]:
    kept = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("GIT_") or name in _KEPT_VARIABLES
    }
    return kept | {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PAGER": "cat",
        # What a partial clone lacks stays missing. A git before 2.44 does not
        # know the first, but may then use no protocol to fetch it. Any name that
        # a repository can guess, even an empty one, it could make an alias of.
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": secrets.token_hex(16),
        "LC_ALL": "C",
    }


def _run_git(
    folder: str,
    deadline: float,
    env: dict[str, str],
    *args: str,
    most_output: int = _MAX_OUTPUT,
) -> bytes:
    left = deadline - time.monotonic()
    if left <= 0:
        raise UsageError("timed out")
    return run_tool(("git", *_READ_ONLY, "-C", folder, *args), env, left, most_output)


def _without_filters(config: bytes) -> dict[str, str]:
    """Variables that turn off the configured filters.

    Those are programs that git status would run on changed files.
    """
    keys = {os.fsdecode(entry.partition(b"\n")[0]) for entry in config.split(b"\0")}
    names = {key.rpartition(".")[0] for key in keys if key.startswith("filter.")}
    settings = [
        (f"{name}.{setting}", value)
        for name in sorted(names)
        for setting, value in (("clean", ""), ("process", ""), ("required", "false"))
    ]
    variables = {"GIT_CONFIG_COUNT": str(len(settings))}
    for number, (key, value) in enumerate(settings):
        variables[f"GIT_CONFIG_KEY_{number}"] = key
        variables[f"GIT_CONFIG_VALUE_{number}"] = value
    return variables


def _read_state(git: _Git) -> RepoState:
    status = git(*_STATUS, most_output=_MAX_STATUS)
    # The rest stays unread. It is only counted: a NUL ends each entry.
    entries = status.split(b"\0", _MAX_HEADERS + _MAX_CHANGED)[:-1]
    headers = dict(
        entry.removeprefix(b"# branch.").split(b" ", 1)
        for entry in entries
        if entry.startswith(b"# branch.")
    )
    changes = [entry for entry in entries if not entry.startswith(b"#")]
    all_changes = status.count(b"\0") - (len(entries) - len(changes))
    ahead, behind = _counts(headers.get(b"ab"))
    branch, upstream = headers[b"head"], headers.get(b"upstream")
    return RepoState(
        branch=None if branch == b"(detached)" else _safe(branch, _MAX_NAME),
        upstream=_safe(upstream, _MAX_NAME) if upstream else None,
        ahead=ahead,
        behind=behind,
        changed=tuple(_change(entry) for entry in changes[:_MAX_CHANGED]),
        more_changed=max(0, all_changes - _MAX_CHANGED),
        commits=() if headers[b"oid"] == b"(initial)" else _commits(git(*_LOG)),
    )


def _counts(ahead_behind: bytes | None) -> tuple[int | None, int | None]:
    """From "+2 -1"."""
    if ahead_behind is None:
        return None, None
    ahead, behind = ahead_behind.split()
    return abs(int(ahead)), abs(int(behind))


def _change(entry: bytes) -> str:
    """The path after a letter for its change. Two letters are a conflict, or a
    file that was changed in another way since it was staged."""
    kind = entry[:1]
    *fields, path = entry.split(b" ", _FIELDS_BEFORE_PATH.get(kind, 1))
    letters = fields[1].decode().replace(".", "") if len(fields) > 1 else kind.decode()
    if kind == b"1" and len(set(letters)) == 1:
        letters = letters[0]
    return f"{letters} {_safe(path, _MAX_PATH, path=True)}"


def _commits(log: bytes) -> tuple[str, ...]:
    commits = (entry.partition(b"\t") for entry in log.split(b"\0") if entry)
    return tuple(
        f"{name.decode()} {_safe(subject.rstrip(), _MAX_SUBJECT)}".rstrip()
        for name, _, subject in commits
    )


def _safe(raw: bytes, limit: int, path: bool = False) -> str:
    return one_line(shorten(raw.decode("utf-8", "replace"), limit, path=path).text)
