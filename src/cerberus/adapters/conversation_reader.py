"""Reading a transcript into a Conversation, within its limits.

Each tool's subclass takes its own records.
"""

from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import BinaryIO

from cerberus.adapters.base import BRIEF_MARKER, parse_record, text_value
from cerberus.conversation import (
    MAX_ASSISTANT_TEXT,
    MAX_CALLS,
    MAX_CWD,
    MAX_ERROR,
    MAX_ID,
    MAX_LINE,
    MAX_NAME,
    MAX_PATH,
    MAX_PATHS,
    MAX_SUMMARY,
    MAX_TITLE,
    MAX_TURNS,
    MAX_USER_TEXT,
    MAX_WHAT,
    Call,
    Conversation,
    Turn,
)
from cerberus.models import Tool
from cerberus.redact import Shortened, read_length, shorten
from cerberus.terminal_codes import without_codes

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


def usable_id(value: object) -> str | None:
    """An ID, unless it is too long to be one."""
    found = text_value(value)
    return found if found and len(found) <= MAX_ID else None


def _held(text: str, limit: int, **how: bool) -> Callable[[], Shortened]:
    """What shortens the text.

    Most of a large file is dropped again, so that work waits until the text is
    known to be kept. Only as much as is needed for it is held until then.
    """
    text, most = text.strip(), read_length(limit)
    if len(text) > most:
        text = without_codes(text)[: most + 1]  # as shorten would, which reads less
    return partial(shorten, text, limit, **how)


class _Tally:
    """Adds up what was hidden and cut in the texts that are kept."""

    def __init__(self, shortened: bool) -> None:
        self.hidden = 0
        self.shortened = shortened

    def text(self, held: Callable[[], Shortened]) -> str:
        short = held()
        self.hidden += short.hidden
        self.shortened |= short.was_cut
        return short.text


@dataclass(frozen=True)
class _HeldTurn:
    role: str
    text: Callable[[], Shortened]
    when: float | None

    def turn(self, tally: _Tally) -> Turn:
        return Turn(self.role, tally.text(self.text), self.when)


@dataclass
class _HeldCall:
    id: str | None
    tool: Callable[[], Shortened]
    what: Callable[[], Shortened]
    paths: list[Callable[[], Shortened]]
    failed: bool
    error: Callable[[], Shortened] | None = None

    def call(self, tally: _Tally) -> Call:
        return Call(
            tool=tally.text(self.tool),
            what=tally.text(self.what),
            failed=self.failed,
            error=tally.text(self.error) if self.error else "",
            paths=tuple(tally.text(path) for path in self.paths),
        )


class ConversationReader:
    """Holds no more than a Conversation may, however large the file is."""

    tool: Tool

    def __init__(self) -> None:
        self.cwd: Path | None = None
        # As the file has them, until conversation() redacts and cuts them.
        self.title = ""
        self.summary: str | None = None
        self.at_start = True  # whether the file's first line is being read
        self._shortened = False
        self._goal: _HeldTurn | None = None  # the first user turn
        self._turns: deque[_HeldTurn] = deque(maxlen=MAX_TURNS)
        self._calls: deque[_HeldCall] = deque(maxlen=MAX_CALLS)
        self._calls_by_id: dict[str, _HeldCall] = {}

    def set_cwd(self, value: object) -> None:
        """Left out if it is too long to be one."""
        cwd = text_value(value)
        if cwd and len(cwd) <= MAX_CWD:
            self.cwd = Path(cwd)
        elif cwd:
            self._shortened = True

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
                elif self.wants(line) and (
                    record := parse_record(line.decode("utf-8", "replace"))
                ):
                    self.take(record)
                self.at_start = False

    def add_turn(self, role: str, text: str | None, when: float | None) -> None:
        if not text or not text.strip():
            return
        turn = _HeldTurn(role, _held(text, _MAX_TEXT[role]), when)
        if self._goal is None and role == "user":
            self._goal = turn
        if len(self._turns) == MAX_TURNS and self._turns[0] is not self._goal:
            self._shortened = True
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
        call = _HeldCall(
            id=usable_id(call_id),
            tool=_held(name, MAX_NAME),
            what=_held(what, MAX_WHAT, one_line=True),
            paths=[_held(path, MAX_PATH, path=True) for path in paths[:MAX_PATHS]],
            failed=failed,
        )
        self._shortened |= len(paths) > MAX_PATHS
        if len(self._calls) == MAX_CALLS:
            self._shortened = True
            self._forget_id(self._calls[0])
        self._calls.append(call)
        if call.id is not None:
            self._calls_by_id[call.id] = call

    def _forget_id(self, call: _HeldCall) -> None:
        """Unless a later call has used the ID again."""
        if self._calls_by_id.get(call.id) is call:
            del self._calls_by_id[call.id]

    def add_result(self, call_id: object, text: str, failed: bool) -> None:
        """What a call answered. It has also failed if the call itself says so."""
        call = self._calls_by_id.get(usable_id(call_id))
        if call and (failed or call.failed):
            call.failed = True
            call.error = _held(text, MAX_ERROR)

    def _title(self, tally: _Tally, turns: tuple[Turn, ...]) -> str:
        """The one given, or else what the first user turn starts with.

        What is hidden in that turn is counted already. A cut title does not
        count as something left out.
        """
        typed = next((turn.text for turn in turns if turn.role == "user"), "")
        text = BRIEF_MARKER.sub(" ", self.title or typed)
        short = _held(text, MAX_TITLE, one_line=True)()
        tally.hidden += short.hidden if self.title else 0
        return short.text

    def conversation(self, session_id: str) -> Conversation:
        """What was read. Without a title, it is named after the first user turn."""
        tally = _Tally(self._shortened)
        held = list(self._turns)
        if self._goal and not any(turn is self._goal for turn in held):
            held.insert(0, self._goal)
        found = (turn.turn(tally) for turn in held)
        turns = tuple(turn for turn in found if turn.text)
        calls = tuple(call.call(tally) for call in self._calls)
        summary = self.summary and tally.text(_held(self.summary, MAX_SUMMARY))
        title = self._title(tally, turns)
        return Conversation(
            tool=self.tool,
            session_id=session_id[:MAX_ID],
            cwd=self.cwd,
            title=title,
            summary=summary,
            turns=turns,
            calls=calls,
            shortened=tally.shortened,
            hidden=tally.hidden,
        )
