"""Every entry of Claude's projects folder, so that none is left out unseen."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from cerberus.migrate_files import Entry, Kind, look, scan

_TRANSCRIPT = ".jsonl"
MEMORY = "memory"


@dataclass
class Walk:
    """What is there. Folders that go with a transcript are not looked into."""

    seen: dict[Path, Entry] = field(default_factory=dict)
    transcripts: list[Path] = field(default_factory=list)
    parts: dict[Path, list[Path]] = field(default_factory=dict)  # by transcript
    memories: list[Path] = field(default_factory=list)
    loose: list[Path] = field(default_factory=list)  # transcripts elsewhere
    orphans: list[Path] = field(default_factory=list)  # folders without one
    broken: list[Path] = field(default_factory=list)  # links to nothing
    others: list[Path] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def _is_broken(path: Path, entry: Entry) -> bool:
    return entry.kind is Kind.LINK and not path.exists()


def _search(folder: Path, found: Walk) -> None:
    """Look for transcripts in a folder where none should be."""
    tree, problems = scan(folder)
    found.problems += problems
    for name, entry in tree.items():
        if not name:
            continue
        path = folder / name
        found.seen[path] = entry
        if _is_broken(path, entry):
            found.broken.append(path)
        elif name.endswith(_TRANSCRIPT) and entry.kind is not Kind.FOLDER:
            found.loose.append(path)


def _unrecognised(path: Path, entry: Entry, found: Walk) -> None:
    if _is_broken(path, entry):
        found.broken.append(path)
    elif entry.kind is Kind.FOLDER:
        found.orphans.append(path)
        _search(path, found)
    elif path.name.endswith(_TRANSCRIPT):
        found.loose.append(path)
    else:
        found.others.append(path)


def _matches_id(name: str, session_id: str) -> bool:
    return name == session_id or name.startswith(
        (f"{session_id}.", f"{session_id}-", f"{session_id}_")
    )


def _add_other(
    path: Path, entry: Entry, transcripts: dict[str, Path], found: Walk
) -> None:
    """Something in a project folder that is not a transcript."""
    if path.name == MEMORY:
        found.memories.append(path)
        if entry.kind is Kind.FOLDER:
            _search(path, found)
        return
    # The longest, as one session's ID can start like another's.
    owners = [found_id for found_id in transcripts if _matches_id(path.name, found_id)]
    owner = max(owners, key=len, default="")
    if owner and not _is_broken(path, entry):
        found.parts[transcripts[owner]].append(path)
    else:
        _unrecognised(path, entry, found)


def _walk_project(project: Path, found: Walk) -> None:
    others, transcripts = [], {}
    for name in sorted(os.listdir(project)):
        path = project / name
        entry = found.seen[path] = look(path)
        is_transcript = entry.kind in (Kind.FILE, Kind.LINK) and not _is_broken(
            path, entry
        )
        if name.endswith(_TRANSCRIPT) and is_transcript:
            transcripts[path.stem] = path
            found.transcripts.append(path)
            found.parts[path] = [path]
        else:
            others.append((path, entry))
    for path, entry in others:
        _add_other(path, entry, transcripts, found)


def walk(projects: Path) -> Walk:
    """Raises OSError if the folder or a project in it cannot be listed."""
    found = Walk()
    for name in sorted(os.listdir(projects)):
        path = projects / name
        entry = found.seen[path] = look(path)
        if path.is_dir():  # through a link too, as Claude does
            _walk_project(path, found)
        else:
            _unrecognised(path, entry, found)
    return found
