"""The only way a tool is started, so that no start skips the label check."""

import os
import shutil
import signal
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType

from cerberus.adapters import adapter_for, build_env
from cerberus.confirm import confirm
from cerberus.models import Account, Label, Session, Tool
from cerberus.policy import Decision, account_label, decide_resume, decide_start
from cerberus.store import Store

# Logins already read, by login_key.
Seen = Mapping[tuple[Tool, Path], str | None]

_REFUSED = 1
_CANNOT_EXEC = 126
_MISSING = 127
# Python ignores these for itself, and what is ignored stays so in the tool.
_IGNORED_BY_PYTHON = (signal.SIGPIPE, signal.SIGXFSZ)


@dataclass(frozen=True)
class Command:
    argv: tuple[str, ...]
    env: dict[str, str]
    removed: tuple[str, ...]


class ToolMissing(Exception):
    """The tool's program cannot be found."""


@dataclass(frozen=True)
class _Pin:
    folder: Path
    name: str
    label: Label
    identity: str | None
    exists: bool


@dataclass(frozen=True)
class _Review:
    """What was found before a start: who is signed in and what to ask."""

    account: Account
    pin: _Pin | None
    lines: tuple[str, ...]
    crossing: Label | None
    refused: bool


def build(account: Account, args: Sequence[str], environ: Mapping[str, str]) -> Command:
    adapter = adapter_for(account.tool)
    env, removed = build_env(adapter, account, environ)
    return Command((adapter.binary, *account.extra_args, *args), env, removed)


def find_program(binary: str, env: Mapping[str, str]) -> str:
    """Absolute path of binary, fixed before the working folder changes."""
    found = shutil.which(binary, path=env.get("PATH", os.defpath))
    if found is None:
        raise ToolMissing(f"{binary} is not installed or not on PATH")
    return os.path.abspath(found)


def login_key(account: Account) -> tuple[Tool, Path]:
    return account.tool, account.home


def read_login(account: Account, *, quiet: bool = False) -> str | None:
    """Who is signed in to the account now, saying so if it takes a while."""
    adapter = adapter_for(account.tool)
    if adapter.slow_identity and not quiet and sys.stderr.isatty():
        _report(f"Checking who is signed in to {account.name}…")
    return adapter.identity(account)


def _read_logins(
    account: Account, pinned: Account | None, seen: Seen, *, quiet: bool = False
) -> Seen:
    """Both accounts' logins, each read once and not at all if already seen."""
    found = dict(seen)
    for each in filter(None, (account, pinned)):
        if login_key(each) not in found:
            found[login_key(each)] = read_login(each, quiet=quiet)
    return found


def _current(account: Account, store: Store, logins: Seen) -> Account:
    """The account as whoever is signed in to it."""
    identity = logins[login_key(account)]
    label = account_label(
        account, identity, lambda found: store.identity_label(account.tool, found)
    )
    return replace(account, identity=identity, label=label)


def _look(
    account: Account, folder: Path, store: Store, seen: Seen, *, quiet: bool = False
) -> tuple[Account, _Pin | None]:
    """The account and the folder's pin, as whoever is signed in to them now."""
    found = store.pin_for(folder)
    pinned = store.accounts().get(found[1]) if found else None
    logins = _read_logins(account, pinned, seen, quiet=quiet)
    current = _current(account, store, logins)
    if found is None:
        return current, None
    if pinned is None:
        return current, _Pin(*found, Label.UNKNOWN, None, exists=False)
    now = _current(pinned, store, logins)
    return current, _Pin(*found, now.label, now.identity, exists=True)


def _one_line(text: object) -> str:
    """Keep a name, title or path from passing itself off as more lines."""
    return " ".join(str(text).split())


def _why_unknown(account: Account) -> str:
    name = _one_line(account.name)
    if account.identity == "":
        return (
            f"The login of account {name} could not be read, so it could be anyone's."
        )
    return f"Cerberus could not tell whether account {name} is work or personal."


def _crossing_lines(
    account: Account, content: Label, resume: Session | None
) -> list[str]:
    subject = "this session" if resume else "what is being sent"
    name = _one_line(account.name)
    lines = []
    if content is Label.UNKNOWN:
        lines.append(f"Could not tell whether {subject} is work or personal.")
    lines.append(
        f"{content} → {account.label}: {subject} is {content}, "
        f"account {name} is {account.label}."
    )
    if resume:
        lines.append(f"Session title: {_one_line(resume.title)}")
    return lines


def _pin_line(account: Account, pin: _Pin) -> str:
    missing = "" if pin.exists else ", no such account"
    return (
        f"Folder {_one_line(pin.folder)} is pinned to {_one_line(pin.name)} "
        f"({pin.label}{missing}). Account {_one_line(account.name)} is "
        f"{account.label}, and the agent can read the whole folder."
    )


def _record_crossing(
    store: Store, account: Account, content: Label, resume: Session | None
) -> None:
    """Log a confirmed crossing and, for a session, remember the yes.

    A yes is not remembered for a login that could not be read, as it could be
    anyone's.
    """
    session = {"session": resume.id} if resume else {}
    store.log_crossing(
        source=content.value,
        destination=account.label.value,
        account=account.name,
        tool=account.tool.value,
        **session,
    )
    if resume and account.identity != "":
        store.add_consent(resume.id, account)


def _review(
    account: Account,
    folder: Path,
    store: Store,
    resume: Session | None,
    content: Label | None,
    seen: Seen,
) -> _Review:
    """Apply the policy. Only ALLOW passes silently and REFUSE is never asked."""
    current, pin = _look(account, folder, store, seen)
    decisions: list[Decision] = []
    lines: list[str] = []
    crossing = None
    if resume is not None or content is not None:
        moving = Label.UNKNOWN if content is None else content
        consented = resume is not None and store.has_consent(resume.id, current)
        decisions.append(decide_resume(moving, current.label, consented))
        if decisions[-1] is not Decision.ALLOW:
            crossing = moving
            lines = _crossing_lines(current, moving, resume)
    if pin:
        decisions.append(decide_start(current.label, pin.label))
        if decisions[-1] is not Decision.ALLOW:
            lines.append(_pin_line(current, pin))
    if lines and current.label is Label.UNKNOWN:
        lines = [_why_unknown(current), *lines]
    refused = Decision.REFUSE in decisions
    return _Review(current, pin, tuple(lines), crossing, refused)


def _approved(
    account: Account,
    folder: Path,
    store: Store,
    resume: Session | None,
    content: Label | None,
    ask: Callable[[Sequence[str]], bool],
    seen: Seen,
    declined: Callable[[Label], object],
) -> bool:
    """Ask at most once about the pin and the crossing together."""
    if resume is None and content is None and store.pin_for(folder) is None:
        return True  # nothing depends on who is signed in
    review = _review(account, folder, store, resume, content, seen)
    if review.refused:
        _report("Refused: these labels may not be mixed.")
        return False
    if not review.lines:
        return True
    if not ask([*review.lines, "Start anyway?"]):
        _report("Not started.")
        if resume and review.crossing is not None:
            declined(review.account.label)
        return False
    # The yes covers the logins it was asked about, and no others.
    now = _look(account, folder, store, {}, quiet=True)
    if now != (review.account, review.pin):
        _report("Refused: the login changed while the question was open.")
        return False
    if review.crossing is not None:
        _record_crossing(store, review.account, review.crossing, resume)
    return True


def _report(message: str) -> None:
    print(_one_line(message), file=sys.stderr, flush=True)


@contextmanager
def _usual_signals() -> Iterator[None]:
    """For the moment of the start, as Cerberus goes on if that fails."""
    before = {each: signal.signal(each, signal.SIG_DFL) for each in _IGNORED_BY_PYTHON}
    try:
        yield
    finally:
        for each, handler in before.items():
            signal.signal(each, handler)


def _replace_process(
    command: Command, program: str, folder: Path, exec_: Callable
) -> int:
    try:
        os.chdir(folder)
        # The tool must see the folder that was checked, not the caller's.
        env = {k: v for k, v in command.env.items() if k != "OLDPWD"}
        env["PWD"] = os.getcwd()
    except OSError as error:
        _report(f"cannot change folder: {error}")  # error quotes the path
        return _REFUSED
    try:
        with _usual_signals():
            exec_(program, list(command.argv), env)
    except (OSError, ValueError) as error:
        _report(f"cannot start {command.argv[0]}: {error}")
        return _CANNOT_EXEC
    return 0


def start(
    account: Account,
    args: Sequence[str],
    cwd: Path,
    store: Store,
    *,
    resume: Session | None = None,
    content: Label | None = None,
    seen: Seen = MappingProxyType({}),
    declined: Callable[[Label], object] = lambda label: None,
    exec_: Callable = os.execvpe,
    ask: Callable[[Sequence[str]], bool] = confirm,
) -> int:
    """Replace this process with the tool, after any question it needs.

    A login in seen is not read again before the question, only after a yes.
    declined is called after a no to the session, with the account's label now.
    Returns only if refused or the folder cannot be used (1), the program
    cannot be run (126) or it is missing (127). A stand-in exec_ that returns
    gives 0. Raises ValueError for a session of another tool.
    """
    if resume and resume.tool is not account.tool:
        raise ValueError(
            f"cannot resume a {resume.tool.value} session with {account.tool.value}"
        )
    adapter = adapter_for(account.tool)
    resumed = adapter.resume_args(resume.id) if resume else ()
    command = build(account, (*resumed, *args), os.environ)
    try:
        program = find_program(adapter.binary, command.env)
    except ToolMissing as error:
        _report(str(error))
        return _MISSING
    if not _approved(account, cwd, store, resume, content, ask, seen, declined):
        return _REFUSED
    if command.removed:
        _report(f"Removed inherited variables: {', '.join(command.removed)}")
    return _replace_process(command, program, cwd, exec_)
