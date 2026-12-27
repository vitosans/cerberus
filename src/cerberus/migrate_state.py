"""The manifest: what the migration did, and all that undoing it needs."""

import fcntl
import json
import math
import os
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Literal

from cerberus.migrate_files import MigrationError, is_hash, make_folder, sync_folder
from cerberus.models import Account, Label, Tool
from cerberus.store import StoreError, write_private

_VERSION = 1
_STATES = ("staged", "done", "archived")
_LISTS = ("no", "pending", "done")
_UNDO_NAME = re.compile(r"\d{8}-\d{6}(-\d+)?")
_NAMED = 10  # files that a message lists
ITEMS = ("projects", "plugins")  # in the order they are put in place


@dataclass(frozen=True)
class Copied:
    """A session that was copied. asked means it was not plainly work."""

    id: str
    project: str
    asked: bool
    content: str  # its label
    title: str
    updated: float
    names: tuple[str, ...]  # in the project folder, the transcript first
    from_work: bool = False  # only the sessions it was started from say work

    @property
    def key(self) -> str:
        """An ID alone can be in two projects."""
        return f"{self.project}/{self.id}"


@dataclass(frozen=True)
class Registry:
    """A change to one of the personal account's plugin lists."""

    path: str
    original: str  # hashes
    changed: str
    backup: str
    entries: tuple[tuple[str, str], ...]  # each path before and after


@dataclass(frozen=True)
class Manifest:
    state: Literal["staged", "done", "archived"]
    hashes: dict[str, str]  # by path in the work folder
    copied: tuple[Copied, ...]
    personal: Path
    work: Path
    links: dict[str, str]  # where each replaced symlink points
    done: tuple[str, ...] = ()  # items that are separate
    pending: tuple[str, ...] = ()  # items being put in place
    lists: Literal["no", "pending", "done"] = "no"  # the personal plugin lists
    registries: tuple[Registry, ...] = ()
    archiving: tuple[str, ...] = ()  # sessions whose originals were to be moved
    # Keys of the sessions copied on a yes that the store does not know of yet.
    to_log: tuple[str, ...] = ()
    to_consent: tuple[str, ...] = ()
    undo: str | None = None  # the name an undo that has begun gives the copies

    @property
    def sessions(self) -> tuple[str, ...]:
        """The key of each copied session: PROJECT/ID."""
        return tuple(session.key for session in self.copied)

    @property
    def archive_begun(self) -> bool:
        return bool(self.archiving)

    @property
    def items(self) -> tuple[str, ...]:
        return tuple(i for i in ITEMS if i in self.done or i in self.pending)

    def hashes_of(self, item: str) -> dict[str, str]:
        """Those in projects or plugins, by path in there."""
        start = f"{item}/"
        return {
            name.removeprefix(start): value
            for name, value in self.hashes.items()
            if name.startswith(start)
        }


def settled(manifest: Manifest) -> Manifest | None:
    """The manifest without what is pending. None if nothing is left."""
    if not manifest.done:
        return None
    pending_lists = manifest.lists == "pending"
    history = "projects" in manifest.done
    names = tuple(f"{item}/" for item in manifest.done)
    return replace(
        manifest,
        state="archived" if manifest.archive_begun else "done",
        hashes={n: h for n, h in manifest.hashes.items() if n.startswith(names)},
        copied=manifest.copied if history else (),
        links={item: manifest.links[item] for item in manifest.done},
        pending=(),
        lists="no" if pending_lists else manifest.lists,
        registries=() if pending_lists else manifest.registries,
        to_log=manifest.to_log if history else (),
        to_consent=manifest.to_consent if history else (),
    )


def undo_items(manifest: Manifest) -> tuple[str, ...]:
    """What an undo shares again. Without the archived originals, the shared
    history would miss sessions, so from then on it stays separate."""
    if manifest.archive_begun:
        return tuple(item for item in manifest.items if item != "projects")
    return manifest.items


def after_undo(manifest: Manifest) -> Manifest | None:
    """What is left separate after an undo, if anything."""
    left = tuple(i for i in manifest.done if i not in undo_items(manifest))
    if not left:
        return None
    kept = replace(manifest, done=left, lists="no", registries=(), undo=None)
    return settled(kept)


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("it holds an invalid value")


def _is_plain(name: object) -> bool:
    """Whether it is one file name, which cannot lead elsewhere."""
    return isinstance(name, str) and name not in ("", ".", "..") and "/" not in name


def _check_hashes(hashes: dict[str, str], items: Sequence[str]) -> None:
    _require(isinstance(hashes, dict))
    for name, value in hashes.items():
        parts = name.split("/")
        _require(len(parts) > 1 and parts[0] in items and all(map(_is_plain, parts)))
        _require(is_hash(value))


def _copied(raw: dict, hashes: dict[str, str]) -> Copied:
    session = Copied(**{**raw, "names": tuple(raw["names"])})
    _require(_is_plain(session.id) and _is_plain(session.project))
    _require(isinstance(session.asked, bool) and isinstance(session.title, str))
    _require(isinstance(session.from_work, bool))
    _require(
        not isinstance(session.updated, bool)
        and isinstance(session.updated, int | float)
        and math.isfinite(session.updated)
    )
    _require(session.content in [label.value for label in Label])
    _require(all(map(_is_plain, session.names)))
    _require(session.names[:1] == (f"{session.id}.jsonl",))
    _require(f"projects/{session.key}.jsonl" in hashes)
    return session


def _registry(raw: dict, plugins: Path) -> Registry:
    entries = tuple((old, new) for old, new in raw["entries"])
    registry = Registry(**{**raw, "entries": entries})
    _require(all(isinstance(path, str) for pair in entries for path in pair))
    _require(is_hash(registry.original) and is_hash(registry.changed))
    for path in (Path(registry.path), Path(registry.backup)):
        _require(path.parent == plugins and _is_plain(path.name))
    return registry


def _folder(raw: object) -> Path:
    _require(isinstance(raw, str) and Path(raw).is_absolute())
    return Path(raw)


def _check_progress(data: dict) -> None:
    """Whether what is done and what is pending can go together."""
    done, pending, lists = data["done"], data["pending"], data["lists"]
    _require(isinstance(done, list) and isinstance(pending, list))
    items = [*done, *pending]
    _require(bool(items))
    _require(all(item in ITEMS for item in items) and len(set(items)) == len(items))
    _require(data["state"] in _STATES and lists in _LISTS)
    _require((data["state"] == "staged") == bool(pending or lists == "pending"))
    _require(lists == "no" or "plugins" in items)
    _require(
        isinstance(data["to_log"], list)
        and isinstance(data["to_consent"], list)
        and isinstance(data["archiving"], list)
    )
    begun = bool(data["archiving"])
    _require(begun or data["state"] != "archived")
    _require(not begun or ("projects" in done and data["state"] != "done"))
    links = data["links"]
    _require(isinstance(links, dict) and set(links) == set(items))
    _require(all(isinstance(target, str) for target in links.values()))
    undo = data["undo"]
    _require(undo is None or _UNDO_NAME.fullmatch(undo) is not None)


def _from_json(data: dict) -> Manifest:
    """Raises KeyError, TypeError or ValueError for anything unexpected."""
    _require(
        isinstance(data, dict)
        and type(data.get("version")) is int
        and data["version"] == _VERSION
    )
    _check_progress(data)
    items = (*data["done"], *data["pending"])
    hashes, personal = data["hashes"], _folder(data["personal"])
    _check_hashes(hashes, items)
    copied = tuple(_copied(raw, hashes) for raw in data["sessions"])
    keys = {session.key for session in copied}
    _require({*data["to_log"], *data["to_consent"], *data["archiving"]} <= keys)
    return Manifest(
        state=data["state"],
        hashes=hashes,
        copied=copied,
        personal=personal,
        work=_folder(data["work"]),
        links=data["links"],
        done=tuple(data["done"]),
        pending=tuple(data["pending"]),
        lists=data["lists"],
        registries=tuple(
            _registry(raw, personal / "plugins") for raw in data["registries"]
        ),
        archiving=tuple(data["archiving"]),
        to_log=tuple(data["to_log"]),
        to_consent=tuple(data["to_consent"]),
        undo=data["undo"],
    )


def _to_json(manifest: Manifest) -> dict:
    data = {name: getattr(manifest, name) for name in manifest.__dataclass_fields__}
    del data["copied"]
    return {
        "version": _VERSION,
        **data,
        "sessions": [asdict(session) for session in manifest.copied],
        "registries": [asdict(registry) for registry in manifest.registries],
        "personal": str(manifest.personal),
        "work": str(manifest.work),
    }


def manifest_path(state_dir: Path) -> Path:
    return state_dir / "migrations" / "claude.json"


def undone_path(state_dir: Path, name: str) -> Path:
    """Where the manifest is kept once its migration is undone."""
    return manifest_path(state_dir).with_name(f"claude-undone-{name}.json")


def archive_folder(state_dir: Path) -> Path:
    return state_dir / "archive" / "claude"


def partial_path(target: Path) -> Path:
    """Where a copy for the archive is made, on another file system."""
    return target.with_name(f"{target.name}.cerberus-part")


def _moved_nothing(manifest: Manifest, state_dir: Path) -> bool:
    """Whether an archive that was about to move originals stopped before it did.

    Any sign to the contrary counts: the shared history could miss a session.
    """
    for session in manifest.copied:
        archived = archive_folder(state_dir) / session.project
        for name in {*session.names, session.id}:
            target = archived / name
            if os.path.lexists(target) or os.path.lexists(partial_path(target)):
                return False
        original = manifest.personal / "projects" / session.project
        if session.key in manifest.archiving and not all(
            os.path.lexists(original / name) for name in session.names
        ):
            return False
    return True


def _as_archived(manifest: Manifest, state_dir: Path) -> Manifest:
    """The manifest as if an archive that moved nothing was never begun."""
    if not manifest.archiving or not _moved_nothing(manifest, state_dir):
        return manifest
    state = "done" if manifest.state == "archived" else manifest.state
    return replace(manifest, state=state, archiving=())


def load(state_dir: Path) -> Manifest | None:
    """None if there is none. One that cannot be understood is an error.

    Whether originals were archived goes by what was really moved.
    """
    path = manifest_path(state_dir)
    try:
        manifest = _from_json(json.loads(path.read_bytes()))
        return _as_archived(manifest, state_dir)
    except FileNotFoundError:
        return None
    except (OSError, KeyError, TypeError, ValueError, RecursionError) as error:
        raise MigrationError(
            f"cannot use {path}, so nothing was done: {error}. It is needed to go "
            "on or back. Do not delete it"
        ) from error


def save(manifest: Manifest, state_dir: Path) -> None:
    """Raises MigrationError, writing nothing, if load would refuse it."""
    path = manifest_path(state_dir)
    try:
        data = json.loads(json.dumps(_to_json(manifest)))
        _from_json(data)
        make_folder(path.parent)
        write_private(path, data)
        sync_folder(path.parent)
    except (StoreError, KeyError, TypeError, ValueError) as error:
        raise MigrationError(f"cannot save {path}: {error}") from error


@contextmanager
def exclusive(state_dir: Path) -> Iterator[None]:
    """Keep a second migration from running at the same time."""
    make_folder(state_dir / "migrations")
    lock = state_dir / "migrations" / "claude.lock"
    handle = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        raise MigrationError("another cerberus migrate is running") from error
    else:
        yield
    finally:
        os.close(handle)


def account_homes(manifest: Manifest) -> tuple[Account, Account]:
    """Stand-ins for the two accounts, by the homes that were separated."""
    return (
        Account("personal", Tool.CLAUDE, Label.PERSONAL, manifest.personal),
        Account("work", Tool.CLAUDE, Label.WORK, manifest.work),
    )


def some(names: Sequence[str]) -> str:
    """The first few, and how many more there are."""
    listed = ", ".join(names[:_NAMED])
    more = len(names) - _NAMED
    return f"{listed} and {more} more" if more > 0 else listed
