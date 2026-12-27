"""Giving the work Claude account its own history and plugins.

The copies are made and checked beside the live folders first. Only then are
the symlinks renamed and the copies renamed into place, and the manifest always
says enough to finish or undo that. Callers hold `exclusive`, and have shown
every change to the user and asked first.
"""

import os
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from cerberus.migrate_archive import archive, transcript_changed
from cerberus.migrate_checks import refuse_while_claude_runs
from cerberus.migrate_files import (
    MigrationError,
    Report,
    Tick,
    copy_path,
    differences,
    make_folder,
    move,
    no_report,
    no_tick,
    short,
    sync_folder,
)
from cerberus.migrate_places import (
    Place,
    found_path,
    found_text,
    link_path,
    staging_path,
    started,
    unexpected,
    where,
)
from cerberus.migrate_plan import (
    Plan,
    check_links,
    make_plan,
    refuse_if_changed,
    tree_size,
)
from cerberus.migrate_registry import (
    change_registries,
    personal_roots,
    rebase,
    rewrite_staged,
    with_current_changes,
)
from cerberus.migrate_staging import (
    forget_staging,
    forget_unfinished,
    make_staging,
    refuse_foreign,
    remove_unused,
)
from cerberus.migrate_state import (
    ITEMS,
    Copied,
    Manifest,
    account_homes,
    exclusive,
    load,
    save,
    settled,
    some,
)
from cerberus.migrate_undo import undo
from cerberus.models import Account, Label, Session

__all__ = [
    "Manifest",
    "MigrationError",
    "Plan",
    "apply",
    "archive",
    "exclusive",
    "finish",
    "forget_unfinished",
    "load",
    "make_plan",
    "started",
    "undo",
]

_SPARE = 1.1  # of the space that the copies need


@dataclass(frozen=True)
class _Job:
    """One apply: what was chosen, and where it comes from."""

    plan: Plan
    items: tuple[str, ...]
    lists: bool
    sessions: tuple[Session, ...]
    memory: tuple[Path, ...]
    personal: Account
    work: Account

    @property
    def history(self) -> list[Path]:
        """What is copied into the work account's projects."""
        parts = [p for s in self.sessions for p in self.plan.sources(s)]
        return [*parts, *self.memory]

    @property
    def sources(self) -> list[Path]:
        plugins = [self.plan.plugins] if "plugins" in self.items else []
        return [*self.history, *plugins]


def _job(
    plan: Plan,
    chosen: Sequence[Session],
    memory: Sequence[Path],
    accounts: tuple[Account, Account],
    items: Sequence[str],
    lists: bool,
) -> _Job:
    """Raises MigrationError if the plan does not offer what was chosen."""
    parts = (*items, "plugins") if lists else items
    if problems := [text for part in parts for text in plan.blocked.get(part, ())]:
        raise MigrationError("; ".join(dict.fromkeys(problems)))
    offered = (*plan.copy, *plan.ask, *plan.from_work, *plan.unknown)
    if (
        any(session not in offered for session in chosen)
        or not set(memory) <= set(plan.memory)
        or not set(items) <= set(plan.items)
        or ((chosen or memory) and "projects" not in items)
    ):
        raise MigrationError("something was chosen that is not in the plan")
    if not items and not lists:
        raise MigrationError("nothing was chosen")
    history = "projects" in items
    sessions = tuple(dict.fromkeys((*plan.copy, *chosen))) if history else ()
    ordered = tuple(item for item in ITEMS if item in items)
    unique = tuple(dict.fromkeys(memory))
    return _Job(plan, ordered, lists and bool(plan.lists), sessions, unique, *accounts)


def _refuse_if_changed(job: _Job) -> None:
    refuse_if_changed(
        job.plan,
        job.personal,
        job.work,
        job.sources,
        history="projects" in job.items,
        lists="plugins" in job.items or job.lists,
    )


def _check_space(job: _Job) -> None:
    needed = sum(tree_size(job.plan.trees[source]) for source in job.sources)
    needed = int(needed * _SPARE)
    free = shutil.disk_usage(job.work.home).free
    if free < needed:
        raise MigrationError(
            f"not enough space in {job.work.home}: {needed:,} bytes are needed and "
            f"{free:,} are free"
        )


def _copy_projects(job: _Job, staging: Path, tick: Tick) -> dict[str, str]:
    """Copy transcripts, what goes with them, and memory. Gives their hashes."""
    projects = job.personal.home / "projects"
    hashes = {}
    for source in job.history:
        place = source.relative_to(projects)
        make_folder(staging / place.parent)
        found = copy_path(source, staging / place, job.plan.trees[source], tick)
        hashes |= {
            f"{place}/{name}" if name else str(place): value
            for name, value in found.items()
        }
    for project in {source.parent.name for source in job.history}:
        sync_folder(staging / project)
    return hashes


def _copy_plugins(job: _Job, staging: Path, tick: Tick) -> dict[str, str]:
    source, target = job.plan.plugins, str(job.work.home / "plugins")
    old = personal_roots(job.personal.home)

    def retarget(link: str) -> str:
        return rebase(link, old, target)

    return copy_path(source, staging, job.plan.trees[source], tick, retarget)


def check_copies(folder: Path, hashes: dict[str, str], tick: Tick) -> None:
    if found := differences(folder, hashes, tick):
        raise MigrationError(
            f"copies in {folder} are not like the originals: {some(found)}. They "
            "were not put in place"
        )


def _copied(session: Session, plan: Plan) -> Copied:
    unknown = session in plan.unknown
    return Copied(
        id=session.id,
        project=session.path.parent.name,
        asked=session not in plan.copy,
        content=(Label.UNKNOWN if unknown else Label.WORK).value,
        title=session.title,
        updated=session.updated,
        names=tuple(path.name for path in plan.sources(session)),
        from_work=session in plan.from_work,
    )


def _stage(job: _Job, base: Manifest | None, state_dir: Path, tick: Tick) -> Manifest:
    """Make and check the copies, away from the live folders.

    Gives base, what was separated earlier, with this added as pending.
    """
    copy = {"projects": _copy_projects, "plugins": _copy_plugins}
    work, hashes = job.work.home, {}
    for item in job.items:
        staging = staging_path(work, item)
        make_staging(state_dir, staging)
        found = copy[item](job, staging, tick)
        check_copies(staging, found, tick)
        if item == "plugins":
            found |= rewrite_staged(staging, job.personal.home, work)
        hashes |= {f"{item}/{name}": value for name, value in found.items()}
    sync_folder(work)
    base = base or Manifest("done", {}, (), job.personal.home, work, {})
    copied = tuple(_copied(session, job.plan) for session in job.sessions)
    asked = tuple(session for session in copied if session.asked)
    crossed = (session.key for session in asked if session.content != Label.WORK)
    links = {item: os.readlink(work / item) for item in job.items}
    if job.lists:
        new_paths = {registry.path for registry in job.plan.lists}
        kept = [r for r in base.registries if r.path not in new_paths]
        registries = tuple(sorted((*kept, *job.plan.lists), key=lambda r: r.path))
    else:
        registries = base.registries
    return replace(
        base,
        state="staged",
        hashes=base.hashes | hashes,
        copied=copied or base.copied,
        links=base.links | links,
        pending=job.items,
        lists="pending" if job.lists else base.lists,
        registries=registries,
        to_log=(*base.to_log, *crossed),
        to_consent=(*base.to_consent, *(session.key for session in asked)),
    )


def placing(manifest: Manifest, item: str) -> list[tuple[Path, Path]]:
    """The renames that are left until the copy is in place."""
    folder, staging = manifest.work / item, staging_path(manifest.work, item)
    place = where(manifest, item)
    if place is Place.PLACED:
        return []
    if not os.path.lexists(staging):
        raise unexpected(folder)
    last = (staging, folder)
    if place is Place.SHARED:
        return [(folder, link_path(manifest.work, item)), last]
    if place is Place.STRAY:
        return [(folder, found_path(manifest.work, item)), last]
    return [last]


def _count(manifest: Manifest) -> str:
    number = len(manifest.copied)
    return f"{number} session{'' if number == 1 else 's'}"


def _place(manifest: Manifest, item: str, report: Report) -> None:
    folder = manifest.work / item
    renames = placing(manifest, item)
    stray = renames and where(manifest, item) is Place.STRAY
    for source, target in renames:
        move(source, target)
    if stray:
        report(found_text(renames[0][1]))
    if renames:
        link = short(link_path(manifest.work, item))
        what = f"a folder ({_count(manifest)})" if item == "projects" else "a real copy"
        report(
            f"Replaced the link {short(folder)} with {what}. The link is kept as {link}"
        )


def _put_in_place(manifest: Manifest, state_dir: Path, report: Report) -> Manifest:
    """Every rename and registry change. Each step is safe to repeat."""
    for item in manifest.pending:
        _place(manifest, item, report)
        forget_staging(state_dir)
    if manifest.lists == "pending":
        current = with_current_changes(manifest)
        if current != manifest:
            manifest = current
            save(manifest, state_dir)
        change_registries(manifest, report)
    done = replace(
        manifest,
        state="archived" if manifest.archive_begun else "done",
        done=manifest.items,
        pending=(),
        lists="no" if manifest.lists == "no" else "done",
    )
    save(done, state_dir)
    return done


def interrupted(manifest: Manifest) -> bool:
    return manifest.state == "staged" and started(manifest)


def continued(manifest: Manifest) -> list[Copied]:
    """Copied sessions whose original is not as it was copied any more."""
    if "projects" not in manifest.pending:
        return []
    return [s for s in manifest.copied if transcript_changed(manifest, s)]


def finish(
    state_dir: Path, tick: Tick = no_tick, report: Report = no_report
) -> Manifest:
    """Go on with a separation that stopped after its first rename.

    A folder that Claude made in between is kept beside the copy.
    """
    manifest = load(state_dir)
    if manifest is None or not interrupted(manifest):
        raise MigrationError("there is no interrupted separation to finish")
    _refuse_during_undo(manifest)
    refuse_foreign(state_dir, manifest.work)
    accounts = account_homes(manifest)
    refuse_while_claude_runs(*accounts)
    for item in manifest.pending:
        if placing(manifest, item):
            staging = staging_path(manifest.work, item)
            check_copies(staging, manifest.hashes_of(item), tick)
    refuse_while_claude_runs(*accounts)
    return _put_in_place(manifest, state_dir, report)


def _refuse_during_undo(manifest: Manifest) -> None:
    if manifest.undo:
        raise MigrationError(
            "an undo was interrupted. Go on with: cerberus migrate claude --undo"
        )


def apply(
    plan: Plan,
    chosen_sessions: Sequence[Session],
    chosen_memory: Sequence[Path],
    personal: Account,
    work: Account,
    state_dir: Path,
    tick: Tick = no_tick,
    report: Report = no_report,
    items: Sequence[str] = ITEMS,
    lists: bool = True,
) -> Manifest:
    """Copy what was chosen for these items, and put it in place.

    With items, all of plan.copy goes too if projects is one. lists says to
    correct the personal plugin lists. An earlier run that stopped among its
    renames is finished instead, with what was chosen then.
    """
    refuse_foreign(state_dir, work.home)
    earlier = load(state_dir)
    if earlier is not None:
        _refuse_during_undo(earlier)
        if interrupted(earlier):
            return finish(state_dir, tick, report)
    base = settled(earlier) if earlier else None
    done = base.done if base else ()
    if set(items) & set(done):
        raise MigrationError("the accounts are already separated")
    if lists and "plugins" not in (*items, *done):
        raise MigrationError("the personal lists change only with separate plugins")
    job = _job(plan, chosen_sessions, chosen_memory, (personal, work), items, lists)
    check_links(personal, work, job.items)
    refuse_while_claude_runs(personal, work)
    _refuse_if_changed(job)
    remove_unused(state_dir, personal.home, work.home, done, report, tick)
    _check_space(job)
    manifest = _stage(job, base, state_dir, tick)
    if job.items:
        save(manifest, state_dir)
    _refuse_if_changed(job)
    check_links(personal, work, job.items)
    refuse_while_claude_runs(personal, work)
    if not job.items:
        save(manifest, state_dir)
    return _put_in_place(manifest, state_dir, report)
