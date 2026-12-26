"""The manifest: what the migration did, and all that undoing it needs."""

import fcntl
import json
import os
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from cerberus.migrate_files import MigrationError, is_hash, make_folder, sync_folder
from cerberus.models import Account, Label, Tool
from cerberus.store import StoreError, write_private

_VERSION = 1
_STATES = ("staged", "done", "archived")
_UNDO_NAME = re.compile(r"\d{8}-\d{6}(-\d+)?")
_NAMED = 10  # changed files that a refusal lists
ITEMS = ("projects", "plugins")  # in the order they are put in place


@dataclass(frozen=True)
class Copied:
    """A session that was copied. asked means it was not plainly work."""

    id: str
    project: str
    asked: bool
    title: str
    updated: float

    @property
    def base(self) -> str:
        """Its companion folder. Its transcript has .jsonl after this."""
        return f"{self.project}/{self.id}"


@dataclass(frozen=True)
class Registry:
    """A change to one of the personal account's plugin registries."""

    path: str
    original: str  # hashes
    changed: str
    backup: str


@dataclass(frozen=True)
class Manifest:
    state: Literal["staged", "done", "archived"]
    hashes: dict[str, str]  # by path in the work folder
    copied: tuple[Copied, ...]
    personal: Path
    work: Path
    links: dict[str, str]  # where each replaced symlink points
    registries: tuple[Registry, ...] = ()
    undo: str | None = None  # the name an undo that has begun gives the copies

    @property
    def sessions(self) -> tuple[str, ...]:
        return tuple(session.id for session in self.copied)

    def hashes_of(self, item: str) -> dict[str, str]:
        """Those in projects or plugins, by path in there."""
        start = f"{item}/"
        return {
            name.removeprefix(start): value
            for name, value in self.hashes.items()
            if name.startswith(start)
        }


def manifest_path(state_dir: Path) -> Path:
    return state_dir / "migrations" / "claude.json"


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("it holds an invalid value")


def _is_plain(name: object) -> bool:
    """Whether it is one file name, which cannot lead elsewhere."""
    return isinstance(name, str) and name not in ("", ".", "..") and "/" not in name


def _check_hashes(hashes: dict[str, str]) -> None:
    _require(isinstance(hashes, dict))
    for name, value in hashes.items():
        parts = name.split("/")
        _require(len(parts) > 1 and parts[0] in ITEMS and all(map(_is_plain, parts)))
        _require(is_hash(value))


def _copied(raw: dict) -> Copied:
    session = Copied(**raw)
    _require(_is_plain(session.id) and _is_plain(session.project))
    _require(isinstance(session.asked, bool) and isinstance(session.title, str))
    _require(isinstance(session.updated, int | float))
    return session


def _registry(raw: dict, plugins: Path) -> Registry:
    registry = Registry(**raw)
    _require(is_hash(registry.original) and is_hash(registry.changed))
    for path in (Path(registry.path), Path(registry.backup)):
        _require(path.parent == plugins and _is_plain(path.name))
    return registry


def _folder(raw: object) -> Path:
    _require(isinstance(raw, str) and Path(raw).is_absolute())
    return Path(raw)


def _from_json(data: dict) -> Manifest:
    """Raises KeyError, TypeError or ValueError for anything unexpected."""
    _require(isinstance(data, dict) and data["version"] == _VERSION)
    _require(data["state"] in _STATES)
    _check_hashes(data["hashes"])
    links, undo = data["links"], data["undo"]
    _require(set(links) == set(ITEMS))
    _require(all(isinstance(target, str) for target in links.values()))
    _require(undo is None or _UNDO_NAME.fullmatch(undo) is not None)
    personal = _folder(data["personal"])
    copied = tuple(_copied(raw) for raw in data["sessions"])
    _require(all(f"projects/{s.base}.jsonl" in data["hashes"] for s in copied))
    return Manifest(
        state=data["state"],
        hashes=data["hashes"],
        copied=copied,
        personal=personal,
        work=_folder(data["work"]),
        links=links,
        registries=tuple(
            _registry(raw, personal / "plugins") for raw in data["registries"]
        ),
        undo=undo,
    )


def load(state_dir: Path) -> Manifest | None:
    """None if there is none. One that cannot be understood is an error."""
    path = manifest_path(state_dir)
    try:
        return _from_json(json.loads(path.read_bytes()))
    except FileNotFoundError:
        return None
    except (OSError, KeyError, TypeError, ValueError, RecursionError) as error:
        raise MigrationError(
            f"cannot use {path}, so nothing was done: {error}. It is needed to go "
            "on or back. Do not delete it."
        ) from error


def save(manifest: Manifest, state_dir: Path) -> None:
    path = manifest_path(state_dir)
    data = {
        "version": _VERSION,
        "state": manifest.state,
        "hashes": manifest.hashes,
        "sessions": [asdict(session) for session in manifest.copied],
        "personal": str(manifest.personal),
        "work": str(manifest.work),
        "links": manifest.links,
        "registries": [asdict(registry) for registry in manifest.registries],
        "undo": manifest.undo,
    }
    try:
        make_folder(path.parent)
        write_private(path, data)
        sync_folder(path.parent)
    except StoreError as error:
        raise MigrationError(str(error)) from error


def undone_path(state_dir: Path, name: str) -> Path:
    """Where the manifest is kept once its migration is undone."""
    return manifest_path(state_dir).with_name(f"claude-undone-{name}.json")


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


def staging_path(work: Path, item: str) -> Path:
    return work / f"{item}.cerberus-staging"


def link_path(work: Path, item: str) -> Path:
    return work / f"{item}.cerberus-link"


def account_homes(manifest: Manifest) -> tuple[Account, Account]:
    """Stand-ins for the two accounts, by the homes that were separated."""
    return (
        Account("personal", Tool.CLAUDE, Label.PERSONAL, manifest.personal),
        Account("work", Tool.CLAUDE, Label.WORK, manifest.work),
    )


def some(names: Sequence[str]) -> str:
    listed = ", ".join(names[:_NAMED])
    more = len(names) - _NAMED
    return f"{listed} and {more} more" if more > 0 else listed


def is_folder(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def is_link(path: Path, target: str) -> bool:
    return path.is_symlink() and os.readlink(path) == target


def unexpected(folder: Path) -> MigrationError:
    return MigrationError(
        f"{folder}, or what Cerberus keeps beside it, is not as it was left. If "
        f"something made a new {folder.name} folder meanwhile, move it away and "
        "try again"
    )
