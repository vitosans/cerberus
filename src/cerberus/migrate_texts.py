"""What the migration says: the plan, and each change before it is asked about.

A block names the full path of everything of Claude's that its question is
about. Values from files are always kept to one line.
"""

import os
import shutil
import time
from collections.abc import Iterable, Sequence
from pathlib import Path

from cerberus.migrate import placing
from cerberus.migrate_files import Kind, scan, short
from cerberus.migrate_places import (
    found_text,
    is_found,
    link_path,
    staging_path,
    unused_copies,
)
from cerberus.migrate_plan import Plan, file_count, tree_size
from cerberus.migrate_registry import personal_changes, temporary_path
from cerberus.migrate_remove import kept_before, kept_pattern
from cerberus.migrate_state import (
    Copied,
    Manifest,
    Registry,
    some,
    undo_items,
)
from cerberus.migrate_undo import Review
from cerberus.models import Account, Session
from cerberus.output import one_line

COMMAND = "cerberus migrate claude"
_NAMES = {"projects": "history", "plugins": "plugins"}
_ANSWERED = "Once you have answered, whether yes or no:"
FROM_WORK = "Started from a work session, though it ran on the personal login"
ONLY_NOW = (
    "",
    "These sessions are only asked about now. To be asked again takes --undo first,",
    "which stops working once work has new sessions or originals are archived.",
)
_KEPT = "history stays separate, as originals were archived"
Block = tuple[str, ...]


def size_text(count: float) -> str:
    for unit in ("bytes", "KB", "MB"):
        if count < 1000:
            return f"{count:.0f} {unit}"
        count /= 1000
    return f"{count:.1f} GB"


def count_text(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def path_text(path: Path | str) -> str:
    """The path, and the folder that it is really in if a link leads there."""
    path = Path(path)
    real = Path(os.path.realpath(path.parent)) / path.name
    home = Path.home()
    beside = (
        Path(os.path.realpath(home)) / path.relative_to(home)
        if path.is_relative_to(home)
        else None
    )
    text = one_line(short(path))
    if real == path or (beside is not None and real == beside):
        return text
    return f"{text} (really {one_line(short(real))})"


def when(updated: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(updated))


def describe(plan: Plan, session: Session) -> str:
    """One line: when, how big, where and what."""
    size = size_text(plan.size(session))
    folder = one_line(session.cwd or session.path.parent.name)
    return f"{when(session.updated)}  {size:>9}  {folder}  {one_line(session.title)}"


def describe_copied(session: Copied) -> str:
    project = one_line(session.project)
    return f"{when(session.updated)}  {project}  {one_line(session.title)}"


def from_work_text(count: int) -> str:
    """For more than one. FROM_WORK is for each by itself."""
    return (
        f"{count} sessions were started from work sessions, though they ran on the "
        "personal login."
    )


def memory_text(plan: Plan, memory: Path) -> str:
    files = count_text(file_count(plan.trees[memory]), "file")
    return f"{path_text(memory)} ({files})"


def _sessions(plan: Plan, heading: str, sessions: Sequence[Session]) -> Block:
    size = size_text(sum(plan.size(session) for session in sessions))
    return (
        "",
        f"{heading}: {count_text(len(sessions), 'session')}, {size}",
        *(f"  {describe(plan, session)}" for session in sessions),
    )


def _history_lines(plan: Plan) -> Block:
    return (
        *_sessions(plan, "Work, copied", plan.copy),
        *_sessions(plan, "Mixed evidence, asked one by one", plan.ask),
        *_sessions(
            plan, "Started from work sessions, asked about together", plan.from_work
        ),
        *_sessions(plan, "Unknown, left on personal unless you choose", plan.unknown),
        "",
        f"Project memory, asked if a session there is copied: {len(plan.memory)}",
        *(f"  {memory_text(plan, memory)}" for memory in plan.memory),
    )


def _plugin_lines(plan: Plan) -> Block:
    tree = plan.trees[plan.plugins]
    links = sum(entry.kind is Kind.LINK for entry in tree.values())
    files = count_text(file_count(tree), "file")
    size = size_text(tree_size(tree))
    return ("", f"Plugins, copied: {files}, {count_text(links, 'link')}, {size}")


def _blocked_lines(plan: Plan) -> Block:
    """Which part cannot be done now, and why."""
    lines = []
    for item, problems in plan.blocked.items():
        if problems:
            name = _NAMES[item].capitalize()
            lines.append(f"{name} cannot be separated yet. Solve this first:")
            lines += [f"  {one_line(problem)}" for problem in problems]
    return tuple(lines)


def separate_text(items: Sequence[str]) -> str:
    return " and ".join(_NAMES[item] for item in items)


def undo_hint(manifest: Manifest) -> str:
    """What --undo does in this state, as undo_items decides it."""
    items = undo_items(manifest)
    if not items:
        return f"The {_KEPT}."
    again = f"To share the {separate_text(items)} again"
    if manifest.archive_begun:
        return f"{again}: {COMMAND} --undo. The {_KEPT}."
    if "projects" in items:
        again += ", as long as there is no new work"
    return f"{again}: {COMMAND} --undo"


def plan_lines(plan: Plan, personal: Account, work: Account) -> Block:
    free = size_text(shutil.disk_usage(work.home).free)
    return (
        "Plan: give the work Claude account its own history and plugins.",
        f"  from {personal.name}: {path_text(personal.home)}",
        f"  to {work.name}: {path_text(work.home)}",
        *(_history_lines(plan) if "projects" in plan.items else ()),
        *(_plugin_lines(plan) if plan.plugins else ()),
        "",
        f"Space needed: {size_text(plan.bytes_needed)} or more. Space free: {free}.",
        *(f"Note: {one_line(note)}" for note in plan.notes),
        *_blocked_lines(plan),
    )


def _swap_block(title: str, folder: Path, after: str, undo: str) -> Block:
    """A shared link that becomes a folder of the work account's own."""
    item = folder.name
    target = one_line(short(os.readlink(folder)))
    return (
        title,
        f"  Path:  {path_text(folder)}",
        f"  Now:   a link to {target}",
        f"  After: {after}",
        f"  Also:  the copy is prepared in {path_text(staging_path(folder.parent, item))}",
        f"         the link is kept as {path_text(link_path(folder.parent, item))}",
        f"  Undo:  {COMMAND} --undo{undo}",
    )


def history_block(plan: Plan, work: Account, base: Manifest | None) -> Block:
    """base is what is separate already."""
    count = count_text(len(plan.copy), "work session")
    after = f"a real folder with copies of {count}, and of any you choose below"
    undo = ", until there is new work there or originals are archived"
    if base and "plugins" in base.done:
        undo += ". It shares the plugins again too"
    return _swap_block("History", work.home / "projects", after, undo)


def plugins_block(plan: Plan, work: Account, base: Manifest | None) -> Block:
    """base is what is separate already."""
    size = size_text(tree_size(plan.trees[plan.plugins]))
    after = f"a real copy ({size}), whose own plugin lists name paths in itself"
    unless = "unless originals are archived, and new work there stops it"
    if base and base.archive_begun:
        undo = f". The {_KEPT}"
    elif base and "projects" in base.done:
        undo = f". It shares the history too, {unless}"
    else:
        undo = f". If the history is separate by then, it shares that too, {unless}"
    return _swap_block("Plugins", work.home / "plugins", after, undo)


def lists_block(lists: Iterable[Registry]) -> Block:
    lines = ["Personal plugin lists: paths in the work folder become personal ones"]
    for registry in lists:
        lines.append(f"  File: {path_text(registry.path)}")
        for old, new in registry.entries:
            lines.append(f"    now:   {one_line(short(old))}")
            lines.append(f"    after: {one_line(short(new))}")
        lines.append(f"  Backup of the file: {path_text(registry.backup)}")
        new = temporary_path(Path(registry.path))
        lines.append(f"  The new file is prepared as: {path_text(new)}")
        lines += temporary_lines([new] if os.path.lexists(new) else [])
    lines.append("  Undo: copy the backup over the file. --undo leaves the lists alone")
    return tuple(lines)


def temporary_lines(paths: Iterable[Path]) -> Block:
    """What happens to new lists that a run which stopped has left."""
    return tuple(
        f"  {path_text(path)} from before is removed if it is a list Cerberus can "
        f"make again, otherwise kept aside as {path_text(kept_pattern(path))}"
        for path in paths
    )


def kept_lines(work: Account) -> Block:
    """What earlier runs moved aside, so that it is not forgotten."""
    return tuple(
        f"Kept aside by an earlier run, and never deleted by Cerberus: {path_text(path)}"
        for path in kept_before(work.home)
    )


def _heading(blocks: Sequence[Block], asks: bool) -> str:
    if not blocks:
        return "Nothing that belongs to Claude can be changed now."
    if not asks:
        return "At a terminal, this would change files that belong to Claude:"
    return "This changes files that belong to Claude:"


def changes_section(
    blocks: Sequence[Block], personal: Account, unused: Sequence[Path], asks: bool
) -> Block:
    """All that would change, before the first question, if any is asked."""
    lines = ["", _heading(blocks, asks)]
    for block in blocks:
        lines += ["", *block]
    if unused:
        lines += ["", *(unused_lines(unused, _ANSWERED) if asks else _staying(unused))]
    home = one_line(short(personal.home))
    return (
        *lines,
        "",
        "Not touched:",
        f"  the original sessions and memory in {home}/projects",
        f"  {home}/plugins, apart from the list entries named above",
        "  both logins, and both accounts' settings",
        "  the shared CLAUDE.md, rules, agents, skills and commands",
        "",
    )


def leftovers(folders: Iterable[Path]) -> list[str]:
    """Unused copies, with their size."""
    return [
        f"{path_text(folder)} ({size_text(tree_size(scan(folder)[0]))})"
        for folder in folders
    ]


def _staying(folders: Iterable[Path]) -> Block:
    return tuple(
        f"Unused copies from a run that stopped stay for now: {text}"
        for text in leftovers(folders)
    )


def unused_lines(folders: Sequence[Path], start: str = "") -> Block:
    """What happens to unused copies, which depends on the originals then."""
    lines = [start] if start and folders else []
    for folder, text in zip(folders, leftovers(folders), strict=True):
        lines += [
            f"  Unused copies from a run that stopped: {text}",
            "    They are removed if their originals are all still there,",
            f"    otherwise kept aside as {path_text(kept_pattern(folder))}",
        ]
    return tuple(lines)


def summary_lines(
    plan: Plan,
    work: Account,
    items: Sequence[str],
    lists: bool,
    sessions: Sequence[Session],
    memory: Sequence[Path],
    done: Sequence[str],
) -> Block:
    """What was chosen, all together."""
    lines = ["", "This will now happen:"]
    if "projects" in items:
        count = count_text(len(plan.copy) + len(sessions), "session")
        lines.append(
            f"  {path_text(work.home / 'projects')}: from a link to a folder with "
            f"{count} ({len(sessions)} of them not plainly work) and "
            f"{count_text(len(memory), 'memory folder')}"
        )
    if "plugins" in items:
        lines.append(
            f"  {path_text(work.home / 'plugins')}: from a link to a real copy"
        )
    if lists:
        lines += [f"  {path_text(r.path)}: the paths shown" for r in plan.lists]
    kept = [
        f"the link {path_text(work.home / item)}"
        for item in plan.items
        if item not in items
    ]
    if plan.lists and not lists:
        kept.append("the personal plugin lists")
    if kept:
        lines.append(f"  Left as it is: {', '.join(kept)}")
    lines += unused_lines(unused_copies(work.home, done))
    return tuple(lines)


def _rename_lines(source: Path, target: Path) -> Block:
    line = f"  {path_text(source)} becomes {path_text(target)}"
    if is_found(target):
        return (line, f"  Claude made this folder since. {found_text(target)}.")
    return (line,)


def finish_lines(manifest: Manifest, went_on: Sequence[Copied]) -> Block:
    """What an interrupted separation still has to do."""
    lines = ["A separation was interrupted. This is left of it:"]
    for item in manifest.pending:
        for source, target in placing(manifest, item):
            lines += _rename_lines(source, target)
    if manifest.lists == "pending":
        lists = personal_changes(manifest.personal, manifest.work)
        lines += ["", *lists_block(lists)] if lists else []
    if went_on:
        lines.append(
            "These sessions were continued on personal since. The work copies lack "
            "what was added:"
        )
        lines += [f"  {describe_copied(session)}" for session in went_on]
    return tuple(lines)


def _changes_nothing(review: Review) -> bool:
    """Of Claude's, as somebody has put the links back by hand."""
    return not (review.renames or review.unused or review.temporary)


def undo_question(review: Review) -> str:
    if _changes_nothing(review):
        return "Forget the separation?"
    shared = "plugins" if review.keeps_history else "folders"
    return f"Share the personal {shared} with work again?"


def undo_lines(review: Review) -> Block:
    if _changes_nothing(review):
        return (
            "The links are back already, so nothing that belongs to Claude changes.",
            "Cerberus only puts its own record of the separation away.",
            f"To separate them again: {COMMAND}",
            *backup_lines(review),
        )
    lines = ["This changes files that belong to Claude:"]
    for source, target in review.renames:
        lines += _rename_lines(source, target)
    lines += unused_lines(review.unused)
    lines += temporary_lines(review.temporary)
    lines.append(f"  Nothing else is deleted. To separate them again: {COMMAND}")
    if review.keeps_history:
        lines.append(f"The {_KEPT}: the shared history would miss them.")
    if review.missing:
        verb = "is" if review.missing == 1 else "are"
        lines.append(
            f"{count_text(review.missing, 'copied file')} {verb} gone from work, as "
            f"Claude deletes old sessions. {review.lost} of them "
            f"{'has' if review.lost == 1 else 'have'} no original on personal either."
        )
    if review.only_copies:
        lines.append(only_copies_text(review))
    if review.plugins:
        lines.append(
            "New, changed or missing in the work plugins since. They stay in the "
            f"folder moved aside: {one_line(some([short(p) for p in review.plugins]))}"
        )
    return (*lines, *backup_lines(review))


def only_copies_text(review: Review) -> str:
    return (
        f"{count_text(review.only_copies, 'history file')} no longer on personal: "
        "the only copy is then in the folder moved aside."
    )


def backup_lines(review: Review) -> Block:
    return tuple(
        "The personal plugin lists stay as they are now. As it was before the "
        f"separation: {path_text(backup)}"
        for backup in review.backups
    )


def archive_block(moves: Sequence[tuple[Path, Path]]) -> Block:
    return (
        "This moves original sessions out of ~/.claude/projects.",
        "Plain claude can no longer resume them on the personal account after that:",
        *_move_lines(moves),
        "  To undo it, move them back by hand. After this the history stays separate:",
        "  --undo then shares only the plugins again, if they are separate",
    )


def _move_lines(moves: Iterable[tuple[Path, Path]]) -> Block:
    return tuple(
        line
        for old, new in moves
        for line in (f"  {path_text(old)}", f"    to {path_text(new)}")
    )


def archive_summary(chosen: dict[Copied, list[tuple[Path, Path]]]) -> Block:
    """Every move that was agreed to."""
    asked = sum(session.asked for session in chosen)
    work = count_text(len(chosen) - asked, "work session")
    return (
        "",
        "This will now happen:",
        f"{work} and {count_text(asked, 'other session')} are moved:",
        *(line for moves in chosen.values() for line in _move_lines(moves)),
    )
