"""Giving the work Claude account its own history and plugins.

The copies are made and checked beside the live folders first. Only then are
the two symlinks renamed and the copies renamed into place, and the manifest
always says enough to finish or undo that. Callers hold `exclusive`.
"""

import os
import shutil
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from cerberus.migrate_archive import archive
from cerberus.migrate_checks import refuse_while_claude_runs
from cerberus.migrate_files import (
    MigrationError,
    Tick,
    copy_tree,
    differences,
    discard,
    make_folder,
    move,
    no_tick,
    sync_folder,
)
from cerberus.migrate_plan import (
    Plan,
    check_links,
    companion,
    make_plan,
    refuse_if_changed,
    tree_size,
)
from cerberus.migrate_registry import (
    change_registries,
    personal_changes,
    rebase,
    rewrite_staged,
    roots,
)
from cerberus.migrate_state import (
    ITEMS,
    Copied,
    Manifest,
    account_homes,
    exclusive,
    is_folder,
    is_link,
    link_path,
    load,
    save,
    some,
    staging_path,
    unexpected,
)
from cerberus.migrate_undo import undo
from cerberus.models import Account, Session

__all__ = [
    "Manifest",
    "MigrationError",
    "Plan",
    "apply",
    "archive",
    "exclusive",
    "finish",
    "load",
    "make_plan",
    "started",
    "undo",
]

_SPARE = 1.1  # of the space that the copies need


def started(manifest: Manifest) -> bool:
    """Whether any folder was renamed, so that starting over is impossible."""
    return any(
        os.path.lexists(link_path(manifest.work, item))
        or not (manifest.work / item).is_symlink()
        for item in ITEMS
    )


def _check_choice(
    plan: Plan, sessions: Sequence[Session], memory: Sequence[Path]
) -> None:
    if plan.problems:
        raise MigrationError("; ".join(plan.problems))
    offered = (*plan.copy, *plan.ask, *plan.unknown)
    if any(s not in offered for s in sessions) or not set(memory) <= set(plan.memory):
        raise MigrationError("something was chosen that is not in the plan")


def _check_space(plan: Plan, sources: Sequence[Path], work: Account) -> None:
    chosen = sum(tree_size(plan.trees[source]) for source in sources)
    needed = int(max(plan.bytes_needed, chosen) * _SPARE)
    free = shutil.disk_usage(work.home).free
    if free < needed:
        raise MigrationError(
            f"not enough space in {work.home}: {needed:,} bytes are needed and "
            f"{free:,} are free"
        )


def _copy_projects(
    plan: Plan, sources: Sequence[Path], personal: Account, staging: Path, tick: Tick
) -> dict[str, str]:
    """Copy transcripts, companion folders and memory. Gives their hashes."""
    projects = personal.home / "projects"
    make_folder(staging)
    hashes = {}
    for source in sources:
        if not plan.trees[source]:
            continue  # a session without a companion folder
        place = source.relative_to(projects)
        make_folder(staging / place.parent)
        found = copy_tree(source, staging / place, plan.trees[source], tick)
        hashes |= {
            f"{place}/{name}" if name else str(place): value
            for name, value in found.items()
        }
    for project in {source.parent.name for source in sources}:
        if (staging / project).is_dir():
            sync_folder(staging / project)
    return hashes


def _copy_plugins(
    plan: Plan, personal: Account, work: Account, staging: Path, tick: Tick
) -> dict[str, str]:
    source, target = personal.home / "plugins", str(work.home / "plugins")
    old = roots(personal.home)

    def retarget(link: str) -> str:
        return rebase(link, old, target)

    return copy_tree(source, staging, plan.trees[source], tick, retarget)


def check_copies(folder: Path, hashes: dict[str, str], tick: Tick) -> None:
    if found := differences(folder, hashes, tick):
        raise MigrationError(
            f"copies in {folder} are not like the originals: {some(found)}. They "
            "were not put in place"
        )


def _prefixed(item: str, hashes: dict[str, str]) -> dict[str, str]:
    return {f"{item}/{name}": value for name, value in hashes.items()}


def _copied(session: Session, plan: Plan) -> Copied:
    asked = session not in plan.copy
    project = session.path.parent.name
    return Copied(session.id, project, asked, session.title, session.updated)


def _stage(
    plan: Plan,
    sessions: Sequence[Session],
    sources: Sequence[Path],
    personal: Account,
    work: Account,
    tick: Tick,
) -> Manifest:
    """Make and check the copies, away from the live folders."""
    projects, plugins = (staging_path(work.home, item) for item in ITEMS)
    project_hashes = _copy_projects(plan, sources, personal, projects, tick)
    plugin_hashes = _copy_plugins(plan, personal, work, plugins, tick)
    check_copies(projects, project_hashes, tick)
    check_copies(plugins, plugin_hashes, tick)
    plugin_hashes |= rewrite_staged(plugins, personal.home, work.home)
    sync_folder(work.home)
    manifest = Manifest(
        state="staged",
        hashes=_prefixed("projects", project_hashes)
        | _prefixed("plugins", plugin_hashes),
        copied=tuple(_copied(session, plan) for session in sessions),
        personal=personal.home,
        work=work.home,
        links={item: os.readlink(work.home / item) for item in ITEMS},
    )
    return replace(manifest, registries=personal_changes(manifest))


def _place(manifest: Manifest, item: str) -> None:
    """Rename the symlink away and the copy into its place, or finish that."""
    folder = manifest.work / item
    staging, link = staging_path(manifest.work, item), link_path(manifest.work, item)
    if not os.path.lexists(staging):
        if is_folder(folder) and is_link(link, manifest.links[item]):
            return
        raise unexpected(folder)
    if is_link(folder, manifest.links[item]) and not os.path.lexists(link):
        move(folder, link)
    elif os.path.lexists(folder) or not is_link(link, manifest.links[item]):
        raise unexpected(folder)
    move(staging, folder)


def _put_in_place(manifest: Manifest, state_dir: Path) -> Manifest:
    """Every rename and registry change. Each step is safe to repeat."""
    for item in ITEMS:
        _place(manifest, item)
    changes = personal_changes(manifest)
    if changes != manifest.registries:
        manifest = replace(manifest, registries=changes)
        save(manifest, state_dir)
    change_registries(manifest)
    done = replace(manifest, state="done")
    save(done, state_dir)
    return done


def finish(state_dir: Path, tick: Tick = no_tick) -> Manifest:
    """Go on with a separation that stopped after its first rename."""
    manifest = load(state_dir)
    if manifest is None or manifest.state != "staged" or not started(manifest):
        raise MigrationError("there is no interrupted separation to finish")
    _refuse_during_undo(manifest)
    accounts = account_homes(manifest)
    refuse_while_claude_runs(*accounts)
    for item in ITEMS:
        staging = staging_path(manifest.work, item)
        if os.path.lexists(staging):
            check_copies(staging, manifest.hashes_of(item), tick)
    refuse_while_claude_runs(*accounts)
    return _put_in_place(manifest, state_dir)


def _refuse_during_undo(manifest: Manifest) -> None:
    if manifest.undo:
        raise MigrationError(
            "an undo was interrupted. Finish it: cerberus migrate claude --undo"
        )


def apply(
    plan: Plan,
    chosen_sessions: Sequence[Session],
    chosen_memory: Sequence[Path],
    personal: Account,
    work: Account,
    state_dir: Path,
    tick: Tick = no_tick,
) -> Manifest:
    """Copy all of plan.copy and what was chosen, and put it in place.

    An earlier run that stopped among its renames is finished instead, with
    what was chosen then.
    """
    earlier = load(state_dir)
    if earlier is not None:
        _refuse_during_undo(earlier)
        if earlier.state != "staged":
            raise MigrationError("the accounts are already separated")
        if started(earlier):
            return finish(state_dir, tick)
    _check_choice(plan, chosen_sessions, chosen_memory)
    check_links(personal, work)
    refuse_while_claude_runs(personal, work)
    sessions = tuple(dict.fromkeys((*plan.copy, *chosen_sessions)))
    parts = [path for s in sessions for path in (s.path, companion(s))]
    copied = [*parts, *dict.fromkeys(chosen_memory)]
    sources = [*copied, personal.home / "plugins"]
    refuse_if_changed(plan, personal, sources)
    for item in ITEMS:
        discard(staging_path(work.home, item))
    _check_space(plan, sources, work)
    manifest = _stage(plan, sessions, copied, personal, work, tick)
    save(manifest, state_dir)
    refuse_if_changed(plan, personal, sources)
    check_links(personal, work)
    refuse_while_claude_runs(personal, work)
    return _put_in_place(manifest, state_dir)
