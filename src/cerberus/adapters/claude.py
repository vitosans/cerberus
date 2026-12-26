"""Claude Code: who is signed in, and what its session files say.

Only the state file, transcripts, prompt history and the running-session
folder are looked at, never a login file, and nothing is written.
"""

import json
import os
import re
import subprocess
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from cerberus.adapters.base import build_env
from cerberus.models import Account, Label, Session, Tool, Usage

BRIEF_MARKER = re.compile(
    r"<!-- cerberus-brief id=([^\s>]+) label=(work|personal|unknown) -->"
)
_SIGNED_IN_TIMEOUT = 10
_TITLE_LENGTH = 80


def _is_default_home(account: Account) -> bool:
    return account.home == Path.home() / ".claude"


def state_file(account: Account) -> Path:
    """The default account keeps its state beside its folder, not inside it."""
    folder = Path.home() if _is_default_home(account) else account.home
    return folder / ".claude.json"


def project_dir_name(cwd: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def _record(line: bytes) -> dict | None:
    """The line as a JSON object, or None if it is not a whole one."""
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def _text_value(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def prompt_history_ids(account: Account) -> frozenset[str]:
    """Sessions this account was prompted in.

    A missing history is empty. One that cannot be read raises OSError, since
    taking it as empty would hide evidence of who used a session.
    """
    try:
        with open(account.home / "history.jsonl", "rb") as file:
            records = [_record(line) for line in file if b'"sessionId"' in line]
    except FileNotFoundError:
        return frozenset()
    ids = (_text_value(record.get("sessionId")) for record in records if record)
    return frozenset(found for found in ids if found)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (ProcessLookupError, OverflowError):
        return False
    return True


def running(account: Account) -> list[int]:
    """Process IDs of the sessions now running on this account."""
    names = (path.stem for path in (account.home / "sessions").glob("*.json"))
    pids = (int(name) for name in names if re.fullmatch(r"[1-9][0-9]*", name))
    return sorted(pid for pid in pids if _alive(pid))


def _user_text(record: dict) -> str | None:
    """What the person typed, without tool results and injected context."""
    if record.get("isMeta") or record.get("isSidechain"):
        return None
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    blocks = (
        [{"type": "text", "text": content}] if isinstance(content, str) else content
    )
    if not isinstance(blocks, list):
        return None
    texts = (
        block.get("text")
        for block in blocks
        if isinstance(block, dict) and block.get("type") == "text"
    )
    return "\n".join(text for text in texts if _is_typed(text)) or None


def _is_typed(text: object) -> bool:
    if not isinstance(text, str):
        return False
    start = text.lstrip()
    if start.startswith("<"):
        return BRIEF_MARKER.match(start) is not None
    return bool(start)


@dataclass
class _Found:
    """What has been gathered from a transcript so far."""

    text: str | None = None
    title: str | None = None
    cwd: Path | None = None
    owners: dict[str, None] = field(default_factory=dict)  # an ordered set

    def wants(self, line: bytes) -> bool:
        """Whether the line is worth parsing: files can exceed 100 MB."""
        if b'"session-owner"' in line or b'"ai-title"' in line:
            return True
        if self.text is None and b'"user"' in line:
            return True
        return self.cwd is None and b'"cwd"' in line

    def take(self, record: dict) -> None:
        if self.cwd is None and (cwd := _text_value(record.get("cwd"))):
            self.cwd = Path(cwd)
        kind = record.get("type")
        if kind == "session-owner":
            if owner := _text_value(record.get("accountUuid")):
                self.owners[owner] = None
        elif kind == "ai-title":
            if title := _text_value(record.get("aiTitle")):
                self.title = " ".join(title.split()) or self.title
        elif kind == "user" and self.text is None:
            self.text = _user_text(record)


def _scan(lines: Iterator[bytes]) -> _Found:
    found = _Found()
    for line in lines:
        if found.wants(line) and (record := _record(line)):
            found.take(record)
    return found


def _fallback_title(text: str) -> str:
    return " ".join(BRIEF_MARKER.sub(" ", text).split())[:_TITLE_LENGTH]


class ClaudeAdapter:
    tool = Tool.CLAUDE
    binary = "claude"
    scrub = (
        "CLAUDE_CONFIG_DIR",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_PROFILE",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDECODE",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_CHILD_SESSION",
        "CLAUDE_CODE_ENTRYPOINT",
    )

    def env(self, account: Account) -> dict[str, str]:
        if _is_default_home(account):
            return {}
        return {"CLAUDE_CONFIG_DIR": str(account.home)}

    def identity(self, account: Account) -> str | None:
        try:
            state = _record(state_file(account).read_bytes())
        except OSError:
            return None
        oauth = state.get("oauthAccount") if state else None
        if not isinstance(oauth, dict):
            return None
        return _text_value(oauth.get("accountUuid"))

    def signed_in(self, account: Account) -> bool:
        env, _ = build_env(self, account, os.environ)
        try:
            result = subprocess.run(
                [self.binary, "auth", "status"],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_SIGNED_IN_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    def login_args(self) -> tuple[str, ...]:
        return ("auth", "login")

    def resume_args(self, session_id: str) -> tuple[str, ...]:
        return ("--resume", session_id)

    def sessions(self, account: Account, cwd: Path | None) -> Iterable[Path]:
        folder = "*" if cwd is None else project_dir_name(cwd)
        return (account.home / "projects").glob(f"{folder}/*.jsonl")

    def read_session(self, path: Path) -> Session | None:
        """None if nobody typed anything in it, or it cannot be read."""
        try:
            with open(path, "rb") as file:
                stat = os.fstat(file.fileno())
                found = _scan(file)
        except OSError:
            return None
        if found.text is None:
            return None
        marker = BRIEF_MARKER.search(found.text)
        return Session(
            id=path.stem,
            tool=self.tool,
            path=path,
            cwd=found.cwd,
            title=found.title or _fallback_title(found.text),
            updated=stat.st_mtime,
            size=stat.st_size,
            owners=tuple(found.owners),
            marker=Label(marker[2]) if marker else None,
        )

    def usage(self, account: Account) -> Usage:
        raise NotImplementedError("Claude usage is not read yet")
