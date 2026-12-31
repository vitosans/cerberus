"""agy (Antigravity): what its conversation list and transcripts say.

Neither names the account, so nothing here can tell who is signed in. The login
file is never looked at, and nothing is written in agy's folder. Its database is
only ever copied, never opened, so that agy does not meet a lock of ours.
"""

import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote

from cerberus.adapters.base import (
    Part,
    Transcript,
    build_env,
    check_session_id,
    folder_entries,
    only_untyped,
    parse_record,
    resolved,
    succeeds,
    title_line,
    usage_between_identities,
)
from cerberus.adapters.query import (
    USAGE_TIMEOUT,
    UsageError,
    number,
    percent,
    reset_text,
    run_tool,
    state_folder,
)
from cerberus.models import Account, Session, Tool, Usage, Window

_COPY_PAUSES = (0.0, 0.05, 0.15)  # seconds before each try
_MOST_COPIED = 256 * 1024 * 1024  # bytes
_COPY_PREFIX = "agy-"
_COPY_STALE = 3600  # seconds after which a copy was left by a Cerberus that died
# The database, and what SQLite needs beside it to see exactly what is committed.
_DATABASE_PARTS = ("", "-wal", "-journal")
# Of the disk and the copy on it, which say nothing about agy's format.
_OUR_TROUBLE = (sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN)
_QUERY = (
    "SELECT conversation_id, title, last_modified_time, workspace_uris"
    " FROM conversation_summaries"
)
_ID = re.compile(r"\w[\w-]*")
_REQUEST = re.compile(r"<USER_REQUEST>(.*?)(?:</USER_REQUEST>|\Z)", re.DOTALL)


def _transcript(home: Path, conversation: str) -> Path:
    logs = home / "brain" / conversation / ".system_generated" / "logs"
    return logs / "transcript.jsonl"


def _version(path: Path) -> tuple[int, int, int] | None:
    """What changes when the file does. None if there is none."""
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns


def _copy_file(source: Path, target: Path) -> None:
    """To a new file that only its owner can read."""
    with (
        open(source, "rb") as reader,
        open(target, "xb", opener=lambda name, how: os.open(name, how, 0o600)) as file,
    ):
        shutil.copyfileobj(reader, file)


def _copy_unchanged(files: list[Path], folder: Path) -> bool:
    """Copy the files that exist. False if any of them changed meanwhile."""
    before = [_version(file) for file in files]
    if sum(version[1] for version in before if version) > _MOST_COPIED:
        raise OSError("agy's list is too large to read")
    try:
        for file, version in zip(files, before, strict=True):
            if version is not None:
                _copy_file(file, folder / file.name)
    except FileNotFoundError:
        return False  # it was there a moment ago
    return [_version(file) for file in files] == before


def remove_stale_copies() -> None:
    """Those of a Cerberus that was killed while it read one."""
    limit = time.time() - _COPY_STALE
    try:
        entries = folder_entries(state_folder())
    except OSError:
        return
    for entry in entries:
        with suppress(OSError):  # such as one that another Cerberus removes now
            if (
                entry.name.startswith(_COPY_PREFIX)
                and entry.is_dir(follow_symlinks=False)
                and entry.stat(follow_symlinks=False).st_mtime < limit
            ):
                shutil.rmtree(entry.path)


@contextmanager
def _copied(database: Path) -> Iterator[Path]:
    """A private copy of the database, removed afterwards.

    Raises OSError if it cannot be copied, is too large or keeps changing.
    """
    source = Path(os.path.realpath(database))  # where SQLite puts the other parts
    files = [source.with_name(source.name + end) for end in _DATABASE_PARTS]
    folder = tempfile.TemporaryDirectory(prefix=_COPY_PREFIX, dir=state_folder())
    with folder as name:
        for attempt, pause in enumerate(_COPY_PAUSES):
            time.sleep(pause)
            target = Path(name, str(attempt))
            target.mkdir(mode=0o700)
            if _copy_unchanged(files, target):
                yield target / source.name
                return
    raise OSError("agy keeps writing to its list: try again")


def has_transcripts(account: Account) -> bool:
    """Whether agy keeps conversations here, whatever its list of them says."""
    return any(account.home.glob(str(_transcript(Path(), "*"))))


def _timestamp(value: object) -> float | None:
    """The time in seconds. agy writes nanoseconds, which Python cannot parse."""
    if not isinstance(value, str):
        return None
    try:
        time = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", value))
    except ValueError:
        return None
    return (time if time.tzinfo else time.replace(tzinfo=UTC)).timestamp()


def _folders(uris: object) -> list[str]:
    """The folders in a JSON list of file:// URIs, leaving out anything else."""
    try:
        found = json.loads(uris) if isinstance(uris, str) else None
    except (ValueError, RecursionError):
        return []
    return [
        unquote(uri.removeprefix("file://"))
        for uri in (found if isinstance(found, list) else [])
        if isinstance(uri, str) and uri.startswith("file:///")
    ]


@dataclass(frozen=True)
class Conversation:
    """A row of agy's conversation list."""

    id: str
    title: str = ""
    updated: float | None = None
    folders: tuple[str, ...] = ()


def _rows(database: Path, where: str, values: tuple) -> list[tuple]:
    """Empty if the database is missing or not understood.

    Raises OSError, with a short reason, if it cannot be read now.
    """
    try:
        database.stat()
    except FileNotFoundError:
        return []
    try:
        with (
            _copied(database) as copy,
            closing(sqlite3.connect(copy)) as connection,
        ):
            connection.text_factory = lambda text: text.decode("utf-8", "replace")
            return connection.execute(_QUERY + where, values).fetchall()
    except OSError as error:
        reason = error.strerror and f"cannot copy agy's list: {error.strerror}"
        raise OSError(reason or str(error)) from error
    except sqlite3.Error as error:
        # The low byte is the kind of error, the rest says more about it.
        if getattr(error, "sqlite_errorcode", 0) & 0xFF in _OUR_TROUBLE:
            raise OSError("cannot read the copy of agy's list") from error
        return []


def _conversations(home: Path, conversation: str | None = None) -> list[Conversation]:
    """The listed conversations, or one of them. Fails like _rows."""
    where, values = "", ()
    if conversation is not None:
        where, values = " WHERE conversation_id = ?", (conversation,)
    rows = _rows(home / "conversation_summaries.db", where, values)
    return [
        Conversation(
            found,
            title_line(title) if isinstance(title, str) else "",
            _timestamp(modified),
            tuple(_folders(uris)),
        )
        for found, title, modified, uris in rows
        if isinstance(found, str) and _ID.fullmatch(found)
    ]


def _typed(content: object) -> str | None:
    """What the person typed, without the tags agy puts around it."""
    if not isinstance(content, str):
        return None
    wrapped = _REQUEST.search(content)
    return wrapped[1] if wrapped else content


def _list_of_dicts(holder: object, key: str) -> list[dict] | None:
    """The objects in holder[key], or None if malformed."""
    found = holder.get(key) if isinstance(holder, dict) else None
    if not isinstance(found, list) or not all(isinstance(i, dict) for i in found):
        return None
    return found


def _window(group: object, bucket: dict) -> Window | None:
    left, kind = number(bucket.get("remaining_fraction")), bucket.get("window")
    if left is None or not isinstance(kind, str):
        return None
    name = f"{group} {kind}" if isinstance(group, str) else kind
    reset = _timestamp(bucket.get("reset_time"))
    resets = None if reset is None else reset_text(reset)
    return Window(name, percent(round(left * 100, 6)), resets, reset)


def parse_agy(payload: dict) -> tuple[Window, ...]:
    """The limits in what `agy usage --json` printed.

    One unreadable group or bucket spoils the answer, as it could be the tightest.
    """
    command = payload.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    groups = _list_of_dicts(data, "groups")
    if groups is None:
        return ()
    windows = []
    for group in groups:
        buckets = _list_of_dicts(group, "buckets")
        if buckets is None:
            return ()
        for bucket in buckets:
            window = _window(group.get("name"), bucket)
            if window is None:
                return ()
            windows.append(window)
    return tuple(windows)


def _part(record: dict) -> Part | None:
    kind = record.get("type")
    if kind == "USER_INPUT":
        return Part.QUESTION if isinstance(record.get("content"), str) else None
    return Part.ANSWER if kind == "PLANNER_RESPONSE" else None


class _AgyTranscript(Transcript):
    user_tag = b'"USER_INPUT"'

    def take(self, record: dict) -> None:
        if record.get("type") == "USER_INPUT":
            content = record.get("content")
            self.first.take(content, _typed(content))


class AgyAdapter:
    tool = Tool.AGY
    binary = "agy"
    slow_identity = False
    has_identity = False
    shell_refusal = "agy has no setting for its shell that Cerberus knows"
    scrub = ("GEMINI_API_KEY", "GOOGLE_API_KEY")

    def env(self, account: Account) -> dict[str, str]:
        return {}

    def identity(self, account: Account) -> str | None:
        return None

    def signed_in(self, account: Account) -> bool:
        return succeeds(self, account, ("login", "--status"))

    def login_args(self) -> tuple[str, ...]:
        return ("login",)

    def resume_args(self, session_id: str) -> tuple[str, ...]:
        return ("--conversation", check_session_id(session_id))

    def prompt_args(self, prompt: str, before: Sequence[str]) -> tuple[str, ...]:
        """One argument after -i. Raises ValueError if either could be misread."""
        if "--" in before:
            raise ValueError("agy would not read -i as an option after a --")
        if prompt.startswith("-"):
            raise ValueError("the prompt could be read as an option")
        return ("-i", prompt)

    def write_args(self) -> None:
        return None

    def conversations(
        self, account: Account, cwd: Path | None
    ) -> dict[Path, Conversation]:
        """The rows by transcript, from one look at the database.

        Raises OSError if the folder of conversations, or agy's list of them,
        cannot be read now.
        """
        folder_entries(account.home / "brain")
        wanted = None if cwd is None else resolved(cwd)
        if cwd is not None and wanted is None:
            return {}
        return {
            _transcript(account.home, row.id): row
            for row in _conversations(account.home)
            if cwd is None or wanted in map(resolved, row.folders)
        }

    def sessions(self, account: Account, cwd: Path | None) -> Iterable[Path]:
        """Raises OSError if the folder of conversations cannot be listed."""
        return list(self.conversations(account, cwd))

    def read_session(
        self, path: Path, row: Conversation | None = None
    ) -> Session | None:
        """None if nobody typed anything in it. Raises OSError if unreadable.

        Without its row, the row is looked up.
        """
        transcript = _AgyTranscript()
        transcript.read(path)
        conversation, home = path.parents[2].name, path.parents[4]
        if row is None:
            rows = _conversations(home, conversation)
            row = rows[0] if rows else Conversation(conversation)
        transcript.title = row.title
        transcript.cwd = Path(row.folders[0]) if row.folders else None
        session = transcript.session(self.tool, path, conversation)
        if session is None or row.updated is None:
            return session
        return replace(session, updated=row.updated)

    def is_untyped(self, path: Path) -> bool:
        return only_untyped(path, _part)

    def usage(self, account: Account, timeout: float = USAGE_TIMEOUT) -> Usage:
        env, _ = build_env(self, account, os.environ)
        try:
            output = run_tool((self.binary, "usage", "--json"), env, timeout)
            answer = parse_record(output)
            if answer is None:
                raise UsageError("could not read agy's answer")
            windows = parse_agy(answer)
            if not windows:
                raise UsageError("no limits in agy's answer")
        except UsageError as error:
            return Usage(error=str(error))
        return Usage(windows, measured_at=time.time())

    def usage_and_identity(
        self, account: Account, timeout: float = USAGE_TIMEOUT
    ) -> tuple[Usage, str | None]:
        return usage_between_identities(self, account, timeout)
