"""A conversation in one shape, whichever tool it was held in.

Its text is as the transcript has it: untrusted, and not yet redacted.
"""

from dataclasses import dataclass
from pathlib import Path

from cerberus.models import Session, Tool

MAX_USER_TEXT = 4000
MAX_ASSISTANT_TEXT = 1500
MAX_WHAT = 220
MAX_ERROR = 300
MAX_TURNS = 400  # and the first user turn, which states the goal
MAX_CALLS = 400
MAX_LINE = 8 * 1024 * 1024  # bytes


@dataclass(frozen=True)
class Turn:
    role: str  # "user" or "assistant"
    text: str  # never empty
    when: float | None  # epoch seconds, if the record says


@dataclass(frozen=True)
class Call:
    tool: str  # the tool's name for it, such as "Bash" or "exec"
    what: str  # one line: the command, or the file, or the first text in its input
    failed: bool
    error: str  # empty unless failed; the start of what it answered
    paths: tuple[str, ...]  # files it names, as written


@dataclass(frozen=True)
class Conversation:
    tool: Tool
    session_id: str
    cwd: Path | None
    title: str
    summary: str | None  # the latest compaction summary, if it was compacted
    turns: tuple[Turn, ...]  # in file order
    calls: tuple[Call, ...]  # in file order
    shortened: bool  # whether a limit above left something out


class NoConversation(Exception):
    """Cerberus does not read this tool's transcripts."""


def read_conversation(session: Session) -> Conversation:
    """Raises OSError if the file cannot be read, NoConversation for a tool
    without a reader."""
    # Imported here because the adapters import this module.
    from cerberus.adapters import adapter_for

    reader = getattr(adapter_for(session.tool), "read_conversation", None)
    if reader is None:
        raise NoConversation(f"{session.tool.value}'s sessions cannot be read yet")
    return reader(session.path)
