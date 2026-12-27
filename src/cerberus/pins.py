"""What to ask before a folder's pin changes, as the next start follows the pin."""

from pathlib import Path

from cerberus.labels import label_now
from cerberus.models import Account, Label
from cerberus.output import one_line
from cerberus.store import Store


def _named(name: str, accounts: dict[str, Account], store: Store) -> tuple[str, Label]:
    """The account in words, with the label of who is signed in."""
    safe = one_line(name)
    account = accounts.get(name)
    if account is None:
        return f"{safe} (no such account)", Label.UNKNOWN
    label = label_now(account, store)
    return f"{safe} ({label})", label


def _is_alike(one: str, other: str, first: Label, second: Label) -> bool:
    """Whether work and personal stay as they are if one replaces the other."""
    return one == other or (first is not Label.UNKNOWN and first is second)


def pin_question(store: Store, folder: Path, name: str) -> str | None:
    """Of pinning the folder to this account. None if there is nothing to ask."""
    found = store.pin_for(folder)
    if found is None:
        return None
    accounts = store.accounts()
    now_text, now_label = _named(found[1], accounts, store)
    new_text, new_label = _named(name, accounts, store)
    if _is_alike(found[1], name, now_label, new_label):
        return None
    return f"Pinned to {now_text}. Pin to {new_text} instead?"


def _next(
    accounts: dict[str, Account],
    default: str | None,
    store: Store,
    above: tuple[Path, str] | None,
) -> str:
    if above:
        return f"{_named(above[1], accounts, store)[0]}, pinned at {one_line(above[0])}"
    if default is None:
        return "no account, as there is no default"
    return f"the default account {_named(default, accounts, store)[0]}"


def unpin_question(store: Store, folder: Path) -> str | None:
    """Of removing the folder's own pin. None if there is nothing to ask."""
    here = folder.resolve()
    found = store.pin_for(here)
    if found is None or found[0] != here:
        return None
    above = store.pin_for(here.parent) if here.parent != here else None
    accounts, default = store.accounts_and_default()
    now_text, now_label = _named(found[1], accounts, store)
    if above:
        _, above_label = _named(above[1], accounts, store)
        if _is_alike(found[1], above[1], now_label, above_label):
            return None
    return (
        f"Unpin from {now_text}? Next here: {_next(accounts, default, store, above)}."
    )
