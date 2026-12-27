"""Shows an account's sessions in a folder, and which one is chosen."""

import json
import os
import shutil
import sys
import time
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

from cerberus.account_commands import CommandError
from cerberus.destinations import choice_for
from cerberus.labels import label_now
from cerberus.marks import look_for
from cerberus.models import Account, Session
from cerberus.output import clean, one_line, say
from cerberus.picker import folder_text
from cerberus.picker_command import can_draw
from cerberus.session_list import (
    HandOff,
    Row,
    State,
    pick_session,
    session_age,
    title_text,
)
from cerberus.sessions import SessionIndex
from cerberus.store import Store
from cerberus.terminal import Terminal
from cerberus.usage_table import cut, pad, text_width


def cannot_list(account: Account, error: OSError) -> CommandError:
    return CommandError(f"cannot list the sessions of {account.name}: {error}")


def _rows(account: Account, store: Store, cwd: Path) -> tuple[Row, ...]:
    """Newest first, each with the label of its content."""
    index = SessionIndex(store)
    try:
        sessions = index.list(account, cwd)
    except OSError as error:
        raise cannot_list(account, error) from error
    copies = defaultdict(list)
    for session in sessions:
        copies[session.id].append(session)
    labels = {
        name: index.label_with_copies(same[0], same, account)
        for name, same in copies.items()
    }
    rows = tuple(Row(session, labels[session.id]) for session in sessions)
    index.save()  # what label read of the sessions they came from
    return rows


def _as_json(rows: Sequence[Row]) -> str:
    data = [
        {
            "id": row.session.id,
            "tool": row.session.tool,
            "updated": row.session.updated,
            "label": row.content,
            "title": title_text(row.session),
        }
        for row in rows
    ]
    return json.dumps(data, indent=2, allow_nan=False)


def _as_text(rows: Sequence[Row], now: float, width: int | None) -> str:
    """A line for each session, no wider than width if there is one."""
    cells = [
        (
            clean(one_line(row.session.id)),
            session_age(row.session, now),
            row.content.value,
        )
        for row in rows
    ]
    widths = [max(map(text_width, column)) for column in zip(*cells, strict=True)]
    lines = []
    for row, cell in zip(rows, cells, strict=True):
        padded = [pad(text, size) for text, size in zip(cell, widths, strict=True)]
        line = "  ".join([*padded, title_text(row.session)])
        lines.append(line if width is None else cut(line, width))
    return "\n".join(lines)


def _print(text: str) -> None:
    """Whoever reads it may stop early, as head does."""
    encoding = sys.stdout.encoding or "utf-8"
    # Not safe_print: its escapes are wider than the characters they stand for.
    shown = text.encode(encoding, "replace").decode(encoding)
    try:
        print(shown, flush=True)
    except BrokenPipeError:
        # So that Python does not fail again when it flushes at the end.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def choose_session(
    account: Account, as_json: bool, store: Store, cwd: Path
) -> Session | HandOff | None:
    """Let a session be chosen, or print them all if there is nobody to choose.

    A HandOff if it is not to be resumed but handed off. None if nothing was chosen.
    """
    if sys.stdout is None:
        raise CommandError("cannot list the sessions: standard output is closed")
    rows = _rows(account, store, cwd)
    if as_json:
        _print(_as_json(rows))
        return None
    if not rows:
        say(
            f"No session of {account.name} in this folder. "
            f"To start one: cerberus run {account.name}"
        )
        return None
    if not can_draw():
        width = shutil.get_terminal_size().columns if sys.stdout.isatty() else None
        _print(_as_text(rows, time.time(), width))
        return None
    return pick_session(
        State(rows, account, label_now(account, store), folder_text(cwd, Path.home())),
        Terminal(sys.stdin.fileno(), sys.stdout.fileno(), sys.stdout.encoding),
        lambda row: choice_for(account, row.content, title_text(row.session), store),
        look=look_for(sys.stdout),
    )
