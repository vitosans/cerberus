"""What the sessions that a Claude session got its content from say of it."""

import os
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from cerberus.adapters.claude import transcripts_by_id
from cerberus.models import Account, Label, Session


@dataclass(frozen=True)
class _Ancestor:
    """All files with one ID together."""

    labels: frozenset[Label]
    parents: tuple[str, ...]


class Ancestry:
    """Finds ancestors in the folders of all the accounts, each once.

    read gives the session in a file, which can have several paths, and raises
    OSError if it is unreadable. own labels a session by its own evidence.
    prompted_at_work says whether a prompt history labels an ID as work.
    """

    def __init__(
        self,
        accounts: Callable[[], Iterable[Account]],
        read: Callable[[Sequence[Path]], Session],
        own: Callable[[Session], Label],
        prompted_at_work: Callable[[str], bool],
    ):
        self._accounts = accounts
        self._read, self._own = read, own
        self._prompted_at_work = prompted_at_work
        self._files: dict[str, list[Path]] | None = None  # by ID, once needed
        self._complete = True  # whether every folder could be listed
        self._known: dict[str, _Ancestor] = {}

    def evidence(self, session: Session) -> tuple[Label, ...]:
        """WORK and UNKNOWN, if any ancestor is that.

        A personal one says nothing, as it does not say who ran this session.
        """
        seen, waiting = {session.id}, list(session.parents)
        found: set[Label] = set()
        while waiting:
            name = waiting.pop()
            if name in seen:
                continue
            seen.add(name)
            ancestor = self._ancestor(name)
            found |= ancestor.labels
            waiting += ancestor.parents
        return tuple(label for label in (Label.WORK, Label.UNKNOWN) if label in found)

    def _ancestor(self, name: str) -> _Ancestor:
        if name not in self._known:
            self._known[name] = self._look_at(name)
        return self._known[name]

    def _look_at(self, name: str) -> _Ancestor:
        files = self._files_of(name)
        labels = set() if self._complete else {Label.UNKNOWN}
        if not files:
            labels.add(self._without_file(name))
        parents: dict[str, None] = {}
        for paths in files:
            try:
                session = self._read(paths)
            except OSError:
                labels |= {Label.UNKNOWN, self._without_file(name)}
                continue
            labels.add(self._own(session))
            parents |= dict.fromkeys(session.parents)
        return _Ancestor(frozenset(labels), tuple(parents))

    def _without_file(self, name: str) -> Label:
        """Never PERSONAL: its own parents, owners and marker are not known."""
        return Label.WORK if self._prompted_at_work(name) else Label.UNKNOWN

    def _files_of(self, name: str) -> list[list[Path]]:
        """The paths of each file with this ID. Accounts can share a folder."""
        if self._files is None:
            self._files = self._list_files()
        files: dict[str, list[Path]] = {}
        for path in self._files.get(name, ()):
            files.setdefault(os.path.realpath(path), []).append(path)
        return list(files.values())

    def _list_files(self) -> dict[str, list[Path]]:
        files: dict[str, list[Path]] = {}
        for account in self._accounts():
            found, complete = transcripts_by_id(account)
            self._complete = self._complete and complete
            for name, paths in found.items():
                files.setdefault(name, []).extend(paths)
        return files
