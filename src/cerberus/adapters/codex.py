"""Codex: who made the sessions, and what their files say.

Only session files are looked at, never the login file, and nothing is written.
"""

import re
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from cerberus.adapters.base import (
    Transcript,
    folder_entries,
    is_typed,
    parse_record,
    resolved,
    succeeds,
    text_value,
)
from cerberus.adapters.query import (
    USAGE_TIMEOUT,
    UsageError,
    number,
    percent,
    reset_text,
)
from cerberus.models import Account, Session, Tool, Usage, Window

_DATE_FOLDERS = 3  # year, month, day
_USAGE_FILES = 20
_NAMED_MINUTES = {300: "5h", 10080: "week"}
_FILE_NAME = re.compile(r"rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-(.+)")


def _payload(record: dict | None, kind: str) -> dict:
    """The payload of a record of this kind, otherwise nothing."""
    payload = record.get("payload") if record and record.get("type") == kind else None
    return payload if isinstance(payload, dict) else {}


def _first_meta(path: Path) -> dict:
    """The session's own metadata, which is always its first record.

    Empty if that record is damaged. Raises OSError if the file is unreadable.
    """
    with open(path, "rb") as file:
        return _payload(parse_record(file.readline()), "session_meta")


def _created(path: Path) -> tuple[str, ...]:
    """Sorts by creation: the date folders, then the time in the file name."""
    return path.parts[-_DATE_FOLDERS - 1 :]


def _file_id(path: Path) -> str:
    """The session ID in the file name, for when its metadata is damaged."""
    named = _FILE_NAME.fullmatch(path.stem)
    return named[1] if named else path.stem


def _is_in(path: Path, folder: str | None) -> bool:
    """Whether the session ran in the folder. Unreadable files are left out."""
    try:
        cwd = text_value(_first_meta(path).get("cwd"))
    except OSError:
        return False
    return cwd is not None and resolved(cwd) == folder


def _kinds(payload: dict) -> list | None:
    """What each content item is, where Codex recorded it."""
    metadata = payload.get("internal_chat_message_metadata_passthrough")
    kinds = metadata.get("content_item_kinds") if isinstance(metadata, dict) else None
    return kinds if isinstance(kinds, list) else None


def _user_text(payload: dict) -> str | None:
    """What the person typed, without AGENTS.md and injected context."""
    content = payload.get("content")
    if not isinstance(content, list):
        return None
    texts = [item.get("text") if isinstance(item, dict) else None for item in content]
    kinds = _kinds(payload)
    if kinds is None:
        typed = [
            text
            for text in texts
            if is_typed(text) and not text.lstrip().startswith("# AGENTS.md")
        ]
    else:
        typed = [
            text
            for text, kind in zip(texts, kinds, strict=False)
            if kind == "user.text" and isinstance(text, str)
        ]
    return "\n".join(typed) or None


def _window_name(minutes: float) -> str:
    if minutes in _NAMED_MINUTES:
        return _NAMED_MINUTES[minutes]
    days = minutes / 1440
    return f"{days:g}d" if days.is_integer() else f"{minutes / 60:g}h"


def _window(raw: object) -> Window | None:
    if not isinstance(raw, dict):
        return None
    used = number(raw.get("used_percent"))
    minutes = number(raw.get("window_minutes"))
    if used is None or minutes is None or minutes <= 0:
        return None
    reset = number(raw.get("resets_at"))
    resets = None if reset is None else reset_text(reset)
    return Window(_window_name(minutes), percent(100 - used), resets, reset)


def _credits(raw: object) -> float | None:
    if not isinstance(raw, dict):
        return None
    if raw.get("unlimited") is True:
        return float("inf")
    balance = raw.get("balance")
    if raw.get("has_credits") is not True or not isinstance(balance, str):
        return None
    try:
        found = number(float(balance))
    except ValueError:
        return None
    return found if found is not None and found >= 0 else None


def parse_codex(rate_limits: dict) -> Usage:
    """The limits in one rate_limits record. When it was measured is not in it."""
    raw = [rate_limits.get(key) for key in ("primary", "secondary")]
    present = [item for item in raw if item is not None]
    windows = tuple(window for window in map(_window, present) if window)
    credits = _credits(rate_limits.get("credits"))
    if not windows and (present or credits is None):
        return Usage(error="could not read Codex's limits")
    return Usage(windows, credits)


def _limits_in(path: Path, identity: str) -> tuple[dict, object] | None:
    """The last rate limits and their time, if the whole file is this login's.

    A session that continues another holds that one's records too.
    """
    found = None
    with open(path, "rb") as file:
        for line in file:
            meta = b'"session_meta"' in line
            if not meta and b'"token_count"' not in line:
                continue
            record = parse_record(line)
            if meta and (record is None or record.get("type") == "session_meta"):
                owner = _payload(record, "session_meta").get("creator_account_id")
                if owner != identity:
                    return None
            payload = _payload(record, "event_msg")
            limits = payload.get("rate_limits")
            if payload.get("type") == "token_count" and isinstance(limits, dict):
                found = limits, record.get("timestamp")
    return found


def _modified(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0


def _latest_limits(paths: Iterable[Path], identity: str) -> tuple[dict, object]:
    for path in sorted(paths, key=_modified, reverse=True)[:_USAGE_FILES]:
        try:
            # The first record is checked first: most other files end here.
            if _first_meta(path).get("creator_account_id") != identity:
                continue
            found = _limits_in(path, identity)
        except OSError:
            continue  # an older one is shown with its age
        if found:
            return found
    raise UsageError("no recent Codex session")


def _measured(timestamp: object) -> float:
    try:
        return datetime.fromisoformat(str(timestamp)).timestamp()
    except ValueError:
        raise UsageError("Codex did not say when its limits were read") from None


class _CodexTranscript(Transcript):
    owner_tag = b'"session_meta"'
    user_tag = b'"user"'

    def take(self, record: dict) -> None:
        # A session that continues another holds that one's metadata too, and
        # with it content of that one's owner.
        if record.get("type") == "session_meta":
            meta = _payload(record, "session_meta")
            self.add_owner(meta.get("creator_account_id"))
        message = _payload(record, "response_item")
        if message.get("type") == "message" and message.get("role") == "user":
            self.first.take(message.get("content"), _user_text(message))


class CodexAdapter:
    tool = Tool.CODEX
    binary = "codex"
    scrub = ("CODEX_HOME", "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL")

    def env(self, account: Account) -> dict[str, str]:
        if account.home == Path.home() / ".codex":
            return {}
        return {"CODEX_HOME": str(account.home)}

    def identity(self, account: Account) -> str | None:
        """Who made the session created last: no other file may be read.

        Its modification time is no guide, as resuming keeps the creator. ""
        if that session does not say, since an older one may name someone else.
        """
        try:
            newest = max(self.sessions(account, None), key=_created, default=None)
            if newest is None:
                return None
            meta = _first_meta(newest)
        except OSError:
            return ""
        return text_value(meta.get("creator_account_id")) or ""

    def signed_in(self, account: Account) -> bool:
        return succeeds(self, account, ("login", "status"))

    def login_args(self) -> tuple[str, ...]:
        return ("login",)

    def resume_args(self, session_id: str) -> tuple[str, ...]:
        return ("resume", session_id)

    def sessions(self, account: Account, cwd: Path | None) -> Iterable[Path]:
        """Raises OSError if a folder is there but cannot be listed."""
        folders = [account.home / "sessions"]
        for _ in range(_DATE_FOLDERS):
            folders = [
                Path(entry.path)
                for folder in folders
                for entry in folder_entries(folder)
                if entry.is_dir()
            ]
        paths = [
            Path(entry.path)
            for folder in folders
            for entry in folder_entries(folder)
            if entry.name.endswith(".jsonl")
        ]
        if cwd is None:
            return paths
        wanted = resolved(cwd)
        return [path for path in paths if _is_in(path, wanted)]

    def read_session(self, path: Path) -> Session | None:
        """None if nobody typed anything in it, or it is a codex exec run.

        Raises OSError if the file cannot be read.
        """
        meta = _first_meta(path)
        if meta.get("source") == "exec":
            return None
        transcript = _CodexTranscript()
        transcript.read(path)
        if not meta:
            transcript.add_owner(None)
        if cwd := text_value(meta.get("cwd")):
            transcript.cwd = Path(cwd)
        session_id = text_value(meta.get("id")) or _file_id(path)
        return transcript.session(self.tool, path, session_id)

    def usage(self, account: Account, timeout: float = USAGE_TIMEOUT) -> Usage:
        """From the session files: Codex is not run, so nothing can time out."""
        identity = self.identity(account)
        if identity == "":
            return Usage(error="cannot tell which login is signed in")
        try:
            if identity is None:
                raise UsageError("no recent Codex session")
            paths = self.sessions(account, None)
            limits, timestamp = _latest_limits(paths, identity)
            usage = parse_codex(limits)
            if usage.error:
                return usage
            return replace(usage, measured_at=_measured(timestamp))
        except OSError:
            return Usage(error="cannot read the Codex sessions")
        except UsageError as error:
            return Usage(error=str(error))
