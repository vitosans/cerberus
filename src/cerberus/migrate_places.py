"""Where the shared links and the work account's copies are, at any moment."""

import os
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path

from cerberus.migrate_files import (
    MigrationError,
    free_name,
    short,
)
from cerberus.migrate_state import (
    ITEMS,
    Manifest,
    settled,
)


class Place(StrEnum):
    SHARED = "shared"  # the link is in place
    PLACED = "placed"  # the copy is in place
    BETWEEN = "between"  # neither, as something stopped between two renames
    STRAY = "stray"  # the same, and Claude has made a new folder there since


def staging_path(work: Path, item: str) -> Path:
    return work / f"{item}.cerberus-staging"


def link_path(work: Path, item: str) -> Path:
    """Where the link that was replaced is kept."""
    return work / f"{item}.cerberus-link"


def aside_path(work: Path, item: str, name: str) -> Path:
    """Where the undo of that name keeps the copy."""
    return work / f"{item}.cerberus-undone-{name}"


def found_path(work: Path, item: str) -> Path:
    """Where a folder that Claude made in between is kept."""
    return free_name(work / f"{item}.cerberus-found")


def found_text(path: Path) -> str:
    """What to do with a folder that found_path named, before or after."""
    item = path.name.split(".")[0]
    place = short(path.with_name(item))
    if item == "projects":
        return (
            f"New work kept in {short(path)}. Claude does not list it there: to use "
            f"it, move its project folders into {place}"
        )
    return (
        f"New plugin files kept in {short(path)}. Claude does not read them there: "
        f"to use them, move them into {place}"
    )


def is_found(path: Path) -> bool:
    return ".cerberus-found" in path.name


def is_folder(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def is_link(path: Path, target: str) -> bool:
    return path.is_symlink() and os.readlink(path) == target


def unexpected(folder: Path) -> MigrationError:
    return MigrationError(
        f"{folder}, or what Cerberus keeps beside it, is not as it was left, so "
        "nothing was done to it"
    )


def where(manifest: Manifest, item: str) -> Place:
    """Raises MigrationError if no interruption explains what is there."""
    folder, link = manifest.work / item, link_path(manifest.work, item)
    target = manifest.links[item]
    if is_link(folder, target) and not os.path.lexists(link):
        return Place.SHARED
    if not is_link(link, target):
        raise unexpected(folder)
    if not os.path.lexists(folder):
        return Place.BETWEEN
    if not is_folder(folder):
        raise unexpected(folder)
    elsewhere = [staging_path(manifest.work, item)]
    if manifest.undo:
        elsewhere.append(aside_path(manifest.work, item, manifest.undo))
    return Place.STRAY if any(map(os.path.lexists, elsewhere)) else Place.PLACED


def standing(manifest: Manifest) -> Manifest | None:
    """The manifest without a part whose copy was never put in place."""
    if manifest.state == "staged" and not started(manifest):
        return settled(manifest)
    return manifest


def shared_again(manifest: Manifest) -> tuple[str, ...]:
    """The separate parts that are the personal ones all the same, as somebody
    linked one to the other since."""
    return tuple(
        item
        for item in manifest.done
        if os.path.realpath(manifest.work / item)
        == os.path.realpath(manifest.personal / item)
    )


def unused_copies(work: Path, done: Sequence[str]) -> list[Path]:
    """Copies of parts that are not separate, left by a run that stopped."""
    folders = [staging_path(work, item) for item in ITEMS if item not in done]
    return [folder for folder in folders if os.path.lexists(folder)]


def started(manifest: Manifest) -> bool:
    """Whether starting over is impossible, as something was put in place."""
    if not manifest.pending:
        return manifest.lists == "pending"
    return any(
        os.path.lexists(link_path(manifest.work, item))
        or not (manifest.work / item).is_symlink()
        for item in manifest.pending
    )
