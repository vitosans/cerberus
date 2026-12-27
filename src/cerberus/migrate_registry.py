"""Plugin registries, which name the folder of the account they belong to."""

import json
import os
import shutil
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path

from cerberus.migrate_files import (
    MigrationError,
    Report,
    copy_file,
    hash_bytes,
    hash_file,
    move,
    no_report,
    require_folder,
    short,
    sync_folder,
)
from cerberus.migrate_remove import is_copy, remove_or_keep
from cerberus.migrate_state import Manifest, Registry

INSTALLED = "installed_plugins.json"
MARKETPLACES = "known_marketplaces.json"
REGISTRIES = (INSTALLED, MARKETPLACES)


def named_places(name: str, data: dict) -> Iterator[tuple[dict, str]]:
    """Each object that names a plugin folder, with the key that does."""
    if name == MARKETPLACES:
        entries, key = list(data.values()), "installLocation"
    else:
        plugins = data.get("plugins")
        lists = plugins.values() if isinstance(plugins, dict) else ()
        entries = [e for found in lists if isinstance(found, list) for e in found]
        key = "installPath"
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get(key), str):
            yield entry, key


def plugins_folder(personal: Path) -> Path:
    """The personal plugins folder itself, if that is a link."""
    return Path(os.path.realpath(personal / "plugins"))


def roots(home: Path) -> tuple[str, ...]:
    """The names an account's plugins folder can have, its own one first."""
    names = (home / "plugins", Path(os.path.realpath(home)) / "plugins")
    return tuple(dict.fromkeys(map(str, names)))


def personal_roots(home: Path) -> tuple[str, ...]:
    """Like roots, with the folder that the personal one may be a link to."""
    return tuple(dict.fromkeys((*roots(home), str(plugins_folder(home)))))


def rebase(value: str, old: tuple[str, ...], new: str) -> str:
    """The path below new if it is below one of old, and as it is if not."""
    for root in old:
        if value == root or value.startswith(f"{root}/"):
            return new + value[len(root) :]
    return value


@dataclass(frozen=True)
class Rewrite:
    old: bytes
    new: bytes
    entries: tuple[tuple[str, str], ...]


def rewritten(
    path: Path, others: tuple[str, ...], own: Path, copy: Path | None = None
) -> Rewrite | None:
    """What the registry should be, or None if it is right as it is.

    Paths below others, another account's plugins, move to own, this account's,
    if they exist there. copy is where own is until it is put in place.
    """
    try:
        if path.is_symlink():
            raise MigrationError(f"cannot use {path}: not a file with a JSON object")
        content = path.read_bytes()
        data = json.loads(content)
        if not isinstance(data, dict):
            raise MigrationError(f"cannot use {path}: not a file with a JSON object")
        entries = []
        for entry, key in named_places(path.name, data):
            old, new = entry[key], rebase(entry[key], others, str(own))
            relative = new[len(str(own)) :].lstrip("/")
            if new == old or ".." in relative.split("/"):
                continue
            if os.path.lexists((copy or own) / relative):
                entry[key] = new
                entries.append((old, new))
        text = json.dumps(data, indent=2, ensure_ascii=False)
        end = "\n" if content.endswith(b"\n") else ""
        encoded = (text + end).encode()
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as error:
        raise MigrationError(f"cannot use {path}: {error}") from error
    return Rewrite(content, encoded, tuple(entries)) if entries else None


def free_backup(path: Path, original: str) -> Path:
    """Where to keep the original: a free name, or one that already holds it."""
    first = path.with_name(f"{path.name}.cerberus-backup")
    candidate, number = first, 2
    while os.path.lexists(candidate):
        regular = candidate.is_file() and not candidate.is_symlink()
        if regular and hash_file(candidate) == original:
            break
        candidate = first.with_name(f"{first.name}-{number}")
        number += 1
    return candidate


def temporary_path(path: Path) -> Path:
    """Where new content for the registry is prepared."""
    return path.with_name(f"{path.name}.cerberus-new")


def clear_temporary(path: Path, changed: str, report: Report = no_report) -> None:
    """Clear what a replace that was interrupted left behind.

    It is deleted if it is like the registry or like what that would become,
    whose hash is changed. If not, it is kept aside.
    """
    temporary = temporary_path(path)

    def spare(name: str) -> bool:
        if name:
            return False  # in a folder, which Cerberus never makes there
        if is_copy(temporary, path):
            return True
        try:
            return path.is_file() and hash_file(temporary) == changed
        except OSError:
            return False  # not sure, so it is not one

    if kept := remove_or_keep(temporary, spare):
        report(
            f"Moved {short(temporary)}, which is not a plugin list that can be made "
            f"again, aside to {short(kept.folder)}"
        )


def _private_create(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW, 0o600)


def replace_registry(
    path: Path, new: bytes, backup: Path, report: Report = no_report
) -> None:
    """Put new content in place, once the old one is safely in backup."""
    temporary, changed = temporary_path(path), hash_bytes(new)
    if not os.path.lexists(backup):
        clear_temporary(path, changed, report)
        copy_file(path, temporary)
        move(temporary, backup)
    clear_temporary(path, changed, report)
    with open(temporary, "xb", opener=_private_create) as file:
        file.write(new)
        file.flush()
        shutil.copymode(path, temporary, follow_symlinks=False)
        os.fsync(file.fileno())
    if not is_copy(path, backup):
        temporary.unlink(missing_ok=True)
        raise MigrationError(f"{backup} is not a copy of {path}, so that is kept")
    os.replace(temporary, path)
    sync_folder(path.parent)


def rewrite_staged(staging: Path, personal: Path, work: Path) -> dict[str, str]:
    """Make the registries in the work copy name the work account's folder.

    Gives the new hash of each file written, backups included.
    """
    require_folder(staging)
    hashes = {}
    for name in REGISTRIES:
        path = staging / name
        others = personal_roots(personal)
        if found := rewritten(path, others, work / "plugins", copy=staging):
            backup = free_backup(path, hash_bytes(found.old))
            replace_registry(path, found.new, backup)
            hashes |= {file.name: hash_file(file) for file in (path, backup)}
    return hashes


def _rewrite_personal(path: Path, personal: Path, work: Path) -> Rewrite | None:
    return rewritten(path, roots(work), personal / "plugins")


def personal_changes(personal: Path, work: Path) -> tuple[Registry, ...]:
    """The changes that the personal account's registries need now."""
    changes = []
    for name in REGISTRIES:
        path = personal / "plugins" / name
        if found := _rewrite_personal(path, personal, work):
            original, new = hash_bytes(found.old), hash_bytes(found.new)
            backup = str(free_backup(path, original))
            changes.append(Registry(str(path), original, new, backup, found.entries))
    return tuple(changes)


def with_current_changes(manifest: Manifest) -> Manifest:
    """The manifest with the changes still to make, and those already made.

    Claude may have written to a registry since the changes were listed.
    """
    needed = personal_changes(manifest.personal, manifest.work)
    paths = {change.path for change in needed}
    made = [
        known
        for known in manifest.registries
        if known.path not in paths and os.path.lexists(known.backup)
    ]
    both = sorted((*made, *needed), key=lambda change: change.path)
    return replace(manifest, registries=tuple(both))


def change_registries(manifest: Manifest, report: Report = no_report) -> None:
    """Make the changes the manifest lists that are not made yet."""
    for registry in manifest.registries:
        path, backup = Path(registry.path), Path(registry.backup)
        if not path.is_file() or hash_file(path) != registry.original:
            continue
        found = _rewrite_personal(path, manifest.personal, manifest.work)
        if found is None or hash_bytes(found.new) != registry.changed:
            raise MigrationError(f"{path} changed meanwhile: try again")
        replace_registry(path, found.new, backup, report)
        count = len(registry.entries)
        report(
            f"Changed {count} {'path' if count == 1 else 'paths'} in {short(path)}. "
            f"As it was: {short(backup)}"
        )
