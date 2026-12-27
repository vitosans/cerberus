"""What the picker shows and changes, and which command its choice runs."""

import os
import re
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from cerberus.account_commands import (
    HOW_TO_ADD,
    CommandError,
    find_account,
)
from cerberus.labels import label_now
from cerberus.marks import look_for
from cerberus.models import Account, Label
from cerberus.output import say
from cerberus.picker import Action, Row, State, folder_text, pick
from cerberus.pins import pin_question, unpin_question
from cerberus.store import Store, StoreError
from cerberus.terminal import Terminal
from cerberus.usage import cached, gather
from cerberus.usage_bars import EMPTY, FULL


def _mark(rows: Sequence[Row], store: Store, cwd: Path) -> tuple[Row, ...]:
    """The rows with the pin, default and labels, as they are now."""
    here = cwd.resolve()
    folder, pinned = store.pin_for(here) or (None, None)
    accounts, default = store.accounts_and_default()
    implied = default if pinned is None else pinned
    return tuple(
        replace(
            row,
            label=label_now(accounts.get(row.account.name, row.account), store),
            pinned=row.account.name == pinned,
            inherited=row.account.name == pinned and folder != here,
            default=row.account.name == default,
            implied=row.account.name == implied,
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
    by_name = {account.name: idx for idx, account in enumerate(accounts)}
    selected, message = 0, ""
    pin = store.pin_for(cwd)
    if pin is not None:
        if pin[1] in by_name:
            selected = by_name[pin[1]]
        else:
            message = f"The pin that applies here names {pin[1]}, which does not exist."
    elif (default := store.default()) is not None:
        if default in by_name:
            selected = by_name[default]
        else:
            message = f"The default names {default}, which does not exist."
    return State(marked, selected, message, folder_text(cwd, Path.home()))


def _is_own_pin(store: Store, cwd: Path, name: str) -> bool:
    return store.pin_for(cwd) == (cwd.resolve(), name)


def _pin_prompt(store: Store, cwd: Path, name: str) -> str | None:
    """What _toggle_pin has to be asked about first. A no is the default."""
    if _is_own_pin(store, cwd, name):
        question = unpin_question(store, cwd)
    else:
        question = pin_question(store, cwd, name)
    return question and f"[y/N] {question}"


def _default_prompt(account: Account, store: Store) -> str | None:
    """Ask before making a work or unlabelled account the global default."""
    label = label_now(account, store)
    if label is Label.PERSONAL or store.default() == account.name:
        return None
    shown = "unlabelled" if label is Label.UNKNOWN else label.value
    return f"[y/N] Make {account.name} ({shown}) the default account?"


def _toggle_pin(store: Store, cwd: Path, name: str, expected_prompt: str | None) -> str:
    """Pin the folder, or unpin it if its own pin is this. Says what was done."""
    here = cwd.resolve()

    def check() -> None:
        find_account(store, name)
        if _pin_prompt(store, here, name) != expected_prompt:
            raise CommandError("The pins or labels changed meanwhile: try again.")

    if not _is_own_pin(store, here, name):
        store.pin(here, name, check=check)
        return f"Pinned this folder to {name}."
    store.unpin(here, check=check)
    message = "Removed this folder's pin."
    if pin := store.pin_for(here):
        message += f" A parent folder's pin to {pin[1]} still applies."
    return message


def _shorten_home(text: str) -> str:
    home = str(Path.home())
    if home == "/":
        return text
    return re.sub(rf"(?<![\w/]){re.escape(home)}(?=/|$)", "~", text)


def _change(state: State, action: Action, store: Store, cwd: Path) -> State:
    """Carry out PIN or DEFAULT. What goes wrong becomes the message.

    A pin or non-personal default may have to be asked about. The yes to that
    is only for the exact question that was shown.
    """
    name = state.rows[state.selected].account.name
    try:
        account = find_account(store, name)
        if action in (Action.PIN, Action.PIN_AGREED):
            question = _pin_prompt(store, cwd, account.name)
            if action is Action.PIN_AGREED and question != state.message:
                raise CommandError("The pins or labels changed meanwhile: try again.")
            if question and action is not Action.PIN_AGREED:
                return replace(
                    state,
                    asking=True,
                    asking_action=Action.PIN_AGREED,
                    message=question,
                )
            message = _toggle_pin(store, cwd, account.name, question)
        else:
            question = _default_prompt(account, store)
            if action is Action.DEFAULT_AGREED and question != state.message:
                raise CommandError(
                    "The default or labels changed meanwhile: try again."
                )
            if question and action is not Action.DEFAULT_AGREED:
                return replace(
                    state,
                    asking=True,
                    asking_action=Action.DEFAULT_AGREED,
                    message=question,
                )

            def check_default() -> None:
                found = find_account(store, account.name)
                if _default_prompt(found, store) != question:
                    raise CommandError(
                        "The default or labels changed meanwhile: try again."
                    )

            store.set_default(account.name, check=check_default)
            message = f"{account.name} is now the default account."
        return replace(state, rows=_mark(state.rows, store, cwd), message=message)
    except (CommandError, StoreError) as error:
        # Shorter, as there is only one line for it.
        return replace(state, message=_shorten_home(str(error)))


def _can_encode_bars(encoding: str) -> bool:
    try:
        (FULL + EMPTY + "·…").encode(encoding)
    except (LookupError, UnicodeEncodeError):
        return False
    return True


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
    encoding = sys.stdout.encoding or "utf-8"
    choice = pick(
        _picker_state(accounts, store, cwd),
        lambda children, report: gather(
            accounts, store, children=children, report=report
        ),
        lambda state, action: _change(state, action, store, cwd),
        Terminal(sys.stdin.fileno(), sys.stdout.fileno(), encoding),
        look=look_for(sys.stdout),
        allow_bars=_can_encode_bars(encoding),
    )
    if choice is None:
        return None
    action, name = choice
    return ("run" if action is Action.START else "continue"), name
