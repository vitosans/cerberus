"""agy (Antigravity): what its conversation list and transcripts say.

Neither names the account, so nothing here can tell who is signed in. The login
file is never looked at, and nothing is written.
"""

import json
import os
import re
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, unquote

from cerberus.adapters.base import (
    FirstMessage,
    fallback_title,
    folder_entries,
    parse_record,
    resolved,
    succeeds,
    title_line,
)
from cerberus.models import Account, Session, Tool, Usage

_LOCK_WAIT = 1.0  # seconds
_COLUMNS = ("conversation_id", "title", "last_modified_time", "workspace_uris")
_ID = re.compile(r"\w[\w-]*")
_REQUEST = re.compile(r"\s*<USER_REQUEST>(.*?)(?:</USER_REQUEST>|\Z)", re.DOTALL)
_WAL_FORMAT = 2


def _transcript(home: Path, conversation: str) -> Path:
    logs = home / "brain" / conversation / ".system_generated" / "logs"
    return logs / "transcript.jsonl"


def _database_uri(path: Path) -> str:
    """A read-only address that leaves no files beside the database.

    Even a read-only reader creates -wal and -shm files for a database in
    write-ahead mode that nobody has open. Without a -wal file the database is
    complete by itself, so it can be read as a file that does not change.
    """
    with open(path, "rb") as file:
        header = file.read(20)
    path = Path(os.path.realpath(path))  # where SQLite puts the -wal file
    idle = not path.with_name(f"{path.name}-wal").exists()
    unchanging = header[19:20] == bytes([_WAL_FORMAT]) and idle
    return f"file:{quote(str(path))}?mode=ro" + "&immutable=1" * unchanging


def _table(database: sqlite3.Connection) -> str | None:
    """The table with the columns needed, quoted for use in a query."""
    marks = ", ".join("?" * len(_COLUMNS))
    found = database.execute(
        "SELECT m.name FROM sqlite_master m JOIN pragma_table_info(m.name) c"
        f" WHERE m.type = 'table' AND c.name IN ({marks})"
        " GROUP BY m.name HAVING count(*) = ?",
        (*_COLUMNS, len(_COLUMNS)),
    ).fetchone()
    return '"' + found[0].replace('"', '""') + '"' if found else None


def _rows(home: Path, conversation: str | None = None) -> list[tuple]:
    """The listed conversations, or one of them, with _COLUMNS as values.

    Empty if the database is missing, locked or not understood.
    """
    where, values = ("", ())
    if conversation is not None:
        where, values = (" WHERE conversation_id = ?", (conversation,))
    try:
        uri = _database_uri(home / "conversation_summaries.db")
        with closing(sqlite3.connect(uri, uri=True, timeout=_LOCK_WAIT)) as database:
            database.text_factory = lambda text: text.decode("utf-8", "replace")
            table = _table(database)
            if table is None:
                return []
            query = f"SELECT {', '.join(_COLUMNS)} FROM {table}{where}"
            rows = database.execute(query, values).fetchall()
    except (OSError, sqlite3.Error):
        return []
    return [row for row in rows if isinstance(row[0], str) and _ID.fullmatch(row[0])]


def _timestamp(value: object) -> float | None:
    """The time in seconds. agy writes nanoseconds, which Python cannot parse."""
    if not isinstance(value, str):
        return None
    try:
        time = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", value))
    except ValueError:
        return None
    return (time if time.tzinfo else time.replace(tzinfo=UTC)).timestamp()


def modified_times(account: Account) -> dict[Path, float | None]:
    """When each conversation last changed, by the path of its transcript."""
    return {
        _transcript(account.home, conversation): _timestamp(modified)
        for conversation, _, modified, _ in _rows(account.home)
    }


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


def _typed(content: object) -> str | None:
    """What the person typed, without the tags agy puts around and after it."""
    if not isinstance(content, str):
        return None
    wrapped = _REQUEST.match(content)
    return wrapped[1] if wrapped else content


def _first_message(lines: Iterator[bytes]) -> FirstMessage:
    first = FirstMessage()
    for line in lines:
        record = parse_record(line) if b'"USER_INPUT"' in line else None
        if record and record.get("type") == "USER_INPUT":
            content = record.get("content")
            first.take(content, _typed(content))
            if first.text is not None:
                break
    return first


class AgyAdapter:
    tool = Tool.AGY
    binary = "agy"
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

    def sessions(self, account: Account, cwd: Path | None) -> Iterable[Path]:
        """Raises OSError if the folder of conversations cannot be listed."""
        folder_entries(account.home / "brain")
        wanted = None if cwd is None else resolved(cwd)
        return [
            _transcript(account.home, conversation)
            for conversation, _, _, uris in _rows(account.home)
            if cwd is None or wanted in map(resolved, _folders(uris))
        ]

    def read_session(self, path: Path) -> Session | None:
        """None if nobody typed anything in it, or it cannot be read."""
        try:
            with open(path, "rb") as file:
                stat = os.fstat(file.fileno())
                first = _first_message(file)
        except OSError:
            return None
        if first.text is None:
            return None
        conversation, home = path.parents[2].name, path.parents[4]
        rows = _rows(home, conversation) or [(conversation, None, None, None)]
        _, title, modified, uris = rows[0]
        updated = _timestamp(modified)
        folders = _folders(uris)
        listed = title_line(title) if isinstance(title, str) else ""
        return Session(
            id=conversation,
            tool=self.tool,
            path=path,
            cwd=Path(folders[0]) if folders else None,
            title=listed or fallback_title(first.text) or conversation,
            updated=stat.st_mtime if updated is None else updated,
            size=stat.st_size,
            marker=first.marker,
        )

    def usage(self, account: Account) -> Usage:
        raise NotImplementedError("agy usage is not read yet")
