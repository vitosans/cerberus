"""Every account's sessions, and whether their content is work or personal."""

import json
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from cerberus.adapters import adapter_for
from cerberus.adapters.agy import AgyAdapter, Conversation, remove_stale_copies
from cerberus.adapters.claude import (
    History,
    prompt_history,
    read_transcript,
    shares_folder_name,
)
from cerberus.ancestry import Ancestry
from cerberus.models import Account, Label, Session, Tool
from cerberus.past_use import labels_in
from cerberus.policy import content_label
from cerberus.store import Store, StoreError, write_private

_CACHE_VERSION = 3
_MOST_LOOKED_AT = 25  # files, by try_newest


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
    typed: bool = True  # if not, it is only of use as an ancestor or to migrate


def _entry_to_json(entry: _Entry) -> dict:
    key, session = entry.key, entry.session
    return {
        "size": key.size,
        "mtime_ns": key.mtime_ns,
        "modified": key.modified,
        "typed": entry.typed,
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
            "parents": list(session.parents),
        },
    }


def _are_texts(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(each, str) for each in value)


def _valid_session(raw: dict) -> bool:
    return (
        isinstance(raw["id"], str)
        and isinstance(raw["title"], str)
        and isinstance(raw["cwd"], str | None)
        and isinstance(raw["updated"], int | float)
        and isinstance(raw["size"], int)
        and _are_texts(raw["owners"])
        and _are_texts(raw["parents"])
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
        parents=tuple(raw["parents"]),
    )


def _entry_from_json(path: str, raw: dict) -> _Entry | None:
    """None if the entry cannot be used, so that its file is read again."""
    try:
        session, typed = raw["session"], raw["typed"]
        if not isinstance(typed, bool):
            return None
        return _Entry(
            _Key(raw["size"], raw["mtime_ns"], raw["modified"]),
            None if session is None else _session_from_json(path, session),
            typed,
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


def _read_entry(tool: Tool, path: Path, row: Conversation | None, key: _Key) -> _Entry:
    if tool is Tool.CLAUDE:
        return _Entry(key, *read_transcript(path))
    return _Entry(key, _read(tool, path, row))


def _is_elsewhere(session: Session, cwd: Path | None) -> bool:
    """Whether it is only listed because its folder's name collides with cwd's."""
    if cwd is None or session.tool is not Tool.CLAUDE:
        return False
    return shares_folder_name(session.cwd, cwd)


@dataclass(frozen=True)
class Tried:
    """What came of reading an account's newest sessions."""

    listed: int  # session files
    tried: int  # of those, the ones with something in them to read
    untyped: int  # and the ones that nobody typed in
    readable: bool


class SessionIndex:
    """Reads sessions through a private cache. Labels are always worked out anew."""

    def __init__(self, store: Store):
        self._store = store
        self._cache_file = store.state_folder / "sessions.json"
        self._cache: dict[str, _Entry] | None = None
        self._unsaved = False
        self._histories: dict[Path, History | None] = {}
        self._ancestry = Ancestry(
            self._claude_accounts,
            self._read_any_path,
            lambda session: content_label(self._claude_evidence(session)),
            lambda name: Label.WORK in self._history_labels(name),
        )

    def _claude_accounts(self) -> list[Account]:
        accounts = self._store.accounts().values()
        return [account for account in accounts if account.tool is Tool.CLAUDE]

    def _entries(self) -> dict[str, _Entry]:
        if self._cache is None:
            self._cache = _load(self._cache_file)
        return self._cache

    def list(self, account: Account, cwd: Path | None = None) -> list[Session]:
        """Newest first. Raises OSError if the account's folder is unreadable."""
        if account.tool is Tool.AGY:
            remove_stale_copies()
        files = _files(account, cwd)
        cached = self._entries()
        entries = dict(cached)
        sessions = []
        for path, row in files.items():
            try:
                key = _key(path, row)
                entry = entries.get(str(path))
                if entry is None or entry.key != key:
                    entry = _read_entry(account.tool, path, row, key)
            except OSError:
                continue  # not cached, so it is tried again next time
            if row is None or row.updated is not None:
                entries[str(path)] = entry
            session = entry.session if entry.typed else None
            if session and not _is_elsewhere(session, cwd):
                sessions.append(session)
        if cwd is None:
            for name in _gone(entries, account):
                del entries[name]
        self._unsaved = self._unsaved or entries != cached
        self._cache = entries
        self.save()
        return sorted(sessions, key=lambda session: session.updated, reverse=True)

    def read_any(self, path: Path) -> Session:
        """The session in a Claude file, even if nobody typed in it.

        Raises OSError if unreadable.
        """
        return self._read_any_path([path])

    def _read_any_path(self, paths: Sequence[Path]) -> Session:
        """read_any for a file that the cache can hold under any of its paths."""
        entries, key = self._entries(), _key(paths[0], None)
        for path in paths:
            entry = entries.get(str(path))
            if entry and entry.session and entry.key == key:
                return entry.session
        entry = _read_entry(Tool.CLAUDE, paths[0], None, key)
        entries[str(paths[0])] = entry
        self._unsaved = True
        return entry.session

    def try_newest(self, account: Account, tries: int, settled: float) -> Tried:
        """Read the newest sessions, without the cache, until one can be read.

        Those that nobody typed in are no tries. Files that changed in the last
        settled seconds are left out, as one may be half written. Raises OSError
        if the account's folder is unreadable.
        """
        found = []
        for path, row in _files(account, None).items():
            try:
                changed = path.stat().st_mtime
            except OSError:
                changed = 0.0  # listed but not there, which reading it will show
            found.append((row and row.updated or changed, changed, path, row))
        found.sort(key=lambda each: each[0], reverse=True)
        limit = time.time() - settled
        whole = [(path, row) for _, changed, path, row in found if changed <= limit]
        tried = untyped = 0
        for path, row in whole[:_MOST_LOOKED_AT]:
            if tried == tries:
                break
            try:
                if _read(account.tool, path, row):
                    return Tried(len(found), tried + 1, untyped, True)
                if adapter_for(account.tool).is_untyped(path):
                    untyped += 1
                    continue
            except OSError:
                pass  # a try that failed
            tried += 1
        return Tried(len(found), tried, untyped, False)

    def save(self) -> None:
        """Keep what was read for the next run. list does this by itself.

        evidence and label do not, as each save writes the whole cache.
        """
        if not self._unsaved:
            return
        self._unsaved = False
        raw = {name: _entry_to_json(entry) for name, entry in self._entries().items()}
        try:
            write_private(self._cache_file, {"version": _CACHE_VERSION, "entries": raw})
        except StoreError:
            # Only speed is lost: every file is read again next time.
            pass

    def _history(self, account: Account) -> History | None:
        """What the account was prompted in, or None if unreadable."""
        if account.home not in self._histories:
            try:
                found = prompt_history(account)
            except OSError:
                found = None
            self._histories[account.home] = found
        return self._histories[account.home]

    def _history_labels(self, session_id: str) -> tuple[Label, ...]:
        """Of the accounts, and of the logins that they or others had before."""
        accounts = self._claude_accounts()  # before what was kept: it is saved first
        uses = self._store.past_uses()
        labels = [use.label for use in uses if session_id in use.prompts]
        for account in accounts:
            history = self._history(account)
            if history is None:
                labels.append(Label.UNKNOWN)
            elif session_id in history:
                times = history[session_id]
                home = str(account.home)
                labels += labels_in(home, account.label, session_id, times, uses)
        return tuple(labels)

    def _may_be_later(self, session: Session) -> tuple[Label, ...]:
        """UNKNOWN for a session of a past login that names no owner, as nobody
        knows when exactly that login went."""
        uses = self._store.past_uses()
        past = any(session.id in use.prompts for use in uses)
        return (Label.UNKNOWN,) if past and not session.owners else ()

    def _transcript_evidence(self, session: Session) -> tuple[Label, ...]:
        """What the file itself says: its owners and its marker."""
        owners = tuple(
            # An empty ID is an owner record that names nobody.
            self._store.identity_label(session.tool, owner) if owner else Label.UNKNOWN
            for owner in session.owners
        )
        return (*owners, session.marker) if session.marker else owners

    def _claude_evidence(self, session: Session) -> tuple[Label, ...]:
        histories = self._history_labels(session.id)
        later = self._may_be_later(session)
        return (*self._transcript_evidence(session), *histories, *later)

    def own_evidence(self, session: Session, account: Account) -> tuple[Label, ...]:
        """What says whose content it is, apart from the sessions it came from.

        Its folder says nothing, except for agy.
        """
        if session.tool is Tool.CLAUDE:
            return self._claude_evidence(session)
        folder = (account.label,) if session.tool is Tool.AGY else ()
        return (*self._transcript_evidence(session), *folder)

    def evidence(self, session: Session, account: Account) -> tuple[Label, ...]:
        """Everything that says whose content it is."""
        own = self.own_evidence(session, account)
        if session.tool is not Tool.CLAUDE:
            return own
        return (*own, *self._ancestry.evidence(session))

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
