"""Plain data shared across Cerberus."""

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class Tool(StrEnum):
    CLAUDE = "claude"
    CODEX = "codex"
    AGY = "agy"


class Label(StrEnum):
    WORK = "work"
    PERSONAL = "personal"
    UNKNOWN = "unknown"


# The shells an account can name for its agent. Only names, never a path or
# arguments, so nothing a user types reaches a command line.
AGENT_SHELLS = ("bash", "zsh")


@dataclass(frozen=True)
class Account:
    name: str
    tool: Tool
    label: Label
    home: Path
    extra_args: tuple[str, ...] = ()
    identity: str | None = None
    shell: str | None = None  # one of AGENT_SHELLS. None leaves it to the tool


@dataclass(frozen=True)
class BriefMarker:
    """A line in a session that says from which brief it was started."""

    brief_id: str
    label: Label  # as written, which anyone can do
    is_leading: bool  # alone on the first line of the first typed message


@dataclass(frozen=True)
class Session:
    id: str
    tool: Tool
    path: Path
    cwd: Path | None
    title: str
    updated: float
    size: int
    owners: tuple[str, ...] = ()
    markers: tuple[BriefMarker, ...] = ()  # up to and in the first typed message
    parents: tuple[str, ...] = ()  # sessions its content came from. Claude only


@dataclass(frozen=True)
class Window:
    name: str
    percent_left: float
    resets: str | None
    resets_at: float | None = None  # epoch seconds, where the tool gives it


@dataclass(frozen=True)
class Usage:
    windows: tuple[Window, ...] = ()
    credits: float | None = None
    measured_at: float = 0
    error: str | None = None
