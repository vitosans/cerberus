"""Reading a transcript into a Conversation, within its limits.

Each tool's subclass takes its own records.
"""

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from cerberus.adapters.base import fallback_title, parse_record, text_value
from cerberus.conversation import (
    MAX_ASSISTANT_TEXT,
    MAX_CALLS,
    MAX_ERROR,
    MAX_LINE,
    MAX_TURNS,
    MAX_USER_TEXT,
    MAX_WHAT,
    Call,
    Conversation,
    Turn,
)
from cerberus.models import Tool

PATH_KEYS = ("file_path", "path", "notebook_path")
_MAX_TEXT = {"user": MAX_USER_TEXT, "assistant": MAX_ASSISTANT_TEXT}


def _lines(file: BinaryIO) -> Iterator[bytes | None]:
    """The file's lines, with None for one that is too long to hold."""
    while line := file.readline(MAX_LINE + 1):
        if len(line) <= MAX_LINE or line.endswith(b"\n"):
            yield line
            continue
        while line and not line.endswith(b"\n"):
            line = file.readline(MAX_LINE)
        yield None


def block_texts(content: object, kind: str = "text") -> list[str]:
    """The texts in a message's content, which is one or a list of blocks."""
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    found = (
        text_value(block.get("text"))
        for block in content
        if isinstance(block, dict) and block.get("type") == kind
    )
    return [text for text in found if text]


def named_paths(inputs: dict) -> tuple[str, ...]:
    """The files that a call's input names."""
    found = (text_value(inputs.get(key)) for key in PATH_KEYS)
    return tuple(path for path in found if path)


def record_time(record: dict) -> float | None:
    """When the record was made, in epoch seconds, if it says so for certain."""
    try:
        when = datetime.fromisoformat(record.get("timestamp"))
    except (TypeError, ValueError):
        return None
    return when.timestamp() if when.tzinfo else None


@dataclass
class _KeptCall:
    id: str | None
    call: Call


class ConversationReader:
    """Holds no more than a Conversation may, however large the file is."""

    tool: Tool

    def __init__(self) -> None:
        self.cwd: Path | None = None
        self.title = ""
        self.summary: str | None = None
        self.at_start = True  # whether the file's first line is being read
        self._shortened = False
        self._goal: Turn | None = None  # the first user turn
        self._turns: deque[Turn] = deque(maxlen=MAX_TURNS)
        self._calls: deque[_KeptCall] = deque(maxlen=MAX_CALLS)

    def wants(self, line: bytes) -> bool:
        """Whether a line is worth parsing."""
        raise NotImplementedError

    def take(self, record: dict) -> None:
        raise NotImplementedError

    def read(self, path: Path) -> None:
        """Raises OSError if the file cannot be read."""
        with open(path, "rb") as file:
            for line in _lines(file):
                if line is None:
                    self._shortened = True
                elif self.wants(line) and (record := parse_record(line)):
                    self.take(record)
                self.at_start = False

    def _cut(self, text: str, limit: int) -> str:
        if len(text) <= limit:
            return text
        self._shortened = True
        return text[: limit - 1] + "…"

    def add_turn(self, role: str, text: str | None, when: float | None) -> None:
        if not text or not text.strip():
            return
        turn = Turn(role, self._cut(text, _MAX_TEXT[role]), when)
        if self._goal is None and role == "user":
            self._goal = turn
        self._shortened |= len(self._turns) == MAX_TURNS
        self._turns.append(turn)

    def add_call(
        self,
        call_id: object,
        tool: object,
        what: str,
        paths: tuple[str, ...] = (),
        failed: bool = False,
    ) -> None:
        """Left out if it does not say which tool was called."""
        name = text_value(tool)
        if name is None:
            return
        # So many words are too long already, so the rest need not be split.
        line = " ".join(what.split(maxsplit=MAX_WHAT))
        call = Call(name, self._cut(line, MAX_WHAT), failed, "", paths)
        self._shortened |= len(self._calls) == MAX_CALLS
        self._calls.append(_KeptCall(text_value(call_id), call))

    def add_result(self, call_id: object, text: str, failed: bool) -> None:
        """What a call answered. It has also failed if the call itself says so."""
        if text_value(call_id) is None:
            return
        for kept in reversed(self._calls):
            if kept.id == call_id:
                if failed or kept.call.failed:
                    error = self._cut(text, MAX_ERROR)
                    kept.call = replace(kept.call, failed=True, error=error)
                return

    def conversation(self, session_id: str) -> Conversation:
        """What was read. Without a title, it is named after the first user turn."""
        turns = tuple(self._turns)
        if self._goal and not any(turn is self._goal for turn in turns):
            turns = (self._goal, *turns)
        return Conversation(
            tool=self.tool,
            session_id=session_id,
            cwd=self.cwd,
            title=self.title or (fallback_title(self._goal.text) if self._goal else ""),
            summary=self.summary,
            turns=turns,
            calls=tuple(kept.call for kept in self._calls),
            shortened=self._shortened,
        )
