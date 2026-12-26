"""Codex: who made the sessions, and what their files say.

Only session files are looked at, never the login file, and nothing is written.
"""

import os
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from cerberus.adapters.base import (
    FirstMessage,
    fallback_title,
    folder_entries,
    is_typed,
    parse_record,
    resolved,
    succeeds,
    text_value,
)
from cerberus.models import Account, Session, Tool, Usage

_DATE_FOLDERS = 3  # year, month, day


def _payload(record: dict | None, kind: str) -> dict:
    """The payload of a record of this kind, otherwise nothing."""
    payload = record.get("payload") if record and record.get("type") == kind else None
    return payload if isinstance(payload, dict) else {}


def _first_meta(path: Path) -> dict:
    """The session's own metadata, which is always its first record."""
    try:
        with open(path, "rb") as file:
            return _payload(parse_record(file.readline()), "session_meta")
    except OSError:
        return {}


def _modified(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0


def _kinds(payload: dict) -> list | None:
    """What each content item is, where Codex recorded it."""
    metadata = payload.get("internal_chat_message_metadata_passthrough")
    kinds = metadata.get("content_item_kinds") if isinstance(metadata, dict) else None
    return kinds if isinstance(kinds, list) else None


def _user_text(payload: dict) -> str | None:
    """What the person typed, without AGENTS.md and injected context."""
    content = payload.get("content")
    if not isinstance(content, list):
        return None
    texts = [item.get("text") if isinstance(item, dict) else None for item in content]
    kinds = _kinds(payload)
    if kinds is None:
        typed = [
            text
            for text in texts
            if is_typed(text) and not text.lstrip().startswith("# AGENTS.md")
        ]
    else:
        typed = [
            text
            for text, kind in zip(texts, kinds, strict=False)
            if kind == "user.text" and isinstance(text, str)
        ]
    return "\n".join(typed) or None


@dataclass
class _Found:
    """What has been gathered from a session file after its first record."""

    first: FirstMessage = field(default_factory=FirstMessage)
    owners: dict[str, None] = field(default_factory=dict)  # an ordered set

    def wants(self, line: bytes) -> bool:
        """Whether the line is worth parsing: files can be large."""
        if b'"session_meta"' in line:
            return True
        return self.first.text is None and b'"user"' in line

    def take(self, record: dict) -> None:
        # A session that continues another holds that one's metadata too, and
        # with it content of that one's owner.
        if owner := text_value(
            _payload(record, "session_meta").get("creator_account_id")
        ):
            self.owners[owner] = None
        message = _payload(record, "response_item")
        if message.get("type") == "message" and message.get("role") == "user":
            self.first.take(message.get("content"), _user_text(message))


def _scan(meta: dict, lines: Iterator[bytes]) -> _Found:
    found = _Found()
    found.take({"type": "session_meta", "payload": meta})
    for line in lines:
        if found.wants(line) and (record := parse_record(line)):
            found.take(record)
    return found


class CodexAdapter:
    tool = Tool.CODEX
    binary = "codex"
    scrub = ("CODEX_HOME", "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL")

    def env(self, account: Account) -> dict[str, str]:
        if account.home == Path.home() / ".codex":
            return {}
        return {"CODEX_HOME": str(account.home)}

    def identity(self, account: Account) -> str | None:
        """Who made the newest session that says so: no other file may be read."""
        try:
            paths = self.sessions(account, None)
        except OSError:
            return None
        for path in sorted(paths, key=_modified, reverse=True):
            if owner := text_value(_first_meta(path).get("creator_account_id")):
                return owner
        return None

    def signed_in(self, account: Account) -> bool:
        return succeeds(self, account, ("login", "status"))

    def login_args(self) -> tuple[str, ...]:
        return ("login",)

    def resume_args(self, session_id: str) -> tuple[str, ...]:
        return ("resume", session_id)

    def sessions(self, account: Account, cwd: Path | None) -> Iterable[Path]:
        """Raises OSError if a folder is there but cannot be listed."""
        folders = [account.home / "sessions"]
        for _ in range(_DATE_FOLDERS):
            folders = [
                Path(entry.path)
                for folder in folders
                for entry in folder_entries(folder)
                if entry.is_dir()
            ]
        paths = [
            Path(entry.path)
            for folder in folders
            for entry in folder_entries(folder)
            if entry.name.endswith(".jsonl")
        ]
        if cwd is None:
            return paths
        wanted = resolved(cwd)
        return [
            path
            for path in paths
            if (folder := text_value(_first_meta(path).get("cwd")))
            and resolved(folder) == wanted
        ]

    def read_session(self, path: Path) -> Session | None:
        """None if nobody typed anything in it, or it cannot be read or resumed."""
        try:
            with open(path, "rb") as file:
                stat = os.fstat(file.fileno())
                meta = _payload(parse_record(file.readline()), "session_meta")
                session_id = text_value(meta.get("id"))
                if session_id is None or meta.get("source") == "exec":
                    return None
                found = _scan(meta, file)
        except OSError:
            return None
        if found.first.text is None:
            return None
        cwd = text_value(meta.get("cwd"))
        return Session(
            id=session_id,
            tool=self.tool,
            path=path,
            cwd=Path(cwd) if cwd else None,
            title=fallback_title(found.first.text) or session_id,
            updated=stat.st_mtime,
            size=stat.st_size,
            owners=tuple(found.owners),
            marker=found.first.marker,
        )

    def usage(self, account: Account) -> Usage:
        raise NotImplementedError("Codex usage is not read yet")
