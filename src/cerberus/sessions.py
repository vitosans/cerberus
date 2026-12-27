"""Every account's sessions, and whether their content is work or personal."""

import fcntl
import json
import math
import os
import time
from collections.abc import Collection, Iterable, Iterator, Sequence
from contextlib import contextmanager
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
from cerberus.models import Account, BriefMarker, Label, Session, Tool
from cerberus.past_use import PastUse, labels_in
from cerberus.policy import content_label
from cerberus.store import Store, StoreError, write_private

_CACHE_VERSION = 7
_MOST_LOOKED_AT = 25  # files, by try_newest


@dataclass(frozen=True)
class _Key:
    """What must be unchanged for a file not to be read again."""

    ino: int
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
        "ino": key.ino,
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
            "markers": [
                [marker.brief_id, marker.label.value, marker.is_leading]
                for marker in session.markers
            ],
            "parents": list(session.parents),
        },
    }


def _are_texts(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(each, str) for each in value)


def _are_markers(value: object) -> bool:
    return isinstance(value, list) and all(
        isinstance(each, list)
        and [type(part) for part in each] == [str, str, bool]
        and each[1] in [label.value for label in Label]
        for each in value
    )


def _is_int(value: object) -> bool:
    return type(value) is int


def _is_finite(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _valid_session(raw: dict) -> bool:
    return (
        isinstance(raw["id"], str)
        and isinstance(raw["title"], str)
        and isinstance(raw["cwd"], str | None)
        and _is_finite(raw["updated"])
        and _is_int(raw["size"])
        and _are_texts(raw["owners"])
        and _are_texts(raw["parents"])
        and _are_markers(raw["markers"])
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
        markers=tuple(
            BriefMarker(brief_id, Label(label), is_leading)
            for brief_id, label, is_leading in raw["markers"]
        ),
        parents=tuple(raw["parents"]),
    )


def _entry_from_json(path: str, raw: dict) -> _Entry | None:
    """None if the entry cannot be used, so that its file is read again."""
    try:
        session, typed = raw["session"], raw["typed"]
        ino, size, mtime_ns = raw["ino"], raw["size"], raw["mtime_ns"]
        modified = raw["modified"]
        if not (
            isinstance(typed, bool)
            and _is_int(ino)
            and _is_int(size)
            and _is_int(mtime_ns)
            and (modified is None or _is_finite(modified))
        ):
            return None
        return _Entry(
            _Key(ino, size, mtime_ns, modified),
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


def _gone(entries: dict[str, _Entry], account: Account, present: set[str]) -> set[str]:
    """Cached files of this account that no longer exist."""
    return {
        name
        for name in entries
        if name not in present
        and Path(name).is_relative_to(account.home)
        and not os.path.exists(name)
    }


def _files(account: Account, cwd: Path | None) -> dict[Path, Conversation | None]:
    """The account's session files, with agy's database row for each of its own."""
    adapter = adapter_for(account.tool)
    if isinstance(adapter, AgyAdapter):
        return dict(adapter.conversations(account, cwd))
    return dict.fromkeys(adapter.sessions(account, cwd))


def _key(path: Path, row: Conversation | None) -> _Key:
    stat = path.stat()
    return _Key(stat.st_ino, stat.st_size, stat.st_mtime_ns, row and row.updated)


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
        self._lock_file = store.state_folder / "sessions.lock"
        self._cache: dict[str, _Entry] | None = None
        self._changed: dict[str, _Entry] = {}
        self._removed: set[str] = set()
        self._histories: dict[Path, History | None] = {}
        self._uses_ref: Sequence[PastUse] | None = None
        self._uses_by_session: dict[str, list[PastUse]] = {}
        self._ancestry = Ancestry(
            self._claude_accounts,
            self._read_any_path,
            lambda session: content_label(self._claude_evidence(session)),
            lambda name: Label.WORK in self._history_labels(name),
        )

    @contextmanager
    def _cache_lock(self) -> Iterator[None]:
        self._store.state_folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._store.state_folder.chmod(0o700)
        handle = os.open(self._lock_file, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield
        finally:
            os.close(handle)

    def _claude_accounts(self) -> list[Account]:
        accounts = self._store.accounts().values()
        return [account for account in accounts if account.tool is Tool.CLAUDE]

    def _entries(self) -> dict[str, _Entry]:
        if self._cache is None:
            self._cache = _load(self._cache_file)
        return self._cache

    def _record(self, name: str, entry: _Entry) -> None:
        self._entries()[name] = entry
        self._changed[name] = entry
        self._removed.discard(name)

    def _list(
        self, account: Account, cwd: Path | None, *, persist: bool = True
    ) -> tuple[list[Session], list[Path]]:
        """Newest first, and every file listed. Raises OSError if unreadable."""
        if account.tool is Tool.AGY:
            remove_stale_copies()
        files = _files(account, cwd)
        entries = self._entries()
        sessions = []
        present: set[str] = set()
        for path, row in files.items():
            name = str(path)
            present.add(name)
            try:
                key = _key(path, row)
                entry = entries.get(name)
                if entry is None or entry.key != key:
                    entry = _read_entry(account.tool, path, row, key)
                    if row is None or row.updated is not None:
                        self._record(name, entry)
            except OSError:
                continue  # not cached, so it is tried again next time
            session = entry.session if entry.typed else None
            if session and not _is_elsewhere(session, cwd):
                sessions.append(session)
        if cwd is None:
            for name in _gone(entries, account, present):
                del entries[name]
                self._changed.pop(name, None)
                self._removed.add(name)
        if persist:
            self.save()
        ordered = sorted(sessions, key=lambda session: session.updated, reverse=True)
        return ordered, list(files)

    def list(self, account: Account, cwd: Path | None = None) -> list[Session]:
        """Newest first. Raises OSError if the account's folder is unreadable."""
        return self._list(account, cwd, persist=True)[0]

    def list_with_files(
        self, account: Account, cwd: Path | None = None
    ) -> tuple[Sequence[Session], Sequence[Path]]:
        """Like list(), also returning every listed path (including untyped)."""
        return self._list(account, cwd, persist=True)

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
        self._record(str(paths[0]), entry)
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
        if not self._changed and not self._removed:
            return
        changed, removed = dict(self._changed), set(self._removed)
        self._changed.clear()
        self._removed.clear()
        try:
            with self._cache_lock():
                merged = _load(self._cache_file)
                for name in removed:
                    merged.pop(name, None)
                merged.update(changed)
                raw = {name: _entry_to_json(entry) for name, entry in merged.items()}
                write_private(
                    self._cache_file,
                    {"version": _CACHE_VERSION, "entries": raw},
                    compact=True,
                )
                self._cache = merged
        except (OSError, StoreError):
            # Only speed is lost: every file is read again next time.
            pass

    def _uses_for(self, session_id: str) -> Sequence[PastUse]:
        uses = self._store.past_uses()
        if uses is not self._uses_ref:
            by_session: dict[str, list[PastUse]] = {}
            for use in uses:
                for sid in use.prompts:
                    by_session.setdefault(sid, []).append(use)
            self._uses_ref = uses
            self._uses_by_session = by_session
        return self._uses_by_session.get(session_id, [])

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
        uses = self._uses_for(session_id)
        labels = [use.label for use in uses]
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
        past = bool(self._uses_for(session.id))
        return (Label.UNKNOWN,) if past and not session.owners else ()

    def _marker_label(self, marker: BriefMarker) -> Label | None:
        """What a brief marker says of whose content the session is, if anything.

        The stronger of what is written and what was recorded for the brief. It
        is only personal if both are and it leads, as anyone can write or quote
        a marker.
        """
        if marker.label is Label.WORK:
            return Label.WORK
        try:
            recorded = self._store.issued_label(marker.brief_id)
        except StoreError:  # which doctor reports
            return Label.UNKNOWN
        if recorded is Label.WORK:
            return Label.WORK
        if Label.UNKNOWN in (marker.label, recorded):
            return Label.UNKNOWN
        if not marker.is_leading:
            return None
        return Label.PERSONAL if recorded is Label.PERSONAL else Label.UNKNOWN

    def _transcript_evidence(self, session: Session) -> tuple[Label, ...]:
        """What the file itself says: its owners and its brief markers."""
        owners = tuple(
            # An empty ID is an owner record that names nobody.
            self._store.identity_label(session.tool, owner) if owner else Label.UNKNOWN
            for owner in session.owners
        )
        marked = (self._marker_label(marker) for marker in session.markers)
        return (*owners, *(label for label in marked if label is not None))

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

    def evidence_parts(
        self, session: Session, account: Account
    ) -> tuple[tuple[Label, ...], tuple[Label, ...]]:
        """Both own_evidence and full evidence without computing own twice."""
        own = self.own_evidence(session, account)
        if session.tool is not Tool.CLAUDE:
            return own, own
        return own, (*own, *self._ancestry.evidence(session))

    def evidence(self, session: Session, account: Account) -> tuple[Label, ...]:
        """Everything that says whose content it is."""
        return self.evidence_parts(session, account)[1]

    def label(self, session: Session, account: Account) -> Label:
        return content_label(self.evidence(session, account))

    def label_with_copies(
        self, session: Session, listed: Iterable[Session], account: Account
    ) -> Label:
        """The label of all the listed sessions that have this one's ID.

        A tool is only given the ID, and can open any of them.
        """
        return content_label(
            self.label(each, account) for each in listed if each.id == session.id
        )

    def latest_elsewhere(
        self,
        cwd: Path,
        account: Account,
        than: float,
        *,
        own_paths: Collection[Path] | None = None,
    ) -> tuple[Account, Session] | None:
        """The newest session in the folder on another account, if after than.

        Files the given account has too are not elsewhere: accounts of one tool
        can share a folder. Other accounts that cannot be read are skipped, but
        an unreadable folder of the given account raises OSError, as its files
        could then pass for someone else's.
        """
        accounts = self._store.accounts().values()
        others = [other for other in accounts if other.name != account.name]
        paths = _files(account, cwd) if own_paths is None else own_paths
        own = {os.path.realpath(path) for path in paths}
        found = []
        for other in others:
            try:
                sessions, _ = self._list(other, cwd, persist=False)
            except OSError:
                continue
            found += [
                (other, session)
                for session in sessions
                if session.updated > than and os.path.realpath(session.path) not in own
            ]
        self.save()
        return max(found, key=lambda pair: pair[1].updated, default=None)
