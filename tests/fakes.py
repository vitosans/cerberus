"""Stand-ins for the real tools: an adapter and an executable."""

import builtins
import errno
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from cerberus.adapters.base import after_options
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
    slow_identity = False
    has_identity = True

    def __init__(self, identities=None):
        self.identities = {} if identities is None else identities
        self.reads = []

    def env(self, account):
        return {"CLAUDE_CONFIG_DIR": str(account.home)}

    def identity(self, account):
        self.reads.append(account.name)
        return self.identities.get(account.name, account.identity)

    def resume_args(self, session_id):
        return ("--resume", session_id)

    def prompt_args(self, prompt, before):
        return after_options(prompt, before)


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


# Speaks the protocol of `codex app-server` for the login in the folder's
# fake-login.json. "on" maps a method to Python run before it is answered.
CODEX_SERVER = """
def serve():
    import time
    default = os.path.join(os.environ['HOME'], '.codex')
    folder = os.environ.get('CODEX_HOME', default)
    with open({log!r} + '.starts', 'a') as file:
        file.write(folder + chr(10))
    plan = {{}}
    if os.path.exists(os.path.join(folder, 'fake-login.json')):
        with open(os.path.join(folder, 'fake-login.json')) as file:
            plan = json.load(file)
    def say(**message):
        print(json.dumps(message), flush=True)
    results = {{
        'initialize': {{'userAgent': 'fake'}},
        'account/read': {{'account': None, 'requiresOpenaiAuth': True}},
        **plan.get('results', {{}}),
    }}
    for line in sys.stdin:
        with open({log!r} + '.requests', 'a') as file:
            file.write(line)
        request = json.loads(line)
        method = request['method']
        exec(plan.get('on', {{}}).get(method, ''), {{**globals(), **locals()}})
        if 'id' not in request:
            continue
        if method in results:
            say(id=request['id'], result=results[method])
        else:
            say(id=request['id'], error={{'message': 'secret detail'}})
    exec(plan.get('closed', ''), {{**globals(), **locals()}})
if sys.argv[1:] == ['app-server']:
    serve()
"""


def codex_server(home: Path) -> str:
    """The script of a fake codex that logs to home/codex.starts and .requests."""
    return CODEX_SERVER.format(log=str(home / "codex"))


CODEX_CREDITS = {"hasCredits": True, "unlimited": False, "balance": "342.29"}
CODEX_LIMITS = {
    "limitId": "codex",
    "primary": None,
    "secondary": None,
    "credits": CODEX_CREDITS,
    "individualLimit": {
        "unit": "usd",
        "limit": "1500",
        "used": "1157.70",
        "remainingPercent": 23,
        "resetsAt": 4_100_000_000,
    },
    "planType": "ent26",
    "rateLimitReachedType": None,
}


def codex_plan(identity, limits=None, kind="chatgpt", **others) -> dict:
    """What the fake server says when identity is signed in."""
    person = {"type": kind, "planType": "ent26", "email": "someone@secret.example"}
    limits = CODEX_LIMITS if limits is None else limits
    results = {
        "account/read": {"account": person, "requiresOpenaiAuth": True},
        "account/rateLimits/read": {"accountId": identity, "rateLimits": limits},
    }
    return {"results": results, **others}


def codex_sign_in(folder: Path, identity, limits=None, **others) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    plan = codex_plan(identity, limits, **others)
    (folder / "fake-login.json").write_text(json.dumps(plan))


def codex_starts(home: Path) -> list[str]:
    """The folder of each start of the fake server."""
    log = home / "codex.starts"
    return log.read_text().splitlines() if log.exists() else []


SLEEPS_WITH_A_CHILD = """import subprocess, time
child = subprocess.Popen(['sleep', '20'])
with open({part!r}, 'w') as file:
    file.write(f'{{os.getpid()}} {{child.pid}}')
os.replace({part!r}, {pids!r})
time.sleep(20)
"""


def sleeping_claude(home):
    pids = home / "pids"
    script = SLEEPS_WITH_A_CHILD.format(part=str(home / "part"), pids=str(pids))
    fake_tool(home, "claude", script)
    return pids


def read_pids(path):
    deadline = time.time() + 5
    while not (path.exists() and path.read_text()) and time.time() < deadline:
        time.sleep(0.01)
    return [int(pid) for pid in path.read_text().split()]


def assert_stops(*pids):
    deadline = time.time() + 2
    while any(map(is_running, pids)) and time.time() < deadline:
        time.sleep(0.01)
    assert not any(map(is_running, pids))


def is_running(pid):
    """Not if it has ended: Z until its parent notices, then X for a moment."""
    try:
        with open(f"/proc/{pid}/stat") as file:
            return file.read().rpartition(")")[2].split()[0] not in "ZX"
    except (FileNotFoundError, ProcessLookupError):
        return False
