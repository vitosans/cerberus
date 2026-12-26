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
    Tick,
    copy_tree,
    differences,
    discard,
    fingerprint,
    inside,
    make_folder,
    move,
    no_tick,
    scan_all,
    sync_folder,
)
from cerberus.migrate_state import Copied, Manifest, account_homes, load, save


@dataclass(frozen=True)
class _Part:
    """A transcript or a companion folder, and where it goes."""

    source: Path
    target: Path
    hashes: dict[str, str]  # by path in the part. A transcript itself is ""


def archive_folder(state_dir: Path) -> Path:
    return state_dir / "archive" / "claude"


def _parts(manifest: Manifest, session: Copied, state_dir: Path) -> list[_Part]:
    projects, archived = manifest.personal / "projects", archive_folder(state_dir)
    hashes = manifest.hashes_of("projects")
    transcript = f"{session.base}.jsonl"
    start = f"{session.base}/"
    inner = {n.removeprefix(start): h for n, h in hashes.items() if n.startswith(start)}
    folder = _Part(projects / session.base, archived / session.base, inner)
    # The transcript goes last: while it is there, the session is too.
    whole = {"": hashes[transcript]}
    parts = [_Part(projects / transcript, archived / transcript, whole)]
    if inner or os.path.lexists(folder.source) or os.path.lexists(folder.target):
        parts.insert(0, folder)
    return parts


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


def _copy_exists(manifest: Manifest, session: Copied) -> bool:
    """Whether the work account still has every file. They may have grown."""
    projects = manifest.work / "projects"
    names = manifest.hashes_of("projects")
    own = (f"{session.base}.jsonl", f"{session.base}/")
    return all(
        os.path.lexists(projects / name) for name in names if name.startswith(own)
    )


def _remove_source(part: _Part) -> None:
    """Delete an original whose checked copy is in the archive.

    One file at a time, each compared once more, so nothing else can go.
    """
    tree = scan_all(part.source)
    ordered = sorted(tree, key=lambda name: Path(name).parts, reverse=True)
    for name in ordered:
        path = inside(part.source, name)
        entry = tree[name]
        if entry.kind is Kind.FOLDER:
            if not os.listdir(path):
                os.rmdir(path)
        elif name in part.hashes and fingerprint(path, entry) == part.hashes[name]:
            os.unlink(path)
    sync_folder(part.source.parent)


def _move_across(part: _Part) -> None:
    """Copy to the archive's file system and check that. The source stays."""
    partial = part.target.with_name(f"{part.target.name}.cerberus-part")
    if partial.is_file():
        os.unlink(partial)
    discard(partial)
    copy_tree(part.source, partial, scan_all(part.source))
    if differences(partial, part.hashes):
        raise MigrationError(f"the copy of {part.source} is not like the original")
    move(partial, part.target)


def _move(part: _Part) -> None:
    if not os.path.lexists(part.target):
        make_folder(part.target.parent)
        try:
            move(part.source, part.target)
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            _move_across(part)
    if os.path.lexists(part.source):
        _remove_source(part)


def _usable(state_dir: Path) -> Manifest:
    manifest = load(state_dir)
    if manifest is None or manifest.state == "staged" or manifest.undo:
        raise MigrationError(
            "there is no finished separation, so there is nothing to archive"
        )
    return manifest


def waiting(state_dir: Path) -> tuple[Copied, ...]:
    """Copied sessions with an original that is not archived yet."""
    manifest = _usable(state_dir)
    return tuple(
        session
        for session in manifest.copied
        if any(
            os.path.lexists(part.source)
            for part in _parts(manifest, session, state_dir)
        )
    )


def archive(state_dir: Path, chosen: Sequence[str], tick: Tick = no_tick) -> list[str]:
    """Move the originals of these sessions. Gives the IDs it left alone.

    One is left alone unless the original is as it was copied, the work account
    still has its copy, and nothing else has its place in the archive.
    """
    manifest = _usable(state_dir)
    unknown = set(chosen) - set(manifest.sessions)
    if unknown:
        raise MigrationError(f"not copied, so not archived: {', '.join(unknown)}")
    refuse_while_claude_runs(*account_homes(manifest))
    ready, skipped = [], []
    for session in manifest.copied:
        if session.id not in chosen:
            continue
        tick("Checking")
        parts = _parts(manifest, session, state_dir)
        if _copy_exists(manifest, session) and all(map(_can_move, parts)):
            ready.append(parts)
        else:
            skipped.append(session.id)
    if ready and manifest.state != "archived":
        # First, since undo must not run once a single original is moved.
        save(replace(manifest, state="archived"), state_dir)
    for parts in ready:
        tick("Moving")
        for part in parts:
            _move(part)
    return list(dict.fromkeys(skipped))
