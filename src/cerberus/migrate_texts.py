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
from cerberus.migrate_files import Kind, short
from cerberus.migrate_places import link_path, staging_path
from cerberus.migrate_plan import Plan, file_count, tree_size
from cerberus.migrate_registry import personal_changes
from cerberus.migrate_state import Copied, Manifest, Registry, some
from cerberus.migrate_undo import Review
from cerberus.models import Account, Session
from cerberus.output import one_line

COMMAND = "cerberus migrate claude"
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
    beside = Path(os.path.realpath(Path.home())) / path.relative_to(path.anchor)
    text = one_line(short(path))
    if real in (path, beside):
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


def plan_lines(plan: Plan, personal: Account, work: Account) -> Block:
    free = size_text(shutil.disk_usage(work.home).free)
    return (
        "Plan: give the work Claude account its own history and plugins.",
        f"  from {personal.name}: {path_text(personal.home)}",
        f"  to {work.name}: {path_text(work.home)}",
        *(_history_lines(plan) if "projects" in plan.items else ()),
        *(_plugin_lines(plan) if "plugins" in plan.items else ()),
        "",
        f"Space needed: {size_text(plan.bytes_needed)} or more. Space free: {free}.",
        *(f"Note: {one_line(note)}" for note in plan.notes),
        *(f"Problem: {one_line(problem)}" for problem in plan.problems),
        *(("Solve these problems first.",) if plan.problems else ()),
    )


def _swap_block(title: str, folder: Path, after: str) -> Block:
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
        f"  Undo:  {COMMAND} --undo",
    )


def history_block(plan: Plan, work: Account) -> Block:
    count = count_text(len(plan.copy), "work session")
    after = f"a real folder with copies of {count}, and of any you choose below"
    return _swap_block("History", work.home / "projects", after)


def plugins_block(plan: Plan, work: Account) -> Block:
    size = size_text(tree_size(plan.trees[plan.plugins]))
    after = f"a real copy ({size}), whose own plugin lists name paths in itself"
    return _swap_block("Plugins", work.home / "plugins", after)


def lists_block(lists: Iterable[Registry]) -> Block:
    lines = ["Personal plugin lists: paths in the work folder become personal ones"]
    for registry in lists:
        lines.append(f"  File: {path_text(registry.path)}")
        for old, new in registry.entries:
            lines.append(f"    now:   {one_line(short(old))}")
            lines.append(f"    after: {one_line(short(new))}")
        lines.append(f"  Backup of the file: {path_text(registry.backup)}")
        new = f"{registry.path}.cerberus-new"
        lines.append(f"  The new file is prepared as: {path_text(new)}")
    lines.append("  Undo: copy the backup over the file. --undo leaves the lists alone")
    return tuple(lines)


def changes_section(blocks: Sequence[Block], personal: Account) -> Block:
    """All that would change, before the first question."""
    lines = ["", "This changes files that belong to Claude:"]
    for block in blocks:
        lines += ["", *block]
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


def summary_lines(
    plan: Plan,
    work: Account,
    items: Sequence[str],
    lists: bool,
    sessions: Sequence[Session],
    memory: Sequence[Path],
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
    return tuple(lines)


def _rename_line(source: Path, target: Path) -> str:
    found = ".cerberus-found" in target.name
    note = " (Claude made this folder since, so it may hold new work)" if found else ""
    return f"  {path_text(source)} becomes {path_text(target)}{note}"


def finish_lines(manifest: Manifest, went_on: Sequence[Copied]) -> Block:
    """What an interrupted separation still has to do."""
    lines = ["A separation was interrupted. This is left of it:"]
    for item in manifest.pending:
        for source, target in placing(manifest, item):
            lines.append(_rename_line(source, target))
    lists = personal_changes(manifest.personal, manifest.work)
    if lists and manifest.lists == "pending":
        lines += ["", *lists_block(lists)]
    if went_on:
        lines.append(
            "These sessions were continued on personal since. The work copies lack "
            "what was added:"
        )
        lines += [f"  {describe_copied(session)}" for session in went_on]
    return tuple(lines)


def undo_lines(review: Review) -> Block:
    lines = ["This changes files that belong to Claude:"]
    for source, target in review.renames:
        lines.append(_rename_line(source, target))
    lines.append("  Nothing is deleted. To go on after this, separate them again:")
    lines.append(f"  {COMMAND}")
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
        *(f"  {path_text(old)}\n    to {path_text(new)}" for old, new in moves),
        "  To undo it, move them back by hand. --undo no longer works after this",
    )
