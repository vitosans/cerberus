"""What separating the two Claude accounts would copy. Nothing is changed here."""

import os
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from cerberus.adapters import adapter_for
from cerberus.adapters.claude import prompt_history
from cerberus.labels import LABEL_TO_CHOOSE, sign_in_command
from cerberus.migrate_files import Entry, Kind, MigrationError, Tree, scan
from cerberus.migrate_places import link_path
from cerberus.migrate_registry import personal_changes, personal_roots, plugins_folder
from cerberus.migrate_state import ITEMS, Registry, some
from cerberus.migrate_walk import Walk, walk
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
    # The personal login ran them, but they were started from work sessions.
    from_work: tuple[Session, ...] = ()
    unknown: tuple[Session, ...] = ()  # nothing says work, but it could be
    blocked: dict[str, tuple[str, ...]] = field(default_factory=dict)  # why, by item
    notes: tuple[str, ...] = ()  # what is left out
    items: tuple[str, ...] = ()  # which folders it is about
    plugins: Path | None = None  # the personal folder itself, not a link to it
    lists: tuple[Registry, ...] = ()  # changes to the personal plugin lists
    parts: dict[Path, list[Path]] = field(default_factory=dict)  # by transcript
    # What was there, so that a later change is noticed.
    seen: dict[Path, Entry] = field(default_factory=dict)
    trees: dict[Path, Tree] = field(default_factory=dict)

    @property
    def problems(self) -> tuple[str, ...]:
        found = (text for texts in self.blocked.values() for text in texts)
        return tuple(dict.fromkeys(found))

    def sources(self, session: Session) -> list[Path]:
        """The transcript, its companion folder and all else with its ID."""
        return self.parts.get(session.path, [session.path])

    def size(self, session: Session) -> int:
        return sum(tree_size(self.trees[path]) for path in self.sources(session))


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
            f"{account.label}. If it is the right account: "
            f"cerberus account label {account.name} {LABEL_TO_CHOOSE}"
        )
    identity = adapter_for(Tool.CLAUDE).identity(account)
    if not identity or identity != account.identity:
        raise MigrationError(
            f"the login of {account.name} is not readable or not the recorded "
            f"one. Sign in: {sign_in_command(account)}. More about "
            "it: cerberus doctor"
        )


def _sharing(claude: Sequence[Account], personal: Account) -> Account:
    """The one other account whose history is the personal one."""
    sharing = [a for a in claude if a != personal and shares(a, "projects", personal)]
    if len(sharing) != 1:
        names = ", ".join(a.name for a in sharing) or "none"
        raise MigrationError(
            "exactly one other Claude account must share the history of "
            f"{personal.name} through a projects link. Found: {names}. "
            "See how to add or remove accounts: cerberus account --help"
        )
    return sharing[0]


def find_accounts(
    store: Store, separated: Path | None = None
) -> tuple[Account, Account]:
    """The personal Claude account and the work one that shares its history.

    separated is the home of the work account if some of it is separate already.
    """
    claude = [a for a in store.accounts().values() if a.tool is Tool.CLAUDE]
    default = Path.home() / ".claude"
    personal = next((a for a in claude if a.home == default), None)
    if personal is None:
        raise MigrationError(
            f"no Claude account uses {default}. Add it: cerberus account add "
            "NAME --tool claude --label personal"
        )
    if separated is None:
        work = _sharing(claude, personal)
    else:
        work = next((a for a in claude if a.home == separated), None)
    if work is None:
        raise MigrationError(f"no Claude account uses {separated} any more")
    _check_account(personal, Label.PERSONAL)
    _check_account(work, Label.WORK)
    return personal, work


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

    def note(self, paths: Sequence[Path | str], one: str, many: str) -> None:
        """Count and name what stays where it is."""
        if paths:
            what = one if len(paths) == 1 else many
            self.notes.append(f"{len(paths)} {what}: {some(list(map(str, paths)))}")


@dataclass
class _Sorted:
    copy: list[Session] = field(default_factory=list)
    ask: list[Session] = field(default_factory=list)
    from_work: list[Session] = field(default_factory=list)
    unknown: list[Session] = field(default_factory=list)

    @property
    def all(self) -> tuple[Session, ...]:
        return (*self.copy, *self.ask, *self.from_work, *self.unknown)


def _untyped(
    index: SessionIndex,
    paths: Iterable[Path],
    listed: Sequence[Session],
    found: _Found,
) -> list[Session]:
    """The sessions nobody typed in, which the index leaves out."""
    known = {session.path for session in listed}
    sessions = []
    for path in paths:
        if path in known:
            continue
        try:
            sessions.append(index.read_any(path))
        except OSError as error:
            found.problems.append(f"cannot read {path}: {error.strerror}")
    return sessions


def _check_histories(accounts: Iterable[Account], found: _Found) -> None:
    for account in accounts:
        try:
            prompt_history(account)
        except OSError as error:
            history = account.home / "history.jsonl"
            found.problems.append(f"cannot read {history}: {error.strerror}")


def _sort(
    index: SessionIndex, personal: Account, paths: Iterable[Path], found: _Found
) -> _Sorted:
    """Every session but the plainly personal ones."""
    listed = index.list(personal)
    untyped = _untyped(index, paths, listed, found)
    result, left = _Sorted(), 0
    for session in (*listed, *untyped):
        own_ev, all_ev = index.evidence_parts(session, personal)
        evidence, own = set(all_ev), set(own_ev)
        if own == evidence == {Label.WORK}:
            result.copy.append(session)
        elif Label.WORK in evidence and own == {Label.PERSONAL}:
            result.from_work.append(session)
        elif Label.WORK in evidence:
            result.ask.append(session)
        elif evidence != {Label.PERSONAL}:
            result.unknown.append(session)
        elif session in untyped:
            left += 1
    if left:
        found.notes.append(
            f"{left} session file{'s' if left > 1 else ''} without a typed message: "
            "all evidence says personal, so staying there"
        )
    return result


def _holds_work(
    index: SessionIndex, personal: Account, path: Path, projects: Path
) -> bool:
    """Whether a transcript or any folder it is in names work. Raises OSError.

    A folder can bear the ID of the session that the transcript belongs to.
    """
    session = index.read_any(path)
    folders = path.relative_to(projects).parts[:-1]
    belonging = replace(session, parents=(*session.parents, *folders))
    return Label.WORK in index.evidence(belonging, personal)


def _check_loose(
    index: SessionIndex, personal: Account, walked: Walk, found: _Found
) -> None:
    """Transcripts where Claude does not keep any. They are never copied."""
    left = []
    for path in walked.loose:
        try:
            if _holds_work(index, personal, path, personal.home / "projects"):
                found.problems.append(
                    f"{path} holds work, but is not where Claude keeps sessions. "
                    "Move it away, or into its project folder"
                )
            else:
                left.append(path)
        except OSError as error:
            found.problems.append(f"cannot read {path}: {error.strerror}")
    found.note(
        left,
        "transcript in an unexpected place stays",
        "transcripts in unexpected places stay",
    )


def _add_leftovers(walked: Walk, found: _Found) -> None:
    found.problems += walked.problems
    found.note(
        walked.orphans,
        "folder without a transcript stays",
        "folders without a transcript stay",
    )
    found.note(walked.broken, "broken link stays", "broken links stay")
    found.note(
        walked.others,
        "other entry that is not part of a session stays",
        "other entries that are not part of a session stay",
    )


def _add_session(session: Session, parts: Iterable[Path], found: _Found) -> None:
    if session.path.parent.is_symlink():
        found.problems.append(
            f"{session.path} is reached through a link, so a copy could not be separate"
        )
    for path in parts:
        if path.is_symlink():
            found.problems.append(f"{path} is a link, so a copy could not be separate")
        found.add_tree(path)


def _memories(
    sessions: Iterable[Session], walked: Walk, found: _Found
) -> tuple[Path, ...]:
    projects = {session.path.parent for session in sessions}
    memories = []
    for memory in walked.memories:
        if memory.parent not in projects:
            continue
        if memory.is_symlink() or not memory.is_dir():
            found.notes.append(f"{memory} is a link or a file and is not copied")
        else:
            found.add_tree(memory)
            memories.append(memory)
    return tuple(memories)


def _plan_projects(
    index: SessionIndex, personal: Account, work: Account, found: _Found
) -> tuple[_Sorted, Walk, tuple[Path, ...]]:
    check_links(personal, work, ("projects",))
    walked = walk(personal.home / "projects")
    sessions = _sort(index, personal, walked.transcripts, found)
    all_claude = list(dict.fromkeys((personal, work, *index._claude_accounts())))
    _check_histories(all_claude, found)
    _check_loose(index, personal, walked, found)
    index.save()
    _add_leftovers(walked, found)
    for session in sessions.all:
        parts = walked.parts.get(session.path, [session.path])
        _add_session(session, parts, found)
        walked.parts[session.path] = [
            p
            for p in parts
            if p not in found.trees
            or found.trees[p].get("", Entry(Kind.FILE)).kind is not Kind.SPECIAL
        ]
    return sessions, walked, _memories(sessions.all, walked, found)


def _leaves(name: str, target: str, roots: tuple[str, ...]) -> bool:
    """Whether a link at name in a folder points out of it."""
    if os.path.isabs(target):
        path = os.path.normpath(target)
        return not any(path == root or path.startswith(f"{root}/") for root in roots)
    place = os.path.normpath(os.path.join(os.path.dirname(name), target))
    return place == ".." or place.startswith("../")


def _plan_plugins(personal: Account, work: Account, found: _Found) -> Path:
    check_links(personal, work, ("plugins",))
    folder = plugins_folder(personal.home)
    found.add_tree(folder)
    roots = personal_roots(personal.home)
    leaving = [
        name
        for name, entry in sorted(found.trees[folder].items())
        if entry.kind is Kind.LINK and _leaves(name, entry.target, roots)
    ]
    found.note(
        leaving,
        "link in plugins leads out of it and is copied as it is",
        "links in plugins lead out of it and are copied as they are",
    )
    return folder


def _lists(personal: Account, work: Account, found: _Found) -> tuple[Registry, ...]:
    try:
        return personal_changes(personal.home, work.home)
    except MigrationError as error:
        found.problems.append(str(error))
        return ()


def make_plan(
    index: SessionIndex,
    personal: Account,
    work: Account,
    items: Sequence[str] = ITEMS,
) -> Plan:
    """Plan to separate these items, and to correct the personal plugin lists.

    What stops one of them is in Plan.blocked, and does not stop the other.
    """
    history, other = _Found(), _Found()
    sessions, walked, memory, plugins = _Sorted(), Walk(), (), None
    if "projects" in items:
        try:
            sessions, walked, memory = _plan_projects(index, personal, work, history)
        except (MigrationError, OSError) as error:
            history.problems.append(str(error))
    if "plugins" in items:
        try:
            plugins = _plan_plugins(personal, work, other)
        except MigrationError as error:
            other.problems.append(str(error))
    lists = _lists(personal, work, other)
    trees = history.trees | other.trees
    certain = [p for s in sessions.copy for p in walked.parts.get(s.path, ())]
    certain += [plugins] if plugins else []
    return Plan(
        copy=tuple(sessions.copy),
        ask=tuple(sessions.ask),
        memory=memory,
        bytes_needed=sum(tree_size(trees[path]) for path in certain),
        from_work=tuple(sessions.from_work),
        unknown=tuple(sessions.unknown),
        blocked={
            "projects": tuple(dict.fromkeys(history.problems)),
            "plugins": tuple(dict.fromkeys(other.problems)),
        },
        notes=(*history.notes, *other.notes),
        items=tuple(items),
        plugins=plugins,
        lists=lists,
        parts=walked.parts,
        seen=walked.seen,
        trees=trees,
    )


def refuse_if_changed(
    plan: Plan,
    personal: Account,
    work: Account,
    roots: Iterable[Path],
    *,
    history: bool,
    lists: bool,
) -> None:
    """Raise MigrationError unless all is as it was when it was planned.

    history and lists say whether projects and the plugin lists matter.
    """
    changed, problems = set(), []
    if history:
        walked = walk(personal.home / "projects")
        problems += walked.problems
        paths = walked.seen.keys() | plan.seen.keys()
        changed |= {p for p in paths if walked.seen.get(p) != plan.seen.get(p)}
    for root in roots:
        tree, unread = scan(root)
        problems += unread
        before = plan.trees[root]
        names = tree.keys() | before.keys()
        changed |= {root / n for n in names if tree.get(n) != before.get(n)}
    if lists:
        now_lists = personal_changes(personal.home, work.home)
        if plan.lists != now_lists:
            before_by = {r.path: r for r in plan.lists}
            after_by = {r.path: r for r in now_lists}
            for reg_path in before_by.keys() | after_by.keys():
                if before_by.get(reg_path) != after_by.get(reg_path):
                    changed.add(Path(reg_path))
    if problems:
        raise MigrationError("; ".join(problems))
    if changed:
        named = ", ".join(sorted(map(str, changed))[:_NAMED])
        raise MigrationError(
            f"{len(changed)} files changed since the plan was made, such as "
            f"{named}. Run it again for a new plan"
        )


def check_links(personal: Account, work: Account, items: Iterable[str]) -> None:
    """Raise MigrationError unless these are shared and nothing is moved."""
    for item in items:
        if not (personal.home / item).is_dir() or not shares(work, item, personal):
            raise MigrationError(
                f"{work.home / item} is not a link to {personal.home / item}, so "
                "this is not the shared setup that can be separated"
            )
        leftover = link_path(work.home, item)
        if os.path.lexists(leftover):
            raise MigrationError(
                f"{leftover} is left from a migration that has no record any more. "
                "Look at it, and move it away if it is not needed"
            )
