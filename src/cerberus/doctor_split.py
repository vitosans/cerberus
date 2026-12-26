"""Doctor's check that work history and plugins are separate from the personal ones.

It goes by the migration's own record and rules, and by what is there now.
"""

import os
import re
import shlex
from pathlib import Path

from cerberus.doctor_checks import Check
from cerberus.migrate import interrupted
from cerberus.migrate_files import MigrationError, short
from cerberus.migrate_places import is_folder, is_link, link_path, standing
from cerberus.migrate_plan import shares
from cerberus.migrate_registry import REGISTRIES, personal_roots
from cerberus.migrate_state import ITEMS, Manifest, load, manifest_path
from cerberus.migrate_status import state_text
from cerberus.migrate_texts import COMMAND, separate_text
from cerberus.models import Account
from cerberus.store import Store

_SPLIT = "history and plugins"


def _never_separated(account: Account, personal: Account, store: Store) -> Check:
    shared = [item for item in ITEMS if shares(account, item, personal)]
    if not shared:
        return Check(_SPLIT, "ok", f"not shared with {personal.name}")
    record = manifest_path(store.state_folder)
    undone = any(record.parent.glob("claude-undone-*.json"))
    after = "The separation was undone. " if undone else ""
    detail = (
        f"{separate_text(shared)} shared with {personal.name}. {after}"
        f"To separate them: {COMMAND}"
    )
    return Check(_SPLIT, "warn", detail)


def _again(link: Path, kept: Path) -> str:
    """Take the link out of the way, to where the migration keeps it."""
    old, new = shlex.quote(str(link)), shlex.quote(str(kept))
    return f"rm {old}" if kept.is_symlink() else f"mv {old} {new}"


def _as_undoable(manifest: Manifest, item: str) -> list[str]:
    """What makes the shared link the one that undo expects."""
    link, kept = manifest.work / item, link_path(manifest.work, item)
    commands = []
    if not is_link(link, manifest.links[item]):
        target = shlex.quote(manifest.links[item])
        commands.append(f"ln -sfn {target} {shlex.quote(str(link))}")
    if kept.is_symlink():
        commands.append(f"rm {shlex.quote(str(kept))}")
    return commands


def _renaming(personal: Path, copy: Path) -> list[str]:
    """What makes the copied plugin lists name the copy, if they need it.

    The lists as they were stay beside them. Everything they name was copied.
    """
    names = [n for n in REGISTRIES if (personal / "plugins" / n).is_file()]
    try:
        content = [(personal / "plugins" / n).read_bytes() for n in names]
    except OSError:
        return []  # which the check of the plugin lists reports
    text = b"".join(content).decode("utf-8", "replace")
    old = [f'"{root}/' for root in personal_roots(personal)]
    old = [start for start in old if start in text]
    if not old:
        return []
    new = re.sub(r"([\\&#])", r"\\\1", f'"{copy}/')
    scripts = [re.sub(r"([\\.*^$#\[\]])", r"\\\1", start) for start in old]
    edits = " ".join(f"-e {shlex.quote(f's#{each}#{new}#g')}" for each in scripts)
    files = " ".join(shlex.quote(str(copy / name)) for name in names)
    return [f"sed -i.before {edits} {files}"]


def _separate_again(
    manifest: Manifest, shared: list[str], personal: Account
) -> list[str]:
    """The commands, in order.

    Undoing and starting again sorts what was added meanwhile. It is not
    possible for a history whose originals were archived, and not needed for
    the plugins alone.
    """
    if "projects" in shared and not manifest.archive_begun:
        commands = [c for item in shared for c in _as_undoable(manifest, item)]
        return [*commands, f"{COMMAND} --undo", COMMAND]
    commands = []
    for item in shared:
        link = manifest.work / item
        commands.append(_again(link, link_path(manifest.work, item)))
        folder = shlex.quote(str(link))
        if item == "plugins":
            source = shlex.quote(f"{personal.home / item}/.")
            commands.append(f"cp -a {source} {folder}")
            commands += _renaming(personal.home, link)
        else:
            commands.append(f"mkdir -m 700 {folder}")
    return commands


def _shared_again(manifest: Manifest, shared: list[str], personal: Account) -> Check:
    commands = _separate_again(manifest, shared, personal)
    effect, note = "both accounts use the same plugins", ""
    if "projects" in shared:
        effect = "work sessions go into the personal history"
        place = short(manifest.work / "projects")
        note = (
            " What was added to the work history before that is not in the shared "
            f"one: if you moved it aside, move its project folders into {place} "
            "afterwards, without replacing what is there."
        )
    detail = (
        f"separated before, but shared with {personal.name} again: "
        f"{separate_text(shared)}. So {effect}.{note} To separate again, with Claude closed: "
        f"{', then '.join(commands)}"
    )
    return Check(_SPLIT, "warn", detail)


def _not_a_folder(folder: Path) -> str:
    if not os.path.lexists(folder):
        return f"there is no such folder any more: {short(folder)}"
    if folder.is_symlink():
        return f"{short(folder)} is now a link that Cerberus did not make"
    return f"{short(folder)} is no longer a folder"


def _separated(
    manifest: Manifest, account: Account, personal: Account, store: Store
) -> Check:
    """Whether what the migration recorded is still so."""
    if manifest.undo or interrupted(manifest):
        return Check(_SPLIT, "warn", state_text(store))
    base = standing(manifest)
    done = base.done if base else ()
    if shared := [item for item in done if shares(account, item, personal)]:
        return _shared_again(base, shared, personal)
    if gone := [i for i in done if not is_folder(account.home / i)]:
        problems = "; ".join(_not_a_folder(account.home / item) for item in gone)
        return Check(_SPLIT, "warn", f"were separated, but {problems}")
    if set(done) != set(ITEMS):
        return Check(_SPLIT, "warn", state_text(store))
    return Check(_SPLIT, "ok", f"separate from {personal.name}")


def split(account: Account, personal: Account, store: Store) -> Check:
    """What the migration has done, by its own record of it."""
    if account.label is personal.label:
        return Check(_SPLIT, "ok", f"{personal.name} has the same label")
    try:
        manifest = load(store.state_folder)
        if manifest is None or manifest.work != account.home:
            return _never_separated(account, personal, store)
        return _separated(manifest, account, personal, store)
    except MigrationError:
        record = short(manifest_path(store.state_folder))
        detail = (
            f"cannot tell what was separated: {record} cannot be used. Do not delete "
            f"it, as undoing needs it. More about it: {COMMAND}"
        )
        return Check(_SPLIT, "fail", detail)
