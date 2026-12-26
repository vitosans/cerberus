"""What to ask before a folder's pin changes, as the next start follows the pin."""

from pathlib import Path

from cerberus.labels import label_now
from cerberus.models import Label
from cerberus.store import Store


def _named(name: str, store: Store) -> tuple[str, Label]:
    """The account in words, with the label of who is signed in."""
    account = store.accounts().get(name)
    if account is None:
        return f"{name} (no such account)", Label.UNKNOWN
    label = label_now(account, store)
    return f"{name} ({label})", label


def _is_alike(one: str, other: str, store: Store) -> bool:
    """Whether work and personal stay as they are if one replaces the other."""
    label = _named(one, store)[1]
    known = label is not Label.UNKNOWN
    return one == other or (known and label is _named(other, store)[1])


def pin_question(store: Store, folder: Path, name: str) -> str | None:
    """Of pinning the folder to this account. None if there is nothing to ask."""
    found = store.pin_for(folder)
    if found is None or _is_alike(found[1], name, store):
        return None
    now, new = _named(found[1], store)[0], _named(name, store)[0]
    return f"Pinned to {now}. Pin to {new} instead?"


def _next(store: Store, above: tuple[Path, str] | None) -> str:
    if above:
        return f"{_named(above[1], store)[0]}, pinned at {above[0]}"
    default = store.default()
    if default is None:
        return "no account, as there is no default"
    return f"the default account {_named(default, store)[0]}"


def unpin_question(store: Store, folder: Path) -> str | None:
    """Of removing the folder's own pin. None if there is nothing to ask."""
    here = folder.resolve()
    found = store.pin_for(here)
    if found is None or found[0] != here:
        return None
    above = store.pin_for(here.parent) if here.parent != here else None
    if above and _is_alike(found[1], above[1], store):
        return None
    now = _named(found[1], store)[0]
    return f"Unpin from {now}? Next here: {_next(store, above)}."
