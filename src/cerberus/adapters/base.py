"""What every tool adapter provides, and the reading they share.

Adapters never start a session themselves.
"""

import json
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import islice
from pathlib import Path
from typing import Protocol

from cerberus.adapters.query import USAGE_TIMEOUT, UsageError, run_tool
from cerberus.models import Account, Label, Session, Tool, Usage
from cerberus.output import HIDDEN

BRIEF_MARKER = re.compile(
    r"<!-- cerberus-brief id=([^\s>]+) label=(work|personal|unknown) -->"
)
_STRONGEST_FIRST = (Label.WORK, Label.UNKNOWN, Label.PERSONAL)
_SIGNED_IN_TIMEOUT = 10
_TITLE_LENGTH = 80
_LINES_LOOKED_AT = 200


@dataclass(frozen=True)
class _Marker:
    label: Label  # as written, which anyone can do
    brief_id: str


def _markers(text: str) -> set[_Marker]:
    """The brief markers that count in a message, so quoted text cannot lower
    its label.

    A work or unknown marker counts anywhere. A personal one counts only when it
    is alone on the first line.
    """
    found = {_Marker(Label(m[2]), m[1]) for m in BRIEF_MARKER.finditer(text)}
    first = text.lstrip().split("\n", 1)[0].rstrip()
    alone = BRIEF_MARKER.fullmatch(first)
    return {
        marker
        for marker in found
        if marker.label is not Label.PERSONAL or (alone and alone[1] == marker.brief_id)
    }


def _strongest(markers: Iterable[_Marker]) -> Label | None:
    found = {marker.label for marker in markers}
    return next((label for label in _STRONGEST_FIRST if label in found), None)


def marker_label(text: str) -> Label | None:
    """The label that the brief markers in a message give it, work first."""
    return _strongest(_markers(text))


def _strings(value: object) -> Iterator[str]:
    """Every string in a JSON value, however deep, without recursion."""
    waiting = [value]
    while waiting:
        item = waiting.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            waiting.extend(item.values())
        elif isinstance(item, list):
            waiting.extend(item)


@dataclass
class FirstMessage:
    """The first thing the person typed, and what brief markers say of a session.

    A work or unknown marker counts in anything a user record holds, up to and
    including the first typed one. A personal marker counts only at the start
    of what was typed, so injected or quoted text cannot lower the label.
    """

    text: str | None = None
    _found: set[_Marker] = field(default_factory=set)

    @property
    def marker(self) -> Label | None:
        """The label, work first."""
        return _strongest(self._found)

    @property
    def marker_id(self) -> str | None:
        """The ID of the brief. None if there are several, so that the label of
        one cannot stand for the others."""
        ids = {marker.brief_id for marker in self._found}
        return ids.pop() if len(ids) == 1 else None

    def take(self, content: object, typed: str | None) -> None:
        """Add a user record: all it holds, and what of that was typed."""
        if self.text is not None:
            return
        for text in _strings(content):
            self._found |= {
                marker
                for marker in _markers(text)
                if marker.label is not Label.PERSONAL
            }
        if typed and typed.strip():
            self.text = typed
            self._found |= _markers(typed)


def is_typed(text: object) -> bool:
    """Whether the text is the person's own: tools inject text starting with <."""
    if not isinstance(text, str):
        return False
    start = text.lstrip()
    if start.startswith("<"):
        return BRIEF_MARKER.match(start) is not None
    return bool(start)


def parse_record(line: bytes | str) -> dict | None:
    """The line as a JSON object, or None if it is not a whole one."""
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def text_value(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def title_line(text: str) -> str:
    """One line, cut to _TITLE_LENGTH.

    What is left of an address there no longer looks like one, so that nothing
    later would hide it. A last word that had an @ is therefore hidden here.
    """
    line = " ".join(text.split())
    if len(line) <= _TITLE_LENGTH:
        return line
    start = line.rfind(" ", 0, _TITLE_LENGTH) + 1
    if "@" in line[start:].partition(" ")[0]:
        line = line[:start] + HIDDEN
    return line[:_TITLE_LENGTH]


def fallback_title(text: str) -> str:
    """A title from what was typed, without brief markers."""
    return title_line(BRIEF_MARKER.sub(" ", text))


class Part(StrEnum):
    """What a record is in a conversation, as far as Cerberus knows it."""

    QUESTION = "question"  # what holds typed text, whether or not it does
    ANSWER = "answer"
    OTHER = "other"


def only_untyped(path: Path, part: Callable[[dict], Part | None]) -> bool:
    """Whether a session that gave no typed text is as it should be.

    If not, its format is not the one Cerberus knows: no record is known, or
    there are answers without a question. Raises OSError if unreadable.
    """
    found = set()
    with open(path, "rb") as file:
        for line in islice(file, _LINES_LOOKED_AT):
            if line.strip():
                record = parse_record(line)
                found.add(part(record) if record else None)
            if Part.QUESTION in found:
                return True
    return not found or (Part.OTHER in found and Part.ANSWER not in found)


class Transcript:
    """What a session file says. Each tool's subclass takes its own records.

    Files can exceed 100 MB, so only lines holding a tag are parsed. An owner
    record that names nobody, or a line of evidence that cannot be parsed, is
    kept as the owner "": dropping it could make the content look personal.
    """

    owner_tag: bytes | None = None  # None if the tool never names an owner
    user_tag: bytes

    def __init__(self) -> None:
        self.first = FirstMessage()
        self.title = ""
        self.cwd: Path | None = None
        self.owners: dict[str, None] = {}  # an ordered set
        self.parents: dict[str, None] = {}  # too
        self.size = 0
        self.modified = 0.0

    def wants(self, line: bytes) -> bool:
        """Whether a line that is no evidence is still worth parsing."""
        return False

    def take(self, record: dict) -> None:
        raise NotImplementedError

    def add_owner(self, owner: object) -> None:
        self.owners[text_value(owner) or ""] = None

    def _is_evidence(self, line: bytes) -> bool:
        if self.owner_tag is not None and self.owner_tag in line:
            return True
        return self.first.text is None and self.user_tag in line

    def read(self, path: Path) -> None:
        """Raises OSError if the file cannot be read."""
        with open(path, "rb") as file:
            stat = os.fstat(file.fileno())
            self.size, self.modified = stat.st_size, stat.st_mtime
            for line in file:
                evidence = self._is_evidence(line)
                if not evidence and not self.wants(line):
                    continue
                if record := parse_record(line):
                    self.take(record)
                elif evidence:
                    self.add_owner(None)
                if self.owner_tag is None and self.first.text is not None:
                    break  # nothing later is evidence

    def session(self, tool: Tool, path: Path, session_id: str) -> Session | None:
        """What was read as a session, or None if nobody typed anything."""
        if self.first.text is None:
            return None
        return Session(
            id=session_id,
            tool=tool,
            path=path,
            cwd=self.cwd,
            title=self.title or fallback_title(self.first.text) or session_id,
            updated=self.modified,
            size=self.size,
            owners=tuple(self.owners),
            marker=self.first.marker,
            marker_id=self.first.marker_id,
            parents=tuple(name for name in self.parents if name != session_id),
        )


def is_dangling(path: Path) -> bool:
    """Whether a missing path is so because a link on the way leads nowhere."""
    return any(p.is_symlink() and not p.exists() for p in (path, *path.parents))


def check_session_id(session_id: str) -> str:
    """Reject IDs that could be taken as options, break exec, or hold controls."""
    if (
        not isinstance(session_id, str)
        or not session_id
        or session_id.startswith("-")
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in session_id)
    ):
        raise ValueError(f"invalid session ID: {session_id!r}")
    return session_id


def folder_entries(folder: Path) -> list[os.DirEntry]:
    """What is in the folder. Unlike glob, an unlistable folder raises OSError."""
    try:
        with os.scandir(folder) as entries:
            return list(entries)
    except FileNotFoundError:
        if is_dangling(folder):
            raise
        return []


def resolved(path: str | Path) -> str | None:
    """The path without symlinks, or None if it cannot be a path."""
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return None


class Adapter(Protocol):
    tool: Tool
    binary: str
    scrub: tuple[str, ...]  # inherited variables to remove
    slow_identity: bool  # whether identity() runs the tool, which takes seconds
    has_identity: bool  # whether the tool can report a login identity

    def env(self, account: Account) -> dict[str, str]:
        """Variables to set for this account."""
        ...

    def identity(self, account: Account) -> str | None:
        """ID of the login the account uses now.

        None if there is nothing to read: nobody has signed in, or the tool
        never says. "" if there should be an ID but it cannot be read, so that
        damage is not taken for a tool without IDs.
        """
        ...

    def signed_in(self, account: Account) -> bool: ...

    def login_args(self) -> tuple[str, ...]: ...

    def resume_args(self, session_id: str) -> tuple[str, ...]: ...

    def sessions(self, account: Account, cwd: Path | None) -> Iterable[Path]: ...

    def read_session(self, path: Path) -> Session | None:
        """None if nobody typed anything in it, or it is not one to list.

        Raises OSError if the file cannot be read, which says nothing about it.
        """
        ...

    def is_untyped(self, path: Path) -> bool:
        """Whether read_session gave None only because nobody typed there.

        If not, the format is not the one Cerberus knows. Raises OSError if the
        file cannot be read.
        """
        ...

    def usage(self, account: Account, timeout: float = USAGE_TIMEOUT) -> Usage:
        """What the account has left. A failure is in Usage.error."""
        ...

    def usage_and_identity(
        self, account: Account, timeout: float = USAGE_TIMEOUT
    ) -> tuple[Usage, str | None]:
        """What is left, and the login that it is left for."""
        ...


def build_env(
    adapter: Adapter, account: Account, environ: Mapping[str, str]
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Return the environment for the account and the inherited names removed."""
    removed = tuple(name for name in adapter.scrub if name in environ)
    kept = {k: v for k, v in environ.items() if k not in adapter.scrub}
    return {**kept, **adapter.env(account)}, removed


def usage_between_identities(
    adapter: Adapter, account: Account, timeout: float
) -> tuple[Usage, str | None]:
    """usage_and_identity for a tool that does not say whose numbers it gives."""
    before = adapter.identity(account)
    usage = adapter.usage(account, timeout=timeout)
    after = adapter.identity(account)
    if usage.error is None and after != before:
        usage = Usage(error="the login changed while it was read")
    return usage, after


def succeeds(adapter: Adapter, account: Account, args: Iterable[str]) -> bool:
    """Whether the tool, run on this account with args, exits with 0."""
    env, _ = build_env(adapter, account, os.environ)
    try:
        run_tool((adapter.binary, *args), env, _SIGNED_IN_TIMEOUT)
    except UsageError:
        return False
    return True
