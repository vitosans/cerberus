"""Every account's sessions, and whether their content is work or personal."""

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

from cerberus.adapters import adapter_for
from cerberus.adapters.agy import AgyAdapter, Conversation
from cerberus.adapters.claude import prompt_history_ids, shares_folder_name
from cerberus.adapters.codex import is_exec
from cerberus.models import Account, Label, Session, Tool
from cerberus.policy import content_label
from cerberus.store import Store, StoreError, write_private

_CACHE_VERSION = 2


@dataclass(frozen=True)
class _Key:
    """What must be unchanged for a file not to be read again."""

    size: int
    mtime_ns: int
    modified: float | None = None  # agy only: its titles are in a database


@dataclass(frozen=True)
class _Entry:
    key: _Key
    session: Session | None


def _entry_to_json(entry: _Entry) -> dict:
    key, session = entry.key, entry.session
    return {
        "size": key.size,
        "mtime_ns": key.mtime_ns,
        "modified": key.modified,
        "session": session
        and {
            "id": session.id,
            "tool": session.tool.value,
            "cwd": None if session.cwd is None else str(session.cwd),
            "title": session.title,
            "updated": session.updated,
            "size": session.size,
            "owners": list(session.owners),
            "marker": session.marker and session.marker.value,
        },
    }


def _valid_session(raw: dict) -> bool:
    owners = raw["owners"]
    return (
        isinstance(raw["id"], str)
        and isinstance(raw["title"], str)
        and isinstance(raw["cwd"], str | None)
        and isinstance(raw["updated"], int | float)
        and isinstance(raw["size"], int)
        and isinstance(owners, list)
        and all(isinstance(owner, str) for owner in owners)
    )


def _session_from_json(path: str, raw: dict) -> Session:
    if not _valid_session(raw):
        raise ValueError("not a cached session")
    return Session(
        id=raw["id"],
        tool=Tool(raw["tool"]),
        path=Path(path),
        cwd=None if raw["cwd"] is None else Path(raw["cwd"]),
        title=raw["title"],
        updated=raw["updated"],
        size=raw["size"],
        owners=tuple(raw["owners"]),
        marker=None if raw["marker"] is None else Label(raw["marker"]),
    )


def _entry_from_json(path: str, raw: dict) -> _Entry | None:
    """None if the entry cannot be used, so that its file is read again."""
    try:
        session = raw["session"]
        return _Entry(
            _Key(raw["size"], raw["mtime_ns"], raw["modified"]),
            None if session is None else _session_from_json(path, session),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _load(path: Path) -> dict[str, _Entry]:
    """The cached entries. A cache that cannot be used counts as empty."""
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict) or data.get("version") != _CACHE_VERSION:
        return {}
    entries = data.get("entries")
    if not isinstance(entries, dict):
        return {}
    decoded = {name: _entry_from_json(name, raw) for name, raw in entries.items()}
    return {name: entry for name, entry in decoded.items() if entry}


def _gone(entries: dict[str, _Entry], account: Account) -> set[str]:
    """Cached files of this account that no longer exist."""
    return {
        name
        for name in entries
        if Path(name).is_relative_to(account.home) and not os.path.exists(name)
    }


def _files(account: Account, cwd: Path | None) -> dict[Path, Conversation | None]:
    """The account's session files, with agy's database row for each of its own."""
    adapter = adapter_for(account.tool)
    if isinstance(adapter, AgyAdapter):
        return dict(adapter.conversations(account, cwd))
    return dict.fromkeys(adapter.sessions(account, cwd))


def _key(path: Path, row: Conversation | None) -> _Key:
    stat = path.stat()
    return _Key(stat.st_size, stat.st_mtime_ns, row and row.updated)


def _read(tool: Tool, path: Path, row: Conversation | None) -> Session | None:
    adapter = adapter_for(tool)
    if isinstance(adapter, AgyAdapter):
        return adapter.read_session(path, row)
    return adapter.read_session(path)


def _is_elsewhere(session: Session, cwd: Path | None) -> bool:
    """Whether it is only listed because its folder's name collides with cwd's."""
    if cwd is None or session.tool is not Tool.CLAUDE:
        return False
    return shares_folder_name(session.cwd, cwd)


@dataclass(frozen=True)
class Tried:
    """What came of reading an account's newest sessions."""

    listed: int  # session files
    tried: int  # of those, without any that are no session or still written to
    readable: bool


class SessionIndex:
    """Reads sessions through a private cache. Labels are always worked out anew."""

    def __init__(self, store: Store):
        self._store = store
        self._cache_file = store.state_folder / "sessions.json"
        self._cache: dict[str, _Entry] | None = None
        self._histories: dict[Path, frozenset[str] | None] = {}

    def list(self, account: Account, cwd: Path | None = None) -> list[Session]:
        """Newest first. Raises OSError if the account's folder is unreadable."""
        files = _files(account, cwd)
        cached = _load(self._cache_file) if self._cache is None else self._cache
        entries = dict(cached)
        sessions = []
        for path, row in files.items():
            try:
                key = _key(path, row)
                entry = entries.get(str(path))
                if entry is None or entry.key != key:
                    entry = _Entry(key, _read(account.tool, path, row))
            except OSError:
                continue  # not cached, so it is tried again next time
            if row is None or row.updated is not None:
                entries[str(path)] = entry
            if entry.session and not _is_elsewhere(entry.session, cwd):
                sessions.append(entry.session)
        if cwd is None:
            for name in _gone(entries, account):
                del entries[name]
        if entries != cached:
            self._save(entries)
        self._cache = entries
        return sorted(sessions, key=lambda session: session.updated, reverse=True)

    def try_newest(self, account: Account, tries: int, settled: float) -> Tried:
        """Read the newest sessions, without the cache, until one can be read.

        Files that changed in the last settled seconds are left out, as one may
        be half written. Raises OSError if the account's folder is unreadable.
        """
        found = []
        for path, row in _files(account, None).items():
            try:
                changed = path.stat().st_mtime
            except OSError:
                changed = 0.0  # listed but not there, which reading it will show
            found.append((row and row.updated or changed, changed, path, row))
        found.sort(key=lambda each: each[0], reverse=True)
        tried, limit = 0, time.time() - settled
        for _, changed, path, row in found:
            if tried == tries:
                break
            if changed > limit:
                continue
            try:
                if account.tool is Tool.CODEX and is_exec(path):
                    continue
                readable = _read(account.tool, path, row) is not None
            except OSError:
                readable = False
            tried += 1
            if readable:
                return Tried(len(found), tried, True)
        return Tried(len(found), tried, False)

    def _save(self, entries: dict[str, _Entry]) -> None:
        raw = {name: _entry_to_json(entry) for name, entry in entries.items()}
        try:
            write_private(self._cache_file, {"version": _CACHE_VERSION, "entries": raw})
        except StoreError:
            # Only speed is lost: every file is read again next time.
            pass

    def _history(self, account: Account) -> frozenset[str] | None:
        """The sessions the account was prompted in, or None if unreadable."""
        if account.home not in self._histories:
            try:
                found = prompt_history_ids(account)
            except OSError:
                found = None
            self._histories[account.home] = found
        return self._histories[account.home]

    def _history_labels(self, session: Session) -> tuple[Label, ...]:
        labels = []
        for account in self._store.accounts().values():
            if account.tool is not Tool.CLAUDE:
                continue
            history = self._history(account)
            if history is None:
                labels.append(Label.UNKNOWN)
            elif session.id in history:
                labels.append(account.label)
        return tuple(labels)

    def evidence(self, session: Session, account: Account) -> tuple[Label, ...]:
        """Everything that says whose content it is. Its folder says nothing."""
        owners = tuple(
            # An empty ID is an owner record that names nobody.
            self._store.identity_label(session.tool, owner) if owner else Label.UNKNOWN
            for owner in session.owners
        )
        claude = session.tool is Tool.CLAUDE
        histories = self._history_labels(session) if claude else ()
        marker = (session.marker,) if session.marker else ()
        folder = (account.label,) if session.tool is Tool.AGY else ()
        return (*owners, *histories, *marker, *folder)

    def label(self, session: Session, account: Account) -> Label:
        return content_label(self.evidence(session, account))

    def latest_elsewhere(
        self, cwd: Path, account: Account, than: float
    ) -> tuple[Account, Session] | None:
        """The newest session in the folder on another account, if after than.

        Files the given account has too are not elsewhere: accounts of one tool
        can share a folder. Other accounts that cannot be read are skipped, but
        an unreadable folder of the given account raises OSError, as its files
        could then pass for someone else's.
        """
        accounts = self._store.accounts().values()
        others = [other for other in accounts if other.name != account.name]
        own = {os.path.realpath(path) for path in _files(account, cwd)}
        found = []
        for other in others:
            try:
                sessions = self.list(other, cwd)
            except OSError:
                continue
            found += [
                (other, session)
                for session in sessions
                if session.updated > than and os.path.realpath(session.path) not in own
            ]
        return max(found, key=lambda pair: pair[1].updated, default=None)
