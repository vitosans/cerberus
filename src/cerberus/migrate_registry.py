"""Plugin registries, which name the folder of the account they belong to."""

import json
import os
import shutil
from collections.abc import Iterator
from pathlib import Path

from cerberus.migrate_files import (
    MigrationError,
    copy_file,
    hash_bytes,
    hash_file,
    move,
    sync_folder,
)
from cerberus.migrate_state import Manifest, Registry

INSTALLED = "installed_plugins.json"
MARKETPLACES = "known_marketplaces.json"
REGISTRIES = (INSTALLED, MARKETPLACES)


def _places(name: str, data: dict) -> Iterator[tuple[dict, str]]:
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


def roots(home: Path) -> tuple[str, ...]:
    """The names an account's plugins folder can have, its own one first."""
    names = (home / "plugins", Path(os.path.realpath(home)) / "plugins")
    return tuple(dict.fromkeys(map(str, names)))


def rebase(value: str, old: tuple[str, ...], new: str) -> str:
    """The path below new if it is below one of old, and as it is if not."""
    for root in old:
        if value == root or value.startswith(f"{root}/"):
            return new + value[len(root) :]
    return value


def rewritten(
    path: Path, other: Path, own: Path, copy: Path | None = None
) -> tuple[bytes, bytes] | None:
    """The registry's content, and what it should be if that is different.

    Paths in the home other move to the home own, if they exist there. copy is
    where own's plugins are until they are put in place.
    """
    try:
        content = path.read_bytes()
        data = json.loads(content)
        if path.is_symlink() or not isinstance(data, dict):
            raise MigrationError(f"cannot use {path}: not a file with a JSON object")
        root = str(own / "plugins")
        changed = False
        for entry, key in _places(path.name, data):
            value = rebase(entry[key], roots(other), root)
            relative = value[len(root) :].lstrip("/")
            if value == entry[key] or ".." in relative.split("/"):
                continue
            if os.path.exists((copy or own / "plugins") / relative):
                entry[key], changed = value, True
        text = json.dumps(data, indent=2, ensure_ascii=False)
        end = "\n" if content.endswith(b"\n") else ""
        new = (text + end).encode()
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as error:
        raise MigrationError(f"cannot use {path}: {error}") from error
    return (content, new) if changed else None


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


def _temporary(path: Path) -> Path:
    return path.with_name(f"{path.name}.cerberus-new")


def clear_temporary(path: Path) -> None:
    """Delete what a replace that was interrupted left behind."""
    if os.path.lexists(_temporary(path)):
        os.unlink(_temporary(path))


def replace_registry(path: Path, new: bytes, backup: Path) -> None:
    """Put new content in place, once the old one is safely in backup."""
    temporary = _temporary(path)
    if not os.path.lexists(backup):
        clear_temporary(path)
        copy_file(path, temporary)
        move(temporary, backup)
    if hash_file(backup) != hash_file(path):
        raise MigrationError(f"{backup} is not a copy of {path}")
    clear_temporary(path)
    with open(temporary, "xb") as file:
        file.write(new)
        file.flush()
        shutil.copymode(path, temporary)
        os.fsync(file.fileno())
    os.replace(temporary, path)
    sync_folder(path.parent)


def rewrite_staged(staging: Path, personal: Path, work: Path) -> dict[str, str]:
    """Make the registries in the work copy name the work account's folder.

    Gives the new hash of each file written, backups included.
    """
    hashes = {}
    for name in REGISTRIES:
        path = staging / name
        if found := rewritten(path, personal, work, copy=staging):
            backup = free_backup(path, hash_bytes(found[0]))
            replace_registry(path, found[1], backup)
            hashes |= {file.name: hash_file(file) for file in (path, backup)}
    return hashes


def _change(path: Path, manifest: Manifest) -> Registry | None:
    """The change the personal registry needs, or needed if it was made."""
    known = next((r for r in manifest.registries if r.path == str(path)), None)
    if known and path.is_file() and hash_file(path) == known.changed:
        return known
    if found := rewritten(path, manifest.work, manifest.personal):
        original, new = map(hash_bytes, found)
        return Registry(str(path), original, new, str(free_backup(path, original)))
    # Once it was backed up it may have been changed, so undo has to look at it.
    return known if known and os.path.lexists(known.backup) else None


def personal_changes(manifest: Manifest) -> tuple[Registry, ...]:
    """The changes to the personal account's registries, made or not."""
    plugins = manifest.personal / "plugins"
    found = (_change(plugins / name, manifest) for name in REGISTRIES)
    return tuple(change for change in found if change)


def change_registries(manifest: Manifest) -> None:
    """Make the changes the manifest lists that are not made yet."""
    for registry in manifest.registries:
        path = Path(registry.path)
        if not path.is_file() or hash_file(path) != registry.original:
            continue
        found = rewritten(path, manifest.work, manifest.personal)
        if found is None or hash_bytes(found[1]) != registry.changed:
            raise MigrationError(f"{path} changed meanwhile: try again")
        replace_registry(path, found[1], Path(registry.backup))


def changed_registries(manifest: Manifest) -> list[str]:
    """Registries that an undo cannot put back, because they are not as left."""
    found = []
    for registry in manifest.registries:
        path, backup = Path(registry.path), Path(registry.backup)
        current = hash_file(path) if path.is_file() else ""
        if current == registry.original:
            continue
        if current != registry.changed:
            # Without a backup it was never changed by Cerberus.
            found += [str(path)] if os.path.lexists(backup) else []
        elif not backup.is_file() or hash_file(backup) != registry.original:
            found.append(str(backup))
    return found


def restore_registries(manifest: Manifest) -> None:
    """Move each backup back. changed_registries must have found nothing."""
    for registry in manifest.registries:
        path, backup = Path(registry.path), Path(registry.backup)
        clear_temporary(path)
        ours = (registry.original, registry.changed)
        if not path.is_file() or hash_file(path) not in ours:
            continue
        if backup.is_file() and hash_file(backup) == registry.original:
            os.replace(backup, path)
            sync_folder(path.parent)
