"""Doctor's checks of an account: its tool, its login and its sessions.

A check only looks. What it returns may hold a fix, which nothing here calls.
Login files are never opened, and no login is shown in full.
"""

import os
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from cerberus.adapters import adapter_for
from cerberus.adapters.agy import has_transcripts
from cerberus.adapters.codex import session_creators
from cerberus.launch import ToolMissing
from cerberus.migrate_files import short
from cerberus.migrate_texts import count_text
from cerberus.models import Account, Label, Tool
from cerberus.sessions import SessionIndex
from cerberus.store import Store

_TRIES = 5  # sessions read before the format counts as changed
_SETTLED = 10.0  # seconds without a change after which a session is whole
_ID_SHOWN = 8
OTHERS = 0o077  # permissions of anyone but the owner
_LOGIN_FILES = {
    Tool.CLAUDE: (".credentials.json",),
    Tool.CODEX: ("auth.json",),
    Tool.AGY: ("antigravity-oauth-token", "../antigravity-oauth-token"),
}

Status = Literal["ok", "note", "warn", "fail"]


@dataclass(frozen=True)
class Check:
    name: str
    status: Status
    detail: str
    fix: Callable[[], None] | None = None  # raises OSError if it cannot be done
    change: tuple[str, ...] = ()  # what the fix changes, in lines to show first
    of_claude: bool = False  # whether that belongs to Claude
    group: str = ""


@dataclass(frozen=True)
class Login:
    """Who a tool says is signed in to an account."""

    signed_in: bool
    identity: str | None  # as the adapter gives it


def label_command(account: Account, label: str = "work|personal") -> str:
    return f"cerberus account label {account.name} {label}"


# Accounts


def tool(account: Account, version: Callable[[], str | None]) -> Check:
    binary = adapter_for(account.tool).binary
    try:
        found = version()
    except ToolMissing as error:
        return Check("tool", "fail", f"{error}. Install it, or correct PATH")
    except TimeoutError:
        return Check("tool", "fail", f"{binary} did not give its version in time")
    if found is None:
        advice = f"See what it prints: {binary} --version"
        return Check("tool", "fail", f"{binary} gave no version. {advice}")
    return Check("tool", "ok", f"{binary} {found}")


def login(account: Account, ask: Callable[[], Login], store: Store) -> list[Check]:
    """Whether somebody is signed in, whether it is who it should be, and the label."""
    adapter = adapter_for(account.tool)
    try:
        found = ask()
    except ToolMissing as error:
        reason = f"cannot tell who is signed in: {error}"
    except TimeoutError:
        reason = f"{adapter.binary} did not say in time whether it is signed in"
    else:
        reason = ""
    if not reason and not found.signed_in:
        command = f"cerberus run {account.name} -- {' '.join(adapter.login_args())}"
        reason = f"not signed in, or {adapter.binary} did not say. Sign in: {command}"
    if reason:
        # agy never says who it is, signed in or not.
        who = [_identity(account, None)] if account.tool is Tool.AGY else []
        return [Check("login", "fail", reason), *who, _label(account, None, store)]
    return [
        Check("login", "ok", "signed in"),
        _identity(account, found.identity),
        _label(account, found.identity, store),
    ]


def _identity(account: Account, identity: str | None) -> Check:
    if account.tool is Tool.AGY:
        detail = "cannot verify: agy does not say who is signed in"
        return Check("identity", "ok", detail)
    if not identity:
        detail = (
            "the login cannot be read, so Cerberus cannot tell whose it is. Sign in "
            f"again with {account.tool}, not with an API key"
        )
    elif account.identity is None:
        detail = f"not recorded yet. Record it: {label_command(account)}"
    elif identity != account.identity:
        detail = (
            "a different login than the recorded one. If that is right: "
            f"{label_command(account)}"
        )
    else:
        return Check("identity", "ok", "the recorded login")
    return Check("identity", "warn", detail)


def _label(account: Account, identity: str | None, store: Store) -> Check:
    """Of the login, or without one that can be read, of the recorded one."""
    login = identity or account.identity
    if account.label is Label.UNKNOWN:
        detail = f"the account has no label. Set it: {label_command(account)}"
        return Check("label", "warn", detail)
    if login is None:
        whose = " for its folder" if account.tool is Tool.AGY else ""
        return Check("label", "ok", f"{account.label}{whose}")
    known = store.identity_label(account.tool, login)
    if known is Label.UNKNOWN:
        detail = f"this login has no label. Set it: {label_command(account)}"
        return Check("label", "warn", detail)
    if known is not account.label:
        detail = (
            f"this login is labelled {known}, but the account {account.label}. "
            f"Set both: {label_command(account)}"
        )
        return Check("label", "warn", detail)
    return Check("label", "ok", str(known))


def login_file(account: Account) -> Check:
    """By its permissions only."""
    open_to_others, count = [], 0
    for name in _LOGIN_FILES[account.tool]:
        path = Path(os.path.normpath(account.home / name))
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            continue
        except OSError as error:
            detail = f"cannot look at {short(path)}: {error.strerror}"
            return Check("login file", "warn", detail)
        count += 1
        if mode & OTHERS:
            open_to_others.append(path)
    if open_to_others:
        paths = " ".join(shlex.quote(str(path)) for path in open_to_others)
        detail = f"others can use it. Make it private: chmod 600 {paths}"
        return Check("login file", "fail", detail)
    return Check("login file", "ok", "private" if count else "none in its folder")


def sessions(account: Account, index: SessionIndex) -> Check:
    """Whether Cerberus still understands what the tool writes."""
    changed = "the format may have changed, so Cerberus may need an update"
    try:
        found = index.try_newest(account, _TRIES, _SETTLED)
        unlisted = account.tool is Tool.AGY and has_transcripts(account)
    except OSError as error:
        detail = f"cannot list its sessions: {error.strerror}"
        return Check("sessions", "fail", detail)
    tried = f"{found.tried} tried"
    if found.readable:
        return Check("sessions", "ok", f"the newest can be read ({tried})")
    if found.tried:
        return Check("sessions", "fail", f"none can be read ({tried}): {changed}")
    if found.listed:
        detail = "none to try: they are being written to, or were not typed in"
        return Check("sessions", "ok", detail)
    if unlisted:
        detail = f"agy's list of conversations cannot be read: {changed}"
        return Check("sessions", "fail", detail)
    return Check("sessions", "ok", "no sessions yet")


def past_logins(account: Account, store: Store) -> list[Check]:
    """Logins without a label, whose sessions therefore count as unknown."""
    try:
        creators = session_creators(account)
    except OSError as error:
        detail = f"cannot list its sessions: {error.strerror}"
        return [Check("past logins", "fail", detail)]
    found = [
        Check(
            "past logins",
            "warn",
            f"login {identity[:_ID_SHOWN]} started {count_text(count, 'past session')} "
            "but has no label. Set it: cerberus account label --identity "
            f"{account.tool}:{shlex.quote(identity[:_ID_SHOWN])} work|personal",
        )
        for identity, count in creators.most_common()
        if store.identity_label(account.tool, identity) is Label.UNKNOWN
    ]
    return found or [Check("past logins", "ok", "all have a label")]
