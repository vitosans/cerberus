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


@dataclass(frozen=True)
class Account:
    name: str
    tool: Tool
    label: Label
    home: Path
    extra_args: tuple[str, ...] = ()
    identity: str | None = None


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
    marker: Label | None = None  # as written in it, which proves nothing
    parents: tuple[str, ...] = ()  # sessions its content came from. Claude only
    marker_id: str | None = None  # of the brief, if its markers name just one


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
