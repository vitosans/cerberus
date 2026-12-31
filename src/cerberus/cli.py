"""The cerberus command: reads its arguments and calls the parts that do it."""

import argparse
import json
import math
import shutil
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TextIO

from cerberus import account_commands, banner, completion
from cerberus.account_commands import (
    HOW_TO_ADD,
    CommandError,
    NoChoice,
    find_account,
    recognise,
    resolve_account,
)
from cerberus.adapters import NoAdapter
from cerberus.confirm import confirm
from cerberus.doctor import doctor
from cerberus.handoff_command import review_handoff
from cerberus.labels import label_now
from cerberus.launch import Seen, ToolMissing, login_key, start
from cerberus.marks import look_for
from cerberus.migrate_command import migrate_claude
from cerberus.models import AGENT_SHELLS, Account, Label, Session, Tool, Usage
from cerberus.nearly_out import hints, is_nearly_out
from cerberus.output import age_text, clean, say, warn
from cerberus.picker_command import can_draw, choose
from cerberus.pins import pin_question, unpin_question
from cerberus.policy import can_hand_off
from cerberus.session_list import HandOff
from cerberus.sessions import SessionIndex
from cerberus.sessions_command import cannot_list, choose_session
from cerberus.store import Store, StoreError
from cerberus.usage import gather, table, unexpired
from cerberus.usage_bars import EMPTY, FULL, LEAST_WIDTH, bars

_FAILED = 1
_WRONG_USAGE = 2
_MISSING = 127
_INTERRUPTED = 130
_NOT_CHECKED = (
    "Arguments after -- go straight to the tool and are not checked, so a "
    "resume flag there skips the work/personal check."
)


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
    **given: object,
) -> int:
    try:
        return start(account, args.rest, cwd, store, seen=seen, **given)
    except ValueError as error:
        raise CommandError(str(error)) from error


def _run(args: argparse.Namespace, store: Store) -> int:
    cwd = _here()
    chosen, _ = resolve_account(store, args.account, cwd)
    pinned = store.pin_for(cwd) is not None
    account, seen = recognise(chosen, store, needed=pinned)
    return _start(account, args, cwd, store, seen)


def _name_older(
    index: SessionIndex, account: Account, listed: Sequence[Session], label: Label
) -> None:
    """After a no to the newest session: the next one that has this label."""
    alike = (
        session
        for session in listed[1:]
        if index.label_with_copies(session, listed, account) is label
    )
    found = next(alike, None)
    index.save()
    if found is None:
        return
    age = age_text(max(0, time.time() - found.updated))
    warn(
        f"An older session here is {label}, like the account, from {age} ago. To "
        f"pick it: cerberus sessions {account.name}"
    )


def _as_it_is_now(listed: Sequence[Session], wanted: Session) -> Session:
    for session in listed:
        if (session.id, session.path) == (wanted.id, wanted.path):
            return session
    raise CommandError("That session is no longer in this folder: try again")


def _have_same_label(one: Account, other: Account, store: Store) -> bool:
    """Whether both are known to be work, or both personal."""
    label = label_now(one, store)
    return label is not Label.UNKNOWN and label_now(other, store) is label


def _mention_newer(
    newer: tuple[Account, Session] | None, chosen: Account, store: Store
) -> None:
    """Without a word of a handoff if that could cross between work and personal."""
    if newer is None:
        return
    other, found = newer
    age = age_text(max(0, time.time() - found.updated))
    hint = (
        f". To hand it off: cerberus handoff {chosen.name} --from {other.name}"
        if can_hand_off(other, chosen) and _have_same_label(other, chosen, store)
        else ""
    )
    warn(
        f"Newer session here: {other.tool}, account {other.name}, {age} ago. To "
        f"pick it: cerberus sessions {other.name}{hint}"
    )


def _resume(
    chosen: Account,
    args: argparse.Namespace,
    cwd: Path,
    store: Store,
    wanted: Session | None = None,
) -> int:
    """Resume the wanted session, or else the newest, or start a new one.

    Everything is read again here, as the list that wanted was chosen from can
    have been open for long.
    """
    index = SessionIndex(store)
    try:
        listed, own_paths = index.list_with_files(chosen, cwd)
        newer = None
        if wanted is not None:
            session = _as_it_is_now(listed, wanted)
        else:
            session = listed[0] if listed else None
            since = session.updated if session else 0
            newer = index.latest_elsewhere(cwd, chosen, since, own_paths=own_paths)
    except OSError as error:
        raise cannot_list(chosen, error) from error
    if session is None:
        warn(f"No session of {chosen.name} in this folder. Starting a new one.")
    _mention_newer(newer, chosen, store)
    needed = session is not None or store.pin_for(cwd) is not None
    account, seen = recognise(chosen, store, needed=needed)
    if login_key(account) != login_key(chosen):  # the session is not in its folder
        raise CommandError(f"{chosen.name} changed meanwhile: try again")
    if session is None:
        return _start(account, args, cwd, store, seen)
    # After recognise, which can give the login its label.
    content = index.label_with_copies(session, listed, account)
    index.save()

    def declined(label: Label) -> None:
        if wanted is None and label is not Label.UNKNOWN:
            _name_older(index, account, listed, label)

    given = {"resume": session, "content": content, "declined": declined}
    return _start(account, args, cwd, store, seen, **given)


def _continue(args: argparse.Namespace, store: Store) -> int:
    cwd = _here()
    chosen, _ = resolve_account(store, args.account, cwd)
    return _resume(chosen, args, cwd, store)


def _hand_off_chosen(wanted: HandOff, source: Account, store: Store) -> int:
    """What `handoff` does with that session."""
    chosen = ("--from", source.name, f"--session={wanted.session.id}")
    args = _parse(("handoff", wanted.destination, *chosen))
    return args.handler(args, store)


def _sessions(args: argparse.Namespace, store: Store) -> int:
    cwd = _here()
    account, _ = resolve_account(store, args.account, cwd)
    wanted = choose_session(account, args.json, store, cwd)
    if wanted is None:
        return 0
    if isinstance(wanted, HandOff):
        return _hand_off_chosen(wanted, account, store)
    # The account can have changed while the list was open.
    return _resume(find_account(store, account.name), args, cwd, store, wanted)


def _check_only_prompt(account: Account, rest: Sequence[str]) -> None:
    """Raises CommandError if the tool could take a word of the user's as a prompt:
    after a -- it is not an option, and not the value of one.

    agy takes the brief as the value of -i, so there may be no other -i, and no --
    at all, after which it would not be an option.
    """
    given = (*account.extra_args, *rest)
    if account.tool is Tool.AGY and any(
        each == "--" or each.startswith("-i") for each in given
    ):
        raise CommandError(
            "The brief has to be the only prompt, and agy is given it with -i, so "
            "what it is given cannot have a -- or an -i of its own.",
            _WRONG_USAGE,
        )
    if "--" in given[:-1]:
        raise CommandError(
            f"The brief has to be the only prompt, so what {account.tool} is given "
            "cannot have anything after a -- of its own.",
            _WRONG_USAGE,
        )


def _handoff(args: argparse.Namespace, store: Store) -> int:
    _check_only_prompt(find_account(store, args.account), args.rest)
    cwd = _here()
    agreed = review_handoff(
        args.account, args.source, args.session, store, cwd, only_basic=args.basic
    )
    if agreed is None:
        say("Not started.")
        return _FAILED
    # The account can have changed while the review was open.
    account = find_account(store, agreed.destination.name)
    return _start(account, args, cwd, store, {}, handoff=agreed)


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
        "nearly_out": is_nearly_out(usage),
        "measured_at": usage.measured_at or None,
        "error": usage.error and clean(usage.error),
    }


def _with_labels_now(accounts: dict[str, Account], store: Store) -> dict[str, Account]:
    return {n: replace(a, label=label_now(a, store)) for n, a in accounts.items()}


def shows_bars(out: TextIO | None, width: int) -> bool:
    """Whether a person sees it there, with room and characters for bars."""
    if out is None or not out.isatty() or width < LEAST_WIDTH:
        return False
    try:
        (FULL + EMPTY + "·…").encode(out.encoding or "ascii")
    except (LookupError, UnicodeEncodeError):
        return False
    return True


def _implied(store: Store) -> str | None:
    """The account that a command takes here if it names none, if there is one."""
    try:
        return resolve_account(store, None, _here())[0].name
    except (CommandError, StoreError):
        return None  # the limits can be shown without it


def _usage(args: argparse.Namespace, store: Store) -> int:
    accounts = store.accounts()
    if not accounts and not args.json:
        say(HOW_TO_ADD)
        return 0
    usages = gather(accounts.values(), store)
    now = time.time()
    usages = {name: unexpired(usage, now) for name, usage in usages.items()}
    accounts = _with_labels_now(accounts, store)
    if args.json:
        data = {n: _usage_json(a, usages[n]) for n, a in accounts.items()}
        print(json.dumps(data, indent=2, allow_nan=False))
    else:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(errors="replace")
        width = shutil.get_terminal_size().columns
        is_seen = sys.stdout is not None and sys.stdout.isatty()
        found = hints(accounts.values(), usages, _implied(store)) if is_seen else {}
        if shows_bars(sys.stdout, width):
            look = look_for(sys.stdout)
            print(bars(accounts.values(), usages, now, width, look, found))
        else:
            print(table(accounts.values(), usages, now, width, found))
    return 0


def _show_pin(store: Store, cwd: Path) -> int:
    if store.pin_for(cwd) is None:
        say("No pin applies here.")
    try:
        account, why = resolve_account(store, None, cwd)
    except NoChoice as error:
        say(str(error))
        return 0
    label = label_now(account, store)
    say(f"A start here uses {account.name} ({account.tool}, {label}): {why}.")
    return 0


def _agree(question: Callable[[], str | None]) -> Callable[[], None]:
    """Ask, if there is a question. Returns a lock-time check that it still holds."""
    asked = question()
    if asked is not None and not confirm([asked]):
        raise CommandError("Nothing was changed.")

    def check() -> None:
        if question() != asked:
            raise CommandError("The pins or labels changed meanwhile: try again.")

    return check


def _clear_pin(store: Store, cwd: Path) -> int:
    check = _agree(lambda: unpin_question(store, cwd))
    removed = store.unpin(cwd, check=check)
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
    agreed = _agree(lambda: pin_question(store, cwd, account.name))

    def check() -> None:
        find_account(store, account.name)
        agreed()

    store.pin(cwd, account.name, check=check)
    say(f"Pinned {cwd} to {account.name} ({label_now(account, store)}).")
    return 0


def _open_picker(store: Store) -> int:
    """Let an account be chosen, then do what `run` or `continue` does with it."""
    banner.show(sys.stdout)
    choice = choose(store, _here())
    if choice is None:
        return 0
    args = _parse(choice)
    return args.handler(args, store)


def _named(argument: argparse.Action) -> None:
    """Mark an argument that takes an account's name, for completion."""
    argument.completes = completion.ACCOUNT


def _completion(args: argparse.Namespace, store: Store) -> int:
    if args.shell == completion.NAMES:
        names = completion.account_names(store)
        print("\n".join(names), end="\n" if names else "")
    else:
        print(completion.script(args.shell, _parser()), end="")
    return 0


def _add_completion_command(commands: argparse._SubParsersAction) -> None:
    about = "print a completion script for bash or zsh"
    command = commands.add_parser(
        "completion",
        help=about,
        description=f"{about}. For bash, in ~/.bashrc: source <(cerberus completion "
        "bash). For zsh, in ~/.zshrc after compinit: source <(cerberus completion "
        "zsh). The scripts ask for the account names with: cerberus completion "
        "accounts",
        allow_abbrev=False,
    )
    shell = command.add_argument(
        "shell", metavar="SHELL", choices=[*completion.SHELLS, completion.NAMES]
    )
    shell.completes = completion.choices(completion.SHELLS)
    command.set_defaults(handler=_completion)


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
    home = add.add_argument("--home", metavar="PATH", help="the tool's own folder")
    home.completes = completion.FOLDER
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
        _named(action(name, handler, about).add_argument("name", metavar="NAME"))
    label = action(
        "label",
        account_commands.set_label,
        "label whoever is signed in to an account now, or one login by its ID",
        "cerberus account label NAME LABEL\n"
        "       cerberus account label --identity TOOL:ID LABEL",
    )
    _named(label.add_argument("name", metavar="NAME", nargs="?"))
    label.add_argument("--identity", metavar="TOOL:ID")
    label.add_argument(
        "label", metavar="LABEL", choices=labels, help="work or personal"
    )
    shell = action(
        "shell",
        account_commands.set_shell,
        "show or set the shell that an account's agent runs commands in; "
        "default leaves it to the tool",
        "cerberus account shell NAME [bash|zsh|default]",
    )
    _named(shell.add_argument("name", metavar="NAME"))
    shell.add_argument(
        "shell",
        metavar="SHELL",
        nargs="?",
        choices=[*AGENT_SHELLS, account_commands.DEFAULT_SHELL],
    )


def _add_migrate_command(commands: argparse._SubParsersAction) -> None:
    group = commands.add_parser(
        "migrate", help="separate work and personal data", allow_abbrev=False
    )
    actions = group.add_subparsers(required=True, metavar="TOOL")
    about = (
        "give the work Claude account its own history and plugins, after showing "
        "a plan and asking"
    )
    claude = actions.add_parser(
        "claude", help=about, description=about, allow_abbrev=False
    )
    choice = claude.add_mutually_exclusive_group()
    choice.add_argument(
        "--undo", action="store_true", help="share the personal folders again"
    )
    choice.add_argument(
        "--archive",
        action="store_true",
        help="move originals that were copied to work out of the personal history",
    )
    claude.set_defaults(handler=migrate_claude)


def _add_doctor_command(commands: argparse._SubParsersAction) -> None:
    about = "say what is wrong and how to put it right, changing nothing"
    check = commands.add_parser(
        "doctor", help=about, description=about, allow_abbrev=False
    )
    check.add_argument(
        "--fix",
        action="store_true",
        help="repair Cerberus's own files and missing shared links, after asking",
    )
    check.set_defaults(handler=doctor)


def _add_sessions_command(commands: argparse._SubParsersAction) -> None:
    about = "list this folder's sessions, to pick one to resume or hand off"
    sessions = commands.add_parser(
        "sessions",
        help=about,
        description=f"{about}. Without a terminal, or with --json, it only prints them",
        allow_abbrev=False,
    )
    _named(sessions.add_argument("account", metavar="ACCOUNT", nargs="?"))
    sessions.add_argument("--json", action="store_true", help="print them as JSON")
    sessions.set_defaults(handler=_sessions)


def _add_handoff_command(commands: argparse._SubParsersAction) -> None:
    about = "start another account from a brief of where a session here left off"
    handoff = commands.add_parser(
        "handoff",
        help=about,
        description=f"{about}. The brief is shown first, to view, edit or send. "
        "The account being left writes it if it can and may. The other one is "
        f"sent nothing before you say so. {_NOT_CHECKED}",
        usage="cerberus handoff ACCOUNT [--from SOURCE] [--session ID] [--basic] "
        "[-- ARGS]",
        allow_abbrev=False,
    )
    _named(
        handoff.add_argument("account", metavar="ACCOUNT", help="the account to start")
    )
    _named(
        handoff.add_argument(
            "--from",
            dest="source",
            metavar="SOURCE",
            help="the account whose session it is, if not the pinned or default one",
        )
    )
    handoff.add_argument(
        "--session",
        metavar="ID",
        help="the session, or the start of its ID, if not the newest here",
    )
    handoff.add_argument(
        "--basic", action="store_true", help="make the brief without a model"
    )
    handoff.set_defaults(handler=_handoff, takes_rest=True)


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
        _named(command.add_argument("account", metavar="ACCOUNT", nargs="?"))
        command.set_defaults(handler=handler, takes_rest=True)
    _add_sessions_command(commands)
    _add_handoff_command(commands)
    usage = commands.add_parser(
        "usage", help="limits for every account", allow_abbrev=False
    )
    usage.add_argument("--json", action="store_true")
    usage.set_defaults(handler=_usage)
    pin = commands.add_parser(
        "pin", help="show or set the account for this folder", allow_abbrev=False
    )
    choice = pin.add_mutually_exclusive_group()
    _named(choice.add_argument("account", metavar="ACCOUNT", nargs="?"))
    choice.add_argument("--clear", action="store_true", help="remove this folder's pin")
    pin.set_defaults(handler=_pin)
    _add_doctor_command(commands)
    _add_account_commands(commands)
    _add_migrate_command(commands)
    _add_completion_command(commands)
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
        if not argv and can_draw():
            return _open_picker(Store(Path.home()))
        args = _parse(argv)
        if args is None:
            return _WRONG_USAGE
        return args.handler(args, Store(Path.home()))
    except SystemExit as error:  # from argparse, for --help or wrong usage
        return error.code if isinstance(error.code, int) else (1 if error.code else 0)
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
