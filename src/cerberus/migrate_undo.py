"""Going back to one shared Claude history and plugins folder."""

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from cerberus.migrate_checks import refuse_while_claude_runs
from cerberus.migrate_files import (
    MigrationError,
    Report,
    Tick,
    differences,
    move,
    no_report,
    no_tick,
    short,
)
from cerberus.migrate_places import (
    Place,
    aside_path,
    found_path,
    found_text,
    is_folder,
    is_found,
    link_path,
    staging_path,
    standing,
    unused_copies,
    where,
)
from cerberus.migrate_registry import clear_temporary, temporary_path
from cerberus.migrate_staging import (
    forget_staging,
    forget_unfinished,
    refuse_foreign,
    remove_unused,
)
from cerberus.migrate_state import (
    Manifest,
    account_homes,
    after_undo,
    load,
    manifest_path,
    save,
    some,
    undo_items,
    undone_path,
)


@dataclass(frozen=True)
class Review:
    """What an undo would do, and what to know before it."""

    renames: tuple[tuple[Path, Path], ...]  # the links that go back included
    plugins: tuple[str, ...]  # new, changed or missing in the work plugins
    missing: int  # copied history files that are gone
    lost: int  # of those, the ones without an original
    only_copies: int  # history files whose original is gone, but not the copy
    backups: tuple[Path, ...]  # of the personal lists, which stay as they are
    keeps_history: bool = False  # as originals were archived
    unused: tuple[Path, ...] = ()  # copies never put in place, to be cleared
    # New personal lists that were never put in place, to be cleared.
    temporary: tuple[Path, ...] = ()


@dataclass(frozen=True)
class Undone:
    folders: tuple[Path, ...]  # what was moved aside
    review: Review


def _is_volatile(name: str) -> bool:
    """Whether Claude rewrites this file in plugins by itself."""
    last = os.path.basename(name)
    cache = "-cache" in last and last.endswith(".json")
    return cache or last == ".last_inuse_sweep" or name.startswith("data/")


def _refuse_new_work(manifest: Manifest, tick: Tick) -> None:
    """Raise MigrationError if an undo would hide sessions made since."""
    if "projects" not in undo_items(manifest):
        return
    if where(manifest, "projects") is not Place.PLACED:
        return  # it is moved aside already, or was never in use
    folder = manifest.work / "projects"
    changed = [
        str(folder / name)
        for name in differences(folder, manifest.hashes_of("projects"), tick)
        if os.path.lexists(folder / name)
    ]
    if changed:
        raise MigrationError(
            "cannot undo, and nothing was changed: these are new or changed on "
            f"work since the separation: {some(changed)}"
        )


def _changed_plugins(manifest: Manifest, tick: Tick) -> tuple[str, ...]:
    if "plugins" not in manifest.items:
        return ()
    if where(manifest, "plugins") is not Place.PLACED:
        return ()
    folder = manifest.work / "plugins"
    hashes = manifest.hashes_of("plugins")
    found = differences(folder, hashes, tick, _is_volatile)
    return tuple(str(folder / name) for name in found)


def _renames(manifest: Manifest, item: str, name: str) -> list[tuple[Path, Path]]:
    """What is left to rename until the link is back."""
    work, folder = manifest.work, manifest.work / item
    staging, aside = staging_path(work, item), aside_path(work, item, name)
    place = where(manifest, item)
    renames = [(staging, aside)] if is_folder(staging) else []
    if place is Place.PLACED:
        renames.append((folder, aside))
    elif place is Place.STRAY:
        renames.append((folder, found_path(work, item)))
    if place is not Place.SHARED:
        renames.append((link_path(work, item), folder))
    return renames


def _history_counts(manifest: Manifest, name: str) -> tuple[int, int, int]:
    """missing, lost and only_copies of a Review."""
    if "projects" not in undo_items(manifest):
        return 0, 0, 0
    work = manifest.work
    places = [aside_path(work, "projects", name), staging_path(work, "projects")]
    if where(manifest, "projects") is Place.PLACED:
        places = [work / "projects"]
    copies = next((place for place in places if is_folder(place)), None)
    if copies is None:
        return 0, 0, 0
    originals = manifest.personal / "projects"
    missing = lost = only = 0
    for path in manifest.hashes_of("projects"):
        copied = os.path.lexists(copies / path)
        original = os.path.lexists(originals / path)
        missing += not copied
        lost += not copied and not original
        only += copied and not original
    return missing, lost, only


def _review(manifest: Manifest, name: str, tick: Tick) -> Review:
    items = undo_items(manifest)
    renames = [r for item in items for r in _renames(manifest, item, name)]
    backups = [Path(registry.backup) for registry in manifest.registries]
    temporary = [temporary_path(Path(r.path)) for r in manifest.registries]
    missing, lost, only = _history_counts(manifest, name)
    return Review(
        renames=tuple(renames),
        plugins=_changed_plugins(manifest, tick),
        missing=missing,
        lost=lost,
        only_copies=only,
        backups=tuple(path for path in backups if path.is_file()),
        keeps_history=manifest.archive_begun,
        unused=tuple(unused_copies(manifest.work, manifest.items)),
        temporary=tuple(path for path in temporary if os.path.lexists(path)),
    )


def _free_name(manifest: Manifest, state_dir: Path) -> str:
    base = name = time.strftime("%Y%m%d-%H%M%S")
    number = 2
    while any(
        os.path.lexists(path)
        for path in (
            *(aside_path(manifest.work, item, name) for item in manifest.items),
            undone_path(state_dir, name),
        )
    ):
        name = f"{base}-{number}"
        number += 1
    return name


def _release(manifest: Manifest, state_dir: Path) -> None:
    """Forget an undo that was begun, if it has not moved anything yet."""
    if manifest.undo is None:
        return
    items = undo_items(manifest)
    moved_aside = any(
        os.path.lexists(aside_path(manifest.work, i, manifest.undo)) for i in items
    )
    # Shared with nothing staged, as a link that was never replaced is shared too.
    restored_link = any(
        where(manifest, i) is Place.SHARED
        and not os.path.lexists(staging_path(manifest.work, i))
        for i in items
    )
    if not moved_aside and not restored_link:
        save(replace(manifest, undo=None), state_dir)


def _undoable(state_dir: Path) -> Manifest:
    manifest = load(state_dir)
    if manifest is not None and not manifest.undo:
        manifest = standing(manifest)
    if manifest is None:
        raise MigrationError("nothing to undo: the accounts were not separated")
    if not undo_items(manifest):
        raise MigrationError(
            "cannot undo: the history stays separate, as originals were moved to "
            f"the archive ({state_dir / 'archive' / 'claude'}) and the shared "
            "history would miss them. The plugins are not separate"
        )
    return manifest


def _if_plugins_unchanged(review: Review) -> bool:
    """For callers that cannot ask."""
    if review.plugins:
        raise MigrationError(
            f"the work plugins changed, so ask first: {some(review.plugins)}"
        )
    return True


def _restore(manifest: Manifest, item: str, name: str, report: Report) -> None:
    folder = manifest.work / item
    for source, target in _renames(manifest, item, name):
        move(source, target)
        if target == folder:
            report(f"Put back the link {short(folder)}")
        else:
            report(f"Moved {short(source)} to {short(target)}")
        if is_found(target):
            report(found_text(target))


def _clear_unused(
    manifest: Manifest, state_dir: Path, report: Report, tick: Tick
) -> None:
    """Of the parts that this undo is not about, whatever state they are in."""
    homes = manifest.personal, manifest.work
    forget_unfinished(state_dir, *homes, report, tick)
    remove_unused(state_dir, *homes, manifest.items, report, tick)


def undo(
    state_dir: Path,
    approve: Callable[[Review], bool] = _if_plugins_unchanged,
    tick: Tick = no_tick,
    report: Report = no_report,
) -> Undone | None:
    """Share the folders again, if approve agrees to it. None if it does not.

    Once originals are archived, this is about the plugins only.

    Refuses if there is new work in the history, until that is moved aside. From
    then on an undo that was interrupted can always be finished.
    """
    manifest = _undoable(state_dir)
    refuse_foreign(state_dir, manifest.work)
    accounts = account_homes(manifest)
    refuse_while_claude_runs(*accounts)
    name = manifest.undo or _free_name(manifest, state_dir)
    try:
        _refuse_new_work(manifest, tick)
        review = _review(manifest, name, tick)
        if not approve(review):
            _release(manifest, state_dir)
            return None
        refuse_foreign(state_dir, manifest.work)  # the answer may have taken a while
        _refuse_new_work(manifest, tick)
    except MigrationError:
        _release(manifest, state_dir)
        raise
    refuse_while_claude_runs(*accounts)
    if manifest.undo is None:
        _clear_unused(manifest, state_dir, report, tick)
        manifest = replace(manifest, undo=name)
        save(manifest, state_dir)
    items = undo_items(manifest)
    for item in items:
        _restore(manifest, item, name, report)
    for registry in manifest.registries:
        clear_temporary(Path(registry.path), registry.changed, report)
    forget_staging(state_dir)
    if left := after_undo(manifest):
        save(left, state_dir)
    else:
        move(manifest_path(state_dir), undone_path(state_dir, name))
    asides = [aside_path(manifest.work, item, name) for item in items]
    links = {manifest.work / item for item in items}
    moved = [target for _, target in review.renames if target not in links]
    folders = dict.fromkeys((*(a for a in asides if a.exists()), *moved))
    return Undone(tuple(folders), review)
