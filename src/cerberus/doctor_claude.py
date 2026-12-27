"""Doctor's checks of what the Claude accounts share, and what they should not.

Settings are named by key only. Nothing is changed here: a missing link comes
with a fix, for doctor to ask about.
"""

import json
import os
import shlex
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from cerberus.doctor_checks import Check
from cerberus.doctor_split import split
from cerberus.migrate_files import MigrationError, short
from cerberus.migrate_places import link_path
from cerberus.migrate_plan import shares
from cerberus.migrate_registry import (
    REGISTRIES,
    named_places,
    personal_roots,
    roots,
)
from cerberus.migrate_state import ITEMS, load, some
from cerberus.migrate_texts import COMMAND, count_text, path_text
from cerberus.models import Account, Tool
from cerberus.output import one_line
from cerberus.store import Store

_SHARED = ("CLAUDE.md", "rules", "agents", "skills", "commands")
_KEEP_DAYS = 30  # what Claude does without the setting
_MISSING = object()


class _Unreadable(Exception):
    """A JSON file of Claude's that is there but cannot be understood."""


def _json_object(path: Path) -> dict:
    """Empty if there is no such file."""
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as error:
        raise _Unreadable(f"{short(path)} cannot be read") from error
    if not isinstance(data, dict):
        raise _Unreadable(f"{short(path)} cannot be read")
    return data


def _settings(account: Account) -> dict:
    return _json_object(account.home / "settings.json")


def clean_up(account: Account) -> Check:
    try:
        days = _settings(account).get("cleanupPeriodDays", _KEEP_DAYS)
    except _Unreadable:
        days = None
    known = type(days) is int and days > 0
    after = f"after {days} days" if known else "after an unknown time"
    detail = (
        f"Claude deletes this account's older sessions itself, {after} "
        "(cleanupPeriodDays in its settings.json)"
    )
    return Check("clean-up", "note", detail)


def personal_account(
    store: Store, accounts: Sequence[Account] | None = None
) -> Account | None:
    """The one in Claude's default folder, which the others can share with."""
    default = Path.home() / ".claude"
    source = store.accounts().values() if accounts is None else accounts
    claude = (a for a in source if a.tool is Tool.CLAUDE)
    return next((a for a in claude if a.home == default), None)


# The links that stay


def _is_linked(account: Account, personal: Account, store: Store) -> bool:
    """Whether the account shares anything with the personal one, or used to."""
    if any(shares(account, item, personal) for item in (*ITEMS, *_SHARED)):
        return True
    try:
        manifest = load(store.state_folder)
    except MigrationError:
        return any(os.path.lexists(link_path(account.home, item)) for item in ITEMS)
    return manifest is not None and manifest.work == account.home


def _make_link(link: Path, target: Path) -> None:
    """Raises OSError if anything is there, or the target has gone since."""
    if not target.exists():
        raise OSError(f"{short(target)} is no longer there")
    os.symlink(target, link)


def _missing_link(link: Path, target: Path, names: tuple[str, str]) -> Check:
    account, personal = names
    return Check(
        f"shared {link.name}",
        "warn",
        f"{short(link)} is missing, so {account} goes without what {personal} has. "
        "Link it: cerberus doctor --fix",
        fix=lambda: _make_link(link, target),
        change=(
            (
                f"{path_text(link)}: nothing is there now. It becomes a link to "
                f"{path_text(target)}, so that {account} uses what {personal} has."
            ),
            f"Nothing else is touched. To undo: rm {one_line(shlex.quote(str(link)))}",
        ),
        of_claude=True,
    )


def _in_the_way(link: Path, target: Path) -> Check:
    if not link.is_symlink():
        what = "is not a link"
    elif not link.exists():
        what = "is a link that leads nowhere"
    else:
        what = "is a link to somewhere else"
    detail = (
        f"{short(link)} {what}, though the others lead to {short(target.parent)}. "
        "It is left alone. To share it, move it away and use: cerberus doctor --fix"
    )
    return Check(f"shared {link.name}", "warn", detail)


def links(account: Account, personal: Account, store: Store) -> list[Check]:
    if not _is_linked(account, personal, store):
        detail = f"none, as nothing is linked to {personal.name}"
        return [Check("shared files", "ok", detail)]
    if not account.home.is_dir():
        return [Check("shared files", "warn", f"{short(account.home)} is missing")]
    found = []
    for item in _SHARED:
        link, target = account.home / item, personal.home / item
        if not target.exists():
            if link.is_symlink() and not link.exists():
                detail = (
                    f"{short(link)} is a link that leads nowhere, and {personal.name} "
                    f"has no {item} to share. It is left alone"
                )
                found.append(Check(f"shared {item}", "warn", detail))
        elif not os.path.lexists(link):
            found.append(_missing_link(link, target, (account.name, personal.name)))
        elif not shares(account, item, personal):
            found.append(_in_the_way(link, target))
    detail = f"those that {personal.name} has are linked"
    return found or [Check("shared files", "ok", detail)]


# Settings and plugin lists


def settings(account: Account, personal: Account) -> Check:
    try:
        ours, theirs = _settings(account), _settings(personal)
    except _Unreadable as error:
        return Check("settings", "warn", f"not compared: {error}")
    keys = sorted(
        key
        for key in ours.keys() | theirs.keys()
        if ours.get(key, _MISSING) != theirs.get(key, _MISSING)
    )
    if not keys:
        return Check("settings", "ok", f"the same as those of {personal.name}")
    homes = (account.home, personal.home)
    files = " ".join(shlex.quote(str(home / "settings.json")) for home in homes)
    detail = (
        f"not the same as those of {personal.name}: {some(keys)}. If that is not "
        f"meant, compare the two: diff {files}"
    )
    return Check("settings", "warn", detail)


@dataclass(frozen=True)
class _Named:
    """Paths of another account in an account's plugin lists."""

    paths: tuple[str, ...]
    shared: bool

    @property
    def broken(self) -> int:
        return sum(not os.path.exists(path) for path in self.paths)


def _named(account: Account, other: Account) -> _Named:
    plugins = account.home / "plugins"
    shared = os.path.realpath(plugins) == os.path.realpath(other.home / "plugins")
    # While shared, the real folder is just as much this account's own.
    folders = roots(other.home) if shared else personal_roots(other.home)
    paths = [
        entry[key]
        for name in REGISTRIES
        for entry, key in named_places(name, _json_object(plugins / name))
    ]
    inside = tuple(p for p in paths if p.startswith(tuple(f"{f}/" for f in folders)))
    return _Named(inside, shared)


def _plugin_text(named: _Named, other: Account) -> str:
    count = count_text(len(named.paths), "path")
    text = f"{count} in the folder of {other.name}"
    if named.broken:
        verb = "leads" if named.broken == 1 else "lead"
        return f"{text}, of which {named.broken} {verb} nowhere"
    if named.shared:
        return f"{text}, which is the same one while plugins are shared"
    return text


def _plugin_advice(account: Account, found: list[_Named]) -> str:
    """The migration corrects the personal lists, where the plugin exists."""
    correctable = any(len(n.paths) > n.broken and not n.shared for n in found)
    if correctable and account.home == Path.home() / ".claude":
        return f"To correct those that lead somewhere: {COMMAND}"
    return (
        "Install or remove those plugins with /plugin in this account's Claude: "
        f"cerberus run {account.name}"
    )


def plugin_lists(account: Account, others: list[Account]) -> Check:
    try:
        named = [(_named(account, other), other) for other in others]
    except _Unreadable as error:
        return Check("plugin lists", "warn", str(error))
    named = [(found, other) for found, other in named if found.paths]
    if not named:
        return Check("plugin lists", "ok", "name no other account's folder")
    detail = "; ".join(_plugin_text(found, other) for found, other in named)
    wrong = [found for found, _ in named if found.broken or not found.shared]
    if not wrong:
        return Check("plugin lists", "note", detail)
    return Check("plugin lists", "warn", f"{detail}. {_plugin_advice(account, wrong)}")


def _nobody_to_share_with() -> Check:
    detail = "not checked, as no account uses ~/.claude, which others can share with"
    return Check("shared files", "note", detail)


def steps(
    account: Account, store: Store, accounts: Sequence[Account] | None = None
) -> list[tuple[str, Callable]]:
    """The checks of one Claude account, by name."""
    source = store.accounts().values() if accounts is None else accounts
    personal = personal_account(store, source)
    claude = [a for a in source if a.tool is Tool.CLAUDE]
    others = [other for other in claude if other.name != account.name]
    found = [("clean-up", lambda: clean_up(account))]
    if personal is None:
        found.append(("shared files", _nobody_to_share_with))
    elif account.name != personal.name:
        found += [
            ("history and plugins", lambda: split(account, personal, store)),
            ("shared files", lambda: links(account, personal, store)),
            ("settings", lambda: settings(account, personal)),
        ]
    if others:
        found.append(("plugin lists", lambda: plugin_lists(account, others)))
    return found
