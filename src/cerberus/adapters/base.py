"""What every tool adapter provides, and the reading they share.

Adapters never start a session themselves.
"""

import json
import os
import re
import subprocess
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from cerberus.models import Account, Label, Session, Tool, Usage

BRIEF_MARKER = re.compile(
    r"<!-- cerberus-brief id=([^\s>]+) label=(work|personal|unknown) -->"
)
_SIGNED_IN_TIMEOUT = 10
_TITLE_LENGTH = 80


def marker_label(text: str) -> Label | None:
    """The label a brief marker gives a message, so quoted text cannot lower it.

    A work or unknown marker counts anywhere, work first. A personal one counts
    only when it is alone on the first line.
    """
    found = {Label(match[2]) for match in BRIEF_MARKER.finditer(text)}
    for label in (Label.WORK, Label.UNKNOWN):
        if label in found:
            return label
    first = text.lstrip().split("\n", 1)[0].rstrip()
    alone = BRIEF_MARKER.fullmatch(first)
    return Label.PERSONAL if alone and alone[2] == "personal" else None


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
    """The first thing the person typed, and the label markers give a session.

    A work or unknown marker counts in anything a user record holds, up to and
    including the first typed one. A personal marker counts only at the start
    of what was typed, so injected or quoted text cannot lower the label.
    """

    text: str | None = None
    marker: Label | None = None

    def take(self, content: object, typed: str | None) -> None:
        """Add a user record: all it holds, and what of that was typed."""
        if self.text is not None:
            return
        found = {marker_label(text) for text in _strings(content)}
        found = (found - {Label.PERSONAL}) | {self.marker}
        if typed and typed.strip():
            self.text = typed
            found.add(marker_label(typed))
        order = (Label.WORK, Label.UNKNOWN, Label.PERSONAL)
        self.marker = next((label for label in order if label in found), None)


def is_typed(text: object) -> bool:
    """Whether the text is the person's own: tools inject text starting with <."""
    if not isinstance(text, str):
        return False
    start = text.lstrip()
    if start.startswith("<"):
        return BRIEF_MARKER.match(start) is not None
    return bool(start)


def parse_record(line: bytes) -> dict | None:
    """The line as a JSON object, or None if it is not a whole one."""
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def text_value(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def title_line(text: str) -> str:
    return " ".join(text.split())[:_TITLE_LENGTH]


def fallback_title(text: str) -> str:
    """A title from what was typed, without brief markers."""
    return title_line(BRIEF_MARKER.sub(" ", text))


def folder_entries(folder: Path) -> list[os.DirEntry]:
    """What is in the folder. Unlike glob, an unlistable folder raises OSError."""
    try:
        with os.scandir(folder) as entries:
            return list(entries)
    except FileNotFoundError:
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

    def env(self, account: Account) -> dict[str, str]:
        """Variables to set for this account."""
        ...

    def identity(self, account: Account) -> str | None: ...

    def signed_in(self, account: Account) -> bool: ...

    def login_args(self) -> tuple[str, ...]: ...

    def resume_args(self, session_id: str) -> tuple[str, ...]: ...

    def sessions(self, account: Account, cwd: Path | None) -> Iterable[Path]: ...

    def read_session(self, path: Path) -> Session | None: ...

    def usage(self, account: Account) -> Usage: ...


def build_env(
    adapter: Adapter, account: Account, environ: Mapping[str, str]
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Return the environment for the account and the inherited names removed."""
    removed = tuple(name for name in adapter.scrub if name in environ)
    kept = {k: v for k, v in environ.items() if k not in adapter.scrub}
    return {**kept, **adapter.env(account)}, removed


def succeeds(adapter: Adapter, account: Account, args: Iterable[str]) -> bool:
    """Whether the tool, run on this account with args, exits with 0."""
    env, _ = build_env(adapter, account, os.environ)
    try:
        result = subprocess.run(
            [adapter.binary, *args],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_SIGNED_IN_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0
