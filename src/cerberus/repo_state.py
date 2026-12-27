"""What git says about the folder a session was in.

Git is only read, with nothing that would let the repository's own settings run
a program, and nothing that uses the network.
"""

import os
import secrets
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from cerberus.adapters.query import UsageError, run_tool
from cerberus.output import one_line
from cerberus.redact import read_length, shorten
from cerberus.repo_place import ELSEWHERE, NotItsOwn, check_repository

_MAX_CHANGED = 25
_MAX_COMMITS = 8
_MAX_NAME = 200  # of a branch
_MAX_PATH = 200
_MAX_SUBJECT = 120
_MAX_OUTPUT = 8 * 1024 * 1024  # bytes of one command
_MAX_STATUS = 64 * 1024 * 1024  # which has a line for each change
_MAX_HEADERS = 10  # of the status, which has at most five

_NOT_INSTALLED = "git is not installed"
_TOO_SLOW = "git did not answer in time"
_REFUSED = "git refused the folder"
_FAILED = "git could not read the repository"

_NO_SETTING = "git exited with status 1"  # as run_tool says what git config means
_READ_ONLY = (
    "--no-optional-locks",
    *("-c", "core.fsmonitor=false"),
    *("-c", "core.hooksPath=/dev/null"),
    # A folder can hold the files of one without a .git that shows it.
    *("-c", "safe.bareRepository=explicit"),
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

    reason: str  # one of the fixed texts above or in repo_place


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
    try:
        files = root and check_repository(root, partial(_settings, git), deadline)
        used = git(_environment(), "rev-parse", "--absolute-git-dir")
        found = git(_environment(), "rev-parse", "--show-toplevel")
    except NotItsOwn as error:
        return Unreadable(str(error))
    except UsageError:
        if time.monotonic() >= deadline:
            raise
        return Unreadable(_REFUSED) if root else None
    # A setting can name any folder, whose files git would then list.
    if (files, root) != (_real(used), _real(found)):
        return Unreadable(ELSEWHERE)
    filters = _without_filters(git(_environment(), "config", "--list", "-z"))
    return _read_state(partial(git, _environment() | filters))


def _real(printed: bytes) -> str:
    return os.path.realpath(os.fsdecode(printed.removesuffix(b"\n")))


def _repository_folder(folder: str) -> str | None:
    """The nearest folder, from this one up, that holds a .git."""
    for candidate in (Path(folder), *Path(folder).parents):
        if os.path.lexists(candidate / ".git"):
            return str(candidate)
    return None


def _settings(git: _Git, files: str, name: str, setting: str) -> list[str]:
    """The values in one file, without those that it includes. Raises UsageError."""
    # In no repository, so that git takes nothing from one that is not checked yet.
    env = _environment() | {"GIT_DIR": os.devnull}
    file = os.path.join(files, name)
    try:
        found = git(env, "config", "--file", file, "-z", "--get-all", setting)
    except UsageError as error:
        if str(error) != _NO_SETTING:
            raise
        return []
    return [os.fsdecode(each) for each in found.split(b"\0")[:-1]]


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
