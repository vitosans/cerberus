"""What separating the two Claude accounts would copy. Nothing is changed here."""

import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from cerberus.adapters import adapter_for
from cerberus.adapters.base import folder_entries
from cerberus.adapters.claude import prompt_history_ids, untyped_session
from cerberus.migrate_files import Entry, Kind, MigrationError, Tree, look, scan
from cerberus.migrate_registry import REGISTRIES, rewritten
from cerberus.migrate_state import ITEMS
from cerberus.models import Account, Label, Session, Tool
from cerberus.sessions import SessionIndex
from cerberus.store import Store

_NAMED = 3  # files named when many changed


@dataclass(frozen=True)
class Plan:
    copy: tuple[Session, ...]  # all evidence says work
    ask: tuple[Session, ...]  # work, but not only
    memory: tuple[Path, ...]  # of the projects these sessions are in
    bytes_needed: int  # for what is copied whatever is answered
    unknown: tuple[Session, ...] = ()  # nothing says work, but it could be
    problems: tuple[str, ...] = ()  # each stops the apply
    notes: tuple[str, ...] = ()  # what is left out
    # What was there, so that a later change is noticed.
    transcripts: dict[Path, Entry] = field(default_factory=dict)
    trees: dict[Path, Tree] = field(default_factory=dict)


def companion(session: Session) -> Path:
    """The folder beside the transcript, which need not exist."""
    return session.path.with_suffix("")


def tree_size(tree: Tree) -> int:
    return sum(entry.size for entry in tree.values())


def file_count(tree: Tree) -> int:
    return sum(entry.kind is Kind.FILE for entry in tree.values())


def shares(account: Account, item: str, personal: Account) -> bool:
    """Whether the account's folder is a link to the personal one."""
    folder = account.home / item
    return folder.is_symlink() and os.path.realpath(folder) == os.path.realpath(
        personal.home / item
    )


def _check_account(account: Account, label: Label) -> None:
    if account.label is not label:
        raise MigrationError(
            f"account {account.name} should be labelled {label}, not "
            f"{account.label}. Use: cerberus account label {account.name} {label}"
        )
    identity = adapter_for(Tool.CLAUDE).identity(account)
    if not identity or identity != account.identity:
        raise MigrationError(
            f"the login of {account.name} is not readable or not the recorded "
            "one. Sign in with claude there, then use: "
            f"cerberus account label {account.name} {label}"
        )


def find_accounts(store: Store) -> tuple[Account, Account]:
    """The personal Claude account and the work one that shares its history."""
    claude = [a for a in store.accounts().values() if a.tool is Tool.CLAUDE]
    default = Path.home() / ".claude"
    personal = next((a for a in claude if a.home == default), None)
    if personal is None:
        raise MigrationError(
            f"no Claude account uses {default}. Add it: cerberus account add "
            "NAME --tool claude --label personal"
        )
    sharing = [a for a in claude if a != personal and shares(a, "projects", personal)]
    if len(sharing) != 1:
        names = ", ".join(a.name for a in sharing) or "none"
        raise MigrationError(
            "exactly one other Claude account must share the history of "
            f"{personal.name} through a projects link. Found: {names}. "
            "Add or remove accounts with: cerberus account"
        )
    _check_account(personal, Label.PERSONAL)
    _check_account(sharing[0], Label.WORK)
    return personal, sharing[0]


@dataclass
class _Found:
    """What planning gathers on the way."""

    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    trees: dict[Path, Tree] = field(default_factory=dict)

    def add_tree(self, root: Path) -> None:
        if root in self.trees:
            return
        self.trees[root], problems = scan(root)
        self.problems += problems
        self.notes += [
            f"{root / name} is not a regular file and is not copied"
            for name, entry in self.trees[root].items()
            if entry.kind is Kind.SPECIAL
        ]


def _transcripts(personal: Account, found: _Found) -> dict[Path, Entry]:
    """Every session file as it is before any is read."""
    entries = {}
    for path in adapter_for(Tool.CLAUDE).sessions(personal, None):
        try:
            entries[path] = look(path)
        except OSError as error:
            found.problems.append(f"cannot read {path}: {error.strerror}")
    return entries


def _all_sessions(
    index: SessionIndex, personal: Account, paths: Iterable[Path], found: _Found
) -> tuple[list[Session], list[Session]]:
    """Every session, and those nobody typed in, which the index leaves out."""
    listed = index.list(personal)
    known = {session.path for session in listed}
    untyped = []
    for path in paths:
        if path in known:
            continue
        try:
            untyped.append(untyped_session(path))
        except OSError as error:
            found.problems.append(f"cannot read {path}: {error.strerror}")
    return listed, untyped


def _check_histories(accounts: Iterable[Account], found: _Found) -> None:
    for account in accounts:
        try:
            prompt_history_ids(account)
        except OSError as error:
            history = account.home / "history.jsonl"
            found.problems.append(f"cannot read {history}: {error.strerror}")


def _sort(
    index: SessionIndex, personal: Account, listed: list[Session], untyped: list
) -> tuple[list[Session], list[Session], list[Session], int]:
    """Work, mixed and unknown sessions, and how many were left out as empty."""
    copy, ask, unknown, empty = [], [], [], 0
    for session in listed:
        evidence = set(index.evidence(session, personal))
        if evidence == {Label.WORK}:
            copy.append(session)
        elif Label.WORK in evidence:
            ask.append(session)
        elif evidence != {Label.PERSONAL}:
            unknown.append(session)
    for session in untyped:
        evidence = set(index.evidence(session, personal))
        if Label.WORK not in evidence:
            empty += 1
        elif evidence == {Label.WORK}:
            copy.append(session)
        else:
            ask.append(session)
    return copy, ask, unknown, empty


def _add_session(session: Session, found: _Found) -> None:
    path = session.path
    if path.is_symlink() or path.parent.is_symlink():
        found.problems.append(
            f"{path} is reached through a link, so a copy could not be separate"
        )
    found.add_tree(path)
    found.add_tree(companion(session))


def _memories(sessions: Iterable[Session], found: _Found) -> tuple[Path, ...]:
    memories = []
    for project in sorted({session.path.parent for session in sessions}):
        memory = project / "memory"
        if memory.is_symlink():
            found.notes.append(f"{memory} is a link and is not copied")
        elif memory.is_dir():
            found.add_tree(memory)
            memories.append(memory)
    return tuple(memories)


def _lost_companions(personal: Account, work: Account, paths: set[Path]) -> list[str]:
    """Folders of work sessions whose transcript no longer exists."""
    try:
        ids = prompt_history_ids(work)
    except OSError:
        return []  # already a problem
    return [
        f"{entry.path} belongs to a work session without a transcript and stays"
        for project in folder_entries(personal.home / "projects")
        if project.is_dir()
        for entry in folder_entries(Path(project.path))
        if entry.name in ids and Path(f"{entry.path}.jsonl") not in paths
    ]


def _check_registries(personal: Account, work: Account, found: _Found) -> None:
    for name in REGISTRIES:
        try:
            rewritten(personal.home / "plugins" / name, work.home, personal.home)
        except MigrationError as error:
            found.problems.append(str(error))


def make_plan(index: SessionIndex, personal: Account, work: Account) -> Plan:
    """Raises OSError if a folder of sessions cannot be listed."""
    found = _Found()
    transcripts = _transcripts(personal, found)
    listed, untyped = _all_sessions(index, personal, transcripts, found)
    _check_histories((personal, work), found)
    copy, ask, unknown, empty = _sort(index, personal, listed, untyped)
    for session in (*copy, *ask, *unknown):
        _add_session(session, found)
    memory = _memories((*copy, *ask, *unknown), found)
    plugins = personal.home / "plugins"
    found.add_tree(plugins)
    _check_registries(personal, work, found)
    if empty:
        found.notes.append(
            f"{empty} session file{'s' if empty > 1 else ''} without a typed "
            "message or any sign of work: staying on personal"
        )
    found.notes += _lost_companions(personal, work, set(transcripts))
    certain = [path for s in copy for path in (s.path, companion(s))]
    needed = sum(tree_size(found.trees[path]) for path in (*certain, plugins))
    return Plan(
        copy=tuple(copy),
        ask=tuple(ask),
        memory=memory,
        bytes_needed=needed,
        unknown=tuple(unknown),
        problems=tuple(dict.fromkeys(found.problems)),
        notes=tuple(found.notes),
        transcripts=transcripts,
        trees=found.trees,
    )


def refuse_if_changed(plan: Plan, personal: Account, roots: Iterable[Path]) -> None:
    """Raise MigrationError unless all is as it was when it was planned."""
    now = _Found()
    transcripts = _transcripts(personal, now)
    changed = [
        str(path)
        for path in transcripts.keys() | plan.transcripts.keys()
        if transcripts.get(path) != plan.transcripts.get(path)
    ]
    for root in roots:
        tree, problems = scan(root)
        now.problems += problems
        before = plan.trees[root]
        names = tree.keys() | before.keys()
        changed += [
            str(root / name) for name in names if tree.get(name) != before.get(name)
        ]
    if now.problems:
        raise MigrationError("; ".join(now.problems))
    if changed:
        named = ", ".join(sorted(set(changed))[:_NAMED])
        raise MigrationError(
            f"{len(set(changed))} files changed since the plan was made, such as "
            f"{named}. Run it again for a new plan"
        )


def check_links(personal: Account, work: Account) -> None:
    """Raise MigrationError unless both folders are shared and nothing is moved."""
    for item in ITEMS:
        if not (personal.home / item).is_dir() or not shares(work, item, personal):
            raise MigrationError(
                f"{work.home / item} is not a link to {personal.home / item}, so "
                "this is not the shared setup that can be separated"
            )
        leftover = work.home / f"{item}.cerberus-link"
        if os.path.lexists(leftover):
            raise MigrationError(
                f"{leftover} is left from a migration that has no record any more. "
                "Look at it, and move it away if it is not needed"
            )
