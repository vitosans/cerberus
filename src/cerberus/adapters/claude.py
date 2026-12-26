"""Claude Code: who is signed in, and what its session files say.

Only the state file, transcripts, prompt history and the running-session
folder are looked at, never a login file, and nothing is written.
"""

import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from cerberus.adapters.base import (
    FirstMessage,
    fallback_title,
    folder_entries,
    is_typed,
    parse_record,
    succeeds,
    text_value,
    title_line,
)
from cerberus.models import Account, Session, Tool, Usage

_PROC = Path("/proc")


def _is_default_home(account: Account) -> bool:
    return account.home == Path.home() / ".claude"


def state_file(account: Account) -> Path:
    """The default account keeps its state beside its folder, not inside it."""
    folder = Path.home() if _is_default_home(account) else account.home
    return folder / ".claude.json"


def project_dir_name(cwd: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def prompt_history_ids(account: Account) -> frozenset[str]:
    """Sessions this account was prompted in.

    A missing history is empty. One that cannot be read raises OSError, since
    taking it as empty would hide evidence of who used a session.
    """
    ids = set()
    try:
        with open(account.home / "history.jsonl", "rb") as file:
            for line in file:
                record = parse_record(line) if b'"sessionId"' in line else None
                if record and (found := text_value(record.get("sessionId"))):
                    ids.add(found)
    except FileNotFoundError:
        return frozenset()
    return frozenset(ids)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (ProcessLookupError, OverflowError):
        return False
    return True


def _start_time(pid: int) -> str | None:
    """When the process started, as Linux counts it, or None if unknown."""
    try:
        stat = (_PROC / str(pid) / "stat").read_bytes()
    except OSError:
        return None
    # The process name may hold spaces and ")", so count after the last ")".
    fields = stat.rpartition(b")")[2].split()
    return fields[19].decode("ascii", "replace") if len(fields) > 19 else None


def _registered_start(entry: Path) -> str | None:
    try:
        record = parse_record(entry.read_bytes())
    except OSError:
        return None
    value = record.get("procStart") if record else None
    return str(value) if type(value) is int else text_value(value)


def _runs(pid: int, entry: Path) -> bool:
    """Whether the registered process is alive and its pid not reused."""
    if not _alive(pid):
        return False
    registered, actual = _registered_start(entry), _start_time(pid)
    return registered is None or actual is None or registered == actual


def running(account: Account) -> list[int]:
    """Process IDs of the sessions now running on this account.

    A missing registry is empty. One that cannot be listed raises OSError.
    """
    found = []
    for entry in folder_entries(account.home / "sessions"):
        name = re.fullmatch(r"([1-9][0-9]*)\.json", entry.name)
        if name and _runs(int(name[1]), Path(entry.path)):
            found.append(int(name[1]))
    return sorted(found)


def _content(record: dict) -> object:
    message = record.get("message")
    return message.get("content") if isinstance(message, dict) else None


def _user_text(record: dict) -> str | None:
    """What the person typed, without tool results and injected context."""
    if record.get("isMeta") or record.get("isSidechain"):
        return None
    content = _content(record)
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
    return "\n".join(text for text in texts if is_typed(text)) or None


@dataclass
class _Found:
    """What has been gathered from a transcript so far."""

    first: FirstMessage = field(default_factory=FirstMessage)
    title: str | None = None
    cwd: Path | None = None
    owners: dict[str, None] = field(default_factory=dict)  # an ordered set

    def wants(self, line: bytes) -> bool:
        """Whether the line is worth parsing: files can exceed 100 MB."""
        if b'"session-owner"' in line or b'"ai-title"' in line:
            return True
        if self.first.text is None and b'"user"' in line:
            return True
        return self.cwd is None and b'"cwd"' in line

    def take(self, record: dict) -> None:
        if self.cwd is None and (cwd := text_value(record.get("cwd"))):
            self.cwd = Path(cwd)
        kind = record.get("type")
        if kind == "session-owner":
            if owner := text_value(record.get("accountUuid")):
                self.owners[owner] = None
        elif kind == "ai-title":
            if title := text_value(record.get("aiTitle")):
                self.title = title_line(title) or self.title
        elif kind == "user":
            self.first.take(_content(record), _user_text(record))


def _scan(lines: Iterator[bytes]) -> _Found:
    found = _Found()
    for line in lines:
        if found.wants(line) and (record := parse_record(line)):
            found.take(record)
    return found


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
            state = parse_record(state_file(account).read_bytes())
        except OSError:
            return None
        oauth = state.get("oauthAccount") if state else None
        if not isinstance(oauth, dict):
            return None
        return text_value(oauth.get("accountUuid"))

    def signed_in(self, account: Account) -> bool:
        return succeeds(self, account, ("auth", "status"))

    def login_args(self) -> tuple[str, ...]:
        return ("auth", "login")

    def resume_args(self, session_id: str) -> tuple[str, ...]:
        return ("--resume", session_id)

    def sessions(self, account: Account, cwd: Path | None) -> Iterable[Path]:
        """Raises OSError if a folder is there but cannot be listed."""
        projects = account.home / "projects"
        if cwd is None:
            folders = [Path(e.path) for e in folder_entries(projects) if e.is_dir()]
        else:
            folders = [projects / project_dir_name(cwd)]
        return [
            Path(entry.path)
            for folder in folders
            for entry in folder_entries(folder)
            if entry.name.endswith(".jsonl")
        ]

    def read_session(self, path: Path) -> Session | None:
        """None if nobody typed anything in it, or it cannot be read."""
        try:
            with open(path, "rb") as file:
                stat = os.fstat(file.fileno())
                found = _scan(file)
        except OSError:
            return None
        if found.first.text is None:
            return None
        return Session(
            id=path.stem,
            tool=self.tool,
            path=path,
            cwd=found.cwd,
            title=found.title or fallback_title(found.first.text) or path.stem,
            updated=stat.st_mtime,
            size=stat.st_size,
            owners=tuple(found.owners),
            marker=found.first.marker,
        )

    def usage(self, account: Account) -> Usage:
        raise NotImplementedError("Claude usage is not read yet")
