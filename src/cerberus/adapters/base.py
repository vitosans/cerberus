"""What every tool adapter provides. Adapters never start anything themselves."""

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Protocol

from cerberus.models import Account, Session, Tool, Usage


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
