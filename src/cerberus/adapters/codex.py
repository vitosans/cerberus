"""Codex: who it says is signed in, and what its session files say.

A session file names who made it, which says nothing about who is signed in
now. The login file is never looked at, and nothing is written.
"""

import os
import re
import time
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import replace
from pathlib import Path

from cerberus.adapters.base import (
    ANSWER_FILE,
    EMPTY_FOLDER,
    Part,
    Transcript,
    after_options,
    build_env,
    check_session_id,
    folder_entries,
    is_typed,
    only_untyped,
    parse_record,
    resolved,
    succeeds,
    text_value,
)
from cerberus.adapters.codex_server import Answer, ServerError, ask
from cerberus.adapters.conversation_reader import (
    ConversationReader,
    block_texts,
    named_paths,
    record_time,
    usable_id,
)
from cerberus.adapters.query import USAGE_TIMEOUT, number, percent, reset_text
from cerberus.conversation import Conversation
from cerberus.models import Account, Session, Tool, Usage, Window

_DATE_FOLDERS = 3  # year, month, day
_IDENTITY_TIMEOUT = 15.0
_WRITE_ARGS = (
    *("exec", "--sandbox", "read-only", "--ephemeral", "--skip-git-repo-check"),
    *("--ignore-user-config", "--ignore-rules", "--color", "never"),
    *("-C", EMPTY_FOLDER, "-o", ANSWER_FILE, "-"),
)
_NAMED_MINUTES = {300: "5h", 10080: "week"}
# For text in lower case: ignoring case in the pattern is ten times as slow.
_FAILED = re.compile(
    r'exit(?:(?:ed)? (?:with )?(?:code|status):? |_code\\?"\s{0,5}:\s{0,5}-?)[1-9]'
)
_LINES_WITH_EXIT = 5  # an output starts with its code; later text can quote one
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


def _ran_by_itself(meta: dict) -> bool:
    """Whether it was codex exec, or a sub-agent, whose source is no text."""
    source = meta.get("source")
    return source == "exec" or not isinstance(source, str | None)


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


def _part(record: dict) -> Part | None:
    if _payload(record, "session_meta"):
        return Part.OTHER
    item = _payload(record, "response_item")
    if not item:
        return None
    if item.get("type") != "message" or item.get("role") == "assistant":
        return Part.ANSWER
    if item.get("role") == "user":
        return Part.QUESTION if isinstance(item.get("content"), list) else None
    return Part.OTHER  # instructions that Codex adds


def session_creators(account: Account) -> Counter[str]:
    """The logins that started the account's sessions, and how many each.

    Reads one line of each file, so not what a session took over from another.
    Files that are unreadable or name nobody are left out. Raises OSError if a
    folder is there but cannot be listed.
    """
    found = Counter()
    for path in CodexAdapter().sessions(account, None):
        try:
            creator = text_value(_first_meta(path).get("creator_account_id"))
        except OSError:
            continue
        if creator:
            found[creator] += 1
    return found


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


def _limit(name: str, left: float, raw: dict) -> Window:
    reset = number(raw.get("resetsAt"))
    resets = None if reset is None else reset_text(reset)
    return Window(name, percent(left), resets, reset)


def _window(raw: object) -> Window | None:
    if not isinstance(raw, dict):
        return None
    used = number(raw.get("usedPercent"))
    minutes = number(raw.get("windowDurationMins")) or number(raw.get("windowMinutes"))
    if used is None or minutes is None or minutes <= 0:
        return None
    return _limit(_window_name(minutes), 100 - used, raw)


def _spending(raw: object) -> Window | None:
    left = number(raw.get("remainingPercent")) if isinstance(raw, dict) else None
    return None if left is None else _limit("spending", left, raw)


def _credits(raw: object) -> float | None:
    if not isinstance(raw, dict):
        return None
    if raw.get("unlimited") is True:
        return float("inf")
    balance = raw.get("balance")
    if raw.get("hasCredits") is not True or not isinstance(balance, str):
        return None
    try:
        found = number(float(balance))
    except ValueError:
        return None
    return found if found is not None and found >= 0 else None


def parse_codex(rate_limits: dict) -> Usage:
    """The limits in Codex's answer, which does not say when it was measured.

    One that cannot be read spoils the answer, as it could be the tightest.
    """
    readers = {"primary": _window, "secondary": _window, "individualLimit": _spending}
    found = {key: rate_limits.get(key) for key in readers}
    present = {key: raw for key, raw in found.items() if raw is not None}
    windows = tuple(filter(None, (readers[key](raw) for key, raw in present.items())))
    credits = _credits(rate_limits.get("credits"))
    if len(windows) < len(present) or not (windows or credits is not None):
        return Usage(error="could not read Codex's limits")
    return Usage(windows, credits)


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


def _command(inputs: dict) -> str | None:
    """The command in a call's input, which can be a list of its words."""
    found = inputs.get("command") or inputs.get("cmd")
    if isinstance(found, list):
        return " ".join(word for word in found if isinstance(word, str)) or None
    return text_value(found)


def _exit_code(text: str) -> int | None:
    """The exit code in an output that is a JSON object, if it gives one."""
    if not text.lstrip().startswith("{"):
        return None
    output = parse_record(text) or {}
    metadata = output.get("metadata")
    for found in (metadata if isinstance(metadata, dict) else {}, output):
        if type(code := found.get("exit_code")) is int:
            return code
    return None


def _says_failed(text: str) -> bool:
    """Whether a call's output says that it exited with a code other than 0."""
    if (code := _exit_code(text)) is not None:
        return code != 0
    start = "\n".join(text.split("\n", _LINES_WITH_EXIT)[:_LINES_WITH_EXIT])
    return _FAILED.search(start.lower()) is not None


class _CodexConversation(ConversationReader):
    tool = Tool.CODEX

    def __init__(self) -> None:
        super().__init__()
        self.id: str | None = None

    def wants(self, line: bytes) -> bool:
        return (
            self.at_start  # later metadata is that of a session it continues
            or b'"response_item"' in line
            or b'"compacted"' in line
        )

    def take(self, record: dict) -> None:
        if self.at_start:
            meta = _payload(record, "session_meta")
            self.id = usable_id(meta.get("id"))
            self.set_cwd(meta.get("cwd"))
        self._take_summary(_payload(record, "compacted").get("message"))
        item = _payload(record, "response_item")
        kind = text_value(item.get("type")) or ""
        if kind == "message":
            self._take_message(item, record_time(record))
        elif kind in ("custom_tool_call_output", "function_call_output"):
            text = "\n".join(block_texts(item.get("output"), "input_text"))
            self.add_result(item.get("call_id"), text, _says_failed(text))
        elif kind in ("custom_tool_call", "function_call", "local_shell_call"):
            self._take_call(kind, item)
        elif "compact" in kind:
            self._take_summary(item.get("summary"))
            self._take_summary(item.get("message"))

    def _take_summary(self, value: object) -> None:
        self.summary = text_value(value) or self.summary

    def _take_message(self, item: dict, when: float | None) -> None:
        role = item.get("role")
        if role == "user":
            self.add_turn("user", _user_text(item), when)
        elif role == "assistant":
            texts = block_texts(item.get("content"), "output_text")
            self.add_turn("assistant", "\n\n".join(texts), when)

    def _take_call(self, kind: str, item: dict) -> None:
        name, paths = item.get("name"), ()
        if kind == "custom_tool_call":
            what = text_value(item.get("input"))
        elif kind == "function_call":
            what = text_value(item.get("arguments"))
            inputs = parse_record(what or "") or {}
            what, paths = _command(inputs) or what, named_paths(inputs)
        else:
            action = item.get("action")
            name = "local_shell"  # the record gives none
            what = _command(action) if isinstance(action, dict) else None
        failed = item.get("status") not in (None, "completed")
        self.add_call(item.get("call_id"), name, what or "", paths, failed)


def _identity(answer: Answer) -> str | None:
    return (answer.account_id or "") if answer.signed_in else None


def _usage(answer: Answer) -> Usage:
    if not answer.signed_in:
        return Usage(error="not signed in")
    if answer.rate_limits is None:
        return Usage(error="no limits in codex's answer")
    usage = parse_codex(answer.rate_limits)
    return usage if usage.error else replace(usage, measured_at=time.time())


class CodexAdapter:
    tool = Tool.CODEX
    binary = "codex"
    scrub = (
        "CODEX_HOME",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "CODEX_ACCESS_TOKEN",
        "OPENAI_BASE_URL",
    )
    slow_identity = True
    has_identity = True

    def env(self, account: Account) -> dict[str, str]:
        if account.home == Path.home() / ".codex":
            return {}
        return {"CODEX_HOME": str(account.home)}

    def _ask(self, account: Account, timeout: float) -> Answer:
        env, _ = build_env(self, account, os.environ)
        return ask(account, env, timeout)

    def identity(self, account: Account) -> str | None:
        """As Codex itself says. "" for an API key too, which names nobody."""
        try:
            return _identity(self._ask(account, _IDENTITY_TIMEOUT))
        except ServerError:
            return ""

    def signed_in(self, account: Account) -> bool:
        return succeeds(self, account, ("login", "status"))

    def login_args(self) -> tuple[str, ...]:
        return ("login",)

    def resume_args(self, session_id: str) -> tuple[str, ...]:
        return ("resume", check_session_id(session_id))

    def prompt_args(self, prompt: str, before: Sequence[str]) -> tuple[str, ...]:
        return after_options(prompt, before)

    def write_args(self) -> tuple[str, ...]:
        return _WRITE_ARGS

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
        if wanted is None:
            return []
        return [path for path in paths if _is_in(path, wanted)]

    def read_session(self, path: Path) -> Session | None:
        """None if nobody typed anything in it, or it ran by itself.

        Raises OSError if the file cannot be read.
        """
        meta = _first_meta(path)
        if _ran_by_itself(meta):
            return None
        transcript = _CodexTranscript()
        transcript.read(path)
        if not meta:
            transcript.add_owner(None)
        if cwd := text_value(meta.get("cwd")):
            transcript.cwd = Path(cwd)
        session_id = text_value(meta.get("id")) or _file_id(path)
        return transcript.session(self.tool, path, session_id)

    def read_conversation(self, path: Path) -> Conversation:
        """Raises OSError if the file cannot be read."""
        reader = _CodexConversation()
        reader.read(path)
        return reader.conversation(reader.id or _file_id(path))

    def is_untyped(self, path: Path) -> bool:
        """Also for one that ran by itself, which is not a session to list."""
        return _ran_by_itself(_first_meta(path)) or only_untyped(path, _part)

    def usage(self, account: Account, timeout: float = USAGE_TIMEOUT) -> Usage:
        return self.usage_and_identity(account, timeout)[0]

    def usage_and_identity(
        self, account: Account, timeout: float = USAGE_TIMEOUT
    ) -> tuple[Usage, str | None]:
        """From one answer, so the numbers are that login's."""
        try:
            answer = self._ask(account, timeout)
        except ServerError as error:
            return Usage(error=str(error)), ""
        return _usage(answer), _identity(answer)
