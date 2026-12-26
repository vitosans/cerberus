"""Going back to one shared Claude history and plugins folder."""

import os
import time
from dataclasses import replace
from pathlib import Path

from cerberus.migrate_checks import refuse_while_claude_runs
from cerberus.migrate_files import MigrationError, Tick, differences, move, no_tick
from cerberus.migrate_registry import changed_registries, restore_registries
from cerberus.migrate_state import (
    ITEMS,
    Manifest,
    account_homes,
    is_folder,
    is_link,
    link_path,
    load,
    manifest_path,
    save,
    some,
    staging_path,
    undone_path,
    unexpected,
)


def _is_volatile(name: str) -> bool:
    """Whether Claude rewrites this file in plugins by itself."""
    last = os.path.basename(name)
    cache = "-cache" in last and last.endswith(".json")
    return cache or last == ".last_inuse_sweep" or name.startswith("data/")


def _refuse_changed(manifest: Manifest, tick: Tick) -> None:
    """Raise MigrationError if an undo would hide work done since."""
    changed = []
    for item in ITEMS:
        folder = manifest.work / item
        staging = staging_path(manifest.work, item)
        link, target = link_path(manifest.work, item), manifest.links[item]
        if is_link(folder, target) and not os.path.lexists(link):
            continue
        if not is_link(link, target):
            raise unexpected(link)
        if not os.path.lexists(folder):
            continue
        if os.path.lexists(staging) or not is_folder(folder):
            raise unexpected(folder)
        ignored = _is_volatile if item == "plugins" else lambda name: False
        found = differences(folder, manifest.hashes_of(item), tick, ignored)
        changed += [str(folder / name) for name in found]
    changed += changed_registries(manifest)
    if changed:
        raise MigrationError(
            "cannot undo, and nothing was changed: these are new, changed or "
            f"missing since the separation: {some(changed)}"
        )


def _free_name(manifest: Manifest, state_dir: Path) -> str:
    base = name = time.strftime("%Y%m%d-%H%M%S")
    number = 2
    while any(
        os.path.lexists(path)
        for path in (
            *(_aside(manifest.work, item, name) for item in ITEMS),
            undone_path(state_dir, name),
        )
    ):
        name = f"{base}-{number}"
        number += 1
    return name


def _aside(work: Path, item: str, name: str) -> Path:
    return work / f"{item}.cerberus-undone-{name}"


def _restore(manifest: Manifest, item: str, name: str) -> None:
    """Move the copy aside and the symlink back, or finish that."""
    folder, link = manifest.work / item, link_path(manifest.work, item)
    aside = _aside(manifest.work, item, name)
    for copy in (staging_path(manifest.work, item), folder):
        if is_folder(copy):
            move(copy, aside)
    if os.path.lexists(link):
        move(link, folder)


def undo(state_dir: Path, tick: Tick = no_tick) -> tuple[Path, ...]:
    """Share both folders again. Gives the folders that now hold the copies."""
    manifest = load(state_dir)
    if manifest is None:
        raise MigrationError("nothing to undo: the accounts were not separated")
    if manifest.state == "archived":
        raise MigrationError(
            "cannot undo: originals were moved to the archive "
            f"({state_dir / 'archive' / 'claude'}), so the shared history would "
            "miss them"
        )
    accounts = account_homes(manifest)
    refuse_while_claude_runs(*accounts)
    _refuse_changed(manifest, tick)
    refuse_while_claude_runs(*accounts)
    if manifest.undo is None:
        manifest = replace(manifest, undo=_free_name(manifest, state_dir))
        save(manifest, state_dir)
    for item in ITEMS:
        _restore(manifest, item, manifest.undo)
    restore_registries(manifest)
    move(manifest_path(state_dir), undone_path(state_dir, manifest.undo))
    asides = (_aside(manifest.work, item, manifest.undo) for item in ITEMS)
    return tuple(path for path in asides if path.exists())
