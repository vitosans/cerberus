"""Claude Code: who is signed in, and what its session files say.

Only the state file, transcripts, prompt history and the running-session
folder are looked at, never a login file, and nothing is written.
"""

import os
import re
import time
from collections.abc import Iterable, Sequence
from pathlib import Path

from cerberus.adapters.base import (
    Part,
    Transcript,
    after_options,
    build_env,
    check_session_id,
    folder_entries,
    is_dangling,
    is_typed,
    only_untyped,
    parse_record,
    resolved,
    succeeds,
    text_value,
    title_line,
    usage_between_identities,
)
from cerberus.adapters.conversation_reader import (
    PATH_KEYS,
    ConversationReader,
    block_texts,
    named_paths,
    record_time,
)
from cerberus.adapters.query import (
    USAGE_TIMEOUT,
    UsageError,
    number,
    percent,
    run_tool,
)
from cerberus.conversation import Conversation
from cerberus.models import Account, Session, Tool, Usage, Window

# By session, when it was prompted, in milliseconds. None if a line does not say.
History = dict[str, frozenset[float | None]]

_PROC = Path("/proc")
_UNTYPED = "(no typed message)"
_USAGE_ARGS = (
    "-p",
    "/usage",
    "--output-format",
    "json",
    "--no-session-persistence",
)
_WRITE_ARGS = (
    *("-p", "--tools", "", "--strict-mcp-config", "--setting-sources", ""),
    *("--no-session-persistence", "--output-format", "json", "--model", "sonnet"),
)
_LIMIT_LINE = re.compile(
    r"^Current (?P<name>session|week \([^)\n]*\)): (?P<used>\S+)% used"
    r"(?P<rest>[^\n]*)$",
    re.MULTILINE,
)
# How /usage starts where the organisation sets no limits to show.
_SUBSCRIPTION = "You are currently using your subscription to power your Claude Code"
_CONTRIBUTING = "What's contributing to your usage?"
_ANY_LIMIT = re.compile(r"Current [^\n]*% used")
_RESETS = re.compile(r"· resets (.+?)\s*$")
# Not crossing a brace, so that an ID cut off by the next record ends there.
_HISTORY_ID = re.compile(rb'"sessionId"\s*:\s*"([^"\\{},\s]+)')


def _is_default_home(account: Account) -> bool:
    return account.home == Path.home() / ".claude"


def state_file(account: Account) -> Path:
    """The default account keeps its state beside its folder, not inside it."""
    folder = Path.home() if _is_default_home(account) else account.home
    return folder / ".claude.json"


def _dashes(char: re.Match) -> str:
    """One for each UTF-16 unit, as JavaScript replaces them."""
    return "--" if ord(char[0]) > 0xFFFF else "-"


def project_dir_name(cwd: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", _dashes, str(cwd))


def shares_folder_name(recorded: Path | None, cwd: Path) -> bool:
    """Whether these are two folders that Claude keeps under one name.

    Another name means the project was moved or continued elsewhere, which
    Claude still resumes from here.
    """
    if recorded is None or resolved(recorded) == resolved(cwd):
        return False
    return project_dir_name(recorded) == project_dir_name(cwd)


def _history_line(line: bytes) -> tuple[set[str], float | None]:
    """The sessions a history line names, even if it is cut or run together, and
    when they were prompted, if that is certain."""
    if b'"sessionId"' not in line:
        return set(), None
    if record := parse_record(line):
        found = text_value(record.get("sessionId"))
        return {found} if found else set(), number(record.get("timestamp"))
    ids = {found.decode("utf-8", "replace") for found in _HISTORY_ID.findall(line)}
    return ids, None


def prompt_history(account: Account) -> History:
    """The sessions this account was prompted in, and when.

    A folder without a history is a new account, so that is empty. If the folder
    itself is missing, or the history cannot be read, this raises OSError, since
    taking it as empty would hide evidence of who used a session.
    """
    history = account.home / "history.jsonl"
    found: dict[str, set[float | None]] = {}
    try:
        with open(history, "rb") as file:
            for line in file:
                ids, when = _history_line(line)
                for name in ids:
                    found.setdefault(name, set()).add(when)
    except FileNotFoundError:
        if not account.home.is_dir() or _is_dangling(history):
            raise
    return {name: frozenset(times) for name, times in found.items()}


def _proc_fields(pid: int) -> list[bytes] | None:
    """Fields after the process name in /proc/<pid>/stat, or None if unknown."""
    try:
        stat = (_PROC / str(pid) / "stat").read_bytes()
    except OSError:
        return None
    # The process name may hold spaces and ")", so count after the last ")".
    return stat.rpartition(b")")[2].split()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (ProcessLookupError, OverflowError):
        return False
    fields = _proc_fields(pid)
    return not (fields and fields[0] in (b"Z", b"X"))


def _start_time(pid: int) -> str | None:
    """When the process started, as Linux counts it, or None if unknown."""
    fields = _proc_fields(pid)
    return (
        fields[19].decode("ascii", "replace") if fields and len(fields) > 19 else None
    )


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


def parse_claude(text: str) -> tuple[Window, ...]:
    """The limits in what /usage printed. Lines without a number are left out."""
    windows = []
    for line in _LIMIT_LINE.finditer(text):
        try:
            used = number(float(line["used"]))
        except ValueError:
            continue
        if used is None:
            continue
        resets = _RESETS.search(line["rest"])
        left = percent(100 - used)
        windows.append(Window(line["name"], left, resets and resets[1]))
    return tuple(windows)


def _lists_no_limits(text: str) -> bool:
    return (
        text.lstrip().startswith(_SUBSCRIPTION)
        and _CONTRIBUTING in text
        and not _ANY_LIMIT.search(text)
    )


def _has_unread_limit(text: str) -> bool:
    """Whether a line that names a limit gives none, which would hide it."""
    return any(
        line.lstrip().startswith("Current ") and ":" in line and not parse_claude(line)
        for line in text.split("\n")
    )


def _usage_windows(output: bytes) -> tuple[Window, ...]:
    answer = parse_record(output)
    if answer is None or not isinstance(answer.get("result"), str):
        raise UsageError("could not read claude's answer")
    if answer.get("is_error") is not False:
        raise UsageError("claude reported an error")
    if _has_unread_limit(answer["result"]):
        raise UsageError("could not read claude's limits")
    windows = parse_claude(answer["result"])
    if not windows and not _lists_no_limits(answer["result"]):
        raise UsageError("no limits in claude's answer")
    return windows


class _ClaudeTranscript(Transcript):
    owner_tag = b'"session-owner"'
    parent_tag = b'"derived-from"'
    user_tag = b'"user"'

    def _is_evidence(self, line: bytes) -> bool:
        return self.parent_tag in line or super()._is_evidence(line)

    def wants(self, line: bytes) -> bool:
        return b'"ai-title"' in line or (self.cwd is None and b'"cwd"' in line)

    def take(self, record: dict) -> None:
        if self.cwd is None and (cwd := text_value(record.get("cwd"))):
            self.cwd = Path(cwd)
        kind = record.get("type")
        if kind == "session-owner":
            self.add_owner(record.get("accountUuid"))
        elif kind == "derived-from":
            self._add_parents(record.get("sessions"))
        elif kind == "ai-title":
            if title := text_value(record.get("aiTitle")):
                self.title = title_line(title) or self.title
        elif kind == "user":
            self.first.take(_content(record), _user_text(record))

    def _add_parents(self, sessions: object) -> None:
        """Damage counts as an owner record that names nobody."""
        if not isinstance(sessions, list):
            self.add_owner(None)
            return
        for entry in sessions:
            found = text_value(entry.get("id")) if isinstance(entry, dict) else None
            if found:
                self.parents[found] = None
            else:
                self.add_owner(None)


def read_transcript(path: Path) -> tuple[Session, bool]:
    """The session in a file, and whether anybody typed in it.

    If not, it can still name its owner, and the title says that nobody typed.
    Raises OSError if unreadable.
    """
    transcript = _ClaudeTranscript()
    transcript.read(path)
    typed = transcript.first.text is not None
    if not typed:
        transcript.first.text = _UNTYPED
        transcript.title = f"{_UNTYPED} {transcript.title}".rstrip()
    return transcript.session(Tool.CLAUDE, path, path.stem), typed


def untyped_session(path: Path) -> Session:
    """A session file as read_session gives it, but even if nobody typed in it."""
    return read_transcript(path)[0]


# What says most about a call, best first.
_TELLING_KEYS = (
    "command",
    *PATH_KEYS,
    "pattern",
    "url",
    "query",
    "prompt",
    "description",
)


def _what(inputs: dict) -> str:
    values = (*(inputs.get(key) for key in _TELLING_KEYS), *inputs.values())
    return next(filter(None, map(text_value, values)), "")


_INTERRUPTED = re.compile(r"\s*\[Request interrupted by user[^\]\n]*\]\s*")


class _ClaudeConversation(ConversationReader):
    tool = Tool.CLAUDE

    def __init__(self) -> None:
        super().__init__()
        self._has_own_title = False  # one the person gave

    def wants(self, line: bytes) -> bool:
        return (
            b'"user"' in line
            or b'"assistant"' in line
            or b'-title"' in line
            or (self.cwd is None and b'"cwd"' in line)
        )

    def take(self, record: dict) -> None:
        if self.cwd is None:
            self.set_cwd(record.get("cwd"))
        if record.get("isSidechain"):
            return
        kind = record.get("type")
        if kind == "user":
            self._take_user(record)
        elif kind == "assistant":
            self._take_assistant(record)
        elif kind == "custom-title":
            self._take_title(record.get("customTitle"), own=True)
        elif kind == "ai-title":
            self._take_title(record.get("aiTitle"), own=False)

    def _take_title(self, value: object, own: bool) -> None:
        title = text_value(value)
        if title and title.strip() and (own or not self._has_own_title):
            self.title, self._has_own_title = title, own

    def _take_user(self, record: dict) -> None:
        content = _content(record)
        if record.get("isCompactSummary") is True:
            self.summary = "\n".join(block_texts(content)) or self.summary
            return
        typed = _user_text(record)
        if typed and not _INTERRUPTED.fullmatch(typed):
            self.add_turn("user", typed, record_time(record))
        for block in content if isinstance(content, list) else ():
            if isinstance(block, dict) and block.get("type") == "tool_result":
                text = "\n".join(block_texts(block.get("content")))
                failed = block.get("is_error") is True
                self.add_result(block.get("tool_use_id"), text, failed)

    def _take_assistant(self, record: dict) -> None:
        content = _content(record)
        text = "\n\n".join(block_texts(content))
        self.add_turn("assistant", text, record_time(record))
        for block in content if isinstance(content, list) else ():
            if isinstance(block, dict) and block.get("type") == "tool_use":
                found = block.get("input")
                inputs = found if isinstance(found, dict) else {}
                self.add_call(
                    block.get("id"),
                    block.get("name"),
                    _what(inputs),
                    named_paths(inputs),
                )


_BESIDE_MESSAGES = (
    "session-owner",
    "derived-from",
    "ai-title",
    "summary",
    "system",
    "file-history-snapshot",
    "queue-operation",
)


def _part(record: dict) -> Part | None:
    kind = record.get("type")
    if kind == "user":
        return Part.QUESTION if isinstance(_content(record), str | list) else None
    if kind == "assistant":
        return Part.ANSWER
    return Part.OTHER if kind in _BESIDE_MESSAGES else None


def _transcripts(entries: Iterable[os.DirEntry]) -> list[Path]:
    return [Path(entry.path) for entry in entries if entry.name.endswith(".jsonl")]


def _listed(folder: Path) -> list[os.DirEntry]:
    """What is in the folder. Raises OSError if it is not there."""
    with os.scandir(folder) as entries:
        return list(entries)


_is_dangling = is_dangling


def _in_project(entry: os.DirEntry) -> list[Path]:
    """The transcripts in an entry of projects. Raises OSError if unknown."""
    if entry.is_dir():
        return _transcripts(_listed(Path(entry.path)))
    if _is_dangling(Path(entry.path)):
        raise FileNotFoundError(entry.path)
    return []


def transcripts_by_id(account: Account) -> tuple[dict[str, list[Path]], bool]:
    """The account's session files, and whether that is certainly all of them."""
    found: dict[str, list[Path]] = {}
    projects = account.home / "projects"
    try:
        entries = _listed(projects)
    except FileNotFoundError:
        return found, not _is_dangling(projects)
    except OSError:
        return found, False
    complete = True
    for entry in entries:
        try:
            paths = _in_project(entry)
        except OSError:
            complete = False
            continue
        for path in paths:
            found.setdefault(path.stem, []).append(path)
    return found, complete


class ClaudeAdapter:
    tool = Tool.CLAUDE
    binary = "claude"
    slow_identity = False
    has_identity = True
    scrub = (
        "CLAUDE_CONFIG_DIR",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_PROFILE",
        "ANTHROPIC_CONFIG_DIR",
        "ANTHROPIC_IDENTITY_TOKEN",
        "ANTHROPIC_IDENTITY_TOKEN_FILE",
        "ANTHROPIC_CUSTOM_HEADERS",
        "ANTHROPIC_UNIX_SOCKET",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
        "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
        "CLAUDE_CODE_SESSION_ACCESS_TOKEN",
        "CLAUDE_SECURESTORAGE_CONFIG_DIR",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_CODE_USE_GATEWAY",
        "CLAUDE_CODE_USE_ANTHROPIC_AWS",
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
        path = state_file(account)
        try:
            state = parse_record(path.read_bytes())
        except FileNotFoundError:
            return "" if is_dangling(path) else None
        except OSError:
            return ""
        if state is None:
            return ""
        if "oauthAccount" not in state:
            return None  # signed out
        oauth = state["oauthAccount"]
        found = oauth.get("accountUuid") if isinstance(oauth, dict) else None
        return text_value(found) or ""

    def signed_in(self, account: Account) -> bool:
        return succeeds(self, account, ("auth", "status"))

    def login_args(self) -> tuple[str, ...]:
        return ("auth", "login")

    def resume_args(self, session_id: str) -> tuple[str, ...]:
        return ("--resume", check_session_id(session_id))

    def prompt_args(self, prompt: str, before: Sequence[str]) -> tuple[str, ...]:
        return after_options(prompt, before)

    def write_args(self) -> tuple[str, ...]:
        return _WRITE_ARGS

    def sessions(self, account: Account, cwd: Path | None) -> Iterable[Path]:
        """Raises OSError if a folder is there but cannot be listed."""
        projects = account.home / "projects"
        if cwd is None:
            folders = [Path(e.path) for e in folder_entries(projects) if e.is_dir()]
        else:
            folders = [projects / project_dir_name(cwd)]
        return [
            path for folder in folders for path in _transcripts(folder_entries(folder))
        ]

    def read_session(self, path: Path) -> Session | None:
        """None if nobody typed anything in it. Raises OSError if unreadable."""
        session, typed = read_transcript(path)
        return session if typed else None

    def read_conversation(self, path: Path) -> Conversation:
        """Raises OSError if the file cannot be read."""
        reader = _ClaudeConversation()
        reader.read(path)
        return reader.conversation(path.stem)

    def is_untyped(self, path: Path) -> bool:
        return only_untyped(path, _part)

    def usage(self, account: Account, timeout: float = USAGE_TIMEOUT) -> Usage:
        env, _ = build_env(self, account, os.environ)
        try:
            output = run_tool((self.binary, *_USAGE_ARGS), env, timeout)
            windows = _usage_windows(output)
        except UsageError as error:
            return Usage(error=str(error))
        return Usage(windows, measured_at=time.time())

    def usage_and_identity(
        self, account: Account, timeout: float = USAGE_TIMEOUT
    ) -> tuple[Usage, str | None]:
        return usage_between_identities(self, account, timeout)
