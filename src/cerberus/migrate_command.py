"""The `cerberus migrate claude` command: what it asks, and in what order.

Nothing of Claude's is changed before every question is answered.
"""

import argparse
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from cerberus import migrate
from cerberus import migrate_texts as texts
from cerberus.account_commands import CommandError
from cerberus.confirm import can_ask, confirm
from cerberus.migrate import Manifest, MigrationError, Plan, make_plan
from cerberus.migrate_archive import waiting
from cerberus.migrate_checks import refuse_while_claude_runs
from cerberus.migrate_files import short
from cerberus.migrate_places import is_found, shared_again, unused_copies
from cerberus.migrate_plan import find_accounts
from cerberus.migrate_progress import Progress
from cerberus.migrate_staging import refuse_foreign
from cerberus.migrate_state import (
    ITEMS,
    Copied,
    account_homes,
    archive_folder,
    save,
    settled,
)
from cerberus.migrate_status import state_text
from cerberus.migrate_texts import COMMAND, count_text
from cerberus.migrate_undo import Review
from cerberus.models import Account, Label, Session, Tool
from cerberus.output import one_line, say, warn
from cerberus.sessions import SessionIndex
from cerberus.store import Store, StoreError

_INTERRUPTED = 130


_Moves = dict[Copied, list[tuple[Path, Path]]]


@dataclass(frozen=True)
class _Choice:
    items: tuple[str, ...] = ()
    lists: bool = False
    sessions: tuple[Session, ...] = ()
    memory: tuple[Path, ...] = ()


def _print(lines: Iterable[str]) -> None:
    print("\n".join(lines), flush=True)


def _ask(*lines: str, default: bool = False) -> bool:
    return confirm(lines, default=default, cancel=True)


def _offered(plan: Plan) -> tuple[str, ...]:
    """The parts that nothing blocks."""
    return tuple(item for item in plan.items if not plan.blocked[item])


def _offers_lists(plan: Plan) -> bool:
    return bool(plan.lists) and not plan.blocked["plugins"]


def _choose_parts(plan: Plan, work: Account, base: Manifest | None) -> _Choice:
    """Each part right after its own block. base is what is separate already."""
    items = []
    offered = _offered(plan)
    if "projects" in offered and _ask(
        "",
        *texts.history_block(plan, work, base),
        f"Replace the link {texts.path_text(work.home / 'projects')} with a real "
        "folder holding the copied sessions?",
    ):
        items.append("projects")
    if "plugins" in offered and _ask(
        "",
        *texts.plugins_block(plan, work, base),
        f"Replace the link {texts.path_text(work.home / 'plugins')} with a real copy?",
    ):
        items.append("plugins")
    lists = False
    separate = (*items, *(base.done if base else ()))
    if _offers_lists(plan) and "plugins" in separate:
        lists = _ask(
            "",
            *texts.lists_block(plan.lists),
            "Change these entries in the personal plugin lists?",
        )
        if not lists:
            say("Kept. Those entries then point into the work account's copy.")
    return _Choice(tuple(items), lists)


def _choose_from_work(plan: Plan, work: Account) -> list[Session]:
    """Of the sessions started from work ones: all, some or none."""
    count = len(plan.from_work)
    if count > 1:
        if _ask(texts.from_work_text(count), f"Copy all {count} to {work.name}?"):
            return list(plan.from_work)
        if not _ask("Choose one by one?"):
            return []
    return [
        session
        for session in plan.from_work
        if _ask(
            f"{texts.FROM_WORK}: {texts.describe(plan, session)}",
            f"Copy this session to {work.name}?",
        )
    ]


def _choose_sessions(plan: Plan, work: Account) -> tuple[Session, ...]:
    """The sessions to copy too, of those that are not plainly work."""
    if plan.ask or plan.from_work or plan.unknown:
        _print(texts.ONLY_NOW)
    question = f"Copy this session to {work.name}?"
    chosen = [
        session
        for session in plan.ask
        if _ask(
            f"Mixed work and other evidence: {texts.describe(plan, session)}", question
        )
    ]
    chosen += _choose_from_work(plan, work)
    count = len(plan.unknown)
    if count and not _ask(
        f"{count_text(count, 'session')} listed as unknown could be work or not.",
        f"Leave all {count} on personal?",
        default=True,
    ):
        chosen += [
            session
            for session in plan.unknown
            if _ask(f"Unknown: {texts.describe(plan, session)}", question)
        ]
    return tuple(chosen)


def _choose(plan: Plan, work: Account, base: Manifest | None) -> _Choice:
    choice = _choose_parts(plan, work, base)
    if "projects" not in choice.items:
        return choice
    sessions = _choose_sessions(plan, work)
    projects = {session.path.parent for session in (*plan.copy, *sessions)}
    memory = tuple(
        folder
        for folder in plan.memory
        if folder.parent in projects
        and _ask(
            f"Project memory: {texts.memory_text(plan, folder)}",
            f"Copy it to {work.name}? It is not sorted into work and personal.",
        )
    )
    return replace(choice, sessions=sessions, memory=memory)


def _record_crossings(store: Store) -> None:
    """Log what was copied on a yes, once it is in place, and remember the yes.

    The manifest keeps what is left of this. If it cannot be done now, the next
    run tries again, and nothing else has to wait for it.
    """
    manifest = migrate.load(store.state_folder)
    if manifest is None or manifest.state == "staged":
        return
    if not manifest.to_log and not manifest.to_consent:
        return
    try:
        _record_in(store, manifest)
    except (MigrationError, StoreError) as error:
        warn(f"The sessions copied on a yes are not all recorded yet: {error}")


def _record_in(store: Store, manifest: Manifest) -> None:
    """Each is taken off the manifest's list at once, so none is logged twice."""
    accounts = store.accounts().values()
    work = [a for a in accounts if a.tool is Tool.CLAUDE and a.home == manifest.work]
    sessions = {session.key: session for session in manifest.copied}
    for key in manifest.to_log:
        store.log_crossing(
            source=sessions[key].content,
            destination=Label.WORK.value,
            account=work[0].name if work else "",
            tool=Tool.CLAUDE.value,
            session=sessions[key].id,
        )
        left = tuple(other for other in manifest.to_log if other != key)
        manifest = replace(manifest, to_log=left)
        save(manifest, store.state_folder)
    for key in manifest.to_consent:
        for account in work:
            store.add_consent(sessions[key].id, account)
    if manifest.to_consent:
        save(replace(manifest, to_consent=()), store.state_folder)


def _say_changes(changes: Sequence[str]) -> None:
    say("Done. Changed:")
    for change in changes:
        print(f"  {one_line(change)}.")


def _say_separated(store: Store, manifest: Manifest, changes: Sequence[str]) -> None:
    _say_changes(changes)
    if "projects" in manifest.done:
        if there := len(waiting(store.state_folder)):
            say(
                f"{count_text(there, 'original session')} "
                f"{'is' if there == 1 else 'are'} still on personal and can be "
                "resumed with plain claude there, until you archive them: "
                f"{COMMAND} --archive"
            )
        say(
            "Claude still deletes sessions after 30 days in both places, unless "
            "cleanupPeriodDays in that account's settings.json says otherwise."
        )
    say(texts.undo_hint(manifest))


def _finish(store: Store, manifest: Manifest) -> int:
    if not can_ask():
        raise MigrationError("a separation was interrupted")
    _print(texts.finish_lines(manifest, migrate.continued(manifest)))
    if not _ask("Finish it now, with what was chosen then?"):
        _say_state(store)
        return 0
    with Progress() as progress:
        done = migrate.finish(store.state_folder, progress.tick, progress.report)
    _record_crossings(store)
    _say_separated(store, done, progress.changes)
    return 0


def _separate(store: Store) -> int:
    earlier = migrate.load(store.state_folder)
    if earlier:
        refuse_foreign(store.state_folder, earlier.work)
    if earlier and earlier.undo:
        raise MigrationError("an undo was interrupted")
    if earlier and migrate.interrupted(earlier):
        return _finish(store, earlier)
    base = settled(earlier) if earlier else None
    if base and shared_again(base):
        _say_state(store)
        return 1
    done = base.done if base else ()
    personal, work = accounts = find_accounts(store, base.work if base else None)
    refuse_foreign(store.state_folder, work.home)
    left = tuple(item for item in ITEMS if item not in done)
    if can_ask() and left:
        refuse_while_claude_runs(*accounts)
    plan = make_plan(SessionIndex(store), *accounts, items=left)
    if not left and not plan.lists and not plan.problems:
        say(f"Already separated: work has its own history in {short(work.home)}.")
        return 0
    _print(texts.plan_lines(plan, *accounts))
    can_change = bool(_offered(plan)) or _offers_lists(plan)
    unused = unused_copies(work.home, done)
    if kept := texts.kept_lines(work):
        _print(kept)
    _print(
        texts.changes_section(
            _blocks(plan, work, base), personal, unused, can_ask() and can_change
        )
    )
    if not can_ask():
        say("Only the plan was made: going on needs a terminal.")
        _warn_if_running(accounts)
        return 0
    if not can_change:
        raise MigrationError("nothing can be separated yet, for the reasons above")
    return _ask_and_apply(store, plan, accounts, base)


def _blocks(plan: Plan, work: Account, base: Manifest | None) -> list[texts.Block]:
    blocks, offered = [], _offered(plan)
    if "projects" in offered:
        blocks.append(texts.history_block(plan, work, base))
    if "plugins" in offered:
        blocks.append(texts.plugins_block(plan, work, base))
    if _offers_lists(plan):
        blocks.append(texts.lists_block(plan.lists))
    return blocks


def _declined(store: Store, accounts: tuple[Account, Account]) -> int:
    """Leave all of Claude's as it is, and clear up what is Cerberus's own."""
    unused = unused_copies(accounts[1].home, ())
    say("None of these changes was made." if unused else "Nothing was changed.")
    homes = [account.home for account in accounts]
    with Progress() as progress:
        migrate.forget_unfinished(
            store.state_folder, *homes, progress.report, progress.tick
        )
    return 0


def _ask_and_apply(
    store: Store, plan: Plan, accounts: tuple[Account, Account], base: Manifest | None
) -> int:
    personal, work = accounts
    refuse_while_claude_runs(*accounts)
    choice = _choose(plan, work, base)
    if not choice.items and not choice.lists:
        return _declined(store, accounts)
    _print(
        texts.summary_lines(
            plan,
            work,
            choice.items,
            choice.lists,
            choice.sessions,
            choice.memory,
            base.done if base else (),
        )
    )
    if not _ask("Make these changes?"):
        return _declined(store, accounts)
    with Progress() as progress:
        manifest = migrate.apply(
            plan,
            choice.sessions,
            choice.memory,
            personal,
            work,
            store.state_folder,
            progress.tick,
            progress.report,
            choice.items,
            choice.lists,
        )
    _record_crossings(store)
    _say_separated(store, manifest, progress.changes)
    return 0


def _warn_if_running(accounts: tuple[Account, Account]) -> None:
    try:
        refuse_while_claude_runs(*accounts)
    except MigrationError as error:
        warn(str(error))


def _need_terminal() -> None:
    if not can_ask():
        raise MigrationError("this needs a terminal, to ask first")


def _undo(store: Store) -> int:
    _need_terminal()
    with Progress() as progress:

        def approve(review: Review) -> bool:
            with progress.paused():
                return _ask(*texts.undo_lines(review), texts.undo_question(review))

        undone = migrate.undo(
            store.state_folder, approve, progress.tick, progress.report
        )
    if undone is None:
        _say_state(store)
        return 0
    if progress.changes:
        _say_changes(progress.changes)
    else:
        say("Done. Nothing of Claude's was changed.")
    for folder in undone.folders:
        if not is_found(folder):  # that was said when it was moved
            say(f"The copies are kept in {short(folder)}.")
    if undone.review.keeps_history:
        _say_state(store)
    if undone.review.only_copies:
        say(texts.only_copies_text(undone.review))
    _print(texts.backup_lines(undone.review))
    return 0


def _archives(session: Copied, moves: list[tuple[Path, Path]], what: str) -> bool:
    return _ask(
        "",
        f"{what}: {texts.describe_copied(session)}",
        *texts.archive_block(moves),
        "Move this original too?",
    )


def _archived_from_work(waiting_now: _Moves) -> list[Copied]:
    """Of the sessions started from work ones: all, some or none."""
    group = [session for session in waiting_now if session.from_work]
    if len(group) > 1:
        if _ask(
            "",
            texts.from_work_text(len(group)),
            *(f"  {texts.describe_copied(session)}" for session in group),
            *texts.archive_block([move for s in group for move in waiting_now[s]]),
            f"Move the originals of all {len(group)}?",
        ):
            return group
        if not _ask("Choose one by one?"):
            return []
    return [s for s in group if _archives(s, waiting_now[s], texts.FROM_WORK)]


def _choose_archived(waiting_now: _Moves) -> _Moves:
    """Plain work at once, what was started from work too, and the rest singly."""
    plain = [session for session in waiting_now if not session.asked]
    chosen = []
    if plain and _ask(
        *(f"  {texts.describe_copied(session)}" for session in plain),
        *texts.archive_block([move for s in plain for move in waiting_now[s]]),
        f"Move the originals of {count_text(len(plain), 'work session')}?",
    ):
        chosen += plain
    chosen += _archived_from_work(waiting_now)
    chosen += [
        session
        for session, moves in waiting_now.items()
        if session.asked
        and not session.from_work
        and _archives(session, moves, "Not plainly work")
    ]
    return {session: waiting_now[session] for session in chosen}


def _archive(store: Store) -> int:
    waiting_now = waiting(store.state_folder)
    if not waiting_now:
        say("No originals are left to archive.")
        return 0
    _need_terminal()
    if manifest := migrate.load(store.state_folder):
        refuse_while_claude_runs(*account_homes(manifest))
    chosen = _choose_archived(waiting_now)
    if not chosen:
        say("Nothing was moved.")
        return 0
    _print(texts.archive_summary(chosen))
    if not _ask("Make these changes?"):
        say("Nothing was moved.")
        return 0
    keys = [session.key for session in chosen]
    with Progress() as progress:
        skipped = migrate.archive(
            store.state_folder, keys, progress.tick, progress.report
        )
    if progress.changes:
        _say_changes(progress.changes)
        say(
            f"Archived {count_text(len(chosen) - len(skipped), 'session')} in "
            f"{short(archive_folder(store.state_folder))}. Plain claude can no "
            "longer resume them."
        )
        if manifest := migrate.load(store.state_folder):
            say(texts.undo_hint(manifest))
    if skipped:
        say(
            "Skipped, as the original or the copy changed or the archive has "
            f"another file of that name: {', '.join(skipped)}"
        )
    return 0


def _say_state(store: Store) -> None:
    try:
        warn(state_text(store))
    except (MigrationError, OSError, StoreError) as error:
        warn(str(error))


def _run(action: Callable[[Store], int], store: Store) -> int:
    try:
        _record_crossings(store)
        return action(store)
    except KeyboardInterrupt:
        warn("Interrupted.")
        _say_state(store)
        return _INTERRUPTED
    except (MigrationError, OSError, StoreError) as error:
        warn(f"Stopped: {error}.")
        _say_state(store)
        return 1


def migrate_claude(args: argparse.Namespace, store: Store) -> int:
    action = _undo if args.undo else _archive if args.archive else _separate
    try:
        with migrate.exclusive(store.state_folder):
            return _run(action, store)
    except (MigrationError, OSError) as error:
        raise CommandError(str(error)) from error
