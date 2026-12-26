"""An invented home whose two Claude accounts share history and plugins."""

import hashlib
import json
import os
from pathlib import Path

import pytest
from fakes import write_records

from cerberus import migrate_checks
from cerberus.migrate import apply, make_plan
from cerberus.migrate_registry import REGISTRIES
from cerberus.models import Account, Label, Tool
from cerberus.sessions import SessionIndex
from cerberus.store import Store

OLD = 1_700_000_000
PROJECT = "-repo"


def sign_in(folder: Path, identity: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    place = folder.parent if folder.name == ".claude" else folder
    state = {"oauthAccount": {"accountUuid": identity}}
    (place / ".claude.json").write_text(json.dumps(state))


def contents(root: Path) -> set[bytes]:
    """The content of every file below root."""
    return {
        (Path(folder) / name).read_bytes()
        for folder, _, names in os.walk(root)
        for name in names
        if not (Path(folder) / name).is_symlink()
    }


def _was_generated(path: Path) -> bool:
    """A list Cerberus wrote, with the original beside it as a backup."""
    name = path.name.removesuffix(".cerberus-new")
    if name not in REGISTRIES or not list(path.parent.glob(f"{name}.cerberus-backup*")):
        return False
    try:
        json.loads(path.read_bytes())
    except ValueError:
        return False  # cut off, so it is not what Cerberus would write
    return True


def everything(world) -> set[str]:
    """Hashes of all that no command may make disappear from the home.

    Only Cerberus's own state files are left out, and lists that it generated.
    The backups of those are not left out.
    """
    found = set()
    own_state = (world.state, world.manifest.parent)
    for folder, folders, names in os.walk(world.home):
        for path in (Path(folder) / name for name in (*folders, *names)):
            if path.is_symlink():
                if ".cerberus-staging" not in str(path):  # it may be retargeted there
                    found.add(f"link:{os.readlink(path)}")
            elif not path.is_file() or path.parent in own_state:
                continue
            elif not _was_generated(path):
                found.add(hashlib.sha256(path.read_bytes()).hexdigest())
    return found


def key(name: str, project: str = PROJECT) -> str:
    """How a copied session is named in the manifest and by the archive."""
    return f"{project}/{name}"


def yes(review) -> bool:
    return True


def tree_hash(*roots: Path) -> str:
    """Of names, contents, link targets, modes and times."""
    digest = hashlib.sha256()
    for root in roots:
        for path in sorted([root, *root.rglob("*")]):
            info = path.lstat()
            digest.update(f"{path}|{info.st_mode}|{info.st_mtime_ns}|".encode())
            if path.is_symlink():
                digest.update(os.readlink(path).encode())
            elif path.is_file():
                digest.update(path.read_bytes())
    return digest.hexdigest()


class World:
    def __init__(self, home: Path):
        self.home = home
        self.store = Store(home)
        self.personal = Account(
            "claude-home", Tool.CLAUDE, Label.PERSONAL, home / ".claude", identity="p"
        )
        self.work = Account(
            "claude-work", Tool.CLAUDE, Label.WORK, home / ".claude-work", identity="w"
        )
        for account in (self.personal, self.work):
            sign_in(account.home, account.identity)
            self.store.save_account(account)
            self.store.set_identity_label(Tool.CLAUDE, account.identity, account.label)
        self.projects = self.personal.home / "projects"
        self.plugins = self.personal.home / "plugins"
        self.work_projects = self.work.home / "projects"
        self.work_plugins = self.work.home / "plugins"
        self.state = self.store.state_folder
        self.manifest = self.state / "migrations" / "claude.json"
        self.archived = self.state / "archive" / "claude"
        self._fill()

    def _fill(self) -> None:
        self.session("w1", "w", title="Work\x1b[2J plan")
        self.session("m1", "p", title="Mixed talk")
        self.session("u1", title="Unknown talk")
        self.session("p1", "p", title="Private diary")
        self.history(self.work, "w1", "m1")
        self.history(self.personal, "m1", "p1")
        self.put(self.projects / PROJECT / "w1/subagents/a.jsonl", "agent work")
        (self.projects / PROJECT / "w1/latest").symlink_to("subagents/a.jsonl")
        self.put(self.projects / PROJECT / "memory/MEMORY.md", "remember this")
        self._fill_plugins()
        self.work_projects.symlink_to(self.projects)
        self.work_plugins.symlink_to(self.plugins)

    def _fill_plugins(self) -> None:
        self.put(self.plugins / "cache/tool/run.sh", "#!/bin/sh\n").chmod(0o755)
        self.put(self.plugins / "marketplaces/shop/list.json", "{}")
        self.put(self.plugins / "data/tool/state", "state")
        self.put(self.home / "elsewhere/skill.md", "a skill")
        links = self.plugins / "links"
        links.mkdir()
        (links / "relative").symlink_to("../cache/tool")
        (links / "inside").symlink_to(self.plugins / "cache/tool")
        (links / "outside").symlink_to(self.home / "elsewhere")
        installed = {
            "version": 2,
            "plugins": {
                "z@shop": [{"installPath": self.path(self.personal), "é": 1}],
                "a@shop": [{"installPath": self.path(self.work), "scope": "user"}],
                "gone@shop": [{"installPath": self.path(self.work, "cache/gone")}],
            },
        }
        known = {"shop": {"installLocation": self.path(self.personal, "marketplaces")}}
        self.put_json(self.plugins / "installed_plugins.json", installed).chmod(0o600)
        self.put_json(self.plugins / "known_marketplaces.json", known)

    @staticmethod
    def path(account: Account, inside: str = "cache/tool") -> str:
        return str(account.home / "plugins" / inside)

    @staticmethod
    def put(path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        os.utime(path, (OLD, OLD))
        return path

    def put_json(self, path: Path, data: dict) -> Path:
        return self.put(path, json.dumps(data, indent=2, ensure_ascii=False))

    def session(
        self, name, *owners, title="Hi", project=PROJECT, account=None, parents=()
    ):
        folder = (account or self.personal).home / "projects" / project
        path = write_records(
            folder / f"{name}.jsonl",
            {"type": "user", "cwd": "/repo", "message": {"content": title}},
            *({"type": "session-owner", "accountUuid": owner} for owner in owners),
            *({"type": "derived-from", "sessions": [{"id": p}]} for p in parents),
        )
        path.chmod(0o600)
        os.utime(path, (OLD, OLD))
        return path

    @staticmethod
    def history(account, *ids) -> None:
        write_records(account.home / "history.jsonl", *({"sessionId": i} for i in ids))

    def link(self, item: str) -> Path:
        """Keep a personal folder elsewhere, behind a link."""
        real = self.home / "dotfiles" / item
        real.parent.mkdir(exist_ok=True)
        (self.personal.home / item).rename(real)
        (self.personal.home / item).symlink_to(real)
        return real

    def share_again(self, items, how: str) -> None:
        """What a person can do by hand: the copy away, and a link in its place."""
        for item in items:
            folder = self.work.home / item
            folder.rename(self.home / f"moved-{item}")
            if how == "put back":
                (self.work.home / f"{item}.cerberus-link").rename(folder)
            else:
                target = self.personal.home / item
                folder.symlink_to(os.path.relpath(target, self.work.home))

    def new_work(self) -> set[bytes]:
        """What Claude would write on the work account, whatever is there now."""
        self.put(self.work_projects / "-new/n1.jsonl", "new work")
        self.put(self.work_plugins / "cache/new", "new plugin")
        return {b"new work", b"new plugin"}

    def original(self, name: str) -> Path:
        return self.projects / PROJECT / f"{name}.jsonl"

    def copy(self, name: str) -> Path:
        return self.work_projects / PROJECT / f"{name}.jsonl"

    def plan(self):
        return make_plan(SessionIndex(self.store), self.personal, self.work)

    def apply(self, *names, memory=False, plan=None, **options):
        plan = plan or self.plan()
        chosen = [
            s for s in (*plan.ask, *plan.from_work, *plan.unknown) if s.id in names
        ]
        memories = plan.memory if memory else ()
        return apply(
            plan, chosen, memories, self.personal, self.work, self.state, **options
        )

    def saved(self) -> dict:
        return json.loads(self.manifest.read_text())

    def registry(self, account, name="installed_plugins.json") -> dict:
        return json.loads((account.home / "plugins" / name).read_text())


@pytest.fixture
def no_claude(tmp_path_factory, monkeypatch):
    """A process list of our own, so that a real Claude is never seen."""
    folder = tmp_path_factory.mktemp("proc")
    monkeypatch.setattr(migrate_checks, "_PROC", folder)
    monkeypatch.setattr(migrate_checks.sys, "platform", "linux")
    return folder


@pytest.fixture
def world(home, no_claude):
    return World(home)
