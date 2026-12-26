"""The cerberus command: reads its arguments and calls the parts that do it."""

import argparse
import json
import math
import os
import shutil
import sys
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from cerberus import account_commands
from cerberus.account_commands import (
    HOW_TO_ADD,
    CommandError,
    find_account,
    recognise,
    replace_missing,
)
from cerberus.adapters import NoAdapter, adapter_for
from cerberus.launch import Seen, ToolMissing, login_key, read_login, start
from cerberus.models import Account, Label, Session, Tool, Usage
from cerberus.output import age_text, clean, say, warn
from cerberus.picker import Action, Row, State, folder_text, pick
from cerberus.policy import account_label
from cerberus.sessions import SessionIndex
from cerberus.store import Store, StoreError
from cerberus.terminal import Terminal
from cerberus.usage import cached, gather, table

_FAILED = 1
_WRONG_USAGE = 2
_MISSING = 127
_INTERRUPTED = 130
_NOT_CHECKED = (
    "Arguments after -- go straight to the tool and are not checked, so a "
    "resume flag there skips the work/personal check."
)


class NoChoice(CommandError):
    """No account was named, pinned or made the default."""

    def __init__(self, message: str):
        super().__init__(message, _WRONG_USAGE)


def resolve_account(store: Store, name: str | None, cwd: Path) -> tuple[Account, str]:
    """The account to use and why: named, then the nearest pin, then the default.

    One that is missing is an error, never a reason to use the next.
    """
    if name is not None:
        return find_account(store, name), "named"
    accounts = store.accounts()
    if pin := store.pin_for(cwd):
        folder, pinned = pin
        if pinned not in accounts:
            raise CommandError(
                f"{folder} is pinned to {pinned}, which does not exist. "
                f"{replace_missing(pinned)}"
            )
        return accounts[pinned], f"pinned at {folder}"
    default = store.default()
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


def _here() -> Path:
    try:
        return Path.cwd()
    except OSError as error:
        raise CommandError(f"cannot use the current folder: {error}") from error


def _start(
    account: Account,
    args: argparse.Namespace,
    cwd: Path,
    store: Store,
    seen: Seen,
    *,
    resume: Session | None = None,
    content: Label | None = None,
) -> int:
    given = {"resume": resume, "content": content, "seen": seen}
    try:
        return start(account, args.rest, cwd, store, **given)
    except ValueError as error:
        raise CommandError(str(error)) from error


def _run(args: argparse.Namespace, store: Store) -> int:
    cwd = _here()
    chosen, _ = resolve_account(store, args.account, cwd)
    pinned = store.pin_for(cwd) is not None
    account, seen = recognise(chosen, store, needed=pinned)
    return _start(account, args, cwd, store, seen)


def _continue(args: argparse.Namespace, store: Store) -> int:
    cwd = _here()
    chosen, _ = resolve_account(store, args.account, cwd)
    index = SessionIndex(store)
    try:
        session = next(iter(index.list(chosen, cwd)), None)
        since = session.updated if session else 0
        newer = index.latest_elsewhere(cwd, chosen, since)
    except OSError as error:
        raise CommandError(
            f"cannot list the sessions of {chosen.name}: {error}"
        ) from error
    if session is None:
        warn(f"No session of {chosen.name} in this folder. Starting a new one.")
    if newer:
        other, found = newer
        age = age_text(max(0, time.time() - found.updated))
        warn(f"Newer session here: {other.tool}, account {other.name}, {age} ago.")
    needed = session is not None or store.pin_for(cwd) is not None
    account, seen = recognise(chosen, store, needed=needed)
    if login_key(account) != login_key(chosen):  # the session is not in its folder
        raise CommandError(f"{chosen.name} changed meanwhile: try again")
    if session is None:
        return _start(account, args, cwd, store, seen)
    # After recognise, which can give the login its label.
    content = index.label(session, account)
    return _start(account, args, cwd, store, seen, resume=session, content=content)


def _usage_json(account: Account, usage: Usage) -> dict:
    """Without Infinity, which is not JSON."""
    unlimited = usage.credits == math.inf
    return {
        "tool": account.tool,
        "label": account.label,
        "windows": [
            {
                "name": clean(window.name),
                "percent_left": window.percent_left,
                "resets": window.resets and clean(window.resets),
                "resets_at": window.resets_at,
            }
            for window in usage.windows
        ],
        "credits": None if unlimited else usage.credits,
        "unlimited": unlimited,
        "measured_at": usage.measured_at or None,
        "error": usage.error and clean(usage.error),
    }


def _usage(args: argparse.Namespace, store: Store) -> int:
    accounts = store.accounts()
    if not accounts and not args.json:
        say(HOW_TO_ADD)
        return 0
    usages = gather(accounts.values(), store)
    if args.json:
        data = {n: _usage_json(a, usages[n]) for n, a in accounts.items()}
        print(json.dumps(data, indent=2, allow_nan=False))
    else:
        width = shutil.get_terminal_size().columns
        print(table(accounts.values(), usages, time.time(), width))
    return 0


def _show_pin(store: Store, cwd: Path) -> int:
    if store.pin_for(cwd) is None:
        say("No pin applies here.")
    try:
        account, why = resolve_account(store, None, cwd)
    except NoChoice as error:
        say(str(error))
        return 0
    say(f"A start here uses {account.name} ({account.tool}, {account.label}): {why}.")
    return 0


def _clear_pin(store: Store, cwd: Path) -> int:
    removed = store.unpin(cwd)
    say(f"Unpinned {cwd}." if removed else "This folder has no pin of its own.")
    if pin := store.pin_for(cwd):
        say(f"The pin at {pin[0]} to {pin[1]} still applies.")
    return 0


def _pin(args: argparse.Namespace, store: Store) -> int:
    cwd = _here()
    if args.clear:
        return _clear_pin(store, cwd)
    if args.account is None:
        return _show_pin(store, cwd)
    account = find_account(store, args.account)
    store.pin(cwd, account.name)
    say(f"Pinned {cwd} to {account.name} ({account.label}).")
    return 0


def _label_now(account: Account, store: Store) -> Label:
    """The label of whoever is signed in, unless only the tool can tell.

    Then it is the stored one: starting the account checks it.
    """
    if adapter_for(account.tool).slow_identity:
        return account.label
    return account_label(
        account,
        read_login(account),
        lambda found: store.identity_label(account.tool, found),
    )


def _mark(rows: Sequence[Row], store: Store, cwd: Path) -> tuple[Row, ...]:
    """The rows with the pin that applies here and the default, as they are now."""
    folder, pinned = store.pin_for(cwd) or (None, None)
    default = store.default()
    return tuple(
        replace(
            row,
            pinned=row.account.name == pinned,
            inherited=row.account.name == pinned and folder != cwd.resolve(),
            default=row.account.name == default,
        )
        for row in rows
    )


def _picker_state(accounts: Sequence[Account], store: Store, cwd: Path) -> State:
    """As far as it is known without asking any tool."""
    usages = cached(store)
    rows = [
        Row(a, _label_now(a, store), usages.get(a.name), pinned=False, default=False)
        for a in accounts
    ]
    marked = _mark(rows, store, cwd)
    selected, message = 0, ""
    try:
        chosen, _ = resolve_account(store, None, cwd)
        selected = [account.name for account in accounts].index(chosen.name)
    except NoChoice:
        pass  # so the first one is as good as any
    except CommandError:
        pin = store.pin_for(cwd)
        subject = "The pin that applies here" if pin else "The default"
        missing = pin[1] if pin else store.default()
        message = f"{subject} names {missing}, which does not exist."
    return State(marked, selected, message, folder_text(cwd, Path.home()))


def _toggle_pin(store: Store, cwd: Path, name: str) -> str:
    """Pin the folder, or unpin it if its own pin is this. Says what was done."""
    if store.pin_for(cwd) != (cwd.resolve(), name):
        store.pin(cwd, find_account(store, name).name)
        return f"Pinned this folder to {name}."
    store.unpin(cwd)
    message = "Removed this folder's pin."
    if pin := store.pin_for(cwd):
        message += f" A parent folder's pin to {pin[1]} still applies."
    return message


def _change(state: State, action: Action, store: Store, cwd: Path) -> State:
    """Carry out PIN or DEFAULT. What goes wrong becomes the message."""
    name = state.rows[state.selected].account.name
    try:
        if action is Action.PIN:
            message = _toggle_pin(store, cwd, name)
        else:
            store.set_default(find_account(store, name).name)
            message = f"{name} is now the default account."
        return replace(state, rows=_mark(state.rows, store, cwd), message=message)
    except (CommandError, StoreError) as error:
        # Shorter, as there is only one line for it.
        return replace(state, message=str(error).replace(str(Path.home()), "~"))


def _can_draw() -> bool:
    streams = (sys.stdin, sys.stdout)
    terminals = all(stream is not None and stream.isatty() for stream in streams)
    return terminals and os.environ.get("TERM") != "dumb"


def _open_picker(store: Store) -> int:
    """Let an account be chosen, then do what `run` or `continue` does with it."""
    cwd = _here()
    accounts = list(store.accounts().values())
    if not accounts:
        say(HOW_TO_ADD)
        return 0
    choice = pick(
        _picker_state(accounts, store, cwd),
        lambda children, report: gather(
            accounts, store, children=children, report=report
        ),
        lambda state, action: _change(state, action, store, cwd),
        Terminal(sys.stdin.fileno(), sys.stdout.fileno(), sys.stdout.encoding),
        color=not os.environ.get("NO_COLOR"),
    )
    if choice is None:
        return 0
    action, name = choice
    args = _parse(["run" if action is Action.START else "continue", name])
    return args.handler(args, store)


def _add_account_commands(commands: argparse._SubParsersAction) -> None:
    group = commands.add_parser("account", help="manage accounts", allow_abbrev=False)
    actions = group.add_subparsers(required=True, metavar="COMMAND")
    labels = [Label.WORK.value, Label.PERSONAL.value]

    def action(name: str, handler, about: str, usage: str | None = None):
        parser = actions.add_parser(
            name, help=about, description=about, usage=usage, allow_abbrev=False
        )
        parser.set_defaults(handler=handler)
        return parser

    add = action(
        "add",
        account_commands.add,
        "add an account, signing in if needed; EXTRA_ARGS go to every start, unchecked",
        "cerberus account add NAME --tool TOOL --label LABEL [--home PATH] "
        "[-- EXTRA_ARGS]",
    )
    add.add_argument("name", metavar="NAME")
    add.add_argument("--tool", required=True, choices=[tool.value for tool in Tool])
    add.add_argument("--label", required=True, choices=labels)
    add.add_argument("--home", metavar="PATH", help="the tool's own folder")
    add.set_defaults(takes_rest=True)
    action("list", account_commands.show, "show every account and its login")
    for name, handler, about in (
        (
            "default",
            account_commands.set_default,
            "set the account used where nothing is pinned",
        ),
        ("remove", account_commands.remove, "forget an account, keeping its files"),
    ):
        action(name, handler, about).add_argument("name", metavar="NAME")
    label = action(
        "label",
        account_commands.set_label,
        "label whoever is signed in to an account now, or one login by its ID",
        "cerberus account label (NAME | --identity TOOL:ID) LABEL",
    )
    label.add_argument("name", metavar="NAME", nargs="?")
    label.add_argument("--identity", metavar="TOOL:ID")
    label.add_argument("label", metavar="LABEL", choices=labels, help="work|personal")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cerberus",
        description="Start Claude, Codex and agy on work and personal accounts.",
        epilog="Without a command, a terminal shows the accounts to choose from.",
        allow_abbrev=False,
    )
    parser.set_defaults(takes_rest=False)
    commands = parser.add_subparsers(metavar="COMMAND")
    for name, handler, about in (
        ("run", _run, "start a tool on an account"),
        ("continue", _continue, "resume this folder's latest session, or start one"),
    ):
        command = commands.add_parser(
            name,
            help=about,
            description=f"{about}. {_NOT_CHECKED}",
            usage=f"cerberus {name} [ACCOUNT] [-- ARGS]",
            allow_abbrev=False,
        )
        command.add_argument("account", metavar="ACCOUNT", nargs="?")
        command.set_defaults(handler=handler, takes_rest=True)
    usage = commands.add_parser(
        "usage", help="limits for every account", allow_abbrev=False
    )
    usage.add_argument("--json", action="store_true")
    usage.set_defaults(handler=_usage)
    pin = commands.add_parser(
        "pin", help="show or set the account for this folder", allow_abbrev=False
    )
    choice = pin.add_mutually_exclusive_group()
    choice.add_argument("account", metavar="ACCOUNT", nargs="?")
    choice.add_argument("--clear", action="store_true", help="remove this folder's pin")
    pin.set_defaults(handler=_pin)
    _add_account_commands(commands)
    return parser


def _parse(argv: Sequence[str]) -> argparse.Namespace | None:
    """None without a command. What follows the first -- is never looked at."""
    own, rest = list(argv), None
    if "--" in own:
        split = own.index("--")
        own, rest = own[:split], tuple(own[split + 1 :])
    parser = _parser()
    args = parser.parse_args(own)
    if "handler" not in args:
        parser.print_help()
        return None
    if rest is not None and not args.takes_rest:
        parser.error("this command takes no arguments after --")
    args.rest = rest or ()
    return args


def main(argv: Sequence[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        if not argv and _can_draw():
            return _open_picker(Store(Path.home()))
        args = _parse(argv)
        if args is None:
            return _WRONG_USAGE
        return args.handler(args, Store(Path.home()))
    except SystemExit as error:  # from argparse, for --help or wrong usage
        return error.code
    except KeyboardInterrupt:
        return _INTERRUPTED
    except CommandError as error:
        warn(str(error))
        return error.code
    except ToolMissing as error:
        warn(str(error))
        return _MISSING
    except (StoreError, NoAdapter) as error:
        warn(str(error))
        return _FAILED
