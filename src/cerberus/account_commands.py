"""The account commands, the account a start uses, and the login a label is for.

A label belongs to a login, so the two are always saved together. A login that
cannot be read ("") is never saved, and one that changed is only labelled by
`cerberus account label`.
"""

import argparse
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from cerberus.adapters import Adapter, adapter_for, build_env
from cerberus.adapters.claude import History, prompt_history
from cerberus.adapters.codex import session_creators
from cerberus.confirm import confirm
from cerberus.labels import (
    ID_SHOWN,
    label_advice,
    label_changes,
    sign_in_command,
)
from cerberus.launch import Seen, find_program, login_key, read_login
from cerberus.marks import MARK_COLUMN, Color, look_for, mark_cell, marks_fit
from cerberus.models import Account, Label, Tool
from cerberus.output import one_line, safe_print, say, warn
from cerberus.past_use import departs
from cerberus.store import HistoryUnreadable, Store, check_name

HOW_TO_ADD = (
    "No accounts yet. Add one: cerberus account add NAME "
    "--tool TOOL --label LABEL, with claude, codex or agy for TOOL and work or "
    "personal for LABEL"
)
_DEFAULT_HOMES = {
    Tool.CLAUDE: ".claude",
    Tool.CODEX: ".codex",
    Tool.AGY: ".gemini/antigravity-cli",
}
_ONE_AGY = (
    "Only one agy account is supported, in its default folder: users have "
    "reported suspensions after switching between agy accounts."
)
_TITLES = ("NAME", "TOOL", "LABEL", "DEFAULT", "STATE", "HOME")
_FULL_ID = 36  # the length of an ID that is given in full


class CommandError(Exception):
    """Why a command stops, in words to show, with its exit code."""

    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


def replace_missing(name: str) -> str:
    """How to make a folder pinned to a missing account usable again."""
    return (
        f"Add an account with that name again ({name}), or use "
        "cerberus pin --clear in the folder."
    )


def find_account(store: Store, name: str) -> Account:
    account = store.accounts().get(name)
    if account is None:
        raise CommandError(f"There is no account named {name}.")
    return account


class NoChoice(CommandError):
    """No account was named, pinned or made the default."""

    def __init__(self, message: str):
        super().__init__(message, 2)


def resolve_account(store: Store, name: str | None, cwd: Path) -> tuple[Account, str]:
    """The account to use and why: named, then the nearest pin, then the default.

    One that is missing is an error, never a reason to use the next.
    """
    if name is not None:
        return find_account(store, name), "named"
    accounts, default = store.accounts_and_default()
    if pin := store.pin_for(cwd):
        folder, pinned = pin
        if pinned not in accounts:
            raise CommandError(
                f"{folder} is pinned to {pinned}, which does not exist. "
                f"{replace_missing(pinned)}"
            )
        return accounts[pinned], f"pinned at {folder}"
    if default is None:
        raise NoChoice(
            "No account is named, pinned or the default. Name one, or use: "
            "cerberus account default NAME"
            if accounts
            else HOW_TO_ADD
        )
    if default not in accounts:
        raise CommandError(
            f"The default account {default} does not exist. "
            "Use: cerberus account default NAME"
        )
    return accounts[default], "default"


def recognise(
    account: Account, store: Store, *, needed: bool, seen: Seen | None = None
) -> tuple[Account, Seen]:
    """Record the login of an account that never had one, before it starts.

    Gives the account and the logins read, for launch.start. needed says that
    the start will ask who is signed in. If not, a login that is slow to read
    is only read to record it.

    Any other login that is not the recorded one is only mentioned, and
    launch.start works out its label. That includes a first login already known
    under another label: recorded, it would pass for the account's label.
    """
    seen = seen or {}
    if login_key(account) not in seen:
        slow = adapter_for(account.tool).slow_identity
        if slow and not needed and account.identity is not None:
            return account, seen
        seen = {**seen, login_key(account): read_login(account)}
    identity = seen[login_key(account)]
    if not identity or identity == account.identity:
        return account, seen
    if account.identity is None:
        if store.record_login(account, identity):
            return replace(account, identity=identity), seen
        stored = find_account(store, account.name)
        if stored != account:  # changed meanwhile, so start again from that
            return recognise(stored, store, needed=needed, seen=seen)
    warn(
        f"A different login was found in {account.name}. "
        f"{label_advice(account, identity, store)}"
    )
    return account, seen


def _home(given: str | None, tool: Tool) -> Path:
    """Not resolved, so that a default folder stays the one adapters know."""
    if given is None:
        return Path.home() / _DEFAULT_HOMES[tool]
    if not given:
        raise CommandError("--home needs a folder.", 2)
    expanded = os.path.expanduser(given)
    if expanded.startswith("~"):
        raise CommandError(f"--home {given}: there is no such user.", 2)
    try:
        return Path(os.path.abspath(expanded))
    except OSError as error:
        raise CommandError(f"cannot use --home: {error}") from error


def _check_new(account: Account, store: Store) -> None:
    check_name(account.name)
    accounts = store.accounts()
    if account.name in accounts:
        raise CommandError(f"There is already an account named {account.name}.")
    same_tool = [a for a in accounts.values() if a.tool is account.tool]
    if account.tool is Tool.AGY:
        default = Path.home() / _DEFAULT_HOMES[Tool.AGY]
        if same_tool or account.home != default:
            raise CommandError(_ONE_AGY)
    for other in same_tool:
        if os.path.realpath(other.home) == os.path.realpath(account.home):
            raise CommandError(f"{account.home} is already account {other.name}.")


def _sign_in(adapter: Adapter, account: Account, make_home: bool) -> None:
    """Run the tool's own login unless it is signed in. Raises ToolMissing."""
    env, _ = build_env(adapter, account, os.environ)
    program = find_program(adapter.binary, env)
    if adapter.signed_in(account):
        return
    try:
        if make_home:
            account.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        warn(f"Signing in to {adapter.binary} for account {account.name}.")
        login = subprocess.run([program, *adapter.login_args()], env=env, check=False)
    except OSError as error:
        raise CommandError(f"cannot sign in, nothing was saved: {error}") from error
    if login.returncode != 0 or not adapter.signed_in(account):
        raise CommandError(f"{adapter.binary} is not signed in. Nothing was saved.")


def _check_login(account: Account, store: Store) -> None:
    """Refuse a login that is unreadable, missing or known under another label."""
    if account.identity == "":
        raise CommandError("The login cannot be read. Nothing was saved.")
    if account.identity is None:
        if adapter_for(account.tool).has_identity:
            raise CommandError(f"{account.tool} names no login. Nothing was saved.")
        return
    known = store.identity_label(account.tool, account.identity)
    if known not in (Label.UNKNOWN, account.label):
        raise CommandError(
            "This login already has another label. Nothing was saved. "
            f"{label_advice(account, account.identity, store)}"
        )


def _history(account: Account) -> History | None:
    """None if it cannot be read."""
    try:
        return prompt_history(account)
    except OSError:
        return None


def _lost_histories(account: Account, store: Store) -> list[str]:
    if account.tool is not Tool.CLAUDE or not _history(account):
        return []
    claude = [a for a in store.accounts().values() if a.tool is Tool.CLAUDE]
    return [a.name for a in claude if _history(a) is None]


def _confirm_past(account: Account, store: Store) -> tuple[str, ...]:
    """Ask if its folder may be the one that another account lost.

    Returns the accounts agreed to, or raises CommandError without a yes.
    """
    lost = tuple(_lost_histories(account, store))
    if not lost:
        return ()
    lines = (
        f"The prompt history of {' and '.join(lost)} cannot be read.",
        (
            f"If it is the one in {one_line(account.home)}, moved there, its past "
            f"sessions then count as {account.label}."
        ),
        f"Add {account.name}?",
    )
    if not confirm(lines):
        raise CommandError("Nothing was saved.")
    if read_login(account) != account.identity:
        raise CommandError(
            f"The login of {account.name} changed meanwhile. Nothing was saved."
        )
    return lost


def _say_agy_reach(label: Label) -> None:
    say(f"agy names no login, so past agy conversations now count as {label} too.")


def add(args: argparse.Namespace, store: Store) -> int:
    tool = Tool(args.tool)
    home = _home(args.home, tool)
    account = Account(args.name, tool, Label(args.label), home, args.rest)
    _check_new(account, store)
    adapter = adapter_for(tool)
    _sign_in(adapter, account, make_home=args.home is not None)
    signed_in = replace(account, identity=read_login(account))
    _check_login(signed_in, store)
    agreed_lost = set(_confirm_past(signed_in, store))

    def check() -> None:
        """Again, as signing in can take minutes."""
        _check_new(signed_in, store)
        _check_login(signed_in, store)
        if not set(_lost_histories(signed_in, store)) <= agreed_lost:
            raise CommandError(
                "Another account's prompt history became unreadable meanwhile: try again."
            )

    pinned = store.folders_pinned_to(account.name)
    is_default = store.add_account(signed_in, check)
    say(f"Added {account.name} ({tool}, {account.label}) in {home}.")
    if tool is Tool.AGY:
        _say_agy_reach(account.label)
    if pinned:
        folders = ", ".join(map(str, pinned))
        say(f"Folders already pinned to {account.name}: {folders}.")
    if is_default:
        say(f"{account.name} is now the default account.")
    elif store.default() is None:
        say(
            "No default account yet. To use this one where nothing is pinned: "
            f"cerberus account default {account.name}"
        )
    return 0


def _state(account: Account) -> str:
    identity = read_login(account)
    if identity == "":
        return "login cannot be read"
    if account.tool is Tool.AGY:
        return "agy names no login"
    if identity is None and adapter_for(account.tool).slow_identity:
        return "not signed in"
    if account.identity is None:
        return "not recorded"
    if identity is None:
        return "not signed in"
    same = identity == account.identity
    return "signed in as recorded" if same else "different login"


def _aligned(rows: Sequence[Sequence[str]]) -> list[str]:
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    return [
        "  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip()
        for row in rows
    ]


def _with_marks(
    plain: list[str], rows: Sequence[Sequence[str]], tools: Sequence[Tool], color: Color
) -> list[str]:
    """The lines with each tool's mark, or as they are if one would not fit then."""
    cells = [
        (name, mark_cell(tool) + tool, *others)
        for tool, (name, _, *others) in zip(tools, rows, strict=True)
    ]
    header, *marked = _aligned([_TITLES, *cells])
    if not marks_fit(plain, [header, *marked], shutil.get_terminal_size().columns):
        return plain
    at = header.index(_TITLES[1])
    painted = [
        line[:at] + mark_cell(tool, color) + line[at + MARK_COLUMN :]
        for tool, line in zip(tools, marked, strict=True)
    ]
    return [header, *painted]


def show(args: argparse.Namespace, store: Store) -> int:
    accounts, default = store.accounts_and_default()
    if not accounts:
        say(HOW_TO_ADD)
        return 0
    rows = []
    for name, account in accounts.items():
        mark = "default" if name == default else "-"
        home = one_line(account.home)
        rows.append((name, account.tool, account.label, mark, _state(account), home))
    lines = _aligned([_TITLES, *rows])
    look = look_for(sys.stdout)
    if look.marks:
        tools = [account.tool for account in accounts.values()]
        lines = _with_marks(lines, rows, tools, look.color)
    for line in lines:
        safe_print(line)
    return 0


def set_default(args: argparse.Namespace, store: Store) -> int:
    account = find_account(store, args.name)
    store.set_default(account.name, check=lambda: find_account(store, account.name))
    say(f"{account.name} is now the default account.")
    return 0


def _say_past(label: Label) -> None:
    """What the sessions of a login that has gone count as."""
    unsure = "" if label is Label.WORK else ", or unknown if they name no login"
    say(f"The sessions it was prompted in until now stay {label}{unsure}.")


def _remove(account: Account, store: Store) -> bool:
    """Asking first if whose its past sessions are would be lost.

    Whether that was kept.
    """
    try:
        store.remove_account(account.name)
        return account.tool is Tool.CLAUDE
    except HistoryUnreadable as error:
        lines = (
            f"{one_line(error)}.",
            (
                "Without it, a session that only this history names as "
                f"{account.label} can count as something else."
            ),
            f"Remove {account.name} all the same?",
        )
        if not confirm(lines):
            raise CommandError("Nothing was changed.") from error

        def unchanged(current: Account) -> None:
            if current != account:
                raise CommandError(
                    f"Account {account.name} changed meanwhile: try again."
                )

        store.remove_account(account.name, without_history=True, check=unchanged)
        return False


def remove(args: argparse.Namespace, store: Store) -> int:
    account = find_account(store, args.name)
    was_default = store.default() == account.name
    pinned = store.folders_pinned_to(account.name)
    kept = _remove(account, store)
    say(
        f"Removed {account.name} from Cerberus. Its {account.tool} folder and "
        f"login were kept: {account.home}"
    )
    if kept:
        _say_past(account.label)
    if was_default:
        say("There is no default account now.")
    if pinned:
        say(f"Still pinned to {account.name}: {', '.join(map(str, pinned))}.")
        say(replace_missing(account.name))
    return 0


def _relabel(
    store: Store,
    tool: Tool,
    identity: str,
    label: Label,
    account: Account | None = None,
) -> list[str]:
    """Label the login, asking first if that changes more than the account.

    Raises CommandError without a yes, or if it would no longer change just what
    was asked about.
    """

    def changes() -> tuple[str, ...]:
        return label_changes(store, tool, identity, label, account)

    def check() -> None:
        if changes() != agreed:
            raise CommandError("The labels changed meanwhile: try again.")

    agreed = changes()
    if agreed:
        lines = ["This label belongs to the login, so it changes:"]
        lines += [f"  {line}" for line in agreed]
        if not confirm([*lines, "Change all of these?"]):
            raise CommandError("Nothing was changed.")
        if account and read_login(account) != identity:
            raise CommandError(f"The login of {account.name} changed meanwhile.")
    return store.label_login(tool, identity, label, account, check)


def _agrees_without_login(account: Account, label: Label) -> bool:
    """Whether a label may change that belongs to no login, so to all there is.

    Only Claude's is asked about: agy's is always like that, and Codex says who
    started each session.
    """
    if account.tool is not Tool.CLAUDE or account.label in (label, Label.UNKNOWN):
        return True
    lines = (
        f"Nobody is signed in to {account.name}, so this is for all its sessions:",
        f"  account {account.name}: {account.label} becomes {label}",
        "Change it?",
    )
    return confirm(lines)


def _label_account(store: Store, name: str, label: Label) -> int:
    account = find_account(store, name)
    identity = read_login(account)
    if identity == "" or (identity is None and account.identity is not None):
        raise CommandError(
            f"The login of {name} cannot be read, so nothing was changed. "
            f"Sign in first: {sign_in_command(account)}"
        )
    changed, now = [name], replace(account, identity=identity, label=label)
    if identity:
        changed = _relabel(store, account.tool, identity, label, account)
    else:
        if not _agrees_without_login(account, label):
            raise CommandError("Nothing was changed.")
        if account.tool is Tool.CLAUDE and read_login(account) is not None:
            raise CommandError(f"The login of {name} changed meanwhile.")
        if not store.replace_account(account, now):
            raise CommandError(f"Account {name} changed meanwhile: try again.")
    say(f"Labelled {label}: {', '.join(changed)}.")
    if departs(account, now) and account.label is not label:
        _say_past(account.label)
    if account.tool is Tool.AGY:
        _say_agy_reach(label)
    return 0


def _past_codex_logins(store: Store) -> set[str]:
    """Those that started sessions, which doctor names by their first characters.

    Raises OSError if the sessions of an account cannot be listed.
    """
    codex = [a for a in store.accounts().values() if a.tool is Tool.CODEX]
    return {login for account in codex for login in session_creators(account)}


def _full_identity(store: Store, tool: Tool, given: str) -> tuple[str, bool]:
    """The known login that given names, or starts, and whether there is one."""
    recorded = {a.identity for a in store.accounts().values() if a.tool is tool}
    known = store.identities(tool) | (recorded - {None})
    if tool is Tool.CODEX and given not in known:
        try:
            known |= _past_codex_logins(store)
        except OSError as error:
            if len(given) < _FULL_ID:
                raise CommandError(
                    "cannot list past Codex sessions to find that login, so nothing "
                    f"was changed. Give its whole ID. {error}"
                ) from error
    if given in known:
        return given, True
    found = [k for k in known if k.startswith(given)]
    if len(found) > 1:
        raise CommandError("More than one login starts like that. Give more of its ID.")
    return (found[0], True) if found else (given, False)


def _label_identity(store: Store, value: str, label: Label) -> int:
    name, _, given = value.partition(":")
    given = given.strip()
    if name not in list(Tool) or not given:
        raise CommandError("--identity needs TOOL:ID, such as claude:1234abcd", 2)
    tool = Tool(name)
    if not adapter_for(tool).has_identity:
        raise CommandError(f"{tool} names no login, so --identity does not apply.", 2)
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in given):
        raise CommandError("--identity cannot contain spaces or control characters.", 2)
    if len(given) < ID_SHOWN:
        raise CommandError(f"--identity needs at least {ID_SHOWN} characters of ID.", 2)
    identity, known = _full_identity(store, tool, given)
    if not known and len(identity) <= ID_SHOWN:
        raise CommandError(
            f"No known {tool} login starts with {given}. Give its whole ID to label "
            "a login not seen before."
        )
    changed = _relabel(store, tool, identity, label)
    note = "" if known else " (not seen before)"
    say(f"Labelled {tool} login {identity[:ID_SHOWN]} as {label}{note}.")
    if changed:
        say(f"Accounts now {label}: {', '.join(changed)}.")
    return 0


def set_label(args: argparse.Namespace, store: Store) -> int:
    label = Label(args.label)
    if (args.name is None) == (args.identity is None):
        raise CommandError("Give either an account name or --identity TOOL:ID.", 2)
    if args.name is not None:
        return _label_account(store, args.name, label)
    return _label_identity(store, args.identity, label)


DEFAULT_SHELL = "default"  # in place of a shell: the tool decides


def _say_shell(account: Account) -> None:
    if account.shell is None:
        say(f"{account.name} has no shell set: {account.tool} decides.")
    else:
        say(f"{account.name} uses {account.shell}.")


def set_shell(args: argparse.Namespace, store: Store) -> int:
    """Show the shell an account's agent uses, or set it for the starts to come."""
    account = find_account(store, args.name)
    if args.shell is None:
        _say_shell(account)
        return 0
    shell = None if args.shell == DEFAULT_SHELL else args.shell
    refusal = adapter_for(account.tool).shell_refusal
    if shell is not None and refusal is not None:
        raise CommandError(f"{refusal}. Nothing was changed.")
    now = replace(account, shell=shell)
    if not store.replace_account(account, now):
        raise CommandError(f"Account {account.name} changed meanwhile: try again.")
    _say_shell(now)
    return 0
