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
from cerberus.labels import (
    ID_SHOWN,
    LABEL_TO_CHOOSE,
    label_advice,
    sign_in_command,
)
from cerberus.launch import ToolMissing
from cerberus.migrate_files import short
from cerberus.migrate_texts import count_text
from cerberus.models import Account, Label, Tool
from cerberus.sessions import SessionIndex, Tried
from cerberus.store import Store

_TRIES = 5  # sessions read before the format counts as changed
_SETTLED = 10.0  # seconds without a change after which a session is whole
_ID_MOST_SHOWN = 16  # where logins start alike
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


def reason(error: OSError) -> str:
    """Without the path, which strerror leaves out."""
    return error.strerror or str(error)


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
        advice = f"See what it prints: cerberus run {account.name} -- --version"
        return Check("tool", "fail", f"{binary} gave no version. {advice}")
    return Check("tool", "ok", f"{binary} {found}")


def login(account: Account, ask: Callable[[], Login]) -> Check:
    adapter = adapter_for(account.tool)
    try:
        found = ask()
    except ToolMissing as error:
        return Check("login", "fail", f"cannot tell who is signed in: {error}")
    except TimeoutError:
        detail = f"{adapter.binary} did not say in time whether it is signed in"
        return Check("login", "fail", detail)
    if not found.signed_in:
        detail = (
            f"not signed in, or {adapter.binary} did not say. Sign in: "
            f"{sign_in_command(account)}"
        )
        return Check("login", "fail", detail)
    return Check("login", "ok", "signed in")


def _signed_in(ask: Callable[[], Login]) -> Login | None:
    """None if nobody is, or it is not known, which the login check reports."""
    try:
        found = ask()
    except (ToolMissing, TimeoutError):
        return None
    return found if found.signed_in else None


def identity(
    account: Account, ask: Callable[[], Login], store: Store
) -> Check | list[Check]:
    """Nothing if nobody is signed in."""
    if account.tool is Tool.AGY:
        detail = "cannot verify: agy does not say who is signed in"
        return Check("identity", "ok", detail)
    found = _signed_in(ask)
    if found is None:
        return []
    if not found.identity:
        detail = (
            "the login cannot be read, so Cerberus cannot tell whose it is. Sign in "
            f"again, not with an API key: {sign_in_command(account)}"
        )
    elif account.identity is None:
        detail = f"not recorded yet. {label_advice(account, found.identity, store)}"
    elif found.identity != account.identity:
        detail = (
            "a different login than the recorded one. "
            f"{label_advice(account, found.identity, store)}"
        )
    else:
        return Check("identity", "ok", "the recorded login")
    return Check("identity", "warn", detail)


def label(account: Account, ask: Callable[[], Login], store: Store) -> Check:
    """Of the login, or without one that can be read, of the recorded one."""
    found = _signed_in(ask)
    if found is not None and found.identity == "":
        return Check(
            "label", "warn", "cannot tell whose login is signed in. See identity"
        )
    login = (found and found.identity) or account.identity
    # The identity check has said it already for a login that is not recorded.
    said = login != account.identity
    advice = "See identity" if said else label_advice(account, login, store)
    if account.label is Label.UNKNOWN:
        detail = f"the account has no label. {advice}"
        return Check("label", "warn", detail)
    if login is None:
        whose = " for its folder" if account.tool is Tool.AGY else ""
        return Check("label", "ok", f"{account.label}{whose}")
    known = store.identity_label(account.tool, login)
    if known is Label.UNKNOWN:
        detail = f"this login has no label. {advice}"
        return Check("label", "warn", detail)
    if known is not account.label:
        detail = f"the account is {account.label}, but this login is {known}. {advice}"
        return Check("label", "warn", detail)
    return Check("label", "ok", str(known))


def login_file(account: Account) -> Check:
    """By its permissions only."""
    open_to_others, unread, count = [], [], 0
    for name in _LOGIN_FILES[account.tool]:
        path = Path(os.path.normpath(account.home / name))
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            continue
        except OSError as error:
            unread.append(f"cannot look at {short(path)}: {reason(error)}")
            continue
        count += 1
        if mode & OTHERS:
            open_to_others.append(path)
    if open_to_others:
        paths = " ".join(shlex.quote(str(path)) for path in open_to_others)
        extra = f" ({'; '.join(unread)})" if unread else ""
        detail = f"others can use it. Make it private: chmod 600 {paths}{extra}"
        return Check("login file", "fail", detail)
    if unread:
        return Check("login file", "warn", "; ".join(unread))
    return Check("login file", "ok", "private" if count else "none in its folder")


def _unread(account: Account, found: Tried) -> Check:
    """What it means that no session could be read."""
    changed = "the format may have changed, so Cerberus may need an update"
    if found.tried:
        detail = f"none can be read ({found.tried} tried): {changed}"
        return Check("sessions", "fail", detail)
    if found.untyped:
        detail = (
            f"nobody typed in the newest ({found.untyped} looked at), so none shows "
            "whether they can be read"
        )
        return Check("sessions", "ok", detail)
    if found.listed:
        return Check("sessions", "ok", "none to try, as they are being written to")
    if account.tool is Tool.AGY and has_transcripts(account):
        detail = f"agy's list of conversations cannot be read: {changed}"
        return Check("sessions", "fail", detail)
    return Check("sessions", "ok", "no sessions yet")


def sessions(account: Account, index: SessionIndex) -> Check:
    """Whether Cerberus still understands what the tool writes."""
    try:
        found = index.try_newest(account, _TRIES, _SETTLED)
        if not found.readable:
            return _unread(account, found)
    except OSError as error:
        detail = f"cannot list its sessions: {reason(error)}"
        return Check("sessions", "fail", detail)
    return Check("sessions", "ok", f"the newest can be read ({found.tried} tried)")


def _unlabelled(account: Account, identity: str, count: int, others: set[str]) -> Check:
    """others are the logins that --identity could take for this one."""
    if len(identity) < ID_SHOWN:
        text = (
            f"login {identity} started {count_text(count, 'past session')} but has no "
            "label, and its ID is shorter than --identity accepts"
        )
        return Check("past logins", "warn", text)
    max_len = min(_ID_MOST_SHOWN, len(identity))
    starts = (identity[:length] for length in range(ID_SHOWN, max_len + 1))
    start = next(
        (
            s
            for s in starts
            if s == identity or not any(o.startswith(s) for o in others)
        ),
        None,
    )
    text = (
        f"login {start or identity[:ID_SHOWN]} started "
        f"{count_text(count, 'past session')} but has no label"
    )
    if start:
        given = shlex.quote(f"{account.tool}:{start}")
        text += f". Set it: cerberus account label --identity {given} {LABEL_TO_CHOOSE}"
    else:
        text += (
            f", and another login has the same first {_ID_MOST_SHOWN} characters. To "
            "label it, give --identity its whole ID, the creator_account_id in the "
            "first line of its session files"
        )
    return Check("past logins", "warn", text)


def past_logins(account: Account, store: Store) -> list[Check]:
    """Logins without a label, whose sessions therefore count as unknown."""
    try:
        creators = session_creators(account)
    except OSError as error:
        detail = f"cannot list its sessions: {reason(error)}"
        return [Check("past logins", "fail", detail)]
    all_codex = [a for a in store.accounts().values() if a.tool is account.tool]
    recorded = {a.identity for a in all_codex}
    other_creators: set[str] = set()
    for other in all_codex:
        if other.name != account.name:
            try:
                other_creators |= session_creators(other).keys()
            except OSError:
                pass
    known = (
        creators.keys()
        | other_creators
        | store.identities(account.tool)
        | (recorded - {None})
    )
    found = [
        _unlabelled(account, login, count, known - {login})
        for login, count in creators.most_common()
        if store.identity_label(account.tool, login) is Label.UNKNOWN
    ]
    detail = "every login that started sessions here has a label"
    return found or [Check("past logins", "ok", detail)]
