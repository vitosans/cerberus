"""Stand-ins for the real tools: an adapter and an executable."""

import builtins
import errno
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from cerberus.models import Tool

not_root = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")


def write_records(path: Path, *records) -> Path:
    """Write one JSON record per line. Strings are written as they are."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [r if isinstance(r, str) else json.dumps(r) for r in records]
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def codex_meta(session_id="c1", cwd="/invented/repo", owner="acct-a", **extra):
    payload = {"id": session_id, "cwd": cwd, "creator_account_id": owner, **extra}
    return {"type": "session_meta", "payload": payload}


def codex_user(*texts, kinds=None):
    payload = {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text} for text in texts],
    }
    if kinds is not None:
        payload["internal_chat_message_metadata_passthrough"] = {
            "content_item_kinds": kinds
        }
    return {"type": "response_item", "payload": payload}


AGY_TIME = "2026-12-25 23:03:43.942848175+00:00"


def agy_database(home: Path, *rows, journal="delete") -> Path:
    """Rows are (id, title, last_modified_time, workspace_uris)."""
    home.mkdir(parents=True, exist_ok=True)
    path = home / "conversation_summaries.db"
    with closing(sqlite3.connect(path)) as database, database:
        database.execute(f"PRAGMA journal_mode={journal}")
        database.execute(
            "CREATE TABLE IF NOT EXISTS conversation_summaries (conversation_id"
            " TEXT PRIMARY KEY, title, last_modified_time, workspace_uris)"
        )
        database.executemany(
            "INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?, ?)", rows
        )
    return path


def agy_transcript(home: Path, conversation: str, *contents) -> Path:
    logs = home / "brain" / conversation / ".system_generated" / "logs"
    records = [{"type": "USER_INPUT", "content": content} for content in contents]
    return write_records(logs / "transcript.jsonl", *records)


class FakeAdapter:
    """Enough of an adapter for launching. identities maps account name to login."""

    tool = Tool.CLAUDE
    binary = "claude"
    scrub = ("ANTHROPIC_API_KEY", "CLAUDE_CONFIG_DIR")

    def __init__(self, identities=None):
        self.identities = {} if identities is None else identities

    def env(self, account):
        return {"CLAUDE_CONFIG_DIR": str(account.home)}

    def identity(self, account):
        return self.identities.get(account.name, account.identity)

    def resume_args(self, session_id):
        return ("--resume", session_id)


def fail_open_once(monkeypatch, path: Path) -> None:
    """The next open of path fails as if too many files were open."""
    real, pending = builtins.open, [path]

    def failing(file, *args, **kwargs):
        if file in pending:
            pending.remove(file)
            raise OSError(errno.EMFILE, "Too many open files", str(file))
        return real(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", failing)


def fake_tool(home: Path, name: str, script: str = "") -> Path:
    """Write home/bin/name, which logs its arguments and environment as JSON.

    The log is home/name.json. script is Python run after logging. The caller
    puts home/bin on PATH.
    """
    executable = home / "bin" / name
    executable.parent.mkdir(exist_ok=True)
    log = str(home / f"{name}.json")
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "record = {'args': sys.argv[1:], 'env': dict(os.environ), 'cwd': os.getcwd()}\n"
        f"with open({json.dumps(log)}, 'w') as file:\n"
        "    json.dump(record, file)\n"
        f"{script}\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    return executable
