"""The folders in which copies are prepared: which are Cerberus's, and their end.

Each is recorded before it is made. A folder of that name without a record is
the user's, and stops the command before it changes anything.
"""

import json
import os
from collections.abc import Sequence
from pathlib import Path

from cerberus.adapters.claude import untyped_session
from cerberus.migrate_files import (
    Kind,
    MigrationError,
    Report,
    Tick,
    hash_bytes,
    hash_file,
    look,
    make_folder,
    no_report,
    no_tick,
    short,
    sync_folder,
)
from cerberus.migrate_places import (
    is_folder,
    staging_path,
    standing,
    started,
    unused_copies,
)
from cerberus.migrate_registry import (
    REGISTRIES,
    personal_roots,
    plugins_folder,
    rebase,
    rewritten,
    temporary_path,
)
from cerberus.migrate_remove import Kept, Spare, is_copy, remove_or_keep
from cerberus.migrate_state import ITEMS, load, manifest_path, save, some
from cerberus.store import StoreError, write_private

_VERSION = 1

# By path, whether it was made. If not, a run was about to make it.
_Record = dict[str, bool]


def _record_path(state_dir: Path) -> Path:
    return manifest_path(state_dir).with_name("claude-staging.json")


def _load_record(state_dir: Path) -> _Record:
    path = _record_path(state_dir)
    try:
        data = json.loads(path.read_bytes())
        folders = data["folders"]
        if data["version"] != _VERSION or not all(
            os.path.isabs(name) and isinstance(made, bool)
            for name, made in folders.items()
        ):
            raise ValueError("it holds an invalid value")
    except FileNotFoundError:
        return {}
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as error:
        raise MigrationError(
            f"cannot use {path}, so nothing was done: {error}. It says which folders "
            "Cerberus made"
        ) from error
    return folders


def _save_record(record: _Record, state_dir: Path) -> None:
    path = _record_path(state_dir)
    make_folder(path.parent)
    try:
        write_private(path, {"version": _VERSION, "folders": record})
    except StoreError as error:
        raise MigrationError(str(error)) from error
    sync_folder(path.parent)


def make_staging(state_dir: Path, folder: Path) -> None:
    """Make it, empty. Nothing may be put in it before this returns."""
    record = _load_record(state_dir)
    _save_record(record | {str(folder): False}, state_dir)
    if not (is_folder(folder) and not os.listdir(folder)):
        os.mkdir(folder, 0o700)
    sync_folder(folder.parent)
    _save_record(record | {str(folder): True}, state_dir)


def forget_staging(state_dir: Path) -> None:
    """Drop the record of folders that are not there any more."""
    record = _load_record(state_dir)
    left = {name: made for name, made in record.items() if os.path.lexists(name)}
    if left != record:
        _save_record(left, state_dir)


def foreign(state_dir: Path, work: Path) -> list[Path]:
    """What has the name of a staging folder, but was not made by Cerberus."""
    record = _load_record(state_dir)
    found = []
    for folder in (staging_path(work, item) for item in ITEMS):
        if not os.path.lexists(folder):
            continue
        made = record.get(str(folder))
        # Between the two records, the folder is there but still empty.
        ours = made is not None and is_folder(folder)
        if not ours or (not made and os.listdir(folder)):
            found.append(folder)
    return found


def refuse_foreign(state_dir: Path, work: Path) -> None:
    """Raise MigrationError if a staging folder's name is taken."""
    forget_staging(state_dir)
    if found := foreign(state_dir, work):
        raise MigrationError(
            f"there is {some([short(path) for path in found])}, but Cerberus did not "
            "make it, so it is left alone. Cerberus needs that name: look at it and "
            "move it away first"
        )


def _is_staged_list(
    path: Path, name: str, source: Path, own: Path, roots: tuple[str, ...], known: str
) -> bool:
    """Whether it is a plugin list that Cerberus made from the one in source.

    known is the hash that the manifest has for the list, if any.
    """
    for registry in REGISTRIES:
        original, new = source / registry, temporary_path(source / registry).name
        backup = name.startswith(f"{registry}.cerberus-backup")
        if name not in (registry, new) and not backup:
            continue
        if is_copy(path, original):
            return True
        if backup or look(original).kind is not Kind.FILE:
            return False
        value = hash_file(path)
        if name == registry and value == known:
            return True
        found = rewritten(original, roots, own, copy=source)
        return found is not None and value == hash_bytes(found.new)
    return False


def _spare(item: str, personal: Path, work: Path, recorded: dict[str, str]) -> Spare:
    """The check for remove_or_keep of this item's staging folder."""
    staging = staging_path(work, item)
    plugins = item == "plugins"
    source = plugins_folder(personal) if plugins else personal / item
    own = work / "plugins"
    roots = personal_roots(personal)

    def spare(name: str) -> bool:
        path, original = staging / name, source / name
        if is_copy(path, original):
            return True
        if not plugins:
            return False
        try:
            entry = look(path)
            if entry.kind is Kind.LINK:
                other = look(original)
                retargeted = rebase(other.target, roots, str(own))
                return other.kind is Kind.LINK and entry.target == retargeted
            if entry.kind is not Kind.FILE:
                return False
            return _is_staged_list(
                path, name, source, own, roots, recorded.get(name, "")
            )
        except (MigrationError, OSError):
            return False  # not sure, so it is not one

    return spare


def _is_transcript(name: str) -> bool:
    return name.endswith(".jsonl") and name.count("/") == 1


def _describe(folder: Path, name: str) -> str:
    """The title of a session, with its path, or only the path."""
    if not _is_transcript(name):
        return name
    try:
        return f"{untyped_session(folder / name).title} ({name})"
    except OSError:
        return name


def kept_text(item: str, staging: Path, kept: Kept, personal: Path) -> str:
    """Where it is, what is only there, and what to do with it."""
    count = len(kept.only_there)
    files = f"{count} file{'' if count == 1 else 's'}"
    ordered = sorted(kept.only_there, key=lambda name: not _is_transcript(name))
    history = item == "projects"
    named = [_describe(kept.folder, n) if history else n for n in ordered]
    text = (
        f"Moved the unused copies in {short(staging)} aside to {short(kept.folder)}. "
    )
    if named:
        text += (
            f"{files} there can be the only copy, as no identical original was "
            f"found: {some(named)}. "
        )
    if kept.unread:
        text += "Not all of it could be read. "
    if not history:
        return f"{text}Claude does not list or use it there"
    return (
        f"{text}Claude does not list it there. To bring a session back, copy its "
        ".jsonl file, and the folder with the same name if there is one, into the "
        f"project folder of the same name in {short(personal / 'projects')}, but only "
        "if no file of that name is there"
    )


def remove_unused(
    state_dir: Path,
    personal: Path,
    work: Path,
    done: Sequence[str],
    report: Report = no_report,
    tick: Tick = no_tick,
) -> None:
    """Delete copies that were never in use, or keep them aside if the
    originals are not all there."""
    refuse_foreign(state_dir, work)
    manifest = load(state_dir)
    recorded = manifest.hashes_of("plugins") if manifest else {}
    unused = unused_copies(work, done)
    for item in ITEMS:
        staging = staging_path(work, item)
        if staging not in unused:
            continue
        kept = remove_or_keep(staging, _spare(item, personal, work, recorded), tick)
        if kept:
            report(kept_text(item, staging, kept, personal))
        else:
            report(f"Removed the unused copies in {short(staging)}")
        forget_staging(state_dir)


def forget_unfinished(
    state_dir: Path,
    personal: Path,
    work: Path,
    report: Report = no_report,
    tick: Tick = no_tick,
) -> None:
    """Clear up copies that were never put in place, and what is known of them."""
    manifest = load(state_dir)
    if manifest is not None and (manifest.undo or started(manifest)):
        return
    base = standing(manifest) if manifest else None
    remove_unused(state_dir, personal, work, base.done if base else (), report, tick)
    if base is not None and base != manifest:
        save(base, state_dir)
    elif base is None and manifest is not None:
        path = manifest_path(state_dir)
        os.unlink(path)
        sync_folder(path.parent)
