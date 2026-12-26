"""What every tool adapter provides. Adapters never start anything themselves."""

import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Protocol

from cerberus.models import Account, Label, Session, Tool, Usage

BRIEF_MARKER = re.compile(
    r"<!-- cerberus-brief id=([^\s>]+) label=(work|personal|unknown) -->"
)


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
