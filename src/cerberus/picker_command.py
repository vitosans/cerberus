"""What the picker shows and changes, and which command its choice runs."""

import os
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from cerberus.account_commands import (
    HOW_TO_ADD,
    CommandError,
    NoChoice,
    find_account,
    resolve_account,
)
from cerberus.labels import label_now
from cerberus.models import Account
from cerberus.output import say
from cerberus.picker import Action, Row, State, folder_text, pick
from cerberus.pins import pin_question, unpin_question
from cerberus.store import Store, StoreError
from cerberus.terminal import Terminal
from cerberus.usage import cached, gather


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
        Row(a, label_now(a, store), usages.get(a.name), pinned=False, default=False)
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


def _is_own_pin(store: Store, cwd: Path, name: str) -> bool:
    return store.pin_for(cwd) == (cwd.resolve(), name)


def _question(store: Store, cwd: Path, name: str) -> str | None:
    """What _toggle_pin has to be asked about first. A no is the default."""
    if _is_own_pin(store, cwd, name):
        question = unpin_question(store, cwd)
    else:
        question = pin_question(store, cwd, name)
    return question and f"[y/N] {question}"


def _toggle_pin(store: Store, cwd: Path, name: str) -> str:
    """Pin the folder, or unpin it if its own pin is this. Says what was done."""
    if not _is_own_pin(store, cwd, name):
        store.pin(cwd, find_account(store, name).name)
        return f"Pinned this folder to {name}."
    store.unpin(cwd)
    message = "Removed this folder's pin."
    if pin := store.pin_for(cwd):
        message += f" A parent folder's pin to {pin[1]} still applies."
    return message


def _change(state: State, action: Action, store: Store, cwd: Path) -> State:
    """Carry out PIN or DEFAULT. What goes wrong becomes the message.

    A pin may have to be asked about. The yes to that, PIN_AGREED, is only for
    the question that was shown.
    """
    name = state.rows[state.selected].account.name
    try:
        if action is not Action.DEFAULT:
            question = _question(store, cwd, find_account(store, name).name)
            agreed = action is Action.PIN_AGREED and question == state.message
            if question and not agreed:
                return replace(state, asking=True, message=question)
            message = _toggle_pin(store, cwd, name)
        else:
            store.set_default(find_account(store, name).name)
            message = f"{name} is now the default account."
        return replace(state, rows=_mark(state.rows, store, cwd), message=message)
    except (CommandError, StoreError) as error:
        # Shorter, as there is only one line for it.
        return replace(state, message=str(error).replace(str(Path.home()), "~"))


def can_draw() -> bool:
    streams = (sys.stdin, sys.stdout)
    terminals = all(stream is not None and stream.isatty() for stream in streams)
    return terminals and os.environ.get("TERM") != "dumb"


def choose(store: Store, cwd: Path) -> tuple[str, str] | None:
    """The command to run and the account's name, or None if nothing was chosen."""
    accounts = list(store.accounts().values())
    if not accounts:
        say(HOW_TO_ADD)
        return None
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
        return None
    action, name = choice
    return ("run" if action is Action.START else "continue"), name
