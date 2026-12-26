"""agy (Antigravity): what its conversation list and transcripts say.

Neither names the account, so nothing here can tell who is signed in. The login
file is never looked at, and nothing is written in agy's folder. Its database is
only ever copied, never opened, so that agy does not meet a lock of ours.
"""

import errno
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote

from cerberus.adapters.base import (
    Transcript,
    build_env,
    folder_entries,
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

_COPY_TRIES = 2
# The database, and what SQLite needs beside it to see exactly what is committed.
_DATABASE_PARTS = ("", "-wal", "-journal")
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


def _copy_unchanged(files: list[Path], folder: Path) -> bool:
    """Copy the files that exist. False if any of them changed meanwhile."""
    before = [_version(file) for file in files]
    try:
        for file, version in zip(files, before, strict=True):
            if version is not None:
                shutil.copyfile(file, folder / file.name)
    except FileNotFoundError:
        return False  # it was there a moment ago
    return [_version(file) for file in files] == before


@contextmanager
def _copied(database: Path) -> Iterator[Path]:
    """A private copy of the database, removed afterwards.

    Raises OSError if it cannot be copied, or keeps changing.
    """
    source = Path(os.path.realpath(database))  # where SQLite puts the other parts
    source.stat()  # without a database there is nothing to make a folder for
    files = [source.with_name(source.name + end) for end in _DATABASE_PARTS]
    with tempfile.TemporaryDirectory(prefix="agy-", dir=state_folder()) as folder:
        for attempt in range(_COPY_TRIES):
            target = Path(folder, str(attempt))
            target.mkdir(mode=0o700)
            if _copy_unchanged(files, target):
                yield target / source.name
                return
    raise OSError(errno.EBUSY, "keeps changing", str(database))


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


def _conversations(home: Path, conversation: str | None = None) -> list[Conversation]:
    """The listed conversations, or one of them.

    Empty if the database is missing, keeps changing or is not understood.
    """
    where, values = "", ()
    if conversation is not None:
        where, values = " WHERE conversation_id = ?", (conversation,)
    try:
        with (
            _copied(home / "conversation_summaries.db") as copy,
            closing(sqlite3.connect(copy)) as database,
        ):
            database.text_factory = lambda text: text.decode("utf-8", "replace")
            rows = database.execute(_QUERY + where, values).fetchall()
    except (OSError, sqlite3.Error):
        return []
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


def _items(holder: object, key: str) -> list[dict]:
    """The objects in holder[key], if there are any."""
    found = holder.get(key) if isinstance(holder, dict) else None
    if not isinstance(found, list):
        return []
    return [item for item in found if isinstance(item, dict)]


def _window(group: object, bucket: dict) -> Window | None:
    left, kind = number(bucket.get("remaining_fraction")), bucket.get("window")
    if left is None or not isinstance(kind, str):
        return None
    name = f"{group} {kind}" if isinstance(group, str) else kind
    reset = _timestamp(bucket.get("reset_time"))
    resets = None if reset is None else reset_text(reset)
    return Window(name, percent(round(left * 100, 6)), resets, reset)


def parse_agy(payload: dict) -> tuple[Window, ...]:
    """The limits in what `agy usage --json` printed."""
    command = payload.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    windows = (
        _window(group.get("name"), bucket)
        for group in _items(data, "groups")
        for bucket in _items(group, "buckets")
    )
    return tuple(window for window in windows if window)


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
        return ("--conversation", session_id)

    def conversations(
        self, account: Account, cwd: Path | None
    ) -> dict[Path, Conversation]:
        """The rows by transcript, from one look at the database.

        Raises OSError if the folder of conversations cannot be listed.
        """
        folder_entries(account.home / "brain")
        wanted = None if cwd is None else resolved(cwd)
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
