"""Moving originals that were copied to work out of the personal history."""

import errno
import os
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from cerberus.migrate_checks import refuse_while_claude_runs
from cerberus.migrate_files import (
    Kind,
    MigrationError,
    Report,
    Tick,
    copy_path,
    differences,
    fingerprint,
    hash_file,
    inside,
    look,
    make_folder,
    move,
    no_report,
    no_tick,
    scan_all,
    short,
)
from cerberus.migrate_places import shared_again, standing
from cerberus.migrate_remove import is_copy, remove_files, remove_or_keep
from cerberus.migrate_state import (
    Copied,
    Manifest,
    account_homes,
    archive_folder,
    load,
    partial_path,
    save,
)


@dataclass(frozen=True)
class _Part:
    """A transcript or a companion folder, and where it goes."""

    source: Path
    target: Path
    copy: Path  # on the work account
    hashes: dict[str, str]  # by path in the part. A transcript itself is ""


def _hashes(manifest: Manifest, session: Copied) -> dict[str, dict[str, str]]:
    """What was copied of the session, by its names in the project folder."""
    everything = manifest.hashes_of("projects")
    found = {}
    for name in session.names:
        base = f"{session.project}/{name}"
        whole = {"": everything[base]} if base in everything else {}
        start = f"{base}/"
        found[name] = whole | {
            path.removeprefix(start): value
            for path, value in everything.items()
            if path.startswith(start)
        }
    return found


def _parts(manifest: Manifest, session: Copied, state_dir: Path) -> list[_Part]:
    """The transcript is last: while it is there, the session is too."""
    source = manifest.personal / "projects" / session.project
    target = archive_folder(state_dir) / session.project
    copy = manifest.work / "projects" / session.project
    hashes = _hashes(manifest, session)
    if session.id not in hashes and (
        os.path.lexists(source / session.id) or os.path.lexists(target / session.id)
    ):
        hashes[session.id] = {}  # a companion folder made since
    return [
        _Part(source / name, target / name, copy / name, hashes[name])
        for name in reversed(hashes)
    ]


def transcript_changed(manifest: Manifest, session: Copied) -> bool:
    """Whether the session went on in its original place since it was copied."""
    folder = manifest.personal / "projects" / session.project
    return any(
        os.path.lexists(folder / name) and bool(differences(folder / name, hashes))
        for name, hashes in _hashes(manifest, session).items()
    )


def _remains_match(part: _Part) -> bool:
    """Whether all that is left of a source is also in its target."""
    left = differences(part.source, part.hashes)
    return not any(os.path.lexists(inside(part.source, name)) for name in left)


def _can_move(part: _Part) -> bool:
    """Whether it is safe to move, was partly moved, or is moved already."""
    if not os.path.lexists(part.target):
        return os.path.lexists(part.source) and not differences(
            part.source, part.hashes
        )
    if differences(part.target, part.hashes):
        return False
    return not os.path.lexists(part.source) or _remains_match(part)


def _grew_from(copy: Path, original: Path, value: str) -> bool:
    """Whether the copy still starts with all of the original."""
    entry, before = look(copy), look(original)
    if entry.kind is Kind.LINK:
        return fingerprint(copy, entry) == value
    return (
        entry.kind is Kind.FILE
        and entry.size >= before.size
        and hash_file(copy, before.size) == value
    )


def _is_same_entry(path: Path, other: Path) -> bool:
    """Whether both names are of one file, folder or link, not just alike."""
    try:
        return os.path.samestat(path.lstat(), other.lstat())
    except FileNotFoundError:
        return False


def _has_copy(part: _Part) -> bool:
    """Whether the work account still has all of it, apart from the original.

    Needs _can_move.
    """
    if _is_same_entry(part.copy, part.source):
        return False
    for name, value in part.hashes.items():
        copy, original = inside(part.copy, name), inside(part.source, name)
        if not os.path.lexists(original):
            original = inside(part.target, name)
        if _is_same_entry(copy, original):
            return False
        if not os.path.lexists(copy) or not _grew_from(copy, original, value):
            return False
    return True


def _remove_source(part: _Part) -> None:
    """Delete each original that is identical in the archive at that moment."""
    remove_files(
        part.source,
        lambda name: is_copy(inside(part.source, name), inside(part.target, name)),
    )


def _move_across(part: _Part, report: Report) -> None:
    """Copy to the archive's file system and check that. The source stays."""
    tree = scan_all(part.source)
    if not tree:
        raise MigrationError(f"{part.source} disappeared before it could be moved")
    if any(entry.kind is Kind.SPECIAL for entry in tree.values()):
        raise MigrationError(
            f"{short(part.source)} contains a special file that cannot be moved "
            "across file systems"
        )
    partial = partial_path(part.target)
    if kept := remove_or_keep(
        partial,
        lambda name: is_copy(inside(partial, name), inside(part.source, name)),
    ):
        report(
            f"Moved an unfinished copy, which is not like its original, to "
            f"{short(kept.folder)}"
        )
    copy_path(part.source, partial, tree)
    if differences(partial, part.hashes):
        raise MigrationError(f"the copy of {part.source} is not like the original")
    move(partial, part.target)


def _move(part: _Part, report: Report) -> None:
    found = os.path.lexists(part.source)
    if not os.path.lexists(part.target):
        if found and differences(part.source, part.hashes):
            raise MigrationError(
                f"{short(part.source)} changed since it was checked, so it stays "
                "where it is"
            )
        make_folder(part.target.parent)
        try:
            move(part.source, part.target)
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            _move_across(part, report)
    if os.path.lexists(part.source):
        _remove_source(part)
    if os.path.lexists(part.source):
        raise MigrationError(
            f"not all of {short(part.source)} is the same in {short(part.target)}, so "
            "the rest of it stays where it is"
        )
    if found:
        report(f"Moved {short(part.source)} to {short(part.target)}")


def _usable(state_dir: Path) -> Manifest:
    manifest = load(state_dir)
    if manifest is not None and not manifest.undo:
        manifest = standing(manifest)
    if manifest is None or "projects" not in manifest.items:
        raise MigrationError("the history is not separated, so nothing can be archived")
    if manifest.undo:
        raise MigrationError(
            "an undo was interrupted. Go on with: cerberus migrate claude --undo"
        )
    if manifest.state == "staged":
        raise MigrationError(
            "a separation was interrupted. Go on with: cerberus migrate claude"
        )
    if "projects" in shared_again(manifest):
        raise MigrationError(
            "the history is not separate any more, so its originals may be the only copy"
        )
    return manifest


def waiting(state_dir: Path) -> dict[Copied, list[tuple[Path, Path]]]:
    """Copied sessions with originals to archive, and where each would go."""
    manifest = _usable(state_dir)
    found = {}
    for session in manifest.copied:
        parts = _parts(manifest, session, state_dir)
        moves = [(p.source, p.target) for p in parts if os.path.lexists(p.source)]
        if moves:
            found[session] = moves
    return found


def _begin(manifest: Manifest, ready: dict[str, list[_Part]], state_dir: Path) -> None:
    """Save what will be moved before the first move, as undo must know of it."""
    for parts in ready.values():
        make_folder(parts[0].target.parent)  # so that it cannot fail later
    keys = tuple(dict.fromkeys((*manifest.archiving, *ready)))
    save(replace(manifest, state="archived", archiving=keys), state_dir)


def archive(
    state_dir: Path,
    chosen: Sequence[str],
    tick: Tick = no_tick,
    report: Report = no_report,
) -> list[str]:
    """Move the originals of these sessions, given and returned as PROJECT/ID.

    Gives those it left alone: one is only moved if the original is as it was
    copied, the work account still has all of its copy, and nothing else has its
    place in the archive.
    """
    manifest = _usable(state_dir)
    unknown = set(chosen) - set(manifest.sessions)
    if unknown:
        raise MigrationError(f"not copied, so not archived: {', '.join(unknown)}")
    refuse_while_claude_runs(*account_homes(manifest))
    ready, skipped = {}, []
    for session in manifest.copied:
        if session.key not in chosen:
            continue
        tick("Checking")
        parts = _parts(manifest, session, state_dir)
        if all(map(_can_move, parts)) and all(map(_has_copy, parts)):
            ready[session.key] = parts
        else:
            skipped.append(session.key)
    if ready:
        refuse_while_claude_runs(*account_homes(manifest))
        _begin(manifest, ready, state_dir)
    for parts in ready.values():
        tick("Moving")
        refuse_while_claude_runs(*account_homes(manifest))
        for part in parts:
            _move(part, report)
    return skipped
